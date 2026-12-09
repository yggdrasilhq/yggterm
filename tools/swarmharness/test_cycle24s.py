"""Cycle 24 part S: delta-23 items 1 and 17.

Every identity here is invented. Each test names the delta-23 item it answers.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from . import composer_review as cr
from . import m1_composer_adapter as adapter
from . import test_composer_managed_dispatch as dispatch_tests
from .test_cycle23p import _Tick
from .test_m1_batch_guard import reviewed_state


# --- item 1 (B2): a directory fsync ERROR after the marker rename never rolls back ---


class Item1RetractionIsMismatchOnly(unittest.TestCase):
    """RUNTIME-ENFORCED: the one API that can retract the marker refuses, before
    reading or touching it, every input that is not a confirmed ``Mismatch``,
    including the sync-error licence the review named (exact attempted bytes)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.marker = Path(self.tmp.name) / "dispatch.json"
        self.marker.write_bytes(b'{"batch": "b", "status": "advisory-ok"}\n')
        patcher = mock.patch.object(cr, "MARKER", self.marker)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_item1_non_mismatch_inputs_refuse_and_leave_the_marker(self):
        before = self.marker.read_bytes()
        bypasses = [
            ((), {"verification": None}),
            ((), {"verification": cr.Retryable("evidence_unreadable")}),
            ((), {"verification": cr.Verified(None)}),
            ((), {"verification": "mismatch"}),
        ]
        for args, kwargs in bypasses:
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                cr._retract_marker("b", *args, **kwargs)
        # the cycle-23 sync-error licence: retract the exact attempted bytes
        with self.assertRaises(TypeError):
            cr._retract_marker("b", attempted=before)
        with self.assertRaises(TypeError):
            cr._retract_marker("b")
        self.assertEqual(self.marker.read_bytes(), before)
        self.assertFalse(hasattr(cr, "_rollback_marker_exact_bytes"))

    def test_item1_a_confirmed_mismatch_still_retracts(self):
        cr._mismatch_gate(cr.Mismatch("invented"), "retract", batch="b")
        self.assertEqual(json.loads(self.marker.read_text())["status"], "storage-uncommitted")

# --- item 17 (N1): downstream consumers bind to the ACCEPTED basis ------------------

class Item17ConsumerBindsTheAcceptedBasis(_Tick):
    """A managed run accepts a snapshot of the miners' outbox; ``outbox.jsonl`` may
    legitimately grow afterwards (and a retired mirror file may linger). The
    downstream reader must still load the accepted batch, bound to the digest the
    acceptance recorded."""

    def _accepted_state(self, name):
        rc, emitted, marker, _f, state = self._fresh_run(name)
        self.assertEqual(rc, 0, emitted)
        self.assertEqual(marker.get("status"), "advisory-ok")
        return state, marker

    def _load(self, state):
        with dispatch_tests.fixture_terminal_attempt():
            return adapter.load_reviewed_batch(state, dispatch_tests.fixture_read_authority())

    def test_item17_a_late_legacy_append_does_not_invalidate_an_accepted_batch(self):
        state, marker = self._accepted_state("late-append")
        first = self._load(state)
        self.assertEqual(first["outbox_sha256"], marker["acceptance"]["outbox_sha256"])
        with (state / "outbox.jsonl").open("ab") as legacy:       # an unlocked legacy miner
            legacy.write(b'{"kind": "claim_proposal", "invented": "late"}\n')
        again = self._load(state)
        self.assertEqual(again["batch"], first["batch"])
        self.assertEqual(again["outbox_sha256"], marker["acceptance"]["outbox_sha256"])

    def test_item17_neither_live_outbox_file_is_read_by_the_consumer(self):
        state, marker = self._accepted_state("no-live-read")
        (state / "outbox.jsonl").unlink()
        (state / cr.MANAGED_OUTBOX_NAME).write_bytes(b'{"invented": "next mirror"}\n')
        loaded = self._load(state)
        self.assertEqual(loaded["outbox_sha256"], marker["outbox_sha256"])

    def test_item17_a_verdict_not_covering_the_accepted_basis_holds(self):
        # negative control: the comparison against the accepted basis is live
        state, _marker = self._accepted_state("other-basis")
        real = cr.read_accepted_verdict

        def other_basis(**kwargs):
            text, _basis = real(**kwargs)
            return text, "0" * 64
        with mock.patch.object(cr, "read_accepted_verdict", side_effect=other_basis), \
                self.assertRaises(adapter.Hold) as held:
            self._load(state)
        self.assertEqual(held.exception.code, "batch_identity_mismatch")


class Item17AcceptedBasisDoor(unittest.TestCase):
    def test_item17_an_acceptance_that_does_not_bind_the_marker_basis_refuses(self):
        good = "a" * 64
        cases = {
            "no acceptance": {"outbox_sha256": good},
            "acceptance names another outbox": {"outbox_sha256": good,
                                                "acceptance": {"outbox_sha256": "b" * 64}},
            "not a digest": {"outbox_sha256": "x", "acceptance": {"outbox_sha256": "x"}},
        }
        with mock.patch.object(cr, "read_managed_artifact", return_value="{}"):
            for name, marker in cases.items():
                with self.subTest(name), self.assertRaises(ValueError):
                    cr.read_accepted_verdict(marker=marker, state_root="unused",
                                             receipt_authority=None)
            self.assertEqual(cr.read_accepted_verdict(
                marker={"outbox_sha256": good, "acceptance": {"outbox_sha256": good}},
                state_root="unused", receipt_authority=None), ("{}", good))

    def test_item17_the_fixture_reviewed_state_survives_a_late_append(self):
        with tempfile.TemporaryDirectory() as d:
            base = Path(d)
            first = reviewed_state(base, "fixture")
            with (base / "fixture" / "outbox.jsonl").open("ab") as legacy:
                legacy.write(b'{"invented": "late"}\n')
            with dispatch_tests.fixture_terminal_attempt():
                again = adapter.load_reviewed_batch(base / "fixture",
                                                    dispatch_tests.fixture_read_authority())
            self.assertEqual(again["outbox_sha256"], first["outbox_sha256"])


class Item17NoConsumerReadsALiveOutbox(unittest.TestCase):
    """STRUCTURAL: ``read_accepted_verdict`` is the one door that yields both the
    verified verdict and its basis. A consumer that hashed a live outbox instead would
    have to name it, which a plain name search finds."""

    LIVE_OUTBOX_NAMES = tuple(re.compile(p) for p in (
        r"outbox\.jsonl", r"\bOUTBOX\b", r"\bMANAGED_OUTBOX_NAME\b",
        r"\b_managed_outbox_path\b", r"\b_basis_path\b", r"managed-outbox"))
    # the review itself (which produces the basis) and the miners (which write it)
    PRODUCERS = {"composer_review.py", "composer.py", "composer-tick.py",
                 "composer-managed-tick.py"}

    def test_item17_downstream_modules_name_no_live_outbox(self):
        root = Path(cr.__file__).parent
        offenders = []
        for path in sorted(root.glob("*.py")):
            if path.name.startswith("test_") or path.name in self.PRODUCERS:
                continue
            text = path.read_text()
            for name in self.LIVE_OUTBOX_NAMES:
                if name.search(text):
                    offenders.append((path.name, name.pattern))
        self.assertEqual(offenders, [])

    def test_item17_the_search_catches_the_named_bypass(self):
        # negative control: the cycle-23 consumer line itself
        bypass = "outbox_bytes = (state / 'outbox.jsonl').read_bytes()\n"
        for line in (bypass, "cr.OUTBOX.read_bytes()", "cr._managed_outbox_path().read_bytes()",
                     "cr._basis_path(True).read_bytes()",
                     "(state / cr.MANAGED_OUTBOX_NAME).read_bytes()"):
            with self.subTest(line=line):
                self.assertTrue(any(n.search(line) for n in self.LIVE_OUTBOX_NAMES))
        # and an unrelated capability name is not a reader
        self.assertFalse(any(n.search("OUTBOX_LOCK_PROTOCOL = 1") for n in self.LIVE_OUTBOX_NAMES))


def setUpModule():
    from tools.swarmharness.test_scheduler_fixture import SchedulerFixture
    global _scheduler_fixture
    _scheduler_fixture = SchedulerFixture()


def tearDownModule():
    _scheduler_fixture.close()


if __name__ == "__main__":
    unittest.main()
