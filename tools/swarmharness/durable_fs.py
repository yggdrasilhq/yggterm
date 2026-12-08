"""Shared directory-chain durability helpers for swarmharness."""

from __future__ import annotations

from contextlib import contextmanager
import errno
import fcntl
import json
import os
import re
import secrets
import stat
import time
from pathlib import Path

_O_CLOEXEC = getattr(os, "O_CLOEXEC", 0)
_O_DIRECTORY = getattr(os, "O_DIRECTORY", 0)
_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_O_NONBLOCK = getattr(os, "O_NONBLOCK", 0)


def sync_dir(directory: Path | str, *, nofollow: bool = False) -> None:
    """fsync an existing directory."""
    flags = os.O_RDONLY | _O_DIRECTORY | _O_CLOEXEC
    if nofollow:
        flags |= _O_NOFOLLOW
    fd = os.open(os.fspath(directory), flags)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def sync_file(path: Path | str) -> None:
    """fsync an existing regular file without following a trailing symlink."""
    fd = os.open(
        os.fspath(path),
        os.O_RDONLY | _O_NOFOLLOW | _O_NONBLOCK | _O_CLOEXEC,
    )
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def sync_dir_chain(
    path: Path | str,
    stop_at: Path | str | None = None,
    *,
    sync_dir_fn=None,
) -> None:
    """fsync every directory from ``path.parent`` up to ``stop_at`` (inclusive)."""
    sync_fn = sync_dir if sync_dir_fn is None else sync_dir_fn
    target = Path(path)
    stop = Path(stop_at) if stop_at is not None else target.parent
    if target == stop:
        return
    cur = target.parent
    if cur != stop and stop not in cur.parents:
        raise ValueError("stop_at must be an ancestor of path")
    while True:
        sync_fn(cur)
        if cur == stop or cur.parent == cur:
            break
        cur = cur.parent


def _is_dir_strict(path: Path) -> bool:
    """Return True iff ``path`` is an existing directory; raise on non-absence lookup errors."""
    try:
        st = os.stat(os.fspath(path))
    except OSError as exc:
        if exc.errno in (errno.ENOENT, errno.ENOTDIR):
            return False
        raise
    return stat.S_ISDIR(st.st_mode)


def _lexists_strict(path: Path | str) -> bool:
    """Return True iff ``path`` exists (including dangling symlinks); raise on non-absence errors."""
    try:
        os.lstat(os.fspath(path))
    except OSError as exc:
        if exc.errno in (errno.ENOENT, errno.ENOTDIR):
            return False
        raise
    return True


def make_dirs_durable(
    path: Path | str,
    stop_at: Path | str | None = None,
    *,
    mode: int = 0o700,
    exist_ok: bool = True,
    sync_dir_fn=None,
) -> Path:
    """Create ``path`` and fsync every newly-reachable parent up to ``stop_at``.

    Safe on retry when some or all directories already exist: every parent from
    ``stop_at`` down to ``path.parent`` is still fsynced, AND (cycle 23 item 6) the
    floor's own entry is synced through an ESTABLISHED ancestor on every call
    (``sync_through_established``): a floor that an earlier, failed first-use attempt
    created is visible but maybe not durable, so its mere existence never makes it
    the sync floor.
    """
    sync_fn = sync_dir if sync_dir_fn is None else sync_dir_fn
    target = Path(path)
    stop = Path(stop_at) if stop_at is not None else target.parent
    if target != stop and stop not in target.parents:
        raise ValueError("stop_at must be an ancestor of path")
    # If the requested floor itself is absent, its entry also needs to be
    # persisted. Walk to an existing ancestor rather than silently mkdir -p.
    while not _is_dir_strict(stop) and stop.parent != stop:
        stop = stop.parent
    if target == stop:
        if not exist_ok:
            raise FileExistsError("target directory exists")
        sync_through_established(stop, sync_dir_fn=sync_fn)
        return target
    chain: list[Path] = []
    cur = target
    while cur != stop and cur.parent != cur:
        chain.append(cur)
        cur = cur.parent
    for idx, directory in enumerate(reversed(chain)):
        is_leaf = idx == len(chain) - 1
        try:
            directory.mkdir(mode=mode)
        except FileExistsError:
            if is_leaf and not exist_ok:
                raise
        sync_dir(directory.parent) if sync_dir_fn is None else sync_dir_fn(directory.parent)
    sync_through_established(stop, sync_dir_fn=sync_fn)
    return target


def sync_through_established(floor: Path | str, *, sync_dir_fn=None) -> None:
    """Make ``floor``'s own directory entry durable, and every ancestor entry that
    this user may have created, up to an ESTABLISHED ancestor: one this user does
    not own (it pre-dates any first-use setup of ours), a mount root, or ``/``.

    Each step syncs ``cur.parent`` (which holds ``cur``'s entry) while ``cur`` is a
    directory owned by this user on the same filesystem as its parent. Every lookup
    or sync error raises (fail closed): a first-use attempt that cannot prove the
    chain durable never acknowledges."""
    sync_fn = sync_dir if sync_dir_fn is None else sync_dir_fn
    # the PHYSICAL chain: a symlinked ancestor is an established entry, and the
    # directories that hold the new entries are the real ones it points into
    cur = Path(os.path.realpath(os.fspath(floor)))
    euid = os.geteuid()
    while cur.parent != cur:
        st = os.stat(os.fspath(cur))
        if not stat.S_ISDIR(st.st_mode) or st.st_uid != euid:
            return
        parent_st = os.stat(os.fspath(cur.parent))
        if parent_st.st_dev != st.st_dev:
            return                                  # a mount root: established
        sync_fn(cur.parent)
        cur = cur.parent


# Cycle 24 item 18 -- ATOMIC-WRITE TEMP FILES ARE RECOGNIZABLE AND SWEPT.
# Every temp an atomic write here creates is named ``.ygg-atomic.<name>.<16 hex>.tmp``
# and is held under an exclusive ``flock`` by its writer from creation until after
# its rename. A process death between creation and rename leaves the temp behind;
# the NEXT atomic write in that directory sweeps every temp that matches the
# prefix, is a regular file owned by this user, is older than ``STALE_TEMP_AGE_S``
# and is not locked by a live writer (the lock is what keeps clock skew from
# reaping an in-flight temp), then fsyncs the directory before writing its own.
# A temp that is CRASH EVIDENCE (a reader infers an interrupted write from it) uses
# ``.ygg-atomic-evidence.``, which the sweep never matches: its reader removes it
# once settled.
ATOMIC_TEMP_PREFIX = ".ygg-atomic."
EVIDENCE_TEMP_PREFIX = ".ygg-atomic-evidence."
STALE_TEMP_AGE_S = 3600.0
_SWEEPABLE_TEMP_RE = re.compile(r"\A\.ygg-atomic\..+\.[0-9a-f]{16}\.tmp\Z", re.DOTALL)


def atomic_temp_prefix(name: str, *, evidence: bool = False) -> str:
    """The prefix every temp for target ``name`` starts with."""
    return f"{EVIDENCE_TEMP_PREFIX if evidence else ATOMIC_TEMP_PREFIX}{name}."


def _atomic_temp_name(name: str, *, evidence: bool = False) -> str:
    return f"{atomic_temp_prefix(name, evidence=evidence)}{secrets.token_hex(8)}.tmp"


def _hold_temp(fd: int) -> None:
    """The writer's claim on its temp until the rename: a sweeper that cannot take
    this lock leaves the temp alone, whatever its age says."""
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)


def is_sweepable_temp_name(name: str) -> bool:
    return _SWEEPABLE_TEMP_RE.match(name) is not None


def sweep_stale_temps_at(dir_fd: int, *, max_age: float | None = None,
                         now: float | None = None, durable: bool = True) -> list[str]:
    """Remove the stale atomic-write temps a dead writer left in ``dir_fd``.

    A temp is removed only when ALL hold: its name matches the sweepable prefix
    pattern, it is a regular file (never followed) owned by this user, its mtime is
    at least ``max_age`` seconds in the past (a future mtime is never stale), and a
    non-blocking exclusive ``flock`` on it succeeds (no live writer holds it). Each
    entry is best effort (an entry that vanished, changed or cannot be opened is
    skipped); when anything was removed the directory is fsynced and an fsync error
    raises, so a sweep that reports removal is durable. Returns the removed names."""
    limit = STALE_TEMP_AGE_S if max_age is None else float(max_age)
    clock = time.time() if now is None else float(now)
    euid = os.geteuid()
    removed: list[str] = []
    try:
        names = os.listdir(dir_fd)
    except OSError:
        return removed
    for name in names:
        if not is_sweepable_temp_name(name):
            continue
        try:
            st = os.lstat(name, dir_fd=dir_fd)
        except OSError:
            continue
        if (not stat.S_ISREG(st.st_mode) or st.st_uid != euid
                or clock - st.st_mtime < limit):
            continue
        try:
            fd = os.open(name, os.O_RDONLY | _O_NOFOLLOW | _O_NONBLOCK | _O_CLOEXEC,
                         dir_fd=dir_fd)
        except OSError:
            continue
        try:
            held = os.fstat(fd)
            if (held.st_ino, held.st_dev) != (st.st_ino, st.st_dev):
                continue
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                continue                       # a live writer holds it
            try:
                again = os.lstat(name, dir_fd=dir_fd)
                if (again.st_ino, again.st_dev) != (st.st_ino, st.st_dev):
                    continue
                os.unlink(name, dir_fd=dir_fd)
            except OSError:
                continue
            removed.append(name)
        finally:
            os.close(fd)
    if removed and durable:
        os.fsync(dir_fd)
    return removed


def _open_parent_dir(
    parent: Path,
    *,
    private_dir: bool = False,
) -> int:
    flags = os.O_RDONLY | _O_DIRECTORY | _O_CLOEXEC
    if private_dir:
        flags |= _O_NOFOLLOW
    dir_fd = os.open(os.fspath(parent), flags)
    if private_dir:
        try:
            st = os.fstat(dir_fd)
            if st.st_uid != os.geteuid() or (st.st_mode & 0o077) != 0:
                raise OSError(errno.EACCES, "evidence directory is not private")
        except BaseException:
            os.close(dir_fd)
            raise
    return dir_fd


def publish_atomic(
    path: Path | str,
    data: bytes | str,
    stop_at: Path | str | None = None,
    *,
    mode: int = 0o600,
    private_dir: bool = False,
    sync_temp_dir: bool = False,
    make_parents: bool = False,
    sync_dir_fn=None,
    temp_is_evidence: bool = False,
) -> Path:
    """Write a sibling temp file, fsync it, replace ``path``, and sync the chain.

    The directory's stale temps are swept first (``sweep_stale_temps_at``); the new
    temp is ``.ygg-atomic.<name>.<16 hex>.tmp`` (``temp_is_evidence``: the
    never-swept evidence prefix), held under ``flock`` until the replace."""
    sync_fn = sync_dir if sync_dir_fn is None else sync_dir_fn
    target = Path(path)
    raw = data.encode("utf-8") if isinstance(data, str) else bytes(data)
    if make_parents:
        make_dirs_durable(target.parent, stop_at=stop_at, sync_dir_fn=sync_fn)
    dir_fd = _open_parent_dir(target.parent, private_dir=private_dir)
    try:
        sweep_stale_temps_at(dir_fd)
        tmp_name = _atomic_temp_name(target.name, evidence=temp_is_evidence)
        fd = os.open(
            tmp_name,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | _O_NOFOLLOW | _O_CLOEXEC,
            mode,
            dir_fd=dir_fd,
        )
        try:
            try:
                _hold_temp(fd)
                view = memoryview(raw)
                while view:
                    written = os.write(fd, view)
                    if written <= 0:
                        raise OSError(errno.EIO, "atomic write made no progress")
                    view = view[written:]
                os.fchmod(fd, mode)
                os.fsync(fd)
                if sync_temp_dir:
                    sync_fn(target.parent) if sync_dir_fn is not None else os.fsync(dir_fd)
                if private_dir:
                    os.replace(tmp_name, target.name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
                else:
                    os.replace(os.fspath(target.parent / tmp_name), os.fspath(target))
            finally:
                os.close(fd)              # the writer's lock lasts until after the replace
        except BaseException:
            try:
                os.unlink(tmp_name, dir_fd=dir_fd)
            except OSError:
                pass
            raise
        sync_fn(target.parent) if sync_dir_fn is not None else os.fsync(dir_fd)
    finally:
        os.close(dir_fd)
    if stop_at is not None and Path(stop_at) != target.parent:
        sync_dir_chain(target.parent, stop_at=stop_at, sync_dir_fn=sync_fn)
    return target


def write_exclusive_durable(
    path: Path | str,
    data: bytes | str,
    stop_at: Path | str | None = None,
    *,
    mode: int = 0o600,
) -> Path:
    """Create ``path`` exclusively (O_CREAT|O_EXCL|O_NOFOLLOW), fsync file and chain."""
    target = Path(path)
    raw = data.encode("utf-8") if isinstance(data, str) else bytes(data)
    dir_fd = _open_parent_dir(target.parent, private_dir=False)
    try:
        fd = os.open(
            target.name,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | _O_NOFOLLOW | _O_CLOEXEC,
            0o600,
            dir_fd=dir_fd,
        )
        try:
            view = memoryview(raw)
            while view:
                written = os.write(fd, view)
                if written <= 0:
                    raise OSError(errno.EIO, "exclusive write made no progress")
                view = view[written:]
            os.fchmod(fd, mode)
            os.fsync(fd)
        except BaseException:
            os.close(fd)
            try:
                os.unlink(target.name, dir_fd=dir_fd)
            except OSError:
                pass
            raise
        os.close(fd)
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)
    if stop_at is not None and Path(stop_at) != target.parent:
        sync_dir_chain(target.parent, stop_at=stop_at)
    return target


def mkdir_durable_at(dir_fd: int, name: str, mode: int = 0o700, *, exist_ok: bool = False) -> None:
    """Create an entry relative to a pinned directory and sync its parent."""
    try:
        os.mkdir(name, mode, dir_fd=dir_fd)
    except FileExistsError:
        if not exist_ok:
            raise
    os.fsync(dir_fd)


class PublishSyncFailed(OSError):
    """``publish_atomic_at`` ISSUED the rename of the new entry and the directory
    fsync then reported failure. The entry's durability is UNKNOWN, not refuted: an
    fsync error does not prove the rename was lost. It is NOT a licence to undo the
    publication. Like every other post-rename failure, the caller keeps the published
    entry and holds retryably; only a verified mismatch found by reading the entry
    back may justify replacing it."""


def publish_atomic_at(dir_fd: int, name: str, data: bytes | str, *, mode: int = 0o600,
                      on_rename=None) -> None:
    """Publish through a pinned parent, reporting the rename before directory sync.

    After the rename, a failing directory fsync raises ``PublishSyncFailed`` (an
    ``OSError``); every other exception that escapes after the rename is propagated
    unchanged. ``on_rename`` fires once the rename is issued; from then on the entry
    is published and no failure, sync errors included, licenses undoing it. Stale
    temps are swept first and the new temp is held under ``flock`` until the rename,
    as in ``publish_atomic``."""
    raw = data.encode('utf-8') if isinstance(data, str) else bytes(data)
    sweep_stale_temps_at(dir_fd)
    tmp = _atomic_temp_name(name)
    created = False
    renamed = False
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _O_NOFOLLOW | _O_CLOEXEC,
                     mode, dir_fd=dir_fd)
        created = True
        try:
            _hold_temp(fd)
            view = memoryview(raw)
            while view:
                n = os.write(fd, view)
                if n <= 0:
                    raise OSError(errno.EIO, 'atomic write made no progress')
                view = view[n:]
            os.fchmod(fd, mode)
            os.fsync(fd)
            os.rename(tmp, name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
            renamed = True
            if on_rename is not None:
                on_rename()
        finally:
            os.close(fd)                  # the writer's lock lasts until after the rename
        try:
            os.fsync(dir_fd)
        except OSError:
            raise PublishSyncFailed(errno.EIO, "directory sync failed") from None
    except BaseException:
        if created and not renamed:
            try:
                os.unlink(tmp, dir_fd=dir_fd)
            except OSError:
                pass
        raise


def link_noreplace_at(dir_fd: int, src: str, dst: str) -> None:
    os.link(src, dst, src_dir_fd=dir_fd, dst_dir_fd=dir_fd, follow_symlinks=False)
    os.fsync(dir_fd)


def unlink_durable_at(dir_fd: int, name: str) -> None:
    os.unlink(name, dir_fd=dir_fd)
    os.fsync(dir_fd)


def append_durable(fd: int, data: bytes, *, dir_fd: int | None = None) -> None:
    view = memoryview(data)
    while view:
        n = os.write(fd, view)
        if n <= 0:
            raise OSError(errno.EIO, 'append made no progress')
        view = view[n:]
    os.fsync(fd)
    if dir_fd is not None:
        os.fsync(dir_fd)


def truncate_durable(path: Path | str, length: int, *, sync_dir_fn=None) -> None:
    """Compatibility gate for the journal caller owned by the parallel part."""
    fd = os.open(os.fspath(path), os.O_RDWR | _O_NOFOLLOW | _O_CLOEXEC)
    try:
        scan = os.fstat(fd).st_size + 1
        incomplete = lambda _tail: False  # the broker requires newline-terminated rows
        state = classify_unterminated_jsonl_tail(fd, max_scan=scan, is_complete=incomplete)
        if state is None or state[1] != length:
            raise OSError(errno.EIO, "journal tail changed")
        truncate_torn_jsonl_tail(fd, state, max_scan=scan, is_complete=incomplete)
    finally:
        os.close(fd)
    sync_dir_chain(path, sync_dir_fn=sync_dir_fn)


def rename_durable(src: Path | str, dst: Path | str, *, stop_at=None) -> None:
    os.replace(src, dst)
    sync_dir_chain(dst, stop_at=stop_at)


def open_append_durable(path: Path | str, *, flags: int = os.O_WRONLY, mode: int = 0o600) -> int:
    """Open a persistent append stream and sync its directory even on retry."""
    target = Path(path)
    fd = os.open(target, flags | os.O_CREAT | os.O_APPEND | _O_NOFOLLOW | _O_CLOEXEC, mode)
    try:
        sync_dir(target.parent)
    except BaseException:
        os.close(fd)
        raise
    return fd


def write_exclusive_durable_at(dir_fd: int, name: str, data: bytes, *, mode: int = 0o600) -> None:
    fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _O_NOFOLLOW | _O_CLOEXEC,
                 mode, dir_fd=dir_fd)
    try:
        view = memoryview(data)
        while view:
            n = os.write(fd, view)
            if n <= 0:
                raise OSError(errno.EIO, 'exclusive write made no progress')
            view = view[n:]
        os.fchmod(fd, mode)
        os.fsync(fd)
    finally:
        os.close(fd)
    os.fsync(dir_fd)


def replace_best_effort_at(dir_fd: int, name: str, data: bytes) -> None:
    """Last-resort retraction when durable publication is unavailable. It does not
    sweep (it must not add failure points), but its temp carries the sweepable
    prefix, so the next atomic write in the directory reaps it after a crash."""
    tmp = _atomic_temp_name(name)
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _O_NOFOLLOW | _O_CLOEXEC,
                 0o600, dir_fd=dir_fd)
    try:
        _hold_temp(fd)
        os.write(fd, data)
        os.rename(tmp, name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
    finally:
        os.close(fd)


def promote_noreplace(src: Path | str, dst: Path | str, lock_path: Path | str) -> None:
    """Atomically promote a directory without replacement, using a locked fallback."""
    import ctypes
    import fcntl
    try:
        libc = ctypes.CDLL(None, use_errno=True)
        renameat2 = getattr(libc, 'renameat2', None)
    except OSError:
        renameat2 = None
    if renameat2 is not None:
        renameat2.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int,
                              ctypes.c_char_p, ctypes.c_uint]
        renameat2.restype = ctypes.c_int
        ctypes.set_errno(0)
        if renameat2(-100, os.fsencode(src), -100, os.fsencode(dst), 1) == 0:
            sync_dir_chain(dst)
            return
        err = ctypes.get_errno()
        if err in (errno.EEXIST, errno.ENOTEMPTY):
            raise FileExistsError(errno.EEXIST, "destination exists")
        if err not in (errno.ENOSYS, errno.EINVAL):
            raise OSError(err, "renameat2 failed")
    with open(lock_path, 'a+', encoding='utf-8') as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        try:
            if _lexists_strict(dst):
                raise FileExistsError(errno.EEXIST, "destination exists")
            os.rename(src, dst)
            sync_dir_chain(dst)
        finally:
            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)


def write_all(fd: int, data: bytes) -> None:
    """Write a fragment; callers choose their own write-ahead sync boundary."""
    view = memoryview(data)
    while view:
        n = os.write(fd, view)
        if n <= 0:
            raise OSError(errno.EIO, 'write made no progress')
        view = view[n:]


def unlink_durable(path: Path | str) -> None:
    os.unlink(path)
    sync_dir_chain(path)


def rmdir_durable_at(dir_fd: int, name: str) -> None:
    os.rmdir(name, dir_fd=dir_fd)
    os.fsync(dir_fd)


def remove_staging_at(dir_fd: int, name: str) -> None:
    """Remove a temporary staging entry, then persist its removal."""
    import stat
    try:
        info = os.lstat(name, dir_fd=dir_fd)
    except FileNotFoundError:
        return
    if stat.S_ISDIR(info.st_mode):
        inner = os.open(name, os.O_RDONLY | _O_DIRECTORY | _O_NOFOLLOW | _O_CLOEXEC,
                        dir_fd=dir_fd)
        try:
            for entry in os.listdir(inner):
                try:
                    os.unlink(entry, dir_fd=inner)
                except FileNotFoundError:
                    pass
        finally:
            os.close(inner)
        try:
            os.rmdir(name, dir_fd=dir_fd)
        except FileNotFoundError:
            return
    else:
        try:
            os.unlink(name, dir_fd=dir_fd)
        except FileNotFoundError:
            return
    os.fsync(dir_fd)


def classify_unterminated_jsonl_tail(
    source: int | bytes,
    *,
    max_scan: int = 1 << 20,
    is_complete=None,
) -> tuple[str, int, bytes] | None:
    """Shared K6 tail-classification rule for append-only JSONL logs.

    Returns ``None`` when ``source`` is empty or ends in ``b'\\n'`` (any
    newline-terminated row, including a corrupt one, is held and NEVER
    truncated). Otherwise inspects the unterminated final fragment after the
    last ``b'\\n'`` within ``max_scan`` bytes and returns
    ``("complete", keep, tail)`` or ``("torn", keep, tail)``.
    """
    if isinstance(source, int):
        size = os.fstat(source).st_size
        if size == 0 or os.pread(source, 1, size - 1) == b"\n":
            return None
        start = max(0, size - max_scan)
        data = os.pread(source, size - start, start)
    else:
        raw = bytes(source)
        size = len(raw)
        if size == 0 or raw.endswith(b"\n"):
            return None
        start = max(0, size - max_scan)
        data = raw[start:]
    newline = data.rfind(b"\n")
    if newline < 0 and start > 0:
        raise OSError(errno.EIO, "ledger tail unbounded")
    keep = start + newline + 1
    tail = data[newline + 1:]
    if is_complete is None:
        try:
            complete = isinstance(json.loads(tail.decode("utf-8")), dict)
        except (ValueError, UnicodeError):
            complete = False
    else:
        complete = bool(is_complete(tail))
    return ("complete", keep, tail) if complete else ("torn", keep, tail)


def truncate_torn_jsonl_tail(fd: int, expected: tuple[str, int, bytes], *, max_scan: int = 1 << 20, is_complete=None) -> None:
    """Reclassify immediately before cutting; only the audited torn bytes may be cut.

    The caller must hold the journal's writer lock across auditing and this call.
    """
    actual = classify_unterminated_jsonl_tail(fd, max_scan=max_scan, is_complete=is_complete)
    if actual is None or actual[0] != "torn" or actual != expected:
        raise OSError(errno.EIO, "journal tail changed or is not torn")
    os.ftruncate(fd, actual[1])
    os.fsync(fd)


def make_dirs_cache(path: Path | str, *, mode: int = 0o777, exist_ok: bool = True) -> Path:
    """Create a non-durable / cache / test-fixture directory without fsyncing parents."""
    target = Path(path)
    target.mkdir(mode=mode, parents=True, exist_ok=exist_ok)
    return target


def write_cache(
    path: Path | str,
    data: bytes | str,
    *,
    atomic: bool = False,
    mode: int | None = None,
    encoding: str = "utf-8",
    make_parents: bool = False,
) -> Path:
    """Explicit non-durable write entry point for derived caches, fixtures, and scratch state."""
    target = Path(path)
    if make_parents:
        target.parent.mkdir(parents=True, exist_ok=True)
    raw = data.encode(encoding) if isinstance(data, str) else bytes(data)
    if atomic:
        try:
            dir_fd = os.open(os.fspath(target.parent), os.O_RDONLY | _O_DIRECTORY | _O_CLOEXEC)
        except OSError:
            dir_fd = None
        if dir_fd is not None:
            try:
                sweep_stale_temps_at(dir_fd, durable=False)    # a cache: no fsync owed
            finally:
                os.close(dir_fd)
        tmp = target.parent / _atomic_temp_name(target.name)
        tmp.write_bytes(raw)
        if mode is not None:
            os.chmod(tmp, mode)
        os.replace(tmp, target)
    else:
        target.write_bytes(raw)
        if mode is not None:
            os.chmod(target, mode)
    return target


def open_lock(
    path: Path | str,
    mode: str = "a+",
    *,
    flags: int | None = None,
    file_mode: int = 0o600,
    encoding: str | None = "utf-8",
    dir_fd: int | None = None,
):
    """Open an advisory lock file (for fcntl.flock) via durable_fs."""
    if flags is not None:
        if dir_fd is not None:
            return os.open(path, flags, file_mode, dir_fd=dir_fd)
        return os.open(os.fspath(path), flags, file_mode)
    if "b" in mode:
        return open(path, mode)
    return open(path, mode, encoding=encoding)


def open_nondurable(
    path: Path | str,
    mode: str = "a",
    *,
    flags: int | None = None,
    file_mode: int = 0o666,
    encoding: str | None = "utf-8",
):
    """Open a non-durable diagnostic log, stdio capture, or writability probe via durable_fs."""
    if flags is not None:
        return os.open(os.fspath(path), flags, file_mode)
    if "b" in mode:
        return open(path, mode)
    return open(path, mode, encoding=encoding)


def open_durable(
    path: Path | str,
    flags: int,
    mode: int = 0o600,
    *,
    dir_fd: int | None = None,
    sync_parent: bool = False,
) -> int:
    """Open a file descriptor via durable_fs, optionally syncing its parent directory."""
    if dir_fd is not None:
        fd = os.open(path, flags, mode, dir_fd=dir_fd)
        if sync_parent:
            try:
                os.fsync(dir_fd)
            except BaseException:
                os.close(fd)
                raise
        return fd
    target = Path(path)
    fd = os.open(os.fspath(target), flags, mode)
    if sync_parent:
        try:
            sync_dir(target.parent)
        except BaseException:
            os.close(fd)
            raise
    return fd


def link_durable(src: Path | str, dst: Path | str) -> None:
    """Create a hard link and fsync the destination directory chain."""
    os.link(src, dst)
    sync_dir_chain(dst)



def mkdir_entry_durable(path, mode=0o777, *, parents=False, exist_ok=False, dir_fd=None):
    """Create a directory and persist its directory entry."""
    if dir_fd is not None:
        try:
            os.mkdir(path, mode, dir_fd=dir_fd)
        except FileExistsError:
            if not exist_ok:
                raise
        os.fsync(dir_fd)
    elif parents:
        make_dirs_durable(path, mode=mode, exist_ok=exist_ok)
    else:
        Path(path).mkdir(mode=mode, exist_ok=exist_ok)
        sync_dir(Path(path).parent)


def open_fd_durable(path, flags, mode=0o777, *, dir_fd=None):
    """Open a durable file; persist a newly created directory entry."""
    fd = os.open(path, flags, mode, dir_fd=dir_fd)
    if flags & os.O_CREAT:
        try:
            if dir_fd is None:
                sync_dir(Path(path).parent)
            else:
                os.fsync(dir_fd)
        except BaseException:
            os.close(fd)
            raise
    return fd


def open_fd_lock(path, flags, mode=0o777, *, dir_fd=None):
    """Open a disposable advisory lock file."""
    return os.open(path, flags, mode, dir_fd=dir_fd)


def write_fragment(fd, data):
    """Write a fragment; the caller owns the subsequent fsync boundary."""
    return os.write(fd, data)


def unlink_entry_durable(path, *, dir_fd=None):
    os.unlink(path, dir_fd=dir_fd)
    if dir_fd is None:
        sync_dir(Path(path).parent)
    else:
        os.fsync(dir_fd)


def rmdir_entry_durable(path, *, dir_fd=None):
    os.rmdir(path, dir_fd=dir_fd)
    if dir_fd is None:
        sync_dir(Path(path).parent)
    else:
        os.fsync(dir_fd)


def rename_path_durable(source, target):
    source, target = Path(source), Path(target)
    result = source.rename(target)
    sync_dir(source.parent)
    if target.parent != source.parent:
        sync_dir(target.parent)
    return result


@contextmanager
def open_stream_durable(path, mode="r", *args, **kwargs):
    """Open a writable stream and sync its data and parent before return."""
    with open(path, mode, *args, **kwargs) as stream:
        yield stream
        stream.flush()
        os.fsync(stream.fileno())
    sync_dir(Path(path).parent)


def open_archive_ephemeral(*, fileobj, mode):
    """Open a temporary in-memory archive, not persistent filesystem state."""
    import tarfile
    return tarfile.open(fileobj=fileobj, mode=mode)


def unlink_path_durable(path, *, missing_ok=False):
    target = Path(path)
    target.unlink(missing_ok=missing_ok)
    sync_dir(target.parent)


def copy_file_durable(source, target, *, follow_symlinks=True):
    import shutil
    result = shutil.copy(source, target, follow_symlinks=follow_symlinks)
    sync_file(result)
    sync_dir(Path(result).parent)
    return result


def remove_tree_ephemeral(path, *args, **kwargs):
    """Remove a disposable staging or test directory."""
    import shutil
    return shutil.rmtree(path, *args, **kwargs)
