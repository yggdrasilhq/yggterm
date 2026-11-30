from copy import deepcopy
import os
from pathlib import Path
import sqlite3
from contextlib import closing
import tempfile
import unittest

from .auth_run_admission import AdmissionController
from .auth_run_lease import HoldCause, LeaseState, LeaseStore

NOW = 1_700_000_000


def binding(number):
    return dict(binding_id=f"binding-{number}", harness="codex", provider="openai",
                pool_id=f"pool-{number}", host_id=f"host-{number}", account_id=f"account-{number}")


def observation(identity, **overrides):
    return {**identity, "auth": "valid", "capacity": "available", "observed_at": NOW,
            "valid_until": NOW + 120, "reset_at": None, **overrides}


def packet():
    first, second = binding(1), binding(2)
    return dict(current=first["binding_id"], candidates=[first, second],
                observations=[observation(first), observation(second)], pool_witnesses=[],
                slots={"binding-1": "slot-1", "binding-2": "slot-2"},
                policy_revision=1, stop_generation=0)


class AdmissionTests(unittest.TestCase):
    def setUp(self):
        root = Path(os.environ.get("TMPDIR") or Path.home() / ".ygg" / "scratchpad")
        root.mkdir(parents=True, exist_ok=True)
        scratch = tempfile.TemporaryDirectory(dir=root)
        self.addCleanup(scratch.cleanup)
        self.now = NOW
        self.path = Path(scratch.name) / "leases.sqlite"
        self.store = LeaseStore(self.path, clock=lambda: self.now)
        self.store.initialize(1, 0)
        self.controller = AdmissionController(self.store, clock=lambda: float(self.now))

    def test_keep_reserve_begin_and_lost_reply(self):
        request = packet()
        self.assertFalse(self.controller.begin("attempt", "job", request).launch_granted)
        reserved = self.controller.reserve("attempt", "job", request)
        self.assertEqual(reserved.decision.action, "keep")
        self.assertTrue(reserved.reservation.ok)
        self.assertFalse(reserved.launch_granted)
        self.assertTrue(self.controller.begin("attempt", "job", request).launch_granted)
        self.assertFalse(self.controller.begin("attempt", "job", request).launch_granted)

    def test_five_hour_wall_chooses_alternate_without_extending_evidence(self):
        request = packet()
        request["observations"][0].update(capacity="exhausted", reset_at=NOW + 5 * 3600)
        result = self.controller.reserve("attempt", "job", request)
        self.assertEqual(result.decision.action, "reserve_alternate")
        self.assertEqual(result.reservation.lease.pool_id, "pool-2")
        self.assertEqual(result.reservation.lease.valid_until, NOW + 120)
        self.assertTrue(self.controller.begin("attempt", "job", request).launch_granted)

    def test_report_from_shared_pool_holds_despite_alternate(self):
        request = packet()
        request["observations"][0].update(capacity="exhausted", reset_at=NOW + 18000)
        witness = {**binding(1), "binding_id": "witness", "host_id": "host-3"}
        request["pool_witnesses"] = [witness]
        request["observations"].append(observation(witness))
        result = self.controller.reserve("attempt", "job", request)
        self.assertEqual(result.decision.reason, "contradictory_evidence")
        self.assertIsNone(self.store.get_lease("attempt"))

    def test_modified_slot_or_job_cannot_start(self):
        request = packet()
        self.controller.reserve("attempt", "job", request)
        different = deepcopy(request)
        different["slots"]["binding-1"] = "slot-3"
        for job, candidate in (("job", different), ("different-job", request)):
            result = self.controller.begin("attempt", job, candidate)
            self.assertEqual(result.reservation.hold.cause, HoldCause.EVIDENCE_MISMATCH)
            self.assertFalse(result.launch_granted)
        self.assertTrue(self.controller.begin("attempt", "job", request).launch_granted)

    def test_exact_reset_and_changed_fence(self):
        request = packet()
        request["observations"][0].update(
            capacity="exhausted", reset_at=NOW + 60, valid_until=NOW + 60)
        self.controller.reserve("attempt", "job", request)
        self.now = NOW + 60
        self.assertFalse(self.controller.begin("attempt", "job", request).launch_granted)
        self.assertEqual(self.store.get_lease("attempt").state, LeaseState.EXPIRED)
        self.now = NOW
        self.controller.reserve("another-attempt", "job", request)
        self.store.advance_fence(expected_policy_revision=1, expected_stop_generation=0,
                                 policy_revision=1, stop_generation=1)
        result = self.controller.begin("another-attempt", "job", request)
        self.assertEqual(result.reservation.hold.cause, HoldCause.STALE_FENCE)

    def test_expiry_observed_before_clock_rollback_is_durable(self):
        request = packet()
        self.controller.reserve("attempt", "job", request)
        self.now = NOW + 120
        self.assertFalse(self.controller.begin("attempt", "job", request).launch_granted)
        self.now = NOW
        reopened = LeaseStore(self.path, clock=lambda: self.now)
        controller = AdmissionController(reopened, clock=lambda: self.now)
        self.assertFalse(controller.begin("attempt", "job", request).launch_granted)
        self.assertEqual(reopened.get_lease("attempt").state, LeaseState.EXPIRED)

    def test_both_refusals_keep_clock_sample_across_sqlite_lock(self):
        request = packet()
        for name in ("reserve", "begin"):
            with self.subTest(operation=name):
                self.controller.reserve(name, "job", request)

                def roll_back():
                    self.now = NOW
                    return NOW + 120

                changed_clock = AdmissionController(self.store, clock=roll_back)
                refused = getattr(changed_clock, name)(name, "job", request)
                self.assertFalse(refused.launch_granted)
                self.assertEqual(self.store.get_lease(name).state, LeaseState.EXPIRED)
                self.assertFalse(self.controller.begin(name, "job", request).launch_granted)

    def test_digest_alone_cannot_cover_inconsistent_stored_fields(self):
        request = packet()
        self.controller.reserve("attempt", "job", request)
        for column, changed, original in (
            ("job_id", "another-job", "job"), ("slot_id", "another-slot", "slot-1"),
            ("binding_id", "binding-2", "binding-1"), ("valid_until", NOW + 121, NOW + 120),
        ):
            with self.subTest(column=column), closing(sqlite3.connect(self.path)) as db:
                with db:
                    db.execute(f"UPDATE leases SET {column} = ?", (changed,))
                self.assertFalse(self.controller.begin("attempt", "job", request).launch_granted)
                self.assertEqual(self.store.get_lease("attempt").state, LeaseState.RESERVED)
                with db:
                    db.execute(f"UPDATE leases SET {column} = ?", (original,))
        self.assertTrue(self.controller.begin("attempt", "job", request).launch_granted)

    def test_future_evidence_or_display_cannot_admit(self):
        request = packet()
        request["observations"][1]["observed_at"] = NOW + 1
        self.assertEqual(self.controller.reserve("attempt", "job", request).decision.reason,
                         "future_observation")
        self.assertIsNone(self.store.get_lease("attempt"))
        with self.assertRaises(ValueError):
            self.controller.reserve("attempt", "job", {
                "freshness": "unverified", "source": "antigravity_headless_usage", "buckets": {},
            })

    def test_age_boundary_cutoff(self):
        request = packet()
        request["observations"][0]["observed_at"] = NOW - 300
        result = self.controller.reserve("attempt", "job", request)
        self.assertEqual(result.reservation.lease.valid_until, NOW + 1)
        self.now = NOW + 1
        self.assertFalse(self.controller.begin("attempt", "job", request).launch_granted)
