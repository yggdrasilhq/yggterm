"""Compact source-only SQLite lease store for a trusted local Ygg launch controller.

Prerequisite: the caller must place the SQLite database inside a private local
directory (local filesystem, restricted permissions). No network, credentials,
or process spawning are handled by this module.
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass, field
from enum import Enum
import hashlib
import hmac
import json
import math
import os
from pathlib import Path
import re
import secrets
import sqlite3
import time
import uuid
from typing import Any, Callable, Iterator

# --------------------------------------------------------------------------
# The ONE suspend-inclusive clock (gate 8, item 8). A grant lifetime is a span of
# real time: CLOCK_MONOTONIC stops while the host is suspended, so a controller
# that resumes after the authority deadline would still see time left. Linux
# CLOCK_BOOTTIME keeps counting through suspend; on Darwin CLOCK_MONOTONIC does
# too. Anywhere else there is no such clock and the helper raises OSError, which
# every caller turns into a hold (never a grant). The source text is ALSO the
# text the start barrier embeds, so the controller and the barrier child read the
# same clock through the same code.
# --------------------------------------------------------------------------
SUSPEND_CLOCK_SOURCE = '''def suspend_inclusive_seconds():
    import sys as _sys, time as _time
    clock_id = getattr(_time, "CLOCK_BOOTTIME", None)
    if clock_id is None and _sys.platform == "darwin":
        clock_id = getattr(_time, "CLOCK_MONOTONIC", None)
    if clock_id is None:
        raise OSError("no suspend-inclusive clock")
    return _time.clock_gettime(clock_id)
'''
exec(compile(SUSPEND_CLOCK_SOURCE, "<suspend-inclusive-clock>", "exec"))

# --------------------------------------------------------------------------
# The lease LIFETIME contract (gate 9, item 6). Wall-clock time is never used to
# decide that a lease or a minted attempt has expired. A deadline is stored on this
# host's suspend-inclusive (boot-time) clock together with the id of the boot it
# was measured in, and is live only while the SAME boot id is current and the clock
# is below it. A reboot (a new boot id) therefore invalidates every deadline at
# once, and a wall-clock step in either direction moves nothing. The wall clock is
# read at exactly two points, both of which only CONVERT a caller-chosen epoch
# deadline into a lifetime once, at reserve and at begin; no expiry compares to it.
# --------------------------------------------------------------------------
_BOOT_ID_PATH = "/proc/sys/kernel/random/boot_id"
_BOOT_ID_RE = re.compile(r"[A-Za-z0-9._-]{1,64}")


def read_boot_id() -> str:
    """The id of the current boot (Linux ``boot_id``); OSError when unavailable."""
    with open(_BOOT_ID_PATH, "r", encoding="ascii") as handle:
        value = handle.read(65).strip()
    if _BOOT_ID_RE.fullmatch(value) is None:
        raise OSError("boot id unavailable")
    return value


SCHEMA_VERSION = 5
# The longest reservation an authority accepts, from its own clock (item 11: a
# caller-chosen deadline is bounded by the authority, never stored unbounded).
MAX_RESERVATION_S = 3600
_SQLITE_MAX_INT = (1 << 63) - 1
_UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_SHA256_RE = re.compile(r"[0-9a-f]{64}")
_SLUG_RE = re.compile(r"[a-z][a-z0-9-]{0,63}")
SUPPORTED_PRODUCER_CODES = frozenset({"codex_ro", "ag_native", "claude_native"})
SUPPORTED_PROVIDERS = frozenset({"openai", "anthropic", "google", "zai", "opencode", "moonshot"})
_V1_SCHEMA = {
    "lease_meta": (
        "CREATE TABLE lease_meta (id INTEGER PRIMARY KEY CHECK (id = 1), "
        "schema_version INTEGER NOT NULL, "
        "policy_revision INTEGER NOT NULL CHECK (policy_revision >= 0), "
        "stop_generation INTEGER NOT NULL CHECK (stop_generation >= 0))"
    ),
    "leases": (
        "CREATE TABLE leases (attempt_id TEXT NOT NULL PRIMARY KEY, job_id TEXT NOT NULL, "
        "provider TEXT NOT NULL, pool_id TEXT NOT NULL, host_id TEXT NOT NULL, "
        "slot_id TEXT NOT NULL, binding_id TEXT NOT NULL, evidence_digest TEXT NOT NULL, "
        "valid_until INTEGER NOT NULL CHECK (valid_until > 0), "
        "policy_revision INTEGER NOT NULL CHECK (policy_revision >= 0), "
        "stop_generation INTEGER NOT NULL CHECK (stop_generation >= 0), "
        "state TEXT NOT NULL CHECK (state IN ('reserved','starting','expired','released')), "
        "terminal_ref TEXT)"
    ),
}
_V2_SCHEMA = {
    "lease_meta": _V1_SCHEMA["lease_meta"],
    "leases": (
        "CREATE TABLE leases (attempt_id TEXT NOT NULL PRIMARY KEY, job_id TEXT NOT NULL, "
        "provider TEXT NOT NULL, pool_id TEXT NOT NULL, host_id TEXT NOT NULL, "
        "slot_id TEXT NOT NULL, binding_id TEXT NOT NULL, evidence_digest TEXT NOT NULL, "
        "valid_until INTEGER NOT NULL CHECK (valid_until > 0), "
        "policy_revision INTEGER NOT NULL CHECK (policy_revision >= 0), "
        "stop_generation INTEGER NOT NULL CHECK (stop_generation >= 0), "
        "state TEXT NOT NULL CHECK (state IN ('reserved','starting','expired','released')), "
        "terminal_ref TEXT, "
        "activation_challenge TEXT NOT NULL, "
        "challenge_issued_at INTEGER NOT NULL CHECK (challenge_issued_at >= 0), "
        "challenge_consumed INTEGER NOT NULL CHECK (challenge_consumed IN (0, 1)), "
        "activation_valid_until INTEGER CHECK (activation_valid_until IS NULL OR activation_valid_until > 0))"
    ),
}
_SCHEMA = {
    "lease_meta": _V1_SCHEMA["lease_meta"],
    "leases": (
        "CREATE TABLE leases (attempt_id TEXT NOT NULL PRIMARY KEY, job_id TEXT NOT NULL, "
        "provider TEXT NOT NULL, pool_id TEXT NOT NULL, host_id TEXT NOT NULL, "
        "slot_id TEXT NOT NULL, binding_id TEXT NOT NULL, evidence_digest TEXT NOT NULL, "
        "valid_until INTEGER NOT NULL CHECK (valid_until > 0), "
        "policy_revision INTEGER NOT NULL CHECK (policy_revision >= 0), "
        "stop_generation INTEGER NOT NULL CHECK (stop_generation >= 0), "
        "state TEXT NOT NULL CHECK (state IN ('reserved','starting','expired','released')), "
        "terminal_ref TEXT, "
        "activation_challenge TEXT NOT NULL, "
        "challenge_issued_at INTEGER NOT NULL CHECK (challenge_issued_at >= 0), "
        "challenge_consumed INTEGER NOT NULL CHECK (challenge_consumed IN (0, 1)), "
        "activation_valid_until INTEGER CHECK (activation_valid_until IS NULL OR activation_valid_until > 0), "
        "op_id TEXT)"
    ),
}
for name, cols in (
    ("idx_active_job", "job_id"),
    ("idx_active_pool", "provider, pool_id"),
    ("idx_active_host_slot", "host_id, slot_id"),
):
    idx_sql = f"CREATE UNIQUE INDEX {name} ON leases({cols}) WHERE state IN ('reserved','starting')"
    _V1_SCHEMA[name] = idx_sql
    _V2_SCHEMA[name] = idx_sql
    _SCHEMA[name] = idx_sql

# Version 4: attempt ids are minted by the authority. ``reserved`` turns 1 in the
# transaction that reserves the attempt, and is never cleared.
_V3_SCHEMA = dict(_SCHEMA)
_SCHEMA["minted_attempts"] = (
    "CREATE TABLE minted_attempts (attempt_id TEXT NOT NULL PRIMARY KEY, "
    "expires_at INTEGER NOT NULL, reserved INTEGER NOT NULL CHECK (reserved IN (0, 1)))"
)
_V4_SCHEMA = dict(_SCHEMA)
# Version 5: every deadline lives on the boot-time clock, beside the boot id it was
# measured in (item 6). A row exists for a minted attempt (its mint deadline), is
# replaced by the lease deadline at reserve, and gains the activation deadline at
# begin. A lease or mint WITHOUT a row, or with another boot's id, is not live.
_SCHEMA["attempt_clock"] = (
    "CREATE TABLE attempt_clock (attempt_id TEXT NOT NULL PRIMARY KEY, "
    "boot_id TEXT NOT NULL, deadline_ms INTEGER NOT NULL CHECK (deadline_ms >= 0), "
    "activation_deadline_ms INTEGER CHECK (activation_deadline_ms IS NULL OR activation_deadline_ms >= 0))"
)



class LeaseSchemaError(RuntimeError):
    """Raised when the lease database schema is missing, arbitrary, or corrupt."""


class LeaseIdentityError(RuntimeError):
    """The database SQLite actually opened is not the bound (dev, inode) identity."""


class StartRefused(RuntimeError):
    """The exact starting reservation no longer authorizes barrier release."""


class LeaseState(str, Enum):
    RESERVED = "reserved"
    STARTING = "starting"
    EXPIRED = "expired"
    RELEASED = "released"


class HoldCause(str, Enum):
    CONFLICT = "conflict"
    EXPIRED = "expired"
    STALE_FENCE = "stale_fence"
    EVIDENCE_MISMATCH = "evidence_mismatch"
    NOT_FOUND = "not_found"
    INVALID_STATE = "invalid_state"
    ROLLBACK_REJECTED = "rollback_rejected"
    TERMINAL_UNVERIFIED = "terminal_unverified"


@dataclass(frozen=True)
class Hold:
    cause: HoldCause
    detail: str = ""


@dataclass(frozen=True)
class FenceState:
    schema_version: int
    policy_revision: int
    stop_generation: int


@dataclass(frozen=True)
class LeaseRecord:
    attempt_id: str
    job_id: str
    provider: str
    pool_id: str
    host_id: str
    slot_id: str
    binding_id: str
    evidence_digest: str
    valid_until: int
    policy_revision: int
    stop_generation: int
    state: LeaseState
    terminal_ref: str | None = None
    activation_challenge: str | None = None
    challenge_issued_at: float | int = 0
    challenge_consumed: bool = False
    activation_valid_until: int | None = None


@dataclass(frozen=True)
class ReserveReceipt:
    ok: bool
    created: bool
    launch_granted: bool = False
    lease: LeaseRecord | None = None
    hold: Hold | None = None
    # A success's remaining lifetime in ms, computed by the authority from a clock
    # sample taken AFTER its final lease and fence reads (gate 8, item 4). A holder
    # measures it from before it sent the request.
    remaining_ms: int | None = None


@dataclass(frozen=True)
class AuthorityObservation:
    """A time the store's OWN boot-time clock produced (``LeaseStore.observe``). Only such an
    observation, issued by the same store, may stand in for the store's clock in an
    expiry (gate 8, item 10): a caller's clock never expires a reservation."""
    at: float
    issuer: object = field(repr=False, compare=False)
    # the boot the sample was taken in: a sample is never compared across boots
    boot_id: str = ""


@dataclass(frozen=True)
class BeginReceipt:
    ok: bool
    launch_granted: bool
    lease: LeaseRecord | None = None
    hold: Hold | None = None
    remaining_ms: int | None = None


@dataclass(frozen=True)
class ReleaseReceipt:
    ok: bool
    released: bool
    lease: LeaseRecord | None = None
    hold: Hold | None = None
    # True only when a remote authority ACKNOWLEDGED that its cancellation tombstone
    # for this attempt is committed (a later reserve of it is refused).
    cancelled: bool = False


@dataclass(frozen=True)
class AdvanceFenceReceipt:
    ok: bool
    fence: FenceState | None = None
    hold: Hold | None = None


def _req_str(val: object, name: str) -> str:
    if not isinstance(val, str) or not val or val != val.strip():
        raise ValueError(f"{name} must be a non-empty, unpadded string")
    return val


def _req_sha256(val: object, name: str = "evidence_digest") -> str:
    if not isinstance(val, str) or _SHA256_RE.fullmatch(val) is None:
        raise ValueError(f"{name} must be a canonical 64-char lowercase hex SHA256 digest")
    return val


def _req_int(val: object, name: str, *, min_val: int = 0, max_val: int = _SQLITE_MAX_INT) -> int:
    if not isinstance(val, int) or isinstance(val, bool) or val < min_val or val > max_val:
        raise ValueError(f"{name} must be an int in [{min_val}, {max_val}]")
    return val


def qualify_producer_code(
    producer_code: object,
    *,
    allowed: frozenset[str] = SUPPORTED_PRODUCER_CODES,
) -> str:
    """Qualify a caller-supplied producer_code against the enrolled producer set."""
    if type(producer_code) is not str or ":" in producer_code or producer_code not in allowed:
        raise ValueError("unsupported producer_code")
    return producer_code


def qualify_provider(
    provider: object,
    *,
    allowed: frozenset[str] = SUPPORTED_PROVIDERS,
) -> str:
    """Qualify a caller-supplied provider against the closed supported provider enum."""
    if type(provider) is not str or provider not in allowed:
        raise ValueError("unsupported provider")
    return provider


def qualify_attempt_id(val: object, name: str = "attempt_id") -> str:
    """Qualify an attempt_id against the system UUID minting format."""
    if type(val) is not str or _UUID_RE.fullmatch(val) is None:
        raise ValueError(f"invalid {name}")
    return val


def qualify_job_id(val: object, name: str = "job_id") -> str:
    """Qualify a job_id against the system SHA-256 digest minting format."""
    if type(val) is not str or _SHA256_RE.fullmatch(val) is None:
        raise ValueError(f"invalid {name}")
    return val


def _qualify_slug(val: object, name: str) -> str:
    if type(val) is not str or _SLUG_RE.fullmatch(val) is None:
        raise ValueError(f"invalid {name}")
    return val


def qualify_binding_id(
    val: object, name: str = "binding_id", *, allowed: frozenset[str] | None = None,
) -> str:
    """Qualify a binding_id against the enrolled config set (or slug format)."""
    out = _qualify_slug(val, name)
    if allowed is not None and out not in allowed:
        raise ValueError("unknown binding_id")
    return out


def qualify_pool_id(val: object, *, allowed: frozenset[str] | None = None) -> str:
    """Qualify a pool_id against the enrolled config set (or slug format)."""
    out = _qualify_slug(val, "pool_id")
    if allowed is not None and out not in allowed:
        raise ValueError("unknown pool_id")
    return out


def qualify_host_id(val: object, *, allowed: frozenset[str] | None = None) -> str:
    """Qualify a host_id against the enrolled config set (or slug format)."""
    out = _qualify_slug(val, "host_id")
    if allowed is not None and out not in allowed:
        raise ValueError("unknown host_id")
    return out


def qualify_slot_id(val: object, *, allowed: frozenset[str] | None = None) -> str:
    """Qualify a slot_id against the enrolled config set (or slug format)."""
    out = _qualify_slug(val, "slot_id")
    if allowed is not None and out not in allowed:
        raise ValueError("unknown slot_id")
    return out


_JOB_ID_FIELDS = (
    "attempt_id", "provider", "pool_id", "host_id", "slot_id", "binding_id",
    "evidence_digest", "valid_until", "policy_revision", "stop_generation",
    "producer_code", "producer_instance_id", "review_job_id",
)


def compute_job_id(fields: dict[str, Any]) -> str:
    """Recompute the canonical job_id SHA-256 digest from reserve request content."""
    payload = {key: fields[key] for key in _JOB_ID_FIELDS}
    raw = json.dumps(
        ["ygg-lease-job-v1", payload],
        sort_keys=True, separators=(",", ":"), allow_nan=False,
    ).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


LEASE_FIELD_QUALIFIERS = {
    "attempt_id": qualify_attempt_id,
    "job_id": qualify_job_id,
    "provider": qualify_provider,
    "pool_id": qualify_pool_id,
    "host_id": qualify_host_id,
    "slot_id": qualify_slot_id,
    "binding_id": qualify_binding_id,
    "evidence_digest": _req_sha256,
    "terminal_ref": _req_sha256,
    "valid_until": _req_int,
    "policy_revision": _req_int,
    "stop_generation": _req_int,
    "activation_valid_until": _req_int,
    "producer_code": qualify_producer_code,
    "expect_job_id": qualify_job_id,
    "expect_binding_id": qualify_binding_id,
    "review_job_id": qualify_job_id,
}


def validate_reservation_success(
    rec: LeaseRecord | None,
    *,
    policy_revision: int,
    stop_generation: int,
    expected: dict[str, object] | None = None,
    expired_detail: str = "deadline_reached",
) -> Hold | None:
    """Validate that a lease is a RESERVED reservation under the current fence. Its
    deadline is judged by the store's boot-time clock (item 6), never here."""
    if rec is None:
        return Hold(HoldCause.EXPIRED, expired_detail)
    if expected is not None and any(getattr(rec, k) != v for k, v in expected.items()):
        return Hold(HoldCause.CONFLICT, "contradictory_replay")
    if rec.state == LeaseState.EXPIRED:
        return Hold(HoldCause.EXPIRED, expired_detail)
    if rec.state == LeaseState.RELEASED:
        return Hold(HoldCause.INVALID_STATE, "already_released")
    if rec.state != LeaseState.RESERVED:
        return Hold(HoldCause.INVALID_STATE, f"state_{rec.state.value}")
    if (rec.policy_revision, rec.stop_generation) != (policy_revision, stop_generation):
        return Hold(HoldCause.STALE_FENCE, "fence_mismatch")
    return None


# --------------------------------------------------------------------------
# The typed write/read boundary.
#
# Every SQL statement this module runs is executed by exactly ONE of the sink and
# reader functions below, or by the constant transaction-control statements in
# ``LeaseStore._tx``. A sink or reader accepts only the small frozen value types
# defined here, asserts that at run time before it touches the connection, and
# takes every bound parameter from that value. Each type's constructor is the ONLY
# qualify / enrol / mint path for its fields: it runs the qualifier of every field
# unconditionally, so a raw caller string cannot reach a table, a row lookup or a
# reply without first passing it. (Store-derived values carry their provenance in
# the type: ``_CopiedLease`` only accepts a row SQLite returned from this database.)
# --------------------------------------------------------------------------

MINT_TTL_S = 300
_MAX_HEADER_INT = (1 << 31) - 1


def _require_type(value: object, *types: type) -> None:
    """The runtime half of the boundary: exactly one of the typed values."""
    if type(value) not in types:
        raise TypeError("typed lease value required")


_OP_STAMP_RE = re.compile(r"[A-Za-z0-9._:-]{1,128}")


def _qualify_op_id(val: object) -> str | None:
    """An operation stamp: None, or a bounded id (the authority stamps only the
    digest key of its caller's operation id)."""
    if val is None:
        return None
    if type(val) is not str or _OP_STAMP_RE.fullmatch(val) is None:
        raise ValueError("invalid op_id")
    return val


def _qualify_optional_producer_code(val: object) -> str | None:
    if val is None:
        return None
    return qualify_producer_code(val)


def qualify_producer_instance_id(val: object) -> str | None:
    """A producer instance is named only by its 64-hex instance digest (or not at all)."""
    if val is None:
        return None
    return _req_sha256(val, "producer_instance_id")


def _qualify_optional_sha256(val: object, name: str) -> str | None:
    if val is None:
        return None
    return _req_sha256(val, name)


def _qualify_optional_epoch(val: object, name: str) -> int | None:
    if val is None:
        return None
    return _req_int(val, name, min_val=1)


def _qualify_issued_at(val: object) -> float:
    if type(val) not in (int, float) or not math.isfinite(val) or not 0 <= val <= _SQLITE_MAX_INT:
        raise ValueError("invalid challenge_issued_at")
    return val


def _qualify_boot_id(val: object) -> str:
    if type(val) is not str or _BOOT_ID_RE.fullmatch(val) is None:
        raise ValueError("invalid boot id")
    return val


def _qualify_header_int(val: object, name: str) -> int:
    return _req_int(val, name, max_val=_MAX_HEADER_INT)


def _qualify_legacy_version(val: object) -> int:
    if type(val) is not int or val not in (1, 2):
        raise ValueError("invalid legacy schema version")
    return val


def _qualify_schema_names(val: object) -> tuple[str, ...]:
    if type(val) is not tuple or not val or any(name not in _SCHEMA for name in val):
        raise ValueError("unknown schema object")
    return val


def _require_job_binding(request: "_ReserveRequest") -> None:
    """The lease job id is the hash of EVERY declared reserve argument, including the
    review job it serves: a job id that does not hash them is refused."""
    expected = compute_job_id({key: getattr(request, key) for key in _JOB_ID_FIELDS})
    if not hmac.compare_digest(request.job_id, expected):
        raise ValueError("job_id_mismatch")


def lease_evidence_digest(evidence_digest: str, attempt_id: str, job_id: str) -> str:
    """The evidence digest a lease STORES and echoes (gate 8, item 11): computed by the
    store from the caller's admission digest, domain-separated and bound to the
    attempt and the job, so the persisted bytes are never the caller's own."""
    _req_sha256(evidence_digest, "evidence_digest")
    qualify_attempt_id(attempt_id)
    qualify_job_id(job_id)
    raw = json.dumps(["ygg-lease-evidence-v1", attempt_id, job_id, evidence_digest],
                     separators=(",", ":")).encode("ascii")
    return hashlib.sha256(raw).hexdigest()


def challenge_instance_tag(producer_code: str, producer_instance_id: str) -> str:
    """The producer-instance part of an activation challenge (gate 8, item 11): a
    digest the store computes from the enrolled producer code and the instance
    digest, never the caller's bytes. A begin binds the sealed evidence's instance
    by recomputing this tag; nothing else names the instance."""
    qualify_producer_code(producer_code)
    _req_sha256(producer_instance_id, "producer_instance_id")
    raw = json.dumps(["ygg-lease-instance-v1", producer_code, producer_instance_id],
                     separators=(",", ":")).encode("ascii")
    return hashlib.sha256(raw).hexdigest()


def lease_terminal_reference(terminal_digest: str, attempt_id: str, job_id: str,
                             binding_id: str) -> str:
    """The terminal reference a released lease STORES and echoes (gate 9, item 9):
    computed by the store from the controller's terminal digest, domain-separated and
    bound to the attempt, job and binding it was released under, so the persisted
    bytes are never the caller's own text. The controller recomputes it to compare."""
    _req_sha256(terminal_digest, "terminal_ref")
    qualify_attempt_id(attempt_id)
    qualify_job_id(job_id)
    qualify_binding_id(binding_id)
    raw = json.dumps(["ygg-lease-terminal-v1", attempt_id, job_id, binding_id, terminal_digest],
                     separators=(",", ":")).encode("ascii")
    return hashlib.sha256(raw).hexdigest()


class TerminalReference(str):
    """A released lease's stored terminal reference (the authority-derived text).

    It is that text and nothing else on the wire and on disk. In memory it also
    remembers the (attempt, job, binding) it was derived under, so a controller that
    holds its OWN terminal digest compares ``lease.terminal_ref == digest`` by
    recomputing the reference from that digest and comparing it with the stored one
    (constant time). Only a preimage of the stored reference compares equal."""

    __slots__ = ("_bound",)

    def __new__(cls, text: object, attempt_id: object, job_id: object, binding_id: object):
        _req_sha256(text, "terminal_ref")
        qualify_attempt_id(attempt_id)
        qualify_job_id(job_id)
        qualify_binding_id(binding_id)
        self = super().__new__(cls, text)
        self._bound = (attempt_id, job_id, binding_id)
        return self

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, str):
            return NotImplemented
        if hmac.compare_digest(str.__str__(self).encode("ascii"),
                               str.__str__(other).encode("utf-8", "replace")):
            return True
        if _SHA256_RE.fullmatch(str.__str__(other)) is None:
            return False
        derived = lease_terminal_reference(str.__str__(other), *self._bound)
        return hmac.compare_digest(str.__str__(self).encode("ascii"), derived.encode("ascii"))

    def __ne__(self, other: object) -> bool:
        result = self.__eq__(other)
        return result if result is NotImplemented else not result

    __hash__ = str.__hash__

    def __reduce__(self):
        return (TerminalReference, (str.__str__(self), *self._bound))


def _legacy_digest(kind: str, attempt_id: str, job_id: str, value: str) -> str:
    """The projection a pre-version-5 row's raw digest is replaced by at migration."""
    raw = json.dumps(["ygg-lease-legacy-" + kind + "-v1", attempt_id, job_id, value],
                     separators=(",", ":")).encode("ascii")
    return hashlib.sha256(raw).hexdigest()


def _project_legacy_row(row: "sqlite3.Row") -> tuple[str, str, str | None]:
    """(evidence_digest, activation_challenge, terminal_ref) of a row written by an
    older schema, with every field the CALLER once supplied replaced by an
    authority-derived value: the evidence digest, the producer instance named inside
    the challenge, and the terminal reference. Nothing raw survives the migration."""
    attempt, job = row["attempt_id"], row["job_id"]
    evidence = _legacy_digest("evidence", attempt, job, row["evidence_digest"])
    challenge = row["activation_challenge"]
    parts = challenge.split(":")
    if len(parts) == 3:
        parts[1] = _legacy_digest("instance", attempt, job, parts[1])
        challenge = ":".join(parts)
    terminal = row["terminal_ref"]
    if terminal is not None:
        terminal = lease_terminal_reference(terminal, attempt, job, row["binding_id"])
    return evidence, challenge, terminal


def _new_challenge(request: "_ReserveRequest") -> str:
    if request.producer_code is not None and request.producer_instance_id is not None:
        tag = challenge_instance_tag(request.producer_code, request.producer_instance_id)
        return f"{request.producer_code}:{tag}:{secrets.token_hex(16)}"
    if request.producer_code is not None:
        return f"{request.producer_code}:{secrets.token_hex(16)}"
    return secrets.token_hex(16)


@dataclass(frozen=True)
class _AttemptKey:
    """A qualified attempt id: the key of a lease row and of a minted attempt."""
    attempt_id: str

    def __post_init__(self) -> None:
        qualify_attempt_id(self.attempt_id)


@dataclass(frozen=True)
class _MintedAttempt:
    """A fresh attempt minted by THIS store: the constructor draws the id itself."""
    expires_at: int
    attempt_id: str = field(init=False)

    def __post_init__(self) -> None:
        _req_int(self.expires_at, "expires_at", min_val=1)
        object.__setattr__(self, "attempt_id", str(uuid.uuid4()))


@dataclass(frozen=True)
class _MintConsumption:
    """Mark one minted, unreserved attempt reserved (inside the reserving transaction)."""
    key: _AttemptKey

    def __post_init__(self) -> None:
        _require_type(self.key, _AttemptKey)


@dataclass(frozen=True)
class _MintSweep:
    """Forget minted attempts that expired unreserved (orphans of a crash or refusal):
    a mint is live only on its own boot's clock, below its deadline."""
    boot_id: str
    boot_ms: int

    def __post_init__(self) -> None:
        _qualify_boot_id(self.boot_id)
        _req_int(self.boot_ms, "boot_ms")


@dataclass(frozen=True)
class _ReserveRequest:
    """A fully qualified reservation request whose job id hashes all of it."""
    attempt_id: str
    job_id: str
    provider: str
    pool_id: str
    host_id: str
    slot_id: str
    binding_id: str
    evidence_digest: str
    valid_until: int
    policy_revision: int
    stop_generation: int
    review_job_id: str
    producer_code: str | None
    producer_instance_id: str | None
    op_id: str | None

    def __post_init__(self) -> None:
        qualify_attempt_id(self.attempt_id)
        qualify_job_id(self.job_id)
        qualify_provider(self.provider)
        qualify_pool_id(self.pool_id)
        qualify_host_id(self.host_id)
        qualify_slot_id(self.slot_id)
        qualify_binding_id(self.binding_id)
        _req_sha256(self.evidence_digest, "evidence_digest")
        _req_int(self.valid_until, "valid_until", min_val=1)
        _req_int(self.policy_revision, "policy_revision")
        _req_int(self.stop_generation, "stop_generation")
        qualify_job_id(self.review_job_id, "review_job_id")
        _qualify_optional_producer_code(self.producer_code)
        qualify_producer_instance_id(self.producer_instance_id)
        _qualify_op_id(self.op_id)
        _require_job_binding(self)

    @property
    def key(self) -> _AttemptKey:
        return _AttemptKey(self.attempt_id)


@dataclass(frozen=True)
class _NewLease:
    """The row a reservation inserts; its challenge is drawn by the constructor."""
    request: _ReserveRequest
    issued_at: float
    activation_challenge: str = field(init=False)
    evidence_digest: str = field(init=False)

    def __post_init__(self) -> None:
        _require_type(self.request, _ReserveRequest)
        _qualify_issued_at(self.issued_at)
        object.__setattr__(self, "activation_challenge", _new_challenge(self.request))
        object.__setattr__(self, "evidence_digest", lease_evidence_digest(
            self.request.evidence_digest, self.request.attempt_id, self.request.job_id))


@dataclass(frozen=True)
class _ExpireLease:
    key: _AttemptKey
    boot_id: str
    boot_ms: int
    op_id: str | None

    def __post_init__(self) -> None:
        _require_type(self.key, _AttemptKey)
        _qualify_boot_id(self.boot_id)
        _req_int(self.boot_ms, "boot_ms")
        _qualify_op_id(self.op_id)


@dataclass(frozen=True)
class _SweepExpired:
    boot_id: str
    boot_ms: int

    def __post_init__(self) -> None:
        _qualify_boot_id(self.boot_id)
        _req_int(self.boot_ms, "boot_ms")


@dataclass(frozen=True)
class _StartLease:
    key: _AttemptKey
    activation_valid_until: int | None
    op_id: str | None

    def __post_init__(self) -> None:
        _require_type(self.key, _AttemptKey)
        _qualify_optional_epoch(self.activation_valid_until, "activation_valid_until")
        _qualify_op_id(self.op_id)


@dataclass(frozen=True)
class _ReleaseLease:
    key: _AttemptKey
    terminal_ref: str | None
    op_id: str | None

    def __post_init__(self) -> None:
        _require_type(self.key, _AttemptKey)
        _qualify_optional_sha256(self.terminal_ref, "terminal_ref")
        _qualify_op_id(self.op_id)


@dataclass(frozen=True)
class _CopiedLease:
    """A row copied by a schema migration: its values are the store's own."""
    row: sqlite3.Row
    from_version: int
    now: int
    tail: tuple = field(init=False)

    def __post_init__(self) -> None:
        _require_type(self.row, sqlite3.Row)
        _qualify_legacy_version(self.from_version)
        _req_int(self.now, "now")
        if self.from_version == 1:
            tail = (secrets.token_hex(16), self.now, 1 if self.row["state"] == "starting" else 0, None)
        else:
            tail = (self.row["activation_challenge"], self.row["challenge_issued_at"],
                    self.row["challenge_consumed"], self.row["activation_valid_until"])
        object.__setattr__(self, "tail", tail)


@dataclass(frozen=True)
class _ProjectedLease:
    """A pre-version-5 row rewritten at migration: every field the caller once
    supplied is replaced by an authority-derived value (item 9)."""
    row: sqlite3.Row
    evidence_digest: str = field(init=False)
    activation_challenge: str = field(init=False)
    terminal_ref: str | None = field(init=False)

    def __post_init__(self) -> None:
        _require_type(self.row, sqlite3.Row)
        evidence, challenge, terminal = _project_legacy_row(self.row)
        object.__setattr__(self, "evidence_digest", evidence)
        object.__setattr__(self, "activation_challenge", challenge)
        object.__setattr__(self, "terminal_ref", terminal)


@dataclass(frozen=True)
class _ClockSet:
    """The boot-clock deadline of a minted or reserved attempt, with its boot id."""
    key: _AttemptKey
    boot_id: str
    deadline_ms: int

    def __post_init__(self) -> None:
        _require_type(self.key, _AttemptKey)
        _qualify_boot_id(self.boot_id)
        _req_int(self.deadline_ms, "deadline_ms")


@dataclass(frozen=True)
class _ClockActivation:
    """The activation deadline of a started attempt, on the same boot clock."""
    key: _AttemptKey
    deadline_ms: int

    def __post_init__(self) -> None:
        _require_type(self.key, _AttemptKey)
        _req_int(self.deadline_ms, "deadline_ms")


@dataclass(frozen=True)
class _ClockSweep:
    """Forget the deadlines of attempts that no longer exist anywhere."""


@dataclass(frozen=True)
class _MetaInit:
    policy_revision: int
    stop_generation: int

    def __post_init__(self) -> None:
        _req_int(self.policy_revision, "policy_revision")
        _req_int(self.stop_generation, "stop_generation")


@dataclass(frozen=True)
class _MetaFence:
    policy_revision: int
    stop_generation: int

    def __post_init__(self) -> None:
        _req_int(self.policy_revision, "policy_revision")
        _req_int(self.stop_generation, "stop_generation")


@dataclass(frozen=True)
class _MetaCurrentVersion:
    """Stamp the current schema version after a completed migration."""


@dataclass(frozen=True)
class _SchemaCreate:
    names: tuple

    def __post_init__(self) -> None:
        _qualify_schema_names(self.names)


@dataclass(frozen=True)
class _SchemaDropLeases:
    """Drop the leases table during a migration (its rows were read first)."""


@dataclass(frozen=True)
class _HeaderToken:
    application_id: int
    user_version: int

    def __post_init__(self) -> None:
        _qualify_header_int(self.application_id, "application_id")
        _qualify_header_int(self.user_version, "user_version")


@dataclass(frozen=True)
class _OpStampQuery:
    op_id: str

    def __post_init__(self) -> None:
        _req_str(self.op_id, "op_id")


@dataclass(frozen=True)
class _StampedRows:
    """Every lease row that carries an operation stamp."""


@dataclass(frozen=True)
class _ActiveRows:
    """Every live (reserved or starting) lease row."""


@dataclass(frozen=True)
class _AllRows:
    """Every lease row (a migration projects them all)."""


@dataclass(frozen=True)
class _LegacyLeaseRows:
    from_version: int

    def __post_init__(self) -> None:
        _qualify_legacy_version(self.from_version)


# -- sinks: the only writers -----------------------------------------------

def _sink_leases(conn: sqlite3.Connection, change: object) -> sqlite3.Cursor:
    """The ONE writer of the ``leases`` table."""
    _require_type(change, _NewLease, _ExpireLease, _SweepExpired, _StartLease,
                  _ReleaseLease, _CopiedLease, _ProjectedLease)
    if type(change) is _NewLease:
        return conn.execute(
            "INSERT INTO leases VALUES (?,?,?,?,?,?,?,?,?,?,?,'reserved',NULL,?,?,0,NULL,?)",
            (change.request.attempt_id, change.request.job_id, change.request.provider,
             change.request.pool_id, change.request.host_id, change.request.slot_id,
             change.request.binding_id, change.evidence_digest,
             change.request.valid_until, change.request.policy_revision,
             change.request.stop_generation, change.activation_challenge, change.issued_at,
             change.request.op_id))
    if type(change) is _ExpireLease:
        # a reservation is live only on its recorded boot, below its boot deadline
        return conn.execute(
            "UPDATE leases SET state = 'expired', op_id = ? WHERE attempt_id = ? "
            "AND state = 'reserved' AND attempt_id NOT IN (SELECT attempt_id FROM attempt_clock "
            "WHERE boot_id = ? AND deadline_ms > ?)",
            (change.op_id, change.key.attempt_id, change.boot_id, change.boot_ms))
    if type(change) is _SweepExpired:
        return conn.execute(
            "UPDATE leases SET state = 'expired', op_id = NULL "
            "WHERE state = 'reserved' AND attempt_id NOT IN (SELECT attempt_id FROM attempt_clock "
            "WHERE boot_id = ? AND deadline_ms > ?)", (change.boot_id, change.boot_ms))
    if type(change) is _StartLease:
        return conn.execute(
            "UPDATE leases SET state = 'starting', challenge_consumed = 1, "
            "activation_valid_until = ?, op_id = ? "
            "WHERE attempt_id = ? AND state = 'reserved' AND challenge_consumed = 0",
            (change.activation_valid_until, change.op_id, change.key.attempt_id))
    if type(change) is _ReleaseLease:
        return conn.execute(
            "UPDATE leases SET state = 'released', terminal_ref = ?, op_id = ? "
            "WHERE attempt_id = ?",
            (change.terminal_ref, change.op_id, change.key.attempt_id))
    if type(change) is _ProjectedLease:
        return conn.execute(
            "UPDATE leases SET evidence_digest = ?, activation_challenge = ?, terminal_ref = ? "
            "WHERE attempt_id = ?",
            (change.evidence_digest, change.activation_challenge, change.terminal_ref,
             change.row["attempt_id"]))
    # A migrated row carries no operation stamp: no ledger operation wrote it.
    return conn.execute(
        "INSERT INTO leases VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,NULL)",
        (change.row["attempt_id"], change.row["job_id"], change.row["provider"],
         change.row["pool_id"], change.row["host_id"], change.row["slot_id"],
         change.row["binding_id"], change.row["evidence_digest"], change.row["valid_until"],
         change.row["policy_revision"], change.row["stop_generation"], change.row["state"],
         change.row["terminal_ref"], *change.tail))


def _sink_minted(conn: sqlite3.Connection, change: object) -> sqlite3.Cursor:
    """The ONE writer of the ``minted_attempts`` table."""
    _require_type(change, _MintedAttempt, _MintConsumption, _MintSweep)
    if type(change) is _MintedAttempt:
        return conn.execute("INSERT INTO minted_attempts VALUES (?, ?, 0)",
                            (change.attempt_id, change.expires_at))
    if type(change) is _MintConsumption:
        return conn.execute("UPDATE minted_attempts SET reserved = 1 "
                            "WHERE attempt_id = ? AND reserved = 0", (change.key.attempt_id,))
    return conn.execute(
        "DELETE FROM minted_attempts WHERE reserved = 0 AND attempt_id NOT IN "
        "(SELECT attempt_id FROM attempt_clock WHERE boot_id = ? AND deadline_ms > ?)",
        (change.boot_id, change.boot_ms))


def _sink_clock(conn: sqlite3.Connection, change: object) -> sqlite3.Cursor:
    """The ONE writer of the ``attempt_clock`` table."""
    _require_type(change, _ClockSet, _ClockActivation, _ClockSweep)
    if type(change) is _ClockSet:
        return conn.execute("INSERT OR REPLACE INTO attempt_clock VALUES (?, ?, ?, NULL)",
                            (change.key.attempt_id, change.boot_id, change.deadline_ms))
    if type(change) is _ClockActivation:
        return conn.execute("UPDATE attempt_clock SET activation_deadline_ms = ? "
                            "WHERE attempt_id = ?", (change.deadline_ms, change.key.attempt_id))
    return conn.execute(
        "DELETE FROM attempt_clock WHERE attempt_id NOT IN (SELECT attempt_id FROM minted_attempts) "
        "AND attempt_id NOT IN (SELECT attempt_id FROM leases)")


def _sink_meta(conn: sqlite3.Connection, change: object) -> sqlite3.Cursor:
    """The ONE writer of the ``lease_meta`` table."""
    _require_type(change, _MetaInit, _MetaFence, _MetaCurrentVersion)
    if type(change) is _MetaInit:
        return conn.execute("INSERT INTO lease_meta VALUES (1, ?, ?, ?)",
                            (SCHEMA_VERSION, change.policy_revision, change.stop_generation))
    if type(change) is _MetaFence:
        return conn.execute(
            "UPDATE lease_meta SET policy_revision = ?, stop_generation = ? WHERE id = 1",
            (change.policy_revision, change.stop_generation))
    return conn.execute("UPDATE lease_meta SET schema_version = ? WHERE id = 1",
                        (SCHEMA_VERSION,))


def _sink_schema(conn: sqlite3.Connection, change: object) -> None:
    """The ONE writer of the schema (exact DDL from ``_SCHEMA`` only)."""
    _require_type(change, _SchemaCreate, _SchemaDropLeases)
    if type(change) is _SchemaDropLeases:
        conn.execute("DROP TABLE leases")
        return
    for name in change.names:
        conn.execute(_SCHEMA[name])


def _sink_header(conn: sqlite3.Connection, change: object) -> None:
    """The ONE writer of the database header token (PRAGMA takes no bound values)."""
    _require_type(change, _HeaderToken)
    conn.execute(f"PRAGMA application_id = {change.application_id:d}")
    conn.execute(f"PRAGMA user_version = {change.user_version:d}")


# -- readers: the only queries -----------------------------------------------

def _read_leases(conn: sqlite3.Connection, query: object):
    """The ONE reader of the ``leases`` table."""
    _require_type(query, _AttemptKey, _ReserveRequest, _OpStampQuery, _StampedRows,
                  _ActiveRows, _AllRows, _LegacyLeaseRows)
    if type(query) is _AttemptKey:
        return conn.execute("SELECT * FROM leases WHERE attempt_id = ?",
                            (query.attempt_id,)).fetchone()
    if type(query) is _ReserveRequest:
        # a live reservation of the same job, pool or host slot
        return conn.execute(
            "SELECT 1 FROM leases WHERE state IN ('reserved','starting') "
            "AND (job_id = ? OR (provider = ? AND pool_id = ?) OR (host_id = ? AND slot_id = ?)) LIMIT 1",
            (query.job_id, query.provider, query.pool_id, query.host_id, query.slot_id),
        ).fetchone()
    if type(query) is _OpStampQuery:
        return conn.execute("SELECT attempt_id FROM leases WHERE op_id = ?",
                            (query.op_id,)).fetchone()
    if type(query) is _StampedRows:
        return conn.execute("SELECT attempt_id, op_id FROM leases "
                            "WHERE op_id IS NOT NULL").fetchall()
    if type(query) is _ActiveRows:
        return conn.execute("SELECT * FROM leases WHERE state IN ('reserved','starting') "
                            "ORDER BY attempt_id").fetchall()
    if type(query) is _AllRows:
        return conn.execute("SELECT * FROM leases ORDER BY attempt_id").fetchall()
    if query.from_version == 1:
        return conn.execute(
            "SELECT attempt_id, job_id, provider, pool_id, host_id, slot_id, binding_id, "
            "evidence_digest, valid_until, policy_revision, stop_generation, state, terminal_ref, "
            "NULL AS activation_challenge, NULL AS challenge_issued_at, "
            "NULL AS challenge_consumed, NULL AS activation_valid_until "
            "FROM leases").fetchall()
    return conn.execute(
        "SELECT attempt_id, job_id, provider, pool_id, host_id, slot_id, binding_id, "
        "evidence_digest, valid_until, policy_revision, stop_generation, state, terminal_ref, "
        "activation_challenge, challenge_issued_at, challenge_consumed, "
        "activation_valid_until FROM leases").fetchall()


def _read_minted(conn: sqlite3.Connection, query: object):
    """The ONE reader of the ``minted_attempts`` table."""
    _require_type(query, _AttemptKey)
    return conn.execute("SELECT expires_at, reserved FROM minted_attempts WHERE attempt_id = ?",
                        (query.attempt_id,)).fetchone()


def _read_clock(conn: sqlite3.Connection, query: object):
    """The ONE reader of the ``attempt_clock`` table."""
    _require_type(query, _AttemptKey)
    return conn.execute(
        "SELECT boot_id, deadline_ms, activation_deadline_ms FROM attempt_clock "
        "WHERE attempt_id = ?", (query.attempt_id,)).fetchone()


def _read_meta_rows(conn: sqlite3.Connection) -> list:
    return conn.execute(
        "SELECT id, schema_version, policy_revision, stop_generation FROM lease_meta"
    ).fetchall()


def _read_schema(conn: sqlite3.Connection) -> dict:
    return dict(conn.execute("SELECT name, sql FROM sqlite_schema WHERE sql IS NOT NULL"))


def _schema_is_empty(conn: sqlite3.Connection) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_schema LIMIT 1").fetchone() is None


def _read_header(conn: sqlite3.Connection) -> tuple[int, int]:
    return (conn.execute("PRAGMA application_id").fetchone()[0],
            conn.execute("PRAGMA user_version").fetchone()[0])


def read_header_token_in(conn: sqlite3.Connection) -> str:
    """The incarnation token of the database THIS transaction is reading."""
    app, ver = _read_header(conn)
    return f"{app}:{ver}"


# The functions allowed to execute SQL, by role (read by the completeness test).
SQL_SINKS = ("_sink_leases", "_sink_minted", "_sink_clock", "_sink_meta", "_sink_schema",
             "_sink_header")
SQL_READERS = ("_read_leases", "_read_minted", "_read_clock", "_read_meta_rows", "_read_schema",
               "_schema_is_empty", "_read_header")


def _valid_meta(r, version: int) -> bool:
    return not (
        r["id"] != 1
        or r["schema_version"] != version
        or not isinstance(r["policy_revision"], int)
        or isinstance(r["policy_revision"], bool)
        or not (0 <= r["policy_revision"] <= _SQLITE_MAX_INT)
        or not isinstance(r["stop_generation"], int)
        or isinstance(r["stop_generation"], bool)
        or not (0 <= r["stop_generation"] <= _SQLITE_MAX_INT)
    )


# The two fixed expiry details an acknowledgement may carry.
_ACK_EXPIRED = {
    "deadline_crossed_before_ack": Hold(HoldCause.EXPIRED, "deadline_crossed_before_ack"),
    "deadline_reached": Hold(HoldCause.EXPIRED, "deadline_reached"),
}


class LeaseStore:
    """SQLite-backed single-authority lease arbiter."""

    # Reservations are committed synchronously inside the reserving process: once
    # that process is gone, a lease row that is absent can never appear later for its
    # attempt (no request can still be in flight), so an absent row is final.
    reservations_in_process = True

    def __init__(
        self, path: str | Path, *, clock: Callable[[], float] = time.time,
        terminal_verifier: Callable[[LeaseRecord, str], bool] | None = None,
        pin_authority: bool = False,
        bound_identity: tuple[int, int] | None = None,
        boot_clock: Callable[[], float] | None = None,
        boot_id: Callable[[], str] | None = None,
        tx_gate: Callable[[sqlite3.Connection], None] | None = None,
    ) -> None:
        """``clock`` is the WALL clock: it stamps a challenge and converts a
        caller-chosen epoch deadline into a lifetime, and decides no expiry.
        ``boot_clock`` / ``boot_id`` are the lifetime clock and the id of the boot it
        counts in (defaults: the suspend-inclusive clock and the kernel boot id). A
        store whose ``clock`` was injected and which names no ``boot_clock`` uses that
        one clock for both, under a fixed boot id: the injected clock then stands for
        the whole host. ``tx_gate`` runs inside EVERY transaction, first."""
        self._path = Path(path)
        self._authority_path = self._path.resolve() if pin_authority else None
        self._bound_identity = None
        if bound_identity is not None:
            self.bind_identity(bound_identity)
        self._clock = clock
        self._terminal_verifier = terminal_verifier
        self._tx_gate = tx_gate
        if boot_clock is None:
            boot_clock = suspend_inclusive_seconds if clock is time.time else clock
        if boot_id is None:
            boot_id = read_boot_id if boot_clock is suspend_inclusive_seconds else (
                lambda: "injected-clock")
        self._boot_clock = boot_clock
        self._boot_id = boot_id
        # the issuer identity of this store's own clock observations (item 10)
        self._observer = object()

    @property
    def clock_is_wall(self) -> bool:
        return self._clock is time.time

    @property
    def lifetime_clock_is_boot(self) -> bool:
        """True when every deadline of this store is judged on the host's
        suspend-inclusive clock under its kernel boot id (item 6)."""
        return self._boot_clock is suspend_inclusive_seconds and self._boot_id is read_boot_id

    def _boot_sample(self) -> tuple[str, int]:
        """(boot id, boot-clock milliseconds) taken together."""
        return self._sample()[1:]

    def _sample(self) -> tuple[float, str, int]:
        """(wall seconds, boot id, boot-clock milliseconds). When one injected clock
        stands for the whole host it is read ONCE; otherwise the wall and the boot
        clocks are read separately and never mixed."""
        wall = self._now_precise()
        if self._boot_clock is self._clock:
            boot = wall
        else:
            boot = self._boot_clock()
            if isinstance(boot, bool) or not isinstance(boot, (int, float)):
                raise ValueError("clock must return finite non-negative numeric seconds")
            if not math.isfinite(boot) or boot < 0 or boot > _SQLITE_MAX_INT / 1000:
                raise ValueError("boot clock out of range")
        return wall, _qualify_boot_id(self._boot_id()), int(float(boot) * 1000)

    @staticmethod
    def _clock_remaining_ms(row, boot_id: str, boot_ms: int, *, activation: bool) -> int | None:
        """Milliseconds a recorded deadline still has on THIS boot, or None when the
        attempt has no deadline for this boot (not live): another boot id, or none."""
        if row is None or row["boot_id"] != boot_id:
            return None
        deadline = row["deadline_ms"]
        if activation and row["activation_deadline_ms"] is not None:
            deadline = min(deadline, row["activation_deadline_ms"])
        return deadline - boot_ms

    @property
    def authority_path(self) -> Path | None:
        """The fixed local store path for explicitly managed callers."""
        return self._authority_path

    def _now_precise(self) -> float:
        now = self._clock()
        if isinstance(now, bool) or not isinstance(now, (int, float)):
            raise ValueError("clock must return finite non-negative numeric seconds")
        ts = float(now)
        if not math.isfinite(ts) or ts < 0 or ts > _SQLITE_MAX_INT:
            raise ValueError("clock epoch out of SQLite 64-bit range")
        return ts

    @property
    def bound_identity(self) -> tuple[int, int] | None:
        """The ``(st_dev, st_ino)`` every SQLite open must resolve to, or None."""
        return self._bound_identity

    def bind_identity(self, identity: tuple[int, int]) -> None:
        """Bind this store to one database file identity. Every later open is
        checked against the descriptor SQLite actually opened (not the path)."""
        if (not isinstance(identity, tuple) or len(identity) != 2
                or any(type(v) is not int or v < 0 for v in identity)):
            raise ValueError("identity must be a (dev, inode) pair of non-negative ints")
        self._bound_identity = identity

    def _verify_opened_identity(self, path: Path) -> None:
        """Fail closed unless a descriptor this process holds for ``path`` has the
        bound identity. Linux only (``/proc/self/fd``); unknowable means refuse."""
        expected = self._bound_identity
        if expected is None:
            return
        target = str(path)
        found = False
        try:
            names = os.listdir("/proc/self/fd")
        except OSError:
            raise LeaseIdentityError("descriptor table unavailable") from None
        for name in names:
            try:
                if os.readlink(f"/proc/self/fd/{name}") != target:
                    continue
                st = os.fstat(int(name))
            except (OSError, ValueError):
                continue
            found = True
            if (st.st_dev, st.st_ino) != expected:
                raise LeaseIdentityError("opened database is not the bound identity")
        if not found:
            raise LeaseIdentityError("opened database descriptor not observable")

    def _now(self) -> int:
        now = self._clock()
        if isinstance(now, bool) or not isinstance(now, (int, float)):
            raise ValueError("clock must return finite non-negative numeric seconds")
        if isinstance(now, float):
            if not math.isfinite(now) or now < 0:
                raise ValueError("clock must return finite non-negative numeric seconds")
            ts = int(now)
        else:
            ts = now
        if ts < 0 or ts > _SQLITE_MAX_INT:
            raise ValueError("clock epoch out of SQLite 64-bit range")
        return ts

    @contextmanager
    def _tx(self, *, immediate: bool, create: bool = False) -> Iterator[sqlite3.Connection]:
        mode = "rwc" if create else "rw"
        path = self._authority_path if self._authority_path is not None else self._path.resolve()
        uri = f"{path.as_uri()}?mode={mode}"
        conn = sqlite3.connect(uri, uri=True, timeout=10.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        try:
            self._verify_opened_identity(path)
            conn.execute("PRAGMA trusted_schema = OFF")
            conn.execute("PRAGMA synchronous = FULL")
            conn.execute("PRAGMA busy_timeout = 10000")
            conn.execute("BEGIN IMMEDIATE" if immediate else "BEGIN")
            if self._tx_gate is not None:
                # the one place a caller verifies the database incarnation: INSIDE
                # the transaction whose reads or writes become the reply (item 5)
                self._tx_gate(conn)
            yield conn
            conn.execute("COMMIT")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def _read_meta(self, conn: sqlite3.Connection) -> FenceState:
        if _read_schema(conn) != _SCHEMA:
            raise LeaseSchemaError("uninitialized or unexpected schema")
        rows = _read_meta_rows(conn)
        if len(rows) != 1 or not _valid_meta(rows[0], SCHEMA_VERSION):
            raise LeaseSchemaError("corrupt lease_meta table")
        r = rows[0]
        return FenceState(r["schema_version"], r["policy_revision"], r["stop_generation"])

    def _row_to_lease(self, r: sqlite3.Row) -> LeaseRecord:
        return LeaseRecord(
            attempt_id=r["attempt_id"], job_id=r["job_id"], provider=r["provider"],
            pool_id=r["pool_id"], host_id=r["host_id"], slot_id=r["slot_id"],
            binding_id=r["binding_id"], evidence_digest=r["evidence_digest"],
            valid_until=r["valid_until"], policy_revision=r["policy_revision"],
            stop_generation=r["stop_generation"], state=LeaseState(r["state"]),
            terminal_ref=(None if r["terminal_ref"] is None else TerminalReference(
                r["terminal_ref"], r["attempt_id"], r["job_id"], r["binding_id"])),
            activation_challenge=r["activation_challenge"],
            challenge_issued_at=r["challenge_issued_at"],
            challenge_consumed=bool(r["challenge_consumed"]),
            activation_valid_until=r["activation_valid_until"],
        )

    def _lease_at(self, conn: sqlite3.Connection, key: _AttemptKey) -> LeaseRecord | None:
        row = _read_leases(conn, key)
        return self._row_to_lease(row) if row else None

    def _migrate_to_current(self, conn: sqlite3.Connection, from_version: int) -> None:
        rows = _read_meta_rows(conn)
        if len(rows) != 1 or not _valid_meta(rows[0], from_version):
            raise LeaseSchemaError("corrupt lease_meta table")
        if from_version in (1, 2):
            existing_rows = _read_leases(conn, _LegacyLeaseRows(from_version))
            _sink_schema(conn, _SchemaDropLeases())
            _sink_schema(conn, _SchemaCreate(("leases",)))
            now = self._now()
            for lr in existing_rows:
                _sink_leases(conn, _CopiedLease(lr, from_version, now))
            _sink_schema(conn, _SchemaCreate(("idx_active_job", "idx_active_pool",
                                              "idx_active_host_slot")))
        # Version 4 adds the authority's minted attempts. A lease row that already
        # exists has no minted attempt, so no older attempt id can ever be reserved
        # again through it.
        if from_version <= 3:
            _sink_schema(conn, _SchemaCreate(("minted_attempts",)))
        # Version 5 (gate 9): deadlines move to the boot clock, and no field a caller
        # once supplied survives. A row written before this version has no boot
        # deadline, so a reservation of it is never live (it expires at the next
        # sweep) and a starting one never passes the start guard; every row is
        # PROJECTED in this same transaction, so a read of a version-5 database can
        # never return a raw legacy evidence digest, producer instance or terminal
        # reference (item 9).
        _sink_schema(conn, _SchemaCreate(("attempt_clock",)))
        for legacy in _read_leases(conn, _AllRows()):
            _sink_leases(conn, _ProjectedLease(legacy))
        _sink_meta(conn, _MetaCurrentVersion())

    def _migrate_if_needed(self, conn: sqlite3.Connection) -> None:
        actual = _read_schema(conn)
        if actual == _V1_SCHEMA:
            self._migrate_to_current(conn, 1)
        elif actual == _V2_SCHEMA:
            self._migrate_to_current(conn, 2)
        elif actual == _V3_SCHEMA:
            self._migrate_to_current(conn, 3)
        elif actual == _V4_SCHEMA:
            self._migrate_to_current(conn, 4)

    def initialize(self, policy_revision: int, stop_generation: int) -> FenceState:
        meta = _MetaInit(policy_revision, stop_generation)
        with self._tx(immediate=True, create=True) as conn:
            if _schema_is_empty(conn):
                _sink_schema(conn, _SchemaCreate(tuple(_SCHEMA)))
                _sink_meta(conn, meta)
                return FenceState(SCHEMA_VERSION, meta.policy_revision, meta.stop_generation)
            self._migrate_if_needed(conn)
            return self._read_meta(conn)

    def upgrade(self) -> None:
        """Migrate an EXISTING store written by an older version to the current schema.
        Never creates a database or a schema: an uninitialized or unknown store is left
        exactly as it is (every operation then refuses it)."""
        with self._tx(immediate=False) as conn:
            current = _read_schema(conn) == _SCHEMA
        if not current:
            with self._tx(immediate=True) as conn:
                self._migrate_if_needed(conn)

    # -- authority minting -----------------------------------------------------

    def mint_attempt(self) -> str:
        """Mint a fresh, single-use attempt id that expires unreserved after
        ``MINT_TTL_S`` seconds. ``reserve`` accepts only an id minted here."""
        return self._mint().attempt_id

    def _mint(self) -> _MintedAttempt:
        with self._tx(immediate=True) as conn:
            self._read_meta(conn)
            boot_id, boot_ms = self._boot_sample()
            _sink_minted(conn, _MintSweep(boot_id, boot_ms))
            _sink_clock(conn, _ClockSweep())
            # expires_at is the mint deadline in boot-clock SECONDS, kept for display;
            # the deadline that is enforced is the attempt_clock row (boot id included)
            minted = _MintedAttempt(boot_ms // 1000 + MINT_TTL_S)
            _sink_minted(conn, minted)
            _sink_clock(conn, _ClockSet(_AttemptKey(minted.attempt_id), boot_id,
                                        boot_ms + MINT_TTL_S * 1000))
        return minted

    # -- database header token (the authority's ledger binding) ------------------

    def read_header_token(self) -> str:
        """The incarnation token in the database header. Readable on the current
        schema AND on every older known schema, because the authority verifies the
        incarnation BEFORE it migrates anything (gate 8, item 7)."""
        with self._tx(immediate=False) as conn:
            if _read_schema(conn) not in (_SCHEMA, _V4_SCHEMA, _V3_SCHEMA, _V2_SCHEMA, _V1_SCHEMA):
                raise LeaseSchemaError("uninitialized or unexpected schema")
            return read_header_token_in(conn)

    def write_header_token(self, application_id: int, user_version: int) -> None:
        token = _HeaderToken(application_id, user_version)
        with self._tx(immediate=True) as conn:
            self._read_meta(conn)
            _sink_header(conn, token)

    def get_metadata(self) -> FenceState:
        with self._tx(immediate=False) as conn:
            return self._read_meta(conn)

    def get_lease(self, attempt_id: str) -> LeaseRecord | None:
        key = _AttemptKey(attempt_id)
        with self._tx(immediate=False) as conn:
            self._read_meta(conn)
            return self._lease_at(conn, key)

    def active_leases(self) -> list[LeaseRecord]:
        """Every live (reserved or starting) lease, for an enrollment upgrade."""
        with self._tx(immediate=False) as conn:
            self._read_meta(conn)
            return [self._row_to_lease(r) for r in _read_leases(conn, _ActiveRows())]

    # -- the store's own clock (gate 8, items 4 and 10) --------------------------

    def observe(self) -> AuthorityObservation:
        """One sample of THIS store's boot-time clock, usable as expiry evidence by
        this store (never across boots: the sample names its boot)."""
        boot_id, boot_ms = self._boot_sample()
        return AuthorityObservation(boot_ms / 1000.0, self._observer, boot_id)

    def reservation_ack(self, attempt_id: str, *, created: bool, op_id: str | None = None,
                        expired_detail: str = "deadline_crossed_before_ack") -> ReserveReceipt:
        """The acknowledgement of a reservation, for every reply path (fresh, cached,
        recovered, and the store's own). The lease and the fence are read together in
        ONE transaction; the clock is sampled AFTER those reads, and the remaining
        lifetime is computed from that sample. A lease past its deadline is expired
        with this store's own observation."""
        key = _AttemptKey(attempt_id)
        if expired_detail not in _ACK_EXPIRED:
            raise ValueError("unknown acknowledgement detail")
        with self._tx(immediate=False) as conn:
            fence = self._read_meta(conn)
            rec = self._lease_at(conn, key)
            clock = _read_clock(conn, key)
        observed = self.observe()                   # strictly after the reads
        hold = validate_reservation_success(
            rec, policy_revision=fence.policy_revision,
            stop_generation=fence.stop_generation, expired_detail=expired_detail)
        remaining_ms = None
        if hold is None:
            remaining_ms = self._clock_remaining_ms(
                clock, observed.boot_id, int(observed.at * 1000), activation=False)
            if remaining_ms is None or remaining_ms <= 0:
                hold = _ACK_EXPIRED[expired_detail]
        if hold is not None:
            if hold.cause == HoldCause.EXPIRED and rec is not None and rec.state == LeaseState.RESERVED:
                rec = self.expire_if_due(attempt_id, observation=observed, op_id=op_id)
            return ReserveReceipt(False, created, False, rec, hold)
        return ReserveReceipt(True, created, False, rec, remaining_ms=remaining_ms)

    def attempt_for_op(self, op_id: str) -> str | None:
        """The attempt whose lease row the operation ``op_id`` last stamped, or None."""
        query = _OpStampQuery(op_id)
        with self._tx(immediate=False) as conn:
            self._read_meta(conn)
            row = _read_leases(conn, query)
            return None if row is None else row["attempt_id"]

    def attempt_for_op_key(self, key: str, keyfn) -> str | None:
        """The attempt whose row carries an op stamp with ``keyfn(stamp) == key``
        (the authority ledger keeps only a digest of an op id)."""
        with self._tx(immediate=False) as conn:
            self._read_meta(conn)
            for row in _read_leases(conn, _StampedRows()):
                if keyfn(row["op_id"]) == keyfn(key):
                    return row["attempt_id"]
        return None

    def get_op_id(self, attempt_id: str) -> str | None:
        """The operation id stamped on the lease row by the mutation that last wrote
        it (None when the last writer stamped none, e.g. a direct store call or a lazy
        expiry). Not part of ``LeaseRecord``: the stamp is evidence about the WRITER."""
        key = _AttemptKey(attempt_id)
        with self._tx(immediate=False) as conn:
            self._read_meta(conn)
            row = _read_leases(conn, key)
            return None if row is None else row["op_id"]

    def reserve(
        self, attempt_id: str, job_id: str, *, provider: str, pool_id: str,
        host_id: str, slot_id: str, binding_id: str, evidence_digest: str,
        valid_until: int, policy_revision: int, stop_generation: int,
        review_job_id: str,
        producer_code: str | None = None,
        producer_instance_id: str | None = None,
        op_id: str | None = None,
    ) -> ReserveReceipt:
        """Reserve the slot for an attempt id THIS store minted, unreserved and
        unexpired, consuming the mint in the same transaction. Any other id is refused
        with a fixed reason: ``attempt_id_unknown``, ``attempt_id_expired`` or
        ``attempt_id_replay`` (the mint was already consumed)."""
        request = _ReserveRequest(
            attempt_id=attempt_id, job_id=job_id, provider=provider, pool_id=pool_id,
            host_id=host_id, slot_id=slot_id, binding_id=binding_id,
            evidence_digest=evidence_digest, valid_until=valid_until,
            policy_revision=policy_revision, stop_generation=stop_generation,
            review_job_id=review_job_id, producer_code=producer_code,
            producer_instance_id=producer_instance_id, op_id=op_id)
        key = request.key
        with self._tx(immediate=True) as conn:
            issued_at, boot_id, boot_ms = self._sample()   # wall stamps and converts, never expires
            meta = self._read_meta(conn)
            minted = _read_minted(conn, key)
            if minted is None:
                return ReserveReceipt(False, False, False, None,
                                      Hold(HoldCause.NOT_FOUND, "attempt_id_unknown"))
            live = self._clock_remaining_ms(_read_clock(conn, key), boot_id, boot_ms,
                                            activation=False)
            if minted["reserved"]:
                rec = self._lease_at(conn, key)
                if (rec is not None and rec.state == LeaseState.RESERVED
                        and (live is None or live <= 0)):
                    rec = self._expire_reservation(conn, key, boot_id, boot_ms)
                return ReserveReceipt(False, False, False, rec,
                                      Hold(HoldCause.CONFLICT, "attempt_id_replay"))
            if live is None or live <= 0:
                return ReserveReceipt(False, False, False, None,
                                      Hold(HoldCause.EXPIRED, "attempt_id_expired"))
            existing = self._lease_at(conn, key)
            if existing is not None:
                # a row no mint of this store produced: never reserved through again
                return ReserveReceipt(False, False, False, existing,
                                      Hold(HoldCause.CONFLICT, "attempt_id_replay"))
            if (request.policy_revision, request.stop_generation) != (
                    meta.policy_revision, meta.stop_generation):
                return ReserveReceipt(False, False, False, None,
                                      Hold(HoldCause.STALE_FENCE, "fence_mismatch"))
            # the caller's epoch deadline becomes a lifetime ONCE, here; from this point
            # the lease is judged only by the boot-clock deadline stored with it
            lifetime_ms = int((request.valid_until - issued_at) * 1000)
            if lifetime_ms <= 0:
                return ReserveReceipt(False, False, False, None,
                                      Hold(HoldCause.EXPIRED, "deadline_reached"))
            _sink_leases(conn, _SweepExpired(boot_id, boot_ms))
            if _read_leases(conn, request) is not None:
                return ReserveReceipt(False, False, False, None,
                                      Hold(HoldCause.CONFLICT, "resource_in_use"))
            _sink_leases(conn, _NewLease(request, issued_at))
            if _sink_minted(conn, _MintConsumption(key)).rowcount != 1:
                raise LeaseSchemaError("minted attempt not consumable")
            _sink_clock(conn, _ClockSet(key, boot_id, boot_ms + lifetime_ms))
            # read back INSIDE the reserving transaction: a row that cannot be read
            # back rolls the reservation (and the mint consumption) back
            if self._lease_at(conn, key) is None:
                raise LeaseSchemaError("reservation not readable")
        return self.reservation_ack(attempt_id, created=True, op_id=op_id)

    def _expire_reservation(self, conn, key: _AttemptKey, boot_id: str, boot_ms: int,
                            op_id=None):
        _sink_leases(conn, _ExpireLease(key, boot_id, boot_ms, op_id))
        return self._lease_at(conn, key)

    def expire_if_due(self, attempt_id: str, *, observation: AuthorityObservation | None = None,
                      op_id: str | None = None) -> LeaseRecord | None:
        """Expire a reservation whose deadline THIS store's clock has reached.

        No caller time is accepted (gate 8, item 10): a controller whose wall clock
        runs fast must never expire a reservation the authority still holds valid.
        An earlier observation is kept (so a clock stepping backwards cannot revive a
        deadline the store already saw pass) only when this same store issued it."""
        key = _AttemptKey(attempt_id)
        _qualify_op_id(op_id)
        if observation is not None and (type(observation) is not AuthorityObservation
                                        or observation.issuer is not self._observer):
            raise TypeError("expiry requires this store's own clock observation")
        with self._tx(immediate=True) as conn:
            self._read_meta(conn)
            boot_id, boot_ms = self._boot_sample()
            if observation is not None and observation.boot_id == boot_id:
                boot_ms = max(boot_ms, int(observation.at * 1000))
            return self._expire_reservation(conn, key, boot_id, boot_ms, op_id)

    def begin(
        self, attempt_id: str, *, policy_revision: int, stop_generation: int,
        evidence_digest: str, expected_reservation: LeaseRecord | None = None,
        activation_challenge: str | None = None,
        activation_valid_until: int | None = None,
        op_id: str | None = None,
    ) -> BeginReceipt:
        key = _AttemptKey(attempt_id)
        start = _StartLease(key, activation_valid_until, op_id)
        pol = _req_int(policy_revision, "policy_revision")
        stop = _req_int(stop_generation, "stop_generation")
        _req_sha256(evidence_digest, "evidence_digest")
        if activation_challenge is not None:
            _req_str(activation_challenge, "activation_challenge")
        act_vu = start.activation_valid_until

        with self._tx(immediate=True) as conn:
            wall, boot_id, boot_ms = self._sample()   # wall only converts the activation epoch
            meta = self._read_meta(conn)
            rec = self._lease_at(conn, key)
            if rec is None:
                return BeginReceipt(False, False, None, Hold(HoldCause.NOT_FOUND, "unknown_attempt"))
            if rec.state != LeaseState.RESERVED:
                return BeginReceipt(False, False, rec, Hold(HoldCause.INVALID_STATE, f"state_{rec.state.value}"))
            if rec.challenge_consumed:
                return BeginReceipt(False, False, rec, Hold(HoldCause.EVIDENCE_MISMATCH, "activation_challenge_replayed"))
            if activation_challenge is not None and (
                not rec.activation_challenge or not hmac.compare_digest(rec.activation_challenge, activation_challenge)
            ):
                return BeginReceipt(False, False, rec, Hold(HoldCause.EVIDENCE_MISMATCH, "activation_challenge_mismatch"))
            if (pol, stop) != (meta.policy_revision, meta.stop_generation) or (pol, stop) != (rec.policy_revision, rec.stop_generation):
                return BeginReceipt(False, False, rec, Hold(HoldCause.STALE_FENCE, "fence_mismatch"))
            if not hmac.compare_digest(
                    lease_evidence_digest(evidence_digest, rec.attempt_id, rec.job_id),
                    rec.evidence_digest) or (
                expected_reservation is not None and rec != expected_reservation
            ):
                return BeginReceipt(False, False, rec, Hold(HoldCause.EVIDENCE_MISMATCH, "evidence_mismatch"))
            lease_clock = _read_clock(conn, key)
            lease_left = self._clock_remaining_ms(lease_clock, boot_id, boot_ms, activation=False)
            if lease_left is None or lease_left <= 0:
                expired = self._expire_reservation(conn, key, boot_id, boot_ms, op_id)
                return BeginReceipt(False, False, expired, Hold(HoldCause.EXPIRED, "deadline_reached"))
            act_left = None
            if act_vu is not None:
                if act_vu > rec.valid_until:
                    return BeginReceipt(False, False, rec, Hold(HoldCause.EVIDENCE_MISMATCH, "activation_valid_until_exceeds_lease"))
                act_left = int((act_vu - wall) * 1000)
                if act_left <= 0:
                    return BeginReceipt(False, False, rec, Hold(HoldCause.EXPIRED, "activation_deadline_reached"))

            if _sink_leases(conn, start).rowcount != 1:
                return BeginReceipt(False, False, rec, Hold(HoldCause.INVALID_STATE, "transition_failed"))
            if act_left is not None:
                # never later than the lease's own deadline, whatever the wall did
                _sink_clock(conn, _ClockActivation(key, boot_ms + min(act_left, lease_left)))
            updated = self._lease_at(conn, key)

        # the acknowledgement: lease, fence and deadlines read together, the clock
        # sampled after
        with self._tx(immediate=False) as conn:
            gate = self._read_meta(conn)
            current = self._lease_at(conn, key)
            clock = _read_clock(conn, key)
        observed = self.observe()
        if current != updated:
            return BeginReceipt(False, False, current, Hold(HoldCause.INVALID_STATE, "transition_failed"))
        if (pol, stop) != (gate.policy_revision, gate.stop_generation):
            return BeginReceipt(False, False, updated, Hold(HoldCause.STALE_FENCE, "fence_changed_before_ack"))
        remaining_ms = self._clock_remaining_ms(
            clock, observed.boot_id, int(observed.at * 1000), activation=True)
        if remaining_ms is None or remaining_ms <= 0:
            return BeginReceipt(False, False, updated, Hold(HoldCause.EXPIRED, "deadline_crossed_before_ack"))
        return BeginReceipt(True, True, updated, remaining_ms=remaining_ms)

    @contextmanager
    def guard_start(self, accepted: LeaseRecord):
        """Hold the lease fence for a local barrier write after a committed begin."""
        if type(accepted) is not LeaseRecord or accepted.state is not LeaseState.STARTING:
            raise StartRefused("starting_lease_required")
        key = _AttemptKey(accepted.attempt_id)
        with self._tx(immediate=True) as conn:
            fence = self._read_meta(conn)
            if self._lease_at(conn, key) != accepted:
                raise StartRefused("starting_lease_changed")
            if (accepted.policy_revision, accepted.stop_generation) != (
                fence.policy_revision, fence.stop_generation,
            ):
                raise StartRefused("lease_fence_changed")
            boot_id, boot_ms = self._boot_sample()
            left = self._clock_remaining_ms(_read_clock(conn, key), boot_id, boot_ms,
                                            activation=True)
            if left is None or left <= 0:
                raise StartRefused("starting_deadline_reached")
            yield

    def release(self, attempt_id: str, *, terminal_ref: str | None = None,
                op_id: str | None = None, expect_job_id: str | None = None,
                expect_binding_id: str | None = None) -> ReleaseReceipt:
        """Cancel a reservation or release a verified terminal attempt.

        A trusted controller verifier binds the terminal digest to the immutable
        attempt. It runs outside the write transaction and owns its I/O bound.
        """
        key = _AttemptKey(attempt_id)
        _qualify_op_id(op_id)
        if expect_job_id is not None:
            qualify_job_id(expect_job_id, "expect_job_id")
        if expect_binding_id is not None:
            qualify_binding_id(expect_binding_id, "expect_binding_id")
        verified = None
        if terminal_ref is not None:
            try:
                _req_sha256(terminal_ref, "terminal_ref")
            except ValueError:
                return ReleaseReceipt(False, False, hold=Hold(HoldCause.TERMINAL_UNVERIFIED))
            observed = self.get_lease(attempt_id)
            if observed and observed.state == LeaseState.STARTING and self._terminal_verifier:
                try:
                    if self._terminal_verifier(observed, terminal_ref) is True:
                        verified = observed
                except Exception:
                    pass

        with self._tx(immediate=True) as conn:
            self._read_meta(conn)
            rec = self._lease_at(conn, key)
            if rec is None:
                return ReleaseReceipt(False, False, hold=Hold(HoldCause.NOT_FOUND))
            if ((expect_job_id is not None and rec.job_id != expect_job_id)
                    or (expect_binding_id is not None and rec.binding_id != expect_binding_id)):
                # conditional on the exact tuple INSIDE this transaction: another
                # tuple's row under the same attempt id is never touched
                return ReleaseReceipt(False, False, rec, Hold(HoldCause.CONFLICT, "tuple_mismatch"))
            if rec.state == LeaseState.RELEASED:
                if terminal_ref == rec.terminal_ref:
                    return ReleaseReceipt(True, False, rec)
                return ReleaseReceipt(False, False, rec, Hold(HoldCause.CONFLICT, "conflicting_terminal_ref"))
            if rec.state == LeaseState.EXPIRED:
                return ReleaseReceipt(False, False, rec, Hold(HoldCause.EXPIRED))
            if rec.state == LeaseState.STARTING and verified != rec:
                return ReleaseReceipt(False, False, rec, Hold(HoldCause.TERMINAL_UNVERIFIED))
            if rec.state == LeaseState.RESERVED and terminal_ref is not None:
                return ReleaseReceipt(False, False, rec, Hold(HoldCause.INVALID_STATE, "reservation_not_started"))

            # what is persisted and echoed is the authority-derived reference, bound to
            # the tuple this row carries, never the caller's own text (item 9)
            _sink_leases(conn, _ReleaseLease(
                key, None if terminal_ref is None else lease_terminal_reference(
                    terminal_ref, rec.attempt_id, rec.job_id, rec.binding_id), op_id))
            return ReleaseReceipt(True, True, self._lease_at(conn, key))

    def advance_fence(
        self, *, expected_policy_revision: int, expected_stop_generation: int,
        policy_revision: int, stop_generation: int,
    ) -> AdvanceFenceReceipt:
        ep = _req_int(expected_policy_revision, "expected_policy_revision")
        es = _req_int(expected_stop_generation, "expected_stop_generation")
        change = _MetaFence(policy_revision, stop_generation)
        np, ns = change.policy_revision, change.stop_generation

        with self._tx(immediate=True) as conn:
            meta = self._read_meta(conn)
            if (ep, es) != (meta.policy_revision, meta.stop_generation):
                return AdvanceFenceReceipt(False, meta, Hold(HoldCause.STALE_FENCE, "expected_fence_mismatch"))
            if np < meta.policy_revision or ns < meta.stop_generation or (np, ns) == (meta.policy_revision, meta.stop_generation):
                return AdvanceFenceReceipt(False, meta, Hold(HoldCause.ROLLBACK_REJECTED, "non_monotonic_fence"))
            _sink_meta(conn, change)
            return AdvanceFenceReceipt(True, FenceState(SCHEMA_VERSION, np, ns))
