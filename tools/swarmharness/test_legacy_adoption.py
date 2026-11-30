#!/usr/bin/env python3
"""Legacy-chain adoption controls for session_review (candidate, PUB-R7-01 disposition).

Hermetic: every root lives under a temporary HOME, the legacy chains are invented by SHAPE
only, and the owner authority is an invented HMAC key. Nothing reads or writes a production
swarm store, a real control key, or a credential. Run from the candidate directory:
    HOME=<sandbox> python3 -B -m unittest swarmharness.test_legacy_adoption
"""
import fcntl
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
_SANDBOX = tempfile.mkdtemp(prefix="legacy-adoption-home-")
os.environ["HOME"] = _SANDBOX  # every default root expands under the sandbox

from . import session_review as sr  # noqa: E402

KEY = b"invented-legacy-adoption-test-key"
RID = "legacy-adoption-fixture-0001"


class Crash(RuntimeError):
    """Injected crash between two adoption entries."""


def _legacy_append(path, seq, prev, row):
    """A pre-intake writer: chain line only, no tip intake exists for it."""
    row = dict(row, seq=seq, prev_hash=prev)
    row["record_hash"] = sr._sha(sr._canonical({k: v for k, v in row.items()
                                                 if k != "record_hash"}))
    with open(path, "a") as f:
        f.write(json.dumps(row, sort_keys=True) + "\n")
    return row


def _build_legacy(base, rid, n):
    """n invented legacy rows: one review_opened then n-1 snapshots."""
    path = Path(base) / f"{rid}.jsonl"
    last = _legacy_append(path, 0, sr._GENESIS, dict(
        kind="review_opened", review_id=rid,
        worker={"harness": "legacy-fixture", "native_uuid": "00000000-0000-4000-8000-000000000000"},
        acceptance_criteria=["criterion alpha"], tier="full", exemption_receipt=None,
        config_digest=None, editor_binding=None, at="2026-11-10T00:00:00Z"))
    for k in range(1, n):
        last = _legacy_append(path, k, last["record_hash"], dict(
            kind="snapshot_staged", round=k, subject_digest="a" * 64,
            subject_manifest={"kind": "payload", "sha256": "b" * 64},
            base_revision=None, evidence_manifest=[], completion_claim="legacy claim",
            at="2026-11-10T00:00:%02dZ" % k))
    return path


class LegacyAdoptionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="case-", dir=_SANDBOX))
        self.base = self.tmp / "reviews"
        self.base.mkdir(mode=0o700)
        self.tips = self.tmp / "review-tips"
        self.key_path = self.tmp / "invented.key"
        self.key_path.write_bytes(KEY)
        self.verifier = sr.hmac_adoption_verifier(self.key_path)

    # helpers --------------------------------------------------------------
    def review(self, rid=RID):
        return sr.SessionReview(rid, self.base, tips_root=self.tips)

    def receipt(self, rid=RID, length=None):
        rows = self.review(rid).rows
        n = len(rows) if length is None else length
        return sr.adoption_receipt(rid, rows[0], n, rows[n - 1]["record_hash"], key=KEY)

    def intake_bytes(self, rid=RID):
        path = sr._intake_path(rid, self.base, self.tips)
        return path.read_bytes() if path.exists() else None

    def intake_entries(self, rid=RID):
        return sr._read_intake_file(rid, sr._intake_path(rid, self.base, self.tips))

    def assert_writers_hold(self, rid=RID):
        review = self.review(rid)
        with self.assertRaises(sr.ReviewTipIntakeError):
            review.stop_owner("must not be recordable while held")
        with self.assertRaises(sr.ReviewTipIntakeError):
            sr.review_tip_from_intake(rid, self.base, self.tips)

    # controls -------------------------------------------------------------
    def test_no_verifier_holds_and_writes_nothing(self):
        _build_legacy(self.base, RID, 2)
        review = self.review()
        with self.assertRaises(sr.LegacyAdoptionHold) as cm:
            review.adopt_legacy(RID, authority_receipt=self.receipt())
        self.assertEqual(cm.exception.reason, "authority_unverified")
        self.assertIsNone(self.intake_bytes())
        with self.assertRaises(sr.ReviewTipIntakeError) as tip:
            review.adoption_state()
        self.assertEqual(tip.exception.reason, "absent")
        self.assert_writers_hold()

    def test_receipt_for_a_prefix_is_refused_and_writes_nothing(self):
        _build_legacy(self.base, RID, 3)
        stale = self.receipt(length=2)  # authorises a shorter history than exists
        with self.assertRaises(sr.LegacyAdoptionHold) as cm:
            self.review().adopt_legacy(RID, authority_receipt=stale,
                                       adoption_verifier=self.verifier)
        self.assertEqual(cm.exception.reason, "authority_unverified")
        self.assertIsNone(self.intake_bytes())
        self.assert_writers_hold()

    def test_receipt_for_another_review_is_refused(self):
        _build_legacy(self.base, RID, 2)
        with self.assertRaises(sr.LegacyAdoptionHold) as cm:
            self.review().adopt_legacy("some-other-review-0002", authority_receipt=self.receipt(),
                                       adoption_verifier=self.verifier)
        self.assertEqual(cm.exception.reason, "authority_unverified")
        self.assertIsNone(self.intake_bytes())

    def test_fresh_control_is_native_and_refuses_adoption(self):
        genuine = sr.SessionReview.create(
            worker={"harness": "fresh", "native_uuid": "00000000-0000-4000-8000-000000000001"},
            acceptance_criteria=["criterion alpha"], base=self.base, review_id="fresh-control-0001",
            tips_root=self.tips)
        genuine.stage_snapshot(subject="fresh payload", completion_claim="fresh claim")
        self.assertEqual(genuine.adoption_state(), "native")
        before = self.intake_bytes("fresh-control-0001")
        receipt = sr.adoption_receipt("fresh-control-0001", genuine.rows[0], len(genuine.rows),
                                      genuine.rows[-1]["record_hash"], key=KEY)
        with self.assertRaises(sr.LegacyAdoptionHold) as cm:
            genuine.adopt_legacy("fresh-control-0001", authority_receipt=receipt,
                                 adoption_verifier=self.verifier)
        self.assertEqual(cm.exception.reason, "existing_intake")
        self.assertEqual(self.intake_bytes("fresh-control-0001"), before)
        self.assertEqual(genuine.adoption_state(), "native")

    def test_active_intake_is_never_adopted_over(self):
        _build_legacy(self.base, RID, 2)
        review = self.review()
        review.adopt_legacy(RID, authority_receipt=self.receipt(),
                            adoption_verifier=self.verifier)
        other = sr.adoption_receipt(RID, review.rows[0], 2, review.rows[-1]["record_hash"],
                                    key=b"a-different-invented-key")
        before = self.intake_bytes()
        with self.assertRaises(sr.LegacyAdoptionHold) as cm:
            review.adopt_legacy(RID, authority_receipt=other, adoption_verifier=lambda *a: True)
        self.assertEqual(cm.exception.reason, "existing_intake")
        self.assertEqual(self.intake_bytes(), before)

    def test_complete_adoption_then_owner_stop_and_restart(self):
        _build_legacy(self.base, RID, 3)
        report = self.review().adopt_legacy(RID, authority_receipt=self.receipt(),
                                            adoption_verifier=self.verifier)
        self.assertEqual((report["written"], report["resumed_from"], report["chain_length"]),
                         (3, 0, 3))
        entries = self.intake_entries()
        self.assertEqual([e["chain_seq"] for e in entries], [0, 1, 2])
        self.assertTrue(all(e["adopted"] is True for e in entries))
        self.assertEqual(self.review().adoption_state(), "adopted")
        # The owner stop is recordable after adoption, from a fresh instance (a restart).
        self.review().stop_owner("owner stops the adopted legacy review")
        stopped = sr.review_tip_from_intake(RID, self.base, self.tips)
        self.assertEqual((stopped["record_kind"], stopped["chain_seq"]), ("resolution", 3))
        self.assertEqual(self.review().resolve()["outcome"], "OWNER_STOPPED")
        # Subsequent writes never clear the marker: it is a property of the whole history.
        fresh = sr.SessionReview(RID, self.base, tips_root=self.tips)
        self.assertEqual(fresh.adoption_state(), "adopted")
        self.assertFalse(self.intake_entries()[-1].get("adopted", False))

    def test_crash_mid_pass_restart_resumes_contiguously(self):
        _build_legacy(self.base, RID, 3)
        def crash_at_one(self_, index):
            if index == 1:
                raise Crash(index)
        with mock.patch.object(sr.SessionReview, "_adoption_checkpoint", crash_at_one):
            with self.assertRaises(Crash):
                self.review().adopt_legacy(RID, authority_receipt=self.receipt(),
                                           adoption_verifier=self.verifier)
        # Restart: the partial intake holds every writer and verifier, and publication sees adoption.
        self.assertEqual([e["chain_seq"] for e in self.intake_entries()], [0])
        self.assertEqual(self.review().adoption_state(), "adopted")
        self.assert_writers_hold()
        report = self.review().adopt_legacy(RID, authority_receipt=self.receipt(),
                                            adoption_verifier=self.verifier)
        self.assertEqual((report["resumed_from"], report["written"]), (1, 2))
        self.assertEqual([e["chain_seq"] for e in self.intake_entries()], [0, 1, 2])
        self.review().stop_owner("owner stops after resumed adoption")
        self.assertEqual(self.review().resolve()["outcome"], "OWNER_STOPPED")

    def test_crash_before_first_entry_leaves_no_intake_and_restart_adopts(self):
        _build_legacy(self.base, RID, 2)
        def crash_at_zero(self_, index):
            raise Crash(index)
        with mock.patch.object(sr.SessionReview, "_adoption_checkpoint", crash_at_zero):
            with self.assertRaises(Crash):
                self.review().adopt_legacy(RID, authority_receipt=self.receipt(),
                                           adoption_verifier=self.verifier)
        self.assertFalse(self.intake_entries())
        self.assert_writers_hold()
        report = self.review().adopt_legacy(RID, authority_receipt=self.receipt(),
                                            adoption_verifier=self.verifier)
        self.assertEqual(report["written"], 2)

    def test_torn_entry_after_crash_holds_and_is_not_truncated(self):
        _build_legacy(self.base, RID, 3)
        def crash_at_one(self_, index):
            if index == 1:
                raise Crash(index)
        with mock.patch.object(sr.SessionReview, "_adoption_checkpoint", crash_at_one):
            with self.assertRaises(Crash):
                self.review().adopt_legacy(RID, authority_receipt=self.receipt(),
                                           adoption_verifier=self.verifier)
        path = sr._intake_path(RID, self.base, self.tips)
        with open(path, "a") as f:
            f.write('{"intake_seq": 1, "tor')  # a torn append from a dying process
        before = path.read_bytes()
        with self.assertRaises(sr.LegacyAdoptionHold) as cm:
            self.review().adopt_legacy(RID, authority_receipt=self.receipt(),
                                       adoption_verifier=self.verifier)
        self.assertEqual(cm.exception.reason, "intake_corrupt")
        self.assertEqual(path.read_bytes(), before)
        with self.assertRaises(sr.ReviewTipIntakeError):
            self.review().adoption_state()

    def test_chain_grown_after_partial_pass_holds_without_writing(self):
        path = _build_legacy(self.base, RID, 3)
        def crash_at_one(self_, index):
            if index == 1:
                raise Crash(index)
        with mock.patch.object(sr.SessionReview, "_adoption_checkpoint", crash_at_one):
            with self.assertRaises(Crash):
                self.review().adopt_legacy(RID, authority_receipt=self.receipt(),
                                           adoption_verifier=self.verifier)
        last = self.review().rows[-1]
        _legacy_append(path, 3, last["record_hash"], dict(
            kind="snapshot_staged", round=3, subject_digest="c" * 64,
            subject_manifest={"kind": "payload", "sha256": "d" * 64}, base_revision=None,
            evidence_manifest=[], completion_claim="late legacy", at="2026-11-10T00:00:03Z"))
        before = self.intake_bytes()
        with self.assertRaises(sr.LegacyAdoptionHold) as cm:
            self.review().adopt_legacy(RID, authority_receipt=self.receipt(length=3),
                                       adoption_verifier=self.verifier)
        self.assertEqual(cm.exception.reason, "authority_unverified")
        self.assertEqual(self.intake_bytes(), before)
        self.assertEqual(self.review().adoption_state(), "adopted")

    def test_writer_in_flight_holds_without_waiting(self):
        _build_legacy(self.base, RID, 2)
        lock_path = Path(str(sr.SessionReview(RID, self.base, tips_root=self.tips).path) + ".lock")
        with open(lock_path, "a+") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            with self.assertRaises(sr.LegacyAdoptionHold) as cm:
                self.review().adopt_legacy(RID, authority_receipt=self.receipt(),
                                           adoption_verifier=self.verifier)
            fcntl.flock(held, fcntl.LOCK_UN)
        self.assertEqual(cm.exception.reason, "writer_in_flight")
        self.assertIsNone(self.intake_bytes())

    def test_completed_adoption_is_idempotent_and_never_reenrols(self):
        _build_legacy(self.base, RID, 2)
        self.review().adopt_legacy(RID, authority_receipt=self.receipt(),
                                   adoption_verifier=self.verifier)
        before = self.intake_bytes()
        report = self.review().adopt_legacy(RID, authority_receipt=self.receipt(),
                                            adoption_verifier=self.verifier)
        self.assertEqual((report["written"], report["resumed_from"]), (0, 2))
        self.assertEqual(self.intake_bytes(), before)
        with self.assertRaises(ValueError):
            sr.SessionReview.create(
                worker={"harness": "x", "native_uuid": "00000000-0000-4000-8000-000000000002"},
                acceptance_criteria=["criterion alpha"], base=self.base, review_id=RID,
                tips_root=self.tips)

    def test_name_mismatch_refuses_before_any_io(self):
        _build_legacy(self.base, RID, 2)
        with self.assertRaises(sr.LegacyAdoptionHold):
            self.review().adopt_legacy("another-id-0003", authority_receipt=self.receipt(),
                                       adoption_verifier=self.verifier)
        self.assertIsNone(self.intake_bytes())

    def test_verifier_exception_is_a_hold(self):
        _build_legacy(self.base, RID, 2)
        def broken(*args):
            raise OSError("authority unavailable")
        with self.assertRaises(sr.LegacyAdoptionHold) as cm:
            self.review().adopt_legacy(RID, authority_receipt=self.receipt(),
                                       adoption_verifier=broken)
        self.assertEqual(cm.exception.reason, "authority_unverified")
        self.assertIsNone(self.intake_bytes())


if __name__ == "__main__":
    unittest.main()
