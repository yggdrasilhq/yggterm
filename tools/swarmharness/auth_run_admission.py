from dataclasses import dataclass
import hashlib
import json
import math
import re
import time
from typing import Any

from .auth_pool import PrelaunchDecision, decide_prelaunch
from .auth_run_lease import (
    BeginReceipt, Hold, HoldCause, LeaseRecord, LeaseState, LeaseStore, ReserveReceipt,
    challenge_instance_tag, compute_job_id, lease_evidence_digest,
)
from .native_auth_observation import require_activation_evidence

_MAX_EVIDENCE_AGE_S = 300
_INSTANCE_DIGEST_RE = re.compile(r"^[0-9a-f]{64}$")
_MAX_PACKET_BYTES = 256 * 1024
_MAX_LIST_LEN = 256
_MAX_ID_LEN = 256
_PACKET_KEYS = frozenset({
    "current",
    "candidates",
    "observations",
    "pool_witnesses",
    "slots",
    "policy_revision",
    "stop_generation",
})


def _binding_matches(binding: Any, *, attempt_id: Any, lease_job_id: Any,
                     review_job_id: Any) -> bool:
    """The durable binding names this attempt, its lease job and its review job."""
    return (type(binding) is dict and type(review_job_id) is str
            and binding.get("attempt_id") == attempt_id
            and binding.get("lease_job_id") == lease_job_id
            and binding.get("job_id") == review_job_id)


@dataclass(frozen=True)
class AdmissionResult:
    decision: PrelaunchDecision
    reservation: ReserveReceipt | BeginReceipt | None = None

    @property
    def launch_granted(self) -> bool:
        return self.reservation is not None and self.reservation.launch_granted


def _strict_int(value: Any, name: str, *, minimum: int = 0) -> int:
    if type(value) is not int or not minimum <= value < 2**63:
        raise ValueError(f"{name} must be an int >= {minimum}")
    return value


def _opaque_str(value: Any, name: str) -> str:
    if (
        type(value) is not str
        or not value
        or len(value) > _MAX_ID_LEN
        or value != value.strip()
        or any(ord(char) < 32 or ord(char) == 127 for char in value)
    ):
        raise ValueError(f"{name} must be a valid non-empty string")
    return value


def _validate_packet(packet: dict[str, Any]) -> tuple[dict[str, Any], bytes]:
    if type(packet) is not dict:
        raise ValueError("packet must be a mapping")
    if set(packet.keys()) != _PACKET_KEYS:
        raise ValueError("packet must have exact seven required keys")
    _opaque_str(packet["current"], "current")
    _strict_int(packet["policy_revision"], "policy_revision", minimum=0)
    _strict_int(packet["stop_generation"], "stop_generation", minimum=0)
    for key in ("candidates", "observations", "pool_witnesses"):
        val = packet[key]
        if type(val) is not list or len(val) > _MAX_LIST_LEN:
            raise ValueError(f"{key} must be a list of at most {_MAX_LIST_LEN}")
    slots = packet["slots"]
    if type(slots) is not dict or len(slots) > _MAX_LIST_LEN:
        raise ValueError(f"slots must be a dict of at most {_MAX_LIST_LEN}")
    for binding_id, slot_id in slots.items():
        _opaque_str(binding_id, "slots key")
        _opaque_str(slot_id, "slots value")
    try:
        raw = json.dumps(
            packet,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")
    except (TypeError, ValueError, RecursionError):
        raise ValueError("packet must be JSON-serializable") from None
    if len(raw) > _MAX_PACKET_BYTES:
        raise ValueError("packet exceeds 256KiB limit")
    return json.loads(raw), raw


class AdmissionController:
    """Recheck a trusted packet before reserving or consuming launch permission.

    The caller owns producer provenance and the external broker launch fence.
    Display output lacks the evidence required by this controller.
    """

    def __init__(self, store: LeaseStore, *, clock=time.time):
        self._store = store
        self._clock = clock
        # Instance binding is the DEFAULT and has no public switch: a reservation must
        # bind the producer code and the instance digest of the exact registered
        # producer, log and verifier objects, and a begin must present evidence issued
        # by those same instances. A code-only reservation or challenge never admits.
        # The only way to build a controller without it is `_test_only_unbound_admission`
        # below, which no production module references.
        self._require_instance_binding = True

    @property
    def require_instance_binding(self) -> bool:
        return self._require_instance_binding is True

    @property
    def clock_is_wall(self) -> bool:
        return self._clock is time.time and bool(getattr(self._store, "clock_is_wall", False))

    @property
    def lifetime_clock_is_boot(self) -> bool:
        """The authority judges every lease deadline on its boot-time clock under its
        boot id (never the wall clock); a grant lifetime is only relied on then."""
        return bool(getattr(self._store, "lifetime_clock_is_boot", False))

    def freeze_for_dispatch(self, packet):
        """Bind a detached packet to this local authority without exporting its path."""
        authority = self._store.authority_path
        if authority is None:
            raise ValueError("managed dispatch requires a pinned lease authority")
        snapshot, encoded = _validate_packet(packet)
        identity = (
            "local-auth-admission-v1", str(authority),
            hashlib.sha256(encoded).hexdigest(),
        )
        digest = hashlib.sha256(json.dumps(identity, ensure_ascii=True).encode()).hexdigest()
        return snapshot, digest

    def _plan(self, attempt_id, job_id, packet):
        _opaque_str(attempt_id, "attempt_id")
        _opaque_str(job_id, "job_id")
        packet, raw = _validate_packet(packet)
        now = self._clock()
        if type(now) not in (int, float) or not math.isfinite(now) or not 1 <= now < 2**63:
            raise ValueError("invalid admission clock")
        now_int = int(now)
        candidates = packet["candidates"]
        witnesses = packet["pool_witnesses"]
        observations = packet["observations"]
        decision = decide_prelaunch(
            packet["current"], candidates, observations,
            pool_witnesses=witnesses, now_epoch=now_int, max_age_s=_MAX_EVIDENCE_AGE_S,
        )
        slots = packet["slots"]
        if set(slots) != {item["binding_id"] for item in candidates}:
            raise ValueError("slots must cover exactly the admitted candidates")

        bindings = {item["binding_id"]: item for item in (*witnesses, *candidates)}
        for binding in bindings.values():
            for identifier in binding.values():
                _opaque_str(identifier, "binding identifier")

        deadlines = []
        for obs in observations:
            binding = bindings.get(obs["binding_id"])
            if binding is None or any(obs[key] != value for key, value in binding.items()):
                continue
            when = obs["observed_at"]
            if when > now:
                return PrelaunchDecision("hold", None, "future_observation"), None, None, now
            expires = min(obs["valid_until"], when + _MAX_EVIDENCE_AGE_S + 1)
            if when > 0 and now < expires:
                deadlines.append(expires)
        if decision.action == "hold":
            return decision, None, None, now
        if not deadlines:
            return PrelaunchDecision("hold", None, "missing_admission_deadline"), None, None, now

        selected = bindings[decision.binding_id]
        deadline = min(deadlines)
        slot = slots[decision.binding_id]
        digest = hashlib.sha256(json.dumps(
            ["ygg-auth-admission-v1", attempt_id, hashlib.sha256(raw).hexdigest(),
             decision.action, selected, slot, deadline],
            sort_keys=True, separators=(",", ":"), allow_nan=False,
        ).encode()).hexdigest()
        return decision, dict(
            evidence_digest=digest, valid_until=deadline,
            provider=selected["provider"], pool_id=selected["pool_id"],
            host_id=selected["host_id"], slot_id=slot, binding_id=decision.binding_id,
            policy_revision=packet["policy_revision"], stop_generation=packet["stop_generation"],
        ), selected, now

    def canonical_job_id(
        self, attempt_id: str, packet: dict, *, review_job_id: str,
        producer_code: str, producer_instance_id: str,
    ) -> str | None:
        """Compute the authority-canonical job_id for a reserve request from this packet.
        It hashes every declared reserve argument, the review job id included, so the
        lease the authority grants is bound to the exact review request."""
        _decision, plan, _selected, _observed_at = self._plan(attempt_id, review_job_id, packet)
        if plan is None:
            return None
        return compute_job_id({
            **plan,
            "attempt_id": attempt_id,
            "review_job_id": review_job_id,
            "producer_code": producer_code,
            "producer_instance_id": producer_instance_id,
        })

    def reserve(self, attempt_id, job_id, packet, *, review_job_id: str, binding: Any,
                producer_code: str | None = None,
                producer_instance_id: str | None = None) -> AdmissionResult:
        """Reserve for the attempt the durable ``binding`` records.

        The binding is written BEFORE the reservation (recovery finds the lease
        through it), so it must already name exactly this attempt, this lease job and
        this review job. The review job id is also a hashed reserve argument: the
        authority's lease binds it, and a reservation whose review job differs from
        the binding's is refused here, before the authority is asked."""
        if not _binding_matches(binding, attempt_id=attempt_id, lease_job_id=job_id,
                                review_job_id=review_job_id):
            return AdmissionResult(PrelaunchDecision("hold", None, "review_job_binding_mismatch"))
        decision, plan, _selected, observed_at = self._plan(attempt_id, job_id, packet)
        if plan is None:
            self._store.expire_if_due(attempt_id)   # the store's clock decides (item 10)
            return AdmissionResult(decision)
        if self._require_instance_binding and (
            type(producer_code) is not str or not producer_code
            or type(producer_instance_id) is not str
            or _INSTANCE_DIGEST_RE.fullmatch(producer_instance_id) is None
        ):
            return AdmissionResult(PrelaunchDecision("hold", None, "instance_binding_required"))
        return AdmissionResult(decision, self._store.reserve(
            attempt_id, job_id, producer_code=producer_code,
            producer_instance_id=producer_instance_id, review_job_id=review_job_id, **plan))

    def guard_start(self, result: AdmissionResult):
        """Guard the one-byte local barrier of the same accepted attempt."""
        if not isinstance(result.reservation, BeginReceipt) or not result.launch_granted:
            raise ValueError("committed start permission required")
        return self._store.guard_start(result.reservation.lease)

    def begin(self, attempt_id, job_id, packet, *, activation_evidence=None) -> AdmissionResult:
        decision, plan, selected, observed_at = self._plan(attempt_id, job_id, packet)
        if plan is None or selected is None:
            self._store.expire_if_due(attempt_id)   # the store's clock decides (item 10)
            return AdmissionResult(decision)
        stored = self._store.get_lease(attempt_id)
        if stored is None:
            return AdmissionResult(PrelaunchDecision("hold", None, "missing_reservation"))
        if stored.job_id != job_id:
            return AdmissionResult(
                decision,
                BeginReceipt(False, False, stored, Hold(HoldCause.EVIDENCE_MISMATCH, "job_id_mismatch")),
            )
        if stored.challenge_consumed:
            return AdmissionResult(PrelaunchDecision("hold", None, "activation_challenge_replayed"))
        bound_producer = None
        bound_instance_id = None
        if stored.activation_challenge and ":" in stored.activation_challenge:
            parts = stored.activation_challenge.split(":", 2)
            bound_producer = parts[0]
            if len(parts) == 3:
                bound_instance_id = parts[1]
        if self._require_instance_binding and (bound_producer is None or bound_instance_id is None):
            return AdmissionResult(PrelaunchDecision("hold", None, "instance_binding_required"))
        try:
            obs = require_activation_evidence(
                activation_evidence,
                lease_id=attempt_id,
                lease_expires_at=stored.valid_until,
                now=observed_at,
                expected_challenge=stored.activation_challenge,
                challenge_issued_at=stored.challenge_issued_at,
                expected_producer_code=bound_producer,
                max_age_s=_MAX_EVIDENCE_AGE_S,
            )
        except ValueError:
            self._store.expire_if_due(attempt_id)   # the store's clock decides (item 10)
            return AdmissionResult(PrelaunchDecision("hold", None, "missing_activation_evidence"))
        if bound_producer is not None and getattr(activation_evidence, "producer_code", None) != bound_producer:
            return AdmissionResult(PrelaunchDecision("hold", None, "activation_binding_mismatch"))
        if bound_instance_id is not None:
            # the challenge names the instance only by the store's tag (item 11)
            try:
                tag = challenge_instance_tag(
                    bound_producer, getattr(activation_evidence, "producer_instance_id", None))
            except ValueError:
                tag = None
            if tag is None or tag != bound_instance_id:
                return AdmissionResult(PrelaunchDecision("hold", None, "activation_binding_mismatch"))
        if (
            obs.get("binding_id") != selected["binding_id"]
            or obs.get("harness") != selected["harness"]
            or obs.get("provider") != selected["provider"]
            or obs.get("account_id") != selected["account_id"]
            or obs.get("host_id") != selected["host_id"]
            or obs.get("pool_id") != selected["pool_id"]
        ):
            return AdmissionResult(PrelaunchDecision("hold", None, "activation_binding_mismatch"))
        try:
            obs_for_pool = dict(
                obs,
                observed_at=int(obs["observed_at"]),
                valid_until=int(obs["valid_until"]),
            )
            act_decision = decide_prelaunch(
                selected["binding_id"],
                [dict(selected)],
                [obs_for_pool],
                now_epoch=int(observed_at),
                max_age_s=_MAX_EVIDENCE_AGE_S,
            )
        except ValueError:
            return AdmissionResult(PrelaunchDecision("hold", None, "activation_unusable"))
        if act_decision.action != "keep" or act_decision.binding_id != selected["binding_id"]:
            return AdmissionResult(act_decision)
        effective_activation_deadline = min(
            obs["valid_until"],
            obs["observed_at"] + _MAX_EVIDENCE_AGE_S + 1,
        )
        # A remote authority verifies the sealed evidence itself; a local store
        # already had it checked above and takes no extra argument.
        extra = ({"activation_evidence": activation_evidence}
                 if getattr(self._store, "accepts_activation_evidence", False) else {})
        # the lease stores the digest the store derives from this plan's (item 11)
        stored_plan = dict(plan, evidence_digest=lease_evidence_digest(
            plan["evidence_digest"], attempt_id, job_id))
        receipt = self._store.begin(
            attempt_id, policy_revision=plan["policy_revision"],
            stop_generation=plan["stop_generation"], evidence_digest=plan["evidence_digest"],
            expected_reservation=LeaseRecord(
                attempt_id=attempt_id, job_id=job_id, state=LeaseState.RESERVED,
                activation_challenge=stored.activation_challenge,
                challenge_issued_at=stored.challenge_issued_at, **stored_plan,
            ),
            activation_challenge=stored.activation_challenge,
            activation_valid_until=int(effective_activation_deadline),
            **extra,
        )
        return AdmissionResult(decision, receipt)


def _test_only_unbound_admission(store: LeaseStore, *, clock=time.time) -> AdmissionController:
    """TEST-ONLY seam: a controller that admits code-only reservations.

    Production code must never reference this name; a test greps the production
    modules to prove it.
    """
    controller = AdmissionController(store, clock=clock)
    controller._require_instance_binding = False
    return controller
