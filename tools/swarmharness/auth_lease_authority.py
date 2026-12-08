"""Shared fleet lease authority: a one-shot server entry and a remote store client.

``serve-one`` reads ONE JSON request line from stdin, runs it against the local
``LeaseStore`` at a privately configured path, and writes ONE JSON response line.
It is meant to be an ssh forced command, so it takes no caller-supplied path,
accepts a closed operation allowlist, rejects duplicate/unknown keys, bounds its
input and answers with fixed error codes only.

``RemoteLeaseStore`` is the client: the same interface the admission controller
and the runner use, over an injected transport (an ssh argv in production, a
local subprocess in tests). There is no local fallback: an unreachable, slow,
malformed or misrouted authority is a ``lease_authority_unavailable`` hold.

One authority per pool and slot, by design. There is no consensus or failover.
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass, field
from enum import Enum
import fcntl
import hashlib
import hmac
import json
import os
from pathlib import PurePosixPath
import re
import secrets
import select
import signal
import sqlite3
import stat
import subprocess
import sys
import threading
import time
from typing import Any, Callable, Iterator

from .auth_run_lease import (
    BeginReceipt, Hold, HoldCause, LeaseIdentityError, LeaseRecord, LeaseSchemaError,
    LeaseState, LeaseStore, ReleaseReceipt, ReserveReceipt, StartRefused, FenceState,
    MAX_RESERVATION_S, TerminalReference, challenge_instance_tag, compute_job_id,
    lease_evidence_digest, lease_terminal_reference, read_header_token_in,
    qualify_attempt_id, qualify_binding_id, qualify_host_id, qualify_job_id,
    qualify_pool_id, qualify_producer_code, qualify_provider, qualify_slot_id,
    suspend_inclusive_seconds, validate_reservation_success, _MintedAttempt, _require_type,
)

PROTOCOL_VERSION = 1
MAX_REQUEST_BYTES = 64 * 1024
MAX_RESPONSE_BYTES = 256 * 1024
MAX_CONFIG_BYTES = 64 * 1024
MAX_ROUTING_BYTES = 256 * 1024
_MAX_STR = 512
_SERVER_DEADLINE_S = 60
_LOCK_WAIT_S = 20.0
_LEDGER_KEEP_S = 7 * 24 * 3600
_MAX_ACTIVATION_AGE_S = 300   # the admission controller's evidence freshness bound
_MAX_GRANTS_KEPT = 1024
_MAX_EVIDENCE_BYTES = 32 * 1024
_INSTANCE_DIGEST_RE = re.compile(r"[0-9a-f]{64}")
_AUTHORITY_ID_RE = re.compile(r"[A-Za-z0-9._-]{1,64}")
_OP_ID_RE = re.compile(r"[A-Za-z0-9_-]{16,64}")
_HOST_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._@:-]{0,252}")
_COMMAND_RE = re.compile(r"[A-Za-z0-9_./=:@+][A-Za-z0-9_./ =:@+-]{0,255}")

UNAVAILABLE = "lease_authority_unavailable"

# The fixed vocabulary a server may answer with. Nothing else crosses the wire.
ERROR_CODES = frozenset({
    "bad_request", "oversized", "unknown_op", "bad_args", "op_conflict",
    "op_outcome_unknown", "op_expired", "authority_busy", "store_unavailable",
    "authority_misconfigured", "authority_mismatch", "identity_mismatch",
    "controller_mismatch", "route_not_owned", "ledger_mismatch", "internal",
    # gate 8: a store whose ledger was never explicitly initialized (item 7), and a
    # config that enrols no bindings (item 15), are reported, never served
    "authority_uninitialized", "authority_unenrolled",
})
_SHA256_RE = re.compile(r"[0-9a-f]{64}")
_TOKEN_RE = re.compile(r"[0-9a-f]{32}")


class AuthorityHoldCause(str, Enum):
    """Hold cause carried by a receipt when the authority cannot be reached."""

    LEASE_AUTHORITY_UNAVAILABLE = UNAVAILABLE


class LeaseAuthorityUnavailable(RuntimeError):
    """The authority did not give a trustworthy answer. Admission holds."""

    code = UNAVAILABLE

    def __init__(self, detail: str = "") -> None:
        super().__init__(f"{UNAVAILABLE}: {detail}" if detail else UNAVAILABLE)
        self.detail = detail


class TransportError(Exception):
    """Spawn failure, timeout, non-zero exit or oversized output (kind is fixed)."""

    def __init__(self, kind: str) -> None:
        super().__init__(kind)
        self.kind = kind


class _Malformed(Exception):
    pass


class RouteError(Exception):
    """No single authority serves the requested pool and slot."""


# --------------------------------------------------------------------------
# Wire encoding
# --------------------------------------------------------------------------

_RECORD_KEYS = (
    "attempt_id", "job_id", "provider", "pool_id", "host_id", "slot_id", "binding_id",
    "evidence_digest", "valid_until", "policy_revision", "stop_generation", "state",
    "terminal_ref", "activation_challenge", "challenge_issued_at", "challenge_consumed",
    "activation_valid_until",
)


def _strict_loads(raw: bytes) -> Any:
    def no_duplicates(pairs):
        keys = [key for key, _ in pairs]
        if len(set(keys)) != len(keys):
            raise ValueError("duplicate key")
        return dict(pairs)

    def no_constants(_name):
        raise ValueError("non-finite constant")

    return json.loads(raw.decode("utf-8"), object_pairs_hook=no_duplicates,
                      parse_constant=no_constants)


def _dumps(obj: Any) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), allow_nan=False,
                      ensure_ascii=True).encode("ascii")


def _is_int(val: Any) -> bool:
    return type(val) is int


def _is_str(val: Any) -> bool:
    return type(val) is str and len(val) <= _MAX_STR


def encode_lease(rec: LeaseRecord | None) -> dict | None:
    if rec is None:
        return None
    out = {key: getattr(rec, key) for key in _RECORD_KEYS}
    out["state"] = rec.state.value
    if out["terminal_ref"] is not None:
        out["terminal_ref"] = str.__str__(out["terminal_ref"])   # the wire carries plain text
    return out


def decode_lease(data: Any) -> LeaseRecord:
    """Strict decode; any shape deviation is a malformed message."""
    if type(data) is not dict or set(data) != set(_RECORD_KEYS):
        raise _Malformed("lease shape")
    try:
        state = LeaseState(data["state"])
    except (ValueError, TypeError):
        raise _Malformed("lease state") from None
    for key in ("attempt_id", "job_id", "provider", "pool_id", "host_id", "slot_id",
                "binding_id", "evidence_digest"):
        if not _is_str(data[key]):
            raise _Malformed(key)
    for key in ("terminal_ref", "activation_challenge"):
        if data[key] is not None and not _is_str(data[key]):
            raise _Malformed(key)
    for key in ("valid_until", "policy_revision", "stop_generation"):
        if not _is_int(data[key]):
            raise _Malformed(key)
    issued = data["challenge_issued_at"]
    if type(issued) not in (int, float):
        raise _Malformed("challenge_issued_at")
    if type(data["challenge_consumed"]) is not bool:
        raise _Malformed("challenge_consumed")
    if data["activation_valid_until"] is not None and not _is_int(data["activation_valid_until"]):
        raise _Malformed("activation_valid_until")
    fields = {key: data[key] for key in _RECORD_KEYS}
    fields["state"] = state
    if fields["terminal_ref"] is not None:
        # the reference is the authority-derived text; it remembers the tuple it was
        # derived under so a controller can recompute it from its own digest
        try:
            fields["terminal_ref"] = TerminalReference(
                fields["terminal_ref"], fields["attempt_id"], fields["job_id"],
                fields["binding_id"])
        except ValueError:
            raise _Malformed("terminal_ref") from None
    return LeaseRecord(**fields)


def _encode_hold(hold: Hold | None) -> dict | None:
    if hold is None:
        return None
    cause = hold.cause.value if isinstance(hold.cause, Enum) else str(hold.cause)
    return {"cause": cause, "detail": hold.detail}


def _decode_hold(data: Any) -> Hold | None:
    if data is None:
        return None
    if type(data) is not dict or set(data) != {"cause", "detail"} or not _is_str(data["detail"]):
        raise _Malformed("hold shape")
    try:
        return Hold(HoldCause(data["cause"]), data["detail"])
    except ValueError:
        raise _Malformed("hold cause") from None


def _decode_optional_lease(data: Any) -> LeaseRecord | None:
    return None if data is None else decode_lease(data)


# --------------------------------------------------------------------------
# Operation allowlist (closed). Names map to the LeaseStore methods in use.
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class _Op:
    mutating: bool
    required: tuple[str, ...]
    optional: tuple[str, ...] = ()


_OPS: dict[str, _Op] = {
    # Mutating: carry a caller-generated operation id, idempotent at the authority.
    # A fleet reservation is ALWAYS bound to the producer code and instance digest.
    "mint_attempt": _Op(True, ()),
    "reserve": _Op(True, ("attempt_id", "job_id", "provider", "pool_id", "host_id", "slot_id",
                          "binding_id", "evidence_digest", "valid_until", "policy_revision",
                          "stop_generation", "producer_code", "producer_instance_id", "review_job_id")),
    # A begin always names the exact reservation, the activation challenge and the
    # sealed activation evidence, which the authority verifies before it commits.
    "begin": _Op(True, ("attempt_id", "policy_revision", "stop_generation", "evidence_digest",
                        "expected_reservation", "activation_challenge",
                        "activation_valid_until", "activation_evidence")),
    # expect_job_id / expect_binding_id: the cancellation (or release) applies ONLY to
    # this exact tuple, checked inside the store's mutation transaction (gate 6, item 9)
    "release": _Op(True, ("attempt_id",), ("terminal_ref", "terminal_evidence",
                                            "expect_job_id", "expect_binding_id")),
    # Expiry is decided by the AUTHORITY's clock only (gate 8, item 10). A caller's
    # ``observed_at`` (sent by earlier clients) is accepted for compatibility and
    # ignored: it is never a time any expiry uses.
    "expire_if_due": _Op(True, ("attempt_id",), ("observed_at",)),
    # Reads.
    "get_lease": _Op(False, ("attempt_id",)),
    "get_metadata": _Op(False, ()),
    "identity": _Op(False, ()),
}
_RECORD_ARGS = frozenset({"expected_reservation"})
_JSON_ARGS = frozenset({"terminal_evidence", "activation_evidence"})
# The ONLY terminal evidence a release carries: the identifiers the authority binds
# and the digest of the controller's private record. Never the record itself.
TERMINAL_BINDING_KEYS = frozenset({"attempt_id", "job_id", "binding_id", "terminal_digest"})
_EVIDENCE_KEYS = frozenset({
    "lease_id", "lease_expires_at", "activation_challenge", "producer_code",
    "producer_instance_id", "report_seal", "acquired_at", "observed_at", "valid_until",
    "binding_id", "evidence_digest"})
_ENVELOPE_KEYS = frozenset({"v", "op", "args", "authority_id", "db_identity", "controller_id"})


# Closed value formats (cycle 5b / cycle 20f): every string an authority request
# carries matches the exact system-minted shape via the shared qualifiers in
# auth_run_lease, a sha256 digest, or a challenge. Free text or arbitrary
# identifier-shaped text is refused before anything persists.
_CHALLENGE_RE = re.compile(r"[A-Za-z0-9._:-]{1,256}")
_ID_KEYS = frozenset({"attempt_id", "job_id", "provider", "pool_id", "host_id", "slot_id",
                      "binding_id", "expect_job_id", "expect_binding_id"})
_SHA256_KEYS = frozenset({"evidence_digest", "terminal_ref", "producer_instance_id", "review_job_id"})
_FIELD_QUALIFIERS = {
    "attempt_id": qualify_attempt_id,
    "job_id": qualify_job_id,
    "expect_job_id": lambda v: qualify_job_id(v, "expect_job_id"),
    "provider": qualify_provider,
    "pool_id": qualify_pool_id,
    "host_id": qualify_host_id,
    "slot_id": qualify_slot_id,
    "binding_id": qualify_binding_id,
    "expect_binding_id": lambda v: qualify_binding_id(v, "expect_binding_id"),
    "producer_code": qualify_producer_code,
}


def _value_ok(key: str, val: Any) -> bool:
    if val is None:
        return True
    qualifier = _FIELD_QUALIFIERS.get(key)
    if qualifier is not None:
        try:
            qualifier(val)
        except ValueError:
            return False
        return True
    if key in _SHA256_KEYS:
        return type(val) is str and _SHA256_RE.fullmatch(val) is not None
    if key == "activation_challenge":
        return type(val) is str and _CHALLENGE_RE.fullmatch(val) is not None
    return False


def _record_values_ok(rec: LeaseRecord) -> bool:
    """Every string field of a reservation record a request carries has its format."""
    return all(_value_ok(key, getattr(rec, key)) for key in (
        "attempt_id", "job_id", "provider", "pool_id", "host_id", "slot_id", "binding_id",
        "evidence_digest", "terminal_ref", "activation_challenge"))


_INT_MAX = 2 ** 63 - 1
# Integer fields with their ranges: parsed as ints, never accepted as text.
_INT_RANGES = {"valid_until": (1, _INT_MAX), "policy_revision": (0, _INT_MAX),
               "stop_generation": (0, _INT_MAX), "observed_at": (0, _INT_MAX),
               "activation_valid_until": (1, _INT_MAX)}


def _validate_args(spec: _Op, args: Any) -> dict[str, Any]:
    if type(args) is not dict:
        raise ValueError("args")
    allowed = set(spec.required) | set(spec.optional)
    if not set(args) <= allowed or not set(spec.required) <= set(args):
        raise ValueError("args keys")
    out: dict[str, Any] = {}
    for key, val in args.items():
        if key in _RECORD_ARGS:
            out[key] = decode_lease_arg(val)
            if not _record_values_ok(out[key]):
                raise ValueError("record")
        elif key in _JSON_ARGS:
            if type(val) is not dict or len(_dumps(val)) > _MAX_EVIDENCE_BYTES:
                raise ValueError(key)
            out[key] = val
        elif val is None and key in spec.optional:
            out[key] = None
        elif key in _INT_RANGES:
            low, high = _INT_RANGES[key]
            if not _is_int(val) or not low <= val <= high:
                raise ValueError("args value")
            out[key] = val
        elif (key in _ID_KEYS or key in _SHA256_KEYS or key in ("activation_challenge", "producer_code")) \
                and _is_str(val) and _value_ok(key, val):
            out[key] = val
        else:
            # a closed schema: every field has a declared type and format
            raise ValueError("args value")
    return out


class _TerminalSchema(ValueError):
    """A release whose terminal binding is not the minimal schema: refused as
    unverified, before any persistence."""


def validate_terminal_binding(
    attempt_id: str,
    terminal_ref: Any,
    terminal_evidence: Any,
    *,
    stored: LeaseRecord | None = None,
    require_stored: bool = False,
    digested_evidence: bool = False,
) -> str | None:
    """Validate a terminal release binding. Returns a fixed refusal reason or None."""
    if terminal_ref is None and terminal_evidence is None:
        return None
    if terminal_ref is None or terminal_evidence is None:
        return "terminal_evidence_schema"
    if type(terminal_ref) is not str or _SHA256_RE.fullmatch(terminal_ref) is None:
        return "terminal_ref"
    if (type(terminal_evidence) is not dict or set(terminal_evidence) != TERMINAL_BINDING_KEYS
            or not all(type(terminal_evidence[k]) is str and _value_ok(k, terminal_evidence[k])
                       for k in ("attempt_id", "job_id", "binding_id"))
            or terminal_evidence["attempt_id"] != attempt_id):
        return "terminal_evidence_schema"
    if not digested_evidence and (
        type(terminal_evidence["terminal_digest"]) is not str
        or _SHA256_RE.fullmatch(terminal_evidence["terminal_digest"]) is None
    ):
        return "terminal_evidence_schema"
    if require_stored:
        if stored is None:
            return "terminal_binding_mismatch"
        if (terminal_evidence["attempt_id"] != stored.attempt_id
                or terminal_evidence["job_id"] != stored.job_id
                or terminal_evidence["binding_id"] != stored.binding_id):
            return "terminal_binding_mismatch"
        if digested_evidence:
            if not _same(terminal_evidence["terminal_digest"], terminal_ref):
                return "terminal_binding_mismatch"
        elif not hmac.compare_digest(terminal_evidence["terminal_digest"], terminal_ref):
            return "terminal_binding_mismatch"
    return None


def _validate_nested(op: str, args: dict[str, Any]) -> None:
    """Nested schemas and field types, checked BEFORE anything is persisted. A
    release's terminal evidence is exactly the minimal binding (four bounded
    strings, a sha256 digest, naming THIS attempt) and its terminal reference a
    sha256 digest; anything else (a full private terminal record included) is
    ``bad_args`` and never reaches the ledger."""
    if op == "release":
        ref = args.get("terminal_ref")
        if ref is not None and (type(ref) is not str or _SHA256_RE.fullmatch(ref) is None):
            raise ValueError("terminal_ref")
        for key in ("expect_job_id", "expect_binding_id"):
            val = args.get(key)
            if val is not None and (type(val) is not str or not _value_ok(key, val)):
                raise ValueError("expected_tuple")
        reason = validate_terminal_binding(
            args["attempt_id"], ref, args.get("terminal_evidence"),
        )
        if reason is not None:
            raise _TerminalSchema(reason)


def _instance_tag_matches(producer_code: Any, instance: Any, tag: str) -> bool:
    """The sealed evidence's producer instance is the one the challenge binds."""
    try:
        return hmac.compare_digest(challenge_instance_tag(producer_code, instance), tag)
    except (ValueError, TypeError):
        return False


def _fd(value: Any) -> str:
    """The ledger's digest of a value it has NOT verified against stored state."""
    return "sha256:" + hashlib.sha256(_dumps(value)).hexdigest()


def _same(recorded: Any, value: Any) -> bool:
    """A recorded (raw verified, or digested) value against a current value."""
    if isinstance(recorded, str) and recorded.startswith("sha256:"):
        return recorded == _fd(value)
    if isinstance(recorded, dict) and isinstance(value, dict):
        return set(recorded) == set(value) and all(_same(recorded[k], value[k]) for k in recorded)
    return recorded == value


def _recorded_none(recorded: Any) -> bool:
    return recorded is None or recorded == _fd(None)


def _ledger_projection(op: str, args: dict[str, Any], raw_args: dict[str, Any],
                       stored: LeaseRecord | None) -> bytes:
    """The ONLY request content the ledger keeps. A value is kept as itself only when
    it was VERIFIED equal to the stored lease before this point; every other value
    (new identifiers, numbers, digests, evidence) is kept only as its digest, which
    is all recovery needs to re-derive an interrupted outcome. ``None`` stays None."""
    verified: set[str] = set()
    if stored is not None:
        verified.add("attempt_id")
        if op == "begin":
            # _unbound_to_stored proved these equal to the stored lease
            # (the begin's evidence digest is the caller's plan digest: verified by
            # derivation, not equality, so it is kept only as a digest)
            verified |= {"expected_reservation", "activation_challenge",
                         "policy_revision", "stop_generation"}
    keep: dict[str, Any] = {}
    for key, val in raw_args.items():
        if val is None or key in verified:
            keep[key] = val
        elif key == "terminal_evidence" and stored is not None and type(val) is dict:
            # ids verified against the stored lease; the claimed digest is not
            keep[key] = {k: (val[k] if k in ("attempt_id", "job_id", "binding_id")
                             else _fd(val[k])) for k in sorted(val)}
        else:
            keep[key] = _fd(val)
    if (op == "release" and stored is not None and type(raw_args.get("terminal_ref")) is str):
        # the reference the store will persist is authority-derived (gate 9, item 9),
        # so the ledger keeps THAT (it is bound to the stored tuple and names nothing
        # the caller chose); recovery compares it with the released row
        keep["terminal_reference"] = lease_terminal_reference(
            raw_args["terminal_ref"], stored.attempt_id, stored.job_id, stored.binding_id)
    return _dumps(keep)


def _reserve_recorded_args(raw_args: dict[str, Any], args: dict[str, Any]) -> dict[str, Any]:
    """A reserve's request as the ledger records it: what the store will persist is
    authority-derived (gate 8, item 11), so the ledger ALSO keeps (the digests of)
    those derived values, which recovery compares with the lease row."""
    return dict(raw_args, lease_evidence_digest=lease_evidence_digest(
        args["evidence_digest"], args["attempt_id"], args["job_id"]),
        instance_tag=challenge_instance_tag(args["producer_code"], args["producer_instance_id"]))


def _skeleton(outcome: dict) -> dict:
    """A recorded outcome without the lease row it carried (stored state, kept in the
    store): only its digest. A replay re-reads the lease from the store."""
    result = outcome.get("result")
    if outcome.get("ok") and isinstance(result, dict) and "lease" in result:
        result = dict(result)
        lease = result.pop("lease")
        result["lease_sha256"] = None if lease is None else _fd(lease)
        return {"ok": True, "result": result}
    return outcome


# --------------------------------------------------------------------------
# Reply sinks: the ONLY builders of a reply payload.
#
# ``_envelope`` accepts a result only as a ``_Reply``; a ``_Reply`` is built only by
# the ``_reply_*`` functions below, each of which takes the typed store value it
# answers with (a receipt, a lease record, a minted attempt, a fence) and asserts
# that type at run time. ``_Reply`` itself re-checks the payload shape: per-op keys,
# booleans, a lease that decodes as a lease, a hold whose cause is a ``HoldCause``
# and whose detail is one of the fixed details below. A raw caller field therefore
# never reaches a reply, not even through a refusal reason.
# --------------------------------------------------------------------------

_REPLY_HOLD_DETAILS = frozenset({
    "", "attempt_id_unknown", "attempt_id_expired", "attempt_id_replay", "attempt_cancelled",
    "contradictory_replay", "resource_in_use", "tuple_mismatch", "conflicting_terminal_ref",
    "fence_mismatch", "fence_changed_before_ack", "expected_fence_mismatch",
    "deadline_reached", "deadline_crossed_before_ack", "activation_deadline_reached",
    "activation_challenge_mismatch", "activation_challenge_replayed",
    "activation_valid_until_exceeds_lease", "evidence_mismatch", "already_released",
    "reservation_not_started", "transition_failed", "unknown_attempt", "non_monotonic_fence",
    "already_started", "terminal_evidence_schema", "terminal_binding_mismatch",
    "activation_evidence_unverified", "activation_evidence_mismatch",
    "activation_evidence_stale", "valid_until_out_of_bounds",
    *(f"state_{state.value}" for state in LeaseState),
})
_REPLY_KEYS = {
    "mint_attempt": (frozenset({"attempt_id"}), frozenset()),
    "reserve": (frozenset({"ok", "created", "launch_granted", "lease", "hold", "remaining_ms"}),
                frozenset()),
    "begin": (frozenset({"ok", "launch_granted", "lease", "hold", "already_started",
                         "launch_token", "remaining_ms"}), frozenset()),
    "release": (frozenset({"ok", "released", "lease", "hold"}), frozenset({"cancelled"})),
    "expire_if_due": (frozenset({"lease"}), frozenset()),
    "get_lease": (frozenset({"lease"}), frozenset()),
    "get_metadata": (frozenset({"fence"}), frozenset()),
    "identity": (frozenset(), frozenset()),
}
_REPLY_BOOLS = frozenset({"ok", "created", "launch_granted", "released", "already_started"})
_LAUNCH_TOKEN_RE = re.compile(r"[0-9a-f]{32}")
_UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_RESERVE_REFUSALS = {"attempt_cancelled": HoldCause.INVALID_STATE,
                     "attempt_id_replay": HoldCause.CONFLICT,
                     "valid_until_out_of_bounds": HoldCause.INVALID_STATE}
_BEGIN_REFUSALS = frozenset({"activation_evidence_unverified", "activation_evidence_mismatch",
                             "activation_evidence_stale"})
_RELEASE_REFUSALS = frozenset({"terminal_evidence_schema", "terminal_binding_mismatch"})


def _check_reply(op: Any, payload: Any) -> None:
    """The runtime shape qualifier of every reply payload."""
    if type(op) is not str or op not in _REPLY_KEYS or type(payload) is not dict:
        raise TypeError("reply payload")
    required, optional = _REPLY_KEYS[op]
    if not required <= set(payload) <= required | optional:
        raise ValueError("reply keys")
    for key, val in payload.items():
        if key in _REPLY_BOOLS:
            ok = type(val) is bool
        elif key == "cancelled":
            ok = val is True
        elif key == "lease":
            try:
                ok = val is None or encode_lease(decode_lease(val)) == val
            except _Malformed:
                ok = False
        elif key == "hold":
            ok = val is None or (
                type(val) is dict and set(val) == {"cause", "detail"}
                and val["cause"] in {cause.value for cause in HoldCause}
                and type(val["detail"]) is str and val["detail"] in _REPLY_HOLD_DETAILS)
        elif key == "attempt_id":
            ok = type(val) is str and _UUID_RE.fullmatch(val) is not None
        elif key == "launch_token":
            ok = val is None or (type(val) is str and _LAUNCH_TOKEN_RE.fullmatch(val) is not None)
        elif key == "remaining_ms":
            ok = val is None or (_is_int(val) and val >= 0)
        elif key == "fence":
            ok = (type(val) is dict
                  and set(val) == {"schema_version", "policy_revision", "stop_generation"}
                  and all(_is_int(v) and v >= 0 for v in val.values()))
        else:
            ok = False
        if not ok:
            raise ValueError("reply field")
    # A success carries the lifetime its holder may rely on, a refusal none (item 4).
    if op in ("reserve", "begin"):
        success = payload["ok"] if op == "reserve" else payload["launch_granted"]
        lifetime = payload["remaining_ms"]
        if (success is True) != (_is_int(lifetime) and lifetime > 0):
            raise ValueError("reply lifetime")


@dataclass(frozen=True)
class _Reply:
    """A reply payload; constructed only by the ``_reply_*`` sinks."""
    op: str
    payload: dict

    def __post_init__(self) -> None:
        _check_reply(self.op, self.payload)


def _reply_mint(minted: Any) -> _Reply:
    _require_type(minted, _MintedAttempt)
    return _Reply("mint_attempt", {"attempt_id": minted.attempt_id})


def _reply_reserve(receipt: Any) -> _Reply:
    _require_type(receipt, ReserveReceipt)
    return _Reply("reserve", {
        "ok": receipt.ok, "created": receipt.created, "launch_granted": receipt.launch_granted,
        "lease": encode_lease(receipt.lease), "hold": _encode_hold(receipt.hold),
        "remaining_ms": receipt.remaining_ms if receipt.ok else None})


def _reply_reserve_refused(lease: Any, refusal: Any) -> _Reply:
    _require_type(lease, LeaseRecord, type(None))
    _require_type(refusal, str)
    if refusal not in _RESERVE_REFUSALS:
        raise ValueError("reserve refusal")
    return _Reply("reserve", {
        "ok": False, "created": False, "launch_granted": False, "lease": encode_lease(lease),
        "hold": {"cause": _RESERVE_REFUSALS[refusal].value, "detail": refusal},
        "remaining_ms": None})


def _reply_begin(receipt: Any, token: Any) -> _Reply:
    _require_type(receipt, BeginReceipt)
    _require_type(token, str, type(None))
    return _Reply("begin", {
        "ok": receipt.ok, "launch_granted": receipt.launch_granted,
        "lease": encode_lease(receipt.lease), "hold": _encode_hold(receipt.hold),
        "already_started": False,
        "launch_token": token if receipt.launch_granted else None,
        "remaining_ms": receipt.remaining_ms if receipt.launch_granted else None})


def _reply_begin_refused(lease: Any, reason: Any) -> _Reply:
    _require_type(lease, LeaseRecord, type(None))
    _require_type(reason, str)
    if reason not in _BEGIN_REFUSALS:
        raise ValueError("begin refusal")
    return _Reply("begin", {
        "ok": False, "launch_granted": False, "lease": encode_lease(lease),
        "hold": {"cause": HoldCause.EVIDENCE_MISMATCH.value, "detail": reason},
        "already_started": False, "launch_token": None, "remaining_ms": None})


def _reply_release(receipt: Any, cancelled: Any) -> _Reply:
    _require_type(receipt, ReleaseReceipt)
    _require_type(cancelled, bool)
    payload = {"ok": receipt.ok, "released": receipt.released,
               "lease": encode_lease(receipt.lease), "hold": _encode_hold(receipt.hold)}
    if cancelled:
        payload["cancelled"] = True
    return _Reply("release", payload)


def _reply_release_refused(lease: Any, reason: Any) -> _Reply:
    _require_type(lease, LeaseRecord, type(None))
    _require_type(reason, str)
    if reason not in _RELEASE_REFUSALS:
        raise ValueError("release refusal")
    return _Reply("release", {
        "ok": False, "released": False, "lease": encode_lease(lease),
        "hold": {"cause": HoldCause.TERMINAL_UNVERIFIED.value, "detail": reason}})


def _reply_lease(op: Any, lease: Any) -> _Reply:
    _require_type(op, str)
    _require_type(lease, LeaseRecord, type(None))
    if op not in ("get_lease", "expire_if_due"):
        raise ValueError("lease reply op")
    return _Reply(op, {"lease": encode_lease(lease)})


def _reply_fence(fence: Any) -> _Reply:
    _require_type(fence, FenceState)
    return _Reply("get_metadata", {"fence": {
        "schema_version": fence.schema_version, "policy_revision": fence.policy_revision,
        "stop_generation": fence.stop_generation}})


def _reply_identity() -> _Reply:
    return _Reply("identity", {})


def _reply_recorded(op: Any, result: Any) -> _Reply:
    """A result re-derived from the ledger or the store (a replay or a recovered
    outcome): re-qualified field by field by ``_Reply``."""
    _require_type(op, str)
    _require_type(result, dict)
    return _Reply(op, dict(result))


REPLY_SINKS = ("_reply_mint", "_reply_reserve", "_reply_reserve_refused", "_reply_begin",
               "_reply_begin_refused", "_reply_release", "_reply_release_refused",
               "_reply_lease", "_reply_fence", "_reply_identity", "_reply_recorded")


def decode_lease_arg(val: Any) -> LeaseRecord:
    try:
        return decode_lease(val)
    except _Malformed:
        raise ValueError("record") from None


# --------------------------------------------------------------------------
# Server
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class AuthorityConfig:
    authority_id: str
    store_path: str
    controller_id: str
    routes: tuple[tuple[str, str, str], ...]   # (pool_id, host_id, slot_id) this authority owns
    # The fleet routing file this authority is listed in. serve-one refuses to serve
    # when its pools or slots overlap another authority there. A config file always
    # carries it; only an in-process test may construct one without.
    routing_path: str | None = None
    # The enrolled binding ids. ``None`` is a config written before bindings were
    # enrolled (gate 8, item 15): it is REPORTED at startup (every request is
    # answered ``authority_unenrolled``) and upgraded with ``enroll-bindings``,
    # which enrols the bindings of the leases the store still holds.
    bindings: tuple[str, ...] | None = None


_CONFIG_KEYS = frozenset({"schema_version", "authority_id", "controller_id", "store_path",
                          "routes", "routing_path"})
_CONFIG_ROUTE_KEYS = frozenset({"pool_id", "host_id", "slot_id"})


def _load_trusted_json(path: Any, limit: int, prefix: str) -> Any:
    """Trusted read exactly as composer_managed_entry does it (under $HOME,
    O_NOFOLLOW at every step, private regular file owned by this user)."""
    from . import composer_managed_entry as entry
    if prefix not in {"authority_config", "routing"}:
        raise ValueError("auth_lease_authority:invalid_prefix")
    try:
        fd, _st = entry._open_trusted_file(path, private_parent=False, prefix=prefix)
    except entry._Untrusted as refused:
        raise ValueError(refused.reason) from None
    try:
        raw = entry._read_fd(fd, limit)
    except (entry._Untrusted, OSError):
        raise ValueError(f"{prefix}_unreadable") from None
    finally:
        os.close(fd)
    try:
        return _strict_loads(raw)
    except (ValueError, UnicodeError, RecursionError):
        raise ValueError(f"{prefix}_malformed") from None


def _route_tuple(item: Any, keys: frozenset[str], error: str) -> tuple[str, str, str]:
    if type(item) is not dict or set(item) != keys or not all(
            _is_str(item[key]) and item[key] for key in ("pool_id", "host_id", "slot_id")):
        raise ValueError(error)
    return (item["pool_id"], item["host_id"], item["slot_id"])


def load_authority_config(path: str) -> AuthorityConfig:
    data = _load_trusted_json(path, MAX_CONFIG_BYTES, "authority_config")
    if (type(data) is not dict or set(data) - {"bindings"} != _CONFIG_KEYS
            or data["schema_version"] != 1
            or type(data["authority_id"]) is not str
            or _AUTHORITY_ID_RE.fullmatch(data["authority_id"]) is None
            or type(data["controller_id"]) is not str
            or _AUTHORITY_ID_RE.fullmatch(data["controller_id"]) is None
            or type(data["store_path"]) is not str or not data["store_path"].startswith("/")
            or "\x00" in data["store_path"]
            or type(data["routing_path"]) is not str or not data["routing_path"].startswith("/")
            or "\x00" in data["routing_path"]
            or type(data["routes"]) is not list or not 1 <= len(data["routes"]) <= 4096):
        raise ValueError("authority_config_schema")
    routes = tuple(_route_tuple(item, _CONFIG_ROUTE_KEYS, "authority_config_route")
                   for item in data["routes"])
    if len(set(routes)) != len(routes):
        raise ValueError("authority_config_route")
    bindings: tuple[str, ...] | None = None
    if "bindings" in data:
        raw_bindings = data["bindings"]
        if type(raw_bindings) is not list or not 1 <= len(raw_bindings) <= 4096:
            raise ValueError("authority_config_bindings")
        bindings = tuple(qualify_binding_id(b) for b in raw_bindings)
    return AuthorityConfig(data["authority_id"], data["store_path"], data["controller_id"], routes,
                           data["routing_path"], bindings)


def _op_key(op_id: str | None) -> str | None:
    """The ledger's key for a caller's operation id: its digest, never the id itself
    (the id is caller-supplied and may be token-shaped text). Idempotent on a key."""
    if op_id is None:
        return None
    if op_id.startswith("op:") and len(op_id) == 67:
        return op_id
    return "op:" + hashlib.sha256(op_id.encode("utf-8")).hexdigest()


class _LedgerMismatch(Exception):
    """The ledger belongs to a different database incarnation (or is incomplete)."""


class _Uninitialized(Exception):
    """A store whose ledger was never explicitly initialized (``init``)."""


class _UnverifiedStoreAccess(RuntimeError):
    """The store was reached outside the verified entry: a defect, refused."""


@dataclass(frozen=True)
class _LedgerRow:
    op_id: str
    req_digest: str
    state: str                 # pending | done | unknown | expired (tombstone: id and digest only)
    outcome: str | None
    op: str
    attempt_id: str | None
    pre: str | None
    request: str | None
    token_digest: str | None


class _Ledger:
    """Operation ledger beside the store (a separate file: the lease schema is exact).

    A row records the REQUEST (canonical arguments, the lease pre-image) when the
    operation starts and its OUTCOME separately, when it is known. Rows are NEVER
    deleted: a completed row compacts to a tombstone (id and digest only) after the
    retention window and an operation whose outcome cannot be derived stays
    ``unknown`` forever, so an old operation id can never execute again. The ledger
    is bound to one database incarnation in ``meta``."""

    def __init__(self, path: str) -> None:
        self._path = path

    @property
    def path(self) -> str:
        return self._path

    def _conn(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self._path, timeout=10.0, isolation_level=None)
        conn.execute("PRAGMA synchronous = FULL")
        conn.execute("CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT NOT NULL)")
        conn.execute(
            "CREATE TABLE IF NOT EXISTS ops (op_id TEXT PRIMARY KEY, req_digest TEXT NOT NULL, "
            "state TEXT NOT NULL CHECK (state IN ('pending','done','unknown','expired')), "
            "outcome TEXT, created_at INTEGER NOT NULL, op TEXT NOT NULL, attempt_id TEXT, "
            "pre TEXT, request TEXT, token_digest TEXT)")
        conn.execute(
            "CREATE TABLE IF NOT EXISTS cancelled_attempts ("
            "attempt_id TEXT PRIMARY KEY, cancelled_at INTEGER NOT NULL)")
        try:
            os.chmod(self._path, 0o600)
        except OSError:
            pass
        return conn

    def read_meta(self) -> tuple[int, int, str] | None:
        conn = self._conn()
        try:
            rows = dict(conn.execute("SELECT k, v FROM meta").fetchall())
        finally:
            conn.close()
        if not rows:
            return None
        try:
            return (int(rows["dev"]), int(rows["ino"]), rows["token"])
        except (KeyError, ValueError):
            raise _LedgerMismatch() from None

    def write_meta(self, dev: int, ino: int, token: str) -> None:
        conn = self._conn()
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.executemany("INSERT INTO meta VALUES (?, ?)",
                             [("dev", str(dev)), ("ino", str(ino)), ("token", token)])
            conn.execute("COMMIT")
        finally:
            conn.close()

    def has_rows(self) -> bool:
        conn = self._conn()
        try:
            return conn.execute("SELECT 1 FROM ops LIMIT 1").fetchone() is not None
        finally:
            conn.close()

    @staticmethod
    def _row(r: tuple) -> _LedgerRow:
        return _LedgerRow(*r)

    _COLS = "op_id, req_digest, state, outcome, op, attempt_id, pre, request, token_digest"

    def get(self, op_id: str) -> _LedgerRow | None:
        conn = self._conn()
        try:
            # keyed by the DIGEST of the op id; a raw-keyed row from an older ledger is
            # still found, so an upgrade can never re-execute a recorded operation
            row = conn.execute(f"SELECT {self._COLS} FROM ops WHERE op_id IN (?, ?)",
                               (_op_key(op_id), op_id)).fetchone()
        finally:
            conn.close()
        return None if row is None else self._row(row)

    def pending(self) -> list[_LedgerRow]:
        conn = self._conn()
        try:
            rows = conn.execute(f"SELECT {self._COLS} FROM ops WHERE state = 'pending' "
                                "ORDER BY created_at, rowid").fetchall()
        finally:
            conn.close()
        return [self._row(r) for r in rows]

    def compact(self, now: int) -> None:
        conn = self._conn()
        try:
            conn.execute("UPDATE ops SET state = 'expired', outcome = NULL, pre = NULL, "
                         "request = NULL, token_digest = NULL "
                         "WHERE state = 'done' AND created_at < ?", (now - _LEDGER_KEEP_S,))
        finally:
            conn.close()

    def begin(self, op_id: str, digest: str, now: int, op: str, attempt_id: str | None,
              pre: str | None, request: str, token_digest: str | None = None) -> None:
        """Record the REQUEST (with the lease pre-image) before any effect."""
        conn = self._conn()
        try:
            conn.execute(
                "INSERT INTO ops (op_id, req_digest, state, outcome, created_at, op, attempt_id, "
                "pre, request, token_digest) VALUES (?, ?, 'pending', NULL, ?, ?, ?, ?, ?, ?)",
                (_op_key(op_id), digest, now, op, attempt_id, pre, request, token_digest))
        finally:
            conn.close()

    def refuse(self, op_id: str, digest: str, now: int, op: str, attempt_id: str | None,
               code: str) -> None:
        """A refusal is an outcome: durable before it is returned, so a replay can
        never execute what was once refused."""
        conn = self._conn()
        try:
            conn.execute(
                "INSERT INTO ops (op_id, req_digest, state, outcome, created_at, op, attempt_id) "
                "VALUES (?, ?, 'done', ?, ?, ?, ?)",
                (_op_key(op_id), digest, _dumps({"ok": False, "code": code}).decode("ascii"),
                 now, op, attempt_id))
        finally:
            conn.close()

    def refuse_result(self, op_id: str, digest: str, now: int, op: str,
                      attempt_key: str | None, outcome: dict) -> None:
        """Bind an op id to its request digest for a request answered WITHOUT an
        effect (an unrecorded store refusal): the id can never be reused with other
        arguments. Only the digest-skeleton outcome is kept, no request values."""
        conn = self._conn()
        try:
            conn.execute(
                "INSERT INTO ops (op_id, req_digest, state, outcome, created_at, op, attempt_id) "
                "VALUES (?, ?, 'done', ?, ?, ?, ?)",
                (_op_key(op_id), digest, _dumps(_skeleton(outcome)).decode("ascii"), now, op,
                 attempt_key))
        finally:
            conn.close()

    def finish(self, op_id: str, outcome: dict) -> None:
        conn = self._conn()
        try:
            conn.execute("UPDATE ops SET state = 'done', outcome = ? "
                         "WHERE op_id IN (?, ?) AND state = 'pending'",
                         (_dumps(_skeleton(outcome)).decode("ascii"), _op_key(op_id), op_id))
        finally:
            conn.close()

    def mark_unknown(self, op_id: str) -> None:
        """The outcome cannot be derived from durable state: hold the id forever."""
        conn = self._conn()
        try:
            conn.execute("UPDATE ops SET state = 'unknown' WHERE op_id IN (?, ?) "
                         "AND state = 'pending'", (_op_key(op_id), op_id))
        finally:
            conn.close()

    def mark_cancelled(self, attempt_id: str, now: int) -> None:
        """Write a durable cancelled tombstone for ``attempt_id``."""
        conn = self._conn()
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "INSERT OR IGNORE INTO cancelled_attempts (attempt_id, cancelled_at) VALUES (?, ?)",
                (_fd(attempt_id), now),
            )
            conn.execute("COMMIT")
        finally:
            conn.close()

    def is_cancelled(self, attempt_id: str) -> bool:
        """True when ``attempt_id`` has a durable cancelled tombstone."""
        conn = self._conn()
        try:
            row = conn.execute(
                "SELECT 1 FROM cancelled_attempts WHERE attempt_id IN (?, ?)",
                (attempt_id, _fd(attempt_id))
            ).fetchone()
            return row is not None
        finally:
            conn.close()


class _Busy(Exception):
    pass


class LeaseAuthorityServer:
    def __init__(self, config: AuthorityConfig, *, clock: Callable[[], float] = time.time,
                 terminal_verifier: Callable[[LeaseRecord, str], bool] | None = None,
                 boot_clock: Callable[[], float] | None = None,
                 boot_id: Callable[[], str] | None = None) -> None:
        path = config.store_path
        try:
            st = os.lstat(path)
            parent = os.lstat(os.path.dirname(path) or "/")
        except OSError:
            raise ValueError("store_absent") from None
        if (not stat.S_ISREG(st.st_mode) or st.st_uid != os.geteuid()
                or st.st_mode & 0o077 or parent.st_mode & 0o077
                or not stat.S_ISDIR(parent.st_mode)):
            raise ValueError("store_not_private")
        self.authority_id = config.authority_id
        self.controller_id = config.controller_id
        self.owned = frozenset(config.routes)
        self._enrolled_pools = frozenset(pool for pool, _host, _slot in config.routes)
        self._enrolled_hosts = frozenset(host for _pool, host, _slot in config.routes)
        self._enrolled_slots = frozenset(slot for _pool, _host, slot in config.routes)
        self._enrolled_bindings = frozenset(config.bindings or ())
        self.unenrolled = config.bindings is None
        self.owned_routes = frozenset(config.routes)
        self.db_identity = (st.st_dev, st.st_ino)
        self._clock = clock
        self._evidence: dict | None = None
        self._injected_verifier = terminal_verifier
        # The store is reachable ONLY through the ``_store`` property, which refuses
        # unless a request is in flight (gate 8, item 7), and the incarnation is
        # verified INSIDE every transaction the store opens (gate 9, item 5): the
        # store runs ``_tx_gate`` first in each one, so every byte of every reply, read
        # or mutation, comes from a transaction that proved its own database is the
        # incarnation this ledger answers for. ``_incarnation_verified`` is the one
        # entry that sets the depth and loads the ledger side of that comparison.
        self.__raw_store = LeaseStore(path, clock=clock, terminal_verifier=self._verify_terminal,
                                      pin_authority=True, bound_identity=self.db_identity,
                                      boot_clock=boot_clock, boot_id=boot_id,
                                      tx_gate=self._tx_gate)
        self._clock_is_wall = self.__raw_store.clock_is_wall
        self._lifetime_clock_is_boot = self.__raw_store.lifetime_clock_is_boot
        self._verified_depth = 0
        self._enrolling = False
        self._expected: tuple[int, int, str] | None = None
        self._ledger = _Ledger(path + ".ops.sqlite3")
        self._lock_path = path + ".ops.lock"

    # -- the one entry: the database incarnation is verified before ANY op ------

    @property
    def _store(self) -> LeaseStore:
        if self._verified_depth <= 0:
            raise _UnverifiedStoreAccess()
        return self.__raw_store

    def _load_expected(self) -> None:
        """The LEDGER side of the incarnation check: the (dev, inode, token) this
        ledger was initialized for, or None when it never was. It reads only the
        ledger; the store side is compared inside each store transaction (``_tx_gate``).
        A ledger that was never initialized is reported, not created."""
        try:
            os.lstat(self._ledger.path)
        except FileNotFoundError:
            self._expected = None         # never initialized (any other error propagates)
        else:
            self._expected = self._ledger.read_meta()

    def _tx_gate(self, conn: sqlite3.Connection) -> None:
        """Runs first inside EVERY store transaction: the header token of the very
        database this transaction reads must be the one the ledger was bound to. A
        restore in place between two operations, or inside one, is therefore refused
        by the transaction that would have answered from it. Never writes."""
        if self._enrolling:
            return                       # the explicit initialization binds the ledger itself
        if self._verified_depth <= 0:
            raise _UnverifiedStoreAccess()
        token = read_header_token_in(conn)
        meta = self._expected
        if meta is None:
            if token == "0:0":
                raise _Uninitialized()
            raise _LedgerMismatch()
        if (meta[0], meta[1]) != self.db_identity or token != meta[2]:
            raise _LedgerMismatch()

    @contextmanager
    def _incarnation_verified(self) -> Iterator[None]:
        self._load_expected()
        self._verified_depth += 1
        try:
            yield
        finally:
            self._verified_depth -= 1

    def _enroll(self) -> None:
        """EXPLICIT initialization of a new authority (``init``): bind the ledger to
        this database incarnation, or finish an interrupted binding. Refuses a store
        or ledger that already belongs to another incarnation."""
        raw = self.__raw_store
        self._enrolling = True
        try:
            self._enroll_bound(raw)
        finally:
            self._enrolling = False

    def _enroll_bound(self, raw: LeaseStore) -> None:
        with self._flock():
            raw.upgrade()
            dev, ino = self.db_identity
            token = raw.read_header_token()
            meta = self._ledger.read_meta()
            if meta is None:
                if self._ledger.has_rows() or token != "0:0":
                    raise _LedgerMismatch()
                planned = f"{secrets.randbits(31) | 1}:{secrets.randbits(31) | 1}"
                self._ledger.write_meta(dev, ino, planned)   # ledger first: a crash resumes
                self._write_token(planned)
                return
            if (meta[0], meta[1]) != (dev, ino):
                raise _LedgerMismatch()
            if token == "0:0":
                if self._ledger.has_rows():
                    raise _LedgerMismatch()
                self._write_token(meta[2])    # finish an interrupted initialization
            elif token != meta[2]:
                raise _LedgerMismatch()

    # -- terminal verification ---------------------------------------------

    def _verify_terminal(self, rec: LeaseRecord, ref: str) -> bool:
        """The terminal reference must be the digest the controller claims for a
        record that names THIS attempt, job and binding. Only that minimal binding
        crosses the wire (never the record: it carries the native session, which
        stays in the controller's private evidence). The authority binds; it does
        not re-derive the controller's journal. See the spec's trust boundary."""
        if self._injected_verifier is not None:
            return self._injected_verifier(rec, ref) is True
        ev = self._evidence
        if type(ev) is not dict or set(ev) != TERMINAL_BINDING_KEYS:
            return False
        if (ev.get("attempt_id") != rec.attempt_id or ev.get("job_id") != rec.job_id
                or ev.get("binding_id") != rec.binding_id):
            return False
        claimed = ev.get("terminal_digest")
        return (type(claimed) is str and type(ref) is str
                and hmac.compare_digest(claimed, ref))

    # -- envelope -----------------------------------------------------------

    def _envelope(self, echo: str, **fields: Any) -> bytes:
        if "result" in fields:
            # the runtime half of the reply boundary: only a reply sink's product
            _require_type(fields["result"], _Reply)
            fields["result"] = fields["result"].payload
        body = {"v": PROTOCOL_VERSION, "authority_id": self.authority_id,
                "db_identity": list(self.db_identity), "echo": echo,
                "clock_is_wall": self._clock_is_wall,
                "lifetime_clock_is_boot": self._lifetime_clock_is_boot}
        body.update(fields)
        return _dumps(body)

    def _error(self, echo: str, code: str) -> bytes:
        assert code in ERROR_CODES
        return self._envelope(echo, ok=False, code=code)

    # -- dispatch -----------------------------------------------------------

    def handle(self, raw: bytes) -> bytes:
        echo = hashlib.sha256(raw).hexdigest()
        if len(raw) > MAX_REQUEST_BYTES:
            return self._error(echo, "oversized")
        try:
            req = _strict_loads(raw)
        except (ValueError, UnicodeError, RecursionError):
            return self._error(echo, "bad_request")
        if (type(req) is not dict or type(req.get("v")) is not int
                or req["v"] != PROTOCOL_VERSION or type(req.get("op")) is not str):
            return self._error(echo, "bad_request")
        spec = _OPS.get(req["op"])
        if spec is None:
            return self._error(echo, "unknown_op")
        if set(req) != _ENVELOPE_KEYS | ({"op_id"} if spec.mutating else set()):
            return self._error(echo, "bad_request")
        op_id = req.get("op_id")
        ident = req["db_identity"]
        if ((spec.mutating and (type(op_id) is not str or _OP_ID_RE.fullmatch(op_id) is None))
                or type(req["authority_id"]) is not str or type(req["controller_id"]) is not str
                or type(ident) is not list or len(ident) != 2
                or not all(_is_int(v) for v in ident)):
            return self._error(echo, "bad_request")
        # Enrollment is enforced BEFORE any dispatch, so a misrouted request can
        # never reach the ledger or the store.
        if req["authority_id"] != self.authority_id:
            return self._error(echo, "authority_mismatch")
        if (ident[0], ident[1]) != self.db_identity:
            return self._error(echo, "identity_mismatch")
        if req["controller_id"] != self.controller_id:
            return self._error(echo, "controller_mismatch")
        if self.unenrolled:
            # a config without enrolled bindings is reported, never half-served
            return self._error(echo, "authority_unenrolled")
        try:
            with self._incarnation_verified():
                return self._dispatch(echo, req, spec, op_id)
        except _Uninitialized:
            return self._error(echo, "authority_uninitialized")
        except _LedgerMismatch:
            return self._error(echo, "ledger_mismatch")
        except (LeaseSchemaError, LeaseIdentityError, sqlite3.Error, OSError):
            return self._error(echo, "store_unavailable")
        except Exception:  # noqa: BLE001 - fixed codes only, never exception text
            return self._error(echo, "internal")

    def _dispatch(self, echo: str, req: dict, spec: "_Op", op_id: Any) -> bytes:
        """Every operation, read or mutation, runs here, inside the verified entry."""
        if spec.mutating:
            # A mutating request binds its operation id to the digest of its RAW
            # request before any schema validation (inside _mutate): a refused,
            # schema-invalid request still owns its id, so the id can never be reused
            # with corrected arguments.
            try:
                return self._mutate(echo, req["op"], op_id, req["args"], spec)
            except _Busy:
                return self._error(echo, "authority_busy")
            except (_LedgerMismatch, _Uninitialized):
                raise
            except (LeaseSchemaError, LeaseIdentityError, sqlite3.Error, OSError):
                return self._error(echo, "store_unavailable")
            except Exception:  # noqa: BLE001 - fixed codes only, never exception text
                return self._error(echo, "internal")
        try:
            args = _validate_args(spec, req["args"])
            _validate_nested(req["op"], args)
            self._qualify_enrolled(req["op"], args)
        except _TerminalSchema:
            # Refused exactly like an unverifiable terminal binding, but decided from
            # the request alone: nothing (not the ledger, not the store) is written.
            try:
                refused = _reply_release_refused(
                    self._store.get_lease(req["args"]["attempt_id"]), "terminal_evidence_schema")
            except Exception:  # noqa: BLE001 - fixed codes only
                return self._error(echo, "store_unavailable")
            return self._envelope(echo, ok=True, replayed=False, result=refused)
        except ValueError:
            return self._error(echo, "bad_args")
        try:
            self._store.upgrade()
            return self._envelope(echo, ok=True, replayed=False,
                                  result=self._execute(req["op"], args))
        except ValueError:
            return self._error(echo, "bad_args")
        except _Busy:
            return self._error(echo, "authority_busy")
        except (_LedgerMismatch, _Uninitialized):
            raise
        except (LeaseSchemaError, LeaseIdentityError, sqlite3.Error, OSError):
            return self._error(echo, "store_unavailable")
        except Exception:  # noqa: BLE001 - fixed codes only, never exception text
            return self._error(echo, "internal")

    def _qualify_enrolled(self, op: str, args: dict[str, Any]) -> None:
        """Enforce closed enrolled-config membership and authority-recomputed job_id
        before any ledger/store write or reply."""
        if "pool_id" in args:
            args["pool_id"] = qualify_pool_id(args["pool_id"], allowed=self._enrolled_pools)
        if "host_id" in args:
            args["host_id"] = qualify_host_id(args["host_id"], allowed=self._enrolled_hosts)
        if "slot_id" in args:
            args["slot_id"] = qualify_slot_id(args["slot_id"], allowed=self._enrolled_slots)
        if "binding_id" in args:
            args["binding_id"] = qualify_binding_id(args["binding_id"], allowed=self._enrolled_bindings)
        if args.get("expect_binding_id") is not None:
            args["expect_binding_id"] = qualify_binding_id(
                args["expect_binding_id"], "expect_binding_id", allowed=self._enrolled_bindings)
        if "expected_reservation" in args:
            rec = args["expected_reservation"]
            qualify_pool_id(rec.pool_id, allowed=self._enrolled_pools)
            qualify_host_id(rec.host_id, allowed=self._enrolled_hosts)
            qualify_slot_id(rec.slot_id, allowed=self._enrolled_slots)
            qualify_binding_id(rec.binding_id, allowed=self._enrolled_bindings)
        ev = args.get("terminal_evidence")
        if type(ev) is dict and "binding_id" in ev:
            qualify_binding_id(ev["binding_id"], allowed=self._enrolled_bindings)
        if op == "reserve":
            expected_job_id = compute_job_id(args)
            if not hmac.compare_digest(args["job_id"], expected_job_id):
                raise ValueError("job_id_mismatch")

    def _route_ok(self, op: str, args: dict[str, Any]) -> bool:
        """Only a pool, host and slot this authority owns, by exact tuple."""
        if op == "reserve":
            return (args["pool_id"], args["host_id"], args["slot_id"]) in self.owned
        return True

    # -- idempotent mutation with durable settlement -------------------------

    def _write_token(self, token: str) -> None:
        app, ver = (int(part) for part in token.split(":"))
        self.__raw_store.write_header_token(app, ver)

    def _snapshot(self, attempt_id: str | None) -> dict | None:
        return None if attempt_id is None else encode_lease(self._store.get_lease(attempt_id))

    # -- recovery: a crash can leave a pending row beside a committed effect ------

    _RESERVE_FIELDS = ("job_id", "provider", "pool_id", "host_id", "slot_id", "binding_id",
                       "evidence_digest", "valid_until", "policy_revision", "stop_generation")

    @staticmethod
    def _already_started(lease: dict | None) -> dict:
        """The receipt of a begin that committed STARTING but whose single-use launch
        token was never delivered (or was already delivered once): it never grants."""
        return {"ok": False, "launch_granted": False, "lease": lease,
                "hold": {"cause": HoldCause.INVALID_STATE.value, "detail": "already_started"},
                "already_started": True, "launch_token": None, "remaining_ms": None}

    def _derive_outcome(self, row: _LedgerRow, now: int) -> dict | None:
        """Re-derive the outcome of an interrupted operation from durable state, and
        only when that is unambiguous: the lease row carries exactly the effect this
        operation (its recorded request and pre-image) would have written. Anything
        else returns None and the operation stays held as ``unknown``."""
        if row.request is None or row.attempt_id is None:
            return None
        args = json.loads(row.request)
        pre = None if row.pre is None else json.loads(row.pre)
        attempt = row.attempt_id
        if attempt.startswith("sha256:"):
            # an unverified attempt id was recorded only as a digest: find the row the
            # operation stamped, and accept it only when its id has that digest
            attempt = self._store.attempt_for_op_key(row.op_id, _op_key)
            if attempt is None or _fd(attempt) != row.attempt_id:
                return None
        post = self._snapshot(attempt)
        if post is None:
            return None
        # Attribution: only a lease row stamped with THIS operation id was written by
        # this operation. Matching fields alone are not evidence (an out-of-band write
        # can produce an identical row), so an unstamped or differently stamped row is
        # not attributed: the operation stays held as unknown.
        stamp = self._store.get_op_id(attempt)
        if stamp is None or _op_key(stamp) != _op_key(row.op_id):
            return None
        if row.op == "reserve":
            parts = (post["activation_challenge"] or "").split(":")
            # a row recorded by this version carries the digests of the values the
            # store derived (item 11); an older pending row recorded the raw ones
            stored_evidence = args.get("lease_evidence_digest", args["evidence_digest"])
            stored_instance = args.get("instance_tag", args["producer_instance_id"])
            if (pre is not None or post["state"] != "reserved"
                    or any(not _same(args[key], post[key]) for key in self._RESERVE_FIELDS
                           if key != "evidence_digest")
                    or not _same(stored_evidence, post["evidence_digest"])
                    or len(parts) != 3 or not _same(args["producer_code"], parts[0])
                    or not _same(stored_instance, parts[1])):
                return None
            recovered = _reply_reserve(self._store.reservation_ack(
                attempt, created=True, op_id=_op_key(row.op_id),
                expired_detail="deadline_reached")).payload
            return {"ok": True, "result": dict(recovered, remaining_ms=None)}
        if row.op == "begin":
            if (pre is None or pre["state"] != "reserved"
                    or not _same(args["expected_reservation"], pre)
                    or post["state"] != "starting" or not post["challenge_consumed"]
                    or not _same(args["activation_challenge"], post["activation_challenge"])
                    or not _same(args["activation_valid_until"], post["activation_valid_until"])):
                return None
            return {"ok": True, "result": self._already_started(post)}
        if row.op == "release":
            if (pre is None or pre["state"] not in ("reserved", "starting")
                    or post["state"] != "released"):
                return None
            if _recorded_none(args.get("terminal_ref")):
                if post["terminal_ref"] is not None:
                    return None
            elif (type(args.get("terminal_reference")) is not str
                    or not hmac.compare_digest(args["terminal_reference"].encode("utf-8"),
                                               str(post["terminal_ref"]).encode("utf-8"))):
                # a row recorded before references were derived names no reference to
                # compare: it stays held as unknown rather than being trusted
                return None
            if not _recorded_none(args.get("terminal_ref")):
                lease_obj = self._store.get_lease(attempt)
                ev = args.get("terminal_evidence")
                if (lease_obj is None or type(ev) is not dict
                        or ev.get("attempt_id") != attempt
                        or ev.get("job_id") != lease_obj.job_id
                        or ev.get("binding_id") != lease_obj.binding_id
                        or ev.get("terminal_digest") != args.get("terminal_ref")):
                    return None
            result = {"ok": True, "released": True, "lease": post, "hold": None}
            if _recorded_none(args.get("terminal_ref")):
                # a recovered cancellation acknowledges its tombstone only once it is
                # committed (idempotent), exactly like a live one
                self._ledger.mark_cancelled(attempt, now)
                result["cancelled"] = True
            return {"ok": True, "result": result}
        if row.op == "expire_if_due":
            if pre is None or pre["state"] != "reserved" or post["state"] != "expired":
                return None
            return {"ok": True, "result": {"lease": post}}
        return None

    def _settle_pending(self) -> None:
        """Mutations are serialized, so a pending row's lease still shows exactly what
        that operation did. Settle each one: a derivable outcome is recorded, anything
        else is marked ``unknown``. A row is never deleted and never executed again."""
        pending = self._ledger.pending()
        if not pending:
            return
        now = int(self._clock())
        for row in pending:
            outcome = self._derive_outcome(row, now)
            if outcome is None:
                self._ledger.mark_unknown(row.op_id)
            else:
                self._ledger.finish(row.op_id, outcome)

    def _replay_result(self, op: str, result: dict) -> dict:
        """A recorded begin grant is history, and its token is single-use: the first
        successful begin consumed it. A replay returns the original receipt with
        ``launch_granted`` False and ``already_started``; it never re-grants.

        A recorded reserve success is a claim about a DEADLINE, so it is revalidated
        against the clock and the lease row on every replay (cached or recovered):
        past ``valid_until`` the replay is a typed ``expired`` outcome, never success."""
        if op == "begin" and result.get("launch_granted") is True:
            return self._already_started(result["lease"])
        if op == "reserve":
            if result.get("ok") is True and result.get("lease"):
                # the same acknowledgement as a fresh reply (item 4)
                return _reply_reserve(self._store.reservation_ack(
                    result["lease"]["attempt_id"], created=result.get("created", False),
                    expired_detail="deadline_reached")).payload
            # a recorded refusal (written before replies carried a lifetime, too)
            return dict(result, remaining_ms=None)
        return result

    def _mutate(self, echo: str, op: str, op_id: str, raw_args: Any, spec: "_Op") -> bytes:
        try:
            digest = hashlib.sha256(_dumps([op, raw_args])).hexdigest()
        except (TypeError, ValueError):
            digest = hashlib.sha256(json.dumps(
                [op, raw_args], sort_keys=True, separators=(",", ":"), allow_nan=True,
                default=repr).encode("utf-8")).hexdigest()
        raw_attempt = raw_args.get("attempt_id") if isinstance(raw_args, dict) else None
        attempt_id = raw_attempt if isinstance(raw_attempt, str) else None
        with self._flock():
            # the ledger side is re-read under the mutation lock; the store side is
            # compared inside the very first transaction (the upgrade), BEFORE
            # anything is migrated, recorded or written
            self._load_expected()
            self._store.upgrade()
            self._settle_pending()
            self._ledger.compact(int(self._clock()))
            row = self._ledger.get(op_id)
            if row is not None:
                if row.state == "expired":
                    return self._error(echo, "op_expired")
                if row.req_digest != digest:
                    return self._error(echo, "op_conflict")
                if row.state != "done" or row.outcome is None:
                    return self._error(echo, "op_outcome_unknown")
                recorded = json.loads(row.outcome)
                if recorded["ok"]:
                    result = dict(recorded["result"])
                    if "lease_sha256" in result:
                        # the lease is re-read from the store (the ledger kept only its
                        # digest); the request's own attempt id is digest-bound to it
                        result["lease"] = (None if result.pop("lease_sha256") is None
                                           else self._snapshot(attempt_id))
                    return self._envelope(echo, ok=True, replayed=True,
                                          result=_reply_recorded(op, self._replay_result(op, result)))
                return self._error(echo, recorded["code"])
            now = int(self._clock())
            try:
                args = _validate_args(spec, raw_args)
                _validate_nested(op, args)
                self._qualify_enrolled(op, args)
            except _TerminalSchema:
                # refused from the request alone, with no effect; only the binding
                # op id -> request digest is kept (and a digest-skeleton refusal)
                result = _reply_release_refused(self._store.get_lease(args["attempt_id"]),
                                                "terminal_evidence_schema")
                self._ledger.refuse_result(
                    op_id, digest, now, op,
                    args["attempt_id"] if result.payload["lease"] is not None
                    else _fd(args["attempt_id"]),
                    {"ok": True, "result": result.payload})
                return self._envelope(echo, ok=True, replayed=False, result=result)
            except ValueError:
                self._ledger.refuse(op_id, digest, now, op, None, "bad_args")
                return self._error(echo, "bad_args")
            stored = None if attempt_id is None else self._store.get_lease(attempt_id)
            attempt_key = (attempt_id if stored is not None
                           else None if attempt_id is None else _fd(attempt_id))
            if not self._route_ok(op, args):
                self._ledger.refuse(op_id, digest, int(self._clock()), op, attempt_key,
                                    "route_not_owned")
                return self._error(echo, "route_not_owned")
            if self._unbound_to_stored(op, args):
                # The request names a reservation or terminal binding that is NOT the
                # stored lease. The store refuses it with no effect. Its values were
                # never verified, so none is persisted; only op id -> request digest
                # is bound (with the digest-skeleton refusal), so the id can never be
                # reused with other arguments.
                if op == "release":
                    # a terminal binding that does not match the stored lease is
                    # refused and recorded HERE, never handed to the store (which
                    # answers an idempotent re-release with ok=True, released=False)
                    result = _reply_release_refused(self._store.get_lease(attempt_id),
                                                    "terminal_binding_mismatch")
                    self._ledger.refuse_result(op_id, digest, int(self._clock()), op,
                                               attempt_key, {"ok": True, "result": result.payload})
                    return self._envelope(echo, ok=True, replayed=False, result=result)
                self._evidence = args.get("terminal_evidence")
                try:
                    result = self._execute(op, args, None, op_id)
                except ValueError:
                    # a semantically invalid request (e.g. a reservation for another
                    # attempt): refused with no effect, its id bound like any other
                    self._ledger.refuse(op_id, digest, now, op, attempt_key, "bad_args")
                    return self._error(echo, "bad_args")
                if result.payload.get("launch_granted") or result.payload.get("released"):
                    return self._error(echo, "internal")     # unreachable: store refuses
                self._ledger.refuse_result(op_id, digest, int(self._clock()), op,
                                           attempt_key, {"ok": True, "result": result.payload})
                return self._envelope(echo, ok=True, replayed=False, result=result)
            projected = _reserve_recorded_args(raw_args, args) if op == "reserve" else raw_args
            request = _ledger_projection(op, args, projected, stored)
            pre = self._snapshot(attempt_id)
            token = secrets.token_hex(16) if op == "begin" else None
            self._ledger.begin(
                op_id, digest, int(self._clock()), op, attempt_key,
                None if pre is None else _dumps(pre).decode("ascii"), request.decode("ascii"),
                None if token is None else hashlib.sha256(token.encode()).hexdigest())
            try:
                self._evidence = args.get("terminal_evidence")
                result = self._execute(op, args, token, op_id)
            except ValueError:
                self._ledger.finish(op_id, {"ok": False, "code": "bad_args"})
                return self._error(echo, "bad_args")
            # The OUTCOME is recorded before it is returned; the token never is. Any
            # other failure may follow a commit: the row stays pending and the next
            # mutation settles it against the lease row (see _derive_outcome).
            # A lifetime is never history: the ledger keeps none (a replay recomputes it)
            recorded_result = (dict(result.payload, launch_token=None) if op == "begin"
                               else dict(result.payload, remaining_ms=None) if op == "reserve"
                               else result.payload)
            self._ledger.finish(op_id, {"ok": True, "result": recorded_result})
            if op == "reserve" and result.payload.get("ok") is True:
                # the acknowledgement AFTER the ledger write: lease and fence read in
                # one transaction, then the clock, then the remaining lifetime (item 4)
                result = _reply_reserve(self._store.reservation_ack(
                    attempt_id, created=result.payload["created"], op_id=_op_key(op_id)))
            return self._envelope(echo, ok=True, replayed=False, result=result)

    def _unbound_to_stored(self, op: str, args: dict[str, Any]) -> bool:
        """True when a begin's ``expected_reservation`` or a release's terminal
        binding does not match the STORED lease (or there is none)."""
        if op == "begin":
            stored = self._store.get_lease(args["attempt_id"])
            return (stored is None or args["expected_reservation"] != stored
                    or args["activation_challenge"] != stored.activation_challenge
                    or lease_evidence_digest(args["evidence_digest"], stored.attempt_id,
                                             stored.job_id) != stored.evidence_digest
                    or (args["policy_revision"], args["stop_generation"])
                    != (stored.policy_revision, stored.stop_generation))
        if op == "release" and (args.get("terminal_ref") is not None
                                or args.get("terminal_evidence") is not None):
            stored = self._store.get_lease(args["attempt_id"])
            return validate_terminal_binding(
                args["attempt_id"], args.get("terminal_ref"), args.get("terminal_evidence"),
                stored=stored, require_stored=True,
            ) is not None
        return False

    @contextmanager
    def _flock(self) -> Iterator[None]:
        fd = os.open(self._lock_path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        try:
            deadline = time.monotonic() + _LOCK_WAIT_S
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise _Busy() from None
                    time.sleep(0.01)
            yield
        finally:
            os.close(fd)

    def _activation_refusal(self, a: dict[str, Any], stored: LeaseRecord | None) -> str | None:
        """Verify the sealed activation evidence against the challenge recorded at
        reserve. Returns a fixed refusal reason, or None when it verifies. (The
        attestation key lives with the producer, so the authority checks the binding
        of the evidence to this attempt, reservation, challenge, producer instance and
        deadlines, not the producer's own signature.)"""
        if stored is None or stored.state is not LeaseState.RESERVED:
            return None     # the store itself answers not_found / invalid_state
        ev = a["activation_evidence"]
        if set(ev) != _EVIDENCE_KEYS:
            return "activation_evidence_unverified"
        text = ("lease_id", "activation_challenge", "producer_code", "producer_instance_id",
                "report_seal", "binding_id", "evidence_digest")
        nums = ("lease_expires_at", "acquired_at", "observed_at", "valid_until")
        if (not all(_is_str(ev[k]) for k in text)
                or not all(type(ev[k]) in (int, float) and ev[k] == ev[k] and ev[k] >= 0
                           and ev[k] != float("inf") for k in nums)):
            return "activation_evidence_unverified"
        fields = {k: v for k, v in ev.items() if k != "evidence_digest"}
        if not hmac.compare_digest(hashlib.sha256(_dumps(fields)).hexdigest(),
                                   ev["evidence_digest"]):
            return "activation_evidence_unverified"
        challenge = stored.activation_challenge or ""
        parts = challenge.split(":")
        now = self._clock()
        if (ev["lease_id"] != stored.attempt_id
                or ev["lease_expires_at"] != stored.valid_until
                or not hmac.compare_digest(ev["activation_challenge"], challenge)
                or not hmac.compare_digest(a["activation_challenge"], challenge)
                or len(parts) != 3 or ev["producer_code"] != parts[0]
                or not _instance_tag_matches(ev["producer_code"], ev["producer_instance_id"],
                                             parts[1])
                or _SHA256_RE.fullmatch(ev["report_seal"]) is None
                or ev["binding_id"] != stored.binding_id):
            return "activation_evidence_mismatch"
        if (ev["acquired_at"] < stored.challenge_issued_at
                or ev["observed_at"] < stored.challenge_issued_at
                or ev["observed_at"] > ev["acquired_at"] or ev["acquired_at"] > now
                or now - ev["acquired_at"] > _MAX_ACTIVATION_AGE_S
                or ev["valid_until"] <= now or ev["valid_until"] > stored.valid_until
                or a["activation_valid_until"] > ev["valid_until"]):
            return "activation_evidence_stale"
        return None

    def _execute(self, op: str, a: dict[str, Any], token: str | None = None,
                 op_id: str | None = None) -> _Reply:
        """Run one operation against the store. Every answer is built by a reply sink
        from the typed value the store returned (never from ``a``)."""
        s = self._store
        store_op_id = _op_key(op_id)
        if op == "mint_attempt":
            return _reply_mint(s._mint())
        if op == "reserve":
            if _INSTANCE_DIGEST_RE.fullmatch(a["producer_instance_id"]) is None:
                raise ValueError("instance binding")
            qualified_producer = qualify_producer_code(a["producer_code"])
            if a["valid_until"] > int(self._clock()) + MAX_RESERVATION_S:
                # a caller-chosen deadline is bounded by the authority's clock (item 11)
                return _reply_reserve_refused(None, "valid_until_out_of_bounds")
            if self._ledger.is_cancelled(a["attempt_id"]):
                return _reply_reserve_refused(s.get_lease(a["attempt_id"]), "attempt_cancelled")
            existing = s.get_lease(a["attempt_id"])
            if existing is not None:
                return _reply_reserve_refused(existing, "attempt_id_replay")
            r = s.reserve(
                a["attempt_id"], a["job_id"], provider=a["provider"], pool_id=a["pool_id"],
                host_id=a["host_id"], slot_id=a["slot_id"], binding_id=a["binding_id"],
                evidence_digest=a["evidence_digest"], valid_until=a["valid_until"],
                policy_revision=a["policy_revision"], stop_generation=a["stop_generation"],
                review_job_id=a["review_job_id"],
                producer_code=qualified_producer,
                producer_instance_id=a["producer_instance_id"], op_id=store_op_id)
            return _reply_reserve(r)
        if op == "begin":
            exp = a["expected_reservation"]
            if exp.attempt_id != a["attempt_id"] or exp.state is not LeaseState.RESERVED:
                raise ValueError("expected_reservation")
            stored = s.get_lease(a["attempt_id"])
            reason = self._activation_refusal(a, stored)
            if reason is not None:
                return _reply_begin_refused(stored, reason)
            r = s.begin(
                a["attempt_id"], policy_revision=a["policy_revision"],
                stop_generation=a["stop_generation"], evidence_digest=a["evidence_digest"],
                expected_reservation=exp, activation_challenge=a["activation_challenge"],
                activation_valid_until=a["activation_valid_until"], op_id=store_op_id)
            # STARTING is committed by now. The fresh single-use token is handed out
            # only with a grant, and only by this first successful begin.
            return _reply_begin(r, token)
        if op == "release":
            r = s.release(a["attempt_id"], terminal_ref=a.get("terminal_ref"), op_id=store_op_id,
                          expect_job_id=a.get("expect_job_id"),
                          expect_binding_id=a.get("expect_binding_id"))
            cancelled = False
            if a.get("terminal_ref") is None and (
                r.ok or (r.hold is not None and r.hold.cause == HoldCause.NOT_FOUND)
            ):
                # Under the mutation flock, so no reserve interleaves. The response
                # ACKNOWLEDGES the tombstone only after its commit returned: a caller
                # that saw no lease may clear its own records on this ack alone, since
                # any reserve still in flight for this attempt is now refused.
                self._ledger.mark_cancelled(a["attempt_id"], int(self._clock()))
                cancelled = self._ledger.is_cancelled(a["attempt_id"])
            return _reply_release(r, cancelled)
        if op == "expire_if_due":
            if s.get_lease(a["attempt_id"]) is None:
                return _reply_lease(op, None)
            # the authority's own clock decides; a caller's observed_at is ignored
            return _reply_lease(op, s.expire_if_due(a["attempt_id"], op_id=store_op_id))
        if op == "get_lease":
            return _reply_lease(op, s.get_lease(a["attempt_id"]))
        if op == "get_metadata":
            return _reply_fence(s.get_metadata())
        if op == "identity":
            s.get_metadata()
            return _reply_identity()
        raise ValueError("op")  # unreachable: the allowlist was checked


def verify_exclusive_routes(config: AuthorityConfig, table: "RoutingTable") -> None:
    """Startup check: this authority is listed in the routing file, and none of its
    configured pools or (host, slot) pairs is also served by another authority there.
    Raises ``ValueError`` (the server then refuses to serve)."""
    mine = table.routes_of(config.authority_id)
    if mine is None:
        raise ValueError("authority_not_in_routing")
    pools = {pool for pool, _host, _slot in config.routes}
    slots = {(host, slot) for _pool, host, slot in config.routes}
    for other in table.authority_ids():
        if other == config.authority_id:
            continue
        theirs = table.routes_of(other) or ()
        if (pools & {pool for pool, _h, _s in theirs}
                or slots & {(host, slot) for _p, host, slot in theirs}):
            raise ValueError("routes_overlap")


def initialize_authority(config: AuthorityConfig) -> None:
    """EXPLICIT initialization of a new authority (gate 8, item 7): bind the
    operation ledger to this database incarnation. ``serve-one`` never does this
    implicitly; an uninitialized store answers ``authority_uninitialized``.
    Idempotent on an initialized store; resumes an interrupted initialization;
    raises ``ValueError`` for a store that belongs to another incarnation."""
    server = LeaseAuthorityServer(config)
    try:
        server._enroll()
    except _LedgerMismatch:
        raise ValueError("authority_ledger_mismatch") from None


def startup_report(config: AuthorityConfig) -> dict[str, Any]:
    """What ``serve-one`` would refuse, and why, before any request (item 15)."""
    report: dict[str, Any] = {"authority_id": config.authority_id,
                              "bindings_enrolled": config.bindings is not None,
                              "initialized": False, "live_leases": None,
                              "unenrolled_live_leases": None}
    try:
        if config.routing_path is not None:
            verify_exclusive_routes(config, RoutingTable.load(config.routing_path))
        server = LeaseAuthorityServer(config)
        with server._incarnation_verified():
            live = server._store.active_leases()
        report["initialized"] = True
        report["live_leases"] = len(live)
        enrolled = frozenset(config.bindings or ())
        report["unenrolled_live_leases"] = sum(1 for lease in live
                                               if lease.binding_id not in enrolled)
    except _Uninitialized:
        report["problem"] = "authority_uninitialized"
    except _LedgerMismatch:
        report["problem"] = "ledger_mismatch"
    except (ValueError, OSError, LeaseSchemaError, LeaseIdentityError, sqlite3.Error):
        report["problem"] = "authority_misconfigured"
    if "problem" not in report and not report["bindings_enrolled"]:
        report["problem"] = "authority_unenrolled"
    elif "problem" not in report and report["unenrolled_live_leases"]:
        report["problem"] = "live_lease_binding_unenrolled"
    report["ok"] = "problem" not in report
    return report


def serve_one(raw: bytes, config: AuthorityConfig, *, clock: Callable[[], float] = time.time,
              terminal_verifier: Callable[[LeaseRecord, str], bool] | None = None,
              boot_clock: Callable[[], float] | None = None,
              boot_id: Callable[[], str] | None = None) -> bytes:
    """Handle one already-read request; returns the one response line (no newline)."""
    try:
        if config.routing_path is not None:
            verify_exclusive_routes(config, RoutingTable.load(config.routing_path))
        server = LeaseAuthorityServer(config, clock=clock, terminal_verifier=terminal_verifier,
                                      boot_clock=boot_clock, boot_id=boot_id)
    except (ValueError, OSError):
        return _dumps({"v": PROTOCOL_VERSION, "ok": False, "code": "authority_misconfigured"})
    return server.handle(raw)


_OPERATOR_PROBLEMS = frozenset({
    "authority_ledger_mismatch", "authority_uninitialized", "enrollment_lease_route_not_owned",
    "enrollment_empty", "enrollment_not_durable", "authority_config_schema",
    "authority_config_bindings", "authority_config_route", "authority_not_in_routing",
    "routes_overlap"})


def main(argv: list[str] | None = None, stdin=None, stdout=None, *,
         deadline_s: int | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    stdout = sys.stdout.buffer if stdout is None else stdout
    if len(args) == 3 and args[1] == "--config" and args[0] in ("init", "check"):
        # operator verbs (never reachable through the forced command, which runs
        # serve-one): explicit initialization and the startup report. The binding
        # upgrade is ``auth_lease_enroll`` (an operator-only module, never staged).
        os.umask(0o077)
        try:
            if args[0] == "init":
                initialize_authority(load_authority_config(args[2]))
                out = {"ok": True}
            else:
                out = startup_report(load_authority_config(args[2]))
        except ValueError as refused:
            out = {"ok": False, "problem": str(refused) if str(refused) in _OPERATOR_PROBLEMS
                   else "authority_misconfigured"}
        except OSError:
            out = {"ok": False, "problem": "authority_misconfigured"}
        stdout.write(_dumps(out) + b"\n")
        stdout.flush()
        return 0 if out.get("ok") else 1
    if len(args) != 3 or args[0] != "serve-one" or args[1] != "--config":
        sys.stderr.write("usage: auth_lease_authority serve-one|init|check --config PATH\n")
        return 2
    stdin = sys.stdin.buffer if stdin is None else stdin
    os.umask(0o077)
    if deadline_s is not None and hasattr(signal, "alarm"):
        signal.alarm(deadline_s)   # only the real process arms it, never a test host
    raw = stdin.readline(MAX_REQUEST_BYTES + 2)
    if raw.endswith(b"\n"):
        raw = raw[:-1]
    try:
        config = load_authority_config(args[2])
    except ValueError:
        out = _dumps({"v": PROTOCOL_VERSION, "ok": False, "code": "authority_misconfigured"})
    else:
        try:
            out = serve_one(raw, config)
        except (BrokenPipeError, OSError):
            return 0
    stdout.write(out + b"\n")
    stdout.flush()
    return 0


# --------------------------------------------------------------------------
# Transport
# --------------------------------------------------------------------------

class ProcessTransport:
    """Run ``argv`` once per exchange: request on stdin, response on stdout.

    Production argv is ``ssh -o BatchMode=yes <host> <forced-command>``; tests use
    a local subprocess. The deadline covers the whole exchange; output is capped.
    """

    def __init__(self, argv: list[str], *, timeout_s: float = 15.0,
                 cwd: str | None = None, env: dict[str, str] | None = None) -> None:
        if not argv or any(type(a) is not str for a in argv):
            raise ValueError("argv")
        self._argv = list(argv)
        self._timeout = float(timeout_s)
        self._cwd = cwd
        self._env = env

    def _spawn(self) -> subprocess.Popen:
        try:
            return subprocess.Popen(self._argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                    stderr=subprocess.DEVNULL, cwd=self._cwd, env=self._env,
                                    close_fds=True)
        except OSError:
            raise TransportError("spawn_failed") from None

    def exchange(self, request: bytes) -> bytes:
        proc = self._spawn()

        def feed() -> None:
            try:
                proc.stdin.write(request)
                proc.stdin.close()
            except OSError:
                pass

        threading.Thread(target=feed, daemon=True).start()
        deadline = time.monotonic() + self._timeout
        chunks: list[bytes] = []
        total = 0
        try:
            fd = proc.stdout.fileno()
            while True:
                left = deadline - time.monotonic()
                if left <= 0:
                    raise TransportError("timeout")
                ready, _, _ = select.select([fd], [], [], left)
                if not ready:
                    raise TransportError("timeout")
                chunk = os.read(fd, 65536)
                if not chunk:
                    break
                total += len(chunk)
                if total > MAX_RESPONSE_BYTES:
                    raise TransportError("oversized_response")
                chunks.append(chunk)
            try:
                code = proc.wait(timeout=max(0.1, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                raise TransportError("timeout") from None
            if code != 0:
                raise TransportError("exit_nonzero")
            return b"".join(chunks)
        finally:
            if proc.poll() is None:
                proc.kill()
            proc.wait()
            proc.stdout.close()


# --------------------------------------------------------------------------
# Client
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class RemoteBeginReceipt(BeginReceipt):
    """A begin receipt from the authority. ``launch_token`` is the fresh single-use
    token of the ONE grant; ``already_started`` marks a begin that committed STARTING
    earlier (a replay after a lost reply, a crash): it never grants."""

    already_started: bool = False
    launch_token: str | None = field(default=None, repr=False, compare=False)


def activation_wire(evidence: Any) -> dict[str, Any]:
    """The sealed activation evidence as it crosses the wire: the producer's
    attested observation reduced to the fields the authority can bind, plus their
    canonical digest. ``evidence`` is a ``NativeAuthObservation`` or a mapping of the
    same fields."""
    def get(name: str) -> Any:
        if isinstance(evidence, dict):
            return evidence.get(name)
        return getattr(evidence, name, None)

    observation = get("observation")
    if isinstance(evidence, dict) and observation is None:
        observation = evidence
    try:
        fields = {
            "lease_id": get("lease_id"), "lease_expires_at": get("lease_expires_at"),
            "activation_challenge": get("activation_challenge"),
            "producer_code": get("producer_code"),
            "producer_instance_id": get("producer_instance_id"),
            "report_seal": get("report_seal"), "acquired_at": get("acquired_at"),
            "observed_at": observation.get("observed_at"),
            "valid_until": observation.get("valid_until"),
            "binding_id": observation.get("binding_id"),
        }
        digest = hashlib.sha256(_dumps(fields)).hexdigest()
    except (AttributeError, TypeError, ValueError):
        raise ValueError("the fleet authority requires sealed activation evidence") from None
    if any(value is None for value in fields.values()):
        raise ValueError("the fleet authority requires sealed activation evidence")
    return dict(fields, evidence_digest=digest)


def _hold_for(detail: str) -> Hold:
    return Hold(AuthorityHoldCause.LEASE_AUTHORITY_UNAVAILABLE, detail)  # type: ignore[arg-type]


def _same_fields(rec: LeaseRecord, **want: Any) -> bool:
    return all(getattr(rec, key) == val for key, val in want.items())


class RemoteLeaseStore:
    """The lease-store interface admission and the runner use, served remotely.

    The authority id, the database ``(dev, inode)`` and the controller id are all
    ENROLLED: they are sent with every request and the authority refuses to
    dispatch on a mismatch, so nothing is trusted on first use."""

    accepts_terminal_evidence = True
    accepts_activation_evidence = True

    def __init__(self, transport: Any, authority_id: str, *,
                 expected_identity: tuple[int, int], controller_id: str,
                 max_attempts: int = 3,
                 sleep: Callable[[float], None] = time.sleep,
                 op_id_factory: Callable[[], str] | None = None) -> None:
        if type(authority_id) is not str or _AUTHORITY_ID_RE.fullmatch(authority_id) is None:
            raise ValueError("authority_id")
        if type(controller_id) is not str or _AUTHORITY_ID_RE.fullmatch(controller_id) is None:
            raise ValueError("controller_id")
        if (type(expected_identity) not in (tuple, list) or len(expected_identity) != 2
                or not all(_is_int(v) and v >= 0 for v in expected_identity)):
            raise ValueError("expected_identity")
        if not hasattr(transport, "exchange") or not 1 <= max_attempts <= 10:
            raise ValueError("transport or max_attempts")
        self._transport = transport
        self._authority_id = authority_id
        self._controller_id = controller_id
        self._identity = (expected_identity[0], expected_identity[1])
        self._max_attempts = max_attempts
        self._sleep = sleep
        self._new_op_id = op_id_factory or (lambda: secrets.token_hex(16))
        self._clock_is_wall = False
        self._lifetime_clock_is_boot = False
        # attempt -> (granted lease, token): what THIS client was granted. A replay
        # never appears here, so it can never pass the local guard.
        self._grants: dict[str, tuple[LeaseRecord, str]] = {}

    # -- identity surface the callers read ---------------------------------

    @property
    def authority_id(self) -> str:
        return self._authority_id

    @property
    def controller_id(self) -> str:
        return self._controller_id

    @property
    def authority_path(self) -> PurePosixPath:
        """An opaque, non-local name. It never matches an enrolled local path."""
        return PurePosixPath("/lease-authority") / self._authority_id

    @property
    def bound_identity(self) -> tuple[int, int]:
        """The enrolled authority database ``(dev, inode)``."""
        return self._identity

    @property
    def clock_is_wall(self) -> bool:
        return self._clock_is_wall

    @property
    def lifetime_clock_is_boot(self) -> bool:
        """True when the authority judges every lease deadline on its boot-time
        clock under its boot id (the only contract a grant lifetime may rely on)."""
        return self._lifetime_clock_is_boot

    # -- transport core -----------------------------------------------------

    def _request(self, op: str, args: dict[str, Any], op_id: str | None) -> tuple[bytes, str]:
        req: dict[str, Any] = {
            "v": PROTOCOL_VERSION, "op": op, "args": args,
            "authority_id": self._authority_id, "db_identity": list(self._identity),
            "controller_id": self._controller_id}
        if op_id is not None:
            req["op_id"] = op_id
        try:
            raw = _dumps(req)
        except (TypeError, ValueError, RecursionError):
            raise ValueError("request is not JSON-serializable") from None
        if len(raw) > MAX_REQUEST_BYTES:
            raise ValueError("request too large")
        return raw, hashlib.sha256(raw).hexdigest()

    def _call(self, op: str, args: dict[str, Any], decode: Callable[[Any], Any]) -> Any:
        spec = _OPS[op]
        # the SAME id on every retry of this call
        raw, echo = self._request(op, args, self._new_op_id() if spec.mutating else None)
        last = "transport"
        for attempt in range(self._max_attempts):
            if attempt:
                self._sleep(min(2.0, 0.2 * attempt))
            # the start of THIS exchange on the suspend-inclusive clock: a reply's
            # lifetime is measured from here (None: no such clock, no lifetime)
            sent_at = _suspend_clock_or_none()
            try:
                reply = self._transport.exchange(raw + b"\n")
            except TransportError as err:
                last = (err.kind if err.kind in {"spawn_failed", "timeout",
                                                 "oversized_response", "exit_nonzero"}
                        else "auth_lease_authority:transport_failure")
                continue
            except Exception:  # noqa: BLE001 - an unknown transport failure is ambiguous
                last = "transport"
                continue
            try:
                env = self._parse(reply, echo)
                if not env["ok"]:
                    code = env["code"]
                    if code == "bad_args":
                        raise ValueError("request refused by authority")
                    if code == "authority_busy":
                        last = code
                        continue
                    raise LeaseAuthorityUnavailable(code)
                value = decode(env["result"], sent_at)
            except _Malformed:
                last = "malformed_response"
                continue
            return value
        raise LeaseAuthorityUnavailable(last)

    def _parse(self, reply: bytes, echo: str) -> dict[str, Any]:
        if type(reply) is not bytes or not reply or len(reply) > MAX_RESPONSE_BYTES:
            raise _Malformed("size")
        if reply.endswith(b"\n"):
            reply = reply[:-1]
        try:
            env = _strict_loads(reply)
        except (ValueError, UnicodeError, RecursionError):
            raise _Malformed("json") from None
        if type(env) is not dict or type(env.get("v")) is not int or env["v"] != PROTOCOL_VERSION:
            raise _Malformed("envelope")
        if env == {"v": PROTOCOL_VERSION, "ok": False, "code": "authority_misconfigured"}:
            raise LeaseAuthorityUnavailable("authority_misconfigured")
        ok = env.get("ok")
        if ok is True:
            want = {"v", "ok", "authority_id", "db_identity", "echo", "clock_is_wall",
                    "lifetime_clock_is_boot", "replayed", "result"}
        elif ok is False:
            want = {"v", "ok", "authority_id", "db_identity", "echo", "clock_is_wall",
                    "lifetime_clock_is_boot", "code"}
        else:
            raise _Malformed("ok")
        if set(env) != want:
            raise _Malformed("envelope keys")
        if env["authority_id"] != self._authority_id:
            raise LeaseAuthorityUnavailable("authority_mismatch")
        ident = env["db_identity"]
        if (type(ident) is not list or len(ident) != 2
                or not all(_is_int(v) and v >= 0 for v in ident)):
            raise _Malformed("db_identity")
        if (ident[0], ident[1]) != self._identity:
            raise LeaseAuthorityUnavailable("authority_identity_changed")
        if (env["echo"] != echo or type(env["clock_is_wall"]) is not bool
                or type(env["lifetime_clock_is_boot"]) is not bool):
            raise _Malformed("echo")
        if ok:
            if type(env["replayed"]) is not bool or type(env["result"]) is not dict:
                raise _Malformed("result")
        elif type(env["code"]) is not str or env["code"] not in ERROR_CODES:
            raise _Malformed("code")
        self._clock_is_wall = env["clock_is_wall"]
        self._lifetime_clock_is_boot = env["lifetime_clock_is_boot"]
        return env

    # -- decoders (each checks the receipt against the REQUEST it answers) ---

    @staticmethod
    def _bool(data: dict, key: str) -> bool:
        if type(data.get(key)) is not bool:
            raise _Malformed(key)
        return data[key]

    def _decode_receipt(self, data: dict, keys: set[str], attempt_id: str):
        if set(data) != keys:
            raise _Malformed("receipt keys")
        ok = self._bool(data, "ok")
        lease = _decode_optional_lease(data["lease"])
        hold = _decode_hold(data["hold"])
        if lease is not None and lease.attempt_id != attempt_id:
            raise _Malformed("receipt names another attempt")
        if ok != (hold is None):         # a success has no hold; a refusal always has one
            raise _Malformed("receipt hold")
        return ok, lease, hold

    def _dec_reserve(self, data: dict, want: dict[str, Any], stored: dict[str, Any],
                     sent_at: float | None) -> ReserveReceipt:
        """``want``: the request as stored values (the authority-derived evidence
        digest); ``stored``: the derived challenge prefix the lease must carry."""
        if type(data) is not dict or "remaining_ms" not in data:
            raise _Malformed("receipt keys")
        remaining_ms = data["remaining_ms"]
        data = {k: v for k, v in data.items() if k != "remaining_ms"}
        ok, lease, hold = self._decode_receipt(
            data, {"ok", "created", "launch_granted", "lease", "hold"}, want["attempt_id"])
        if self._bool(data, "launch_granted"):
            raise _Malformed("reserve grants launch")
        created = self._bool(data, "created")
        if ok:
            parts = (lease.activation_challenge or "").split(":") if lease is not None else []
            if (validate_reservation_success(
                lease,
                policy_revision=want["policy_revision"],
                stop_generation=want["stop_generation"],
                expected=want,
            ) is not None or len(parts) != 3
                    or parts[0] != stored["producer_code"] or parts[1] != stored["instance_tag"]):
                raise _Malformed("reserve lease does not match the request")
            if not _is_int(remaining_ms) or remaining_ms <= 0:
                raise _Malformed("reserve success without a lifetime")
            if not _reply_lifetime_left(remaining_ms, sent_at):
                # the authority's lifetime ran out while the reply travelled (item 4)
                return ReserveReceipt(False, created, False, lease,
                                      Hold(HoldCause.EXPIRED, "deadline_crossed_before_ack"))
            return ReserveReceipt(True, created, False, lease, None, remaining_ms=remaining_ms)
        if remaining_ms is not None:
            raise _Malformed("a refusal carries no lifetime")
        if created and lease is None:
            raise _Malformed("reserve created without a lease")
        return ReserveReceipt(ok, created, False, lease, hold)

    def _dec_begin(self, data: dict, want: dict[str, Any],
                   reservation: LeaseRecord, sent_at: float | None) -> RemoteBeginReceipt:
        if type(data) is not dict:
            raise _Malformed("receipt")
        base_keys = {"ok", "launch_granted", "lease", "hold", "already_started", "launch_token"}
        if set(data) - {"remaining_ms"} != base_keys:
            raise _Malformed("receipt keys")
        ok, lease, hold = self._decode_receipt(data, set(data), want["attempt_id"])
        granted = self._bool(data, "launch_granted")
        started = self._bool(data, "already_started")
        token = data["launch_token"]
        remaining_ms = data.get("remaining_ms")
        if granted != ok:
            raise _Malformed("begin grant")
        if granted:
            if (started or type(token) is not str or _TOKEN_RE.fullmatch(token) is None
                    or type(remaining_ms) is not int or remaining_ms <= 0
                    or lease is None or lease.state is not LeaseState.STARTING
                    or not lease.challenge_consumed
                    or lease.activation_challenge != want["activation_challenge"]
                    or lease.activation_valid_until != want["activation_valid_until"]
                    or (lease.policy_revision, lease.stop_generation)
                    != (want["policy_revision"], want["stop_generation"])
                    or lease.evidence_digest != lease_evidence_digest(
                        want["evidence_digest"], want["attempt_id"], reservation.job_id)
                    or not _same_fields(
                        lease, job_id=reservation.job_id, provider=reservation.provider,
                        pool_id=reservation.pool_id, host_id=reservation.host_id,
                        slot_id=reservation.slot_id, binding_id=reservation.binding_id,
                        valid_until=reservation.valid_until)):
                raise _Malformed("begin grant does not match the request")
        elif token is not None or remaining_ms is not None:
            raise _Malformed("a refusal carries no launch token")
        if started and (lease is None or lease.state is not LeaseState.STARTING):
            raise _Malformed("already_started without a starting lease")
        if granted and not _reply_lifetime_left(remaining_ms, sent_at):
            # STARTING committed, but the grant's lifetime ran out before it arrived:
            # never a grant (the lease is settled by reconciliation, item 4)
            return RemoteBeginReceipt(False, False, lease,
                                      Hold(HoldCause.EXPIRED, "deadline_crossed_before_ack"))
        return RemoteBeginReceipt(
            ok, granted, lease, hold,
            remaining_ms=remaining_ms if granted else None,
            already_started=started,
            launch_token=token if granted else None,
        )

    def _dec_release(self, data: dict, attempt_id: str,
                     terminal_ref: str | None,
                     terminal_evidence: dict | None = None) -> ReleaseReceipt:
        base = {"ok", "released", "lease", "hold"}
        cancelled = False
        if "cancelled" in data:
            # the authority's acknowledgement that its cancellation tombstone committed
            if data["cancelled"] is not True or terminal_ref is not None:
                raise _Malformed("release cancellation acknowledgement")
            cancelled = True
            data = {k: v for k, v in data.items() if k != "cancelled"}
        ok, lease, hold = self._decode_receipt(data, base, attempt_id)
        if cancelled and not ok and (hold is None or hold.cause != HoldCause.NOT_FOUND):
            raise _Malformed("release cancellation acknowledgement")
        released = self._bool(data, "released")
        if released and not ok:
            raise _Malformed("release flags")
        if ok:
            if lease is None or lease.state is not LeaseState.RELEASED or lease.terminal_ref != terminal_ref:
                raise _Malformed("release does not match the request")
            if (terminal_ref is not None and validate_terminal_binding(
                attempt_id, terminal_ref, terminal_evidence,
                stored=lease, require_stored=True,
            ) is not None):
                raise _Malformed("release does not match the request")
        return ReleaseReceipt(ok, released, lease, hold, cancelled)

    @staticmethod
    def _dec_lease(data: dict, attempt_id: str) -> LeaseRecord | None:
        if set(data) != {"lease"}:
            raise _Malformed("lease result")
        lease = _decode_optional_lease(data["lease"])
        if lease is not None and lease.attempt_id != attempt_id:
            raise _Malformed("lease names another attempt")
        return lease

    # -- the store interface -----------------------------------------------

    def mint_attempt(self) -> str:
        def decode(data, _sent_at):
            if type(data) is not dict or set(data) != {"attempt_id"}:
                raise _Malformed("mint result")
            try:
                return qualify_attempt_id(data["attempt_id"])
            except ValueError:
                raise _Malformed("mint result") from None
        return self._call("mint_attempt", {}, decode)

    def reserve(self, attempt_id: str, job_id: str, *, provider: str, pool_id: str,
                host_id: str, slot_id: str, binding_id: str, evidence_digest: str,
                valid_until: int, policy_revision: int, stop_generation: int,
                review_job_id: str,
                producer_code: str | None = None,
                producer_instance_id: str | None = None) -> ReserveReceipt:
        if producer_code is None or producer_instance_id is None:
            raise ValueError("the fleet authority requires an instance-bound reservation")
        want = dict(
            attempt_id=attempt_id, job_id=job_id, provider=provider, pool_id=pool_id,
            host_id=host_id, slot_id=slot_id, binding_id=binding_id,
            evidence_digest=evidence_digest, valid_until=valid_until,
            policy_revision=policy_revision, stop_generation=stop_generation)
        args = dict(want, producer_code=producer_code, producer_instance_id=producer_instance_id,
                    review_job_id=review_job_id)
        # what the lease must STORE: the authority-derived digests (item 11)
        stored_want = dict(want, evidence_digest=lease_evidence_digest(
            evidence_digest, attempt_id, job_id))
        stored = {"producer_code": producer_code,
                  "instance_tag": challenge_instance_tag(producer_code, producer_instance_id)}
        try:
            return self._call("reserve", args,
                              lambda data, sent_at: self._dec_reserve(data, stored_want, stored,
                                                                      sent_at))
        except LeaseAuthorityUnavailable as down:
            return ReserveReceipt(False, False, False, None, _hold_for(down.detail))

    def begin(self, attempt_id: str, *, policy_revision: int, stop_generation: int,
              evidence_digest: str, expected_reservation: LeaseRecord | None = None,
              activation_challenge: str | None = None,
              activation_valid_until: int | None = None,
              activation_evidence: Any = None) -> RemoteBeginReceipt:
        if (type(expected_reservation) is not LeaseRecord or activation_challenge is None
                or activation_valid_until is None or activation_evidence is None):
            raise ValueError("the fleet authority requires the exact reservation, the "
                             "activation challenge, its deadline and the sealed evidence")
        want = dict(attempt_id=attempt_id, policy_revision=policy_revision,
                    stop_generation=stop_generation, evidence_digest=evidence_digest,
                    activation_challenge=activation_challenge,
                    activation_valid_until=activation_valid_until)
        args = dict(want, expected_reservation=encode_lease(expected_reservation),
                    activation_evidence=activation_wire(activation_evidence))
        sent_monotonic = _suspend_clock_or_none()
        if sent_monotonic is None:
            # no suspend-inclusive clock: a grant could never be bounded, so no begin
            return RemoteBeginReceipt(False, False, None, _hold_for("clock_unavailable"))
        try:
            receipt = self._call("begin", args,
                                 lambda data, sent_at: self._dec_begin(
                                     data, want, expected_reservation, sent_at))
        except LeaseAuthorityUnavailable as down:
            # An ambiguous begin may have committed STARTING; the slot stays held
            # until reconciliation. It is never reported as granted.
            return RemoteBeginReceipt(False, False, None, _hold_for(down.detail))
        if receipt.launch_granted:
            self._grants.pop(attempt_id, None)
            self._grants[attempt_id] = (
                receipt.lease, receipt.launch_token, sent_monotonic, receipt.remaining_ms,
            )
            while len(self._grants) > _MAX_GRANTS_KEPT:
                self._grants.pop(next(iter(self._grants)))
        return receipt

    def release(self, attempt_id: str, *, terminal_ref: str | None = None,
                terminal_evidence: dict | None = None, expect_job_id: str | None = None,
                expect_binding_id: str | None = None) -> ReleaseReceipt:
        args: dict[str, Any] = {"attempt_id": attempt_id}
        if expect_job_id is not None:
            args["expect_job_id"] = expect_job_id
        if expect_binding_id is not None:
            args["expect_binding_id"] = expect_binding_id
        if terminal_ref is not None:
            args["terminal_ref"] = terminal_ref
        if terminal_evidence is not None:
            args["terminal_evidence"] = terminal_evidence
        try:
            return self._call("release", args,
                              lambda data, _sent_at: self._dec_release(data, attempt_id, terminal_ref,
                                                             terminal_evidence))
        except LeaseAuthorityUnavailable as down:
            return ReleaseReceipt(False, False, None, _hold_for(down.detail))

    def get_lease(self, attempt_id: str) -> LeaseRecord | None:
        """Raises ``LeaseAuthorityUnavailable``: an outage is never 'no such lease'."""
        return self._call("get_lease", {"attempt_id": attempt_id},
                          lambda data, _sent_at: self._dec_lease(data, attempt_id))

    def expire_if_due(self, attempt_id: str) -> LeaseRecord | None:
        """Ask the authority to expire a reservation ITS clock shows is due. No
        controller time is sent: a fast controller clock never expires a lease."""
        return self._call("expire_if_due", {"attempt_id": attempt_id},
                          lambda data, _sent_at: self._dec_lease(data, attempt_id))

    def get_metadata(self) -> FenceState:
        def dec(data: dict, _sent_at: Any) -> FenceState:
            fence = data.get("fence") if set(data) == {"fence"} else None
            if (type(fence) is not dict
                    or set(fence) != {"schema_version", "policy_revision", "stop_generation"}
                    or not all(_is_int(v) for v in fence.values())):
                raise _Malformed("fence")
            return FenceState(fence["schema_version"], fence["policy_revision"],
                              fence["stop_generation"])
        return self._call("get_metadata", {}, dec)

    def verify_authority(self) -> tuple[int, int]:
        """Round-trip once; the authority has verified the enrolled identity."""
        self._call("identity", {}, lambda data, _sent_at: data if data == {} else _raise_malformed())
        return self._identity

    _GUARD_SKEW_MARGIN_MS = 500

    @contextmanager
    def guard_start(self, accepted: LeaseRecord):
        """The client's local guard: it checks THIS client's own grant and
        rechecks expiry against the authority-issued remaining_ms bounded from
        before the begin request was sent. A lease this client was not granted
        (a replay, another process) or whose grant lifetime has expired is refused."""
        if type(accepted) is not LeaseRecord or accepted.state is not LeaseState.STARTING:
            raise StartRefused("starting_lease_required")
        grant = self._grants.get(accepted.attempt_id)
        if grant is None or grant[0] != accepted:
            raise StartRefused("launch_not_granted")
        sent_monotonic, remaining_ms = grant[2], grant[3]
        if type(remaining_ms) is not int or remaining_ms <= self._GUARD_SKEW_MARGIN_MS:
            raise StartRefused("starting_deadline_reached")
        now = _suspend_clock_or_none()
        if now is None:
            raise StartRefused("starting_deadline_reached")
        elapsed_ms = (now - sent_monotonic) * 1000.0
        if elapsed_ms < 0 or elapsed_ms + self._GUARD_SKEW_MARGIN_MS >= remaining_ms:
            raise StartRefused("starting_deadline_reached")
        yield


def _raise_malformed() -> Any:
    raise _Malformed("result")


_REPLY_SKEW_MARGIN_MS = 500


def _suspend_clock_or_none() -> float | None:
    """The suspend-inclusive clock (gate 8, item 8), or None when there is none."""
    try:
        value = suspend_inclusive_seconds()
    except OSError:
        return None
    if type(value) is not float or value != value or value < 0:
        return None
    return value


def _reply_lifetime_left(remaining_ms: Any, sent_at: float | None) -> bool:
    """A conservative reply lifetime (gate 8, item 4): the authority's remaining
    lifetime, computed after its final reads, minus everything this client spent
    since it SENT the request, minus a skew margin, must still be positive."""
    if not _is_int(remaining_ms) or sent_at is None:
        return False
    now = _suspend_clock_or_none()
    if now is None:
        return False
    elapsed_ms = (now - sent_at) * 1000.0
    return elapsed_ms >= 0 and elapsed_ms + _REPLY_SKEW_MARGIN_MS < remaining_ms


# --------------------------------------------------------------------------
# Routing
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class AuthorityEndpoint:
    authority_id: str
    host: str
    forced_command: str
    db_identity: tuple[int, int]

    def ssh_argv(self) -> list[str]:
        return ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5",
                self.host, self.forced_command]


_ROUTING_KEYS = frozenset({"schema_version", "controller_id", "authorities", "routes"})
_AUTHORITY_KEYS = frozenset({"authority_id", "host", "forced_command", "db_identity"})
_ROUTE_KEYS = frozenset({"pool_id", "host_id", "slot_id", "authority_id"})


class RoutingTable:
    """(pool, host slot) -> the ONE authority that arbitrates it, by exact tuple."""

    def __init__(self, authorities: dict[str, AuthorityEndpoint],
                 routes: list[tuple[str, str, str, str]], controller_id: str) -> None:
        if type(controller_id) is not str or _AUTHORITY_ID_RE.fullmatch(controller_id) is None:
            raise ValueError("routing_controller_id")
        by_pool: dict[str, str] = {}
        by_slot: dict[tuple[str, str], str] = {}
        by_tuple: dict[tuple[str, str, str], str] = {}
        for pool, host, slot, authority in routes:
            if authority not in authorities:
                raise ValueError("route_unknown_authority")
            if (pool, host, slot) in by_tuple:
                raise ValueError("route_duplicate")
            by_tuple[(pool, host, slot)] = authority
            if by_pool.setdefault(pool, authority) != authority:
                raise ValueError("pool_has_two_authorities")
            if by_slot.setdefault((host, slot), authority) != authority:
                raise ValueError("slot_has_two_authorities")
        self._authorities = dict(authorities)
        self._by_tuple = by_tuple
        self.controller_id = controller_id

    def authority_ids(self) -> list[str]:
        return sorted(self._authorities)

    def routes_of(self, authority_id: str) -> tuple[tuple[str, str, str], ...] | None:
        """The exact tuples one authority serves; None when it is not listed."""
        if authority_id not in self._authorities:
            return None
        return tuple(sorted(key for key, owner in self._by_tuple.items()
                            if owner == authority_id))

    @classmethod
    def load(cls, path: str) -> "RoutingTable":
        data = _load_trusted_json(path, MAX_ROUTING_BYTES, "routing")
        return cls.from_mapping(data)

    @classmethod
    def from_mapping(cls, data: Any) -> "RoutingTable":
        if (type(data) is not dict or set(data) != _ROUTING_KEYS or data["schema_version"] != 1
                or type(data["authorities"]) is not list or type(data["routes"]) is not list
                or len(data["authorities"]) > 256 or len(data["routes"]) > 4096):
            raise ValueError("routing_schema")
        authorities: dict[str, AuthorityEndpoint] = {}
        for item in data["authorities"]:
            if type(item) is not dict or set(item) != _AUTHORITY_KEYS:
                raise ValueError("routing_authority_schema")
            aid, host, command = item["authority_id"], item["host"], item["forced_command"]
            ident = item["db_identity"]
            if (type(aid) is not str or _AUTHORITY_ID_RE.fullmatch(aid) is None
                    or type(host) is not str or _HOST_RE.fullmatch(host) is None
                    or type(command) is not str or _COMMAND_RE.fullmatch(command) is None
                    or type(ident) is not list or len(ident) != 2
                    or not all(_is_int(v) and v >= 0 for v in ident)
                    or aid in authorities):
                raise ValueError("routing_authority_invalid")
            authorities[aid] = AuthorityEndpoint(aid, host, command, (ident[0], ident[1]))
        routes = []
        for item in data["routes"]:
            if type(item) is not dict or set(item) != _ROUTE_KEYS or not all(
                    _is_str(item[key]) and item[key] for key in _ROUTE_KEYS):
                raise ValueError("routing_route_invalid")
            routes.append((item["pool_id"], item["host_id"], item["slot_id"],
                           item["authority_id"]))
        return cls(authorities, routes, data["controller_id"])

    def resolve(self, pool_id: str, host_id: str, slot_id: str) -> AuthorityEndpoint:
        """Exact route membership only: a tuple nobody listed is unknown even when
        its pool and its slot each belong to the same authority."""
        authority = self._by_tuple.get((pool_id, host_id, slot_id))
        if authority is None:
            raise RouteError("route_unknown")
        return self._authorities[authority]

    def authority_config(self, authority_id: str, store_path: str,
                         routing_path: str,
                         bindings: tuple[str, ...] | list[str] = ()) -> dict[str, Any]:
        """The server-side config an operator installs for one authority, generated
        from this table so the client and the server agree on ownership."""
        if authority_id not in self._authorities:
            raise ValueError("route_unknown_authority")
        cfg: dict[str, Any] = {
            "schema_version": 1, "authority_id": authority_id,
            "controller_id": self.controller_id, "store_path": store_path,
            "routing_path": routing_path,
            "routes": [{"pool_id": p, "host_id": h, "slot_id": s}
                       for (p, h, s), a in sorted(self._by_tuple.items())
                       if a == authority_id],
        }
        if bindings:
            cfg["bindings"] = list(bindings)
        return cfg

    def remote_store(self, pool_id: str, host_id: str, slot_id: str, *,
                     timeout_s: float = 15.0,
                     transport_factory: Callable[[AuthorityEndpoint], Any] | None = None,
                     **store_kwargs: Any) -> RemoteLeaseStore:
        endpoint = self.resolve(pool_id, host_id, slot_id)
        transport = (transport_factory(endpoint) if transport_factory is not None
                     else ProcessTransport(endpoint.ssh_argv(), timeout_s=timeout_s))
        return RemoteLeaseStore(transport, endpoint.authority_id,
                                expected_identity=endpoint.db_identity,
                                controller_id=self.controller_id, **store_kwargs)


if __name__ == "__main__":
    sys.exit(main(deadline_s=_SERVER_DEADLINE_S))
