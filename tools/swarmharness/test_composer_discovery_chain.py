#!/usr/bin/env python3
"""Composer directory discovery — producer-to-consumer chain suite.

Companion to test_composer_discovery.py. That suite pins the adapter and the
kernel; this one closes the loop the timer actually runs:

    composer-tick.py   (wrapper; adapter applied at the boundary)
      -> composer.tick (kernel producer)          -> outbox.jsonl
      -> composer_review.main() (review consumer, run in-process by the tick)

Everything runs against a temp HOME with INVENTED corpora. No model call is
possible: COMPOSER_REVIEW_BIN points at a path that does not exist, so
resolve_transport() returns None and the review fails closed before any
transport is invoked.
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import composer  # noqa: E402  — the REAL repository kernel (RED pin)
import composer_discovery  # noqa: E402  — the repository adapter
from test_composer_discovery import rec  # noqa: E402  — invented fixture

# composer_review reads its state paths at import time. Point them at a
# scratch dir for the import only; the tests use only its pure identity
# functions here and every stateful run happens in a subprocess.
_IMPORT_SCRATCH = tempfile.mkdtemp(prefix="composer-chain-import-")
os.environ["COMPOSER_STATE"] = _IMPORT_SCRATCH
import composer_review  # noqa: E402
os.environ.pop("COMPOSER_STATE", None)
shutil.rmtree(_IMPORT_SCRATCH, ignore_errors=True)


class ChainBase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="composer-chain-"))
        self._locked = []
        self.home = self.tmp / "home"
        self.kdir = self.home / ".yggterm/swarm/composer/kernel"
        self.kdir.mkdir(parents=True)
        for f in ("composer.py", "swarmconfig.py", "durable_fs.py", "session_review.py",
                  "brain_route.py", "brain_observations.py", "composer_review.py"):
            shutil.copy(HERE / f, self.kdir / f)
        self.bindir = self.tmp / "bin"
        self.bindir.mkdir()
        for f in ("composer-tick.py", "composer_discovery.py"):
            shutil.copy(HERE / f, self.bindir / f)
        self.z = self.tmp / "zcode_rollout"
        self.z.mkdir()
        (self.z / "sess-a.jsonl").write_text(rec() * 2)
        (self.z / "sess-b.jsonl").write_text(rec() * 2)
        self.c = self.tmp / "codex_session"
        (self.c / "y/x/w/v").mkdir(parents=True)
        for i in (1, 2, 3):
            (self.c / "y/x/w/v" / f"s-{i}.jsonl").write_text(rec())
        self.cfg = self.home / ".yggterm/config/swarm"
        self.cfg.mkdir(parents=True)
        self.state = self.home / ".yggterm/swarm/composer"
        (self.tmp / "tmp").mkdir()
        self.env = dict(os.environ, HOME=str(self.home),
                        TMPDIR=str(self.tmp / "tmp"),
                        COMPOSER_REVIEW_BIN=str(self.tmp / "no-such-transport"))
        self.env.pop("COMPOSER_STATE", None)
        # claim_cap=1: exactly one planted proposal per tick
        self.set_manifest(claim_cap=1)

    def tearDown(self):
        for p in self._locked:
            try:
                p.chmod(0o700)
            except OSError:
                pass
        shutil.rmtree(self.tmp, ignore_errors=True)

    def set_manifest(self, claim_cap=1):
        sources = {"zcode_rollout": [str(self.z)],
                   "codex_session": [str(self.c)]}
        (self.cfg / "composer-sources.json").write_text(json.dumps(
            {"sources": sources,
             "bounds": {"max_pages": 10, "claim_cap": claim_cap,
                        "max_bytes_per_source": 262144}}))

    def run_tick(self):
        return subprocess.run(
            [sys.executable, str(self.bindir / "composer-tick.py")],
            env=self.env, capture_output=True, text=True, timeout=120)

    def run_review(self):
        return subprocess.run(
            [sys.executable, str(self.kdir / "composer_review.py")],
            env=self.env, capture_output=True, text=True, timeout=120)

    def outbox(self):
        p = self.state / "outbox.jsonl"
        if not p.exists():
            return []
        return [json.loads(line) for line in p.read_text().splitlines()]

    def holds(self):
        p = self.state / "review-holds.jsonl"
        if not p.exists():
            return []
        return [json.loads(line) for line in p.read_text().splitlines()]

    def attempts(self):
        return json.loads((self.state / "review-attempts.json").read_text())

    @staticmethod
    def review_lines(result):
        """Every JSON record the review stage printed on stdout."""
        out = []
        for line in result.stdout.splitlines():
            if line.startswith("{"):
                obj = json.loads(line)
                if "review" in obj:
                    out.append(obj)
        return out


class RedBeforeFix(ChainBase):
    """Pins the diagnosis. Handing the kernel the directory roots directly
    (the pre-fix wiring) never creates an outbox, and the consumer reports
    a clean noop. That silence is what the timer was printing."""

    def test_directory_roots_straight_to_kernel_leave_outbox_absent(self):
        rep = composer.tick(
            {"zcode_rollout": [{"path": str(self.z), "closed": False}],
             "codex_session": [{"path": str(self.c), "closed": False}]},
            state_dir=str(self.state), claim_cap=1)
        self.assertEqual(rep["census_sources"], 0)
        self.assertEqual(rep["gaps"], 2)
        self.assertEqual(rep["proposals"], 0)
        self.assertFalse((self.state / "outbox.jsonl").exists())
        r = self.run_review()
        self.assertEqual(r.returncode, 0, r.stderr[-1000:])
        self.assertEqual(self.review_lines(r),
                         [{"review": "noop", "why": "outbox-absent"}])


class PlantedFailureThroughTimer(ChainBase):
    """One planted item, driven through the real timer path. The review
    failure must leave a durable record linked to the item's batch identity,
    produced by the actual record functions — not a counter, not an ACK."""

    def test_planted_item_mined_then_failed_review_is_durably_linked(self):
        r = self.run_tick()
        self.assertEqual(r.returncode, 0, r.stderr[-2000:])
        first = json.loads(r.stdout.splitlines()[0])
        self.assertEqual(first["gaps"], 0)  # the directory gap is gone
        rows = self.outbox()
        self.assertEqual(len(rows), 1)
        batch, entries = composer_review.build_batch(rows)
        planted_id = entries[0]["id"]

        reviews = self.review_lines(r)
        self.assertEqual(len(reviews), 1, r.stdout[-1500:])
        rv = reviews[0]
        self.assertEqual(rv["review"], "review-unavailable")
        self.assertEqual(rv["status"], "review-unavailable:transport-absent")
        self.assertEqual(rv["batch"], batch)
        self.assertIn("review-debt", r.stdout)  # debt retained, reported

        linked = [h for h in self.holds() if h.get("batch") == batch]
        self.assertEqual(len(linked), 1)
        self.assertEqual(linked[0]["status"],
                         "review-unavailable:transport-absent")

        a = self.attempts()
        self.assertEqual(a["consecutive_failures"], 1)
        self.assertEqual(a["last_failure_reason"], "transport-absent")
        self.assertEqual(a["last_batch"], batch)

        batch_dir = self.state / "reviews" / f"batch-{batch}"
        snap_lines = (batch_dir / "outbox-snapshot.jsonl").read_text().splitlines()
        self.assertEqual(len(snap_lines), 1)
        self.assertEqual(
            composer_review.proposal_identity(json.loads(snap_lines[0])),
            planted_id)
        self.assertTrue((batch_dir / "brief.md").exists())

    def test_repeated_ticks_are_idempotent_and_never_double_book(self):
        r1 = self.run_tick()
        self.assertEqual(r1.returncode, 0, r1.stderr[-2000:])
        rows1 = self.outbox()
        self.assertEqual(len(rows1), 1)
        batch = composer_review.build_batch(rows1)[0]
        for _ in range(2):
            r = self.run_tick()
            self.assertEqual(r.returncode, 0, r.stderr[-2000:])
        rows = self.outbox()
        ids = [composer_review.proposal_identity(x) for x in rows]
        self.assertEqual(len(ids), len(set(ids)), "proposal double-booked")
        self.assertEqual(rows, rows1[:len(rows)])
        batch_dirs = sorted(p.name for p in (self.state / "reviews").iterdir())
        self.assertEqual(batch_dirs, [f"batch-{batch}"])  # one immutable batch
        self.assertTrue(all(h.get("batch") == batch for h in self.holds()
                            if "batch" in h))
        self.assertEqual(self.attempts()["last_batch"], batch)


class DiscoveryHonesty(ChainBase):
    """Empty and unreachable input must be named, never presented as a
    healthy zero or as a completed sweep."""

    def test_empty_directory_root_is_honest_zero_not_data(self):
        empty = self.tmp / "empty_root"
        empty.mkdir()
        expanded, disc = composer_discovery.expand_enrollments(
            {"zcode_rollout": [str(empty)]}, state_dir=str(self.tmp / "st"))
        self.assertEqual(disc["files_known_total"], 0)
        self.assertEqual(disc["files_enrolled_total"], 0)
        self.assertEqual(expanded["zcode_rollout"], [])

    def test_missing_root_is_named_unknown_and_not_complete(self):
        ghost = self.tmp / "vanished_root"  # never created
        expanded, disc = composer_discovery.expand_enrollments(
            {"zcode_rollout": [str(ghost)]}, state_dir=str(self.tmp / "st"))
        self.assertEqual(disc["roots"][0]["status"], "missing")
        self.assertNotEqual(disc["coverage"], "complete")
        self.assertIn("UNKNOWN", " ".join(disc["notes"]))
        # the typed gap still reaches the kernel as before
        self.assertEqual(expanded["zcode_rollout"], [str(ghost)])

    def test_unscannable_subtree_is_named_unknown_and_not_complete(self):
        if os.geteuid() == 0:
            self.skipTest("root ignores directory permission bits")
        locked = self.z / "locked"
        locked.mkdir()
        (locked / "x.jsonl").write_text(rec())
        locked.chmod(0)
        self._locked.append(locked)
        _expanded, disc = composer_discovery.expand_enrollments(
            {"zcode_rollout": [str(self.z)]}, state_dir=str(self.tmp / "st"))
        self.assertNotEqual(disc["coverage"], "complete")
        self.assertIn("UNKNOWN", " ".join(disc["notes"]))



def setUpModule():
    from tools.swarmharness.test_scheduler_fixture import SchedulerFixture
    global _scheduler_fixture
    _scheduler_fixture = SchedulerFixture()


def tearDownModule():
    _scheduler_fixture.close()

if __name__ == "__main__":
    unittest.main(verbosity=2)
