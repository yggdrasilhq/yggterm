"""Tests for the dream-audit DREAM_AUDIT_TZ parser (repair R3-3).

Run:  python3 -I -c "import sys,runpy; sys.path.insert(0,'<repo>'); \
      sys.argv=['test_dream_audit']; \
      runpy.run_module('tools.test_dream_audit', run_name='__main__')"

The module is loaded fresh per case from its file path (a hyphenated name
cannot be imported normally) and is side-effect-free at import: only the
__main__ guard writes or acks. DREAM_AUDIT_TZ must be an explicitly signed
[+-]HH:MM offset; anything else is refused to UTC with a stderr note. An
unsigned value used to parse sign-flipped, so refusing is the only safe
reading; existing deployments set DREAM_AUDIT_TZ=+05:30 to keep their
buckets. No ledger, queue or model surface is touched here.
"""
import contextlib
import datetime
import importlib.util
import io
import os
import sys
import unittest
from datetime import timedelta
from importlib.machinery import SourceFileLoader
from pathlib import Path

DREAM_AUDIT = Path(__file__).resolve().parent / "dream-audit.py"
UTC = datetime.timezone.utc


class DreamAuditTz(unittest.TestCase):
    def tz_for(self, value):
        """_audit_tz_from_env() under one DREAM_AUDIT_TZ value, with stderr."""
        mod = load_module()
        err = io.StringIO()
        old = os.environ.get("DREAM_AUDIT_TZ")
        try:
            if value is None:
                os.environ.pop("DREAM_AUDIT_TZ", None)
            else:
                os.environ["DREAM_AUDIT_TZ"] = value
            with contextlib.redirect_stderr(err):
                tz = mod._audit_tz_from_env()
        finally:
            if old is None:
                os.environ.pop("DREAM_AUDIT_TZ", None)
            else:
                os.environ["DREAM_AUDIT_TZ"] = old
        return tz, err.getvalue()

    def test_unset_and_empty_default_to_utc_silently(self):
        for value in (None, "", "   "):
            tz, note = self.tz_for(value)
            self.assertEqual(tz, UTC)
            self.assertEqual(note, "")

    def test_unsigned_offset_is_refused_not_negated(self):
        # R3-3: "05:30" used to parse as -05:30; it must refuse to UTC
        tz, note = self.tz_for("05:30")
        self.assertEqual(tz, UTC)
        self.assertIn("not [+|-]HH:MM", note)

    def test_zone_name_is_refused_with_a_stderr_note(self):
        # R3-3: a zone name silently fell back before; now it must say so
        tz, note = self.tz_for("Asia/Kolkata")
        self.assertEqual(tz, UTC)
        self.assertIn("not [+|-]HH:MM", note)

    def test_garbage_is_refused_with_a_stderr_note(self):
        tz, note = self.tz_for("banana")
        self.assertEqual(tz, UTC)
        self.assertIn("not [+|-]HH:MM", note)

    def test_signed_offsets_are_accepted_in_both_signs_silently(self):
        plus, note = self.tz_for("+05:30")
        self.assertEqual(plus.utcoffset(None), timedelta(hours=5, minutes=30))
        minus, note2 = self.tz_for("-08:00")
        self.assertEqual(minus.utcoffset(None), timedelta(hours=-8))
        self.assertEqual(note + note2, "")

    def test_out_of_range_offset_is_refused_with_a_note(self):
        tz, note = self.tz_for("+24:00")
        self.assertEqual(tz, UTC)
        self.assertIn("out of range", note)


def load_module():
    loader = SourceFileLoader("dream_audit_under_test", str(DREAM_AUDIT))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


if __name__ == "__main__":
    cases = [v for v in list(globals().values())
             if isinstance(v, type) and issubclass(v, unittest.TestCase)]
    suite = unittest.TestSuite(unittest.defaultTestLoader.loadTestsFromTestCase(c)
                               for c in cases)
    result = unittest.TextTestRunner(verbosity=1).run(suite)
    sys.exit(0 if result.wasSuccessful() else 1)
