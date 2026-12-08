"""The m1 verified-handoff check against a broker-recovered pending capture seal.

A valid recovery journals the exit twice: a pending row (``capture_pending``),
then a sealed row finishing the SAME exit. The adapter accepts exactly that
shape, binds the sealed row to the exit receipt, and refuses every neighbour.
"""
import copy
import unittest

from . import broker_worker_adapter as adapter
from . import m1_composer_adapter as pilot
from . import test_cycle25r as t25

jobs = adapter.jobs


class RecoveredPendingSealHandoff(t25._Fixture):
    def journal(self):
        return t25.PendingSealIsFinishedByRecovery.journal(self)

    def recover(self):
        t25.PendingSealIsFinishedByRecovery.unavailable_live_seal(self)
        operation = self.options['operation_id']
        self.dispatcher.recover(operation, store=self.store)
        rows = self.journal().read()
        state = self.store.get().state
        outcome = [r for r in rows if r['event'] == 'outcome'][-1]
        state = dict(job_id='job-1', review_id='review-1',
                     attempt=dict(reaped_exit=state['attempt']['reaped_exit'],
                                  local_subject_digest='s' * 64))
        handoff = dict(kind='native_worker_exit_handoff', job_id='job-1',
                       review_id='review-1', subject_digest='s' * 64,
                       operation_id=operation, exit=0, result_status='ok',
                       reasons=[], review_ready=True, task_acceptance='PENDING',
                       journal_digest=jobs.digest(outcome))
        return rows, state, handoff, operation

    def verdict(self, rows, state, handoff, operation, *, rebind=True):
        """Run the adapter's check over a (possibly altered) journal. The receipt
        is re-bound to the last exit row, as the broker would have bound it, so
        only the SHAPE under test can cause a refusal."""
        sealed = [r for r in rows if r['event'] == 'child_exited'][-1]
        state = copy.deepcopy(state)
        if rebind:
            state['attempt']['reaped_exit']['child_exit_sha256'] = jobs.digest(sealed)
        path = self.base / 'shape-journal.jsonl'
        path.unlink(missing_ok=True)
        adapter.Journal(path)
        raw = []
        previous = '0' * 64
        for seq, row in enumerate(rows):
            record = dict(seq=seq, prev=previous, row=row,
                          record_hash=adapter._sha(jobs._bytes(row)))
            raw.append(jobs._bytes(record) + b'\n')
            previous = record['record_hash']
        path.write_bytes(b''.join(raw))
        return pilot._reaped_exit(state, handoff, operation, path)

    # ---- the accepted shapes
    def test_pending_then_sealed_recovery_is_accepted(self):
        rows, state, handoff, operation = self.recover()
        exits = [r for r in rows if r['event'] == 'child_exited']
        self.assertEqual(len(exits), 2)
        self.assertIsNotNone(exits[0]['capture_pending'])
        self.assertEqual(state['attempt']['reaped_exit']['child_exit_sha256'],
                         jobs.digest(exits[1]))
        self.assertTrue(self.verdict(rows, state, handoff, operation, rebind=False))

    def test_the_receipt_must_bind_the_sealed_row_not_the_pending_one(self):
        rows, state, handoff, operation = self.recover()
        pending = [r for r in rows if r['event'] == 'child_exited'][0]
        state['attempt']['reaped_exit']['child_exit_sha256'] = jobs.digest(pending)
        self.assertFalse(self.verdict(rows, state, handoff, operation, rebind=False))

    # ---- one negative per refused shape
    def altered(self, change):
        rows, state, handoff, operation = self.recover()
        rows = copy.deepcopy(rows)
        change(rows)
        return self.verdict(rows, state, handoff, operation)

    def index_of_exits(self, rows):
        return [i for i, r in enumerate(rows) if r['event'] == 'child_exited']

    def test_two_sealed_rows_are_refused(self):
        def change(rows):
            # a second sealed row for the same exit stands where the pending row was
            first, second = self.index_of_exits(rows)
            rows[first] = dict(rows[second], at='1999-01-01T00:00:00Z')
        self.assertFalse(self.altered(change))

    def test_a_pending_row_after_the_sealed_row_is_refused(self):
        def change(rows):
            first, second = self.index_of_exits(rows)
            rows[first], rows[second] = rows[second], rows[first]
        self.assertFalse(self.altered(change))

    def test_a_pending_row_for_a_different_child_is_refused(self):
        def change(rows):
            first, _ = self.index_of_exits(rows)
            rows[first]['child'] = dict(rows[first]['child'], pid=rows[first]['child']['pid'] + 1)
        self.assertFalse(self.altered(change))

    def test_a_pending_row_for_a_different_exit_is_refused(self):
        def change(rows):
            first, _ = self.index_of_exits(rows)
            rows[first]['exit'] = 7
        self.assertFalse(self.altered(change))

    def test_a_pending_row_alone_is_refused(self):
        def change(rows):
            first, second = self.index_of_exits(rows)
            del rows[second]
        rows, state, handoff, operation = self.recover()
        rows = copy.deepcopy(rows)
        change(rows)
        pending = [r for r in rows if r['event'] == 'child_exited'][0]
        state['attempt']['reaped_exit']['child_exit_sha256'] = jobs.digest(pending)
        self.assertFalse(self.verdict(rows, state, handoff, operation, rebind=False))

    def test_a_sealed_row_that_is_not_the_pending_rows_seal_is_refused(self):
        def change(rows):
            _, second = self.index_of_exits(rows)
            rows[second]['capture_seal']['stdout']['sha256'] = '0' * 64
        self.assertFalse(self.altered(change))

    def test_a_sealed_row_naming_another_pending_row_is_refused(self):
        def change(rows):
            _, second = self.index_of_exits(rows)
            rows[second]['sealed_pending_sha256'] = '0' * 64
        self.assertFalse(self.altered(change))

    def test_an_exit_after_the_outcome_is_refused(self):
        def change(rows):
            first, _ = self.index_of_exits(rows)
            row = rows.pop(first)
            rows.append(row)
        self.assertFalse(self.altered(change))


class HelperShapes(unittest.TestCase):
    def test_a_single_unsealed_marker_is_not_a_plain_row(self):
        row = dict(event='child_exited', child={}, exit=0, capture_pending=dict(stdout=1))
        self.assertIsNone(adapter.authoritative_child_exit([row]))
        self.assertIsNone(adapter.authoritative_child_exit([]))

    def test_a_dangling_seal_link_is_refused(self):
        row = dict(event='child_exited', child={}, exit=0, sealed_pending_sha256='a' * 64,
                   capture_seal=dict(stdout={}, stderr={}))
        self.assertIsNone(adapter.authoritative_child_exit([row]))


def setUpModule():
    from tools.swarmharness.test_scheduler_fixture import SchedulerFixture
    global _scheduler_fixture
    _scheduler_fixture = SchedulerFixture()


def tearDownModule():
    _scheduler_fixture.close()


if __name__ == '__main__':
    unittest.main()
