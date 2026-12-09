from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
import hashlib
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
import uuid

from .auth_run_lease import (
    HoldCause, LeaseSchemaError, LeaseState, LeaseStore, compute_job_id, lease_evidence_digest,
)
from .dispatch_testkit import AttemptMinter, job_digest

EV1 = hashlib.sha256(b"ev1").hexdigest()
_ATTEMPTS = AttemptMinter()
_att = _ATTEMPTS.att
_job = job_digest
EV_OTHER = hashlib.sha256(b"other").hexdigest()
EV_BAD = hashlib.sha256(b"bad").hexdigest()
TERMINAL = hashlib.sha256(b"example-terminal").hexdigest()


def _scratch_root() -> Path:
    env_tmp = os.environ.get("TMPDIR")
    if env_tmp and Path(env_tmp).is_dir():
        return Path(env_tmp)
    scratch = Path(__file__).resolve().parent / ".test_scratch"
    scratch.mkdir(parents=True, exist_ok=True)
    return scratch


def from_arl_terminal(rec):
    from . import auth_run_lease as arl
    return arl.lease_terminal_reference(TERMINAL, rec.attempt_id, rec.job_id, rec.binding_id)


class FakeClock:
    def __init__(self, t: int = 1000) -> None:
        self.t = t

    def __call__(self) -> int:
        return self.t


class TestAuthRunLease(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(dir=_scratch_root())
        self.db_path = Path(self._tmp.name) / "lease.sqlite3"
        self.clock = FakeClock(1000)
        self.c1 = LeaseStore(self.db_path, clock=self.clock)
        self.c2 = LeaseStore(self.db_path, clock=self.clock)
        self.c1.initialize(1, 1)
        _ATTEMPTS.reset(self.c1)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _reserve(self, store: LeaseStore, att: str, job: str, **kw: object):
        defaults = dict(
            provider="openai", pool_id="pool-a", host_id="h1", slot_id="s1",
            binding_id="b1", evidence_digest=EV1, valid_until=1060,
            policy_revision=1, stop_generation=1,
            review_job_id=job,
        )
        defaults.update(kw)
        fields = dict(defaults, attempt_id=att)
        fields.pop("op_id", None)
        fields.setdefault("producer_code", None)
        fields.setdefault("producer_instance_id", None)
        return store.reserve(att, compute_job_id(fields), **defaults)  # type: ignore[arg-type]

    def test_operation_id_is_stamped_on_the_row_each_mutation_writes(self) -> None:
        self.assertTrue(self._reserve(self.c1, _att("a1"), _job("j1"), op_id="op-r").ok)
        self.assertEqual(self.c1.get_op_id(_att("a1")), "op-r")
        self.assertIsNone(self.c1.get_op_id(_att("missing")))
        self.assertTrue(self.c1.release(_att("a1"), op_id="op-x").released)
        self.assertEqual(self.c2.get_op_id(_att("a1")), "op-x")
        # an unstamped writer names no operation, and a lazy expiry clears the stamp
        self.assertTrue(self._reserve(self.c1, _att("a2"), _job("j2"), op_id="op-r2", valid_until=1010).ok)
        self.clock.t = 1100
        self.assertEqual(self.c1.expire_if_due(_att("a2")).state, LeaseState.EXPIRED)
        self.assertIsNone(self.c1.get_op_id(_att("a2")))
        # the lazy expiry done inside another reserve clears the stamp too
        self.clock.t = 1000
        self.assertTrue(self._reserve(self.c1, _att("a2b"), _job("j2b"), pool_id="pool-z", host_id="hz",
                                      slot_id="sz", op_id="op-r2b", valid_until=1010).ok)
        self.clock.t = 1100
        self.assertTrue(self._reserve(self.c1, _att("a2c"), _job("j2c"), pool_id="pool-y", host_id="hy",
                                      slot_id="sy", valid_until=1200).ok)
        self.assertEqual(self.c1.get_lease(_att("a2b")).state, LeaseState.EXPIRED)
        self.assertIsNone(self.c1.get_op_id(_att("a2b")))
        self.clock.t = 1000
        self.assertTrue(self._reserve(self.c1, _att("a3"), _job("j3")).ok)
        self.assertIsNone(self.c1.get_op_id(_att("a3")))
        rec = self.c1.get_lease(_att("a3"))
        begun = self.c1.begin(_att("a3"), policy_revision=1, stop_generation=1, evidence_digest=EV1,
                              expected_reservation=rec, op_id="op-b")
        self.assertTrue(begun.launch_granted)
        self.assertEqual(self.c1.get_op_id(_att("a3")), "op-b")
        with self.assertRaises(ValueError):
            self._reserve(self.c1, _att("a4"), _job("j4"), op_id=" ")

    def test_a_non_current_schema_is_refused_and_never_migrated(self) -> None:
        old_ddl = (
            "CREATE TABLE lease_meta (id INTEGER PRIMARY KEY CHECK (id = 1), "
            "schema_version INTEGER NOT NULL, "
            "policy_revision INTEGER NOT NULL CHECK (policy_revision >= 0), "
            "stop_generation INTEGER NOT NULL CHECK (stop_generation >= 0))",
            "CREATE TABLE leases (attempt_id TEXT NOT NULL PRIMARY KEY, job_id TEXT NOT NULL, "
            "provider TEXT NOT NULL, pool_id TEXT NOT NULL, host_id TEXT NOT NULL, "
            "slot_id TEXT NOT NULL, binding_id TEXT NOT NULL, evidence_digest TEXT NOT NULL, "
            "valid_until INTEGER NOT NULL CHECK (valid_until > 0), "
            "policy_revision INTEGER NOT NULL CHECK (policy_revision >= 0), "
            "stop_generation INTEGER NOT NULL CHECK (stop_generation >= 0), "
            "state TEXT NOT NULL CHECK (state IN ('reserved','starting','expired','released')), "
            "terminal_ref TEXT)",
        )
        old_db = Path(self._tmp.name) / "old_lease.sqlite3"
        with closing(sqlite3.connect(old_db)) as conn:
            with conn:
                for stmt in old_ddl:
                    conn.execute(stmt)
                conn.execute("INSERT INTO lease_meta VALUES (1, 1, 3, 5)")
                conn.execute(
                    "INSERT INTO leases VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (_att("a-res"), _job("j-res"), "openai", "pool-b", "h2", "s2", "b2", EV1,
                     1060, 3, 5, "reserved", None))
        before = old_db.read_bytes()
        store = LeaseStore(old_db, clock=self.clock)
        for refused in (store.verify_open, lambda: store.initialize(99, 99), store.get_metadata,
                        store.read_header_token, lambda: store.get_lease(_att("a-res"))):
            with self.assertRaises(LeaseSchemaError):
                refused()
        self.assertEqual(old_db.read_bytes(), before)       # never rewritten

    def test_idempotent_init_and_corrupt_schema_refusal(self) -> None:
        r = self._reserve(self.c1, _att("a1"), _job("j1"))
        self.assertTrue(r.ok and r.created and not r.launch_granted)
        meta = self.c2.initialize(99, 99)
        self.assertEqual((meta.policy_revision, meta.stop_generation), (1, 1))
        self.assertEqual(self.c2.get_lease(_att("a1")).state, LeaseState.RESERVED)  # type: ignore[union-attr]

        bad_db = Path(self._tmp.name) / "arbitrary.sqlite3"
        with closing(sqlite3.connect(bad_db)) as conn:
            with conn:
                conn.execute("CREATE TABLE unrelated (id INTEGER PRIMARY KEY)")
        with self.assertRaises(LeaseSchemaError):
            LeaseStore(bad_db, clock=self.clock).initialize(1, 1)

    def test_simultaneous_claims_and_exclusions(self) -> None:
        def claim(idx: int) -> bool:
            s = self.c1 if idx % 2 == 0 else self.c2
            return self._reserve(s, _att(f"att-{idx}"), _job("shared-job")).created

        with ThreadPoolExecutor(max_workers=4) as ex:
            results = list(ex.map(claim, range(8)))
        self.assertEqual(sum(results), 1)

        # Shared pool, host+slot, and job exclusions across controllers
        self.assertEqual(self._reserve(self.c2, _att("x1"), _job("j2"), pool_id="pool-a", host_id="h2").hold.cause, HoldCause.CONFLICT)  # type: ignore[union-attr]
        self.assertEqual(self._reserve(self.c2, _att("x2"), _job("j2"), pool_id="pool-b", host_id="h1", slot_id="s1").hold.cause, HoldCause.CONFLICT)  # type: ignore[union-attr]
        self.assertTrue(self._reserve(self.c2, _att("x3"), _job("j2"), pool_id="pool-b", host_id="h2", slot_id="s1").created)

    def test_expiry_exact_boundary_and_reclaim(self) -> None:
        self.assertEqual(self._reserve(self.c1, _att("e0"), _job("j0"), valid_until=1000).hold.cause, HoldCause.EXPIRED)  # type: ignore[union-attr]
        self.assertTrue(self._reserve(self.c1, _att("e1"), _job("j1"), valid_until=1010).created)
        self.clock.t = 1010  # exact deadline -> held and reclaimable
        self.assertEqual(self.c2.begin(_att("e1"), policy_revision=1, stop_generation=1, evidence_digest=EV1).hold.cause, HoldCause.EXPIRED)  # type: ignore[union-attr]
        r2 = self._reserve(self.c2, _att("e2"), _job("j1"), valid_until=1050)
        self.assertTrue(r2.ok and r2.created)
        self.assertEqual(self.c1.get_lease(_att("e1")).state, LeaseState.EXPIRED)  # type: ignore[union-attr]

    def test_elapsed_reserve_ack_seals_expiry_without_extending_deadline(self):
        timestamps = iter((1000, 1010, 1000))
        delayed = LeaseStore(self.db_path, clock=lambda: next(timestamps))
        refused = self._reserve(delayed, _att("late"), _job("job"), valid_until=1010)
        self.assertEqual(refused.hold.cause, HoldCause.EXPIRED)
        self.assertEqual(refused.lease.state, LeaseState.EXPIRED)
        self.assertFalse(self.c1.begin(_att("late"), policy_revision=1, stop_generation=1,
                                       evidence_digest=EV1).launch_granted)

    def test_elapsed_replay_ack_preserves_expiry(self):
        self._reserve(self.c1, _att("held"), _job("job"), valid_until=1010)
        timestamps = iter((1009, 1010, 1000))
        delayed = LeaseStore(self.db_path, clock=lambda: next(timestamps))
        refused = self._reserve(delayed, _att("held"), _job("job"), valid_until=1010)
        self.assertEqual(refused.hold.cause, HoldCause.CONFLICT)
        self.assertFalse(refused.created)
        self.clock.t = 1010          # the store's own clock reaches the deadline
        self.c1.expire_if_due(_att("held"))
        self.assertEqual(self.c1.get_lease(_att("held")).state, LeaseState.EXPIRED)

    def test_starting_persists_across_reload_time_and_fence_change(self) -> None:
        self._reserve(self.c1, _att("a1"), _job("j1"), valid_until=1010)
        b1 = self.c2.begin(_att("a1"), policy_revision=1, stop_generation=1, evidence_digest=EV1)
        self.assertTrue(b1.ok and b1.launch_granted)
        self.clock.t = 5000
        self.assertTrue(self.c1.advance_fence(expected_policy_revision=1, expected_stop_generation=1, policy_revision=2, stop_generation=2).ok)

        reloaded = LeaseStore(
            self.db_path, clock=self.clock,
            terminal_verifier=lambda lease, digest: lease.attempt_id == _att("a1") and digest == TERMINAL,
        )
        self.assertEqual(reloaded.get_lease(_att("a1")).state, LeaseState.STARTING)  # type: ignore[union-attr]
        self.assertEqual(self._reserve(reloaded, _att("a2"), _job("j1"), valid_until=6000, policy_revision=2, stop_generation=2).hold.cause, HoldCause.CONFLICT)  # type: ignore[union-attr]
        replay_start = self._reserve(reloaded, _att("a1"), _job("j1"), valid_until=1010, policy_revision=1, stop_generation=1)
        self.assertFalse(replay_start.ok)
        self.assertEqual(replay_start.hold.cause, HoldCause.CONFLICT)  # type: ignore[union-attr]
        self.assertEqual(replay_start.lease.state, LeaseState.STARTING)  # type: ignore[union-attr]
        self.assertFalse(reloaded.begin(_att("a1"), policy_revision=2, stop_generation=2, evidence_digest=EV1).launch_granted)
        self.assertEqual(reloaded.release(_att("a1")).hold.cause, HoldCause.TERMINAL_UNVERIFIED)  # type: ignore[union-attr]
        self.assertTrue(reloaded.release(_att("a1"), terminal_ref=TERMINAL).released)

    def test_replay_evidence_fence_and_tombstone_retention(self) -> None:
        self._reserve(self.c1, _att("a1"), _job("j1"), valid_until=1060)
        replay = self._reserve(self.c2, _att("a1"), _job("j1"))
        self.assertFalse(replay.ok or replay.created or replay.launch_granted)
        self.assertEqual(self._reserve(self.c2, _att("a1"), _job("j1"), evidence_digest=EV_OTHER).hold.cause, HoldCause.CONFLICT)  # type: ignore[union-attr]
        self.assertEqual(self.c2.begin(_att("a1"), policy_revision=1, stop_generation=1, evidence_digest=EV_BAD).hold.cause, HoldCause.EVIDENCE_MISMATCH)  # type: ignore[union-attr]

        self.assertTrue(self.c1.advance_fence(expected_policy_revision=1, expected_stop_generation=1, policy_revision=2, stop_generation=1).ok)
        self.assertEqual(self.c1.advance_fence(expected_policy_revision=2, expected_stop_generation=1, policy_revision=1, stop_generation=1).hold.cause, HoldCause.ROLLBACK_REJECTED)  # type: ignore[union-attr]
        self.assertEqual(self.c2.begin(_att("a1"), policy_revision=1, stop_generation=1, evidence_digest=EV1).hold.cause, HoldCause.STALE_FENCE)  # type: ignore[union-attr]
        self.assertEqual(self.c2.begin(_att("a1"), policy_revision=2, stop_generation=1, evidence_digest=EV1).hold.cause, HoldCause.STALE_FENCE)  # type: ignore[union-attr]

        self.clock.t = 1060
        expired_replay = self._reserve(self.c2, _att("a1"), _job("j1"), valid_until=1060)
        self.assertFalse(expired_replay.ok)
        self.assertFalse(expired_replay.launch_granted)
        self.assertEqual(expired_replay.hold.cause, HoldCause.CONFLICT)  # type: ignore[union-attr]

        self.assertEqual(self.c1.get_lease(_att("a1")).state, LeaseState.EXPIRED)
        self.assertEqual(self.c2.release(_att("a1")).hold.cause, HoldCause.EXPIRED)
        self.assertTrue(self._reserve(self.c1, _att("a2"), _job("j1"), policy_revision=2, valid_until=1120).created)
        self.assertTrue(self.c1.release(_att("a2")).released)
        self.assertTrue(self.c2.release(_att("a2")).ok and not self.c2.release(_att("a2")).released)
        self.assertEqual(self.c2.release(_att("a2"), terminal_ref=TERMINAL).hold.cause, HoldCause.CONFLICT)  # type: ignore[union-attr]

    def test_begin_retry_after_lost_commit_acknowledgement(self) -> None:
        self._reserve(self.c1, _att("a1"), _job("j1"))

        class LostAck(LeaseStore):
            @contextmanager
            def _tx(self, *, immediate, create=False):
                with super()._tx(immediate=immediate, create=create) as conn:
                    yield conn
                if immediate:
                    raise OSError("fixture lost acknowledgement")

        with self.assertRaises(OSError):
            LostAck(self.db_path, clock=self.clock).begin(
                _att("a1"), policy_revision=1, stop_generation=1, evidence_digest=EV1)
        replay = self.c2.begin(_att("a1"), policy_revision=1, stop_generation=1, evidence_digest=EV1)
        self.assertFalse(replay.launch_granted)
        self.assertEqual(replay.lease.state, LeaseState.STARTING)
        self.assertFalse(self._reserve(self.c2, _att("a2"), _job("j1")).ok)

    def test_concurrent_begin_has_one_actionable_permission(self) -> None:
        self._reserve(self.c1, _att("a1"), _job("j1"))

        def launch(i):
            store = self.c1 if i % 2 == 0 else self.c2
            return store.begin(_att("a1"), policy_revision=1, stop_generation=1,
                               evidence_digest=EV1).launch_granted

        with ThreadPoolExecutor(max_workers=4) as workers:
            self.assertEqual(sum(workers.map(launch, range(8))), 1)

    def test_terminal_reference_requires_bound_verification(self) -> None:
        verified = LeaseStore(
            self.db_path, clock=self.clock,
            terminal_verifier=lambda lease, digest:
                lease.attempt_id == _att("a1")
                and lease.evidence_digest == lease_evidence_digest(EV1, lease.attempt_id, lease.job_id)
                and digest == TERMINAL,
        )
        self._reserve(self.c1, _att("a1"), _job("j1"))
        self.c1.begin(_att("a1"), policy_revision=1, stop_generation=1, evidence_digest=EV1)
        self._reserve(self.c1, _att("other"), _job("j2"), pool_id="pool-b", slot_id="s2")
        self.c1.begin(_att("other"), policy_revision=1, stop_generation=1, evidence_digest=EV1)
        for store, attempt, digest in (
            (self.c1, _att("a1"), TERMINAL),
            (verified, _att("a1"), "pid:42"),
            (verified, _att("a1"), EV_OTHER),
            (verified, _att("other"), TERMINAL),
        ):
            receipt = store.release(attempt, terminal_ref=digest)
            self.assertEqual(receipt.hold.cause, HoldCause.TERMINAL_UNVERIFIED)
        self.assertEqual(self.c1.get_lease(_att("a1")).state, LeaseState.STARTING)
        self.assertFalse(self._reserve(self.c1, _att("a2"), _job("j3"), host_id="other-host").ok)
        self.assertTrue(verified.release(_att("a1"), terminal_ref=TERMINAL).released)
        replay = self.c2.release(_att("a1"), terminal_ref=TERMINAL)
        self.assertTrue(replay.ok and not replay.released)
        self.assertFalse(verified.release(_att("a1"), terminal_ref=EV_OTHER).ok)

    def test_stop_committed_before_begin_ack_holds_permission(self) -> None:
        self._reserve(self.c1, _att("a1"), _job("j1"))
        stop_store = self.c2

        class DelayedAck(LeaseStore):
            @contextmanager
            def _tx(self, *, immediate, create=False):
                with super()._tx(immediate=immediate, create=create) as conn:
                    yield conn
                if immediate:
                    stop_store.advance_fence(
                        expected_policy_revision=1, expected_stop_generation=1,
                        policy_revision=1, stop_generation=2,
                    )

        result = DelayedAck(self.db_path, clock=self.clock).begin(
            _att("a1"), policy_revision=1, stop_generation=1, evidence_digest=EV1,
        )
        self.assertFalse(result.launch_granted)
        self.assertEqual(result.hold.cause, HoldCause.STALE_FENCE)
        self.assertEqual(self.c1.get_lease(_att("a1")).state, LeaseState.STARTING)

    def test_unknown_trigger_blocks_state_transition(self) -> None:
        self._reserve(self.c1, _att("a1"), _job("j1"))
        with closing(sqlite3.connect(self.db_path)) as conn:
            with conn:
                conn.execute("CREATE TRIGGER unexpected AFTER UPDATE ON leases BEGIN SELECT 1; END")
        with self.assertRaises(LeaseSchemaError):
            self.c2.begin(_att("a1"), policy_revision=1, stop_generation=1, evidence_digest=EV1)

    def test_clock_advances_while_waiting_for_transaction(self) -> None:
        class ContendedStore(LeaseStore):
            def __init__(self, path: Path, *, clock: FakeClock, on_tx_yield) -> None:
                super().__init__(path, clock=clock)
                self._on_tx_yield = on_tx_yield

            @contextmanager
            def _tx(self, *, immediate: bool, create: bool = False):
                with super()._tx(immediate=immediate, create=create) as conn:
                    self._on_tx_yield()
                    yield conn

        def advance_past_deadline() -> None:
            self.clock.t = 1010

        contended_reserve = ContendedStore(self.db_path, clock=self.clock, on_tx_yield=advance_past_deadline)
        r = self._reserve(contended_reserve, _att("w1"), _job("jw1"), valid_until=1010)
        self.assertFalse(r.ok)
        self.assertEqual(r.hold.cause, HoldCause.EXPIRED)  # type: ignore[union-attr]
        self.assertIsNone(self.c1.get_lease(_att("w1")))

        self.clock.t = 1000
        self.assertTrue(self._reserve(self.c1, _att("w2"), _job("jw2"), valid_until=1010).created)
        contended_begin = ContendedStore(self.db_path, clock=self.clock, on_tx_yield=advance_past_deadline)
        b = contended_begin.begin(_att("w2"), policy_revision=1, stop_generation=1, evidence_digest=EV1)
        self.assertFalse(b.ok)
        self.assertFalse(b.launch_granted)
        self.assertEqual(b.hold.cause, HoldCause.EXPIRED)  # type: ignore[union-attr]
        self.assertEqual(self.c1.get_lease(_att("w2")).state, LeaseState.EXPIRED)  # type: ignore[union-attr]

    def test_elapsed_at_ack_hold_after_committed_begin(self) -> None:
        self._reserve(self.c1, _att("ack1"), _job("j-ack"), valid_until=1010)
        ticks = iter([1005, 1010])
        store = LeaseStore(self.db_path, clock=lambda: next(ticks))
        b = store.begin(_att("ack1"), policy_revision=1, stop_generation=1, evidence_digest=EV1)
        self.assertFalse(b.ok)
        self.assertFalse(b.launch_granted)
        self.assertEqual(b.hold.cause, HoldCause.EXPIRED)  # type: ignore[union-attr]
        self.assertIsNotNone(b.lease)
        self.assertEqual(b.lease.state, LeaseState.STARTING)  # type: ignore[union-attr]
        self.assertEqual(self.c1.get_lease(_att("ack1")).state, LeaseState.STARTING)  # type: ignore[union-attr]

    def test_exact_index_schema_missing_rejected(self) -> None:
        with closing(sqlite3.connect(self.db_path)) as conn:
            with conn:
                conn.execute("DROP INDEX idx_active_job")
        with self.assertRaises(LeaseSchemaError):
            self.c2.initialize(1, 1)
        with self.assertRaises(LeaseSchemaError):
            self.c2.get_metadata()

        with closing(sqlite3.connect(self.db_path)) as conn:
            with conn:
                conn.execute("CREATE INDEX idx_active_job ON leases(job_id)")
        with self.assertRaises(LeaseSchemaError):
            self.c2.initialize(1, 1)

    def test_read_of_absent_creates_no_file(self) -> None:
        absent = Path(self._tmp.name) / "absent.sqlite3"
        absent_store = LeaseStore(absent, clock=self.clock)
        with self.assertRaises((LeaseSchemaError, sqlite3.OperationalError)):
            absent_store.get_metadata()
        self.assertFalse(absent.exists())
        with self.assertRaises((LeaseSchemaError, sqlite3.OperationalError)):
            absent_store.get_lease(_att("a1"))
        self.assertFalse(absent.exists())

    def test_stale_mutation_zero_effects_including_no_sweep(self) -> None:
        self.assertTrue(self._reserve(self.c1, _att("e1"), _job("j1"), valid_until=1010).created)
        self.clock.t = 1010

        stale_fence = self._reserve(self.c2, _att("e2"), _job("j2"), valid_until=1050, policy_revision=99, stop_generation=1)
        self.assertFalse(stale_fence.ok)
        self.assertEqual(stale_fence.hold.cause, HoldCause.STALE_FENCE)  # type: ignore[union-attr]
        e1_after_fence = self.c1.get_lease(_att("e1"))
        self.assertIsNotNone(e1_after_fence)
        self.assertEqual(e1_after_fence.state, LeaseState.RESERVED)  # type: ignore[union-attr]
        self.assertIsNone(e1_after_fence.terminal_ref)  # type: ignore[union-attr]

        expired_req = self._reserve(self.c2, _att("e3"), _job("j2"), valid_until=1010, policy_revision=1, stop_generation=1)
        self.assertFalse(expired_req.ok)
        self.assertEqual(expired_req.hold.cause, HoldCause.EXPIRED)  # type: ignore[union-attr]
        e1_after_expired = self.c1.get_lease(_att("e1"))
        self.assertEqual(e1_after_expired.state, LeaseState.RESERVED)  # type: ignore[union-attr]
        self.assertIsNone(e1_after_expired.terminal_ref)  # type: ignore[union-attr]

    def test_input_validation_clocks_epochs_identifiers_and_digests(self) -> None:
        for bad_id in ("", "   ", " a1", "a1 "):
            with self.assertRaises(ValueError):
                self._reserve(self.c1, bad_id, _job("j1"))

        for bad_digest in ("ev1", EV1.upper(), EV1[:-1], EV1 + "0", "g" * 64, EV1 + "\n"):
            with self.assertRaises(ValueError):
                self._reserve(self.c1, _att("a-bad-dig"), _job("j1"), evidence_digest=bad_digest)
            with self.assertRaises(ValueError):
                self.c1.begin(_att("a-bad-dig"), policy_revision=1, stop_generation=1, evidence_digest=bad_digest)

        with self.assertRaises(ValueError):
            self._reserve(self.c1, _att("a-ovf"), _job("j1"), valid_until=1 << 63)
        with self.assertRaises(ValueError):
            self.c1.advance_fence(
                expected_policy_revision=1, expected_stop_generation=1,
                policy_revision=1 << 63, stop_generation=1,
            )

        for bad_clock in (float("nan"), float("inf"), -1, True, 1 << 63):
            bad_store = LeaseStore(self.db_path, clock=lambda v=bad_clock: v)  # type: ignore[arg-type]
            with self.assertRaises(ValueError):
                self._reserve(bad_store, _att("a-bad-clk"), _job("j1"))

    def test_cycle19b_reserve_refuses_starting_lease(self) -> None:
        self._reserve(self.c1, _att("a-c19b"), _job("j-c19b"))
        begun = self.c1.begin(_att("a-c19b"), policy_revision=1, stop_generation=1, evidence_digest=EV1)
        self.assertTrue(begun.launch_granted)
        retry = self._reserve(self.c2, _att("a-c19b"), _job("j-c19b"))
        self.assertFalse(retry.ok)
        self.assertEqual(retry.hold.cause, HoldCause.CONFLICT)  # type: ignore[union-attr]
        # Control: a fresh RESERVED lease still succeeds.
        ctrl = self._reserve(self.c2, _att("a-c19b-ctrl"), _job("j-c19b-ctrl"), pool_id="pool-b", host_id="h2", slot_id="s2")
        self.assertTrue(ctrl.ok)


def setUpModule():
    from tools.swarmharness.test_scheduler_fixture import SchedulerFixture
    global _scheduler_fixture
    _scheduler_fixture = SchedulerFixture()


def tearDownModule():
    _scheduler_fixture.close()


if __name__ == "__main__":
    unittest.main()
