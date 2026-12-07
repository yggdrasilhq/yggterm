"""Hermetic real-disk falsifiers; no model, queue, auth or network operations."""
from dataclasses import asdict
import json
import multiprocessing
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch
import uuid

from .review_completion import Admission
from .review_jobs import Hold, Store as _Store, LocalAttemptMinter, _apply, _bytes, digest


class Store(_Store):
    """Explicit local minter for non-managed job fixtures."""
    attempts = {}
    minter = LocalAttemptMinter()

    def change(self, action, **kwargs):
        if action in ('claim', 'recover') and 'attempt_id' not in kwargs:
            op = kwargs['operation_id']
            if op not in self.attempts:
                self.attempts[op] = self.minter.mint_attempt()
            kwargs['attempt_id'] = self.attempts[op]
        return super().change(action, **kwargs)


def uid():
    return str(uuid.uuid4())


def envelope():
    a = Admission(1, 'example-task', uid(), '1' * 64, ('source only',),
                  'example-worker', uid(), 'example-editor', '2' * 64,
                  '3' * 64, 0)
    return dict(schema=1, original_request_sha256='4' * 64,
                parent_ref='example-parent/source', admission=asdict(a),
                admission_digest=a.digest, artifact_sha256='5' * 64,
                source_scope=['src/example.py'], review_policy_sha256='6' * 64,
                protocol='example-review-v1')


def claim_process(root, barrier, out):
    barrier.wait()
    try:
        Store(root).change('claim', operation_id=uid(), expected_revision=0,
                           generation=0, data={'lease_seconds': 5})
        out.put('claimed')
    except Hold:
        out.put('held')


def crash_process(root, action, args, point):
    def crash(at):
        if at == point:
            os._exit(23)
    Store(root, fault=crash).change(action, **args)


def ordered_process(root, action, args, wait, signal, out):
    if wait is not None:
        if not wait.wait(5):
            os._exit(24)
    try:
        Store(root).change(action, **args)
        out.put((action, 'committed'))
    except Hold:
        out.put((action, 'held'))
    finally:
        if signal is not None:
            signal.set()


def _append_history(store, actions):
    """Test-only: append valid stop/resume events in one fenced transaction.

    Each event is replayed through the real transition function, so a full read
    of the result still verifies; this only avoids one fsync and full replay per row.
    """
    with store._locked() as (db, _):
        s, _, _, prev, n = store._read_full(db)
        for action in actions:
            request = json.loads(_bytes(dict(
                operation_id=uid(), action=action, expected_revision=s['revision'],
                generation=s['generation'], token=None, data={})))
            s = _apply(s, request, {})
            value = dict(request=request, generated={})
            db.execute('INSERT INTO records VALUES (?,?,?)',
                       (n, _bytes(value).decode(), digest([prev, value])))
            prev = digest([prev, value])
            n += 1
        db.execute('COMMIT')


class JobsTest(unittest.TestCase):
    def setUp(self):
        # Explicit disk-backed scratch, never the platform /tmp default.
        base = Path(__file__).resolve().parent
        self.tmp = tempfile.TemporaryDirectory(dir=base)
        self.root = Path(self.tmp.name) / 'job'
        self.now = 100
        self.store = Store(self.root, clock=lambda: self.now)
        self.e = envelope()
        self.s = self.store.admit(self.e).state

    def tearDown(self):
        self.tmp.cleanup()

    def change(self, action, data=None, **kw):
        args = dict(operation_id=uid(), expected_revision=self.s['revision'],
                    generation=self.s['generation'], data=data)
        if action not in ('stop', 'resume', 'claim', 'recover'):
            args['token'] = self.s['attempt']['token']
        args.update(kw)
        receipt = self.store.change(action, **args)
        self.s = receipt.state
        return receipt

    def intent(self):
        self.change('claim', {'lease_seconds': 1})
        self.change('stage', {'local_subject_digest': '7' * 64})
        self.change('intent', {'intent_sha256': '8' * 64})

    def started(self):
        self.intent()
        self.change('authorize')
        self.change('record_start', {'receipt_sha256': '9' * 64})

    def exit_data(self):
        return dict(dispatch_operation_id=uid(), invocation_sha256='8' * 64,
                    start_receipt_sha256='9' * 64, child_exit_sha256='a' * 64,
                    exit_code=0, stdout_bytes=0, stdout_sha256='b' * 64,
                    stderr_bytes=0, stderr_sha256='c' * 64)

    def tree_bytes(self):
        return {p.name: p.read_bytes() for p in self.root.iterdir()}

    def test_competing_process_claims(self):
        ctx = multiprocessing.get_context('fork')
        barrier, out = ctx.Barrier(2), ctx.Queue()
        ps = [ctx.Process(target=claim_process, args=(str(self.root), barrier, out))
              for _ in range(2)]
        for p in ps:
            p.start()
        for p in ps:
            p.join(10)
            self.assertEqual(p.exitcode, 0)
        self.assertEqual(sorted([out.get(timeout=2), out.get(timeout=2)]),
                         ['claimed', 'held'])
        self.assertEqual(self.store.get().state['revision'], 1)

    def test_busy_fence_holds_without_waiting_or_mutating(self):
        import fcntl
        before = self.tree_bytes()
        with (self.root / 'fence').open('r+') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            for operation in [self.store.get, lambda: self.store.admit(self.e),
                              lambda: self.store.change('claim', operation_id=uid(),
                                  expected_revision=0, generation=0,
                                  data={'lease_seconds': 5})]:
                with self.assertRaisesRegex(Hold, '^store_busy$'):
                    operation()
        self.assertEqual(self.tree_bytes(), before)
        self.assertEqual(self.store.get().state['revision'], 0)

    def test_unknown_sqlite_prefixed_user_table_is_not_an_internal_exception(self):
        with sqlite3.connect(self.root / 'store.sqlite') as db:
            db.execute('CREATE TABLE sqliteFuture (value TEXT)')
        before = self.tree_bytes()
        with self.assertRaisesRegex(Hold, '^unknown_schema$'):
            self.store.get()
        self.assertEqual(self.tree_bytes(), before)

    def test_operation_reconciliation_requires_exact_canonical_numeric_types(self):
        operation = uid()
        original = dict(operation_id=operation, expected_revision=0,
                        generation=0, data={'lease_seconds': 1})
        self.store.change('claim', **original)
        before = self.tree_bytes()
        variants = [dict(original, expected_revision=False),
                    dict(original, generation=False),
                    dict(original, expected_revision=0.0),
                    dict(original, data={'lease_seconds': True}),
                    dict(original, data={'lease_seconds': 1.0})]
        for altered in variants:
            with self.subTest(altered=altered):
                with self.assertRaisesRegex(Hold, '^contradictory_operation$'):
                    self.store.change('claim', **altered)
                self.assertEqual(self.tree_bytes(), before)
        self.assertTrue(self.store.change('claim', **original).reconciled)
        self.assertEqual(self.tree_bytes(), before)

    def test_explicit_recovery_fences_old_worker(self):
        self.change('claim', {'lease_seconds': 1})
        old = self.s['attempt'].copy()
        with self.assertRaises(Hold):
            self.change('recover', {'lease_seconds': 1})
        self.now += 2
        self.change('recover', {'lease_seconds': 1})
        self.assertNotEqual(old['attempt_id'], self.s['attempt']['attempt_id'])
        with self.assertRaises(Hold):
            self.change('stage', {'local_subject_digest': '7' * 64}, token=old['token'])
        with self.assertRaises(Hold):
            self.change('stage', {'local_subject_digest': '7' * 64}, expected_revision=1)
        self.assertEqual(self.store.get().state['revision'], 2)

    def test_intent_expiry_never_reclaims(self):
        self.intent()
        self.now += 100
        with self.assertRaises(Hold):
            self.change('recover', {'lease_seconds': 1})
        self.change('suspend')
        self.assertTrue(self.s['unresolved'])

    def test_stop_before_authorize(self):
        self.intent()
        old = self.s.copy()
        self.change('stop')
        with self.assertRaises(Hold):
            self.store.change('authorize', operation_id=uid(), expected_revision=old['revision'],
                              generation=0, token=old['attempt']['token'])
        with self.assertRaises(Hold):
            self.change('authorize')
        self.assertTrue(self.s['unresolved'])
        self.assertEqual(Store(self.root).get().state['generation'], 1)

    def test_authorize_before_stop(self):
        self.intent()
        self.change('authorize')
        self.change('stop')
        self.assertTrue(self.s['unresolved'])
        with self.assertRaises(Hold):
            self.change('record_start', {'receipt_sha256': '9' * 64})
        with self.assertRaises(Hold):
            self.change('resume')
        with self.assertRaises(Hold):
            self.change('claim', {'lease_seconds': 1})

    def test_restart_and_start_receipt(self):
        self.intent()
        self.change('authorize')
        self.store = Store(self.root)
        self.assertEqual(self.store.get().state, self.s)
        self.change('record_start', {'receipt_sha256': '9' * 64})
        self.assertEqual(Store(self.root).get().state['state'], 'invocation-started')

    def test_exit_requires_start_and_matching_receipts(self):
        self.intent()
        data = self.exit_data()
        for action in (None, 'authorize'):
            if action:
                self.change(action)
            with self.assertRaisesRegex(Hold, '^invalid_transition$'):
                self.change('record_exit', data)
        self.change('record_start', {'receipt_sha256': '9' * 64})
        before = self.tree_bytes()
        for field in ('invocation_sha256', 'start_receipt_sha256'):
            with self.subTest(field=field):
                with self.assertRaisesRegex(Hold, '^receipt_mismatch$'):
                    self.change('record_exit', dict(data, **{field: 'b' * 64}))
                self.assertEqual(self.tree_bytes(), before)
        self.change('record_exit', data)
        self.assertEqual(self.s['attempt']['reaped_exit'], data)
        self.assertEqual(self.s['state'], 'invocation-started')
        self.assertFalse(self.s['unresolved'])
        self.assertEqual(Store(self.root).get().state, self.s)
        with self.assertRaisesRegex(Hold, '^invalid_transition$'):
            self.change('record_exit', data)

    def test_exit_schema_types_and_attempt_fences(self):
        self.started()
        data = self.exit_data()
        invalid = [dict(data, dispatch_operation_id='AAAAAAAA-AAAA-4AAA-8AAA-AAAAAAAAAAAA'),
                   dict(data, dispatch_operation_id='not-a-uuid'),
                   dict(data, invocation_sha256='A' * 64),
                   dict(data, start_receipt_sha256='9' * 63),
                   dict(data, child_exit_sha256='g' * 64),
                   dict(data, exit_code=True), dict(data, exit_code=0.0),
                   dict(data, extra=1)]
        missing = dict(data)
        del missing['exit_code']
        invalid.append(missing)
        before = self.tree_bytes()
        for index, variant in enumerate(invalid):
            with self.subTest(index=index):
                with self.assertRaises(Hold):
                    self.change('record_exit', variant)
                self.assertEqual(self.tree_bytes(), before)
        for fence in (dict(expected_revision=self.s['revision'] - 1),
                      dict(generation=self.s['generation'] + 1),
                      dict(token=uid())):
            with self.assertRaises(Hold):
                self.change('record_exit', data, **fence)
            self.assertEqual(self.tree_bytes(), before)
        self.change('record_exit', dict(data, exit_code=-1))
        self.assertEqual(self.s['attempt']['reaped_exit']['exit_code'], -1)

    def test_exit_rejects_unresolved_started_state(self):
        self.started()
        state = dict(self.s, unresolved=True)
        request = dict(operation_id=uid(), action='record_exit',
                       expected_revision=state['revision'], generation=state['generation'],
                       token=state['attempt']['token'], data=self.exit_data())
        with self.assertRaisesRegex(Hold, '^invalid_transition$'):
            _apply(state, request, {})
        self.assertNotIn('reaped_exit', state['attempt'])

    def test_exit_lost_acknowledgment_reconciles_exact_request(self):
        self.started()
        data = self.exit_data()
        args = dict(operation_id=uid(), expected_revision=self.s['revision'],
                    generation=self.s['generation'], token=self.s['attempt']['token'],
                    data=data)
        def fault(point):
            if point == 'after_commit':
                raise RuntimeError('lost acknowledgment')
        self.store.fault = fault
        with self.assertRaises(Hold):
            self.store.change('record_exit', **args)
        self.store = Store(self.root)
        receipt = self.store.change('record_exit', **args)
        self.assertTrue(receipt.reconciled)
        self.assertEqual(receipt.state['attempt']['reaped_exit'], data)
        before = self.tree_bytes()
        with self.assertRaisesRegex(Hold, '^contradictory_operation$'):
            self.store.change('record_exit', **dict(args, data=dict(data, exit_code=False)))
        self.assertEqual(self.tree_bytes(), before)
        self.s = receipt.state
        self.change('stop')
        replay = self.store.change('record_exit', **args)
        self.assertTrue(replay.reconciled)
        self.assertEqual(replay.state, self.s)
        self.assertTrue(replay.state['stopped'])
        self.assertTrue(replay.state['unresolved'])

    def test_stop_before_exit_rejects_receipt(self):
        self.started()
        data = self.exit_data()
        prior = self.s
        self.change('stop')
        self.assertTrue(self.s['unresolved'])
        with self.assertRaisesRegex(Hold, '^stale_revision_or_generation$'):
            self.store.change('record_exit', operation_id=uid(),
                              expected_revision=prior['revision'],
                              generation=prior['generation'],
                              token=prior['attempt']['token'], data=data)
        with self.assertRaisesRegex(Hold, '^owner_stopped$'):
            self.change('record_exit', data)
        self.assertNotIn('reaped_exit', self.store.get().state['attempt'])

    def test_preintent_stop_explicit_resume(self):
        self.change('claim', {'lease_seconds': 1})
        old = self.s['attempt']['token']
        self.change('stop')
        self.change('resume')
        self.change('claim', {'lease_seconds': 1})
        with self.assertRaises(Hold):
            self.change('stage', {'local_subject_digest': '7' * 64}, token=old)
        with self.assertRaises(Hold):
            self.change('stage', {'local_subject_digest': '7' * 64}, generation=0)

    def test_crash_before_commit_rolls_back(self):
        def fault(point):
            if point == 'before_commit':
                raise RuntimeError('simulated crash')
        self.store.fault = fault
        with self.assertRaises(Hold):
            self.change('claim', {'lease_seconds': 1})
        self.assertEqual(Store(self.root).get().state, self.s)

    def test_lost_receipt_reconciles_exact_operation(self):
        self.intent()
        op = uid()
        args = dict(operation_id=op, expected_revision=self.s['revision'],
                    generation=0, token=self.s['attempt']['token'])
        def fault(point):
            if point == 'after_commit':
                raise RuntimeError('lost receipt')
        self.store.fault = fault
        with self.assertRaises(Hold):
            self.store.change('authorize', **args)
        restarted = Store(self.root)
        receipt = restarted.change('authorize', **args)
        self.assertTrue(receipt.reconciled)
        self.assertEqual(receipt.state['state'], 'submission-authorized')
        with self.assertRaises(Hold):
            restarted.change('intent', **args)
        self.s = receipt.state
        self.store = restarted
        self.change('stop')
        self.assertTrue(restarted.change('authorize', **args).state['stopped'])

    def test_actual_process_death_at_intent_commit(self):
        self.change('claim', {'lease_seconds': 1})
        self.change('stage', {'local_subject_digest': '7' * 64})
        args = dict(operation_id=uid(), expected_revision=self.s['revision'],
                    generation=0, token=self.s['attempt']['token'],
                    data={'intent_sha256': '8' * 64})
        ctx = multiprocessing.get_context('fork')
        p = ctx.Process(target=crash_process,
                        args=(str(self.root), 'intent', args, 'before_commit'))
        p.start()
        p.join(10)
        self.assertEqual(p.exitcode, 23)
        before = self.tree_bytes()
        with self.assertRaises(Hold):
            Store(self.root).get()
        self.assertEqual(before, self.tree_bytes())
        # Orphan rollback journal is intentionally retained, not auto-repaired.
        # Exercise the committed crash in a separate clean admitted store.
        self.root = Path(self.tmp.name) / 'committed'
        self.store = Store(self.root)
        self.s = self.store.admit(self.e).state
        self.change('claim', {'lease_seconds': 1})
        self.change('stage', {'local_subject_digest': '7' * 64})
        args['token'] = self.s['attempt']['token']
        p = ctx.Process(target=crash_process,
                        args=(str(self.root), 'intent', args, 'after_commit'))
        p.start()
        p.join(10)
        self.assertEqual(p.exitcode, 23)
        restarted = Store(self.root, clock=lambda: 1000)
        result = restarted.change('intent', **args)
        self.assertTrue(result.reconciled)
        self.assertEqual(result.state['state'], 'invocation-intent')
        with self.assertRaises(Hold):
            restarted.change('recover', operation_id=uid(), expected_revision=3,
                             generation=0, data={'lease_seconds': 1})

    def test_cross_process_stop_authorize_fence_both_orders(self):
        self.intent()
        ctx = multiprocessing.get_context('fork')
        initial = self.s
        for first in ('stop', 'authorize'):
            root = Path(self.tmp.name) / first
            target = Store(root)
            target.admit(self.e)
            # Independent replay of ordinary setup, preserving genuine tokens.
            state = target.change('claim', operation_id=uid(), expected_revision=0,
                                  generation=0, data={'lease_seconds': 1}).state
            for rev, action, data in [(1, 'stage', {'local_subject_digest': '7' * 64}),
                                      (2, 'intent', {'intent_sha256': '8' * 64})]:
                state = target.change(action, operation_id=uid(), expected_revision=rev,
                                      generation=0, token=state['attempt']['token'], data=data).state
            second = 'authorize' if first == 'stop' else 'stop'
            done, out = ctx.Event(), ctx.Queue()
            def args_for(action, revision):
                return dict(operation_id=uid(), expected_revision=revision,
                            generation=0, token=state['attempt']['token'] if action == 'authorize' else None)
            # Stop second uses the post-authorization revision. Authorization
            # second deliberately uses the pre-stop generation and revision.
            ps = [ctx.Process(target=ordered_process,
                    args=(str(root), first, args_for(first, 3), None, done, out)),
                  ctx.Process(target=ordered_process,
                    args=(str(root), second, args_for(second, 4 if second == 'stop' else 3), done, None, out))]
            for p in reversed(ps):
                p.start()
            for p in ps:
                p.join(10)
                self.assertEqual(p.exitcode, 0)
            results = dict([out.get(timeout=2), out.get(timeout=2)])
            self.assertEqual(results['stop'], 'committed')
            self.assertEqual(results['authorize'], 'held' if first == 'stop' else 'committed')
            final = target.get().state
            self.assertTrue(final['stopped'])
            self.assertTrue(final['unresolved'])
        self.assertEqual(self.store.get().state, initial)

    def test_identity_immutable_and_new_dispatch_separate(self):
        self.assertTrue(self.store.admit(self.e).reconciled)
        changed = json.loads(json.dumps(self.e))
        changed['admission']['dispatch_uuid'] = uid()
        changed['admission_digest'] = digest(changed['admission'])
        before = self.tree_bytes()
        with self.assertRaises(Hold):
            self.store.admit(changed)
        self.assertEqual(before, self.tree_bytes())
        other = Store(Path(self.tmp.name) / 'other').admit(changed).state
        self.assertNotEqual(self.s['job_id'], other['job_id'])

    def test_no_completion_or_unknown_data_endpoint(self):
        self.change('claim', {'lease_seconds': 1})
        for action in ('accepted-subject', 'task-applied', 'review-pending', 'invented'):
            with self.assertRaises(Hold):
                self.change(action)
        with self.assertRaises(Hold):
            self.change('stage', {'local_subject_digest': '7' * 64, 'approved': True})

    def test_envelope_closed_schema_and_scope(self):
        for key, value in [('schema', 2), ('source_scope', ['../private']),
                           ('artifact_sha256', 'bad'), ('extra', True)]:
            e = dict(self.e)
            e[key] = value
            with self.assertRaises(Hold):
                self.store.admit(e)

    def test_unknown_empty_store_not_initialized(self):
        root = Path(self.tmp.name) / 'empty'
        root.mkdir(mode=0o700)
        with self.assertRaises(Hold):
            Store(root).admit(self.e)
        self.assertEqual(list(root.iterdir()), [])

    def test_missing_schema_not_empty(self):
        (self.root / 'store.sqlite').unlink()
        with self.assertRaises(Hold):
            self.store.admit(self.e)
        self.assertFalse((self.root / 'store.sqlite').exists())

    def test_corrupt_partial_data_retained(self):
        for payload in (b'SQLite format 3\x00partial', b'garbage', b''):
            (self.root / 'store.sqlite').write_bytes(payload)
            with self.assertRaises(Hold):
                self.store.get()
            self.assertEqual((self.root / 'store.sqlite').read_bytes(), payload)

    def test_future_schema_retained(self):
        db = sqlite3.connect(self.root / 'store.sqlite')
        db.execute('CREATE TABLE future(value TEXT)')
        db.commit()
        db.close()
        before = self.tree_bytes()
        with self.assertRaises(Hold):
            self.store.admit(self.e)
        self.assertEqual(before, self.tree_bytes())

    def test_partial_orphan_journal_retained(self):
        journal = self.root / 'store.sqlite-journal'
        journal.write_bytes(b'partial journal')
        journal.chmod(0o600)
        before = self.tree_bytes()
        with self.assertRaises(Hold):
            self.store.get()
        self.assertEqual(before, self.tree_bytes())

    def test_event_tamper_and_future_genesis_hold(self):
        db = sqlite3.connect(self.root / 'store.sqlite')
        payload = json.dumps({'schema': 2, 'envelope': self.e}, sort_keys=True,
                             separators=(',', ':'))
        db.execute('UPDATE records SET payload=?,digest=? WHERE n=0',
                   (payload, digest(['0' * 64, json.loads(payload)])))
        db.commit()
        db.close()
        before = self.tree_bytes()
        with self.assertRaises(Hold):
            self.store.get()
        self.assertEqual(before, self.tree_bytes())

    def test_event_hash_tamper_preserved(self):
        self.intent()
        db = sqlite3.connect(self.root / 'store.sqlite')
        db.execute("UPDATE records SET digest=? WHERE n=2", ('0' * 64,))
        db.commit()
        db.close()
        before = self.tree_bytes()
        with self.assertRaises(Hold):
            self.store.get()
        self.assertEqual(before, self.tree_bytes())

    def test_unsafe_storage_symlink_and_modes(self):
        path = self.root / 'store.sqlite'
        target = Path(self.tmp.name) / 'target'
        path.rename(target)
        path.symlink_to(target)
        before = target.read_bytes()
        with self.assertRaises(Hold):
            self.store.get()
        self.assertEqual(before, target.read_bytes())
        path.unlink()
        target.rename(path)
        path.chmod(0o644)
        with self.assertRaises(Hold):
            self.store.get()

    def test_root_alias_resolves_once(self):
        alias = Path(self.tmp.name) / 'alias'
        alias.symlink_to(self.root, target_is_directory=True)
        store = Store(alias)
        alias.unlink()
        alias.symlink_to(Path(self.tmp.name) / 'elsewhere')
        self.assertEqual(store.get().state, self.s)

    def test_unsupported_platform(self):
        with patch(f'{_Store.__module__}.sys.platform', 'win32'):
            with self.assertRaises(Hold):
                Store(self.root)

    def test_legacy_5_field_exit_record_reads_and_replays_unchanged(self):
        self.started()
        legacy = {
            'dispatch_operation_id': uid(),
            'invocation_sha256': self.s['attempt']['intent_sha256'],
            'start_receipt_sha256': self.s['attempt']['receipt_sha256'],
            'child_exit_sha256': 'a' * 64,
            'exit_code': 0,
        }
        op_id = uid()
        first = self.store.change(
            'record_exit', operation_id=op_id,
            expected_revision=self.s['revision'],
            generation=self.s['generation'],
            token=self.s['attempt']['token'],
            data=legacy,
        )
        self.assertEqual(first.state['attempt']['reaped_exit'], legacy)
        reopened = Store(self.root).get().state
        self.assertEqual(reopened['attempt']['reaped_exit'], legacy)
        replay = Store(self.root).change(
            'record_exit', operation_id=op_id,
            expected_revision=self.s['revision'],
            generation=self.s['generation'],
            token=self.s['attempt']['token'],
            data=legacy,
        )
        self.assertTrue(replay.reconciled)
        self.assertEqual(replay.state['attempt']['reaped_exit'], legacy)
    def test_apply_intent_and_record_applied_transitions(self):
        self.started()
        apply_op = uid()
        rec_op = uid()
        intent_data = dict(decision_sha256='b' * 64, review_head='c' * 64,
                           subject_digest='7' * 64, apply_operation_id=apply_op,
                           record_operation_id=rec_op,
                           snapshot_dir=f"{apply_op}.{'0' * 32}")
        # Generic Store.change must refuse apply_intent and record_applied.
        with self.assertRaisesRegex(Hold, '^unsupported_transition$'):
            self.change('apply_intent', intent_data)
        with self.assertRaisesRegex(Hold, '^unsupported_transition$'):
            self.change('record_applied', {'apply_receipt_sha256': 'd' * 64,
                                           'apply_operation_id': apply_op})
        # Direct _apply_intent without verification must hold.
        with self.assertRaisesRegex(Hold, '^verification_required$'):
            self.store._apply_intent(
                operation_id=apply_op, expected_revision=self.s['revision'],
                generation=0, token=self.s['attempt']['token'], data=intent_data)
        with self.assertRaisesRegex(Hold, '^verification_required$'):
            self.store._apply_intent(
                operation_id=apply_op, expected_revision=self.s['revision'],
                generation=0, token=self.s['attempt']['token'], data=intent_data,
                verify=None)
        with self.assertRaisesRegex(Hold, '^invalid_transition$'):
            self.store._apply_intent(
                operation_id=apply_op, expected_revision=self.s['revision'],
                generation=0, token=self.s['attempt']['token'], data=intent_data,
                verify=lambda s: True)
        self.change('record_exit', dict(self.exit_data(), exit_code=1))
        with self.assertRaisesRegex(Hold, '^invalid_transition$'):
            self.store._apply_intent(
                operation_id=apply_op, expected_revision=self.s['revision'],
                generation=0, token=self.s['attempt']['token'], data=intent_data,
                verify=lambda s: True)

        # Fresh store with exit_code == 0
        self.root = Path(self.tmp.name) / 'apply_ok'
        self.store = Store(self.root, clock=lambda: self.now)
        self.s = self.store.admit(self.e).state
        self.started()
        self.change('record_exit', self.exit_data())
        with self.assertRaisesRegex(Hold, '^invalid_transition$'):
            self.store._record_applied(
                operation_id=rec_op, expected_revision=self.s['revision'],
                generation=0, token=self.s['attempt']['token'],
                data={'apply_receipt_sha256': 'd' * 64, 'apply_operation_id': apply_op})
        # Verification returning False or None must hold with verification_refused.
        for bad_ret in (False, None):
            with self.assertRaisesRegex(Hold, '^verification_refused$'):
                self.store._apply_intent(
                    operation_id=apply_op, expected_revision=self.s['revision'],
                    generation=0, token=self.s['attempt']['token'], data=intent_data,
                    verify=lambda s, r=bad_ret: r)
        # Mismatched subject_digest or apply_operation_id must hold.
        with self.assertRaisesRegex(Hold, '^subject_digest_mismatch$'):
            self.store._apply_intent(
                operation_id=apply_op, expected_revision=self.s['revision'],
                generation=0, token=self.s['attempt']['token'],
                data=dict(intent_data, subject_digest='e' * 64),
                verify=lambda s: True)
        with self.assertRaisesRegex(Hold, '^operation_identity_mismatch$'):
            self.store._apply_intent(
                operation_id=apply_op, expected_revision=self.s['revision'],
                generation=0, token=self.s['attempt']['token'],
                data=dict(intent_data, apply_operation_id=uid()),
                verify=lambda s: True)

        self.s = self.store._apply_intent(
            operation_id=apply_op, expected_revision=self.s['revision'],
            generation=0, token=self.s['attempt']['token'], data=intent_data,
            verify=lambda s: True).state
        self.assertEqual(self.s['state'], 'apply-intent')
        self.assertEqual(self.s['attempt']['apply_intent'], intent_data)
        # Reserved record_operation_id cannot be used by another action or wrong binding.
        with self.assertRaisesRegex(Hold, '^operation_identity_reuse$'):
            self.store.change('stop', operation_id=rec_op,
                              expected_revision=self.s['revision'], generation=0)
        with self.assertRaisesRegex(Hold, '^operation_identity_mismatch$'):
            self.store._record_applied(
                operation_id=uid(), expected_revision=self.s['revision'],
                generation=0, token=self.s['attempt']['token'],
                data={'apply_receipt_sha256': 'd' * 64, 'apply_operation_id': apply_op})

        self.s = self.store._record_applied(
            operation_id=rec_op, expected_revision=self.s['revision'],
            generation=0, token=self.s['attempt']['token'],
            data={'apply_receipt_sha256': 'd' * 64, 'apply_operation_id': apply_op}).state
        self.assertEqual(self.s['state'], 'applied')
        self.assertEqual(self.s['attempt']['apply_receipt_sha256'], 'd' * 64)
        for terminal_action in ('suspend', 'stop'):
            with self.assertRaisesRegex(Hold, '^invalid_transition$'):
                self.change(terminal_action)

    def test_suspend_and_stop_from_apply_intent_mark_unresolved(self):
        for action in ('suspend', 'stop'):
            root = Path(self.tmp.name) / f'apply_{action}'
            self.store = Store(root, clock=lambda: self.now)
            self.s = self.store.admit(self.e).state
            self.started()
            self.change('record_exit', self.exit_data())
            apply_op = uid()
            self.s = self.store._apply_intent(
                operation_id=apply_op, expected_revision=self.s['revision'],
                generation=0, token=self.s['attempt']['token'],
                data=dict(decision_sha256='b' * 64, review_head='c' * 64,
                          subject_digest='7' * 64, apply_operation_id=apply_op,
                          record_operation_id=uid(),
                          snapshot_dir=f"{apply_op}.{'0' * 32}"),
                verify=lambda s: True).state
            self.change(action)
            self.assertEqual(self.s['state'], 'suspended')
            self.assertTrue(self.s['unresolved'])

    def test_record_applied_exact_replay_reconciles_and_conflicting_retry_holds(self):
        self.started()
        self.change('record_exit', self.exit_data())
        apply_op = uid()
        rec_op = uid()
        intent_rev = self.s['revision']
        self.s = self.store._apply_intent(
            operation_id=apply_op, expected_revision=intent_rev,
            generation=0, token=self.s['attempt']['token'],
            data=dict(decision_sha256='b' * 64, review_head='c' * 64,
                      subject_digest='7' * 64, apply_operation_id=apply_op,
                      record_operation_id=rec_op,
                      snapshot_dir=f"{apply_op}.{'0' * 32}"),
            verify=lambda s: True).state
        rec_rev = self.s['revision']
        tok = self.s['attempt']['token']
        first = self.store._record_applied(
            operation_id=rec_op, expected_revision=rec_rev,
            generation=0, token=tok,
            data={'apply_receipt_sha256': 'd' * 64, 'apply_operation_id': apply_op})
        self.assertFalse(first.reconciled)
        self.assertEqual(first.state['state'], 'applied')

        replay = self.store._record_applied(
            operation_id=rec_op, expected_revision=rec_rev,
            generation=0, token=tok,
            data={'apply_receipt_sha256': 'd' * 64, 'apply_operation_id': apply_op})
        self.assertTrue(replay.reconciled)
        self.assertEqual(replay.state['state'], 'applied')
        self.assertEqual(replay.state['attempt']['apply_receipt_sha256'], 'd' * 64)

        with self.assertRaisesRegex(Hold, '^contradictory_operation$'):
            self.store._record_applied(
                operation_id=rec_op, expected_revision=rec_rev,
                generation=0, token=tok,
                data={'apply_receipt_sha256': 'e' * 64, 'apply_operation_id': apply_op})


    def test_terminal_reserve_admits_1022_rows_and_holds_1023_before_effect(self):
        apply_op, rec_op = uid(), uid()
        for rows, admitted in ((1022, True), (1023, False)):
            with self.subTest(rows=rows):
                root = Path(self.tmp.name) / f'history-{rows}'
                store = Store(root, clock=lambda: self.now)
                s = store.admit(self.e).state
                # genesis + six attempt events (claim, stage, intent, authorize,
                # record_start, record_exit) + padding = rows before apply_intent.
                pads = rows - 7
                actions = ['stop', 'stop', 'resume'] if pads % 2 else []
                actions += ['stop', 'resume'] * ((pads - len(actions)) // 2)
                _append_history(store, actions)
                s = store.get().state
                for action, data in (
                    ('claim', {'lease_seconds': 1000}),
                    ('stage', {'local_subject_digest': '7' * 64}),
                    ('intent', {'intent_sha256': '8' * 64}),
                    ('authorize', None),
                    ('record_start', {'receipt_sha256': '9' * 64}),
                    ('record_exit', dict(self.exit_data())),
                ):
                    kwargs = dict(operation_id=uid(), expected_revision=s['revision'],
                                  generation=s['generation'], data=data)
                    if action not in ('stop', 'resume', 'claim', 'recover'):
                        kwargs['token'] = s['attempt']['token']
                    s = store.change(action, **kwargs).state
                intent = dict(decision_sha256='b' * 64, review_head='c' * 64,
                              subject_digest='7' * 64, apply_operation_id=apply_op,
                              record_operation_id=rec_op,
                              snapshot_dir=f"{apply_op}.{'0' * 32}")
                effect_calls = []
                if admitted:
                    s = store._apply_intent(
                        operation_id=apply_op, expected_revision=s['revision'],
                        generation=s['generation'], token=s['attempt']['token'],
                        data=intent, verify=lambda st: effect_calls.append(st) or True).state
                    self.assertEqual(s['state'], 'apply-intent')
                    s = store._record_applied(
                        operation_id=rec_op, expected_revision=s['revision'],
                        generation=s['generation'], token=s['attempt']['token'],
                        data={'apply_receipt_sha256': 'd' * 64, 'apply_operation_id': apply_op}).state
                    self.assertEqual(s['state'], 'applied')
                    with store._locked() as (db, _):
                        self.assertEqual(db.execute('SELECT count(*) FROM records').fetchone()[0], 1024)
                else:
                    with self.assertRaisesRegex(Hold, '^storage_reserve_unavailable$'):
                        store._apply_intent(
                            operation_id=apply_op, expected_revision=s['revision'],
                            generation=s['generation'], token=s['attempt']['token'],
                            data=intent, verify=lambda st: effect_calls.append(st) or True)
                    self.assertEqual(effect_calls, [])
                    durable = store.get().state
                    self.assertEqual(durable['state'], 'invocation-started')
                    with store._locked() as (db, _):
                        self.assertEqual(db.execute('SELECT count(*) FROM records').fetchone()[0], 1023)

    def test_apply_intent_physical_sqlite_page_boundary(self):
        from . import review_jobs as rj
        # Fill SQLite pages to a page boundary while keeping sum(length(payload))
        # well below _MAX_BYTES // 2 (4 MiB), then verify apply_intent holds when
        # intent + worst-case terminal exceeds max_page_count, and both terminal
        # writes (record_applied and suspend) succeed when +1 page is available.
        with tempfile.TemporaryDirectory() as tmp:
            for terminal in ('record_applied', 'suspend'):
                root = Path(tmp) / f'boundary-{terminal}'
                store = Store(root, clock=lambda: self.now)
                env = dict(self.e, parent_ref='parent-' + ('x' * 900))
                s = store.admit(env).state
                # Add stop/resume pairs before claim until page_count increments,
                # so the last page is nearly full.
                with store._locked() as (db, _):
                    start_pages = db.execute('PRAGMA page_count').fetchone()[0]
                while True:
                    s = store.change('stop', operation_id=uid(), expected_revision=s['revision'],
                                     generation=s['generation']).state
                    s = store.change('resume', operation_id=uid(), expected_revision=s['revision'],
                                     generation=s['generation']).state
                    with store._locked() as (db, _):
                        cur_pages = db.execute('PRAGMA page_count').fetchone()[0]
                    if cur_pages > start_pages:
                        break
                for action, data in (
                    ('claim', {'lease_seconds': 1000}),
                    ('stage', {'local_subject_digest': '7' * 64}),
                    ('intent', {'intent_sha256': '8' * 64}),
                    ('authorize', None),
                    ('record_start', {'receipt_sha256': '9' * 64}),
                    ('record_exit', dict(self.exit_data())),
                ):
                    kwargs = dict(operation_id=uid(), expected_revision=s['revision'],
                                  generation=s['generation'], data=data)
                    if action != 'claim':
                        kwargs['token'] = s['attempt']['token']
                    s = store.change(action, **kwargs).state
                # Now step until adding 1 more pair would spill, or test at cur_pages:
                # keep adding pairs until only <700 bytes remain on the last page.
                orig_connect = rj.sqlite3.connect
                cap_pages = [cur_pages]

                class _CappedConn:
                    def __init__(self, inner):
                        self._inner = inner

                    def execute(self, sql, *args, **kwargs):
                        if sql == 'PRAGMA max_page_count=1024':
                            return self._inner.execute(f'PRAGMA max_page_count={cap_pages[0]}')
                        return self._inner.execute(sql, *args, **kwargs)

                    def __getattr__(self, name):
                        return getattr(self._inner, name)

                def capped_connect(*args, **kwargs):
                    return _CappedConn(orig_connect(*args, **kwargs))

                apply_op = uid()
                rec_op = uid()
                intent = dict(decision_sha256='b' * 64, review_head='c' * 64,
                              subject_digest='7' * 64, apply_operation_id=apply_op,
                              record_operation_id=rec_op,
                              snapshot_dir=f"{apply_op}.{'0' * 32}")

                with patch.object(rj.sqlite3, 'connect', side_effect=capped_connect):
                    # Advance until cur_pages has < intent+terminal space left.
                    for _ in range(30):
                        with store._locked() as (db, _):
                            before_pages = db.execute('PRAGMA page_count').fetchone()[0]
                        cap_pages[0] = before_pages
                        # Probe without committing by checking if +2 rows fit in before_pages:
                        # if we stop/resume until before_pages would overflow on apply_intent+terminal,
                        # we hit storage_reserve_unavailable.
                        calls = []
                        try:
                            st = store._apply_intent(
                                operation_id=apply_op, expected_revision=s['revision'],
                                generation=s['generation'], token=s['attempt']['token'],
                                data=intent, verify=lambda x: calls.append(x) or True).state
                            # If it fit in before_pages, verify terminal ALSO fits in before_pages!
                            if terminal == 'record_applied':
                                st = store._record_applied(
                                    operation_id=rec_op, expected_revision=st['revision'],
                                    generation=st['generation'], token=st['attempt']['token'],
                                    data={'apply_receipt_sha256': 'd' * 64,
                                          'apply_operation_id': apply_op}).state
                                self.assertEqual(st['state'], 'applied')
                            else:
                                st = store.change(
                                    'suspend', operation_id=uid(), expected_revision=st['revision'],
                                    generation=st['generation'], token=st['attempt']['token']).state
                                self.assertEqual(st['state'], 'suspended')
                            break
                        except Hold as exc:
                            self.assertEqual(str(exc), 'storage_reserve_unavailable')
                            self.assertEqual(calls, [])
                            cap_pages[0] = before_pages + 1
                            st = store._apply_intent(
                                operation_id=apply_op, expected_revision=s['revision'],
                                generation=s['generation'], token=s['attempt']['token'],
                                data=intent, verify=lambda x: calls.append(x) or True).state
                            self.assertEqual(len(calls), 1)
                            if terminal == 'record_applied':
                                st = store._record_applied(
                                    operation_id=rec_op, expected_revision=st['revision'],
                                    generation=st['generation'], token=st['attempt']['token'],
                                    data={'apply_receipt_sha256': 'd' * 64,
                                          'apply_operation_id': apply_op}).state
                                self.assertEqual(st['state'], 'applied')
                            else:
                                st = store.change(
                                    'suspend', operation_id=uid(), expected_revision=st['revision'],
                                    generation=st['generation'], token=st['attempt']['token']).state
                                self.assertEqual(st['state'], 'suspended')
                            break

    def test_r17_store_reentry_during_before_commit_rejected(self):
        reentry_errors = []

        def fault(point):
            if point == 'before_commit':
                try:
                    store.get()
                except Hold as exc:
                    reentry_errors.append(str(exc))

        store = Store(Path(self.tmp.name) / 'reentry', fault=fault)
        s = store.admit(self.e).state
        reentry_errors.clear()
        s = store.change(
            'claim', operation_id=uid(), expected_revision=s['revision'],
            generation=s['generation'], data={'lease_seconds': 1000}).state
        self.assertEqual(reentry_errors, ['store_reentry'])
        self.assertEqual(s['state'], 'claimed')
        self.assertEqual(store.get().state['state'], 'claimed')

        # Also verify public reentry is rejected when _hold_fence is active.
        reentry_errors.clear()
        with store._hold_fence():
            s2 = store._change(
                'stage', operation_id=uid(), expected_revision=s['revision'],
                generation=s['generation'], token=s['attempt']['token'],
                data={'local_subject_digest': '7' * 64}).state
        self.assertEqual(reentry_errors, ['store_reentry'])
        self.assertEqual(s2['state'], 'staged')
        self.assertEqual(store.get().state['state'], 'staged')

    def test_apply_intent_sqlite_full_with_sealed_exit_surfaces_reserve_unavailable(self):
        from . import review_jobs as rj
        root = Path(self.tmp.name) / 'sealed-exit-full'
        store = Store(root, clock=lambda: self.now)
        env = dict(self.e, parent_ref='parent-' + ('x' * 900))
        s = store.admit(env).state
        with store._locked() as (db, _):
            start_pages = db.execute('PRAGMA page_count').fetchone()[0]
        while True:
            s = store.change('stop', operation_id=uid(), expected_revision=s['revision'],
                             generation=s['generation']).state
            s = store.change('resume', operation_id=uid(), expected_revision=s['revision'],
                             generation=s['generation']).state
            with store._locked() as (db, _):
                if db.execute('PRAGMA page_count').fetchone()[0] > start_pages:
                    break
        exit_rec = self.exit_data()
        self.assertEqual(
            set(exit_rec),
            {'dispatch_operation_id', 'invocation_sha256', 'start_receipt_sha256',
             'child_exit_sha256', 'exit_code', 'stdout_bytes', 'stdout_sha256',
             'stderr_bytes', 'stderr_sha256'},
        )
        for action, data in (
            ('claim', {'lease_seconds': 1000}),
            ('stage', {'local_subject_digest': '7' * 64}),
            ('intent', {'intent_sha256': '8' * 64}),
            ('authorize', None),
            ('record_start', {'receipt_sha256': '9' * 64}),
            ('record_exit', exit_rec),
        ):
            kwargs = dict(operation_id=uid(), expected_revision=s['revision'],
                          generation=s['generation'], data=data)
            if action != 'claim':
                kwargs['token'] = s['attempt']['token']
            s = store.change(action, **kwargs).state

        with store._locked() as (db, _):
            before_pages = db.execute('PRAGMA page_count').fetchone()[0]

        orig_connect = rj.sqlite3.connect
        cap_pages = [before_pages]

        class _CappedConn:
            def __init__(self, inner):
                self._inner = inner

            def execute(self, sql, *args, **kwargs):
                if sql == 'PRAGMA max_page_count=1024':
                    return self._inner.execute(f'PRAGMA max_page_count={cap_pages[0]}')
                return self._inner.execute(sql, *args, **kwargs)

            def __getattr__(self, name):
                return getattr(self._inner, name)

        apply_op = uid()
        rec_op = uid()
        intent = dict(decision_sha256='b' * 64, review_head='c' * 64,
                      subject_digest='7' * 64, apply_operation_id=apply_op,
                      record_operation_id=rec_op,
                      snapshot_dir=f"{apply_op}.{'0' * 32}")
        calls = []
        with patch.object(rj.sqlite3, 'connect', side_effect=lambda *a, **kw: _CappedConn(orig_connect(*a, **kw))):
            with self.assertRaisesRegex(Hold, '^storage_reserve_unavailable$'):
                store._apply_intent(
                    operation_id=apply_op, expected_revision=s['revision'],
                    generation=s['generation'], token=s['attempt']['token'],
                    data=intent, verify=lambda x: calls.append(x) or True)
            self.assertEqual(calls, [])
            self.assertEqual(store.get().state['state'], 'invocation-started')
            cap_pages[0] = before_pages + 1
            st = store._apply_intent(
                operation_id=apply_op, expected_revision=s['revision'],
                generation=s['generation'], token=s['attempt']['token'],
                data=intent, verify=lambda x: calls.append(x) or True).state
            self.assertEqual(st['state'], 'apply-intent')
            self.assertEqual(len(calls), 1)
            st = store._record_applied(
                operation_id=rec_op, expected_revision=st['revision'],
                generation=st['generation'], token=st['attempt']['token'],
                data={'apply_receipt_sha256': 'd' * 64, 'apply_operation_id': apply_op}).state
            self.assertEqual(st['state'], 'applied')


if __name__ == '__main__':
    unittest.main()
