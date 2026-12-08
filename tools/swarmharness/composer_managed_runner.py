"""Managed Composer runner bridging composer_review, Dispatcher, and AdmissionController."""

from dataclasses import asdict, dataclass, field
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import stat
from types import MappingProxyType
from typing import Any, Callable, Mapping

from . import broker_worker_adapter as bwa
from . import composer_review as cr
from . import durable_fs
from . import review_jobs as jobs
from .auth_run_lease import LeaseState, ReleaseReceipt, challenge_instance_tag
from .native_auth_observation import (
    PRODUCER_CONTRACTS,
    producer_instance_digest,
    registered_instance_is,
    resolve_executable_identity,
)

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_REQUESTED_KEYS = ("model", "provider", "effort")
_MAX_STDOUT_BYTES = getattr(cr, "_MANAGED_OUTPUT_CAP", 1024 * 1024)
_UNATTESTED_REASONS = frozenset({"execution_identity_unattested", "requested_effort_unattested"})
# Test-only seam. Production code has no switch for it: the constant is False, the
# managed path never reads any other source, and only a test patching this module
# attribute can admit a code-only (plain producer-code) registration or run against an
# admission controller that does not require instance binding.
_CODE_ONLY_REGISTRATIONS_ALLOWED = False


_VERIFY_HOLD_CODES = frozenset(['child_failed', 'unknown_native_identity', 'waiter_receipt_mismatch', 'waiter_receipt_unverified'])
_VERIFY_REASON_CODES = frozenset(['attempt_receipt_mismatch', 'capture_mismatch', 'capture_seal_mismatch', 'capture_seal_missing', 'envelope_mismatch', 'intent_lease_mismatch', 'job_id_mismatch', 'journal_child_exited_mismatch', 'journal_child_pid_invalid', 'journal_child_started_mismatch', 'journal_outcome_mismatch', 'missing_evidence_dir', 'missing_evidence_stderr', 'missing_evidence_stdout', 'missing_exit_revision', 'missing_job_state', 'missing_job_store', 'missing_journal_child_exited', 'missing_journal_child_started', 'missing_or_unreadable_intent', 'missing_or_unreadable_journal', 'missing_reaped_exit', 'missing_stream_digests', 'non_ok_outcome', 'reaped_exit_mismatch', 'stderr_output_cap', 'stdout_output_cap'])

_PUBLIC_DISPATCH_CODES = frozenset({
    "launch_reconciliation_required", "launch_effect_unresolved", "dispatch_unresolved",
    "recovery_hold", "exit_receipt_unrecorded", "child_identity_unverifiable",
    "recorded_child_pid_reused", "invalid_dispatch_input", "sigchld_ignored",
    "authorization_refused", "authorization_unverified", "submission_refused",
    "admitted_policy_mismatch", "entry_gate_held", "controller_verifier_refused",
    "managed_admission_held",
})
_PUBLIC_OUTCOME_REASONS = _UNATTESTED_REASONS | frozenset({
    "output_cap_exceeded", "submission_authorization_unresolved:managed_admission_held",
})


def _instance_tag(producer_code, instance_id):
    try:
        return challenge_instance_tag(producer_code, instance_id)
    except ValueError:
        return None


def _public_dispatch_code(value):
    return value if type(value) is str and value in _PUBLIC_DISPATCH_CODES else "composer_managed_runner:dispatch_detail_redacted"


def _public_effect(value):
    return value if type(value) is str and value in {"UNKNOWN", "NOT_RELEASED", "RELEASED"} else "composer_managed_runner:effect_redacted"


def _public_status(value):
    return value if type(value) is str and value in {"ok", "not_accepted", "unresolved"} else "composer_managed_runner:status_redacted"


def _public_exit(value):
    return value if type(value) is int and -255 <= value <= 255 else None


def _public_reasons(values):
    return tuple(v if type(v) is str and v in _PUBLIC_OUTCOME_REASONS
                 else "composer_managed_runner:reason_redacted" for v in values)


class ManagedRunnerHold(Exception):
    """Fail-closed hold raised when managed dispatch or verification cannot proceed."""

    def __init__(self, code: str, **detail: Any) -> None:
        self.code = code
        self.detail = detail
        self.no_retry_authorized = True
        super().__init__(code)


@dataclass(frozen=True)
class ExpectedNativeIdentity:
    """Caller-qualified expected native and broker-bound identity."""

    account_id: str
    host_id: str
    provider: str | None = None
    harness: str | None = None
    binding_id: str | None = None
    pool_id: str | None = None
    session: str | None = None


@dataclass(frozen=True)
class QualifiedNativeEvidence:
    """Structured native identity and opaque attestation extracted from readback."""

    session: str
    account_id: str
    host_id: str
    attestation: Any
    request_sha256: str | None = None
    stdout: bytes = b""
    # (operation_id, pid) the native-session record was written for; the runner
    # refuses evidence whose key is not the exact launched invocation.
    record_key: tuple | None = None


@dataclass(frozen=True)
class TerminalEvidence:
    """Durable terminal evidence bound to job, payload, child exit, and identity."""

    job_id: str
    attempt_id: str
    operation_id: str
    store_revision: int
    start_receipt_sha256: str
    invocation_sha256: str
    child_exit_sha256: str
    request_sha256: str
    snapshot_sha256: str
    brief_sha256: str
    route_sha256: str
    outbox_sha256: str
    journal_digest: str
    stdout_sha256: str
    native_stdout_sha256: str
    exit_code: int
    session: str
    account_id: str
    host_id: str
    binding_id: str | None
    attestation_sha256: str
    terminal_digest: str


@dataclass(frozen=True)
class ManagedRunnerResult:
    """Complete verified result returned by ManagedComposerRunner.run."""

    review_result: Any
    outcome: Any
    evidence: TerminalEvidence
    terminal_digest: str
    release_receipt: Any


def _is_sha256(value: Any) -> bool:
    return type(value) is str and _SHA256_RE.fullmatch(value) is not None


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _lease_row(lease_store: Any, attempt_id: str, code: str) -> Any:
    """Read the authority row; a lease authority that cannot answer is a typed hold
    (never an exception, never 'no such lease')."""
    if code not in {"pre_effect_refused", "native_binding_mismatch", "lease_release_failed"}:
        raise ValueError("composer_managed_runner:invalid_lease_hold_code")
    try:
        return lease_store.get_lease(attempt_id)
    except Exception as exc:
        if getattr(exc, "code", None) == "lease_authority_unavailable":
            raise ManagedRunnerHold(code, reason="lease_authority_unavailable") from None
        raise


def _canonical_digest(payload: Any) -> str:
    return _sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode())


def _write_terminal_evidence(record_path: Path, payload: Mapping[str, Any], expected_digest: str) -> None:
    """Publish the terminal evidence record ONCE, atomically, and prove it.

    A record already published is compared and never rewritten: a replay whose
    evidence digests to the expected reference is accepted untouched, any other
    existing content is refused (OSError). A new record is written to a private
    ``O_EXCL`` temp file (every byte, short writes continued), fsynced, published
    by a no-replace atomic link, the temp name removed and the directory fsynced;
    the bytes read BACK from disk must canonically digest to the lease terminal
    reference. An interruption therefore leaves either no record or a complete
    one, never a truncated record beside a released lease."""
    data = json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    if cr._present(record_path):          # strict: a lookup error raises, never "absent"
        if _terminal_evidence_digest(record_path) != expected_digest:
            raise OSError("terminal evidence already published with different content")
        cr._sync_dir_path(record_path.parent)
        return
    try:
        durable_fs.write_exclusive_durable(
            record_path,
            data,
            stop_at=record_path.parent,
            mode=0o600,
        )
    except FileExistsError:
        # A concurrent publisher won: accept only identical evidence.
        if _terminal_evidence_digest(record_path) != expected_digest:
            raise OSError("terminal evidence already published with different content") from None
        cr._sync_dir_path(record_path.parent)
    if _terminal_evidence_digest(record_path) != expected_digest:
        raise OSError("terminal evidence read-back digest mismatch")


def _terminal_evidence_digest(record_path: Path) -> str | None:
    """Canonical digest of the evidence record as it is on disk right now."""
    try:
        raw = cr._read_capped(record_path, 1 << 20)
        if raw is None:
            return None
        payload = json.loads(raw)
    except (OSError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    try:
        return _canonical_digest(payload)
    except (TypeError, ValueError):
        return None


def _coerce_dispatch_path(value: str | os.PathLike[str], field: str) -> str:
    if field not in {"cwd", "stdin_path"}:
        raise ValueError("composer_managed_runner:invalid_path_field")
    try:
        coerced = os.fspath(value)
    except TypeError:
        raise ManagedRunnerHold("pre_effect_refused", reason=f"invalid_{field}") from None
    if not isinstance(coerced, str) or not coerced:
        raise ManagedRunnerHold("pre_effect_refused", reason=f"invalid_{field}")
    return coerced


def _nonempty_str(value: Any) -> bool:
    return isinstance(value, str) and bool(value)


def _verify_streams(reaped_exit: dict[str, Any], stdout: bytes, stderr: bytes) -> None:
    """Both captured streams must be exactly those recorded at reap."""
    for name, raw in (("stdout", stdout), ("stderr", stderr)):
        size = reaped_exit.get(f"{name}_bytes")
        digest = reaped_exit.get(f"{name}_sha256")
        if type(size) is not int or not _is_sha256(digest):
            raise ManagedRunnerHold("waiter_receipt_unverified", reason="missing_stream_digests")
        if size != len(raw) or digest != _sha256(raw):
            raise ManagedRunnerHold("waiter_receipt_mismatch", reason="capture_mismatch")


_CREDENTIAL_PREFIXES = ("CLAUDE_", "ANTHROPIC_")


def _credential_context_refusal(producer: Any, environment: Mapping[str, str]) -> str | None:
    """None when the launch environment carries exactly the credential context the
    producer observed (its pinned config directory and credential-bearing keys);
    a fixed reason otherwise. A producer without a credential context imposes none."""
    context = getattr(producer, "credential_context", None)
    if not callable(context):
        return None
    try:
        observed = context()
    except Exception:  # noqa: BLE001 - an unreadable context refuses
        return "credential_context_unreadable"
    if not isinstance(observed, dict) or not observed:
        return "credential_context_unreadable"
    launch = {k: v for k, v in environment.items() if k.startswith(_CREDENTIAL_PREFIXES)}
    if launch != observed:
        return "credential_context_mismatch"
    return None


def _recorded_executable(producer: Any, challenge: Any) -> dict[str, Any] | None:
    """The executable identity sealed in the producer's acquisition record for this
    activation challenge; None when no single record seals a well-formed one."""
    log = getattr(producer, "acquisition_log", None)
    finder = getattr(log, "lookup_by_nonce", None)
    if not callable(finder) or type(challenge) is not str:
        return None
    try:
        rec = finder(challenge)
    except Exception:  # noqa: BLE001 - an unreadable record seals nothing
        return None
    sealed = rec.get("executable") if isinstance(rec, dict) else None
    if (not isinstance(sealed, dict) or type(sealed.get("path")) is not str
            or type(sealed.get("dev")) is not int or type(sealed.get("inode")) is not int):
        return None
    return sealed


def _executable_refusal(producer: Any, command: Any, challenge: Any = None) -> str | None:
    """None only when the launched argv[0] resolves (realpath, device, inode) to the
    very executable the producer observed; a fixed reason otherwise. A registered
    producer that cannot name its executable refuses."""
    identity_fn = getattr(producer, "executable_identity", None)
    if not callable(identity_fn):
        return "executable_unobserved"
    try:
        observed = identity_fn()
    except Exception:  # noqa: BLE001 - an unreadable observation refuses
        return "executable_unobserved"
    if (not isinstance(observed, dict) or type(observed.get("path")) is not str
            or type(observed.get("dev")) is not int or type(observed.get("inode")) is not int):
        return "executable_unobserved"
    if not isinstance(command, (list, tuple)) or not command:
        return "executable_mismatch"
    launched = resolve_executable_identity(command[0])
    # the same FILE: device and inode (a second path to it, e.g. a hard link, is the
    # same executable; the observed path re-created with a new inode is not)
    if (launched is None or launched["dev"] != observed["dev"]
            or launched["inode"] != observed["inode"]):
        return "executable_mismatch"
    # The acquisition record seals the identity of the CLI that was actually run to
    # observe the credentials; the launched argv[0] must be that same file.
    recorded = _recorded_executable(producer, challenge)
    if recorded is None:
        return "executable_unrecorded"
    if launched["dev"] != recorded["dev"] or launched["inode"] != recorded["inode"]:
        return "executable_mismatch"
    return None


def _plan_executable_matches(plan_exe: Any, producer: Any, challenge: Any = None) -> bool:
    """True iff ``plan_exe`` ([path, dev, inode, ...]) matches the producer's
    observed and sealed executable identity."""
    if (not isinstance(plan_exe, (list, tuple)) or len(plan_exe) < 5
            or type(plan_exe[1]) is not int or type(plan_exe[2]) is not int):
        return False
    try:
        observed = producer.executable_identity()
    except Exception:  # noqa: BLE001
        return False
    if not isinstance(observed, dict) or type(observed.get("dev")) is not int or type(observed.get("inode")) is not int:
        return False
    recorded = _recorded_executable(producer, challenge)
    if recorded is None:
        return False
    return (plan_exe[1], plan_exe[2]) == (observed["dev"], observed["inode"]) == (recorded["dev"], recorded["inode"])


def _find_admission_binding(admission_packet: Any, binding_id: str) -> dict[str, Any]:
    if not isinstance(admission_packet, dict):
        raise ManagedRunnerHold("pre_effect_refused", reason="invalid_admission_packet")
    if admission_packet.get("current") != binding_id:
        raise ManagedRunnerHold("pre_effect_refused", reason="admission_current_mismatch")
    for key in ("candidates", "pool_witnesses"):
        items = admission_packet.get(key)
        if not isinstance(items, list):
            continue
        for item in items:
            if isinstance(item, dict) and item.get("binding_id") == binding_id:
                return item
    raise ManagedRunnerHold("pre_effect_refused", reason="missing_admission_binding")


def _build_requested(route: dict[str, Any], lease_provider: str,
                     requested: dict[str, Any] | None) -> dict[str, str]:
    merged = {
        "model": route.get("model"),
        "provider": route.get("provider") or lease_provider,
        "effort": route.get("native_effort") or route.get("reasoning"),
    }
    if any(not _nonempty_str(merged[k]) for k in _REQUESTED_KEYS):
        raise ManagedRunnerHold("pre_effect_refused", reason="invalid_requested_fields")
    if route.get("provider") is not None and route.get("provider") != lease_provider:
        raise ManagedRunnerHold("pre_effect_refused", reason="route_provider_mismatch")
    if requested is not None:
        if not isinstance(requested, dict):
            raise ManagedRunnerHold("pre_effect_refused", reason="invalid_requested_override")
        for key, value in requested.items():
            if key not in _REQUESTED_KEYS or value != merged[key]:
                raise ManagedRunnerHold("pre_effect_refused", reason="requested_override_refused")
    return {k: merged[k] for k in _REQUESTED_KEYS}


@dataclass(frozen=True)
class QualifiedProducerRegistration:
    """Instance-bound qualification: the live TrustedProducer (with its registered
    acquisition log) and the registered provenance verifier. String labels are
    refused at construction, and a registration whose objects are no longer the
    registered instances is refused at run."""

    producer_code: str
    producer: Any
    verifier: Any
    instance_id: str = field(init=False)

    def __post_init__(self) -> None:
        if not self.verify_live_objects():
            raise ValueError("qualified producer must bind registered producer, log and verifier instances")
        object.__setattr__(self, "instance_id", self._digest())

    def _digest(self) -> str:
        log = self.producer.acquisition_log
        return producer_instance_digest(self.producer_code, self.producer.instance_id,
                                        log.instance_id, self.verifier.instance_id)

    def verify_live_objects(self) -> bool:
        log = getattr(self.producer, "acquisition_log", None)
        return (registered_instance_is(getattr(self.producer, "instance_id", None), self.producer)
                and registered_instance_is(getattr(log, "instance_id", None), log)
                and registered_instance_is(getattr(self.verifier, "instance_id", None), self.verifier))


def _freeze_value(value: Any) -> Any:
    if isinstance(value, Mapping):
        return MappingProxyType({k: _freeze_value(v) for k, v in value.items()})
    if isinstance(value, (list, tuple)):
        return tuple(_freeze_value(v) for v in value)
    return value


class ManagedComposerRunner:
    """Executes a ManagedReviewRequest through Dispatcher and verifies native proof."""

    # It durably binds the batch to its operation BEFORE any launch (see ``run``), so
    # the controller may treat "intent without binding" as "nothing ran" for it only.
    writes_managed_binding = True

    def __init__(self, *, prepare: Callable[[cr.ManagedReviewRequest], dict[str, Any]] | None = None,
                 native_decoder: Callable[[bytes], QualifiedNativeEvidence] | None = None,
                 qualified_producers: Mapping[str, str | QualifiedProducerRegistration] | None = None,
                 authorizer: Callable[[dict[str, Any], dict[str, Any]], bool] | None = None,
                 lease_authority: Any = None,
                 receipt_authority: Any = None) -> None:
        """qualified_producers maps a route harness to the configured producer code
        or QualifiedProducerRegistration this caller qualifies for it. A harness with
        no configured producer is unqualified, whatever the producer contract list says.

        ``authorizer`` and ``lease_authority`` are the production authority: when
        set (by the validated enrollment) the runner uses that authorizer and
        refuses any caller-supplied one, and it dispatches and releases only
        through a lease store whose pinned database is exactly that authority."""
        producers = {} if qualified_producers is None else dict(qualified_producers)
        for harness, entry in producers.items():
            if not isinstance(entry, QualifiedProducerRegistration) and not _CODE_ONLY_REGISTRATIONS_ALLOWED:
                raise ValueError("managed path requires an instance-bound QualifiedProducerRegistration")
            code = entry.producer_code if isinstance(entry, QualifiedProducerRegistration) else entry
            contract = PRODUCER_CONTRACTS.get(code) if type(code) is str else None
            if type(harness) is not str or contract is None or contract.harness != harness:
                raise ValueError("qualified producer must name a PRODUCER_CONTRACTS entry for its harness")
        self.qualified_producers: Mapping[str, str | QualifiedProducerRegistration] = MappingProxyType(producers)
        self.prepare = prepare
        self.native_decoder = native_decoder
        # Receipts this runner issued, each pinned with the journal path and the
        # lease authority it was verified against.
        self._issued: dict[str, dict[str, Any]] = {}
        self.authorizer = authorizer
        self.lease_authority = lease_authority
        # The factory-built independent receipt authority, pinned to the enrolled
        # dispatch root and lease database. It, never the dispatcher or verifier a
        # preparation callback supplies, decides whether a release may happen.
        self.receipt_authority = receipt_authority

    def verify_terminal_receipt(self, receipt: Any) -> bool:
        """Re-derive a receipt this runner issued from its pinned journal (reaped exit
        row and outcome) and its pinned lease authority row (RELEASED, exact terminal
        reference). Any receipt this runner did not issue is refused."""
        pinned = self._issued.get(getattr(receipt, "terminal_digest", None))
        if pinned is None or pinned["receipt"] != receipt:
            return False
        try:
            journal = bwa.Journal(pinned["journal_path"])
            exited = journal.last("child_exited")
            outcome = journal.last("outcome")
            if not isinstance(exited, dict) or not isinstance(outcome, dict):
                return False
            if (_sha256(jobs._bytes(exited)) != receipt.child_exit_sha256
                    or _sha256(jobs._bytes(outcome)) != receipt.journal_digest
                    or (exited.get("child") or {}).get("operation_id") != receipt.operation_id):
                return False
            # The evidence record is READ from disk and its digest recomputed; it is
            # never reconstructed from the receipt or from in-memory state.
            if _terminal_evidence_digest(pinned["evidence_path"]) != receipt.terminal_digest:
                return False
            row = pinned["lease_store"].get_lease(receipt.attempt_id)
        except Exception:
            return False
        return (row is not None and row.attempt_id == receipt.attempt_id
                and row.job_id == cr._binding_lease_job_id(receipt)
                and row.state == LeaseState.RELEASED
                and row.terminal_ref == receipt.terminal_digest)

    def _require_lease_bound(self, lease_store: Any, lease_release: Any) -> None:
        """Dispatch and release go to the enrolled lease database and no other."""
        authority = self.lease_authority
        if authority is None:
            return
        pinned = getattr(lease_store, "authority_path", None)
        if (pinned is None or not authority.matches_path(pinned)
                or not authority.still_bound()
                # the store itself must carry the enrolled identity, so every
                # SQLite open is checked against the descriptor actually opened
                or getattr(lease_store, "bound_identity", None) != (authority.dev, authority.ino)
                or getattr(lease_release, "__self__", None) is not lease_store
                or getattr(lease_release, "__name__", None) != "release"):
            raise ManagedRunnerHold("pre_effect_refused", reason="lease_authority_mismatch")

    def _require_dispatch_bound(self, dispatcher: Any) -> None:
        """With a pinned receipt authority, the dispatcher must write under exactly
        the enrolled evidence root: evidence a preparation callback keeps elsewhere
        can never back a release."""
        authority = self.receipt_authority
        if authority is None:
            if self.lease_authority is not None:
                raise ManagedRunnerHold("pre_effect_refused", reason="receipt_authority_required")
            return
        try:
            root = getattr(dispatcher, "root", None)
            bound = (root is not None
                     and os.path.samestat(os.lstat(os.fspath(root)),
                                          os.lstat(os.fspath(authority.ops_root))))
        except (OSError, TypeError, ValueError):
            bound = False
        if not bound:
            raise ManagedRunnerHold("pre_effect_refused", reason="dispatch_root_mismatch")

    def _require_configured_harness(self, harness: Any) -> str | QualifiedProducerRegistration:
        if not _nonempty_str(harness) or harness not in self.qualified_producers:
            raise ManagedRunnerHold("activation_route_unqualified", harness="composer_managed_runner:unqualified_harness")
        return self.qualified_producers[harness]

    def __call__(self, request: cr.ManagedReviewRequest) -> cr.ManagedReviewResult:
        if self.prepare is None:
            raise ManagedRunnerHold("pre_effect_refused", reason="missing_prepare")
        # Producer qualification is decided before any dispatch preparation runs.
        if not isinstance(request, cr.ManagedReviewRequest):
            raise ManagedRunnerHold("pre_effect_refused", reason="invalid_request_type")
        try:
            route = json.loads(request.route)
        except (TypeError, ValueError):
            raise ManagedRunnerHold("pre_effect_refused", reason="invalid_request_route") from None
        self._require_configured_harness(route.get("harness") if isinstance(route, dict) else None)
        ctx = dict(self.prepare(request))
        # an optional post-release hook (the preparation's own scratch): it runs only
        # after ``run`` returned, i.e. the terminal record is durable and the lease
        # released; a failing hook never changes the verified result
        cleanup = ctx.pop("cleanup", None)
        result = self.run(request=request, **ctx).review_result
        if callable(cleanup):
            try:
                cleanup()
            except Exception:  # noqa: BLE001 - best effort
                pass
        return result

    def run(
        self,
        *,
        request: cr.ManagedReviewRequest,
        dispatcher: Any,
        store: Any,
        admission: Any,
        admission_packet: dict[str, Any],
        lease_release: Callable[[str], Any] | None,
        attempt_id: str,
        operation_id: str,
        expected_revision: int,
        token: str,
        generation: int,
        command: list[str],
        environment: dict[str, str],
        cwd: str | Path,
        stdin_path: str | Path,
        expected_identity: ExpectedNativeIdentity,
        native_decoder: Callable[[bytes], QualifiedNativeEvidence] | None = None,
        requested: dict[str, Any] | None = None,
        authorize: Callable[[dict[str, Any], dict[str, Any]], bool] | None = None,
        expected_job_id: str | None = None,
        expected_lease_job_id: str | None = None,
        activation_evidence: Any = None,
        activation_observer: Callable[[Any, dict[str, Any]], Any] | None = None,
    ) -> ManagedRunnerResult:
        if not isinstance(request, cr.ManagedReviewRequest):
            raise ManagedRunnerHold("pre_effect_refused", reason="invalid_request_type")
        if not (_is_sha256(request.outbox_sha256) and _is_sha256(request.snapshot_sha256)
                and _sha256(request.snapshot) == request.snapshot_sha256):
            raise ManagedRunnerHold("pre_effect_refused", reason="invalid_request_digests")
        if not expected_identity.account_id or not expected_identity.host_id:
            raise ManagedRunnerHold("pre_effect_refused", reason="invalid_expected_identity")

        if self.authorizer is not None:
            # production: the authorizer is built from the enrolled policy only
            if authorize is not None:
                raise ManagedRunnerHold("pre_effect_refused", reason="injected_authorizer_refused")
            authorize = self.authorizer
        decoder = native_decoder or self.native_decoder
        if not callable(decoder):
            raise ManagedRunnerHold("pre_effect_refused", reason="missing_native_decoder")
        if not callable(lease_release):
            raise ManagedRunnerHold("pre_effect_refused", reason="missing_lease_release")
        if not callable(authorize):
            raise ManagedRunnerHold("pre_effect_refused", reason="authorizer_required")

        dispatch_cwd = _coerce_dispatch_path(cwd, "cwd")
        dispatch_stdin = _coerce_dispatch_path(stdin_path, "stdin_path")

        try:
            route = json.loads(request.route)
        except (TypeError, ValueError):
            raise ManagedRunnerHold("pre_effect_refused", reason="invalid_request_route") from None
        if not isinstance(route, dict):
            raise ManagedRunnerHold("pre_effect_refused", reason="invalid_request_route")
        route_harness = route.get("harness")
        configured_entry = self._require_configured_harness(route_harness)
        if not isinstance(configured_entry, QualifiedProducerRegistration):
            if not _CODE_ONLY_REGISTRATIONS_ALLOWED:
                raise ManagedRunnerHold("pre_effect_refused", reason="producer_registration_unbound")
        elif not configured_entry.verify_live_objects():
            raise ManagedRunnerHold("pre_effect_refused", reason="producer_registration_unbound")
        configured_producer = (
            configured_entry.producer_code
            if isinstance(configured_entry, QualifiedProducerRegistration)
            else configured_entry
        )
        configured_instance_id = (
            configured_entry.instance_id
            if isinstance(configured_entry, QualifiedProducerRegistration)
            else None
        )
        frozen_command = tuple(command)
        frozen_environment = MappingProxyType(dict(environment))
        frozen_route = _freeze_value(route)
        native_source = route.get("native_source")
        route_account_id = route.get("account_id")
        route_host_id = route.get("host_id")
        route_binding_ref = route.get("binding_ref")
        if not all(_nonempty_str(v) for v in (native_source, route_account_id, route_host_id)):
            raise ManagedRunnerHold("pre_effect_refused", reason="invalid_route_identity")

        lease_store = getattr(admission, "_store", None)
        if lease_store is None or not hasattr(lease_store, "get_lease"):
            raise ManagedRunnerHold("pre_effect_refused", reason="missing_lease_store")
        self._require_lease_bound(lease_store, lease_release)
        self._require_dispatch_bound(dispatcher)
        lease_rec = _lease_row(lease_store, attempt_id, "pre_effect_refused")
        if lease_rec is None:
            raise ManagedRunnerHold("pre_effect_refused", reason="missing_admitted_lease")
        binding = _find_admission_binding(admission_packet, lease_rec.binding_id)
        admitted_account = binding.get("account_id")
        if (not _nonempty_str(admitted_account)
                or binding.get("harness") != route_harness
                or binding.get("host_id") != lease_rec.host_id
                or binding.get("provider") != lease_rec.provider):
            raise ManagedRunnerHold("pre_effect_refused", reason="invalid_admission_binding")
        lease_job_id = expected_lease_job_id if expected_lease_job_id is not None else expected_job_id
        if (lease_rec.host_id != route_host_id
                or admitted_account != route_account_id
                or (route_binding_ref is not None and route_binding_ref != lease_rec.binding_id)
                or (lease_job_id is not None and lease_rec.job_id != lease_job_id)):
            raise ManagedRunnerHold("pre_effect_refused", reason="lease_route_mismatch")
        if (expected_identity.account_id != admitted_account
                or expected_identity.host_id != lease_rec.host_id
                or (expected_identity.provider is not None and expected_identity.provider != lease_rec.provider)
                or (expected_identity.binding_id is not None and expected_identity.binding_id != lease_rec.binding_id)):
            raise ManagedRunnerHold("pre_effect_refused", reason="expected_identity_lease_mismatch")

        brief_sha = _sha256(request.brief)
        route_sha = _sha256(request.route)
        dispatch_requested = _build_requested(route, lease_rec.provider, requested)
        if activation_evidence is None and activation_observer is not None:
            if not callable(activation_observer):
                raise ManagedRunnerHold("pre_effect_refused", reason="invalid_activation_observer")
            activation_evidence = activation_observer(lease_rec, binding)
        # The configured producer (and instance when registered) must have been bound into the
        # challenge at reserve. An unbound challenge cannot prove which producer the evidence
        # must come from.
        challenge = lease_rec.activation_challenge
        if not (_nonempty_str(challenge) and ":" in challenge):
            raise ManagedRunnerHold("pre_effect_refused", reason="producer_code_unbound")
        chal_parts = challenge.split(":")
        if chal_parts[0] != configured_producer:
            raise ManagedRunnerHold("pre_effect_refused", reason="producer_code_mismatch")
        if configured_instance_id is not None:
            # the challenge names the instance by the store-derived tag only
            if len(chal_parts) != 3 or chal_parts[1] != _instance_tag(
                    configured_producer, configured_instance_id):
                raise ManagedRunnerHold("pre_effect_refused", reason="producer_instance_mismatch")
        if activation_evidence is not None:
            ev_producer = (
                activation_evidence.get("producer_code")
                if isinstance(activation_evidence, Mapping)
                else getattr(activation_evidence, "producer_code", None)
            )
            if ev_producer != configured_producer:
                raise ManagedRunnerHold("pre_effect_refused", reason="producer_code_mismatch")
            if configured_instance_id is not None:
                ev_instance = (
                    activation_evidence.get("producer_instance_id")
                    if isinstance(activation_evidence, Mapping)
                    else getattr(activation_evidence, "producer_instance_id", None)
                )
                if ev_instance != configured_instance_id:
                    raise ManagedRunnerHold("pre_effect_refused", reason="producer_instance_mismatch")

        if (getattr(admission, "require_instance_binding", False) is not True
                and not _CODE_ONLY_REGISTRATIONS_ALLOWED):
            raise ManagedRunnerHold("pre_effect_refused", reason="admission_instance_binding_required")

        credential_producer = (configured_entry.producer
                               if isinstance(configured_entry, QualifiedProducerRegistration) else None)
        if _credential_context_refusal(credential_producer, frozen_environment) is not None:
            raise ManagedRunnerHold("pre_effect_refused", reason="credential_context_mismatch")
        if credential_producer is not None:
            exe_reason = _executable_refusal(credential_producer, frozen_command, challenge)
            if exe_reason is not None:
                raise ManagedRunnerHold("pre_effect_refused", reason=exe_reason)

        expected_command_digest = jobs.digest(frozen_command)
        expected_env_digest = jobs.digest(dict(frozen_environment))
        broker_root = getattr(getattr(getattr(dispatcher, "broker", None), "storage", None), "root", None)
        storage_failed = [False]

        def _authorize(plan: dict[str, Any], state: dict[str, Any]) -> bool:
            if state.get("revision") == expected_revision + 1 or state.get("state") in ("intent", "apply-intent"):
                try:
                    job_state_disk = store.get().state
                    if not isinstance(job_state_disk, dict) or job_state_disk.get("revision") != expected_revision + 1:
                        storage_failed[0] = True
                        return False
                    if broker_root is not None:
                        broot = Path(broker_root)
                        if not all(
                            (info := cr._lookup(broot / name)) is not None
                            and stat.S_ISREG(info.st_mode)
                            for name in ("intent.json", "broker.json")
                        ):
                            storage_failed[0] = True
                            return False
                except Exception:
                    storage_failed[0] = True
                    return False
            env = state.get("envelope") or {}
            job_id_expected = expected_job_id if expected_job_id is not None else state.get("job_id")
            if plan.get("job_id") != job_id_expected or plan.get("attempt_id") != lease_rec.attempt_id:
                return False
            if state.get("job_id") != job_id_expected or (state.get("attempt") or {}).get("attempt_id") != lease_rec.attempt_id:
                return False
            if plan.get("command_digest") != expected_command_digest:
                return False
            if plan.get("environment_digest") != expected_env_digest:
                return False
            # The grant re-reads the credential context the producer observed and
            # refuses a launch whose environment diverges from it.
            if _credential_context_refusal(credential_producer, frozen_environment) is not None:
                return False
            if credential_producer is not None:
                if _executable_refusal(credential_producer, frozen_command, challenge) is not None:
                    return False
                if "executable" in plan and not _plan_executable_matches(
                        plan.get("executable"), credential_producer, challenge):
                    return False
            plan_cwd = plan.get("cwd")
            # The broker records the RESOLVED working directory (and its dev/inode);
            # compare it with the resolved dispatch directory, so a root reached
            # through a symlinked ancestor is not refused as a mismatch.
            try:
                dispatch_resolved = str(Path(dispatch_cwd).resolve(strict=True))
            except (OSError, RuntimeError):
                return False
            if not isinstance(plan_cwd, list) or not plan_cwd or plan_cwd[0] != dispatch_resolved:
                return False
            if plan.get("stdin_digest") != brief_sha:
                return False
            if plan.get("local_subject_digest") != request.snapshot_sha256:
                return False
            if env.get("original_request_sha256") != request.digest:
                return False
            if env.get("artifact_sha256") != request.snapshot_sha256:
                return False
            if expected_job_id is not None and plan.get("job_id") != expected_job_id:
                return False
            frozen_plan = {k: _freeze_value(v) for k, v in plan.items()}
            frozen_plan.update(
                argv=frozen_command,
                env=frozen_environment,
                cwd=tuple(plan_cwd),
                stdin_digest=plan["stdin_digest"],
                route=frozen_route,
            )
            # Only a literal True from the supplied authorizer approves; a truthy refusal does not.
            return authorize(MappingProxyType(frozen_plan), _freeze_value(state)) is True

        def _verify_and_release(outcome: Any) -> ManagedRunnerResult:
            broker_cause = getattr(outcome, "broker_cause", None)
            native_effect = getattr(outcome, "native_effect", None)
            reasons = tuple(getattr(outcome, "reasons", ()))
            if native_effect == "UNKNOWN":
                raise ManagedRunnerHold(
                    "ambiguous_launch",
                    dispatcher_code=_public_dispatch_code(broker_cause),
                    native_effect=_public_effect(native_effect),
                    result_status=_public_status(outcome.result_status),
                    exit=_public_exit(outcome.exit),
                    reasons=_public_reasons(reasons),
                )
            if native_effect == "NOT_RELEASED":
                if (broker_cause == "managed_admission_held"
                        or "submission_authorization_unresolved:managed_admission_held" in reasons):
                    raise ManagedRunnerHold(
                        "managed_admission_held",
                        result_status=_public_status(outcome.result_status),
                        exit=_public_exit(outcome.exit),
                        reasons=_public_reasons(reasons),
                    )
                raise ManagedRunnerHold(
                    "pre_effect_refused",
                    dispatcher_code=_public_dispatch_code(broker_cause),
                    native_effect=_public_effect(native_effect),
                    result_status=_public_status(outcome.result_status),
                    exit=_public_exit(outcome.exit),
                    reasons=_public_reasons(reasons),
                )
            if type(outcome.exit) is not int or outcome.exit != 0:
                if "submission_authorization_unresolved:managed_admission_held" in reasons:
                    raise ManagedRunnerHold(
                        "managed_admission_held",
                        result_status=_public_status(outcome.result_status),
                        exit=_public_exit(outcome.exit),
                        reasons=_public_reasons(reasons),
                    )
                raise ManagedRunnerHold("child_failed", result_status=_public_status(outcome.result_status), exit=_public_exit(outcome.exit))
            if outcome.result_status != "ok":
                other_reasons = [r for r in getattr(outcome, "reasons", ()) if r not in _UNATTESTED_REASONS]
                if other_reasons:
                    raise ManagedRunnerHold(
                        "child_failed", result_status=_public_status(outcome.result_status),
                        exit=_public_exit(outcome.exit), reasons=_public_reasons(tuple(other_reasons)),
                    )
            elif any(outcome.attested.get(k) != dispatch_requested[k] for k in _REQUESTED_KEYS):
                raise ManagedRunnerHold("attested_mismatch", attested="composer_managed_runner:attested_mismatch")

            job_state = store.get().state
            if not isinstance(job_state, dict):
                raise ManagedRunnerHold("waiter_receipt_unverified", reason="missing_job_state")
            job_id = job_state.get("job_id")
            if not isinstance(job_id, str) or not job_id:
                raise ManagedRunnerHold("waiter_receipt_unverified", reason="missing_job_id")
            if expected_job_id is not None and job_id != expected_job_id:
                raise ManagedRunnerHold("waiter_receipt_mismatch", reason="job_id_mismatch")
            store_revision = job_state.get("revision")
            op_dir = Path(dispatcher._op_dir(operation_id))
            ok_verified, v_hold, v_reason, verified_info = cr.verify_job_exit_and_captures(
                store,
                operation_id=operation_id,
                job_id=job_id,
                attempt_id=attempt_id,
                request_digest=request.digest,
                snapshot_sha256=request.snapshot_sha256,
                expected_revision=expected_revision,
                expected_exit=outcome.exit,
                outcome_status=outcome.result_status,
                outcome_journal_digest=outcome.journal_digest,
                journal_dir=op_dir,
                evidence_dir=outcome.evidence_directory,
                max_output_bytes=_MAX_STDOUT_BYTES,
                allow_unattested=True,
            )
            if not ok_verified or verified_info is None:
                v_hold = v_hold if type(v_hold) is str and v_hold in _VERIFY_HOLD_CODES else "composer_managed_runner:verification_held"
                v_reason = v_reason if type(v_reason) is str and v_reason in _VERIFY_REASON_CODES else "composer_managed_runner:verification_detail_redacted"
                raise ManagedRunnerHold(v_hold, reason=v_reason)
            journal = bwa.Journal(op_dir / "journal.jsonl")
            child_pid = verified_info["child_pid"]
            start_receipt_sha256 = verified_info["start_receipt_sha256"]
            invocation_sha256 = verified_info["invocation_sha256"]
            child_exit_sha256 = verified_info["child_exit_sha256"]
            raw_stdout = verified_info["raw_stdout"]
            raw_stderr = verified_info["raw_stderr"]
            decoder_failure = None
            try:
                native = decoder(raw_stdout)
            except ManagedRunnerHold:
                raise
            except (Exception, SystemExit) as exc:
                # A payload-bearing SystemExit is a decoder failure like any other:
                # only the exception type name leaves this handler.
                decoder_failure = type(exc).__name__
            if decoder_failure is not None:
                raise ManagedRunnerHold("unknown_native_identity", reason="composer_managed_runner:decoder_failure")

            if type(native) is not QualifiedNativeEvidence or type(native.attestation) is not cr.br.Attestation:
                raise ManagedRunnerHold("unknown_native_identity", reason="invalid_native_attestation")
            if native.record_key != (operation_id, child_pid):
                raise ManagedRunnerHold("native_binding_mismatch", reason="record_key_mismatch")
            if not all(type(v) is str and bool(v) for v in (
                native.account_id, native.host_id,
                native.attestation.source, native.attestation.model, native.attestation.effort,
            )):
                raise ManagedRunnerHold("unknown_native_identity", reason="missing_native_fields")
            if not cr.native_session_valid(native.session):
                raise ManagedRunnerHold("unknown_native_identity", reason="invalid_native_session")
            if type(native.stdout) is not bytes or len(native.stdout) > _MAX_STDOUT_BYTES:
                raise ManagedRunnerHold("unknown_native_identity", reason="invalid_native_stdout")
            if not _is_sha256(native.request_sha256):
                raise ManagedRunnerHold("unknown_native_identity", reason="missing_request_sha256")

            current_lease = _lease_row(lease_store, attempt_id, "native_binding_mismatch")
            if (current_lease is None
                    or current_lease.attempt_id != attempt_id
                    or current_lease.job_id != lease_rec.job_id
                    or current_lease.binding_id != lease_rec.binding_id
                    or current_lease.host_id != route_host_id
                    or current_lease.provider != dispatch_requested["provider"]):
                raise ManagedRunnerHold("native_binding_mismatch", reason="lease_binding_mismatch")
            if native.attestation.source != native_source:
                raise ManagedRunnerHold("native_binding_mismatch", reason="attestation_source_mismatch")
            try:
                cr.br.verify_native_binding(native.attestation, route)
            except cr.br.BrainHold as held:
                reason = held.code if held.code in {"native_source_mismatch", "native_model_mismatch", "native_effort_mismatch"} else "composer_managed_runner:native_binding_refused"
                raise ManagedRunnerHold("native_binding_mismatch", reason=reason) from None
            if (native.attestation.model != dispatch_requested["model"]
                    or native.attestation.effort != dispatch_requested["effort"]):
                raise ManagedRunnerHold("native_binding_mismatch", reason="attestation_mismatch")
            if (native.account_id != admitted_account
                    or native.host_id != current_lease.host_id):
                raise ManagedRunnerHold("native_binding_mismatch", reason="identity_mismatch")
            if native.request_sha256 != request.digest:
                raise ManagedRunnerHold("native_binding_mismatch", reason="request_sha256_mismatch")
            if outcome.result_status != "ok":
                raise ManagedRunnerHold(
                    "child_failed", result_status=_public_status(outcome.result_status), exit=_public_exit(outcome.exit), reasons=_public_reasons(reasons),
                )

            receipt = cr.ManagedNativeReceipt(native.session, native.account_id, native.host_id, native.attestation)

            attestation_sha256 = _canonical_digest(asdict(native.attestation))
            evidence_payload = dict(
                job_id=job_id,
                attempt_id=attempt_id,
                operation_id=operation_id,
                start_receipt_sha256=start_receipt_sha256,
                invocation_sha256=invocation_sha256,
                child_exit_sha256=child_exit_sha256,
                request_sha256=request.digest,
                snapshot_sha256=request.snapshot_sha256,
                brief_sha256=brief_sha,
                route_sha256=route_sha,
                outbox_sha256=request.outbox_sha256,
                journal_digest=outcome.journal_digest,
                stdout_sha256=_sha256(raw_stdout),
                native_stdout_sha256=_sha256(native.stdout),
                exit_code=outcome.exit,
                session=native.session,
                account_id=native.account_id,
                host_id=native.host_id,
                binding_id=current_lease.binding_id,
                attestation_sha256=attestation_sha256,
            )
            terminal_digest = _canonical_digest(evidence_payload)
            # Commit native attestation AND the complete terminal record digest
            # (plus store_root) to the durable journal BEFORE publishing
            # terminal-evidence.json, so recovery and every barrier compare
            # against the journalled digest rather than recomputing from disk.
            try:
                existing_rows = journal.read()
            except (OSError, bwa.Hold):
                raise ManagedRunnerHold("lease_release_failed", reason="native_journal_read_failed") from None
            existing_native = next(
                (r for r in reversed(existing_rows)
                 if isinstance(r, dict) and r.get("event") == "native_attested"),
                None,
            )
            if existing_native is None:
                try:
                    journal.append(
                        "native_attested",
                        session=native.session,
                        account_id=native.account_id,
                        host_id=native.host_id,
                        attestation_sha256=attestation_sha256,
                        terminal_digest=terminal_digest,
                        store_root=str(store.root),
                        # the artifact format is a JOURNAL fact (cycle 8): legacy
                        # acceptance provenance never rests on the marker
                        artifacts_format=cr.JOURNAL_ARTIFACTS_FORMAT,
                    )
                except (OSError, bwa.Hold):
                    raise ManagedRunnerHold("lease_release_failed", reason="native_journal_append_failed") from None
            elif (existing_native.get("session") != native.session
                  or existing_native.get("account_id") != native.account_id
                  or existing_native.get("host_id") != native.host_id
                  or existing_native.get("attestation_sha256") != attestation_sha256):
                raise ManagedRunnerHold("native_binding_mismatch", reason="native_journal_mismatch")
            elif existing_native.get("terminal_digest") != terminal_digest:
                raise ManagedRunnerHold("lease_release_failed", reason="terminal_journal_mismatch")
            evidence = TerminalEvidence(
                **evidence_payload,
                store_revision=store_revision,
                terminal_digest=terminal_digest,
            )
            # The terminal evidence record is written durably BEFORE the release; its
            # canonical digest is the lease terminal reference, so the controller's own
            # receipt authority can re-derive request, output and exit from it.
            record_path = Path(dispatcher._op_dir(operation_id)) / cr._TERMINAL_EVIDENCE
            try:
                _write_terminal_evidence(record_path, evidence_payload, terminal_digest)
            except (OSError, ValueError):
                raise ManagedRunnerHold("lease_release_failed", reason="terminal_evidence_unwritten") from None
            # Release barrier: the evidence root, ops and the operation directory must be
            # durable before the lease may commit RELEASED.
            try:
                dispatcher.confirm_durable(operation_id)
            except (OSError, bwa.Hold):
                raise ManagedRunnerHold("lease_release_failed", reason="evidence_ancestry_unsynced") from None
            self._require_lease_bound(lease_store, lease_release)
            # Re-verify ALL durable attempt evidence (exit receipt, both capture seals,
            # successful outcome, journalled native attestation, and journalled terminal
            # digest) before releasing the lease.
            release_binding = {
                "operation_id": operation_id,
                "job_id": job_id,
                "lease_job_id": current_lease.job_id,
                "attempt_id": attempt_id,
                "lease_binding_id": current_lease.binding_id,
                "intent_sha256": request.digest,
                "snapshot_sha256": request.snapshot_sha256,
                "store_root": str(store.root),
                "dispatch_root": str(Path(dispatcher._op_dir(operation_id)).parent.parent),
                "ops_root": str(Path(dispatcher._op_dir(operation_id)).parent),
                "evidence_dir": outcome.evidence_directory,
                "returncode": outcome.exit,
                "stdout": native.stdout,
                "native": receipt,
                "terminal_digest": terminal_digest,
                "journal_digest": outcome.journal_digest,
                "child_exit_sha256": child_exit_sha256,
                "invocation_sha256": invocation_sha256,
                "start_receipt_sha256": start_receipt_sha256,
                "lease_store": lease_store,
            }
            lease_req = (
                "lease_released"
                if current_lease.state == LeaseState.RELEASED
                else "lease_unreleased"
            )
            if not cr.verify_attempt_evidence(
                Path(dispatcher._op_dir(operation_id)).parent.parent,
                release_binding,
                require=("exit", "captures", "outcome", "native_attested",
                         "terminal_digest", "terminal_file", lease_req),
            ):
                raise ManagedRunnerHold("lease_release_failed", reason="receipt_authority_refused")
            # The factory's independent authority, pinned to the enrolled dispatch
            # root, re-derives the terminal record from disk and compares the native
            # session and attestation to it BEFORE the lease may change state.
            self._require_dispatch_bound(dispatcher)
            if self.receipt_authority is not None:
                prospective = cr.ManagedTerminalReceipt(
                    terminal_digest=terminal_digest,
                    journal_digest=outcome.journal_digest,
                    invocation_sha256=invocation_sha256,
                    child_exit_sha256=child_exit_sha256,
                    start_receipt_sha256=start_receipt_sha256,
                    job_id=job_id,
                    attempt_id=attempt_id,
                    operation_id=operation_id,
                    lease_state="pending",
                    lease_terminal_ref=terminal_digest,
                    lease_job_id=current_lease.job_id,
                )
                try:
                    authorised = self.receipt_authority.verify_for_release(
                        prospective, request_digest=request.digest,
                        stdout=native.stdout, returncode=outcome.exit, native=receipt) is True
                except Exception:  # noqa: BLE001 - an unreadable authority refuses
                    authorised = False
                if not authorised:
                    raise ManagedRunnerHold("lease_release_failed", reason="receipt_authority_refused")
            try:
                # A remote authority cannot read this controller's evidence root. It is
                # sent ONLY the identifiers it binds and the digest of the private
                # record; the record itself (it holds the native session) never leaves.
                extra = ({"terminal_evidence": {
                    "attempt_id": attempt_id, "job_id": current_lease.job_id,
                    "binding_id": current_lease.binding_id,
                    "terminal_digest": terminal_digest}}
                         if getattr(lease_store, "accepts_terminal_evidence", False) else {})
                release_receipt = lease_release(attempt_id, terminal_ref=terminal_digest, **extra)
            except Exception as exc:
                raise ManagedRunnerHold("lease_release_failed", reason="composer_managed_runner:release_failure") from None
            if not isinstance(release_receipt, ReleaseReceipt):
                raise ManagedRunnerHold("lease_release_failed", reason="unrecognized_release_receipt")
            if not release_receipt.ok:
                raise ManagedRunnerHold("lease_release_failed", hold="composer_managed_runner:release_held")
            released_lease = release_receipt.lease
            if (released_lease is None
                    or released_lease.attempt_id != attempt_id
                    or released_lease.job_id != current_lease.job_id
                    or released_lease.state != LeaseState.RELEASED
                    or released_lease.terminal_ref != terminal_digest):
                raise ManagedRunnerHold("lease_release_failed", reason="release_receipt_mismatch")
            # The callback's receipt is not the authority: the pinned row must now be RELEASED
            # with the exact terminal reference.
            durable = _lease_row(lease_store, attempt_id, "lease_release_failed")
            if (durable is None
                    or durable.state != LeaseState.RELEASED
                    or durable.terminal_ref != terminal_digest):
                raise ManagedRunnerHold("lease_release_failed", reason="authority_row_unreleased")
            terminal_receipt = cr.ManagedTerminalReceipt(
                terminal_digest=terminal_digest,
                journal_digest=outcome.journal_digest,
                invocation_sha256=invocation_sha256,
                child_exit_sha256=child_exit_sha256,
                start_receipt_sha256=start_receipt_sha256,
                job_id=job_id,
                attempt_id=attempt_id,
                operation_id=operation_id,
                lease_state=durable.state.value,
                # the authority row's reference was just verified to derive from this
                # digest (``durable.terminal_ref == terminal_digest`` above); the receipt
                # carries the controller's own digest as plain text, never the row object
                lease_terminal_ref=terminal_digest,
                lease_job_id=durable.job_id,
            )
            self._issued[terminal_digest] = dict(receipt=terminal_receipt,
                                                 journal_path=journal.path, lease_store=lease_store,
                                                 evidence_path=record_path)
            review_result = cr.ManagedReviewResult(
                request.digest, outcome.exit, native.stdout, receipt, terminal_receipt,
            )
            return ManagedRunnerResult(review_result, outcome, evidence, terminal_digest, release_receipt)

        # Durable batch -> operation binding, in the enrolled private evidence root and
        # BEFORE the launch: recovery reads only this record to find what to settle.
        # With a pinned receipt authority (production) the binding is mandatory and goes
        # to ITS evidence root (the dispatcher was already proven to be built on it);
        # a runner without one (test-only construction) binds only a dispatcher that
        # names a root.
        authority = self.receipt_authority
        evidence_root = (authority.dispatch_root if authority is not None
                         else getattr(getattr(dispatcher, "root", None), "parent", None))
        if evidence_root is not None:
            try:
                broker_root = getattr(getattr(getattr(dispatcher, "broker", None), "storage", None),
                                      "root", None)
                binding_payload = {
                    "schema": 1,
                    "batch": request.batch,
                    "intent_sha256": request.digest,
                    "intent_id": getattr(request, "intent_id", "") or "",
                    "operation_id": operation_id,
                    "job_id": expected_job_id or lease_rec.job_id,
                    "lease_job_id": lease_rec.job_id,
                    "attempt_id": attempt_id,
                    "lease_binding_id": lease_rec.binding_id,
                    "store_root": str(store.root),
                    "dispatch_root": str(evidence_root),
                    "broker_root": str(broker_root) if broker_root is not None else "",
                }
                if isinstance(expected_identity, ExpectedNativeIdentity):
                    binding_payload["provider"] = expected_identity.provider
                if isinstance(command, (list, tuple)) and "--session-id" in command:
                    idx = list(command).index("--session-id")
                    if idx + 1 < len(command) and type(command[idx + 1]) is str and command[idx + 1]:
                        binding_payload["session_id"] = command[idx + 1]
                cr.write_managed_binding(evidence_root, request.batch, binding_payload)
            except OSError:
                raise ManagedRunnerHold("pre_effect_refused", reason="binding_unwritten") from None

        try:
            dispatch_extra = (
                {"lease_job_id": expected_lease_job_id}
                if (expected_lease_job_id is not None
                    and expected_job_id is not None
                    and expected_lease_job_id != expected_job_id)
                else {}
            )
            outcome = dispatcher.dispatch(
                store,
                operation_id=operation_id,
                expected_revision=expected_revision,
                token=token,
                generation=generation,
                command=list(frozen_command),
                environment=dict(frozen_environment),
                cwd=dispatch_cwd,
                stdin_path=dispatch_stdin,
                requested=dispatch_requested,
                authorize=_authorize,
                admission=admission,
                admission_packet=admission_packet,
                activation_evidence=activation_evidence,
                **dispatch_extra,
            )
        except ManagedRunnerHold as held:
            if held.code in cr._TYPED_RUNNER_HOLDS:
                try:
                    receipt = lease_release(attempt_id)
                    cancelled = getattr(receipt, "ok", False) is True
                except Exception:
                    cancelled = False
                if not cancelled:
                    raise ManagedRunnerHold("pre_effect_refused",
                                            reason="reservation_cancel_failed") from None
            raise
        except Exception as exc:
            if storage_failed[0]:
                try:
                    receipt = lease_release(attempt_id)
                    cancelled = getattr(receipt, "ok", False) is True
                except Exception:
                    cancelled = False
                if not cancelled:
                    raise ManagedRunnerHold("pre_effect_refused",
                                            reason="reservation_cancel_failed") from None
                raise ManagedRunnerHold("managed_dispatch_unavailable",
                                        reason="dispatch_assembly_storage_failed") from None
            code = str(getattr(exc, "code", type(exc).__name__))
            if code == "launch_reconciliation_required":
                try:
                    journal = bwa.Journal(Path(dispatcher._op_dir(operation_id)) / "journal.jsonl")
                    rows = journal.read()
                    held_row = journal.last("held")
                    current_lease = lease_store.get_lease(attempt_id)
                    if (journal.last("child_started") is None
                            and journal.last("child_exited") is None
                            and any(r.get("event") == "held" and r.get("code") == "controller_verifier_refused" for r in rows)
                            and isinstance(held_row, dict)
                            and held_row.get("native_effect") == "NOT_RELEASED"
                            and current_lease is not None
                            and current_lease.state == LeaseState.RESERVED):
                        raise ManagedRunnerHold(
                            "pre_effect_refused", dispatcher_code="controller_verifier_refused"
                        ) from None
                except ManagedRunnerHold:
                    raise
                except Exception:
                    pass
            if code in {
                "invalid_dispatch_input",
                "sigchld_ignored",
                "authorization_refused",
                "authorization_unverified",
                "submission_refused",
                "admitted_policy_mismatch",
                "entry_gate_held",
                "controller_verifier_refused",
            }:
                raise ManagedRunnerHold("pre_effect_refused", dispatcher_code=code) from None
            if (
                code in {
                    "launch_reconciliation_required",
                    "launch_effect_unresolved",
                    "dispatch_unresolved",
                    "recovery_hold",
                    "exit_receipt_unrecorded",
                    "child_identity_unverifiable",
                    "recorded_child_pid_reused",
                    "evidence_unavailable",
                }
                or isinstance(exc, OSError)
                or "unresolved" in code
                or "ambiguous" in code
                or "reconciliation" in code
            ):
                public_code = code if code in {
                    "launch_reconciliation_required", "launch_effect_unresolved", "dispatch_unresolved",
                    "recovery_hold", "exit_receipt_unrecorded", "child_identity_unverifiable",
                    "recorded_child_pid_reused", "evidence_unavailable",
                } else "composer_managed_runner:ambiguous_dispatch"
                raise ManagedRunnerHold("ambiguous_launch", dispatcher_code=public_code) from None
            raise ManagedRunnerHold("dispatch_failed", dispatcher_code="composer_managed_runner:dispatch_failed") from None

        if storage_failed[0]:
            try:
                receipt = lease_release(attempt_id)
                cancelled = getattr(receipt, "ok", False) is True
            except Exception:
                cancelled = False
            if not cancelled:
                raise ManagedRunnerHold("pre_effect_refused",
                                        reason="reservation_cancel_failed") from None
            raise ManagedRunnerHold("managed_dispatch_unavailable",
                                    reason="dispatch_assembly_storage_failed")
        return _verify_and_release(outcome)
