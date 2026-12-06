"""Compact source-only SQLite lease store for a trusted local Ygg launch controller.

Prerequisite: the caller must place the SQLite database inside a private local
directory (local filesystem, restricted permissions). No network, credentials,
or process spawning are handled by this module.
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from enum import Enum
import hmac
import math
import os
from pathlib import Path
import re
import secrets
import sqlite3
import time
from typing import Callable, Iterator

SCHEMA_VERSION = 3
_SQLITE_MAX_INT = (1 << 63) - 1
_SHA256_RE = re.compile(r"[0-9a-f]{64}")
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


@dataclass(frozen=True)
class BeginReceipt:
    ok: bool
    launch_granted: bool
    lease: LeaseRecord | None = None
    hold: Hold | None = None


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
    ) -> None:
        self._path = Path(path)
        self._authority_path = self._path.resolve() if pin_authority else None
        self._bound_identity = None
        if bound_identity is not None:
            self.bind_identity(bound_identity)
        self._clock = clock
        self._terminal_verifier = terminal_verifier

    @property
    def clock_is_wall(self) -> bool:
        return self._clock is time.time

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
            yield conn
            conn.execute("COMMIT")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def _read_meta(self, conn: sqlite3.Connection) -> FenceState:
        actual = dict(conn.execute(
            "SELECT name, sql FROM sqlite_schema WHERE sql IS NOT NULL"
        ))
        if actual != _SCHEMA:
            raise LeaseSchemaError("uninitialized or unexpected schema")
        rows = conn.execute(
            "SELECT id, schema_version, policy_revision, stop_generation FROM lease_meta"
        ).fetchall()
        if len(rows) != 1:
            raise LeaseSchemaError("corrupt lease_meta table")
        r = rows[0]
        if (
            r["id"] != 1
            or r["schema_version"] != SCHEMA_VERSION
            or not isinstance(r["policy_revision"], int)
            or isinstance(r["policy_revision"], bool)
            or not (0 <= r["policy_revision"] <= _SQLITE_MAX_INT)
            or not isinstance(r["stop_generation"], int)
            or isinstance(r["stop_generation"], bool)
            or not (0 <= r["stop_generation"] <= _SQLITE_MAX_INT)
        ):
            raise LeaseSchemaError("corrupt lease_meta table")
        return FenceState(r["schema_version"], r["policy_revision"], r["stop_generation"])

    def _row_to_lease(self, r: sqlite3.Row) -> LeaseRecord:
        return LeaseRecord(
            attempt_id=r["attempt_id"], job_id=r["job_id"], provider=r["provider"],
            pool_id=r["pool_id"], host_id=r["host_id"], slot_id=r["slot_id"],
            binding_id=r["binding_id"], evidence_digest=r["evidence_digest"],
            valid_until=r["valid_until"], policy_revision=r["policy_revision"],
            stop_generation=r["stop_generation"], state=LeaseState(r["state"]),
            terminal_ref=r["terminal_ref"],
            activation_challenge=r["activation_challenge"],
            challenge_issued_at=r["challenge_issued_at"],
            challenge_consumed=bool(r["challenge_consumed"]),
            activation_valid_until=r["activation_valid_until"],
        )

    def _migrate_to_current(self, conn: sqlite3.Connection, from_version: int) -> None:
        rows = conn.execute(
            "SELECT id, schema_version, policy_revision, stop_generation FROM lease_meta"
        ).fetchall()
        if len(rows) != 1:
            raise LeaseSchemaError("corrupt lease_meta table")
        r = rows[0]
        if (
            r["id"] != 1
            or r["schema_version"] != from_version
            or not isinstance(r["policy_revision"], int)
            or isinstance(r["policy_revision"], bool)
            or not (0 <= r["policy_revision"] <= _SQLITE_MAX_INT)
            or not isinstance(r["stop_generation"], int)
            or isinstance(r["stop_generation"], bool)
            or not (0 <= r["stop_generation"] <= _SQLITE_MAX_INT)
        ):
            raise LeaseSchemaError("corrupt lease_meta table")
        if from_version == 1:
            existing_rows = conn.execute(
                "SELECT attempt_id, job_id, provider, pool_id, host_id, slot_id, binding_id, "
                "evidence_digest, valid_until, policy_revision, stop_generation, state, terminal_ref, "
                "NULL AS activation_challenge, NULL AS challenge_issued_at, "
                "NULL AS challenge_consumed, NULL AS activation_valid_until "
                "FROM leases"
            ).fetchall()
        else:
            existing_rows = conn.execute(
                "SELECT attempt_id, job_id, provider, pool_id, host_id, slot_id, binding_id, "
                "evidence_digest, valid_until, policy_revision, stop_generation, state, terminal_ref, "
                "activation_challenge, challenge_issued_at, challenge_consumed, "
                "activation_valid_until FROM leases"
            ).fetchall()
        conn.execute("DROP TABLE leases")
        conn.execute(_SCHEMA["leases"])
        now = self._now()
        for lr in existing_rows:
            if from_version == 1:
                tail = (secrets.token_hex(16), now, 1 if lr["state"] == "starting" else 0, None)
            else:
                tail = (lr["activation_challenge"], lr["challenge_issued_at"],
                        lr["challenge_consumed"], lr["activation_valid_until"])
            # A migrated row carries no operation stamp: no ledger operation wrote it.
            conn.execute(
                "INSERT INTO leases VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,NULL)",
                (
                    lr["attempt_id"], lr["job_id"], lr["provider"], lr["pool_id"],
                    lr["host_id"], lr["slot_id"], lr["binding_id"], lr["evidence_digest"],
                    lr["valid_until"], lr["policy_revision"], lr["stop_generation"],
                    lr["state"], lr["terminal_ref"], *tail,
                ),
            )
        for idx_name in ("idx_active_job", "idx_active_pool", "idx_active_host_slot"):
            conn.execute(_SCHEMA[idx_name])
        conn.execute("UPDATE lease_meta SET schema_version = ? WHERE id = 1", (SCHEMA_VERSION,))

    def initialize(self, policy_revision: int, stop_generation: int) -> FenceState:
        pol = _req_int(policy_revision, "policy_revision")
        stop = _req_int(stop_generation, "stop_generation")
        with self._tx(immediate=True, create=True) as conn:
            existing = conn.execute("SELECT 1 FROM sqlite_schema LIMIT 1").fetchone()
            if existing is None:
                for statement in _SCHEMA.values():
                    conn.execute(statement)
                conn.execute(
                    "INSERT INTO lease_meta VALUES (1, ?, ?, ?)", (SCHEMA_VERSION, pol, stop)
                )
                return FenceState(SCHEMA_VERSION, pol, stop)
            actual = dict(conn.execute(
                "SELECT name, sql FROM sqlite_schema WHERE sql IS NOT NULL"
            ))
            if actual == _V1_SCHEMA:
                self._migrate_to_current(conn, 1)
            elif actual == _V2_SCHEMA:
                self._migrate_to_current(conn, 2)
            return self._read_meta(conn)

    def get_metadata(self) -> FenceState:
        with self._tx(immediate=False) as conn:
            return self._read_meta(conn)

    def get_lease(self, attempt_id: str) -> LeaseRecord | None:
        _req_str(attempt_id, "attempt_id")
        with self._tx(immediate=False) as conn:
            self._read_meta(conn)
            row = conn.execute("SELECT * FROM leases WHERE attempt_id = ?", (attempt_id,)).fetchone()
            return self._row_to_lease(row) if row else None

    def attempt_for_op(self, op_id: str) -> str | None:
        """The attempt whose lease row the operation ``op_id`` last stamped, or None."""
        _req_str(op_id, "op_id")
        with self._tx(immediate=False) as conn:
            self._read_meta(conn)
            row = conn.execute("SELECT attempt_id FROM leases WHERE op_id = ?",
                               (op_id,)).fetchone()
            return None if row is None else row["attempt_id"]

    def attempt_for_op_key(self, key: str, keyfn) -> str | None:
        """The attempt whose row carries an op stamp with ``keyfn(stamp) == key``
        (the authority ledger keeps only a digest of an op id)."""
        with self._tx(immediate=False) as conn:
            self._read_meta(conn)
            for row in conn.execute("SELECT attempt_id, op_id FROM leases "
                                    "WHERE op_id IS NOT NULL").fetchall():
                if keyfn(row["op_id"]) == keyfn(key):
                    return row["attempt_id"]
        return None

    def get_op_id(self, attempt_id: str) -> str | None:
        """The operation id stamped on the lease row by the mutation that last wrote
        it (None when the last writer stamped none, e.g. a direct store call or a lazy
        expiry). Not part of ``LeaseRecord``: the stamp is evidence about the WRITER."""
        _req_str(attempt_id, "attempt_id")
        with self._tx(immediate=False) as conn:
            self._read_meta(conn)
            row = conn.execute("SELECT op_id FROM leases WHERE attempt_id = ?",
                               (attempt_id,)).fetchone()
            return None if row is None else row["op_id"]

    def reserve(
        self, attempt_id: str, job_id: str, *, provider: str, pool_id: str,
        host_id: str, slot_id: str, binding_id: str, evidence_digest: str,
        valid_until: int, policy_revision: int, stop_generation: int,
        producer_code: str | None = None,
        producer_instance_id: str | None = None,
        op_id: str | None = None,
    ) -> ReserveReceipt:
        _req_str(attempt_id, "attempt_id")
        if op_id is not None:
            _req_str(op_id, "op_id")
        _req_str(job_id, "job_id")
        _req_str(provider, "provider")
        _req_str(pool_id, "pool_id")
        _req_str(host_id, "host_id")
        _req_str(slot_id, "slot_id")
        _req_str(binding_id, "binding_id")
        _req_sha256(evidence_digest, "evidence_digest")
        vu = _req_int(valid_until, "valid_until", min_val=1)
        pol = _req_int(policy_revision, "policy_revision")
        stop = _req_int(stop_generation, "stop_generation")
        if producer_code is not None:
            _req_str(producer_code, "producer_code")
            if ":" in producer_code:
                raise ValueError("producer_code cannot contain ':'")
        if producer_instance_id is not None:
            _req_str(producer_instance_id, "producer_instance_id")
            if ":" in producer_instance_id:
                raise ValueError("producer_instance_id cannot contain ':'")

        with self._tx(immediate=True) as conn:
            issued_at = self._now_precise()
            now = int(issued_at)
            meta = self._read_meta(conn)
            existing = conn.execute("SELECT * FROM leases WHERE attempt_id = ?", (attempt_id,)).fetchone()
            if existing is not None:
                rec = self._row_to_lease(existing)
                same = (
                    rec.job_id == job_id and rec.provider == provider and rec.pool_id == pool_id
                    and rec.host_id == host_id and rec.slot_id == slot_id
                    and rec.binding_id == binding_id and rec.evidence_digest == evidence_digest
                    and rec.valid_until == vu and rec.policy_revision == pol
                    and rec.stop_generation == stop
                )
                if not same:
                    return ReserveReceipt(False, False, False, rec, Hold(HoldCause.CONFLICT, "contradictory_replay"))
                if rec.state == LeaseState.RELEASED:
                    return ReserveReceipt(False, False, False, rec, Hold(HoldCause.INVALID_STATE, "already_released"))
                if rec.state == LeaseState.RESERVED and now >= rec.valid_until:
                    rec = self._expire_reservation(conn, attempt_id, now)
                if rec.state == LeaseState.EXPIRED:
                    return ReserveReceipt(False, False, False, rec, Hold(HoldCause.EXPIRED, "deadline_reached"))
                if rec.state == LeaseState.RESERVED and (pol, stop) != (meta.policy_revision, meta.stop_generation):
                    return ReserveReceipt(False, False, False, rec, Hold(HoldCause.STALE_FENCE, "fence_mismatch"))
                if rec.state == LeaseState.STARTING:
                    return ReserveReceipt(True, False, False, rec)
                reserved, created = rec, False
            else:

                if (pol, stop) != (meta.policy_revision, meta.stop_generation):
                    return ReserveReceipt(False, False, False, None, Hold(HoldCause.STALE_FENCE, "fence_mismatch"))
                if now >= vu:
                    return ReserveReceipt(False, False, False, None, Hold(HoldCause.EXPIRED, "deadline_reached"))

                conn.execute(
                    "UPDATE leases SET state = 'expired', op_id = NULL "
                    "WHERE state = 'reserved' AND valid_until <= ?", (now,)
                )

                clash = conn.execute(
                    "SELECT 1 FROM leases WHERE state IN ('reserved','starting') "
                    "AND (job_id = ? OR (provider = ? AND pool_id = ?) OR (host_id = ? AND slot_id = ?)) LIMIT 1",
                    (job_id, provider, pool_id, host_id, slot_id),
                ).fetchone()
                if clash is not None:
                    return ReserveReceipt(False, False, False, None, Hold(HoldCause.CONFLICT, "resource_in_use"))

                if producer_code is not None and producer_instance_id is not None:
                    challenge = f"{producer_code}:{producer_instance_id}:{secrets.token_hex(16)}"
                elif producer_code is not None:
                    challenge = f"{producer_code}:{secrets.token_hex(16)}"
                else:
                    challenge = secrets.token_hex(16)
                conn.execute(
                    "INSERT INTO leases VALUES (?,?,?,?,?,?,?,?,?,?,?,'reserved',NULL,?,?,0,NULL,?)",
                    (attempt_id, job_id, provider, pool_id, host_id, slot_id, binding_id, evidence_digest, vu, pol, stop, challenge, issued_at, op_id),
                )
                reserved = self._row_to_lease(
                    conn.execute("SELECT * FROM leases WHERE attempt_id = ?", (attempt_id,)).fetchone()
                )
                created = True
        ack_now = self._now()
        if ack_now >= reserved.valid_until:
            expired = self.expire_if_due(attempt_id, observed_at=ack_now, op_id=op_id)
            return ReserveReceipt(False, created, False, expired, Hold(HoldCause.EXPIRED, "deadline_crossed_before_ack"))
        return ReserveReceipt(True, created, False, reserved)

    def _expire_reservation(self, conn, attempt_id, observed_at, op_id=None):
        conn.execute(
            "UPDATE leases SET state = 'expired', op_id = ? WHERE attempt_id = ? "
            "AND state = 'reserved' AND valid_until <= ?",
            (op_id, attempt_id, observed_at),
        )
        row = conn.execute("SELECT * FROM leases WHERE attempt_id = ?", (attempt_id,)).fetchone()
        return self._row_to_lease(row) if row else None

    def expire_if_due(self, attempt_id: str, *, observed_at: int,
                      op_id: str | None = None) -> LeaseRecord | None:
        """Retain trusted clock evidence even if wall time moves backwards."""
        _req_str(attempt_id, "attempt_id")
        if op_id is not None:
            _req_str(op_id, "op_id")
        observed_at = _req_int(observed_at, "observed_at")
        with self._tx(immediate=True) as conn:
            self._read_meta(conn)
            return self._expire_reservation(conn, attempt_id, max(observed_at, self._now()),
                                            op_id)

    def begin(
        self, attempt_id: str, *, policy_revision: int, stop_generation: int,
        evidence_digest: str, expected_reservation: LeaseRecord | None = None,
        activation_challenge: str | None = None,
        activation_valid_until: int | None = None,
        op_id: str | None = None,
    ) -> BeginReceipt:
        _req_str(attempt_id, "attempt_id")
        if op_id is not None:
            _req_str(op_id, "op_id")
        pol = _req_int(policy_revision, "policy_revision")
        stop = _req_int(stop_generation, "stop_generation")
        _req_sha256(evidence_digest, "evidence_digest")
        if activation_challenge is not None:
            _req_str(activation_challenge, "activation_challenge")
        act_vu = (
            _req_int(activation_valid_until, "activation_valid_until", min_val=1)
            if activation_valid_until is not None else None
        )

        with self._tx(immediate=True) as conn:
            now = self._now()
            meta = self._read_meta(conn)
            row = conn.execute("SELECT * FROM leases WHERE attempt_id = ?", (attempt_id,)).fetchone()
            if row is None:
                return BeginReceipt(False, False, None, Hold(HoldCause.NOT_FOUND, "unknown_attempt"))
            rec = self._row_to_lease(row)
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
            if evidence_digest != rec.evidence_digest or (
                expected_reservation is not None and rec != expected_reservation
            ):
                return BeginReceipt(False, False, rec, Hold(HoldCause.EVIDENCE_MISMATCH, "evidence_mismatch"))
            if now >= rec.valid_until:
                expired = self._expire_reservation(conn, attempt_id, now, op_id)
                return BeginReceipt(False, False, expired, Hold(HoldCause.EXPIRED, "deadline_reached"))
            if act_vu is not None:
                if act_vu > rec.valid_until:
                    return BeginReceipt(False, False, rec, Hold(HoldCause.EVIDENCE_MISMATCH, "activation_valid_until_exceeds_lease"))
                if now >= act_vu:
                    return BeginReceipt(False, False, rec, Hold(HoldCause.EXPIRED, "activation_deadline_reached"))

            cur = conn.execute(
                "UPDATE leases SET state = 'starting', challenge_consumed = 1, "
                "activation_valid_until = ?, op_id = ? "
                "WHERE attempt_id = ? AND state = 'reserved' AND challenge_consumed = 0",
                (act_vu, op_id, attempt_id),
            )
            if cur.rowcount != 1:
                return BeginReceipt(False, False, rec, Hold(HoldCause.INVALID_STATE, "transition_failed"))
            updated = self._row_to_lease(
                conn.execute("SELECT * FROM leases WHERE attempt_id = ?", (attempt_id,)).fetchone()
            )

        gate = self.get_metadata()
        if (pol, stop) != (gate.policy_revision, gate.stop_generation):
            return BeginReceipt(False, False, updated, Hold(HoldCause.STALE_FENCE, "fence_changed_before_ack"))
        effective_vu = (
            min(updated.valid_until, updated.activation_valid_until)
            if updated.activation_valid_until is not None else updated.valid_until
        )
        if self._now() >= effective_vu:
            return BeginReceipt(False, False, updated, Hold(HoldCause.EXPIRED, "deadline_crossed_before_ack"))
        return BeginReceipt(True, True, updated)

    @contextmanager
    def guard_start(self, accepted: LeaseRecord):
        """Hold the lease fence for a local barrier write after a committed begin."""
        if type(accepted) is not LeaseRecord or accepted.state is not LeaseState.STARTING:
            raise StartRefused("starting_lease_required")
        with self._tx(immediate=True) as conn:
            fence = self._read_meta(conn)
            row = conn.execute("SELECT * FROM leases WHERE attempt_id = ?",
                               (accepted.attempt_id,)).fetchone()
            if row is None or self._row_to_lease(row) != accepted:
                raise StartRefused("starting_lease_changed")
            if (accepted.policy_revision, accepted.stop_generation) != (
                fence.policy_revision, fence.stop_generation,
            ):
                raise StartRefused("lease_fence_changed")
            effective_vu = (
                min(accepted.valid_until, accepted.activation_valid_until)
                if accepted.activation_valid_until is not None else accepted.valid_until
            )
            if self._now() >= effective_vu:
                raise StartRefused("starting_deadline_reached")
            yield

    def release(self, attempt_id: str, *, terminal_ref: str | None = None,
                op_id: str | None = None, expect_job_id: str | None = None,
                expect_binding_id: str | None = None) -> ReleaseReceipt:
        """Cancel a reservation or release a verified terminal attempt.

        A trusted controller verifier binds the terminal digest to the immutable
        attempt. It runs outside the write transaction and owns its I/O bound.
        """
        _req_str(attempt_id, "attempt_id")
        if op_id is not None:
            _req_str(op_id, "op_id")
        verified = None
        if terminal_ref is not None:
            if type(terminal_ref) is not str or _SHA256_RE.fullmatch(terminal_ref) is None:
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
            row = conn.execute("SELECT * FROM leases WHERE attempt_id = ?", (attempt_id,)).fetchone()
            if row is None:
                return ReleaseReceipt(False, False, hold=Hold(HoldCause.NOT_FOUND))
            rec = self._row_to_lease(row)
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

            conn.execute(
                "UPDATE leases SET state = 'released', terminal_ref = ?, op_id = ? "
                "WHERE attempt_id = ?",
                (terminal_ref, op_id, attempt_id),
            )
            updated = self._row_to_lease(
                conn.execute("SELECT * FROM leases WHERE attempt_id = ?", (attempt_id,)).fetchone()
            )
            return ReleaseReceipt(True, True, updated)

    def advance_fence(
        self, *, expected_policy_revision: int, expected_stop_generation: int,
        policy_revision: int, stop_generation: int,
    ) -> AdvanceFenceReceipt:
        ep = _req_int(expected_policy_revision, "expected_policy_revision")
        es = _req_int(expected_stop_generation, "expected_stop_generation")
        np = _req_int(policy_revision, "policy_revision")
        ns = _req_int(stop_generation, "stop_generation")

        with self._tx(immediate=True) as conn:
            meta = self._read_meta(conn)
            if (ep, es) != (meta.policy_revision, meta.stop_generation):
                return AdvanceFenceReceipt(False, meta, Hold(HoldCause.STALE_FENCE, "expected_fence_mismatch"))
            if np < meta.policy_revision or ns < meta.stop_generation or (np, ns) == (meta.policy_revision, meta.stop_generation):
                return AdvanceFenceReceipt(False, meta, Hold(HoldCause.ROLLBACK_REJECTED, "non_monotonic_fence"))
            conn.execute(
                "UPDATE lease_meta SET policy_revision = ?, stop_generation = ? WHERE id = 1", (np, ns)
            )
            return AdvanceFenceReceipt(True, FenceState(SCHEMA_VERSION, np, ns))
