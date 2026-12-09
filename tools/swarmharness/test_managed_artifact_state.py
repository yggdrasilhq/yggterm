"""State-local dispatch markers govern managed artifact reads."""
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from . import composer_review as cr
from . import test_composer_managed_dispatch as dispatch_tests


class ManagedArtifactStateTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.state = self.base / "state"
        self.state.mkdir()
        payload = b"matching artifact bytes"
        self.marker = {
            "protocol": cr.REVIEW_PROTOCOL,
            "status": "advisory-ok",
            "batch": "test",
            "outbox_sha256": "b" * 64,
            "review_dir": "reviews/batch-test",
            "attempt_id": "attempt-1",
            "artifacts": {"attempt_id": "attempt-1",
                          "verdict_md_sha256": hashlib.sha256(b"invented md").hexdigest(),
                          "verdict_json_sha256": hashlib.sha256(payload).hexdigest()},
            "acceptance": dispatch_tests.fixture_acceptance(
                batch="test", attempt_id="attempt-1", review_dir="reviews/batch-test",
                outbox_sha256="b" * 64),
        }
        # Every read here goes through the pinned (fixture) authority; the terminal
        # half of the accepted-attempt barrier is stubbed, visibly (fixture digests).
        self.authority = dispatch_tests.fixture_read_authority()
        stub = dispatch_tests.fixture_terminal_attempt()
        stub.__enter__()
        self.addCleanup(stub.__exit__, None, None, None)
        artifact = (self.state / "reviews/batch-test/private-evidence/attempts"
                    / "attempt-1/verdict.json")
        artifact.parent.mkdir(parents=True)
        artifact.write_bytes(payload)
        artifact.with_name("verdict.md").write_bytes(b"invented md")
        self.global_marker = self.base / "global-dispatch.json"
        self.global_marker.write_text(json.dumps(self.marker))

    def test_missing_or_unreadable_local_marker_never_uses_global(self):
        local = self.state / "dispatch.json"
        with mock.patch.object(cr, "MARKER", self.global_marker):
            for supplied in (None, self.marker):
                with self.subTest(supplied=supplied), self.assertRaises(OSError):
                    cr.read_managed_artifact("verdict.json", marker=supplied,
                                             state_root=self.state,
                                             receipt_authority=self.authority)
            local.write_text("not json")
            with self.assertRaises(ValueError):
                cr.read_managed_artifact("verdict.json", state_root=self.state,
                                         receipt_authority=self.authority)
            local.unlink()
            local.mkdir()
            with self.assertRaises(OSError):
                cr.read_managed_artifact("verdict.json", state_root=self.state,
                                         receipt_authority=self.authority)
            local.rmdir()
            local.symlink_to(self.global_marker)
            with self.assertRaisesRegex(ValueError, "marker_outside_state"):
                cr.read_managed_artifact("verdict.json", state_root=self.state,
                                         receipt_authority=self.authority)

    def test_local_marker_and_explicit_marker_must_match(self):
        (self.state / "dispatch.json").write_text(json.dumps(self.marker))
        with mock.patch.object(cr, "MARKER", self.base / "missing-global"):
            self.assertEqual(cr.read_managed_artifact("verdict.json", state_root=self.state,
                                         receipt_authority=self.authority),
                             "matching artifact bytes")
            with self.assertRaisesRegex(ValueError, "marker_changed"):
                cr.read_managed_artifact("verdict.json", marker={}, state_root=self.state,
                                         receipt_authority=self.authority)

    def test_global_marker_only_without_explicit_state_root(self):
        with mock.patch.object(cr, "MARKER", self.global_marker), \
             mock.patch.object(cr, "STATE", self.state):
            self.assertEqual(cr.read_managed_artifact(
                "verdict.json", receipt_authority=self.authority), "matching artifact bytes")

    def test_no_artifact_without_the_pinned_authority_or_a_full_acceptance(self):
        local = self.state / "dispatch.json"
        local.write_text(json.dumps(self.marker))
        with self.assertRaisesRegex(ValueError, "authority_unpinned"):
            cr.read_managed_artifact("verdict.json", state_root=self.state)
        for drop in ("acceptance", "attempt_id"):
            with self.subTest(drop=drop):
                local.write_text(json.dumps({k: v for k, v in self.marker.items() if k != drop}))
                with self.assertRaises(ValueError):
                    cr.read_managed_artifact("verdict.json", state_root=self.state,
                                             receipt_authority=self.authority)



def setUpModule():
    from tools.swarmharness.test_scheduler_fixture import SchedulerFixture
    global _scheduler_fixture
    _scheduler_fixture = SchedulerFixture()


def tearDownModule():
    _scheduler_fixture.close()

if __name__ == "__main__":
    unittest.main()
