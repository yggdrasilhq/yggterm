"""Broker recovery: unavailable evidence is retried, never settled as a verdict.

Each case failed on the pre-fix adapter: a transient read error on the capture, on
the job store or in the readback decoder became a durable ``not_accepted`` or
``unresolved`` outcome that every later recovery replayed. Fixtures are invented."""
import builtins
import errno
import json
import multiprocessing
import os
from pathlib import Path
import unittest
from unittest import mock

from . import broker_worker_adapter as adapter
from . import test_broker_worker_adapter as tbw


class _Fixture(tbw.DispatchTests):
    """Reuses the dispatch fixture without re-running its inherited cases."""


for _name in dir(tbw.DispatchTests):
    if _name.startswith('test_'):
        setattr(_Fixture, _name, None)


def _eio():
    return OSError(errno.EIO, 'invented transient read error')


class UnavailableEvidenceIsRetried(_Fixture):
    def crash_after_exit_row(self):
        context = multiprocessing.get_context('fork')

        def child(options, store, dispatcher):
            original = adapter.Journal.append

            def patched(target, event, **data):
                if event == 'outcome':
                    os._exit(23)
                return original(target, event, **data)
            adapter.Journal.append = patched
            dispatcher.dispatch(store, **options)

        worker = context.Process(target=child,
                                 args=(self.options, self.store, self.dispatcher))
        worker.start()
        worker.join(15)
        self.assertEqual(worker.exitcode, 23)

    def journal(self):
        return adapter.Journal(self.controller / 'ops' / self.options['operation_id']
                               / 'journal.jsonl')

    def evidence(self):
        started = [r for r in self.journal().read() if r['event'] == 'child_started'][0]
        return Path(started['broker_evidence'])

    def assert_unsettled_then_settles(self, fault):
        self.crash_after_exit_row()
        operation = self.options['operation_id']
        with fault:
            with self.assertRaises(adapter.Hold) as held:
                self.dispatcher.recover(operation, store=self.store)
        self.assertEqual(held.exception.code, 'evidence_unavailable')
        # nothing terminal was appended, so a retry sees the same open state
        self.assertIsNone(self.journal().last('outcome'))
        again = self.dispatcher.recover(operation, store=self.store)
        self.assertEqual(again.result_status, 'ok')
        self.assertEqual(self.journal().last('outcome')['outcome']['result_status'], 'ok')

    def test_stream_read_error_in_exit_proof_is_retried(self):
        real = adapter._stream_record
        calls = []

        def flaky(path, *a, **k):
            calls.append(path)
            raise _eio()
        self.assert_unsettled_then_settles(mock.patch.object(adapter, '_stream_record', flaky))
        self.assertTrue(calls)
        self.assertIs(adapter._stream_record, real)

    def test_job_store_read_error_is_retried(self):
        outer = self

        class Failing:
            def get(inner):
                raise _eio()
        self.crash_after_exit_row()
        operation = self.options['operation_id']
        with self.assertRaises(adapter.Hold) as held:
            self.dispatcher.recover(operation, store=Failing())
        self.assertEqual(held.exception.code, 'evidence_unavailable')
        self.assertIsNone(outer.journal().last('outcome'))
        self.assertEqual(self.dispatcher.recover(operation, store=self.store).result_status, 'ok')

    def test_capture_open_error_during_readback_is_retried(self):
        self.crash_after_exit_row()
        operation = self.options['operation_id']
        target = str(self.evidence() / 'stdout')
        real_open = builtins.open

        def flaky_open(file, *a, **k):
            if str(file) == target:
                raise _eio()
            return real_open(file, *a, **k)
        with mock.patch.object(builtins, 'open', flaky_open):
            with self.assertRaises(adapter.Hold) as held:
                self.dispatcher.recover(operation, store=self.store)
        self.assertEqual(held.exception.code, 'evidence_unavailable')
        self.assertIsNone(self.journal().last('outcome'))
        self.assertEqual(self.dispatcher.recover(operation, store=self.store).result_status, 'ok')

    def test_readback_decoder_io_error_is_retried(self):
        self.crash_after_exit_row()
        operation = self.options['operation_id']
        good = self.dispatcher.readback
        self.dispatcher.readback = mock.Mock(side_effect=_eio())
        with self.assertRaises(adapter.Hold) as held:
            self.dispatcher.recover(operation, store=self.store)
        self.assertEqual(held.exception.code, 'evidence_unavailable')
        self.assertIsNone(self.journal().last('outcome'))
        self.dispatcher.readback = good
        self.assertEqual(self.dispatcher.recover(operation, store=self.store).result_status, 'ok')

    def test_confirmed_absence_still_settles(self):
        # A read that FINISHED and found the stream gone is a confirmed mismatch.
        self.crash_after_exit_row()
        (self.evidence() / 'stderr').unlink()
        outcome = self.dispatcher.recover(self.options['operation_id'], store=self.store)
        self.assertEqual(outcome.result_status, 'unresolved')
        self.assertIn('capture_stream_unavailable', outcome.reasons)

    def test_confirmed_mismatch_still_settles(self):
        self.crash_after_exit_row()
        (self.evidence() / 'stderr').write_bytes(b'replaced after the seal')
        outcome = self.dispatcher.recover(self.options['operation_id'], store=self.store)
        self.assertIn('capture_seal_mismatch', outcome.reasons)

    def test_only_one_terminal_append_site(self):
        source = Path(adapter.__file__).read_text()
        self.assertEqual(source.count("return journal.append('outcome'"), 1)
        self.assertEqual(source.count('= _append_outcome(journal'), 2)  # _evaluate + unresolved
        self.assertEqual(source.count("journal.append('outcome'"), 1)

    def test_live_seal_survives_a_transient_stream_read_error(self):
        real = adapter._stream_record
        state = {'failed': 0}

        def flaky(path, *a, **k):
            if state['failed'] < 1:
                state['failed'] += 1
                raise _eio()
            return real(path, *a, **k)
        with mock.patch.object(adapter, '_stream_record', flaky), \
                mock.patch.object(adapter.time, 'sleep', lambda _s: None):
            outcome = self.dispatch()
        self.assertEqual(state['failed'], 1)
        exited = self.journal().last('child_exited')
        self.assertIsNotNone(exited['capture_seal'])
        self.assertEqual(outcome.result_status, 'ok')


if __name__ == '__main__':
    unittest.main()
