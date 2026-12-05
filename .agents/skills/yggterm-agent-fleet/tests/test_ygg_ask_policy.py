import importlib.util
import tempfile
import unittest
from pathlib import Path

MODULE = Path(__file__).resolve().parents[1] / "ygg_ask_policy.py"
spec = importlib.util.spec_from_file_location("ygg_ask_policy", MODULE)
policy = importlib.util.module_from_spec(spec)
spec.loader.exec_module(policy)


class AdmissionTests(unittest.TestCase):
    def test_grant_expiry_class_and_scope(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            root.mkdir()
            (root / "child").mkdir()
            outside = Path(tmp) / "repo-other"
            outside.mkdir()
            (root / "escape").symlink_to(outside, target_is_directory=True)
            grant = {"expires_at": 200, "harnesses": ["codex"], "classes": ["read"], "scope": f"{root}:ro"}
            req = {"harness": "codex", "class": "read", "scope": f"{root}/child:ro", "task": "Inspect files"}
            self.assertTrue(policy.permitted(grant, req, now=100))
            self.assertFalse(policy.permitted(grant, req, now=200))
            for change in ({"class": "mail"}, {"harness": "claude"}, {"scope": f"{root}:rw"},
                           {"scope": f"{outside}:ro"}, {"scope": f"{root}/escape:ro"},
                           {"task": "x" * (policy.MAX_REQUEST + 1)}):
                self.assertFalse(policy.permitted(grant, dict(req, **change), now=100), change)
            self.assertFalse(policy.permitted(dict(grant, classes=["read", "mail"]), req, now=100))

    def test_caller_is_a_single_safe_component(self):
        self.assertEqual(policy.caller_name("helper-agent"), "helper-agent")
        for value in ("../other", "-option", "a/b", "", ".", "a\n"):
            with self.assertRaises(ValueError):
                policy.caller_name(value)


if __name__ == "__main__":
    unittest.main()
