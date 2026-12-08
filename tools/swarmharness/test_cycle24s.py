"""Cycle 24 part S: delta-23 items 1, 17 and 18.

Every identity here is invented. Each test names the delta-23 item it answers.
"""

from __future__ import annotations

import errno
import fcntl
import json
import os
import re
from pathlib import Path
import tempfile
import time
import unittest
from unittest import mock

from . import composer_review as cr
from . import durable_fs
from . import m1_composer_adapter as adapter
from . import test_composer_managed_dispatch as dispatch_tests
from .test_cycle23p import _Tick
from .test_m1_batch_guard import reviewed_state


def _is_advisory_marker(name, data) -> bool:
    raw = data if isinstance(data, bytes) else data.encode()
    return name == "dispatch.json" and b'"advisory-ok"' in raw


# --- item 1 (B2): a directory fsync ERROR after the marker rename never rolls back ---

class Item1SyncErrorKeepsThePublishedMarker(_Tick):

    @staticmethod
    def _failing_marker_dir_sync():
        """The REAL publish of the advisory marker, whose directory fsync (after the
        rename) reports EIO: the exact fault the review named."""
        real_publish = durable_fs.publish_atomic_at
        real_fsync = os.fsync

        def publish(dir_fd, name, data, *, mode=0o600, on_rename=None):
            if not _is_advisory_marker(name, data):
                return real_publish(dir_fd, name, data, mode=mode, on_rename=on_rename)

            def fsync(fd):
                if fd == dir_fd:
                    raise OSError(errno.EIO, "invented directory sync failure")
                return real_fsync(fd)
            with mock.patch.object(durable_fs.os, "fsync", side_effect=fsync):
                return real_publish(dir_fd, name, data, mode=mode, on_rename=on_rename)
        return mock.patch.object(cr.durable_fs, "publish_atomic_at", side_effect=publish)

    def test_item1_a_failed_marker_directory_sync_keeps_marker_and_intent_then_recovers(self):
        retracted = []
        real_retract = cr._retract_marker
        spy = mock.patch.object(cr, "_retract_marker",
                                side_effect=lambda *a, **k: (retracted.append(a),
                                                             real_retract(*a, **k))[1])
        rc, emitted, marker, _f, state = self._fresh_run(
            "sync-error", extra_patches=[self._failing_marker_dir_sync(), spy])
        self.assertNotEqual(rc, 0)
        self.assertEqual(retracted, [], "the publishing path retracted a published marker")
        self.assertEqual(marker.get("status"), "advisory-ok", marker)
        self.assertIn("acceptance", marker)
        self.assertEqual(emitted[-1]["status"], "hold:managed-recovery-pending", emitted)
        self.assertTrue(all(row.get("review") != "advisory-ok" for row in emitted), emitted)
        intent = self._batch_dir(state) / cr._MANAGED_INTENT
        self.assertTrue(intent.exists(), "the intent recovery verifies against was removed")
        # R1: the held state is followed by recovery, which verifies the exact kept
        # marker and settles it as ACCEPTED (never released-unaccepted)
        with dispatch_tests.fixture_terminal_attempt():
            _rc, emitted2, after = self._tick(state)
        self.assertEqual(after.get("status"), "advisory-ok", emitted2)
        self.assertEqual(after.get("acceptance"), marker["acceptance"])
        self.assertFalse(any(e.get("outcome") == "released_unaccepted" for e in emitted2),
                         emitted2)

    def test_item1_write_marker_never_retracts_after_a_sync_error(self):
        with tempfile.TemporaryDirectory() as d:
            marker = Path(d) / "dispatch.json"
            with mock.patch.object(cr, "MARKER", marker), self._failing_marker_dir_sync(), \
                    self.assertRaises(cr._MarkerWriteFailed) as caught:
                cr.write_marker({"status": "advisory-ok", "batch": "b"})
            self.assertTrue(caught.exception.renamed)
            self.assertEqual(json.loads(marker.read_text())["status"], "advisory-ok")
            self.assertEqual([n for n in os.listdir(d) if n.endswith(".tmp")], [])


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


# --- item 18 (N2): atomic-write temps are recognizable and swept after a death -------

def _age(path: Path, seconds: float) -> None:
    then = time.time() - seconds
    os.utime(path, (then, then), follow_symlinks=False)


def _die_before_rename(publish) -> None:
    """Run ``publish`` in a child that is KILLED (os._exit, no cleanup, no finally)
    after its temp is written and fsynced, before the rename."""
    pid = os.fork()
    if pid == 0:                                         # child
        try:
            os.rename = os.replace = lambda *a, **k: os._exit(9)
            publish()
        finally:
            os._exit(3)
    _pid, status = os.waitpid(pid, 0)
    assert os.waitstatus_to_exitcode(status) == 9, status


class Item18StaleTempSweep(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        self.old = 10 * durable_fs.STALE_TEMP_AGE_S

    def temps(self):
        return sorted(n for n in os.listdir(self.dir) if n.endswith(".tmp"))

    def sweep(self, **kwargs):
        fd = os.open(self.dir, os.O_RDONLY | os.O_DIRECTORY)
        try:
            return durable_fs.sweep_stale_temps_at(fd, **kwargs)
        finally:
            os.close(fd)

    def test_item18_a_process_death_leaves_a_prefixed_temp_the_next_write_sweeps(self):
        target = self.dir / "mirror.jsonl"

        def at():
            fd = os.open(self.dir, os.O_RDONLY | os.O_DIRECTORY)
            durable_fs.publish_atomic_at(fd, "marker.json", b"{}\n")
        writers = {
            "publish_atomic": lambda: durable_fs.publish_atomic(target, b"row\n"),
            "publish_atomic_at": at,
            "write_cache": lambda: durable_fs.write_cache(self.dir / "c.json", b"{}",
                                                         atomic=True),
        }
        for label, publish in writers.items():
            with self.subTest(writer=label):
                _die_before_rename(publish)
                [left] = self.temps()
                self.assertTrue(left.startswith(durable_fs.ATOMIC_TEMP_PREFIX), left)
                self.assertTrue(durable_fs.is_sweepable_temp_name(left))
                _age(self.dir / left, self.old)
                # the NEXT atomic write in the directory (another target) sweeps it
                durable_fs.publish_atomic(self.dir / "other.json", b"{}\n")
                self.assertEqual(self.temps(), [])

    def test_item18_every_atomic_writer_sweeps_before_writing(self):
        def at():
            fd = os.open(self.dir, os.O_RDONLY | os.O_DIRECTORY)
            try:
                durable_fs.publish_atomic_at(fd, "m.json", b"{}")
            finally:
                os.close(fd)
        for label, write in {
            "publish_atomic": lambda: durable_fs.publish_atomic(self.dir / "p.json", b"{}"),
            "publish_atomic_at": at,
            "write_cache": lambda: durable_fs.write_cache(self.dir / "c.json", b"{}",
                                                         atomic=True),
        }.items():
            with self.subTest(writer=label):
                stale = self.dir / f"{durable_fs.ATOMIC_TEMP_PREFIX}x.json.{'0' * 16}.tmp"
                stale.write_bytes(b"partial")
                _age(stale, self.old)
                write()
                self.assertFalse(stale.exists())
                self.assertEqual(self.temps(), [])

    def test_item18_the_sweep_is_durable_unlink_then_directory_fsync(self):
        stale = self.dir / f"{durable_fs.ATOMIC_TEMP_PREFIX}x.{'a' * 16}.tmp"
        stale.write_bytes(b"partial")
        _age(stale, self.old)
        events = []
        real_unlink, real_fsync = os.unlink, os.fsync
        fd = os.open(self.dir, os.O_RDONLY | os.O_DIRECTORY)
        try:
            with mock.patch.object(durable_fs.os, "unlink",
                                   side_effect=lambda *a, **k: (events.append("unlink"),
                                                                real_unlink(*a, **k))[1]), \
                    mock.patch.object(durable_fs.os, "fsync",
                                      side_effect=lambda f: (events.append(("fsync", f == fd)),
                                                             real_fsync(f))[1]):
                removed = durable_fs.sweep_stale_temps_at(fd)
        finally:
            os.close(fd)
        self.assertEqual(removed, [stale.name])
        self.assertEqual(events, ["unlink", ("fsync", True)])

    def test_item18_a_live_writer_s_temp_is_never_swept_whatever_its_age(self):
        # negative control: clock skew can make an in-flight temp look old; the
        # writer's flock keeps it
        name = f"{durable_fs.ATOMIC_TEMP_PREFIX}x.{'b' * 16}.tmp"
        ready_r, ready_w = os.pipe()
        go_r, go_w = os.pipe()
        pid = os.fork()
        if pid == 0:
            try:
                fd = os.open(self.dir / name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                durable_fs._hold_temp(fd)
                os.write(ready_w, b"1")
                os.read(go_r, 1)
            finally:
                os._exit(0)
        try:
            os.read(ready_r, 1)
            _age(self.dir / name, self.old)
            self.assertEqual(self.sweep(), [])
            self.assertEqual(self.temps(), [name])
        finally:
            os.write(go_w, b"1")
            os.waitpid(pid, 0)
            for f in (ready_r, ready_w, go_r, go_w):
                os.close(f)
        # the writer died: the same temp is now swept
        self.assertEqual(self.sweep(), [name])

    def test_item18_only_old_owned_prefixed_regular_files_are_swept(self):
        hexid = "c" * 16
        keep = {
            "fresh": f"{durable_fs.ATOMIC_TEMP_PREFIX}fresh.{hexid}.tmp",
            "future": f"{durable_fs.ATOMIC_TEMP_PREFIX}future.{hexid}.tmp",
            "evidence": f"{durable_fs.EVIDENCE_TEMP_PREFIX}journal.unresolved.json.{hexid}.tmp",
            "deployed-format": f".journal.unresolved.json.{hexid}.tmp",
            "not-a-temp": f"{durable_fs.ATOMIC_TEMP_PREFIX}x.json",
            "directory": f"{durable_fs.ATOMIC_TEMP_PREFIX}dir.{hexid}.tmp",
            "symlink": f"{durable_fs.ATOMIC_TEMP_PREFIX}link.{hexid}.tmp",
        }
        victim = self.dir / "victim"
        victim.write_bytes(b"keep")
        _age(victim, self.old)
        for label, name in keep.items():
            path = self.dir / name
            if label == "directory":
                path.mkdir()
            elif label == "symlink":
                path.symlink_to(victim)
            else:
                path.write_bytes(b"x")
            if label == "future":
                then = time.time() + self.old
                os.utime(path, (then, then))
            elif label != "fresh":
                _age(path, self.old)
        self.assertEqual(self.sweep(), [])
        stale = self.dir / f"{durable_fs.ATOMIC_TEMP_PREFIX}stale.{hexid}.tmp"
        stale.write_bytes(b"x")
        _age(stale, self.old)
        with mock.patch.object(durable_fs.os, "geteuid", return_value=os.geteuid() + 1):
            self.assertEqual(self.sweep(), [], "a temp another user owns was swept")
        self.assertEqual(self.sweep(), [stale.name])
        self.assertTrue(all((self.dir / n).exists() or (self.dir / n).is_symlink()
                            for n in keep.values()))
        self.assertEqual(victim.read_bytes(), b"keep")

    def test_item18_new_temps_carry_the_prefix_and_are_locked_until_the_rename(self):
        seen = []
        real_replace = os.replace

        def replace(src, dst, **kw):
            name = os.path.basename(os.fspath(src))
            seen.append(name)
            probe = os.open(self.dir / name, os.O_RDONLY)
            try:
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
            finally:
                os.close(probe)
            return real_replace(src, dst, **kw)
        with mock.patch.object(durable_fs.os, "replace", side_effect=replace):
            durable_fs.publish_atomic(self.dir / "t.json", b"{}")
        self.assertEqual(len(seen), 1)
        self.assertTrue(seen[0].startswith(durable_fs.atomic_temp_prefix("t.json")), seen)
        self.assertRegex(seen[0], r"^\.[A-Za-z0-9._-]+\.[0-9a-f]{16}\.tmp$")



def setUpModule():
    from tools.swarmharness.test_scheduler_fixture import SchedulerFixture
    global _scheduler_fixture
    _scheduler_fixture = SchedulerFixture()


def tearDownModule():
    _scheduler_fixture.close()


if __name__ == "__main__":
    unittest.main()
