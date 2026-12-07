"""Completion apply fence: turns an ELIGIBLE decision into a durable apply.

Trust boundary (read carefully):
- Same-UID storage (C12) is assumed: same-UID callers can bypass private methods
  (`Store._apply_intent`, `Store._record_applied`); the boundary is the trusted
  controller wiring the `verifier` into `review_apply.apply`. Qualified local
  POSIX storage is required.
- Effect callback contract: `effect(intent)` MUST be synchronous, read-only, and
  idempotent under C12 (a crash or lost acknowledgement after `apply_intent`
  commits leaves the job in `apply-intent` with unknown external state).
- Snapshot isolation & permissions: `apply` materializes a private snapshot in
  a protected snapshot parent (`0o700`, owned, pinned by `(st_dev, st_ino)`),
  under a unique per-invocation directory (`<apply_operation_id>.<random>`)
  with `0o400` files inside `0o500` directories (immutable to the extent POSIX
  permissions allow for the duration of `effect`, with no stronger kernel/ACL
  claim). Bracketing snapshot hashes before and after `effect(intent)` detect
  persistent changes only.
- Closes the `assess` -> `apply` TOCTOU for the pinned immutable subject
  materialization at `subject_root`, the `SessionReview` chain, the persisted
  Bridge plan/manifest/provenance records, and the canonical tip intake by
  holding the review-then-job flock fence across re-verification,
  directory-relative `O_NOFOLLOW` byte reads, snapshot creation, final live
  re-read, and `apply_intent` commit.
- `effect(intent)` receives NO live descriptors, NO subject pathname, and NO
  absolute snapshot pathname; it receives `intent['snapshot_dir_fd']` (an
  `os.dup` of the verified snapshot directory fd allocated before `apply_intent`
  commits; the callback owns it upon handoff and MUST close it on every exit,
  while `apply` closes it on any exit before handoff and never after handoff),
  `intent['snapshot_manifest']`
  (sorted relative POSIX file names), and `intent['subject_digest']` plus
  job/review/attempt/operation/decision metadata. The callback must open
  manifest files using `dir_fd`-relative `O_NOFOLLOW` opens.
- Snapshot lifecycle is governed by durable state: no intent recorded ->
  abandoned (delete only this invocation's directory, or the operation's
  stray entries discovered by an exact retry under the review fence); intent
  durable and not applied -> confirmed suspension (unresolved) and the snapshot
  retained as evidence; applied (or exact replay of applied) -> delete the
  recorded directory. Every failure after an apply_intent attempt is settled
  from durable state first, and `recover()` applies the same rules after a crash.
  A store that stays unwritable keeps the attempt unconfirmed: the call holds
  `unresolved_unconfirmed` (never success) until a writable store settles it.
- No automatic retry of `effect` ever occurs. Retrying with the SAME
  `operation_ids` reconciles from the durable log without re-running `effect`
  (even if `subject_root` is later absent); a different UUID pair while in
  `apply-intent` holds with `reconciliation_required` or `contradictory_operation`.
"""

try:
    from . import durable_fs
except ImportError:
    import durable_fs
from dataclasses import asdict, dataclass
from contextlib import ExitStack, contextmanager
import fcntl
import hashlib
import inspect
import json
import math
import os
from pathlib import Path
import re
import stat
import time
import uuid

from . import review_jobs as jobs
from . import review_snapshot as capture
from .review_completion import (
    Admission,
    Decision,
    Job,
    Observation,
    Preconditions,
    Status,
    _parse,
    _verify_review,
    binding_digest,
)
from .session_review import (
    ReviewTipIntakeError,
    SessionReview,
    _live_digest,
    _read_intake_file,
    _require_contiguous_intake,
    review_lock,
)


class Hold(Exception):
    """Fail closed; messages contain bounded codes, never private payloads."""

    def __init__(self, code):
        self.code = code
        super().__init__(code)


@dataclass(frozen=True)
class Receipt:
    job_state: dict
    reconciled: bool = False
    apply_receipt_sha256: str | None = None
    in_progress: bool = False


def _owned_dir(info, *, mode_mask=0o077):
    if (info.st_uid != os.getuid() or not stat.S_ISDIR(info.st_mode)
            or info.st_mode & mode_mask):
        raise Hold('unsafe_storage')


def _validate_inputs(decision, review, expected_revision, generation,
                     operation_ids, effect, verifier):
    if (type(decision) is not Decision or decision.status != Status.ELIGIBLE
            or decision.preconditions is None):
        raise Hold('decision_not_eligible')
    pre = decision.preconditions
    if (type(pre) is not Preconditions
            or type(pre.observation) is not Observation
            or type(pre.job) is not Job):
        raise Hold('malformed_decision')
    if (type(expected_revision) is not int or type(generation) is not int
            or not callable(effect)):
        raise Hold('invalid_apply_input')
    verify_fn = (verifier.verify
                 if hasattr(verifier, 'verify') and callable(verifier.verify)
                 else verifier)
    if not callable(verify_fn):
        raise Hold('verification_required')
    if type(review) is not SessionReview or review._provenance_verifier is None:
        raise Hold('untrusted_review')
    ids = _operation_ids(operation_ids)
    return pre, ids, jobs.digest(asdict(decision)), verify_fn


def _operation_ids(operation_ids):
    try:
        ids = json.loads(jobs._bytes(operation_ids))
        jobs._keys(ids, 'apply_intent record_applied')
        for value in ids.values():
            jobs._uuid(value)
    except jobs.Hold as exc:
        raise Hold(str(exc)) from None
    except (TypeError, ValueError):
        raise Hold('invalid_apply_input') from None
    if len(set(ids.values())) != 2:
        raise Hold('operation_identity_reuse')
    return ids


_SNAP_NAME_RE = re.compile(r'^[0-9a-f-]{36}\.[0-9a-f]{32}$')
_LIVENESS_NAME_RE = re.compile(r'^[0-9a-f-]{36}\.[0-9a-f-]{36}\.liveness$')


def _liveness_name(attempt_id, apply_operation_id):
    return f"{attempt_id}.{apply_operation_id}.liveness"


def _acquire_liveness(snap_base_fd, snap_base_ident, liveness_name):
    if not _LIVENESS_NAME_RE.fullmatch(liveness_name):
        raise Hold('invalid_liveness_file')
    _verify_snapshot_parent(snap_base_fd, snap_base_ident)
    try:
        fd = durable_fs.open_fd_lock(
            liveness_name,
            os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK,
            0o600,
            dir_fd=snap_base_fd,
        )
    except OSError:
        raise Hold('unsafe_storage') from None
    try:
        info = os.fstat(fd)
        if (info.st_uid != os.getuid() or not stat.S_ISREG(info.st_mode)
                or info.st_nlink != 1 or info.st_mode & 0o077):
            raise Hold('unsafe_storage')
        os.fsync(snap_base_fd)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Hold('reconciliation_required') from None
        except OSError:
            raise Hold('unsafe_storage') from None
        return fd
    except BaseException:
        _close_quietly(fd)
        raise


def _release_liveness(snap_base_fd, snap_base_ident, liveness_name, liveness_fd, *, unlink=True):
    if liveness_fd is None:
        return
    if unlink and liveness_name is not None and _LIVENESS_NAME_RE.fullmatch(liveness_name):
        try:
            _verify_snapshot_parent(snap_base_fd, snap_base_ident)
            durable_fs.unlink_entry_durable(liveness_name, dir_fd=snap_base_fd)
            os.fsync(snap_base_fd)
        except (Hold, OSError):
            pass
    _close_quietly(liveness_fd)


def _probe_liveness(snap_base_fd, snap_base_ident, liveness_name):
    """Return 'live' if an exclusive flock is held on liveness_name, else 'crashed'."""
    if not isinstance(liveness_name, str) or not _LIVENESS_NAME_RE.fullmatch(liveness_name):
        raise Hold('contradictory_operation')
    _verify_snapshot_parent(snap_base_fd, snap_base_ident)
    try:
        fd = durable_fs.open_fd_lock(liveness_name, os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK,
                     dir_fd=snap_base_fd)
    except FileNotFoundError:
        return 'crashed'
    except OSError:
        raise Hold('unsafe_storage') from None
    try:
        info = os.fstat(fd)
        if (info.st_uid != os.getuid() or not stat.S_ISREG(info.st_mode)
                or info.st_nlink != 1 or info.st_mode & 0o077):
            raise Hold('unsafe_storage')
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return 'live'
        except OSError:
            raise Hold('unsafe_storage') from None
        try:
            durable_fs.unlink_entry_durable(liveness_name, dir_fd=snap_base_fd)
            os.fsync(snap_base_fd)
        except OSError:
            pass
        return 'crashed'
    finally:
        _close_quietly(fd)


def _pin_snapshot_parent(store):
    try:
        store_fd = os.open(store.root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError:
        raise Hold('unsafe_storage') from None
    try:
        snap_base_fd, ident = _open_snapshot_parent(store, store_fd)
    except BaseException:
        _close_quietly(store_fd)
        raise
    # Both descriptors stay under cleanup until ownership transfers to the caller.
    try:
        os.close(store_fd)
    except OSError:
        _close_quietly(snap_base_fd)
        raise Hold('unsafe_storage') from None
    return snap_base_fd, ident, store.root / 'snapshots'


def _close_quietly(fd):
    try:
        os.close(fd)
    except OSError:
        pass


def _open_snapshot_parent(store, store_fd):
    snap_base_fd = None
    try:
        sinfo = os.fstat(store_fd)
        _owned_dir(sinfo)
        if store._root_identity is None:
            store._root_identity = (sinfo.st_dev, sinfo.st_ino)
        elif (sinfo.st_dev, sinfo.st_ino) != store._root_identity:
            raise Hold('unsafe_storage')
        try:
            durable_fs.mkdir_entry_durable('snapshots', 0o700, dir_fd=store_fd)
            os.fsync(store_fd)
        except FileExistsError:
            pass
        snap_base_fd = durable_fs.open_fd_durable(
            'snapshots', os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=store_fd)
        binfo = os.fstat(snap_base_fd)
        _owned_dir(binfo)
        ident = (binfo.st_dev, binfo.st_ino)
        if store._snapshot_parent_identity is None:
            store._snapshot_parent_identity = ident
        elif ident != store._snapshot_parent_identity:
            raise Hold('unsafe_storage')
        return snap_base_fd, ident
    except BaseException as exc:
        if snap_base_fd is not None:
            _close_quietly(snap_base_fd)
        if isinstance(exc, OSError):
            raise Hold('unsafe_storage') from None
        raise


def _verify_snapshot_parent(snap_base_fd, snap_base_ident):
    try:
        info = os.fstat(snap_base_fd)
    except OSError:
        raise Hold('unsafe_storage') from None
    _owned_dir(info)
    if (info.st_dev, info.st_ino) != snap_base_ident:
        raise Hold('unsafe_storage')


def _reconcile_from_log(store, pre, intent_data, ids, expected_revision,
                        generation, snap_base_fd, snap_base_ident, *, review=None):
    hold_exc = None
    store_code = None
    result = None
    cleanup_snap = None
    probe_target = None
    try:
        with store._locked() as (db, _):
            try:
                s, operations, reserved, _, _ = store._read_full(db)
                attempt = s.get('attempt')
                if ids['apply_intent'] in operations:
                    if not attempt:
                        raise Hold('contradictory_operation')
                    if review is not None:
                        _verify_staged_review_binding(review, store, s, operations)
                    actual_op = operations[ids['apply_intent']]
                    actual_data = actual_op.get('data') if isinstance(actual_op, dict) else None
                    recorded_snap = actual_data.get('snapshot_dir') if isinstance(actual_data, dict) else None
                    if not isinstance(recorded_snap, str) or not _SNAP_NAME_RE.fullmatch(recorded_snap):
                        raise Hold('contradictory_operation')
                    expected_liveness = _liveness_name(attempt['attempt_id'], ids['apply_intent'])
                    recorded_liveness = actual_data.get('liveness_file') if isinstance(actual_data, dict) else None
                    if recorded_liveness != expected_liveness:
                        raise Hold('contradictory_operation')
                    expected_intent = json.loads(jobs._bytes(dict(
                        operation_id=ids['apply_intent'],
                        action='apply_intent',
                        expected_revision=expected_revision,
                        generation=generation,
                        token=attempt['token'],
                        data=dict(intent_data, snapshot_dir=recorded_snap, liveness_file=expected_liveness),
                    )))
                    if jobs._bytes(expected_intent) != jobs._bytes(actual_op):
                        raise Hold('contradictory_operation')
                    if ids['record_applied'] in operations:
                        rec_op = operations[ids['record_applied']]
                        if (rec_op.get('action') != 'record_applied'
                                or rec_op.get('expected_revision') != expected_revision + 1
                                or rec_op.get('generation') != generation
                                or rec_op.get('token') != attempt['token']
                                or rec_op.get('data', {}).get('apply_operation_id') != ids['apply_intent']):
                            raise Hold('contradictory_operation')
                        if s.get('state') == 'applied':
                            cleanup_snap = recorded_snap
                    if s.get('state') == 'apply-intent':
                        probe_target = (s, expected_liveness, attempt['token'], attempt['attempt_id'], recorded_snap)
                    else:
                        # Terminal result (and any snapshot cleanup below) needs durable state.
                        store._sync_committed()
                        result = (
                            Receipt(
                                job_state=s,
                                reconciled=True,
                                apply_receipt_sha256=attempt.get('apply_receipt_sha256'),
                            ),
                            attempt['token'],
                            None,
                            attempt['attempt_id'],
                        )
                else:
                    if s['state'] == 'apply-intent' or s['unresolved']:
                        raise Hold('reconciliation_required')
                    if (ids['apply_intent'] in reserved
                            or ids['record_applied'] in operations
                            or ids['record_applied'] in reserved):
                        raise Hold('operation_identity_reuse')
                    attempt, _ = _check_preconditions(
                        s, pre, expected_revision, generation)
                    stage_ops = [
                        op for op in operations.values()
                        if isinstance(op, dict)
                        and op.get('action') == 'stage'
                        and op.get('generation') == generation
                        and op.get('token') == attempt['token']
                    ]
                    if len(stage_ops) != 1:
                        raise Hold('missing_staging_binding')
                    result = (None, attempt['token'], stage_ops[0], attempt['attempt_id'])
            except Hold as exc:
                hold_exc = exc
    except jobs.Hold as exc:
        store_code = str(exc)
    # R16 item 7: fresh holds raised after their handlers, never a captured or chained exception.
    if store_code is not None:
        raise Hold(store_code) from None
    if hold_exc is not None:
        raise Hold(hold_exc.code) from None
    if probe_target is not None:
        s, liveness_name, token, attempt_id, probe_snap = probe_target
        # R16 item 6: the exact-replay probe, its crash suspension and the fence cleanup run deferred.
        with jobs._masked_signals():
            if _probe_liveness(snap_base_fd, snap_base_ident, liveness_name) == 'live':
                return (
                    Receipt(job_state=s, reconciled=True, in_progress=True),
                    token,
                    None,
                    attempt_id,
                )
            confirmed = _suspend_unresolved(
                store, s['revision'], s['generation'], token,
                intent_binding=(ids['apply_intent'], ids['record_applied'], probe_snap))
        return (
            Receipt(job_state=confirmed, reconciled=True, in_progress=False),
            token,
            None,
            attempt_id,
        )
    if cleanup_snap is not None:
        _cleanup_snapshot_dirfd(snap_base_fd, snap_base_ident, cleanup_snap)
    return result


def _pin_subject_root(subject_root):
    try:
        fd = os.open(subject_root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError:
        raise Hold('invalid_subject_root') from None
    try:
        info = os.fstat(fd)
        _owned_dir(info)
        linfo = os.lstat(subject_root)
        if (linfo.st_dev, linfo.st_ino) != (info.st_dev, info.st_ino):
            raise Hold('invalid_subject_root')
        root_path = Path(subject_root).resolve(strict=True)
        return fd, root_path, (info.st_dev, info.st_ino)
    except Hold:
        os.close(fd)
        raise
    except OSError:
        os.close(fd)
        raise Hold('invalid_subject_root') from None


def _sync_dir(path):
    dfd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(dfd)
    finally:
        os.close(dfd)


def _read_fd_all(fd):
    chunks = []
    while True:
        block = os.read(fd, 65536)
        if not block:
            break
        chunks.append(block)
    return b''.join(chunks)


def _read_pinned_bytes(manifest, root_fd, root_path, root_ident, subject_root,
                       *, expected_file_idents=None):
    try:
        rinfo = os.fstat(root_fd)
        _owned_dir(rinfo)
        if (rinfo.st_dev, rinfo.st_ino) != root_ident:
            raise Hold('subject_root_mismatch')
        cur_root = os.lstat(subject_root)
    except Hold:
        raise
    except OSError:
        raise Hold('invalid_subject_root') from None
    if (cur_root.st_dev, cur_root.st_ino) != root_ident:
        raise Hold('subject_root_mismatch')
    file_bytes = {}
    rel_files = []
    file_idents = {}
    for entry in manifest['files']:
        p = Path(entry['path'])
        if not p.is_absolute() or not p.is_relative_to(root_path):
            raise Hold('subject_root_mismatch')
        rel = p.relative_to(root_path)
        if not rel.parts or any(part in ('', '.', '..') for part in rel.parts):
            raise Hold('subject_root_mismatch')
        cur_fd = root_fd
        opened_dirs = []
        try:
            for part in rel.parts[:-1]:
                try:
                    next_fd = os.open(
                        part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                        dir_fd=cur_fd)
                except OSError:
                    raise Hold('subject_root_mismatch') from None
                opened_dirs.append(next_fd)
                cur_fd = next_fd
                try:
                    _owned_dir(os.fstat(cur_fd))
                except (Hold, OSError):
                    raise Hold('subject_root_mismatch') from None
            try:
                ffd = os.open(
                    rel.parts[-1],
                    os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                    dir_fd=cur_fd)
            except OSError:
                raise Hold('missing_subject_file') from None
            try:
                finfo = os.fstat(ffd)
                if (finfo.st_uid != os.getuid()
                        or not stat.S_ISREG(finfo.st_mode)
                        or finfo.st_nlink != 1
                        or finfo.st_mode & 0o277):
                    raise Hold('mutable_or_unsafe_subject_file')
                ident = (finfo.st_dev, finfo.st_ino)
                if (expected_file_idents is not None
                        and ident != expected_file_idents.get(str(p))):
                    raise Hold('subject_digest_mismatch')
                raw = _read_fd_all(ffd)
            except Hold:
                raise
            except OSError:
                raise Hold('missing_subject_file') from None
            finally:
                os.close(ffd)
        finally:
            for dfd in reversed(opened_dirs):
                try:
                    os.close(dfd)
                except OSError:
                    pass
        file_bytes[str(p)] = raw
        rel_files.append((str(p), rel, raw))
        file_idents[str(p)] = ident
    return file_bytes, rel_files, file_idents


def _rmtree_dirfd(parent_fd, name):
    try:
        dfd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent_fd)
    except OSError:
        try:
            durable_fs.rmdir_entry_durable(name, dir_fd=parent_fd)
        except OSError:
            try:
                durable_fs.unlink_entry_durable(name, dir_fd=parent_fd)
            except OSError:
                pass
        return
    try:
        try:
            os.fchmod(dfd, 0o700)
        except OSError:
            pass
        for entry in os.listdir(dfd):
            try:
                durable_fs.unlink_entry_durable(entry, dir_fd=dfd)
            except OSError:
                _rmtree_dirfd(dfd, entry)
    finally:
        try:
            os.close(dfd)
        except OSError:
            pass
    try:
        durable_fs.rmdir_entry_durable(name, dir_fd=parent_fd)
    except OSError:
        pass


def _cleanup_snapshot_dirfd(snap_base_fd, snap_base_ident, snap_name):
    if snap_name is None or not _SNAP_NAME_RE.fullmatch(snap_name):
        return
    try:
        _verify_snapshot_parent(snap_base_fd, snap_base_ident)
    except Hold:
        return
    _rmtree_dirfd(snap_base_fd, snap_name)
    try:
        os.fsync(snap_base_fd)
    except OSError:
        pass


def _close_all_fds(fds):
    first_err = None
    for dfd in reversed(fds):
        try:
            os.close(dfd)
        except OSError as exc:
            if first_err is None:
                first_err = exc
    return first_err


def _write_snapshot(snap_base_fd, snap_base_ident, snap_name, rel_files):
    _verify_snapshot_parent(snap_base_fd, snap_base_ident)
    snap_fd = None
    created_dirs = []
    existed_before = False
    try:
        try:
            durable_fs.mkdir_entry_durable(snap_name, 0o700, dir_fd=snap_base_fd)
        except FileExistsError:
            existed_before = True
            raise
        snap_fd = os.open(
            snap_name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=snap_base_fd)
        _owned_dir(os.fstat(snap_fd))
        for _, rel, raw in rel_files:
            cur_fd = snap_fd
            opened_here = []
            inner_err = None
            try:
                cur_rel = Path()
                for part in rel.parts[:-1]:
                    cur_rel = cur_rel / part
                    try:
                        durable_fs.mkdir_entry_durable(part, 0o700, dir_fd=cur_fd)
                        created_dirs.append(cur_rel)
                    except FileExistsError:
                        pass
                    sub_fd = os.open(
                        part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                        dir_fd=cur_fd)
                    opened_here.append(sub_fd)
                    _owned_dir(os.fstat(sub_fd))
                    cur_fd = sub_fd
                wfd = durable_fs.open_fd_durable(
                    rel.parts[-1],
                    os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                    0o400,
                    dir_fd=cur_fd,
                )
                try:
                    view = memoryview(raw)
                    while view:
                        written = durable_fs.write_fragment(wfd, view)
                        view = view[written:]
                    os.fsync(wfd)
                finally:
                    os.close(wfd)
            except BaseException as exc:
                inner_err = exc
                raise
            finally:
                close_err = _close_all_fds(opened_here)
                if close_err is not None and inner_err is None:
                    raise close_err
        for rel_dir in reversed(created_dirs):
            cur_fd = snap_fd
            opened_here = []
            inner_err = None
            try:
                for part in rel_dir.parts:
                    next_fd = os.open(
                        part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                        dir_fd=cur_fd)
                    opened_here.append(next_fd)
                    _owned_dir(os.fstat(next_fd))
                    cur_fd = next_fd
                os.fsync(cur_fd)
                os.fchmod(cur_fd, 0o500)
            except BaseException as exc:
                inner_err = exc
                raise
            finally:
                close_err = _close_all_fds(opened_here)
                if close_err is not None and inner_err is None:
                    raise close_err
        os.fsync(snap_fd)
        os.fchmod(snap_fd, 0o500)
        os.fsync(snap_base_fd)
        return snap_fd
    except BaseException:
        if snap_fd is not None:
            try:
                os.close(snap_fd)
            except OSError:
                pass
        if not existed_before:
            _cleanup_snapshot_dirfd(snap_base_fd, snap_base_ident, snap_name)
        raise


def _hash_snapshot(snap, snap_fd, root_path, *, close_root=False):
    close_err = False
    try:
        _owned_dir(os.fstat(snap_fd), mode_mask=0o277)
        expected = {}
        for entry in snap['subject_manifest']['files']:
            rel = Path(entry['path']).relative_to(root_path)
            expected[rel] = entry['path']
        snap_bytes = {}
        for rel, orig_path in expected.items():
            cur_fd = snap_fd
            opened_dirs = []
            inner_err = False
            try:
                for part in rel.parts[:-1]:
                    next_fd = os.open(
                        part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                        dir_fd=cur_fd)
                    opened_dirs.append(next_fd)
                    cur_fd = next_fd
                    _owned_dir(os.fstat(cur_fd), mode_mask=0o277)
                ffd = os.open(
                    rel.parts[-1],
                    os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                    dir_fd=cur_fd)
                try:
                    finfo = os.fstat(ffd)
                    if (finfo.st_uid != os.getuid()
                            or not stat.S_ISREG(finfo.st_mode)
                            or finfo.st_nlink != 1
                            or finfo.st_mode & 0o277):
                        raise Hold('subject_digest_mismatch')
                    snap_bytes[orig_path] = _read_fd_all(ffd)
                finally:
                    os.close(ffd)
            except Exception:
                inner_err = True
                raise
            finally:
                close_failed = False
                for dfd in reversed(opened_dirs):
                    try:
                        os.close(dfd)
                    except OSError:
                        close_failed = True
                if close_failed and not inner_err:
                    raise Hold('subject_digest_mismatch')
        seen_files = set()

        def walk_dirfd(dfd, rel_root):
            _owned_dir(os.fstat(dfd), mode_mask=0o277)
            for name in os.listdir(dfd):
                rel_item = (rel_root / name) if rel_root != Path('.') else Path(name)
                try:
                    sub_fd = os.open(
                        name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                        dir_fd=dfd)
                except NotADirectoryError:
                    ffd = os.open(
                        name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                        dir_fd=dfd)
                    try:
                        finfo = os.fstat(ffd)
                        if (finfo.st_uid != os.getuid()
                                or not stat.S_ISREG(finfo.st_mode)
                                or finfo.st_nlink != 1
                                or finfo.st_mode & 0o277):
                            raise Hold('subject_digest_mismatch')
                    finally:
                        os.close(ffd)
                    seen_files.add(rel_item)
                else:
                    walk_err = False
                    try:
                        walk_dirfd(sub_fd, rel_item)
                    except Exception:
                        walk_err = True
                        raise
                    finally:
                        try:
                            os.close(sub_fd)
                        except OSError:
                            if not walk_err:
                                raise Hold('subject_digest_mismatch') from None

        walk_dirfd(snap_fd, Path('.'))
        if seen_files != set(expected):
            raise Hold('subject_digest_mismatch')
        return _live_digest(snap, file_bytes=snap_bytes)
    except Hold:
        close_err = True
        raise
    except Exception:
        close_err = True
        raise Hold('subject_digest_mismatch') from None
    finally:
        if close_root:
            try:
                os.close(snap_fd)
            except OSError:
                if not close_err:
                    raise Hold('subject_digest_mismatch') from None


def _cleanup_from_durable_state(store, ids, snap_base_fd, snap_base_ident, own_snap_name):
    if own_snap_name is None:
        return
    try:
        with store._locked() as (db, _):
            s, operations, _, _, _ = store._read_full(db)
    except Exception:
        return
    op = operations.get(ids['apply_intent'])
    if op is None:
        _cleanup_snapshot_dirfd(snap_base_fd, snap_base_ident, own_snap_name)
        return
    recorded_snap = (op.get('data') or {}).get('snapshot_dir')
    if recorded_snap != own_snap_name:
        _cleanup_snapshot_dirfd(snap_base_fd, snap_base_ident, own_snap_name)
        return
    if s.get('state') == 'applied' and ids['record_applied'] in operations:
        _cleanup_snapshot_dirfd(snap_base_fd, snap_base_ident, recorded_snap)


_VIEW_ATTEMPTS = 3
_VIEW_BACKOFF = 0.02
_FENCE_POLL = 0.01
_DEFAULT_SETTLE_TIMEOUT = 60.0


class _FenceDeadline(Exception):
    """The job fence stayed held past the settle deadline; nothing was written."""


def _settle_budget(value):
    """settle_timeout: a finite number of seconds >= 0 (bool rejected). Else hold before any intent."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise Hold('invalid_settle_timeout')
    try:
        seconds = float(value)
    except OverflowError:
        raise Hold('invalid_settle_timeout') from None
    if not math.isfinite(seconds) or seconds < 0:
        raise Hold('invalid_settle_timeout')
    return seconds


def _sanitized_interrupt(exc):
    """Payload-free stand-in for a BaseException raised by the callback or by receipt serialization.

    Classification is by exact type (never isinstance, never __class__): a subclass or a class that
    reports itself as a builtin is not trusted. Only trusted builtins are constructed. The raised
    class's own __init__ or __str__ may carry data, so that class is never called again.
    """
    if type(exc) is KeyboardInterrupt:
        return KeyboardInterrupt()
    if type(exc) is SystemExit:
        # Read the slot directly: a callback subclass may override `code` with a property.
        code = SystemExit.code.__get__(exc, SystemExit)
        return SystemExit(code if type(code) is int and 0 <= code <= 255 else 1)
    if type(exc) is GeneratorExit:
        return GeneratorExit()
    return Hold('callback_interrupted')


@contextmanager
def _settlement_fence(store, deadline):
    """Acquire the job fence ONCE for a settlement, waiting (LOCK_NB + short sleep) until deadline.

    Readback, record or suspension, and classification all run inside this block, so no other
    holder can slip in between them. Raises _FenceDeadline before any write when another holder
    outlives the deadline. A store answer other than a busy fence is not a wait: the block then runs
    without the fence, and its own reads fail closed.
    """
    with ExitStack() as stack:
        while True:
            try:
                stack.enter_context(store._hold_fence())
                break
            except jobs.Hold as exc:
                if str(exc) != 'store_busy':
                    break
                if time.monotonic() >= deadline:
                    raise _FenceDeadline() from None
            except OSError:
                if time.monotonic() >= deadline:
                    raise _FenceDeadline() from None
            time.sleep(min(_FENCE_POLL, max(0.0, deadline - time.monotonic())))
        try:
            yield
        finally:
            try:
                stack.close()
            except OSError:
                pass


def _settle_outcome(fn, *args, **kwargs):
    """Run one settlement step. Returns (value, None), or (None, code) for a Hold.

    The Hold's code is captured here, inside the call, so no context from a failing step chains
    onto the caller's replacement. Callers raise that replacement only after their own except
    block has exited.
    """
    try:
        return fn(*args, **kwargs), None
    except Hold as exc:
        return None, exc.code


def _durable_view_status(store, *, sync=False):
    """((state, operations), saw_busy_only) read under the job fence.

    A busy fence is retried briefly. Any other failure is UNKNOWN to the caller,
    never absent: the caller must then decide through the CAS-guarded suspension.
    With sync=True the DB file and directory are fsynced under the same fence hold,
    and a failed sync holds 'durability_unconfirmed' (never a durable view).
    """
    busy_only = True
    for attempt in range(_VIEW_ATTEMPTS):
        try:
            with store._locked() as (db, _):
                s, operations, _, _, _ = store._read_full(db)
                if sync:
                    store._sync_committed()
            return (s, operations), False
        except jobs.Hold as exc:
            if str(exc) == 'durability_unconfirmed':
                raise Hold('durability_unconfirmed') from None
            if str(exc) != 'store_busy':
                return None, False
        except Exception:
            return None, False
        time.sleep(_VIEW_BACKOFF * (attempt + 1))
    return None, busy_only


def _synced_view(store):
    """((state, operations) | None, code | None): read and synced under the held fence.

    When _read_full succeeds and _sync_committed fails, the read view is still returned
    alongside the failure code so _suspend_unresolved can carry a confirmed intent to one CAS.
    """
    view = None
    try:
        with store._locked() as (db, _):
            s, operations, _, _, _ = store._read_full(db)
            view = (s, operations)
            store._sync_committed()
        return view, None
    except jobs.Hold as exc:
        return view, str(exc)
    except Exception:
        return view, 'storage_or_contract_failure' if view is not None else None


def _durable_view(store, *, sync=False):
    """(state, operations) read under the job fence, or None when unreadable."""
    view, _ = _durable_view_status(store, sync=sync)
    return view


def _suspend_unresolved(store, revision, generation, token, *,
                        intent_binding=None, deadline=None, busy_code=None, terminal=None):
    """Confirmed settlement of an attempt whose apply_intent is committed, under one fence acquisition.

    Until the deadline, each round reads the durable state synced: a failed read is never taken as
    absence. `terminal(state, operations)` may decide the outcome (a non-None return) first. A
    suspended, unresolved state carrying this token is confirmed. Only an intent-only state earns
    the exact suspension CAS, which reuses one operation UUID, so a lost acknowledgement replays.
    Anything else holds. The deadline is the caller's ORIGINAL settle deadline: no fixed round count.
    On expiry the caller's busy_code is raised (apply: settlement_pending, R3); without one, the
    last failure decides between durability_unconfirmed and unresolved_unconfirmed.
    """
    if deadline is None:
        deadline = time.monotonic() + _VIEW_ATTEMPTS * _VIEW_BACKOFF * _VIEW_ATTEMPTS
    change_kwargs = dict(
        operation_id=str(uuid.uuid4()),
        expected_revision=revision,
        generation=generation,
        token=token,
    )
    if intent_binding is not None:
        change_kwargs['_intent_binding'] = intent_binding
    last_code = None
    expired = False
    try:
        with _settlement_fence(store, deadline):
            attempted = False
            while True:
                view, last_code = _synced_view(store)
                synced = last_code is None
                if view is not None:
                    state, operations = view
                    attempt = state.get('attempt') or {}
                    if synced:
                        if terminal is not None:
                            decided = terminal(state, operations)
                            if decided is not None:
                                return decided
                        if (state.get('state') == 'suspended' and state.get('unresolved') is True
                                and attempt.get('token') == token and 'apply_intent' in attempt):
                            return state
                        if not (state.get('state') == 'apply-intent' and state.get('unresolved') is False
                                and attempt.get('token') == token and 'apply_intent' in attempt):
                            raise Hold('unresolved_unconfirmed')
                        confirmed_intent = True
                    else:
                        confirmed_intent = (
                            state.get('state') == 'apply-intent' and state.get('unresolved') is False
                            and attempt.get('token') == token and 'apply_intent' in attempt
                        )
                else:
                    confirmed_intent = False
                # R16/R17 item 2: a confirmed active intent always earns one exact CAS, even past
                # the deadline or after a readback sync fault. The deadline bounds retries only.
                if (attempted or not confirmed_intent) and time.monotonic() >= deadline:
                    break
                attempted = True
                try:
                    store.change('suspend', **change_kwargs)
                    failure = None
                except jobs.Hold as exc:
                    failure = str(exc)
                except Exception:
                    failure = None
                if failure == 'contradictory_operation':
                    raise Hold('contradictory_operation')
                last_code = failure
                time.sleep(min(_VIEW_BACKOFF, max(0.0, deadline - time.monotonic())))
    except _FenceDeadline:
        expired = True
    if expired:
        raise Hold(busy_code or 'unresolved_unconfirmed') from None
    if busy_code is not None:
        raise Hold(busy_code)
    raise Hold('durability_unconfirmed' if last_code == 'durability_unconfirmed' else 'unresolved_unconfirmed')


def _discard_abandoned_snapshots(snap_base_fd, snap_base_ident, apply_operation_id):
    """Remove entries named for one apply operation that no intent references.

    Callers hold the review fence and have just seen that no apply_intent exists
    for the operation, so every matching entry is an abandoned pre-commit attempt.
    This is how a failed cleanup becomes recoverable: an exact retry finds it here.
    """
    _verify_snapshot_parent(snap_base_fd, snap_base_ident)
    try:
        names = os.listdir(snap_base_fd)
    except OSError:
        raise Hold('unsafe_storage') from None
    prefix = apply_operation_id + '.'
    for name in names:
        if name.startswith(prefix) and _SNAP_NAME_RE.fullmatch(name):
            _rmtree_dirfd(snap_base_fd, name)
    try:
        os.fsync(snap_base_fd)
    except OSError:
        pass


def _settle_failed_intent(store, ids, expected_revision, generation, token,
                          snap_base_fd, snap_base_ident, own_snap, uncommitted,
                          release_liveness=None, deadline=None):
    """An apply_intent attempt raised. Make its outcome durable, then return.

    Returns normally only when nothing committed (own snapshot removed); the caller
    re-raises its own error. Otherwise the attempt is confirmed suspended, or this
    holds 'unresolved_unconfirmed' and keeps the snapshot for an exact retry.
    """
    if uncommitted:
        # Verification refused, or the fence was busy before any commit was possible.
        if release_liveness is not None:
            release_liveness()
        _cleanup_snapshot_dirfd(snap_base_fd, snap_base_ident, own_snap)
        return
    try:
        with _settlement_fence(store, deadline):
            view = _durable_view(store)
            if view is not None:
                op = view[1].get(ids['apply_intent'])
                data = op.get('data') if isinstance(op, dict) else None
                if (op is None
                        or not isinstance(data, dict)
                        or op.get('token') != token
                        or op.get('generation') != generation
                        or data.get('apply_operation_id') != ids['apply_intent']
                        or data.get('record_operation_id') != ids['record_applied']
                        or data.get('snapshot_dir') != own_snap):
                    if release_liveness is not None:
                        release_liveness()
                    _cleanup_from_durable_state(store, ids, snap_base_fd, snap_base_ident, own_snap)
                    return
            _suspend_unresolved(
                store, expected_revision + 1, generation, token,
                intent_binding=(ids['apply_intent'], ids['record_applied'], own_snap),
                deadline=deadline, busy_code='settlement_pending')
    except _FenceDeadline:
        raise Hold('settlement_pending') from None


def _settle_failed_record(store, ids, expected_revision, generation, token,
                          apply_receipt_sha256, snap_base_fd, snap_base_ident,
                          snap_name, exc, deadline):
    """record_applied raised. Under the held fence, the exact durable record decides.

    Committed: a synced read shows applied with this receipt, the completion is reconciled and
    its snapshot cleaned. Not committed: the exact suspension is confirmed by the same settlement
    loop (retried until the ORIGINAL deadline), then the error is raised. A failed sync is never
    read as absence, so a one-shot fault costs a round, not the settlement.
    """
    def terminal(s, operations):
        if ids['record_applied'] not in operations:
            return None
        record = operations[ids['record_applied']]
        recorded = (operations.get(ids['apply_intent']) or {}).get('data') or {}
        attempt = s.get('attempt') or {}
        if (s.get('state') == 'applied'
                and attempt.get('apply_receipt_sha256') == apply_receipt_sha256
                and (record.get('data') or {}).get('apply_operation_id') == ids['apply_intent']
                and recorded.get('snapshot_dir') == snap_name):
            return Receipt(job_state=s, reconciled=True,
                           apply_receipt_sha256=apply_receipt_sha256)
        raise Hold('contradictory_operation')

    outcome = _suspend_unresolved(
        store, expected_revision + 1, generation, token,
        intent_binding=(ids['apply_intent'], ids['record_applied'], snap_name),
        deadline=deadline, busy_code='settlement_pending', terminal=terminal)
    if isinstance(outcome, Receipt):
        _cleanup_snapshot_dirfd(snap_base_fd, snap_base_ident, snap_name)
        return outcome
    if not issubclass(type(exc), Exception):
        raise exc
    if type(exc) is jobs.Hold:
        raise Hold(str(exc)) from None
    raise Hold('storage_or_contract_failure') from None


def _settle_record(store, deadline, ids, expected_revision, generation, token,
                   apply_receipt_sha256, snap_base_fd, snap_base_ident, snap_name,
                   record_kwargs, checkpoint, settled_holder=None):
    """record_applied and its settlement under ONE fence acquisition bounded by deadline.

    Returns (receipt, snapshot name for the caller to clean). A committed record names its
    snapshot for cleanup; a failed record is settled here from durable state and returns None.
    Raises Hold('settlement_pending') before any write when the fence outlives the deadline.
    """
    try:
        with _settlement_fence(store, deadline):
            try:
                rec = store._record_applied(**record_kwargs)
                if settled_holder is not None:
                    settled_holder[0] = True
            except BaseException as exc:
                pending = None
                try:
                    reconciled = _settle_failed_record(
                        store, ids, expected_revision, generation, token,
                        apply_receipt_sha256, snap_base_fd, snap_base_ident, snap_name, exc, deadline)
                    if settled_holder is not None:
                        settled_holder[0] = True
                except Hold as settle_exc:
                    if settled_holder is not None:
                        settled_holder[0] = True
                    if settle_exc.code == 'settlement_pending':
                        pending = settle_exc
                    raise
                finally:
                    # R16 item 4: the seam runs only after the settlement has completed, so an
                    # error raised here cannot bypass the reconciliation above.
                    if checkpoint is not None:
                        try:
                            checkpoint('after_settled')
                        except Exception as cp_exc:
                            if pending is not None:
                                pending.checkpoint_error = cp_exc
                            else:
                                raise
                if not issubclass(type(exc), Exception):
                    raise
                return reconciled, None
            if checkpoint is not None:
                checkpoint('after_settled')
            return Receipt(
                job_state=rec.state,
                reconciled=rec.reconciled,
                apply_receipt_sha256=apply_receipt_sha256,
            ), snap_name
    except _FenceDeadline:
        raise Hold('settlement_pending') from None


@dataclass(frozen=True)
class Recovery:
    outcome: str  # 'abandoned' | 'live' | 'suspended' | 'applied'
    job_state: dict


def _verify_staged_review_binding(review, store, s, operations):
    if s.get('review_id') != review.review_id:
        raise Hold('job_precondition_mismatch')
    attempt = s.get('attempt') or {}
    if not attempt or not attempt.get('token'):
        raise Hold('missing_staging_binding')
    reviews_dir = review.path.parent
    bridge_root = reviews_dir.parent
    if reviews_dir.name != 'reviews':
        raise Hold('missing_staging_binding')
    try:
        _owned_dir(os.lstat(reviews_dir))
        bridge_info = os.lstat(bridge_root)
        _owned_dir(bridge_info)
        store_info = os.lstat(store.root)
        _owned_dir(store_info)
    except (Hold, OSError):
        raise Hold('missing_staging_binding') from None
    raw_plan = plan = roots = stage_data = None
    try:
        raw_plan, plan = _read_safe_json(bridge_root / 'intent.json')
        if (type(plan) is not dict
                or raw_plan != jobs._bytes(plan)
                or plan.get('job_id') != s.get('job_id')
                or plan.get('admission_digest') != (s.get('envelope') or {}).get('admission_digest')
                or plan.get('token') != attempt.get('token')):
            raise Hold('missing_staging_binding')
        stage_ops = [
            op for op in operations.values()
            if isinstance(op, dict)
            and op.get('action') == 'stage'
            and op.get('operation_id') == plan.get('operation_id')
            and op.get('token') == attempt.get('token')
            and op.get('generation') == plan.get('generation')
        ]
        if len(stage_ops) != 1:
            raise Hold('missing_staging_binding')
        roots = plan.get('roots')
        if (not isinstance(roots, list) or len(roots) != 3
                or roots[0] != [str(bridge_root), bridge_info.st_dev, bridge_info.st_ino]
                or roots[2] != [str(store.root), store_info.st_dev, store_info.st_ino]):
            raise Hold('missing_staging_binding')
        stage_data = stage_ops[0].get('data') or {}
        if (stage_data.get('bridge_root') != roots[0]
                or stage_data.get('plan_digest') != jobs.digest(plan)):
            raise Hold('missing_staging_binding')
    finally:
        raw_plan = plan = roots = stage_data = None


def recover(store, operation_ids, *, review):
    """Crash recovery for one apply attempt, decided from durable state + liveness.

    'abandoned': no apply_intent exists for the operation; its stray snapshot
    directories are removed under the review -> job fence.
    'live': apply_intent committed and the attempt's liveness lock is still held;
    recovery touches nothing.
    'suspended': apply_intent committed, record_applied did not, and the liveness
    lock is not held (crashed or missing); the attempt is confirmed suspended and
    unresolved. The effect is never re-run here.
    'applied': record_applied committed; the recorded snapshot is removed.
    """
    if type(review) is not SessionReview or review._provenance_verifier is None:
        raise Hold('untrusted_review')
    ids = _operation_ids(operation_ids)
    # R2 (R15 item 5): the review lock, its release and the journal helper run with the masked
    # signals deferred. The mask is taken before the lock is acquired and released after the
    # lock is closed, so an interrupt cannot strand the flock or split a journal recovery.
    with jobs._masked_signals():
        snap_base_fd, snap_base_ident, _ = _pin_snapshot_parent(store)
        try:
            with review_lock(review, hold_cls=Hold, busy_code='review_busy',
                             io_code='unsafe_review_lock'):
                suspend_target = None
                recovered_journal = False
                for attempt_idx in range(_VIEW_ATTEMPTS):
                    hold_code = None
                    try:
                        while True:
                            try:
                                with store._locked() as (db, _):
                                    try:
                                        s, operations, _, _, _ = store._read_full(db)
                                        _verify_staged_review_binding(review, store, s, operations)
                                        op = operations.get(ids['apply_intent'])
                                        if op is None:
                                            store._sync_committed()
                                            _discard_abandoned_snapshots(
                                                snap_base_fd, snap_base_ident, ids['apply_intent'])
                                            return Recovery('abandoned', s)
                                        data = op.get('data') if isinstance(op, dict) else None
                                        if (not isinstance(data, dict)
                                                or data.get('apply_operation_id') != ids['apply_intent']
                                                or data.get('record_operation_id') != ids['record_applied']):
                                            raise Hold('contradictory_operation')
                                        attempt = s.get('attempt') or {}
                                        expected_liveness = (
                                            _liveness_name(attempt['attempt_id'], ids['apply_intent'])
                                            if attempt.get('attempt_id') else None
                                        )
                                        if data.get('liveness_file') != expected_liveness:
                                            raise Hold('contradictory_operation')
                                        if ids['record_applied'] in operations:
                                            if s.get('state') != 'applied' or attempt.get('apply_receipt_sha256') is None:
                                                raise Hold('contradictory_operation')
                                            store._sync_committed()
                                            _cleanup_snapshot_dirfd(
                                                snap_base_fd, snap_base_ident, data.get('snapshot_dir'))
                                            return Recovery('applied', s)
                                        if s.get('state') == 'suspended' and s.get('unresolved') is True:
                                            store._sync_committed()
                                            return Recovery('suspended', s)
                                        if _probe_liveness(snap_base_fd, snap_base_ident, expected_liveness) == 'live':
                                            return Recovery('live', s)
                                        suspend_target = (
                                            s['revision'],
                                            s['generation'],
                                            attempt.get('token'),
                                            (ids['apply_intent'], ids['record_applied'], data.get('snapshot_dir')),
                                        )
                                    except Hold as exc:
                                        hold_code = exc.code
                                break
                            except jobs.Hold as exc:
                                if str(exc) == 'durability_unconfirmed':
                                    raise Hold('durability_unconfirmed') from None
                                if str(exc) == 'unfinished_storage_transaction' and not recovered_journal:
                                    recovered_journal = True
                                    store._recover_interrupted_transaction()
                                    continue
                                raise
                        if hold_code is not None:
                            raise Hold(hold_code) from None
                        break
                    except jobs.Hold as exc:
                        if str(exc) != 'store_busy' or attempt_idx == _VIEW_ATTEMPTS - 1:
                            if str(exc) == 'store_corrupt':
                                raise Hold('store_corrupt') from None
                            raise Hold('reconciliation_required') from exc
                    time.sleep(_VIEW_BACKOFF * (attempt_idx + 1))
                rev, gen, tok, binding = suspend_target
                confirmed = _suspend_unresolved(store, rev, gen, tok, intent_binding=binding)
                return Recovery('suspended', confirmed)
        finally:
            _close_quietly(snap_base_fd)


def _check_preconditions(s, pre, expected_revision, generation):
    if s['state'] == 'apply-intent' or s['unresolved']:
        raise Hold('reconciliation_required')
    if s['stopped']:
        raise Hold('owner_stopped')
    if s['revision'] != expected_revision or s['generation'] != generation:
        raise Hold('stale_revision_or_generation')
    if s['state'] != 'invocation-started':
        raise Hold('invalid_transition')
    attempt = s.get('attempt')
    if not attempt or 'reaped_exit' not in attempt:
        raise Hold('missing_reaped_exit')
    if attempt['reaped_exit'].get('exit_code') != 0:
        raise Hold('nonzero_exit')
    env = s['envelope']
    adm = env['admission']
    obs, job = pre.observation, pre.job
    if (env['admission_digest'] != job.admission_digest
            or job.admission_digest != obs.admission_digest
            or s['review_id'] != job.review_id
            or adm['task_id'] != obs.task_id
            or adm['dispatch_uuid'] != obs.dispatch_uuid
            or adm['prompt_sha256'] != obs.prompt_sha256
            or adm['editor_identity'] != obs.editor_identity
            or adm['editor_binding_digest'] != obs.editor_binding_digest
            or adm['config_digest'] != obs.config_digest
            or s['generation'] != obs.owner_stop_generation
            or obs.owner_stop_generation != adm['owner_stop_generation']
            or attempt.get('local_subject_digest') != pre.subject_digest
            or pre.subject_digest != job.subject_digest):
        raise Hold('job_precondition_mismatch')
    return attempt, adm


def _check_tip_intake(review, review_head, rows):
    if not review.intake_path.exists():
        raise Hold('review_intake_absent')
    try:
        entries = _read_intake_file(review.review_id, review.intake_path)
        _require_contiguous_intake(review.review_id, entries)
    except ReviewTipIntakeError:
        raise Hold('review_intake_inconsistent') from None
    if not entries:
        raise Hold('review_intake_inconsistent')
    tip = entries[-1]
    if (not rows or rows[-1]['record_hash'] != tip['record_hash']
            or rows[-1]['seq'] != tip['chain_seq']
            or rows[-1]['kind'] != tip['record_kind']):
        raise Hold('review_intake_inconsistent')
    if tip['record_hash'] != review_head:
        raise Hold('review_head_mismatch')
    return tip


def _verifier_accepts_tip(verify_fn):
    try:
        sig = inspect.signature(verify_fn)
    except (TypeError, ValueError):
        return False
    for param in sig.parameters.values():
        if param.kind == inspect.Parameter.VAR_KEYWORD:
            return True
        if param.name == 'tip' and param.kind in (
                inspect.Parameter.POSITIONAL_OR_KEYWORD,
                inspect.Parameter.KEYWORD_ONLY):
            return True
    return False


def _read_safe_json(path, max_bytes=capture.MAX_MANIFEST):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        raise Hold('missing_staging_binding') from None
    try:
        info = os.fstat(fd)
        if (info.st_uid != os.getuid()
                or not stat.S_ISREG(info.st_mode)
                or info.st_nlink != 1
                or info.st_mode & 0o077
                or info.st_size > max_bytes):
            raise Hold('missing_staging_binding')
        raw = _read_fd_all(fd)
    except Hold:
        raise
    except OSError:
        raise Hold('missing_staging_binding') from None
    finally:
        try:
            os.close(fd)
        except OSError:
            pass
    if len(raw) > max_bytes:
        raise Hold('missing_staging_binding')
    try:
        decoded = json.loads(raw.decode('utf-8'))
    except Exception:
        pass
    else:
        return raw, decoded
    # R16 item 7: raised after the handler exits. A parse error raised inside it would stay in
    # __context__ even with `from None`, and its .doc carries the private plan bytes.
    raw = None
    raise Hold('missing_staging_binding')


def _check_review_and_subject(review, store, s, attempt, adm, pre, root_fd,
                              root_path, root_ident, subject_root, stage_op):
    if review.review_id != pre.job.review_id:
        raise Hold('job_precondition_mismatch')
    rows = review.rows
    _check_tip_intake(review, pre.review_head, rows)
    snaps = review.snapshots()
    if not snaps:
        raise Hold('invalid_subject_manifest')
    snap = snaps[-1]
    ev_manifest = (snap or {}).get('evidence_manifest')
    if (type(ev_manifest) is not dict
            or set(ev_manifest) != {
                'schema', 'artifact_id', 'local_job', 'local_job_digest',
                'materialization', 'provenance_receipt',
                'original_request_sha256', 'parent_ref', 'plan_digest',
            }):
        raise Hold('missing_staging_binding')
    env = s['envelope']
    try:
        plan_digest = ev_manifest.get('plan_digest')
        if type(plan_digest) is not str:
            raise Hold('missing_staging_binding')
        jobs._hash(plan_digest)
    except jobs.Hold:
        raise Hold('missing_staging_binding') from None
    if (type(ev_manifest.get('schema')) is not int
            or ev_manifest.get('schema') != 1
            or ev_manifest.get('artifact_id') != env['artifact_sha256']
            or ev_manifest.get('original_request_sha256') != env['original_request_sha256']
            or ev_manifest.get('parent_ref') != env['parent_ref']
            or ev_manifest.get('local_job') != asdict(pre.job)
            or ev_manifest.get('local_job_digest') != pre.job.digest
            or not isinstance(ev_manifest.get('materialization'), str)
            or not ev_manifest['materialization']
            or not isinstance(ev_manifest.get('provenance_receipt'), str)
            or not ev_manifest['provenance_receipt']
            or snap.get('subject_digest') != attempt.get('local_subject_digest')):
        raise Hold('missing_staging_binding')
    mat_dir = Path(ev_manifest['materialization'])
    artifact_dir = mat_dir.parent
    snapshots_root = artifact_dir.parent
    if mat_dir.name != 'source' or artifact_dir.name != env['artifact_sha256']:
        raise Hold('missing_staging_binding')
    try:
        mat_info = os.lstat(mat_dir)
        _owned_dir(mat_info)
        _owned_dir(os.lstat(artifact_dir))
        snap_root_info = os.lstat(snapshots_root)
        _owned_dir(snap_root_info)
    except (Hold, OSError):
        raise Hold('subject_root_mismatch') from None
    if (mat_info.st_dev, mat_info.st_ino) != root_ident:
        raise Hold('subject_root_mismatch')

    reviews_dir = review.path.parent
    bridge_root = reviews_dir.parent
    if reviews_dir.name != 'reviews':
        raise Hold('missing_staging_binding')
    try:
        _owned_dir(os.lstat(reviews_dir))
        bridge_info = os.lstat(bridge_root)
        _owned_dir(bridge_info)
        store_info = os.lstat(store.root)
        _owned_dir(store_info)
    except (Hold, OSError):
        raise Hold('missing_staging_binding') from None

    raw_plan, plan = _read_safe_json(bridge_root / 'intent.json')
    if (type(plan) is not dict
            or set(plan) != {
                'schema', 'job_id', 'admission_digest', 'expected_revision',
                'token', 'generation', 'operation_id', 'request', 'repo',
                'editor_binding', 'config_digest', 'tier', 'completion_claim',
                'roots',
            }
            or raw_plan != jobs._bytes(plan)
            or jobs.digest(plan) != plan_digest
            or type(plan.get('schema')) is not int
            or plan.get('schema') != 1
            or type(plan.get('job_id')) is not str
            or plan.get('job_id') != s['job_id']
            or type(plan.get('admission_digest')) is not str
            or plan.get('admission_digest') != env['admission_digest']
            or type(plan.get('token')) is not str
            or plan.get('token') != attempt['token']
            or type(plan.get('generation')) is not int
            or plan.get('generation') != s['generation']
            or type(plan.get('operation_id')) is not str
            or plan.get('operation_id') != stage_op.get('operation_id')
            or type(plan.get('expected_revision')) is not int
            or plan.get('expected_revision') != stage_op.get('expected_revision')
            or type(plan.get('config_digest')) is not str
            or plan.get('config_digest') != adm['config_digest']
            or type(plan.get('completion_claim')) is not str
            or plan.get('completion_claim') != snap.get('completion_claim')
            or type(plan.get('repo')) is not str
            or not plan['repo']
            or type(plan.get('tier')) is not str
            or plan['tier'] not in ('full', 'lightweight')
            or not rows
            or rows[0].get('kind') != 'review_opened'
            or plan['tier'] != rows[0].get('tier')):
        raise Hold('missing_staging_binding')
    plan_binding = plan.get('editor_binding')
    if (type(plan_binding) is not dict
            or plan_binding.get('identity') != adm['editor_identity']
            or binding_digest(plan_binding) != adm['editor_binding_digest']):
        raise Hold('missing_staging_binding')
    plan_req = plan.get('request')
    try:
        req_paths = capture._request(plan_req)
    except capture.Hold:
        raise Hold('missing_staging_binding') from None
    if (req_paths != env['source_scope']
            or plan_req.get('paths') != req_paths
            or plan_req.get('commit') != snap.get('base_revision')):
        raise Hold('missing_staging_binding')
    expected_roots = [
        [str(bridge_root), bridge_info.st_dev, bridge_info.st_ino],
        [str(snapshots_root), snap_root_info.st_dev, snap_root_info.st_ino],
        [str(store.root), store_info.st_dev, store_info.st_ino],
    ]
    if plan.get('roots') != expected_roots:
        raise Hold('missing_staging_binding')
    stage_data = stage_op.get('data') or {}
    if (stage_data.get('bridge_root') != expected_roots[0]
            or stage_data.get('plan_digest') != plan_digest):
        raise Hold('missing_staging_binding')

    raw_art, art_manifest = _read_safe_json(artifact_dir / 'manifest.json')
    if (type(art_manifest) is not dict
            or set(art_manifest) != {'schema', 'scope', 'files'}
            or raw_art != capture._canonical(art_manifest)
            or capture._sha(raw_art) != env['artifact_sha256']
            or type(art_manifest.get('schema')) is not int
            or art_manifest.get('schema') != 1
            or art_manifest.get('scope') != plan_req.get('scope')):
        raise Hold('missing_staging_binding')
    art_files = art_manifest.get('files')
    if (not isinstance(art_files, list)
            or any(
                not isinstance(f, dict)
                or set(f) != {'path', 'mode', 'size', 'sha256'}
                or f.get('mode') not in ('100644', '100755')
                or type(f.get('size')) is not int
                or f['size'] < 0
                or not isinstance(f.get('sha256'), str)
                or not re.fullmatch(r'[0-9a-f]{64}', f['sha256'])
                for f in art_files
            )
            or [f['path'] for f in art_files] != env['source_scope']):
        raise Hold('missing_staging_binding')

    receipt_path = Path(ev_manifest['provenance_receipt'])
    if receipt_path.parent != snapshots_root:
        raise Hold('missing_staging_binding')
    raw_prov, provenance = _read_safe_json(receipt_path)
    oid_len = len(plan_req['commit'])
    if (type(provenance) is not dict
            or set(provenance) != {
                'schema', 'artifact_id', 'repository', 'commit', 'tree',
                'objects',
            }
            or raw_prov != capture._canonical(provenance)
            or receipt_path.name != f"provenance-{capture._sha(raw_prov)}.json"
            or type(provenance.get('schema')) is not int
            or provenance.get('schema') != 1
            or provenance.get('artifact_id') != env['artifact_sha256']
            or provenance.get('repository') != plan.get('repo')
            or provenance.get('commit') != plan_req.get('commit')
            or not isinstance(provenance.get('tree'), str)
            or len(provenance['tree']) != oid_len
            or not re.fullmatch(r'[0-9a-f]+', provenance['tree'])):
        raise Hold('missing_staging_binding')
    prov_objs = provenance.get('objects')
    if (not isinstance(prov_objs, list)
            or any(
                not isinstance(o, dict)
                or set(o) != {'path', 'blob'}
                or not isinstance(o.get('blob'), str)
                or len(o['blob']) != oid_len
                or not re.fullmatch(r'[0-9a-f]+', o['blob'])
                for o in prov_objs
            )
            or [o['path'] for o in prov_objs] != env['source_scope']):
        raise Hold('missing_staging_binding')
    # The verified commit tree, not the receipt, is the authority for every scoped
    # path's blob and mode. Re-derive them with the capture code's bounded traversal.
    try:
        tree_manifest, _, tree_oid, tree_objects = capture._sources(
            Path(provenance['repository']), plan_req, req_paths)
    except Exception:
        raise Hold('missing_staging_binding') from None
    if (tree_oid != provenance['tree'] or tree_objects != prov_objs
            or tree_manifest != art_manifest):
        raise Hold('missing_staging_binding')

    manifest = (snap or {}).get('subject_manifest') or {}
    if manifest.get('kind') != 'files' or not manifest.get('files'):
        raise Hold('invalid_subject_manifest')
    file_bytes, rel_files, file_idents = _read_pinned_bytes(
        manifest, root_fd, root_path, root_ident, subject_root)
    manifest_rel_paths = sorted(
        Path(entry['path']).relative_to(root_path).as_posix()
        for entry in manifest['files']
    )
    if manifest_rel_paths != env['source_scope']:
        raise Hold('missing_staging_binding')
    for f in art_files:
        raw = file_bytes.get(str(root_path / f['path']))
        if (raw is None
                or len(raw) != f.get('size')
                or capture._sha(raw) != f.get('sha256')):
            raise Hold('subject_digest_mismatch')
    blob_algo = hashlib.sha1 if oid_len == 40 else hashlib.sha256
    for o in prov_objs:
        raw = file_bytes.get(str(root_path / o['path']))
        if raw is None:
            raise Hold('missing_staging_binding')
        expected_blob = blob_algo(
            b'blob ' + str(len(raw)).encode('ascii') + b'\0' + raw).hexdigest()
        if o['blob'] != expected_blob:
            raise Hold('missing_staging_binding')
    try:
        live_digest = _live_digest(snap, file_bytes=file_bytes)
    except Exception:
        raise Hold('subject_digest_mismatch') from None
    if live_digest != pre.subject_digest:
        raise Hold('subject_digest_mismatch')
    try:
        verified_head = _verify_review(
            review, _parse(Admission, adm), pre.job, None, file_bytes=file_bytes)
    except Exception:
        raise Hold('review_verification_failed') from None
    if verified_head != pre.review_head:
        raise Hold('review_head_mismatch')
    return snap, rel_files, file_idents


def _close_snap_fds(snap_holder):
    for idx in (3, 2):
        fd = snap_holder[idx]
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
            snap_holder[idx] = None


def apply(store, decision, *, review, subject_root, expected_revision,
          generation, operation_ids, effect, verifier=None, checkpoint=None,
          settle_timeout=_DEFAULT_SETTLE_TIMEOUT):
    """Atomically verify preconditions, commit apply_intent, run synchronous
    read-only effect(intent) once against a private 0o400/0o500 snapshot, and
    commit record_applied.

    Every failure after an apply_intent attempt is settled from durable state
    first (see module docstring): committed intents end confirmed-suspended, a
    committed completion is reconciled, and an intent that never committed is
    abandoned with its own snapshot removed. Once the callback has run, settlement
    first waits up to `settle_timeout` seconds for the job fence; a holder that
    outlives the wait yields 'settlement_pending' and recover() settles later.
    """
    settle_timeout = _settle_budget(settle_timeout)
    pre, ids, decision_sha256, verify_fn = _validate_inputs(
        decision, review, expected_revision, generation, operation_ids, effect, verifier)
    snap_base_fd, snap_base_ident, snap_base_path = _pin_snapshot_parent(store)
    masks = ExitStack()
    try:
        intent_data = dict(
            decision_sha256=decision_sha256,
            review_head=pre.review_head,
            subject_digest=pre.subject_digest,
            apply_operation_id=ids['apply_intent'],
            record_operation_id=ids['record_applied'],
        )
        reconciled, token, stage_op, attempt_id = _reconcile_from_log(
            store, pre, intent_data, ids, expected_revision, generation,
            snap_base_fd, snap_base_ident, review=review)
        if reconciled is not None:
            return reconciled

        snap_name = f"{ids['apply_intent']}.{uuid.uuid4().hex}"
        liveness_name = _liveness_name(attempt_id, ids['apply_intent'])
        intent_data_with_snap = dict(
            intent_data, snapshot_dir=snap_name, liveness_file=liveness_name)

        root_fd, root_path, root_ident = _pin_subject_root(subject_root)
        snap_holder = [None, None, None, None]  # [snap, snap_name, snap_fd, callback_fd]
        liveness_fd_holder = [None]
        verify_hold = [None]
        intent_attempted = False
        intent_committed = False
        intent_lock_busy = False
        reconciled_after_preflight = False
        settle_code = None
        try:
            try:
                with review_lock(review, hold_cls=Hold, busy_code='review_busy',
                                 io_code='unsafe_review_lock'):
                    def verify(s):
                        try:
                            _close_snap_fds(snap_holder)
                            if liveness_fd_holder[0] is not None:
                                _release_liveness(
                                    snap_base_fd, snap_base_ident,
                                    liveness_name, liveness_fd_holder[0])
                                liveness_fd_holder[0] = None
                            if snap_holder[1] is not None:
                                _cleanup_snapshot_dirfd(
                                    snap_base_fd, snap_base_ident, snap_holder[1])
                                snap_holder[1] = None
                            # No apply_intent exists for this operation (the store returns
                            # before verify otherwise), so entries named for it are abandoned
                            # attempts whose cleanup failed. An exact retry removes them here.
                            _discard_abandoned_snapshots(
                                snap_base_fd, snap_base_ident, ids['apply_intent'])
                            # Verifier runs under the already-held review_lock + store._locked()
                            # fence and must not reacquire review_lock (e.g. review.tip_from_intake()).
                            if _verifier_accepts_tip(verify_fn):
                                tip = _check_tip_intake(
                                    review, pre.review_head, review.rows)
                                ok = verify_fn(review, decision, s, tip=tip)
                            else:
                                ok = verify_fn(review, decision, s)
                            if ok is not True:
                                raise Hold('verification_refused')
                            attempt, adm = _check_preconditions(
                                s, pre, expected_revision, generation)
                            snap, rel_files, file_idents = _check_review_and_subject(
                                review, store, s, attempt, adm, pre, root_fd,
                                root_path, root_ident, subject_root, stage_op)
                            snap_fd = _write_snapshot(
                                snap_base_fd, snap_base_ident, snap_name, rel_files)
                            snap_holder[0] = snap
                            snap_holder[1] = snap_name
                            snap_holder[2] = snap_fd
                            try:
                                snap_holder[3] = os.dup(snap_fd)
                            except OSError:
                                raise Hold('snapshot_dup_failed') from None
                            if _hash_snapshot(
                                    snap, snap_fd, root_path) != pre.subject_digest:
                                raise Hold('subject_digest_mismatch')
                            if checkpoint is not None:
                                checkpoint('after_verify')
                            final_bytes, _, _ = _read_pinned_bytes(
                                snap['subject_manifest'], root_fd, root_path,
                                root_ident, subject_root,
                                expected_file_idents=file_idents)
                            try:
                                if _live_digest(snap, file_bytes=final_bytes) != pre.subject_digest:
                                    raise Hold('subject_digest_mismatch')
                            except Hold:
                                raise
                            except Exception:
                                raise Hold('subject_digest_mismatch') from None
                            if _hash_snapshot(
                                    snap, snap_fd, root_path) != pre.subject_digest:
                                raise Hold('subject_digest_mismatch')
                            liveness_fd_holder[0] = _acquire_liveness(
                                snap_base_fd, snap_base_ident, liveness_name)
                            return True
                        except Hold as exc:
                            verify_hold[0] = exc.code
                            raise jobs.Hold(exc.code) from None

                    intent_attempted = True
                    # R2: from the intent commit through confirmed settlement, signals are deferred.
                    masks.enter_context(jobs._masked_signals())
                    intent_held = None
                    try:
                        intent_receipt = store._apply_intent(
                            operation_id=ids['apply_intent'],
                            expected_revision=expected_revision,
                            generation=generation,
                            token=token,
                            data=intent_data_with_snap,
                            verify=verify,
                        )
                    except jobs.Hold as exc:
                        intent_held = str(exc)
                        intent_lock_busy = exc.before_transaction
                    if intent_held is not None:
                        if verify_hold[0] is not None:
                            # A fresh Hold, never the captured one: its chain may hold a parse error.
                            raise Hold(verify_hold[0]) from None
                        raise Hold(intent_held) from None
                    # The store answered: the outcome is known, not an unknown attempt.
                    intent_attempted = False
                    # Intent ownership (the flag that routes to settlement) is established before
                    # any checkpoint that follows the CAS, so a checkpoint error cannot skip it (R16 item 4).
                    if intent_receipt.reconciled:
                        reconciled_after_preflight = True
                    else:
                        intent_committed = True
                    if checkpoint is not None:
                        checkpoint('after_intent_attempted_cleared')
                    next_state = intent_receipt.state
            except BaseException as exc:
                _close_snap_fds(snap_holder)
                if intent_attempted:
                    # Only a lock-acquisition failure (store_busy raised before the transaction opened)
                    # or a verify refusal (raised before the commit statement) is provably uncommitted.
                    # Any other store_busy, such as the after_commit seam, may follow a durable commit,
                    # so the outcome is read back from the log under the fence (R16 item 5).
                    uncommitted = verify_hold[0] is not None or (
                        type(exc) is Hold and exc.code == 'store_busy' and intent_lock_busy)
                    def _release_holder():
                        if liveness_fd_holder[0] is not None:
                            _release_liveness(
                                snap_base_fd, snap_base_ident, liveness_name, liveness_fd_holder[0])
                            liveness_fd_holder[0] = None
                    _, settle_code = _settle_outcome(
                        _settle_failed_intent,
                        store, ids, expected_revision, generation, token,
                        snap_base_fd, snap_base_ident, snap_holder[1], uncommitted,
                        release_liveness=_release_holder,
                        deadline=time.monotonic() + settle_timeout)
                elif intent_committed:
                    _, settle_code = _settle_outcome(
                        _suspend_unresolved,
                        store, expected_revision + 1, generation, token,
                        intent_binding=(ids['apply_intent'], ids['record_applied'], snap_holder[1]),
                        deadline=time.monotonic() + settle_timeout,
                        busy_code='settlement_pending')
                _release_liveness(
                    snap_base_fd, snap_base_ident, liveness_name, liveness_fd_holder[0])
                liveness_fd_holder[0] = None
                if settle_code is None:
                    raise
            finally:
                try:
                    os.close(root_fd)
                except OSError:
                    pass
            if settle_code is not None:
                # Raised after the handler above has exited: no settlement context chains onto it.
                raise Hold(settle_code) from None

            if reconciled_after_preflight:
                reconciled, _, _, _ = _reconcile_from_log(
                    store, pre, intent_data, ids, expected_revision, generation,
                    snap_base_fd, snap_base_ident, review=review)
                if reconciled is None:
                    raise Hold('reconciliation_required')
                return reconciled

            snap, snap_name, snap_fd, _ = snap_holder
            in_effect = False
            effect_returned = False
            settled = False
            settle_deadline = None
            replacement = None
            try:
                if checkpoint is not None:
                    checkpoint('after_intent')
                try:
                    if _hash_snapshot(
                            snap, snap_fd, root_path) != pre.subject_digest:
                        raise Hold('subject_digest_mismatch')
                except Hold:
                    raise
                except Exception:
                    raise Hold('subject_digest_mismatch') from None
                manifest_rel = sorted(
                    Path(entry['path']).relative_to(root_path).as_posix()
                    for entry in snap['subject_manifest']['files']
                )
                intent_arg = dict(
                    job_id=next_state['job_id'],
                    review_id=next_state['review_id'],
                    attempt_id=next_state['attempt']['attempt_id'],
                    apply_operation_id=ids['apply_intent'],
                    decision_sha256=decision_sha256,
                    review_head=pre.review_head,
                    subject_digest=pre.subject_digest,
                    snapshot_dir_fd=snap_holder[3],
                    snapshot_manifest=manifest_rel,
                )
                if checkpoint is not None:
                    checkpoint('before_handoff')
                # R15 item 4: a masked signal that arrived before the call is not delivered to the
                # callback. The callback is not entered; the attempt settles suspended under the
                # mask, and the signal is delivered when the mask is released after settlement.
                if jobs._masked_signal_pending():
                    raise Hold('callback_interrupted')
                # Keep dup ownership until the exact effect() call; the callback
                # owns the duplicate from that call and must close it.
                in_effect = True
                # Signals are unmasked only around the call itself. An interrupt inside the callback
                # is settled below under the mask.
                effect_receipt = None
                try:
                    with jobs._unmasked_signals():
                        snap_holder[3] = None
                        effect_receipt = effect(intent_arg)
                    in_effect = False
                    effect_returned = True
                    # One settlement budget, started when the callback returns (not while it runs).
                    settle_deadline = time.monotonic() + settle_timeout
                    if checkpoint is not None:
                        checkpoint('after_effect')
                    snap_fd_to_hash = snap_holder[2]
                    snap_holder[2] = None
                    try:
                        if _hash_snapshot(
                                snap, snap_fd_to_hash, root_path,
                                close_root=True) != pre.subject_digest:
                            raise Hold('subject_digest_mismatch')
                    except Hold:
                        raise
                    except Exception:
                        raise Hold('subject_digest_mismatch') from None
                    if checkpoint is not None:
                        checkpoint('after_post_hash')
                    if type(effect_receipt) is not dict:
                        raise Hold('invalid_effect_receipt')
                    serial_fault = None
                    receipt_error = False
                    try:
                        apply_receipt_sha256 = jobs.digest(effect_receipt)
                    except Exception:
                        receipt_error = True
                    except BaseException as exc:
                        serial_fault = _sanitized_interrupt(exc)
                    if receipt_error:
                        raise Hold('invalid_effect_receipt') from None
                    if serial_fault is not None:
                        raise serial_fault from None
                finally:
                    effect_receipt = None
                if checkpoint is not None:
                    checkpoint('before_record')
                record_kwargs = dict(
                    operation_id=ids['record_applied'],
                    expected_revision=expected_revision + 1,
                    generation=generation,
                    token=token,
                    data={
                        'apply_receipt_sha256': apply_receipt_sha256,
                        'apply_operation_id': ids['apply_intent'],
                    },
                )
                settled_holder = [False]
                try:
                    settled_value, settle_code = _settle_outcome(
                        _settle_record,
                        store, settle_deadline, ids, expected_revision, generation, token,
                        apply_receipt_sha256, snap_base_fd, snap_base_ident, snap_name,
                        record_kwargs, checkpoint, settled_holder)
                except BaseException:
                    settled = settled_holder[0]
                    _release_liveness(
                        snap_base_fd, snap_base_ident, liveness_name, liveness_fd_holder[0])
                    liveness_fd_holder[0] = None
                    raise
                settled = True
                if settle_code is not None:
                    if settle_code not in ('unresolved_unconfirmed', 'settlement_pending',
                                           'durability_unconfirmed', 'contradictory_operation'):
                        _release_liveness(
                            snap_base_fd, snap_base_ident, liveness_name, liveness_fd_holder[0])
                        liveness_fd_holder[0] = None
                    raise Hold(settle_code) from None
                receipt, cleanup_name = settled_value
                _release_liveness(
                    snap_base_fd, snap_base_ident, liveness_name, liveness_fd_holder[0])
                liveness_fd_holder[0] = None
                if cleanup_name is not None:
                    _cleanup_snapshot_dirfd(snap_base_fd, snap_base_ident, cleanup_name)
                return receipt
            except BaseException as exc:
                # Every replacement is decided here and RAISED after this handler exits (R15 item 8),
                # so no payload-bearing exception can chain onto it as __context__ or __cause__.
                if not settled:
                    if settle_deadline is None:
                        settle_deadline = time.monotonic() + settle_timeout
                    try:
                        _, sus_code = _settle_outcome(
                            _suspend_unresolved,
                            store, expected_revision + 1, generation, token,
                            intent_binding=(ids['apply_intent'], ids['record_applied'], snap_name),
                            deadline=settle_deadline, busy_code='settlement_pending')
                    finally:
                        _release_liveness(
                            snap_base_fd, snap_base_ident, liveness_name, liveness_fd_holder[0])
                        liveness_fd_holder[0] = None
                    if sus_code is not None:
                        replacement = Hold(sus_code)
                if replacement is None:
                    if not in_effect:
                        raise
                    if issubclass(type(exc), Exception):
                        replacement = Hold('effect_failed')
                    else:
                        # A callback interrupt, settled above; its payload-free stand-in is raised
                        # after this handler.
                        replacement = _sanitized_interrupt(exc)
            if replacement is not None:
                raise replacement from None
        finally:
            # Outermost guard (R2 b): release the liveness flock before any other cleanup, then
            # close the snapshot descriptors, all with signals deferred.
            with jobs._masked_signals():
                if liveness_fd_holder[0] is not None:
                    _close_quietly(liveness_fd_holder[0])
                    liveness_fd_holder[0] = None
                _close_snap_fds(snap_holder)
    finally:
        try:
            _close_quietly(snap_base_fd)
        finally:
            masks.close()
