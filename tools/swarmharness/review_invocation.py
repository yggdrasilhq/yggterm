"""Local Linux start barrier for an already admitted/staged review attempt.

This is a mechanism, not an execution policy. A trusted controller must supply
a bounded LOCAL authorization verifier binding the entire plan and current job
state, including policy/account/quota/budget/privacy/memory preconditions.
Missing/unknown verification holds. No worker JSON may supply that verifier.
It cannot call models or network. No credential values are persisted here.

Qualified local disk, trusted interpreter/dependencies, cooperative same-UID
root lifecycle and exclusive child waiting are required. This is not worker
confinement, native-session attestation, verdict intake or task completion.
The caller owns deadline/output supervision and qualified cancellation AFTER
release. Output can grow after return; do not deploy without that supervisor.

One root belongs to one immutable invocation. Every retry after a plan exists
HOLDs for reconciliation, even if no process-start receipt was written. There
is no automated replay/recovery/succession. Process handles on post-release
holds are retained; absence of a receipt NEVER authorizes another launch.
"""
from contextlib import contextmanager
from dataclasses import dataclass
import fcntl
import json
import math
import os
import secrets
from pathlib import Path
import signal
import stat
import subprocess
import sys
import threading
import time

from . import review_jobs as jobs

_CRITICAL_SIGNALS = tuple(
    sig for sig in (
        getattr(signal, "SIGINT", None),
        getattr(signal, "SIGTERM", None),
        getattr(signal, "SIGHUP", None),
        getattr(signal, "SIGQUIT", None),
    )
    if sig is not None
)


@contextmanager
def _mask_signals():
    """Block async termination/interrupt signals across critical settlement/cleanup
    sections on the main thread; no-op off the main thread (R2)."""
    if threading.current_thread() is not threading.main_thread() or not _CRITICAL_SIGNALS:
        yield
        return
    previous = signal.pthread_sigmask(signal.SIG_BLOCK, _CRITICAL_SIGNALS)
    try:
        yield
    finally:
        signal.pthread_sigmask(signal.SIG_SETMASK, previous)
from . import review_snapshot as storage
from .auth_run_admission import AdmissionController
from . import auth_run_lease as _lease_clock
from .auth_run_lease import SUSPEND_CLOCK_SOURCE, StartRefused
from .review_stage import PROTOCOL


class Hold(Exception):
    def __init__(self, code, child_token=None, released=False):
        self.code = code
        self.child_token = child_token
        self.native_effect = 'UNKNOWN' if released else 'NOT_RELEASED'
        self.no_retry_authorized = True
        super().__init__(code)


_PENDING_CHILDREN: dict[str, subprocess.Popen] = {}
_PENDING_CHILD_OWNERS: dict[str, int] = {}
_PENDING_CHILDREN_LOCK = threading.Lock()

# Only locally defined hold codes may cross the launch boundary. In particular,
# an injected authorization callback can itself raise Hold with arbitrary text.
_LAUNCH_HOLD_CODES = frozenset({
    'authorization_unverified', 'barrier_release_unresolved',
    'claim_or_stop_mismatch', 'environment_bound', 'environment_transfer_unresolved',
    'grant_receipt_time_unverifiable', 'incompatible_authority_clock', 'input_bound', 'input_changed',
    'input_inside_worker_workspace', 'input_not_immutable', 'invalid_activation_deadline',
    'invalid_executable', 'invalid_launch_input', 'invalid_managed_admission',
    'invalid_working_directory', 'invocation_intent_requires_reconciliation',
    'invocation_requires_reconciliation', 'job_storage_inside_worker_workspace',
    'managed_admission_binding_mismatch', 'managed_admission_held',
    'process_identity_unverifiable', 'working_directory_changed',
    'managed_prepare_unresolved', 'managed_release_held', 'operation_identity_reuse',
    'start_receipt_requires_reconciliation', 'submission_authorization_requires_reconciliation',
})


def _register_pending_child(process):
    if process is None:
        return None
    with _PENDING_CHILDREN_LOCK:
        token = secrets.token_hex(16)
        while token in _PENDING_CHILDREN:
            token = secrets.token_hex(16)
        _PENDING_CHILDREN[token] = process
        _PENDING_CHILD_OWNERS[token] = threading.get_ident()
        return token


def claim_pending_child(token):
    with _PENDING_CHILDREN_LOCK:
        try:
            process = _PENDING_CHILDREN.pop(token)
        except (KeyError, TypeError):
            raise Hold('pending_child_missing') from None
        _PENDING_CHILD_OWNERS.pop(token)
        return process


def reap_unclaimed_children(*, current_thread_only=False):
    """Reap pending handles; dispatch cleanup only touches its own thread."""
    owner = threading.get_ident()
    with _PENDING_CHILDREN_LOCK:
        tokens = [token for token in _PENDING_CHILDREN
                  if not current_thread_only or _PENDING_CHILD_OWNERS[token] == owner]
        children = [(token, _PENDING_CHILDREN.pop(token), _PENDING_CHILD_OWNERS.pop(token))
                    for token in tokens]
    failed = []
    for token, process, child_owner in children:
        try:
            if process.poll() is None:
                try:
                    process.kill()
                except ProcessLookupError:
                    pass
            process.wait(timeout=2)
            for stream in (process.stdout, process.stderr):
                if stream is not None:
                    stream.close()
        except (OSError, subprocess.TimeoutExpired):
            failed.append((token, process, child_owner))
    if failed:
        with _PENDING_CHILDREN_LOCK:
            for token, process, child_owner in failed:
                _PENDING_CHILDREN[token] = process
                _PENDING_CHILD_OWNERS[token] = child_owner
        raise Hold('pending_child_reap_unresolved')


@dataclass(frozen=True)
class Receipt:
    process: subprocess.Popen
    invocation_digest: str
    job_state: dict
    evidence_directory: str
    native_session_identity: str = 'UNVERIFIED'
    task_acceptance: str = 'PENDING'


# Combined stdout + stderr byte budget enforced by the supervisor over pipes.
OUTPUT_CAP = 1024 * 1024

# Native exec requires the exact grant sequence plus EOF. For a managed
# run, receipt of P alone cannot start the child even if cleanup closes the writer.
# The managed release is 'G' + a 12-digit activation deadline epoch; the barrier
# refuses at EOF acceptance if that deadline has been reached.
_GRANT_DEADLINE_DIGITS = 12
_GRANT_LIFETIME_DIGITS = 12
_GRANT_MONO_DIGITS = 16
_CLOCK_SKEW_MARGIN_MS = 500
_CLOCK_SKEW_MARGIN_S = _CLOCK_SKEW_MARGIN_MS / 1000.0
# The barrier closes EVERY inherited descriptor above 2 before exec (the bound
# working-directory descriptor included); the one allowlisted descriptor is the
# executable's own, close-on-exec unless the file is an interpreter (#!) script,
# whose interpreter re-opens /proc/self/fd/N (judged from the same inode's bytes).
_BARRIER = SUSPEND_CLOCK_SOURCE + '''import os,sys,json
def grant_lifetime_left(remaining_ms,receipt_mono_ms):
 try:now_ms=int(suspend_inclusive_seconds()*1000)
 except Exception:return False
 elapsed_ms=now_ms-receipt_mono_ms
 return elapsed_ms>=0 and elapsed_ms+500<remaining_ms
fd=int(sys.argv[1])
expected=sys.argv[4].encode()
grant=b''
while True:
 part=os.read(fd,64)
 if not part:break
 grant+=part
 if len(grant)>len(expected)+48:os._exit(125)
os.close(fd)
if grant[:len(expected)]!=expected:os._exit(125)
tail=grant[len(expected):]
if expected==b'PG':
 parts=tail.split(b':')
 if len(parts)!=3 or len(parts[0])!=12 or len(parts[1])!=12 or len(parts[2])!=16 or not all(p.isdigit() for p in parts):os._exit(125)
 deadline_s,remaining_ms,receipt_mono_ms=int(parts[0]),int(parts[1]),int(parts[2])
 if not grant_lifetime_left(remaining_ms,receipt_mono_ms):os._exit(125)
elif tail:os._exit(125)
environment_fd=int(sys.argv[2])
environment=json.loads(os.read(environment_fd,262145))
os.close(environment_fd)
exec_fd=int(sys.argv[3])
for name in os.listdir('/proc/self/fd'):
 n=int(name)
 if n>2 and n!=exec_fd:
  try:os.close(n)
  except OSError:pass
try:
 rfd=os.open('/proc/self/fd/%d'%exec_fd,os.O_RDONLY|os.O_CLOEXEC);head=os.read(rfd,2);os.close(rfd)
except OSError:head=b''
os.set_inheritable(exec_fd,head==b'#!')
if expected==b'PG' and not grant_lifetime_left(remaining_ms,receipt_mono_ms):os._exit(125)
os.execve('/proc/self/fd/%d'%exec_fd,sys.argv[5:],environment)
'''


def _read_monotonic() -> float:
    """Read the controller's grant clock: the SAME suspend-inclusive clock the
    barrier child reads (``auth_run_lease.suspend_inclusive_seconds``; gate 8,
    item 8). CLOCK_MONOTONIC would stop during suspend and let a resumed
    controller consume a grant whose authority deadline passed while it slept.
    Holds with a fixed reason when no such clock exists."""
    try:
        val = _lease_clock.suspend_inclusive_seconds()
    except Exception:
        raise Hold('grant_receipt_time_unverifiable') from None
    if type(val) not in (int, float) or not math.isfinite(val) or val < 0:
        raise Hold('grant_receipt_time_unverifiable')
    return float(val)


def _grant_deadline(lease, *, remaining_ms: int, receipt_monotonic: float):
    """The activation deadline and monotonic lifetime bound the barrier enforces at grant acceptance.

    Mirrors LeaseStore.guard_start: the earlier of the lease and activation
    deadlines (for audit/display only), plus the authority-computed remaining_ms
    at issue and controller's monotonic receipt timestamp so controller wall-clock
    skew or backward steps cannot extend or prematurely refuse the grant."""
    deadline = lease.valid_until
    if lease.activation_valid_until is not None:
        deadline = min(deadline, lease.activation_valid_until)
    if (type(deadline) is not int or deadline <= 0
            or deadline >= 10 ** _GRANT_DEADLINE_DIGITS):
        raise Hold('invalid_activation_deadline')
    receipt_mono_ms = int(receipt_monotonic * 1000)
    if (type(remaining_ms) is not int
            or remaining_ms <= _CLOCK_SKEW_MARGIN_MS
            or remaining_ms >= 10 ** _GRANT_LIFETIME_DIGITS):
        raise Hold('managed_release_held')
    if receipt_mono_ms < 0 or receipt_mono_ms >= 10 ** _GRANT_MONO_DIGITS:
        raise Hold('grant_receipt_time_unverifiable')
    return ('%0*d:%0*d:%0*d' % (
        _GRANT_DEADLINE_DIGITS, deadline,
        _GRANT_LIFETIME_DIGITS, remaining_ms,
        _GRANT_MONO_DIGITS, receipt_mono_ms,
    )).encode()


class Broker:
    def __init__(self, root, *, worker_workspace, qualified_local=False):
        if (sys.platform != 'linux' or not hasattr(os, 'pidfd_open')
                or not hasattr(os, 'memfd_create') or not hasattr(os, 'MFD_ALLOW_SEALING')
                or not all(hasattr(fcntl,n) for n in ('F_ADD_SEALS','F_SEAL_SEAL','F_SEAL_GROW','F_SEAL_SHRINK','F_SEAL_WRITE'))
                or not hasattr(signal, 'pidfd_send_signal')):
            raise Hold('unsupported_process_identity')
        self.storage = storage.Store(root, qualified_local=qualified_local)
        self.workspace = Path(worker_workspace).resolve(strict=True)
        if self.storage.root == self.workspace or self.workspace in self.storage.root.parents:
            raise Hold('invocation_storage_inside_worker_workspace')

    def _checkpoint(self, phase):
        """Deterministic local crash/ordering controls; production does nothing."""

    def launch(self, store, *, expected_revision, token, generation, operation_ids,
               command, environment, cwd, stdin_path, authorize,
               admission=None, admission_packet=None, activation_evidence=None,
               pipe_capture=False, lease_job_id=None):
        """operation_ids has immutable intent/authorize/start UUIDs.

        authorize(plan, current_state) must return the boolean True, before any
        broker and again immediately before store authorization. It is a local
        trusted adapter, not policy implemented here. Command/env are frozen;
        no shell, model prompt or credentials are put in metadata. stdin must
        be an owned private regular immutable input artifact <=1 MiB outside
        the worker workspace. The opened FD pins ordinary atomic replacement.
        A managed caller supplies both the controller and its reserved packet,
        already qualified for the native command and execution binding.
        """
        process = None
        released = False
        read_fd = write_fd = pidfd = input_fd = environment_fd = exec_fd = cwd_fd = None
        try:
            if (admission is None) != (admission_packet is None) or (
                admission is not None and not isinstance(admission, AdmissionController)
            ):
                raise Hold('invalid_managed_admission')
            if admission is not None and not (
                    getattr(admission, 'clock_is_wall', False)
                    and getattr(admission, 'lifetime_clock_is_boot', False)):
                # the admission's evidence clock is the wall clock, but a grant's
                # LIFETIME must be judged on the authority's boot-time clock (item 6)
                raise Hold('incompatible_authority_clock')
            if (not callable(authorize) or type(command) not in (list, tuple)
                    or not command or any(type(x) is not str or '\0' in x for x in command)
                    or not Path(command[0]).is_absolute() or type(environment) is not dict
                    or any(type(k) is not str or type(v) is not str or '\0' in k+v
                           for k, v in environment.items())
                    or sum(len(k)+len(v) for k,v in environment.items()) > 256*1024
                    or type(expected_revision) is not int or type(generation) is not int):
                raise Hold('invalid_launch_input')
            command, environment = tuple(command), dict(environment)
            environment_bytes=jobs._bytes(environment)
            if len(environment_bytes)>256*1024:
                raise Hold('environment_bound')
            ids = json.loads(jobs._bytes(operation_ids))
            jobs._keys(ids, 'intent authorize start')
            for value in ids.values():
                jobs._uuid(value)
            if len(set(ids.values())) != 3:
                raise Hold('operation_identity_reuse')
            # The working directory is bound ONCE, by descriptor: resolved, opened
            # O_DIRECTORY|O_NOFOLLOW (no symlink on the final component), and its
            # (dev, ino) taken from that descriptor. The child enters THAT descriptor
            # (cwd=/proc/self/fd/N via pass_fds), never the path again, and its
            # /proc/<pid>/cwd is checked against the same identity before any grant.
            directory = Path(cwd).resolve(strict=True)
            try:
                cwd_fd = os.open(directory, os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW
                                 | os.O_CLOEXEC)
            except OSError:
                raise Hold('invalid_working_directory') from None
            info = os.fstat(cwd_fd)
            if not stat.S_ISDIR(info.st_mode):
                raise Hold('invalid_working_directory')
            source = Path(stdin_path).resolve(strict=True)
            if source == self.workspace or self.workspace in source.parents:
                raise Hold('input_inside_worker_workspace')
            payload, mode = storage._read(source, 1024 * 1024)
            if mode != 0o400:
                raise Hold('input_not_immutable')
            input_fd = os.open(source, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            opened = os.fstat(input_fd)
            if (not stat.S_ISREG(opened.st_mode) or opened.st_uid != os.getuid()
                    or opened.st_nlink != 1 or stat.S_IMODE(opened.st_mode) != 0o400
                    or opened.st_size != len(payload)
                    or storage._sha(os.read(input_fd, len(payload)+1)) != storage._sha(payload)):
                raise Hold('input_changed')
            os.lseek(input_fd, 0, os.SEEK_SET)
            try:
                exec_fd = os.open(command[0], os.O_PATH | os.O_CLOEXEC)
            except OSError:
                raise Hold('invalid_executable') from None
            exec_stat = os.fstat(exec_fd)
            if not stat.S_ISREG(exec_stat.st_mode) or not os.access(f'/proc/self/fd/{exec_fd}', os.X_OK):
                raise Hold('invalid_executable')
            exec_identity = (exec_stat.st_dev, exec_stat.st_ino, exec_stat.st_size, exec_stat.st_mtime_ns)
            state = store.get().state
            job_root = Path(store.root).resolve(strict=True)
            if job_root == self.workspace or self.workspace in job_root.parents:
                raise Hold('job_storage_inside_worker_workspace')
            if (state['envelope']['protocol'] != PROTOCOL
                    or state['state'] != 'staged' or state['stopped'] or state['unresolved']
                    or state['revision'] != expected_revision or state['generation'] != generation
                    or state['attempt']['token'] != token):
                raise Hold('claim_or_stop_mismatch')
            plan = dict(schema=1, job_id=state['job_id'], admission_digest=state['envelope']['admission_digest'],
                attempt_id=state['attempt']['attempt_id'], local_subject_digest=state['attempt']['local_subject_digest'],
                expected_revision=expected_revision, token=token, generation=generation,
                operation_ids=ids, command_digest=jobs.digest(command), environment_digest=jobs.digest(environment),
                executable=[command[0], *exec_identity],
                cwd=[str(directory), info.st_dev, info.st_ino], stdin_digest=storage._sha(payload))
            if len(jobs._bytes(plan)) > 8192 or sum(len(x) for x in command) > 65536:
                raise Hold('input_bound')
            digest = jobs.digest(plan)
            if authorize(json.loads(jobs._bytes(plan)), json.loads(jobs._bytes(state))) is not True:
                raise Hold('authorization_unverified')
            with self.storage._lock():
                root = self.storage.root
                if {p.name for p in root.iterdir()} - {'.lock'}:
                    raise Hold('invocation_requires_reconciliation')
                storage._write(root/'intent.json', jobs._bytes(plan))
                storage._syncdir(root)
                self._checkpoint('before_intent')
                intent = store.change('intent', operation_id=ids['intent'], expected_revision=expected_revision,
                    token=token, generation=generation, data=dict(intent_sha256=digest))
                if intent.reconciled:
                    raise Hold('invocation_intent_requires_reconciliation')
                current = intent.state
                self._checkpoint('after_intent')
                environment_fd=os.memfd_create('ygg-review-command-env',os.MFD_CLOEXEC|os.MFD_ALLOW_SEALING)
                if os.write(environment_fd,environment_bytes)!=len(environment_bytes):
                    raise Hold('environment_transfer_unresolved')
                os.lseek(environment_fd,0,os.SEEK_SET)
                fcntl.fcntl(environment_fd,fcntl.F_ADD_SEALS,
                    fcntl.F_SEAL_SEAL|fcntl.F_SEAL_GROW|fcntl.F_SEAL_SHRINK|fcntl.F_SEAL_WRITE)
                read_fd, write_fd = os.pipe2(os.O_CLOEXEC)
                barrier_cmd = [
                    sys.executable, '-I', '-c', _BARRIER,
                    str(read_fd), str(environment_fd), str(exec_fd),
                    'PG' if admission is not None else 'G', *command,
                ]
                if pipe_capture:
                    for stream_name in ('stdout', 'stderr'):
                        with (root / stream_name).open('xb'):
                            os.chmod(root / stream_name, 0o600)
                    process = subprocess.Popen(
                        barrier_cmd,
                        env=dict(PATH='/usr/bin:/bin', LC_ALL='C'), cwd=f'/proc/self/fd/{cwd_fd}',
                        stdin=input_fd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                        pass_fds=(read_fd, environment_fd, exec_fd, cwd_fd), start_new_session=True,
                    )
                else:
                    with (root/'stdout').open('xb') as out, (root/'stderr').open('xb') as err:
                        os.chmod(root/'stdout', 0o600)
                        os.chmod(root/'stderr', 0o600)
                        process = subprocess.Popen(
                            barrier_cmd,
                            env=dict(PATH='/usr/bin:/bin', LC_ALL='C'), cwd=f'/proc/self/fd/{cwd_fd}',
                            stdin=input_fd, stdout=out, stderr=err,
                            pass_fds=(read_fd, environment_fd, exec_fd, cwd_fd), start_new_session=True,
                        )
                os.close(read_fd)
                read_fd = None
                os.close(exec_fd)
                exec_fd = None
                pidfd = os.pidfd_open(process.pid)
                # the directory the child ACTUALLY entered is the bound one
                entered = os.stat(f'/proc/{process.pid}/cwd')
                if (entered.st_dev, entered.st_ino) != (info.st_dev, info.st_ino):
                    raise Hold('working_directory_changed')
                os.close(cwd_fd)
                cwd_fd = None
                fields = (Path('/proc')/str(process.pid)/'stat').read_text().rsplit(')', 1)[1].split()
                # The process identity recovery needs to tell the ORIGINAL launch from a
                # zombie, a reaped group or a reused pid is fixed here, before any grant:
                # boot, process group (its own session, so == pid) and start time.
                boot_id = Path('/proc/sys/kernel/random/boot_id').read_text().strip()
                if not boot_id or int(fields[2]) != process.pid:
                    raise Hold('process_identity_unverifiable')
                started = dict(schema=1, invocation_digest=digest, broker_pid=process.pid,
                    process_start_token=fields[19], boot_id=boot_id,
                    process_group=int(fields[2]), native_session_identity='UNVERIFIED',
                    execution_effect='UNKNOWN_AFTER_RELEASE', task_acceptance='PENDING')
                storage._write(root/'broker.json', jobs._bytes(started))
                storage._syncdir(root)
                self._checkpoint('before_authorize')
                if authorize(json.loads(jobs._bytes(plan)), json.loads(jobs._bytes(current))) is not True:
                    raise Hold('authorization_unverified')
                authorization = store.change('authorize', operation_id=ids['authorize'],
                    expected_revision=expected_revision+1, token=token, generation=generation)
                if authorization.reconciled:
                    raise Hold('submission_authorization_requires_reconciliation')
                current = authorization.state
                self._checkpoint('after_authorize')
            self._checkpoint('before_release')
            if admission is not None:
                expected_lease_job = lease_job_id if lease_job_id is not None else plan['job_id']
                sent_monotonic = _read_monotonic()
                accepted = admission.begin(
                    plan['attempt_id'], expected_lease_job, admission_packet,
                    activation_evidence=activation_evidence,
                )
                if not accepted.launch_granted:
                    raise Hold('managed_admission_held')
                lease = accepted.reservation.lease
                if (lease.attempt_id != plan['attempt_id'] or lease.job_id != expected_lease_job
                        or lease.stop_generation != generation):
                    raise Hold('managed_admission_binding_mismatch')
                remaining_ms = getattr(accepted.reservation, 'remaining_ms', None)
                if (type(remaining_ms) is not int
                        or remaining_ms <= _CLOCK_SKEW_MARGIN_MS
                        or remaining_ms >= 10 ** _GRANT_LIFETIME_DIGITS):
                    raise Hold('managed_release_held')
                elapsed_ms = (_read_monotonic() - sent_monotonic) * 1000.0
                if elapsed_ms < 0 or elapsed_ms + _CLOCK_SKEW_MARGIN_MS >= remaining_ms:
                    raise Hold('managed_release_held')
                self._checkpoint('before_managed_release')
                job_guard = store.guard_authorized_start(current)
                lease_guard = admission.guard_start(accepted)

            # Job fence precedes lease fence. P records local authorization
            # without releasing the child. Interrupted teardown can close the
            # pipe after P without making an incomplete grant executable.
            # G and EOF are then written while both guards are held.
            if admission is not None:
                try:
                    with _mask_signals(), job_guard, lease_guard:
                        if os.write(write_fd, b'P') != 1:
                            raise Hold('managed_prepare_unresolved')
                        self._checkpoint('after_managed_prepare')
                except (jobs.Hold, StartRefused):
                    raise Hold('managed_release_held') from None
                grant = b'G' + _grant_deadline(
                    lease,
                    remaining_ms=remaining_ms,
                    receipt_monotonic=sent_monotonic,
                )
                with _mask_signals():
                    try:
                        with store.guard_authorized_start(current), admission.guard_start(accepted):
                            elapsed_ms = (_read_monotonic() - sent_monotonic) * 1000.0
                            if elapsed_ms < 0 or elapsed_ms + _CLOCK_SKEW_MARGIN_MS >= remaining_ms:
                                raise Hold('managed_release_held')
                            released = True  # An attempted G write leaves ambiguous effect.
                            # The release is classified while both fences are held. Any
                            # failure after the write was attempted stays ambiguous (never
                            # proof of non-delivery), and EOF is published before unwinding.
                            grant_written = False
                            try:
                                grant_written = os.write(write_fd, grant) == len(grant)
                                if grant_written:
                                    self._checkpoint('after_grant_write')
                            except Exception:
                                grant_written = False
                            finally:
                                try:
                                    os.close(write_fd)
                                finally:
                                    write_fd = None
                        if not grant_written:
                            raise Hold('barrier_release_unresolved')
                    except (jobs.Hold, StartRefused):
                        if released:
                            raise Hold('barrier_release_unresolved') from None
                        raise Hold('managed_release_held') from None
                    self._checkpoint('after_release')
                    started_receipt = store.change('record_start', operation_id=ids['start'],
                        expected_revision=expected_revision+2, token=token, generation=generation,
                        data=dict(receipt_sha256=jobs.digest(started)))
                    if started_receipt.reconciled:
                        raise Hold('start_receipt_requires_reconciliation')
                    current=started_receipt.state
                    self._checkpoint('after_start')
                    return Receipt(process, digest, current, str(root))
            else:
                with _mask_signals():
                    released = True  # An attempted G write leaves ambiguous effect.
                    if os.write(write_fd, b'G') != 1:
                        raise Hold('barrier_release_unresolved')
                    os.close(write_fd)
                    write_fd = None
                    self._checkpoint('after_release')
                    started_receipt = store.change('record_start', operation_id=ids['start'],
                        expected_revision=expected_revision+2, token=token, generation=generation,
                        data=dict(receipt_sha256=jobs.digest(started)))
                    if started_receipt.reconciled:
                        raise Hold('start_receipt_requires_reconciliation')
                    current=started_receipt.state
                    self._checkpoint('after_start')
                    return Receipt(process, digest, current, str(root))
        except Exception as error:
            code = (error.code if isinstance(error, Hold) and type(error.code) is str
                    and error.code in _LAUNCH_HOLD_CODES else 'invocation_unresolved')
            hold = Hold(code, _register_pending_child(process), released)
            raise hold from None
        finally:
            with _mask_signals():
                active_error = sys.exc_info()[1]
                for fd in (read_fd, write_fd, input_fd, environment_fd, exec_fd, cwd_fd):
                    if fd is not None:
                        try:
                            os.close(fd)
                        except OSError:
                            if isinstance(active_error, Hold):
                                active_error.cleanup_unresolved = True
                if process is not None and not released:
                    try:
                        try:
                            process.wait(timeout=2)
                        except subprocess.TimeoutExpired:
                            if pidfd is not None:
                                signal.pidfd_send_signal(pidfd, signal.SIGKILL)
                            process.wait(timeout=2)
                    except (OSError, subprocess.TimeoutExpired):
                        if isinstance(active_error, Hold):
                            active_error.cleanup_unresolved = True
                    for stream in (process.stdout, process.stderr):
                        if stream is not None:
                            try:
                                stream.close()
                            except OSError:
                                pass
                elif process is not None and active_error is not None and not isinstance(active_error, Hold):
                    # BaseException (for example a deferred SIGINT) bypasses the
                    # Hold handoff, but the released child still needs an owner.
                    _register_pending_child(process)
                if pidfd is not None:
                    try:
                        os.close(pidfd)
                    except OSError:
                        if isinstance(active_error, Hold):
                            active_error.cleanup_unresolved = True
