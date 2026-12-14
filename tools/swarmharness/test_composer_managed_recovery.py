"""Restart and recovery through the INSTALLED tick: real crashes, real kills, real contention.

Every identity is invented. The tick is the unmodified staged bootstrap. A crash of the
controller is a real SIGKILL of the tick process, fired by the fake ``ssh`` right after the
lease authority answered a named operation; a crash of the reviewer is a real SIGKILL of
the child process the dispatcher journaled.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time
from unittest import mock

from . import broker_worker_adapter as bwa
from . import composer_review as cr
from . import test_composer_managed_assembly as asm
from .auth_run_lease import Hold, HoldCause, LeaseState, LeaseStore, ReleaseReceipt


class _TickBase(asm._AssemblyBase):
    def _config(self, mode: str = "normal") -> Path:
        staged = self._stage_generation()
        self._enroll()
        self._write_claude(mode)
        return self._write_config(staged)

    def _env(self) -> dict:
        return {"HOME": str(self.home), "COMPOSER_STATE": str(self.composer_state),
                "PATH": f"{self.bindir}:{os.environ.get('PATH', '')}"}

    def _popen(self, cfg: Path) -> subprocess.Popen:
        return subprocess.Popen(
            [sys.executable, "-I", "-B", str(self.bootstrap), "--config", str(cfg)],
            env=self._env(), cwd=str(self.base), stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True)

    @staticmethod
    def _emitted(stdout: str) -> list[dict]:
        return [json.loads(line) for line in stdout.splitlines() if line.startswith("{")]

    def _batch(self) -> str:
        rows, _faults = cr.load_outbox_bytes(cr.OUTBOX.read_bytes())
        return cr.build_batch(rows)[0]

    def _intent(self) -> Path:
        return self.composer_state / "reviews" / f"batch-{self._batch()}" / cr._MANAGED_INTENT

    def _record(self, kind: str) -> Path:
        return cr._batch_file(self.dispatch_root, kind, self._batch())

    def _binding(self) -> dict:
        return json.loads(self._record("binding").read_text())

    def _ledger(self) -> list[str]:
        path = self.dispatch_root / cr._RECOVERY_DIR / cr._RECOVERY_LEDGER_NAME
        if not path.exists():
            return []
        return [json.loads(line)["outcome"] for line in path.read_text().splitlines() if line]

    def _ops(self) -> list[Path]:
        """Operations that were really dispatched: those with a journal (recovery of a
        crashed operation that never started may leave an empty directory)."""
        root = self.dispatch_root / "ops"
        return sorted(p for p in root.iterdir() if (p / "journal.jsonl").exists()) if root.exists() else []

    def _lease(self, attempt_id: str):
        return LeaseStore(self.store_path).get_lease(attempt_id)

    def _terminal_digest(self, attempt_id: str) -> str:
        """The controller's digest of the attempt's terminal record: the one candidate
        (the canonical digest of the journalled evidence) the lease reference derives from."""
        row = self._lease(attempt_id)
        evidence = json.loads((self._ops()[0] / cr._TERMINAL_EVIDENCE).read_text())
        digest = hashlib.sha256(json.dumps(
            evidence, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        self.assertEqual(row.terminal_ref, digest)      # recomputed, not copied
        return digest

    def _failures(self) -> int:
        path = self.composer_state / "review-attempts.json"
        return json.loads(path.read_text()).get("consecutive_failures", 0) if path.exists() else 0

    def _wait_for_child(self, proc: subprocess.Popen, timeout: float = 90.0) -> tuple[Path, int]:
        """The journal trigger: the dispatcher's own ``child_started`` row names the pid."""
        deadline = time.time() + timeout
        while time.time() < deadline:
            for journal in (self.dispatch_root / "ops").glob("*/journal.jsonl"):
                for line in journal.read_text().splitlines():
                    try:
                        row = json.loads(line).get("row") or {}
                    except ValueError:
                        continue
                    if row.get("event") == "child_started":
                        return journal.parent, row["child"]["pid"]
            if proc.poll() is not None:
                break
            time.sleep(0.2)
        raise AssertionError("the child never started")


class CrashWindowTests(_TickBase):
    """Controller crashes at named boundaries (a real SIGKILL of the tick)."""

    def test_a_crash_after_the_lease_reservation_is_cancelled_by_the_next_tick(self) -> None:
        cfg = self._config()
        self.ssh_kill.write_text("reserve")
        crashed = self._run_real_tick(cfg)
        self.assertEqual(crashed.returncode, -signal.SIGKILL, crashed.stdout + crashed.stderr)
        # the reservation was committed at the authority, and the binding names it
        binding = self._binding()
        self.assertTrue(self._intent().exists())
        self.assertEqual(self._lease(binding["attempt_id"]).state, LeaseState.RESERVED)
        again = self._run_real_tick(cfg)
        self.assertEqual(again.returncode, 0, again.stdout + again.stderr)
        recovered = [e for e in self._emitted(again.stdout) if e.get("review") == "recovered"]
        self.assertEqual([e["outcome"] for e in recovered], ["no_effect_cleared"])
        # the crashed attempt's slot is free again, the tick then reviewed with a NEW attempt
        self.assertEqual(self._lease(binding["attempt_id"]).state, LeaseState.RELEASED)
        self.assertEqual(self._emitted(again.stdout)[-1]["review"], "advisory-ok")
        self.assertEqual(len(self._ops()), 1)

    def test_a_crash_between_the_release_and_the_marker_is_preserved_not_cleared(self) -> None:
        cfg = self._config()
        self.ssh_kill.write_text("release")
        crashed = self._run_real_tick(cfg)
        self.assertEqual(crashed.returncode, -signal.SIGKILL, crashed.stdout + crashed.stderr)
        self.assertFalse((self.composer_state / "dispatch.json").exists())
        binding = self._binding()
        self.assertEqual(self._lease(binding["attempt_id"]).state, LeaseState.RELEASED)
        for _ in range(2):                                   # and idempotently so
            tick = self._run_real_tick(cfg)
            self.assertEqual(tick.returncode, 2, tick.stdout + tick.stderr)
            self.assertEqual(self._emitted(tick.stdout)[-1]["status"], "hold:managed-reconciliation")
            self.assertTrue(self._intent().exists())         # never cleared: not accepted
            self.assertEqual(len(self._ops()), 1)            # and never dispatched again
        self.assertIn("terminal_already_released_unaccepted_kept", self._ledger())

    def test_a_refusal_that_cannot_be_persisted_holds_and_is_never_cleared(self) -> None:
        cfg = self._config("garbage_lock")
        first = self._run_real_tick(cfg)
        self.assertEqual(first.returncode, 2, first.stdout + first.stderr)
        self.assertEqual(self._emitted(first.stdout)[-1]["status"], "hold:managed-refusal-unpersisted")
        self.assertTrue(self._intent().exists())
        self.assertFalse(self._record("refused").exists())
        os.chmod(self.dispatch_root / cr._RECOVERY_DIR, 0o700)      # the records are writable again
        second = self._run_real_tick(cfg)
        self.assertEqual(second.returncode, 2, second.stdout + second.stderr)
        self.assertEqual(self._emitted(second.stdout)[-1]["status"], "hold:managed-reconciliation")
        self.assertTrue(self._intent().exists())
        self.assertEqual(len(self._ops()), 1)                       # not reviewed again

    def test_a_verdict_schema_rejection_is_preserved_until_reconciled(self) -> None:
        cfg = self._config("garbage")
        first = self._run_real_tick(cfg)
        self.assertEqual(first.returncode, 2, first.stdout + first.stderr)
        self.assertEqual(self._emitted(first.stdout)[-1]["status"], "review-rejected:verdict-schema")
        self.assertTrue(self._record("refused").exists())           # durable BEFORE it was reported
        for _ in range(2):
            tick = self._run_real_tick(cfg)
            self.assertEqual(tick.returncode, 2, tick.stdout + tick.stderr)
            self.assertEqual(self._emitted(tick.stdout)[-1]["status"], "hold:managed-reconciliation")
            self.assertTrue(self._intent().exists())
            self.assertEqual(len(self._ops()), 1)
        self.assertIn("refused_kept", self._ledger())
        # an operator reconciling it (intent and records removed) lets the batch run again
        self._intent().unlink()
        for kind in ("binding", "refused"):
            self._record(kind).unlink()
        self._write_claude("normal")
        redo = self._run_real_tick(cfg)
        self.assertEqual(redo.returncode, 0, redo.stdout + redo.stderr)
        self.assertEqual(self._emitted(redo.stdout)[-1]["review"], "advisory-ok")

    def test_the_acceptance_marker_names_the_dispatch_it_accepts(self) -> None:
        cfg = self._config()
        tick = self._run_real_tick(cfg)
        self.assertEqual(tick.returncode, 0, tick.stdout + tick.stderr)
        marker = json.loads((self.composer_state / "dispatch.json").read_text())
        evidence = json.loads((self._ops()[0] / cr._TERMINAL_EVIDENCE).read_text())
        # the acceptance names the WHOLE verified terminal attempt (cycle 5, items 2/3)
        terminal_digest = hashlib.sha256(json.dumps(
            evidence, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest()
        self.assertEqual(marker["acceptance"], {
            "lease_binding_id": evidence["binding_id"], "attempt_id": evidence["attempt_id"],
            "request_sha256": evidence["request_sha256"],
            "operation_id": evidence["operation_id"], "job_id": evidence["job_id"],
            "terminal_digest": terminal_digest, "batch_dir": marker["review_dir"],
            "outbox_sha256": marker["outbox_sha256"]})
        self.assertFalse(self._intent().exists())      # cleared only after that marker was durable

    def test_a_schema_rejected_rereview_with_a_stale_marker_is_preserved(self) -> None:
        """B3: an OLDER same-batch acceptance marker is not acceptance of the new dispatch."""
        cfg = self._config()
        first = self._run_real_tick(cfg)
        self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
        stale = json.loads((self.composer_state / "dispatch.json").read_text())
        original = cr.OUTBOX.read_bytes()
        cr.OUTBOX.write_bytes(original * 2)             # same batch, a different outbox: re-reviewed
        self._write_claude("garbage")
        second = self._run_real_tick(cfg)
        self.assertEqual(second.returncode, 2, second.stdout + second.stderr)
        self.assertEqual(self._emitted(second.stdout)[-1]["status"], "review-rejected:verdict-schema")
        self.assertEqual(json.loads((self.composer_state / "dispatch.json").read_text()), stale)
        for _ in range(2):
            tick = self._run_real_tick(cfg)
            self.assertEqual(tick.returncode, 2, tick.stdout + tick.stderr)
            self.assertEqual(self._emitted(tick.stdout)[-1]["status"], "hold:managed-reconciliation")
            self.assertTrue(self._intent().exists())    # never cleared as "accepted"
            self.assertEqual(len(self._ops()), 2)       # and never reviewed a third time

    def test_a_lost_reserve_response_is_recovered_by_releasing_the_reservation(self) -> None:
        cfg = self._config()
        self.ssh_drop.write_text("reserve:3")           # the authority commits; every reply is lost
        first = self._run_real_tick(cfg)
        self.assertEqual(first.returncode, 2, first.stdout + first.stderr)
        # NOT a typed refusal: the intent and the binding stay, naming the attempt
        self.assertEqual(self._emitted(first.stdout)[-1]["status"], "hold:managed-effect-unknown")
        self.assertTrue(self._intent().exists())
        attempt = self._binding()["attempt_id"]
        self.assertEqual(self._lease(attempt).state, LeaseState.RESERVED)   # the slot is held
        second = self._run_real_tick(cfg)
        self.assertEqual(second.returncode, 0, second.stdout + second.stderr)
        recovered = [e for e in self._emitted(second.stdout) if e.get("review") == "recovered"]
        self.assertEqual([e["outcome"] for e in recovered], ["no_effect_cleared"])
        self.assertEqual(self._lease(attempt).state, LeaseState.RELEASED)
        self.assertEqual(self._emitted(second.stdout)[-1]["review"], "advisory-ok")

    def test_orphans_of_an_interrupted_cleanup_are_swept_and_never_block_a_tick(self) -> None:
        cfg = self._config()
        orphan = "deadbeef00000001"
        cr.write_managed_binding(self.dispatch_root, orphan, {"schema": 1, "batch": orphan})
        cr._persist_kept(self.dispatch_root, "refused", orphan, "a" * 64)
        orphan_binding = cr._batch_file(self.dispatch_root, "binding", orphan)
        self.assertTrue(orphan_binding.exists())
        tick = self._run_real_tick(cfg)
        self.assertEqual(tick.returncode, 0, tick.stdout + tick.stderr)
        self.assertFalse(orphan_binding.exists())
        self.assertFalse(cr._batch_file(self.dispatch_root, "refused", orphan).exists())
        self.assertEqual(self._emitted(tick.stdout)[-1]["review"], "advisory-ok")

    def test_failed_release_receipt_without_exception_keeps_intent_and_holds_until_working_authority(self) -> None:
        cfg = self._config()
        self.ssh_kill.write_text("reserve")
        crashed = self._run_real_tick(cfg)
        self.assertEqual(crashed.returncode, -signal.SIGKILL, crashed.stdout + crashed.stderr)
        binding = self._binding()
        self.assertTrue(self._intent().exists())
        self.assertEqual(self._lease(binding["attempt_id"]).state, LeaseState.RESERVED)

        real_store = LeaseStore(self.store_path)

        store_path = self.store_path

        class _FailedReleaseAuthority:
            authority_path = store_path

            def get_lease(self, attempt_id: str):
                return real_store.get_lease(attempt_id)

            # the real authority's release signature, incl. the exact-tuple condition
            # recovery now always passes (gate 6, item 9)
            def release(self, attempt_id: str, *, terminal_ref=None, terminal_evidence=None,
                        expect_job_id=None, expect_binding_id=None):
                return ReleaseReceipt(False, False, None, Hold(HoldCause.CONFLICT, "authority_unavailable"))

        fake_authority = cr.ManagedReceiptAuthority(self.dispatch_root, _FailedReleaseAuthority())

        class _UnusedRunner:
            writes_managed_binding = True

            def __call__(self, _request):
                raise AssertionError("runner must not run while recovery is pending")

        emitted = []
        with mock.patch.multiple(
            cr,
            STATE=self.composer_state,
            OUTBOX=self.composer_state / "outbox.jsonl",
            MARKER=self.composer_state / "dispatch.json",
            REVIEWS=self.composer_state / "reviews",
            LOCK=self.composer_state / "lock",
            ATTEMPTS=self.composer_state / "review-attempts.json",
            HOLDS=self.composer_state / "holds.jsonl",
            LEDGER=self.composer_state / "route.json",
        ), mock.patch.object(cr, "_emit", side_effect=emitted.append):
            rc = cr.main(managed_review=_UnusedRunner(), receipt_authority=fake_authority)
        self.assertEqual(rc, 2, emitted)
        self.assertEqual(emitted[-1]["status"], "hold:managed-recovery-pending")
        self.assertTrue(self._intent().exists())
        self.assertTrue(self._record("binding").exists())
        self.assertEqual(self._lease(binding["attempt_id"]).state, LeaseState.RESERVED)
        self.assertEqual(self._ledger()[-1], "release_failed")

        again = self._run_real_tick(cfg)
        self.assertEqual(again.returncode, 0, again.stdout + again.stderr)
        recovered = [e for e in self._emitted(again.stdout) if e.get("review") == "recovered"]
        self.assertEqual([e["outcome"] for e in recovered], ["no_effect_cleared"])
        self.assertEqual(self._lease(binding["attempt_id"]).state, LeaseState.RELEASED)
        self.assertFalse(self._intent().exists())
        self.assertFalse(self._record("binding").exists())
        self.assertEqual(self._emitted(again.stdout)[-1]["review"], "advisory-ok")
        self.assertEqual(len(self._ops()), 1)

    def test_unsynced_matching_marker_is_synced_and_accepted_on_recovery_while_nonmatching_is_ignored(self) -> None:
        cfg = self._config()
        self.ssh_kill.write_text("release")
        crashed = self._run_real_tick(cfg)
        self.assertEqual(crashed.returncode, -signal.SIGKILL, crashed.stdout + crashed.stderr)
        marker_path = self.composer_state / "dispatch.json"
        self.assertFalse(marker_path.exists())
        binding = self._binding()
        self.assertEqual(self._lease(binding["attempt_id"]).state, LeaseState.RELEASED)

        # Simulate crash before original sync with a NON-matching marker: ignored.
        marker_path.write_text(json.dumps({
            "protocol": cr.REVIEW_PROTOCOL,
            "batch": self._batch(),
            "status": "advisory-ok",
            "acceptance": {
                "lease_binding_id": binding["lease_binding_id"],
                "attempt_id": "an-older-attempt",
                "request_sha256": binding["intent_sha256"],
            },
        }) + "\n")
        ignored = self._run_real_tick(cfg)
        self.assertEqual(ignored.returncode, 2, ignored.stdout + ignored.stderr)
        self.assertEqual(self._emitted(ignored.stdout)[-1]["status"], "hold:managed-reconciliation")
        self.assertTrue(self._intent().exists())
        self.assertEqual(len(self._ops()), 1)

        # The full acceptance of THIS attempt (cycle 5): its operation, job, attempt,
        # lease binding, request, the released terminal reference, its batch directory
        # and the outbox bytes it covers.
        batch_dir = self._intent().parent
        outbox_sha = hashlib.sha256(cr.OUTBOX.read_bytes()).hexdigest()
        old_acceptance = {
            "lease_binding_id": binding["lease_binding_id"],
            "attempt_id": binding["attempt_id"],
            "request_sha256": binding["intent_sha256"],
        }
        acceptance = dict(old_acceptance,
                          operation_id=binding["operation_id"], job_id=binding["job_id"],
                          # the marker names the CONTROLLER's terminal digest (the lease
                          # row holds only the authority-derived reference of it)
                          terminal_digest=self._terminal_digest(binding["attempt_id"]),
                          batch_dir=str(batch_dir), outbox_sha256=outbox_sha)
        # A MATCHING marker without the attempt's artifacts is not an acceptance: the
        # evidence barrier verifies them at every accept point.
        marker_path.write_text(json.dumps({
            "protocol": cr.REVIEW_PROTOCOL, "batch": self._batch(), "outbox_sha256": outbox_sha,
            "status": "advisory-ok", "acceptance": acceptance}) + "\n")
        bare = self._run_real_tick(cfg)
        self.assertEqual(bare.returncode, 2, bare.stdout + bare.stderr)
        self.assertTrue(self._intent().exists())
        self.assertEqual(len(self._ops()), 1)

        # Simulate crash before original sync with a MATCHING marker whose attempt
        # artifacts are on disk: recovery syncs & accepts it.
        art_dir = batch_dir / "private-evidence" / "attempts" / binding["attempt_id"]
        art_dir.mkdir(parents=True, mode=0o700)
        digests = {}
        # (cycle 5c) the artifacts the VERIFIED evidence implies: the attested output
        # (the child's sealed stdout capture, checked against the record's digest) and
        # verdict.json derived from it and the batch snapshot, as the forward path does
        from . import test_composer_managed_dispatch as dispatch_tests
        op_dir = self._ops()[0]
        evidence = json.loads((op_dir / cr._TERMINAL_EVIDENCE).read_text())
        started = bwa.Journal(op_dir / "journal.jsonl").last("child_started")
        output = (Path(started["broker_evidence"]) / "stdout").read_bytes()
        self.assertEqual(hashlib.sha256(output).hexdigest(), evidence["native_stdout_sha256"])
        route = json.loads((batch_dir / "private-evidence" / cr._route_evidence_name(
            binding["intent_sha256"])).read_bytes())      # recorded by the tick pre-launch
        attested = bwa.Journal(op_dir / "journal.jsonl").last("native_attested")
        artifacts = dispatch_tests.verified_artifacts(
            output, (batch_dir / cr.SNAPSHOT_NAME).read_bytes(), outbox_sha, route,
            session=attested["session"])
        for name, key in (("verdict.md", "verdict_md_sha256"),
                          ("verdict.json", "verdict_json_sha256"),
                          ("native-session.json", "native_session_sha256")):
            data = artifacts[name]
            (art_dir / name).write_bytes(data)
            digests[key] = hashlib.sha256(data).hexdigest()
        def full_marker(acc):
            return json.dumps({
                "protocol": cr.REVIEW_PROTOCOL,
                "batch": self._batch(),
                "status": "advisory-ok",
                **({"lease_job_id": binding["lease_job_id"]} if "lease_job_id" in binding else {}),
                "attempt_id": binding["attempt_id"],
                "review_dir": str(batch_dir),
                "outbox_sha256": outbox_sha,
                # every real marker carries the snapshot digest of its request
                "snapshot_sha256": json.loads(
                    (self._ops()[0] / cr._TERMINAL_EVIDENCE).read_text())["snapshot_sha256"],
                "artifacts": {"attempt_id": binding["attempt_id"], **digests},
                "acceptance": acc,
            }) + "\n"
        # the pre-cycle-5 three-field acceptance names no operation or terminal
        # reference: even with every artifact present it is not an acceptance
        marker_path.write_text(full_marker(old_acceptance))
        old_shape = self._run_real_tick(cfg)
        self.assertEqual(old_shape.returncode, 2, old_shape.stdout + old_shape.stderr)
        self.assertTrue(self._intent().exists())
        marker_path.write_text(full_marker(acceptance))
        accepted = self._run_real_tick(cfg)
        self.assertEqual(accepted.returncode, 0, accepted.stdout + accepted.stderr)
        recovered = [e for e in self._emitted(accepted.stdout) if e.get("review") == "recovered"]
        self.assertEqual([e["outcome"] for e in recovered], ["released"])
        self.assertIn("terminal_already_released", self._ledger())
        self.assertFalse(self._intent().exists())
        self.assertFalse(self._record("binding").exists())


class AuthorityUnavailableRestartItem2(_TickBase):
    def test_a_restart_without_outbox_or_authority_holds_never_noops(self):
        # cycle 6 item 2, through the installed entry point: a crash left an intent,
        # the outbox is then removed and the lease authority is unavailable
        cfg = self._config()
        self.ssh_kill.write_text("release")
        crashed = self._run_real_tick(cfg)
        self.assertEqual(crashed.returncode, -signal.SIGKILL, crashed.stdout + crashed.stderr)
        intent = self._intent()
        self.assertTrue(intent.exists())
        cr.OUTBOX.unlink()
        os.rename(self.store_path, self.store_path + ".unavailable")
        tick = self._run_real_tick(cfg)
        last = self._emitted(tick.stdout)[-1]
        self.assertNotEqual(tick.returncode, 0, tick.stdout + tick.stderr)
        self.assertNotEqual(last.get("why"), "outbox-absent")
        self.assertEqual(last.get("status"), "hold:managed-recovery-pending")
        self.assertTrue(intent.exists())


class HoldWithoutOutboxOrIntentItem15(_TickBase):
    """cycle 7 item 15 (N1): an unavailable-authority or enrollment hold with NO
    pending intent and NO outbox returns its named nonzero hold through the
    installed tick, never a successful outbox-absent noop."""

    def _assert_named_hold(self, tick, code):
        last = self._emitted(tick.stdout)[-1]
        self.assertNotEqual(tick.returncode, 0, tick.stdout + tick.stderr)
        self.assertNotEqual(last.get("review"), "noop")
        self.assertEqual(last.get("status"), code)
        self.assertEqual(list(cr.REVIEWS.glob("batch-*/" + cr._MANAGED_INTENT))
                         if cr.REVIEWS.exists() else [], [])

    def test_an_unavailable_authority_without_outbox_holds_by_name(self):
        cfg = self._config()
        cr.OUTBOX.unlink()
        os.rename(self.store_path, self.store_path + ".unavailable")
        self._assert_named_hold(self._run_real_tick(cfg), "hold:managed_not_enrolled")
        self.assertIn("lease_authority", self._emitted(self._run_real_tick(cfg).stdout)[-1]["detail"])

    def test_an_enrollment_hold_without_outbox_holds_by_name(self):
        cfg = self._config()
        cr.OUTBOX.unlink()
        enrollment = json.loads(self.enrollment_path.read_text())
        enrollment["enabled"] = False
        self.enrollment_path.write_text(json.dumps(enrollment))
        tick = self._run_real_tick(cfg)
        self.assertNotEqual(tick.returncode, 0, tick.stdout + tick.stderr)
        last = self._emitted(tick.stdout)[-1]
        self.assertNotEqual(last.get("review"), "noop")
        self.assertTrue(str(last.get("status", "")).startswith("hold:managed_"), last)


class RealKillTests(_TickBase):
    """A real reviewer child, killed; a real controller, killed with its child alive."""

    def _assert_preserved(self, attempt_id: str, op_dir: Path) -> None:
        journal = bwa.Journal(op_dir / "journal.jsonl")
        started = [r for r in journal.read() if r.get("event") == "child_started"]
        self.assertEqual(len(started), 1)                           # one launch, ever
        self.assertTrue(self._intent().exists())
        self.assertTrue(self._record("binding").exists())
        self.assertTrue(self._record("unresolved").exists())
        self.assertEqual(self._lease(attempt_id).state, LeaseState.STARTING)
        self.assertEqual(len(self._ops()), 1)

    def test_a_killed_reviewer_child_is_preserved_unresolved_and_never_relaunched(self) -> None:
        cfg = self._config("hang")
        proc = self._popen(cfg)
        try:
            op_dir, pid = self._wait_for_child(proc)
            os.kill(pid, signal.SIGKILL)
            out, err = proc.communicate(timeout=120)
        finally:
            if proc.poll() is None:
                proc.kill()
        self.assertEqual(proc.returncode, 2, out + err)             # the run that saw it failed loudly
        self.assertNotEqual(self._emitted(out)[-1].get("review"), "advisory-ok")
        attempt = self._binding()["attempt_id"]
        second = self._run_real_tick(cfg)
        self.assertEqual(second.returncode, 2, second.stdout + second.stderr)
        self.assertEqual(self._emitted(second.stdout)[-1]["status"], "hold:managed-reconciliation")
        self._assert_preserved(attempt, op_dir)
        failures = self._failures()
        self.assertEqual(failures, 1)                               # recorded once
        third = self._run_real_tick(cfg)                            # and idempotently
        self.assertEqual(third.returncode, 2, third.stdout + third.stderr)
        self._assert_preserved(attempt, op_dir)
        self.assertEqual(self._failures(), failures)

    def test_a_killed_controller_with_a_live_child_settles_once_the_child_is_gone(self) -> None:
        cfg = self._config("hang")
        proc = self._popen(cfg)
        try:
            op_dir, pid = self._wait_for_child(proc)
            proc.kill()                                             # the controller dies
            proc.communicate(timeout=60)
        finally:
            if proc.poll() is None:
                proc.kill()
        self.assertEqual(proc.returncode, -signal.SIGKILL)
        attempt = self._binding()["attempt_id"]
        try:
            os.kill(pid, 0)                                         # the orphaned child is alive
            while_alive = self._run_real_tick(cfg)
            # a live child is never settled or relaunched: the tick waits on it
            self.assertEqual(while_alive.returncode, 2, while_alive.stdout + while_alive.stderr)
            self.assertEqual(self._emitted(while_alive.stdout)[-1]["status"],
                             "hold:managed-recovery-pending")
            self.assertTrue(self._intent().exists())
            self.assertEqual(len(self._ops()), 1)
        finally:
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        deadline = time.time() + 30
        while time.time() < deadline:
            try:
                os.kill(pid, 0)
                time.sleep(0.2)
            except ProcessLookupError:
                break
        settled = self._run_real_tick(cfg)
        self.assertEqual(settled.returncode, 2, settled.stdout + settled.stderr)
        self.assertEqual(self._emitted(settled.stdout)[-1]["status"], "hold:managed-reconciliation")
        self._assert_preserved(attempt, op_dir)
        failures = self._failures()
        again = self._run_real_tick(cfg)
        self.assertEqual(again.returncode, 2, again.stdout + again.stderr)
        self._assert_preserved(attempt, op_dir)
        self.assertEqual(self._failures(), failures)


class OperatorReconcileTests(_TickBase):
    """``--reconcile <batch>``: the lease slot is freed, the preserved batch stays held,
    and only ``--retry`` naming the batch makes it eligible again."""

    def _preserved(self) -> tuple[Path, str]:
        cfg = self._config("hang")
        proc = self._popen(cfg)
        try:
            _op_dir, pid = self._wait_for_child(proc)
            os.kill(pid, signal.SIGKILL)
            proc.communicate(timeout=120)
        finally:
            if proc.poll() is None:
                proc.kill()
        settled = self._run_real_tick(cfg)
        self.assertEqual(self._emitted(settled.stdout)[-1]["status"], "hold:managed-reconciliation")
        self._write_claude("normal")            # a relaunch, if one happened, would now succeed
        return cfg, self._binding()["attempt_id"]

    def _assert_held(self, cfg: Path, attempt: str) -> None:
        self.assertTrue(self._intent().exists())
        self.assertTrue(self._record("unresolved").exists())
        self.assertEqual(self._lease(attempt).state, LeaseState.RELEASED)
        tick = self._run_real_tick(cfg)
        self.assertEqual(tick.returncode, 2, tick.stdout + tick.stderr)
        self.assertEqual(self._emitted(tick.stdout)[-1]["status"], "hold:managed-reconciliation")
        self.assertEqual(len(self._ops()), 1)    # never launched a second time

    def test_release_keeps_the_batch_held_until_a_retry_names_it(self) -> None:
        cfg, attempt = self._preserved()
        batch = self._batch()
        done = self._run_real_tick(cfg, "--reconcile", batch)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertEqual(self._emitted(done.stdout)[-1],
                         {"review": "reconciled", "batch": batch, "attempt_id": attempt,
                          "lease": "released", "held": True})
        self._assert_held(cfg, attempt)
        again = self._run_real_tick(cfg, "--reconcile", batch)      # idempotent
        self.assertEqual(again.returncode, 0, again.stdout + again.stderr)
        self._assert_held(cfg, attempt)
        other = self._run_real_tick(cfg, "--reconcile", "b" + batch[1:], "--retry")
        self.assertEqual(other.returncode, 2, other.stdout + other.stderr)
        self._assert_held(cfg, attempt)          # a retry naming another batch changes nothing
        retried = self._run_real_tick(cfg, "--reconcile", batch, "--retry")
        self.assertEqual(retried.returncode, 0, retried.stdout + retried.stderr)
        self.assertFalse(self._intent().exists())
        self.assertFalse(self._record("unresolved").exists())
        review = self._run_real_tick(cfg)
        self.assertEqual(review.returncode, 0, review.stdout + review.stderr)
        self.assertEqual(self._emitted(review.stdout)[-1]["review"], "advisory-ok")
        self.assertEqual(len(self._ops()), 2)
        self.assertEqual(self._run_real_tick(cfg, "--reconcile", batch, "--retry").returncode, 0)
        self.assertEqual(len(self._ops()), 2)

    def test_a_reconcile_cut_by_the_authority_or_a_crash_resumes_on_the_next_run(self) -> None:
        cfg, attempt = self._preserved()
        batch = self._batch()
        self.ssh_drop.write_text("get_lease:99")                     # never reaches the release
        cut = self._run_real_tick(cfg, "--reconcile", batch)
        self.ssh_drop.unlink()
        self.assertEqual(cut.returncode, 2, cut.stdout + cut.stderr)
        self.assertEqual(self._emitted(cut.stdout)[-1]["review"], "reconcile-refused")
        self.assertEqual(self._lease(attempt).state, LeaseState.STARTING)
        self.ssh_kill.write_text("release")                          # the release commits, we die
        crashed = self._run_real_tick(cfg, "--reconcile", batch)
        self.assertEqual(crashed.returncode, -signal.SIGKILL, crashed.stdout + crashed.stderr)
        self.assertEqual(self._lease(attempt).state, LeaseState.RELEASED)
        resumed = self._run_real_tick(cfg, "--reconcile", batch)
        self.assertEqual(resumed.returncode, 0, resumed.stdout + resumed.stderr)
        self.assertTrue(self._emitted(resumed.stdout)[-1]["held"])
        self._assert_held(cfg, attempt)


class CompetingTickTests(_TickBase):
    def test_two_simultaneous_ticks_dispatch_exactly_once(self) -> None:
        cfg = self._config("pause")
        first = self._popen(cfg)
        second = self._popen(cfg)
        results = []
        for proc in (first, second):
            out, err = proc.communicate(timeout=240)
            results.append((proc.returncode, self._emitted(out)))
        codes = sorted(code for code, _ in results)
        self.assertEqual(codes, [0, 3], results)                    # one reviewed, one saw "busy"
        busy = [emitted for code, emitted in results if code == 3][0]
        self.assertEqual(busy[-1]["review"], "busy")
        self.assertEqual(len(self._ops()), 1)                       # exactly one launch
        reserves = [line for line in self.ssh_log.read_bytes().splitlines()
                    if b'"op":"reserve"' in line.replace(b" ", b"")]
        self.assertEqual(len(reserves), 1)


def setUpModule():
    from tools.swarmharness.test_scheduler_fixture import SchedulerFixture
    global _scheduler_fixture
    _scheduler_fixture = SchedulerFixture()


def tearDownModule():
    _scheduler_fixture.close()


if __name__ == "__main__":
    import unittest

    unittest.main()
