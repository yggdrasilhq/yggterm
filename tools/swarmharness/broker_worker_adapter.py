"""Thin production-caller adapter joining three accepted planes for ONE
durable worker dispatch: the review-invocation broker (exactly-once launch,
durable intent/authorize/start CAS), the worker-entry memory gate, and the
read-only default-editor policy observation.

This module owns no policy, quota, budget, privacy, denial or acceptance
authority. The caller remains a trusted controller: it admits, claims and
stages the job through the accepted store/bridge APIs and supplies the
harness command. Worker JSON never supplies command, environment, gate,
policy or the controller verifier here. No model, network, credential,
queue or verdict-intake operation exists in this module; the attempt stays
`invocation-started` in the job store and `task_acceptance` stays PENDING
for the separate independent reviewer.

One durable launch flow: the broker executes the harness behind its pipe
barrier; this adapter binds the worker-entry gate and the admitted editor
policy into the broker's local authorize verifier, so the memory gate runs
before durable intent and again immediately before authorization commits,
and the harness starts only after the broker releases. The gate execution
is the accepted worker_entry code path (the same runner its detached-spawn
half uses); native CLI adapters remain an explicit extension point through
the caller's command and readback callable.

Post-release supervision is the adapter's bounded exclusive waiter: review
evidence becomes ready only after the actual child exit is reaped, never
from a hook, ticket or timer, and `review_ready` is False while the exit
stays unobserved. Requested execution identity is compared with the
child's native readback; an unattested requested dimension — including
effort — is a recorded reason, not an ok outcome. Controller death,
unknown child identity, PID reuse or boot change HOLD and never authorize
a second spawn. A replay after controller loss reproduces the outcome of
an already-journaled exit; a finished operation replays its recorded
outcome without a new child.

Group signalling has exactly one owner. Only the controller that spawned
the child signals its process group, and only while it still holds the
child's unreaped Popen object (not yet reaped): the child's pid,
and with it the group number, stays reserved while the child is alive or
an unreaped zombie. Once the child is reaped the group is never signalled
again. A controller that lost its child never signals at all: an open
pidfd does not reserve the numeric pid or group of a non-child, so after
the real parent reaps the leader and the group empties, the same numbers
can name a different group. Recovery therefore only observes the recorded
group; if it does not empty within the bound, the dispatch holds durably
(`recovery_hold`, reason `nonchild_group_lifetime_unprovable`) and records
no outcome. Unknown procfs or group visibility holds with no outcome, and
a broker-reaped journaled exit replays without a launch.
"""
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import errno
import fcntl
import hashlib
import json
import os
import re
from pathlib import Path
import stat
import selectors
import signal
import stat
import subprocess
import time
import uuid

from . import durable_fs
from . import review_invocation as broker_module
from . import review_jobs as jobs
from . import review_snapshot as storage
from . import review_policy as policy_module
from . import worker_entry as entry
from .auth_run_admission import AdmissionController
from .native_auth_observation import executable_refusal

GATE_TIMEOUT_LIMIT = 120
GATE_OUTPUT_CAP_LIMIT = 1024 * 1024
# Combined stdout + stderr capture byte budget enforced by _supervise over pipes.
OUTPUT_CAP = broker_module.OUTPUT_CAP
# Overall bounds for the post-exit final pipe drain in _supervise so an
# escaped writer outside the process group cannot block reaping indefinitely.
FINAL_DRAIN_BYTE_LIMIT = 1024 * 1024
FINAL_DRAIN_TIMEOUT = 0.25
READBACK_CAP = 1024 * 1024
READBACK_DEPTH = 64
READBACK_FAILED = 'readback_decoder_failed'
# Bound on the group-termination and reap of a broker-released child whose
# identity, journal record or hold record could not be completed.
RELEASED_CLEANUP_SECONDS = 5.0
WAIT_LIMIT = 3600
EXIT_STORE_BACKOFF = (0.02, 0.04, 0.08, 0.16)
REQUESTED_KEYS = ('model', 'provider', 'effort')
_IDENTITY_KEYS = ('model', 'provider')
NONCHILD_HOLD_REASON = 'nonchild_group_lifetime_unprovable'

_INVOCATION_HOLD_CODES = frozenset({
    'authorization_unverified',
    'barrier_release_unresolved',
    'claim_or_stop_mismatch',
    'environment_bound',
    'environment_transfer_unresolved',
    'incompatible_authority_clock',
    'input_bound',
    'input_changed',
    'input_inside_worker_workspace',
    'input_not_immutable',
    'invalid_activation_deadline',
    'invalid_executable',
    'invalid_launch_input',
    'invalid_managed_admission',
    'invalid_working_directory',
    'invocation_intent_requires_reconciliation',
    'invocation_requires_reconciliation',
    'invocation_storage_inside_worker_workspace',
    'invocation_unresolved',
    'job_storage_inside_worker_workspace',
    'managed_admission_binding_mismatch',
    'managed_admission_held',
    'managed_prepare_unresolved',
    'managed_release_held',
    'operation_identity_reuse',
    'start_receipt_requires_reconciliation',
    'submission_authorization_requires_reconciliation',
    'unsupported_process_identity',
})


def _public_invocation_code(code):
    return code if type(code) is str and code in _INVOCATION_HOLD_CODES else "broker_worker_adapter:invocation_held"


def _public_invocation_effect(effect):
    return effect if type(effect) is str and effect in {"UNKNOWN", "NOT_RELEASED"} else "broker_worker_adapter:effect_redacted"


class Hold(Exception):
    """Retained unresolved dispatch state; never permission to spawn again."""
    def __init__(self, code, **detail):
        self.code = code
        self.detail = detail
        self.no_retry_authorized = True
        super().__init__(code)


@dataclass(frozen=True)
class Outcome:
    operation_id: str
    requested: dict
    attested: dict
    child: dict
    exit: object
    result_status: str
    reasons: tuple
    warnings: tuple
    task_acceptance: str
    review_ready: bool
    evidence_directory: str
    # Digest of the durable outcome record itself; stable across replays.
    journal_digest: str
    broker_cause: str | None = None
    native_effect: str | None = None


def json_readback(data):
    """Default readback contract: one bounded JSON object from child stdout.

    Native CLI adapters may replace this callable; whatever it returns is
    treated as ATTESTED data, never as authorization. Returns None when no
    object can be read; the adapter then records UNKNOWN, never a claim.
    """
    try:
        text = data.decode('utf-8', 'strict').strip()
    except (UnicodeError, AttributeError):
        return None
    if not text or len(text) > READBACK_CAP or _json_depth_exceeds(text, READBACK_DEPTH):
        return None
    try:
        value = json.loads(text)
    except (ValueError, RecursionError):
        return None
    return value if type(value) is dict else None


def _json_depth_exceeds(text, limit):
    """True when bracket nesting outside strings passes ``limit``: a bounded
    pre-scan, so the decoder is never handed input that can exhaust its stack."""
    depth = 0
    in_string = escaped = False
    for char in text:
        if in_string:
            if escaped:
                escaped = False
            elif char == '\\':
                escaped = True
            elif char == '"':
                in_string = False
        elif char == '"':
            in_string = True
        elif char in '[{':
            depth += 1
            if depth > limit:
                return True
        elif char in ']}':
            depth -= 1
    return False


def _now():
    return datetime.now(timezone.utc).isoformat(timespec='microseconds')


def _sha(data):
    return hashlib.sha256(data).hexdigest()


def _boot_id():
    try:
        return Path('/proc/sys/kernel/random/boot_id').read_text().strip() or None
    except OSError:
        return None


def _proc_stat(pid):
    """(state, pgid, starttime) for pid, or None when the process is CONFIRMED
    absent (ENOENT/ESRCH) or its stat line is unparseable. Any other read error
    raises: unknown visibility is never "no such process"."""
    try:
        text = (Path('/proc') / str(pid) / 'stat').read_text()
    except OSError as exc:
        if exc.errno in (errno.ENOENT, errno.ESRCH):
            return None
        raise
    try:
        fields = text.rsplit(')', 1)[1].split()
        return fields[0], int(fields[2]), fields[19]
    except (ValueError, IndexError):
        return None


def _bounded(value, limit=200):
    if type(value) is not str or not value or len(value) > limit or '\0' in value:
        raise Hold('invalid_dispatch_input', field='broker_worker_adapter:invalid_value')


def _group_running(pgid):
    """True, False, or None when group visibility is unknown.

    Only a pid that vanished between listing and reading is skipped
    (FileNotFoundError or ProcessLookupError). Any other read failure,
    PermissionError included, makes visibility unknown: never empty."""
    try:
        names = os.listdir('/proc')
    except OSError:
        return None
    for name in names:
        if not name.isdigit():
            continue
        try:
            text = (Path('/proc') / name / 'stat').read_text()
        except (FileNotFoundError, ProcessLookupError):
            continue
        except OSError:
            return None
        try:
            fields = text.rsplit(')', 1)[1].split()
            state, group = fields[0], int(fields[2])
        except (IndexError, ValueError):
            return None
        if group == pgid and state not in ('Z', 'X', 'x'):
            return True
    return False


def _confirm_wait_ownership(process):
    """Non-consuming check that this controller is still the child's waiter.

    ChildProcessError means the child was reaped by someone else, or was
    never this process's child (SIGCHLD auto-reaping). Neither its group
    number nor any exit status is ours to act on then."""
    try:
        os.waitid(os.P_PID, process.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)
    except ChildProcessError:
        raise Hold('wait_ownership_lost', pid=process.pid) from None


def _reap_child(process):
    """Reap the exited child this controller owns and return its exit code.

    The code is read from this waitid call, which consumes the zombie.
    Popen.wait() is not used: it maps ChildProcessError to returncode 0,
    which would report success for a reap this controller did not perform."""
    try:
        info = os.waitid(os.P_PID, process.pid, os.WEXITED | os.WNOHANG)
    except ChildProcessError:
        raise Hold('wait_ownership_lost', pid=process.pid) from None
    if info is None:
        raise Hold('child_identity_unverifiable', cause='leader_not_exited')
    code = info.si_status if info.si_code == os.CLD_EXITED else -info.si_status
    process.returncode = code
    return code


def _reap_bounded(process, seconds):
    """Reap the owned child, polling for its exit for at most `seconds`."""
    deadline = time.monotonic() + seconds
    while True:
        try:
            return _reap_child(process)
        except Hold as held:
            if held.code != 'child_identity_unverifiable' or time.monotonic() >= deadline:
                raise
        time.sleep(.02)


# A read that FINISHED and found the evidence absent, replaced by a link or not a
# regular file is a confirmed fact about the evidence. Any other OSError (EIO, EACCES,
# EMFILE, ESTALE, ETIMEDOUT, ...) says nothing about it: the evidence is UNAVAILABLE.
_CONFIRMED_ABSENT_ERRNOS = frozenset({errno.ENOENT, errno.ENOTDIR, errno.ELOOP, errno.EISDIR})


_SEAL_READ_ATTEMPTS = 4


def _evidence_unavailable(error):
    """True when ``error`` is a read failure that does not settle what the evidence
    is: it must be retried on a later tick, never recorded as a terminal outcome.
    Our own bound checks raise ``OSError`` without an errno (confirmed)."""
    return (isinstance(error, OSError) and error.errno is not None
            and error.errno not in _CONFIRMED_ABSENT_ERRNOS)


def _unavailable(cause):
    """The one hold for unavailable evidence: nothing terminal is appended."""
    return Hold('evidence_unavailable', cause=cause)


def _append_outcome(journal, outcome):
    """The ONLY place a terminal ``outcome`` row is appended (a plain name search
    for ``append('outcome'`` finds exactly this one). Every caller reaches it only
    after the evidence it judged was READ to completion; an unavailable read raises
    ``_unavailable`` before this point and appends nothing."""
    return journal.append('outcome', outcome=outcome)


def _stream_record(path, max_bytes=OUTPUT_CAP):
    """(bytes, sha256) of one captured stream, bounded-read after its final close."""
    digest = hashlib.sha256()
    size = 0
    fd = os.open(str(path), os.O_RDONLY | os.O_NOFOLLOW)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > max_bytes:
            raise OSError('stream_bound_exceeded')
        with os.fdopen(fd, 'rb') as source:
            fd = None
            while size <= max_bytes:
                chunk = source.read(min(65536, max_bytes - size + 1))
                if not chunk:
                    break
                size += len(chunk)
                if size > max_bytes:
                    raise OSError('stream_bound_exceeded')
                digest.update(chunk)
    finally:
        if fd is not None:
            os.close(fd)
    return size, digest.hexdigest()


def _write_marker_atomic(path, payload):
    """Durable unresolved marker: temp file in the same directory, fsync,
    rename over the final name, then fsync the directory. A crash or short
    write leaves no marker at the final name, or a complete one, never a
    partial file under the name recovery reads.

    Its temp is CRASH EVIDENCE (recovery reads a leftover temp as an interrupted
    exit receipt), so it carries the evidence prefix that the shared stale-temp
    sweep never matches; recovery discards it once the outcome is settled."""
    durable_fs.publish_atomic(
        path,
        jobs._bytes(payload) + b'\n',
        mode=0o600,
        sync_temp_dir=True,
        sync_dir_fn=storage._syncdir,
        temp_is_evidence=True,
    )


def _unresolved_marker_temp(name, entry):
    """A leftover temp of the unresolved marker ``name``: the evidence-prefixed temp
    this version writes, or the ``.<name>.<16 hex>.tmp`` temp a deployed earlier
    version wrote (an upgrade must still recognize its crash evidence)."""
    if not entry.endswith('.tmp'):
        return False
    return (entry.startswith(durable_fs.atomic_temp_prefix(name, evidence=True))
            or entry.startswith('.%s.' % name))


def _discard(path):
    try:
        durable_fs.unlink_durable(path)
    except OSError:
        pass


def _mkdir_durable(path, mode=0o700):
    """mkdir whose directory entry is synced in its parent before use.

    The parent is synced on EVERY call, whether or not this call created the
    directory: a retry after a failed parent sync finds the directory present
    and must still re-establish its durability, never skip the sync."""
    durable_fs.make_dirs_durable(
        path,
        stop_at=Path(path).parent,
        mode=mode,
        sync_dir_fn=storage._syncdir,
    )


def _recover_store_state(store):
    """Recover any unfinished SQLite rollback journal under the job fence
    before reading the store state."""
    if hasattr(store, '_recover_interrupted_transaction'):
        store._recover_interrupted_transaction()
    return store.get().state


def repair_unterminated_journal_tail(path, raw=None, *, return_earlier_corrupt=False):
    """One tail-repair rule for both ordinary recovery and cutover:
    truncate ONLY an unterminated final fragment whose preceding rows form a
    valid hash chain. A complete corrupt row (newline-terminated) is held for
    reconciliation and NEVER truncated.
    """
    path = Path(path)
    if raw is None:
        try:
            raw = path.read_bytes()
        except FileNotFoundError:
            return (False, None) if return_earlier_corrupt else False
    lines = raw.splitlines(keepends=True)
    if not lines:
        return (False, None) if return_earlier_corrupt else False
    previous = '0' * 64
    valid_end = 0
    for index, line_bytes in enumerate(lines):
        if not line_bytes.endswith(b'\n'):
            break
        try:
            record = json.loads(line_bytes)
            if (record['seq'] != index or record['prev'] != previous
                    or record['record_hash'] != _sha(jobs._bytes(record['row']))):
                raise ValueError('chain_mismatch')
            previous = record['record_hash']
            valid_end += len(line_bytes)
        except (ValueError, KeyError, TypeError):
            if return_earlier_corrupt and index < len(lines) - 1:
                return False, index
            return (False, None) if return_earlier_corrupt else False
    tail_state = durable_fs.classify_unterminated_jsonl_tail(
        raw,
        max_scan=len(raw) + 1,
        is_complete=lambda _tail: False,
    )
    if tail_state is not None and tail_state[0] == "torn" and tail_state[1] == valid_end:
        durable_fs.truncate_durable(path, tail_state[1], sync_dir_fn=storage._syncdir)
        return (True, None) if return_earlier_corrupt else True
    return (False, None) if return_earlier_corrupt else False


def _sealed_stdout(evidence_directory, capture_seal, captured=None):
    """The only readback source: stdout bytes whose size and sha256 equal the
    capture seal recorded with this exit. Live buffers and recovery reads alike
    are verified here, so a replaced file cannot supply the readback."""
    record = capture_seal.get('stdout') if isinstance(capture_seal, dict) else None
    if (not isinstance(record, dict) or type(record.get('bytes')) is not int
            or not isinstance(record.get('sha256'), str)):
        raise Hold('readback_unavailable', cause='unsealed_capture')
    if captured is None:
        with open(Path(evidence_directory) / 'stdout', 'rb') as source:
            captured = source.read(READBACK_CAP + 1)
    if len(captured) > READBACK_CAP:
        raise Hold('readback_unavailable', cause='output_cap')
    if len(captured) != record['bytes'] or _sha(captured) != record['sha256']:
        raise Hold('readback_unavailable', cause='capture_seal_mismatch')
    return captured


class Journal:
    """Append-only, hash-chained op record; single-flight writers hold the
    operation flock. Malformed history is held, never reset or rewritten."""

    def __init__(self, path):
        self.path = Path(path)

    def append(self, event, **data):
        rows, previous = self._read_raw()
        row = dict(at=_now(), event=event, **data)
        digest = _sha(jobs._bytes(row))
        record = dict(seq=len(rows), prev=previous, row=row, record_hash=digest)
        raw = jobs._bytes(record) + b'\n'
        descriptor = durable_fs.open_append_durable(self.path)
        try:
            durable_fs.append_durable(descriptor, raw)
        finally:
            os.close(descriptor)
        stop = self.path.parent.parent if _present_strict(self.path.parent.parent) else self.path.parent
        durable_fs.sync_dir_chain(self.path, stop_at=stop, sync_dir_fn=storage._syncdir)
        return digest

    def repair_trailing_partial(self):
        """Truncate a single partial trailing journal line under the operation lock.
        Never truncates earlier corrupt lines or complete newline-terminated rows."""
        repaired, index = repair_unterminated_journal_tail(self.path, return_earlier_corrupt=True)
        if index is not None:
            raise Hold('journal_unreadable', at=index) from None
        return repaired

    def _read_raw(self):
        """(rows, chain head digest) with chain and sequence verification."""
        try:
            raw = self.path.read_bytes()
        except FileNotFoundError:
            return [], '0' * 64
        rows = []
        previous = '0' * 64
        for index, line in enumerate(raw.splitlines()):
            try:
                record = json.loads(line)
                if (record['seq'] != index or record['prev'] != previous
                        or record['record_hash'] != _sha(jobs._bytes(record['row']))):
                    raise Hold('journal_unreadable', at=index)
                rows.append(record['row'])
                previous = record['record_hash']
            except (ValueError, KeyError, TypeError):
                raise Hold('journal_unreadable', at=index) from None
        return rows, previous

    def read(self):
        return self._read_raw()[0]

    def digest(self):
        try:
            return _sha(self.path.read_bytes())
        except FileNotFoundError:
            return _sha(b'')

    def last(self, event):
        for row in reversed(self.read()):
            if row['event'] == event:
                return row
        return None


_EXIT_ENVELOPE_KEYS = frozenset(('at', 'event', 'capture_pending', 'capture_seal',
                                 'sealed_pending_sha256'))


def authoritative_child_exit(rows):
    """The exit rows of a journal when, and only when, they have a settled shape.

    Returns a tuple whose LAST element is the authoritative row: the one every
    reader takes (``Journal.last('child_exited')``) and the one a job-store exit
    receipt binds. Exactly two shapes are accepted, anything else returns None:

    - one sealed row: no ``capture_pending``, no ``sealed_pending_sha256``;
    - one pending row (``capture_pending`` set, ``capture_seal`` empty) followed by
      one sealed row that finishes the SAME exit: its ``capture_seal`` equals the
      pending row's observed hashes, ``sealed_pending_sha256`` is the digest of
      the pending row, and every other fact (child, exit, timeout, reasons,
      causes) is identical.

    Two sealed rows, a pending row after a sealed one, a pending row for a
    different child or exit, and a pending row alone are all refused."""
    exits = [row for row in rows if isinstance(row, dict) and row.get('event') == 'child_exited']
    if len(exits) == 1:
        row = exits[0]
        if row.get('capture_pending') is None and 'sealed_pending_sha256' not in row:
            return (row,)
        return None
    if len(exits) != 2:
        return None
    pending, sealed = exits
    if (not isinstance(pending.get('capture_pending'), dict)
            or pending.get('capture_seal') is not None
            or 'sealed_pending_sha256' in pending
            or sealed.get('capture_pending') is not None
            or not isinstance(sealed.get('capture_seal'), dict)
            or sealed['capture_seal'] != pending['capture_pending']
            or sealed.get('sealed_pending_sha256') != _sha(jobs._bytes(pending))):
        return None
    facts = lambda row: {k: v for k, v in row.items() if k not in _EXIT_ENVELOPE_KEYS}
    if facts(pending) != facts(sealed):
        return None
    return (pending, sealed)


@dataclass(frozen=True)
class _Plan:
    """Frozen trusted-controller dispatch inputs; compared on every retry."""
    operation_id: str
    expected_revision: int
    token: str
    generation: int
    command: tuple
    environment: dict
    cwd: str
    stdin_path: str
    requested: dict
    fingerprint: str


class Dispatcher:
    """Serves many operations; each operation is single-flight through its
    journal flock and admits exactly one broker launch."""

    def __init__(self, evidence_root, *, broker, policy_refs, gate, readback=None):
        root = Path(evidence_root)
        try:
            info = root.lstat()
        except OSError:
            raise Hold('missing_evidence_root') from None
        if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid()
                or info.st_mode & 0o077):
            raise Hold('unsafe_evidence_root')
        self.root = root / 'ops'
        try:
            # Creating ops syncs the evidence root: the ops entry itself must be
            # durable before any journal under it can back a terminal release.
            _mkdir_durable(self.root)
        except OSError:
            raise Hold('evidence_root_unsynced') from None
        if type(broker) is not broker_module.Broker:
            raise Hold('invalid_dispatch_input', field='broker')
        self.broker = broker
        if (type(policy_refs) is not dict
                or set(policy_refs) != {'state_dir', 'live_yaml', 'host_ref'}
                or any(type(v) is not str or not v for v in policy_refs.values())):
            raise Hold('invalid_dispatch_input', field='policy_refs')
        self.policy_refs = dict(policy_refs)
        if type(gate) is not entry.Gate:
            raise Hold('invalid_dispatch_input', field='gate')
        self.gate = gate
        if readback is not None and not callable(readback):
            raise Hold('invalid_dispatch_input', field='readback')
        self.readback = readback or json_readback

    @classmethod
    def for_recovery(cls, evidence_root, *, broker_root=None, readback=None):
        """Construct a read/recover-only Dispatcher for controller recovery."""
        root = Path(evidence_root)
        try:
            info = root.lstat()
        except OSError:
            raise Hold('missing_evidence_root') from None
        if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid()
                or info.st_mode & 0o077):
            raise Hold('unsafe_evidence_root')
        self = cls.__new__(cls)
        self.root = root / 'ops'
        try:
            _mkdir_durable(self.root)
        except OSError:
            raise Hold('evidence_root_unsynced') from None
        storage_root = Path(broker_root) if broker_root else self.root
        self.broker = type('_RecoveryBroker', (), {
            'storage': type('_RecoveryStorage', (), {'root': storage_root})(),
        })()
        self.policy_refs = None
        self.gate = None
        if readback is not None and not callable(readback):
            raise Hold('invalid_dispatch_input', field='readback')
        self.readback = readback or json_readback
        return self

    def _op_dir(self, operation_id):
        self._check_uuid(operation_id)
        path = self.root / operation_id
        try:
            _mkdir_durable(path)
        except OSError:
            raise Hold('evidence_root_unsynced') from None
        return path

    def confirm_durable(self, operation_id):
        """Terminal release barrier: the evidence root, ops and the operation
        directory are synced before the lease may be released. Raises OSError
        when any sync fails, and the caller must not release."""
        self._check_uuid(operation_id)
        for directory in (self.root.parent, self.root, self.root / operation_id):
            storage._syncdir(str(directory))

    @staticmethod
    def _check_uuid(operation_id):
        try:
            jobs._uuid(operation_id)
        except jobs.Hold:
            raise Hold('invalid_dispatch_input', field='operation_id') from None

    def _op_lock(self, operation_id):
        path = self._op_dir(operation_id) / '.lock'
        descriptor = os.open(str(path), os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW,
                             0o600)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(descriptor)
            raise Hold('dispatch_in_progress', operation='broker_worker_adapter:redacted_operation') from None
        info = os.fstat(descriptor)
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or info.st_mode & 0o077):
            os.close(descriptor)
            raise Hold('unsafe_operation_lock')
        return descriptor

    def _plan(self, operation_id, expected_revision, token, generation, command,
              environment, cwd, stdin_path, requested, managed_digest=None):
        if (type(expected_revision) is not int or type(generation) is not int
                or type(token) is not str or not token):
            raise Hold('invalid_dispatch_input', field='identity')
        if (type(command) not in (list, tuple) or not command
                or any(type(x) is not str for x in command)):
            raise Hold('invalid_dispatch_input', field='command')
        if type(environment) is not dict:
            raise Hold('invalid_dispatch_input', field='environment')
        # The command's executable chain (the file and every shebang interpreter behind
        # it) must be bindable before anything is journaled: a script whose
        # interpreter cannot be verified is refused here, pre-effect, with a fixed code.
        if executable_refusal(command[0]) is not None:
            raise Hold('invalid_dispatch_input', field='command')
        _bounded(cwd, 4096)
        _bounded(stdin_path, 4096)
        if (type(requested) is not dict or set(requested) != set(REQUESTED_KEYS)):
            raise Hold('invalid_dispatch_input', field='requested')
        for value in requested.values():
            _bounded(value)
        try:
            inputs = dict(schema=1, operation_id=operation_id,
                requested=requested, command=jobs.digest(list(command)),
                environment=jobs.digest(environment), cwd=str(Path(cwd).resolve()),
                stdin=str(Path(stdin_path).resolve()), gate=dict(
                    harness=self.gate.harness, namespace=self.gate.namespace),
                policy=jobs.digest(self.policy_refs),
                broker_root=str(self.broker.storage.root))
            if managed_digest is not None:
                inputs['managed_admission'] = managed_digest
                inputs['expected_revision'] = expected_revision
                inputs['stop_generation'] = generation
            fingerprint = jobs.digest(inputs)
        except (OSError, RuntimeError, ValueError):
            raise Hold('invalid_dispatch_input', field='paths') from None
        return _Plan(operation_id, expected_revision, token, generation,
                     tuple(command), dict(environment), cwd, stdin_path,
                     dict(requested), fingerprint)

    def _bind_policy(self, store):
        """Fresh default-editor observation compared with the sealed admission."""
        state = store.get().state
        try:
            return policy_module.check_admitted_editor(
                state['envelope']['admission'], self.policy_refs['state_dir'],
                self.policy_refs['live_yaml'], self.policy_refs['host_ref'])
        except policy_module.Hold as held:
            raise Hold('precondition_policy_held', policy_code='broker_worker_adapter:policy_held') from None

    @staticmethod
    def _selection_fields(selection):
        return dict(editor_identity=selection.editor_identity,
                    editor_binding_digest=selection.editor_binding_digest,
                    config_digest=selection.config_digest,
                    control_digest=selection.control_digest,
                    account_ref=selection.account_ref, plan_ref=selection.plan_ref,
                    authority_ref=selection.authority_ref, host_ref=selection.host_ref)

    def _gate_stage(self, operation_id):
        op_dir = self._op_dir(operation_id)
        base = op_dir / 'gate'
        durable_fs.make_dirs_durable(base, stop_at=op_dir, mode=0o700, sync_dir_fn=storage._syncdir)
        stage = base / ('%02d' % (len(list(base.iterdir())) + 1))
        durable_fs.make_dirs_durable(stage, stop_at=op_dir, mode=0o700, sync_dir_fn=storage._syncdir)
        return stage

    def dispatch(self, store, *, operation_id, expected_revision, token,
                 generation, command, environment, cwd, stdin_path, requested,
                 authorize=None, gate_timeout=30, gate_output_cap=65536,
                 wait_timeout=900, admission=None, admission_packet=None,
                 activation_evidence=None, lease_job_id=None):
        """Launch once, retaining the exact managed packet for this call."""
        managed_digest = None
        if admission is not None or admission_packet is not None:
            if not isinstance(admission, AdmissionController) or admission_packet is None:
                raise Hold('invalid_dispatch_input', field='admission')
            try:
                admission_packet, managed_digest = admission.freeze_for_dispatch(admission_packet)
            except (TypeError, ValueError, OSError):
                raise Hold('invalid_dispatch_input', field='admission') from None
        if (authorize is not None and not callable(authorize)
                or type(gate_timeout) not in (int, float)
                or not 0 < gate_timeout <= GATE_TIMEOUT_LIMIT
                or type(gate_output_cap) is not int
                or not 0 < gate_output_cap <= GATE_OUTPUT_CAP_LIMIT
                or type(wait_timeout) not in (int, float)
                or not 0 < wait_timeout <= WAIT_LIMIT):
            raise Hold('invalid_dispatch_input', field='bounds')
        # Refused before any plan, lock, journal or launch. Under SIG_IGN the
        # kernel reaps children itself, so no exit could be observed. SA_NOCLDWAIT
        # is not visible through the signal module; _confirm_wait_ownership covers it.
        if signal.getsignal(signal.SIGCHLD) is signal.SIG_IGN:
            raise Hold('sigchld_ignored')
        plan = self._plan(operation_id, expected_revision, token, generation,
                          command, environment, cwd, stdin_path, requested, managed_digest)
        lock = self._op_lock(operation_id)
        try:
            return self._dispatch(store, plan, authorize, gate_timeout,
                                  gate_output_cap, wait_timeout, admission, admission_packet,
                                  activation_evidence, lease_job_id=lease_job_id)
        except Hold:
            raise
        except jobs.Hold as held:
            raise Hold('job_store_held', store_code='broker_worker_adapter:store_held') from None
        except (OSError, ValueError, TypeError, KeyError, AttributeError,
                RuntimeError) as error:
            raise Hold('dispatch_unresolved', error='broker_worker_adapter:failure') from None
        finally:
            try:
                broker_module.reap_unclaimed_children(current_thread_only=True)
            finally:
                os.close(lock)

    def _dispatch(self, store, plan, authorize, gate_timeout, gate_output_cap,
                  wait_timeout, admission=None, admission_packet=None,
                  activation_evidence=None, lease_job_id=None):
        journal = Journal(self._op_dir(plan.operation_id) / 'journal.jsonl')
        rows = journal.read()
        operation_ids = None
        if rows:
            opened = rows[0]
            if opened['event'] != 'opened' or opened['fingerprint'] != plan.fingerprint:
                raise Hold('conflicting_operation', operation='broker_worker_adapter:redacted_operation')
            finished = journal.last('outcome')
            if finished is not None:
                journal.append('replay', outcome_digest=jobs.digest(finished))
                return self._outcome_from(finished)
            if journal.last('child_started') is not None:
                return self._converge(journal, plan, wait_timeout, store=store)
            recorded = journal.last('child_exited')
            if recorded is not None:
                return self._replay_broker_exit(journal, plan, recorded)
            if self._broker_storage_used():
                raise Hold('launch_effect_unresolved', operation='broker_worker_adapter:redacted_operation')
            operation_ids = opened['operation_ids']
            journal.append('retry', fingerprint=plan.fingerprint,
                           gate_source_sha256=self.gate.source_sha256)
        selection = self._bind_policy(store)
        if operation_ids is None:
            operation_ids = {name: str(uuid.uuid4())
                             for name in ('intent', 'authorize', 'start')}
        journal.append('opened', fingerprint=plan.fingerprint,
                       requested=plan.requested, operation_ids=operation_ids,
                       selection=self._selection_fields(selection),
                       gate=dict(harness=self.gate.harness,
                                 namespace=self.gate.namespace,
                                 source_sha256=self.gate.source_sha256))
        runs = []

        def verifier(command_plan, state):
            fresh = self._bind_policy(store)
            if self._selection_fields(fresh) != self._selection_fields(selection):
                journal.append('held', code='admitted_policy_mismatch',
                               phase='authorize')
                raise Hold('admitted_policy_mismatch')
            try:
                receipt = entry._gate(self.gate, self._gate_stage(plan.operation_id),
                                      plan.environment, gate_timeout,
                                      gate_output_cap)
            except entry.Held as held:
                journal.append('held', code='entry_gate_held',
                               gate_code=held.code, phase='authorize')
                raise Hold('entry_gate_held', gate_code='broker_worker_adapter:entry_held') from None
            runs.append(dict(harness=receipt.harness, namespace=receipt.namespace,
                             report_sha256=receipt.report_sha256,
                             source_sha256=receipt.source_sha256,
                             observed_at=receipt.observed_at))
            journal.append('gate', run=runs[-1])
            if authorize is not None and authorize(command_plan, state) is not True:
                journal.append('held', code='controller_verifier_refused',
                               phase='authorize')
                raise Hold('controller_verifier_refused')
            return True

        try:
            receipt = self.broker.launch(store,
                expected_revision=plan.expected_revision, token=plan.token,
                generation=plan.generation, operation_ids=operation_ids,
                command=list(plan.command), environment=plan.environment,
                cwd=plan.cwd, stdin_path=plan.stdin_path, authorize=verifier,
                admission=admission, admission_packet=admission_packet,
                activation_evidence=activation_evidence, pipe_capture=True,
                lease_job_id=lease_job_id)
        except broker_module.Hold as held:
            process = (broker_module.claim_pending_child(held.child_token)
                       if held.child_token is not None else None)
            live = process is not None and process.returncode is None
            broker_cause = held.code
            identity = None
            if live:
                # Ownership precedes every journal access: confirm this controller
                # is still the released child's waiter and pin its identity from
                # /proc. A failure here runs the released-child cleanup before the
                # journal is read or written.
                try:
                    _confirm_wait_ownership(process)
                    identity = self._child_identity(process.pid, plan.operation_id)
                except Exception as failure:
                    code = failure.code if isinstance(failure, Hold) else 'child_identity_unverifiable'
                    return self._retain_released_child(
                        journal, plan, process,
                        str(self.broker.storage.root), code,
                        reasons=('submission_authorization_unresolved:' + broker_cause,),
                        broker_cause=broker_cause,
                        native_effect=held.native_effect,
                    )
            if broker_cause == 'invocation_unresolved':
                try:
                    prior_held = journal.last('held')
                except Exception:
                    if live:
                        return self._retain_released_child(
                            journal, plan, process,
                            str(self.broker.storage.root),
                            'held_journal_unreadable',
                            reasons=('submission_authorization_unresolved:' + broker_cause,),
                            broker_cause=broker_cause,
                            native_effect=held.native_effect,
                        )
                    raise Hold('launch_reconciliation_required',
                               broker_code=_public_invocation_code(held.code),
                               native_effect=_public_invocation_effect(held.native_effect)) from None
                if (isinstance(prior_held, dict)
                        and prior_held.get('phase') == 'authorize'
                        and prior_held.get('code')):
                    broker_cause = prior_held['code']
            held_failure = None
            try:
                journal.append('held', code=held.code,
                               broker_cause=broker_cause,
                               native_effect=held.native_effect,
                               broker_evidence=str(self.broker.storage.root))
            except Exception:
                if not live:
                    raise
                held_failure = 'held_unrecorded'
            if process is None:
                raise Hold('launch_reconciliation_required',
                           broker_code=_public_invocation_code(held.code),
                           native_effect=_public_invocation_effect(held.native_effect)) from None
            if process.returncode is not None:
                # The broker already reaped its blocked or unknown child.
                child = dict(pid=process.pid, state='R', pgid=process.pid,
                             starttime=None, boot_id=None,
                             operation_id=plan.operation_id, reaped_by='broker')
                broker_reasons = ('submission_authorization_unresolved:'
                                  + broker_cause,)
                journal.append('child_exited', child=child,
                               exit=process.returncode, timed_out=False,
                               reasons=list(broker_reasons),
                               broker_cause=broker_cause,
                               native_effect=held.native_effect)
                return self._evaluate(journal, plan, child,
                                      process.returncode,
                                      str(self.broker.storage.root),
                                      broker_reasons,
                                      broker_cause=broker_cause,
                                      native_effect=held.native_effect)
            held_reasons = ('submission_authorization_unresolved:' + broker_cause,)
            if held_failure is not None:
                held_reasons += (held_failure,)
            # Live here: the identity was pinned before any journal access above.
            return self._supervise(journal, plan, identity, process,
                                   str(self.broker.storage.root),
                                   reasons=held_reasons,
                                   wait_timeout=wait_timeout,
                                   broker_cause=broker_cause,
                                   native_effect=held.native_effect)
        try:
            identity = self._child_identity(receipt.process.pid, plan.operation_id)
            journal.append('child_started', child=identity,
                           invocation_digest=receipt.invocation_digest,
                           job_state=jobs.digest(receipt.job_state),
                           broker_evidence=receipt.evidence_directory,
                           gate_runs=runs)
        except Exception as failure:
            # The broker already released this child, so it is still ours to
            # account for: never abandon it unsupervised.
            code = failure.code if isinstance(failure, Hold) else 'child_started_unrecorded'
            return self._retain_released_child(journal, plan, receipt.process,
                                               receipt.evidence_directory, code)

        def record_exit(exit_code, exit_digest, streams):
            attempt = receipt.job_state['attempt']
            self._store_record_exit(
                store, plan.operation_id,
                expected_revision=receipt.job_state['revision'],
                generation=plan.generation, token=plan.token,
                invocation_sha256=receipt.invocation_digest,
                start_receipt_sha256=attempt['receipt_sha256'],
                exit_code=exit_code, exit_digest=exit_digest, streams=streams)

        return self._supervise(journal, plan, identity, receipt.process,
                               receipt.evidence_directory, reasons=(),
                               wait_timeout=wait_timeout, record_exit=record_exit,
                               native_effect='RELEASED')

    @staticmethod
    def _store_record_exit(store, operation_id, *, expected_revision, generation, token,
                           invocation_sha256, start_receipt_sha256, exit_code,
                           exit_digest, streams):
        """The ONE writer of the job store's reaped-exit receipt. ``streams`` is
        ``{name: (bytes, sha256)}`` of the SEALED capture."""
        request = dict(
            operation_id=str(uuid.uuid5(uuid.UUID(operation_id), 'reaped-exit')),
            expected_revision=expected_revision,
            generation=generation, token=token,
            data=dict(dispatch_operation_id=operation_id,
                      invocation_sha256=invocation_sha256,
                      start_receipt_sha256=start_receipt_sha256,
                      child_exit_sha256=exit_digest, exit_code=exit_code,
                      stdout_bytes=streams['stdout'][0], stdout_sha256=streams['stdout'][1],
                      stderr_bytes=streams['stderr'][0], stderr_sha256=streams['stderr'][1]))
        for delay in (*EXIT_STORE_BACKOFF, None):
            try:
                store.change('record_exit', **request)
                return
            except jobs.Hold as held:
                if str(held) != 'store_busy' or delay is None:
                    raise Hold('exit_receipt_unrecorded', store_code='broker_worker_adapter:store_held') from None
                time.sleep(delay)

    def _finish_pending_seal(self, journal, plan, started, exited, store):
        """Finish sealing the SAME exit whose capture could not be read when it was
        reaped (``capture_pending`` holds the stream hashes the supervisor observed
        on the pipes). Returns ``(exited_row, extra_reasons)``.

        - a read that is UNAVAILABLE raises ``evidence_unavailable`` and appends
          nothing: the pending state is retried on the next tick;
        - files that read back EQUAL to the observed hashes are sealed: the exit row
          is re-journaled with the seal (the row every reader takes is the last), and
          the job store's exit receipt is recorded if the original run owed it;
        - a confirmed absence or mismatch leaves the exit unsealed and says why."""
        pending = exited.get('capture_pending')
        if (not isinstance(pending, dict)
                or any(not isinstance(pending.get(name), dict)
                       or type(pending[name].get('bytes')) is not int
                       or not isinstance(pending[name].get('sha256'), str)
                       for name in ('stdout', 'stderr'))):
            return exited, ()
        evidence = Path(str(started.get('broker_evidence') or ''))
        observed = {}
        for name in ('stdout', 'stderr'):
            try:
                observed[name] = _stream_record(evidence / name)
            except OSError as error:
                if _evidence_unavailable(error):
                    raise _unavailable('capture_seal_read') from None
                return exited, ('capture_stream_unavailable',)
        if any(observed[name] != (pending[name]['bytes'], pending[name]['sha256'])
               for name in ('stdout', 'stderr')):
            return exited, ('capture_seal_mismatch',)
        seal = {name: dict(bytes=observed[name][0], sha256=observed[name][1])
                for name in ('stdout', 'stderr')}
        row = {key: value for key, value in exited.items()
               if key not in ('at', 'event', 'capture_pending', 'capture_seal')}
        journal.append('child_exited', capture_seal=seal,
                       sealed_pending_sha256=_sha(jobs._bytes(exited)), **row)
        return journal.last('child_exited'), ()

    def _ensure_exit_receipt(self, store, started, exited, plan):
        """A sealed exit whose run owed the job store its exit receipt (the pending
        marker) records it now, once, when the store lacks it. A store that cannot be
        read is unavailable, never a settled absence."""
        seal = exited.get('capture_seal')
        if (not exited.get('record_exit_pending') or store is None
                or not isinstance(seal, dict)):
            return
        try:
            state = _recover_store_state(store)
        except Exception:
            raise _unavailable('job_store_read') from None
        attempt = state.get('attempt') or {}
        if ('reaped_exit' in attempt or state.get('state') != 'invocation-started'
                or attempt.get('intent_sha256') != started.get('invocation_digest')):
            return
        self._store_record_exit(
            store, plan.operation_id, expected_revision=state['revision'],
            generation=state['generation'], token=attempt['token'],
            invocation_sha256=started['invocation_digest'],
            start_receipt_sha256=attempt['receipt_sha256'],
            exit_code=exited['exit'], exit_digest=_sha(jobs._bytes(exited)),
            streams={name: (seal[name]['bytes'], seal[name]['sha256'])
                     for name in ('stdout', 'stderr')})

    def _broker_record_bound(self, meta, opened, store):
        """True when ``broker.json`` belongs to THIS operation: its invocation digest
        is the digest of the broker's recorded plan (``intent.json``), that plan names
        the operation ids this journal opened with, and (when the job store is given)
        its job and attempt are the store's current ones. Anything else is stale."""
        if not isinstance(meta, dict) or not isinstance(opened, dict):
            return False
        ids, digest = opened.get('operation_ids'), meta.get('invocation_digest')
        if not isinstance(ids, dict) or type(digest) is not str:
            return False
        plan_path = self.broker.storage.root / 'intent.json'
        if _lookup_strict(plan_path) is None:
            return False
        try:
            plan = json.loads(plan_path.read_bytes())
        except ValueError:
            return False
        if (not isinstance(plan, dict) or jobs.digest(plan) != digest
                or plan.get('operation_ids') != ids):
            return False
        if store is not None:
            state = _recover_store_state(store)
            if (plan.get('job_id') != state.get('job_id')
                    or plan.get('attempt_id') != (state.get('attempt') or {}).get('attempt_id')):
                return False
        return True

    def _broker_storage_used(self):
        try:
            names = {p.name for p in self.broker.storage.root.iterdir()}
        except OSError:
            raise Hold('launch_effect_unresolved', probe='storage') from None
        return names - {'.lock'}

    def _child_identity(self, pid, operation_id):
        info = _proc_stat(pid)
        if info is None:
            raise Hold('child_identity_unverifiable', pid=pid)
        return dict(pid=pid, state=info[0], pgid=info[1], starttime=info[2],
                    boot_id=_boot_id(), operation_id=operation_id,
                    reaped_by=None)

    @staticmethod
    def _drain_group(pgid, seconds=10.0):
        """SIGTERM, then SIGKILL, the group until no live member remains.

        Returns 'empty' only when emptiness is observed, 'running' when
        members survive the bound, and 'unknown' when group visibility is
        unreadable. Only 'empty' may finalize anything. The only caller is
        supervision of the child this controller spawned and has not reaped,
        so the leader's pid and the group number are reserved throughout.
        Visibility is read before any signal, so an empty or unknown group is
        never signalled."""
        first = _group_running(pgid)
        if first is False:
            return 'empty'
        if first is None:
            return 'unknown'
        for number in (signal.SIGTERM, signal.SIGKILL):
            try:
                os.killpg(pgid, number)
            except ProcessLookupError:
                return 'empty'
            except PermissionError:
                pass
            stop = time.monotonic() + seconds / 2
            while time.monotonic() < stop:
                running = _group_running(pgid)
                if running is False:
                    return 'empty'
                if running is None:
                    return 'unknown'
                time.sleep(.05)
        return {False: 'empty', True: 'running', None: 'unknown'}[
            _group_running(pgid)]

    def _supervise(self, journal, plan, identity, process, evidence_directory,
                   reasons, wait_timeout, *, record_exit=None,
                   broker_cause=None, native_effect=None):
        """Exclusive bounded waiter; review readiness requires a real exit.

        The child is this controller's own: the Popen object is held and
        the reap has not run, so the child's pid, and with it the group number,
        stays reserved while the child is alive or an unreaped zombie. The
        group is signalled only in that state. Once the child is reaped the
        group is never signalled again, so a recycled number can never take
        a kill. Parent-side pipe capture enforces OUTPUT_CAP combined across
        stdout and stderr.
        """
        timed_out = False
        overflow = False
        capture_error = False
        total_bytes = 0
        selector = None
        stream_files = {}
        stream_digests = {'stdout': hashlib.sha256(), 'stderr': hashlib.sha256()}
        stream_counts = {'stdout': 0, 'stderr': 0}
        stdout_readback_buf = bytearray()
        eof_seen = {}
        _drain_pass_bytes = 262144
        _drain_pass_seconds = 0.02

        def _drain_pipe(pipe, name, *, max_bytes=None, deadline=None):
            nonlocal total_bytes, overflow, capture_error, reasons
            out_file = stream_files[name]
            pass_bytes = 0
            pass_start = time.monotonic()
            while True:
                if deadline is not None and time.monotonic() >= deadline:
                    return 'exhausted', pass_bytes
                if max_bytes is not None and pass_bytes >= max_bytes:
                    return 'exhausted', pass_bytes
                if (max_bytes is None and deadline is None
                        and (pass_bytes >= _drain_pass_bytes
                             or (time.monotonic() - pass_start) >= _drain_pass_seconds)):
                    return 'budget', pass_bytes
                try:
                    chunk = os.read(pipe.fileno(), 65536)
                except BlockingIOError:
                    return 'again', pass_bytes
                except OSError:
                    capture_error = True
                    return 'error', pass_bytes
                if not chunk:
                    eof_seen[name] = True
                    return 'eof', pass_bytes
                pass_bytes += len(chunk)
                if overflow:
                    continue
                remaining = OUTPUT_CAP - total_bytes
                if len(chunk) > remaining:
                    if remaining > 0:
                        part = chunk[:remaining]
                        try:
                            out_file.write(part)
                        except OSError:
                            capture_error = True
                            return 'error', pass_bytes
                        stream_digests[name].update(part)
                        stream_counts[name] += len(part)
                        if name == 'stdout' and len(stdout_readback_buf) <= READBACK_CAP:
                            stdout_readback_buf.extend(part[:READBACK_CAP + 1 - len(stdout_readback_buf)])
                    total_bytes = OUTPUT_CAP + 1
                    overflow = True
                    if 'output_cap_exceeded' not in reasons:
                        reasons = tuple(reasons) + ('output_cap_exceeded',)
                    continue
                try:
                    out_file.write(chunk)
                except OSError:
                    capture_error = True
                    return 'error', pass_bytes
                stream_digests[name].update(chunk)
                stream_counts[name] += len(chunk)
                if name == 'stdout' and len(stdout_readback_buf) <= READBACK_CAP:
                    stdout_readback_buf.extend(chunk[:READBACK_CAP + 1 - len(stdout_readback_buf)])
                total_bytes += len(chunk)

        try:
            try:
                selector = selectors.DefaultSelector()
                for name, pipe in (('stdout', getattr(process, 'stdout', None)),
                                   ('stderr', getattr(process, 'stderr', None))):
                    if pipe is None:
                        continue
                    fd = os.open(
                        str(Path(evidence_directory) / name),
                        os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW,
                        0o600,
                    )
                    stream_files[name] = os.fdopen(fd, 'wb')
                    eof_seen[name] = False
                    os.set_blocking(pipe.fileno(), False)
                    selector.register(pipe, selectors.EVENT_READ, data=name)

                deadline = time.monotonic() + wait_timeout
                while True:
                    if selector.get_map():
                        for key, _ in selector.select(timeout=0.02):
                            status, _ = _drain_pipe(key.fileobj, key.data)
                            if status in ('eof', 'error'):
                                selector.unregister(key.fileobj)
                    # Our own unreaped child reserves its pid and group. Unreadable
                    # procfs is unknown state, never an exit: hold, unreaped.
                    info = _proc_stat(process.pid)
                    if info is None:
                        raise Hold('child_identity_unverifiable', cause='proc_unreadable')
                    if info[2] != identity['starttime']:
                        raise Hold('recorded_child_pid_reused', pid=process.pid)
                    # Only Z is an exit. X is teardown in progress, never a reapable exit.
                    if info[0] == 'Z':
                        break
                    if time.monotonic() >= deadline:
                        timed_out = True
                        reasons = tuple(reasons) + ('supervision_timeout',)
                        break
                    if not selector.get_map():
                        time.sleep(.02)
            except Hold:
                raise
            except Exception:
                capture_error = True
            # Exclusive-waiter check BEFORE any group signal: a child this process
            # no longer waits for cannot anchor the group number.
            _confirm_wait_ownership(process)
            # Drain BEFORE reap: a reaped leader is not descendant convergence,
            # and reaping releases the reservation of the group number.
            drained = self._drain_group(identity['pgid'])
            if drained != 'empty':
                raise Hold('child_identity_unverifiable',
                           cause='unkillable' if drained == 'running'
                           else 'group_unreadable')
            if not capture_error and selector is not None and selector.get_map():
                try:
                    final_deadline = time.monotonic() + FINAL_DRAIN_TIMEOUT
                    final_bytes = 0
                    while selector.get_map():
                        remaining_time = final_deadline - time.monotonic()
                        if remaining_time <= 0 or final_bytes >= FINAL_DRAIN_BYTE_LIMIT:
                            capture_error = True
                            break
                        ready = selector.select(timeout=min(0.02, remaining_time))
                        if not ready:
                            if time.monotonic() >= final_deadline:
                                capture_error = True
                                break
                            continue
                        for key, _ in ready:
                            status, nbytes = _drain_pipe(
                                key.fileobj,
                                key.data,
                                max_bytes=FINAL_DRAIN_BYTE_LIMIT - final_bytes,
                                deadline=final_deadline,
                            )
                            final_bytes += nbytes
                            if status in ('eof', 'error'):
                                selector.unregister(key.fileobj)
                            elif status == 'exhausted':
                                capture_error = True
                                break
                        if capture_error:
                            break
                except Exception:
                    capture_error = True
            synced_streams = bool(stream_files)
            for name in list(stream_files.keys()):
                handle = stream_files.pop(name)
                try:
                    handle.flush()
                    os.fsync(handle.fileno())
                except OSError:
                    capture_error = True
                finally:
                    try:
                        handle.close()
                    except OSError:
                        capture_error = True
            if synced_streams:
                # the capture files' directory entries are durable before any seal
                # over their bytes is journalled
                try:
                    storage._syncdir(str(evidence_directory))
                except OSError:
                    capture_error = True
        finally:
            if selector is not None:
                try:
                    selector.close()
                except Exception:
                    capture_error = True
            for pipe in (getattr(process, 'stdout', None), getattr(process, 'stderr', None)):
                if pipe is not None:
                    try:
                        pipe.close()
                    except OSError:
                        pass
            for handle in list(stream_files.values()):
                try:
                    handle.close()
                except OSError:
                    capture_error = True
        if capture_error or not all(eof_seen.values()):
            if 'capture_incomplete' not in reasons:
                reasons = tuple(reasons) + ('capture_incomplete',)
        captured = {
            name: (stream_counts[name], stream_digests[name].hexdigest())
            for name in ('stdout', 'stderr')
        }
        streams = None
        seal_unavailable = False
        # The seal recorded with this exit is permanent: a transient read error must
        # not freeze "no seal" into the journal, so unavailable reads are retried and,
        # when they stay unavailable, the observed hashes are journaled as a PENDING
        # seal that recovery finishes for this same exit.
        for attempt in range(_SEAL_READ_ATTEMPTS):
            try:
                on_disk = {name: _stream_record(Path(evidence_directory) / name)
                           for name in ('stdout', 'stderr')}
                if all(on_disk[name] == captured[name] for name in ('stdout', 'stderr')):
                    streams = captured
                break
            except OSError as error:
                if not _evidence_unavailable(error):
                    break
                time.sleep(.05 * (attempt + 1))
        else:
            seal_unavailable = True
        capture_pending = None
        if seal_unavailable and not capture_error and all(eof_seen.values()):
            capture_pending = {name: dict(bytes=captured[name][0], sha256=captured[name][1])
                               for name in ('stdout', 'stderr')}
        info = _proc_stat(process.pid)
        if info is None or info[0] != 'Z' or info[2] != identity['starttime']:
            raise Hold('child_identity_unverifiable', cause='leader_not_exited')
        exit_code = _reap_child(process)
        # The sealed capture of this exit: size and sha256 per stream, recorded in
        # the child_exited row so every later readback is verified against it.
        capture_seal = None if streams is None else {
            name: dict(bytes=streams[name][0], sha256=streams[name][1])
            for name in ('stdout', 'stderr')}
        try:
            exit_digest = journal.append('child_exited', child=identity, exit=exit_code,
                                         timed_out=timed_out, reasons=list(reasons),
                                         broker_cause=broker_cause,
                                         native_effect=native_effect,
                                         capture_seal=capture_seal,
                                         **({} if capture_pending is None else dict(
                                             capture_pending=capture_pending,
                                             record_exit_pending=record_exit is not None)))
        except Exception:
            unresolved_path = journal.path.with_suffix('.unresolved.json')
            payload = dict(
                schema=1,
                operation_id=plan.operation_id,
                pid=process.pid,
                child=identity,
                exit_code=exit_code,
                timed_out=timed_out,
                failure='child_exited_append_failed',
                broker_cause=broker_cause,
                native_effect=native_effect,
                reasons=list(reasons) + ['child_exited_append_failed'],
                evidence_directory=str(evidence_directory),
            )
            _write_marker_atomic(unresolved_path, payload)
            raise Hold('exit_receipt_unrecorded', pid=process.pid, exit_code=exit_code) from None
        if capture_pending is not None:
            # the exit is journaled with its observed stream hashes; nothing terminal
            # is appended until recovery reads the capture files and finishes the seal
            raise _unavailable('capture_seal_read')
        if record_exit is not None:
            if streams is None:
                raise Hold('capture_unreadable', pid=process.pid)
            record_exit(exit_code, exit_digest, streams)
        return self._evaluate(journal, plan, identity, exit_code,
                              evidence_directory, reasons,
                              broker_cause=broker_cause,
                              native_effect=native_effect,
                              captured_stdout=bytes(stdout_readback_buf),
                              capture_seal=capture_seal)

    def _retain_released_child(self, journal, plan, process, evidence_directory,
                               failure, *, reasons=(), broker_cause=None,
                               native_effect='UNKNOWN'):
        """Account for a child the broker released when this controller cannot
        complete its identity, journal or hold record.

        Capture pipes are closed undrained (capture_incomplete). Only this
        controller's own unreaped child is signalled: ownership is confirmed
        first, the group is terminated within a bound, and the leader is
        reaped. The lease is never released here: native_effect stays UNKNOWN,
        so the managed runner holds the attempt. If the child cannot be reaped
        within the bound it is not abandoned silently; the hold is raised."""
        for pipe in (getattr(process, 'stdout', None), getattr(process, 'stderr', None)):
            if pipe is not None:
                try:
                    pipe.close()
                except OSError:
                    pass
        info = _proc_stat(process.pid)
        child = dict(pid=process.pid, state=info[0] if info else None, pgid=process.pid,
                     starttime=info[2] if info else None, boot_id=_boot_id(),
                     operation_id=plan.operation_id, reaped_by='controller')
        try:
            _confirm_wait_ownership(process)
            if self._drain_group(process.pid, seconds=RELEASED_CLEANUP_SECONDS) != 'empty':
                raise Hold('child_identity_unverifiable', cause='released_group_unemptied')
            exit_code = _reap_bounded(process, RELEASED_CLEANUP_SECONDS)
        except Hold as cleanup:
            try:
                journal.append('held', code='released_child_retained', phase='cleanup',
                               cause=cleanup.code, pid=process.pid)
            except Exception:
                pass
            raise Hold('released_child_retained', pid=process.pid,
                       cause=cleanup.code) from None
        final_reasons = tuple(reasons) + (failure, 'capture_incomplete')
        try:
            journal.append('child_exited', child=child, exit=exit_code, timed_out=False,
                           reasons=list(final_reasons),
                           broker_cause=broker_cause, native_effect=native_effect)
            return self._evaluate(journal, plan, child, exit_code, evidence_directory,
                                  final_reasons,
                                  broker_cause=broker_cause, native_effect=native_effect)
        except Exception:
            unresolved_path = journal.path.with_suffix('.unresolved.json')
            payload = dict(
                schema=1,
                operation_id=plan.operation_id,
                pid=process.pid,
                exit_code=exit_code,
                failure=failure,
                broker_cause=broker_cause,
                native_effect=native_effect,
                reasons=list(final_reasons),
            )
            _write_marker_atomic(unresolved_path, payload)
            raise Hold('released_child_unresolved', pid=process.pid, cause='broker_worker_adapter:failure') from None

    def _evaluate(self, journal, plan, identity, exit_code, evidence_directory,
                  reasons, *, broker_cause=None, native_effect=None,
                  captured_stdout=None, capture_seal=None, exit_check=None):
        """Every evaluation path, recovery included, reads the readback only
        through _sealed_stdout: bytes verified against the capture seal of the
        recorded exit. An unsealed exit yields no readback at all."""
        reasons = list(reasons)
        warnings = []
        attested = {key: 'UNKNOWN' for key in plan.requested}
        report = None
        decoder_failed = False
        if 'capture_incomplete' not in reasons:
            data = None
            try:
                data = _sealed_stdout(evidence_directory, capture_seal, captured_stdout)
            except OSError as error:
                if _evidence_unavailable(error):
                    # unavailable, not mismatched: append nothing terminal, retry
                    raise _unavailable('capture_read') from None
                report = None
            except Hold as held:
                reasons.append(held.code)
                report = None
            if data is not None:
                sealed_sha = _sha(data)
                prior = journal.last('readback_failed')
                if isinstance(prior, dict) and prior.get('stdout_sha256') == sealed_sha:
                    # The decoder already failed on exactly these sealed bytes:
                    # recovery never re-invokes it.
                    decoder_failed = True
                else:
                    try:
                        report = self.readback(data)
                    except Hold as held:
                        reasons.append(held.code)
                        report = None
                    except OSError as error:
                        if _evidence_unavailable(error):
                            raise _unavailable('readback_read') from None
                        report = None
                    except (Exception, SystemExit):
                        # Any decoder failure, a payload-bearing SystemExit
                        # included, settles to the fixed code below. The
                        # exception is neither logged nor retained.
                        decoder_failed = True
                    if decoder_failed:
                        try:
                            journal.append('readback_failed', stdout_sha256=sealed_sha,
                                           code=READBACK_FAILED)
                        except Exception:
                            pass
        if decoder_failed:
            return self._record_unresolved_outcome(
                journal, plan, child=identity, exit_code=exit_code,
                evidence_directory=str(evidence_directory),
                reasons=tuple(reasons) + (READBACK_FAILED,),
                broker_cause=broker_cause or READBACK_FAILED)
        if type(report) is dict:
            for key, value in report.items():
                if key in attested and type(value) is str:
                    attested[key] = value
        if any(attested[key] == 'UNKNOWN' for key in _IDENTITY_KEYS):
            reasons.append('execution_identity_unattested')
        if attested['effort'] == 'UNKNOWN':
            # An unattested requested dimension is a reason: result_status
            # alone must never read ok over an unverified effort.
            reasons.append('requested_effort_unattested')
        for key in plan.requested:
            if attested[key] != 'UNKNOWN' and attested[key] != plan.requested[key]:
                reasons.append('attested_%s_mismatch' % key)
        if exit_code is None:
            reasons.append('exit_unobserved')
        elif exit_code < 0:
            try:
                reasons.append('child_signal_' + signal.Signals(-exit_code).name)
            except ValueError:
                reasons.append('child_signal_%d' % -exit_code)
        elif exit_code != 0:
            reasons.append('child_exit_%d' % exit_code)
        if not reasons and exit_check is not None:
            # A recovered ok needs the matching durable job-store exit receipt
            # and both sealed streams; anything less settles as unresolved.
            unproven = exit_check()
            if unproven is not None:
                return self._record_unresolved_outcome(
                    journal, plan, child=identity, exit_code=exit_code,
                    evidence_directory=str(evidence_directory),
                    reasons=('child_exited_unresolved', unproven),
                    broker_cause='child_exited_unresolved')
        outcome = dict(requested=plan.requested, attested=attested, child=identity,
                       exit=exit_code,
                       result_status='ok' if not reasons else 'not_accepted',
                       reasons=reasons, warnings=warnings,
                       # Exit evidence exists only past a recorded reaped exit
                       # or a journaled child_exited row; converge paths with
                       # an unobserved exit stay review_ready=False.
                       task_acceptance='PENDING',
                       review_ready=exit_code is not None,
                       evidence_directory=evidence_directory,
                       broker_cause=broker_cause,
                       native_effect=native_effect)
        digest = _append_outcome(journal, outcome)
        return Outcome(operation_id=plan.operation_id,
                       journal_digest=digest,
                       reasons=tuple(reasons), warnings=tuple(warnings),
                       **{key: value for key, value in outcome.items()
                          if key not in ('reasons', 'warnings')})

    def _exit_unproven(self, started, exited, plan, store):
        """None when the recorded exit is proven durable: both captured streams
        match the seal journaled with the exit, and the job store holds the
        matching exit receipt. Otherwise a fixed reason code."""
        seal = exited.get('capture_seal')
        evidence = Path(str(started.get('broker_evidence') or ''))
        if not isinstance(seal, dict):
            return 'capture_seal_missing'
        for name in ('stdout', 'stderr'):
            record = seal.get(name)
            if (not isinstance(record, dict) or type(record.get('bytes')) is not int
                    or not isinstance(record.get('sha256'), str)):
                return 'capture_seal_missing'
            try:
                observed = _stream_record(evidence / name)
            except OSError as error:
                if _evidence_unavailable(error):
                    raise _unavailable('capture_stream_read') from None
                return 'capture_stream_unavailable'
            if observed != (record['bytes'], record['sha256']):
                return 'capture_seal_mismatch'
        if store is None:
            return 'exit_receipt_unverifiable'
        try:
            attempt = _recover_store_state(store).get('attempt') or {}
            receipt = attempt.get('reaped_exit')
        except Exception:
            # A store read that did not complete says nothing about the receipt:
            # only a COMPLETED read that disagrees is a mismatch.
            raise _unavailable('job_store_read') from None
        if not isinstance(receipt, dict):
            return 'exit_receipt_missing'
        expected = dict(
            dispatch_operation_id=plan.operation_id,
            invocation_sha256=started.get('invocation_digest'),
            child_exit_sha256=_sha(jobs._bytes(exited)),
            exit_code=exited.get('exit'),
            stdout_bytes=seal['stdout']['bytes'], stdout_sha256=seal['stdout']['sha256'],
            stderr_bytes=seal['stderr']['bytes'], stderr_sha256=seal['stderr']['sha256'])
        if any(receipt.get(key) != value for key, value in expected.items()):
            return 'exit_receipt_mismatch'
        return None

    def _outcome_from(self, row):
        outcome = dict(row['outcome'])
        outcome['reasons'] = tuple(outcome['reasons'])
        outcome['warnings'] = tuple(outcome['warnings'])
        return Outcome(operation_id=outcome['child']['operation_id'],
                       journal_digest=jobs.digest(row), **outcome)

    def _replay_broker_exit(self, journal, plan, recorded):
        """Reproduce a journaled exit of a child the broker reaped before
        release (no child_started). Nothing is launched or signalled; the
        recorded rejection reasons are kept, and the result is review
        evidence only, never task acceptance."""
        return self._evaluate(journal, plan, recorded['child'], recorded['exit'],
                              str(self.broker.storage.root),
                              tuple(recorded.get('reasons') or ()),
                              broker_cause=recorded.get('broker_cause'),
                              native_effect=recorded.get('native_effect'),
                              capture_seal=recorded.get('capture_seal'))

    def _converge(self, journal, plan, wait_timeout, *, settle_reuse=False,
                  store=None, managed=False):
        """Controller died after child_started: verify identity, converge
        without spawning and WITHOUT SIGNALLING. An unverifiable or reused
        identity refuses. A journaled child_exited row is the recorded exit:
        converge reproduces its outcome instead of discarding it.

        The recorded child is no longer this controller's child, so nothing
        structural reserves its pid or group number, and no descriptor can
        stand in for that reservation. The group is therefore only observed:
        it may empty on its own within the bound and converge with the exit
        unobserved, or the dispatch holds durably with no outcome.

        ``managed`` (a managed controller's recovery, which passes the lease
        authority's state): an exit nobody observed is not a rejected result
        but an UNKNOWN one, so it settles as a durable ``unresolved`` outcome
        (the lease stays STARTING until reconciliation), never ``not_accepted``.
        Unmanaged callers keep the ``not_accepted`` disposition."""
        started = journal.last('child_started')
        identity = started['child']
        if (type(identity) is not dict or type(identity.get('pid')) is not int
                or not _identity_fields_valid(identity)):
            # an empty or malformed boot id, start time or group is an identity
            # ERROR: never "a different boot", never "gone"
            raise Hold('broker_worker_adapter:invalid_child_identity')
        exited = journal.last('child_exited')
        if exited is not None:
            row_reasons = exited.get('reasons')
            if row_reasons is None:
                row_reasons = (['supervision_timeout']
                               if exited.get('timed_out') else [])
            extra_reasons = ()
            if exited.get('capture_pending') is not None and not isinstance(
                    exited.get('capture_seal'), dict):
                exited, extra_reasons = self._finish_pending_seal(
                    journal, plan, started, exited, store)
                row_reasons = list(row_reasons or ()) + list(extra_reasons)
            self._ensure_exit_receipt(store, started, exited, plan)
            return self._evaluate(journal, plan, exited['child'],
                                  exited['exit'], started['broker_evidence'],
                                  tuple(row_reasons),
                                  broker_cause=exited.get('broker_cause'),
                                  native_effect=exited.get('native_effect'),
                                  capture_seal=exited.get('capture_seal'),
                                  exit_check=lambda: self._exit_unproven(
                                      started, exited, plan, store))
        boot = _boot_id()
        if boot is None:
            raise Hold('child_identity_unverifiable', cause='boot_id')
        reasons = ('controller_lost_exit_unobserved',)
        if identity.get('boot_id') is not None and identity['boot_id'] != boot:
            if _proc_stat(identity['pid']) is not None:
                if settle_reuse:
                    # Recovery with no marker: the recorded boot is gone, so the
                    # original child cannot be alive and whoever holds the pid now is
                    # a different process. Its exit was never observed: durable
                    # unresolved outcome (lease STARTING retained), nothing signalled.
                    return self._record_unresolved_outcome(
                        journal, plan,
                        child=dict(identity),
                        exit_code=None,
                        evidence_directory=str(started['broker_evidence']),
                        reasons=('child_exited_unresolved', 'boot_changed',
                                 'recorded_child_boot_mismatch_pid_present'),
                        broker_cause='child_exited_unresolved',
                    )
                raise Hold('recorded_child_boot_mismatch_pid_present',
                           pid=identity['pid'])
            if managed:
                return self._record_unresolved_outcome(
                    journal, plan, child=dict(identity, state='gone'), exit_code=None,
                    evidence_directory=str(started['broker_evidence']),
                    reasons=('child_exited_unresolved',) + reasons + ('boot_changed',),
                    broker_cause='child_exited_unresolved')
            return self._evaluate(journal, plan, dict(identity, state='gone'),
                                  None, started['broker_evidence'],
                                  reasons + ('boot_changed',))
        info = _proc_stat(identity['pid'])
        if info is not None and identity.get('starttime') is None:
            # a present pid with no recorded start time cannot be told from the child
            raise Hold('broker_worker_adapter:invalid_child_identity')
        reused = False
        if info is not None:
            if info[2] != identity['starttime']:
                if not settle_reuse:
                    raise Hold('recorded_child_pid_reused', pid=identity['pid'])
                # Recovery with no marker: the live holder of the recorded pid is not the
                # recorded child (start time differs). The pid says nothing about the
                # ORIGINAL group, whose members may still run: settle (durably
                # unresolved, lease STARTING retained, nothing signalled) only once that
                # group is gone. A new holder LEADING a group numbered like the recorded
                # one proves it gone: Linux never reuses a number in use as a pgid.
                reused = True
                if info[1] == identity['pid'] == identity.get('pgid'):
                    return self._record_unresolved_outcome(
                        journal, plan,
                        child=dict(identity),
                        exit_code=None,
                        evidence_directory=str(started['broker_evidence']),
                        reasons=('child_exited_unresolved', 'recorded_child_pid_reused'),
                        broker_cause='child_exited_unresolved',
                    )
            elif info[1] != identity['pgid']:
                raise Hold('recorded_child_group_mismatch', pid=identity['pid'])
        if identity.get('pgid') is None:
            # without the recorded group a group scan would read as "empty": an
            # identity error, never a settled exit
            raise Hold('broker_worker_adapter:invalid_child_identity')
        deadline = time.monotonic() + wait_timeout
        while True:
            # Read-only observation. Unknown visibility is not an empty group.
            running = _group_running(identity['pgid'])
            if running is None:
                raise Hold('child_identity_unverifiable', cause='group_unreadable')
            if running is False:
                if reused:
                    return self._record_unresolved_outcome(
                        journal, plan,
                        child=dict(identity),
                        exit_code=None,
                        evidence_directory=str(started['broker_evidence']),
                        reasons=('child_exited_unresolved', 'recorded_child_pid_reused'),
                        broker_cause='child_exited_unresolved',
                    )
                if managed:
                    return self._record_unresolved_outcome(
                        journal, plan, child=dict(identity, state='gone'), exit_code=None,
                        evidence_directory=str(started['broker_evidence']),
                        reasons=('child_exited_unresolved',) + reasons,
                        broker_cause='child_exited_unresolved')
                return self._evaluate(journal, plan, dict(identity, state='gone'),
                                      None, started['broker_evidence'], reasons)
            if time.monotonic() >= deadline:
                break
            time.sleep(.05)
        # Members survive the bound. Nothing is signalled, and nothing is
        # journaled as an outcome: the durable hold is the only record.
        leader_present = _proc_stat(identity['pid']) is not None
        journal.append('held', code='recovery_hold', phase='recover',
                       reason=NONCHILD_HOLD_REASON, child=identity,
                       leader_present=leader_present)
        raise Hold('recovery_hold', reason=NONCHILD_HOLD_REASON,
                   leader_present=leader_present, pgid=identity['pgid'])

    def _record_unresolved_outcome(self, journal, plan, *, child, exit_code,
                                 evidence_directory, reasons, broker_cause):
        outcome = dict(
            requested=plan.requested,
            attested={key: 'UNKNOWN' for key in plan.requested},
            child=child,
            exit=exit_code,
            result_status='unresolved',
            reasons=list(reasons),
            warnings=[],
            task_acceptance='PENDING',
            review_ready=False,
            evidence_directory=str(evidence_directory),
            broker_cause=broker_cause,
            native_effect='UNKNOWN',
        )
        digest = _append_outcome(journal, outcome)
        return Outcome(
            operation_id=plan.operation_id,
            journal_digest=digest,
            reasons=tuple(outcome['reasons']),
            warnings=(),
            **{k: v for k, v in outcome.items() if k not in ('reasons', 'warnings')},
        )

    def recover(self, operation_id, *, wait_timeout=900, store=None,
                authority_state=None):
        """Re-entry after controller loss for a started dispatch; never spawns.

        A finished operation replays its recorded outcome. An ambiguous
        launch (opened, no child_started, broker storage in use) settles to a
        durable unresolved disposition when broker.json exists, or holds if
        pre-intent. Recovery never signals: a live group that does not empty
        within the bound holds with a durable record.

        ``authority_state`` is the lease authority's state for this attempt as
        a managed caller read it (``absent``, ``reserved``, ``cancelled``,
        ``starting`` or ``expired``); None keeps the unmanaged behaviour. With
        it, a cut between the grant and ``child_started`` is classified:

        - a CONFIRMED PRE-GRANT CUT raises ``Hold('pre_grant_cut')`` and writes
          nothing: the barrier executes only after the grant byte, which the
          controller writes only after the authority committed STARTING, so a
          lease that never left RESERVED (absent, reserved, cancelled) proves
          no grant. Nothing else does: a missing ``broker.json`` beside a
          STARTING or EXPIRED lease is ambiguous (another broker root), not a
          pre-grant proof;
        - a LIVE CHILD (the broker identity in ``broker.json`` still names a
          running process with the same start token) raises
          ``Hold('launch_child_live')``: nothing terminal is recorded while the
          original process may still be running;
        - otherwise the launch is AMBIGUOUS and settles to a durable unresolved
          outcome. An unreadable ``broker.json`` is an error, never absence."""
        self._check_uuid(operation_id)
        lock = self._op_lock(operation_id)
        try:
            journal = Journal(self._op_dir(operation_id) / 'journal.jsonl')
            journal.repair_trailing_partial()
            rows = journal.read()
            if not rows or rows[0]['event'] != 'opened':
                raise Hold('unknown_operation', operation='broker_worker_adapter:redacted_operation')
            finished = journal.last('outcome')
            if finished is not None:
                journal.append('replay', outcome_digest=jobs.digest(finished))
                return self._outcome_from(finished)
            plan = _Plan(operation_id, 0, '', 0, (), {}, '', '',
                         dict(rows[0]['requested']), rows[0]['fingerprint'])
            unresolved_path = journal.path.with_suffix('.unresolved.json')
            if _present_strict(unresolved_path):
                try:
                    unresolved = json.loads(unresolved_path.read_bytes())
                except ValueError:
                    unresolved = None      # torn or corrupt content (a read ERROR raises)
                if not isinstance(unresolved, dict):
                    # Present but partial or corrupt: a completed effect is settled
                    # as unresolved (lease STARTING retained), never a parse failure.
                    return self._record_unresolved_outcome(
                        journal, plan,
                        child=dict(operation_id=operation_id),
                        exit_code=None,
                        evidence_directory=str(self.broker.storage.root),
                        reasons=('child_exited_unresolved', 'unresolved_marker_incomplete'),
                        broker_cause='child_exited_unresolved',
                    )
                if unresolved.get('operation_id') == operation_id:
                    return self._record_unresolved_outcome(
                        journal, plan,
                        child=unresolved.get('child') or dict(operation_id=operation_id, pid=unresolved.get('pid')),
                        exit_code=unresolved.get('exit_code'),
                        evidence_directory=unresolved.get('evidence_directory') or str(self.broker.storage.root),
                        reasons=tuple(unresolved.get('reasons') or ('child_exited_unresolved',)),
                        broker_cause=unresolved.get('broker_cause') or unresolved.get('failure') or 'child_exited_unresolved',
                    )
            started_row = journal.last('child_started')
            if started_row is not None and journal.last('child_exited') is None:
                # A crash between the temp marker's creation and its rename leaves only
                # the temp file: the exit receipt was being recorded and was never
                # settled. It is a durable unresolved outcome (lease STARTING retained),
                # bound to the child identity the journal recorded at start (pid,
                # starttime, boot), never to a live process that merely holds the pid.
                # strict listing: glob would read a directory error as "no temps"
                temps = [journal.path.parent / name
                         for name in sorted(os.listdir(journal.path.parent))
                         if _unresolved_marker_temp(unresolved_path.name, name)]
                if temps:
                    recorded_child = started_row.get('child')
                    child = (dict(recorded_child) if isinstance(recorded_child, dict)
                             else dict(operation_id=operation_id))
                    outcome = self._record_unresolved_outcome(
                        journal, plan,
                        child=child,
                        exit_code=None,
                        evidence_directory=str(started_row.get('broker_evidence')
                                               or self.broker.storage.root),
                        reasons=('child_exited_unresolved', 'unresolved_marker_incomplete'),
                        broker_cause='child_exited_unresolved',
                    )
                    for temp in temps:
                        _discard(temp)
                    return outcome
            if started_row is None:
                recorded = journal.last('child_exited')
                if recorded is not None:
                    return self._replay_broker_exit(journal, plan, recorded)
                if authority_state in ('absent', 'reserved', 'cancelled'):
                    raise Hold('pre_grant_cut', operation='broker_worker_adapter:redacted_operation')
                broker_json = self.broker.storage.root / 'broker.json'
                # NOT a pre-grant proof: with the lease past RESERVED, a missing
                # broker record may only mean another broker root; the grant byte
                # may have been written. It falls through to the ambiguous holds.
                broker_info = _lookup_strict(broker_json)
                if broker_info is not None and stat.S_ISREG(broker_info.st_mode):
                    child = dict(operation_id=operation_id)
                    meta = None
                    try:
                        meta = json.loads(broker_json.read_bytes())
                    except ValueError:
                        meta = None          # torn or corrupt content: identity unknown
                    if isinstance(meta, dict):
                        if 'broker_pid' in meta:
                            child['pid'] = meta['broker_pid']
                        if 'process_start_token' in meta:
                            child['starttime'] = meta['process_start_token']
                        for key in ('boot_id', 'process_group'):
                            if key in meta:
                                child[key] = meta[key]
                    if authority_state is not None:
                        # the record decides liveness only once it is proven to be THIS
                        # launch's: identity fields well formed (else unverifiable),
                        # then its invocation digest joined to this operation
                        if not _identity_fields_valid(dict(
                                child, pgid=child.get('process_group', child.get('pid')))) \
                                or child.get('starttime') is None:
                            raise Hold('launch_identity_unverifiable')
                        if not self._broker_record_bound(meta, rows[0], store):
                            raise Hold('broker_record_stale',
                                       operation='broker_worker_adapter:redacted_operation')
                    if (authority_state is not None
                            and _launch_liveness(child) == 'running'):
                        raise Hold('launch_child_live', operation='broker_worker_adapter:redacted_operation')
                    return self._record_unresolved_outcome(
                        journal, plan,
                        child=child,
                        exit_code=None,
                        evidence_directory=str(self.broker.storage.root),
                        reasons=('launch_effect_unresolved',),
                        broker_cause='launch_effect_unresolved',
                    )
                if self._broker_storage_used():
                    raise Hold('launch_effect_unresolved', operation='broker_worker_adapter:redacted_operation')
                raise Hold('unknown_operation', operation='broker_worker_adapter:redacted_operation',
                           cause='no_child_started')
            return self._converge(journal, plan, wait_timeout, settle_reuse=True,
                                  managed=authority_state is not None,
                                  store=store)
        except Hold:
            raise
        except (OSError, ValueError, TypeError, KeyError, AttributeError,
                RuntimeError) as error:
            raise Hold('recover_unresolved', error='broker_worker_adapter:failure') from None
        finally:
            os.close(lock)


def _lookup_strict(path):
    """lstat of the exact path; None ONLY for ENOENT/ENOTDIR, any other error raises."""
    try:
        return os.lstat(str(path))
    except OSError as exc:
        if exc.errno in (errno.ENOENT, errno.ENOTDIR):
            return None
        raise


def _present_strict(path):
    return _lookup_strict(path) is not None


_BOOT_ID_RE = re.compile(r"[A-Za-z0-9-]{1,64}")


def _identity_fields_valid(child):
    """Every recorded identity field that is present has its format: pid and group
    positive ints, start time a decimal string, boot id a bounded token. An empty or
    malformed field is never read as "different boot" or "gone": it is invalid."""
    pid, pgid = child.get('pid'), child.get('pgid', child.get('process_group'))
    token, boot = child.get('starttime'), child.get('boot_id')
    return (type(pid) is int and pid > 0
            and (pgid is None or (type(pgid) is int and pgid > 0))
            and (token is None or (type(token) is str and token.isdigit()))
            and (boot is None or (type(boot) is str and _BOOT_ID_RE.fullmatch(boot) is not None)))


def _launch_liveness(child):
    """Classify the ORIGINAL launch recorded in ``broker.json`` before the grant:
    ``'running'`` or ``'gone'``; unknown visibility raises (never "gone").

    A process is identified by (boot, process group, pid, start time), never by a
    pid alone. A zombie or a reaped leader performs no work, so the leader counts as
    running only while it is not a zombie and still carries its start time. The
    launch is gone once (a) the recorded boot ended, or (b) no non-zombie member of
    the ORIGINAL group remains. A different process holding the recorded pid as the
    leader of its own group proves (b): Linux never reuses a number still in use as
    a process-group id. A legacy record without ``process_group`` falls back to the
    pid, because the barrier always runs in its own session (pgid == pid)."""
    pid, token = child.get('pid'), child.get('starttime')
    pgid = child.get('process_group', pid)
    if (not _identity_fields_valid(child) or token is None
            or type(pgid) is not int or pgid <= 0):
        # A missing or corrupt pre-start identity proves nothing about the launch:
        # it is an unresolved HOLD, never "gone".
        raise Hold('launch_identity_unverifiable')
    recorded_boot = child.get('boot_id')
    if recorded_boot is not None:
        boot = _boot_id()
        if boot is None:
            raise Hold('child_identity_unverifiable', cause='boot_id')
        if boot != recorded_boot:
            return 'gone'
    info = _proc_stat(pid)
    if info is not None and str(info[2]) == str(token):
        if info[0] not in ('Z', 'X', 'x'):
            return 'running'                 # the original leader is still executing
    elif info is not None and info[1] == pid == pgid:
        return 'gone'                        # pid reused by a NEW group leader
    running = _group_running(pgid)
    if running is None:
        raise Hold('child_identity_unverifiable', cause='group_unreadable')
    return 'running' if running else 'gone'
