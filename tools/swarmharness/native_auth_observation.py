# tools/swarmharness/native_auth_observation.py
"""Qualified native auth/quota acquisition adapter for Codex and Antigravity.

Canonical seal serialization (``seal_report``):
- Input must contain only JSON-native types: ``Mapping`` with ``str`` keys
  only, ``list`` (``tuple`` is rejected to avoid list/tuple ambiguity),
  ``str``, ``bool``, ``int``, finite ``float``, and ``None``.
- Non-string mapping keys, tuples, non-finite floats (NaN/Inf), and any
  other non-JSON types are rejected before sealing (``seal_report`` returns
  ``None`` and ``observe_native_auth`` holds).
- The top-level sealed object ``{"identity": ..., "payload": ..., "provenance": ...}``
  is serialized with ``json.dumps(..., sort_keys=True, separators=(",", ":"),
  allow_nan=False, ensure_ascii=True)``, encoded as UTF-8, and hashed with
  SHA-256 (lowercase 64-char hex digest).
"""
from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
import fcntl
import hashlib
import hmac
import inspect
import json
import math
import os
from pathlib import Path
import re
import secrets
import stat
import threading
import time
from types import MappingProxyType
from typing import Any, Literal
import uuid

try:
    from . import durable_fs
    from .auth_pool_antigravity import antigravity_observation
    from .auth_pool_codex import codex_observation, percent_window_observation
except ImportError:  # pragma: no cover - direct module import fallback
    import durable_fs
    from auth_pool_antigravity import antigravity_observation
    from auth_pool_codex import codex_observation, percent_window_observation

_BINDING_KEYS = ("binding_id", "harness", "provider", "account_id", "host_id", "pool_id")
_ENVELOPE_KEYS = frozenset({"identity", "provenance", "payload"})
_LEASE_KEYS = frozenset({"lease_id", "binding_id", "account_id", "host_id", "active", "expires_at"})
_ALLOWED_SOURCES = {
    "codex": frozenset({"codex_readonly_status", "codex_native_status"}),
    "antigravity": frozenset({"antigravity_native_meter"}),
    "claude": frozenset({"claude_native_usage"}),
}
_DISALLOWED_SOURCES = frozenset({
    "statusline", "statusline_callback", "agy_usage_json", "cached_status", "display_status",
})
_ALLOWED_GROUPS = {
    "codex": frozenset({"codex-default"}),
    "antigravity": frozenset({"ag-four-group"}),
    "claude": frozenset({"claude-default"}),
}
_ALLOWED_PLANS = frozenset({"subscription"})
_PAID_3P_TIERS = frozenset({"paid_3p", "third_party", "api_key", "metered_3p"})
_GUESSED_COUNT_KEYS = frozenset({
    "request_count", "remaining_requests", "limit_requests", "requests_remaining",
    "total_requests", "remaining_count", "limit_count", "used_count", "quota_count",
})
_AUTH_STATES = frozenset({"valid", "unavailable", "unknown"})
_WINDOW_NAMES = ("primary", "secondary")
_MAX_AGE_S = 3600
_MAX_TTL_S = 3600
_MAX_LEASE_TTL_S = 86400
_RFC3339_UTC_RE = re.compile(
    r"^(\d{4}-\d{2}-\d{2})[Tt](\d{2}:\d{2}:\d{2})(?:\.(\d+))?(?:[Zz]|\+00:00)$", re.ASCII
)


# Hold reason for an activation report whose acquisition is not in the trusted log.
ACQUISITION_UNRECORDED = "acquisition_unrecorded"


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



@dataclass(frozen=True, slots=True)
class ProducerContract:
    producer_code: str
    harness: str
    source: str
    group: str
    plan: str
    trust_class: str


PRODUCER_CONTRACTS: Mapping[str, ProducerContract] = MappingProxyType({
    "codex_ro": ProducerContract("codex_ro", "codex", "codex_readonly_status", "codex-default", "subscription", "native_readonly"),
    "codex_native": ProducerContract("codex_native", "codex", "codex_native_status", "codex-default", "subscription", "native_readonly"),
    "ag_native": ProducerContract("ag_native", "antigravity", "antigravity_native_meter", "ag-four-group", "subscription", "attested_native"),
    "claude_native": ProducerContract("claude_native", "claude", "claude_native_usage", "claude-default", "subscription", "native_readonly"),
})


# Live producer, log and verifier objects, each under a random instance id minted at
# construction. Identity is the object the id names, never a caller-chosen label.
# The registry holds strong references (an entry survives gc of every other reference,
# so an id can never be re-bound to a later object) and every check-and-set runs under
# one lock, so two objects cannot both bind one id.
_INSTANCE_REGISTRY: dict[str, object] = {}
_INSTANCE_LOCK = threading.Lock()
# "Absent" is a private sentinel, never None: an id bound to None must be
# distinguishable from an id that names nothing, and None is never bound at all.
_ABSENT = object()


def bind_instance(instance_id: str, obj: object) -> bool:
    """Atomically bind instance_id to obj. First binder wins; a contested id is refused.

    Returns True when the id is (now or already) bound to this exact object and False
    when it is bound to a different one. Bindings are never replaced or released.
    """
    if not _is_nonempty_str(instance_id) or obj is None:
        return False
    with _INSTANCE_LOCK:
        bound = _INSTANCE_REGISTRY.get(instance_id, _ABSENT)
        if bound is _ABSENT:
            _INSTANCE_REGISTRY[instance_id] = obj
            return True
        return bound is obj


def register_instance(obj: object) -> str:
    if obj is None:
        raise ValueError("None cannot be registered as an instance")
    while True:
        instance_id = secrets.token_hex(32)
        with _INSTANCE_LOCK:
            if instance_id in _INSTANCE_REGISTRY:
                continue
            _INSTANCE_REGISTRY[instance_id] = obj
            return instance_id


def registered_instance_is(instance_id: object, obj: object) -> bool:
    """True only when instance_id names this exact object. Claimed attributes never qualify."""
    if not _is_nonempty_str(instance_id) or obj is None:
        return False
    with _INSTANCE_LOCK:
        bound = _INSTANCE_REGISTRY.get(instance_id, _ABSENT)
        return bound is not _ABSENT and bound is obj


def register_provenance_verifier(verifier: Callable[..., Any]) -> Callable[..., Any]:
    """Register a verifier instance at construction; returns it with instance_id set."""
    if not callable(verifier):
        raise ValueError("provenance verifier must be callable")
    if registered_instance_is(getattr(verifier, "instance_id", None), verifier):
        return verifier
    try:
        verifier.instance_id = register_instance(verifier)
    except AttributeError:
        raise ValueError("provenance verifier must accept an instance_id attribute") from None
    return verifier


def producer_instance_digest(producer_code: str, producer_instance: str,
                             log_instance: str, verifier_instance: str) -> str:
    payload = json.dumps(
        {
            "producer_code": producer_code,
            "producer_instance": producer_instance,
            "log_instance": log_instance,
            "verifier_instance": verifier_instance,
        },
        sort_keys=True, separators=(",", ":"), allow_nan=False, ensure_ascii=True,
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def live_producer_instance(producer_code: str, producer_obj: object, producer_log: object,
                           provenance_verifier: object) -> str | None:
    """Instance digest of the exact registered (producer, log, verifier) objects, else None.

    Each object must be the very object its own instance id is bound to: a claimed id,
    a matching log_id, a verifier_id label or an unregistered object never qualifies.
    """
    producer_iid = getattr(producer_obj, "instance_id", None)
    log_iid = getattr(producer_log, "instance_id", None)
    verifier_iid = getattr(provenance_verifier, "instance_id", None)
    if (registered_instance_is(producer_iid, producer_obj)
            and registered_instance_is(log_iid, producer_log)
            and registered_instance_is(verifier_iid, provenance_verifier)):
        return producer_instance_digest(producer_code, producer_iid, log_iid, verifier_iid)
    return None


def _validate_private_dir(directory: Path) -> None:
    st = os.lstat(directory)
    if stat.S_ISLNK(st.st_mode):
        raise ValueError("acquisition log directory must not be a symlink")
    if not stat.S_ISDIR(st.st_mode):
        raise ValueError("acquisition log directory is not a directory")
    if st.st_uid != os.geteuid():
        raise ValueError("acquisition log directory owner mismatch")
    if stat.S_IMODE(st.st_mode) & 0o077 != 0:
        raise ValueError("acquisition log directory permissions too permissive")


def _fsync_dir(directory: Path) -> None:
    """fsync a directory so the entries created in it survive power loss."""
    fd = os.open(str(directory), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _ensure_private_dir(directory: Path) -> None:
    missing: list[Path] = []
    cur = directory
    while not _strict_lexists(cur) and cur != cur.parent:
        missing.append(cur)
        cur = cur.parent
    for target in reversed(missing):
        durable_fs.mkdir_entry_durable(target, 0o700)
        os.chmod(target, 0o700)
        _fsync_dir(target.parent)        # each new entry is durable in its parent
    _validate_private_dir(directory)


def _read_private_log_lines(path: Path) -> list[str]:
    _validate_private_dir(path.parent)
    fd = os.open(str(path), os.O_RDONLY | os.O_NOFOLLOW)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError("acquisition log path is not a regular file")
        if st.st_uid != os.geteuid():
            raise ValueError("acquisition log file owner mismatch")
        if stat.S_IMODE(st.st_mode) & 0o077 != 0:
            raise ValueError("acquisition log file permissions too permissive")
        chunks: list[bytes] = []
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            chunks.append(chunk)
    finally:
        os.close(fd)
    return b"".join(chunks).decode("utf-8").splitlines()


def _clean_executable_identity(value: object) -> dict[str, Any] | None:
    """A strict ``{path, dev, inode}`` copy, or None for anything malformed."""
    if (not isinstance(value, Mapping) or set(value) != {"path", "dev", "inode"}
            or not _is_nonempty_str(value["path"]) or not os.path.isabs(value["path"])):
        return None
    for key in ("dev", "inode"):
        if type(value[key]) is not int or value[key] < 0:
            return None
    return {"path": value["path"], "dev": value["dev"], "inode": value["inode"]}


class TrustedAcquisitionLog:
    """Append-only acquisition log owned by a trusted native producer."""

    def __init__(
        self,
        path: str | Path | None = None,
        *,
        clock: Callable[[], float | int] = time.time,
        log_id: str | None = None,
    ) -> None:
        self._path = Path(path) if path is not None else None
        self._clock = clock
        self.instance_id = register_instance(self)
        self._log_id = (
            log_id
            if _is_nonempty_str(log_id)
            else (str(self._path.resolve()) if self._path is not None else f"mem:{uuid.uuid4()}")
        )
        self._records: dict[str, dict[str, Any]] = {}
        self.truncations: list[dict[str, Any]] = []
        self.last_truncation: dict[str, Any] | None = None
        if self._path is not None and _strict_lexists(self._path):
            self._load_and_repair()

    def _lock(self):
        """Acquire an exclusive flock on the acquisition log's sibling lockfile."""
        assert self._path is not None
        _ensure_private_dir(self._path.parent)
        lock_path = self._path.with_name(self._path.name + ".lock")
        fd = durable_fs.open_fd_lock(str(lock_path), os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        try:
            os.fchmod(fd, 0o600)
            fcntl.flock(fd, fcntl.LOCK_EX)
        except Exception:
            os.close(fd)
            raise
        return fd

    def _load_and_repair(self) -> None:
        assert self._path is not None
        lock_fd = self._lock()
        try:
            _validate_private_dir(self._path.parent)
            fd = durable_fs.open_fd_durable(str(self._path), os.O_RDWR | os.O_NOFOLLOW)
            try:
                st = os.fstat(fd)
                if not stat.S_ISREG(st.st_mode):
                    raise ValueError("acquisition log path is not a regular file")
                if st.st_uid != os.geteuid():
                    raise ValueError("acquisition log file owner mismatch")
                if stat.S_IMODE(st.st_mode) & 0o077 != 0:
                    raise ValueError("acquisition log file permissions too permissive")
                chunks: list[bytes] = []
                while True:
                    chunk = os.read(fd, 65536)
                    if not chunk:
                        break
                    chunks.append(chunk)
                raw = b"".join(chunks)
                tail_state = durable_fs.classify_unterminated_jsonl_tail(raw)
                body = raw[:tail_state[1]] if tail_state is not None else raw
                for raw_line in body.splitlines(keepends=True):
                    stripped = raw_line.rstrip(b"\r\n")
                    if not stripped:
                        continue
                    try:
                        rec = json.loads(stripped.decode("utf-8"))
                    except (UnicodeError, ValueError):
                        raise ValueError("corrupt acquisition log row") from None
                    if not isinstance(rec, dict) or not _is_nonempty_str(rec.get("acquisition_id")):
                        raise ValueError("corrupt acquisition log row")
                    self._records[rec["acquisition_id"]] = rec
                if tail_state is not None:
                    kind, keep_bytes, tail = tail_state
                    if kind == "complete":
                        try:
                            rec = json.loads(tail.decode("utf-8"))
                        except (UnicodeError, ValueError):
                            raise ValueError("corrupt acquisition log row") from None
                        if not isinstance(rec, dict) or not _is_nonempty_str(rec.get("acquisition_id")):
                            raise ValueError("corrupt acquisition log row")
                        self._records[rec["acquisition_id"]] = rec
                    else:
                        event = {
                            "truncated_bytes": len(raw) - keep_bytes,
                            "kept_bytes": keep_bytes,
                            "truncated_sha256": hashlib.sha256(raw[keep_bytes:]).hexdigest(),
                        }
                        repair_path = self._path.with_name(self._path.name + ".repairs.jsonl")
                        repair_fd = durable_fs.open_fd_durable(str(repair_path),
                                            os.O_RDWR | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW,
                                            0o600)
                        try:
                            repair_stat = os.fstat(repair_fd)
                            if (not stat.S_ISREG(repair_stat.st_mode)
                                    or repair_stat.st_uid != os.geteuid()
                                    or stat.S_IMODE(repair_stat.st_mode) & 0o077):
                                raise ValueError("acquisition repair log is not private")
                            def read_repairs():
                                os.lseek(repair_fd, 0, os.SEEK_SET)
                                chunks = []
                                while True:
                                    chunk = os.read(repair_fd, 65536)
                                    if not chunk:
                                        return b"".join(chunks)
                                    chunks.append(chunk)

                            repair_tail = durable_fs.classify_unterminated_jsonl_tail(repair_fd)
                            if repair_tail is not None:
                                if repair_tail[0] == "torn":
                                    durable_fs.truncate_torn_jsonl_tail(repair_fd, repair_tail)
                                else:
                                    durable_fs.append_durable(repair_fd, b"\n")
                            line = (json.dumps(event, sort_keys=True, separators=(",", ":")) + "\n").encode()
                            if durable_fs.write_fragment(repair_fd, line) != len(line):
                                raise OSError("short write to acquisition repair log")
                            os.fsync(repair_fd)
                            dir_fd = os.open(str(self._path.parent), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
                            try:
                                os.fsync(dir_fd)
                            finally:
                                os.close(dir_fd)
                            verified = read_repairs()
                            if not verified.endswith(b"\n"):
                                raise ValueError("acquisition repair record incomplete")
                            try:
                                last_record = json.loads(verified.splitlines()[-1])
                            except (IndexError, UnicodeError, ValueError):
                                raise ValueError("acquisition repair record unreadable") from None
                            if last_record != event:
                                raise ValueError("acquisition repair record mismatch")
                        finally:
                            os.close(repair_fd)
                        durable_fs.truncate_torn_jsonl_tail(fd, tail_state)
                        self.truncations.append(event)
                        self.last_truncation = event
            finally:
                os.close(fd)
        finally:
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
            finally:
                os.close(lock_fd)

    @property
    def log_id(self) -> str:
        return self._log_id

    def now(self) -> float | int:
        """One sample of the log's own trusted clock (the producer's time base)."""
        sample = self._clock()
        if not _is_nonneg_num(sample):
            raise ValueError("trusted clock sample must be a non-negative number")
        return sample

    def append(
        self,
        *,
        nonce: str,
        payload: Mapping[str, Any],
        acquired_at: float | int | None = None,
        acquisition_id: str | None = None,
        observed_at: float | int | None = None,
        binding_id: str | None = None,
        account_fingerprint: str | None = None,
        executable: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Record an acquisition. The optional observed_at, binding_id and
        account_fingerprint seal the producer's original observation identity
        in the same record as the payload digest; an activation report is
        accepted only when its claims match this sealed record. ``executable``
        seals the identity ``{path, dev, inode}`` of the native CLI the
        acquisition ran; a launch must run that same file."""
        if not _is_nonempty_str(nonce):
            raise ValueError("nonce must be a non-empty string")
        if observed_at is not None and not _is_pos_num(observed_at):
            raise ValueError("observed_at must be a positive number")
        if binding_id is not None and not _is_nonempty_str(binding_id):
            raise ValueError("binding_id must be a non-empty string")
        if account_fingerprint is not None and not _is_nonempty_str(account_fingerprint):
            raise ValueError("account_fingerprint must be a non-empty string")
        sealed_exe: dict[str, Any] | None = None
        if executable is not None:
            sealed_exe = _clean_executable_identity(executable)
            if sealed_exe is None:
                raise ValueError("executable must be a {path, dev, inode} identity")
        acq_id = acquisition_id if acquisition_id is not None else str(uuid.uuid4())
        if not _is_nonempty_str(acq_id):
            raise ValueError("acquisition_id must be a non-empty string")
        if self.lookup(acq_id) is not None:
            raise ValueError("duplicate acquisition_id in append-only log")
        ts = self._clock() if acquired_at is None else acquired_at
        if not _is_pos_num(ts):
            raise ValueError("acquired_at must be a positive number")
        payload_sha256 = hashlib.sha256(_canonical_json_bytes(payload)).hexdigest()
        rec = {
            "acquisition_id": acq_id,
            "nonce": nonce,
            "acquired_at": ts,
            "payload_sha256": payload_sha256,
        }
        if observed_at is not None:
            rec["observed_at"] = observed_at
        if binding_id is not None:
            rec["binding_id"] = binding_id
        if account_fingerprint is not None:
            rec["account_fingerprint"] = account_fingerprint
        if sealed_exe is not None:
            rec["executable"] = sealed_exe
        if self._path is not None:
            lock_fd = self._lock()
            try:
                _ensure_private_dir(self._path.parent)
                existed = _strict_lexists(self._path)
                fd = durable_fs.open_fd_lock(
                    str(self._path),
                    os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW,
                    0o600,
                )
                try:
                    if not existed:
                        os.fchmod(fd, 0o600)
                    st = os.fstat(fd)
                    if not stat.S_ISREG(st.st_mode):
                        raise ValueError("acquisition log path is not a regular file")
                    if st.st_uid != os.geteuid():
                        raise ValueError("acquisition log file owner mismatch")
                    if stat.S_IMODE(st.st_mode) & 0o077 != 0:
                        raise ValueError("acquisition log file permissions too permissive")
                    line = (
                        json.dumps(
                            rec,
                            sort_keys=True,
                            separators=(",", ":"),
                            allow_nan=False,
                            ensure_ascii=True,
                        )
                        + "\n"
                    ).encode("utf-8")
                    written = 0
                    while written < len(line):
                        written += durable_fs.write_fragment(fd, line[written:])
                    os.fsync(fd)
                finally:
                    os.close(fd)
                # Still under the append lock and BEFORE the acquisition is exposed
                # (returned, or found by lookup_by_nonce for admission): the log's
                # directory entry is made durable too. The first append creates the
                # file, and a grant must never rest on a record a power loss can drop.
                # Synced on EVERY append, so a retry after a failed sync re-syncs.
                _fsync_dir(self._path.parent)
            finally:
                try:
                    fcntl.flock(lock_fd, fcntl.LOCK_UN)
                finally:
                    os.close(lock_fd)
        self._records[acq_id] = rec
        return dict(rec)

    def lookup_by_nonce(self, nonce: str) -> dict[str, Any] | None:
        """The one record sealed under ``nonce`` (the activation challenge); None
        when there is none or when more than one record claims it."""
        if not _is_nonempty_str(nonce):
            return None
        if self._path is not None and _strict_lexists(self._path):
            records = []
            for line in _read_private_log_lines(self._path):
                if not line.strip():
                    continue
                rec = json.loads(line)
                if isinstance(rec, dict) and rec.get("nonce") == nonce:
                    records.append(rec)
        else:
            records = [r for r in self._records.values() if r.get("nonce") == nonce]
        return dict(records[0]) if len(records) == 1 else None

    def lookup(self, acquisition_id: str) -> dict[str, Any] | None:
        if not _is_nonempty_str(acquisition_id):
            return None
        if self._path is not None and _strict_lexists(self._path):
            for line in _read_private_log_lines(self._path):
                if not line.strip():
                    continue
                rec = json.loads(line)
                if isinstance(rec, dict) and rec.get("acquisition_id") == acquisition_id:
                    return dict(rec)
            return None
        rec = self._records.get(acquisition_id)
        return dict(rec) if rec is not None else None


class ExecutableRefused(Exception):
    """An executable failed the trust check. ``reason`` is one fixed code."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


_O_CLOEXEC = getattr(os, "O_CLOEXEC", 0)
_TRUSTED_EXECUTABLE_MODE_MASK = 0o022  # group- and other-write


def _trusted_owner(uid: int) -> bool:
    return uid == os.geteuid() or uid == 0


def _executable_dir_refusal(st: os.stat_result) -> str | None:
    """A directory on the path to an executable may be changed only by this user or
    root: owned by one of them and without group/other write. A sticky directory
    (the shared temp directory) may be other-writable when the entries that matter
    are owned by a trusted user, which the next step's own owner check enforces."""
    if not stat.S_ISDIR(st.st_mode):
        return "executable_ancestor_untrusted"
    if not _trusted_owner(st.st_uid):
        return "executable_ancestor_untrusted"
    if st.st_mode & _TRUSTED_EXECUTABLE_MODE_MASK and not st.st_mode & stat.S_ISVTX:
        return "executable_ancestor_writable"
    return None


def open_trusted_executable(path: object) -> tuple[int, dict[str, Any]]:
    """Open the executable ``path`` reaches and return ``(fd, {path, dev, inode})``.

    This is the ONLY way the fleet turns an executable path into an identity: a
    caller that wants the identity gets the verified descriptor with it, and runs
    that descriptor (``/proc/self/fd/<fd>``), so the bytes checked are the bytes
    run. Refused with one fixed reason code when the file is not a regular
    executable owned by this user or root, when group or other may write it, or
    when any directory from the root down to it may be changed by anyone else.
    The caller closes ``fd``."""
    if not isinstance(path, str) or not path or not os.path.isabs(path):
        raise ExecutableRefused("executable_not_absolute")
    try:
        real = os.path.realpath(path, strict=True)
    except (OSError, ValueError):
        raise ExecutableRefused("executable_unresolved") from None
    parts = [part for part in real.split("/") if part]
    if not parts:
        raise ExecutableRefused("executable_not_regular")
    try:
        directory = os.open("/", os.O_RDONLY | os.O_DIRECTORY | _O_CLOEXEC)
    except OSError:
        raise ExecutableRefused("executable_ancestor_untrusted") from None
    leaf = None
    try:
        refusal = _executable_dir_refusal(os.fstat(directory))
        if refusal is not None:
            raise ExecutableRefused(refusal)
        for part in parts[:-1]:
            try:
                nxt = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | _O_CLOEXEC,
                              dir_fd=directory)
            except OSError:
                raise ExecutableRefused("executable_unresolved") from None
            os.close(directory)
            directory = nxt
            refusal = _executable_dir_refusal(os.fstat(directory))
            if refusal is not None:
                raise ExecutableRefused(refusal)
        try:
            leaf = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | _O_CLOEXEC,
                           dir_fd=directory)
        except OSError:
            raise ExecutableRefused("executable_unresolved") from None
        st = os.fstat(leaf)
        if not stat.S_ISREG(st.st_mode):
            raise ExecutableRefused("executable_not_regular")
        if not _trusted_owner(st.st_uid):
            raise ExecutableRefused("executable_owner_untrusted")
        if st.st_mode & _TRUSTED_EXECUTABLE_MODE_MASK:
            raise ExecutableRefused("executable_writable")
        if not os.access(f"/proc/self/fd/{leaf}", os.X_OK):
            raise ExecutableRefused("executable_not_executable")
        os.set_inheritable(leaf, False)
        result, leaf = (leaf, {"path": real, "dev": st.st_dev, "inode": st.st_ino}), None
        return result
    finally:
        os.close(directory)
        if leaf is not None:
            os.close(leaf)


# The shebang interpreter chain. The kernel resolves a script's interpreter BY PATH
# at exec time, so binding the script inode alone leaves the interpreter free to be
# swapped. The launch API below therefore resolves the whole chain up front, runs
# every hop through the same trust check, and executes the last NON-script program
# through its verified descriptor with the verified script descriptors as arguments
# (the kernel never reads a shebang at launch).
_SHEBANG_MAX_DEPTH = 4        # script -> interpreter hops followed before refusing
_SHEBANG_LINE_MAX = 256       # bytes read looking for the end of the shebang line
_SHEBANG_SEARCH_PATH = ("/usr/bin", "/bin")  # the only PATH an env-style hop resolves on


def _read_shebang(fd: int) -> tuple[str, str] | None:
    """``(interpreter, optional_arg)`` when the open file starts with ``#!``; None for
    a native program. Refused with a fixed code when the line cannot be bound."""
    try:
        head = os.pread(fd, _SHEBANG_LINE_MAX + 1, 0)
    except OSError:
        raise ExecutableRefused("executable_unresolved") from None
    if not head.startswith(b"#!"):
        return None
    line, newline, _rest = head[2:].partition(b"\n")
    if not newline and len(head) > _SHEBANG_LINE_MAX:
        raise ExecutableRefused("shebang_unbindable")
    try:
        text = line.decode("utf-8").strip(" \t\r")
    except UnicodeDecodeError:
        raise ExecutableRefused("shebang_unbindable") from None
    if not text or "\0" in text:
        raise ExecutableRefused("shebang_unbindable")
    interpreter, _sep, argument = text.partition(" ")
    interpreter = interpreter.split("\t", 1)[0]
    argument = argument.strip(" \t")
    if not os.path.isabs(interpreter):
        raise ExecutableRefused("shebang_unbindable")
    return interpreter, argument


def _resolve_env_hop(argument: str) -> str:
    """An ``env``-style shebang names its program on a PATH search. Resolve it here, on
    the fixed trusted search path, to an absolute path that is then verified like any
    other hop; the unresolved lookup is never left to the launch. Options and a
    multi-word argument are refused."""
    if (not argument or argument.startswith("-") or " " in argument or "\t" in argument
            or "=" in argument):
        raise ExecutableRefused("shebang_env_unresolved")
    if "/" in argument:
        if not os.path.isabs(argument):
            raise ExecutableRefused("shebang_env_unresolved")
        return argument
    for directory in _SHEBANG_SEARCH_PATH:
        candidate = os.path.join(directory, argument)
        try:
            present = _strict_lexists(candidate)
        except OSError:
            # a lookup error is not "absent": the chain cannot be bound
            raise ExecutableRefused("shebang_env_unresolved") from None
        if present:
            return candidate
    raise ExecutableRefused("shebang_env_unresolved")


class TrustedLaunch:
    """A verified executable chain held open as descriptors.

    ``exec_fd`` is the verified native program (never a script); ``script_fds`` are the
    verified scripts, outermost (``command[0]``) first. ``argv(command)`` is the argument
    vector that runs the chain with those descriptors; ``pass_fds`` are the descriptors
    the child must inherit; ``chain`` is the identity of every hop, script first. The
    caller closes the launch (``close()``) once the child is started."""

    def __init__(self, hops: list[tuple[int, dict[str, Any], str]]) -> None:
        # hops: (fd, identity, shebang argument) outermost script first, program last
        self._hops = hops
        self.exec_fd = hops[-1][0]
        self.exec_path = hops[-1][1]["path"]
        self.script_fds = tuple(hop[0] for hop in hops[:-1])
        self.chain = tuple(dict(hop[1]) for hop in hops)

    @property
    def pass_fds(self) -> tuple[int, ...]:
        return (self.exec_fd, *self.script_fds)

    def argv(self, command: Any) -> list[str]:
        """``[program, <hop argument, /proc/self/fd/<script>> innermost first, *rest]``."""
        argv = [self.exec_path]
        for fd, _identity, argument in reversed(self._hops[:-1]):
            if argument:
                argv.append(argument)
            argv.append(f"/proc/self/fd/{fd}")
        argv.extend(command[1:])
        return argv

    def close(self) -> None:
        hops, self._hops = self._hops, []
        for fd, _identity, _argument in hops:
            try:
                os.close(fd)
            except OSError:
                pass

    def __enter__(self) -> "TrustedLaunch":
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()


def open_trusted_launch(path: object) -> TrustedLaunch:
    """Verify ``path`` AND its whole shebang interpreter chain; return the open chain.

    Every hop passes ``open_trusted_executable``. An ``env``-style hop is resolved on
    the fixed search path and the program it names is the hop that is verified (env
    itself is not run). More than ``_SHEBANG_MAX_DEPTH`` hops, a relative or
    unparseable shebang, or an unresolvable env lookup is refused with one fixed code.
    The launch never lets the kernel resolve an interpreter by path."""
    hops: list[tuple[int, dict[str, Any], str]] = []
    try:
        current: object = path
        while True:
            fd, identity = open_trusted_executable(current)
            try:
                shebang = _read_shebang(fd)
            except BaseException:
                os.close(fd)
                raise
            if shebang is None:
                hops.append((fd, identity, ""))
                break
            interpreter, argument = shebang
            if len(hops) >= _SHEBANG_MAX_DEPTH:
                os.close(fd)
                raise ExecutableRefused("shebang_depth")
            if (os.path.basename(interpreter) == "env"
                    or os.path.basename(os.path.realpath(interpreter)) == "env"):
                # env is not run: the program it would look up is the next hop, and
                # its name (the shebang argument) is consumed by that resolution
                hops.append((fd, identity, ""))
                current = _resolve_env_hop(argument)
            else:
                hops.append((fd, identity, argument))
                current = interpreter
        launch = TrustedLaunch(hops)
        hops = []
        return launch
    finally:
        for fd, _identity, _argument in hops:
            try:
                os.close(fd)
            except OSError:
                pass


def executable_refusal(path: object) -> str | None:
    """The fixed refusal code for ``path`` (its whole interpreter chain included), or
    None when every hop is a trusted executable."""
    try:
        launch = open_trusted_launch(path)
    except ExecutableRefused as refused:
        return refused.reason
    launch.close()
    return None


def resolve_executable_identity(path: object) -> dict[str, Any] | None:
    """``{path, dev, inode}`` of the TRUSTED executable regular file an absolute
    ``path`` reaches after realpath resolution (see ``open_trusted_executable``);
    None for anything else, including a script whose interpreter chain cannot be
    bound (see ``open_trusted_launch``)."""
    try:
        launch = open_trusted_launch(path)
    except ExecutableRefused:
        return None
    identity = dict(launch.chain[0])
    launch.close()
    return identity


class TrustedProducer:
    """Trusted producer wrapper pairing an acquisition function with its append-only log."""

    def __init__(
        self,
        acquire_fn: Callable[..., Mapping[str, Any]],
        acquisition_log: TrustedAcquisitionLog,
        executable: str | None = None,
    ) -> None:
        if not callable(acquire_fn):
            raise ValueError("acquire_fn must be callable")
        if not isinstance(acquisition_log, TrustedAcquisitionLog):
            raise ValueError("acquisition_log must be a TrustedAcquisitionLog")
        self._acquire_fn = acquire_fn
        self.acquisition_log = acquisition_log
        self._executable = executable
        self.instance_id = register_instance(self)

    def executable_identity(self) -> dict[str, Any] | None:
        """The native executable this producer observes with (None when unnamed)."""
        return resolve_executable_identity(self._executable)

    def acquire(
        self,
        binding: Mapping[str, Any],
        *,
        activation: Mapping[str, Any] | None = None,
    ) -> Mapping[str, Any]:
        kw: dict[str, Any] = {}
        if activation is not None and _accepts_kwarg(self._acquire_fn, "activation"):
            kw["activation"] = dict(activation)
        if _accepts_kwarg(self._acquire_fn, "acquisition_log"):
            kw["acquisition_log"] = self.acquisition_log
        return self._acquire_fn(dict(binding), **kw)


def _is_pos_int(v: object) -> bool:
    return isinstance(v, int) and not isinstance(v, bool) and v > 0


def _is_pos_num(v: object) -> bool:
    return (
        isinstance(v, (int, float))
        and not isinstance(v, bool)
        and (math.isfinite(v) if isinstance(v, float) else True)
        and v > 0
    )


def _is_nonneg_num(v: object) -> bool:
    return (
        isinstance(v, (int, float))
        and not isinstance(v, bool)
        and (math.isfinite(v) if isinstance(v, float) else True)
        and v >= 0
    )


def _sealed_observation_matches(log_rec: Mapping[str, Any], prov: Mapping[str, Any],
                                binding: Mapping[str, str], log_acq: float | int) -> bool:
    """The acquisition record seals the observation time and binding.

    The claimed observation must equal the sealed one, the sealed observation
    may not be dated after the acquisition, and the sealed binding and account
    fingerprint must match this observation's binding and provenance."""
    sealed_obs = log_rec.get("observed_at")
    sealed_bind = log_rec.get("binding_id")
    sealed_fp = log_rec.get("account_fingerprint")
    claimed_fp = prov.get("account_fingerprint")
    return (
        _is_pos_num(sealed_obs)
        and sealed_obs <= log_acq
        and _extract_source_epoch(prov) == sealed_obs
        and _is_nonempty_str(sealed_bind) and sealed_bind == binding["binding_id"]
        and _is_nonempty_str(sealed_fp) and _is_nonempty_str(claimed_fp)
        and hmac.compare_digest(sealed_fp, claimed_fp)
    )


def _is_nonneg_int(v: object) -> bool:
    return isinstance(v, int) and not isinstance(v, bool) and v >= 0


def _is_finite_num(v: object) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and (
        math.isfinite(v) if isinstance(v, float) else True
    )


def _nonempty_str(v: object, label: str) -> str:
    if not isinstance(v, str) or not v or v != v.strip():
        raise ValueError(f"{label} must be a non-empty unpadded string")
    return v


def _is_nonempty_str(v: object) -> bool:
    return isinstance(v, str) and bool(v) and v == v.strip()


_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_ATTESTATION_KEY = secrets.token_bytes(32)


def _canonical_json_clone(value: object) -> Any:
    """Validate JSON-only types (no tuples, no non-str keys, no NaN/Inf) and deep-copy."""
    if value is None or type(value) is bool or type(value) is int or type(value) is str:
        return value
    if type(value) is float:
        if not math.isfinite(value):
            raise ValueError("non-finite float rejected")
        return value
    if type(value) is list:
        return [_canonical_json_clone(item) for item in value]
    if isinstance(value, Mapping):
        out: dict[str, Any] = {}
        for k, v in value.items():
            if type(k) is not str:
                raise TypeError("mapping keys must be str")
            out[k] = _canonical_json_clone(v)
        return out
    raise TypeError('native_auth_observation:non_json_type')


def _canonical_json_bytes(value: object) -> bytes:
    cloned = _canonical_json_clone(value)
    return json.dumps(
        cloned, sort_keys=True, separators=(",", ":"), allow_nan=False, ensure_ascii=True
    ).encode("utf-8")


def _compute_attestation(
    *,
    observation: Mapping[str, Any],
    evidence: str,
    lease_id: str | None,
    lease_expires_at: float | int | None,
    report_seal: str | None,
    producer_code: str | None,
    purpose: str,
    activation_challenge: str | None = None,
    acquired_at: float | int | None = None,
    producer_instance_id: str | None = None,
) -> str:
    payload = _canonical_json_bytes({
        "observation": observation,
        "evidence": evidence,
        "lease_id": lease_id,
        "lease_expires_at": lease_expires_at,
        "report_seal": report_seal,
        "producer_code": producer_code,
        "purpose": purpose,
        "activation_challenge": activation_challenge,
        "acquired_at": acquired_at,
        "producer_instance_id": producer_instance_id,
    })
    return hmac.new(_ATTESTATION_KEY, payload, hashlib.sha256).hexdigest()


@dataclass(frozen=True, slots=True)
class NativeAuthObservation:
    """Chooser-compatible observation paired with separately typed provenance evidence."""

    observation: Mapping[str, Any]
    evidence: Literal["prelaunch", "lease_bound"]
    lease_id: str | None
    report_seal: str | None
    producer_code: str | None
    purpose: Literal["planning", "activation"]
    lease_expires_at: float | int | None = None
    activation_challenge: str | None = None
    acquired_at: float | int | None = None
    hold_reason: str | None = None
    producer_instance_id: str | None = None
    _attestation: str = field(default="", repr=False, compare=False)


def require_activation_evidence(
    result: object,
    *,
    lease_id: str,
    lease_expires_at: float | int,
    now: float | int,
    expected_challenge: str | None = None,
    challenge_issued_at: float | int | None = None,
    expected_producer_code: str | None = None,
    max_age_s: int = _MAX_AGE_S,
) -> Mapping[str, Any]:
    """Enforce that an observation carries verified lease-bound activation evidence."""
    if type(result) is not NativeAuthObservation:
        raise ValueError("activation requires a NativeAuthObservation")
    # Snapshot every authenticated field once; never re-read the wrapper.
    evidence = result.evidence
    purpose = result.purpose
    res_lease_id = result.lease_id
    res_lease_expires_at = result.lease_expires_at
    res_challenge = result.activation_challenge
    res_seal = result.report_seal
    res_producer = result.producer_code
    res_instance = result.producer_instance_id
    res_acquired_at = result.acquired_at
    raw_obs = result.observation
    res_attestation = result._attestation

    if evidence != "lease_bound" or purpose != "activation":
        raise ValueError("activation requires lease-bound evidence")
    if not _is_nonempty_str(lease_id) or not _is_nonempty_str(res_lease_id) or res_lease_id != lease_id:
        raise ValueError("activation lease_id mismatch")
    if not _is_pos_num(lease_expires_at) or not _is_nonneg_num(now) or now >= lease_expires_at:
        raise ValueError("activation lease is expired or invalid")
    if res_lease_expires_at != lease_expires_at:
        raise ValueError("activation lease_expires_at mismatch")
    if not _is_nonempty_str(res_challenge):
        raise ValueError("activation requires an activation_challenge")
    if expected_challenge is not None:
        if not _is_nonempty_str(expected_challenge) or not hmac.compare_digest(
            res_challenge, expected_challenge
        ):
            raise ValueError("activation challenge mismatch")
    if not _is_pos_int(max_age_s) or max_age_s > _MAX_AGE_S:
        raise ValueError("activation max_age_s invalid")
    if not _is_pos_num(res_acquired_at) or res_acquired_at > now or (now - res_acquired_at) > max_age_s:
        raise ValueError("activation acquired_at is stale or invalid")
    if challenge_issued_at is not None:
        if not _is_nonneg_num(challenge_issued_at) or res_acquired_at < challenge_issued_at:
            raise ValueError("activation acquired_at predates challenge")
    if not _is_nonempty_str(res_seal) or _SHA256_RE.fullmatch(res_seal) is None:
        raise ValueError("activation requires a valid report_seal")
    if not _is_nonempty_str(res_producer) or res_producer not in PRODUCER_CONTRACTS:
        raise ValueError("activation requires a known producer_code")
    if expected_producer_code is not None and res_producer != expected_producer_code:
        raise ValueError("activation producer_code mismatch")
    if not isinstance(raw_obs, Mapping):
        raise ValueError("activation observation must be a mapping")
    try:
        obs_snapshot = _canonical_json_clone(raw_obs)
    except (TypeError, ValueError, RecursionError):
        raise ValueError("activation observation must be JSON-native") from None
    frozen_obs = _freeze_value(obs_snapshot)
    observed_at = obs_snapshot.get("observed_at")
    valid_until = obs_snapshot.get("valid_until")
    if not _is_pos_num(observed_at) or observed_at > now:
        raise ValueError("activation observation observed_at is invalid or in the future")
    if challenge_issued_at is not None and observed_at < challenge_issued_at:
        raise ValueError("activation observation observed_at predates challenge")
    if observed_at > res_acquired_at:
        raise ValueError("activation observation observed_at exceeds acquired_at")
    if not _is_pos_num(valid_until) or now >= valid_until or valid_until > lease_expires_at:
        raise ValueError("activation observation valid_until is expired or exceeds lease")
    try:
        expected = _compute_attestation(
            observation=obs_snapshot,
            evidence=evidence,
            lease_id=res_lease_id,
            lease_expires_at=res_lease_expires_at,
            report_seal=res_seal,
            producer_code=res_producer,
            purpose=purpose,
            activation_challenge=res_challenge,
            acquired_at=res_acquired_at,
            producer_instance_id=res_instance,
        )
    except (TypeError, ValueError, RecursionError):
        raise ValueError("activation observation is not attested") from None
    if not res_attestation or not hmac.compare_digest(res_attestation, expected):
        raise ValueError("activation observation failed attestation check")
    return frozen_obs


def _parse_utc_rfc3339_epoch(value: object, *, round_up: bool = False) -> int | None:
    if not isinstance(value, str):
        return None
    m = _RFC3339_UTC_RE.fullmatch(value)
    if m is None:
        return None
    date_part, time_part, fraction = m.groups()
    try:
        second = int(datetime.fromisoformat(f"{date_part}T{time_part}+00:00").timestamp())
    except ValueError:
        return None
    if round_up and fraction and fraction.strip("0"):
        return second + 1
    return second


def _freeze_value(value: object) -> Any:
    if isinstance(value, Mapping):
        return MappingProxyType({k: _freeze_value(v) for k, v in value.items()})
    if isinstance(value, (list, tuple)):
        return tuple(_freeze_value(v) for v in value)
    return value


def seal_report(identity: Mapping[str, Any], provenance: Mapping[str, Any], payload: Mapping[str, Any]) -> str | None:
    """Compute a deterministic SHA-256 seal over the exact canonical JSON report."""
    try:
        raw = _canonical_json_bytes({"identity": identity, "provenance": provenance, "payload": payload})
    except (TypeError, ValueError, RecursionError):
        return None
    return hashlib.sha256(raw).hexdigest()


def _validate_binding(binding: object) -> dict[str, str]:
    if not isinstance(binding, Mapping) or set(binding) != set(_BINDING_KEYS):
        raise ValueError("binding must be a mapping with exact required fields")
    out = {k: _nonempty_str(binding[k], f"binding.{k}") for k in _BINDING_KEYS}
    if out["harness"] == "codex" and out["provider"] != "openai":
        raise ValueError("codex binding must have provider='openai'")
    if out["harness"] == "antigravity" and out["provider"] != "google":
        raise ValueError("antigravity binding must have provider='google'")
    if out["harness"] == "claude" and out["provider"] != "anthropic":
        raise ValueError("claude binding must have provider='anthropic'")
    if out["harness"] not in ("codex", "antigravity", "claude"):
        raise ValueError("binding.harness must be 'codex', 'antigravity', or 'claude'")
    return out


def _validate_trusted_producers(trusted_producers: object) -> dict[str, Any]:
    if not isinstance(trusted_producers, Mapping) or not trusted_producers:
        raise ValueError("trusted_producers must be a non-empty mapping")
    out: dict[str, Any] = {}
    for code, fn in trusted_producers.items():
        _nonempty_str(code, "trusted_producers key")
        if not callable(fn) and not (hasattr(fn, "acquire") and callable(fn.acquire)):
            raise ValueError('native_auth_observation:invalid_trusted_producer')
        out[code] = fn
    return out


def _validate_required_windows(required_windows: object) -> None:
    if (
        not isinstance(required_windows, (tuple, list))
        or not required_windows
        or any(not isinstance(w, str) or w not in _WINDOW_NAMES for w in required_windows)
        or len(set(required_windows)) != len(required_windows)
    ):
        raise ValueError("required_windows must be a non-empty unique sequence of valid window names")


def _validate_required_buckets(required_buckets: object) -> None:
    if not isinstance(required_buckets, (tuple, list)) or not required_buckets:
        raise ValueError("required_buckets must be a non-empty tuple or list")
    seen: set[str] = set()
    for item in required_buckets:
        _nonempty_str(item, "required_buckets entry")
        if item in seen:
            raise ValueError("required_buckets entries must be unique")
        seen.add(item)


def _hold(binding: dict[str, str], observed_at: int = 0, *, auth: str = "unknown", valid_until: int | None = None) -> dict[str, Any]:
    return {
        **binding,
        "auth": auth,
        "capacity": "unknown",
        "observed_at": observed_at,
        "valid_until": observed_at if valid_until is None else valid_until,
        "reset_at": None,
    }


def _extract_source_epoch(provenance: Mapping[str, Any]) -> float | int | None:
    raw_epoch, raw_utc = provenance.get("observed_at"), provenance.get("observed_at_utc")
    ep = raw_epoch if _is_pos_num(raw_epoch) else None
    utc = _parse_utc_rfc3339_epoch(raw_utc) if raw_utc is not None else None
    if (raw_epoch is not None and ep is None) or (raw_utc is not None and utc is None):
        return None
    if ep is not None and utc is not None and ep != utc:
        return None
    return ep if ep is not None else utc


def _is_display_only(holder: Mapping[str, Any]) -> bool:
    for key in ("status_only", "display_only", "third_party"):
        if key in holder and holder[key] is not False:
            return True
    return (
        holder.get("mode") in ("status_only", "display_only")
        or holder.get("role") in ("status_only", "display_only")
    )


def _has_disallowed_markers(obj: object) -> bool:
    if isinstance(obj, Mapping):
        if _is_display_only(obj):
            return True
        return any(k in _GUESSED_COUNT_KEYS or _has_disallowed_markers(v) for k, v in obj.items())
    if isinstance(obj, (list, tuple)):
        return any(_has_disallowed_markers(v) for v in obj)
    return False


def _snapshot_lease(lease: Mapping[str, Any] | None) -> Mapping[str, Any] | None:
    if lease is None:
        return None
    if not isinstance(lease, Mapping):
        return MappingProxyType({})
    return MappingProxyType({k: lease[k] for k in list(lease.keys())})


def _accepts_kwarg(fn: Callable[..., Any], name: str) -> bool:
    try:
        params = inspect.signature(fn).parameters.values()
    except (TypeError, ValueError):
        return False
    return any(p.kind is inspect.Parameter.VAR_KEYWORD or p.name == name for p in params)


def _lease_valid(lease: Mapping[str, Any] | None, binding: dict[str, str], now: float | int, purpose: str) -> bool:
    if lease is None:
        return purpose == "planning"
    if (
        not isinstance(lease, Mapping)
        or not _LEASE_KEYS.issubset(lease)
        or not (set(lease) <= (_LEASE_KEYS | {"challenge_issued_at"}))
        or _is_display_only(lease)
    ):
        return False
    if "challenge_issued_at" in lease and not _is_nonneg_num(lease["challenge_issued_at"]):
        return False
    if lease["active"] is not True or not _is_nonempty_str(lease["lease_id"]):
        return False
    if any(lease[k] != binding[k] for k in ("binding_id", "account_id", "host_id")):
        return False
    exp = lease["expires_at"]
    return _is_pos_num(exp) and now < exp <= now + _MAX_LEASE_TTL_S


def _matches_group_and_plan(
    provenance: Mapping[str, Any], payload: Mapping[str, Any], req_group: str, req_plan: str
) -> bool:
    groups = [h["group"] for h in (provenance, payload) if "group" in h]
    if not groups or any(not isinstance(g, str) or g != req_group for g in groups):
        return False
    plans = [h[k] for h in (provenance, payload) for k in ("plan", "plan_type", "billing_tier") if k in h]
    if not plans or any(not isinstance(p, str) or p in _PAID_3P_TIERS or p not in _ALLOWED_PLANS or p != req_plan for p in plans):
        return False
    return True


def _normalize_codex_window(raw: object, ep: int) -> tuple[dict[str, Any], int] | None:
    if not isinstance(raw, Mapping) or _has_disallowed_markers(raw):
        return None
    pcts: list[float] = []
    if "used_percent" in raw:
        v = raw["used_percent"]
        if not _is_finite_num(v) or not 0 <= v <= 100:
            return None
        pcts.append(float(v))
    if "used_fraction" in raw:
        v = raw["used_fraction"]
        if not _is_finite_num(v) or not 0 <= v <= 1:
            return None
        pcts.append(float(v) * 100.0)
    if "remaining_fraction" in raw:
        v = raw["remaining_fraction"]
        if not _is_finite_num(v) or not 0 <= v <= 1:
            return None
        pcts.append((1.0 - float(v)) * 100.0)
    if not pcts or any(not math.isclose(p, pcts[0], rel_tol=0.0, abs_tol=1e-6) for p in pcts[1:]):
        return None
    has_ep, has_utc = "reset_at" in raw, "reset_at_utc" in raw
    if not has_ep and not has_utc:
        return None
    r_ep = raw["reset_at"] if has_ep else None
    utc_floor = _parse_utc_rfc3339_epoch(raw["reset_at_utc"], round_up=False) if has_utc else None
    utc_ceil = _parse_utc_rfc3339_epoch(raw["reset_at_utc"], round_up=True) if has_utc else None
    if (has_ep and not _is_pos_num(r_ep)) or (has_utc and (utc_floor is None or utc_ceil is None)):
        return None
    if r_ep is not None and utc_floor is not None and (r_ep != utc_floor or r_ep != utc_ceil):
        return None
    expiry = r_ep if r_ep is not None else utc_floor
    retry = int(r_ep) if r_ep is not None else utc_ceil
    if expiry is None or retry is None or expiry <= ep:
        return None
    return {"used_percent": pcts[0], "reset_at": retry}, expiry


def _normalize_codex_snapshot(payload: Mapping[str, Any], ep: int) -> tuple[dict[str, Any], list[int]] | None:
    if _has_disallowed_markers(payload) or not isinstance(payload.get("ok"), bool):
        return None
    snap: dict[str, Any] = {"ok": payload["ok"]}
    if "http_status" in payload:
        if not _is_pos_int(payload["http_status"]):
            return None
        snap["http_status"] = payload["http_status"]
    for k in ("allowed", "limit_reached"):
        if k in payload:
            if not isinstance(payload[k], bool):
                return None
            snap[k] = payload[k]
    top_window_keys = ("primary", "five_hour", "secondary", "weekly")
    if "windows" in payload:
        if not isinstance(payload["windows"], Mapping) or any(k in payload for k in top_window_keys):
            return None
        src = payload["windows"]
    else:
        src = payload
    if ("primary" in src and "five_hour" in src) or ("secondary" in src and "weekly" in src):
        return None
    expiries: list[int] = []
    for name, aliases in (("primary", ("primary", "five_hour")), ("secondary", ("secondary", "weekly"))):
        raw = next((src[k] for k in aliases if k in src), None)
        if raw is not None:
            parsed = _normalize_codex_window(raw, ep)
            if parsed is None:
                return None
            norm, expiry = parsed
            snap[name] = norm
            expiries.append(expiry)
    return snap, expiries


def observe_native_auth(
    binding: Mapping[str, str],
    *,
    producer_code: str,
    trusted_producers: Mapping[str, Callable[..., Mapping[str, Any]]],
    provenance_verifier: Callable[..., Mapping[str, Any]],
    now: float | int,
    max_age_s: int = 300,
    ttl_s: int = 300,
    lease: Mapping[str, Any] | None = None,
    purpose: str = "planning",
    activation_challenge: str | None = None,
    requested_group: str,
    requested_plan: str,
    required_windows: tuple[str, ...] | list[str] = ("primary", "secondary"),
    required_buckets: tuple[str, ...] | list[str] | None = None,
) -> NativeAuthObservation:
    """Invoke a pinned native producer, verify provenance/seal/fingerprint/scope/plan/auth, and normalize."""
    b = _validate_binding(binding)
    producers = _validate_trusted_producers(trusted_producers)
    if not callable(provenance_verifier):
        raise ValueError("provenance_verifier must be callable")
    if not _is_nonneg_num(now) or not _is_pos_int(max_age_s) or max_age_s > _MAX_AGE_S or not _is_pos_int(ttl_s) or ttl_s > _MAX_TTL_S:
        raise ValueError("now must be >= 0 and max_age_s/ttl_s must be bounded positive ints")
    if purpose not in ("planning", "activation"):
        raise ValueError("purpose must be 'planning' or 'activation'")
    req_group = _nonempty_str(requested_group, "requested_group")
    req_plan = _nonempty_str(requested_plan, "requested_plan")
    _validate_required_windows(required_windows)
    if b["harness"] == "antigravity":
        _validate_required_buckets(required_buckets)

    lease_snap = _snapshot_lease(lease)
    lease_ok = False
    resolved_producer: str | None = None
    resolved_instance: str | None = None
    acquired_at_val: float | int | None = None

    def _finish(obs: dict[str, Any], *, seal: str | None = None,
                reason: str | None = None) -> NativeAuthObservation:
        is_lease_bound = purpose == "activation" and lease_ok and seal is not None and lease_snap is not None
        if is_lease_bound:
            obs["valid_until"] = min(obs["valid_until"], lease_snap["expires_at"])
        frozen_obs = _freeze_value(obs)
        evidence: Literal["prelaunch", "lease_bound"] = "lease_bound" if is_lease_bound else "prelaunch"
        lid = lease_snap["lease_id"] if is_lease_bound else None
        lexp = lease_snap["expires_at"] if is_lease_bound else None
        chal = activation_challenge if is_lease_bound else None
        acq = acquired_at_val if is_lease_bound else None
        p_inst = resolved_instance if is_lease_bound else None
        att = _compute_attestation(
            observation=frozen_obs,
            evidence=evidence,
            lease_id=lid,
            lease_expires_at=lexp,
            report_seal=seal,
            producer_code=resolved_producer,
            purpose=purpose,
            activation_challenge=chal,
            acquired_at=acq,
            producer_instance_id=p_inst,
        )
        return NativeAuthObservation(
            observation=frozen_obs,
            evidence=evidence,
            lease_id=lid,
            report_seal=seal,
            producer_code=resolved_producer,
            purpose=purpose,
            lease_expires_at=lexp,
            activation_challenge=chal,
            acquired_at=acq,
            hold_reason=reason,
            producer_instance_id=p_inst,
            _attestation=att,
        )

    def _instance_drifted() -> bool:
        # The registered objects must still be exactly the ones that produced and
        # verified this evidence when the observation is sealed.
        return live_producer_instance(
            resolved_producer, producer_obj, producer_log, provenance_verifier) != resolved_instance

    if not isinstance(producer_code, str) or producer_code not in PRODUCER_CONTRACTS or producer_code not in producers:
        return _finish(_hold(b))
    contract = PRODUCER_CONTRACTS[producer_code]
    resolved_producer = contract.producer_code
    if contract.harness != b["harness"] or req_group != contract.group or req_plan != contract.plan:
        return _finish(_hold(b))
    if req_group not in _ALLOWED_GROUPS[b["harness"]] or req_plan not in _ALLOWED_PLANS:
        return _finish(_hold(b))
    if not _lease_valid(lease_snap, b, now, purpose):
        return _finish(_hold(b))
    if purpose == "activation":
        if not _is_nonempty_str(activation_challenge):
            return _finish(_hold(b))
        activation_ctx: dict[str, Any] | None = {
            "lease_id": lease_snap["lease_id"],
            "expires_at": lease_snap["expires_at"],
            "challenge": activation_challenge,
        }
        lease_ok = True
    else:
        if activation_challenge is not None:
            return _finish(_hold(b))
        activation_ctx = None

    producer_obj = producers[producer_code]
    producer_fn = (
        producer_obj.acquire
        if hasattr(producer_obj, "acquire") and callable(producer_obj.acquire)
        else producer_obj
    )
    producer_log = getattr(producer_obj, "acquisition_log", None)
    try:
        if activation_ctx is not None and _accepts_kwarg(producer_fn, "activation"):
            raw_envelope = producer_fn(dict(b), activation=dict(activation_ctx))
        else:
            raw_envelope = producer_fn(dict(b))
        if not isinstance(raw_envelope, Mapping) or set(raw_envelope) != _ENVELOPE_KEYS:
            return _finish(_hold(b))
        clean_envelope = _canonical_json_clone(raw_envelope)
    except Exception:
        return _finish(_hold(b))
    # The native CLI calls took real time: an acquisition stamped during them is
    # later than the sample taken before them. The observer ALWAYS takes its own
    # trusted clock sample (the producer log's time base) AFTER acquisition and
    # judges future-dating, freshness and lease expiry against it; the clock may
    # never run backwards past the pre-acquisition sample (a trusted sample behind
    # it is floored at it, never used to loosen a bound). No trusted clock, an
    # unreadable one or a malformed sample holds.
    if not isinstance(producer_log, TrustedAcquisitionLog):
        return _finish(_hold(b))
    try:
        sampled = producer_log.now()
    except Exception:
        return _finish(_hold(b))
    if not _is_nonneg_num(sampled):
        return _finish(_hold(b))
    now = max(now, sampled)
    if not _lease_valid(lease_snap, b, now, purpose):
        return _finish(_hold(b))
    identity, prov, payload = clean_envelope["identity"], clean_envelope["provenance"], clean_envelope["payload"]
    if not isinstance(identity, dict) or not isinstance(prov, dict) or not isinstance(payload, dict):
        return _finish(_hold(b))
    if identity != b:
        return _finish(_hold(b))

    digest = seal_report(identity, prov, payload)
    if digest is None:
        return _finish(_hold(b))
    try:
        verifier_envelope = _canonical_json_clone(clean_envelope)
        if activation_ctx is not None:
            ver_kw: dict[str, Any] = {"activation": dict(activation_ctx)}
            if _accepts_kwarg(provenance_verifier, "acquisition_log"):
                ver_kw["acquisition_log"] = producer_log
            if _accepts_kwarg(provenance_verifier, "activation"):
                ver = provenance_verifier(verifier_envelope, contract, dict(b), **ver_kw)
            else:
                ver = provenance_verifier(verifier_envelope, contract, dict(b))
        else:
            ver = provenance_verifier(verifier_envelope, contract, dict(b))
    except Exception:
        return _finish(_hold(b))
    if (
        not isinstance(ver, Mapping)
        or ver.get("verified") is not True
        or ver.get("report_seal") != digest
        or ver.get("host_id") != b["host_id"]
        or ver.get("trust_class") != contract.trust_class
        or not _is_nonempty_str(ver.get("account_fingerprint"))
    ):
        return _finish(_hold(b))
    if activation_ctx is not None:
        # The wrapper never appends: only the trusted native producer records an
        # acquisition, at acquisition time. A report that does not name a logged
        # acquisition is a replay or relabel candidate and holds here.
        acq_id = prov.get("acquisition_id")
        if not _is_nonempty_str(acq_id) or not isinstance(producer_log, TrustedAcquisitionLog):
            return _finish(_hold(b), reason=ACQUISITION_UNRECORDED)
        try:
            log_rec = producer_log.lookup(acq_id)
        except (OSError, ValueError):
            return _finish(_hold(b), reason=ACQUISITION_UNRECORDED)
        if not isinstance(log_rec, Mapping):
            return _finish(_hold(b), reason=ACQUISITION_UNRECORDED)
        payload_sha = hashlib.sha256(_canonical_json_bytes(payload)).hexdigest()
        log_nonce = log_rec.get("nonce")
        log_acq = log_rec.get("acquired_at")
        log_sha = log_rec.get("payload_sha256")
        if (
            not _is_nonempty_str(log_nonce)
            or not hmac.compare_digest(log_nonce, activation_ctx["challenge"])
            or not _is_pos_num(log_acq)
            or log_acq > now
            or (now - log_acq) > max_age_s
            or not _is_nonempty_str(log_sha)
            or not hmac.compare_digest(log_sha, payload_sha)
            or not _sealed_observation_matches(log_rec, prov, b, log_acq)
        ):
            return _finish(_hold(b))
        if "challenge_issued_at" in lease_snap and (
            log_acq < lease_snap["challenge_issued_at"]
            or log_rec.get("observed_at") < lease_snap["challenge_issued_at"]
        ):
            return _finish(_hold(b))
        if (
            ver.get("lease_id") != activation_ctx["lease_id"]
            or ver.get("lease_expires_at") != activation_ctx["expires_at"]
            or ver.get("acquisition_id") != acq_id
            or ver.get("nonce") != activation_ctx["challenge"]
            or ver.get("acquired_at") != log_acq
            or ver.get("payload_sha256") != payload_sha
        ):
            return _finish(_hold(b))
        acquired_at_val = log_acq
        # Identity is the registered objects the evidence was actually produced and
        # verified by. Unregistered, claimed or contested objects never qualify.
        resolved_instance = live_producer_instance(
            contract.producer_code, producer_obj, producer_log, provenance_verifier)
        if resolved_instance is None:
            return _finish(_hold(b))

    if any(not _is_nonempty_str(prov.get(k)) or prov[k] != b[k] for k in ("account_id", "host_id", "pool_id")):
        return _finish(_hold(b))
    fp = prov.get("account_fingerprint")
    if not _is_nonempty_str(fp) or fp == b["account_id"] or fp != ver["account_fingerprint"]:
        return _finish(_hold(b))
    if any(k in payload and payload[k] != prov[k] for k in ("account_id", "host_id", "pool_id", "account_fingerprint")):
        return _finish(_hold(b))

    ep = _extract_source_epoch(prov)
    if ep is None or ep > now or (now - ep) > max_age_s:
        return _finish(_hold(b))
    if ("restamped" in prov and prov["restamped"] is not False) or any(
        k in prov and (not _is_pos_num(prov[k]) or prov[k] != ep) for k in ("collected_at", "stamped_at")
    ):
        return _finish(_hold(b))
    if prov.get("producer_code") != contract.producer_code or prov.get("source") != contract.source:
        return _finish(_hold(b))
    if contract.source in _DISALLOWED_SOURCES or contract.source not in _ALLOWED_SOURCES[b["harness"]]:
        return _finish(_hold(b))
    if "trust_class" in prov and prov["trust_class"] != contract.trust_class:
        return _finish(_hold(b))
    if _has_disallowed_markers(prov) or _has_disallowed_markers(payload):
        return _finish(_hold(b))
    if prov.get("scope") != "account" or not _matches_group_and_plan(prov, payload, req_group, req_plan):
        return _finish(_hold(b))

    auth = payload.get("auth")
    if auth not in _AUTH_STATES or ("auth" in prov and prov["auth"] != auth):
        return _finish(_hold(b))
    if auth != "valid":
        if activation_ctx is not None and _instance_drifted():
            return _finish(_hold(b))
        return _finish(_hold(b, ep, auth=auth, valid_until=ep + ttl_s), seal=digest)

    if b["harness"] in ("codex", "claude"):
        parsed_snap = _normalize_codex_snapshot(payload, ep)
        if parsed_snap is None:
            return _finish(_hold(b))
        snap, expiries = parsed_snap
        normalizer = codex_observation if b["harness"] == "codex" else percent_window_observation
        obs = normalizer(b, {"identity": b, "observed_at": int(ep), "snapshot": snap}, ttl_s=ttl_s, required_windows=required_windows)
        obs["observed_at"] = ep
        if obs["auth"] == "valid" and obs["capacity"] in ("available", "exhausted") and expiries:
            obs["valid_until"] = min(ep + ttl_s, *expiries)
        else:
            obs["valid_until"] = ep + ttl_s
        if "login_expires_at" in prov:
            login_exp = prov["login_expires_at"]
            if not _is_pos_num(login_exp) or login_exp <= ep:
                return _finish(_hold(b))
            obs["valid_until"] = min(obs["valid_until"], login_exp)
        if activation_ctx is not None and _instance_drifted():
            return _finish(_hold(b))
        return _finish(obs, seal=digest)

    if contract.trust_class != "attested_native" or prov.get("independently_attested") is not True:
        return _finish(_hold(b))
    quota = payload.get("quota")
    if not isinstance(quota, Mapping) or _has_disallowed_markers(quota):
        return _finish(_hold(b))
    obs = antigravity_observation(b, {"identity": b, "observed_at": int(ep), "auth": auth, "quota": quota}, required_buckets=required_buckets, ttl_s=ttl_s)
    obs["observed_at"] = ep
    if obs["valid_until"] == int(ep) + ttl_s:
        obs["valid_until"] = ep + ttl_s
    if activation_ctx is not None and _instance_drifted():
        return _finish(_hold(b))
    return _finish(obs, seal=digest)
