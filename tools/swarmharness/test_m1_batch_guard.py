"""Synthetic checks for the reviewed transport's batch identity guard."""
import hashlib
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from . import composer_review as cr
from . import test_composer_managed_dispatch as dispatch_tests
from . import m1_composer_adapter as adapter


def reviewed_state(base, name):
    state = base / name
    row = {'synthetic': name}
    snapshot = (json.dumps(row) + '\n').encode()
    ids = [cr.proposal_identity(row)]
    batch_id = cr.batch_identity(ids)
    digest = hashlib.sha256(snapshot).hexdigest()
    batch_dir = state / 'reviews' / ('batch-' + batch_id)
    batch_dir.mkdir(parents=True)
    (state / 'outbox.jsonl').write_bytes(snapshot)
    (batch_dir / cr.SNAPSHOT_NAME).write_bytes(snapshot)
    verdict = json.dumps({
        'protocol': cr.REVIEW_PROTOCOL, 'batch': batch_id, 'proposal_ids': ids,
        'snapshot_sha256': digest, 'outbox_sha256': digest})
    attempt = batch_dir / 'private-evidence' / 'attempts' / 'attempt-1'
    attempt.mkdir(parents=True)
    (attempt / 'verdict.json').write_text(verdict)
    (state / 'dispatch.json').write_text(json.dumps({
        'protocol': cr.REVIEW_PROTOCOL, 'status': 'advisory-ok', 'batch': batch_id,
        'review_dir': str(batch_dir), 'attempt_id': 'attempt-1',
        'artifacts': {'verdict_json_sha256': hashlib.sha256(verdict.encode()).hexdigest()}}))
    # (attempt-1's verdict.json above; the accepted-attempt fields are fixture-built)
    dispatch_tests.fixture_accept_marker(state, attempt_id='attempt-1')
    with dispatch_tests.fixture_terminal_attempt():
        return adapter.load_reviewed_batch(state, dispatch_tests.fixture_read_authority())


def tree(base):
    return {str(path.relative_to(base)): (None if path.is_dir() else path.read_bytes())
            for path in base.rglob('*')}


class ReviewedBatchGuard(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        # fixture digests: the accepted attempt's terminal half is stubbed, visibly;
        # every load passes the pinned (fixture) authority
        self.enterContext(dispatch_tests.fixture_terminal_attempt())
        self.authority = dispatch_tests.fixture_read_authority()
        self.first = reviewed_state(self.base, 'first')
        self.second = reviewed_state(self.base, 'second')
        self.cwd = self.base / 'cwd'
        self.cwd.mkdir()
        self.roots = {name: self.base / 'roots' / name for name in adapter.ROOT_NAMES}

    def run_seam(self, batch, batch_id):
        return adapter.run_reviewed_transport(receipt_authority=self.authority,
            batch=batch, batch_id=batch_id, command=['synthetic'], brief_bytes=b'brief',
            cwd=self.cwd, repo=self.base, request={'paths': []}, roots=self.roots,
            gate=None, policy_refs={}, selection=None, criteria=(), task_id='fixture',
            requested={}, environment={}, attempt=0)

    def test_stale_old_verdict_cannot_replace_marker_artifact(self):
        state = self.base / 'first'
        batch_dir = state / 'reviews' / ('batch-' + self.first['batch'])
        artifact = batch_dir / 'private-evidence' / 'attempts' / 'attempt-1' / 'verdict.json'
        (batch_dir / 'verdict.json').write_bytes(artifact.read_bytes())
        original = artifact.read_bytes()
        marker_path = state / 'dispatch.json'
        marker = json.loads(marker_path.read_text())
        for scenario in ('missing', 'tampered', 'missing_digest', 'missing_attempt'):
            with self.subTest(scenario=scenario):
                artifact.write_bytes(original)
                changed = json.loads(json.dumps(marker))
                if scenario == 'missing':
                    artifact.unlink()
                elif scenario == 'tampered':
                    artifact.write_bytes(original + b' ')
                elif scenario == 'missing_digest':
                    changed['artifacts'].clear()
                else:
                    del changed['attempt_id']
                marker_path.write_text(json.dumps(changed))
                with self.assertRaises(adapter.Hold) as held:
                    adapter.load_reviewed_batch(state, self.authority)
                self.assertEqual(held.exception.code, 'batch_artifacts_unreadable')

    def test_rejects_unknown_inconsistent_and_unverified_before_side_effects(self):
        other_snapshot = dict(self.first, snapshot_bytes=self.second['snapshot_bytes'],
                              snapshot_sha256=self.second['snapshot_sha256'])
        other_label = dict(self.first, batch=self.second['batch'])
        absent_state = dict(self.first, state=str(self.base / 'missing'))
        cases = [
            ('different verified id', self.first, self.second['batch']),
            ('unknown id', self.first, '0' * 16),
            ('missing id', self.first, None),
            ('different batch label', other_label, self.first['batch']),
            ('different frozen snapshot', other_snapshot, self.first['batch']),
            ('unverified state', absent_state, self.first['batch']),
        ]
        for name, batch, batch_id in cases:
            with self.subTest(name=name):
                before = tree(self.base)
                with mock.patch.object(adapter, 'write_brief_stdin') as write, \
                     mock.patch.object(adapter.capture.Store, 'stage') as stage, \
                     mock.patch.object(adapter, 'dispatch_worker') as dispatch:
                    result = self.run_seam(batch, batch_id)
                self.assertIsNotNone(result.hold_code)
                self.assertIsNone(result.returncode)
                if name != 'unverified state':
                    self.assertEqual(result.hold_code, 'batch_identity_mismatch')
                write.assert_not_called()
                stage.assert_not_called()
                dispatch.assert_not_called()
                self.assertEqual(tree(self.base), before)

    def test_valid_match_preserves_transport_result_and_operation_ids(self):
        claim = SimpleNamespace(state={'attempt': {'token': 'token'}, 'revision': 1})
        staging = SimpleNamespace(job_state={'revision': 2})
        outcome = SimpleNamespace(operation_id='op', journal_digest='digest',
                                  reasons=[], exit=0, evidence_directory='evidence')
        with mock.patch.object(adapter, 'write_brief_stdin', return_value=('stdin', 'sha')) as write, \
             mock.patch.object(adapter, '_default_wait_timeout', return_value=30), \
             mock.patch.object(adapter.capture, 'Store') as capture, \
             mock.patch.object(adapter.jobs, 'Store'), \
             mock.patch.object(adapter, 'admit_job', return_value={'claim': claim}) as admit, \
             mock.patch.object(adapter.review_stage, 'Bridge'), \
             mock.patch.object(adapter, 'stage_job', return_value=staging) as stage, \
             mock.patch.object(adapter.invocation, 'Broker'), \
             mock.patch.object(adapter, 'Dispatcher'), \
             mock.patch.object(adapter, 'dispatch_worker', return_value=outcome) as dispatch, \
             mock.patch.object(adapter, '_read_streams', return_value=(b'ok', '')):
            capture.return_value.stage.return_value.artifact_id = 'artifact'
            result = self.run_seam(self.first, self.first['batch'])
        self.assertIsNone(result.hold_code, result.detail)
        self.assertEqual((result.returncode, result.stdout_bytes, result.timed_out),
                         (0, b'ok', False))
        write.assert_called_once()
        self.assertEqual(admit.call_args.kwargs['batch'], self.first)
        self.assertEqual(stage.call_args.kwargs['operation_id'],
                         adapter.operation_id(self.first['batch'], 'stage'))
        self.assertEqual(dispatch.call_args.kwargs['operation_id'],
                         adapter.operation_id(self.first['batch'], 'dispatch', 0))



def setUpModule():
    from tools.swarmharness.test_scheduler_fixture import SchedulerFixture
    global _scheduler_fixture
    _scheduler_fixture = SchedulerFixture()


def tearDownModule():
    _scheduler_fixture.close()

if __name__ == '__main__':
    unittest.main()
