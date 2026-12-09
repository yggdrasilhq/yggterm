"""Controls for the rechecked journal tail cut."""
import os
from pathlib import Path
import tempfile
import unittest

from tools.swarmharness import durable_fs


class TailGateTests(unittest.TestCase):
    def test_only_the_audited_torn_tail_is_cut(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'journal'
            path.write_bytes(b'{"ok":1}\n{"partial":')
            fd = os.open(path, os.O_RDWR)
            try:
                expected = durable_fs.classify_unterminated_jsonl_tail(fd)
                durable_fs.truncate_torn_jsonl_tail(fd, expected)
                self.assertEqual(path.read_bytes(), b'{"ok":1}\n')
            finally:
                os.close(fd)

    def test_changed_and_complete_tails_are_preserved(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'journal'
            path.write_bytes(b'{"partial":')
            fd = os.open(path, os.O_RDWR)
            try:
                expected = durable_fs.classify_unterminated_jsonl_tail(fd)
                os.pwrite(fd, b'1}', len(b'{"partial":'))
                complete = path.read_bytes()
                with self.assertRaises(OSError):
                    durable_fs.truncate_torn_jsonl_tail(fd, expected)
                with self.assertRaises(OSError):
                    durable_fs.truncate_torn_jsonl_tail(fd, durable_fs.classify_unterminated_jsonl_tail(fd))
                self.assertEqual(path.read_bytes(), complete)
            finally:
                os.close(fd)
