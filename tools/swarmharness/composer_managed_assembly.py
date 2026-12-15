# tools/swarmharness/composer_managed_assembly.py
"""Production dispatch assembly for the managed Composer review route (Claude, Codex).

``composer_managed_entry.build_managed_dispatch`` validates the enrollment and
builds the lease authority, the receipt authority and the policy authorizer.
This module builds what the runner still needs, from the validated
``dispatch_assembly`` enrollment object (``AssemblySpec``) and nothing else:

- the REGISTERED producer (``NativeClaudeProducer`` over a subprocess CLI runner,
  with its trusted acquisition log) and the REGISTERED provenance verifier that
  binds the observed account fingerprint to the enrolled account id;
- ``ClaudePreparation``: the runner's ``prepare`` callable. Per request it admits
  and stages the job, observes quota (planning), reserves the lease, issues the
  activation evidence, builds the dispatcher and the launch command, and returns
  the context ``ManagedComposerRunner.run`` consumes;
- the per-dispatch native decoder, which reads the identity from the Claude
  session transcript the CLI itself wrote (``brain_route``), never from a
  self-report.

The Codex route (``CodexAssemblySpec``, ``build_codex_stack``, ``CodexPreparation``)
is the same preparation with four Codex-specific parts: the producer
(``native_codex_producer``, the CLI's own ``app-server``), the launch argv
(``codex exec``), the session (read from the rollout the CLI wrote, never chosen
here) and the attestation (that rollout's single turn, bound to the dispatch's own
fresh working directory). Admission, lease, staging, journal and recovery are shared.

Fail closed: a build-time defect raises ``AssemblyHold(reason)`` and the entry
turns it into one typed hold; a prepare-time defect raises ``cr.ManagedHold``.
Every reason is in ``composer_review._FIXED_HOLD_REASONS``. Nothing here falls
back to a fixture or a code-only registration.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import asdict, dataclass
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import secrets
import stat
import signal
import subprocess
import threading
import time
from typing import Any, Callable
import uuid

from . import brain_route as br
from . import broker_worker_adapter as bwa
from . import composer_review as cr
from . import durable_fs
from . import review_invocation as invocation
from . import review_jobs as jobs
from . import review_policy as policy_module
from . import review_stage
from . import worker_entry as entry
from .auth_lease_authority import AuthorityHoldCause, LeaseAuthorityUnavailable
from .auth_run_admission import AdmissionController
from .composer_managed_runner import (
    ExpectedNativeIdentity,
    ManagedRunnerHold,
    QualifiedNativeEvidence,
    QualifiedProducerRegistration,
)
from .native_auth_observation import (
    TrustedAcquisitionLog,
    executable_refusal,
    observe_native_auth,
    register_provenance_verifier,
    seal_report,
)
from .native_claude_producer import (
    CLAUDE_GROUP,
    CLAUDE_PLAN,
    CLAUDE_PRODUCER_CODE,
    NativeClaudeProducer,
)
from .native_codex_producer import (
    CODEX_GROUP,
    CODEX_PLAN,
    CODEX_PRODUCER_CODE,
    CODEX_PROVIDER,
    NativeCodexProducer,
)
from .review_completion import Admission

CLAUDE_NATIVE_SOURCE = "claude_output_config"
CLAUDE_PROVIDER = "anthropic"
ACQUISITION_LOG_NAME = "claude-acquisitions.jsonl"
CODEX_NATIVE_SOURCE = "codex_turn_context"
CODEX_ACQUISITION_LOG_NAME = "codex-acquisitions.jsonl"
INVOCATION_DIR = "invocation"
REVIEWS_DIR = "reviews"       # inside the enrolled evidence root: the reviewers' cwds
_CLI_TIMEOUT_S = 90.0
_CLI_OUTPUT_CAP = 1024 * 1024
_LEASE_SECONDS = 3600
_MAX_SNAPSHOT_BYTES = 8 * 1024 * 1024
_PARENT_REF = "composer-managed-review"
_BATCH_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")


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



class AssemblyHold(Exception):
    """Build-time refusal carrying one fixed reason (never payload)."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


# The authority's STARTUP codes: states an operator fixes on the authority host (a store
# never initialized, a config enrolling no bindings). They are fixed strings, so the
# scheduler's hold output carries them as they are; every other authority answer, and a
# transport failure, stays the one generic ``lease_authority_unavailable``. Each must
# also be a member of ``composer_review._FIXED_HOLD_REASONS``, the scheduler's allowlist.
AUTHORITY_STARTUP_CODES = frozenset({"authority_uninitialized", "authority_unenrolled"})


def authority_hold_reason(unavailable: BaseException) -> str:
    """The fixed hold reason for an unavailable authority: its allowlisted startup code
    when it answered one, otherwise the generic code. Never exception text."""
    detail = getattr(unavailable, "detail", None)
    if type(detail) is str and detail in AUTHORITY_STARTUP_CODES:
        return detail
    return "lease_authority_unavailable"


def _fail(reason: str) -> cr.ManagedHold:
    """Prepare-time refusal: a typed pre-effect hold with a fixed reason."""
    return cr.ManagedHold("managed_dispatch_unavailable", reason=reason)


@dataclass(frozen=True)
class AssemblySpec:
    """The validated ``dispatch_assembly`` enrollment object. Paths are already
    checked as private, uid-owned directories under ``$HOME`` by the entry."""

    claude_executable: str
    claude_config_dir: str
    account_fingerprints: Mapping[str, str]
    state_root: str
    policy_refs: Mapping[str, str]
    gate: entry.Gate


@dataclass(frozen=True)
class CodexAssemblySpec:
    """The validated ``dispatch_assembly`` object of a Codex enrollment: the same
    shape as ``AssemblySpec`` with the Codex CLI and its pinned ``CODEX_HOME`` (inside
    the evidence root: the CLI writes its rollouts under ``<codex_home>/sessions``)."""

    codex_executable: str
    codex_home: str
    account_fingerprints: Mapping[str, str]
    state_root: str
    policy_refs: Mapping[str, str]
    gate: entry.Gate


# --------------------------------------------------------------------------
# Producer and verifier
# --------------------------------------------------------------------------

def _base_environment() -> dict[str, str]:
    """The fixed environment of every Claude CLI process: no inherited secrets."""
    environment = {"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8"}
    home = os.environ.get("HOME")
    if home and os.path.isabs(home):
        environment["HOME"] = home
    return environment


def _cli_runner(argv: list[str], env: dict[str, str]) -> tuple[int, bytes]:
    """Run one bracket call of the Claude CLI (no stdin, bounded time and output)."""
    # The credential-bearing probe runs the executable by its absolute path, after the
    # file and every shebang interpreter behind it pass the trust check (owner, write
    # bits, ancestry). A chain that cannot be bound is refused with a fixed code.
    refusal = executable_refusal(argv[0])
    if refusal is not None:
        raise OSError(refusal)
    proc = subprocess.run(argv, executable=os.path.realpath(argv[0]), env=env,
                          stdin=subprocess.DEVNULL, capture_output=True,
                          timeout=_CLI_TIMEOUT_S, check=False)
    return proc.returncode, proc.stdout[:_CLI_OUTPUT_CAP]


def _app_server_runner(argv: list[str], env: dict[str, str],
                       requests: list[dict[str, Any]]) -> bytes:
    """The Codex producer's transport: one ``codex app-server`` over stdio. Each
    request is written as one JSON line; for a request with an ``id`` the reply is
    awaited before the next is written, so the bracket's order is the server's
    order. Bounded in time (one deadline for the whole exchange) and output; the
    process group is always killed. Raises on any shortfall."""
    refusal = executable_refusal(argv[0])
    if refusal is not None:
        raise OSError(refusal)
    proc = subprocess.Popen(argv, executable=os.path.realpath(argv[0]), env=env,
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, start_new_session=True)

    def kill() -> None:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            pass

    timer = threading.Timer(_CLI_TIMEOUT_S, kill)
    timer.start()
    out = bytearray()
    try:
        for request in requests:
            proc.stdin.write(json.dumps(request).encode("utf-8") + b"\n")
            proc.stdin.flush()
            wanted = request.get("id")
            while wanted is not None:
                line = proc.stdout.readline(_CLI_OUTPUT_CAP + 1)
                if not line:
                    raise OSError("app_server_closed")
                out += line
                if len(out) > _CLI_OUTPUT_CAP:
                    raise OSError("app_server_output_cap")
                try:
                    message = json.loads(line)
                except ValueError:
                    continue
                if (isinstance(message, dict) and "method" not in message
                        and message.get("id") == wanted):
                    wanted = None
        return bytes(out)
    finally:
        timer.cancel()
        kill()
        proc.wait()
        for stream in (proc.stdin, proc.stdout):
            try:
                stream.close()
            except OSError:
                pass


def make_claude_verifier(fingerprints: Mapping[str, str]) -> Callable[..., Any]:
    """The registered provenance verifier for the Claude producer. It admits a
    report only when its account fingerprint equals the ENROLLED fingerprint of
    the binding's account (constant time) and, for activation, the acquisition
    record sealed in the trusted log names the same binding and fingerprint."""
    return _make_verifier(fingerprints, CLAUDE_PRODUCER_CODE)


def make_codex_verifier(fingerprints: Mapping[str, str]) -> Callable[..., Any]:
    """The registered provenance verifier for the Codex producer (same rules)."""
    return _make_verifier(fingerprints, CODEX_PRODUCER_CODE)


def _make_verifier(fingerprints: Mapping[str, str], producer_code: str) -> Callable[..., Any]:
    table = dict(fingerprints)

    def verifier(envelope, contract, binding, *, activation=None, acquisition_log=None):
        refused = {"verified": False}
        try:
            expected = table.get(binding["account_id"])
            prov = envelope["provenance"]
            fingerprint = prov.get("account_fingerprint")
            if (contract.producer_code != producer_code
                    or type(expected) is not str or type(fingerprint) is not str
                    or not hmac.compare_digest(expected, fingerprint)
                    or prov.get("host_id") != binding["host_id"]
                    or prov.get("producer_code") != contract.producer_code):
                return refused
            out = {
                "verified": True,
                "report_seal": seal_report(envelope["identity"], prov, envelope["payload"]),
                "account_fingerprint": expected,
                "host_id": binding["host_id"],
                "trust_class": contract.trust_class,
            }
            if activation is not None:
                acq_id = prov.get("acquisition_id")
                rec = (acquisition_log.lookup(acq_id)
                       if acquisition_log is not None and isinstance(acq_id, str) else None)
                if (rec is None or rec.get("binding_id") != binding["binding_id"]
                        or rec.get("account_fingerprint") != expected):
                    return refused
                out.update(lease_id=activation["lease_id"],
                           lease_expires_at=activation["expires_at"],
                           acquisition_id=acq_id, nonce=rec["nonce"],
                           acquired_at=rec["acquired_at"],
                           payload_sha256=rec["payload_sha256"])
            return out
        except (KeyError, TypeError, AttributeError, ValueError, OSError):
            return refused

    return register_provenance_verifier(verifier)


def build_claude_stack(spec: AssemblySpec) -> tuple[NativeClaudeProducer, Callable[..., Any]]:
    """The registered (producer, verifier) pair for the enrolled Claude route."""
    try:
        log = TrustedAcquisitionLog(Path(spec.state_root) / ACQUISITION_LOG_NAME)
    except (OSError, ValueError, UnicodeError):
        raise AssemblyHold("dispatch_assembly_log_unavailable") from None
    try:
        producer = NativeClaudeProducer(
            runner=_cli_runner, config_dir=spec.claude_config_dir, acquisition_log=log,
            expected_fingerprints=dict(spec.account_fingerprints),
            base_env=_base_environment(), executable=spec.claude_executable)
    except ValueError:
        raise AssemblyHold("dispatch_assembly_producer_unavailable") from None
    if producer.executable_identity() is None:
        raise AssemblyHold("dispatch_assembly_executable_unresolved")
    return producer, make_claude_verifier(spec.account_fingerprints)


def build_codex_stack(spec: CodexAssemblySpec) -> tuple[NativeCodexProducer, Callable[..., Any]]:
    """The registered (producer, verifier) pair for the enrolled Codex route."""
    try:
        log = TrustedAcquisitionLog(Path(spec.state_root) / CODEX_ACQUISITION_LOG_NAME)
    except (OSError, ValueError, UnicodeError):
        raise AssemblyHold("dispatch_assembly_log_unavailable") from None
    try:
        producer = NativeCodexProducer(
            runner=_app_server_runner, codex_home=spec.codex_home, acquisition_log=log,
            expected_fingerprints=dict(spec.account_fingerprints),
            base_env=_base_environment(), executable=spec.codex_executable)
    except ValueError:
        raise AssemblyHold("dispatch_assembly_producer_unavailable") from None
    if producer.executable_identity() is None:
        raise AssemblyHold("dispatch_assembly_executable_unresolved")
    return producer, make_codex_verifier(spec.account_fingerprints)


def unbound_native_decoder(_raw: bytes) -> QualifiedNativeEvidence:
    """Runner-level default decoder: refuses. The real decoder is bound to one
    dispatch (operation, session, pid) and arrives through the prepared context."""
    raise ManagedRunnerHold("unknown_native_identity", reason="decoder_unbound")


# --------------------------------------------------------------------------
# Preparation
# --------------------------------------------------------------------------

def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _thaw(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {k: _thaw(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_thaw(v) for v in value]
    return value


def _private_mkdir(path: Path) -> None:
    durable_fs.make_dirs_durable(
        path,
        stop_at=path.parent,
        mode=0o700,
        exist_ok=False,
        sync_dir_fn=cr._sync_dir_path,
    )
    info = os.lstat(path)
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise OSError("unsafe run directory")


def _private_mkdir_durable(path: Path, *, floor: Path) -> None:
    """Create ``path`` (and any missing ancestors below ``floor``) as private 0700
    directories, fsyncing each newly created directory's parent in order."""
    missing: list[Path] = []
    cur = path
    while cur != floor and not _strict_lexists(cur) and cur != cur.parent:
        missing.append(cur)
        cur = cur.parent
    if not missing:
        _private_mkdir(path)
        cr._sync_dir_path(path.parent)
        return
    for target in reversed(missing):
        _private_mkdir(target)
        cr._sync_dir_path(target.parent)


def _write_brief(directory: Path, brief: bytes) -> Path:
    """The broker's immutable stdin artifact: 0400, one link, private directory."""
    path = directory / f"brief-{_sha(brief)}.txt"
    durable_fs.write_exclusive_durable(
        path,
        brief,
        stop_at=directory.parent,
        mode=0o400,
    )
    return path


def _stage_snapshot(cwd: Path, snapshot: bytes) -> tuple[Path, Path, tuple[int, int]]:
    """The reviewer's working directory for ONE dispatch: ``cwd``, a fresh private
    directory in the enrolled evidence root's ``reviews`` subtree, holding the exact
    staged snapshot (0400), where the brief says it is. Returns ``(cwd,
    snapshot_path, (dev, inode))``; the file is read back and its digest checked
    before anything launches."""
    _private_mkdir(cwd)
    path = cwd / cr.SNAPSHOT_NAME
    durable_fs.write_exclusive_durable(
        path,
        snapshot,
        stop_at=cwd.parent,
        mode=0o400,
    )
    identity = _snapshot_identity(path, _sha(snapshot))
    if identity is None:
        raise OSError("staged snapshot does not read back")
    return cwd, path, identity


def _remove_snapshot(cwd: Path, path: Path) -> None:
    """Best effort, after the dispatch's terminal record is durable: the proposal
    copy has no further use. A leftover is a sweepable N2, never an error."""
    for remove, target in ((os.unlink, path), (os.rmdir, cwd)):
        try:
            remove(target)
        except OSError:
            return


def _snapshot_identity(path: Path, expected_sha: str) -> tuple[int, int] | None:
    """``(dev, inode)`` of the staged snapshot iff it is still the one regular,
    single-link, read-only file whose bytes digest to ``expected_sha``."""
    try:
        fd = os.open(str(path), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return None
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                or info.st_nlink != 1 or stat.S_IMODE(info.st_mode) != 0o400
                or info.st_size > _MAX_SNAPSHOT_BYTES):
            return None
        data = os.read(fd, info.st_size + 1)
    except OSError:
        return None
    finally:
        os.close(fd)
    return (info.st_dev, info.st_ino) if _sha(data) == expected_sha else None


class ManagedPreparation:
    """The production ``prepare`` of the managed runner, shared by every route. A
    subclass names its harness constants and supplies three parts: the session it
    launches (``_new_session``), the launch argv (``_command``) and the read-back of
    the CLI's own record of the run (``_attest``)."""

    PROVIDER: str
    PRODUCER_CODE: str
    GROUP: str
    PLAN: str
    ADAPTER_REF: str
    NATIVE_SOURCE: str

    def __init__(self, spec: Any, *, registration: QualifiedProducerRegistration,
                 lease_store: Any, remote: tuple[str, str, str], dispatch_root: str,
                 route_harness: str, bind_decoder: bool = True) -> None:
        self._spec = spec
        self._registration = registration
        self._lease_store = lease_store
        self._pool_id, self._host_id, self._slot_id = remote
        self._dispatch_root = dispatch_root
        self._route_harness = route_harness
        self._bind_decoder = bind_decoder
        self._verify_ready()

    @property
    def attested_native_source(self) -> str:
        """The native source this route reads back: the managed route selection
        admits lanes of exactly this source (``composer_review.select_route``)."""
        return self.NATIVE_SOURCE

    # -- the route-specific parts ---------------------------------------------

    def _new_session(self) -> str | None:
        raise NotImplementedError

    def _command(self, route: Mapping[str, Any], session_id: str | None,
                 workspace: str) -> list[str]:
        raise NotImplementedError

    def _attest(self, session_id: str | None, workspace: str,
                not_before_ns: int) -> tuple[str, br.Attestation]:
        """``(native session, attestation)`` read back from the CLI's own record of
        the dispatch; raises ``br.BrainHold`` (or ``OSError``) when it cannot."""
        raise NotImplementedError

    # -- readiness, proven at build time ------------------------------------

    def _verify_ready(self) -> None:
        spec = self._spec
        try:
            policy_module.observe_default_editor(
                spec.policy_refs["state_dir"], spec.policy_refs["live_yaml"],
                spec.policy_refs["host_ref"])
        except policy_module.Hold:
            raise AssemblyHold("dispatch_assembly_policy_unavailable") from None
        try:
            with open(spec.gate.source, "rb") as source:
                if _sha(source.read(8 * 1024 * 1024)) != spec.gate.source_sha256:
                    raise AssemblyHold("dispatch_assembly_gate_unavailable")
        except OSError:
            raise AssemblyHold("dispatch_assembly_gate_unavailable") from None
        self._reviews_root = Path(self._dispatch_root) / REVIEWS_DIR
        try:
            durable_fs.make_dirs_durable(
                self._reviews_root,
                stop_at=self._reviews_root.parent,
                mode=0o700,
                sync_dir_fn=cr._sync_dir_path,
            )
            info = os.lstat(self._reviews_root)
            if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid()
                    or info.st_mode & 0o077):
                raise OSError("reviews root is not a private directory")
        except OSError:
            raise AssemblyHold("dispatch_assembly_reviews_unavailable") from None
        # Readiness only: the platform supports the broker and its storage can be
        # opened. A broker's storage is SINGLE-USE (a second launch through the same
        # root needs reconciliation), so every dispatch builds its own under its run
        # directory; this probe root is never launched through.
        probe = Path(spec.state_root) / INVOCATION_DIR
        try:
            durable_fs.make_dirs_durable(
                probe,
                stop_at=probe.parent,
                mode=0o700,
                sync_dir_fn=cr._sync_dir_path,
            )
            probe_broker = invocation.Broker(
                probe, worker_workspace=self._reviews_root, qualified_local=True)
        except (invocation.Hold, OSError, ValueError):
            raise AssemblyHold("dispatch_assembly_broker_unavailable") from None
        try:
            self._new_dispatcher(lambda _data: None, probe_broker)
        except (bwa.Hold, OSError, ValueError):
            raise AssemblyHold("dispatch_assembly_dispatcher_unavailable") from None

    def _new_dispatcher(self, readback: Callable[[bytes], Any], broker: Any) -> bwa.Dispatcher:
        return bwa.Dispatcher(
            self._dispatch_root, broker=broker,
            policy_refs=dict(self._spec.policy_refs), gate=self._spec.gate,
            readback=readback)

    # -- quota: the production source of route selection and the planning packet --

    def _binding(self, binding_ref: str, account_id: str, host_id: str) -> dict[str, str]:
        return dict(binding_id=binding_ref, provider=self.PROVIDER, account_id=account_id,
                    host_id=host_id, harness=self._route_harness, pool_id=self._pool_id)

    def _planning_observation(self, binding: dict[str, str]) -> dict[str, Any] | None:
        """One fresh planning observation of the account through the registered
        native producer and verifier (no network beyond the CLI's own); the pool
        observation dict, or None when the account is not verifiably usable."""
        try:
            observed = observe_native_auth(
                binding, producer_code=self.PRODUCER_CODE,
                trusted_producers={self.PRODUCER_CODE: self._registration.producer},
                provenance_verifier=self._registration.verifier, now=time.time(),
                purpose="planning", requested_group=self.GROUP, requested_plan=self.PLAN)
            observation = _thaw(observed.observation)
            if observation.get("auth") != "valid" or observation.get("capacity") != "available":
                return None
            # the pool decision takes whole epoch seconds; flooring both can only
            # shorten the observation's life, never extend it
            observation["observed_at"] = int(observation["observed_at"])
            observation["valid_until"] = int(observation["valid_until"])
        except (ValueError, TypeError, KeyError, OSError):
            return None
        return observation

    def quota_source_factory(self, cfg: Any, host: str, now_epoch: int) -> Callable[[str], Any]:
        """The quota source ``composer_review`` hands to route selection. For a
        lane that is an admitted profile of this route's adapter, of an enrolled account on THIS
        enrolled host it returns what a fresh native observation says; for any
        other lane, or when no fresh observation exists, it returns None and the
        route HOLDs as ``observation_missing`` (a lane never drops out silently)."""
        catalog = (cfg.get("catalog") if isinstance(cfg, dict) else None) or {}

        def source(profile_ref: str) -> dict[str, Any] | None:
            try:
                profile = br._admitted_brain_profile(catalog, profile_ref)
            except br.BrainHold:
                return None
            if (profile["adapter_ref"] != self.ADAPTER_REF or host != self._host_id
                    or profile["account_id"] not in self._spec.account_fingerprints):
                return None
            observation = self._planning_observation(
                self._binding(profile["binding_ref"], profile["account_id"], host))
            if observation is None:
                return None
            # Expiry is judged at USE time with a sample taken AFTER the (slow)
            # acquisition: an observation that has expired, or is dated in the
            # future, is no observation.
            used_at = time.time()
            if not observation["observed_at"] <= used_at < observation["valid_until"]:
                return None
            return {
                "auth_state": "valid",
                # the native observation states capacity categorically
                "quota_remaining": 1,
                "quota_reset_epoch_s": observation["valid_until"],
                "rate_limited": False,
                "observed_at_epoch_s": observation["observed_at"],
            }

        return source

    # -- one dispatch -------------------------------------------------------

    def __call__(self, request: cr.ManagedReviewRequest) -> dict[str, Any]:
        try:
            return self._prepare(request)
        except (cr.ManagedHold, ManagedRunnerHold):
            raise
        except LeaseAuthorityUnavailable as unavailable:
            # an allowlisted startup code (never initialized, nothing enrolled) names
            # the operator action and is preserved; anything else is the generic reason
            startup = authority_hold_reason(unavailable)
            raise _fail(startup if startup in AUTHORITY_STARTUP_CODES
                        else "dispatch_assembly_authority_unavailable") from None
        except (OSError, UnicodeError):
            raise _fail("dispatch_assembly_storage_failed") from None
        except Exception:  # noqa: BLE001 - only a fixed reason leaves this module
            raise _fail("dispatch_assembly_prepare_failed") from None

    def _route(self, request: cr.ManagedReviewRequest) -> dict[str, Any]:
        try:
            route = json.loads(request.route)
        except (TypeError, ValueError):
            raise _fail("dispatch_assembly_route_mismatch") from None
        if (not isinstance(route, dict) or route.get("harness") != self._route_harness
                or route.get("host_id") != self._host_id
                or route.get("native_source") != self.NATIVE_SOURCE
                or any(type(route.get(key)) is not str or not route[key]
                       for key in ("binding_ref", "account_id", "model", "native_effort"))):
            raise _fail("dispatch_assembly_route_mismatch")
        if route["account_id"] not in self._spec.account_fingerprints:
            raise _fail("dispatch_assembly_account_unenrolled")
        return route

    def _prepare(self, request: cr.ManagedReviewRequest) -> dict[str, Any]:
        spec = self._spec
        producer = self._registration.producer
        verifier = self._registration.verifier
        route = self._route(request)
        if type(request.batch) is not str or _BATCH_RE.fullmatch(request.batch) is None:
            raise _fail("dispatch_assembly_batch_invalid")
        if not cr.brief_contains_snapshot(request.brief, request.snapshot):
            raise _fail("dispatch_assembly_snapshot_not_in_brief")
        brief_sha = _sha(request.brief)

        # authority fence: the job's stop generation is the authority's, never invented
        fence = self._lease_store.get_metadata()
        generation = fence.stop_generation

        try:
            selection = policy_module.observe_default_editor(
                spec.policy_refs["state_dir"], spec.policy_refs["live_yaml"],
                spec.policy_refs["host_ref"])
        except policy_module.Hold:
            raise _fail("dispatch_assembly_policy_unavailable") from None

        # one private run directory per prepare: a retry after an operator
        # reconciliation gets a fresh store, never a half-used one
        run_root = Path(spec.state_root) / f"run-{secrets.token_hex(8)}"
        _private_mkdir_durable(run_root, floor=Path(self._dispatch_root))
        _private_mkdir(run_root / "stdin")
        _private_mkdir(run_root / INVOCATION_DIR)
        cr._sync_dir_path(run_root)
        stdin_path = _write_brief(run_root / "stdin", request.brief)

        admission = Admission(
            1, "composer-managed-review", str(uuid.uuid4()), brief_sha,
            ("composer advisory batch review",), self._route_harness, str(uuid.uuid4()),
            selection.editor_identity, selection.editor_binding_digest,
            selection.config_digest, generation)
        envelope = dict(
            schema=1, original_request_sha256=request.digest, parent_ref=_PARENT_REF,
            admission=asdict(admission), admission_digest=admission.digest,
            artifact_sha256=request.snapshot_sha256, source_scope=["composer-batch"],
            review_policy_sha256=selection.policy_digest, protocol=review_stage.PROTOCOL)
        # The attempt id is MINTED by the lease authority before the job is claimed,
        # and the claim journals it: the authority reserves only an id it minted. A
        # crash before the claim leaves an orphan mint that expires unreserved.
        try:
            attempt_id = self._lease_store.mint_attempt()
        except Exception as unavailable:  # noqa: BLE001 - nothing is reserved: a typed pre-effect hold
            startup = authority_hold_reason(unavailable)
            raise _fail(startup if startup in AUTHORITY_STARTUP_CODES
                        else "dispatch_assembly_authority_unavailable") from None
        try:
            store = jobs.Store(run_root / "job")
            cr._sync_dir_path(run_root)
            store.admit(envelope)
            claim = store.change(
                "claim", operation_id=str(uuid.uuid4()), expected_revision=0,
                generation=generation, attempt_id=attempt_id,
                data={"lease_seconds": _LEASE_SECONDS}).state
            token = claim["attempt"]["token"]
            staged = store.change(
                "stage", operation_id=str(uuid.uuid4()), expected_revision=claim["revision"],
                token=token, generation=generation,
                data={"local_subject_digest": request.snapshot_sha256}).state
        except jobs.Hold:
            raise _fail("dispatch_assembly_job_unavailable") from None
        if claim["attempt"]["attempt_id"] != attempt_id:
            raise _fail("dispatch_assembly_job_unavailable")
        session_id = self._new_session()
        operation_id = str(uuid.uuid4())
        # the reviewer's fresh working directory, named now so the binding records it
        # (a Codex rollout is found by it); created with the snapshot in _context
        cwd = self._reviews_root / f"review-{secrets.token_hex(8)}"

        binding = self._binding(route["binding_ref"], route["account_id"], route["host_id"])
        observation = self._planning_observation(binding)
        if observation is None:
            raise _fail("dispatch_assembly_planning_held")
        packet = dict(
            current=binding["binding_id"], candidates=[binding], pool_witnesses=[],
            slots={binding["binding_id"]: self._slot_id},
            policy_revision=fence.policy_revision, stop_generation=fence.stop_generation,
            observations=[observation])

        controller = AdmissionController(self._lease_store)
        lease_job_id = controller.canonical_job_id(
            attempt_id, packet,
            review_job_id=staged["job_id"],
            producer_code=self.PRODUCER_CODE,
            producer_instance_id=self._registration.instance_id,
        ) or staged["job_id"]
        # Bind the batch to this job, attempt and operation BEFORE the lease is reserved
        # (and again, identically, by the runner before launch): a crash anywhere after
        # the reservation then leaves a durable record that names it, so recovery can
        # find the reservation and cancel it instead of leaving the slot occupied.
        record = {
            "schema": 1, "batch": request.batch, "intent_sha256": request.digest,
            "intent_id": getattr(request, "intent_id", "") or "",
            "operation_id": operation_id, "job_id": staged["job_id"],
            "lease_job_id": lease_job_id,
            "attempt_id": attempt_id, "lease_binding_id": binding["binding_id"],
            "store_root": str(store.root), "dispatch_root": str(self._dispatch_root),
            "broker_root": os.path.realpath(run_root / INVOCATION_DIR),
            "provider": self.PROVIDER,
            "workspace": os.path.join(os.path.realpath(cwd.parent), cwd.name),
            "bound_at_ns": time.time_ns(),
        }
        if session_id is not None:
            record["session_id"] = session_id
        try:
            cr.write_managed_binding(self._dispatch_root, request.batch, record)
        except OSError:
            # nothing is reserved and nothing launched: a named pre-effect hold, so the
            # reason (the binding could not be made durable) is visible, never generic
            raise _fail("binding_unwritten") from None
        unconfirmed = ManagedRunnerHold("pre_effect_refused", reason="reservation_unconfirmed")
        # The reservation is checked against the binding AS DURABLY WRITTEN (the
        # record recovery will use): it must name this attempt, lease job and review job.
        # Nothing is reserved yet: an unreadable or absent binding is a typed
        # pre-effect hold, which clears the records.
        try:
            raw_binding = cr._read_exact(
                cr._batch_file(self._dispatch_root, "binding", request.batch), 65536)
            durable_binding = json.loads(raw_binding) if raw_binding is not None else None
        except (OSError, ValueError):
            raise _fail("binding_invalid") from None
        if type(durable_binding) is not dict:
            raise _fail("binding_invalid")
        try:
            reserved = controller.reserve(
                attempt_id, lease_job_id, packet,
                review_job_id=staged["job_id"], binding=durable_binding,
                producer_code=self.PRODUCER_CODE,
                producer_instance_id=self._registration.instance_id)
        except LeaseAuthorityUnavailable:
            raise unconfirmed from None
        reservation = reserved.reservation
        if reservation is None or not reservation.ok or reservation.lease is None:
            cause = getattr(getattr(reservation, "hold", None), "cause", None)
            if getattr(cause, "value", cause) == AuthorityHoldCause.LEASE_AUTHORITY_UNAVAILABLE.value:
                # The authority may have COMMITTED this reservation and lost the reply
                # (timeout, transport failure after the send): that is not a refusal. The
                # intent and the binding stay (a non-typed hold), and the next tick's
                # recovery asks the authority for this attempt and releases it.
                raise unconfirmed
            if (reservation is not None and (getattr(reservation, "created", False) is True
                                             or reservation.lease is not None)
                    and not self._reservation_settled(attempt_id)):
                # A refusal can still carry a COMMITTED reservation the authority
                # considers live (a conservative client deadline refusal, for one). The
                # typed hold below clears the intent and binding, so it is only taken once the
                # authority has confirmed cancellation or expiry of this exact lease;
                # otherwise both stay and the next tick's recovery settles it.
                raise unconfirmed
            raise _fail("dispatch_assembly_reservation_held")
        lease = reservation.lease
        try:
            return self._context(
                request, route, binding, packet, controller, lease, store, staged, token,
                generation, attempt_id, operation_id, session_id, run_root, stdin_path, cwd)
        except Exception:
            # the reservation is ours and nothing launched: cancel it. If it cannot be
            # cancelled the failure is NOT a typed pre-effect hold (which would clear
            # the intent and binding): the intent and binding stay, and the next tick's
            # recovery finds the reservation through them.
            try:
                receipt = self._lease_store.release(attempt_id)
                cancelled = getattr(receipt, "ok", False) is True
            except Exception:
                cancelled = False
            if not cancelled:
                raise ManagedRunnerHold("pre_effect_refused",
                                        reason="reservation_cancel_failed") from None
            raise

    def _reservation_settled(self, attempt_id) -> bool:
        """True only when the authority CONFIRMS the exact attempt's lease is cancelled or
        expired: a release it accepted (or acknowledged as a cancellation tombstone), or
        a lease it reports as released or expired. An outage, a refusal and an
        unreadable answer are all "not settled"."""
        try:
            receipt = self._lease_store.release(attempt_id)
            if getattr(receipt, "ok", False) is True or getattr(receipt, "cancelled", False) is True:
                return True
        except Exception:  # noqa: BLE001 - an unanswered release confirms nothing
            pass
        try:
            current = self._lease_store.get_lease(attempt_id)
        except Exception:  # noqa: BLE001 - an outage is never "settled"
            return False
        return (current is not None and current.attempt_id == attempt_id
                and getattr(current.state, "value", current.state) in ("released", "expired"))

    def _context(self, request, route, binding, packet, controller, lease, store, staged,
                 token, generation, attempt_id, operation_id, session_id, run_root, stdin_path,
                 cwd):
        producer = self._registration.producer
        verifier = self._registration.verifier
        activation = observe_native_auth(
            binding, producer_code=self.PRODUCER_CODE,
            trusted_producers={self.PRODUCER_CODE: producer},
            provenance_verifier=verifier, now=time.time(), purpose="activation",
            lease={"lease_id": attempt_id, "binding_id": binding["binding_id"],
                   "account_id": binding["account_id"], "host_id": binding["host_id"],
                   "active": True, "expires_at": lease.valid_until},
            activation_challenge=lease.activation_challenge,
            requested_group=self.GROUP, requested_plan=self.PLAN)
        if activation.evidence != "lease_bound":
            raise _fail("dispatch_assembly_activation_held")

        workspace = os.path.join(os.path.realpath(cwd.parent), cwd.name)
        command = self._command(route, session_id, workspace)
        environment = {**_base_environment(), **producer.credential_context()}
        # taken before launch: the CLI's record of this run is written after it
        not_before_ns = time.time_ns() - cr.CODEX_ROLLOUT_SLACK_NS

        def readback(_data: bytes) -> dict[str, str]:
            # the CLI's own record of the run attests model and effort
            _session, att = self._attest(session_id, workspace, not_before_ns)
            return {"model": att.model, "provider": self.PROVIDER, "effort": att.effort}

        # the reviewer reads the EXACT staged snapshot from its own working
        # directory, where the brief says it is; verified here and again after exit
        cwd, snapshot_path, snapshot_identity = _stage_snapshot(cwd, request.snapshot)

        try:
            broker = invocation.Broker(run_root / INVOCATION_DIR,
                                       worker_workspace=self._reviews_root, qualified_local=True)
        except invocation.Hold:
            raise _fail("dispatch_assembly_broker_unavailable") from None
        dispatcher = self._new_dispatcher(readback, broker)
        ctx: dict[str, Any] = dict(
            dispatcher=dispatcher, store=store, admission=controller,
            admission_packet=packet, lease_release=self._lease_store.release,
            attempt_id=attempt_id, operation_id=operation_id,
            expected_revision=staged["revision"], token=token, generation=generation,
            command=command, environment=environment, cwd=str(cwd),
            stdin_path=str(stdin_path),
            expected_identity=ExpectedNativeIdentity(
                account_id=route["account_id"], host_id=route["host_id"],
                provider=self.PROVIDER, harness=self._route_harness,
                binding_id=binding["binding_id"], pool_id=self._pool_id),
            expected_job_id=staged["job_id"],
            expected_lease_job_id=lease.job_id,
            activation_evidence=activation,
            # run by the runner once the terminal record is durable and the lease released
            cleanup=lambda: _remove_snapshot(cwd, snapshot_path))
        if self._bind_decoder:
            ctx["native_decoder"] = self._decoder(
                request, route, operation_id, session_id, dispatcher,
                snapshot_path, snapshot_identity, workspace, not_before_ns)
        return ctx

    def _decoder(self, request, route, operation_id, session_id, dispatcher,
                 snapshot_path, snapshot_identity, workspace, not_before_ns):
        def decode(raw: bytes) -> QualifiedNativeEvidence:
            # B3: the verdict is admitted only against the exact snapshot the
            # request is bound to. The reviewer's copy must still be the one file
            # staged for it (same inode, read-only, digest equal to the request's);
            # a missing or substituted snapshot never yields a receipt.
            if not cr.brief_contains_snapshot(request.brief, request.snapshot):
                raise ManagedRunnerHold(
                    "native_binding_mismatch", reason="snapshot_missing_from_brief")
            if _snapshot_identity(snapshot_path, request.snapshot_sha256) != snapshot_identity:
                raise ManagedRunnerHold(
                    "native_binding_mismatch", reason="snapshot_binding_mismatch")
            try:
                native_session, att = self._attest(session_id, workspace, not_before_ns)
                journal = bwa.Journal(Path(dispatcher._op_dir(operation_id)) / "journal.jsonl")
                journal.read()
                pid = ((journal.last("child_started") or {}).get("child") or {}).get("pid")
            except (br.BrainHold, bwa.Hold, OSError, ValueError):
                raise ManagedRunnerHold(
                    "unknown_native_identity", reason="native_attestation_unavailable") from None
            # only the minimal decoded attestation leaves the transcript
            return QualifiedNativeEvidence(
                session=native_session, account_id=route["account_id"], host_id=route["host_id"],
                attestation=att, request_sha256=request.digest, stdout=raw,
                record_key=(operation_id, pid))
        return decode


class ClaudePreparation(ManagedPreparation):
    """The Claude route: ``claude -p`` under a session id chosen here, attested by
    the session transcript the CLI writes under its pinned config directory."""

    PROVIDER = CLAUDE_PROVIDER
    PRODUCER_CODE = CLAUDE_PRODUCER_CODE
    GROUP = CLAUDE_GROUP
    PLAN = CLAUDE_PLAN
    ADAPTER_REF = "consult-claude-v1"
    NATIVE_SOURCE = CLAUDE_NATIVE_SOURCE

    def __init__(self, spec: AssemblySpec, **kwargs: Any) -> None:
        self._projects_dir = Path(spec.claude_config_dir) / "projects"
        super().__init__(spec, **kwargs)

    def _new_session(self) -> str:
        return str(uuid.uuid4())

    def _command(self, route, session_id, workspace):
        return [self._spec.claude_executable, "-p", "--model", route["model"],
                "--effort", route["native_effort"], "--session-id", session_id,
                "--tools", "Read"]

    def _attest(self, session_id, workspace, not_before_ns):
        return session_id, br.claude_attestation_for_session(session_id, self._projects_dir)


class CodexPreparation(ManagedPreparation):
    """The Codex route: ``codex exec`` reading the brief from stdin, in a read-only
    sandbox, in the dispatch's own fresh working directory. ``codex exec`` takes no
    session id: the session is the one its rollout names, and that rollout is found
    by the working directory (``brain_route.codex_attestation_for_exec``). The
    user's ``config.toml`` is ignored, so the argv alone decides model and effort;
    the sign-in still comes from the pinned ``CODEX_HOME``."""

    PROVIDER = CODEX_PROVIDER
    PRODUCER_CODE = CODEX_PRODUCER_CODE
    GROUP = CODEX_GROUP
    PLAN = CODEX_PLAN
    ADAPTER_REF = "consult-codex-v1"
    NATIVE_SOURCE = CODEX_NATIVE_SOURCE

    def __init__(self, spec: CodexAssemblySpec, **kwargs: Any) -> None:
        self._sessions_dir = Path(spec.codex_home) / "sessions"
        super().__init__(spec, **kwargs)

    def _new_session(self) -> None:
        return None

    def _command(self, route, session_id, workspace):
        return [self._spec.codex_executable, "exec", "--model", route["model"],
                "-c", f'model_reasoning_effort="{route["native_effort"]}"',
                "--sandbox", "read-only", "--skip-git-repo-check", "--ignore-user-config",
                "--color", "never", "--cd", workspace, "-"]

    def _attest(self, session_id, workspace, not_before_ns):
        return br.codex_attestation_for_exec(self._sessions_dir, workspace,
                                             not_before_ns=not_before_ns)


__all__ = [
    "AssemblyHold", "AssemblySpec", "ClaudePreparation", "CodexAssemblySpec",
    "CodexPreparation", "ManagedPreparation", "build_claude_stack", "build_codex_stack",
    "make_claude_verifier", "make_codex_verifier", "unbound_native_decoder",
]
