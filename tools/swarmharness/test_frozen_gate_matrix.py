"""FROZEN-GATE missing tests T1-T8 (inputs/FROZEN-GATE.md §8, rows of §6).

Drives the managed review path after rounds D1-D2b through the installed tick
(``_run_real_tick`` style, no injected dependencies) where possible, using
invented identities only.
"""

from __future__ import annotations

import errno
import hashlib
import json
import os
from pathlib import Path
import signal
import sqlite3
import stat
import subprocess
import sys
import time
import unittest
from unittest import mock

from . import broker_worker_adapter as bwa
from . import composer_managed_assembly as cma
from . import composer_managed_entry as cme
from . import composer_managed_runner as cmr
from . import composer_review as cr
from .auth_run_lease import LeaseState, LeaseStore
from .native_auth_observation import TrustedAcquisitionLog, require_activation_evidence
from .test_composer_managed_assembly import (
    _AssemblyBase,
)


class _GateMatrixBase(_AssemblyBase):
    """Shared setup and helpers for T1-T8."""

    def setUp(self) -> None:
        old_umask = os.umask(0o022)
        self.addCleanup(os.umask, old_umask)
        super().setUp()

    def _tick_cmd(self, cfg: Path) -> list[str]:
        return [sys.executable, "-I", "-B", str(self.bootstrap), "--config", str(cfg)]

    def _tick_env(self) -> dict[str, str]:
        env = os.environ.copy()
        env["HOME"] = str(self.home)
        env["PATH"] = f"{self.bindir}:{env.get('PATH', '')}"
        return env

    def _setup_tick(self, mode: str = "normal", *, claude_delay: float = 0.0) -> Path:
        staged = self._stage_generation()
        self._enroll()
        self._write_claude(mode)
        if claude_delay > 0:
            src = self.claude.read_text(encoding="utf-8")
            src = src.replace(
                'elif "--session-id" in args:\n',
                f'elif "--session-id" in args:\n    time.sleep({claude_delay!r})\n',
            )
            self.claude.write_text(src, encoding="utf-8")
            self.claude.chmod(0o700)
        return self._write_config(staged)

    def _batch_id(self) -> str:
        rows, _faults = cr.load_outbox_bytes(cr.OUTBOX.read_bytes())
        batch, _entries = cr.build_batch(rows)
        return batch

    def _batch_dir(self) -> Path:
        return self.composer_state / "reviews" / f"batch-{self._batch_id()}"

    def _emitted(self, proc_or_stdout) -> list[dict]:
        stdout = proc_or_stdout.stdout if hasattr(proc_or_stdout, "stdout") else proc_or_stdout
        return [json.loads(line) for line in stdout.splitlines() if line.startswith("{")]

    def _ops_dirs(self) -> list[Path]:
        ops_root = self.dispatch_root / "ops"
        if not ops_root.exists():
            return []
        return sorted(p for p in ops_root.iterdir() if p.is_dir())

    def _leases(self) -> list[tuple[str, str]]:
        con = sqlite3.connect(f"file:{self.store_path}?mode=ro", uri=True)
        try:
            return [(row[0], row[1]) for row in con.execute("SELECT attempt_id, state FROM leases")]
        finally:
            con.close()

    def _assert_terminal_release(self, op: Path) -> None:
        terminal = json.loads((op / cr._TERMINAL_EVIDENCE).read_text())
        digest = hashlib.sha256(json.dumps(terminal, sort_keys=True, separators=(",", ":"),
                                           allow_nan=False).encode()).hexdigest()
        lease = LeaseStore(self.store_path).get_lease(terminal["attempt_id"])
        self.assertEqual((lease.state, lease.terminal_ref), (LeaseState.RELEASED, digest))
        outcomes = [row["outcome"]["result_status"] for row in
                    bwa.Journal(op / "journal.jsonl").read() if row.get("event") == "outcome"]
        self.assertEqual(outcomes, ["ok"])

    def _assert_one_terminal_release(self) -> None:
        ops = self._ops_dirs()
        self.assertEqual(len(ops), 1)
        self._assert_terminal_release(ops[0])

    def _run_in_process_tick(self, hook_code: str = "") -> subprocess.CompletedProcess:
        # Run in a fresh Python child (no _CallsiteBase._patch_review_env) so real
        # route selection runs and in-process OSError patches target the exact write call.
        code = f"""
import errno, os, sys
from pathlib import Path
from unittest import mock
sys.path.insert(0, {str(Path(__file__).resolve().parents[2])!r})
from tools.swarmharness import composer_review as cr
from tools.swarmharness import composer_managed_entry as cme
from tools.swarmharness import composer_managed_runner as cmr

cr.STATE = Path({str(self.composer_state)!r})
cr.OUTBOX = Path({str(cr.OUTBOX)!r})
cr.LOCK = cr.STATE / "review.lock"
cr.MARKER = cr.STATE / "dispatch.json"
cr.ATTEMPTS = cr.STATE / "review-attempts.json"
cr.LEDGER = cr.STATE / "route-ledger.jsonl"

{hook_code}

built = cme.build_managed_dispatch({{"enrollment_path": {str(self.enrollment_path)!r}}})
assert not isinstance(built, cme.UnavailableManagedRunner), repr(built)
sys.exit(cr.main(
    managed_review=built.runner,
    receipt_authority=built.receipt_authority,
    quota_source_factory=built.quota_source_factory,
))
"""
        return subprocess.run(
            [sys.executable, "-B", "-c", code],
            env=self._tick_env(),
            capture_output=True,
            text=True,
            timeout=30,
        )


class T1ConcurrentTicksTests(_GateMatrixBase):
    """T1 / C1: two managed ticks on one outbox concurrently -> one busy (rc 3), one dispatch."""

    def test_two_concurrent_managed_ticks_one_busy_one_dispatch(self) -> None:
        cfg = self._setup_tick(claude_delay=0.6)
        cmd = self._tick_cmd(cfg)
        env = self._tick_env()

        p1 = subprocess.Popen(cmd, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        time.sleep(0.15)
        p2 = subprocess.Popen(cmd, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)

        out1, err1 = p1.communicate(timeout=30)
        out2, err2 = p2.communicate(timeout=30)
        results = [(p1.returncode, out1, err1), (p2.returncode, out2, err2)]
        rcs = sorted(r[0] for r in results)
        self.assertEqual(rcs, [0, 3], f"expected [0, 3], got {results}")

        winner = [r for r in results if r[0] == 0][0]
        loser = [r for r in results if r[0] == 3][0]
        self.assertEqual(self._emitted(winner[1])[-1]["review"], "advisory-ok")
        self.assertEqual(self._emitted(loser[1])[-1]["review"], "busy")

        ops = self._ops_dirs()
        self.assertEqual(len(ops), 1)
        rows = bwa.Journal(ops[0] / "journal.jsonl").read()
        started = [r for r in rows if r.get("event") == "child_started"]
        self.assertEqual(len(started), 1)
        ev = json.loads((ops[0] / cr._TERMINAL_EVIDENCE).read_text())
        self.assertEqual(LeaseStore(self.store_path).get_lease(ev["attempt_id"]).state, LeaseState.RELEASED)


class T2EnrollmentMarkerCrashTests(_GateMatrixBase):
    """T2 / P1: crash (SIGKILL) while writing managed-review-enrolled.json -> no partial enrollment."""

    def test_sigkill_during_enrollment_marker_write_leaves_no_partial_marker(self) -> None:
        cfg = self._setup_tick()
        ready_flag = self.base / "enrollment-write-started.flag"
        child_code = f"""
import sys, time
from pathlib import Path
sys.path.insert(0, {str(Path(__file__).resolve().parents[2])!r})
from tools.swarmharness import composer_review as cr
from tools.swarmharness import composer_managed_entry as cme

cr.STATE = Path({str(self.composer_state)!r})
cr.OUTBOX = Path({str(cr.OUTBOX)!r})
cr.LOCK = cr.STATE / "review.lock"
cr.MARKER = cr.STATE / "dispatch.json"
cr.ATTEMPTS = cr.STATE / "review-attempts.json"
cr.LEDGER = cr.STATE / "route-ledger.jsonl"

orig_durable = cr.durable_fs.publish_atomic
def hooked_durable(path, text, *, mode=0o600, private_dir=False, stop_at=None):
    if Path(path).name == cr.MANAGED_ENROLLED_MARKER_NAME:
        tmp = Path(path).with_name(".managed-review-enrolled.json.partial.tmp")
        tmp.write_text('{{"schema": 1, "managed": ', encoding="utf-8")
        Path({str(ready_flag)!r}).write_text("ready", encoding="utf-8")
        time.sleep(30)
    return orig_durable(path, text, mode=mode, private_dir=private_dir, stop_at=stop_at)

cr.durable_fs.publish_atomic = hooked_durable
built = cme.build_managed_dispatch({{"enrollment_path": {str(self.enrollment_path)!r}}})
sys.exit(cr.main(
    managed_review=built.runner,
    receipt_authority=built.receipt_authority,
    quota_source_factory=built.quota_source_factory,
))
"""
        proc = subprocess.Popen(
            [sys.executable, "-B", "-c", child_code],
            env=self._tick_env(),
            start_new_session=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        deadline = time.monotonic() + 15.0
        while not ready_flag.exists() and proc.poll() is None and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertTrue(ready_flag.exists(), "child did not reach enrollment marker write")
        os.killpg(proc.pid, signal.SIGKILL)
        proc.communicate(timeout=10)
        self.assertEqual(proc.returncode, -signal.SIGKILL)

        marker_path = self.composer_state / cr.MANAGED_ENROLLED_MARKER_NAME
        self.assertFalse(marker_path.exists())
        self.assertFalse(cr.managed_enrolled())

        proc2 = self._run_real_tick(cfg)
        self.assertEqual(proc2.returncode, 0, proc2.stdout + proc2.stderr)
        self.assertTrue(marker_path.exists())
        loaded = json.loads(marker_path.read_text(encoding="utf-8"))
        self.assertTrue(loaded.get("managed"))
        self._assert_one_terminal_release()


class T3RouteLedgerCrashTests(_GateMatrixBase):
    """T3 / P3: crash (SIGKILL) after route-ledger write, before managed intent -> no effect, no duplicate."""

    def test_sigkill_after_route_ledger_before_intent_next_tick_dispatches_once(self) -> None:
        cfg = self._setup_tick()
        ready_flag = self.base / "ledger-written.flag"
        child_code = f"""
import sys, time
from pathlib import Path
sys.path.insert(0, {str(Path(__file__).resolve().parents[2])!r})
from tools.swarmharness import brain_route as br
from tools.swarmharness import composer_review as cr
from tools.swarmharness import composer_managed_entry as cme

cr.STATE = Path({str(self.composer_state)!r})
cr.OUTBOX = Path({str(cr.OUTBOX)!r})
cr.LOCK = cr.STATE / "review.lock"
cr.MARKER = cr.STATE / "dispatch.json"
cr.ATTEMPTS = cr.STATE / "review-attempts.json"
cr.LEDGER = cr.STATE / "route-ledger.jsonl"

orig_save = br.save_ledger
def hooked_save(path, ledger):
    orig_save(path, ledger)
    Path({str(ready_flag)!r}).write_text("saved", encoding="utf-8")
    time.sleep(30)

br.save_ledger = hooked_save
built = cme.build_managed_dispatch({{"enrollment_path": {str(self.enrollment_path)!r}}})
sys.exit(cr.main(
    managed_review=built.runner,
    receipt_authority=built.receipt_authority,
    quota_source_factory=built.quota_source_factory,
))
"""
        proc = subprocess.Popen(
            [sys.executable, "-B", "-c", child_code],
            env=self._tick_env(),
            start_new_session=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        deadline = time.monotonic() + 15.0
        while not ready_flag.exists() and proc.poll() is None and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertTrue(ready_flag.exists(), "child did not reach route-ledger write")
        os.killpg(proc.pid, signal.SIGKILL)
        proc.communicate(timeout=10)
        self.assertEqual(proc.returncode, -signal.SIGKILL)

        bdir = self._batch_dir()
        self.assertTrue((self.composer_state / "route-ledger.jsonl").exists())
        self.assertFalse((bdir / cr._MANAGED_INTENT).exists())
        self.assertEqual(self._ops_dirs(), [])

        proc2 = self._run_real_tick(cfg)
        self.assertEqual(proc2.returncode, 0, proc2.stdout + proc2.stderr)
        self.assertEqual(self._emitted(proc2)[-1]["review"], "advisory-ok")
        self._assert_one_terminal_release()


class T4AttemptsLedgerAndIntentFailureTests(_GateMatrixBase):
    """T4 / P15 & S2: attempts-ledger failure and managed-intent write failure."""

    def test_corrupt_attempts_ledger_holds_explicitly_with_no_launch(self) -> None:
        cfg = self._setup_tick()
        attempts = self.composer_state / "review-attempts.json"
        attempts.write_text("{corrupt-json", encoding="utf-8")
        proc = self._run_real_tick(cfg)
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
        self.assertEqual(self._emitted(proc)[-1]["status"], "hold:retry-ledger-unavailable")
        self.assertEqual(self._ops_dirs(), [])

    def test_p15_leftover_attempts_ledger_after_durable_marker_replays_noop(self) -> None:
        cfg = self._setup_tick()
        attempts = self.composer_state / "review-attempts.json"
        before = json.dumps({"consecutive_failures": 1, "last_failure_epoch": 1, "last_failure_reason": "prior"})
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

    def test_s2_managed_intent_write_failure_holds_explicitly_with_no_launch(self) -> None:
        self._setup_tick()
        hook = """
orig_write_excl = cr.durable_fs.write_exclusive_durable_at
def fail_intent_open(dir_fd, name, data, *, mode=0o600):
    if name == cr._MANAGED_INTENT:
        raise OSError(errno.EIO, "simulated intent open failure")
    return orig_write_excl(dir_fd, name, data, mode=mode)
cr.durable_fs.write_exclusive_durable_at = fail_intent_open
"""
        proc = self._run_in_process_tick(hook)
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
        self.assertEqual(self._emitted(proc)[-1]["status"], "hold:managed-intent-unavailable")
        self.assertEqual(self._ops_dirs(), [])
        self.assertFalse((self._batch_dir() / cr._MANAGED_INTENT).exists())


class T5AcquisitionLogFailureTests(_GateMatrixBase):
    """T5 / S12: acquisition-log append failure admits no evidence and holds explicitly."""

    def test_acquisition_log_append_failure_admits_no_evidence(self) -> None:
        log_path = self.state_root / "unit-acquisitions.jsonl"
        log = TrustedAcquisitionLog(log_path)
        with mock.patch("os.write", side_effect=OSError(errno.ENOSPC, "no space")):
            with self.assertRaises(OSError):
                log.append(nonce="nonce-a", payload={"ok": True})
        self.assertIsNone(log.lookup("missing"))
        with self.assertRaises(Exception):
            require_activation_evidence(
                {"acquisition_id": "nonexistent", "nonce": "nonce-a", "payload": {"ok": True}},
                expected_nonce="nonce-a",
                acquisition_log=log,
            )

    def test_unwritable_acquisition_log_holds_tick_with_no_launch(self) -> None:
        cfg = self._setup_tick()
        acq_log = self.state_root / cma.ACQUISITION_LOG_NAME
        acq_log.write_text("", encoding="utf-8")
        acq_log.chmod(0o400)
        self.addCleanup(lambda: acq_log.exists() and acq_log.chmod(0o600))
        proc = self._run_real_tick(cfg)
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
        self.assertEqual(self._ops_dirs(), [])
        leases = self._leases()
        self.assertTrue(all(state == LeaseState.RELEASED.value for _, state in leases), leases)


class T6EvidenceTreeModesTests(_GateMatrixBase):
    """T6 / L9: modes of ops/<op>, recovery/, and sealed captures (0700 dirs, 0600/0400 files)."""

    def _assert_private_tree(self, root: Path) -> None:
        self.assertTrue(root.is_dir(), f"missing dir {root}")
        self.assertEqual(stat.S_IMODE(root.stat().st_mode), 0o700, f"bad dir mode on {root}")
        for entry in root.rglob("*"):
            mode = stat.S_IMODE(entry.stat().st_mode)
            if entry.is_dir():
                self.assertEqual(mode, 0o700, f"bad dir mode {oct(mode)} on {entry}")
            else:
                self.assertIn(mode, (0o600, 0o400), f"bad file mode {oct(mode)} on {entry}")

    def test_ops_recovery_and_sealed_capture_modes(self) -> None:
        cfg = self._setup_tick()
        # A current writer always assigns an intent ID before persisting the intent.
        # Seed its pre-binding crash state so recovery also writes the ledger.
        bdir = self._batch_dir()
        bdir.mkdir(parents=True, mode=0o700)
        (bdir / cr._MANAGED_INTENT).write_text(
            json.dumps({"schema": 1, "request_sha256": "a" * 64,
                        "intent_id": "stale-t6-intent", "binding": True}) + "\n",
            encoding="utf-8",
        )
        proc = self._run_real_tick(cfg)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertTrue(any(row.get("outcome") == "intent_without_binding_cleared"
                            for row in self._emitted(proc)))

        ops = self._ops_dirs()
        self.assertEqual(len(ops), 1)
        self._assert_private_tree(self.dispatch_root / "ops")
        for f in ("journal.jsonl", cr._TERMINAL_EVIDENCE):
            self.assertTrue((ops[0] / f).exists(), f"missing {f}")
        rows = bwa.Journal(ops[0] / "journal.jsonl").read()
        started = [r for r in rows if r.get("event") == "child_started"]
        self.assertEqual(len(started), 1)
        broker_ev = Path(started[0]["broker_evidence"])
        self._assert_private_tree(broker_ev)
        for cap in ("stdout", "stderr"):
            self.assertTrue((broker_ev / cap).exists(), f"missing {cap}")
        self._assert_private_tree(self.dispatch_root / cr._RECOVERY_DIR)
        self.assertTrue((self.dispatch_root / cr._RECOVERY_DIR / cr._RECOVERY_LEDGER_NAME).exists())


class T7StorageFaultEnospcErofsTests(_GateMatrixBase):
    """T7 / S2, S9, binding: ENOSPC and EROFS at intent, binding, and terminal-evidence writes."""

    def _assert_intent_fault_recoverable(self, err_no: int) -> None:
        cfg = self._setup_tick()
        hook = f"""
orig_write_excl = cr.durable_fs.write_exclusive_durable_at
def fail_intent(dir_fd, name, data, *, mode=0o600):
    if name == cr._MANAGED_INTENT:
        raise OSError({err_no}, os.strerror({err_no}))
    return orig_write_excl(dir_fd, name, data, mode=mode)
cr.durable_fs.write_exclusive_durable_at = fail_intent
"""
        proc = self._run_in_process_tick(hook)
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
        self.assertEqual(self._emitted(proc)[-1]["status"], "hold:managed-intent-unavailable")
        self.assertEqual(self._ops_dirs(), [])

        proc2 = self._run_real_tick(cfg)
        self.assertEqual(proc2.returncode, 0, proc2.stdout + proc2.stderr)
        self.assertEqual(self._emitted(proc2)[-1]["review"], "advisory-ok")
        self.assertEqual(len(self._ops_dirs()), 1)

    def _assert_binding_fault_recoverable(self, err_no: int) -> None:
        cfg = self._setup_tick()
        hook = f"""
def fail_binding(*args, **kwargs):
    raise OSError({err_no}, os.strerror({err_no}))
cr.write_managed_binding = fail_binding
"""
        proc = self._run_in_process_tick(hook)
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
        # The binding is now written BEFORE the lease is reserved, so this fault happens
        # while nothing is reserved and nothing is launched: a named pre-effect hold
        # (reason binding_unwritten), the intent is cleared with it, and no slot is held.
        last = self._emitted(proc)[-1]
        self.assertEqual(last["status"], "hold:managed_dispatch_unavailable")
        self.assertIn("binding_unwritten", last.get("detail", ""))
        self.assertEqual(self._ops_dirs(), [])
        self.assertEqual(self._leases(), [])

        # the next tick proceeds normally: nothing to recover, one review, one launch
        proc2 = self._run_real_tick(cfg)
        self.assertEqual(proc2.returncode, 0, proc2.stdout + proc2.stderr)
        emitted2 = self._emitted(proc2)
        self.assertNotIn("recovered", [e.get("review") for e in emitted2])
        self.assertEqual(emitted2[-1]["review"], "advisory-ok")
        self.assertEqual(len(self._ops_dirs()), 1)

    def _assert_terminal_evidence_fault_recoverable(self, err_no: int) -> None:
        cfg = self._setup_tick()
        hook = f"""
def fail_te(*args, **kwargs):
    raise OSError({err_no}, os.strerror({err_no}))
cmr._write_terminal_evidence = fail_te
"""
        proc = self._run_in_process_tick(hook)
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
        self.assertEqual(self._emitted(proc)[-1]["status"], "hold:managed-effect-unknown")
        ops = self._ops_dirs()
        self.assertEqual(len(ops), 1)
        self.assertFalse((ops[0] / cr._TERMINAL_EVIDENCE).exists())
        leases = self._leases()
        self.assertEqual(len(leases), 1)
        self.assertEqual(leases[0][1], LeaseState.STARTING.value)

        proc2 = self._run_real_tick(cfg)
        self.assertEqual(proc2.returncode, 2, proc2.stdout + proc2.stderr)
        self.assertEqual(self._emitted(proc2)[-1]["status"], "hold:managed-reconciliation")
        self.assertEqual(len(self._ops_dirs()), 1)
        rows = bwa.Journal(ops[0] / "journal.jsonl").read()
        self.assertEqual(len([r for r in rows if r.get("event") == "child_started"]), 1)

    def test_enospc_at_intent_write(self) -> None:
        self._assert_intent_fault_recoverable(errno.ENOSPC)

    def test_erofs_at_intent_write(self) -> None:
        self._assert_intent_fault_recoverable(errno.EROFS)

    def test_enospc_at_binding_write(self) -> None:
        self._assert_binding_fault_recoverable(errno.ENOSPC)

    def test_erofs_at_binding_write(self) -> None:
        self._assert_binding_fault_recoverable(errno.EROFS)

    def test_enospc_at_terminal_evidence_write(self) -> None:
        self._assert_terminal_evidence_fault_recoverable(errno.ENOSPC)

    def test_erofs_at_terminal_evidence_write(self) -> None:
        self._assert_terminal_evidence_fault_recoverable(errno.EROFS)


class T8RealSigkillTransitionsTests(_GateMatrixBase):
    """T8 / P4-P14: real SIGKILL of child tick at journal/filesystem triggers, then recovery."""

    def _kill_on_trigger(self, cfg: Path, predicate, *, claude_delay: float = 0.0) -> dict:
        proc = subprocess.Popen(
            self._tick_cmd(cfg),
            env=self._tick_env(),
            start_new_session=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        deadline = time.monotonic() + 20.0
        triggered = False
        while proc.poll() is None:
            if predicate():
                triggered = True
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                break
            if time.monotonic() >= deadline:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                break
            time.sleep(0.002)
        out, err = proc.communicate(timeout=10)
        return {
            "triggered": triggered,
            "returncode": proc.returncode,
            "stdout": out.decode("utf-8", errors="replace"),
            "stderr": err.decode("utf-8", errors="replace"),
        }

    def _journal_has(self, event_name: str) -> bool:
        for op in self._ops_dirs():
            jp = op / "journal.jsonl"
            if not jp.is_file():
                continue
            try:
                for line in jp.read_text(encoding="utf-8", errors="replace").splitlines():
                    if not line.strip():
                        continue
                    rec = json.loads(line)
                    row = rec.get("row") if isinstance(rec, dict) else None
                    if isinstance(row, dict) and row.get("event") == event_name:
                        return True
            except (OSError, ValueError):
                pass
        return False

    def _launches(self) -> list[tuple[str, dict]]:
        # Count starts across the entire durable ops tree, not merely per journal.
        launches = []
        for op in self._ops_dirs():
            journal = op / "journal.jsonl"
            if journal.exists():
                launches.extend((op.name, row) for row in bwa.Journal(journal).read()
                                if row.get("event") == "child_started")
        return launches

    def _kill_at(self, cfg: Path, predicate, *, claude_delay: float = 0.0) -> None:
        res = self._kill_on_trigger(cfg, predicate, claude_delay=claude_delay)
        self.assertTrue(res["triggered"], f"trigger never fired: {res}")
        self.assertEqual(res["returncode"], -signal.SIGKILL, res)

    def _assert_pre_effect_recovery(self, cfg: Path, predicate, *, outcome: str,
                                    binding_expected: bool) -> None:
        self._kill_at(cfg, predicate)
        binding = cr._batch_file(self.dispatch_root, "binding", self._batch_id())
        self.assertEqual(binding.exists(), binding_expected, "cut crossed the binding boundary")
        self.assertEqual(self._ops_dirs(), [], "cut crossed the operation boundary")
        self.assertEqual(len(self._launches()), 0)
        proc = self._run_real_tick(cfg)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        emitted = self._emitted(proc)
        self.assertEqual([row["outcome"] for row in emitted if row.get("review") == "recovered"],
                         [outcome])
        ledger = self.dispatch_root / cr._RECOVERY_DIR / cr._RECOVERY_LEDGER_NAME
        decisions = [json.loads(line) for line in ledger.read_text().splitlines()]
        self.assertIn(outcome, [row["outcome"] for row in decisions])
        self.assertEqual(emitted[-1]["review"], "advisory-ok")
        self.assertEqual(len(self._launches()), 1)
        terminal_path = self._ops_dirs()[0] / cr._TERMINAL_EVIDENCE
        terminal = json.loads(terminal_path.read_text())
        digest = hashlib.sha256(json.dumps(terminal, sort_keys=True, separators=(",", ":"),
                                           allow_nan=False).encode()).hexdigest()
        lease = LeaseStore(self.store_path).get_lease(terminal["attempt_id"])
        self.assertEqual((lease.state, lease.terminal_ref), (LeaseState.RELEASED, digest))
        for attempt_id, state in self._leases():
            if attempt_id != terminal["attempt_id"]:
                previous = LeaseStore(self.store_path).get_lease(attempt_id)
                self.assertEqual((state, previous.terminal_ref), (LeaseState.RELEASED.value, None))

    def _assert_effect_recovery(self, cfg: Path, predicate, *, started: bool, cut: str,
                                claude_delay: float = 0.0) -> None:
        self._kill_at(cfg, predicate, claude_delay=claude_delay)
        before = self._launches()
        if started:
            self.assertEqual(len(before), 1, "cut did not reach child_started")
        else:
            # The externally observed opened boundary can race with child_started.
            self.assertLessEqual(len(before), 1)
        marker_exists = (self.composer_state / "dispatch.json").exists()
        binding_path = cr._batch_file(self.dispatch_root, "binding", self._batch_id())
        old_binding = json.loads(binding_path.read_text()) if binding_path.exists() else None
        terminals = {op: (op / cr._TERMINAL_EVIDENCE).read_bytes()
                     for op in self._ops_dirs() if (op / cr._TERMINAL_EVIDENCE).exists()}
        if cut == "p8":
            self.assertFalse(self._journal_has("child_exited"), "missed the child-start cut")
        elif cut == "p9":
            self.assertFalse(self._journal_has("outcome"), "missed the child-exit cut")
        elif cut == "p11":
            self.assertFalse(terminals, "missed the outcome cut")
        elif cut == "p12":
            self.assertTrue(terminals, "terminal record absent at cut")
            self.assertFalse(marker_exists, "missed the terminal-publication cut")
        elif cut == "p14":
            self.assertTrue(terminals, "terminal record absent at marker cut")
            self.assertTrue(marker_exists, "marker absent at cut")
        proc = self._run_real_tick(cfg)
        emitted = self._emitted(proc)
        if not started and not before and proc.returncode == 0 and not marker_exists:
            self.assertEqual([row["outcome"] for row in emitted if row.get("review") == "recovered"],
                             ["no_effect_cleared"], proc.stdout + proc.stderr)
            self.assertEqual(emitted[-1].get("review"), "advisory-ok")
            self.assertEqual(len(self._launches()), 1)
            terminal_ops = [op for op in self._ops_dirs() if (op / cr._TERMINAL_EVIDENCE).exists()]
            self.assertEqual(len(terminal_ops), 1)
            self._assert_terminal_release(terminal_ops[0])
            if old_binding:
                old_lease = LeaseStore(self.store_path).get_lease(old_binding["attempt_id"])
                if old_lease is not None:
                    self.assertEqual((old_lease.state, old_lease.terminal_ref), (LeaseState.RELEASED, None))
            return
        self.assertEqual(self._launches(), before)
        ops = self._ops_dirs()
        self.assertEqual(len(ops), 1)
        rows = bwa.Journal(ops[0] / "journal.jsonl").read()
        outcomes = [row["outcome"] for row in rows if row.get("event") == "outcome"]
        self.assertEqual(len(outcomes), 1, rows)
        binding = json.loads(cr._batch_file(self.dispatch_root, "binding", self._batch_id()).read_text()) if not marker_exists else None
        terminal_path = ops[0] / cr._TERMINAL_EVIDENCE
        ledger = self.dispatch_root / cr._RECOVERY_DIR / cr._RECOVERY_LEDGER_NAME
        decisions = [json.loads(line) for line in ledger.read_text().splitlines()]
        decision = decisions[-1]
        if terminals:
            self.assertEqual(terminal_path.read_bytes(), terminals[ops[0]])
            terminal = json.loads(terminal_path.read_text())
            digest = hashlib.sha256(json.dumps(terminal, sort_keys=True, separators=(",", ":"),
                                               allow_nan=False).encode()).hexdigest()
            lease = LeaseStore(self.store_path).get_lease(terminal["attempt_id"])
            self.assertEqual((lease.state, lease.terminal_ref), (LeaseState.RELEASED, digest))
            self.assertEqual(outcomes[0]["result_status"], "ok")
            if marker_exists:
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                self.assertEqual(emitted[-1].get("review"), "noop")
                self.assertIn(decision["outcome"], ("terminal_already_released", "accepted_marker_cleared"))
            else:
                self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
                self.assertEqual(emitted[-1].get("status"), "hold:managed-reconciliation")
                self.assertIn(decision["outcome"], ("terminal_released_unaccepted_kept", "terminal_already_released_unaccepted_kept"))
        else:
            self.assertFalse(terminal_path.exists())
            self.assertIsNotNone(binding)
            lease = LeaseStore(self.store_path).get_lease(binding["attempt_id"])
            self.assertEqual((lease.state, lease.terminal_ref), (LeaseState.STARTING, None))
            self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
            self.assertEqual(emitted[-1].get("status"), "hold:managed-reconciliation")
            status = outcomes[0]["result_status"]
            if cut == "p8":
                self.assertEqual(status, "unresolved")
            if cut == "p11":
                self.assertEqual(status, "ok")
            if status == "ok":
                self.assertEqual((decision["outcome"], decision.get("detail")),
                                 ("reconciliation_required", "missing_terminal_evidence"))
            else:
                self.assertIn(status, ("unresolved", "not_accepted"))
                self.assertEqual(decision["outcome"], f"settled_{status}_kept")
                self.assertTrue(cr._batch_file(self.dispatch_root, "unresolved", self._batch_id()).exists())

    def test_p4_sigkill_at_managed_intent(self) -> None:
        cfg = self._setup_tick()
        intent = self._batch_dir() / cr._MANAGED_INTENT
        self._assert_pre_effect_recovery(
            cfg, lambda: os.path.lexists(intent),
            outcome="intent_without_binding_cleared", binding_expected=False)

    def test_p5_sigkill_at_binding_write(self) -> None:
        cfg = self._setup_tick()
        binding = cr._batch_file(self.dispatch_root, "binding", self._batch_id())
        self._assert_pre_effect_recovery(
            cfg, lambda: os.path.lexists(binding),
            outcome="no_effect_cleared", binding_expected=True)

    def test_p7_sigkill_at_journal_opened(self) -> None:
        cfg = self._setup_tick(claude_delay=0.3)
        self._assert_effect_recovery(
            cfg, lambda: self._journal_has("opened"), started=False, cut="p7", claude_delay=0.3)

    def test_p8_sigkill_at_journal_child_started(self) -> None:
        cfg = self._setup_tick(claude_delay=0.4)
        self._assert_effect_recovery(
            cfg, lambda: self._journal_has("child_started"), started=True, cut="p8", claude_delay=0.4)

    def test_p9_sigkill_at_journal_child_exited(self) -> None:
        cfg = self._setup_tick(claude_delay=0.2)
        self._assert_effect_recovery(
            cfg, lambda: self._journal_has("child_exited"), started=True, cut="p9", claude_delay=0.2)

    def test_p11_sigkill_at_journal_outcome(self) -> None:
        cfg = self._setup_tick(claude_delay=0.2)
        self._assert_effect_recovery(
            cfg, lambda: self._journal_has("outcome"), started=True, cut="p11", claude_delay=0.2)

    def test_p11_reconcile_frees_the_lease_and_keeps_the_ok_batch_held(self) -> None:
        """An ok outcome with no terminal record (a cut after the outcome, or a lookup
        that failed before the record was written) holds without a kept marker; the
        operator verb still frees its STARTING lease, keeps the batch held, and only a
        named retry reviews it again."""
        cfg = self._setup_tick(claude_delay=0.2)
        self._kill_at(cfg, lambda: self._journal_has("outcome"), claude_delay=0.2)
        held = self._run_real_tick(cfg)
        self.assertEqual(self._emitted(held)[-1].get("status"), "hold:managed-reconciliation")
        batch = self._batch_id()
        binding = json.loads(cr._batch_file(self.dispatch_root, "binding", batch).read_text())
        store = LeaseStore(self.store_path)
        self.assertEqual(store.get_lease(binding["attempt_id"]).state, LeaseState.STARTING)
        before = self._launches()
        done = self._run_real_tick(cfg, "--reconcile", batch)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertTrue(self._emitted(done)[-1]["held"])
        self.assertEqual(store.get_lease(binding["attempt_id"]).state, LeaseState.RELEASED)
        again = self._run_real_tick(cfg)
        self.assertEqual(again.returncode, 2, again.stdout + again.stderr)
        self.assertEqual(self._emitted(again)[-1].get("status"), "hold:managed-reconciliation")
        self.assertEqual(self._launches(), before)                 # held: never relaunched
        self.assertEqual(self._run_real_tick(cfg, "--reconcile", batch).returncode, 0)
        retried = self._run_real_tick(cfg, "--reconcile", batch, "--retry")
        self.assertEqual(retried.returncode, 0, retried.stdout + retried.stderr)
        review = self._run_real_tick(cfg)
        self.assertEqual(self._emitted(review)[-1].get("review"), "advisory-ok",
                         review.stdout + review.stderr)
        self.assertEqual(len(self._launches()), len(before) + 1)

    def test_p12_sigkill_at_terminal_evidence(self) -> None:
        cfg = self._setup_tick(claude_delay=0.2)
        self._assert_effect_recovery(
            cfg,
            lambda: any((op / cr._TERMINAL_EVIDENCE).exists() for op in self._ops_dirs()),
            started=True, cut="p12", claude_delay=0.2,
        )

    def test_p14_sigkill_at_dispatch_marker(self) -> None:
        cfg = self._setup_tick(claude_delay=0.2)
        marker = self.composer_state / "dispatch.json"
        self._assert_effect_recovery(
            cfg, lambda: os.path.lexists(marker), started=True, cut="p14", claude_delay=0.2)


def setUpModule():
    from tools.swarmharness.test_scheduler_fixture import SchedulerFixture
    global _scheduler_fixture
    _scheduler_fixture = SchedulerFixture()


def tearDownModule():
    _scheduler_fixture.close()
