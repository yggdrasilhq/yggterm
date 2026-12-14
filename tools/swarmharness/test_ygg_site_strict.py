"""The CI host lookup never turns one unreadable site file into "this machine"."""
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import ygg_site


class StrictPrimaryTests(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.path = self.dir / "site.json"
        env = {k: v for k, v in os.environ.items() if k not in ("YGG_PRIMARY_HOST",)}
        env["YGG_SITE_CONFIG"] = str(self.path)
        patcher = mock.patch.dict(os.environ, env, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_configured_primary_is_returned(self):
        self.path.write_text('{"primary_host": "host-a"}')
        self.assertEqual(ygg_site.primary_host_strict(), "host-a")

    def test_missing_file_means_this_machine(self):
        self.assertEqual(ygg_site.primary_host_strict(), ygg_site.this_host())

    def test_unreadable_file_is_an_error_not_this_machine(self):
        self.path.write_text('{"primary_host": ')  # truncated mid-write
        with self.assertRaises(RuntimeError):
            ygg_site.primary_host_strict()
        self.path.write_text("{}")
        self.path.chmod(0)
        if os.access(self.path, os.R_OK):
            self.skipTest("running as a user that ignores file modes")
        with self.assertRaises(RuntimeError):
            ygg_site.primary_host_strict()


if __name__ == "__main__":
    unittest.main()
