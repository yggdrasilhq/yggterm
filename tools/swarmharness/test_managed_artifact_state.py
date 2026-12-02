"""State-local dispatch markers govern managed artifact reads."""
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from . import composer_review as cr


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
            "review_dir": "reviews/batch-test",
            "artifacts": {"attempt_id": "attempt-1",
                          "verdict_json_sha256": hashlib.sha256(payload).hexdigest()},
        }
        artifact = (self.state / "reviews/batch-test/private-evidence/attempts"
                    / "attempt-1/verdict.json")
        artifact.parent.mkdir(parents=True)
        artifact.write_bytes(payload)
        self.global_marker = self.base / "global-dispatch.json"
        self.global_marker.write_text(json.dumps(self.marker))

    def test_missing_or_unreadable_local_marker_never_uses_global(self):
        local = self.state / "dispatch.json"
        with mock.patch.object(cr, "MARKER", self.global_marker):
            for supplied in (None, self.marker):
                with self.subTest(supplied=supplied), self.assertRaises(OSError):
                    cr.read_managed_artifact("verdict.json", marker=supplied,
                                             state_root=self.state)
            local.write_text("not json")
            with self.assertRaises(ValueError):
                cr.read_managed_artifact("verdict.json", state_root=self.state)
            local.unlink()
            local.mkdir()
            with self.assertRaises(OSError):
                cr.read_managed_artifact("verdict.json", state_root=self.state)
            local.rmdir()
            local.symlink_to(self.global_marker)
            with self.assertRaisesRegex(ValueError, "marker_outside_state"):
                cr.read_managed_artifact("verdict.json", state_root=self.state)

    def test_local_marker_and_explicit_marker_must_match(self):
        (self.state / "dispatch.json").write_text(json.dumps(self.marker))
        with mock.patch.object(cr, "MARKER", self.base / "missing-global"):
            self.assertEqual(cr.read_managed_artifact("verdict.json", state_root=self.state),
                             "matching artifact bytes")
            with self.assertRaisesRegex(ValueError, "marker_changed"):
                cr.read_managed_artifact("verdict.json", marker={}, state_root=self.state)

    def test_global_marker_only_without_explicit_state_root(self):
        with mock.patch.object(cr, "MARKER", self.global_marker), \
             mock.patch.object(cr, "STATE", self.state):
            self.assertEqual(cr.read_managed_artifact("verdict.json"), "matching artifact bytes")


if __name__ == "__main__":
    unittest.main()
