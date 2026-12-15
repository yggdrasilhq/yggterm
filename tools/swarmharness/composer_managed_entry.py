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
- ``lease_authority_path`` (str): the LOCAL lease file form. It is accepted by the
  schema but REFUSED on the installed path (hold ``lease_authority_local_refused``):
  only ``lease_authority_remote`` is the audited authority. Tests reach the local
  form only through the explicit seam ``ManagedDependencies.allow_local_lease_authority``;
  the tick never passes it. (When the seam admits it: absolute path of the private
  local SQLite lease file under ``$HOME``, private parent, local filesystem, whose
  ``(dev, inode)`` is bound into the runner and the receipt authority's store.)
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
- ``dispatch_assembly`` (object, strict; required unless every piece is injected
  through the test seam): the operator inputs of the production assembly
  (``composer_managed_assembly``): ``claude_executable`` (absolute; must also be in
  ``allowed_executables``), ``claude_config_dir`` (private directory INSIDE ``dispatch_root``,
  pinned as ``CLAUDE_CONFIG_DIR``: the CLI's session transcripts live there), ``account_fingerprints`` (``{account_id: sha256}`` of the
  enrolled Claude accounts), ``state_root`` (private directory INSIDE ``dispatch_root``, own subtree: job stores, stdin
  artifacts, invocation storage, acquisition log), ``policy`` (``state_dir``, ``live_yaml``, ``host_ref`` of the
  activated swarm config) and ``gate`` (``harness``, ``namespace``, ``source``,
  ``source_sha256`` of the memory gate). The config directory and the state root are distinct, not nested, and neither is under the evidence root's own ``ops`` or ``reviews`` subtrees.
  A ``codex_native`` route names ``codex_executable`` and ``codex_home`` (private
  directory INSIDE ``dispatch_root``, pinned as ``CODEX_HOME``: the operator's Codex
  sign-in and the CLI's rollouts live there) in place of the Claude pair; every
  other key and rule is the same.
- ``authorizer_policy`` (object): ``mode`` (``"strict"``), ``require_plan_binding``
  (``true``) and REQUIRED ``allowed_executables`` (non-empty, absolute paths, at most 16).
  The launched ``argv[0]`` must resolve (realpath, device, inode) to one of them, and the
  runner further requires it to be the executable the registered producer observed.
  The dispatch authorizer is CONSTRUCTED from this policy.

Production mode takes NO injected callbacks: the lease authority, the policy
authorizer, the instance-bound producer registration, the dispatch preparation,
the native decoder and the receipt authority are all CONSTRUCTED here from the
validated enrollment. ``dependencies`` is an explicit test seam: each piece it
supplies replaces the production piece, every piece it does not supply is built
by ``composer_managed_assembly`` from ``dispatch_assembly`` (one construction path
for production and tests). The managed tick never passes it.

The receipt authority (``composer_review.ManagedReceiptAuthority``) is built from
the enrolled ``dispatch_root`` and a lease store pinned to the enrolled database
identity, and is handed to ``composer_review.main(receipt_authority=...)`` next
to, never through, the runner (``build_managed_dispatch`` returns both).

Every missing or invalid piece is one typed hold with a fixed reason from
``composer_review._FIXED_HOLD_REASONS``; the managed enrollment marker (which
switches legacy review off) is published only after the whole assembly is built
and its readiness proven.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
import json
import os
import pwd
import re
import sqlite3
import stat
import sys
from typing import Any, Callable

from . import composer_review as cr
from .auth_lease_authority import (
    AuthorityEndpoint, LeaseAuthorityUnavailable, ProcessTransport, RemoteLeaseStore,
    RouteError, RoutingTable,
)
from .auth_run_lease import LeaseIdentityError, LeaseSchemaError, LeaseStore
from . import composer_managed_assembly as cma
from .composer_managed_runner import (
    ManagedComposerRunner,
    QualifiedProducerRegistration,
)
from .native_auth_observation import (
    PRODUCER_CONTRACTS, executable_refusal, resolve_executable_identity)
from .worker_entry import Gate as MemoryGate
from .native_claude_producer import CLAUDE_PRODUCER_CODE, NativeClaudeProducer
from .native_codex_producer import CODEX_PRODUCER_CODE, NativeCodexProducer

ENROLLMENT_SCHEMA_VERSION = 1
_MAX_ENROLLMENT_BYTES = 64 * 1024
_ENROLLMENT_KEYS = frozenset({
    "schema_version", "enabled", "route_harness", "producer_code",
    "qualified_producers", "lease_authority_path", "lease_authority_remote", "dispatch_root",
    "authorizer_policy", "dispatch_assembly",
})
_ASSEMBLY_KEYS = frozenset({
    "claude_executable", "claude_config_dir", "account_fingerprints", "state_root",
    "policy", "gate",
})
# The Codex route names its CLI and its pinned CODEX_HOME instead of Claude's pair.
_CODEX_ASSEMBLY_KEYS = frozenset({
    "codex_executable", "codex_home", "account_fingerprints", "state_root",
    "policy", "gate",
})
_ASSEMBLY_POLICY_KEYS = frozenset({"state_dir", "live_yaml", "host_ref"})
_ASSEMBLY_GATE_KEYS = frozenset({"harness", "namespace", "source", "source_sha256"})
_GATE_HARNESS_RE = re.compile(r"[a-z][a-z0-9_-]{0,63}")
_GATE_NAMESPACE_RE = re.compile(r"_global|-[A-Za-z0-9_.-]+")
_SHA256_RE = re.compile(r"[0-9a-f]{64}")
_MAX_FINGERPRINTS = 64
_EVIDENCE_SUBTREES = frozenset({"ops", "reviews", "recovery"})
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

# The routes the production assembly builds, by enrolled producer code: the stack
# builder, the native producer class the registration requires, the preparation.
_ASSEMBLED_ROUTES = {
    CLAUDE_PRODUCER_CODE: (cma.build_claude_stack, NativeClaudeProducer, cma.ClaudePreparation),
    CODEX_PRODUCER_CODE: (cma.build_codex_stack, NativeCodexProducer, cma.CodexPreparation),
}


# Typed callable runner that holds fail-closed before any dispatch. It is the very
# class composer_review exempts from the receipt-authority pin: it cannot dispatch.
UnavailableManagedRunner = cr.ManagedHoldRunner


def _hold(code: str, reason: str, receipt_authority: Any = None, **detail: Any) -> UnavailableManagedRunner:
    return UnavailableManagedRunner(code, reason=reason, detail=detail,
                                  receipt_authority=receipt_authority)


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
    # Test seam: admit the LOCAL lease authority form (``lease_authority_path``), which
    # the installed path refuses. The tick never passes it.
    allow_local_lease_authority: bool = False


@dataclass(frozen=True)
class ManagedDispatch:
    """A ready managed dispatch: the runner and the receipt authority the controller
    passes to ``composer_review.main`` next to it."""

    runner: ManagedComposerRunner
    receipt_authority: cr.ManagedReceiptAuthority
    # the production quota source for route selection (None when the preparation
    # is a test seam): the tick hands it to ``composer_review.main`` next to the runner
    quota_source_factory: Any = None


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
    if prefix not in {"lease_authority", "dispatch_root", "enrollment",
                       "assembly_state_root", "assembly_claude_config_dir",
                       "assembly_codex_home",
                       "authority_config", "routing"}:
        raise _Untrusted("composer_managed_entry:invalid_prefix")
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
    except LeaseAuthorityUnavailable as unavailable:
        # fixed literals only: each allowlisted startup code is raised as itself
        startup = cma.authority_hold_reason(unavailable)
        if startup == "authority_unenrolled":
            raise _Untrusted("authority_unenrolled") from None
        if startup == "authority_uninitialized":
            raise _Untrusted("authority_uninitialized") from None
        raise _Untrusted("lease_authority_unavailable") from None
    return RemoteLeaseAuthority(store.authority_path, *endpoint.db_identity), store


def _assembly_dir(path: Any, prefix: str, *, private_parent: bool) -> str:
    """A private uid-owned directory under ``$HOME`` named by the assembly spec."""
    fd, _st = _open_trusted_file(path, private_parent=private_parent, prefix=prefix,
                                 directory=True)
    os.close(fd)
    return path


def _evidence_subtree(path: str, dispatch_root: str) -> bool:
    """``path`` is strictly inside ``dispatch_root`` and not within the evidence
    root's reserved subtrees (``ops``, ``reviews``)."""
    root = os.path.realpath(dispatch_root)
    real = os.path.realpath(path)
    if not real.startswith(root + os.sep):
        return False
    return real.split(os.sep)[len(root.split(os.sep))] not in _EVIDENCE_SUBTREES


def _roots_overlap(paths: list[str]) -> bool:
    real = [os.path.realpath(path) for path in paths]
    for i, first in enumerate(real):
        for second in real[i + 1:]:
            if (first == second or first.startswith(second + os.sep)
                    or second.startswith(first + os.sep)):
                return True
    return False


def _parse_assembly_spec(raw: Any, policy: Mapping[str, Any], dispatch_root: str,
                         producer_code: str = CLAUDE_PRODUCER_CODE) -> Any:
    """Validate the ``dispatch_assembly`` object (strict schema, trusted directories)
    and bind it to the enrolled authorizer policy and evidence root. The enrolled
    producer decides which route's schema applies (Claude or Codex)."""
    codex = producer_code == CODEX_PRODUCER_CODE
    if type(raw) is not dict or set(raw) != (_CODEX_ASSEMBLY_KEYS if codex else _ASSEMBLY_KEYS):
        raise _Untrusted("dispatch_assembly_schema")
    exe = raw["codex_executable" if codex else "claude_executable"]
    prints = raw["account_fingerprints"]
    refs = raw["policy"]
    gate = raw["gate"]
    if (type(exe) is not str or not os.path.isabs(exe)
            or type(prints) is not dict or not prints or len(prints) > _MAX_FINGERPRINTS
            or any(not _nonempty_str(k) or type(v) is not str or _SHA256_RE.fullmatch(v) is None
                   for k, v in prints.items())
            or type(refs) is not dict or set(refs) != _ASSEMBLY_POLICY_KEYS
            or not all(_nonempty_str(v) for v in refs.values())
            or not all(os.path.isabs(refs[k]) for k in ("state_dir", "live_yaml"))
            or type(gate) is not dict or set(gate) != _ASSEMBLY_GATE_KEYS
            or type(gate["harness"]) is not str or _GATE_HARNESS_RE.fullmatch(gate["harness"]) is None
            or type(gate["namespace"]) is not str
            or _GATE_NAMESPACE_RE.fullmatch(gate["namespace"]) is None
            or type(gate["source"]) is not str or not os.path.isabs(gate["source"])
            or type(gate["source_sha256"]) is not str
            or _SHA256_RE.fullmatch(gate["source_sha256"]) is None):
        raise _Untrusted("dispatch_assembly_schema")
    state_root = _assembly_dir(raw["state_root"], "assembly_state_root", private_parent=True)
    # B5: the Claude CLI writes its session transcript (the whole conversation) under
    # CLAUDE_CONFIG_DIR, and the native attestation is read from it. That directory
    # must therefore be inside the enrolled private evidence root (0700 chain), not
    # a separate sink; it may not be the dispatcher's own ``ops`` tree.
    # The Codex CLI likewise writes its rollouts (the whole conversation) and keeps its
    # sign-in under CODEX_HOME: the same placement rule binds it.
    config_dir = (_assembly_dir(raw["codex_home"], "assembly_codex_home", private_parent=True)
                  if codex else
                  _assembly_dir(raw["claude_config_dir"], "assembly_claude_config_dir",
                                private_parent=True))
    # Everything that ever holds proposal text lives INSIDE the enrolled private
    # evidence root, each in its own subtree: the dispatcher's ``ops``, the
    # reviewers' ``reviews``, the CLI config directory and the managed state.
    if not _evidence_subtree(config_dir, dispatch_root):
        raise _Untrusted("dispatch_assembly_config_outside_evidence")
    if not _evidence_subtree(state_root, dispatch_root):
        raise _Untrusted("dispatch_assembly_state_outside_evidence")
    if _roots_overlap([config_dir, state_root]):
        raise _Untrusted("dispatch_assembly_roots_overlap")
    allowed = {ident for ident in map(_executable_identity, policy["allowed_executables"])
               if ident is not None}
    refusal = executable_refusal(exe)
    if refusal in ("executable_owner_untrusted", "executable_writable",
                   "executable_ancestor_untrusted", "executable_ancestor_writable"):
        # an executable that others can rewrite is not allowed, whatever the
        # allowlist says (fixed, already-public refusal code)
        raise _Untrusted("dispatch_assembly_executable_unallowed")
    identity = _executable_identity(exe)
    if identity is None:
        raise _Untrusted("dispatch_assembly_executable_unresolved")
    if identity not in allowed:
        raise _Untrusted("dispatch_assembly_executable_unallowed")
    memory_gate = MemoryGate(gate["harness"], gate["namespace"], gate["source"],
                             gate["source_sha256"])
    if codex:
        return cma.CodexAssemblySpec(
            codex_executable=exe, codex_home=config_dir,
            account_fingerprints=dict(prints), state_root=state_root,
            policy_refs=dict(refs), gate=memory_gate)
    return cma.AssemblySpec(
        claude_executable=exe, claude_config_dir=config_dir,
        account_fingerprints=dict(prints), state_root=state_root,
        policy_refs=dict(refs), gate=memory_gate)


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
    """(dev, inode) of the TRUSTED regular executable ``path`` resolves to, or None.
    Trust is the shared check (``executable_refusal``): owned by this user or
    root, no group/other write bit on the file or on any directory from the root
    down. A device and inode alone prove nothing about a file others may rewrite in
    place, so an untrusted file has no identity here."""
    found = resolve_executable_identity(path)
    if found is None:
        return None
    return found["dev"], found["inode"]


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
            # argv[0] (or the bound descriptor identity in plan['executable']) must reach an allowlisted file
            allowed_idents = {
                ident for ident in map(_executable_identity, allowed) if ident is not None}
            plan_exe = plan.get("executable")
            if plan_exe is not None:
                if (not isinstance(plan_exe, (list, tuple)) or len(plan_exe) < 3
                        or type(plan_exe[1]) is not int or type(plan_exe[2]) is not int
                        or (plan_exe[1], plan_exe[2]) not in allowed_idents):
                    return False
            else:
                launched = _executable_identity(argv[0])
                if launched is None or launched not in allowed_idents:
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

    if (lease_authority_path is not None
            and not (dependencies is not None and dependencies.allow_local_lease_authority is True)):
        # O5: only the remote authority is audited; the local form is a test seam
        return _hold("managed_not_enrolled", "lease_authority_local_refused")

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
    injected = (callable(deps.prepare) and callable(deps.native_decoder)
                and deps.producer is not None and deps.verifier is not None)
    if not injected and enrollment.get("dispatch_assembly") is None:
        return _hold(HOLD_DISPATCH_UNAVAILABLE, "dispatch_assembly_unavailable")

    # The receipt authority is built from the enrolled evidence root and a lease
    # store pinned to the enrolled database identity; the runner is never its source.
    # Built BEFORE producer/assembly qualification so start-of-tick recovery still
    # runs even while new acquisition is held.
    receipt_authority = None
    try:
        if remote_route is not None:
            lease_authority, lease_store = _open_remote_authority(
                *remote_route, deps.lease_transport_factory)
        else:
            lease_store = LeaseStore(lease_authority.path, pin_authority=True,
                                     bound_identity=(lease_authority.dev, lease_authority.ino))
            # open the pinned store once; it refuses a non-current schema (never creates one)
            lease_store.verify_open()
        receipt_authority = cr.ManagedReceiptAuthority(
            dispatch_root=dispatch_root, lease_store=lease_store,
            claude_projects_dir=cr.enrolled_claude_projects_dir(
                enrollment.get("dispatch_assembly"), dispatch_root),
            codex_sessions_dir=cr.enrolled_codex_sessions_dir(
                enrollment.get("dispatch_assembly"), dispatch_root))
    except _Untrusted as refused:
        return _hold("managed_not_enrolled", refused.reason)
    except (ValueError, TypeError, OSError, LeaseSchemaError, LeaseIdentityError, sqlite3.Error):
        return _hold("managed_not_enrolled", "receipt_authority_unavailable")

    spec: Any = None
    if not injected:
        # Whatever the seam does not supply is built from the enrollment. Without the
        # operator inputs there is nothing to build from: one typed hold, no marker.
        raw_assembly = enrollment.get("dispatch_assembly")
        if raw_assembly is None:
            return _hold(HOLD_DISPATCH_UNAVAILABLE, "dispatch_assembly_unavailable",
                         receipt_authority=receipt_authority)
        try:
            spec = _parse_assembly_spec(raw_assembly, policy, dispatch_root, producer_code)
        except _Untrusted as refused:
            return _hold("managed_not_enrolled", refused.reason,
                         receipt_authority=receipt_authority)
        except OSError:
            return _hold("managed_not_enrolled", "dispatch_assembly_schema",
                         receipt_authority=receipt_authority)
        if remote_route is None:
            return _hold(HOLD_DISPATCH_UNAVAILABLE, "dispatch_assembly_requires_remote_authority",
                         receipt_authority=receipt_authority)
        if producer_code not in _ASSEMBLED_ROUTES:
            return _hold(HOLD_DISPATCH_UNAVAILABLE, "dispatch_assembly_producer_unsupported",
                         receipt_authority=receipt_authority)

    producer, verifier = deps.producer, deps.verifier
    if (producer is None) != (verifier is None):
        return _hold("activation_route_unqualified", "producer_registration_unbound",
                     receipt_authority=receipt_authority,
                     harness=route_harness, producer_code=producer_code)
    if producer is None:
        assert spec is not None
        try:
            producer, verifier = _ASSEMBLED_ROUTES[producer_code][0](spec)
        except cma.AssemblyHold as refused:
            return _hold(HOLD_DISPATCH_UNAVAILABLE, refused.reason,
                         receipt_authority=receipt_authority)

    # The instance-bound registration is CONSTRUCTED from the enrolled
    # (harness, producer) pair and the registered objects; a label never qualifies.
    try:
        if (producer_code in _ASSEMBLED_ROUTES
                and not isinstance(producer, _ASSEMBLED_ROUTES[producer_code][1])):
            raise ValueError("an assembled route needs its native producer")
        registration = QualifiedProducerRegistration(producer_code, producer, verifier)
    except (ValueError, TypeError, AttributeError):
        return _hold(
            "activation_route_unqualified",
            "producer_registration_unbound",
            receipt_authority=receipt_authority,
            harness=route_harness,
            producer_code=producer_code,
        )

    try:
        prepare, decoder = deps.prepare, deps.native_decoder
        if prepare is None:
            assert spec is not None and remote_route is not None
            remote = enrollment["lease_authority_remote"]
            prepare = _ASSEMBLED_ROUTES[producer_code][2](
                spec, registration=registration, lease_store=lease_store,
                remote=(remote["pool_id"], remote["host_id"], remote["slot_id"]),
                dispatch_root=dispatch_root, route_harness=route_harness,
                bind_decoder=decoder is None)
        if decoder is None:
            decoder = cma.unbound_native_decoder
        runner = ManagedComposerRunner(
            prepare=prepare,
            native_decoder=decoder,
            qualified_producers={route_harness: registration},
            authorizer=build_policy_authorizer(policy, route_harness),
            lease_authority=lease_authority,
            receipt_authority=receipt_authority,
        )
    except _Untrusted as refused:
        return _hold("managed_not_enrolled", refused.reason,
                     receipt_authority=receipt_authority)
    except cma.AssemblyHold as refused:
        return _hold(HOLD_DISPATCH_UNAVAILABLE, refused.reason,
                     receipt_authority=receipt_authority)
    except (ValueError, TypeError, OSError):
        return _hold("managed_not_enrolled", "receipt_authority_unavailable",
                     receipt_authority=receipt_authority)

    try:
        cr.record_managed_enrollment({
            "route_harness": route_harness,
            "producer_code": producer_code,
            "lease_dev": lease_authority.dev,
            "lease_ino": lease_authority.ino,
        })
    except (OSError, UnicodeError):
        # the pinned receipt authority is KEPT on this hold: the tick still runs
        # recovery (settles pending intents) before it reports the hold
        return _hold("managed_not_enrolled", "enrollment_marker_unwritable",
                     receipt_authority=receipt_authority)

    return ManagedDispatch(
        runner=runner, receipt_authority=receipt_authority,
        quota_source_factory=getattr(prepare, "quota_source_factory", None))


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


# The module has no command line. A format cutover and its old ``reconcile`` verb are
# not supported: a journal written before the artifacts format is held by the tick,
# never converted. Running the module as a script is therefore a refusal with a
# fixed nonzero status, never a successful no-op. (Reconciling a batch recovery
# preserved is the installed tick's ``--reconcile <batch>``, not this module.)
RETIRED_INVOCATION_EXIT = 2


def main(argv: list[str] | None = None) -> int:
    """Refuse every command-line invocation (including the retired ``reconcile``)."""
    print("composer_managed_entry has no command line; the reconcile verb is retired",
          file=sys.stderr)
    return RETIRED_INVOCATION_EXIT


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
