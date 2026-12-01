"""Hardening round A falsifiers for the broker-worker adapter and the memory gate.

Each case failed on the pre-hardening code. Fixtures are invented; scratch is
disk-backed under the user scratchpad."""
import hashlib
import json
import multiprocessing
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

from . import broker_worker_adapter as adapter
from . import review_snapshot as storage
from . import worker_entry as entry
from . import test_broker_worker_adapter as tbw

uid = tbw.uid


class _Hardening(tbw.DispatchTests):
    """Reuses the dispatch fixture without re-running its inherited cases."""


for _name in dir(tbw.DispatchTests):
    if _name.startswith('test_'):
        setattr(_Hardening, _name, None)


class SyncOnEveryRun(_Hardening):
    def test_item1_failed_ops_sync_is_retried_not_skipped(self):
        evidence = self.base / 'second-evidence'
        evidence.mkdir(mode=0o700)
        synced = []
        real = storage._syncdir
        failing = {'on': True}

        def flaky(path):
            synced.append(str(path))
            if failing['on'] and str(path) == str(evidence):
                raise OSError('invented sync failure')
            return real(path)

        with mock.patch.object(storage, '_syncdir', side_effect=flaky):
            with self.assertRaises(adapter.Hold) as held:
                adapter.Dispatcher(evidence, broker=self.dispatcher.broker,
                                   policy_refs=self.dispatcher.policy_refs,
                                   gate=self.dispatcher.gate)
            self.assertEqual(held.exception.code, 'evidence_root_unsynced')
            self.assertTrue((evidence / 'ops').is_dir())
            failing['on'] = False
            synced.clear()
            adapter.Dispatcher(evidence, broker=self.dispatcher.broker,
                               policy_refs=self.dispatcher.policy_refs,
                               gate=self.dispatcher.gate)
        # The retry re-synced the evidence root although ops already existed.
        self.assertIn(str(evidence), synced)

    def test_item1_existing_operation_dir_is_resynced_before_every_grant(self):
        operation = uid()
        self.dispatcher._op_dir(operation)
        synced = []
        real = storage._syncdir
        with mock.patch.object(storage, '_syncdir',
                               side_effect=lambda p: (synced.append(str(p)), real(p))[1]):
            self.dispatcher._op_dir(operation)
        self.assertIn(str(self.dispatcher.root), synced)


class DecoderFailureSettles(_Hardening):
    def deep(self):
        return ('[' * 100000).encode()

    def test_item2_default_decoder_bounds_nesting(self):
        self.assertIsNone(adapter.json_readback(self.deep()))
        self.assertIsNone(adapter.json_readback(b'{"a":' * 200 + b'1' + b'}' * 200))
        self.assertEqual(adapter.json_readback(b'{"a":[{"b":1}]}'), {'a': [{'b': 1}]})

    def test_item2_decoder_exception_settles_as_durable_unresolved(self):
        calls = []

        def exploding(data):
            calls.append(data)
            raise RecursionError('invented payload-bearing text')

        self.dispatcher.readback = exploding
        outcome = self.dispatch()
        self.assertEqual(outcome.result_status, 'unresolved')
        self.assertIn(adapter.READBACK_FAILED, outcome.reasons)
        self.assertFalse(outcome.review_ready)
        self.assertNotIn('payload', json.dumps(adapter.asdict(outcome)))
        journal = adapter.Journal(self.controller / 'ops' / self.options['operation_id']
                                  / 'journal.jsonl')
        self.assertEqual(journal.last('readback_failed')['code'], adapter.READBACK_FAILED)
        # Recovery and replay never re-invoke the decoder on the same sealed bytes.
        recovered = self.dispatcher.recover(self.options['operation_id'])
        self.assertEqual(recovered.result_status, 'unresolved')
        self.assertEqual(len(calls), 1)

    def test_item2_crash_after_failure_record_does_not_reinvoke_decoder(self):
        calls = []

        def exploding(data):
            calls.append(1)
            raise SystemExit('invented payload-bearing exit')

        self.dispatcher.readback = exploding
        real = adapter.Journal.append

        def crash_on_outcome(target, event, **data):
            if event == 'outcome':
                raise OSError('invented crash')
            return real(target, event, **data)

        with mock.patch.object(adapter.Journal, 'append', crash_on_outcome):
            with self.assertRaises(adapter.Hold):
                self.dispatch()
        self.assertEqual(len(calls), 1)
        outcome = self.dispatcher.recover(self.options['operation_id'], store=self.store)
        self.assertEqual(outcome.result_status, 'unresolved')
        self.assertEqual(len(calls), 1)


class GateEnvironment(_Hardening):
    def test_item3_gate_never_inherits_native_environment(self):
        sink = self.base / 'gate-env.json'
        self.set_gate('import json, os\nopen(%r, "w").write(json.dumps(dict(os.environ)))\n'
                      'import sys\nsys.stdout.write(\'{"status":"ok","harness":"example",'
                      '"namespace":"-example","conflicts":0,"missing_objects":0}\')\n'
                      % str(sink))
        options = dict(self.options)
        options['environment'] = dict(PATH='/usr/bin:/bin', LD_PRELOAD='/invented/lib.so',
                                      PYTHONPATH='/invented', YGG_CANARY='native-only')
        outcome = self.dispatcher.dispatch(self.store, **options)
        self.assertEqual(outcome.exit, 0)
        seen = json.loads(sink.read_text())
        for name in ('LD_PRELOAD', 'PYTHONPATH', 'YGG_CANARY'):
            self.assertNotIn(name, seen)
        self.assertEqual(seen['PATH'], '/usr/bin:/bin')

    def test_item3_gate_environment_is_a_fixed_allowlist(self):
        with mock.patch.dict(os.environ, {'LD_LIBRARY_PATH': '/x', 'HOME': '/home/example'}):
            built = entry._gate_environment()
        self.assertEqual(set(built), {'PATH', 'LANG', 'LC_ALL', 'HOME'})


class RecoveredOkNeedsReceipt(_Hardening):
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

    def test_item6_recovery_without_a_store_cannot_journal_ok(self):
        self.crash_after_exit_row()
        outcome = self.dispatcher.recover(self.options['operation_id'])
        self.assertEqual(outcome.result_status, 'unresolved')
        self.assertIn('exit_receipt_unverifiable', outcome.reasons)
        self.assertFalse(outcome.review_ready)

    def test_item6_recovery_with_the_matching_receipt_is_ok(self):
        self.crash_after_exit_row()
        outcome = self.dispatcher.recover(self.options['operation_id'], store=self.store)
        self.assertEqual(outcome.result_status, 'ok')

    def test_item6_missing_job_store_receipt_is_unresolved(self):
        self.crash_after_exit_row()

        class Bare:
            def get(inner):
                state = self.store.get().state
                state = json.loads(json.dumps(state))
                state['attempt'].pop('reaped_exit', None)
                return type('R', (), {'state': state})()

        outcome = self.dispatcher.recover(self.options['operation_id'], store=Bare())
        self.assertEqual(outcome.result_status, 'unresolved')
        self.assertIn('exit_receipt_missing', outcome.reasons)

    def test_item6_unavailable_sealed_stderr_is_unresolved(self):
        self.crash_after_exit_row()
        rows = adapter.Journal(self.controller / 'ops' / self.options['operation_id']
                               / 'journal.jsonl').read()
        started = [r for r in rows if r['event'] == 'child_started'][0]
        stderr = Path(started['broker_evidence']) / 'stderr'
        stderr.write_bytes(b'tampered after the seal')
        outcome = self.dispatcher.recover(self.options['operation_id'], store=self.store)
        self.assertEqual(outcome.result_status, 'unresolved')
        self.assertIn('capture_seal_mismatch', outcome.reasons)


if __name__ == '__main__':
    unittest.main()
