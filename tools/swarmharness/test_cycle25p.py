"""Cycle 25 part P: gate-9 items 1, 2, 3, 4, 8, 10, 11 (composer side) and 15.

Every identity here is invented. Each test names the gate-9 item it answers.
"""

from __future__ import annotations

import errno
import hashlib
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from . import broker_worker_adapter as bwa
from . import composer_review as cr
from . import test_composer_managed_dispatch as dispatch_tests
from .test_composer_managed_dispatch import _real_miner_append
from .test_cycle23p import _Tick, _state_patches
from .test_m1_batch_guard import reviewed_state


def _is_advisory_marker(name, data) -> bool:
    raw = data if isinstance(data, bytes) else data.encode()
    return name == "dispatch.json" and b'"advisory-ok"' in raw


def _open_fds() -> set:
    return set(os.listdir("/proc/self/fd"))


class _TwoBatches(_Tick):
    """Batch A accepted by a real managed run, then the miners' outbox moves on to
    batch B (a new proposal): B's publication REPLACES A's acceptance marker."""

    def _accepted_a_then_b(self, name):
        rc, emitted, marker_a, _f, state = self._fresh_run(name)
        self.assertEqual(rc, 0, emitted)
        self.assertEqual(marker_a.get("status"), "advisory-ok")
        a_bytes = (state / "dispatch.json").read_bytes()
        self.proposal = dict(self.proposal, pattern_id=f"{name}-second-proposal")
        (state / "outbox.jsonl").write_bytes(json.dumps(self.proposal).encode() + b"\n")
        return state, a_bytes, marker_a


# --- item 1 (B2): a replacement never discards the prior acceptance ----------------

class Item1ReplacementPreservesThePriorAcceptance(_TwoBatches):

    @staticmethod
    def _failing_marker_dir_sync():
        real_publish = cr.durable_fs.publish_atomic_at
        real_fsync = os.fsync

        def publish(dir_fd, name, data, *, mode=0o600, on_rename=None):
            if not _is_advisory_marker(name, data):
                return real_publish(dir_fd, name, data, mode=mode, on_rename=on_rename)

            def fsync(fd):
                if fd == dir_fd:
                    raise OSError(errno.EIO, "invented directory sync failure")
                return real_fsync(fd)
            with mock.patch.object(cr.durable_fs.os, "fsync", side_effect=fsync):
                return real_publish(dir_fd, name, data, mode=mode, on_rename=on_rename)
        return mock.patch.object(cr.durable_fs, "publish_atomic_at", side_effect=publish)

    def test_item1_a_replacement_sync_error_keeps_candidate_intent_and_prior(self):
        state, a_bytes, _marker_a = self._accepted_a_then_b("replace-sync")
        rc, emitted, marker = self._tick(state, extra_patches=[self._failing_marker_dir_sync()])
        self.assertNotEqual(rc, 0)
        self.assertEqual(emitted[-1]["status"], "hold:managed-recovery-pending", emitted)
        # the published candidate is kept ...
        batch_b = cr.build_batch([self.proposal])[0]
        self.assertEqual((marker.get("batch"), marker.get("status")), (batch_b, "advisory-ok"))
        # ... with its intent ...
        b_dir = self._batch_dir(state)
        self.assertTrue((b_dir / cr._MANAGED_INTENT).exists())
        # ... and the PRIOR acceptance, byte for byte, in B's private evidence
        record = json.loads((b_dir / "private-evidence" / "prior-marker.json").read_text())
        self.assertEqual(record["prior"].encode(), a_bytes)

    def test_item1_a_retracted_replacement_restores_the_prior_acceptance(self):
        state, a_bytes, _marker_a = self._accepted_a_then_b("replace-mismatch")
        real = cr._verify_attempt_evidence

        def live_mismatch(state_root, binding, *, require=()):
            if tuple(require) == ("accepted_attempt",) and binding.get("batch") == \
                    cr.build_batch([self.proposal])[0]:
                return cr.Mismatch("invented_live_mismatch")
            return real(state_root, binding, require=require)
        rc, emitted, _marker = self._tick(state, extra_patches=[
            mock.patch.object(cr, "_verify_attempt_evidence", side_effect=live_mismatch)])
        self.assertNotEqual(rc, 0)
        self.assertEqual(emitted[-1]["status"], "hold:managed-terminal-unverified", emitted)
        self.assertEqual((state / "dispatch.json").read_bytes(), a_bytes)


class Item1RetractionNeverDiscardsAGeneration(unittest.TestCase):

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name)
        patcher = mock.patch.multiple(cr, **_state_patches(self.state))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.a_bytes = (json.dumps({"protocol": cr.REVIEW_PROTOCOL, "batch": "batch-a-example",
                                    "status": "advisory-ok", "acceptance": {"x": 1}},
                                   indent=1) + "\n").encode()
        self.b_bytes = (json.dumps({"protocol": cr.REVIEW_PROTOCOL, "batch": "b",
                                    "status": "advisory-ok"}, indent=1) + "\n").encode()
        self.evidence = self.state / "reviews" / "batch-b" / "private-evidence"
        self.evidence.mkdir(parents=True)

    def _prior(self, text):
        (self.evidence / "prior-marker.json").write_text(json.dumps({"schema": 1, "prior": text}))

    def test_item1_retraction_restores_the_exact_prior_marker(self):
        cr.MARKER.write_bytes(self.b_bytes)
        self._prior(self.a_bytes.decode())
        cr._mismatch_gate(cr.Mismatch("invented"), "retract", batch="b")
        self.assertEqual(cr.MARKER.read_bytes(), self.a_bytes)

    def test_item1_retraction_never_touches_another_generation(self):
        # the rename was lost: the prior generation is what is on disk
        cr.MARKER.write_bytes(self.a_bytes)
        self._prior(self.a_bytes.decode())
        cr._mismatch_gate(cr.Mismatch("invented"), "retract", batch="b")
        self.assertEqual(cr.MARKER.read_bytes(), self.a_bytes)

    def test_item1_without_a_prior_the_candidate_is_marked_uncommitted(self):
        cr.MARKER.write_bytes(self.b_bytes)
        self._prior(None)
        cr._mismatch_gate(cr.Mismatch("invented"), "retract", batch="b")
        self.assertEqual(json.loads(cr.MARKER.read_text())["status"], "storage-uncommitted")


# --- items 2 and 8 (B3/B5): E4 against the REAL outbox; no copy outside private ------

class Items2And8RealOutboxFence(_Tick):

    def test_item2_the_real_writer_updating_the_outbox_during_review_is_stale(self):
        stub = self._stub_runner()

        def runner(request):
            _real_miner_append(cr.OUTBOX.parent, "e4-written-during-review")    # locked
            return stub(request)
        rc, emitted, marker, _f, _state = self._fresh_run("e4-review", runner=runner)
        self.assertNotEqual(rc, 0)
        self.assertEqual(emitted[-1]["status"], "stale-basis", emitted)
        self.assertNotEqual(marker.get("status"), "advisory-ok")

    def test_item2_a_legacy_unlocked_append_before_the_final_fence_is_detected(self):
        real = cr._write_private_attempt_artifact
        done = []

        def artifact(*a, **k):
            if not done:                     # after the post-review check, before the fence
                done.append(True)
                _real_miner_append(cr.OUTBOX.parent, "e4-legacy-late", locked=False)
            return real(*a, **k)
        rc, emitted, marker, _f, _state = self._fresh_run("e4-legacy", extra_patches=[
            mock.patch.object(cr, "_write_private_attempt_artifact", side_effect=artifact)])
        self.assertTrue(done)
        self.assertNotEqual(rc, 0)
        self.assertEqual(emitted[-1]["status"], "stale-basis", emitted)
        self.assertNotEqual(marker.get("status"), "advisory-ok")

    def test_item8_no_proposal_bytes_are_written_outside_the_private_batch_tree(self):
        """Every write of proposal text during a managed run, staging temps included
        (checked at write time, not only what survives), lands under the verified
        private review ancestry. No exemption."""
        unique = b"invented-unique-proposal-text-c25"
        self.proposal = dict(self.proposal, pattern_id=unique.decode())
        writes = []
        real_write, real_pwrite = os.write, os.pwrite

        def where(fd):
            try:
                return os.readlink(f"/proc/self/fd/{fd}")
            except OSError:
                return "?"

        def write(fd, data):
            if unique in bytes(data):
                writes.append(where(fd))
            return real_write(fd, data)

        def pwrite(fd, data, offset):
            if unique in bytes(data):
                writes.append(where(fd))
            return real_pwrite(fd, data, offset)
        rc, emitted, marker, _f, state = self._fresh_run("privacy", extra_patches=[
            mock.patch.object(os, "write", side_effect=write),
            mock.patch.object(os, "pwrite", side_effect=pwrite)])
        self.assertEqual(rc, 0, emitted)
        self.assertTrue(writes, "the run wrote no proposal bytes at all")
        reviews = str(state / "reviews") + "/batch-"
        outside = [w for w in writes if not w.startswith(reviews)]
        self.assertEqual(outside, [])
        self.assertFalse((state / cr.MANAGED_OUTBOX_NAME).exists())


# --- item 3 (B3): the full persisted binding, lease job id included -----------------

class Item3PersistedBindingAgreesInFull(unittest.TestCase):

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.root = self.base / "evidence"
        self.root.mkdir(mode=0o700)
        self.authority = cr.ManagedReceiptAuthority(
            dispatch_root=self.root, lease_store=dispatch_tests._FixtureLeaseStore())

    def _binding(self, batch, **changes):
        fields = {"schema": 1, "batch": batch, "intent_sha256": "a" * 64, "intent_id": "i1",
                  "operation_id": "fixture-op", "job_id": "fixture-job",
                  "lease_job_id": "fixture-job", "attempt_id": "attempt-1",
                  "lease_binding_id": "fixture-binding", "store_root": "/invented",
                  "dispatch_root": str(self.root)}
        fields.update(changes)
        cr.write_managed_binding(self.root, batch, fields)

    def test_item3_live_acceptance_refuses_a_binding_with_another_lease_job_id(self):
        term_payload = {"binding_id": "fixture-binding", "invented": True}
        digest = hashlib.sha256(json.dumps(term_payload, sort_keys=True, separators=(",", ":"),
                                           allow_nan=False).encode()).hexdigest()
        op = self.root / "ops" / "fixture-op"
        op.mkdir(parents=True)
        (op / cr._TERMINAL_EVIDENCE).write_text(json.dumps(term_payload))
        term = cr.ManagedTerminalReceipt(
            terminal_digest=digest, journal_digest="b" * 64, invocation_sha256="b" * 64,
            child_exit_sha256="b" * 64, start_receipt_sha256="b" * 64, job_id="fixture-job",
            attempt_id="attempt-1", operation_id="fixture-op", lease_state="released",
            lease_terminal_ref=digest, lease_job_id="fixture-lease-job")
        runner = mock.Mock(writes_managed_binding=True)
        self._binding("b", lease_job_id="another-lease-job")            # disagrees
        with self.assertRaises(cr._BindingInvalid):
            cr._acceptance_record(runner, self.authority, "b", "a" * 64, terminal_receipt=term)
        self._binding("b", lease_job_id="fixture-lease-job")            # agrees
        acc = cr._acceptance_record(runner, self.authority, "b", "a" * 64, terminal_receipt=term)
        self.assertEqual(acc["attempt_id"], "attempt-1")

    def _accepted(self):
        reviewed_state(self.base, "accepted")
        state = self.base / "accepted"
        marker = json.loads((state / "dispatch.json").read_text())
        return state, marker

    def _verify(self, state, marker):
        with dispatch_tests.fixture_terminal_attempt():
            return cr._verify_attempt_evidence(
                state, {"batch": marker["batch"], "marker_path": state / "dispatch.json",
                        "receipt_authority": self.authority},
                require=("accepted_attempt",))

    def test_item3_the_shared_acceptance_check_compares_the_whole_binding(self):
        state, marker = self._accepted()
        self._binding(marker["batch"], lease_job_id="another-lease-job")
        res = self._verify(state, marker)
        self.assertIsInstance(res, cr.Mismatch)
        self.assertEqual(res.reason, "binding_disagrees_with_attempt")
        for field in ("operation_id", "job_id", "attempt_id", "lease_binding_id", "intent_sha256"):
            with self.subTest(field=field):
                self._binding(marker["batch"], **{field: "e" * 64 if field == "intent_sha256"
                                                  else "another-value"})
                self.assertIsInstance(self._verify(state, marker), cr.Mismatch)
        self._binding(marker["batch"])
        self.assertIsInstance(self._verify(state, marker), cr.Verified)

    def test_item3_cleanup_requires_the_proof_and_an_unchanged_binding(self):
        state, marker = self._accepted()
        batch = marker["batch"]
        batch_dir = state / "reviews" / f"batch-{batch}"
        binding_path = cr._batch_file(self.root, "binding", batch)
        self._binding(batch)
        res = self._verify(state, marker)
        self.assertIsInstance(res, cr.Verified)
        # a bare Verified (no comparison made) never clears
        with self.assertRaises(ValueError):
            cr._clear_verified(batch_dir, self.root, cr.Verified({"acceptance_format": "current"}))
        # a binding changed after the comparison never clears
        self._binding(batch, lease_job_id="another-lease-job")
        with self.assertRaises(cr._BindingChanged):
            cr._clear_verified(batch_dir, self.root, res)
        self.assertTrue(binding_path.exists())
        # the compared binding clears
        self._binding(batch)
        res = self._verify(state, marker)
        cr._clear_verified(batch_dir, self.root, res)
        self.assertFalse(binding_path.exists())


# --- item 4 (B3): dispatcher storage errors are pending; no success over a hold -----

class Item4DispatcherStorageErrorsArePending(unittest.TestCase):

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def _settle(self, error):
        f = {"batch": "b", "root": self.root, "intent_sha256": "a" * 64,
             "binding": {"store_root": str(self.root / "store"), "operation_id": "op",
                         "attempt_id": "att"},
             "lease": "starting"}
        with mock.patch.object(cr, "_recovery_dispatcher", side_effect=error):
            return cr._act_settle(cr.ST_STARTED)(f)

    def test_item4_a_storage_error_building_the_dispatcher_is_pending_recovery(self):
        for error in (OSError(errno.EIO, "invented"), bwa.Hold("evidence_root_unsynced"),
                      bwa.Hold("missing_evidence_root")):
            with self.subTest(error=repr(error)):
                held = self._settle(error)
                self.assertTrue(held.pending, held)
        # a configuration refusal stays a reconciliation hold
        held = self._settle(bwa.Hold("unsafe_evidence_root"))
        self.assertEqual(held[0], "hold:managed-reconciliation")


class Item4NoSuccessfulNoopOverARecoveryHold(_Tick):

    def _deferred(self):
        hold = cr._RecoveryHold("hold:managed-reconciliation", "invented", "zz-example")
        return mock.patch.object(cr, "_recover_pending_managed_intents",
                                 return_value=(None, {"zz-example": hold}))

    def test_item4_absent_or_empty_outbox_reports_the_recovery_hold(self):
        for name, prepare in (("absent", lambda s: (s / "outbox.jsonl").unlink()),
                              ("empty", lambda s: (s / "outbox.jsonl").write_bytes(b""))):
            with self.subTest(name):
                rc, emitted, _m, _f, _s = self._fresh_run(
                    f"noop-{name}", pre=prepare, extra_patches=[self._deferred()])
                self.assertNotEqual(rc, 0, emitted)
                self.assertEqual(emitted[-1]["status"], "hold:managed-reconciliation", emitted)
                self.assertFalse(any(e.get("review") == "noop" for e in emitted), emitted)


# --- item 10 (N1): recovery resumes a released attempt's publication -----------------

def _recovery_base():
    from .test_composer_managed_recovery import _TickBase
    return _TickBase


class Item10ResumePublication(_recovery_base()):
    """The INSTALLED tick. The state is exactly what a gate-8 item-12 retryable hold
    leaves: the reviewer ran, the lease is RELEASED with its terminal reference, the
    released result is recorded, and nothing was published (no marker, no attempt
    artifacts, intent and binding kept)."""

    def _held_after_release(self):
        from .auth_run_lease import LeaseStore
        cfg = self._config()
        first = self._run_real_tick(cfg)
        self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
        op_dir = self._ops()[0]
        evidence = json.loads((op_dir / cr._TERMINAL_EVIDENCE).read_text())
        batch = self._batch()
        bdir = self.composer_state / "reviews" / f"batch-{batch}"
        (self.composer_state / "dispatch.json").unlink()
        for path in sorted((bdir / "private-evidence" / "attempts").rglob("*"), reverse=True):
            path.rmdir() if path.is_dir() else path.unlink()
        prior = bdir / "private-evidence" / "prior-marker.json"
        if prior.exists():
            prior.unlink()
        (bdir / cr._MANAGED_INTENT).write_text(json.dumps(
            {"schema": 1, "request_sha256": evidence["request_sha256"], "intent_id": "i1",
             "binding": True}) + "\n")
        cr.write_managed_binding(self.dispatch_root, batch, {
            "schema": 1, "batch": batch, "intent_sha256": evidence["request_sha256"],
            "intent_id": "i1", "operation_id": evidence["operation_id"],
            "job_id": evidence["job_id"],
            "lease_job_id": LeaseStore(self.store_path).get_lease(evidence["attempt_id"]).job_id,
            "attempt_id": evidence["attempt_id"], "lease_binding_id": evidence["binding_id"],
            "store_root": str(list(self.state_root.glob("run-*"))[0] / "job"),
            "dispatch_root": str(self.dispatch_root), "broker_root": "",
        })
        return cfg, evidence, bdir

    def test_item10_recovery_publishes_the_released_attempt(self):
        cfg, evidence, bdir = self._held_after_release()
        tick = self._run_real_tick(cfg)
        self.assertEqual(tick.returncode, 0, tick.stdout + tick.stderr)
        recovered = [e for e in self._emitted(tick.stdout) if e.get("review") == "recovered"]
        self.assertEqual([e["outcome"] for e in recovered], ["published"], tick.stdout)
        marker = json.loads((self.composer_state / "dispatch.json").read_text())
        self.assertEqual(marker["status"], "advisory-ok")
        self.assertEqual(marker["acceptance"]["attempt_id"], evidence["attempt_id"])
        self.assertEqual(marker["acceptance"]["request_sha256"], evidence["request_sha256"])
        self.assertFalse((bdir / cr._MANAGED_INTENT).exists())
        self.assertFalse(self._record("binding").exists())
        self.assertEqual(len(self._ops()), 1)                 # never dispatched again
        self.assertNotIn("terminal_already_released_unaccepted_kept", self._ledger())
        self.assertIn("published_on_recovery", self._ledger())

    def test_item10_a_changed_outbox_is_a_confirmed_non_acceptance(self):
        cfg, _evidence, bdir = self._held_after_release()
        _real_miner_append(self.composer_state, "item10-later-proposal")
        tick = self._run_real_tick(cfg)
        recovered = [e for e in self._emitted(tick.stdout) if e.get("review") == "recovered"]
        self.assertEqual([e["outcome"] for e in recovered], ["released_unaccepted"], tick.stdout)
        self.assertTrue((bdir / cr._MANAGED_INTENT).exists())
        self.assertFalse((self.composer_state / "dispatch.json").exists())

    def test_item10_a_released_record_the_evidence_does_not_confirm_is_not_published(self):
        cfg, evidence, bdir = self._held_after_release()
        record = bdir / "private-evidence" / cr._released_record_name(evidence["request_sha256"])
        payload = json.loads(record.read_text())
        payload["stdout_b64"] = "aW52ZW50ZWQK"                   # not the verified output
        record.write_text(json.dumps(payload))
        tick = self._run_real_tick(cfg)
        recovered = [e for e in self._emitted(tick.stdout) if e.get("review") == "recovered"]
        self.assertEqual([e["outcome"] for e in recovered], ["released_unaccepted"], tick.stdout)
        self.assertFalse((self.composer_state / "dispatch.json").exists())


# --- item 11 (N1): an unavailable transcript is retried, never settled --------------

class Item11TranscriptUnavailableIsNotInvalid(unittest.TestCase):

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name) / "evidence"
        root.mkdir(mode=0o700)
        (root / "broker").mkdir(mode=0o700)
        self.session = "00000000-0000-4000-8000-0000000000c5"
        projects = root / "claude-config" / "projects"
        (projects / "example-project").mkdir(parents=True)
        self.transcript = projects / "example-project" / f"{self.session}.jsonl"
        self.transcript.write_text('{"invented": "not an attestation"}\n')
        store = mock.Mock(get_lease=mock.Mock(return_value=None), authority_path=root / "l")
        self.f = {"binding": {"operation_id": "op-1", "provider": "anthropic",
                              "session_id": self.session, "broker_root": str(root / "broker")},
                  "authority": cr.ManagedReceiptAuthority(root, store, claude_projects_dir=projects),
                  "batch_dir": root / "batch", "intent_sha256": "a" * 64,
                  "op_dir": root / "ops" / "op-1"}

    def test_item11_a_transient_read_error_is_unavailable_not_a_decoder_failure(self):
        dispatcher = cr._recovery_dispatcher(self.f)
        real = Path.read_bytes

        def read_bytes(path):
            if path == self.transcript:
                raise OSError(errno.EIO, "invented transient read error")
            return real(path)
        with mock.patch.object(Path, "read_bytes", read_bytes), \
                self.assertRaises(OSError) as caught:
            dispatcher.readback(b"VERDICT x\n")
        self.assertEqual(caught.exception.errno, errno.EIO)
        self.assertTrue(bwa._evidence_unavailable(caught.exception))

    def test_item11_absent_or_invalid_transcripts_stay_decoder_failures(self):
        dispatcher = cr._recovery_dispatcher(self.f)
        with self.assertRaises(ValueError):                       # invalid content
            dispatcher.readback(b"VERDICT x\n")
        self.transcript.unlink()
        with self.assertRaises(ValueError):                       # confirmed absence
            dispatcher.readback(b"VERDICT x\n")

    def test_item11_the_broker_hold_is_pending_recovery(self):
        root = Path(self.f["batch_dir"]).parent
        f = {"batch": "b", "root": root, "intent_sha256": "a" * 64, "lease": "starting",
             "binding": {"store_root": str(root / "store"), "operation_id": "op",
                         "attempt_id": "att"}}
        fake = mock.Mock()
        fake.recover.side_effect = bwa.Hold("evidence_unavailable", cause="readback_read")
        with mock.patch.object(cr, "_recovery_dispatcher", return_value=fake):
            held = cr._act_settle(cr.ST_STARTED)(f)
        self.assertTrue(held.pending, held)
        ledger = (root / cr._RECOVERY_DIR / cr._RECOVERY_LEDGER_NAME).read_text()
        self.assertIn('"detail":"evidence_unavailable"', ledger)


# --- item 15 (N2): the outbox-lock descriptor never leaks ---------------------------

class Item15OutboxLockDescriptorNeverLeaks(unittest.TestCase):

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        patcher = mock.patch.multiple(cr, **_state_patches(Path(tmp.name)))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(cr._release_outbox_writers)

    def test_item15_a_state_directory_sync_failure_closes_the_descriptor(self):
        for storage_errors in (True, False):
            with self.subTest(storage_errors=storage_errors):
                before = _open_fds()
                with mock.patch.object(cr, "_fsync_directory",
                                       side_effect=OSError(errno.EIO, "invented")):
                    if storage_errors:
                        with self.assertRaises(OSError):
                            cr._lock_outbox_writers(storage_errors=True)
                    else:
                        self.assertFalse(cr._lock_outbox_writers())
                self.assertEqual(_open_fds() - before, set())
                self.assertEqual(cr._HELD_OUTBOX_LOCKS, [])

    def test_item15_an_interrupt_while_waiting_closes_the_descriptor(self):
        before = _open_fds()
        with mock.patch.object(cr.fcntl, "flock", side_effect=KeyboardInterrupt), \
                self.assertRaises(KeyboardInterrupt):
            cr._lock_outbox_writers()
        self.assertEqual(_open_fds() - before, set())
        self.assertEqual(cr._HELD_OUTBOX_LOCKS, [])

    def test_item15_a_taken_lock_is_owned_by_the_held_list(self):
        self.assertTrue(cr._lock_outbox_writers())
        self.assertEqual(len(cr._HELD_OUTBOX_LOCKS), 1)
        fd = cr._HELD_OUTBOX_LOCKS[0]
        cr._release_outbox_writers()
        with self.assertRaises(OSError):
            os.fstat(fd)


def setUpModule():
    from tools.swarmharness.test_scheduler_fixture import SchedulerFixture
    global _scheduler_fixture
    _scheduler_fixture = SchedulerFixture()


def tearDownModule():
    _scheduler_fixture.close()


if __name__ == "__main__":
    unittest.main()
