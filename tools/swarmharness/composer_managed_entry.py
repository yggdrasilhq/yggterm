# tools/swarmharness/composer_managed_entry.py
"""Production fail-closed entry factory for ManagedComposerRunner.

Enrollment file (JSON object, strict schema; duplicate and unknown keys are
rejected). The file must be private (uid-owned, ``mode & 0o077 == 0``), and
every directory from ``$HOME`` down to it uid-owned and not writable by
others; it is opened ``O_NOFOLLOW`` and read from the validated descriptor.

- ``schema_version`` (int): ``1``.
- ``enabled`` (bool): must be ``true`` (default-deny).
- ``route_harness`` (str) / ``producer_code`` (str): the enrolled route.
- ``qualified_producers`` (object): the explicit trusted qualification
  decision, ``{route_harness: producer_code}``. Absent or not naming the
  enrolled pair means ``activation_route_unqualified``.
- ``lease_authority_path`` (str): absolute path of the private local SQLite
  lease file under ``$HOME`` (private parent, local filesystem). Its
  ``(dev, inode)`` is bound into the runner as the only lease authority, and
  into the lease store the receipt authority re-reads.
- ``lease_authority_remote`` (object, INSTEAD of ``lease_authority_path``; exactly
  one of the two): ``routing_path`` (absolute path of the private routing file
  under ``$HOME``) and the exact ``pool_id``/``host_id``/``slot_id`` this
  controller dispatches to. The routing table names the ONE authority for that
  tuple and its enrolled database ``(dev, inode)``; admission, execution and
  receipt verification all use the same ``RemoteLeaseStore``. An unreachable or
  mismatched authority holds (``lease_authority_unavailable``); there is no local
  fallback.
- ``dispatch_root`` (str): absolute path of the private directory under
  ``$HOME`` that holds the dispatcher's per-operation evidence (journal and
  terminal evidence). It is the root the receipt authority re-derives every
  terminal receipt from.
- ``authorizer_policy`` (object): ``mode`` (``"strict"``), ``require_plan_binding``
  (``true``) and REQUIRED ``allowed_executables`` (non-empty, absolute paths, at most 16).
  The launched ``argv[0]`` must resolve (realpath, device, inode) to one of them, and the
  runner further requires it to be the executable the registered producer observed.
  The dispatch authorizer is CONSTRUCTED from this policy.

Production mode takes NO injected callbacks: the lease authority, the policy
authorizer, the instance-bound producer registration and the receipt authority
are all CONSTRUCTED here from the validated enrollment. ``dependencies`` is an
explicit test seam that supplies only the dispatch preparation, the native
decoder and the registered producer and provenance-verifier objects the
enrollment qualifies; the managed tick never passes it.

The receipt authority (``composer_review.ManagedReceiptAuthority``) is built from
the enrolled ``dispatch_root`` and a lease store pinned to the enrolled database
identity, and is handed to ``composer_review.main(receipt_authority=...)`` next
to, never through, the runner (``build_managed_dispatch`` returns both).

KNOWN LIMITATION (fail-closed, spec-recorded): the production factory cannot
yet assemble the dispatch preparation (job store, dispatcher, admission), a
native decoder, or the registered producer and verifier objects. Without them,
``build_managed_dispatch`` returns exactly one typed hold,
``managed_dispatch_unavailable``, and the managed enrollment marker is NOT
published: the marker (which switches legacy review off) is written only once
dispatch readiness is proven, i.e. every dependency is present and the
registration binds the enrolled (harness, producer) pair.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
import json
import os
import pwd
import stat
import sys
from typing import Any, Callable

from . import composer_review as cr
from .auth_lease_authority import (
    AuthorityEndpoint, LeaseAuthorityUnavailable, ProcessTransport, RemoteLeaseStore,
    RouteError, RoutingTable,
)
from .auth_run_lease import LeaseStore
from .composer_managed_runner import (
    ManagedComposerRunner,
    QualifiedProducerRegistration,
)
from .native_auth_observation import PRODUCER_CONTRACTS
from .native_claude_producer import CLAUDE_PRODUCER_CODE, NativeClaudeProducer

ENROLLMENT_SCHEMA_VERSION = 1
_MAX_ENROLLMENT_BYTES = 64 * 1024
_ENROLLMENT_KEYS = frozenset({
    "schema_version", "enabled", "route_harness", "producer_code",
    "qualified_producers", "lease_authority_path", "lease_authority_remote", "dispatch_root",
    "authorizer_policy",
})
_REMOTE_KEYS = frozenset({"routing_path", "pool_id", "host_id", "slot_id"})
_POLICY_KEYS = frozenset({"mode", "require_plan_binding", "allowed_executables"})
_MAX_ALLOWED_EXECUTABLES = 16
_CALLSITE_KEYS = frozenset({"enrollment_path"})
_O_CLOEXEC = getattr(os, "O_CLOEXEC", 0)

# statfs f_type magics of LOCAL, POSIX-locking disk/memory filesystems. This is
# an allowlist: any type not named here (network, userspace, or unrecognized)
# is refused, because SQLite locking is only trustworthy on a known local fs.
_LOCAL_FS_MAGICS = frozenset({
    0xEF53,      # ext2/3/4
    0x58465342,  # XFS
    0x9123683E,  # BTRFS
    0x2FC12FC1,  # ZFS
    0xF2F52010,  # F2FS
    0x01021994,  # TMPFS
    0x794C7630,  # OVERLAYFS
    0x3153464A,  # JFS
    0x52654973,  # ReiserFS
})
HOLD_DISPATCH_UNAVAILABLE = "managed_dispatch_unavailable"


# Typed callable runner that holds fail-closed before any dispatch. It is the very
# class composer_review exempts from the receipt-authority pin: it cannot dispatch.
UnavailableManagedRunner = cr.ManagedHoldRunner


def _hold(code: str, reason: str, **detail: Any) -> UnavailableManagedRunner:
    return UnavailableManagedRunner(code, reason=reason, detail=detail)


@dataclass(frozen=True)
class LeaseAuthority:
    """The one lease database admission may use: its path and (dev, inode)."""

    path: str
    dev: int
    ino: int

    def matches_path(self, path: Any) -> bool:
        try:
            st = os.lstat(path)
        except (OSError, TypeError, ValueError):
            return False
        return (stat.S_ISREG(st.st_mode)
                and (st.st_dev, st.st_ino) == (self.dev, self.ino))

    def still_bound(self) -> bool:
        return self.matches_path(self.path)


@dataclass(frozen=True)
class RemoteLeaseAuthority:
    """The enrolled REMOTE authority: an opaque name and the enrolled database
    ``(dev, inode)``. Every request is checked against both at the authority, so
    there is no local file to re-stat."""

    path: Any
    dev: int
    ino: int

    def matches_path(self, path: Any) -> bool:
        return path == self.path

    def still_bound(self) -> bool:
        return True


@dataclass(frozen=True)
class ManagedDependencies:
    """TEST SEAM ONLY: the dispatch preparation, native decoder and the registered
    producer and provenance-verifier objects for the enrolled route."""

    prepare: Callable[[Any], dict[str, Any]] | None = None
    native_decoder: Callable[[bytes], Any] | None = None
    producer: Any = None
    verifier: Any = None
    # Test seam: builds the transport to a remote lease authority (production
    # builds the ssh transport from the routing endpoint).
    lease_transport_factory: Callable[[AuthorityEndpoint], Any] | None = None


@dataclass(frozen=True)
class ManagedDispatch:
    """A ready managed dispatch: the runner and the receipt authority the controller
    passes to ``composer_review.main`` next to it."""

    runner: ManagedComposerRunner
    receipt_authority: cr.ManagedReceiptAuthority


# --------------------------------------------------------------------------
# Trusted traversal (same rules as the bootstrap's config reader)
# --------------------------------------------------------------------------

class _Untrusted(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def _home_dir() -> str:
    home = os.environ.get("HOME")
    if not home or not os.path.isabs(home):
        home = pwd.getpwuid(os.geteuid()).pw_dir
    return home


def _trusted_dir(st: os.stat_result) -> bool:
    return (stat.S_ISDIR(st.st_mode) and st.st_uid == os.geteuid()
            and (st.st_mode & 0o022) == 0)


def _open_trusted_file(path: Any, *, private_parent: bool, prefix: str,
                       directory: bool = False) -> tuple[int, os.stat_result]:
    """Open ``path`` under ``$HOME`` with ``O_NOFOLLOW`` at every step, validating
    each directory and the leaf descriptor (a regular file, or with ``directory``
    a directory). Returns ``(fd, fstat)``."""
    if type(path) is not str or not path.startswith("/"):
        raise _Untrusted(f"{prefix}_not_absolute")
    raw_home = _home_dir()
    real_home = os.path.realpath(raw_home)
    rel = None
    for base in (raw_home.rstrip("/"), real_home.rstrip("/")):
        if base and path.startswith(base + "/"):
            rel = path[len(base) + 1:]
            break
    if not rel:
        raise _Untrusted(f"{prefix}_outside_home")
    parts = rel.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise _Untrusted(f"{prefix}_path_components")
    try:
        fd = os.open(real_home, os.O_RDONLY | os.O_DIRECTORY | _O_CLOEXEC)
    except OSError:
        raise _Untrusted(f"{prefix}_home_unavailable") from None
    try:
        if not _trusted_dir(os.fstat(fd)):
            raise _Untrusted(f"{prefix}_ancestor_untrusted")
        parent_st = os.fstat(fd)
        for part in parts[:-1]:
            try:
                nxt = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | _O_CLOEXEC, dir_fd=fd)
            except OSError:
                raise _Untrusted(f"{prefix}_ancestor_unavailable") from None
            os.close(fd)
            fd = nxt
            parent_st = os.fstat(fd)
            if not _trusted_dir(parent_st):
                raise _Untrusted(f"{prefix}_ancestor_untrusted")
        if private_parent and (parent_st.st_mode & 0o077) != 0:
            raise _Untrusted(f"{prefix}_parent_not_private")
        try:
            # O_NONBLOCK: a FIFO planted at the leaf must not hang the open; the
            # type is checked on the descriptor before anything is read.
            leaf = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | _O_CLOEXEC
                           | (os.O_DIRECTORY if directory else 0), dir_fd=fd)
        except FileNotFoundError:
            raise _Untrusted(f"{prefix}_absent") from None
        except OSError:
            raise _Untrusted(f"{prefix}_unreadable") from None
    finally:
        os.close(fd)
    try:
        st = os.fstat(leaf)
        if not (stat.S_ISDIR(st.st_mode) if directory else stat.S_ISREG(st.st_mode)):
            raise _Untrusted(f"{prefix}_not_directory" if directory else f"{prefix}_not_regular_file")
        if st.st_uid != os.geteuid() or (st.st_mode & 0o077) != 0:
            raise _Untrusted(f"{prefix}_not_private")
    except BaseException:
        os.close(leaf)
        raise
    return leaf, st


def _read_fd(fd: int, limit: int) -> bytes:
    chunks = []
    remaining = limit + 1
    while remaining > 0:
        chunk = os.read(fd, min(65536, remaining))
        if not chunk:
            break
        chunks.append(chunk)
        remaining -= len(chunk)
    data = b"".join(chunks)
    if len(data) > limit:
        raise _Untrusted("enrollment_too_large")
    return data


def _strict_json(data: bytes) -> Any:
    def no_duplicates(pairs):
        keys = [key for key, _ in pairs]
        if len(set(keys)) != len(keys):
            raise ValueError("duplicate key")
        return dict(pairs)

    def no_constants(_name):
        raise ValueError("non-finite constant")

    return json.loads(data.decode("utf-8"), object_pairs_hook=no_duplicates,
                      parse_constant=no_constants)


def _filesystem_magic(fd: int) -> int | None:
    """statfs ``f_type`` of the filesystem holding ``fd`` (None if unknowable)."""
    if not sys.platform.startswith("linux"):
        return None
    try:
        import ctypes

        libc = ctypes.CDLL(None, use_errno=True)
        buf = ctypes.create_string_buffer(512)
        if libc.fstatfs(fd, buf) != 0:
            return None
        return ctypes.c_long.from_buffer(buf).value & 0xFFFFFFFF
    except Exception:  # noqa: BLE001 - unknown means refuse
        return None


def _open_lease_authority(path: Any) -> LeaseAuthority:
    fd, st = _open_trusted_file(path, private_parent=True, prefix="lease_authority")
    try:
        magic = _filesystem_magic(fd)
        if magic is None:
            raise _Untrusted("lease_authority_filesystem_unverified")
        if magic not in _LOCAL_FS_MAGICS:
            raise _Untrusted("lease_authority_not_local_filesystem")
        return LeaseAuthority(path=path, dev=st.st_dev, ino=st.st_ino)
    finally:
        os.close(fd)


def _open_dispatch_root(path: Any) -> str:
    """The enrolled evidence root: a private uid-owned directory under ``$HOME``
    reached without a symlink component. Returns its path."""
    fd, _st = _open_trusted_file(path, private_parent=True, prefix="dispatch_root", directory=True)
    os.close(fd)
    return path


def _resolve_remote_route(spec: Any) -> tuple[RoutingTable, AuthorityEndpoint]:
    """Validate ``lease_authority_remote`` and resolve its exact route. No network."""
    if (type(spec) is not dict or set(spec) != _REMOTE_KEYS
            or not all(_nonempty_str(spec[key]) for key in _REMOTE_KEYS)):
        raise _Untrusted("lease_authority_remote_schema")
    try:
        table = RoutingTable.load(spec["routing_path"])
        endpoint = table.resolve(spec["pool_id"], spec["host_id"], spec["slot_id"])
    except (ValueError, RouteError, OSError):
        raise _Untrusted("lease_authority_route_unresolved") from None
    return table, endpoint


def _open_remote_authority(table: RoutingTable, endpoint: AuthorityEndpoint,
                           factory: Callable[[AuthorityEndpoint], Any] | None
                           ) -> tuple[RemoteLeaseAuthority, RemoteLeaseStore]:
    """The one remote store admission, the runner and the receipt authority share.
    One round trip proves the enrolled authority and database answer; if they do
    not, the caller holds."""
    transport = factory(endpoint) if factory is not None else ProcessTransport(endpoint.ssh_argv())
    store = RemoteLeaseStore(transport, endpoint.authority_id,
                             expected_identity=endpoint.db_identity,
                             controller_id=table.controller_id)
    try:
        store.verify_authority()
    except LeaseAuthorityUnavailable:
        raise _Untrusted("lease_authority_unavailable") from None
    return RemoteLeaseAuthority(store.authority_path, *endpoint.db_identity), store


# --------------------------------------------------------------------------
# Enrollment schema
# --------------------------------------------------------------------------

def _nonempty_str(value: Any) -> bool:
    return type(value) is str and bool(value.strip()) and value == value.strip()


def _validate_policy(policy: Any) -> dict[str, Any] | None:
    if type(policy) is not dict or not set(policy) <= _POLICY_KEYS:
        return None
    if policy.get("mode") != "strict" or policy.get("require_plan_binding") is not True:
        return None
    allowed = policy.get("allowed_executables")
    # REQUIRED: a policy without an executable allowlist authorizes nothing.
    if (type(allowed) is not list or not allowed
            or len(allowed) > _MAX_ALLOWED_EXECUTABLES
            or any(type(item) is not str or not item.startswith("/") for item in allowed)):
        return None
    return dict(policy)


def _executable_identity(path: Any) -> tuple[int, int] | None:
    """(dev, inode) of the regular executable file ``path`` resolves to (realpath
    first, so a symlink is judged by what it reaches); None when it does not."""
    if type(path) is not str or not os.path.isabs(path):
        return None
    try:
        st = os.stat(os.path.realpath(path))
    except OSError:
        return None
    if not stat.S_ISREG(st.st_mode):
        return None
    return st.st_dev, st.st_ino


def build_policy_authorizer(policy: Mapping[str, Any], route_harness: str) -> Callable[[dict, dict], bool]:
    """The dispatch authorizer, constructed from the validated policy only."""
    allowed = policy.get("allowed_executables")
    if (type(allowed) is not list and type(allowed) is not tuple) or not allowed:
        raise ValueError("the policy must carry a non-empty executable allowlist")
    allowed = tuple(allowed)

    def authorize(plan: Any, state: Any) -> bool:
        # The runner hands the authorizer an immutable view of the plan: mappings,
        # tuples for sequences. Accept either shape; refuse anything else.
        try:
            route = plan.get("route")
            argv = plan.get("argv")
            cwd = plan.get("cwd")
            if not isinstance(route, Mapping) or route.get("harness") != route_harness:
                return False
            if (not isinstance(argv, (list, tuple)) or not argv
                    or any(type(item) is not str for item in argv)):
                return False
            if not isinstance(plan.get("env"), Mapping):
                return False
            if isinstance(cwd, (list, tuple)):
                # (path, st_dev, st_ino): the pinned working directory
                if not cwd or type(cwd[0]) is not str or not cwd[0]:
                    return False
            elif type(cwd) is not str:
                return False
            if not _nonempty_str(plan.get("job_id")) or not _nonempty_str(plan.get("attempt_id")):
                return False
            # argv[0] must reach, by realpath + (device, inode), an allowlisted file
            launched = _executable_identity(argv[0])
            if launched is None or launched not in {
                    ident for ident in map(_executable_identity, allowed) if ident is not None}:
                return False
            return True
        except Exception:  # noqa: BLE001 - refuse on anything unexpected
            return False

    return authorize


def _load_enrollment(enrollment_path: Any) -> tuple[dict[str, Any] | None, UnavailableManagedRunner | None]:
    if type(enrollment_path) is not str or not enrollment_path.strip():
        return None, _hold("managed_not_enrolled", "enrollment_path_missing")
    try:
        fd, _st = _open_trusted_file(enrollment_path, private_parent=False, prefix="enrollment")
    except _Untrusted as refused:
        return None, _hold("managed_not_enrolled", refused.reason)
    try:
        raw = _read_fd(fd, _MAX_ENROLLMENT_BYTES)
    except _Untrusted as refused:
        return None, _hold("managed_not_enrolled", refused.reason)
    except OSError:
        return None, _hold("managed_not_enrolled", "enrollment_unreadable")
    finally:
        os.close(fd)
    try:
        data = _strict_json(raw)
    except (ValueError, UnicodeError):
        return None, _hold("managed_not_enrolled", "enrollment_malformed")
    if type(data) is not dict:
        return None, _hold("managed_not_enrolled", "enrollment_not_object")
    return data, None


def build_managed_dispatch(
    config: Mapping[str, Any] | None,
    *,
    dependencies: ManagedDependencies | None = None,
) -> ManagedDispatch | UnavailableManagedRunner:
    """Validate explicit operator enrollment and return a ready managed dispatch
    (runner plus receipt authority) or one typed hold."""
    if not isinstance(config, Mapping):
        return _hold("managed_not_enrolled", "invalid_config")
    if not set(config) <= _CALLSITE_KEYS:
        # production mode: no injected callbacks, qualification or authority
        return _hold("managed_not_enrolled", "injected_dependency_refused")
    if dependencies is not None and type(dependencies) is not ManagedDependencies:
        return _hold("managed_not_enrolled", "invalid_dependencies")

    enrollment, refusal = _load_enrollment(config.get("enrollment_path"))
    if refusal is not None:
        return refusal
    assert enrollment is not None

    if not set(enrollment) <= _ENROLLMENT_KEYS:
        return _hold("managed_not_enrolled", "enrollment_unknown_keys")
    if type(enrollment.get("schema_version")) is not int or enrollment["schema_version"] != ENROLLMENT_SCHEMA_VERSION:
        return _hold("managed_not_enrolled", "unsupported_enrollment_schema")

    enabled = enrollment.get("enabled")
    if enabled is False:
        return _hold("managed_not_enrolled", "enrollment_disabled")
    if enabled is not True:
        return _hold("managed_not_enrolled", "enrollment_malformed_enabled")

    route_harness = enrollment.get("route_harness")
    producer_code = enrollment.get("producer_code")
    lease_authority_path = enrollment.get("lease_authority_path")
    lease_authority_remote = enrollment.get("lease_authority_remote")
    dispatch_root = enrollment.get("dispatch_root")

    if not _nonempty_str(route_harness) or not _nonempty_str(producer_code):
        return _hold("managed_not_enrolled", "enrollment_missing_route_or_producer")
    if (lease_authority_path is None) == (lease_authority_remote is None):
        return _hold("managed_not_enrolled", "enrollment_missing_lease_authority")
    if lease_authority_path is not None and not _nonempty_str(lease_authority_path):
        return _hold("managed_not_enrolled", "enrollment_missing_lease_authority")
    if not _nonempty_str(dispatch_root):
        return _hold("managed_not_enrolled", "enrollment_missing_dispatch_root")
    policy = _validate_policy(enrollment.get("authorizer_policy"))
    if policy is None:
        return _hold("managed_not_enrolled", "enrollment_invalid_authorizer_policy")

    remote_route = None
    lease_authority: Any = None
    try:
        if lease_authority_remote is not None:
            remote_route = _resolve_remote_route(lease_authority_remote)
        else:
            lease_authority = _open_lease_authority(lease_authority_path)
    except _Untrusted as refused:
        return _hold("managed_not_enrolled", refused.reason)
    except OSError:
        return _hold("managed_not_enrolled", "lease_authority_unreadable")

    try:
        _open_dispatch_root(dispatch_root)
    except _Untrusted as refused:
        return _hold("managed_not_enrolled", refused.reason)
    except OSError:
        return _hold("managed_not_enrolled", "dispatch_root_unreadable")

    # An explicit trusted qualification decision per (harness, producer).
    decision = enrollment.get("qualified_producers")
    if (type(decision) is not dict
            or any(type(k) is not str or type(v) is not str for k, v in decision.items())
            or decision.get(route_harness) != producer_code):
        return _hold(
            "activation_route_unqualified",
            "qualification_decision_absent",
            harness=route_harness,
            producer_code=producer_code,
        )
    contract = PRODUCER_CONTRACTS.get(producer_code)
    if contract is None or contract.harness != route_harness:
        return _hold(
            "activation_route_unqualified",
            "unqualified_harness_or_producer",
            harness=route_harness,
            producer_code=producer_code,
        )

    deps = dependencies or ManagedDependencies()
    if (not callable(deps.prepare) or not callable(deps.native_decoder)
            or deps.producer is None or deps.verifier is None):
        # one typed hold; no marker: legacy review stays on until dispatch can run
        return _hold(HOLD_DISPATCH_UNAVAILABLE, "dispatch_assembly_unavailable")

    # The instance-bound registration is CONSTRUCTED from the enrolled
    # (harness, producer) pair and the registered objects; a label never qualifies.
    try:
        if producer_code == CLAUDE_PRODUCER_CODE and not isinstance(deps.producer, NativeClaudeProducer):
            raise ValueError("claude route needs the native Claude producer")
        registration = QualifiedProducerRegistration(producer_code, deps.producer, deps.verifier)
    except (ValueError, TypeError, AttributeError):
        return _hold(
            "activation_route_unqualified",
            "producer_registration_unbound",
            harness=route_harness,
            producer_code=producer_code,
        )

    # The receipt authority is built from the enrolled evidence root and a lease
    # store pinned to the enrolled database identity; the runner is never its source.
    try:
        if remote_route is not None:
            lease_authority, lease_store = _open_remote_authority(
                *remote_route, deps.lease_transport_factory)
        else:
            lease_store = LeaseStore(lease_authority.path, pin_authority=True,
                                     bound_identity=(lease_authority.dev, lease_authority.ino))
        receipt_authority = cr.ManagedReceiptAuthority(dispatch_root=dispatch_root,
                                                       lease_store=lease_store)
        runner = ManagedComposerRunner(
            prepare=deps.prepare,
            native_decoder=deps.native_decoder,
            qualified_producers={route_harness: registration},
            authorizer=build_policy_authorizer(policy, route_harness),
            lease_authority=lease_authority,
            receipt_authority=receipt_authority,
        )
    except _Untrusted as refused:
        return _hold("managed_not_enrolled", refused.reason)
    except (ValueError, TypeError, OSError):
        return _hold("managed_not_enrolled", "receipt_authority_unavailable")

    try:
        cr.record_managed_enrollment({
            "route_harness": route_harness,
            "producer_code": producer_code,
            "lease_dev": lease_authority.dev,
            "lease_ino": lease_authority.ino,
        })
    except (OSError, UnicodeError):
        return _hold("managed_not_enrolled", "enrollment_marker_unwritable")

    return ManagedDispatch(runner=runner, receipt_authority=receipt_authority)


def build_managed_runner(
    config: Mapping[str, Any] | None,
    *,
    dependencies: ManagedDependencies | None = None,
) -> ManagedComposerRunner | UnavailableManagedRunner:
    """The runner of ``build_managed_dispatch`` (or its typed hold). The receipt
    authority is NOT reachable through the runner: callers that dispatch use
    ``build_managed_dispatch`` and pass the authority to ``composer_review.main``."""
    built = build_managed_dispatch(config, dependencies=dependencies)
    return built.runner if isinstance(built, ManagedDispatch) else built
