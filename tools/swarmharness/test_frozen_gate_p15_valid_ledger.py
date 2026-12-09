"""FROZEN-GATE §6.2 P15 driven from a retry ledger the admission gate accepts.

The matrix's own P15 test seeds ``{"consecutive_failures": 1}`` with no
``last_failure_epoch``. Frozen row 3 (``attempts_ledger_usable()``) and R40 in
``test_composer_review`` require such a ledger to hold
``hold:retry-ledger-unavailable`` before any transport, so that seed never reaches
the P15 cut. This sibling keeps every P15 assertion and changes only the seed to a
well-formed ledger (a failure count WITH a finite, long-past epoch), which is the
state ``record_failure`` itself writes. It proves the frozen row: die after the
marker, before ``record_success``; the next tick is a noop on the marker, launches
nothing and leaves the ledger untouched."""

from __future__ import annotations

import hashlib
import json
import os
import signal
import subprocess
import time
import unittest

from . import composer_review as cr
from .auth_run_lease import LeaseState, LeaseStore
from .test_frozen_gate_matrix import _GateMatrixBase


class P15WellFormedLedgerTests(_GateMatrixBase):

    def test_p15_well_formed_ledger_after_durable_marker_replays_noop(self) -> None:
        cfg = self._setup_tick()
        attempts = self.composer_state / "review-attempts.json"
        before = json.dumps({"consecutive_failures": 1, "last_failure_epoch": 1,
                             "last_failure_reason": "prior"})
        attempts.write_text(before, encoding="utf-8")
        marker = self.composer_state / "dispatch.json"
        proc1 = subprocess.Popen(self._tick_cmd(cfg), env=self._tick_env(),
                                 start_new_session=True, stdout=subprocess.PIPE,
                                 stderr=subprocess.PIPE)
        deadline = time.monotonic() + 20
        while proc1.poll() is None and not marker.exists() and time.monotonic() < deadline:
            time.sleep(0)
        if proc1.poll() is None:
            os.killpg(proc1.pid, signal.SIGKILL)
        out, err = proc1.communicate(timeout=10)
        self.assertEqual(proc1.returncode, -signal.SIGKILL, (out, err))
        self.assertTrue(marker.exists(), "marker was not published")
        self.assertEqual(attempts.read_text(), before, "missed the pre-record_success window")
        self.assertTrue((self._batch_dir() / cr._MANAGED_INTENT).exists())
        ops = self._ops_dirs()
        self.assertEqual(len(ops), 1)
        terminal = json.loads((ops[0] / cr._TERMINAL_EVIDENCE).read_text())
        digest = hashlib.sha256(json.dumps(terminal, sort_keys=True, separators=(",", ":"),
                                           allow_nan=False).encode()).hexdigest()
        lease = LeaseStore(self.store_path).get_lease(terminal["attempt_id"])
        self.assertEqual((lease.state, lease.terminal_ref), (LeaseState.RELEASED, digest))
        proc2 = self._run_real_tick(cfg)
        self.assertEqual(proc2.returncode, 0, proc2.stdout + proc2.stderr)
        self.assertEqual(self._emitted(proc2)[-1]["review"], "noop")
        self.assertEqual(len(self._ops_dirs()), 1)
        self.assertEqual(attempts.read_text(), before)
        self.assertFalse((self._batch_dir() / cr._MANAGED_INTENT).exists())


def setUpModule():
    from tools.swarmharness.test_scheduler_fixture import SchedulerFixture
    global _scheduler_fixture
    _scheduler_fixture = SchedulerFixture()


def tearDownModule():
    _scheduler_fixture.close()


if __name__ == "__main__":
    unittest.main()
