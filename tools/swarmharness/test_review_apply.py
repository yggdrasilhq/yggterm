"""Hermetic tests for tools.swarmharness.review_apply."""
from contextlib import contextmanager
from dataclasses import asdict, replace
import errno
import fcntl
import os
from pathlib import Path
import resource
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import unittest
from unittest.mock import patch
import uuid

from . import review_snapshot as capture
from . import session_review
from . import review_apply
from . import review_jobs as jobs
from .review_apply import Hold, Receipt, apply
from .review_completion import (
    Admission,
    Decision,
    Fault,
    Job,
    Observation,
    Status,
    assess,
    binding_digest,
)
from .review_jobs import Hold as JobsHold, Store, digest
from .review_stage import Bridge, PROTOCOL
from .session_review import (
    SessionReview,
    editor_receipt,
    hmac_provenance_verifier,
    verdict_payload,
)


def uid():
    return str(uuid.uuid4())


def _recording_effect(calls, result=None):
    def effect(intent):
        try:
            calls.append(intent)
            return {} if result is None else dict(result)
        finally:
            os.close(intent['snapshot_dir_fd'])
    return effect


class ReviewApplyTests(unittest.TestCase):
    @contextmanager
    def assert_no_fd_leak(self):
        before = len(os.listdir('/proc/self/fd'))
        try:
            yield
        finally:
            after = len(os.listdir('/proc/self/fd'))
            self.assertEqual(after, before)
    def _git(self, *args):
        return subprocess.check_output(
            ['/usr/bin/git', '-C', str(self.repo), *args],
            text=True,
        ).strip()

    def setUp(self):
        base = Path(__file__).resolve().parent
        self.temp = tempfile.TemporaryDirectory(dir=base)
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        tips_patch = patch.object(
            session_review, 'TIP_INTAKE_ROOT', self.root / 'review-tips')
        tips_patch.start()
        self.addCleanup(tips_patch.stop)

        self.repo = self.root / 'workspace'
        self.repo.mkdir(mode=0o700)
        self._git('init', '-q')
        (self.repo / 'artifact.txt').write_text('verified staged bytes')
        self._git('add', '.')
        self._git(
            '-c', 'user.name=Example', '-c', 'user.email=example@example.test',
            'commit', '-qm', 'fixture')
        self.request = dict(
            schema=1,
            commit=self._git('rev-parse', 'HEAD'),
            scope='example-source',
            paths=['artifact.txt'],
        )
        self.snapshot_store_root = self.root / 'capture-snapshots'
        self.snapshot_store_root.mkdir(mode=0o700)
        self.snapshot_store = capture.Store(
            self.snapshot_store_root, qualified_local=True)
        staged_capture = self.snapshot_store.stage(self.repo, self.request)

        self.key = b'isolated-apply-fixture-key'
        key_path = self.root / 'fixture.key'
        key_path.write_bytes(self.key)
        self.verifier = hmac_provenance_verifier(key_path)

        self.binding = {'identity': 'fixture-editor', 'role': 'editor'}
        self.admission = Admission(
            1, 'fixture-task', '00000000-0000-4000-8000-000000000001',
            '1' * 64, ('original criterion',), 'fixture-worker',
            '00000000-0000-4000-8000-000000000002', 'fixture-editor',
            binding_digest(self.binding), '2' * 64, 0)
        self.envelope = dict(
            schema=1,
            original_request_sha256='4' * 64,
            parent_ref='fixture-parent/source',
            admission=asdict(self.admission),
            admission_digest=self.admission.digest,
            artifact_sha256=staged_capture.artifact_id,
            source_scope=['artifact.txt'],
            review_policy_sha256='6' * 64,
            protocol=PROTOCOL,
        )
        self.store = Store(self.root / 'job', clock=lambda: 100)
        self.state = self.store.admit(self.envelope).state

        self.bridge_root = self.root / 'bridge'
        self.bridge_root.mkdir(mode=0o700)
        self.bridge = Bridge(
            self.bridge_root, self.snapshot_store,
            worker_workspace=self.repo, qualified_local=True)
        self._change('claim', {'lease_seconds': 60})
        self.stage_receipt = self.bridge.stage(
            self.store,
            expected_revision=self.state['revision'],
            token=self.state['attempt']['token'],
            generation=self.state['generation'],
            operation_id=uid(),
            repo=self.repo,
            request=self.request,
            editor_binding=self.binding,
            config_digest=self.admission.config_digest,
            tier='full',
            completion_claim='worker accepts',
        )
        self.state = self.stage_receipt.job_state
        self.review = SessionReview(
            self.state['review_id'],
            base=self.bridge_root / 'reviews',
            provenance_verifier=self.verifier,
        )
        self.apply_verifier = lambda review, decision, state: True
        self.snap = self.review.snapshots()[-1]
        self.evidence_manifest = self.snap['evidence_manifest']
        self.subject_dir = Path(self.evidence_manifest['materialization'])
        self.file = self.subject_dir / 'artifact.txt'
        self.job = Job(
            1, self.admission.digest, self.snap['subject_digest'],
            self.review.review_id)
        self.obs = Observation(
            1, self.admission.task_id, self.admission.dispatch_uuid,
            self.admission.prompt_sha256, self.admission.digest, 0,
            'review_pending', self.admission.editor_identity,
            self.admission.editor_binding_digest, self.admission.config_digest)

    def _change(self, action, data=None):
        token = None if action in ('stop', 'resume', 'claim', 'recover') else self.state['attempt']['token']
        receipt = self.store.change(
            action,
            operation_id=uid(),
            expected_revision=self.state['revision'],
            generation=self.state['generation'],
            token=token,
            data=data,
            # an unmanaged job: the attempt id comes from the explicit local minter
            attempt_id=(jobs.LocalAttemptMinter().mint_attempt()
                        if action in ('claim', 'recover') else None),
        )
        self.state = receipt.state
        return receipt

    def _advance_to_started(self, *, exit_code=0):
        self._change('intent', {'intent_sha256': '8' * 64})
        self._change('authorize')
        self._change('record_start', {'receipt_sha256': '9' * 64})
        if exit_code is not None:
            self._change('record_exit', dict(
                dispatch_operation_id=uid(),
                invocation_sha256='8' * 64,
                start_receipt_sha256='9' * 64,
                child_exit_sha256='a' * 64,
                exit_code=exit_code,
            ))

    def _complete_review(self):
        snap = self.review.snapshots()[-1]
        evidence = [{'status': 'pass', 'snapshot_digest': snap['subject_digest'],
                     'receipt_ref': 'fixture-check'}]
        payload = verdict_payload(
            'accept', [], [], list(self.admission.criteria), evidence)
        editor = {'identity': self.admission.editor_identity,
                  'invocation_ref': '00000000-0000-4000-8000-000000000003'}
        editor['invocation_receipt'] = editor_receipt(
            self.review.review_id, self.review.rows[0], snap, editor, payload,
            key=self.key, review_head=self.review.rows[-1]['record_hash'])
        self.assertTrue(self.review.ingest_verdict(
            snapshot_digest=snap['subject_digest'], editor=editor, **payload)['ok'])
        self.assertEqual(self.review.resolve()['outcome'], 'COMPLETE')

    def _eligible_decision(self):
        self._complete_review()
        decision = assess(self.admission, self.job, self.obs, self.review)
        self.assertEqual(decision.status, Status.ELIGIBLE)
        return decision

    def _op_ids(self):
        return {'apply_intent': uid(), 'record_applied': uid()}

    def test_exact_once_success(self):
        self._advance_to_started(exit_code=0)
        decision = self._eligible_decision()
        op_ids = self._op_ids()
        calls = []

        def effect(intent):
            try:
                calls.append(intent)
                return {'applied': True, 'target': 'example-target'}
            finally:
                os.close(intent['snapshot_dir_fd'])

        with self.assert_no_fd_leak():
            receipt = apply(
                self.store, decision, review=self.review,
                subject_root=self.subject_dir,
                expected_revision=self.state['revision'],
                generation=self.state['generation'],
                verifier=self.apply_verifier,
                operation_ids=op_ids, effect=effect)
        self.assertIsInstance(receipt, Receipt)
        self.assertFalse(receipt.reconciled)
        self.assertEqual(receipt.job_state['state'], 'applied')
        expected_sha = digest({'applied': True, 'target': 'example-target'})
        self.assertEqual(receipt.apply_receipt_sha256, expected_sha)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]['apply_operation_id'], op_ids['apply_intent'])

        # Retrying with the same operation_ids reconciles without re-running effect.
        replay = apply(
            self.store, decision, review=self.review,
            subject_root=self.subject_dir,
            expected_revision=self.state['revision'],
            generation=self.state['generation'],
            verifier=self.apply_verifier,
            operation_ids=op_ids, effect=effect)
        self.assertTrue(replay.reconciled)
        self.assertEqual(replay.job_state['state'], 'applied')
        self.assertEqual(replay.apply_receipt_sha256, expected_sha)
        self.assertEqual(len(calls), 1)

    def test_subject_byte_change_after_assess_holds(self):
        self._advance_to_started(exit_code=0)
        decision = self._eligible_decision()
        self.file.chmod(0o600)
        self.file.write_text('tampered after assess')
        self.file.chmod(0o400)
        calls = []
        with self.assertRaisesRegex(Hold, '^subject_digest_mismatch$'):
            apply(
                self.store, decision, review=self.review,
                subject_root=self.subject_dir,
                expected_revision=self.state['revision'],
                generation=self.state['generation'],
                operation_ids=self._op_ids(),
                verifier=self.apply_verifier, effect=_recording_effect(calls))
        self.assertEqual(calls, [])
        self.assertEqual(self.store.get().state['state'], 'invocation-started')

    def test_chain_head_advance_holds(self):
        self._advance_to_started(exit_code=0)
        decision = self._eligible_decision()
        self.review._chain_append(
            {'kind': 'resolution', 'outcome': 'SUSPENDED', 'result': {}})
        calls = []
        with self.assertRaisesRegex(Hold, '^review_head_mismatch$'):
            apply(
                self.store, decision, review=self.review,
                subject_root=self.subject_dir,
                expected_revision=self.state['revision'],
                generation=self.state['generation'],
                operation_ids=self._op_ids(),
                verifier=self.apply_verifier, effect=_recording_effect(calls))
        self.assertEqual(calls, [])
        self.assertEqual(self.store.get().state['state'], 'invocation-started')

    def test_nonzero_exit_holds(self):
        self._advance_to_started(exit_code=1)
        decision = self._eligible_decision()
        calls = []
        with self.assertRaisesRegex(Hold, '^nonzero_exit$'):
            apply(
                self.store, decision, review=self.review,
                subject_root=self.subject_dir,
                expected_revision=self.state['revision'],
                generation=self.state['generation'],
                operation_ids=self._op_ids(),
                verifier=self.apply_verifier, effect=_recording_effect(calls))
        self.assertEqual(calls, [])
        self.assertEqual(self.store.get().state['state'], 'invocation-started')

    def test_effect_raises_leaves_apply_intent_and_retry_same_uuids_never_reruns(self):
        self._advance_to_started(exit_code=0)
        decision = self._eligible_decision()
        op_ids = self._op_ids()
        calls = []

        def failing_effect(intent):
            try:
                calls.append(intent)
                raise RuntimeError('external apply failed')
            finally:
                os.close(intent['snapshot_dir_fd'])

        with self.assertRaisesRegex(Hold, '^effect_failed$'):
            apply(
                self.store, decision, review=self.review,
                subject_root=self.subject_dir,
                expected_revision=self.state['revision'],
                generation=self.state['generation'],
                verifier=self.apply_verifier,
                operation_ids=op_ids, effect=failing_effect)
        self.assertEqual(len(calls), 1)
        durable = self.store.get().state
        self.assertEqual(durable['state'], 'suspended')
        self.assertTrue(durable['unresolved'])

        # Retry with the SAME operation UUIDs reports durable state and never re-runs effect.
        replay = apply(
            self.store, decision, review=self.review,
            subject_root=self.subject_dir,
            expected_revision=self.state['revision'],
            generation=self.state['generation'],
            verifier=self.apply_verifier,
            operation_ids=op_ids, effect=failing_effect)
        self.assertTrue(replay.reconciled)
        self.assertEqual(replay.job_state['state'], 'suspended')
        self.assertTrue(replay.job_state['unresolved'])
        self.assertIsNone(replay.apply_receipt_sha256)
        self.assertEqual(len(calls), 1)

    def test_new_uuid_in_apply_intent_holds(self):
        self._advance_to_started(exit_code=0)
        decision = self._eligible_decision()
        def boom_effect(intent):
            try:
                raise RuntimeError('boom')
            finally:
                os.close(intent['snapshot_dir_fd'])

        with self.assertRaisesRegex(Hold, '^effect_failed$'):
            apply(
                self.store, decision, review=self.review,
                subject_root=self.subject_dir,
                expected_revision=self.state['revision'],
                generation=self.state['generation'],
                operation_ids=self._op_ids(),
                verifier=self.apply_verifier, effect=boom_effect)
        self.assertEqual(self.store.get().state['state'], 'suspended')
        calls = []
        with self.assertRaisesRegex(Hold, '^reconciliation_required$'):
            apply(
                self.store, decision, review=self.review,
                subject_root=self.subject_dir,
                expected_revision=self.state['revision'],
                generation=self.state['generation'],
                operation_ids=self._op_ids(),
                verifier=self.apply_verifier, effect=_recording_effect(calls))
        self.assertEqual(calls, [])

    def test_lost_record_applied_receipt_reconciles(self):
        self._advance_to_started(exit_code=0)
        decision = self._eligible_decision()
        op_ids = self._op_ids()
        calls = []
        armed = [False]

        def fault(point):
            if armed[0] and point == 'after_commit':
                raise RuntimeError('lost record_applied receipt')

        self.store.fault = fault

        def effect(intent):
            try:
                calls.append(intent)
                armed[0] = True
                return {'applied': 'ok'}
            finally:
                os.close(intent['snapshot_dir_fd'])

        # The record committed before its acknowledgement was lost: the exact
        # receipt is reconciled from durable state and the snapshot is cleaned.
        receipt = apply(
            self.store, decision, review=self.review,
            subject_root=self.subject_dir,
            expected_revision=self.state['revision'],
            generation=self.state['generation'],
            verifier=self.apply_verifier,
            operation_ids=op_ids, effect=effect)
        self.assertTrue(receipt.reconciled)
        self.assertEqual(receipt.job_state['state'], 'applied')
        self.assertEqual(receipt.apply_receipt_sha256, digest({'applied': 'ok'}))
        self.assertEqual(len(calls), 1)
        self.assertEqual(list((self.store.root / 'snapshots').iterdir()), [])

        self.store.fault = None
        replay = apply(
            self.store, decision, review=self.review,
            subject_root=self.subject_dir,
            expected_revision=self.state['revision'],
            generation=self.state['generation'],
            verifier=self.apply_verifier,
            operation_ids=op_ids, effect=effect)
        self.assertTrue(replay.reconciled)
        self.assertEqual(replay.job_state['state'], 'applied')
        self.assertEqual(replay.apply_receipt_sha256, digest({'applied': 'ok'}))
        self.assertEqual(len(calls), 1)

    def test_hold_decision_and_none_preconditions_never_call_effect(self):
        self._advance_to_started(exit_code=0)
        calls = []
        for bad in (
            Decision(Status.HOLD, Fault.REVIEW),
            Decision(Status.ELIGIBLE, preconditions=None),
        ):
            with self.subTest(bad=bad):
                with self.assertRaisesRegex(Hold, '^decision_not_eligible$'):
                    apply(
                        self.store, bad, review=self.review,
                        subject_root=self.subject_dir,
                        expected_revision=self.state['revision'],
                        generation=self.state['generation'],
                        operation_ids=self._op_ids(),
                        verifier=self.apply_verifier, effect=_recording_effect(calls))
        self.assertEqual(calls, [])
        self.assertEqual(self.store.get().state['state'], 'invocation-started')

    def test_stop_generation_advance_holds(self):
        self._advance_to_started(exit_code=0)
        decision = self._eligible_decision()
        prior_rev = self.state['revision']
        prior_gen = self.state['generation']
        self._change('stop')
        calls = []
        with self.assertRaises(Hold):
            apply(
                self.store, decision, review=self.review,
                subject_root=self.subject_dir,
                expected_revision=prior_rev,
                generation=prior_gen,
                operation_ids=self._op_ids(),
                verifier=self.apply_verifier, effect=_recording_effect(calls))
        self.assertEqual(calls, [])
        self.assertEqual(self.store.get().state['state'], 'suspended')

    def test_mutable_or_symlink_subject_file_holds(self):
        self._advance_to_started(exit_code=0)
        decision = self._eligible_decision()
        self.file.chmod(0o600)
        calls = []
        with self.assertRaisesRegex(Hold, '^mutable_or_unsafe_subject_file$'):
            apply(
                self.store, decision, review=self.review,
                subject_root=self.subject_dir,
                expected_revision=self.state['revision'],
                generation=self.state['generation'],
                operation_ids=self._op_ids(),
                verifier=self.apply_verifier, effect=_recording_effect(calls))
        self.assertEqual(calls, [])
        self.assertEqual(self.store.get().state['state'], 'invocation-started')

        other = self.root / 'other.txt'
        other.write_text('verified staged bytes')
        other.chmod(0o400)
        self.file.unlink()
        self.file.symlink_to(other)
        with self.assertRaisesRegex(Hold, '^missing_subject_file$'):
            apply(
                self.store, decision, review=self.review,
                subject_root=self.subject_dir,
                expected_revision=self.state['revision'],
                generation=self.state['generation'],
                operation_ids=self._op_ids(),
                verifier=self.apply_verifier, effect=_recording_effect(calls))
        self.assertEqual(calls, [])
        self.assertEqual(self.store.get().state['state'], 'invocation-started')

    def test_review_lock_held_refuses_before_job_lock(self):
        self._advance_to_started(exit_code=0)
        decision = self._eligible_decision()
        calls = []
        fd = os.open(str(self.review.path) + '.lock',
                     os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.assertRaisesRegex(Hold, '^review_busy$'):
                apply(
                    self.store, decision, review=self.review,
                    subject_root=self.subject_dir,
                    expected_revision=self.state['revision'],
                    generation=self.state['generation'],
                    operation_ids=self._op_ids(),
                    verifier=self.apply_verifier, effect=_recording_effect(calls))
        finally:
            os.close(fd)
        self.assertEqual(calls, [])
        self.assertEqual(self.store.get().state['state'], 'invocation-started')

    def test_receipt_loss_after_apply_intent_commit_reconciles(self):
        self._advance_to_started(exit_code=0)
        decision = self._eligible_decision()
        op_ids = self._op_ids()
        calls = []

        def fault(point):
            if point == 'after_commit':
                raise RuntimeError('lost apply_intent receipt')

        self.store.fault = fault
        with self.assertRaisesRegex(Hold, '^storage_or_contract_failure$'):
            apply(
                self.store, decision, review=self.review,
                subject_root=self.subject_dir,
                expected_revision=self.state['revision'],
                generation=self.state['generation'],
                operation_ids=op_ids,
                verifier=self.apply_verifier,
                effect=_recording_effect(calls, {'ok': True}))
        self.assertEqual(len(calls), 0)
        # The intent committed before its acknowledgement failed: the attempt is
        # durably suspended and unresolved, never apply-intent with unresolved=False.
        durable = self.store.get().state
        self.assertEqual(durable['state'], 'suspended')
        self.assertTrue(durable['unresolved'])

        self.store.fault = None
        # Substituted record_applied UUID on replay must hold.
        with self.assertRaisesRegex(Hold, '^contradictory_operation$'):
            apply(
                self.store, decision, review=self.review,
                subject_root=self.subject_dir,
                expected_revision=self.state['revision'],
                generation=self.state['generation'],
                operation_ids={'apply_intent': op_ids['apply_intent'],
                               'record_applied': uid()},
                verifier=self.apply_verifier,
                effect=_recording_effect(calls, {'ok': True}))
        self.assertEqual(len(calls), 0)

        # Exact pair reconciles to apply-intent without calling effect.
        replay = apply(
            self.store, decision, review=self.review,
            subject_root=self.subject_dir,
            expected_revision=self.state['revision'],
            generation=self.state['generation'],
            operation_ids=op_ids,
            verifier=self.apply_verifier,
            effect=_recording_effect(calls, {'ok': True}))
        self.assertTrue(replay.reconciled)
        self.assertEqual(replay.job_state['state'], 'suspended')
        self.assertTrue(replay.job_state['unresolved'])
        self.assertIsNone(replay.apply_receipt_sha256)
        self.assertEqual(len(calls), 0)

    def test_subject_drift_between_verification_and_commit_holds(self):
        self._advance_to_started(exit_code=0)
        decision = self._eligible_decision()
        calls = []

        def inject_drift(phase):
            if phase == 'after_verify':
                self.file.chmod(0o600)
                self.file.write_text('drifted after verify')
                self.file.chmod(0o400)

        with self.assertRaisesRegex(Hold, '^subject_digest_mismatch$'):
            apply(
                self.store, decision, review=self.review,
                subject_root=self.subject_dir,
                expected_revision=self.state['revision'],
                generation=self.state['generation'],
                operation_ids=self._op_ids(),
                verifier=self.apply_verifier, effect=_recording_effect(calls),
                checkpoint=inject_drift)
        self.assertEqual(calls, [])
        self.assertEqual(self.store.get().state['state'], 'invocation-started')

    def test_stop_after_intent_commit_suspends_unresolved_and_refuses_record_applied(self):
        self._advance_to_started(exit_code=0)
        decision = self._eligible_decision()
        op_ids = self._op_ids()
        prior_rev = self.state['revision']
        prior_gen = self.state['generation']
        calls = []

        def stopping_effect(intent):
            try:
                calls.append(intent)
                self.store.change(
                    'stop', operation_id=uid(),
                    expected_revision=prior_rev + 1, generation=prior_gen)
                return {'applied': True}
            finally:
                os.close(intent['snapshot_dir_fd'])

        with self.assertRaisesRegex(Hold, '^stale_revision_or_generation$'):
            apply(
                self.store, decision, review=self.review,
                subject_root=self.subject_dir,
                expected_revision=prior_rev,
                generation=prior_gen,
                operation_ids=op_ids,
                verifier=self.apply_verifier,
                effect=stopping_effect)
        self.assertEqual(len(calls), 1)
        durable = self.store.get().state
        self.assertEqual(durable['state'], 'suspended')
        self.assertTrue(durable['unresolved'])
        self.assertEqual(durable['generation'], prior_gen + 1)

        # Direct record_applied in original or new generation is refused.
        with self.assertRaisesRegex(JobsHold, '^stale_revision_or_generation$'):
            self.store._record_applied(
                operation_id=op_ids['record_applied'],
                expected_revision=prior_rev + 1,
                generation=prior_gen,
                token=durable['attempt']['token'],
                data={'apply_receipt_sha256': digest({'applied': True}),
                      'apply_operation_id': op_ids['apply_intent']})
        with self.assertRaisesRegex(JobsHold, '^owner_stopped$'):
            self.store._record_applied(
                operation_id=op_ids['record_applied'],
                expected_revision=durable['revision'],
                generation=durable['generation'],
                token=durable['attempt']['token'],
                data={'apply_receipt_sha256': digest({'applied': True}),
                      'apply_operation_id': op_ids['apply_intent']})

        # Retry with same UUIDs reconciles without re-running effect.
        replay = apply(
            self.store, decision, review=self.review,
            subject_root=self.subject_dir,
            expected_revision=prior_rev,
            generation=prior_gen,
            operation_ids=op_ids,
            verifier=self.apply_verifier,
            effect=stopping_effect)
        self.assertTrue(replay.reconciled)
        self.assertEqual(replay.job_state['state'], 'suspended')
        self.assertTrue(replay.job_state['unresolved'])
        self.assertEqual(len(calls), 1)

        # Retry with new UUIDs holds reconciliation_required.
        with self.assertRaisesRegex(Hold, '^reconciliation_required$'):
            apply(
                self.store, decision, review=self.review,
                subject_root=self.subject_dir,
                expected_revision=prior_rev,
                generation=prior_gen,
                operation_ids=self._op_ids(),
                verifier=self.apply_verifier, effect=stopping_effect)
        self.assertEqual(len(calls), 1)

    def test_reused_record_applied_uuid_on_fresh_apply_holds_before_effect(self):
        self._advance_to_started(exit_code=0)
        decision = self._eligible_decision()
        # Grab an operation_id already committed in the store's history.
        with self.store._locked() as (db, _):
            _, operations, _, _, _ = self.store._read_full(db)
        used_uuid = next(iter(operations))
        calls = []
        with self.assertRaisesRegex(Hold, '^operation_identity_reuse$'):
            apply(
                self.store, decision, review=self.review,
                subject_root=self.subject_dir,
                expected_revision=self.state['revision'],
                generation=self.state['generation'],
                operation_ids={'apply_intent': uid(), 'record_applied': used_uuid},
                verifier=self.apply_verifier,
                effect=_recording_effect(calls))
        self.assertEqual(calls, [])
        self.assertEqual(self.store.get().state['state'], 'invocation-started')

    def test_canonical_tip_intake_divergence_holds(self):
        self._advance_to_started(exit_code=0)
        decision = self._eligible_decision()
        # Simulate crash between _write_intake and _write_chain (intake 1 ahead).
        prepared = self.review._prepare_row(
            {'kind': 'resolution', 'outcome': 'SUSPENDED', 'result': {}})
        self.review._write_intake(prepared)
        calls = []
        with self.assertRaisesRegex(Hold, '^review_intake_inconsistent$'):
            apply(
                self.store, decision, review=self.review,
                subject_root=self.subject_dir,
                expected_revision=self.state['revision'],
                generation=self.state['generation'],
                operation_ids=self._op_ids(),
                verifier=self.apply_verifier, effect=_recording_effect(calls))
        self.assertEqual(calls, [])
        self.assertEqual(self.store.get().state['state'], 'invocation-started')

    def test_replay_succeeds_when_subject_root_removed(self):
        self._advance_to_started(exit_code=0)
        decision = self._eligible_decision()
        op_ids = self._op_ids()
        calls = []

        def effect(intent):
            try:
                calls.append(intent)
                return {'applied': True}
            finally:
                os.close(intent['snapshot_dir_fd'])

        receipt = apply(
            self.store, decision, review=self.review,
            subject_root=self.subject_dir,
            expected_revision=self.state['revision'],
            generation=self.state['generation'],
            verifier=self.apply_verifier,
            operation_ids=op_ids, effect=effect)
        self.assertFalse(receipt.reconciled)
        self.assertEqual(len(calls), 1)

        shutil.rmtree(self.subject_dir)
        replay = apply(
            self.store, decision, review=self.review,
            subject_root=self.subject_dir,
            expected_revision=self.state['revision'],
            generation=self.state['generation'],
            verifier=self.apply_verifier,
            operation_ids=op_ids, effect=effect)
        self.assertTrue(replay.reconciled)
        self.assertEqual(replay.job_state['state'], 'applied')
        self.assertEqual(replay.apply_receipt_sha256, digest({'applied': True}))
        self.assertEqual(len(calls), 1)

    def test_concurrent_retry_after_preflight_reconciles_without_second_effect(self):
        from . import review_apply as ra
        self._advance_to_started(exit_code=0)
        decision = self._eligible_decision()
        op_ids = self._op_ids()
        prior_rev = self.state['revision']
        prior_gen = self.state['generation']
        calls = []

        def effect(intent):
            try:
                calls.append(intent)
                return {'applied': True}
            finally:
                os.close(intent['snapshot_dir_fd'])

        orig_reconcile = ra._reconcile_from_log
        interleaved = [False]

        def racing_reconcile(*args, **kwargs):
            res = orig_reconcile(*args, **kwargs)
            if not interleaved[0]:
                interleaved[0] = True
                # Caller A completes the apply while Caller B is between preflight and CAS.
                first = apply(
                    self.store, decision, review=self.review,
                    subject_root=self.subject_dir,
                    expected_revision=prior_rev,
                    generation=prior_gen,
                    operation_ids=op_ids,
                    verifier=self.apply_verifier,
                    effect=effect)
                self.assertFalse(first.reconciled)
            return res

        with patch.object(ra, '_reconcile_from_log', side_effect=racing_reconcile):
            second = apply(
                self.store, decision, review=self.review,
                subject_root=self.subject_dir,
                expected_revision=prior_rev,
                generation=prior_gen,
                operation_ids=op_ids,
                verifier=self.apply_verifier,
                effect=effect)
        self.assertTrue(second.reconciled)
        self.assertEqual(second.job_state['state'], 'applied')
        self.assertEqual(second.apply_receipt_sha256, digest({'applied': True}))
        self.assertEqual(len(calls), 1)

    def test_missing_staging_binding_holds(self):
        unbound_dir = self.root / 'unbound_review'
        unbound_dir.mkdir(mode=0o700)
        review_unbound = SessionReview.create(
            worker={'harness': self.admission.worker_harness,
                    'native_uuid': self.admission.worker_native_uuid},
            acceptance_criteria=list(self.admission.criteria),
            config_digest=self.admission.config_digest,
            editor_binding=self.binding,
            base=unbound_dir,
            review_id=self.state['review_id'],
            provenance_verifier=self.verifier,
        )
        os.chmod(str(review_unbound.path) + '.lock', 0o600)
        snap = review_unbound.stage_snapshot(
            subject=[self.file], completion_claim='worker accepts')
        evidence = [{'status': 'pass', 'snapshot_digest': snap['subject_digest'],
                     'receipt_ref': 'fixture-check'}]
        payload = verdict_payload(
            'accept', [], [], list(self.admission.criteria), evidence)
        editor = {'identity': self.admission.editor_identity,
                  'invocation_ref': '00000000-0000-4000-8000-000000000003'}
        editor['invocation_receipt'] = editor_receipt(
            review_unbound.review_id, review_unbound.rows[0], snap, editor, payload,
            key=self.key, review_head=review_unbound.rows[-1]['record_hash'])
        self.assertTrue(review_unbound.ingest_verdict(
            snapshot_digest=snap['subject_digest'], editor=editor, **payload)['ok'])
        self.assertEqual(review_unbound.resolve()['outcome'], 'COMPLETE')
        self._advance_to_started(exit_code=0)
        job = Job(1, self.admission.digest, snap['subject_digest'], review_unbound.review_id)
        decision = assess(self.admission, job, self.obs, review_unbound)
        self.assertEqual(decision.status, Status.ELIGIBLE)
        calls = []
        with self.assertRaisesRegex(Hold, '^missing_staging_binding$'):
            apply(
                self.store, decision, review=review_unbound,
                subject_root=self.subject_dir,
                expected_revision=self.state['revision'],
                generation=self.state['generation'],
                operation_ids=self._op_ids(),
                verifier=self.apply_verifier, effect=_recording_effect(calls))
        self.assertEqual(calls, [])

    def test_directory_only_staging_binding_holds(self):
        dir_only_dir = self.root / 'dir_only_review'
        dir_only_dir.mkdir(mode=0o700)
        review_dir_only = SessionReview.create(
            worker={'harness': self.admission.worker_harness,
                    'native_uuid': self.admission.worker_native_uuid},
            acceptance_criteria=list(self.admission.criteria),
            config_digest=self.admission.config_digest,
            editor_binding=self.binding,
            base=dir_only_dir,
            review_id=self.state['review_id'],
            provenance_verifier=self.verifier,
        )
        os.chmod(str(review_dir_only.path) + '.lock', 0o600)
        snap = review_dir_only.stage_snapshot(
            subject=[self.file],
            evidence_manifest={'materialization': str(self.subject_dir)},
            completion_claim='worker accepts')
        evidence = [{'status': 'pass', 'snapshot_digest': snap['subject_digest'],
                     'receipt_ref': 'fixture-check'}]
        payload = verdict_payload(
            'accept', [], [], list(self.admission.criteria), evidence)
        editor = {'identity': self.admission.editor_identity,
                  'invocation_ref': '00000000-0000-4000-8000-000000000003'}
        editor['invocation_receipt'] = editor_receipt(
            review_dir_only.review_id, review_dir_only.rows[0], snap, editor, payload,
            key=self.key, review_head=review_dir_only.rows[-1]['record_hash'])
        self.assertTrue(review_dir_only.ingest_verdict(
            snapshot_digest=snap['subject_digest'], editor=editor, **payload)['ok'])
        self.assertEqual(review_dir_only.resolve()['outcome'], 'COMPLETE')
        self._advance_to_started(exit_code=0)
        job = Job(1, self.admission.digest, snap['subject_digest'], review_dir_only.review_id)
        decision = assess(self.admission, job, self.obs, review_dir_only)
        self.assertEqual(decision.status, Status.ELIGIBLE)
        calls = []
        with self.assertRaisesRegex(Hold, '^missing_staging_binding$'):
            apply(
                self.store, decision, review=review_dir_only,
                subject_root=self.subject_dir,
                expected_revision=self.state['revision'],
                generation=self.state['generation'],
                operation_ids=self._op_ids(),
                verifier=self.apply_verifier,
                effect=_recording_effect(calls))
        self.assertEqual(calls, [])

    def test_effect_receives_readonly_snapshot_without_descriptors_or_subject_path(self):
        self._advance_to_started(exit_code=0)
        decision = self._eligible_decision()
        observed = {}

        def effect(intent):
            try:
                observed['intent'] = dict(intent)
                snap_fd = intent['snapshot_dir_fd']
                self.assertNotIn('snapshot_root', intent)
                self.assertNotIn('subject_root', intent)
                self.assertNotIn('subject_root_fd', intent)
                self.assertNotIn('subject_file_fds', intent)
                self.assertEqual(intent['snapshot_manifest'], ['artifact.txt'])
                self.assertEqual(intent['subject_digest'], self.snap['subject_digest'])
                self.assertEqual(os.fstat(snap_fd).st_mode & 0o777, 0o500)
                ffd = os.open('artifact.txt', os.O_RDONLY | os.O_NOFOLLOW, dir_fd=snap_fd)
                try:
                    self.assertEqual(os.fstat(ffd).st_mode & 0o777, 0o400)
                    with os.fdopen(ffd, 'r', closefd=False) as f:
                        self.assertEqual(f.read(), 'verified staged bytes')
                finally:
                    os.close(ffd)
                return {'applied': True}
            finally:
                os.close(intent['snapshot_dir_fd'])

        receipt = apply(
            self.store, decision, review=self.review,
            subject_root=self.subject_dir,
            expected_revision=self.state['revision'],
            generation=self.state['generation'],
            operation_ids=self._op_ids(),
            verifier=self.apply_verifier,
            effect=effect)
        self.assertEqual(receipt.job_state['state'], 'applied')
        self.assertEqual(list((self.store.root / 'snapshots').iterdir()), [])

    def test_inplace_original_byte_change_before_commit_holds_and_after_snapshot_does_not_affect_effect(self):
        # 1) In-place byte change of ORIGINAL subject after snapshot, BEFORE commit -> detected at final pre-commit rehash.
        self._advance_to_started(exit_code=0)
        decision = self._eligible_decision()
        calls = []

        def mutate_before_commit(phase):
            if phase == 'after_verify':
                self.file.chmod(0o600)
                self.file.write_text('inplace tampered before commit')
                self.file.chmod(0o400)

        with self.assertRaisesRegex(Hold, '^subject_digest_mismatch$'):
            apply(
                self.store, decision, review=self.review,
                subject_root=self.subject_dir,
                expected_revision=self.state['revision'],
                generation=self.state['generation'],
                operation_ids=self._op_ids(),
                verifier=self.apply_verifier,
                effect=_recording_effect(calls, {'applied': True}),
                checkpoint=mutate_before_commit)
        self.assertEqual(calls, [])
        self.assertEqual(self.store.get().state['state'], 'invocation-started')

        # Restore original bytes for the post-commit check.
        self.file.chmod(0o600)
        self.file.write_text('verified staged bytes')
        self.file.chmod(0o400)

        # 2) In-place byte change of ORIGINAL subject AFTER commit -> does NOT affect what effect sees.
        seen = []

        def mutate_after_commit(phase):
            if phase == 'after_intent':
                self.file.chmod(0o600)
                self.file.write_text('inplace modified after commit')
                self.file.chmod(0o400)

        def effect(intent):
            snap_fd = intent['snapshot_dir_fd']
            try:
                ffd = os.open('artifact.txt', os.O_RDONLY | os.O_NOFOLLOW, dir_fd=snap_fd)
                try:
                    with os.fdopen(ffd, 'r', closefd=False) as f:
                        seen.append(f.read())
                finally:
                    os.close(ffd)
                return {'applied': True}
            finally:
                os.close(snap_fd)

        receipt = apply(
            self.store, decision, review=self.review,
            subject_root=self.subject_dir,
            expected_revision=self.state['revision'],
            generation=self.state['generation'],
            operation_ids=self._op_ids(),
            verifier=self.apply_verifier,
            effect=effect,
            checkpoint=mutate_after_commit)
        self.assertEqual(receipt.job_state['state'], 'applied')
        self.assertEqual(seen, ['verified staged bytes'])

    def test_snapshot_tamper_during_effect_refuses_record_applied_and_marks_unresolved(self):
        self._advance_to_started(exit_code=0)
        decision = self._eligible_decision()
        calls = []

        def tampering_effect(intent):
            calls.append(intent)
            snap_fd = intent['snapshot_dir_fd']
            try:
                os.fchmod(snap_fd, 0o700)
                os.chmod('artifact.txt', 0o600, dir_fd=snap_fd)
                ffd = os.open('artifact.txt', os.O_RDWR | os.O_NOFOLLOW, dir_fd=snap_fd)
                try:
                    os.ftruncate(ffd, 0)
                    os.lseek(ffd, 0, os.SEEK_SET)
                    os.write(ffd, b'tampered snapshot bytes')
                    os.fchmod(ffd, 0o400)
                finally:
                    os.close(ffd)
                    os.fchmod(snap_fd, 0o500)
                return {'applied': True}
            finally:
                os.close(snap_fd)

        with self.assertRaisesRegex(Hold, '^subject_digest_mismatch$'):
            apply(
                self.store, decision, review=self.review,
                subject_root=self.subject_dir,
                expected_revision=self.state['revision'],
                generation=self.state['generation'],
                operation_ids=self._op_ids(),
                verifier=self.apply_verifier,
                effect=tampering_effect)
        self.assertEqual(len(calls), 1)
        durable = self.store.get().state
        self.assertEqual(durable['state'], 'suspended')
        self.assertTrue(durable['unresolved'])

    def test_suspend_store_busy_settles_pending_at_the_original_deadline(self):
        self._advance_to_started(exit_code=0)
        decision = self._eligible_decision()
        calls = []
        orig_change = self.store.change

        def busy_on_suspend(action, **kwargs):
            if action == 'suspend':
                raise JobsHold('store_busy')
            return orig_change(action, **kwargs)

        def tampering_effect(intent):
            calls.append(intent)
            snap_fd = intent['snapshot_dir_fd']
            try:
                os.fchmod(snap_fd, 0o700)
                os.chmod('artifact.txt', 0o600, dir_fd=snap_fd)
                ffd = os.open('artifact.txt', os.O_RDWR | os.O_NOFOLLOW, dir_fd=snap_fd)
                try:
                    os.ftruncate(ffd, 0)
                    os.lseek(ffd, 0, os.SEEK_SET)
                    os.write(ffd, b'tampered snapshot bytes')
                    os.fchmod(ffd, 0o400)
                finally:
                    os.close(ffd)
                    os.fchmod(snap_fd, 0o500)
                return {'applied': True}
            finally:
                os.close(snap_fd)

        with patch.object(self.store, 'change', side_effect=busy_on_suspend):
            with self.assertRaisesRegex(Hold, '^settlement_pending$'):
                apply(
                    self.store, decision, review=self.review,
                    subject_root=self.subject_dir,
                    expected_revision=self.state['revision'],
                    generation=self.state['generation'],
                    operation_ids=self._op_ids(),
                    verifier=self.apply_verifier,
                    effect=tampering_effect, settle_timeout=0.05)
        self.assertEqual(len(calls), 1)
        durable = self.store.get().state
        self.assertEqual(durable['state'], 'apply-intent')
        self.assertFalse(durable['unresolved'])

    def test_verifier_contract_requires_exact_true(self):
        self._advance_to_started(exit_code=0)
        decision = self._eligible_decision()
        calls = []
        with self.assertRaisesRegex(Hold, '^verification_required$'):
            apply(
                self.store, decision, review=self.review,
                subject_root=self.subject_dir,
                expected_revision=self.state['revision'],
                generation=self.state['generation'],
                operation_ids=self._op_ids(),
                verifier=None,
                effect=_recording_effect(calls))
        for bad_ret in (False, None, 1, 'ok'):
            with self.assertRaisesRegex(Hold, '^verification_refused$'):
                apply(
                    self.store, decision, review=self.review,
                    subject_root=self.subject_dir,
                    expected_revision=self.state['revision'],
                    generation=self.state['generation'],
                    operation_ids=self._op_ids(),
                    verifier=lambda _r, _d, _s, v=bad_ret: v,
                    effect=_recording_effect(calls))
        self.assertEqual(calls, [])
        self.assertEqual(self.store.get().state['state'], 'invocation-started')

    def test_review_lock_close_failure_bounded_and_preserves_original_hold(self):
        self._advance_to_started(exit_code=0)
        decision = self._eligible_decision()
        calls = []
        real_open = os.open
        real_close = os.close
        lock_fds = set()

        def track_open(path, flags, *args, **kwargs):
            fd = real_open(path, flags, *args, **kwargs)
            if str(path).endswith('.lock') and str(self.review.path) in str(path):
                lock_fds.add(fd)
            return fd

        def fail_lock_close(fd):
            if fd in lock_fds:
                lock_fds.discard(fd)
                real_close(fd)
                raise OSError('injected close failure')
            return real_close(fd)

        # 1) Normal exit with close() failure converts to Hold('unsafe_review_lock').
        with patch('os.open', side_effect=track_open), patch('os.close', side_effect=fail_lock_close):
            with self.assertRaisesRegex(Hold, '^unsafe_review_lock$'):
                with session_review.review_lock(self.review, hold_cls=Hold):
                    pass

        # 2) Existing Hold in flight is preserved when close() also fails.
        with patch('os.open', side_effect=track_open), patch('os.close', side_effect=fail_lock_close):
            with self.assertRaisesRegex(Hold, '^verification_refused$'):
                apply(
                    self.store, decision, review=self.review,
                    subject_root=self.subject_dir,
                    expected_revision=self.state['revision'],
                    generation=self.state['generation'],
                    operation_ids=self._op_ids(),
                    verifier=lambda _r, _d, _s: False,
                    effect=_recording_effect(calls))

    def test_review_lock_io_errors_convert_to_hold(self):
        self._advance_to_started(exit_code=0)
        decision = self._eligible_decision()
        calls = []

        real_open = os.open
        def fail_lock_open(path, flags, *args, **kwargs):
            if str(path).endswith('.lock'):
                raise OSError('injected open failure')
            return real_open(path, flags, *args, **kwargs)

        with patch('os.open', side_effect=fail_lock_open):
            with self.assertRaisesRegex(Hold, '^unsafe_review_lock$'):
                apply(
                    self.store, decision, review=self.review,
                    subject_root=self.subject_dir,
                    expected_revision=self.state['revision'],
                    generation=self.state['generation'],
                    operation_ids=self._op_ids(),
                    verifier=self.apply_verifier, effect=_recording_effect(calls))

        real_flock = fcntl.flock
        flock_calls = [0]
        def fail_review_flock(fd, op):
            flock_calls[0] += 1
            if flock_calls[0] == 2:
                raise OSError('injected flock failure')
            return real_flock(fd, op)

        with patch('fcntl.flock', side_effect=fail_review_flock):
            with self.assertRaisesRegex(Hold, '^unsafe_review_lock$'):
                apply(
                    self.store, decision, review=self.review,
                    subject_root=self.subject_dir,
                    expected_revision=self.state['revision'],
                    generation=self.state['generation'],
                    operation_ids=self._op_ids(),
                    verifier=self.apply_verifier, effect=_recording_effect(calls))

        real_fstat = os.fstat
        lock_fds = set()
        def track_open(path, flags, *args, **kwargs):
            fd = real_open(path, flags, *args, **kwargs)
            if str(path).endswith('.lock') and str(self.review.path) in str(path):
                lock_fds.add(fd)
            return fd
        def fail_lock_fstat(fd):
            if fd in lock_fds:
                lock_fds.discard(fd)
                raise OSError('injected fstat failure')
            return real_fstat(fd)

        with patch('os.open', side_effect=track_open), patch('os.fstat', side_effect=fail_lock_fstat):
            with self.assertRaisesRegex(Hold, '^unsafe_review_lock$'):
                apply(
                    self.store, decision, review=self.review,
                    subject_root=self.subject_dir,
                    expected_revision=self.state['revision'],
                    generation=self.state['generation'],
                    operation_ids=self._op_ids(),
                    verifier=self.apply_verifier, effect=_recording_effect(calls))

        with patch('os.fsync', side_effect=OSError('injected fsync failure')):
            with self.assertRaisesRegex(Hold, '^unsafe_review_lock$'):
                apply(
                    self.store, decision, review=self.review,
                    subject_root=self.subject_dir,
                    expected_revision=self.state['revision'],
                    generation=self.state['generation'],
                    operation_ids=self._op_ids(),
                    verifier=self.apply_verifier, effect=_recording_effect(calls))

        self.assertEqual(calls, [])
        self.assertEqual(self.store.get().state['state'], 'invocation-started')

    def test_failed_cas_racing_exact_retry_each_cleans_only_own_snapshot_dir(self):
        from . import review_apply as ra
        self._complete_review()
        self._advance_to_started(exit_code=0)
        decision = assess(self.admission, self.job, self.obs, self.review)
        op_ids = self._op_ids()
        snap_parent = self.store.root / 'snapshots'
        calls = []

        # Invocation A creates snap_A, then fails CAS at after_verify (e.g. via
        # a failing verifier on second check or tampering, here a RuntimeError in
        # checkpoint) and releases both locks before cleanup runs.
        orig_cleanup = ra._cleanup_from_durable_state
        raced = [False]
        seen_dirs = []

        def racing_cleanup(store, ids, snap_base_fd, snap_base_ident, own_snap_name):
            if not raced[0]:
                raced[0] = True
                seen_dirs.append(own_snap_name)
                # Before Invocation A cleans up snap_A, an exact retry (Invocation B)
                # runs with the same op_ids, creates snap_B, commits apply_intent,
                # and suspends post-intent so snap_B must be preserved.
                def suspend_after_intent(phase):
                    if phase == 'after_intent':
                        st = self.store.get().state
                        self.store.change(
                            'suspend',
                            operation_id=uid(),
                            expected_revision=st['revision'],
                            generation=st['generation'],
                            token=st['attempt']['token'],
                        )
                def racing_effect(intent):
                    st = os.fstat(intent['snapshot_dir_fd'])
                    calls.append((st.st_dev, st.st_ino))
                    os.close(intent['snapshot_dir_fd'])
                    return {}

                with self.assertRaisesRegex(Hold, '^stale_revision_or_generation$'):
                    apply(
                        self.store, decision, review=self.review,
                        subject_root=self.subject_dir,
                        expected_revision=self.state['revision'],
                        generation=self.state['generation'],
                        operation_ids=op_ids,
                        verifier=self.apply_verifier,
                        effect=racing_effect,
                        checkpoint=suspend_after_intent,
                    )
                seen_dirs.append(self.store.get().state['attempt']['apply_intent']['snapshot_dir'])
            return orig_cleanup(store, ids, snap_base_fd, snap_base_ident, own_snap_name)

        def abort_after_verify(phase):
            if phase == 'after_verify':
                raise JobsHold('aborted_before_cas')

        with patch.object(ra, '_cleanup_from_durable_state', side_effect=racing_cleanup):
            with self.assertRaisesRegex(Hold, '^aborted_before_cas$'):
                apply(
                    self.store, decision, review=self.review,
                    subject_root=self.subject_dir,
                    expected_revision=self.state['revision'],
                    generation=self.state['generation'],
                    operation_ids=op_ids,
                    verifier=self.apply_verifier,
                    effect=_recording_effect(calls),
                    checkpoint=abort_after_verify,
                )

        self.assertEqual(len(seen_dirs), 2)
        snap_a, snap_b = seen_dirs
        self.assertNotEqual(snap_a, snap_b)
        self.assertTrue(snap_a.startswith(op_ids['apply_intent'] + '.'))
        self.assertTrue(snap_b.startswith(op_ids['apply_intent'] + '.'))
        self.assertEqual(len(calls), 1)
        snap_b_st = (snap_parent / snap_b).stat()
        self.assertEqual(calls[0], (snap_b_st.st_dev, snap_b_st.st_ino))
        remaining = [p.name for p in snap_parent.iterdir()]
        self.assertEqual(remaining, [snap_b])

    def test_lost_intent_ack_keeps_snapshot_and_lost_completion_ack_replay_cleans_it(self):
        self._complete_review()
        self._advance_to_started(exit_code=0)
        decision = assess(self.admission, self.job, self.obs, self.review)
        op_ids = self._op_ids()
        armed = [True]

        def fail_once(point):
            if armed[0] and point == 'after_commit':
                armed[0] = False
                raise JobsHold('lost_intent_ack')

        faulty_store = Store(self.store.root, clock=lambda: 100, fault=fail_once)
        calls = []
        with self.assertRaisesRegex(Hold, '^lost_intent_ack$'):
            apply(
                faulty_store, decision, review=self.review,
                subject_root=self.subject_dir,
                expected_revision=self.state['revision'],
                generation=self.state['generation'],
                operation_ids=op_ids,
                verifier=self.apply_verifier,
                effect=_recording_effect(calls),
            )
        self.assertEqual(calls, [])
        st = self.store.get().state
        self.assertEqual(st['state'], 'suspended')
        self.assertTrue(st['unresolved'])
        recorded_dir = st['attempt']['apply_intent']['snapshot_dir']
        snap_parent = self.store.root / 'snapshots'
        self.assertTrue((snap_parent / recorded_dir).is_dir())

        # Now test lost completion ack -> exact replay cleans the recorded snapshot dir.
        self.setUp()
        self._complete_review()
        self._advance_to_started(exit_code=0)
        decision = assess(self.admission, self.job, self.obs, self.review)
        op_ids = self._op_ids()
        commit_count = [0]

        def fail_second_commit(point):
            if point == 'after_commit':
                commit_count[0] += 1
                if commit_count[0] == 2:
                    raise JobsHold('lost_completion_ack')

        def close_ok_effect(intent):
            try:
                return {'ok': True}
            finally:
                os.close(intent['snapshot_dir_fd'])

        faulty_store = Store(self.store.root, clock=lambda: 100, fault=fail_second_commit)
        snap_parent = self.store.root / 'snapshots'
        # The completion committed; only its acknowledgement was lost. The exact
        # receipt is reconciled from the durable log and the snapshot is cleaned.
        lost = apply(
            faulty_store, decision, review=self.review,
            subject_root=self.subject_dir,
            expected_revision=self.state['revision'],
            generation=self.state['generation'],
            operation_ids=op_ids,
            verifier=self.apply_verifier,
            effect=close_ok_effect,
        )
        self.assertTrue(lost.reconciled)
        st = self.store.get().state
        self.assertEqual(st['state'], 'applied')
        self.assertEqual(list(snap_parent.iterdir()), [])
        recorded_dir = st['attempt']['apply_intent']['snapshot_dir']

        replayed = apply(
            self.store, decision, review=self.review,
            subject_root=self.subject_dir,
            expected_revision=self.state['revision'],
            generation=self.state['generation'],
            operation_ids=op_ids,
            verifier=self.apply_verifier,
            effect=lambda intent: self.fail('effect must not rerun'),
        )
        self.assertTrue(replayed.reconciled)
        self.assertEqual(replayed.job_state['state'], 'applied')
        self.assertFalse((snap_parent / recorded_dir).exists())

    def test_replaced_snapshot_parent_holds(self):
        self._complete_review()
        self._advance_to_started(exit_code=0)
        decision = assess(self.admission, self.job, self.obs, self.review)
        decoy = self.root / 'decoy-snaps'
        decoy.mkdir(mode=0o700)
        os.symlink(decoy, self.store.root / 'snapshots')
        with self.assertRaisesRegex(Hold, '^unsafe_storage$'):
            apply(
                self.store, decision, review=self.review,
                subject_root=self.subject_dir,
                expected_revision=self.state['revision'],
                generation=self.state['generation'],
                operation_ids=self._op_ids(),
                verifier=self.apply_verifier,
                effect=_recording_effect([]),
            )

    def test_synthetic_or_tampered_bridge_records_hold(self):
        self._complete_review()
        self._advance_to_started(exit_code=0)
        decision = assess(self.admission, self.job, self.obs, self.review)
        intent_file = self.bridge_root / 'intent.json'
        intent_file.chmod(0o600)
        intent_file.write_text('{"tampered": true}')
        intent_file.chmod(0o400)
        calls = []
        with self.assertRaisesRegex(Hold, '^missing_staging_binding$'):
            apply(
                self.store, decision, review=self.review,
                subject_root=self.subject_dir,
                expected_revision=self.state['revision'],
                generation=self.state['generation'],
                operation_ids=self._op_ids(),
                verifier=self.apply_verifier,
                effect=_recording_effect(calls),
            )
        self.assertEqual(calls, [])

    def test_post_effect_snapshot_io_failure_suspends_unresolved(self):
        self._complete_review()
        self._advance_to_started(exit_code=0)
        decision = assess(self.admission, self.job, self.obs, self.review)
        op_ids = self._op_ids()
        real_read = os.read
        in_post_effect = [False]

        def tracked_effect(intent):
            try:
                in_post_effect[0] = True
                return {'ok': True}
            finally:
                os.close(intent['snapshot_dir_fd'])

        def failing_read(fd, n):
            if in_post_effect[0]:
                in_post_effect[0] = False
                raise OSError('injected post-effect snapshot read failure')
            return real_read(fd, n)

        with patch('os.read', side_effect=failing_read):
            with self.assertRaisesRegex(Hold, '^subject_digest_mismatch$'):
                apply(
                    self.store, decision, review=self.review,
                    subject_root=self.subject_dir,
                    expected_revision=self.state['revision'],
                    generation=self.state['generation'],
                    operation_ids=op_ids,
                    verifier=self.apply_verifier,
                    effect=tracked_effect,
                )
        st = self.store.get().state
        self.assertEqual(st['state'], 'suspended')
        self.assertTrue(st['unresolved'])
        recorded_dir = st['attempt']['apply_intent']['snapshot_dir']
        self.assertTrue((self.store.root / 'snapshots' / recorded_dir).is_dir())

    def test_after_verify_same_content_replacement_and_symlink_swap_hold(self):
        self._complete_review()
        self._advance_to_started(exit_code=0)
        decision = assess(self.admission, self.job, self.obs, self.review)
        calls = []

        def replace_same_content(phase):
            if phase == 'after_verify':
                self.subject_dir.chmod(0o700)
                self.file.unlink()
                self.file.write_text('verified staged bytes')
                self.file.chmod(0o400)
                self.subject_dir.chmod(0o500)

        with self.assertRaisesRegex(Hold, '^subject_digest_mismatch$'):
            apply(
                self.store, decision, review=self.review,
                subject_root=self.subject_dir,
                expected_revision=self.state['revision'],
                generation=self.state['generation'],
                operation_ids=self._op_ids(),
                verifier=self.apply_verifier,
                effect=_recording_effect(calls),
                checkpoint=replace_same_content,
            )
        self.assertEqual(calls, [])

        outside = self.root / 'outside-same-bytes.txt'
        outside.write_text('verified staged bytes')
        outside.chmod(0o400)

        def swap_symlink(phase):
            if phase == 'after_verify':
                self.subject_dir.chmod(0o700)
                self.file.unlink()
                os.symlink(outside, self.file)
                self.subject_dir.chmod(0o500)

        with self.assertRaisesRegex(Hold, '^missing_subject_file$'):
            apply(
                self.store, decision, review=self.review,
                subject_root=self.subject_dir,
                expected_revision=self.state['revision'],
                generation=self.state['generation'],
                operation_ids=self._op_ids(),
                verifier=self.apply_verifier,
                effect=_recording_effect(calls),
                checkpoint=swap_symlink,
            )
        self.assertEqual(calls, [])

    def test_snapshot_parent_replacement_after_intent_commit_and_callback_closing_dup(self):
        self._complete_review()
        self._advance_to_started(exit_code=0)
        decision = assess(self.admission, self.job, self.obs, self.review)
        snap_parent = self.store.root / 'snapshots'
        replaced_parent = self.root / 'snapshots-replaced'
        seen = []

        def replace_parent_after_intent(phase):
            if phase == 'after_intent':
                snap_name = self.store.get().state['attempt']['apply_intent']['snapshot_dir']
                snap_parent.rename(replaced_parent)
                snap_parent.mkdir(mode=0o700)
                fake_snap = snap_parent / snap_name
                fake_snap.mkdir(mode=0o700)
                (fake_snap / 'artifact.txt').write_text('tampered replaced parent')
                (fake_snap / 'artifact.txt').chmod(0o400)
                fake_snap.chmod(0o500)

        def effect(intent):
            try:
                ffd = os.open('artifact.txt', os.O_RDONLY | os.O_NOFOLLOW, dir_fd=intent['snapshot_dir_fd'])
                try:
                    with os.fdopen(ffd, 'r', closefd=False) as f:
                        seen.append(f.read())
                finally:
                    os.close(ffd)
                return {'applied': True}
            finally:
                os.close(intent['snapshot_dir_fd'])

        orig_record = self.store._record_applied

        def restore_before_record_applied(**kwargs):
            snap_parent.rename(self.root / 'snapshots-tampered')
            replaced_parent.rename(snap_parent)
            return orig_record(**kwargs)

        with patch.object(self.store, '_record_applied', side_effect=restore_before_record_applied):
            receipt = apply(
                self.store, decision, review=self.review,
                subject_root=self.subject_dir,
                expected_revision=self.state['revision'],
                generation=self.state['generation'],
                operation_ids=self._op_ids(),
                verifier=self.apply_verifier,
                effect=effect,
                checkpoint=replace_parent_after_intent,
            )
        self.assertEqual(receipt.job_state['state'], 'applied')
        self.assertEqual(seen, ['verified staged bytes'])

    def test_bridge_plan_stage_binding_and_closed_schemas(self):
        from . import review_apply as ra
        self._complete_review()
        self._advance_to_started(exit_code=0)
        decision = assess(self.admission, self.job, self.obs, self.review)

        cases = [
            ('plan_op_mismatch', 'plan', lambda p: p.update(operation_id=uid())),
            ('plan_rev_mismatch', 'plan', lambda p: p.update(expected_revision=999)),
            ('plan_missing_key', 'plan', lambda p: p.pop('tier')),
            ('plan_req_missing_key', 'plan', lambda p: p['request'].pop('scope')),
            ('art_missing_key', 'art', lambda a: a['files'][0].pop('mode')),
            ('prov_missing_tree', 'prov', lambda pr: pr.pop('tree')),
            ('prov_tree_mismatch', 'prov', lambda pr: pr.update(tree='0' * len(pr['tree']))),
            ('prov_missing_blob', 'prov', lambda pr: pr['objects'][0].pop('blob')),
            ('prov_blob_mismatch', 'prov', lambda pr: pr['objects'][0].update(blob='0' * len(pr['objects'][0]['blob']))),
            ('plan_bool_schema', 'plan', lambda p: p.update(schema=True)),
            ('plan_req_bool_schema', 'plan', lambda p: p['request'].update(schema=True)),
            ('plan_float_revision', 'plan', lambda p: p.update(expected_revision=float(p['expected_revision']))),
            ('plan_unknown_tier', 'plan', lambda p: p.update(tier='unknown')),
            ('plan_invalid_scope', 'plan', lambda p: p['request'].update(scope='bad scope!')),
            ('plan_tier_mismatch', 'plan', lambda p: p.update(tier='lightweight')),
        ]

        orig_read_json = ra._read_safe_json
        orig_digest = ra.jobs.digest
        orig_sha = ra.capture._sha
        plan_path = self.bridge_root / 'intent.json'
        art_path = self.subject_dir.parent / 'manifest.json'
        prov_path = Path(self.evidence_manifest['provenance_receipt'])

        for name, target, mutator in cases:
            with self.subTest(case=name):
                def patched_read(path, *args, **kwargs):
                    raw, data = orig_read_json(path, *args, **kwargs)
                    p = Path(path)
                    if target == 'plan' and p == plan_path:
                        mutator(data)
                        return ra.jobs._bytes(data), data
                    if target == 'art' and p == art_path:
                        mutator(data)
                        return ra.capture._canonical(data), data
                    if target == 'prov' and p == prov_path:
                        mutator(data)
                        return ra.capture._canonical(data), data
                    return raw, data

                with patch.object(ra, '_read_safe_json', side_effect=patched_read), \
                     patch.object(ra.jobs, 'digest', side_effect=lambda obj: self.evidence_manifest['plan_digest'] if (isinstance(obj, dict) and 'roots' in obj) else orig_digest(obj)), \
                     patch.object(ra.capture, '_sha', side_effect=lambda raw_b: self.envelope['artifact_sha256'] if (target == 'art' and b'"files"' in raw_b and b'"scope"' in raw_b) else (prov_path.name[len('provenance-'):-len('.json')] if (target == 'prov' and b'"objects"' in raw_b) else orig_sha(raw_b))):
                    with self.assertRaisesRegex(Hold, '^missing_staging_binding$'):
                        apply(
                            self.store, decision, review=self.review,
                            subject_root=self.subject_dir,
                            expected_revision=self.state['revision'],
                            generation=self.state['generation'],
                            operation_ids=self._op_ids(),
                            verifier=self.apply_verifier,
                            effect=_recording_effect([], {'applied': True}),
                        )

    def test_snapshot_verification_close_failure_suspends_and_preserves_earlier_hold(self):
        from . import review_apply as ra
        # Setup a nested subject so intermediate dirs exist inside snapshot
        sub_repo = self.root / 'nested_repo'
        sub_repo.mkdir(mode=0o700)
        subprocess.check_call(['/usr/bin/git', '-C', str(sub_repo), 'init', '-q'])
        (sub_repo / 'sub').mkdir(mode=0o700)
        (sub_repo / 'sub' / 'artifact.txt').write_text('nested bytes')
        subprocess.check_call(['/usr/bin/git', '-C', str(sub_repo), 'add', '.'])
        subprocess.check_call([
            '/usr/bin/git', '-C', str(sub_repo),
            '-c', 'user.name=Example', '-c', 'user.email=example@example.test',
            'commit', '-qm', 'nested'])
        commit = subprocess.check_output(['/usr/bin/git', '-C', str(sub_repo), 'rev-parse', 'HEAD'], text=True).strip()
        req = dict(schema=1, commit=commit, scope='nested-scope', paths=['sub/artifact.txt'])

        for mode in ('root_close', 'intermediate_close', 'preserve_earlier_hold'):
            with self.subTest(mode=mode):
                cap_root = self.root / f'cap_{mode}'
                cap_root.mkdir(mode=0o700)
                cap_store = capture.Store(cap_root, qualified_local=True)
                staged_cap = cap_store.stage(sub_repo, req)
                adm = replace(self.admission, task_id=f'task-{mode}')
                env = dict(
                    schema=1, original_request_sha256='4' * 64,
                    parent_ref='fixture-parent/source', admission=asdict(adm),
                    admission_digest=adm.digest, artifact_sha256=staged_cap.artifact_id,
                    source_scope=['sub/artifact.txt'], review_policy_sha256='6' * 64,
                    protocol=PROTOCOL,
                )
                st_dir = self.root / f'job_{mode}'
                store = Store(st_dir, clock=lambda: 100)
                s = store.admit(env).state
                br_dir = self.root / f'br_{mode}'
                br_dir.mkdir(mode=0o700)
                bridge = Bridge(br_dir, cap_store, worker_workspace=sub_repo, qualified_local=True)
                s = store.change('claim', operation_id=uid(), expected_revision=s['revision'],
                                 generation=s['generation'], data={'lease_seconds': 60},
                                 attempt_id=jobs.LocalAttemptMinter().mint_attempt()).state
                s = bridge.stage(
                    store, expected_revision=s['revision'], token=s['attempt']['token'],
                    generation=s['generation'], operation_id=uid(), repo=sub_repo,
                    request=req, editor_binding=self.binding,
                    config_digest=adm.config_digest, tier='full',
                    completion_claim='worker accepts',
                ).job_state
                review = SessionReview(s['review_id'], base=br_dir / 'reviews', provenance_verifier=self.verifier)
                snap = review.snapshots()[-1]
                job = Job(1, adm.digest, snap['subject_digest'], review.review_id)
                obs = Observation(
                    1, adm.task_id, adm.dispatch_uuid, adm.prompt_sha256, adm.digest, 0,
                    'review_pending', adm.editor_identity, adm.editor_binding_digest, adm.config_digest)
                evidence = [{'status': 'pass', 'snapshot_digest': snap['subject_digest'],
                             'receipt_ref': 'fixture-check'}]
                payload = verdict_payload('accept', [], [], list(adm.criteria), evidence)
                editor = {'identity': adm.editor_identity,
                          'invocation_ref': '00000000-0000-4000-8000-000000000003'}
                editor['invocation_receipt'] = editor_receipt(
                    review.review_id, review.rows[0], snap, editor, payload,
                    key=self.key, review_head=review.rows[-1]['record_hash'])
                self.assertTrue(review.ingest_verdict(
                    snapshot_digest=snap['subject_digest'], editor=editor, **payload)['ok'])
                self.assertEqual(review.resolve()['outcome'], 'COMPLETE')
                for action, data in [
                    ('intent', {'intent_sha256': '8' * 64}),
                    ('authorize', None),
                    ('record_start', {'receipt_sha256': '9' * 64}),
                    ('record_exit', dict(dispatch_operation_id=uid(), invocation_sha256='8' * 64,
                                          start_receipt_sha256='9' * 64, child_exit_sha256='a' * 64, exit_code=0)),
                ]:
                    s = store.change(action, operation_id=uid(), expected_revision=s['revision'],
                                     generation=s['generation'], token=s['attempt']['token'], data=data).state
                decision = assess(adm, job, obs, review)
                subj_dir = Path(snap['evidence_manifest']['materialization'])

                orig_close = ra.os.close
                orig_hash = ra._hash_snapshot
                hash_calls = [0]
                target_close = {'fd': None}
                armed = [True]

                def tracked_hash(sn, sfd, rp, *, close_root=False):
                    hash_calls[0] += 1
                    if close_root:
                        target_close['fd'] = sfd
                    return orig_hash(sn, sfd, rp, close_root=close_root)

                def failing_close(fd):
                    if mode == 'root_close' and target_close['fd'] is not None and fd == target_close['fd']:
                        orig_close(fd)
                        raise OSError('injected root close error')
                    if mode == 'intermediate_close' and armed[0] and hash_calls[0] >= 3 and fd != target_close['fd']:
                        # Fail closing an intermediate dir during post-intent _hash_snapshot
                        if stat.S_ISDIR(os.fstat(fd).st_mode):
                            armed[0] = False
                            orig_close(fd)
                            raise OSError('injected intermediate close error')
                    if mode == 'preserve_earlier_hold' and target_close['fd'] is not None and fd == target_close['fd']:
                        orig_close(fd)
                        raise OSError('injected close error after hold')
                    return orig_close(fd)

                def effect(intent):
                    try:
                        if mode == 'preserve_earlier_hold':
                            # Tamper snapshot so post-effect rehash raises Hold('subject_digest_mismatch')
                            sfd = intent['snapshot_dir_fd']
                            os.fchmod(sfd, 0o700)
                            sub_fd = os.open('sub', os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=sfd)
                            os.fchmod(sub_fd, 0o700)
                            os.chmod('artifact.txt', 0o600, dir_fd=sub_fd)
                            ffd = os.open('artifact.txt', os.O_RDWR | os.O_NOFOLLOW, dir_fd=sub_fd)
                            os.write(ffd, b'X')
                            os.fchmod(ffd, 0o400)
                            os.close(ffd)
                            os.fchmod(sub_fd, 0o500)
                            os.close(sub_fd)
                            os.fchmod(sfd, 0o500)
                        return {'applied': True}
                    finally:
                        os.close(intent['snapshot_dir_fd'])

                with patch.object(ra, '_hash_snapshot', side_effect=tracked_hash), \
                     patch.object(ra.os, 'close', side_effect=failing_close):
                    with self.assertRaisesRegex(Hold, '^subject_digest_mismatch$'):
                        apply(
                            store, decision, review=review, subject_root=subj_dir,
                            expected_revision=s['revision'], generation=s['generation'],
                            operation_ids={'apply_intent': uid(), 'record_applied': uid()},
                            verifier=self.apply_verifier, effect=effect,
                        )
                durable = store.get().state
                self.assertEqual(durable['state'], 'suspended')
                self.assertTrue(durable['unresolved'])

    def test_128_files_under_rlimit_nofile_64_succeeds(self):
        many_repo = self.root / 'many_repo'
        many_repo.mkdir(mode=0o700)
        subprocess.check_call(['/usr/bin/git', '-C', str(many_repo), 'init', '-q'])
        paths = []
        for i in range(128):
            d = many_repo / f'd{i:03d}'
            d.mkdir(mode=0o700)
            f = d / 'f.txt'
            f.write_text(f'file-{i}')
            paths.append(f'd{i:03d}/f.txt')
        subprocess.check_call(['/usr/bin/git', '-C', str(many_repo), 'add', '.'])
        subprocess.check_call([
            '/usr/bin/git', '-C', str(many_repo),
            '-c', 'user.name=Example', '-c', 'user.email=example@example.test',
            'commit', '-qm', 'many'])
        commit = subprocess.check_output(['/usr/bin/git', '-C', str(many_repo), 'rev-parse', 'HEAD'], text=True).strip()
        req = dict(schema=1, commit=commit, scope='many-scope', paths=paths)

        cap_root = self.root / 'cap_many'
        cap_root.mkdir(mode=0o700)
        cap_store = capture.Store(cap_root, qualified_local=True)
        staged_cap = cap_store.stage(many_repo, req)
        adm = replace(self.admission, task_id='task-many')
        env = dict(
            schema=1, original_request_sha256='4' * 64,
            parent_ref='fixture-parent/source', admission=asdict(adm),
            admission_digest=adm.digest, artifact_sha256=staged_cap.artifact_id,
            source_scope=sorted(paths), review_policy_sha256='6' * 64,
            protocol=PROTOCOL,
        )
        store = Store(self.root / 'job_many', clock=lambda: 100)
        s = store.admit(env).state
        br_dir = self.root / 'br_many'
        br_dir.mkdir(mode=0o700)
        bridge = Bridge(br_dir, cap_store, worker_workspace=many_repo, qualified_local=True)
        s = store.change('claim', operation_id=uid(), expected_revision=s['revision'],
                         generation=s['generation'], data={'lease_seconds': 60},
                         attempt_id=jobs.LocalAttemptMinter().mint_attempt()).state
        s = bridge.stage(
            store, expected_revision=s['revision'], token=s['attempt']['token'],
            generation=s['generation'], operation_id=uid(), repo=many_repo,
            request=req, editor_binding=self.binding,
            config_digest=adm.config_digest, tier='full',
            completion_claim='worker accepts',
        ).job_state
        review = SessionReview(s['review_id'], base=br_dir / 'reviews', provenance_verifier=self.verifier)
        snap = review.snapshots()[-1]
        job = Job(1, adm.digest, snap['subject_digest'], review.review_id)
        obs = Observation(
            1, adm.task_id, adm.dispatch_uuid, adm.prompt_sha256, adm.digest, 0,
            'review_pending', adm.editor_identity, adm.editor_binding_digest, adm.config_digest)
        evidence = [{'status': 'pass', 'snapshot_digest': snap['subject_digest'],
                     'receipt_ref': 'fixture-check'}]
        payload = verdict_payload('accept', [], [], list(adm.criteria), evidence)
        editor = {'identity': adm.editor_identity,
                  'invocation_ref': '00000000-0000-4000-8000-000000000003'}
        editor['invocation_receipt'] = editor_receipt(
            review.review_id, review.rows[0], snap, editor, payload,
            key=self.key, review_head=review.rows[-1]['record_hash'])
        self.assertTrue(review.ingest_verdict(
            snapshot_digest=snap['subject_digest'], editor=editor, **payload)['ok'])
        self.assertEqual(review.resolve()['outcome'], 'COMPLETE')
        for action, data in [
            ('intent', {'intent_sha256': '8' * 64}),
            ('authorize', None),
            ('record_start', {'receipt_sha256': '9' * 64}),
            ('record_exit', dict(dispatch_operation_id=uid(), invocation_sha256='8' * 64,
                                  start_receipt_sha256='9' * 64, child_exit_sha256='a' * 64, exit_code=0)),
        ]:
            s = store.change(action, operation_id=uid(), expected_revision=s['revision'],
                             generation=s['generation'], token=s['attempt']['token'], data=data).state
        decision = assess(adm, job, obs, review)
        subj_dir = Path(snap['evidence_manifest']['materialization'])

        def effect(intent):
            try:
                self.assertEqual(len(intent['snapshot_manifest']), 128)
                return {'applied': True}
            finally:
                os.close(intent['snapshot_dir_fd'])

        soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
        resource.setrlimit(resource.RLIMIT_NOFILE, (min(64, hard), hard))
        try:
            receipt = apply(
                store, decision, review=review, subject_root=subj_dir,
                expected_revision=s['revision'], generation=s['generation'],
                operation_ids={'apply_intent': uid(), 'record_applied': uid()},
                verifier=self.apply_verifier, effect=effect,
            )
        finally:
            resource.setrlimit(resource.RLIMIT_NOFILE, (soft, hard))
        self.assertEqual(receipt.job_state['state'], 'applied')

    def test_write_snapshot_cleans_up_when_open_fails_after_mkdir(self):
        from . import review_apply as ra
        snap_base_fd, snap_base_ident, snap_base_path = ra._pin_snapshot_parent(self.store)
        self.addCleanup(os.close, snap_base_fd)
        snap_name = f"{uid()}.{uuid.uuid4().hex}"
        orig_open = ra.os.open
        open_calls = [0]

        def fail_open(path, flags, *args, **kwargs):
            if path == snap_name:
                open_calls[0] += 1
                raise OSError(errno.EMFILE, 'Too many open files')
            return orig_open(path, flags, *args, **kwargs)

        with patch.object(ra.os, 'open', side_effect=fail_open):
            with self.assertRaises(OSError):
                ra._write_snapshot(
                    snap_base_fd, snap_base_ident, snap_name,
                    [('artifact.txt', Path('artifact.txt'), b'bytes')])
        self.assertEqual(open_calls[0], 2)
        self.assertFalse((snap_base_path / snap_name).exists())

    def test_injected_emfile_on_dup_holds_before_intent_and_no_leak(self):
        from . import review_apply as ra
        self._advance_to_started(exit_code=0)
        decision = self._eligible_decision()
        calls = []

        def fail_dup(_fd):
            raise OSError(errno.EMFILE, 'Too many open files')

        with patch.object(ra.os, 'dup', side_effect=fail_dup):
            with self.assert_no_fd_leak(), self.assertRaisesRegex(Hold, '^snapshot_dup_failed$'):
                apply(
                    self.store, decision, review=self.review,
                    subject_root=self.subject_dir,
                    expected_revision=self.state['revision'],
                    generation=self.state['generation'],
                    operation_ids=self._op_ids(),
                    verifier=self.apply_verifier,
                    effect=_recording_effect(calls),
                )
        self.assertEqual(calls, [])
        self.assertEqual(self.store.get().state['state'], 'invocation-started')
        self.assertEqual(list((self.store.root / 'snapshots').iterdir()), [])

    def test_review_lock_close_failure_after_intent_suspends_retains_snapshot_and_no_leak(self):
        self._advance_to_started(exit_code=0)
        decision = self._eligible_decision()
        calls = []
        lock_path = f'{self.review.path}.lock'
        lock_fd = {'fd': None}
        orig_open = session_review.os.open
        orig_close = session_review.os.close

        def tracked_open(path, flags, *args, **kwargs):
            fd = orig_open(path, flags, *args, **kwargs)
            if path == lock_path:
                lock_fd['fd'] = fd
            return fd

        def failing_close(fd):
            orig_close(fd)
            if lock_fd['fd'] is not None and fd == lock_fd['fd']:
                lock_fd['fd'] = None
                raise OSError(errno.EIO, 'injected review lock close failure')

        with patch.object(session_review.os, 'open', side_effect=tracked_open), \
             patch.object(session_review.os, 'close', side_effect=failing_close):
            with self.assert_no_fd_leak(), self.assertRaisesRegex(Hold, '^unsafe_review_lock$'):
                apply(
                    self.store, decision, review=self.review,
                    subject_root=self.subject_dir,
                    expected_revision=self.state['revision'],
                    generation=self.state['generation'],
                    operation_ids=self._op_ids(),
                    verifier=self.apply_verifier,
                    effect=_recording_effect(calls),
                )
        self.assertEqual(calls, [])
        durable = self.store.get().state
        self.assertEqual(durable['state'], 'suspended')
        self.assertTrue(durable['unresolved'])
        snaps = list((self.store.root / 'snapshots').iterdir())
        self.assertEqual(len(snaps), 1)
        self.assertEqual(snaps[0].name, durable['attempt']['apply_intent']['snapshot_dir'])

    def _tamper_effect(self, calls, before=None):
        """Callback that corrupts its snapshot so the post-effect rehash fails."""
        def effect(intent):
            try:
                calls.append(intent)
                if before is not None:
                    before()
                snap_fd = intent['snapshot_dir_fd']
                os.fchmod(snap_fd, 0o700)
                os.chmod('artifact.txt', 0o600, dir_fd=snap_fd)
                ffd = os.open('artifact.txt', os.O_RDWR | os.O_NOFOLLOW, dir_fd=snap_fd)
                try:
                    os.ftruncate(ffd, 0)
                    os.lseek(ffd, 0, os.SEEK_SET)
                    os.write(ffd, b'tampered snapshot bytes')
                    os.fchmod(ffd, 0o400)
                finally:
                    os.close(ffd)
                    os.fchmod(snap_fd, 0o500)
                return {'applied': True}
            finally:
                os.close(intent['snapshot_dir_fd'])
        return effect

    def test_callback_keyboard_interrupt_suspends_unresolved_and_replay_never_reruns(self):
        self._advance_to_started(exit_code=0)
        decision = self._eligible_decision()
        op_ids = self._op_ids()
        calls = []

        def interrupted_effect(intent):
            try:
                calls.append(intent)
                raise KeyboardInterrupt
            finally:
                os.close(intent['snapshot_dir_fd'])

        with self.assertRaises(KeyboardInterrupt):
            apply(
                self.store, decision, review=self.review,
                subject_root=self.subject_dir,
                expected_revision=self.state['revision'],
                generation=self.state['generation'],
                verifier=self.apply_verifier,
                operation_ids=op_ids, effect=interrupted_effect)
        durable = self.store.get().state
        self.assertEqual(durable['state'], 'suspended')
        self.assertTrue(durable['unresolved'])
        replay = apply(
            self.store, decision, review=self.review,
            subject_root=self.subject_dir,
            expected_revision=self.state['revision'],
            generation=self.state['generation'],
            verifier=self.apply_verifier,
            operation_ids=op_ids, effect=_recording_effect(calls))
        self.assertTrue(replay.reconciled)
        self.assertEqual(replay.job_state['state'], 'suspended')
        self.assertEqual(len(calls), 1)

    def test_record_applied_failure_without_commit_suspends_unresolved(self):
        self._advance_to_started(exit_code=0)
        decision = self._eligible_decision()
        op_ids = self._op_ids()
        calls = []
        armed = [False]

        def fault(point):
            if armed[0] and point == 'before_commit':
                armed[0] = False
                raise RuntimeError('record_applied interrupted before commit')

        self.store.fault = fault

        def effect(intent):
            try:
                calls.append(intent)
                armed[0] = True
                return {'applied': 'ok'}
            finally:
                os.close(intent['snapshot_dir_fd'])

        with self.assertRaisesRegex(Hold, '^storage_or_contract_failure$'):
            apply(
                self.store, decision, review=self.review,
                subject_root=self.subject_dir,
                expected_revision=self.state['revision'],
                generation=self.state['generation'],
                verifier=self.apply_verifier,
                operation_ids=op_ids, effect=effect)
        durable = self.store.get().state
        self.assertEqual(durable['state'], 'suspended')
        self.assertTrue(durable['unresolved'])
        self.store.fault = None
        replay = apply(
            self.store, decision, review=self.review,
            subject_root=self.subject_dir,
            expected_revision=self.state['revision'],
            generation=self.state['generation'],
            verifier=self.apply_verifier,
            operation_ids=op_ids, effect=effect)
        self.assertTrue(replay.reconciled)
        self.assertEqual(replay.job_state['state'], 'suspended')
        self.assertEqual(len(calls), 1)

    def test_suspension_lost_acknowledgement_reads_back_the_durable_suspension(self):
        self._advance_to_started(exit_code=0)
        decision = self._eligible_decision()
        orig_change = self.store.change

        def lost_ack_change(action, **kwargs):
            receipt = orig_change(action, **kwargs)
            if action == 'suspend':
                raise OSError(errno.EIO, 'injected lost suspend acknowledgement')
            return receipt

        calls = []
        with patch.object(self.store, 'change', side_effect=lost_ack_change):
            with self.assertRaisesRegex(Hold, '^subject_digest_mismatch$'):
                apply(
                    self.store, decision, review=self.review,
                    subject_root=self.subject_dir,
                    expected_revision=self.state['revision'],
                    generation=self.state['generation'],
                    operation_ids=self._op_ids(),
                    verifier=self.apply_verifier,
                    effect=self._tamper_effect(calls))
        self.assertEqual(len(calls), 1)
        durable = self.store.get().state
        self.assertEqual(durable['state'], 'suspended')
        self.assertTrue(durable['unresolved'])

    def test_suspension_readback_accepts_a_concurrent_stop(self):
        self._advance_to_started(exit_code=0)
        decision = self._eligible_decision()
        prior_rev = self.state['revision']
        prior_gen = self.state['generation']
        orig_change = self.store.change

        def stop_then_tamper():
            orig_change(
                'stop', operation_id=uid(),
                expected_revision=prior_rev + 1, generation=prior_gen)

        calls = []
        with self.assertRaisesRegex(Hold, '^subject_digest_mismatch$'):
            apply(
                self.store, decision, review=self.review,
                subject_root=self.subject_dir,
                expected_revision=prior_rev,
                generation=prior_gen,
                operation_ids=self._op_ids(),
                verifier=self.apply_verifier,
                effect=self._tamper_effect(calls, before=stop_then_tamper))
        self.assertEqual(len(calls), 1)
        durable = self.store.get().state
        self.assertEqual(durable['state'], 'suspended')
        self.assertTrue(durable['unresolved'])

    def test_receipt_blob_matching_bytes_but_tree_path_elsewhere_holds(self):
        from . import review_apply as ra
        self._complete_review()
        self._advance_to_started(exit_code=0)
        decision = assess(self.admission, self.job, self.obs, self.review)
        real_sources = capture._sources
        calls = []

        def tree_points_elsewhere(repo, r, paths):
            manifest, blobs, tree, objects = real_sources(repo, r, paths)
            return manifest, blobs, tree, [dict(o, blob='1' * len(o['blob'])) for o in objects]

        def tree_mode_differs(repo, r, paths):
            manifest, blobs, tree, objects = real_sources(repo, r, paths)
            files = [dict(f, mode='100755') for f in manifest['files']]
            return dict(manifest, files=files), blobs, tree, objects

        # The receipt's blob matches the materialized bytes, but the verified commit
        # tree disagrees (other blob, or other mode): both must hold before intent.
        for label, fake in (('blob', tree_points_elsewhere), ('mode', tree_mode_differs)):
            with self.subTest(case=label):
                with patch.object(capture, '_sources', side_effect=fake):
                    with self.assertRaisesRegex(Hold, '^missing_staging_binding$'):
                        apply(
                            self.store, decision, review=self.review,
                            subject_root=self.subject_dir,
                            expected_revision=self.state['revision'],
                            generation=self.state['generation'],
                            operation_ids=self._op_ids(),
                            verifier=self.apply_verifier,
                            effect=_recording_effect(calls))
                self.assertEqual(calls, [])
                self.assertEqual(self.store.get().state['state'], 'invocation-started')

        # Positive control: the honest commit tree is accepted.
        receipt = apply(
            self.store, decision, review=self.review,
            subject_root=self.subject_dir,
            expected_revision=self.state['revision'],
            generation=self.state['generation'],
            operation_ids=self._op_ids(),
            verifier=self.apply_verifier,
            effect=_recording_effect(calls))
        self.assertEqual(receipt.job_state['state'], 'applied')
        self.assertEqual(len(calls), 1)

    def test_history_reserve_holds_before_effect_without_a_terminal_slot(self):
        from . import review_jobs
        self._advance_to_started(exit_code=0)
        decision = self._eligible_decision()
        with self.store._locked() as (db, _):
            rows = db.execute('SELECT count(*) FROM records').fetchone()[0]
        calls = []
        # The intent fits but the terminal event that follows it does not.
        with patch.object(review_jobs, '_MAX_EVENTS', rows + 1):
            with self.assertRaisesRegex(Hold, '^storage_reserve_unavailable$'):
                apply(
                    self.store, decision, review=self.review,
                    subject_root=self.subject_dir,
                    expected_revision=self.state['revision'],
                    generation=self.state['generation'],
                    verifier=self.apply_verifier,
                    operation_ids=self._op_ids(), effect=_recording_effect(calls))
        self.assertEqual(calls, [])
        self.assertEqual(self.store.get().state['state'], 'invocation-started')
        self.assertEqual(list((self.store.root / 'snapshots').iterdir()), [])
        # With exactly one terminal slot left the same apply completes.
        with patch.object(review_jobs, '_MAX_EVENTS', rows + 2):
            receipt = apply(
                self.store, decision, review=self.review,
                subject_root=self.subject_dir,
                expected_revision=self.state['revision'],
                generation=self.state['generation'],
                verifier=self.apply_verifier,
                operation_ids=self._op_ids(), effect=_recording_effect(calls))
        self.assertEqual(receipt.job_state['state'], 'applied')
        self.assertEqual(len(calls), 1)

    def test_store_busy_cleanup_leaves_snapshot_and_exact_retry_removes_it(self):
        self._advance_to_started(exit_code=0)
        decision = self._eligible_decision()
        op_ids = self._op_ids()
        snap_parent = self.store.root / 'snapshots'
        busy = [False]
        real_locked = self.store._locked

        @contextmanager
        def locked_or_busy():
            if busy[0]:
                raise JobsHold('store_busy')
            with real_locked() as value:
                yield value

        def abort_and_go_busy(phase):
            if phase == 'after_verify':
                busy[0] = True
                raise JobsHold('aborted_before_cas')

        calls = []
        with patch.object(self.store, '_locked', side_effect=locked_or_busy):
            with self.assertRaisesRegex(Hold, '^settlement_pending$'):
                apply(
                    self.store, decision, review=self.review,
                    subject_root=self.subject_dir,
                    expected_revision=self.state['revision'],
                    generation=self.state['generation'],
                    verifier=self.apply_verifier,
                    operation_ids=op_ids, effect=_recording_effect(calls),
                    checkpoint=abort_and_go_busy, settle_timeout=0.05)
        busy[0] = False
        self.assertEqual(calls, [])
        self.assertEqual(self.store.get().state['state'], 'invocation-started')
        failed = [p.name for p in snap_parent.iterdir()]
        self.assertEqual(len(failed), 1)
        self.assertTrue(failed[0].startswith(op_ids['apply_intent'] + '.'))

        # Exact retry while the failed invocation's snapshot still exists.
        receipt = apply(
            self.store, decision, review=self.review,
            subject_root=self.subject_dir,
            expected_revision=self.state['revision'],
            generation=self.state['generation'],
            verifier=self.apply_verifier,
            operation_ids=op_ids, effect=_recording_effect(calls))
        self.assertEqual(receipt.job_state['state'], 'applied')
        self.assertEqual(len(calls), 1)
        self.assertFalse((snap_parent / failed[0]).exists())
        self.assertEqual(list(snap_parent.iterdir()), [])

    def test_store_root_close_failure_while_pinning_snapshot_parent_releases_fds(self):
        from . import review_apply as ra
        opened = {}
        real_open = os.open
        real_close = os.close

        def track_open(path, flags, *args, **kwargs):
            fd = real_open(path, flags, *args, **kwargs)
            if isinstance(path, Path) and path == self.store.root:
                opened['fd'] = fd
            return fd

        def failing_close(fd):
            real_close(fd)
            if fd == opened.get('fd'):
                opened.pop('fd')
                raise OSError(errno.EIO, 'injected store-root close failure')

        with patch.object(ra.os, 'open', side_effect=track_open), \
             patch.object(ra.os, 'close', side_effect=failing_close):
            with self.assert_no_fd_leak(), self.assertRaisesRegex(Hold, '^unsafe_storage$'):
                ra._pin_snapshot_parent(self.store)
        self.assertNotIn('fd', opened)

    def test_snapshot_creation_keyboard_interrupt_releases_fd_and_directory(self):
        from . import review_apply as ra
        snap_base_fd, snap_base_ident, snap_base_path = ra._pin_snapshot_parent(self.store)
        self.addCleanup(os.close, snap_base_fd)
        snap_name = f"{uid()}.{uuid.uuid4().hex}"
        real_fsync = os.fsync
        fsync_calls = [0]

        def interrupt_once(fd):
            fsync_calls[0] += 1
            if fsync_calls[0] == 1:
                raise KeyboardInterrupt
            return real_fsync(fd)

        with self.assert_no_fd_leak(), patch.object(ra.os, 'fsync', side_effect=interrupt_once):
            with self.assertRaises(KeyboardInterrupt):
                ra._write_snapshot(
                    snap_base_fd, snap_base_ident, snap_name,
                    [('artifact.txt', Path('artifact.txt'), b'bytes')])
        self.assertFalse((snap_base_path / snap_name).exists())

    def _committed_intent(self, op_ids, *, snapshot_dir=None, liveness_file=None):
        """Commit apply_intent directly (a crash after commit, before any effect)."""
        name = snapshot_dir or f"{op_ids['apply_intent']}.{'0' * 32}"
        liveness = liveness_file or f"{self.state['attempt']['attempt_id']}.{op_ids['apply_intent']}.liveness"
        return self.store._apply_intent(
            operation_id=op_ids['apply_intent'],
            expected_revision=self.state['revision'],
            generation=self.state['generation'],
            token=self.state['attempt']['token'],
            data=dict(decision_sha256='b' * 64, review_head='c' * 64,
                      subject_digest=self.state['attempt']['local_subject_digest'],
                      apply_operation_id=op_ids['apply_intent'],
                      record_operation_id=op_ids['record_applied'],
                      snapshot_dir=name,
                      liveness_file=liveness),
            verify=lambda s: True).state

    def test_recover_abandoned_intent_removes_stray_snapshot_without_effect(self):
        from . import review_apply as ra
        self._advance_to_started(exit_code=0)
        op_ids = self._op_ids()
        snap_parent = self.store.root / 'snapshots'
        snap_parent.mkdir(mode=0o700, exist_ok=True)
        stray = snap_parent / f"{op_ids['apply_intent']}.{uuid.uuid4().hex}"
        stray.mkdir(mode=0o700)
        result = ra.recover(self.store, op_ids, review=self.review)
        self.assertEqual(result.outcome, 'abandoned')
        self.assertFalse(stray.exists())
        self.assertEqual(self.store.get().state['state'], 'invocation-started')

    def test_recover_committed_intent_suspends_and_never_reruns_effect(self):
        from . import review_apply as ra
        self._advance_to_started(exit_code=0)
        op_ids = self._op_ids()
        self._committed_intent(op_ids)
        for _ in range(2):
            result = ra.recover(self.store, op_ids, review=self.review)
            self.assertEqual(result.outcome, 'suspended')
        durable = self.store.get().state
        self.assertEqual(durable['state'], 'suspended')
        self.assertTrue(durable['unresolved'])

    def test_recover_applied_attempt_cleans_recorded_snapshot(self):
        from . import review_apply as ra
        self._advance_to_started(exit_code=0)
        op_ids = self._op_ids()
        intent = self._committed_intent(op_ids)
        snap_parent = self.store.root / 'snapshots'
        snap_parent.mkdir(mode=0o700, exist_ok=True)
        recorded = snap_parent / intent['attempt']['apply_intent']['snapshot_dir']
        recorded.mkdir(mode=0o700)
        self.store._record_applied(
            operation_id=op_ids['record_applied'],
            expected_revision=intent['revision'], generation=intent['generation'],
            token=intent['attempt']['token'],
            data={'apply_receipt_sha256': 'd' * 64,
                  'apply_operation_id': op_ids['apply_intent']})
        result = ra.recover(self.store, op_ids, review=self.review)
        self.assertEqual(result.outcome, 'applied')
        self.assertFalse(recorded.exists())

    def test_receipt_serialization_runtime_error_suspends_unresolved_and_replay_never_reruns(self):
        from . import review_apply as ra
        self._advance_to_started(exit_code=0)
        decision = self._eligible_decision()
        op_ids = self._op_ids()
        calls = []
        armed = [True]
        real_digest = ra.jobs.digest

        def fail_after_callback(value):
            if len(calls) == 1 and armed[0]:
                armed[0] = False
                raise RuntimeError('receipt serialization failed')
            return real_digest(value)

        with patch.object(ra.jobs, 'digest', side_effect=fail_after_callback):
            with self.assertRaises(Hold) as ctx:
                apply(
                    self.store, decision, review=self.review,
                    subject_root=self.subject_dir,
                    expected_revision=self.state['revision'],
                    generation=self.state['generation'],
                    verifier=self.apply_verifier,
                    operation_ids=op_ids,
                    effect=_recording_effect(calls, {'applied': True}))
        self.assertEqual(ctx.exception.code, 'invalid_effect_receipt')
        durable = self.store.get().state
        self.assertEqual(durable['state'], 'suspended')
        self.assertTrue(durable['unresolved'])
        replay = apply(
            self.store, decision, review=self.review,
            subject_root=self.subject_dir,
            expected_revision=self.state['revision'],
            generation=self.state['generation'],
            verifier=self.apply_verifier,
            operation_ids=op_ids,
            effect=_recording_effect(calls, {'applied': True}))
        self.assertTrue(replay.reconciled)
        self.assertEqual(replay.job_state['state'], 'suspended')
        self.assertEqual(len(calls), 1)

    def test_receipt_serialization_keyboard_interrupt_suspends_unresolved_and_replay_never_reruns(self):
        from . import review_apply as ra
        self._advance_to_started(exit_code=0)
        decision = self._eligible_decision()
        op_ids = self._op_ids()
        calls = []
        armed = [True]
        real_digest = ra.jobs.digest

        def interrupt_after_callback(value):
            if len(calls) == 1 and armed[0]:
                armed[0] = False
                raise KeyboardInterrupt
            return real_digest(value)

        with patch.object(ra.jobs, 'digest', side_effect=interrupt_after_callback):
            with self.assertRaises(KeyboardInterrupt):
                apply(
                    self.store, decision, review=self.review,
                    subject_root=self.subject_dir,
                    expected_revision=self.state['revision'],
                    generation=self.state['generation'],
                    verifier=self.apply_verifier,
                    operation_ids=op_ids,
                    effect=_recording_effect(calls, {'applied': True}))
        durable = self.store.get().state
        self.assertEqual(durable['state'], 'suspended')
        self.assertTrue(durable['unresolved'])
        replay = apply(
            self.store, decision, review=self.review,
            subject_root=self.subject_dir,
            expected_revision=self.state['revision'],
            generation=self.state['generation'],
            verifier=self.apply_verifier,
            operation_ids=op_ids,
            effect=_recording_effect(calls, {'applied': True}))
        self.assertTrue(replay.reconciled)
        self.assertEqual(replay.job_state['state'], 'suspended')
        self.assertEqual(len(calls), 1)

    def test_recover_live_attempt_returns_live_and_exact_replay_returns_in_progress(self):
        from . import review_apply as ra
        self._advance_to_started(exit_code=0)
        decision = self._eligible_decision()
        op_ids = self._op_ids()
        entered = threading.Event()
        release = threading.Event()
        calls = []
        holder_result = []

        def slow_effect(intent):
            try:
                calls.append(intent)
                entered.set()
                release.wait(timeout=10)
                return {'applied': True}
            finally:
                os.close(intent['snapshot_dir_fd'])

        def run_apply():
            holder_result.append(apply(
                self.store, decision, review=self.review,
                subject_root=self.subject_dir,
                expected_revision=self.state['revision'],
                generation=self.state['generation'],
                verifier=self.apply_verifier,
                operation_ids=op_ids,
                effect=slow_effect))

        t = threading.Thread(target=run_apply, daemon=True)
        t.start()
        self.assertTrue(entered.wait(timeout=5))
        try:
            rec = ra.recover(self.store, op_ids, review=self.review)
            self.assertEqual(rec.outcome, 'live')
            self.assertEqual(self.store.get().state['state'], 'apply-intent')

            replay = apply(
                self.store, decision, review=self.review,
                subject_root=self.subject_dir,
                expected_revision=self.state['revision'],
                generation=self.state['generation'],
                verifier=self.apply_verifier,
                operation_ids=op_ids,
                effect=_recording_effect(calls, {'applied': True}))
            self.assertTrue(replay.reconciled)
            self.assertTrue(replay.in_progress)
            self.assertEqual(replay.job_state['state'], 'apply-intent')
            self.assertEqual(len(calls), 1)
        finally:
            release.set()
            t.join(timeout=5)
        self.assertEqual(len(holder_result), 1)
        self.assertEqual(holder_result[0].job_state['state'], 'applied')
        liveness_name = f"{self.state['attempt']['attempt_id']}.{op_ids['apply_intent']}.liveness"
        self.assertFalse((self.store.root / 'snapshots' / liveness_name).exists())

    def test_recover_crashed_child_process_releases_liveness_and_suspends(self):
        from . import review_apply as ra
        self._advance_to_started(exit_code=0)
        op_ids = self._op_ids()
        intent = self._committed_intent(op_ids)
        snap_parent = self.store.root / 'snapshots'
        snap_parent.mkdir(mode=0o700, exist_ok=True)
        liveness_name = intent['attempt']['apply_intent']['liveness_file']
        liveness_path = snap_parent / liveness_name
        script = (
            "import fcntl, os, sys; "
            "fd = os.open(sys.argv[1], os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600); "
            "fcntl.flock(fd, fcntl.LOCK_EX); "
            "os.write(1, b'locked\\n'); "
            "os._exit(1)"
        )
        proc = subprocess.Popen(
            [sys.executable, '-c', script, str(liveness_path)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        out, err = proc.communicate(timeout=10)
        self.assertEqual(proc.returncode, 1, err.decode())
        self.assertEqual(out.strip(), b'locked')

        rec = ra.recover(self.store, op_ids, review=self.review)
        self.assertEqual(rec.outcome, 'suspended')
        durable = self.store.get().state
        self.assertEqual(durable['state'], 'suspended')
        self.assertTrue(durable['unresolved'])

    def test_recover_missing_liveness_file_with_committed_intent_suspends(self):
        from . import review_apply as ra
        self._advance_to_started(exit_code=0)
        op_ids = self._op_ids()
        self._committed_intent(op_ids)
        rec = ra.recover(self.store, op_ids, review=self.review)
        self.assertEqual(rec.outcome, 'suspended')
        durable = self.store.get().state
        self.assertEqual(durable['state'], 'suspended')
        self.assertTrue(durable['unresolved'])

    def test_recover_refuses_unrelated_review(self):
        from . import review_apply as ra
        self._advance_to_started(exit_code=0)
        op_ids = self._op_ids()
        snap_parent = self.store.root / 'snapshots'
        snap_parent.mkdir(mode=0o700, exist_ok=True)
        stray = snap_parent / f"{op_ids['apply_intent']}.{uuid.uuid4().hex}"
        stray.mkdir(mode=0o700)

        other_reviews_dir = self.root / 'other-bridge' / 'reviews'
        other_reviews_dir.mkdir(parents=True, mode=0o700)
        other_review = SessionReview(
            'other-review-id',
            base=other_reviews_dir,
            provenance_verifier=self.verifier,
        )
        with self.assertRaises(Hold):
            ra.recover(self.store, op_ids, review=other_review)
        self.assertTrue(stray.exists())

    def test_recover_abandoned_serializes_absence_check_and_deletion_with_concurrent_apply(self):
        from . import review_apply as ra
        self._advance_to_started(exit_code=0)
        decision = self._eligible_decision()
        op_ids = self._op_ids()
        snap_parent = self.store.root / 'snapshots'
        snap_parent.mkdir(mode=0o700, exist_ok=True)
        entered_cleanup = threading.Event()
        release_cleanup = threading.Event()
        real_discard = ra._discard_abandoned_snapshots

        def paused_discard(*args, **kwargs):
            entered_cleanup.set()
            release_cleanup.wait(timeout=10)
            return real_discard(*args, **kwargs)

        rec_result = []
        with patch.object(ra, '_discard_abandoned_snapshots', side_effect=paused_discard):
            t = threading.Thread(
                target=lambda: rec_result.append(ra.recover(self.store, op_ids, review=self.review)),
                daemon=True)
            t.start()
            self.assertTrue(entered_cleanup.wait(timeout=5))
            try:
                with self.assertRaises(JobsHold) as jctx:
                    with self.store._locked():
                        pass
                self.assertEqual(str(jctx.exception), 'store_busy')
                checkpoint_hits = []
                calls = []
                with self.assertRaises(Hold) as ctx:
                    apply(
                        self.store, decision, review=self.review,
                        subject_root=self.subject_dir,
                        expected_revision=self.state['revision'],
                        generation=self.state['generation'],
                        verifier=self.apply_verifier,
                        operation_ids=op_ids,
                        effect=_recording_effect(calls, {'applied': True}),
                        checkpoint=lambda phase: checkpoint_hits.append(phase))
                self.assertIn(ctx.exception.code, ('review_busy', 'store_busy'))
                self.assertEqual(checkpoint_hits, [])
                self.assertEqual(calls, [])
            finally:
                release_cleanup.set()
                t.join(timeout=5)
        self.assertEqual(len(rec_result), 1)
        self.assertEqual(rec_result[0].outcome, 'abandoned')

    def test_snapshot_dir_creation_keyboard_interrupt_immediately_after_mkdir_cleans_up(self):
        from . import review_apply as ra
        self._advance_to_started(exit_code=0)
        snap_base_fd, snap_base_ident, snap_base_path = ra._pin_snapshot_parent(self.store)
        self.addCleanup(ra._close_quietly, snap_base_fd)
        snap_name = f"{uid()}.{uuid.uuid4().hex}"
        real_mkdir = ra.os.mkdir

        def interrupt_after_mkdir(path, mode=0o777, *, dir_fd=None):
            real_mkdir(path, mode, dir_fd=dir_fd)
            if path == snap_name and dir_fd == snap_base_fd:
                raise KeyboardInterrupt

        with self.assert_no_fd_leak(), patch.object(ra.os, 'mkdir', side_effect=interrupt_after_mkdir):
            with self.assertRaises(KeyboardInterrupt):
                ra._write_snapshot(
                    snap_base_fd, snap_base_ident, snap_name,
                    [('artifact.txt', Path('artifact.txt'), b'bytes')])
        self.assertFalse((snap_base_path / snap_name).exists())

    def _run_post_intent_interrupt(self, phase, *, expect_effect_calls):
        self._advance_to_started(exit_code=0)
        decision = self._eligible_decision()
        op_ids = self._op_ids()
        calls = []

        def effect(intent):
            try:
                calls.append(intent['apply_operation_id'])
                return {'applied': True}
            finally:
                os.close(intent['snapshot_dir_fd'])

        def cp(p):
            if p == phase:
                raise KeyboardInterrupt

        with self.assert_no_fd_leak(), self.assertRaises(KeyboardInterrupt):
            apply(
                self.store, decision, review=self.review,
                subject_root=self.subject_dir,
                expected_revision=self.state['revision'],
                generation=self.state['generation'],
                operation_ids=op_ids, verifier=self.apply_verifier,
                effect=effect, checkpoint=cp)
        self.assertEqual(len(calls), expect_effect_calls)
        durable = self.store.get().state
        self.assertEqual(durable['state'], 'suspended')
        self.assertTrue(durable['unresolved'])

    def test_interruption_at_handoff_settles_and_closes_dup_fd(self):
        self._run_post_intent_interrupt('before_handoff', expect_effect_calls=0)

    def test_interruption_after_effect_settles(self):
        self._run_post_intent_interrupt('after_effect', expect_effect_calls=1)

    def test_interruption_after_post_hash_settles(self):
        self._run_post_intent_interrupt('after_post_hash', expect_effect_calls=1)

    def test_interruption_before_record_settles(self):
        self._run_post_intent_interrupt('before_record', expect_effect_calls=1)

    def _run_reconciled_cas_winner(self, mode):
        from . import review_apply as ra
        self._advance_to_started(exit_code=0)
        decision = self._eligible_decision()
        op_ids = self._op_ids()
        prior_rev = self.state['revision']
        prior_gen = self.state['generation']

        orig_reconcile = ra._reconcile_from_log
        interleaved = [False]
        winner_liveness = [None]
        winner_snap = [None]
        calls = []

        def winner_effect(intent):
            try:
                calls.append(intent['apply_operation_id'])
                return {'winner': True}
            finally:
                os.close(intent['snapshot_dir_fd'])

        def racing_reconcile(*args, **kwargs):
            res = orig_reconcile(*args, **kwargs)
            if not interleaved[0]:
                interleaved[0] = True
                if mode == 'applied':
                    first = apply(
                        self.store, decision, review=self.review,
                        subject_root=self.subject_dir,
                        expected_revision=prior_rev, generation=prior_gen,
                        operation_ids=op_ids, verifier=self.apply_verifier,
                        effect=winner_effect)
                    self.assertEqual(first.job_state['state'], 'applied')
                else:
                    def winner_cp(p):
                        if p == 'after_intent':
                            raise KeyboardInterrupt
                    if mode == 'crashed':
                        with self.assertRaises(KeyboardInterrupt):
                            apply(
                                self.store, decision, review=self.review,
                                subject_root=self.subject_dir,
                                expected_revision=prior_rev, generation=prior_gen,
                                operation_ids=op_ids, verifier=self.apply_verifier,
                                effect=winner_effect, checkpoint=winner_cp)
                        # Undo suspension back? No: crashed winner leaves apply-intent
                        # without liveness lock! Here winner_cp suspended it; to simulate
                        # an un-settled crash (SIGKILL), commit apply_intent directly
                        # without liveness lock!
                    else:
                        pass
            return res

        if mode == 'applied':
            with patch.object(ra, '_reconcile_from_log', side_effect=racing_reconcile):
                rec = apply(
                    self.store, decision, review=self.review,
                    subject_root=self.subject_dir,
                    expected_revision=prior_rev, generation=prior_gen,
                    operation_ids=op_ids, verifier=self.apply_verifier,
                    effect=winner_effect)
            self.assertTrue(rec.reconciled)
            self.assertEqual(rec.job_state['state'], 'applied')
            self.assertEqual(rec.apply_receipt_sha256, digest({'winner': True}))
            self.assertEqual(len(calls), 1)
            snap_parent = self.store.root / 'snapshots'
            self.assertEqual(list(snap_parent.iterdir()), [])
        else:
            def commit_winner_intent():
                snap_name = f"{op_ids['apply_intent']}.{uuid.uuid4().hex}"
                snap_base_fd, snap_base_ident, snap_base_path = ra._pin_snapshot_parent(self.store)
                try:
                    liveness_name = ra._liveness_name(self.state['attempt']['attempt_id'], op_ids['apply_intent'])
                    if mode == 'live':
                        winner_liveness[0] = ra._acquire_liveness(snap_base_fd, snap_base_ident, liveness_name)
                        self.addCleanup(ra._close_quietly, winner_liveness[0])
                    (snap_base_path / snap_name).mkdir(mode=0o700)
                    winner_snap[0] = snap_base_path / snap_name
                    self.store._apply_intent(
                        operation_id=op_ids['apply_intent'],
                        expected_revision=prior_rev,
                        generation=prior_gen,
                        token=self.state['attempt']['token'],
                        data=dict(
                            decision_sha256=digest(asdict(decision)),
                            review_head=decision.preconditions.review_head,
                            subject_digest=decision.preconditions.subject_digest,
                            apply_operation_id=op_ids['apply_intent'],
                            record_operation_id=op_ids['record_applied'],
                            snapshot_dir=snap_name,
                            liveness_file=liveness_name,
                        ),
                        verify=lambda _: True,
                    )
                finally:
                    ra._close_quietly(snap_base_fd)

            def racing_reconcile_intent(*args, **kwargs):
                res = orig_reconcile(*args, **kwargs)
                if not interleaved[0]:
                    interleaved[0] = True
                    commit_winner_intent()
                return res

            with patch.object(ra, '_reconcile_from_log', side_effect=racing_reconcile_intent):
                rec = apply(
                    self.store, decision, review=self.review,
                    subject_root=self.subject_dir,
                    expected_revision=prior_rev, generation=prior_gen,
                    operation_ids=op_ids, verifier=self.apply_verifier,
                    effect=winner_effect)
            self.assertTrue(rec.reconciled)
            self.assertEqual(calls, [])
            if mode == 'live':
                self.assertTrue(rec.in_progress)
                self.assertEqual(rec.job_state['state'], 'apply-intent')
            else:
                self.assertFalse(rec.in_progress)
                self.assertEqual(rec.job_state['state'], 'suspended')
                self.assertTrue(rec.job_state['unresolved'])
                self.assertTrue(winner_snap[0].exists())

    def test_reconciled_cas_live_winner(self):
        self._run_reconciled_cas_winner('live')

    def test_reconciled_cas_crashed_winner(self):
        self._run_reconciled_cas_winner('crashed')

    def test_reconciled_cas_applied_winner(self):
        self._run_reconciled_cas_winner('applied')

    def test_second_valid_bridge_with_same_review_id_and_stage_uuid_holds(self):
        from . import review_apply as ra
        self._advance_to_started(exit_code=0)
        decision = self._eligible_decision()
        op_ids = self._op_ids()

        import json
        from . import review_jobs as jobs
        # Build a second valid Bridge root with the same review_id and stage UUID.
        bridge2_root = self.root / 'bridge2'
        bridge2_root.mkdir(mode=0o700)
        plan1 = json.loads((self.bridge_root / 'intent.json').read_text())
        b2_info = os.lstat(bridge2_root)
        plan2 = dict(plan1)
        plan2['roots'] = [
            [str(bridge2_root), b2_info.st_dev, b2_info.st_ino],
            plan1['roots'][1],
            plan1['roots'][2],
        ]
        plan2_bytes = jobs._bytes(plan2)
        (bridge2_root / 'intent.json').write_bytes(plan2_bytes)
        os.chmod(bridge2_root / 'intent.json', 0o400)
        shutil.copytree(self.bridge_root / 'reviews', bridge2_root / 'reviews')
        os.chmod(bridge2_root / 'reviews', 0o700)
        review2 = SessionReview(
            self.review.review_id,
            base=bridge2_root / 'reviews',
            provenance_verifier=self.verifier,
        )
        review2.intake_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        shutil.copy2(self.review.intake_path, review2.intake_path)

        with self.assertRaisesRegex(Hold, '^missing_staging_binding$'):
            apply(
                self.store, decision, review=review2,
                subject_root=self.subject_dir,
                expected_revision=self.state['revision'],
                generation=self.state['generation'],
                operation_ids=op_ids, verifier=self.apply_verifier,
                effect=lambda _: {'applied': True})
        with self.assertRaisesRegex(Hold, '^missing_staging_binding$'):
            ra.recover(self.store, op_ids, review=review2)

    def test_path_swap_during_review_replay_uses_pinned_bytes(self):
        from . import review_apply as ra
        self._advance_to_started(exit_code=0)
        decision = self._eligible_decision()
        op_ids = self._op_ids()

        orig_verify = ra._verify_review
        replay_saw_file_bytes = []

        def swapping_verify(review, admission, job, required_receipt_ref, *, file_bytes=None):
            replay_saw_file_bytes.append(file_bytes is not None)
            # Remove the live subject file right as review replay begins;
            # replay must still succeed using the pinned descriptor-read bytes.
            self.file.unlink()
            return orig_verify(review, admission, job, required_receipt_ref, file_bytes=file_bytes)

        with patch.object(ra, '_verify_review', side_effect=swapping_verify):
            # Final _read_pinned_bytes after review replay catches the missing file,
            # while _verify_review itself succeeded without touching the pathname.
            with self.assertRaisesRegex(Hold, '^missing_subject_file$'):
                apply(
                    self.store, decision, review=self.review,
                    subject_root=self.subject_dir,
                    expected_revision=self.state['revision'],
                    generation=self.state['generation'],
                    operation_ids=op_ids, verifier=self.apply_verifier,
                    effect=lambda _: {'applied': True})
        self.assertEqual(replay_saw_file_bytes, [True])

    def test_write_snapshot_close_failure_closes_all_ancestors_and_preserves_error(self):
        from . import review_apply as ra
        snap_base_fd, snap_base_ident, snap_base_path = ra._pin_snapshot_parent(self.store)
        self.addCleanup(ra._close_quietly, snap_base_fd)

        orig_open = ra.os.open
        orig_close = ra.os.close
        tracked_dir_fds = []

        def tracking_open(path, flags, mode=0o777, *, dir_fd=None):
            fd = orig_open(path, flags, mode, dir_fd=dir_fd)
            if path in ('a', 'b', 'c') and dir_fd is not None:
                tracked_dir_fds.append(fd)
            return fd

        # Case 1: body succeeds, first ancestor close fails -> remaining ancestors still close & OSError raised.
        snap_name1 = f"{uid()}.{uuid.uuid4().hex}"
        failed_once = [False]
        closed_fds = []

        def failing_first_close(fd):
            closed_fds.append(fd)
            if fd in tracked_dir_fds and not failed_once[0]:
                failed_once[0] = True
                raise OSError('close boom')
            return orig_close(fd)

        with patch.object(ra.os, 'open', side_effect=tracking_open), \
                patch.object(ra.os, 'close', side_effect=failing_first_close):
            with self.assertRaisesRegex(OSError, 'close boom'):
                ra._write_snapshot(
                    snap_base_fd, snap_base_ident, snap_name1,
                    [('a/b/c/file.txt', Path('a/b/c/file.txt'), b'bytes')])
        for fd in tracked_dir_fds:
            ra._close_quietly(fd)
        self.assertGreaterEqual(len(tracked_dir_fds), 3)
        for fd in tracked_dir_fds:
            self.assertIn(fd, closed_fds)
        self.assertFalse((snap_base_path / snap_name1).exists())

        # Case 2: body raises Hold('unsafe_storage') AND close fails -> all ancestors close & original error preserved.
        tracked_dir_fds.clear()
        closed_fds.clear()
        snap_name2 = f"{uid()}.{uuid.uuid4().hex}"

        def failing_all_dir_closes(fd):
            closed_fds.append(fd)
            if fd in tracked_dir_fds:
                raise OSError('close boom')
            return orig_close(fd)

        with patch.object(ra.os, 'open', side_effect=tracking_open), \
                patch.object(ra.os, 'close', side_effect=failing_all_dir_closes), \
                patch.object(ra.os, 'fsync', side_effect=Hold('unsafe_storage')):
            with self.assertRaisesRegex(Hold, '^unsafe_storage$'):
                ra._write_snapshot(
                    snap_base_fd, snap_base_ident, snap_name2,
                    [('a/b/c/file.txt', Path('a/b/c/file.txt'), b'bytes')])
        for fd in tracked_dir_fds:
            ra._close_quietly(fd)
        for fd in tracked_dir_fds:
            self.assertIn(fd, closed_fds)
        self.assertFalse((snap_base_path / snap_name2).exists())

    def test_verifier_receives_validated_tip_under_existing_fence(self):
        self._advance_to_started(exit_code=0)
        decision = self._eligible_decision()
        op_ids = self._op_ids()
        seen_tips = []

        def tip_verifier(review, dec, state, *, tip=None):
            seen_tips.append(tip)
            return (
                isinstance(tip, dict)
                and tip.get('record_hash') == dec.preconditions.review_head
                and tip.get('record_kind') == 'resolution'
            )

        calls = []
        def effect(intent):
            try:
                calls.append(intent['apply_operation_id'])
                return {'applied': True}
            finally:
                os.close(intent['snapshot_dir_fd'])

        rec = apply(
            self.store, decision, review=self.review,
            subject_root=self.subject_dir,
            expected_revision=self.state['revision'],
            generation=self.state['generation'],
            operation_ids=op_ids, verifier=tip_verifier, effect=effect)
        self.assertEqual(rec.job_state['state'], 'applied')
        self.assertEqual(len(seen_tips), 1)
        self.assertEqual(seen_tips[0]['record_hash'], decision.preconditions.review_head)
        self.assertEqual(len(calls), 1)

    def test_r1_interrupt_after_settled_on_record_failure_then_recover(self):
        from .review_apply import recover
        self._advance_to_started(exit_code=0)
        decision = self._eligible_decision()
        op_ids = self._op_ids()
        calls = []

        def cp(phase):
            if phase == 'after_settled':
                raise KeyboardInterrupt

        with patch.object(self.store, '_record_applied', side_effect=JobsHold('store_busy')):
            with self.assert_no_fd_leak(), self.assertRaises(KeyboardInterrupt):
                apply(
                    self.store, decision, review=self.review,
                    subject_root=self.subject_dir,
                    expected_revision=self.state['revision'],
                    generation=self.state['generation'],
                    operation_ids=op_ids, verifier=self.apply_verifier,
                    effect=_recording_effect(calls), checkpoint=cp,
                    settle_timeout=0.05)
        self.assertEqual(len(calls), 1)
        # R16 item 4: the seam runs only after settlement, so the interrupt finds the attempt
        # already confirmed suspended. recover() stays idempotent on that state.
        durable = self.store.get().state
        self.assertEqual(durable['state'], 'suspended')
        self.assertTrue(durable['unresolved'])

        rec = recover(self.store, op_ids, review=self.review)
        self.assertEqual(rec.outcome, 'suspended')
        self.assertEqual(rec.job_state['state'], 'suspended')
        self.assertTrue(rec.job_state['unresolved'])
        self.assertEqual(len(calls), 1)

    def test_r1_interrupt_after_settled_on_record_success_then_recover(self):
        from .review_apply import recover
        self._advance_to_started(exit_code=0)
        decision = self._eligible_decision()
        op_ids = self._op_ids()
        calls = []

        def cp(phase):
            if phase == 'after_settled':
                raise KeyboardInterrupt

        with self.assert_no_fd_leak(), self.assertRaises(KeyboardInterrupt):
            apply(
                self.store, decision, review=self.review,
                subject_root=self.subject_dir,
                expected_revision=self.state['revision'],
                generation=self.state['generation'],
                operation_ids=op_ids, verifier=self.apply_verifier,
                effect=_recording_effect(calls), checkpoint=cp)
        self.assertEqual(len(calls), 1)
        self.assertEqual(self.store.get().state['state'], 'applied')
        snap_dirs = [p for p in (self.store.root / 'snapshots').iterdir() if p.is_dir()]
        self.assertEqual(len(snap_dirs), 1)

        rec = recover(self.store, op_ids, review=self.review)
        self.assertEqual(rec.outcome, 'applied')
        self.assertEqual(rec.job_state['state'], 'applied')
        snap_dirs_after = [p for p in (self.store.root / 'snapshots').iterdir() if p.is_dir()]
        self.assertEqual(snap_dirs_after, [])
        self.assertEqual(len(calls), 1)

    def test_r1_competing_fence_after_callback_raises_settlement_pending_then_recover(self):
        from .review_apply import recover
        self._advance_to_started(exit_code=0)
        decision = self._eligible_decision()
        op_ids = self._op_ids()
        calls = []
        held_fence = [None]

        def effect(intent):
            try:
                calls.append(intent['apply_operation_id'])
                fd = os.open(self.store.root / 'fence', os.O_RDWR | os.O_NOFOLLOW)
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                held_fence[0] = fd
                return {'applied': True}
            finally:
                os.close(intent['snapshot_dir_fd'])

        try:
            started = time.monotonic()
            with self.assertRaisesRegex(Hold, '^settlement_pending$'):
                apply(
                    self.store, decision, review=self.review,
                    subject_root=self.subject_dir,
                    expected_revision=self.state['revision'],
                    generation=self.state['generation'],
                    operation_ids=op_ids, verifier=self.apply_verifier,
                    effect=effect, settle_timeout=0.1)
            self.assertGreaterEqual(time.monotonic() - started, 0.1)
        finally:
            if held_fence[0] is not None:
                os.close(held_fence[0])
                held_fence[0] = None

        self.assertEqual(len(calls), 1)
        durable = self.store.get().state
        self.assertEqual(durable['state'], 'apply-intent')
        self.assertFalse(durable['unresolved'])

        rec = recover(self.store, op_ids, review=self.review)
        self.assertEqual(rec.outcome, 'suspended')
        self.assertEqual(rec.job_state['state'], 'suspended')
        self.assertTrue(rec.job_state['unresolved'])
        self.assertEqual(len(calls), 1)

    def test_r1_interrupt_after_clearing_intent_attempted_then_recover(self):
        from .review_apply import recover
        self._advance_to_started(exit_code=0)
        decision = self._eligible_decision()
        op_ids = self._op_ids()
        calls = []

        def cp(phase):
            if phase == 'after_intent_attempted_cleared':
                raise KeyboardInterrupt

        with self.assert_no_fd_leak(), self.assertRaises(KeyboardInterrupt):
            apply(
                self.store, decision, review=self.review,
                subject_root=self.subject_dir,
                expected_revision=self.state['revision'],
                generation=self.state['generation'],
                operation_ids=op_ids, verifier=self.apply_verifier,
                effect=_recording_effect(calls), checkpoint=cp)
        self.assertEqual(len(calls), 0)
        # R16 item 4: intent ownership precedes the seam, so the interrupt settles in-process.
        durable = self.store.get().state
        self.assertEqual(durable['state'], 'suspended')
        self.assertTrue(durable['unresolved'])

        rec = recover(self.store, op_ids, review=self.review)
        self.assertEqual(rec.outcome, 'suspended')
        self.assertEqual(rec.job_state['state'], 'suspended')
        self.assertTrue(rec.job_state['unresolved'])
        self.assertEqual(len(calls), 0)

    def test_recover_interrupted_record_applied_transaction_via_os_exit(self):
        from .review_apply import recover
        self._advance_to_started(exit_code=0)
        decision = self._eligible_decision()
        op_ids = self._op_ids()

        pid = os.fork()
        if pid == 0:
            try:
                commits = [0]
                def fault_on_record_commit(point):
                    if point == 'before_commit':
                        commits[0] += 1
                        if commits[0] == 2:
                            os._exit(42)
                self.store.fault = fault_on_record_commit
                apply(
                    self.store, decision, review=self.review,
                    subject_root=self.subject_dir,
                    expected_revision=self.state['revision'],
                    generation=self.state['generation'],
                    operation_ids=op_ids, verifier=self.apply_verifier,
                    effect=_recording_effect([]))
            except BaseException:
                os._exit(99)
            os._exit(0)

        _, status = os.waitpid(pid, 0)
        self.assertTrue(os.WIFEXITED(status) and os.WEXITSTATUS(status) == 42)
        self.assertTrue((self.store.root / 'store.sqlite-journal').exists())
        with self.assertRaisesRegex(JobsHold, '^unfinished_storage_transaction$'):
            self.store.get()

        rec = recover(self.store, op_ids, review=self.review)
        self.assertEqual(rec.outcome, 'suspended')
        self.assertEqual(rec.job_state['state'], 'suspended')
        self.assertTrue(rec.job_state['unresolved'])
        self.assertFalse((self.store.root / 'store.sqlite-journal').exists())

    def test_recover_corrupt_hot_journal_store_holds_store_corrupt(self):
        from .review_apply import recover
        self._advance_to_started(exit_code=0)
        decision = self._eligible_decision()
        op_ids = self._op_ids()

        def cp(phase):
            if phase == 'after_intent':
                raise KeyboardInterrupt

        with self.assertRaises(KeyboardInterrupt):
            apply(
                self.store, decision, review=self.review,
                subject_root=self.subject_dir,
                expected_revision=self.state['revision'],
                generation=self.state['generation'],
                operation_ids=op_ids, verifier=self.apply_verifier,
                effect=_recording_effect([]), checkpoint=cp)
        (self.store.root / 'store.sqlite-journal').write_bytes(b'corrupt-journal-bytes')
        os.chmod(self.store.root / 'store.sqlite-journal', 0o600)
        with self.assertRaisesRegex(Hold, '^store_corrupt$'):
            recover(self.store, op_ids, review=self.review)

    def test_post_commit_fsync_failure_settles_pending_and_keeps_snapshot(self):
        self._advance_to_started(exit_code=0)
        decision = self._eligible_decision()
        op_ids = self._op_ids()
        calls = []
        arm_fsync_fail = [False]
        real_fsync = os.fsync

        def cp(phase):
            if phase == 'before_record':
                arm_fsync_fail[0] = True

        def failing_fsync(fd):
            if arm_fsync_fail[0]:
                raise OSError('injected post-commit fsync failure')
            return real_fsync(fd)

        with patch('os.fsync', side_effect=failing_fsync):
            with self.assertRaisesRegex(Hold, '^settlement_pending$'):
                apply(
                    self.store, decision, review=self.review,
                    subject_root=self.subject_dir,
                    expected_revision=self.state['revision'],
                    generation=self.state['generation'],
                    operation_ids=op_ids, verifier=self.apply_verifier,
                    effect=_recording_effect(calls), checkpoint=cp,
                    settle_timeout=0.05)
        self.assertEqual(len(calls), 1)
        snap_dirs = [p for p in (self.store.root / 'snapshots').iterdir() if p.is_dir()]
        self.assertEqual(len(snap_dirs), 1)

    def test_superseded_bridge_rejected_by_recover_and_exact_replay(self):
        from .review_apply import recover
        # Reclaim: the lease expires, recovery moves the attempt to a new token, and a
        # second Bridge stages that attempt. The first Bridge keeps a genuine historical stage.
        self.store.clock = lambda: 200
        self._change('recover', {'lease_seconds': 60})

        bridge2_root = self.root / 'bridge2'
        bridge2_root.mkdir(mode=0o700)
        bridge2 = Bridge(
            bridge2_root, self.snapshot_store,
            worker_workspace=self.repo, qualified_local=True)
        stage2 = bridge2.stage(
            self.store,
            expected_revision=self.state['revision'],
            token=self.state['attempt']['token'],
            generation=self.state['generation'],
            operation_id=uid(),
            repo=self.repo,
            request=self.request,
            editor_binding=self.binding,
            config_digest=self.admission.config_digest,
            tier='full',
            completion_claim='worker accepts',
        )
        self.state = stage2.job_state
        review2 = SessionReview(
            self.state['review_id'],
            base=bridge2_root / 'reviews',
            provenance_verifier=self.verifier,
        )
        snap2 = review2.snapshots()[-1]
        subject_dir2 = Path(snap2['evidence_manifest']['materialization'])

        self._change('intent', {'intent_sha256': '8' * 64})
        self._change('authorize')
        self._change('record_start', {'receipt_sha256': '9' * 64})
        self._change('record_exit', dict(
            dispatch_operation_id=uid(),
            invocation_sha256='8' * 64,
            start_receipt_sha256='9' * 64,
            child_exit_sha256='a' * 64,
            exit_code=0,
        ))
        evidence = [{'status': 'pass', 'snapshot_digest': snap2['subject_digest'],
                     'receipt_ref': 'fixture-check'}]
        payload = verdict_payload('accept', [], [], list(self.admission.criteria), evidence)
        editor = {'identity': self.admission.editor_identity,
                  'invocation_ref': '00000000-0000-4000-8000-000000000003'}
        editor['invocation_receipt'] = editor_receipt(
            review2.review_id, review2.rows[0], snap2, editor, payload,
            key=self.key, review_head=review2.rows[-1]['record_hash'])
        self.assertTrue(review2.ingest_verdict(
            snapshot_digest=snap2['subject_digest'], editor=editor, **payload)['ok'])
        self.assertEqual(review2.resolve()['outcome'], 'COMPLETE')
        job2 = Job(1, self.admission.digest, snap2['subject_digest'], review2.review_id)
        obs2 = Observation(
            1, self.admission.task_id, self.admission.dispatch_uuid,
            self.admission.prompt_sha256, self.admission.digest,
            self.state['generation'], 'review_pending',
            self.admission.editor_identity, self.admission.editor_binding_digest,
            self.admission.config_digest)
        decision2 = assess(self.admission, job2, obs2, review2)
        self.assertEqual(decision2.status, Status.ELIGIBLE)

        op_ids2 = self._op_ids()
        prior_rev = self.state['revision']
        prior_gen = self.state['generation']

        def cp(phase):
            if phase == 'after_intent':
                raise KeyboardInterrupt

        with self.assertRaises(KeyboardInterrupt):
            apply(
                self.store, decision2, review=review2,
                subject_root=subject_dir2,
                expected_revision=prior_rev,
                generation=prior_gen,
                operation_ids=op_ids2, verifier=self.apply_verifier,
                effect=_recording_effect([]), checkpoint=cp)

        # The superseded first Bridge (self.review) must hold on recovery and on exact replay.
        with self.assertRaisesRegex(Hold, '^missing_staging_binding$'):
            recover(self.store, op_ids2, review=self.review)
        with self.assertRaisesRegex(Hold, '^missing_staging_binding$'):
            apply(
                self.store, decision2, review=self.review,
                subject_root=subject_dir2,
                expected_revision=prior_rev,
                generation=prior_gen,
                operation_ids=op_ids2, verifier=self.apply_verifier,
                effect=_recording_effect([]))
        rec = recover(self.store, op_ids2, review=review2)
        self.assertEqual(rec.outcome, 'suspended')

    def test_contradictory_settlement_cannot_suspend_live_winner(self):
        # Gate-3 B4: a caller whose durable view is unreadable must not suspend a live
        # winner using only (revision, generation, token). Settlement is bound to the
        # committed intent request (apply id, record id, snapshot dir) under the job fence.
        self._advance_to_started(exit_code=0)
        decision = self._eligible_decision()
        winner_ids = self._op_ids()
        contradictory_ids = {
            'apply_intent': winner_ids['apply_intent'],
            'record_applied': uid(),
        }
        observed = {}

        def winner_effect(intent):
            try:
                with self.store._locked() as (db, _):
                    s, operations, _, _, _ = self.store._read_full(db)
                snap_name = operations[winner_ids['apply_intent']]['data']['snapshot_dir']
                fd, ident, _ = review_apply._pin_snapshot_parent(self.store)
                try:
                    with patch.object(review_apply, '_durable_view', return_value=None):
                        try:
                            review_apply._settle_failed_intent(
                                self.store, contradictory_ids,
                                s['revision'] - 1, s['generation'], s['attempt']['token'],
                                fd, ident, snap_name, False)
                            observed['error'] = None
                        except Hold as exc:
                            observed['error'] = exc.code
                finally:
                    os.close(fd)
                observed['state'] = self.store.get().state['state']
                observed['unresolved'] = self.store.get().state['unresolved']
            finally:
                os.close(intent['snapshot_dir_fd'])
            return {'winner': True}

        try:
            rec = apply(
                self.store, decision, review=self.review,
                subject_root=self.subject_dir,
                expected_revision=self.state['revision'],
                generation=self.state['generation'],
                operation_ids=winner_ids, verifier=self.apply_verifier,
                effect=winner_effect)
        except Hold:
            rec = None
        self.assertEqual(observed.get('error'), 'contradictory_operation')
        self.assertEqual(observed.get('state'), 'apply-intent')
        self.assertFalse(observed.get('unresolved'))
        self.assertIsNotNone(rec)
        self.assertEqual(rec.job_state['state'], 'applied')

    def test_effect_failure_traceback_is_sanitized(self):
        secret = 'SYNTHETIC_SECRET_VALUE_987654321'
        self._advance_to_started(exit_code=0)
        decision = self._eligible_decision()

        def failing_effect(intent):
            try:
                raise RuntimeError(f'callback error with {secret}')
            finally:
                os.close(intent['snapshot_dir_fd'])

        with self.assertRaises(Hold) as ctx:
            apply(
                self.store, decision, review=self.review,
                subject_root=self.subject_dir,
                expected_revision=self.state['revision'],
                generation=self.state['generation'],
                operation_ids=self._op_ids(), verifier=self.apply_verifier,
                effect=failing_effect)
        self.assertEqual(ctx.exception.code, 'effect_failed')
        self.assertNotIn(secret, ''.join(traceback.format_exception(ctx.exception)))

    def test_receipt_serialization_exception_is_sanitized_from_traceback(self):
        secret = 'SYNTHETIC_SECRET_VALUE_123456789'
        self._advance_to_started(exit_code=0)
        decision = self._eligible_decision()
        real_digest = jobs.digest

        def digest_that_leaks(value):
            if isinstance(value, dict) and 'bad' in value:
                raise ValueError(f'receipt not serializable: {secret}')
            return real_digest(value)

        def bad_receipt_effect(intent):
            try:
                return {'bad': True}
            finally:
                os.close(intent['snapshot_dir_fd'])

        with patch.object(jobs, 'digest', side_effect=digest_that_leaks):
            with self.assertRaises(Hold) as ctx:
                apply(
                    self.store, decision, review=self.review,
                    subject_root=self.subject_dir,
                    expected_revision=self.state['revision'],
                    generation=self.state['generation'],
                    operation_ids=self._op_ids(), verifier=self.apply_verifier,
                    effect=bad_receipt_effect)
        self.assertEqual(ctx.exception.code, 'invalid_effect_receipt')
        self.assertNotIn(secret, ''.join(traceback.format_exception(ctx.exception)))

    @contextmanager
    def _sync_fault(self, sync_fault):
        """Fail fsync of the job DB file and its directory while sync_fault[0] is set."""
        real_fsync = os.fsync
        targets = {str(self.store.root / 'store.sqlite'), str(self.store.root)}

        def failing_fsync(fd):
            if sync_fault[0] and os.readlink(f'/proc/self/fd/{fd}') in targets:
                raise OSError(errno.EIO, 'injected sync fault')
            return real_fsync(fd)

        with patch('os.fsync', side_effect=failing_fsync):
            yield

    def _applied_with_unconfirmed_sync(self, sync_fault, decision, op_ids, calls):
        """record_applied commits, then the post-commit sync fails: applied but unconfirmed."""
        def arm(phase):
            if phase == 'before_record':
                sync_fault[0] = True

        with self._sync_fault(sync_fault):
            # The persistent post-commit sync fault outlives the settle budget: the record is
            # committed but unconfirmed, so settlement is pending (R3), never success.
            with self.assertRaisesRegex(Hold, '^settlement_pending$'):
                apply(
                    self.store, decision, review=self.review,
                    subject_root=self.subject_dir,
                    expected_revision=self.state['revision'],
                    generation=self.state['generation'],
                    operation_ids=op_ids, verifier=self.apply_verifier,
                    effect=_recording_effect(calls), checkpoint=arm, settle_timeout=0.05)
        self.assertEqual(self.store.get().state['state'], 'applied')
        recorded = self.store.get().state['attempt']['apply_intent']['snapshot_dir']
        self.assertEqual(len(calls), 1)
        return self.store.root / 'snapshots' / recorded

    def test_r13_competing_holder_released_within_settle_timeout_settles_applied(self):
        self._advance_to_started(exit_code=0)
        decision = self._eligible_decision()
        op_ids = self._op_ids()
        calls = []

        def effect(intent):
            try:
                calls.append(intent['apply_operation_id'])
                fd = os.open(self.store.root / 'fence', os.O_RDWR | os.O_NOFOLLOW)
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                threading.Timer(0.2, os.close, args=(fd,)).start()
                return {'applied': True}
            finally:
                os.close(intent['snapshot_dir_fd'])

        receipt = apply(
            self.store, decision, review=self.review,
            subject_root=self.subject_dir,
            expected_revision=self.state['revision'],
            generation=self.state['generation'],
            operation_ids=op_ids, verifier=self.apply_verifier,
            effect=effect, settle_timeout=5)
        self.assertEqual(receipt.job_state['state'], 'applied')
        self.assertFalse(receipt.reconciled)
        self.assertEqual(len(calls), 1)
        self.assertEqual(self.store.get().state['state'], 'applied')
        self.assertEqual(list((self.store.root / 'snapshots').iterdir()), [])

    def test_r13_interrupt_in_outer_cleanup_after_record_contention_leaves_attempt_crashed(self):
        from .review_apply import recover
        self._advance_to_started(exit_code=0)
        decision = self._eligible_decision()
        op_ids = self._op_ids()
        calls = []
        held_fence = [None]
        callback_done = [False]
        real_close_snap_fds = review_apply._close_snap_fds

        def effect(intent):
            try:
                calls.append(intent['apply_operation_id'])
                fd = os.open(self.store.root / 'fence', os.O_RDWR | os.O_NOFOLLOW)
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                held_fence[0] = fd
                return {'applied': True}
            finally:
                callback_done[0] = True
                os.close(intent['snapshot_dir_fd'])

        def interrupt_outer_cleanup(snap_holder):
            # After the callback only the outermost guard closes snapshot descriptors.
            if callback_done[0]:
                raise KeyboardInterrupt
            return real_close_snap_fds(snap_holder)

        try:
            with patch.object(review_apply, '_close_snap_fds', side_effect=interrupt_outer_cleanup):
                with self.assertRaises(KeyboardInterrupt):
                    apply(
                        self.store, decision, review=self.review,
                        subject_root=self.subject_dir,
                        expected_revision=self.state['revision'],
                        generation=self.state['generation'],
                        operation_ids=op_ids, verifier=self.apply_verifier,
                        effect=effect, settle_timeout=0.05)
        finally:
            if held_fence[0] is not None:
                os.close(held_fence[0])
                held_fence[0] = None
        self.assertEqual(len(calls), 1)
        self.assertEqual(self.store.get().state['state'], 'apply-intent')
        rec = recover(self.store, op_ids, review=self.review)
        self.assertEqual(rec.outcome, 'suspended')
        self.assertTrue(rec.job_state['unresolved'])
        self.assertEqual(len(calls), 1)

    def test_r13_callback_keyboard_interrupt_is_reraised_fresh_and_sanitized(self):
        secret = 'SYNTHETIC_SECRET_VALUE_555000111'
        self._advance_to_started(exit_code=0)
        decision = self._eligible_decision()
        calls = []

        def interrupting_effect(intent):
            try:
                calls.append(intent['apply_operation_id'])
                raise KeyboardInterrupt(f'callback interrupted with {secret}')
            finally:
                os.close(intent['snapshot_dir_fd'])

        with self.assertRaises(KeyboardInterrupt) as ctx:
            apply(
                self.store, decision, review=self.review,
                subject_root=self.subject_dir,
                expected_revision=self.state['revision'],
                generation=self.state['generation'],
                operation_ids=self._op_ids(), verifier=self.apply_verifier,
                effect=interrupting_effect)
        self.assertIs(type(ctx.exception), KeyboardInterrupt)
        self.assertEqual(ctx.exception.args, ())
        self.assertIsNone(ctx.exception.__cause__)
        self.assertNotIn(secret, ''.join(traceback.format_exception(ctx.exception)))
        self.assertEqual(len(calls), 1)
        durable = self.store.get().state
        self.assertEqual(durable['state'], 'suspended')
        self.assertTrue(durable['unresolved'])

    def test_r13_exact_replay_under_sync_fault_holds_durability_unconfirmed_and_keeps_snapshot(self):
        self._advance_to_started(exit_code=0)
        decision = self._eligible_decision()
        op_ids = self._op_ids()
        calls, sync_fault = [], [False]
        snap = self._applied_with_unconfirmed_sync(sync_fault, decision, op_ids, calls)
        with self._sync_fault(sync_fault):
            with self.assertRaisesRegex(Hold, '^durability_unconfirmed$'):
                apply(
                    self.store, decision, review=self.review,
                    subject_root=self.subject_dir,
                    expected_revision=self.state['revision'],
                    generation=self.state['generation'],
                    operation_ids=op_ids, verifier=self.apply_verifier,
                    effect=_recording_effect(calls))
        self.assertTrue(snap.is_dir())
        sync_fault[0] = False
        replay = apply(
            self.store, decision, review=self.review,
            subject_root=self.subject_dir,
            expected_revision=self.state['revision'],
            generation=self.state['generation'],
            operation_ids=op_ids, verifier=self.apply_verifier,
            effect=_recording_effect(calls))
        self.assertTrue(replay.reconciled)
        self.assertEqual(replay.job_state['state'], 'applied')
        self.assertFalse(snap.exists())
        self.assertEqual(len(calls), 1)

    def test_r13_recover_applied_under_sync_fault_holds_durability_unconfirmed_and_keeps_snapshot(self):
        from . import review_apply as ra
        self._advance_to_started(exit_code=0)
        decision = self._eligible_decision()
        op_ids = self._op_ids()
        calls, sync_fault = [], [False]
        snap = self._applied_with_unconfirmed_sync(sync_fault, decision, op_ids, calls)
        with self._sync_fault(sync_fault):
            with self.assertRaisesRegex(Hold, '^durability_unconfirmed$'):
                ra.recover(self.store, op_ids, review=self.review)
        self.assertTrue(snap.is_dir())
        sync_fault[0] = False
        result = ra.recover(self.store, op_ids, review=self.review)
        self.assertEqual(result.outcome, 'applied')
        self.assertFalse(snap.exists())
        self.assertEqual(len(calls), 1)

    def test_r13_suspension_readback_under_sync_fault_holds_durability_unconfirmed_and_keeps_snapshot(self):
        from . import review_apply as ra
        self._advance_to_started(exit_code=0)
        decision = self._eligible_decision()
        op_ids = self._op_ids()
        calls, sync_fault = [], [False]

        def interrupt_after_intent(phase):
            if phase == 'after_intent_attempted_cleared':
                raise KeyboardInterrupt

        with self.assertRaises(KeyboardInterrupt):
            apply(
                self.store, decision, review=self.review,
                subject_root=self.subject_dir,
                expected_revision=self.state['revision'],
                generation=self.state['generation'],
                operation_ids=op_ids, verifier=self.apply_verifier,
                effect=_recording_effect(calls), checkpoint=interrupt_after_intent)
        self.assertEqual(calls, [])
        # R16 item 4: the interrupt settles in-process; the sync-fault readback below then runs
        # against the confirmed suspension, and the snapshot is still kept.
        durable = self.store.get().state
        self.assertEqual(durable['state'], 'suspended')
        self.assertTrue(durable['unresolved'])
        snap = self.store.root / 'snapshots' / durable['attempt']['apply_intent']['snapshot_dir']
        self.assertTrue(snap.is_dir())
        sync_fault[0] = True
        with self._sync_fault(sync_fault):
            with self.assertRaisesRegex(Hold, '^durability_unconfirmed$'):
                ra.recover(self.store, op_ids, review=self.review)
        self.assertTrue(snap.is_dir())
        sync_fault[0] = False
        result = ra.recover(self.store, op_ids, review=self.review)
        self.assertEqual(result.outcome, 'suspended')
        self.assertTrue(result.job_state['unresolved'])
        self.assertTrue(snap.is_dir())
        self.assertEqual(calls, [])

    def test_r13_record_failure_waits_for_fence_before_settling(self):
        """A failed record_applied under fence contention settles only after the fence frees."""
        self._advance_to_started(exit_code=0)
        decision = self._eligible_decision()
        op_ids = self._op_ids()
        calls = []

        def failing_record(**kwargs):
            fd = os.open(self.store.root / 'fence', os.O_RDWR | os.O_NOFOLLOW)
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            threading.Timer(0.5, os.close, args=(fd,)).start()
            raise RuntimeError('injected record failure')

        with patch.object(self.store, '_record_applied', side_effect=failing_record):
            with self.assertRaisesRegex(Hold, '^storage_or_contract_failure$'):
                apply(
                    self.store, decision, review=self.review,
                    subject_root=self.subject_dir,
                    expected_revision=self.state['revision'],
                    generation=self.state['generation'],
                    operation_ids=op_ids, verifier=self.apply_verifier,
                    effect=_recording_effect(calls), settle_timeout=5)
        self.assertEqual(len(calls), 1)
        durable = self.store.get().state
        self.assertEqual(durable['state'], 'suspended')
        self.assertTrue(durable['unresolved'])
        self.assertEqual(len(list((self.store.root / 'snapshots').iterdir())), 1)

    def test_r13_record_applied_exact_replay_under_sync_fault_holds_durability_unconfirmed(self):
        """The store's exact-replay branch returns a completion only after a durable sync."""
        self._advance_to_started(exit_code=0)
        decision = self._eligible_decision()
        op_ids = self._op_ids()
        calls, sync_fault = [], [False]
        expected_revision = self.state['revision']
        generation = self.state['generation']
        self._applied_with_unconfirmed_sync(sync_fault, decision, op_ids, calls)
        durable = self.store.get().state
        self.assertEqual(durable['state'], 'applied')
        replay = dict(
            operation_id=op_ids['record_applied'],
            expected_revision=expected_revision + 1,
            generation=generation,
            token=durable['attempt']['token'],
            data={
                'apply_receipt_sha256': durable['attempt']['apply_receipt_sha256'],
                'apply_operation_id': op_ids['apply_intent'],
            },
        )
        with self._sync_fault(sync_fault):
            with self.assertRaisesRegex(JobsHold, '^durability_unconfirmed$'):
                self.store._record_applied(**replay)
        sync_fault[0] = False
        receipt = self.store._record_applied(**replay)
        self.assertTrue(receipt.reconciled)
        self.assertEqual(len(calls), 1)

    # ---- Gate 5 round 14: signal masking (R2), settlement budget (1, 4-9), N1 doc (22) ----

    @contextmanager
    def _one_shot_sync_fault(self, remaining):
        """Fail the first fsync of the job DB file or its directory while remaining[0] is set."""
        real_fsync = os.fsync
        targets = {str(self.store.root / 'store.sqlite'), str(self.store.root)}

        def failing_fsync(fd):
            if remaining[0] and os.readlink(f'/proc/self/fd/{fd}') in targets:
                remaining[0] -= 1
                raise OSError(errno.EIO, 'injected one-shot sync fault')
            return real_fsync(fd)

        with patch('os.fsync', side_effect=failing_fsync):
            yield

    def _callback_raises(self, make_exc):
        """Run apply with a callback raising make_exc(); return what apply raised."""
        self._advance_to_started(exit_code=0)
        decision = self._eligible_decision()
        calls = []

        def effect(intent):
            try:
                calls.append(intent['apply_operation_id'])
                raise make_exc()
            finally:
                os.close(intent['snapshot_dir_fd'])

        with self.assertRaises(BaseException) as ctx:
            apply(
                self.store, decision, review=self.review,
                subject_root=self.subject_dir,
                expected_revision=self.state['revision'],
                generation=self.state['generation'],
                operation_ids=self._op_ids(), verifier=self.apply_verifier,
                effect=effect)
        self.assertEqual(len(calls), 1)
        self.assertEqual(self.store.get().state['state'], 'suspended')
        return ctx.exception

    def test_r2_sigint_in_masked_settlement_is_deferred_until_settled(self):
        self._advance_to_started(exit_code=0)
        decision = self._eligible_decision()
        op_ids = self._op_ids()
        calls, seen = [], {}

        def cp(phase):
            if phase == 'before_record':
                seen['blocked'] = signal.SIGINT in signal.pthread_sigmask(signal.SIG_BLOCK, [])
                os.kill(os.getpid(), signal.SIGINT)
                seen['after_kill'] = True

        with self.assertRaises(KeyboardInterrupt):
            apply(
                self.store, decision, review=self.review,
                subject_root=self.subject_dir,
                expected_revision=self.state['revision'],
                generation=self.state['generation'],
                operation_ids=op_ids, verifier=self.apply_verifier,
                effect=_recording_effect(calls), checkpoint=cp)
        self.assertTrue(seen.get('blocked'))
        self.assertTrue(seen.get('after_kill'))
        self.assertEqual(len(calls), 1)
        self.assertEqual(self.store.get().state['state'], 'applied')
        self.assertEqual(list((self.store.root / 'snapshots').iterdir()), [])
        self.assertNotIn(signal.SIGINT, signal.pthread_sigmask(signal.SIG_BLOCK, []))

    def test_r2_sigint_during_callback_stays_interruptible_and_settles_suspended(self):
        self._advance_to_started(exit_code=0)
        decision = self._eligible_decision()
        calls, seen = [], {}

        def interrupting_effect(intent):
            try:
                calls.append(intent['apply_operation_id'])
                seen['blocked'] = signal.SIGINT in signal.pthread_sigmask(signal.SIG_BLOCK, [])
                os.kill(os.getpid(), signal.SIGINT)
                seen['after_kill'] = True
                return {'applied': True}
            finally:
                os.close(intent['snapshot_dir_fd'])

        with self.assertRaises(KeyboardInterrupt) as ctx:
            apply(
                self.store, decision, review=self.review,
                subject_root=self.subject_dir,
                expected_revision=self.state['revision'],
                generation=self.state['generation'],
                operation_ids=self._op_ids(), verifier=self.apply_verifier,
                effect=interrupting_effect)
        self.assertFalse(seen['blocked'])
        self.assertNotIn('after_kill', seen)
        self.assertIs(type(ctx.exception), KeyboardInterrupt)
        self.assertEqual(ctx.exception.args, ())
        self.assertIsNone(ctx.exception.__cause__)
        durable = self.store.get().state
        self.assertEqual(durable['state'], 'suspended')
        self.assertTrue(durable['unresolved'])
        self.assertEqual(len(calls), 1)

    def test_r2_masked_signals_defers_sigint_and_is_noop_off_main_thread(self):
        reached, result = [], {}
        with self.assertRaises(KeyboardInterrupt):
            with jobs._masked_signals():
                os.kill(os.getpid(), signal.SIGINT)
                reached.append(True)
        self.assertEqual(reached, [True])
        self.assertNotIn(signal.SIGINT, signal.pthread_sigmask(signal.SIG_BLOCK, []))

        def worker():
            with jobs._masked_signals():
                result['blocked'] = signal.SIGINT in signal.pthread_sigmask(signal.SIG_BLOCK, [])

        thread = threading.Thread(target=worker)
        thread.start()
        thread.join()
        self.assertFalse(result['blocked'])

    def test_r2_store_terminal_cleanup_releases_fence_when_sigint_lands_in_close(self):
        real_connect = jobs.sqlite3.connect
        armed = [True]

        class SignalOnClose:
            def __init__(self, conn):
                self._conn = conn

            def __getattr__(self, name):
                return getattr(self._conn, name)

            def close(self):
                if armed[0]:
                    armed[0] = False
                    os.kill(os.getpid(), signal.SIGINT)
                self._conn.close()

        with patch.object(jobs.sqlite3, 'connect',
                          side_effect=lambda *a, **k: SignalOnClose(real_connect(*a, **k))):
            with self.assertRaises(KeyboardInterrupt):
                self.store.get()
        self.store.get()

    def test_r2_interrupt_during_terminal_write_cleanup_then_recover_settles_applied(self):
        from . import review_apply as ra
        real_connect = jobs.sqlite3.connect
        armed = [False]

        class SignalOnClose:
            def __init__(self, conn):
                self._conn = conn

            def __getattr__(self, name):
                return getattr(self._conn, name)

            def close(self):
                if armed[0]:
                    armed[0] = False
                    os.kill(os.getpid(), signal.SIGINT)
                self._conn.close()

        self._advance_to_started(exit_code=0)
        decision = self._eligible_decision()
        op_ids = self._op_ids()
        calls = []

        def cp(phase):
            if phase == 'before_record':
                armed[0] = True

        with patch.object(jobs.sqlite3, 'connect',
                          side_effect=lambda *a, **k: SignalOnClose(real_connect(*a, **k))):
            with self.assertRaises(KeyboardInterrupt):
                apply(
                    self.store, decision, review=self.review,
                    subject_root=self.subject_dir,
                    expected_revision=self.state['revision'],
                    generation=self.state['generation'],
                    operation_ids=op_ids, verifier=self.apply_verifier,
                    effect=_recording_effect(calls), checkpoint=cp, settle_timeout=0.2)
        self.assertEqual(len(calls), 1)
        rec = ra.recover(self.store, op_ids, review=self.review)
        self.assertEqual(rec.outcome, 'applied')
        self.assertEqual(self.store.get().state['state'], 'applied')
        self.assertEqual(list((self.store.root / 'snapshots').iterdir()), [])

    def test_settlement_contender_in_gap_cannot_split_readback_from_suspension(self):
        self._advance_to_started(exit_code=0)
        decision = self._eligible_decision()
        calls, armed, contender = [], [False], {}
        real_synced_view = review_apply._synced_view

        def failing_record(**kwargs):
            armed[0] = True
            raise RuntimeError('injected record failure')

        def gap_synced_view(store):
            if armed[0]:
                armed[0] = False
                ready = threading.Event()

                def contend():
                    fd = os.open(self.store.root / 'fence', os.O_RDWR | os.O_NOFOLLOW)
                    try:
                        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        contender['acquired'] = True
                        ready.set()
                        time.sleep(0.5)
                    except BlockingIOError:
                        contender['acquired'] = False
                        ready.set()
                    finally:
                        os.close(fd)

                thread = threading.Thread(target=contend)
                thread.start()
                ready.wait(2)
            return real_synced_view(store)

        with patch.object(self.store, '_record_applied', side_effect=failing_record), \
                patch.object(review_apply, '_synced_view', side_effect=gap_synced_view):
            with self.assertRaisesRegex(Hold, '^storage_or_contract_failure$'):
                apply(
                    self.store, decision, review=self.review,
                    subject_root=self.subject_dir,
                    expected_revision=self.state['revision'],
                    generation=self.state['generation'],
                    operation_ids=self._op_ids(), verifier=self.apply_verifier,
                    effect=_recording_effect(calls), settle_timeout=5)
        self.assertFalse(contender['acquired'])
        self.assertEqual(len(calls), 1)
        durable = self.store.get().state
        self.assertEqual(durable['state'], 'suspended')
        self.assertTrue(durable['unresolved'])

    def test_invalid_settle_timeout_holds_before_intent_and_callback(self):
        self._advance_to_started(exit_code=0)
        decision = self._eligible_decision()
        for value in (None, float('nan'), float('inf'), -1, True):
            with self.subTest(value=value):
                calls = []
                with self.assertRaisesRegex(Hold, '^invalid_settle_timeout$'):
                    apply(
                        self.store, decision, review=self.review,
                        subject_root=self.subject_dir,
                        expected_revision=self.state['revision'],
                        generation=self.state['generation'],
                        operation_ids=self._op_ids(), verifier=self.apply_verifier,
                        effect=_recording_effect(calls), settle_timeout=value)
                self.assertEqual(calls, [])
                self.assertNotIn('apply_intent', self.store.get().state.get('attempt') or {})

    def test_one_shot_suspension_write_fault_is_retried_within_settlement(self):
        self._advance_to_started(exit_code=0)
        decision = self._eligible_decision()
        calls, faults = [], [1]
        real_change = self.store.change

        def flaky_change(action, **kwargs):
            if action == 'suspend' and faults[0]:
                faults[0] -= 1
                raise JobsHold('storage_or_contract_failure')
            return real_change(action, **kwargs)

        def failing_effect(intent):
            try:
                calls.append(intent['apply_operation_id'])
                raise RuntimeError('callback failed')
            finally:
                os.close(intent['snapshot_dir_fd'])

        with patch.object(self.store, 'change', side_effect=flaky_change):
            with self.assertRaisesRegex(Hold, '^effect_failed$'):
                apply(
                    self.store, decision, review=self.review,
                    subject_root=self.subject_dir,
                    expected_revision=self.state['revision'],
                    generation=self.state['generation'],
                    operation_ids=self._op_ids(), verifier=self.apply_verifier,
                    effect=failing_effect)
        self.assertEqual(len(calls), 1)
        self.assertEqual(faults, [0])
        durable = self.store.get().state
        self.assertEqual(durable['state'], 'suspended')
        self.assertTrue(durable['unresolved'])

    def test_one_shot_write_and_readback_sync_faults_do_not_abort_settlement(self):
        self._advance_to_started(exit_code=0)
        decision = self._eligible_decision()
        calls, faults, sync_faults = [], [1], [0]
        real_change = self.store.change

        def flaky_change(action, **kwargs):
            if action == 'suspend' and faults[0]:
                faults[0] -= 1
                raise JobsHold('storage_or_contract_failure')
            return real_change(action, **kwargs)

        def failing_effect(intent):
            try:
                calls.append(intent['apply_operation_id'])
                sync_faults[0] = 1  # armed after the pinning fsyncs: the readback sync fails once
                raise RuntimeError('callback failed')
            finally:
                os.close(intent['snapshot_dir_fd'])

        with patch.object(self.store, 'change', side_effect=flaky_change), \
                self._one_shot_sync_fault(sync_faults):
            with self.assertRaisesRegex(Hold, '^effect_failed$'):
                apply(
                    self.store, decision, review=self.review,
                    subject_root=self.subject_dir,
                    expected_revision=self.state['revision'],
                    generation=self.state['generation'],
                    operation_ids=self._op_ids(), verifier=self.apply_verifier,
                    effect=failing_effect)
        self.assertEqual((faults, sync_faults), ([0], [0]))
        durable = self.store.get().state
        self.assertEqual(durable['state'], 'suspended')
        self.assertTrue(durable['unresolved'])

    def test_change_exact_replay_of_terminal_apply_state_confirms_durability(self):
        self._advance_to_started(exit_code=0)
        self.state = self._committed_intent(self._op_ids())
        op = uid()
        args = dict(operation_id=op, expected_revision=self.state['revision'],
                    generation=self.state['generation'], token=None)
        self.store.change('stop', **args)
        self.assertEqual(self.store.get().state['state'], 'suspended')
        sync_fault = [True]
        with self._sync_fault(sync_fault):
            with self.assertRaisesRegex(JobsHold, '^durability_unconfirmed$'):
                self.store.change('stop', **args)
        sync_fault[0] = False
        self.assertTrue(self.store.change('stop', **args).reconciled)

    def test_admit_idempotent_replay_of_applied_state_confirms_durability(self):
        self._advance_to_started(exit_code=0)
        decision = self._eligible_decision()
        calls, sync_fault = [], [False]
        self._applied_with_unconfirmed_sync(sync_fault, decision, self._op_ids(), calls)
        sync_fault[0] = True
        with self._sync_fault(sync_fault):
            with self.assertRaisesRegex(JobsHold, '^durability_unconfirmed$'):
                self.store.admit(self.envelope)
        sync_fault[0] = False
        self.assertTrue(self.store.admit(self.envelope).reconciled)

    def test_callback_subclass_with_secret_in_init_is_not_reconstructed(self):
        secret = 'SYNTHETIC_SECRET_VALUE_INIT_909'

        class SecretInterrupt(KeyboardInterrupt):
            def __init__(self, payload):
                super().__init__(payload)
                self.payload = payload

        exc = self._callback_raises(lambda: SecretInterrupt(secret))
        self.assertIs(type(exc), Hold)
        self.assertEqual(exc.code, 'callback_interrupted')
        self.assertIsNone(exc.__cause__)
        self.assertNotIn(secret, ''.join(traceback.format_exception(exc)))

    def test_callback_subclass_with_secret_in_str_is_not_reconstructed(self):
        secret = 'SYNTHETIC_SECRET_VALUE_STR_909'

        class SecretStrInterrupt(KeyboardInterrupt):
            def __str__(self):
                return secret

        exc = self._callback_raises(SecretStrInterrupt)
        self.assertIs(type(exc), Hold)
        self.assertEqual(exc.code, 'callback_interrupted')
        self.assertNotIn(secret, ''.join(traceback.format_exception(exc)))

    def test_callback_system_exit_keeps_only_an_int_code(self):
        exc = self._callback_raises(lambda: SystemExit(3))
        self.assertIs(type(exc), SystemExit)
        self.assertEqual(exc.code, 3)

    def test_callback_system_exit_drops_a_non_int_code(self):
        exc = self._callback_raises(lambda: SystemExit('SYNTHETIC_SECRET_VALUE_EXIT_909'))
        self.assertIs(type(exc), SystemExit)
        self.assertEqual(exc.code, 1)
        self.assertNotIn('SYNTHETIC_SECRET_VALUE_EXIT_909', ''.join(traceback.format_exception(exc)))

    def test_callback_other_base_exception_holds_callback_interrupted(self):
        class CustomStop(BaseException):
            pass

        exc = self._callback_raises(CustomStop)
        self.assertIs(type(exc), Hold)
        self.assertEqual(exc.code, 'callback_interrupted')
        self.assertIsNone(exc.__cause__)

    def test_receipt_serialization_base_exception_is_sanitized_and_settled(self):
        secret = 'SYNTHETIC_SECRET_VALUE_RECEIPT_909'

        class SecretKey(str):
            def __eq__(self, other):
                raise SecretInterruptForReceipt(secret)

            def __lt__(self, other):
                raise SecretInterruptForReceipt(secret)

            def __gt__(self, other):
                raise SecretInterruptForReceipt(secret)

            __hash__ = str.__hash__

        class SecretInterruptForReceipt(KeyboardInterrupt):
            def __str__(self):
                return secret

        self._advance_to_started(exit_code=0)
        decision = self._eligible_decision()
        calls = []

        def receipt_effect(intent):
            try:
                calls.append(intent['apply_operation_id'])
                return {SecretKey('a'): 1, 'b': 2}
            finally:
                os.close(intent['snapshot_dir_fd'])

        with self.assertRaises(Hold) as ctx:
            apply(
                self.store, decision, review=self.review,
                subject_root=self.subject_dir,
                expected_revision=self.state['revision'],
                generation=self.state['generation'],
                operation_ids=self._op_ids(), verifier=self.apply_verifier,
                effect=receipt_effect)
        self.assertIs(type(ctx.exception), Hold)
        self.assertEqual(ctx.exception.code, 'callback_interrupted')
        self.assertNotIn(secret, ''.join(traceback.format_exception(ctx.exception)))
        self.assertEqual(len(calls), 1)
        durable = self.store.get().state
        self.assertEqual(durable['state'], 'suspended')
        self.assertTrue(durable['unresolved'])

    # --- Round 15 (Gate 6): settlement, masking, classification, exception chains -----------

    @contextmanager
    def _sync_fault_while(self, should_fail):
        """Fail job-DB fsyncs (file and directory) for as long as should_fail() returns True."""
        real_fsync = os.fsync
        targets = {str(self.store.root / 'store.sqlite'), str(self.store.root)}

        def failing_fsync(fd):
            if os.readlink(f'/proc/self/fd/{fd}') in targets and should_fail():
                raise OSError(errno.EIO, 'injected sync fault')
            return real_fsync(fd)

        with patch('os.fsync', side_effect=failing_fsync):
            yield

    def _settle_setup(self):
        self._advance_to_started(exit_code=0)
        return self._eligible_decision(), self._op_ids(), []

    def test_r15_failed_record_with_one_shot_readback_sync_fault_ends_suspended_and_confirmed(self):
        decision, op_ids, calls = self._settle_setup()
        armed = [False]

        def failing_record(**kwargs):
            armed[0] = True
            raise RuntimeError('injected record failure')

        def one_shot():
            if armed[0]:
                armed[0] = False
                return True
            return False

        with self._sync_fault_while(one_shot), \
                patch.object(self.store, '_record_applied', side_effect=failing_record):
            with self.assertRaisesRegex(Hold, '^storage_or_contract_failure$'):
                apply(
                    self.store, decision, review=self.review,
                    subject_root=self.subject_dir,
                    expected_revision=self.state['revision'],
                    generation=self.state['generation'],
                    operation_ids=op_ids, verifier=self.apply_verifier,
                    effect=_recording_effect(calls), settle_timeout=5)
        self.assertEqual(len(calls), 1)
        durable = self.store.get().state
        self.assertEqual(durable['state'], 'suspended')
        self.assertTrue(durable['unresolved'])

    def test_r15_storage_recovering_within_the_settle_budget_ends_suspended(self):
        decision, op_ids, calls = self._settle_setup()
        until = [0.0]

        def failing_record(**kwargs):
            until[0] = time.monotonic() + 0.3
            raise RuntimeError('injected record failure')

        with self._sync_fault_while(lambda: time.monotonic() < until[0]), \
                patch.object(self.store, '_record_applied', side_effect=failing_record):
            with self.assertRaisesRegex(Hold, '^storage_or_contract_failure$'):
                apply(
                    self.store, decision, review=self.review,
                    subject_root=self.subject_dir,
                    expected_revision=self.state['revision'],
                    generation=self.state['generation'],
                    operation_ids=op_ids, verifier=self.apply_verifier,
                    effect=_recording_effect(calls), settle_timeout=5)
        self.assertEqual(len(calls), 1)
        durable = self.store.get().state
        self.assertEqual(durable['state'], 'suspended')
        self.assertTrue(durable['unresolved'])

    def test_r15_storage_outliving_the_settle_budget_settles_pending_and_recover_confirms(self):
        from .review_apply import recover
        decision, op_ids, calls = self._settle_setup()
        faulty = [False]

        def failing_record(**kwargs):
            faulty[0] = True
            raise RuntimeError('injected record failure')

        with self._sync_fault_while(lambda: faulty[0]), \
                patch.object(self.store, '_record_applied', side_effect=failing_record):
            with self.assertRaisesRegex(Hold, '^settlement_pending$'):
                apply(
                    self.store, decision, review=self.review,
                    subject_root=self.subject_dir,
                    expected_revision=self.state['revision'],
                    generation=self.state['generation'],
                    operation_ids=op_ids, verifier=self.apply_verifier,
                    effect=_recording_effect(calls), settle_timeout=0.2)
        faulty[0] = False
        rec = recover(self.store, op_ids, review=self.review)
        self.assertEqual(rec.outcome, 'suspended')
        self.assertTrue(rec.job_state['unresolved'])
        self.assertEqual(len(calls), 1)

    def test_r15_sigint_queued_before_callback_entry_is_delivered_only_after_settlement(self):
        decision, op_ids, calls = self._settle_setup()
        seen = {}
        real_suspend = review_apply._suspend_unresolved

        def queue_sigint(phase):
            if phase == 'before_handoff':
                os.kill(os.getpid(), signal.SIGINT)
                time.sleep(0)  # a delivered signal would raise here, before settlement

        def watching_suspend(*args, **kwargs):
            seen['pending_at_settlement'] = signal.SIGINT in signal.sigpending()
            return real_suspend(*args, **kwargs)

        with patch.object(review_apply, '_suspend_unresolved', side_effect=watching_suspend):
            with self.assertRaises(KeyboardInterrupt):
                apply(
                    self.store, decision, review=self.review,
                    subject_root=self.subject_dir,
                    expected_revision=self.state['revision'],
                    generation=self.state['generation'],
                    operation_ids=op_ids, verifier=self.apply_verifier,
                    effect=_recording_effect(calls), checkpoint=queue_sigint)
        self.assertEqual(calls, [])
        self.assertTrue(seen.get('pending_at_settlement'))
        self.assertNotIn(signal.SIGINT, signal.sigpending())
        durable = self.store.get().state
        self.assertEqual(durable['state'], 'suspended')
        self.assertTrue(durable['unresolved'])

    def _lock_fd(self, fd):
        try:
            return os.readlink(f'/proc/self/fd/{fd}').endswith('.lock')
        except OSError:
            return False

    def test_r15_signal_before_review_lock_close_does_not_strand_recovery(self):
        from .review_apply import recover
        self._advance_to_started(exit_code=0)
        op_ids = self._op_ids()
        self.state = self._committed_intent(op_ids)
        real_close = os.close
        armed = [True]

        def close_with_signal(fd):
            if armed[0] and self._lock_fd(fd):
                armed[0] = False
                os.kill(os.getpid(), signal.SIGINT)
                time.sleep(0)  # a delivered signal would raise here, before the raw close
            return real_close(fd)

        with patch('os.close', side_effect=close_with_signal):
            with self.assertRaises(KeyboardInterrupt):
                recover(self.store, op_ids, review=self.review)
        self.assertFalse(armed[0])
        rec = recover(self.store, op_ids, review=self.review)
        self.assertEqual(rec.outcome, 'suspended')

    def test_r15_signal_during_review_lock_acquire_leaves_recovery_usable(self):
        from .review_apply import recover
        self._advance_to_started(exit_code=0)
        op_ids = self._op_ids()
        self.state = self._committed_intent(op_ids)
        real_flock = fcntl.flock
        armed = [True]

        def flock_with_signal(fd, op):
            real_flock(fd, op)
            if armed[0] and self._lock_fd(fd):
                armed[0] = False
                os.kill(os.getpid(), signal.SIGINT)
                time.sleep(0)

        with patch('fcntl.flock', side_effect=flock_with_signal):
            with self.assertRaises(KeyboardInterrupt):
                recover(self.store, op_ids, review=self.review)
        self.assertFalse(armed[0])
        rec = recover(self.store, op_ids, review=self.review)
        self.assertEqual(rec.outcome, 'suspended')

    def test_r15_signal_after_journal_helper_leaves_recovery_usable(self):
        from .review_apply import recover
        self._advance_to_started(exit_code=0)
        op_ids = self._op_ids()
        self.state = self._committed_intent(op_ids)
        journal = self.store.root / 'store.sqlite-journal'
        os.close(os.open(journal, os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW, 0o600))
        real_helper = jobs.Store._recover_interrupted_transaction
        helper_ran = []

        def helper_then_signal(store_self):
            real_helper(store_self)
            helper_ran.append(True)
            os.kill(os.getpid(), signal.SIGINT)
            time.sleep(0)

        with patch.object(jobs.Store, '_recover_interrupted_transaction', helper_then_signal):
            with self.assertRaises(KeyboardInterrupt):
                recover(self.store, op_ids, review=self.review)
        self.assertEqual(helper_ran, [True])
        self.assertFalse(journal.exists())
        rec = recover(self.store, op_ids, review=self.review)
        self.assertEqual(rec.outcome, 'suspended')

    def test_r15_store_get_under_sync_fault_holds_durability_for_applied_state(self):
        decision, op_ids, calls = self._settle_setup()
        sync_fault = [False]
        self._applied_with_unconfirmed_sync(sync_fault, decision, op_ids, calls)
        sync_fault[0] = True
        with self._sync_fault(sync_fault):
            with self.assertRaisesRegex(JobsHold, '^durability_unconfirmed$'):
                self.store.get()
        sync_fault[0] = False
        self.assertEqual(self.store.get().state['state'], 'applied')

    def test_r15_store_get_under_sync_fault_holds_durability_for_apply_suspension(self):
        self._advance_to_started(exit_code=0)
        self.state = self._committed_intent(self._op_ids())
        self.store.change('stop', operation_id=uid(), expected_revision=self.state['revision'],
                          generation=self.state['generation'], token=None)
        self.assertEqual(self.store.get().state['state'], 'suspended')
        sync_fault = [True]
        with self._sync_fault(sync_fault):
            with self.assertRaisesRegex(JobsHold, '^durability_unconfirmed$'):
                self.store.get()
        sync_fault[0] = False
        self.assertEqual(self.store.get().state['state'], 'suspended')

    def test_r15_spoofed_class_is_classified_by_exact_type_on_callback_path(self):
        class SpoofAsInterrupt(BaseException):
            __class__ = property(lambda self: KeyboardInterrupt)

        exc = self._callback_raises(lambda: SpoofAsInterrupt('SYNTHETIC_SECRET_VALUE_SPOOF_909'))
        self.assertIs(type(exc), Hold)
        self.assertEqual(exc.code, 'callback_interrupted')
        self.assertNotIn('SYNTHETIC_SECRET_VALUE_SPOOF_909', ''.join(traceback.format_exception(exc)))

    def test_r15_spoofed_exception_class_is_not_treated_as_an_ordinary_callback_failure(self):
        class SpoofAsException(BaseException):
            __class__ = property(lambda self: Exception)

        exc = self._callback_raises(lambda: SpoofAsException('SYNTHETIC_SECRET_VALUE_SPOOF_910'))
        self.assertIs(type(exc), Hold)
        self.assertEqual(exc.code, 'callback_interrupted')
        self.assertNotIn('SYNTHETIC_SECRET_VALUE_SPOOF_910', ''.join(traceback.format_exception(exc)))

    def test_r15_spoofed_class_is_classified_by_exact_type_on_receipt_path(self):
        secret = 'SYNTHETIC_SECRET_VALUE_SPOOF_911'

        class SpoofAsInterrupt(BaseException):
            __class__ = property(lambda self: KeyboardInterrupt)

        class SpoofKey(str):
            def _boom(self, other):
                raise SpoofAsInterrupt(secret)

            __eq__ = __lt__ = __gt__ = _boom
            __hash__ = str.__hash__

        self._advance_to_started(exit_code=0)
        decision = self._eligible_decision()
        calls = []

        def receipt_effect(intent):
            try:
                calls.append(intent['apply_operation_id'])
                return {SpoofKey('a'): 1, 'b': 2}
            finally:
                os.close(intent['snapshot_dir_fd'])

        with self.assertRaises(BaseException) as ctx:
            apply(
                self.store, decision, review=self.review,
                subject_root=self.subject_dir,
                expected_revision=self.state['revision'],
                generation=self.state['generation'],
                operation_ids=self._op_ids(), verifier=self.apply_verifier,
                effect=receipt_effect)
        self.assertIs(type(ctx.exception), Hold)
        self.assertEqual(ctx.exception.code, 'callback_interrupted')
        self.assertNotIn(secret, ''.join(traceback.format_exception(ctx.exception)))
        self.assertEqual(len(calls), 1)
        self.assertEqual(self.store.get().state['state'], 'suspended')

    def test_r15_effect_failure_replacement_raises_without_context_or_cause(self):
        secret = 'SYNTHETIC_SECRET_VALUE_EFFECT_912'
        exc = self._callback_raises(lambda: RuntimeError(secret))
        self.assertIs(type(exc), Hold)
        self.assertEqual(exc.code, 'effect_failed')
        self.assertIsNone(exc.__context__)
        self.assertIsNone(exc.__cause__)
        self.assertNotIn(secret, ''.join(traceback.format_exception(exc)))

    def test_r15_callback_interrupt_replacement_raises_without_context_or_cause(self):
        class SecretInterrupt(KeyboardInterrupt):
            def __str__(self):
                return 'SYNTHETIC_SECRET_VALUE_CALLBACK_913'

        exc = self._callback_raises(SecretInterrupt)
        self.assertIsNone(exc.__context__)
        self.assertIsNone(exc.__cause__)
        self.assertNotIn('SYNTHETIC_SECRET_VALUE_CALLBACK_913', ''.join(traceback.format_exception(exc)))

    def test_r15_suspension_error_replacement_raises_without_context_or_cause(self):
        secret = 'SYNTHETIC_SECRET_VALUE_SUSPEND_914'

        class SecretInterrupt(KeyboardInterrupt):
            def __str__(self):
                return secret

        self._advance_to_started(exit_code=0)
        decision = self._eligible_decision()
        calls = []
        orig_change = self.store.change

        def busy_on_suspend(action, **kwargs):
            if action == 'suspend':
                raise JobsHold('store_busy')
            return orig_change(action, **kwargs)

        def interrupting_effect(intent):
            try:
                calls.append(intent['apply_operation_id'])
                raise SecretInterrupt()
            finally:
                os.close(intent['snapshot_dir_fd'])

        with patch.object(self.store, 'change', side_effect=busy_on_suspend):
            with self.assertRaises(Hold) as ctx:
                apply(
                    self.store, decision, review=self.review,
                    subject_root=self.subject_dir,
                    expected_revision=self.state['revision'],
                    generation=self.state['generation'],
                    operation_ids=self._op_ids(), verifier=self.apply_verifier,
                    effect=interrupting_effect, settle_timeout=0.05)
        self.assertEqual(ctx.exception.code, 'settlement_pending')
        self.assertIsNone(ctx.exception.__context__)
        self.assertIsNone(ctx.exception.__cause__)
        self.assertNotIn(secret, ''.join(traceback.format_exception(ctx.exception)))
        self.assertEqual(len(calls), 1)

    def test_r15_receipt_suspension_error_replacement_raises_without_context_or_cause(self):
        class SpoofKey(str):
            def _boom(self, other):
                raise KeyboardInterrupt('SYNTHETIC_SECRET_VALUE_RECEIPT_915')

            __eq__ = __lt__ = __gt__ = _boom
            __hash__ = str.__hash__

        self._advance_to_started(exit_code=0)
        decision = self._eligible_decision()
        calls = []
        orig_change = self.store.change

        def busy_on_suspend(action, **kwargs):
            if action == 'suspend':
                raise JobsHold('store_busy')
            return orig_change(action, **kwargs)

        def receipt_effect(intent):
            try:
                calls.append(intent['apply_operation_id'])
                return {SpoofKey('a'): 1, 'b': 2}
            finally:
                os.close(intent['snapshot_dir_fd'])

        with patch.object(self.store, 'change', side_effect=busy_on_suspend):
            with self.assertRaises(Hold) as ctx:
                apply(
                    self.store, decision, review=self.review,
                    subject_root=self.subject_dir,
                    expected_revision=self.state['revision'],
                    generation=self.state['generation'],
                    operation_ids=self._op_ids(), verifier=self.apply_verifier,
                    effect=receipt_effect, settle_timeout=0.05)
        self.assertEqual(ctx.exception.code, 'settlement_pending')
        self.assertIsNone(ctx.exception.__context__)
        self.assertIsNone(ctx.exception.__cause__)
        self.assertNotIn('SYNTHETIC_SECRET_VALUE_RECEIPT_915', ''.join(traceback.format_exception(ctx.exception)))
        self.assertEqual(len(calls), 1)

    def test_r15_intent_store_hold_is_raised_without_cause_or_context(self):
        self._advance_to_started(exit_code=0)
        decision = self._eligible_decision()
        calls = []
        with patch.object(self.store, '_apply_intent',
                          side_effect=JobsHold('storage_reserve_unavailable')):
            with self.assertRaises(Hold) as ctx:
                apply(
                    self.store, decision, review=self.review,
                    subject_root=self.subject_dir,
                    expected_revision=self.state['revision'],
                    generation=self.state['generation'],
                    operation_ids=self._op_ids(), verifier=self.apply_verifier,
                    effect=_recording_effect(calls))
        self.assertEqual(ctx.exception.code, 'storage_reserve_unavailable')
        self.assertIsNone(ctx.exception.__context__)
        self.assertIsNone(ctx.exception.__cause__)
        self.assertEqual(calls, [])

    # --- Round 16 (Gate 7): settlement budget, intent ownership, ambiguous commits, masking, chains ---

    def _raising_effect(self, calls):
        def effect(intent):
            try:
                calls.append(intent['apply_operation_id'])
                raise RuntimeError('injected callback failure')
            finally:
                os.close(intent['snapshot_dir_fd'])
        return effect

    def test_r16_settle_timeout_zero_with_free_fence_ends_suspended_and_confirmed(self):
        self._advance_to_started(exit_code=0)
        decision = self._eligible_decision()
        calls = []
        with self.assertRaisesRegex(Hold, '^effect_failed$'):
            apply(
                self.store, decision, review=self.review,
                subject_root=self.subject_dir,
                expected_revision=self.state['revision'],
                generation=self.state['generation'],
                operation_ids=self._op_ids(), verifier=self.apply_verifier,
                effect=self._raising_effect(calls), settle_timeout=0)
        self.assertEqual(len(calls), 1)
        durable = self.store.get().state
        self.assertEqual(durable['state'], 'suspended')
        self.assertTrue(durable['unresolved'])

    def test_r16_positive_budget_expiring_before_first_write_still_attempts_one_cas(self):
        self._advance_to_started(exit_code=0)
        decision = self._eligible_decision()
        calls = []
        real_view = review_apply._synced_view

        def slow_view(store):
            time.sleep(0.1)  # the 0.02s budget is spent before the first write
            return real_view(store)

        with patch.object(review_apply, '_synced_view', side_effect=slow_view):
            with self.assertRaisesRegex(Hold, '^effect_failed$'):
                apply(
                    self.store, decision, review=self.review,
                    subject_root=self.subject_dir,
                    expected_revision=self.state['revision'],
                    generation=self.state['generation'],
                    operation_ids=self._op_ids(), verifier=self.apply_verifier,
                    effect=self._raising_effect(calls), settle_timeout=0.02)
        self.assertEqual(len(calls), 1)
        durable = self.store.get().state
        self.assertEqual(durable['state'], 'suspended')
        self.assertTrue(durable['unresolved'])

    def test_r16_ordinary_checkpoint_error_after_cleared_intent_still_settles(self):
        self._advance_to_started(exit_code=0)
        decision = self._eligible_decision()
        calls = []

        def cp(phase):
            if phase == 'after_intent_attempted_cleared':
                raise RuntimeError('injected checkpoint failure')

        with self.assertRaisesRegex(RuntimeError, '^injected checkpoint failure$'):
            apply(
                self.store, decision, review=self.review,
                subject_root=self.subject_dir,
                expected_revision=self.state['revision'],
                generation=self.state['generation'],
                operation_ids=self._op_ids(), verifier=self.apply_verifier,
                effect=_recording_effect(calls), checkpoint=cp)
        self.assertEqual(calls, [])
        durable = self.store.get().state
        self.assertEqual(durable['state'], 'suspended')
        self.assertTrue(durable['unresolved'])

    def test_r16_after_settled_error_after_failed_record_does_not_bypass_reconciliation(self):
        self._advance_to_started(exit_code=0)
        decision = self._eligible_decision()
        calls = []

        def cp(phase):
            if phase == 'after_settled':
                raise RuntimeError('injected after_settled failure')

        with patch.object(self.store, '_record_applied', side_effect=JobsHold('store_busy')):
            with self.assertRaisesRegex(RuntimeError, '^injected after_settled failure$'):
                apply(
                    self.store, decision, review=self.review,
                    subject_root=self.subject_dir,
                    expected_revision=self.state['revision'],
                    generation=self.state['generation'],
                    operation_ids=self._op_ids(), verifier=self.apply_verifier,
                    effect=_recording_effect(calls), checkpoint=cp, settle_timeout=0.5)
        self.assertEqual(len(calls), 1)
        durable = self.store.get().state
        self.assertEqual(durable['state'], 'suspended')
        self.assertTrue(durable['unresolved'])

    def test_r16_post_commit_store_busy_keeps_snapshot_and_settles_suspended(self):
        self._advance_to_started(exit_code=0)
        decision = self._eligible_decision()
        armed = [True]

        def busy_after_commit(point):
            if armed[0] and point == 'after_commit':
                armed[0] = False
                raise JobsHold('store_busy')

        faulty_store = Store(self.store.root, clock=lambda: 100, fault=busy_after_commit)
        calls = []
        with self.assertRaisesRegex(Hold, '^store_busy$'):
            apply(
                faulty_store, decision, review=self.review,
                subject_root=self.subject_dir,
                expected_revision=self.state['revision'],
                generation=self.state['generation'],
                operation_ids=self._op_ids(), verifier=self.apply_verifier,
                effect=_recording_effect(calls))
        self.assertFalse(armed[0])
        self.assertEqual(calls, [])
        durable = self.store.get().state
        self.assertEqual(durable['state'], 'suspended')
        self.assertTrue(durable['unresolved'])
        recorded = durable['attempt']['apply_intent']['snapshot_dir']
        self.assertTrue((self.store.root / 'snapshots' / recorded).is_dir())

    def test_r16_lock_acquisition_busy_before_intent_stays_uncommitted(self):
        self._advance_to_started(exit_code=0)
        decision = self._eligible_decision()
        real_apply_intent = self.store._apply_intent

        def contended_apply_intent(**kwargs):
            holder = os.open(self.store.root / 'fence', os.O_RDONLY | os.O_NOFOLLOW)
            try:
                fcntl.flock(holder, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return real_apply_intent(**kwargs)
            finally:
                os.close(holder)

        calls = []
        with patch.object(self.store, '_apply_intent', side_effect=contended_apply_intent):
            with self.assertRaisesRegex(Hold, '^store_busy$'):
                apply(
                    self.store, decision, review=self.review,
                    subject_root=self.subject_dir,
                    expected_revision=self.state['revision'],
                    generation=self.state['generation'],
                    operation_ids=self._op_ids(), verifier=self.apply_verifier,
                    effect=_recording_effect(calls))
        self.assertEqual(calls, [])
        durable = self.store.get().state
        self.assertNotIn('apply_intent', durable.get('attempt') or {})

    def test_r16_sigint_during_exact_replay_suspension_is_deferred_until_settled(self):
        self._advance_to_started(exit_code=0)
        decision = self._eligible_decision()
        op_ids = self._op_ids()
        calls = []
        real_change = self.store.change
        busy = [True]

        def busy_while_armed(action, **kwargs):
            if action == 'suspend' and busy[0]:
                raise JobsHold('store_busy')
            return real_change(action, **kwargs)

        # Step 1: the intent commits, the callback runs, and suspension stays contended, so the
        # attempt is left as an intent with no live holder (recoverable by exact replay).
        with patch.object(self.store, 'change', side_effect=busy_while_armed):
            with self.assertRaisesRegex(Hold, '^settlement_pending$'):
                apply(
                    self.store, decision, review=self.review,
                    subject_root=self.subject_dir,
                    expected_revision=self.state['revision'],
                    generation=self.state['generation'],
                    operation_ids=op_ids, verifier=self.apply_verifier,
                    effect=self._raising_effect(calls), settle_timeout=0.05)
        self.assertEqual(len(calls), 1)
        self.assertEqual(self.store.get().state['state'], 'apply-intent')

        # Step 2: exact replay. A real SIGINT lands inside the exact-replay suspension.
        busy[0] = False
        fired = []

        def sigint_then_change(action, **kwargs):
            if action == 'suspend' and not fired:
                fired.append(True)
                os.kill(os.getpid(), signal.SIGINT)
                time.sleep(0)  # a delivered signal would raise here, before the CAS
            return real_change(action, **kwargs)

        with patch.object(self.store, 'change', side_effect=sigint_then_change):
            with self.assertRaises(KeyboardInterrupt):
                apply(
                    self.store, decision, review=self.review,
                    subject_root=self.subject_dir,
                    expected_revision=self.state['revision'],
                    generation=self.state['generation'],
                    operation_ids=op_ids, verifier=self.apply_verifier,
                    effect=_recording_effect(calls))
        self.assertEqual(fired, [True])
        self.assertEqual(len(calls), 1)
        self.assertNotIn(signal.SIGINT, signal.sigpending())
        durable = self.store.get().state
        self.assertEqual(durable['state'], 'suspended')
        self.assertTrue(durable['unresolved'])

    def test_r16_malformed_bridge_plan_escapes_without_context_or_cause(self):
        self._advance_to_started(exit_code=0)
        decision = self._eligible_decision()
        plan = self.bridge_root / 'intent.json'
        plan.unlink()
        fd = os.open(plan, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o400)
        with os.fdopen(fd, 'wb') as handle:
            handle.write(b'{"SYNTHETIC_PLAN_MARKER_922": ')
        calls = []
        with self.assertRaises(Hold) as ctx:
            apply(
                self.store, decision, review=self.review,
                subject_root=self.subject_dir,
                expected_revision=self.state['revision'],
                generation=self.state['generation'],
                operation_ids=self._op_ids(), verifier=self.apply_verifier,
                effect=_recording_effect(calls))
        self.assertEqual(calls, [])
        self.assertIsNone(ctx.exception.__context__)
        self.assertIsNone(ctx.exception.__cause__)
        self.assertNotIn('SYNTHETIC_PLAN_MARKER_922', ''.join(traceback.format_exception(ctx.exception)))

    def test_r16_settlement_error_drops_raw_receipt_from_frame_locals(self):
        self._advance_to_started(exit_code=0)
        decision = self._eligible_decision()
        calls = []

        def receipt_effect(intent):
            try:
                calls.append(intent['apply_operation_id'])
                return {'applied': True, 'note': 'SYNTHETIC_RECEIPT_LOCAL_923'}
            finally:
                os.close(intent['snapshot_dir_fd'])

        caught = None
        with patch.object(self.store, '_record_applied', side_effect=RuntimeError('injected record failure')):
            try:
                apply(
                    self.store, decision, review=self.review,
                    subject_root=self.subject_dir,
                    expected_revision=self.state['revision'],
                    generation=self.state['generation'],
                    operation_ids=self._op_ids(), verifier=self.apply_verifier,
                    effect=receipt_effect, settle_timeout=5)
            except Hold as exc:
                caught = exc  # not assertRaises: it strips __traceback__, and the frames are the evidence
        self.assertIsNotNone(caught)
        self.assertEqual(caught.code, 'storage_or_contract_failure')
        rendered = ''.join(traceback.TracebackException(
            type(caught), caught, caught.__traceback__, capture_locals=True).format())
        self.assertNotIn('SYNTHETIC_RECEIPT_LOCAL_923', rendered)
        self.assertEqual(len(calls), 1)

    def test_r16_invalid_receipt_drops_raw_receipt_from_frame_locals(self):
        self._advance_to_started(exit_code=0)
        decision = self._eligible_decision()
        calls = []

        def list_effect(intent):
            try:
                calls.append(intent['apply_operation_id'])
                return ['SYNTHETIC_RECEIPT_LOCAL_924']
            finally:
                os.close(intent['snapshot_dir_fd'])

        caught = None
        try:
            apply(
                self.store, decision, review=self.review,
                subject_root=self.subject_dir,
                expected_revision=self.state['revision'],
                generation=self.state['generation'],
                operation_ids=self._op_ids(), verifier=self.apply_verifier,
                effect=list_effect, settle_timeout=5)
        except Hold as exc:
            caught = exc  # not assertRaises: it strips __traceback__, and the frames are the evidence
        self.assertIsNotNone(caught)
        self.assertEqual(caught.code, 'invalid_effect_receipt')
        rendered = ''.join(traceback.TracebackException(
            type(caught), caught, caught.__traceback__, capture_locals=True).format())
        self.assertNotIn('SYNTHETIC_RECEIPT_LOCAL_924', rendered)
        self.assertEqual(len(calls), 1)

    def test_r17_one_shot_sync_failure_at_exhausted_deadline_attempts_suspend(self):
        self._advance_to_started(exit_code=0)
        decision = self._eligible_decision()
        op_ids = self._op_ids()
        orig_sync = self.store._sync_committed
        sync_calls = [0]

        def flaky_sync():
            sync_calls[0] += 1
            # Fail once on the readback sync inside _suspend_unresolved (after apply_intent sync).
            if sync_calls[0] == 2:
                raise JobsHold('durability_unconfirmed')
            return orig_sync()

        def failing_effect(intent):
            try:
                raise RuntimeError('boom')
            finally:
                os.close(intent['snapshot_dir_fd'])

        with patch.object(self.store, '_sync_committed', side_effect=flaky_sync):
            with self.assertRaises(Hold) as ctx:
                apply(
                    self.store, decision, review=self.review,
                    subject_root=self.subject_dir,
                    expected_revision=self.state['revision'],
                    generation=self.state['generation'],
                    operation_ids=op_ids, verifier=self.apply_verifier,
                    effect=failing_effect, settle_timeout=0)
        self.assertEqual(ctx.exception.code, 'effect_failed')
        durable = self.store.get().state
        self.assertEqual(durable['state'], 'suspended')
        self.assertTrue(durable['unresolved'])

    def test_r17_after_settled_error_preserves_settlement_pending(self):
        self._advance_to_started(exit_code=0)
        decision = self._eligible_decision()
        calls = []
        orig_sync = self.store._sync_committed

        def cp(phase):
            if phase == 'after_settled':
                raise RuntimeError('injected after_settled failure')

        def fail_sync_after_effect():
            if calls:
                raise JobsHold('durability_unconfirmed')
            return orig_sync()

        with patch.object(self.store, '_record_applied', side_effect=JobsHold('store_busy')):
            with patch.object(self.store, '_sync_committed', side_effect=fail_sync_after_effect):
                with self.assertRaises(Hold) as ctx:
                    apply(
                        self.store, decision, review=self.review,
                        subject_root=self.subject_dir,
                        expected_revision=self.state['revision'],
                        generation=self.state['generation'],
                        operation_ids=self._op_ids(), verifier=self.apply_verifier,
                        effect=_recording_effect(calls), checkpoint=cp, settle_timeout=0)
        self.assertEqual(ctx.exception.code, 'settlement_pending')
        self.assertEqual(len(calls), 1)
        self.assertEqual(self.store.get().state['state'], 'suspended')

    def test_r17_transient_close_error_during_settlement_acquisition(self):
        from . import review_jobs as rj
        self._advance_to_started(exit_code=0)
        decision = self._eligible_decision()
        calls = []
        orig_close = rj.os.close
        orig_flock = __import__('fcntl').flock
        armed = [False]
        fired = [False]

        def cp(phase):
            if phase == 'before_record':
                armed[0] = True

        def flaky_flock(fd, op):
            if armed[0] and not fired[0]:
                raise BlockingIOError('transient busy')
            return orig_flock(fd, op)

        def flaky_close(fd):
            if armed[0] and not fired[0]:
                fired[0] = True
                orig_close(fd)
                raise OSError('transient close failure')
            return orig_close(fd)

        with patch('fcntl.flock', side_effect=flaky_flock), patch.object(rj.os, 'close', side_effect=flaky_close):
            receipt = apply(
                self.store, decision, review=self.review,
                subject_root=self.subject_dir,
                expected_revision=self.state['revision'],
                generation=self.state['generation'],
                operation_ids=self._op_ids(), verifier=self.apply_verifier,
                effect=_recording_effect(calls), checkpoint=cp, settle_timeout=1.0)
        self.assertTrue(fired[0])
        self.assertEqual(receipt.job_state['state'], 'applied')
        self.assertEqual(len(calls), 1)

    def test_r17_callback_system_exit_large_int(self):
        exc = self._callback_raises(lambda: SystemExit(10**20))
        self.assertIs(type(exc), SystemExit)
        self.assertEqual(exc.code, 1)

    def test_r17_callback_system_exit_negative_int(self):
        exc = self._callback_raises(lambda: SystemExit(-5))
        self.assertIs(type(exc), SystemExit)
        self.assertEqual(exc.code, 1)

    def test_r17_callback_system_exit_bounds_0_255(self):
        from .review_apply import _sanitized_interrupt
        self.assertEqual(_sanitized_interrupt(SystemExit(0)).code, 0)
        self.assertEqual(_sanitized_interrupt(SystemExit(255)).code, 255)
        self.assertEqual(_sanitized_interrupt(SystemExit(256)).code, 1)
