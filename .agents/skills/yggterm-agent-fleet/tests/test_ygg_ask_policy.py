import importlib.util
import os
import tempfile
import unittest
from pathlib import Path

MODULE = Path(__file__).resolve().parents[1] / "ygg_ask_policy.py"
spec = importlib.util.spec_from_file_location("ygg_ask_policy", MODULE)
policy = importlib.util.module_from_spec(spec)
spec.loader.exec_module(policy)


class AdmissionTests(unittest.TestCase):
    def test_lexical_admission(self):
        # The gateway cannot see the owner's files, so admission is by
        # components only; `..` is refused rather than normalised.
        grant = {"expires_at": 200, "harnesses": ["codex"], "classes": ["read"],
                 "scopes": [{"path": "/srv/data/repo", "mode": "ro", "dev": 1, "ino": 2},
                            {"path": "/srv/data/scratch", "mode": "rw", "dev": 1, "ino": 3}]}
        req = {"harness": "codex", "class": "read", "scope": "/srv/data/repo/child:ro", "task": "Inspect files"}
        self.assertEqual(policy.admit(grant, req, "/srv/home", now=100), (None, (0, ["child"], "ro")))
        self.assertEqual(policy.admit(grant, dict(req, scope="/srv/data/repo"), "/srv/home", now=100)[1],
                         (0, [], "ro"))
        self.assertEqual(policy.admit(grant, dict(req, scope="/srv/data/scratch/x:rw"), "/srv/home", now=100)[1],
                         (1, ["x"], "rw"))
        self.assertEqual(policy.admit(grant, req, "/srv/home", now=200)[0], "grant expired")
        for change, reason in (({"class": "mail"}, "class not granted"), ({"harness": "claude"}, "harness not granted"),
                               ({"scope": "/srv/data/repo:rw"}, "read-write requested under a read-only grant"),
                               ({"scope": "/srv/data/repo-other:ro"}, "scope outside the grant"),
                               ({"scope": "/srv/data/repo/../scratch:ro"},
                                "path has a parent reference or an invalid component"),
                               ({"task": "x" * (policy.MAX_REQUEST + 1)}, "task empty or too large")):
            self.assertEqual(policy.admit(grant, dict(req, **change), "/srv/home", now=100)[0], reason, change)
        home = {"expires_at": 200, "harnesses": ["codex"], "classes": ["read"],
                "scopes": [{"path": "/srv/home/project", "mode": "ro", "dev": 1, "ino": 2}]}
        self.assertEqual(policy.admit(home, dict(req, scope="~/project/a"), "/srv/home", now=100)[1],
                         (0, ["a"], "ro"))

    def test_open_scope_pins_identity_and_refuses_links(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            (root / "child").mkdir(parents=True)
            outside = Path(tmp) / "other"
            outside.mkdir()
            (root / "escape").symlink_to(outside, target_is_directory=True)
            scope = policy.pin_scope(str(root) + ":ro")
            fd = policy.open_scope(scope, ["child"])
            self.assertEqual(os.fstat(fd).st_ino, os.stat(root / "child").st_ino)
            os.close(fd)
            with self.assertRaises(policy.ScopeChanged):
                policy.open_scope(scope, ["escape"])
            root.rename(Path(tmp) / "repo-was")
            root.mkdir()
            with self.assertRaises(policy.ScopeChanged):
                policy.open_scope(scope, [])

    def test_caller_and_class_validation(self):
        self.assertEqual(policy.caller_name("helper-agent"), "helper-agent")
        for value in ("../other", "-option", "a/b", "", ".", "a\n"):
            with self.assertRaises(ValueError):
                policy.caller_name(value)
        with self.assertRaisesRegex(ValueError, "never grantable"):
            policy.class_list(["read", "spend"])
        with self.assertRaisesRegex(ValueError, "at most 365d"):
            policy.duration_seconds("400d")


if __name__ == "__main__":
    unittest.main()
