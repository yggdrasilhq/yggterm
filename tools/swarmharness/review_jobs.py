"""Local POSIX review-job storage; no dispatcher or completion authority.

One immutable admitted job per private store. The trusted controller validates
permission, Admission, scope, policy and protocol before calling us. This module
checks their closed wire shape, not their authority. Same-user trusted storage
(C12) is assumed: same-UID callers can bypass private methods (`_apply_intent`,
`_record_applied`); the boundary is the trusted controller wiring the verifier
into `review_apply.apply`.
Logical root aliases resolve ONCE at construction; relocation is unsupported.

All writes, including stop and submission authorization, share one flock fence.
Intent/authorization/start expiry is unresolved: only pre-intent ownership can
be explicitly recovered. Stop after authorization records unresolved execution;
it cannot promise zero external bytes. No external operations occur here.

Each mutation needs a unique controller operation UUID. Retry the SAME request
with that UUID after a lost receipt: Receipt.reconciled then reports the CURRENT
durable state, never permission to replay an external call. A new operation UUID
is a new CAS request. No automatic retry, resume, acceptance or task application.
SQLite FULL transactions retain immutable genesis and hash-chained events.
Unknown/corrupt/partial stores HOLD without reset or migration. Supported only
on qualified local POSIX filesystems with working flock/fsync/atomic SQLite;
the controller must establish locality (network filesystems are not qualified).
An orphan SQLite journal also HOLDs, preserved for a separate recovery adapter;
opening the store never lets SQLite silently repair unclassified partial data.
"""
from contextlib import contextmanager
from dataclasses import dataclass
import hashlib
import json
import math
import os
from pathlib import Path, PurePosixPath
import re
import signal
import sqlite3
import stat
import sys
import threading
import time
import uuid

from .review_completion import Admission, _parse


# Absence versus error (closed-set rule; see composer_review "Absence versus error"):
# a lookup proves absence ONLY for ENOENT/ENOTDIR on the exact path. Any other
# OSError propagates and is never read as "not there".
def _strict_stat(path, *, follow=True):
    import errno as _errno
    import os as _os
    try:
        return _os.stat(path) if follow else _os.lstat(path)
    except OSError as exc:
        if exc.errno in (_errno.ENOENT, _errno.ENOTDIR):
            return None
        raise


def _strict_is_dir(path, *, follow=True):
    import stat as _stat
    info = _strict_stat(path, follow=follow)
    return info is not None and _stat.S_ISDIR(info.st_mode)


def _strict_is_file(path, *, follow=True):
    import stat as _stat
    info = _strict_stat(path, follow=follow)
    return info is not None and _stat.S_ISREG(info.st_mode)


def _strict_lexists(path):
    return _strict_stat(path, follow=False) is not None


def _strict_exists(path):
    return _strict_stat(path, follow=True) is not None



class Hold(Exception):
    """Fail closed; messages contain codes, never submitted private payloads.

    before_transaction is True only for a store_busy raised by lock acquisition, before any
    transaction opened, so the write provably did not commit. Any other busy code, including one
    raised by the after_commit seam, does not carry it (R16 item 5).
    """

    def __init__(self, code, *, before_transaction=False):
        super().__init__(code)
        self.before_transaction = before_transaction


@dataclass(frozen=True)
class Receipt:
    state: dict
    reconciled: bool = False


class LocalAttemptMinter:
    """Explicit minter for review jobs that have no managed lease authority."""

    def mint_attempt(self):
        return str(uuid.uuid4())


def _bytes(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'),
                      ensure_ascii=True, allow_nan=False).encode()


def digest(value):
    """Content identity of canonical JSON (not the kernel's local file digest)."""
    return hashlib.sha256(_bytes(value)).hexdigest()


def _hash(value):
    if type(value) is not str or not re.fullmatch('[0-9a-f]{64}', value):
        raise Hold('invalid_hash')


def _uuid(value):
    if type(value) is not str or str(uuid.UUID(value)) != value:
        raise Hold('invalid_uuid')


def _keys(value, keys):
    if type(value) is not dict or set(value) != set(keys.split()):
        raise Hold('closed_schema_required')


def _envelope(e):
    _keys(e, 'schema original_request_sha256 parent_ref admission admission_digest artifact_sha256 source_scope review_policy_sha256 protocol')
    if type(e['schema']) is not int or e['schema'] != 1:
        raise Hold('unknown_schema')
    a = _parse(Admission, e['admission'])
    for key in ('original_request_sha256', 'admission_digest',
                'artifact_sha256', 'review_policy_sha256'):
        _hash(e[key])
    if a.digest != e['admission_digest']:
        raise Hold('admission_mismatch')
    for key in ('parent_ref', 'protocol'):
        if type(e[key]) is not str or not e[key].strip() or len(e[key]) > 1024:
            raise Hold('invalid_reference')
    scope = e['source_scope']
    if type(scope) is not list or not scope or len(scope) > 256:
        raise Hold('invalid_scope')
    for p in scope:
        if (type(p) is not str or not p or len(p) > 1024
                or PurePosixPath(p).is_absolute() or '\\' in p
                or any(c in ('', '.', '..') for c in p.split('/'))):
            raise Hold('invalid_scope')
    if scope != sorted(set(scope)):
        raise Hold('invalid_scope')


def _initial(e):
    _envelope(e)
    return dict(job_id=digest(e), review_id='review-' + digest(e), envelope=e, revision=0, generation=e[
        'admission']['owner_stop_generation'], stopped=False, state='waiting',
        attempt=None, unresolved=False)


def _apply(s, request, generated):
    _keys(request, 'operation_id action expected_revision generation token data')
    _uuid(request['operation_id'])
    if (type(request['expected_revision']) is not int
            or request['expected_revision'] != s['revision']
            or type(request['generation']) is not int
            or request['generation'] != s['generation']):
        raise Hold('stale_revision_or_generation')
    action, data, a = request['action'], request['data'], s['attempt']
    s = json.loads(_bytes(s))
    if action in ('stop', 'resume', 'claim', 'recover'):
        if request['token'] is not None:
            raise Hold('unexpected_token')
    elif not a or request['token'] != a['token']:
        raise Hold('stale_token')
    if action == 'stop':
        _keys(data, '')
        _keys(generated, '')
        if s['state'] == 'applied':
            raise Hold('invalid_transition')
        s.update(stopped=True, generation=s['generation'] + 1)
        s['unresolved'] = s['unresolved'] or s['state'] in (
            'invocation-intent', 'submission-authorized', 'invocation-started',
            'apply-intent')
        s['state'] = 'suspended'
    elif action == 'resume':
        _keys(data, '')
        _keys(generated, '')
        if not s['stopped'] or s['unresolved']:
            raise Hold('reconciliation_required')
        s.update(stopped=False, state='waiting', attempt=None)
    else:
        if s['stopped']:
            raise Hold('owner_stopped')
        if action in ('claim', 'recover'):
            if set(data) not in ({'lease_seconds'}, {'lease_seconds', 'attempt_id'}):
                raise Hold('closed_schema_required')
            _keys(generated, 'attempt_id token now')
            _uuid(generated['attempt_id'])
            if 'attempt_id' in data and data['attempt_id'] != generated['attempt_id']:
                raise Hold('attempt_mismatch')
            _uuid(generated['token'])
            now, lease = generated['now'], data['lease_seconds']
            if (type(now) not in (int, float) or not math.isfinite(now)
                    or type(lease) not in (int, float)
                    or not math.isfinite(lease) or not 0 < lease <= 86400):
                raise Hold('invalid_lease')
            if action == 'claim' and s['state'] != 'waiting':
                raise Hold('already_owned')
            if action == 'recover' and (s['state'] not in ('claimed', 'staged')
                    or not a or now < a['expires'] or s['unresolved']):
                raise Hold('reconciliation_required')
            s.update(state='claimed', attempt=dict(attempt_id=generated[
                'attempt_id'], token=generated['token'], expires=now + lease))
        else:
            _keys(generated, '')
            if action == 'stage':
                if type(data) is not dict:
                    raise Hold('closed_schema_required')
                if set(data) == {'local_subject_digest'}:
                    _hash(data['local_subject_digest'])
                elif set(data) == {'local_subject_digest', 'bridge_root', 'plan_digest'}:
                    _hash(data['local_subject_digest'])
                    _hash(data['plan_digest'])
                    b_root = data['bridge_root']
                    if (type(b_root) is not list or len(b_root) != 3
                            or type(b_root[0]) is not str or not b_root[0]
                            or not Path(b_root[0]).is_absolute()
                            or type(b_root[1]) is not int or b_root[1] < 0
                            or type(b_root[2]) is not int or b_root[2] < 0):
                        raise Hold('missing_staging_binding')
                else:
                    raise Hold('closed_schema_required')
                if s['state'] != 'claimed':
                    raise Hold('invalid_transition')
                s['attempt']['local_subject_digest'] = data['local_subject_digest']
                s['state'] = 'staged'
            elif action in ('intent', 'authorize', 'record_start'):
                previous, target, field = {
                    'intent': ('staged', 'invocation-intent', 'intent_sha256'),
                    'authorize': ('invocation-intent', 'submission-authorized', None),
                    'record_start': ('submission-authorized', 'invocation-started', 'receipt_sha256'),
                }[action]
                _keys(data, field or '')
                if field:
                    _hash(data[field])
                if s['state'] != previous:
                    raise Hold('invalid_transition')
                s['attempt'].update(data)
                s['state'] = target
            elif action == 'record_exit':
                legacy_keys = (
                    'dispatch_operation_id', 'invocation_sha256',
                    'start_receipt_sha256', 'child_exit_sha256', 'exit_code',
                )
                sealed_keys = legacy_keys + (
                    'stdout_bytes', 'stdout_sha256', 'stderr_bytes', 'stderr_sha256',
                )
                if type(data) is not dict or set(data) not in (set(legacy_keys), set(sealed_keys)):
                    raise Hold('closed_schema_required')
                _uuid(data['dispatch_operation_id'])
                for field in ('invocation_sha256', 'start_receipt_sha256', 'child_exit_sha256'):
                    _hash(data[field])
                if 'stdout_bytes' in data:
                    for field in ('stdout_sha256', 'stderr_sha256'):
                        _hash(data[field])
                    for field in ('stdout_bytes', 'stderr_bytes'):
                        if type(data[field]) is not int or not 0 <= data[field] <= 2 ** 40:
                            raise Hold('invalid_stream_record')
                if type(data['exit_code']) is not int:
                    raise Hold('invalid_exit_code')
                if (s['state'] != 'invocation-started' or s['unresolved']
                        or 'reaped_exit' in s['attempt']):
                    raise Hold('invalid_transition')
                if (data['invocation_sha256'] != s['attempt']['intent_sha256']
                        or data['start_receipt_sha256'] != s['attempt']['receipt_sha256']):
                    raise Hold('receipt_mismatch')
                s['attempt']['reaped_exit'] = data
            elif action == 'apply_intent':
                if not isinstance(data, dict):
                    raise Hold('closed_schema_required')
                base_keys = {
                    'decision_sha256', 'review_head', 'subject_digest',
                    'apply_operation_id', 'record_operation_id', 'snapshot_dir',
                }
                if set(data) not in (base_keys, base_keys | {'liveness_file'}):
                    raise Hold('closed_schema_required')
                for field in ('decision_sha256', 'review_head', 'subject_digest'):
                    _hash(data[field])
                _uuid(data['apply_operation_id'])
                _uuid(data['record_operation_id'])
                if data['apply_operation_id'] != request['operation_id']:
                    raise Hold('operation_identity_mismatch')
                snap_dir_name = data['snapshot_dir']
                if (type(snap_dir_name) is not str
                        or not re.fullmatch(r'[0-9a-f-]{36}\.[0-9a-f]{32}', snap_dir_name)
                        or not snap_dir_name.startswith(data['apply_operation_id'] + '.')):
                    raise Hold('invalid_snapshot_dir')
                if 'liveness_file' in data:
                    liveness_name = data['liveness_file']
                    expected_liveness = (
                        f"{s['attempt']['attempt_id']}.{data['apply_operation_id']}.liveness"
                    )
                    if type(liveness_name) is not str or liveness_name != expected_liveness:
                        raise Hold('invalid_liveness_file')
                if data['record_operation_id'] == request['operation_id']:
                    raise Hold('operation_identity_reuse')
                if data['subject_digest'] != s['attempt'].get('local_subject_digest'):
                    raise Hold('subject_digest_mismatch')
                reaped = s['attempt'].get('reaped_exit')
                if (s['state'] != 'invocation-started' or s['unresolved']
                        or not reaped or reaped.get('exit_code') != 0):
                    raise Hold('invalid_transition')
                s['attempt']['apply_intent'] = data
                s['state'] = 'apply-intent'
            elif action == 'record_applied':
                _keys(data, 'apply_receipt_sha256 apply_operation_id')
                _hash(data['apply_receipt_sha256'])
                _uuid(data['apply_operation_id'])
                if s['state'] != 'apply-intent' or s['unresolved']:
                    raise Hold('invalid_transition')
                intent = s['attempt'].get('apply_intent')
                if (not intent
                        or data['apply_operation_id'] != intent.get('apply_operation_id')
                        or request['operation_id'] != intent.get('record_operation_id')):
                    raise Hold('operation_identity_mismatch')
                s['attempt']['apply_receipt_sha256'] = data['apply_receipt_sha256']
                s['state'] = 'applied'
            elif action == 'suspend':
                _keys(data, '')
                if s['state'] == 'applied':
                    raise Hold('invalid_transition')
                s['unresolved'] = s['unresolved'] or s['state'] in (
                    'invocation-intent', 'submission-authorized', 'invocation-started',
                    'apply-intent')
                s['state'] = 'suspended'
            else:
                raise Hold('unsupported_transition')
    s['revision'] += 1
    return s


_SQL = 'CREATE TABLE records (n INTEGER PRIMARY KEY, payload TEXT NOT NULL, digest TEXT NOT NULL)'
_MAX_EVENTS = 1024
_MAX_BYTES = 8 * 1024 * 1024
# Canonical bytes bound for one record_applied or suspend event (a few hundred in practice).
_TERMINAL_EVENT_RESERVE = 2048


_JOURNAL_MAGIC = bytes((0xd9, 0xd5, 0x05, 0xf9, 0x20, 0xa1, 0x63, 0xd7))


def _journal_state(path):
    """SQLite's own hot-journal rule, applied before and after opening the store.

    'not_hot': absent, empty, or a zero first byte. SQLite writes the header magic only after
    the journal is synced, and no database page is overwritten before that sync.
    'hot': the rollback magic is present; opening the database rolls the journal back.
    'corrupt': a nonzero first byte without the magic. SQLite would discard it silently; hold.
    """
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return 'not_hot'
    try:
        head = os.read(fd, len(_JOURNAL_MAGIC))
    finally:
        os.close(fd)
    if not head or head[:1] == b'\x00':
        return 'not_hot'
    return 'hot' if head == _JOURNAL_MAGIC else 'corrupt'


_MASKED_SIGNALS = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP, signal.SIGQUIT)


def _can_mask():
    return hasattr(signal, 'pthread_sigmask') and threading.current_thread() is threading.main_thread()


@contextmanager
def _masked_signals():
    """Defer SIGINT, SIGTERM, SIGHUP and SIGQUIT for the body; the previous mask is restored in
    finally, and a signal that arrived meanwhile is delivered then. Documented limitation: the mask
    is per thread and applies only on the main thread. Off the main thread, or without
    pthread_sigmask, this is a no-op. A signal another thread accepts is not deferred here."""
    if not _can_mask():
        yield
        return
    previous = signal.pthread_sigmask(signal.SIG_BLOCK, _MASKED_SIGNALS)
    try:
        yield
    finally:
        signal.pthread_sigmask(signal.SIG_SETMASK, previous)


@contextmanager
def _unmasked_signals():
    """Re-open delivery of the masked signals for the body (a callback stays interruptible)."""
    if not _can_mask():
        yield
        return
    current = signal.pthread_sigmask(signal.SIG_BLOCK, ())
    try:
        signal.pthread_sigmask(signal.SIG_SETMASK, current - set(_MASKED_SIGNALS))
        yield
    finally:
        signal.pthread_sigmask(signal.SIG_SETMASK, current)


def _masked_signal_pending():
    """True when a masked signal is pending for this thread. Checked before a callback is entered."""
    if not _can_mask():
        return False
    return not set(signal.sigpending()).isdisjoint(_MASKED_SIGNALS)


class Store:
    """admit/get/change only; change uses the closed actions documented above.

    claim/recover create fresh UUIDs and use injected clock for bounded leases.
    recover/resume are explicit trusted-controller actions, never background work.
    A stage digest records the global-to-local binding; staging bytes is outside
    this store. Authorization records ordering only, not configured permission.
    fault is a test hook at before_commit/after_commit; exceptions are HOLD and
    require reconciliation using the original operation UUID.
    """

    def __init__(self, root, *, clock=time.time, fault=None):
        if os.name != 'posix' or sys.platform not in ('linux', 'darwin'):
            raise Hold('unsupported_platform')
        self.root = Path(root).expanduser().resolve()
        self.clock, self.fault = clock, fault
        self._root_identity = None
        self._snapshot_parent_identity = None
        self._held = None  # DB handle of a settlement's single fence acquisition (see _hold_fence)
        self._in_tx = False
        if _strict_lexists(self.root):
            try:
                info = self._private(self.root, True)
            except Hold:
                raise
            except OSError:
                raise Hold('unsafe_storage') from None
            self._root_identity = (info.st_dev, info.st_ino)
            snap_parent = self.root / 'snapshots'
            if _strict_lexists(snap_parent):
                try:
                    sinfo = self._private(snap_parent, True)
                except Hold:
                    raise
                except OSError:
                    raise Hold('unsafe_storage') from None
                self._snapshot_parent_identity = (sinfo.st_dev, sinfo.st_ino)

    def _private(self, path, directory=False):
        st = path.lstat()
        if (st.st_uid != os.getuid() or st.st_mode & 0o077
                or not (stat.S_ISDIR(st.st_mode) if directory else stat.S_ISREG(st.st_mode))
                or (not directory and st.st_nlink != 1)):
            raise Hold('unsafe_storage')
        return st

    @contextmanager
    def _locked(self, initialize=False):
        import fcntl
        if self._held is not None:
            # A settlement holds the fence once (_hold_fence); nested calls share that acquisition.
            db = self._held
            if not db.in_transaction:
                db.execute('BEGIN IMMEDIATE')
            prev_tx = self._in_tx
            self._in_tx = True
            try:
                yield db, False
            finally:
                self._in_tx = prev_tx
                if db.in_transaction:
                    db.execute('ROLLBACK')
            return
        fd = None
        db = None
        try:
            fresh = False
            if initialize:
                try:
                    self.root.mkdir(mode=0o700)
                    fresh = True
                    parent = os.open(self.root.parent, os.O_RDONLY | os.O_DIRECTORY)
                    try:
                        os.fsync(parent)
                    finally:
                        os.close(parent)
                except FileExistsError:
                    pass
            root_info = self._private(self.root, True)
            if self._root_identity is None:
                self._root_identity = (root_info.st_dev, root_info.st_ino)
            elif (root_info.st_dev, root_info.st_ino) != self._root_identity:
                raise Hold('unsafe_storage')
            lock = self.root / 'fence'
            # Never replace the fence inode. Existing stores without it HOLD.
            flags = os.O_RDWR | os.O_NOFOLLOW
            fd = os.open(lock, flags | (os.O_CREAT | os.O_EXCL if fresh else 0), 0o600)
            self._private(lock)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise Hold('store_busy', before_transaction=True) from None
            for p in self.root.iterdir():
                if p.name == 'snapshots':
                    sinfo = self._private(p, True)
                    if self._snapshot_parent_identity is None:
                        self._snapshot_parent_identity = (sinfo.st_dev, sinfo.st_ino)
                    elif (sinfo.st_dev, sinfo.st_ino) != self._snapshot_parent_identity:
                        raise Hold('unsafe_storage')
                    continue
                if p.name not in ('fence', 'store.sqlite', 'store.sqlite-journal'):
                    raise Hold('unknown_storage')
                self._private(p)
                if p.stat().st_size > _MAX_BYTES:
                    raise Hold('storage_bound')
            path = self.root / 'store.sqlite'
            if _strict_exists(self.root / 'store.sqlite-journal'):
                raise Hold('unfinished_storage_transaction')
            if fresh:
                dfd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
                os.close(dfd)
            elif not _strict_exists(path):
                raise Hold('missing_schema')
            db = sqlite3.connect(path, timeout=0, isolation_level=None)
            db.execute('PRAGMA synchronous=FULL')
            db.execute('PRAGMA trusted_schema=OFF')
            # Keep a valid final receipt readable under the preflight bound.
            # This runtime limit does not rewrite an existing database header.
            db.execute('PRAGMA max_page_count=1024')
            if fresh:
                db.execute('BEGIN IMMEDIATE')
                db.execute(_SQL)
            else:
                if (db.execute('PRAGMA user_version').fetchone() != (0,)
                        or db.execute('PRAGMA application_id').fetchone() != (0,)
                        or db.execute('PRAGMA journal_mode').fetchone() != ('delete',)
                        or db.execute('PRAGMA page_size').fetchone() != (4096,)):
                    raise Hold('unknown_schema')
                if db.execute('PRAGMA integrity_check').fetchall() != [('ok',)]:
                    raise Hold('corrupt_storage')
                # This schema creates no auxiliary objects. Inspect ALL names:
                # LIKE's underscore wildcard also hid ordinary sqliteFuture
                # user tables and silently widened the accepted layout.
                schema = db.execute("SELECT type,name,sql FROM sqlite_master ORDER BY type,name").fetchall()
                if schema != [('table', 'records', _SQL)]:
                    raise Hold('unknown_schema')
                db.execute('BEGIN IMMEDIATE')
            self._in_tx = True
            try:
                yield db, fresh
            finally:
                self._in_tx = False
        except Hold:
            raise
        except Exception:
            raise Hold('storage_or_contract_failure') from None
        finally:
            # Terminal-write cleanup: the job fence is released even if the close is interrupted.
            with _masked_signals():
                try:
                    if db:
                        db.close()
                finally:
                    if fd is not None:
                        os.close(fd)

    @contextmanager
    def _hold_fence(self):
        """One job-fence acquisition (no wait) that every nested _locked() call shares."""
        if self._held is not None:
            yield self._held
            return
        # Entered and exited by hand: a settlement body's own exceptions must reach its caller
        # unchanged, not pass through _locked's storage-error mapping.
        cm = self._locked()
        db, _ = cm.__enter__()
        if db.in_transaction:
            db.execute('ROLLBACK')
        self._held = db
        self._in_tx = False
        try:
            yield db
        finally:
            self._held = None
            cm.__exit__(None, None, None)

    def _sync_if_apply_terminal(self, s):
        """An exact replay that reports an apply-terminal state confirms durability first."""
        attempt = s.get('attempt') or {}
        if s.get('state') in ('applied', 'suspended') and 'apply_intent' in attempt:
            self._sync_committed()

    def _recover_interrupted_transaction(self):
        """Fenced recovery for an unfinished SQLite transaction (used only by review_apply.recover).

        Under the job flock. A journal SQLite would treat as hot (nonzero first byte) must carry the
        rollback magic, and opening the database rolls it back. A zero first byte is SQLite's own
        not-hot signature: the journal was never synced, so no database page was overwritten, and
        the stale file is removed. Anything else holds store_corrupt, including a hot journal that
        SQLite left in place. The full hash chain and genesis are re-verified before settlement.
        """
        import fcntl
        fd = None
        db = None
        dfd = None
        try:
            root_info = self._private(self.root, True)
            if self._root_identity is None:
                self._root_identity = (root_info.st_dev, root_info.st_ino)
            elif (root_info.st_dev, root_info.st_ino) != self._root_identity:
                raise Hold('unsafe_storage')
            lock = self.root / 'fence'
            fd = os.open(lock, os.O_RDWR | os.O_NOFOLLOW, 0o600)
            self._private(lock)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise Hold('store_busy') from None
            for p in self.root.iterdir():
                if p.name == 'snapshots':
                    sinfo = self._private(p, True)
                    if self._snapshot_parent_identity is None:
                        self._snapshot_parent_identity = (sinfo.st_dev, sinfo.st_ino)
                    elif (sinfo.st_dev, sinfo.st_ino) != self._snapshot_parent_identity:
                        raise Hold('unsafe_storage')
                    continue
                if p.name not in ('fence', 'store.sqlite', 'store.sqlite-journal'):
                    raise Hold('unknown_storage')
                self._private(p)
                if p.stat().st_size > _MAX_BYTES:
                    raise Hold('storage_bound')
            path = self.root / 'store.sqlite'
            journal = self.root / 'store.sqlite-journal'
            if not _strict_exists(path):
                raise Hold('missing_schema')
            if not _strict_exists(journal):
                return
            if _journal_state(journal) == 'corrupt':
                raise Hold('store_corrupt')
            try:
                db = sqlite3.connect(path, timeout=0, isolation_level=None)
                db.execute('PRAGMA synchronous=FULL')
                db.execute('PRAGMA trusted_schema=OFF')
                db.execute('PRAGMA max_page_count=1024')
                if (db.execute('PRAGMA user_version').fetchone() != (0,)
                        or db.execute('PRAGMA application_id').fetchone() != (0,)
                        or db.execute('PRAGMA journal_mode').fetchone() != ('delete',)
                        or db.execute('PRAGMA page_size').fetchone() != (4096,)):
                    raise Hold('store_corrupt')
                if db.execute('PRAGMA integrity_check').fetchall() != [('ok',)]:
                    raise Hold('store_corrupt')
                schema = db.execute("SELECT type,name,sql FROM sqlite_master ORDER BY type,name").fetchall()
                if schema != [('table', 'records', _SQL)]:
                    raise Hold('store_corrupt')
                self._read_full(db)
            except Hold as exc:
                if str(exc) == 'store_busy':
                    raise
                raise Hold('store_corrupt') from None
            except Exception:
                raise Hold('store_corrupt') from None
            finally:
                if db:
                    db.close()
                    db = None
            if _strict_exists(journal):
                if _journal_state(journal) != 'not_hot':
                    raise Hold('store_corrupt')
                dfd = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
                os.unlink('store.sqlite-journal', dir_fd=dfd)
                os.fsync(dfd)
        except Hold:
            raise
        except Exception:
            raise Hold('store_corrupt') from None
        finally:
            with _masked_signals():
                try:
                    if db:
                        db.close()
                finally:
                    try:
                        if dfd is not None:
                            os.close(dfd)
                    finally:
                        if fd is not None:
                            os.close(fd)

    def _read_full(self, db):
        rows = db.execute('SELECT n,payload,digest FROM records ORDER BY n LIMIT ?',
                          (_MAX_EVENTS + 1,)).fetchall()
        if not rows or len(rows) > _MAX_EVENTS:
            raise Hold('missing_or_bounded_history')
        prev, state, operations, reserved = '0' * 64, None, {}, {}
        total = 0
        for index, (n, raw, h) in enumerate(rows):
            total += len(raw)
            if n != index or len(raw) > 65536 or total > _MAX_BYTES:
                raise Hold('invalid_history')
            value = json.loads(raw)
            if _bytes(value).decode() != raw or digest([prev, value]) != h:
                raise Hold('invalid_history')
            if index == 0:
                _keys(value, 'schema envelope')
                if type(value['schema']) is not int or value['schema'] != 1:
                    raise Hold('unknown_schema')
                state = _initial(value['envelope'])
            else:
                _keys(value, 'request generated')
                request = value['request']
                op_id = request['operation_id']
                if op_id in operations:
                    raise Hold('duplicate_operation')
                if op_id in reserved:
                    if (request['action'] != 'record_applied'
                            or not isinstance(request.get('data'), dict)
                            or request['data'].get('apply_operation_id') != reserved[op_id]):
                        raise Hold('duplicate_operation')
                state = _apply(state, request, value['generated'])
                if request['action'] == 'apply_intent':
                    rec_id = request['data']['record_operation_id']
                    if rec_id in operations or rec_id in reserved:
                        raise Hold('duplicate_operation')
                    reserved[rec_id] = op_id
                operations[op_id] = request
            prev = h
        return state, operations, reserved, prev, len(rows)

    def _read(self, db):
        state, operations, _, prev, n = self._read_full(db)
        return state, operations, prev, n

    def _commit(self, db, n, prev, value):
        raw = _bytes(value).decode()
        used = db.execute('SELECT coalesce(sum(length(payload)),0) FROM records').fetchone()[0]
        if len(raw) > 65536 or n >= _MAX_EVENTS or used + len(raw) > _MAX_BYTES // 2:
            raise Hold('storage_bound')
        db.execute('INSERT INTO records VALUES (?,?,?)', (n, raw, digest([prev, value])))
        if self.fault:
            self.fault('before_commit')
        db.execute('COMMIT')
        self._sync_committed()
        if self.fault:
            self.fault('after_commit')

    def _sync_committed(self):
        """Confirm DB-file and directory durability. Callers hold the job fence.

        Used after COMMIT and before any reconciled terminal result is returned or any
        snapshot is removed on the strength of durable state.
        """
        try:
            db_fd = os.open(self.root / 'store.sqlite', os.O_RDONLY | os.O_NOFOLLOW)
            try:
                os.fsync(db_fd)
            finally:
                os.close(db_fd)
            directory = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        except OSError:
            raise Hold('durability_unconfirmed') from None

    def admit(self, envelope):
        """Identical envelope is idempotent; contradictory input never overwrites."""
        if self._in_tx:
            raise Hold('store_reentry')
        try:
            envelope = json.loads(_bytes(envelope))
            state = _initial(envelope)
        except Exception:
            raise Hold('invalid_envelope') from None
        with self._locked(initialize=True) as (db, fresh):
            if fresh:
                self._commit(db, 0, '0' * 64, dict(schema=1, envelope=envelope))
                return Receipt(state)
            current, _, _, _ = self._read(db)
            if current['envelope'] != envelope:
                raise Hold('contradictory_admission')
            self._sync_if_apply_terminal(current)
            return Receipt(current, True)

    def get(self):
        if self._in_tx:
            raise Hold('store_reentry')
        with self._locked() as (db, _):
            current = self._read(db)[0]
            # An apply-terminal state is returned only once its durability is confirmed (R15).
            self._sync_if_apply_terminal(current)
            return Receipt(current)

    def claimed_attempt_for_operation(self, operation_id):
        """Recover the mint bound to a previously committed claim operation."""
        _uuid(operation_id)
        with self._locked() as (db, _):
            _state, operations, _reserved, _prev, _n = self._read_full(db)
            operation = operations.get(operation_id)
            if not operation or operation.get('action') not in ('claim', 'recover'):
                return None
            return self._claim_attempt_from_history(db, operation_id)

    @staticmethod
    def _claim_attempt_from_history(db, operation_id):
        for (raw,) in db.execute('SELECT payload FROM records ORDER BY n'):
            event = json.loads(raw)
            if event.get('request', {}).get('operation_id') == operation_id:
                return event.get('generated', {}).get('attempt_id')
        return None

    @contextmanager
    def guard_authorized_start(self, expected_state):
        """Hold the job fence around the local barrier grant."""
        with self._locked() as (db, _):
            current = self._read(db)[0]
            if (current != expected_state or current['state'] != 'submission-authorized'
                    or current['stopped'] or current['unresolved']):
                raise Hold('authorized_state_changed')
            yield

    def change(self, action, *, operation_id, expected_revision, generation,
               token=None, data=None, attempt_id=None, _intent_binding=None):
        """CAS mutation. claim/recover take ``attempt_id``, an id minted by the lease
        authority (or by an explicit ``LocalAttemptMinter`` for an unmanaged job); it
        is journaled with the claim and never generated here.
        data: claim/recover={lease_seconds}; stage={local_subject_digest};
        intent={intent_sha256}; record_start={receipt_sha256}; record_exit=
        {dispatch_operation_id, invocation_sha256, start_receipt_sha256,
        child_exit_sha256, exit_code}; others={}.
        apply_intent and record_applied must use _apply_intent()/_record_applied().
        Every attempt mutation needs its token, revision and stop generation.
        """
        if self._in_tx:
            raise Hold('store_reentry')
        return self._change(
            action, operation_id=operation_id, expected_revision=expected_revision,
            generation=generation, token=token, data=data, attempt_id=attempt_id,
            _intent_binding=_intent_binding)

    def _change(self, action, *, operation_id, expected_revision, generation,
                token=None, data=None, attempt_id=None, _intent_binding=None):
        if action in ('apply_intent', 'record_applied'):
            raise Hold('unsupported_transition')
        if _intent_binding is not None and action != 'suspend':
            raise Hold('unsupported_transition')
        with self._locked() as (db, _):
            s, operations, reserved, prev, n = self._read_full(db)
            if _intent_binding is not None:
                apply_op_id, record_op_id, snap_dir = _intent_binding
                intent_op = operations.get(apply_op_id)
                intent_data = intent_op.get('data') if isinstance(intent_op, dict) else None
                if (not isinstance(intent_op, dict)
                        or intent_op.get('action') != 'apply_intent'
                        or intent_op.get('token') != token
                        or intent_op.get('generation') != generation
                        or not isinstance(intent_data, dict)
                        or intent_data.get('apply_operation_id') != apply_op_id
                        or intent_data.get('record_operation_id') != record_op_id
                        or intent_data.get('snapshot_dir') != snap_dir):
                    raise Hold('contradictory_operation')
            if action in ('claim', 'recover'):
                _uuid(attempt_id)
                data = dict(data or {}, attempt_id=attempt_id)
            elif attempt_id is not None:
                raise Hold('unexpected_attempt')
            request = dict(operation_id=operation_id, action=action,
                           expected_revision=expected_revision, generation=generation,
                           token=token, data={} if data is None else data)
            request = json.loads(_bytes(request))
            if operation_id in operations:
                previous = operations[operation_id]
                compare = request
                if (action in ('claim', 'recover') and 'attempt_id' not in previous['data']
                        and self._claim_attempt_from_history(db, operation_id) == attempt_id):
                    compare = dict(request, data={k: v for k, v in request['data'].items()
                                                  if k != 'attempt_id'})
                if _bytes(compare) != _bytes(previous):
                    raise Hold('contradictory_operation')
                self._sync_if_apply_terminal(s)
                return Receipt(s, True)
            if operation_id in reserved:
                raise Hold('operation_identity_reuse')
            generated = (dict(attempt_id=attempt_id, token=str(uuid.uuid4()),
                              now=self.clock()) if action in ('claim', 'recover') else {})
            s = _apply(s, request, generated)
            self._commit(db, n, prev, dict(request=request, generated=generated))
            return Receipt(s)

    def _apply_intent(self, *, operation_id, expected_revision, generation,
                      token, data, verify=None):
        """Private CAS for apply_intent (called only by review_apply.apply);
        reserves both apply and record UUIDs.

        Under-fence verification is mandatory: callers must supply a callable
        `verify(state)` predicate that returns exactly True.
        """
        if not callable(verify):
            raise Hold('verification_required')
        with self._locked() as (db, _):
            s, operations, reserved, prev, n = self._read_full(db)
            request = dict(operation_id=operation_id, action='apply_intent',
                           expected_revision=expected_revision, generation=generation,
                           token=token, data={} if data is None else data)
            request = json.loads(_bytes(request))
            if operation_id in operations:
                existing = operations[operation_id]
                if existing.get('action') != 'apply_intent':
                    raise Hold('contradictory_operation')
                req_norm = json.loads(_bytes(request))
                exp_norm = json.loads(_bytes(existing))
                req_data = req_norm.get('data')
                exp_data = exp_norm.get('data')
                if (not isinstance(req_data, dict)
                        or not isinstance(exp_data, dict)
                        or not isinstance(req_data.get('snapshot_dir'), str)
                        or not re.fullmatch(r'[0-9a-f-]{36}\.[0-9a-f]{32}', req_data['snapshot_dir'])):
                    raise Hold('contradictory_operation')
                req_data.pop('snapshot_dir', None)
                exp_data.pop('snapshot_dir', None)
                if _bytes(req_norm) != _bytes(exp_norm):
                    raise Hold('contradictory_operation')
                return Receipt(s, True)
            if operation_id in reserved:
                raise Hold('operation_identity_reuse')
            req_data = request.get('data')
            rec_id = req_data.get('record_operation_id') if isinstance(req_data, dict) else None
            if rec_id in operations or rec_id in reserved:
                raise Hold('operation_identity_reuse')
            next_state = _apply(s, request, {})
            # The callback may only run if its outcome can be recorded: the intent
            # and one terminal event (record_applied or suspend) must both fit.
            # Checked before verify, so an unrecordable attempt builds no snapshot.
            intent_record = dict(request=request, generated={})
            intent_raw = _bytes(intent_record).decode()
            worst_terminal_req = dict(
                operation_id=rec_id,
                action='record_applied',
                expected_revision=s['revision'] + 1,
                generation=s['generation'],
                token=token,
                data={
                    'apply_receipt_sha256': '0' * 64,
                    'apply_operation_id': operation_id,
                },
            )
            worst_terminal_raw = _bytes(dict(request=worst_terminal_req, generated={})).decode()
            used = db.execute('SELECT coalesce(sum(length(payload)),0) FROM records').fetchone()[0]
            if (n + 2 > _MAX_EVENTS
                    or len(intent_raw) > 65536
                    or len(worst_terminal_raw) > 65536
                    or used + len(intent_raw) + len(worst_terminal_raw) > _MAX_BYTES // 2):
                raise Hold('storage_reserve_unavailable')
            page_size = db.execute('PRAGMA page_size').fetchone()[0]
            max_pages = db.execute('PRAGMA max_page_count').fetchone()[0]
            byte_cap = min(max_pages * page_size, _MAX_BYTES // 2)
            db.execute('SAVEPOINT _apply_capacity_check')
            try:
                try:
                    db.execute('INSERT INTO records VALUES (?,?,?)',
                               (n, intent_raw, digest([prev, intent_record])))
                    db.execute('INSERT INTO records VALUES (?,?,?)',
                               (n + 1, worst_terminal_raw, '0' * 64))
                    page_count = db.execute('PRAGMA page_count').fetchone()[0]
                except sqlite3.OperationalError:
                    raise Hold('storage_reserve_unavailable') from None
                if page_count > max_pages or page_count * page_size > byte_cap:
                    raise Hold('storage_reserve_unavailable')
            finally:
                # SQLITE_FULL rolls back the active transaction automatically,
                # destroying the savepoint before this finally block runs.
                if db.in_transaction:
                    db.execute('ROLLBACK TO _apply_capacity_check')
                    db.execute('RELEASE _apply_capacity_check')
            if verify(s) is not True:
                raise Hold('verification_refused')
            self._commit(db, n, prev, intent_record)
            return Receipt(next_state)

    def _record_applied(self, *, operation_id, expected_revision, generation,
                        token, data):
        """Private CAS for record_applied (called only by review_apply.apply);
        binds to the committed apply_intent."""
        with self._locked() as (db, _):
            s, operations, _, prev, n = self._read_full(db)
            request = dict(operation_id=operation_id, action='record_applied',
                           expected_revision=expected_revision, generation=generation,
                           token=token, data={} if data is None else data)
            request = json.loads(_bytes(request))
            if operation_id in operations:
                if _bytes(request) != _bytes(operations[operation_id]):
                    raise Hold('contradictory_operation')
                # An exact replay returns a durable completion: confirm DB and directory first.
                self._sync_committed()
                return Receipt(s, True)
            next_state = _apply(s, request, {})
            self._commit(db, n, prev, dict(request=request, generated={}))
            return Receipt(next_state)
