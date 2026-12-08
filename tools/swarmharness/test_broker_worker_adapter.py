"""Real multiprocess/disk falsifiers for the broker-worker dispatch adapter.

Every case uses a fake gate script, a fake short-lived child executable and
real job stores, invocation storage, journals and procfs identity reads. No
model, network, credential, queue or real harness operation. Scratch stays
on the disk-backed user scratchpad, never the platform /tmp.
"""
from dataclasses import asdict
import gc
import hashlib
import json
import multiprocessing
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
from unittest import mock
import unittest
import uuid
import warnings

from . import review_invocation as invocation
from . import review_jobs as jobs
from . import review_policy as policy_module
from . import review_stage
from . import swarmconfig as sc
from . import worker_entry as entry
from . import broker_worker_adapter as adapter
from .review_completion import Admission
from .auth_run_admission import AdmissionController, _test_only_unbound_admission
from .auth_run_lease import LeaseState, LeaseStore
from .native_auth_observation import (
    TrustedAcquisitionLog,
    TrustedProducer,
    observe_native_auth,
    register_provenance_verifier,
    seal_report,
)
from .test_id_fixtures import fixture_binding, mint_attempt_id
from .test_review_jobs import envelope as base_envelope
from .test_review_policy import fixture as policy_fixture

READBACK = json.dumps(dict(model='example-model-1', provider='example-provider',
                           effort='high')).encode()

CHILD = ('import json,sys\n'
         'from pathlib import Path\n'
         'Path(sys.argv[1]).open("ab").write(b"one\\n")\n'
         'Path(sys.argv[2]).open("wb").write(sys.stdin.buffer.read())\n'
         'sys.stdout.write(sys.argv[3])\n')


def uid():
    return str(uuid.uuid4())


def reap(process):
    process.kill()
    process.wait()


class DispatchTests(unittest.TestCase):
    def setUp(self):
        base = Path.home() / '.yggterm/scratchpad/broker-join-tests'
        base.mkdir(parents=True, exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(dir=base)
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.workspace = self.base / 'workspace'
        self.workspace.mkdir(mode=0o700)
        self.marker = self.base / 'marker'
        self.stdin = self.base / 'stdin'
        self.stdin.write_bytes(b'invented review input')
        self.stdin.chmod(0o400)
        self.policy_state = self.base / 'policy-state'
        self.live = self.base / 'unused.yaml'
        self.activate(policy_fixture())
        self.gate = self.base / 'memory-gate.py'
        self.gate.write_text('import sys\n'
            'sys.stdout.write(\'{"status":"ok","harness":"example",'
            '"namespace":"-example","conflicts":0,"missing_objects":0}\')\n')
        self.gate.chmod(0o600)
        self.controller = self.base / 'controller'
        self.controller.mkdir(mode=0o700)
        (self.base / 'invocation').mkdir(mode=0o700)
        self.options = self.prepare()

    def activate(self, cfg):
        receipt = sc.accept(cfg, proposed_by='owner', state_dir=self.policy_state,
                            change_id=cfg['identity']['change_id'])
        assert receipt['decision'] == 'accepted', receipt

    def prepare(self, readback=READBACK, requested=None):
        selection = policy_module.observe_default_editor(
            self.policy_state, self.live, 'example-host')
        admitted = Admission(1, 'example-task', uid(), '1' * 64,
            ('source only',), 'example-worker', uid(), selection.editor_identity,
            selection.editor_binding_digest, selection.config_digest, 0)
        admitted_dict = asdict(admitted)
        job = base_envelope()
        job['admission'] = admitted_dict
        job['admission_digest'] = admitted.digest
        job['protocol'] = review_stage.PROTOCOL
        unique = uid()[:8]
        store = jobs.Store(self.base / ('job-' + unique))
        store.admit(job)
        # the attempt is minted by the lease authority the managed tests reserve at
        authority = LeaseStore(self.base / 'example-leases.sqlite', pin_authority=True)
        authority.initialize(1, 0)
        state = store.change('claim', operation_id=uid(), expected_revision=0,
            generation=0, attempt_id=mint_attempt_id(authority),
            data=dict(lease_seconds=300)).state
        store.change('stage', operation_id=uid(), expected_revision=1,
            token=state['attempt']['token'], generation=0,
            data=dict(local_subject_digest='7' * 64))
        gate = entry.Gate('example', '-example', str(self.gate),
                          hashlib.sha256(self.gate.read_bytes()).hexdigest())
        (self.base / ('invocation-' + unique)).mkdir(mode=0o700)
        dispatcher = adapter.Dispatcher(self.controller,
            broker=invocation.Broker(self.base / ('invocation-' + unique),
                worker_workspace=self.workspace, qualified_local=True),
            policy_refs=dict(state_dir=str(self.policy_state),
                             live_yaml=str(self.live), host_ref='example-host'),
            gate=gate)
        self.store, self.dispatcher, self.selection = store, dispatcher, selection
        command = [sys.executable, '-I', '-c', CHILD, str(self.marker),
                   str(self.base / 'stdin-echo'), readback.decode()]
        return dict(operation_id=uid(), expected_revision=2,
                    token=state['attempt']['token'], generation=0, command=command,
                    environment=dict(PATH='/usr/bin:/bin'), cwd=str(self.workspace),
                    stdin_path=str(self.stdin),
                    requested=requested or dict(model='example-model-1',
                        provider='example-provider', effort='high'))

    def dispatch(self, **changes):
        values = dict(self.options)
        if 'admission' in changes and getattr(self, 'lease_job', None) is not None:
            values['lease_job_id'] = self.lease_job
        values.update(changes)
        return self.dispatcher.dispatch(self.store, **values)

    def test_dispatch_finally_reaps_unclaimed_child(self):
        child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])
        self.addCleanup(lambda: child.poll() is None and reap(child))

        def interrupted(*args, **kwargs):
            invocation._register_pending_child(child)
            raise RuntimeError('fixture')

        with mock.patch.object(self.dispatcher, '_dispatch', side_effect=interrupted):
            with self.assertRaises(adapter.Hold):
                self.dispatch()
        self.assertIsNotNone(child.returncode)

    def stop(self):
        state = self.store.get().state
        return self.store.change('stop', operation_id=uid(),
            expected_revision=state['revision'], generation=state['generation'])

    def set_gate(self, body):
        self.gate.write_text(body)
        self.gate.chmod(0o600)
        self.dispatcher.gate = entry.Gate('example', '-example', str(self.gate),
            hashlib.sha256(self.gate.read_bytes()).hexdigest())

    # ------------------------------------------------------------------ flow

    def managed_dispatch(self):
        # Wall-clock epoch: the start barrier enforces the activation deadline with time.time().
        now = int(time.time())
        state = self.store.get().state
        lease = LeaseStore(self.base / 'example-leases.sqlite', pin_authority=True)
        lease.initialize(1, 0)
        controller = _test_only_unbound_admission(lease)
        binding = dict(binding_id='example-binding', provider='openai',
                       account_id='example-account', host_id='example-host',
                       pool_id='example-pool', harness='codex')
        packet = dict(current=binding['binding_id'], candidates=[binding], pool_witnesses=[],
                      observations=[dict(binding, auth='valid', capacity='available',
                                          observed_at=now, valid_until=now + 30, reset_at=None)],
                      slots={binding['binding_id']: 'example-private-slot'},
                      policy_revision=1, stop_generation=0)
        attempt = state['attempt']['attempt_id']
        self.lease_job = controller.canonical_job_id(
            attempt, packet, review_job_id=state['job_id'],
            producer_code=None, producer_instance_id=None)
        reserved = controller.reserve(
            attempt, self.lease_job, packet, review_job_id=state['job_id'],
            binding=fixture_binding(attempt, self.lease_job, state['job_id']))
        self.assertTrue(reserved.reservation.ok)
        obs_now = reserved.reservation.lease.challenge_issued_at
        chal = reserved.reservation.lease.activation_challenge
        fp = hashlib.sha256(f"sub:{binding['account_id']}".encode()).hexdigest()[:16]
        acq_log = TrustedAcquisitionLog(clock=lambda: obs_now)

        def _produce(b, *, activation=None, acquisition_log=None):
            payload = {
                'ok': True, 'auth': 'valid',
                'windows': {
                    'five_hour': {'used_fraction': 0.1, 'reset_at': now + 18000},
                    'weekly': {'used_percent': 10.0, 'reset_at': now + 604800},
                },
            }
            prov = {
                'producer_code': 'codex_ro', 'source': 'codex_readonly_status',
                'observed_at': obs_now, 'scope': 'account', 'status_only': False,
                'billing_tier': 'subscription', 'group': 'codex-default',
                'account_id': b['account_id'], 'host_id': b['host_id'], 'pool_id': b['pool_id'],
                'account_fingerprint': fp,
            }
            if activation is not None and acquisition_log is not None:
                prov['acquisition_id'] = acquisition_log.append(nonce=activation['challenge'], payload=payload,
                    observed_at=prov['observed_at'], binding_id=b['binding_id'],
                    account_fingerprint=prov['account_fingerprint'])['acquisition_id']
            return {'identity': dict(b), 'provenance': prov, 'payload': payload}

        self._managed_activation = observe_native_auth(
            binding,
            producer_code='codex_ro',
            trusted_producers={'codex_ro': TrustedProducer(_produce, acq_log)},
            provenance_verifier=register_provenance_verifier(lambda env, c, b, *, activation=None, acquisition_log=None: (
                lambda acq_id, rec: {
                    'verified': True,
                    'report_seal': seal_report(env['identity'], env['provenance'], env['payload']),
                    'account_fingerprint': fp, 'host_id': b['host_id'], 'trust_class': c.trust_class,
                    'lease_id': activation['lease_id'],
                    'lease_expires_at': activation['expires_at'],
                    'acquisition_id': acq_id,
                    **({'nonce': rec['nonce'], 'acquired_at': rec['acquired_at'], 'payload_sha256': rec['payload_sha256']} if rec else {}),
                }
            )(
                env['provenance'].get('acquisition_id'),
                acquisition_log.lookup(env['provenance'].get('acquisition_id')) if acquisition_log is not None else None,
            )),
            now=obs_now, ttl_s=30,
            lease={'lease_id': attempt, 'binding_id': binding['binding_id'],
                   'account_id': binding['account_id'], 'host_id': binding['host_id'],
                   'active': True, 'expires_at': now + 30},
            purpose='activation', activation_challenge=chal,
            requested_group='codex-default', requested_plan='subscription',
        )
        return lease, controller, packet, attempt

    def test_managed_authority_pin_preserves_legacy_path_resolution(self):
        first = self.base / 'authority-a.sqlite'
        second = self.base / 'authority-b.sqlite'
        LeaseStore(first).initialize(1, 0)
        LeaseStore(second).initialize(2, 0)
        alias = self.base / 'authority-alias'
        alias.symlink_to(first)
        legacy = LeaseStore(alias)
        managed = LeaseStore(alias, pin_authority=True)
        alias.unlink()
        alias.symlink_to(second)
        self.assertEqual(legacy.get_metadata().policy_revision, 2)
        self.assertEqual(managed.get_metadata().policy_revision, 1)

    def test_managed_dispatch_binds_replays_to_packet_and_authority(self):
        lease, controller, packet, attempt = self.managed_dispatch()
        first = self.dispatch(admission=controller, admission_packet=packet,
                              activation_evidence=self._managed_activation)
        self.assertEqual(first.exit, 0)
        self.assertEqual(lease.get_lease(attempt).state, LeaseState.STARTING)
        self.assertEqual(self.dispatch(admission=controller, admission_packet=packet,
                                       activation_evidence=self._managed_activation), first)
        self.assertEqual(self.dispatcher.recover(self.options['operation_id']), first)
        changed = {**packet, 'slots': {'example-binding': 'other-slot'}}
        another = _test_only_unbound_admission(LeaseStore(self.base / 'other-lease.sqlite', pin_authority=True))
        for values in (
            {},
            dict(admission=controller, admission_packet=changed),
            dict(admission=another, admission_packet=packet),
        ):
            with self.subTest(keys=values.keys()), self.assertRaises(adapter.Hold) as held:
                self.dispatch(**values)
            self.assertEqual(held.exception.code, 'conflicting_operation')
        journal = (self.controller / 'ops' / self.options['operation_id'] / 'journal.jsonl').read_text()
        self.assertNotIn('example-private-slot', journal)
        self.assertNotIn('example-leases.sqlite', journal)
        self.assertEqual(self.marker.read_bytes(), b'one\n')

    def test_managed_dispatch_invalid_pair_has_no_effect(self):
        _, controller, packet, _ = self.managed_dispatch()
        for values in (
            dict(admission=controller), dict(admission_packet=packet),
            dict(admission=object(), admission_packet=packet),
            dict(admission=_test_only_unbound_admission(LeaseStore(self.base / 'unpinned.sqlite')),
                 admission_packet=packet),
            dict(admission=controller, admission_packet={'unexpected': True}),
        ):
            with self.subTest(keys=values.keys()), self.assertRaises(adapter.Hold) as held:
                self.dispatch(**values)
            self.assertEqual(held.exception.detail, {'field': 'admission'})
        self.assertFalse(self.marker.exists())
        self.assertFalse((self.controller / 'ops' / self.options['operation_id']).exists())

    def test_managed_dispatch_uses_snapshot_despite_mutation_in_gate(self):
        _, controller, packet, _ = self.managed_dispatch()

        def authorize(plan, state):
            packet['slots']['example-binding'] = 'changed-after-snapshot'
            return True

        result = self.dispatch(admission=controller, admission_packet=packet,
                               authorize=authorize, activation_evidence=self._managed_activation)
        self.assertEqual(result.exit, 0)
        self.assertEqual(self.marker.read_bytes(), b'one\n')

    def test_one_dispatch_attests_identity_and_never_accepts(self):
        outcome = self.dispatch()
        self.assertEqual(outcome.exit, 0)
        self.assertEqual(self.marker.read_bytes(), b'one\n')
        self.assertEqual((self.base / 'stdin-echo').read_bytes(),
                         b'invented review input')
        self.assertIn(b'"native_session_identity":"UNVERIFIED"',
                      (self.dispatcher.broker.storage.root
                       / 'broker.json').read_bytes())
        result = self.dispatcher.dispatch(self.store, **self.options)
        self.assertEqual(result.result_status, 'ok')
        self.assertEqual(result.attested, self.options['requested'])
        self.assertEqual(result.task_acceptance, 'PENDING')
        self.assertTrue(result.review_ready)
        self.assertEqual(self.store.get().state['state'], 'invocation-started')
        replay = self.dispatcher.recover(self.options['operation_id'])
        self.assertEqual(asdict(replay), asdict(result))
        self.assertEqual(self.marker.read_bytes(), b'one\n')

    def test_waiter_retries_same_exit_receipt_after_transient_store_busy(self):
        changes = []
        change = self.store.change

        def congested(action, **request):
            if action == 'record_exit':
                changes.append(request)
                if len(changes) == 1:
                    raise jobs.Hold('store_busy')
            return change(action, **request)

        with mock.patch.object(self.store, 'change', side_effect=congested):
            outcome = self.dispatch()
        self.assertEqual(outcome.exit, 0)
        self.assertEqual(len(changes), 2)
        self.assertEqual(changes[0], changes[1])
        self.assertEqual(self.marker.read_bytes(), b'one\n')
        attempt = self.store.get().state['attempt']
        self.assertEqual(attempt['reaped_exit'], changes[0]['data'])

    def test_duplicate_call_after_lost_ack_replays_exactly_one_child(self):
        first = self.dispatch()
        second = self.dispatch()
        self.assertEqual(asdict(second), asdict(first))
        rows = adapter.Journal(self.controller / 'ops'
                               / self.options['operation_id']
                               / 'journal.jsonl').read()
        self.assertEqual([row['event'] for row in rows][-1], 'replay')
        self.assertEqual(self.marker.read_bytes(), b'one\n')
        with self.assertRaises(adapter.Hold):
            self.dispatcher.dispatch(self.store, **dict(
                self.options, operation_id=uid()))

    def test_competing_controllers_produce_one_launch_identity(self):
        context = multiprocessing.get_context('fork')
        barrier, output = context.Barrier(2), context.Queue()

        def contender(options, store, dispatcher):
            barrier.wait()
            try:
                outcome = dispatcher.dispatch(store, **options)
                output.put('launched')
            except adapter.Hold as held:
                output.put(held.code)

        workers = [context.Process(target=contender,
                                   args=(self.options, self.store, self.dispatcher))
                   for _ in range(2)]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join(10)
            self.assertEqual(worker.exitcode, 0)
        self.assertEqual(sorted(output.get(timeout=2) for _ in workers),
                         ['dispatch_in_progress', 'launched'])
        self.assertEqual(self.marker.read_bytes(), b'one\n')
        rows = adapter.Journal(self.controller / 'ops'
                               / self.options['operation_id']
                               / 'journal.jsonl').read()
        self.assertEqual(sum(row['event'] == 'child_started' for row in rows), 1)

    def test_policy_hold_or_drift_never_opens_or_spawns(self):
        with self.assertRaises(adapter.Hold) as held:
            self.dispatcher.dispatch(self.store, **dict(
                self.options, operation_id=uid()),
                gate_timeout='slow')
        self.assertEqual(held.exception.code, 'invalid_dispatch_input')
        foreign = adapter.Dispatcher(self.controller,
            broker=self.dispatcher.broker,
            policy_refs=dict(state_dir=str(self.policy_state),
                             live_yaml=str(self.live), host_ref='guessed-host'),
            gate=self.dispatcher.gate)
        operation = uid()
        with self.assertRaises(adapter.Hold) as held:
            foreign.dispatch(self.store, **dict(self.options,
                                                operation_id=operation))
        self.assertEqual(held.exception.code, 'precondition_policy_held')
        self.assertFalse(self.marker.exists())
        self.assertEqual(self.store.get().state['state'], 'staged')
        self.assertFalse((self.controller / 'ops' / operation
                          / 'journal.jsonl').exists())
        cfg = policy_fixture()
        cfg['identity'].update(revision=2, parent_hash=sc.content_hash(cfg),
                               change_id=uid())
        cfg['catalog']['bindings']['b1']['model'] = 'invented-new-model'
        self.activate(cfg)
        with self.assertRaises(adapter.Hold) as held:
            self.dispatcher.dispatch(self.store, **dict(
                self.options, operation_id=uid()))
        self.assertEqual(held.exception.code, 'precondition_policy_held')
        self.assertFalse(self.marker.exists())

    def test_failed_entry_gate_or_verifier_holds_before_any_child(self):
        for body in ['import sys\nsys.exit(1)\n',
                     'import sys\nsys.stdout.write("not json")\n',
                     'import sys\nsys.stdout.write(\'{"status":"ok",'
                     '"harness":"other","namespace":"-example",'
                     '"conflicts":0,"missing_objects":0}\')\n']:
            self.set_gate(body)
            with self.subTest(gate=body[:20]):
                with self.assertRaises(adapter.Hold) as held:
                    self.dispatch()
                self.assertEqual(held.exception.code,
                                 'launch_reconciliation_required')
                self.assertFalse(self.marker.exists())
                self.assertEqual(self.store.get().state['state'], 'staged')
            rows = adapter.Journal(self.controller / 'ops'
                                   / self.options['operation_id']
                                   / 'journal.jsonl').read()
            self.assertTrue(any(row.get('code') == 'entry_gate_held'
                                for row in rows), rows)
        self.prepare_gate_restored()
        with self.assertRaises(adapter.Hold) as held:
            self.dispatch(authorize=lambda plan, state: False)
        self.assertEqual(held.exception.code, 'launch_reconciliation_required')
        self.assertFalse(self.marker.exists())

    def prepare_gate_restored(self):
        self.gate.write_text('import sys\n'
            'sys.stdout.write(\'{"status":"ok","harness":"example",'
            '"namespace":"-example","conflicts":0,"missing_objects":0}\')\n')
        self.gate.chmod(0o600)
        self.dispatcher.gate = entry.Gate('example', '-example', str(self.gate),
            hashlib.sha256(self.gate.read_bytes()).hexdigest())

    def test_crash_boundaries_ambiguously_never_spawn_twice(self):
        context = multiprocessing.get_context('fork')

        def crash_dispatch(options, store, dispatcher, phase):
            def crash(at):
                if at == phase:
                    os._exit(23)
            dispatcher.broker._checkpoint = crash
            try:
                outcome = dispatcher.dispatch(store, **options)
            except adapter.Hold:
                pass

        for phase in ('before_intent', 'after_authorize', 'after_release'):
            with self.subTest(phase=phase):
                fresh = self.prepare()
                worker = context.Process(target=crash_dispatch,
                    args=(fresh, self.store, self.dispatcher, phase))
                worker.start()
                worker.join(6)
                self.assertEqual(worker.exitcode, 23, phase)
                if phase == 'after_release':
                    deadline = time.monotonic() + 3
                    while not self.marker.exists() and time.monotonic() < deadline:
                        time.sleep(.01)
                    self.assertEqual(self.marker.read_bytes(), b'one\n', phase)
                else:
                    time.sleep(.08)
                    self.assertFalse(self.marker.exists(), phase)
                with self.assertRaises(adapter.Hold) as held:
                    self.dispatcher.dispatch(self.store, **fresh)
                self.assertEqual(held.exception.code, 'launch_effect_unresolved')
                if phase == 'after_release':
                    self.assertEqual(self.marker.read_bytes(), b'one\n')
                else:
                    self.assertFalse(self.marker.exists())
                if phase == 'before_intent':
                    with self.assertRaises(adapter.Hold):
                        self.dispatcher.recover(fresh['operation_id'])
                else:
                    recovered = self.dispatcher.recover(fresh['operation_id'])
                    self.assertEqual(recovered.result_status, 'unresolved')
                    self.assertEqual(recovered.native_effect, 'UNKNOWN')

    # ------------------------------------------------------------ evaluation

    def test_missing_or_mismatched_readback_is_unknown_and_not_accepted(self):
        mismatch = self.prepare(readback=json.dumps(dict(
            model='invented-wrong-model', effort='high')).encode())
        outcome = self.dispatcher.dispatch(self.store, **mismatch)
        result = self.dispatcher.dispatch(self.store, **mismatch)
        self.assertEqual(result.result_status, 'not_accepted')
        self.assertEqual(asdict(result), asdict(outcome))
        self.assertIn('attested_model_mismatch', result.reasons)
        self.assertIn('execution_identity_unattested', result.reasons)
        self.assertEqual(result.attested['provider'], 'UNKNOWN')
        self.assertEqual(result.attested['model'], 'invented-wrong-model')
        silent = self.prepare(readback=b'')
        silent_outcome = self.dispatcher.dispatch(self.store, **silent)
        replayed = self.dispatcher.dispatch(self.store, **silent)
        self.assertEqual(replayed.result_status, 'not_accepted')
        self.assertEqual(replayed.attested, dict.fromkeys(
            ('model', 'provider', 'effort'), 'UNKNOWN'))
        self.assertIn('execution_identity_unattested', replayed.reasons)
        self.assertIn('requested_effort_unattested', replayed.reasons)

    def test_unattested_effort_is_a_reason_and_never_ok(self):
        partial = self.prepare(readback=json.dumps(dict(
            model='example-model-1', provider='example-provider')).encode())
        outcome = self.dispatcher.dispatch(self.store, **partial)
        self.assertEqual(outcome.result_status, 'not_accepted')
        self.assertEqual(outcome.attested['effort'], 'UNKNOWN')
        self.assertIn('requested_effort_unattested', outcome.reasons)
        self.assertNotIn('requested_effort_unattested', outcome.warnings)
        replay = self.dispatcher.dispatch(self.store, **partial)
        self.assertEqual(asdict(replay), asdict(outcome))

    def test_nonzero_and_killed_children_are_not_accepted(self):
        script = ('import sys\n'
                  'sys.stdout.write(\'{"model":"example-model-1",'
                  '"provider":"example-provider","effort":"high"}\')\n'
                  'raise SystemExit(3)\n')
        command = [sys.executable, '-I', '-c', script]
        outcome = self.dispatcher.dispatch(self.store, **dict(
            self.options, command=command))
        self.assertEqual(outcome.result_status, 'not_accepted')
        self.assertIn('child_exit_3', outcome.reasons)
        self.assertEqual(outcome.attested, self.options['requested'])
        replay = self.dispatcher.dispatch(self.store, **dict(
            self.options, command=command))
        self.assertEqual(asdict(replay), asdict(outcome))
        sleeper = ('import sys,time\n'
                   'sys.stdout.write(\'{"model":"example-model-1",'
                   '"provider":"example-provider","effort":"high"}\')\n'
                   'time.sleep(30)\n')
        slow = self.prepare()
        slow['wait_timeout'] = 1
        slow['command'] = [sys.executable, '-I', '-c', sleeper]
        outcome = self.dispatcher.dispatch(self.store, **slow)
        self.assertEqual(outcome.result_status, 'not_accepted')
        self.assertIn('supervision_timeout', outcome.reasons)
        self.assertTrue(any(name.startswith('child_signal_')
                            for name in outcome.reasons))

    def test_stop_wins_before_authorization_yields_reaped_blocked_child(self):
        def stop_wins(phase):
            if phase == 'before_authorize':
                self.stop()
        self.dispatcher.broker._checkpoint = stop_wins
        outcome = self.dispatch()
        self.assertIsInstance(outcome, adapter.Outcome)
        self.assertEqual(outcome.result_status, 'not_accepted')
        self.assertIn('child_exit_125', outcome.reasons)
        self.assertFalse(self.marker.exists())
        self.assertTrue(self.store.get().state['stopped'])
        replay = self.dispatcher.recover(self.options['operation_id'])
        self.assertEqual(asdict(replay), asdict(outcome))

    def test_authorization_then_stop_keeps_one_child_and_records_unresolved(self):
        def stop_late(phase):
            if phase == 'after_authorize':
                self.stop()
        self.dispatcher.broker._checkpoint = stop_late
        outcome = self.dispatch()
        self.assertEqual(outcome.result_status, 'not_accepted')
        self.assertTrue(any(name.startswith(
            'submission_authorization_unresolved') for name in outcome.reasons))
        self.assertEqual(self.marker.read_bytes(), b'one\n')
        state = self.store.get().state
        self.assertTrue(state['stopped'])
        self.assertTrue(state['unresolved'])
        replay = self.dispatcher.dispatch(self.store, **self.options)
        self.assertEqual(asdict(replay), asdict(outcome))
        self.assertEqual(self.marker.read_bytes(), b'one\n')

    def test_requested_environment_never_reaches_durable_records(self):
        self.options['environment'] = dict(PATH='/usr/bin:/bin',
                                           EXAMPLE_EPHEMERAL='invented-secret')
        outcome = self.dispatch()
        op_dir = self.controller / 'ops' / self.options['operation_id']
        root = self.dispatcher.broker.storage.root
        for path in [op_dir / 'journal.jsonl', root / 'intent.json',
                     root / 'broker.json']:
            self.assertNotIn(b'invented-secret', path.read_bytes())
    # -------------------------------------------------------------- recovery

    def synthetic_op(self, child, operation=None):
        operation = operation or uid()
        op_dir = self.controller / 'ops' / operation
        op_dir.mkdir(mode=0o700)
        journal = adapter.Journal(op_dir / 'journal.jsonl')
        journal.append('opened', fingerprint='invented-fingerprint',
                       requested=dict(model='example-model-1',
                                      provider='example-provider',
                                      effort='high'),
                       operation_ids=dict(intent=uid(), authorize=uid(),
                                          start=uid()),
                       selection=dict(editor_identity='b1'),
                       gate=dict(harness='example', namespace='-example',
                                 source_sha256='2' * 64))
        journal.append('child_started', child=child,
                       invocation_digest='3' * 64,
                       job_state='4' * 64,
                       broker_evidence=str(self.base / 'invocation'),
                       gate_runs=[])
        return operation

    def identity(self, pid, operation, **changes):
        info = adapter._proc_stat(pid) or (None, None, None)
        values = dict(pid=pid, state=info[0], pgid=info[1], starttime=info[2],
                      boot_id=adapter._boot_id(), operation_id=operation,
                      reaped_by=None)
        values.update(changes)
        return values

    def assert_nonchild_hold_recorded(self, operation):
        """The hold is durable: a recovery_hold row, and no outcome exists."""
        rows = adapter.Journal(self.controller / 'ops' / operation
                               / 'journal.jsonl').read()
        events = [row['event'] for row in rows]
        self.assertNotIn('outcome', events)
        self.assertNotIn('child_exited', events)
        held = [row for row in rows if row['event'] == 'held']
        self.assertTrue(held)
        self.assertEqual(held[-1]['code'], 'recovery_hold')
        self.assertEqual(held[-1]['reason'], 'nonchild_group_lifetime_unprovable')

    def test_recover_refuses_unknown_identity_and_reuse(self):
        own = self.identity(os.getpid(), 'unused')
        for child, expected in [
                (self.identity(os.getpid(), 'unused',
                               pgid=os.getpgid(0) + 7777),
                 'recorded_child_group_mismatch')]:
            operation = self.synthetic_op(child)
            with self.subTest(expected=expected):
                with self.assertRaises(adapter.Hold) as held:
                    self.dispatcher.recover(operation)
                self.assertEqual(held.exception.code, expected)
                self.assertFalse(self.marker.exists())
        # A live process holding the recorded pid with a different start time is not the
        # recorded child: recovery settles durably unresolved instead of holding forever.
        # (cycle 5b: the ORIGINAL group must be gone before a reuse settles, so the
        # recorded group is one that really ended, not this test runner's own group)
        ended = subprocess.Popen(['true'], start_new_session=True)
        ended.wait()
        reused = self.identity(os.getpid(), 'unused', starttime='999', pgid=ended.pid)
        outcome = self.dispatcher.recover(self.synthetic_op(reused), wait_timeout=1)
        self.assertEqual(outcome.result_status, 'unresolved')
        self.assertIn('recorded_child_pid_reused', outcome.reasons)
        self.assertEqual(outcome.child['starttime'], '999')
        self.assertFalse(outcome.review_ready)
        gone = self.identity(2147483647, 'unused',
                             boot_id='invented-other-boot')
        outcome = self.dispatcher.recover(self.synthetic_op(gone))
        self.assertEqual(outcome.result_status, 'not_accepted')
        self.assertIn('controller_lost_exit_unobserved', outcome.reasons)
        self.assertIn('boot_changed', outcome.reasons)
        self.assertIsNone(outcome.exit)
        self.assertFalse(outcome.review_ready)
        self.assertFalse(self.marker.exists())

    def test_boot_change_settles_markerless_started_op_unresolved_even_with_pid_occupied(self):
        # The recorded boot is gone, so the original child cannot be alive; a live
        # process holding the pid now is a stranger. Durable unresolved outcome.
        child = self.identity(os.getpid(), 'unused', boot_id='invented-other-boot')
        operation = self.synthetic_op(child)
        outcome = self.dispatcher.recover(operation)
        self.assertEqual(outcome.result_status, 'unresolved')
        self.assertIn('boot_changed', outcome.reasons)
        self.assertEqual(outcome.child['boot_id'], 'invented-other-boot')
        self.assertFalse(outcome.review_ready)
        self.assertFalse(self.marker.exists())
        rows = adapter.Journal(self.controller / 'ops' / operation / 'journal.jsonl').read()
        self.assertEqual([r['event'] for r in rows].count('outcome'), 1)
        # Replay is stable.
        again = self.dispatcher.recover(operation)
        self.assertEqual(again.result_status, 'unresolved')

    def test_legacy_child_started_without_boot_id_keeps_current_behaviour(self):
        child = self.identity(os.getpid(), 'unused')
        child.pop('boot_id')
        operation = self.synthetic_op(child)
        with self.assertRaises(adapter.Hold) as held:
            self.dispatcher.recover(operation, wait_timeout=0)
        self.assertEqual(held.exception.code, 'recovery_hold')

    def test_child_started_records_the_boot_id(self):
        self.assertEqual(self.identity(os.getpid(), 'x')['boot_id'], adapter._boot_id())
        self.assertIsNotNone(adapter._boot_id())

    def test_replay_uses_journaled_child_exited_after_crash(self):
        context = multiprocessing.get_context('fork')

        def crash_before_outcome(options, store, dispatcher):
            original = adapter.Journal.append

            def patched(target, event, **data):
                if event == 'outcome':
                    os._exit(23)
                return original(target, event, **data)
            adapter.Journal.append = patched
            try:
                dispatcher.dispatch(store, **options)
            finally:
                adapter.Journal.append = original

        worker = context.Process(target=crash_before_outcome,
                                 args=(self.options, self.store,
                                       self.dispatcher))
        worker.start()
        worker.join(10)
        self.assertEqual(worker.exitcode, 23)
        self.assertEqual(self.marker.read_bytes(), b'one\n')
        rows = adapter.Journal(self.controller / 'ops'
                               / self.options['operation_id']
                               / 'journal.jsonl').read()
        events = [row['event'] for row in rows]
        self.assertEqual(events[-1], 'child_exited')
        self.assertNotIn('outcome', events)
        self.assertEqual(events.count('child_started'), 1)
        receipt = self.store.get().state['attempt']['reaped_exit']
        self.assertEqual(receipt['dispatch_operation_id'], self.options['operation_id'])
        self.assertEqual(receipt['child_exit_sha256'], jobs.digest(rows[-1]))
        self.assertEqual(receipt['exit_code'], 0)
        outcome = self.dispatcher.recover(self.options['operation_id'], store=self.store)
        self.assertEqual(outcome.exit, 0)
        self.assertEqual(outcome.result_status, 'ok')
        self.assertNotIn('controller_lost_exit_unobserved', outcome.reasons)
        self.assertNotIn('exit_unobserved', outcome.reasons)
        self.assertTrue(outcome.review_ready)
        replay = self.dispatcher.recover(self.options['operation_id'])
        self.assertEqual(asdict(replay), asdict(outcome))

    def test_recover_holds_surviving_members_after_leader_gone_without_signal(self):
        # With the recorded leader gone, members that merely carry the pgid
        # are not proof of the recorded group's lifetime, so recovery holds
        # and signals nothing. The test then removes its own owned group.
        spawner = subprocess.Popen(
            [sys.executable, '-I', '-c',
             'import subprocess, sys, time\n'
             'subprocess.Popen([sys.executable, "-I", "-c", '
             '"import time;time.sleep(30)"])\n'
             'time.sleep(2)\n'],
            start_new_session=True)
        time.sleep(.5)
        operation = uid()
        identity = self.identity(spawner.pid, operation)
        pgid = identity['pgid']
        spawner.wait()
        self.assertIsNone(adapter._proc_stat(spawner.pid))
        self.assertTrue(adapter._group_running(pgid))
        self.synthetic_op(identity, operation=operation)
        with mock.patch.object(adapter.os, 'killpg') as kill, \
                mock.patch.object(adapter.os, 'kill') as plain_kill:
            with self.assertRaises(adapter.Hold) as held:
                self.dispatcher.recover(operation, wait_timeout=1)
        self.assertFalse(kill.called)
        self.assertFalse(plain_kill.called)
        self.assertEqual(held.exception.code, 'recovery_hold')
        self.assertEqual(held.exception.detail.get('reason'),
                         'nonchild_group_lifetime_unprovable')
        self.assertFalse(held.exception.detail.get('leader_present'))
        self.assert_nonchild_hold_recorded(operation)
        self.assertTrue(adapter._group_running(pgid))
        os.killpg(pgid, signal.SIGKILL)
        deadline = time.monotonic() + 5
        while adapter._group_running(pgid) and time.monotonic() < deadline:
            time.sleep(.02)
        self.assertFalse(adapter._group_running(pgid))

    def test_recover_leader_gone_and_group_empty_converges_without_signal(self):
        spawner = subprocess.Popen([sys.executable, '-I', '-c', 'pass'],
                                   start_new_session=True)
        spawner.wait()
        operation = uid()
        identity = dict(pid=spawner.pid, state='gone', pgid=spawner.pid,
                        starttime='1', boot_id=adapter._boot_id(),
                        operation_id=operation, reaped_by=None)
        self.synthetic_op(identity, operation=operation)
        with mock.patch.object(adapter.os, 'killpg') as kill:
            outcome = self.dispatcher.recover(operation, wait_timeout=1)
        self.assertFalse(kill.called)
        self.assertIn('controller_lost_exit_unobserved', outcome.reasons)
        self.assertNotIn('recovered_killed_after_controller_loss', outcome.reasons)
        self.assertFalse(outcome.review_ready)
        self.assertIsNone(outcome.exit)

    def test_recover_holds_when_group_leader_slot_is_not_the_recorded_child(self):
        sleeper = subprocess.Popen([sys.executable, '-I', '-c',
                                    'import time;time.sleep(30)'],
                                   start_new_session=True)
        self.addCleanup(reap, sleeper)
        gone = self.identity(2147483647, 'unused', pgid=sleeper.pid)
        operation = self.synthetic_op(gone)
        with mock.patch.object(adapter.os, 'killpg') as kill:
            with self.assertRaises(adapter.Hold) as held:
                self.dispatcher.recover(operation, wait_timeout=.05)
        self.assertEqual(held.exception.code, 'recovery_hold')
        self.assertFalse(held.exception.detail.get('leader_present'))
        self.assertFalse(kill.called)
        self.assertTrue(adapter._group_running(sleeper.pid))
        self.assert_nonchild_hold_recorded(operation)

    def test_supervise_refuses_mismatched_leader_and_never_signals_group(self):
        sleeper = subprocess.Popen([sys.executable, '-I', '-c',
                                    'import time;time.sleep(30)'],
                                   start_new_session=True)
        self.addCleanup(reap, sleeper)
        operation = uid()
        journal = adapter.Journal(self.controller / 'ops' / operation
                                  / 'journal.jsonl')
        forged = self.identity(sleeper.pid, operation, starttime='999')
        with self.assertRaises(adapter.Hold) as held:
            self.dispatcher._supervise(journal, None, forged, sleeper,
                                       str(self.base / 'invocation'), (), 1)
        self.assertEqual(held.exception.code, 'recorded_child_pid_reused')
        time.sleep(.2)
        self.assertTrue(adapter._group_running(sleeper.pid))

    def test_group_members_are_drained_while_leader_identity_is_pinned(self):
        spawner = ('import subprocess, sys\n'
                   'sys.stdout.write(\'{"model":"example-model-1",'
                   '"provider":"example-provider","effort":"high"}\')\n'
                   'subprocess.Popen([sys.executable, "-I", "-c", '
                   '"import time;time.sleep(30)"])\n')
        command = [sys.executable, '-I', '-c', spawner]
        outcome = self.dispatcher.dispatch(self.store, **dict(
            self.options, command=command))
        self.assertEqual(outcome.exit, 0)
        self.assertEqual(outcome.result_status, 'ok')
        deadline = time.monotonic() + 5
        while adapter._group_running(outcome.child['pgid']) \
                and time.monotonic() < deadline:
            time.sleep(.02)
        self.assertFalse(adapter._group_running(outcome.child['pgid']))

    def test_recover_live_nonchild_group_holds_with_zero_numeric_signals(self):
        # The recorded leader is alive, but the controller that spawned it is
        # gone. An open pidfd does not reserve the numeric pid or group for a
        # non-child, so recovery observes and holds; it never signals.
        sleeper = subprocess.Popen([sys.executable, '-I', '-c',
                                    'import time;time.sleep(30)'],
                                   start_new_session=True)
        self.addCleanup(reap, sleeper)
        operation = uid()
        operation = self.synthetic_op(self.identity(sleeper.pid, operation),
                                      operation=operation)
        with mock.patch.object(adapter.os, 'killpg') as kill, \
                mock.patch.object(adapter.os, 'kill') as plain_kill:
            with self.assertRaises(adapter.Hold) as held:
                self.dispatcher.recover(operation, wait_timeout=.2)
        self.assertFalse(kill.called)
        self.assertFalse(plain_kill.called)
        self.assertEqual(held.exception.code, 'recovery_hold')
        self.assertEqual(held.exception.detail.get('reason'),
                         'nonchild_group_lifetime_unprovable')
        self.assertTrue(held.exception.detail.get('leader_present'))
        self.assertIsNone(sleeper.poll())
        self.assert_nonchild_hold_recorded(operation)
        self.assertFalse(self.marker.exists())

    def test_nonchild_group_that_empties_on_its_own_converges_without_signal(self):
        # Observation without signals: a group that ends by itself within the
        # bound converges, with the exit still unobserved and not review-ready.
        sleeper = subprocess.Popen([sys.executable, '-I', '-c',
                                    'import time;time.sleep(.5)'],
                                   start_new_session=True)
        self.addCleanup(reap, sleeper)
        operation = self.synthetic_op(self.identity(sleeper.pid, uid()))
        with mock.patch.object(adapter.os, 'killpg') as kill, \
                mock.patch.object(adapter.os, 'kill') as plain_kill:
            outcome = self.dispatcher.recover(operation, wait_timeout=10)
        self.assertFalse(kill.called)
        self.assertFalse(plain_kill.called)
        self.assertEqual(outcome.result_status, 'not_accepted')
        self.assertIn('controller_lost_exit_unobserved', outcome.reasons)
        self.assertFalse(outcome.review_ready)
        self.assertIsNone(outcome.exit)
        self.assertFalse(self.marker.exists())

    def test_recover_holds_ambiguous_launch_without_child_record(self):
        fresh = self.prepare()
        context = multiprocessing.get_context('fork')

        def crash(options, store, dispatcher):
            def crash_point(at):
                if at == 'before_intent':
                    os._exit(23)
            dispatcher.broker._checkpoint = crash_point
            try:
                dispatcher.dispatch(store, **options)
            except adapter.Hold:
                pass

        worker = context.Process(target=crash,
                                 args=(fresh, self.store, self.dispatcher))
        worker.start()
        worker.join(6)
        self.assertEqual(worker.exitcode, 23)
        with self.assertRaises(adapter.Hold) as held:
            self.dispatcher.recover(fresh['operation_id'])
        self.assertEqual(held.exception.code, 'launch_effect_unresolved')
        self.assertFalse(self.marker.exists())


    def test_recover_replays_broker_reaped_exit_without_child_started(self):
        context = multiprocessing.get_context('fork')

        def crash_after_blocked_exit(options, store, dispatcher):
            def stop_wins(phase):
                if phase == 'before_authorize':
                    self.stop()
            dispatcher.broker._checkpoint = stop_wins
            original = adapter.Journal.append

            def patched(target, event, **data):
                if event == 'outcome':
                    os._exit(23)
                return original(target, event, **data)
            adapter.Journal.append = patched
            dispatcher.dispatch(store, **options)

        worker = context.Process(target=crash_after_blocked_exit,
                                 args=(self.options, self.store, self.dispatcher))
        worker.start()
        worker.join(10)
        self.assertEqual(worker.exitcode, 23)
        journal = adapter.Journal(self.controller / 'ops'
                                  / self.options['operation_id'] / 'journal.jsonl')
        events = [row['event'] for row in journal.read()]
        self.assertIn('child_exited', events)
        self.assertNotIn('child_started', events)
        self.assertNotIn('outcome', events)
        self.assertFalse(self.marker.exists())
        outcome = self.dispatcher.recover(self.options['operation_id'])
        self.assertEqual(outcome.exit, 125)
        self.assertEqual(outcome.result_status, 'not_accepted')
        self.assertTrue(outcome.review_ready)
        self.assertEqual(outcome.task_acceptance, 'PENDING')
        self.assertIn('child_exit_125', outcome.reasons)
        self.assertTrue(any(name.startswith('submission_authorization_unresolved:')
                            for name in outcome.reasons))
        replay = self.dispatcher.dispatch(self.store, **self.options)
        self.assertEqual(asdict(replay), asdict(outcome))
        self.assertFalse(self.marker.exists())

    def test_recover_never_signals_numeric_group_without_recorded_origin(self):
        # Mocked: an unrelated replacement group whose leader is absent.
        identity = dict(pid=2147483647, state='gone', pgid=424242, starttime='7',
                        boot_id=adapter._boot_id(), operation_id=uid(),
                        reaped_by=None)
        operation = self.synthetic_op(identity)
        with mock.patch.object(adapter, '_group_running', return_value=True), \
                mock.patch.object(adapter.os, 'killpg') as kill, \
                mock.patch.object(adapter.os, 'kill') as plain_kill:
            with self.assertRaises(adapter.Hold) as held:
                self.dispatcher.recover(operation, wait_timeout=.01)
        self.assertEqual(held.exception.detail.get('reason'),
                         'nonchild_group_lifetime_unprovable')
        self.assertFalse(kill.called)
        self.assertFalse(plain_kill.called)
        self.assertFalse(self.marker.exists())

    def test_recover_reaped_and_reused_nonchild_group_holds_without_signal(self):
        # Mocked reuse: after the first read the recorded leader's number
        # reports a different start time, and its group number is occupied by
        # a replacement group. Recovery must hold and signal nothing.
        sleeper = subprocess.Popen([sys.executable, '-I', '-c',
                                    'import time;time.sleep(30)'],
                                   start_new_session=True)
        self.addCleanup(reap, sleeper)
        operation = uid()
        self.synthetic_op(self.identity(sleeper.pid, operation), operation=operation)
        real = adapter._proc_stat
        calls = {'n': 0}

        def reused_stat(pid):
            calls['n'] += 1
            info = real(pid)
            if pid != sleeper.pid or info is None or calls['n'] == 1:
                return info
            return (info[0], info[1], '999')

        with mock.patch.object(adapter, '_proc_stat', side_effect=reused_stat), \
                mock.patch.object(adapter, '_group_running', return_value=True), \
                mock.patch.object(adapter.os, 'killpg') as kill, \
                mock.patch.object(adapter.os, 'kill') as plain_kill:
            with self.assertRaises(adapter.Hold) as held:
                self.dispatcher.recover(operation, wait_timeout=.2)
        self.assertFalse(kill.called)
        self.assertFalse(plain_kill.called)
        self.assertEqual(held.exception.code, 'recovery_hold')
        self.assert_nonchild_hold_recorded(operation)

    def test_leader_exit_without_group_convergence_is_never_success(self):
        # Leader-only evidence is not descendant convergence: when the group
        # cannot be observed empty after the drain, the child is not reaped
        # into an outcome and no ok result is produced.
        script = ('import sys\n'
                  'sys.stdout.write(\'{"model":"example-model-1",'
                  '"provider":"example-provider","effort":"high"}\')\n'
                  'sys.stdout.flush()\n')
        command = [sys.executable, '-I', '-c', script]
        with warnings.catch_warnings():
            # A held child is deliberately left unreaped, so its Popen is
            # collected without wait(); that ResourceWarning is the intended
            # state here, not a leak to fix.
            warnings.simplefilter('ignore', ResourceWarning)
            with mock.patch.object(adapter.Dispatcher, '_drain_group',
                                   return_value='running'):
                with self.assertRaises(adapter.Hold) as held:
                    self.dispatcher.dispatch(self.store, **dict(
                        self.options, command=command))
            self.assertEqual(held.exception.code, 'child_identity_unverifiable')
            self.assertEqual(held.exception.detail.get('cause'), 'unkillable')
            del held
            gc.collect()
        events = [row['event'] for row in adapter.Journal(
            self.controller / 'ops' / self.options['operation_id']
            / 'journal.jsonl').read()]
        self.assertNotIn('child_exited', events)
        self.assertNotIn('outcome', events)

    def test_own_child_timeout_drains_descendants_before_reap(self):
        # Positive control, unchanged by the repair: the controller's own
        # unreaped child is drained as a group (leader and a descendant)
        # before it is reaped, and the timed-out outcome is journaled.
        script = ('import subprocess, sys, time\n'
                  'sys.stdout.write(\'{"model":"example-model-1",'
                  '"provider":"example-provider","effort":"high"}\')\n'
                  'sys.stdout.flush()\n'
                  'subprocess.Popen([sys.executable, "-I", "-c",'
                  ' "import time;time.sleep(60)"])\n'
                  'time.sleep(60)\n')
        command = [sys.executable, '-I', '-c', script]
        outcome = self.dispatcher.dispatch(self.store, **dict(
            self.options, command=command, wait_timeout=1))
        self.assertEqual(outcome.result_status, 'not_accepted')
        self.assertIn('supervision_timeout', outcome.reasons)
        self.assertTrue(any(name.startswith('child_signal_')
                            for name in outcome.reasons))
        self.assertTrue(outcome.review_ready)
        self.assertFalse(adapter._group_running(outcome.child['pgid']))

    def test_recover_unknown_group_visibility_holds_without_outcome(self):
        sleeper = subprocess.Popen([sys.executable, '-I', '-c',
                                    'import time;time.sleep(30)'],
                                   start_new_session=True)
        self.addCleanup(reap, sleeper)
        operation = uid()
        self.synthetic_op(self.identity(sleeper.pid, operation), operation=operation)
        with mock.patch.object(adapter, '_group_running', return_value=None), \
                mock.patch.object(adapter.os, 'killpg') as kill:
            with self.assertRaises(adapter.Hold) as held:
                self.dispatcher.recover(operation, wait_timeout=.01)
        self.assertEqual(held.exception.detail.get('cause'), 'group_unreadable')
        self.assertFalse(kill.called)
        events = [row['event'] for row in adapter.Journal(
            self.controller / 'ops' / operation / 'journal.jsonl').read()]
        self.assertNotIn('outcome', events)
        self.assertNotIn('child_exited', events)

    def test_supervise_unreadable_leader_holds_without_outcome(self):
        sleeper = subprocess.Popen([sys.executable, '-I', '-c',
                                    'import time;time.sleep(30)'],
                                   start_new_session=True)
        self.addCleanup(reap, sleeper)
        operation = uid()
        journal = adapter.Journal(self.controller / 'ops' / operation
                                  / 'journal.jsonl')
        identity = self.identity(sleeper.pid, operation)
        with mock.patch.object(adapter, '_proc_stat', return_value=None), \
                mock.patch.object(adapter.os, 'killpg') as kill:
            with self.assertRaises(adapter.Hold) as held:
                self.dispatcher._supervise(journal, None, identity, sleeper,
                                           str(self.base / 'invocation'), (), 1)
        self.assertEqual(held.exception.detail.get('cause'), 'proc_unreadable')
        self.assertFalse(kill.called)
        self.assertEqual(journal.read(), [])
        self.assertIsNone(sleeper.poll())

    def test_supervise_group_unreadable_after_exit_holds_without_outcome(self):
        child = subprocess.Popen([sys.executable, '-I', '-c', 'pass'],
                                 start_new_session=True)
        time.sleep(.5)
        operation = uid()
        journal = adapter.Journal(self.controller / 'ops' / operation
                                  / 'journal.jsonl')
        identity = self.identity(child.pid, operation)
        with mock.patch.object(adapter, '_group_running', return_value=None), \
                mock.patch.object(adapter.os, 'killpg') as kill:
            with self.assertRaises(adapter.Hold) as held:
                self.dispatcher._supervise(journal, None, identity, child,
                                           str(self.base / 'invocation'), (), 1)
        self.assertEqual(held.exception.detail.get('cause'), 'group_unreadable')
        self.assertFalse(kill.called)
        self.assertEqual(journal.read(), [])
        child.wait()

    # ------------------------------------------------ R3 non-blocking closures

    def plan_for(self, operation):
        """Frozen plan for a direct _supervise call: only requested identity."""
        return adapter._Plan(operation, 0, '', 0, (), {}, '', '',
                             dict(self.options['requested']), 'invented-fingerprint')

    def test_dispatch_holds_before_launch_when_sigchld_is_ignored(self):
        # Mocked disposition: under SIG_IGN the kernel reaps children itself,
        # so no exit could be observed. Dispatch must refuse before any record
        # or launch.
        operation = uid()
        with mock.patch.object(adapter.signal, 'getsignal',
                               return_value=adapter.signal.SIG_IGN):
            with self.assertRaises(adapter.Hold) as held:
                self.dispatcher.dispatch(self.store, **dict(
                    self.options, operation_id=operation))
        self.assertEqual(held.exception.code, 'sigchld_ignored')
        self.assertFalse(self.marker.exists())
        self.assertFalse((self.controller / 'ops' / operation).exists())
        self.assertEqual(self.store.get().state['state'], 'staged')

    def test_supervise_refuses_exit_when_wait_ownership_is_lost(self):
        child = subprocess.Popen([sys.executable, '-I', '-c', 'pass'],
                                 start_new_session=True)
        time.sleep(.5)
        operation = uid()
        (self.controller / 'ops' / operation).mkdir(mode=0o700)
        journal = adapter.Journal(self.controller / 'ops' / operation
                                  / 'journal.jsonl')
        identity = self.identity(child.pid, operation)
        with mock.patch.object(adapter.os, 'waitid',
                               side_effect=ChildProcessError), \
                mock.patch.object(adapter.os, 'killpg') as kill:
            with self.assertRaises(adapter.Hold) as held:
                self.dispatcher._supervise(journal, self.plan_for(operation),
                                           identity, child,
                                           str(self.base / 'invocation'), (), 1)
        self.assertEqual(held.exception.code, 'wait_ownership_lost')
        self.assertFalse(kill.called)
        self.assertEqual(journal.read(), [])
        child.wait()

    def test_supervise_never_derives_an_exit_from_a_reap_it_did_not_perform(self):
        # The non-consuming ownership probe sees the zombie; the reap that
        # would consume it finds the child already gone. Popen.wait() would
        # report 0 here, so no exit may be journaled.
        child = subprocess.Popen([sys.executable, '-I', '-c', 'pass'],
                                 start_new_session=True)
        time.sleep(.5)
        operation = uid()
        (self.controller / 'ops' / operation).mkdir(mode=0o700)
        journal = adapter.Journal(self.controller / 'ops' / operation
                                  / 'journal.jsonl')
        identity = self.identity(child.pid, operation)
        real_waitid = adapter.os.waitid

        def probe_then_lose(idtype, ident, options):
            if options & adapter.os.WNOWAIT:
                return real_waitid(idtype, ident, options)
            raise ChildProcessError

        with mock.patch.object(adapter.os, 'waitid',
                               side_effect=probe_then_lose):
            with self.assertRaises(adapter.Hold) as held:
                self.dispatcher._supervise(journal, self.plan_for(operation),
                                           identity, child,
                                           str(self.base / 'invocation'), (), 1)
        self.assertEqual(held.exception.code, 'wait_ownership_lost')
        self.assertEqual(journal.read(), [])
        child.wait()

    def test_supervise_treats_state_x_as_unexited_never_as_an_exit(self):
        # The real child is a zombie; only the reported state is forced to X.
        # X is teardown in progress, so it must never be accepted as exited.
        child = subprocess.Popen([sys.executable, '-I', '-c', 'pass'],
                                 start_new_session=True)
        time.sleep(.5)
        operation = uid()
        (self.controller / 'ops' / operation).mkdir(mode=0o700)
        journal = adapter.Journal(self.controller / 'ops' / operation
                                  / 'journal.jsonl')
        identity = self.identity(child.pid, operation)
        real = adapter._proc_stat

        def as_dying(pid):
            info = real(pid)
            if pid == child.pid and info is not None:
                return ('X',) + info[1:]
            return info

        with mock.patch.object(adapter, '_proc_stat', side_effect=as_dying):
            with self.assertRaises(adapter.Hold) as held:
                self.dispatcher._supervise(journal, self.plan_for(operation),
                                           identity, child,
                                           str(self.base / 'invocation'), (), .05)
        self.assertEqual(held.exception.code, 'child_identity_unverifiable')
        self.assertEqual(held.exception.detail.get('cause'), 'leader_not_exited')
        self.assertEqual(journal.read(), [])
        child.wait()

    def test_group_visibility_read_failures_are_unknown_not_empty(self):
        # Only a pid that vanished (ENOENT, ESRCH) is skipped. Any other read
        # failure, PermissionError included, must read as unknown, not empty.
        sleeper = subprocess.Popen([sys.executable, '-I', '-c',
                                    'import time;time.sleep(30)'],
                                   start_new_session=True)
        self.addCleanup(reap, sleeper)
        victim = '/proc/%d/stat' % sleeper.pid
        real_read = Path.read_text

        def failing(path, *args, **kwargs):
            if str(path) == victim:
                raise current['failure']
            return real_read(path, *args, **kwargs)

        current = {}
        for failure, expected in [
                (PermissionError(13, 'Permission denied'), None),
                (FileNotFoundError(2, 'vanished'), False),
                (ProcessLookupError(3, 'vanished'), False)]:
            current['failure'] = failure
            with self.subTest(failure=type(failure).__name__):
                with mock.patch.object(Path, 'read_text', autospec=True,
                                       side_effect=failing):
                    self.assertIs(adapter._group_running(sleeper.pid), expected)

    def test_supervisor_pipe_capture_overflow_followed_by_exit_zero_reports_overflow(self):
        # Combined stdout + stderr exceeding OUTPUT_CAP followed by exit 0
        # must be flagged as output_cap_exceeded, never accepted as ok,
        # and bound combined on-disk bytes to <= OUTPUT_CAP.
        command = [
            sys.executable, '-I', '-c',
            'import sys; sys.stdout.buffer.write(%r + b"x" * %d); sys.stdout.buffer.flush(); '
            'sys.stderr.buffer.write(b"e" * %d); sys.stderr.buffer.flush(); sys.exit(0)'
            % (READBACK, adapter.OUTPUT_CAP // 2, adapter.OUTPUT_CAP),
        ]
        outcome = self.dispatch(command=command)
        self.assertEqual(outcome.exit, 0)
        self.assertEqual(outcome.result_status, 'not_accepted')
        self.assertIn('output_cap_exceeded', outcome.reasons)
        self.assertEqual(outcome.native_effect, 'RELEASED')
        ev_dir = Path(outcome.evidence_directory)
        combined = (ev_dir / 'stdout').stat().st_size + (ev_dir / 'stderr').stat().st_size
        self.assertLessEqual(combined, adapter.OUTPUT_CAP)

    def test_pipe_read_and_fsync_errors_hold_capture_incomplete(self):
        # 1. Pipe read OSError after a valid prefix must hold capture_incomplete, never accept prefix.
        real_read = os.read
        seen_prefix = False

        def read_with_error(fd, n):
            nonlocal seen_prefix
            data = real_read(fd, n)
            if READBACK in data and not seen_prefix:
                seen_prefix = True
                return data
            if seen_prefix:
                raise OSError(5, 'EIO')
            return data

        with mock.patch.object(adapter.os, 'read', side_effect=read_with_error):
            outcome = self.dispatch()
        self.assertEqual(outcome.result_status, 'not_accepted')
        self.assertIn('capture_incomplete', outcome.reasons)
        self.assertEqual(outcome.attested['model'], 'UNKNOWN')

        # 2. Capture fsync OSError on a fresh operation must fire only on capture fds and hold capture_incomplete.
        self.options = self.prepare()
        real_fsync = os.fsync
        fsync_fired = []

        def fsync_capture_only(fd):
            target = os.readlink(f'/proc/self/fd/{fd}')
            if Path(target).name in ('stdout', 'stderr'):
                fsync_fired.append(target)
                raise OSError(5, 'EIO')
            return real_fsync(fd)

        with mock.patch.object(adapter.os, 'fsync', side_effect=fsync_capture_only):
            outcome2 = self.dispatch()
        self.assertTrue(fsync_fired)
        self.assertEqual(outcome2.result_status, 'not_accepted')
        self.assertIn('capture_incomplete', outcome2.reasons)
        self.assertEqual(outcome2.attested['model'], 'UNKNOWN')

    def test_selector_failure_after_launch_kills_group_reaps_and_retains_failure(self):
        command = [sys.executable, '-I', '-c', 'import time; time.sleep(30)']
        orig_supervise = self.dispatcher._supervise

        def supervise_with_selector_failure(*args, **kwargs):
            with mock.patch.object(adapter.selectors.DefaultSelector, 'select',
                                   side_effect=RuntimeError('injected selector failure')):
                return orig_supervise(*args, **kwargs)

        with mock.patch.object(self.dispatcher, '_supervise', side_effect=supervise_with_selector_failure):
            outcome = self.dispatch(command=command)
        self.assertEqual(outcome.result_status, 'not_accepted')
        self.assertIn('capture_incomplete', outcome.reasons)
        self.assertIsNone(adapter._proc_stat(outcome.child['pid']))

    def test_selector_construction_final_drain_and_close_failures_reap_and_hold(self):
        command = [sys.executable, '-I', '-c', 'import time; time.sleep(30)']

        # 1. Selector construction failure.
        orig_supervise = self.dispatcher._supervise

        def supervise_with_init_failure(*args, **kwargs):
            with mock.patch.object(adapter.selectors, 'DefaultSelector',
                                   side_effect=RuntimeError('injected selector init failure')):
                return orig_supervise(*args, **kwargs)

        with mock.patch.object(self.dispatcher, '_supervise', side_effect=supervise_with_init_failure):
            outcome1 = self.dispatch(command=command)
        self.assertEqual(outcome1.result_status, 'not_accepted')
        self.assertIn('capture_incomplete', outcome1.reasons)
        self.assertIsNone(adapter._proc_stat(outcome1.child['pid']))

        # 2. Final drain failure (unregister raises during post-drain_group drain).
        self.options = self.prepare()
        real_unregister = adapter.selectors.DefaultSelector.unregister
        drain_calls = [0]
        orig_drain_group = self.dispatcher._drain_group

        def mark_after_group(pgid, seconds=10.0):
            drain_calls[0] += 1
            return orig_drain_group(pgid, seconds=seconds)

        def fail_unregister_after_group(sel, fileobj):
            if drain_calls[0] > 0:
                raise RuntimeError('injected final drain failure')
            return real_unregister(sel, fileobj)

        with mock.patch.object(self.dispatcher, '_drain_group', side_effect=mark_after_group), \
             mock.patch.object(adapter.selectors.DefaultSelector, 'unregister', fail_unregister_after_group):
            outcome2 = self.dispatch(command=command, wait_timeout=0.1)
        self.assertEqual(outcome2.result_status, 'not_accepted')
        self.assertIn('capture_incomplete', outcome2.reasons)
        self.assertIsNone(adapter._proc_stat(outcome2.child['pid']))

        # 3. Selector close failure.
        self.options = self.prepare()
        real_close = adapter.selectors.DefaultSelector.close
        orig_supervise3 = self.dispatcher._supervise

        def fail_close(sel):
            real_close(sel)
            raise RuntimeError('injected selector close failure')

        def supervise_with_close_failure(*args, **kwargs):
            with mock.patch.object(adapter.selectors.DefaultSelector, 'close', fail_close):
                return orig_supervise3(*args, **kwargs)

        with mock.patch.object(self.dispatcher, '_supervise', side_effect=supervise_with_close_failure):
            outcome3 = self.dispatch(command=command, wait_timeout=0.1)
        self.assertEqual(outcome3.result_status, 'not_accepted')
        self.assertIn('capture_incomplete', outcome3.reasons)
        self.assertIsNone(adapter._proc_stat(outcome3.child['pid']))

    def test_continuous_writer_reaches_supervision_timeout_and_is_reaped(self):
        writer = (
            "import sys\n"
            "chunk = b'x' * 65536\n"
            "while True:\n"
            "    try:\n"
            "        sys.stdout.buffer.write(chunk)\n"
            "        sys.stdout.buffer.flush()\n"
            "    except BrokenPipeError:\n"
            "        break\n"
        )
        command = [sys.executable, '-I', '-c', writer]
        outcome = self.dispatch(command=command, wait_timeout=0.3)
        self.assertEqual(outcome.result_status, 'not_accepted')
        self.assertIn('supervision_timeout', outcome.reasons)
        self.assertIn('output_cap_exceeded', outcome.reasons)
        self.assertIsNone(adapter._proc_stat(outcome.child['pid']))

    def test_escaped_writer_outside_group_bounds_final_drain_and_reaps_child(self):
        pid_file = self.base / 'escaped-writer.pid'

        def _cleanup_escaped():
            if pid_file.exists():
                try:
                    os.kill(int(pid_file.read_text().strip()), signal.SIGKILL)
                except (OSError, ValueError):
                    pass

        self.addCleanup(_cleanup_escaped)
        escaped_code = (
            "import sys, time\n"
            "chunk = b'y' * 65536\n"
            "while True:\n"
            "    try:\n"
            "        sys.stdout.buffer.write(chunk)\n"
            "        sys.stdout.buffer.flush()\n"
            "    except OSError:\n"
            "        break\n"
            "    time.sleep(0.001)\n"
        )
        parent_code = (
            "import pathlib, subprocess, sys\n"
            f"p = subprocess.Popen([sys.executable, '-I', '-c', {escaped_code!r}], "
            "start_new_session=True, close_fds=False)\n"
            f"pathlib.Path({str(pid_file)!r}).write_text(str(p.pid))\n"
        )
        # The bound under test is the supervisor's own final drain. Group-visibility
        # scans walk every /proc entry, which on a busy host (tens of thousands of
        # unreaped zombies) costs seconds regardless of the drain, so their time
        # is measured separately and excluded from the drain window.
        real_group_running = adapter._group_running
        real_supervise = self.dispatcher._supervise
        scan_seconds = [0.0]
        supervise_seconds = [0.0]

        def timed_group_running(pgid):
            start = time.monotonic()
            try:
                return real_group_running(pgid)
            finally:
                scan_seconds[0] += time.monotonic() - start

        def timed_supervise(*args, **kwargs):
            start = time.monotonic()
            try:
                return real_supervise(*args, **kwargs)
            finally:
                supervise_seconds[0] += time.monotonic() - start

        with mock.patch.object(adapter, '_group_running', side_effect=timed_group_running), \
             mock.patch.object(self.dispatcher, '_supervise', side_effect=timed_supervise):
            outcome = self.dispatch(command=[sys.executable, '-I', '-c', parent_code], wait_timeout=5.0)
        drain_window = supervise_seconds[0] - scan_seconds[0]
        self.assertLess(drain_window, 3.0)
        self.assertEqual(outcome.result_status, 'not_accepted')
        self.assertIn('capture_incomplete', outcome.reasons)
        self.assertIsNone(adapter._proc_stat(outcome.child['pid']))
        self.assertTrue(pid_file.exists())


    # ------------------------------------------- post-release ownership (item 2)

    SLEEPER = [sys.executable, '-I', '-c', 'import time; time.sleep(30)']

    def test_identity_lookup_failure_after_release_keeps_child_owned_and_reaped(self):
        seen = []

        def failing_identity(pid, operation_id):
            seen.append(pid)
            raise adapter.Hold('child_identity_unverifiable', pid=pid)

        with mock.patch.object(self.dispatcher, '_child_identity', side_effect=failing_identity):
            outcome = self.dispatch(command=self.SLEEPER)
        self.assertEqual(seen, [outcome.child['pid']])
        self.assertEqual(outcome.result_status, 'not_accepted')
        self.assertIn('child_identity_unverifiable', outcome.reasons)
        self.assertIn('child_signal_SIGTERM', outcome.reasons)
        self.assertEqual(outcome.native_effect, 'UNKNOWN')
        self.assertIsNone(adapter._proc_stat(outcome.child['pid']))
        self.assertEqual(self.store.get().state['state'], 'invocation-started')
        self.assertNotIn('reaped_exit', self.store.get().state['attempt'])

    def test_child_started_journal_failure_keeps_child_owned_and_reaped(self):
        real_append = adapter.Journal.append

        def failing_child_started(journal, event, **data):
            if event == 'child_started':
                raise OSError('injected child_started append failure')
            return real_append(journal, event, **data)

        with mock.patch.object(adapter.Journal, 'append', failing_child_started):
            outcome = self.dispatch(command=self.SLEEPER)
        self.assertEqual(outcome.result_status, 'not_accepted')
        self.assertIn('child_started_unrecorded', outcome.reasons)
        self.assertEqual(outcome.native_effect, 'UNKNOWN')
        self.assertIsNone(adapter._proc_stat(outcome.child['pid']))
        self.assertEqual(self.store.get().state['state'], 'invocation-started')

    def test_held_journal_failure_after_release_keeps_child_owned_and_reaped(self):
        def fail_after_release(phase):
            if phase == 'after_release':
                raise RuntimeError('injected post-release failure')

        self.dispatcher.broker._checkpoint = fail_after_release
        real_append = adapter.Journal.append

        def failing_held(journal, event, **data):
            if event == 'held':
                raise OSError('injected held append failure')
            return real_append(journal, event, **data)

        with mock.patch.object(adapter.Journal, 'append', failing_held):
            outcome = self.dispatch(command=self.SLEEPER, wait_timeout=0.5)
        self.assertEqual(outcome.result_status, 'not_accepted')
        self.assertEqual(outcome.broker_cause, 'invocation_unresolved')
        self.assertIn('held_unrecorded', outcome.reasons)
        self.assertEqual(outcome.native_effect, 'UNKNOWN')
        self.assertIsNone(adapter._proc_stat(outcome.child['pid']))
        # The failure fired before record_start, so no start receipt exists.
        self.assertEqual(self.store.get().state['state'], 'submission-authorized')
        self.assertNotIn('reaped_exit', self.store.get().state['attempt'])

    def test_post_grant_hold_journal_read_failure_runs_cleanup_and_retains_unresolved(self):
        def fail_after_release(phase):
            if phase == 'after_release':
                raise RuntimeError('injected post-release failure')

        self.dispatcher.broker._checkpoint = fail_after_release
        real_append = adapter.Journal.append

        def failing_append(journal, event, **data):
            if event in ('held', 'child_exited'):
                raise OSError('injected journal append failure')
            return real_append(journal, event, **data)

        with mock.patch.object(adapter.Journal, 'last', side_effect=OSError('injected journal read failure')), \
                mock.patch.object(adapter.Journal, 'append', failing_append):
            with self.assertRaises(adapter.Hold) as caught:
                self.dispatch(command=self.SLEEPER, wait_timeout=0.5)
        self.assertEqual(caught.exception.code, 'released_child_unresolved')
        pid = caught.exception.detail['pid']
        self.assertIsNone(adapter._proc_stat(pid))
        operation_id = self.options['operation_id']
        unresolved = (Path(self.dispatcher._op_dir(operation_id)) / 'journal.jsonl').with_suffix('.unresolved.json')
        self.assertTrue(unresolved.exists())
        record = json.loads(unresolved.read_text())
        self.assertEqual(record['pid'], pid)
        self.assertEqual(record['failure'], 'held_journal_unreadable')

    def test_released_child_is_pinned_before_held_journal_read(self):
        # Ownership of a post-grant released child (waiter confirmed, identity
        # pinned from /proc) is established before the journal is classified.
        events = []
        real_identity = self.dispatcher._child_identity
        real_last = adapter.Journal.last

        def fail_after_release(phase):
            if phase == 'after_release':
                raise RuntimeError('injected post-release failure')

        def recording_identity(pid, operation_id):
            events.append('identity')
            return real_identity(pid, operation_id)

        def recording_last(journal, event):
            events.append('journal.last:' + event)
            return real_last(journal, event)

        self.dispatcher.broker._checkpoint = fail_after_release
        with mock.patch.object(self.dispatcher, '_child_identity', side_effect=recording_identity), \
                mock.patch.object(adapter.Journal, 'last', recording_last):
            outcome = self.dispatch(command=self.SLEEPER, wait_timeout=0.5)
        self.assertIn('identity', events)
        self.assertIn('journal.last:held', events)
        self.assertLess(events.index('identity'), events.index('journal.last:held'))
        self.assertIsNone(adapter._proc_stat(outcome.child['pid']))

    def test_stream_bytes_replaced_after_capture_closes_holds(self):
        real_stream_record = adapter._stream_record
        tampered = False

        def tamper_and_read(path, *args, **kwargs):
            nonlocal tampered
            if path.name == 'stdout' and not tampered:
                tampered = True
                path.write_bytes(b'replaced-bytes\n')
            return real_stream_record(path, *args, **kwargs)

        with mock.patch.object(adapter, '_stream_record', tamper_and_read):
            with self.assertRaises(adapter.Hold) as caught:
                self.dispatch(command=[sys.executable, '-c', 'print("original")'])
        self.assertEqual(caught.exception.code, 'capture_unreadable')
        self.assertTrue(tampered)
        self.assertNotIn('reaped_exit', self.store.get().state['attempt'])

    def test_post_grant_crash_recover_records_unresolved_and_retains_starting_lease(self):
        options = self.prepare()
        lease, controller, packet, attempt = self.managed_dispatch()
        options['lease_job_id'] = self.lease_job
        context = multiprocessing.get_context('fork')

        def crash_after_grant(opts, st, disp, adm, pkt, ev):
            def crash_at(phase):
                if phase == 'after_grant_write':
                    os._exit(23)
            disp.broker._checkpoint = crash_at
            try:
                disp.dispatch(st, admission=adm, admission_packet=pkt, activation_evidence=ev, **opts)
            except adapter.Hold:
                pass

        worker = context.Process(
            target=crash_after_grant,
            args=(options, self.store, self.dispatcher, controller, packet, self._managed_activation),
        )
        worker.start()
        worker.join(60)  # generous: a loaded host can take >6 s to reach the crash point
        self.assertEqual(worker.exitcode, 23)
        recovered = self.dispatcher.recover(options['operation_id'])
        self.assertEqual(recovered.result_status, 'unresolved')
        self.assertEqual(recovered.native_effect, 'UNKNOWN')
        self.assertEqual(lease.get_lease(attempt).state, LeaseState.STARTING)
        # Re-entry replays the recorded terminal disposition rather than holding forever.
        replayed = self.dispatcher.recover(options['operation_id'])
        self.assertEqual(replayed.result_status, 'unresolved')
        self.assertEqual(replayed.journal_digest, recovered.journal_digest)

    def test_normal_supervise_child_exited_append_failure_and_partial_repair(self):
        options = self.prepare()
        op_id = options['operation_id']
        journal_path = self.dispatcher._op_dir(op_id) / 'journal.jsonl'
        orig_append = adapter.Journal.append

        def partial_append_fail(target, event, **data):
            if event == 'child_exited':
                with open(target.path, 'ab') as fh:
                    fh.write(b'{"seq":99,"partial":')
                raise OSError('injected child_exited append failure')
            return orig_append(target, event, **data)

        with mock.patch.object(adapter.Journal, 'append', partial_append_fail):
            with self.assertRaises(adapter.Hold) as held:
                self.dispatcher.dispatch(self.store, **options)
        self.assertEqual(held.exception.code, 'exit_receipt_unrecorded')
        unresolved_path = journal_path.with_suffix('.unresolved.json')
        self.assertTrue(unresolved_path.is_file())
        unresolved = json.loads(unresolved_path.read_text(encoding='utf-8'))
        self.assertEqual(unresolved['exit_code'], 0)

        recovered = self.dispatcher.recover(op_id)
        self.assertEqual(recovered.result_status, 'unresolved')
        self.assertEqual(recovered.native_effect, 'UNKNOWN')
        self.assertEqual(recovered.exit, 0)
        replayed = self.dispatcher.recover(op_id)
        self.assertEqual(replayed.journal_digest, recovered.journal_digest)

    def test_readback_uses_verified_capture_bytes_despite_temp_stdout_swap(self):
        options = self.prepare()
        stdout_path = self.dispatcher.broker.storage.root / 'stdout'
        orig_reap = adapter._reap_child
        swapped = {'done': False}

        def swap_during_reap(proc):
            saved = stdout_path.read_bytes()
            try:
                stdout_path.write_bytes(json.dumps(dict(
                    provider='tampered-provider', model='example-model-1', effort='high',
                )).encode() + b'\n')
                swapped['done'] = True
            finally:
                stdout_path.write_bytes(saved)
            return orig_reap(proc)

        orig_open = open
        reopened = []

        def guarded_open(file, *args, **kwargs):
            if str(file) == str(stdout_path):
                reopened.append(str(file))
            return orig_open(file, *args, **kwargs)

        with mock.patch.object(adapter, '_reap_child', side_effect=swap_during_reap), \
                mock.patch('builtins.open', side_effect=guarded_open):
            outcome = self.dispatcher.dispatch(self.store, **options)
        self.assertTrue(swapped['done'])
        self.assertEqual(reopened, [])
        self.assertEqual(outcome.attested['provider'], 'example-provider')

    def test_journal_parent_sync_failure_prevents_terminal_release(self):
        options = self.prepare()
        orig_syncdir = adapter.storage._syncdir
        op_parent = self.dispatcher._op_dir(options['operation_id']).parent

        def fail_parent_sync(path):
            if str(path) == str(op_parent):
                raise OSError('injected journal parent sync failure')
            return orig_syncdir(path)

        # Hardening round A (item 1): the parent is synced before every grant, so
        # a failing parent sync now refuses BEFORE any launch is granted.
        with mock.patch.object(adapter.storage, '_syncdir', side_effect=fail_parent_sync):
            with self.assertRaises(adapter.Hold) as held:
                self.dispatcher.dispatch(self.store, **options)
        self.assertEqual(held.exception.code, 'evidence_root_unsynced')

    def test_journal_parent_sync_failure_at_the_release_barrier_prevents_terminal_release(self):
        options = self.prepare()
        orig_syncdir = adapter.storage._syncdir
        orig_reap = adapter._reap_child
        op_parent = self.dispatcher._op_dir(options['operation_id']).parent
        reaped = {'done': False}

        def reap_then_arm(proc):
            try:
                return orig_reap(proc)
            finally:
                reaped['done'] = True

        def fail_parent_sync(path):
            if reaped['done'] and str(path) == str(op_parent):
                raise OSError('injected journal parent sync failure')
            return orig_syncdir(path)

        with mock.patch.object(adapter, '_reap_child', side_effect=reap_then_arm), \
                mock.patch.object(adapter.storage, '_syncdir', side_effect=fail_parent_sync):
            with self.assertRaises(adapter.Hold) as held:
                self.dispatcher.dispatch(self.store, **options)
        self.assertIn(held.exception.code, ('dispatch_unresolved', 'exit_receipt_unrecorded'))

    def _fail_child_exited_append(self):
        orig_append = adapter.Journal.append

        def fail_child_exited(target, event, **data):
            if event == 'child_exited':
                raise OSError('injected child_exited append failure')
            return orig_append(target, event, **data)

        return mock.patch.object(adapter.Journal, 'append', fail_child_exited)

    def test_truncated_unresolved_marker_settles_unresolved_on_recover(self):
        options = self.prepare()
        op_id = options['operation_id']
        with self._fail_child_exited_append():
            with self.assertRaises(adapter.Hold) as held:
                self.dispatcher.dispatch(self.store, **options)
        self.assertEqual(held.exception.code, 'exit_receipt_unrecorded')
        marker = self.dispatcher._op_dir(op_id) / 'journal.unresolved.json'
        whole = marker.read_bytes()
        # A crash or short write left only the first half of the marker on disk.
        marker.write_bytes(whole[:len(whole) // 2])

        recovered = self.dispatcher.recover(op_id)
        self.assertEqual(recovered.result_status, 'unresolved')
        self.assertEqual(recovered.native_effect, 'UNKNOWN')
        self.assertIn('unresolved_marker_incomplete', recovered.reasons)
        replayed = self.dispatcher.recover(op_id)
        self.assertEqual(replayed.journal_digest, recovered.journal_digest)

    def test_unresolved_marker_is_written_by_temp_fsync_rename(self):
        options = self.prepare()
        op_dir = self.dispatcher._op_dir(options['operation_id'])
        real_replace = adapter.os.replace
        renames = []

        def spy_replace(src, dst):
            if os.path.basename(str(dst)) == 'journal.unresolved.json':
                renames.append(os.path.basename(str(src)))
            return real_replace(src, dst)

        with self._fail_child_exited_append(), \
                mock.patch.object(adapter.os, 'replace', side_effect=spy_replace):
            with self.assertRaises(adapter.Hold):
                self.dispatcher.dispatch(self.store, **options)
        self.assertEqual(len(renames), 1)
        self.assertTrue(renames[0].startswith(adapter.durable_fs.atomic_temp_prefix('journal.unresolved.json', evidence=True)))
        self.assertTrue(renames[0].endswith('.tmp'))
        self.assertEqual(list(op_dir.glob(adapter.durable_fs.atomic_temp_prefix('journal.unresolved.json', evidence=True) + '*.tmp')), [])
        self.assertIsInstance(json.loads((op_dir / 'journal.unresolved.json').read_bytes()), dict)

    def test_recovery_readback_is_sealed_against_temporary_stdout_replacement(self):
        options = self.prepare()
        op_id = options['operation_id']
        stdout_path = self.dispatcher.broker.storage.root / 'stdout'
        orig_evaluate = adapter.Dispatcher._evaluate
        crashed = {'done': False}

        def controller_lost_before_outcome(target, journal, plan, identity, exit_code, *args, **kwargs):
            if not crashed['done']:
                crashed['done'] = True
                raise OSError('injected controller loss after child_exited')
            return orig_evaluate(target, journal, plan, identity, exit_code, *args, **kwargs)

        with mock.patch.object(adapter.Dispatcher, '_evaluate', controller_lost_before_outcome):
            with self.assertRaises(adapter.Hold):
                self.dispatcher.dispatch(self.store, **options)
        self.assertTrue(crashed['done'])
        journal = adapter.Journal(self.dispatcher._op_dir(op_id) / 'journal.jsonl')
        self.assertIsNone(journal.last('outcome'))
        self.assertIsNotNone(journal.last('child_exited'))

        genuine = stdout_path.read_bytes()
        forged = json.dumps(dict(model='example-model-1', provider='example-provider',
                                 effort='high')).encode() + b'\n'
        stdout_path.write_bytes(forged)
        try:
            recovered = self.dispatcher.recover(op_id)
        finally:
            stdout_path.write_bytes(genuine)
        self.assertNotEqual(recovered.result_status, 'ok')
        self.assertEqual(recovered.attested['provider'], 'UNKNOWN')
        self.assertIn('readback_unavailable', recovered.reasons)

    def test_evidence_root_sync_failure_on_ops_creation_prevents_dispatcher(self):
        fresh = self.base / 'fresh-evidence-root'
        fresh.mkdir(mode=0o700)
        real_syncdir = adapter.storage._syncdir

        def fail_root_sync(path):
            if str(path) == str(fresh):
                raise OSError('injected evidence root fsync failure')
            return real_syncdir(path)

        with mock.patch.object(adapter.storage, '_syncdir', side_effect=fail_root_sync):
            with self.assertRaises(adapter.Hold) as held:
                adapter.Dispatcher(fresh, broker=self.dispatcher.broker,
                                   policy_refs=self.dispatcher.policy_refs,
                                   gate=self.dispatcher.gate)
        self.assertEqual(held.exception.code, 'evidence_root_unsynced')


    def _crash_before_marker_rename(self):
        """A controller dies after the child ran and was reaped, between creating the temp
        unresolved marker and renaming it into place. Returns (options, lease, attempt)."""
        options = self.prepare()
        lease, controller, packet, attempt = self.managed_dispatch()
        options['lease_job_id'] = self.lease_job
        context = multiprocessing.get_context('fork')

        def crash(opts, st, disp, adm, pkt, ev):
            original_append = adapter.Journal.append
            real_replace = adapter.os.replace

            def failing_append(target, event, **data):
                if event == 'child_exited':
                    raise OSError('injected child_exited append failure')
                return original_append(target, event, **data)

            def die_at_rename(src, dst):
                if os.path.basename(str(dst)) == 'journal.unresolved.json':
                    os._exit(23)
                return real_replace(src, dst)

            adapter.Journal.append = failing_append
            adapter.os.replace = die_at_rename
            try:
                disp.dispatch(st, admission=adm, admission_packet=pkt,
                              activation_evidence=ev, **opts)
            except adapter.Hold:
                pass

        worker = context.Process(
            target=crash,
            args=(options, self.store, self.dispatcher, controller, packet, self._managed_activation))
        worker.start()
        worker.join(60)
        self.assertEqual(worker.exitcode, 23)
        op_dir = self.dispatcher._op_dir(options['operation_id'])
        self.assertFalse((op_dir / 'journal.unresolved.json').exists())
        self.assertEqual(len(list(op_dir.glob(adapter.durable_fs.atomic_temp_prefix('journal.unresolved.json', evidence=True) + '*.tmp'))), 1)
        return options, lease, attempt

    def test_leftover_temp_marker_settles_unresolved_with_lease_starting(self):
        options, lease, attempt = self._crash_before_marker_rename()
        op_id = options['operation_id']
        op_dir = self.dispatcher._op_dir(op_id)
        journal = adapter.Journal(op_dir / 'journal.jsonl')
        recorded_child = journal.last('child_started')['child']
        self.assertIsNone(journal.last('child_exited'))
        recovered = self.dispatcher.recover(op_id)
        self.assertEqual(recovered.result_status, 'unresolved')
        self.assertEqual(recovered.native_effect, 'UNKNOWN')
        self.assertIn('unresolved_marker_incomplete', recovered.reasons)
        self.assertEqual(recovered.child, recorded_child)
        self.assertEqual(lease.get_lease(attempt).state, LeaseState.STARTING)
        self.assertEqual(list(op_dir.glob(adapter.durable_fs.atomic_temp_prefix('journal.unresolved.json', evidence=True) + '*.tmp')), [])
        replayed = self.dispatcher.recover(op_id)
        self.assertEqual(replayed.journal_digest, recovered.journal_digest)
        self.assertEqual(lease.get_lease(attempt).state, LeaseState.STARTING)

    def test_c24_item18_evidence_temp_survives_the_sweep_and_a_deployed_temp_is_recognized(self):
        options, _lease, _attempt = self._crash_before_marker_rename()
        op_id = options['operation_id']
        op_dir = self.dispatcher._op_dir(op_id)
        prefix = adapter.durable_fs.atomic_temp_prefix('journal.unresolved.json', evidence=True)
        [temp] = list(op_dir.glob(prefix + '*.tmp'))
        old = time.time() - 10 * adapter.durable_fs.STALE_TEMP_AGE_S
        os.utime(temp, (old, old))
        # the shared stale-temp sweep runs at the next atomic write in this directory;
        # the crash evidence must survive it
        fd = os.open(op_dir, os.O_RDONLY | os.O_DIRECTORY)
        try:
            self.assertEqual(adapter.durable_fs.sweep_stale_temps_at(fd), [])
        finally:
            os.close(fd)
        self.assertTrue(temp.exists())
        # a deployed earlier version named the same temp without the evidence prefix
        legacy = op_dir / ('.journal.unresolved.json.%s.tmp' % ('ab' * 8))
        temp.rename(legacy)
        recovered = self.dispatcher.recover(op_id)
        self.assertEqual(recovered.result_status, 'unresolved')
        self.assertIn('unresolved_marker_incomplete', recovered.reasons)
        self.assertFalse(legacy.exists())

    def test_reused_child_pid_cannot_be_confused_with_the_recorded_child(self):
        options, lease, attempt = self._crash_before_marker_rename()
        op_id = options['operation_id']
        journal = adapter.Journal(self.dispatcher._op_dir(op_id) / 'journal.jsonl')
        recorded = journal.last('child_started')['child']
        real_stat = adapter._proc_stat

        def reused(pid):
            if pid == recorded['pid']:
                # A different, live process now holds the recorded pid and group number.
                return ('S', recorded['pgid'], 'reused-starttime-%s' % recorded['starttime'])
            return real_stat(pid)

        signalled = []
        with mock.patch.object(adapter, '_proc_stat', side_effect=reused), \
                mock.patch.object(adapter, '_group_running', return_value=True), \
                mock.patch.object(adapter.os, 'kill', side_effect=lambda *a: signalled.append(a)), \
                mock.patch.object(adapter.os, 'killpg', side_effect=lambda *a: signalled.append(a)):
            recovered = self.dispatcher.recover(op_id, wait_timeout=0.2)
        self.assertEqual(recovered.result_status, 'unresolved')
        self.assertEqual(recovered.native_effect, 'UNKNOWN')
        # Bound by the recorded identity (pid, starttime, boot), never the live pid holder.
        self.assertEqual(recovered.child['pid'], recorded['pid'])
        self.assertEqual(recovered.child['starttime'], recorded['starttime'])
        self.assertEqual(recovered.child['boot_id'], recorded['boot_id'])
        self.assertNotIn('reused-starttime', str(recovered.child))
        self.assertEqual(signalled, [])
        self.assertEqual(lease.get_lease(attempt).state, LeaseState.STARTING)


    def _crash_before_marker_temp(self):
        """A controller dies after the child ran and was reaped, BEFORE the unresolved
        marker's temp file was created: no marker and no temp file exist."""
        options = self.prepare()
        lease, controller, packet, attempt = self.managed_dispatch()
        options['lease_job_id'] = self.lease_job
        context = multiprocessing.get_context('fork')

        def crash(opts, st, disp, adm, pkt, ev):
            original_append = adapter.Journal.append

            def failing_append(target, event, **data):
                if event == 'child_exited':
                    raise OSError('injected child_exited append failure')
                return original_append(target, event, **data)

            def die_before_temp(path, payload):
                os._exit(23)

            adapter.Journal.append = failing_append
            adapter._write_marker_atomic = die_before_temp
            try:
                disp.dispatch(st, admission=adm, admission_packet=pkt,
                              activation_evidence=ev, **opts)
            except adapter.Hold:
                pass

        worker = context.Process(
            target=crash,
            args=(options, self.store, self.dispatcher, controller, packet, self._managed_activation))
        worker.start()
        worker.join(60)
        self.assertEqual(worker.exitcode, 23)
        op_dir = self.dispatcher._op_dir(options['operation_id'])
        self.assertFalse((op_dir / 'journal.unresolved.json').exists())
        self.assertEqual(list(op_dir.glob(adapter.durable_fs.atomic_temp_prefix('journal.unresolved.json', evidence=True) + '*.tmp')), [])
        return options, lease, attempt

    def test_reused_pid_without_any_marker_settles_unresolved_with_lease_starting(self):
        options, lease, attempt = self._crash_before_marker_temp()
        op_id = options['operation_id']
        journal = adapter.Journal(self.dispatcher._op_dir(op_id) / 'journal.jsonl')
        recorded = journal.last('child_started')['child']
        self.assertIsNone(journal.last('child_exited'))
        self.assertIsNotNone(recorded['starttime'])
        real_stat = adapter._proc_stat

        def reused(pid):
            if pid == recorded['pid']:
                # A different live process holds the recorded pid and group number.
                return ('S', recorded['pgid'], str(int(recorded['starttime']) + 1))
            return real_stat(pid)

        signalled = []
        with mock.patch.object(adapter, '_proc_stat', side_effect=reused), \
                mock.patch.object(adapter, '_group_running', return_value=True), \
                mock.patch.object(adapter.os, 'kill', side_effect=lambda *a: signalled.append(a)), \
                mock.patch.object(adapter.os, 'killpg', side_effect=lambda *a: signalled.append(a)):
            recovered = self.dispatcher.recover(op_id, wait_timeout=0.2)
        self.assertEqual(recovered.result_status, 'unresolved')
        self.assertIn('recorded_child_pid_reused', recovered.reasons)
        # Bound to the recorded identity, never to the process that now holds the pid.
        self.assertEqual(recovered.child['pid'], recorded['pid'])
        self.assertEqual(recovered.child['starttime'], recorded['starttime'])
        self.assertEqual(signalled, [])
        self.assertEqual(lease.get_lease(attempt).state, LeaseState.STARTING)
        replayed = self.dispatcher.recover(op_id)
        self.assertEqual(replayed.journal_digest, recovered.journal_digest)
        self.assertEqual(lease.get_lease(attempt).state, LeaseState.STARTING)

    def test_crash_before_temp_creation_recovers_to_a_durable_outcome_with_lease_starting(self):
        options, lease, attempt = self._crash_before_marker_temp()
        op_id = options['operation_id']
        recovered = self.dispatcher.recover(op_id, wait_timeout=1)
        # The recorded child is gone (original identity, reaped): the recorded exit was
        # never observed, so the outcome is a non-accepted durable record, never ok.
        self.assertNotEqual(recovered.result_status, 'ok')
        self.assertIsNone(recovered.exit)
        self.assertFalse(recovered.review_ready)
        self.assertEqual(lease.get_lease(attempt).state, LeaseState.STARTING)
        journal = adapter.Journal(self.dispatcher._op_dir(op_id) / 'journal.jsonl')
        self.assertIsNotNone(journal.last('outcome'))

    def test_marker_directory_entry_is_synced_after_temp_creation_and_after_rename(self):
        events = []
        real_sync, real_replace = adapter.storage._syncdir, adapter.os.replace
        target = self.base / 'journal.unresolved.json'

        def sync(path):
            events.append(('sync', str(path), [p.name for p in self.base.iterdir()]))
            return real_sync(path)

        def replace(src, dst):
            events.append(('replace',))
            return real_replace(src, dst)

        with mock.patch.object(adapter.storage, '_syncdir', side_effect=sync), \
                mock.patch.object(adapter.os, 'replace', side_effect=replace):
            adapter._write_marker_atomic(target, dict(schema=1))
        kinds = [event[0] for event in events]
        self.assertEqual(kinds, ['sync', 'replace', 'sync'])
        # The first sync sees the temp entry; the last sees the renamed marker.
        self.assertTrue(any(name.endswith('.tmp') for name in events[0][2]))
        self.assertIn('journal.unresolved.json', events[2][2])
        self.assertFalse(any(name.endswith('.tmp') for name in events[2][2]))


if __name__ == '__main__':
    unittest.main()
