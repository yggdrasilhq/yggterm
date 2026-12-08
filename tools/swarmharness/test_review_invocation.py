"""Real local marker/stop/crash controls; no model, credential or queue calls."""
from contextlib import contextmanager
from pathlib import Path
import fcntl
import hashlib
import json
import multiprocessing
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
import uuid

from . import review_jobs as jobs
from . import review_invocation as invocation
from .auth_run_admission import AdmissionController, _test_only_unbound_admission
from .auth_run_lease import LeaseState, LeaseStore, read_boot_id
from .native_auth_observation import (
    TrustedAcquisitionLog,
    TrustedProducer,
    observe_native_auth,
    register_provenance_verifier,
    seal_report,
)
from .test_id_fixtures import fixture_binding, mint_attempt_id
from .test_review_jobs import envelope
from .review_stage import PROTOCOL


def uid():
    return str(uuid.uuid4())


def crash_launch(root, workspace, job, options, phase):
    broker = invocation.Broker(root, worker_workspace=workspace, qualified_local=True)
    def crash(current):
        if current == phase:
            os._exit(23)
    broker._checkpoint = crash
    broker.launch(jobs.Store(job), **options, authorize=lambda plan, state: True)


def competing_launch(root, workspace, job, options, barrier, output):
    broker=invocation.Broker(root, worker_workspace=workspace, qualified_local=True)
    barrier.wait()
    try:
        receipt=broker.launch(jobs.Store(job), **options, authorize=lambda plan,state: True)
        receipt.process.wait(timeout=3)
        output.put('launched')
    except invocation.Hold:
        output.put('held')


class InvocationTests(unittest.TestCase):
    def setUp(self):
        scratch = Path.home()/'.yggterm/scratchpad/review-invocation-tests'
        scratch.mkdir(parents=True, exist_ok=True)
        self.tmp = tempfile.TemporaryDirectory(dir=scratch)
        self.base = Path(self.tmp.name)
        self.workspace = self.base/'workspace'
        self.workspace.mkdir(mode=0o700)
        self.root = self.base/'invocation'
        self.root.mkdir(mode=0o700)
        self.source = self.base/'stdin'
        self.source.write_bytes(b'invented review input')
        self.source.chmod(0o400)
        self.marker = self.base/'marker'
        self.store = jobs.Store(self.base/'job')
        admitted = envelope()
        admitted['protocol'] = PROTOCOL
        self.store.admit(admitted)
        # the attempt is minted by the lease authority the managed tests reserve at
        self.lease_path = self.base/'run-leases.sqlite'
        LeaseStore(self.lease_path).initialize(1, 0)
        state = self.store.change('claim', operation_id=uid(), expected_revision=0,
            generation=0,
            attempt_id=mint_attempt_id(LeaseStore(
                self.lease_path, boot_clock=lambda: time.clock_gettime(time.CLOCK_BOOTTIME),
                boot_id=read_boot_id)),
            data=dict(lease_seconds=30)).state
        self.store.change('stage', operation_id=uid(), expected_revision=1,
            token=state['attempt']['token'], generation=0, data=dict(local_subject_digest='7'*64))
        self.options = dict(expected_revision=2, token=state['attempt']['token'], generation=0,
            operation_ids=dict(intent=uid(), authorize=uid(), start=uid()),
            command=[sys.executable, '-I', '-c',
                'from pathlib import Path;import sys;'
                'p=Path(sys.argv[1]);p.open("ab").write(b"one\\n");'
                'print(sys.stdin.buffer.read().decode())', str(self.marker)],
            environment=dict(PATH='/usr/bin:/bin'), cwd=str(self.workspace), stdin_path=str(self.source))
        self.broker = invocation.Broker(self.root, worker_workspace=self.workspace, qualified_local=True)

    def tearDown(self):
        invocation.reap_unclaimed_children()
        self.tmp.cleanup()

    def launch(self, **changes):
        values=dict(self.options,authorize=lambda plan,state: True)
        if 'admission' in changes and getattr(self, 'lease_job', None) is not None:
            values['lease_job_id'] = self.lease_job
        values.update(changes)
        return self.broker.launch(self.store, **values)

    def reserve_claimed(self, controller, packet):
        """Reserve the claimed attempt under its canonical lease job id, checked
        against the binding a managed dispatch writes first."""
        state = self.store.get().state
        attempt, review = state["attempt"]["attempt_id"], state["job_id"]
        job = controller.canonical_job_id(attempt, packet, review_job_id=review,
                                          producer_code=None, producer_instance_id=None)
        self.lease_job = job
        return controller.reserve(attempt, job, packet, review_job_id=review,
                                  binding=fixture_binding(attempt, job, review))

    def test_held_child_token_hides_brief_and_claims_same_process(self):
        canary = 'PRIVATE_REVIEW_BRIEF_CANARY_9472'
        spawned = []
        spawn = subprocess.Popen

        def track(*args, **kwargs):
            child = spawn(*args, **kwargs)
            spawned.append(child)
            return child

        def checkpoint(phase):
            if phase == 'after_release':
                raise RuntimeError('fixture')

        self.broker._checkpoint = checkpoint
        with patch.object(invocation.subprocess, 'Popen', track):
            with self.assertRaises(invocation.Hold) as caught:
                self.launch(command=[sys.executable, '-c', 'import time; time.sleep(30)', canary])
        held = caught.exception
        for value in (str(held), repr(held), repr(held.args), repr(vars(held))):
            self.assertNotIn(canary, value)
        self.assertEqual(len(held.child_token), 32)
        child = invocation.claim_pending_child(held.child_token)
        self.assertIs(child, spawned[0])
        try:
            with self.assertRaises(invocation.Hold) as missing:
                invocation.claim_pending_child(held.child_token)
            self.assertEqual(str(missing.exception), 'pending_child_missing')
        finally:
            child.kill()
            child.wait(timeout=3)

    def test_unclaimed_child_is_killed_and_reaped(self):
        spawned = []
        spawn = subprocess.Popen

        def track(*args, **kwargs):
            child = spawn(*args, **kwargs)
            spawned.append(child)
            return child

        def checkpoint(phase):
            if phase == 'after_release':
                raise RuntimeError('fixture')

        self.broker._checkpoint = checkpoint
        with patch.object(invocation.subprocess, 'Popen', track):
            with self.assertRaises(invocation.Hold) as caught:
                self.launch(command=[sys.executable, '-c', 'import time; time.sleep(30)'])
        invocation.reap_unclaimed_children()
        self.assertIsNotNone(spawned[0].returncode)
        with self.assertRaises(invocation.Hold):
            invocation.claim_pending_child(caught.exception.child_token)

    def test_interrupt_after_release_registers_child_for_cleanup(self):
        spawned = []
        spawn = subprocess.Popen

        def track(*args, **kwargs):
            child = spawn(*args, **kwargs)
            spawned.append(child)
            return child

        def checkpoint(phase):
            if phase == 'after_release':
                raise KeyboardInterrupt

        self.broker._checkpoint = checkpoint
        with patch.object(invocation.subprocess, 'Popen', track):
            with self.assertRaises(KeyboardInterrupt):
                self.launch(command=[sys.executable, '-c', 'import time; time.sleep(30)'])
        invocation.reap_unclaimed_children()
        self.assertIsNotNone(spawned[0].returncode)

    def test_callback_hold_code_cannot_leak_brief(self):
        canary = 'PRIVATE_REVIEW_BRIEF_CANARY_9472'

        def authorize(_plan, _state):
            raise invocation.Hold(canary)

        with self.assertRaises(invocation.Hold) as caught:
            self.launch(authorize=authorize)
        self.assertEqual(caught.exception.code, 'invocation_unresolved')
        self.assertNotIn(canary, repr(vars(caught.exception)))

    def test_dispatch_cleanup_does_not_reap_another_threads_pending_child(self):
        registered = threading.Event()
        finish = threading.Event()
        children = []

        def other_dispatch():
            child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])
            token = invocation._register_pending_child(child)
            children.append((child, token))
            registered.set()
            finish.wait(5)

        thread = threading.Thread(target=other_dispatch)
        thread.start()
        try:
            self.assertTrue(registered.wait(5))
            invocation.reap_unclaimed_children(current_thread_only=True)
            child, token = children[0]
            self.assertIsNone(child.poll())
            self.assertIs(invocation.claim_pending_child(token), child)
            child.kill()
            child.wait(timeout=3)
        finally:
            finish.set()
            thread.join(5)

    def stop(self):
        state=self.store.get().state
        return self.store.change('stop', operation_id=uid(), expected_revision=state['revision'],
                                 generation=state['generation']).state

    def managed_admission(self, *, ttl_s=30, lease_ttl_s=30, clock=None):
        # Wall-clock epoch: the start barrier enforces the activation deadline with time.time().
        self.now = int(time.time())
        self._now0 = self.now
        active_clock = time.time if clock is None else clock
        state = self.store.get().state
        # The lease LIFETIME runs on the host's boot clock (gate 9, item 6). Tests that
        # move ``self.now`` forward to let a lease run out move this clock by the same
        # span; the real boot clock is read unpatched.
        boot_now = time.clock_gettime(time.CLOCK_BOOTTIME)
        lease = LeaseStore(self.lease_path, clock=active_clock,
                           boot_clock=lambda: boot_now + (self.now - self._now0),
                           boot_id=read_boot_id)
        lease.initialize(1, 0)
        controller = _test_only_unbound_admission(lease, clock=active_clock)
        # the barrier's own gate requires the real boot-clock contract; this fixture
        # stands in for it so the SIMULATED lifetime can be moved (the gate itself is
        # exercised by test_the_barrier_refuses_a_wall_lifetime_authority)
        patcher = patch.object(type(controller), 'lifetime_clock_is_boot',
                               new_callable=lambda: property(lambda _s: True))
        patcher.start()
        self.addCleanup(patcher.stop)
        binding = dict(binding_id="example", provider="openai", account_id="example-account",
                       host_id="example-host", pool_id="example-pool", harness="codex")
        packet = dict(
            current="example", candidates=[binding], pool_witnesses=[],
            slots={"example": "example-slot"}, policy_revision=1, stop_generation=0,
            observations=[dict(binding, auth="valid", capacity="available",
                               observed_at=self.now, valid_until=self.now + lease_ttl_s, reset_at=None)],
        )
        attempt = state["attempt"]["attempt_id"]
        result = self.reserve_claimed(controller, packet)
        self.assertTrue(result.reservation.ok)
        self.now = result.reservation.lease.challenge_issued_at
        chal = result.reservation.lease.activation_challenge
        fp = hashlib.sha256(f"sub:{binding['account_id']}".encode()).hexdigest()[:16]
        acq_log = TrustedAcquisitionLog(clock=lambda: self.now)

        def _produce(b, *, activation=None, acquisition_log=None):
            payload = {
                "ok": True, "auth": "valid",
                "windows": {
                    "five_hour": {"used_fraction": 0.1, "reset_at": self.now + 18000},
                    "weekly": {"used_percent": 10.0, "reset_at": self.now + 604800},
                },
            }
            prov = {
                "producer_code": "codex_ro", "source": "codex_readonly_status",
                "observed_at": self.now, "scope": "account", "status_only": False,
                "billing_tier": "subscription", "group": "codex-default",
                "account_id": b["account_id"], "host_id": b["host_id"], "pool_id": b["pool_id"],
                "account_fingerprint": fp,
            }
            if activation is not None and acquisition_log is not None:
                prov["acquisition_id"] = acquisition_log.append(nonce=activation["challenge"], payload=payload,
                    observed_at=prov["observed_at"], binding_id=b["binding_id"],
                    account_fingerprint=prov["account_fingerprint"])["acquisition_id"]
            return {"identity": dict(b), "provenance": prov, "payload": payload}

        self._managed_activation = observe_native_auth(
            binding,
            producer_code="codex_ro",
            trusted_producers={"codex_ro": TrustedProducer(_produce, acq_log)},
            provenance_verifier=register_provenance_verifier(lambda env, c, b, *, activation=None, acquisition_log=None: (
                lambda acq_id, rec: {
                    "verified": True,
                    "report_seal": seal_report(env["identity"], env["provenance"], env["payload"]),
                    "account_fingerprint": fp, "host_id": b["host_id"], "trust_class": c.trust_class,
                    "lease_id": activation["lease_id"],
                    "lease_expires_at": activation["expires_at"],
                    "acquisition_id": acq_id,
                    **({"nonce": rec["nonce"], "acquired_at": rec["acquired_at"], "payload_sha256": rec["payload_sha256"]} if rec else {}),
                }
            )(
                env["provenance"].get("acquisition_id"),
                acquisition_log.lookup(env["provenance"].get("acquisition_id")) if acquisition_log is not None else None,
            )),
            now=self.now, ttl_s=ttl_s,
            lease={"lease_id": attempt, "binding_id": binding["binding_id"],
                   "account_id": binding["account_id"], "host_id": binding["host_id"],
                   "active": True, "expires_at": result.reservation.lease.valid_until},
            purpose="activation", activation_challenge=chal,
            requested_group="codex-default", requested_plan="subscription",
        )
        return lease, controller, packet, attempt

    def test_managed_release_keeps_child_blocked_until_fences_exit(self):
        lease, controller, packet, attempt = self.managed_admission()
        original = lease.guard_start
        calls = 0

        @contextmanager
        def guard(accepted):
            nonlocal calls
            calls += 1
            with original(accepted):
                yield
                if calls == 1:
                    self.assertFalse(self.marker.exists())
        with patch.object(lease, "guard_start", guard):
            result = self.launch(
                admission=controller, admission_packet=packet,
                activation_evidence=self._managed_activation,
            )
        self.assertEqual(calls, 2)
        self.assertEqual(result.process.wait(timeout=3), 0)
        self.assertEqual(self.marker.read_bytes(), b"one\n")
        self.assertEqual(lease.get_lease(attempt).state, LeaseState.STARTING)
        with self.assertRaises(invocation.Hold):
            self.launch(
                admission=controller, admission_packet=packet,
                activation_evidence=self._managed_activation,
            )
        self.assertEqual(self.marker.read_bytes(), b"one\n")

    def test_grant_accepted_after_activation_deadline_never_execs(self):
        # The barrier enforces the activation deadline when it accepts the grant
        # (EOF), not only before G: a delay between G and EOF that crosses the
        # deadline leaves the child unexecuted and the lease STARTING.
        lease, controller, packet, attempt = self.managed_admission(ttl_s=2, lease_ttl_s=30)

        def delay_past_deadline(phase):
            if phase == "after_grant_write":
                time.sleep(3)

        self.broker._checkpoint = delay_past_deadline
        receipt = self.launch(
            admission=controller, admission_packet=packet,
            activation_evidence=self._managed_activation,
        )
        self.assertEqual(receipt.process.wait(timeout=5), 125)
        self.assertFalse(self.marker.exists())
        self.assertEqual(lease.get_lease(attempt).state, LeaseState.STARTING)

    def test_managed_activation_expiry_during_guard_teardown_blocks_release(self):
        self.now = int(time.time())
        with patch.object(time, "time", lambda: self.now):
            lease, controller, packet, attempt = self.managed_admission(ttl_s=10, lease_ttl_s=120)
            original = lease.guard_start
            calls = 0

            @contextmanager
            def guard(accepted):
                nonlocal calls
                calls += 1
                with original(accepted):
                    yield
                    if calls == 1:
                        self.now += 15

            with patch.object(lease, "guard_start", guard):
                with self.assertRaises(invocation.Hold) as caught:
                    self.launch(
                        admission=controller, admission_packet=packet,
                        activation_evidence=self._managed_activation,
                    )
        self.assertEqual(caught.exception.code, "managed_release_held")
        self.assertEqual(caught.exception.native_effect, "NOT_RELEASED")
        self.assertEqual(invocation.claim_pending_child(caught.exception.child_token).returncode, 125)
        self.assertFalse(self.marker.exists())
        self.assertEqual(lease.get_lease(attempt).state, LeaseState.STARTING)

    def test_managed_stop_during_guard_teardown_blocks_release(self):
        lease, controller, packet, attempt = self.managed_admission()
        original = self.store.guard_authorized_start
        calls = 0
        stop_committed = False

        @contextmanager
        def guard(state):
            nonlocal calls, stop_committed
            calls += 1
            with original(state):
                yield
            if calls == 1:
                stopped_state = self.stop()
                self.assertTrue(stopped_state["stopped"])
                stop_committed = True

        with patch.object(self.store, "guard_authorized_start", guard):
            with self.assertRaises(invocation.Hold) as caught:
                self.launch(
                    admission=controller, admission_packet=packet,
                    activation_evidence=self._managed_activation,
                )
        self.assertTrue(stop_committed)
        self.assertEqual(caught.exception.code, "managed_release_held")
        self.assertEqual(caught.exception.native_effect, "NOT_RELEASED")
        self.assertEqual(invocation.claim_pending_child(caught.exception.child_token).returncode, 125)
        self.assertFalse(self.marker.exists())
        self.assertEqual(lease.get_lease(attempt).state, LeaseState.STARTING)

    def test_managed_interrupt_after_p_never_execs(self):
        lease, controller, packet, attempt = self.managed_admission()
        def abort_after_p(phase):
            if phase == "after_managed_prepare":
                raise RuntimeError("interrupted after P")
        self.broker._checkpoint = abort_after_p
        with self.assertRaises(invocation.Hold) as caught:
            self.launch(
                admission=controller, admission_packet=packet,
                activation_evidence=self._managed_activation,
            )
        self.assertEqual(caught.exception.native_effect, "NOT_RELEASED")
        self.assertEqual(invocation.claim_pending_child(caught.exception.child_token).returncode, 125)
        self.assertFalse(self.marker.exists())
        self.assertEqual(lease.get_lease(attempt).state, LeaseState.STARTING)

    def test_managed_stop_after_start_permission_blocks_release(self):
        lease, controller, packet, attempt = self.managed_admission()
        self.broker._checkpoint = lambda phase: self.stop() if phase == "before_managed_release" else None
        with self.assertRaises(invocation.Hold) as caught:
            self.launch(
                admission=controller, admission_packet=packet,
                activation_evidence=self._managed_activation,
            )
        self.assertEqual(caught.exception.native_effect, "NOT_RELEASED")
        self.assertFalse(self.marker.exists())
        self.assertEqual(lease.get_lease(attempt).state, LeaseState.STARTING)

    def test_managed_expiry_after_start_permission_blocks_release(self):
        self.now = int(time.time())
        with patch.object(time, "time", lambda: self.now):
            lease, controller, packet, attempt = self.managed_admission()
            def expire(phase):
                if phase == "before_managed_release":
                    self.now += 30
            self.broker._checkpoint = expire
            with self.assertRaises(invocation.Hold) as caught:
                self.launch(
                    admission=controller, admission_packet=packet,
                    activation_evidence=self._managed_activation,
                )
        self.assertEqual(caught.exception.native_effect, "NOT_RELEASED")
        self.assertFalse(self.marker.exists())
        self.assertEqual(lease.get_lease(attempt).state, LeaseState.STARTING)

    def test_managed_activation_expiry_after_begin_blocks_release(self):
        self.now = int(time.time())
        with patch.object(time, "time", lambda: self.now):
            lease, controller, packet, attempt = self.managed_admission(ttl_s=10, lease_ttl_s=120)
            def expire_activation(phase):
                if phase == "before_managed_release":
                    self.now += 15
            self.broker._checkpoint = expire_activation
            with self.assertRaises(invocation.Hold) as caught:
                self.launch(
                    admission=controller, admission_packet=packet,
                    activation_evidence=self._managed_activation,
                )
        self.assertEqual(caught.exception.code, "managed_release_held")
        self.assertEqual(caught.exception.native_effect, "NOT_RELEASED")
        self.assertEqual(invocation.claim_pending_child(caught.exception.child_token).returncode, 125)
        self.assertFalse(self.marker.exists())
        self.assertEqual(lease.get_lease(attempt).state, LeaseState.STARTING)

    def test_managed_lease_fence_advance_blocks_release(self):
        lease, controller, packet, attempt = self.managed_admission()
        def advance(phase):
            if phase == "before_managed_release":
                receipt = lease.advance_fence(expected_policy_revision=1, expected_stop_generation=0,
                                              policy_revision=2, stop_generation=0)
                self.assertTrue(receipt.ok)
        self.broker._checkpoint = advance
        with self.assertRaises(invocation.Hold) as caught:
            self.launch(
                admission=controller, admission_packet=packet,
                activation_evidence=self._managed_activation,
            )
        self.assertEqual(caught.exception.native_effect, "NOT_RELEASED")
        self.assertFalse(self.marker.exists())
        self.assertEqual(lease.get_lease(attempt).state, LeaseState.STARTING)

    def test_managed_begin_lost_reply_preserves_attempt_without_release(self):
        lease, controller, packet, attempt = self.managed_admission()
        original = controller.begin
        def lost_reply(*args, **kwargs):
            self.assertTrue(original(*args, **kwargs).launch_granted)
            raise OSError("fixture lost reply")
        with patch.object(controller, "begin", lost_reply):
            with self.assertRaises(invocation.Hold) as caught:
                self.launch(
                    admission=controller, admission_packet=packet,
                    activation_evidence=self._managed_activation,
                )
        self.assertEqual(caught.exception.native_effect, "NOT_RELEASED")
        self.assertEqual(lease.get_lease(attempt).state, LeaseState.STARTING)
        self.assertFalse(self.marker.exists())
        with self.assertRaises(invocation.Hold):
            self.launch(
                admission=controller, admission_packet=packet,
                activation_evidence=self._managed_activation,
            )

    def test_interrupted_fence_teardown_does_not_release_managed_child(self):
        _, controller, packet, _ = self.managed_admission()
        real_close = os.close
        closing_managed_fence = False
        interrupted = []
        spawned = []
        spawn = subprocess.Popen

        def track_child(*args, **kwargs):
            child = spawn(*args, **kwargs)
            spawned.append(child)
            return child

        def checkpoint(phase):
            nonlocal closing_managed_fence
            if phase == "before_managed_release":
                closing_managed_fence = True

        def interrupt_close(fd):
            if closing_managed_fence and not interrupted:
                try:
                    is_fence = Path(os.readlink(f"/proc/self/fd/{fd}")) == self.store.root / "fence"
                except OSError:
                    is_fence = False
                if is_fence:
                    interrupted.append(fd)
                    raise KeyboardInterrupt
            return real_close(fd)

        self.broker._checkpoint = checkpoint
        try:
            with patch.object(jobs.os, "close", interrupt_close), patch.object(
                invocation.subprocess, "Popen", track_child,
            ):
                with self.assertRaises(KeyboardInterrupt):
                    self.launch(
                        admission=controller, admission_packet=packet,
                        activation_evidence=self._managed_activation,
                    )
            self.assertEqual(len(spawned), 1)
            self.assertEqual(spawned[0].wait(timeout=3), 125)
            self.assertEqual(len(interrupted), 1)
            with self.assertRaises(jobs.Hold) as held:
                self.store.get()
            self.assertEqual(str(held.exception), "store_busy")
            self.assertFalse(self.marker.exists())
        finally:
            for fd in interrupted:
                real_close(fd)

    def test_managed_uncertain_grant_write_can_execute_at_most_once(self):
        lease, controller, packet, attempt = self.managed_admission()
        write = os.write

        def lose_reply(fd, data):
            written = write(fd, data)
            if data[:1] == b"G":  # the grant carries the activation deadline after G
                raise OSError("fixture response lost after grant")
            return written

        with patch.object(invocation.os, "write", lose_reply):
            with self.assertRaises(invocation.Hold) as caught:
                self.launch(
                    admission=controller, admission_packet=packet,
                    activation_evidence=self._managed_activation,
                )
        self.assertEqual(caught.exception.native_effect, "UNKNOWN")
        self.assertEqual(invocation.claim_pending_child(caught.exception.child_token).wait(timeout=3), 0)
        self.assertEqual(lease.get_lease(attempt).state, LeaseState.STARTING)
        with self.assertRaises(invocation.Hold):
            self.launch(
                admission=controller, admission_packet=packet,
                activation_evidence=self._managed_activation,
            )
        self.assertEqual(self.marker.read_bytes(), b"one\n")

    def test_managed_changed_slot_and_partial_options_hold(self):
        lease, controller, packet, attempt = self.managed_admission()
        with self.assertRaises(invocation.Hold):
            self.launch(admission=controller)
        packet["slots"]["example"] = "another-slot"
        with self.assertRaises(invocation.Hold) as caught:
            self.launch(admission=controller, admission_packet=packet)
        self.assertEqual(caught.exception.native_effect, "NOT_RELEASED")
        self.assertFalse(self.marker.exists())
        self.assertEqual(lease.get_lease(attempt).state, LeaseState.RESERVED)

    def test_authorization_and_no_execution_under_either_fence(self):
        phases=[]
        def checkpoint(phase):
            phases.append(phase)
            if phase in ('before_authorize','after_authorize','before_release'):
                self.assertFalse(self.marker.exists())
            if phase == 'before_release':
                with (self.root/'.lock').open('r+') as lock:
                    fcntl.flock(lock, fcntl.LOCK_EX|fcntl.LOCK_NB)
                self.assertEqual(self.store.get().state['state'], 'submission-authorized')
        self.broker._checkpoint=checkpoint
        result=self.launch()
        self.assertEqual(result.process.wait(timeout=3),0)
        self.assertEqual(self.marker.read_bytes(),b'one\n')
        self.assertIn(b'invented review input',(self.root/'stdout').read_bytes())
        self.assertEqual(result.job_state['state'],'invocation-started')
        self.assertEqual(result.native_session_identity,'UNVERIFIED')
        self.assertEqual(result.task_acceptance,'PENDING')
        self.assertEqual(phases[-1],'after_start')

    def test_missing_negative_unknown_verifier_never_spawns(self):
        for verifier in [None,lambda p,s: False,lambda p,s: {},lambda p,s: 1]:
            with self.subTest(verifier=verifier), patch.object(subprocess,'Popen') as spawn:
                with self.assertRaises(invocation.Hold):
                    self.launch(authorize=verifier)
                spawn.assert_not_called()
        self.assertEqual(self.store.get().state['state'],'staged')

    def test_second_verification_failure_cleans_blocked_broker(self):
        calls=[]
        def verifier(plan,state):
            calls.append(state['state'])
            return len(calls)==1
        with self.assertRaises(invocation.Hold) as held:
            self.launch(authorize=verifier)
        self.assertEqual(held.exception.native_effect,'NOT_RELEASED')
        self.assertEqual(invocation.claim_pending_child(held.exception.child_token).returncode,125)
        self.assertFalse(self.marker.exists())
        self.assertEqual(calls,['staged','invocation-intent'])

    def test_stop_wins_before_authorization_zero_program_executions(self):
        def checkpoint(phase):
            if phase=='before_authorize': self.stop()
        self.broker._checkpoint=checkpoint
        with self.assertRaises(invocation.Hold) as held: self.launch()
        self.assertEqual(held.exception.native_effect,'NOT_RELEASED')
        self.assertEqual(invocation.claim_pending_child(held.exception.child_token).returncode,125)
        self.assertFalse(self.marker.exists())
        self.assertTrue(self.store.get().state['stopped'])

    def test_authorization_wins_later_stop_cannot_apply_or_retry(self):
        def checkpoint(phase):
            if phase=='after_authorize': self.stop()
        self.broker._checkpoint=checkpoint
        with self.assertRaises(invocation.Hold) as held: self.launch()
        self.assertEqual(held.exception.native_effect,'UNKNOWN')
        invocation.claim_pending_child(held.exception.child_token).wait(timeout=3)
        self.assertEqual(self.marker.read_bytes(),b'one\n')
        with self.assertRaises(invocation.Hold): self.launch()
        self.assertEqual(self.marker.read_bytes(),b'one\n')

    def test_exact_retry_never_duplicates(self):
        result=self.launch();result.process.wait(timeout=3)
        with self.assertRaises(invocation.Hold):self.launch()
        self.assertEqual(self.marker.read_bytes(),b'one\n')

    def test_two_processes_cannot_duplicate_a_marker(self):
        ctx=multiprocessing.get_context('spawn')
        barrier,output=ctx.Barrier(2),ctx.Queue()
        workers=[ctx.Process(target=competing_launch,args=(self.root,self.workspace,
            self.store.root,self.options,barrier,output)) for _ in range(2)]
        try:
            for worker in workers:worker.start()
            for worker in workers:
                worker.join(10)
                self.assertEqual(worker.exitcode,0)
            self.assertEqual(sorted(output.get(timeout=2) for _ in workers),['held','launched'])
            self.assertEqual(self.marker.read_bytes(),b'one\n')
        finally:
            for worker in workers:
                if worker.is_alive():
                    worker.kill()
                    worker.join(2)
            output.close()
            output.join_thread()

    def test_same_job_and_operations_in_two_roots_require_reconciliation(self):
        second_root=self.base/'second-invocation';second_root.mkdir(mode=0o700)
        second=invocation.Broker(second_root,worker_workspace=self.workspace,qualified_local=True)
        both=threading.Barrier(2,timeout=3)
        first_ready,first_intent,second_done=threading.Event(),threading.Event(),threading.Event()
        outcomes={}
        def verifier(name):
            def verify(plan,state):
                if state['state']=='staged':
                    if name=='first':first_ready.set()
                    both.wait()
                return True
            return verify
        def first_checkpoint(phase):
            if phase=='after_intent':
                first_intent.set()
                self.assertTrue(second_done.wait(3))
        def second_checkpoint(phase):
            if phase=='before_intent':self.assertTrue(first_intent.wait(3))
        self.broker._checkpoint=first_checkpoint
        second._checkpoint=second_checkpoint
        def run(name,broker):
            try:
                result=broker.launch(self.store,**self.options,authorize=verifier(name))
                outcomes[name]=('receipt',result.process.wait(timeout=3))
            except invocation.Hold as held:
                outcomes[name]=('held',held.code,held.child_token is None)
            finally:
                if name=='second':second_done.set()
        workers=[threading.Thread(target=run,args=('first',self.broker)),
                 threading.Thread(target=run,args=('second',second))]
        workers[0].start()
        self.assertTrue(first_ready.wait(3))
        workers[1].start()
        for worker in workers:worker.join(6)
        self.assertFalse(any(worker.is_alive() for worker in workers))
        self.assertEqual(outcomes['first'],('receipt',0))
        self.assertEqual(outcomes['second'],('held','invocation_intent_requires_reconciliation',True))
        self.assertEqual(self.marker.read_bytes(),b'one\n')

    def test_reconciled_authorization_never_releases_broker(self):
        original=self.store.change
        def reconcile(action,**kwargs):
            result=original(action,**kwargs)
            return jobs.Receipt(result.state,True) if action=='authorize' else result
        with patch.object(self.store,'change',side_effect=reconcile):
            with self.assertRaises(invocation.Hold) as held:self.launch()
        self.assertEqual(held.exception.code,'submission_authorization_requires_reconciliation')
        self.assertEqual(invocation.claim_pending_child(held.exception.child_token).returncode,125)
        self.assertFalse(self.marker.exists())

    def test_loader_environment_has_no_effect_before_authorization(self):
        loader_marker=self.base/'loader-marker'
        source=self.base/'loader.c';library=self.base/'loader.so'
        source.write_text('#include <fcntl.h>\n#include <unistd.h>\n'
            '__attribute__((constructor)) static void mark(void) {'
            'int f=open('+json.dumps(str(loader_marker))+',O_WRONLY|O_CREAT|O_APPEND,0600);'
            'if(f>=0){write(f,"effect\\n",7);close(f);}}\n')
        subprocess.run(['/usr/bin/cc','-shared','-fPIC','-o',str(library),str(source)],
            check=True,timeout=10,env=dict(PATH='/usr/bin:/bin',TMPDIR=str(self.base)))
        def verify(plan,state):
            if state['state']=='staged':return True
            time.sleep(.15)  # Let the real blocked helper finish its safe startup.
            self.assertFalse(loader_marker.exists())
            return False
        with self.assertRaises(invocation.Hold) as held:
            self.launch(environment=dict(PATH='/usr/bin:/bin',LD_PRELOAD=str(library)),authorize=verify)
        self.assertEqual(held.exception.native_effect,'NOT_RELEASED')
        self.assertFalse(loader_marker.exists())
        self.assertFalse(self.marker.exists())
        # A fresh independent admitted fixture proves the requested environment
        # is actually applied after grant, rather than silently discarded.
        case=InvocationTests('test_exact_retry_never_duplicates');case.setUp()
        try:
            result=case.launch(environment=dict(PATH='/usr/bin:/bin',LD_PRELOAD=str(library)))
            self.assertEqual(result.process.wait(timeout=3),0)
            self.assertEqual(loader_marker.read_bytes(),b'effect\n')
        finally:case.tearDown()

    def test_requested_environment_values_are_not_persisted_in_metadata(self):
        result=self.launch(environment=dict(PATH='/usr/bin:/bin',EXAMPLE_VALUE='invented-ephemeral-value'))
        result.process.wait(timeout=3)
        for name in ['intent.json','broker.json']:
            self.assertNotIn(b'invented-ephemeral-value',(self.root/name).read_bytes())

    def test_unknown_storage_is_retained_and_never_used(self):
        unexpected=self.root/'future.json'
        unexpected.write_bytes(b'invented future format')
        with self.assertRaises(invocation.Hold):self.launch()
        self.assertEqual(unexpected.read_bytes(),b'invented future format')
        self.assertFalse(self.marker.exists())

    def test_controller_container_mutation_does_not_change_execution(self):
        calls=[]
        def verifier(plan,state):
            calls.append(plan)
            self.options['command'][:]=['/usr/bin/false']
            self.options['environment']['CHANGED']='later'
            return True
        result=self.launch(authorize=verifier)
        self.assertEqual(result.process.wait(timeout=3),0)
        self.assertEqual(self.marker.read_bytes(),b'one\n')
        self.assertEqual(calls[0],calls[1])

    def test_stale_claim_and_unsafe_input_start_no_program(self):
        for changes in [dict(expected_revision=1),dict(expected_revision=True),dict(token=uid()),
                        dict(generation=1),dict(generation=False)]:
            with self.subTest(changes=changes),self.assertRaises(invocation.Hold):self.launch(**changes)
        self.source.chmod(0o600)
        with self.assertRaises(invocation.Hold):self.launch()
        self.assertFalse(self.marker.exists())

    def test_persistent_receipt_failure_remains_typed_before_release(self):
        original=invocation.storage._write
        def fail(path,*args,**kwargs):
            if path.name=='broker.json':raise OSError('invented persistent disk fault')
            return original(path,*args,**kwargs)
        with patch.object(invocation.storage,'_write',side_effect=fail):
            with self.assertRaises(invocation.Hold) as held:self.launch()
        self.assertEqual(held.exception.native_effect,'NOT_RELEASED')
        self.assertEqual(invocation.claim_pending_child(held.exception.child_token).returncode,125)
        self.assertTrue(held.exception.no_retry_authorized)
        self.assertFalse(self.marker.exists())

    def test_postrelease_store_failure_retains_process_and_no_retry(self):
        original=self.store.change
        def fail(action,**kwargs):
            if action=='record_start':raise jobs.Hold('invented storage failure')
            return original(action,**kwargs)
        with patch.object(self.store,'change',side_effect=fail):
            with self.assertRaises(invocation.Hold) as held:self.launch()
        self.assertEqual(held.exception.native_effect,'UNKNOWN')
        self.assertTrue(held.exception.no_retry_authorized)
        invocation.claim_pending_child(held.exception.child_token).wait(timeout=3)
        with self.assertRaises(invocation.Hold):self.launch()
        self.assertEqual(self.marker.read_bytes(),b'one\n')

    def test_crash_boundaries_retain_history_and_never_duplicate(self):
        context=multiprocessing.get_context('spawn')
        # Each case owns a separate real job/root and its own marker child.
        for phase in ['before_intent','after_intent','after_authorize','after_release','after_start']:
            case=InvocationTests('test_exact_retry_never_duplicates');case.setUp()
            try:
                worker=context.Process(target=crash_launch,args=(case.root,case.workspace,
                    case.store.root,case.options,phase))
                worker.start();worker.join(5)
                self.assertEqual(worker.exitcode,23,phase)
                if phase in ['before_intent','after_intent','after_authorize']:
                    time.sleep(.08)
                    self.assertFalse(case.marker.exists(),phase)
                else:
                    deadline=time.monotonic()+3
                    while not case.marker.exists() and time.monotonic()<deadline:time.sleep(.01)
                    self.assertEqual(case.marker.read_bytes(),b'one\n',phase)
                with case.assertRaises(invocation.Hold):case.launch()
            finally:case.tearDown()

    def test_committed_stop_during_lost_write_ack_recovery_retains_starting(self):
        # The grant write fails after possible delivery. The stop may only commit
        # once both fences have unwound, and the grant pipe must already be at EOF
        # by then: the executable release is decided while the fences are held.
        lease, controller, packet, attempt = self.managed_admission()
        real_write = os.write
        real_job_guard = self.store.guard_authorized_start
        grant_fds = []
        stop_committed = False
        eof_before_stop = False

        def lost_ack_write(fd, data):
            written = real_write(fd, data)
            if bytes(data[:1]) == b"G":
                grant_fds.append(fd)
                raise OSError("lost write ack")
            return written

        @contextmanager
        def stop_on_grant_fence_exit(expected_state):
            nonlocal stop_committed, eof_before_stop
            try:
                with real_job_guard(expected_state):
                    yield
            finally:
                if grant_fds and not stop_committed:
                    try:
                        os.fstat(grant_fds[0])
                    except OSError:
                        eof_before_stop = True
                    stopped = self.stop()
                    self.assertTrue(stopped["stopped"])
                    stop_committed = True

        with patch("os.write", side_effect=lost_ack_write), \
                patch.object(self.store, "guard_authorized_start", stop_on_grant_fence_exit):
            with self.assertRaises(invocation.Hold) as caught:
                self.launch(
                    admission=controller, admission_packet=packet,
                    activation_evidence=self._managed_activation,
                )
        self.assertTrue(stop_committed)
        self.assertTrue(eof_before_stop)
        self.assertEqual(caught.exception.native_effect, "UNKNOWN")
        self.assertEqual(lease.get_lease(attempt).state, LeaseState.STARTING)
        invocation.claim_pending_child(caught.exception.child_token).wait(timeout=3)

    def test_non_wall_authority_clock_holds_before_spawn(self):
        injected_now = int(time.time()) + 100
        lease = LeaseStore(self.lease_path, clock=lambda: injected_now,
                           boot_clock=lambda: time.clock_gettime(time.CLOCK_BOOTTIME),
                           boot_id=read_boot_id)
        lease.initialize(1, 0)
        controller = _test_only_unbound_admission(lease, clock=lambda: injected_now)
        binding = dict(binding_id="example", provider="openai", account_id="example-account",
                       host_id="example-host", pool_id="example-pool", harness="codex")
        packet = dict(
            current="example", candidates=[binding], pool_witnesses=[],
            slots={"example": "example-slot"}, policy_revision=1, stop_generation=0,
            observations=[dict(binding, auth="valid", capacity="available",
                               observed_at=injected_now, valid_until=injected_now + 30, reset_at=None)],
        )
        res = self.reserve_claimed(controller, packet)
        self.assertTrue(res.reservation.ok)
        with self.assertRaises(invocation.Hold) as caught:
            self.launch(
                admission=controller, admission_packet=packet,
                activation_evidence=None,
            )
        self.assertEqual(caught.exception.code, "incompatible_authority_clock")
        self.assertEqual(caught.exception.native_effect, "NOT_RELEASED")
        self.assertIsNone(caught.exception.child_token)
        self.assertFalse(self.marker.exists())

    def test_the_barrier_refuses_a_wall_lifetime_authority(self):
        """Gate 9, item 6: a grant is released only against an authority that judges
        lifetimes on its boot-time clock under the boot id. A store on the real wall
        clock whose lifetime clock is anything else holds before any spawn."""
        now = int(time.time())
        lease = LeaseStore(self.lease_path,                 # real wall clock, not the boot clock
                           boot_clock=lambda: time.clock_gettime(time.CLOCK_BOOTTIME),
                           boot_id=read_boot_id)
        lease.initialize(1, 0)
        controller = _test_only_unbound_admission(lease)
        self.assertTrue(controller.clock_is_wall)
        self.assertFalse(controller.lifetime_clock_is_boot)
        binding = dict(binding_id="example", provider="openai", account_id="example-account",
                       host_id="example-host", pool_id="example-pool", harness="codex")
        packet = dict(
            current="example", candidates=[binding], pool_witnesses=[],
            slots={"example": "example-slot"}, policy_revision=1, stop_generation=0,
            observations=[dict(binding, auth="valid", capacity="available",
                               observed_at=now, valid_until=now + 30, reset_at=None)],
        )
        self.assertTrue(self.reserve_claimed(controller, packet).reservation.ok)
        with self.assertRaises(invocation.Hold) as caught:
            self.launch(admission=controller, admission_packet=packet, activation_evidence=None)
        self.assertEqual(caught.exception.code, "incompatible_authority_clock")
        self.assertFalse(self.marker.exists())
        # the production default is the contract: nothing to inject, nothing refused
        default = _test_only_unbound_admission(LeaseStore(self.base / 'default-leases.sqlite'))
        self.assertTrue(default.clock_is_wall and default.lifetime_clock_is_boot)

    def test_real_sigint_deferred_around_managed_grant_until_settlement(self):
        lease, controller, packet, attempt = self.managed_admission()
        phases = []
        sigint_sent = {'sent': False}
        orig_handler = signal.getsignal(signal.SIGINT)
        delivered = []

        def record_sigint(signum, frame):
            delivered.append(phases[-1] if phases else 'none')
            raise KeyboardInterrupt

        def checkpoint(phase):
            phases.append(phase)
            if phase == 'after_grant_write' and not sigint_sent['sent']:
                sigint_sent['sent'] = True
                os.kill(os.getpid(), signal.SIGINT)
                # Still inside masked section: SIGINT must not have been delivered yet.
                self.assertEqual(delivered, [])

        self.broker._checkpoint = checkpoint
        signal.signal(signal.SIGINT, record_sigint)
        try:
            with self.assertRaises(KeyboardInterrupt):
                self.launch(
                    admission=controller, admission_packet=packet,
                    activation_evidence=self._managed_activation,
                )
        finally:
            signal.signal(signal.SIGINT, orig_handler)
        self.assertTrue(sigint_sent['sent'])
        self.assertEqual(delivered, ['after_start'])
        attempt_state = self.store.get().state['attempt']
        self.assertIn('receipt_sha256', attempt_state)
        self.assertEqual(lease.get_lease(attempt).state, LeaseState.STARTING)
        broker_meta = json.loads((self.base / 'invocation' / 'broker.json').read_text())
        _, _ = os.waitpid(broker_meta['broker_pid'], 0)

    def test_process_identity_is_recorded_before_the_grant(self):
        # item 1: boot, process group and start time are durable BEFORE the grant
        # byte, so a crash between grant and child_started can be settled.
        lease, controller, packet, attempt = self.managed_admission()
        seen = {}

        def checkpoint(phase):
            if phase == 'before_managed_release':
                meta = json.loads((self.base / 'invocation' / 'broker.json').read_text())
                fields = (Path('/proc') / str(meta['broker_pid']) / 'stat').read_text(
                    ).rsplit(')', 1)[1].split()
                seen.update(meta=meta, group=int(fields[2]), token=fields[19],
                            boot=Path('/proc/sys/kernel/random/boot_id').read_text().strip())
        self.broker._checkpoint = checkpoint
        receipt = self.launch(admission=controller, admission_packet=packet,
                              activation_evidence=self._managed_activation)
        self.assertEqual(receipt.process.wait(timeout=5), 0)
        meta = seen['meta']
        self.assertEqual(meta['boot_id'], seen['boot'])
        self.assertEqual(meta['process_group'], seen['group'])
        self.assertEqual(meta['process_group'], meta['broker_pid'])
        self.assertEqual(meta['process_start_token'], seen['token'])

    def test_working_directory_swapped_after_authorization_is_never_entered(self):
        # cycle 5b item 10: the directory the child ENTERS is the one bound (by
        # descriptor) before authorization, never whatever the path names at spawn
        original = os.stat(self.workspace)
        swapped = {}

        def authorize(plan, state):
            if not swapped:
                os.rename(self.workspace, str(self.workspace) + '.authorized')
                os.mkdir(self.workspace, 0o700)          # a different directory, same path
                swapped['replacement'] = os.stat(self.workspace)
            return True

        def checkpoint(phase):
            if phase == 'before_authorize':              # the child exists, pre-grant
                meta = json.loads((self.base / 'invocation' / 'broker.json').read_text())
                swapped['entered'] = os.stat(f"/proc/{meta['broker_pid']}/cwd")

        self.broker._checkpoint = checkpoint
        receipt = self.launch(authorize=authorize)
        receipt.process.wait(timeout=5)
        entered = swapped['entered']
        self.assertEqual((entered.st_dev, entered.st_ino), (original.st_dev, original.st_ino))
        self.assertNotEqual(entered.st_ino, swapped['replacement'].st_ino)
        intent = json.loads((self.root / 'intent.json').read_text())
        self.assertEqual(intent['cwd'][1:], [original.st_dev, original.st_ino])

    def _reviewer_fds(self, **changes):
        report = self.base / 'fds.json'
        code = ("import os,sys,json\nout={}\n"
                "for n in os.listdir('/proc/self/fd'):\n"
                " try:out[n]=os.readlink('/proc/self/fd/'+n)\n"
                " except OSError:pass\n"
                "open(sys.argv[1],'w').write(json.dumps(out))\n")
        receipt = self.launch(command=[sys.executable, '-I', '-c', code, str(report)], **changes)
        self.assertEqual(receipt.process.wait(timeout=10), 0)
        return {int(k): v for k, v in json.loads(report.read_text()).items()}

    def test_no_inherited_descriptor_survives_into_the_reviewer(self):
        # cycle 5c item 16: the bound cwd descriptor (and any fd > 2) is closed by the
        # barrier before exec; only the reviewer's own descriptors remain
        fds = self._reviewer_fds()
        inherited = {n: t for n, t in fds.items()
                     if n > 2 and not t.startswith('/proc/')}
        self.assertEqual(inherited, {}, fds)
        self.assertNotIn(os.path.realpath(self.workspace), fds.values())

    def test_an_execute_only_working_directory_launches(self):
        # cycle 5c item 17: a directory the child can enter but not read
        os.chmod(self.workspace, 0o100)
        fds = None
        try:
            fds = self._reviewer_fds()
        finally:
            os.chmod(self.workspace, 0o700)
        self.assertIn(0, fds)

    def test_replaced_executable_between_verification_and_launch_runs_original_inode(self):
        lease, controller, packet, attempt = self.managed_admission()
        prog = self.base / 'prog.sh'
        prog.write_text('#!/bin/sh\nprintf "ORIGINAL\\n" >> "$1"\n')
        prog.chmod(0o700)
        orig_stat = prog.stat()

        def checkpoint(phase):
            if phase == 'before_release':
                replacement = self.base / 'prog.sh.new'
                replacement.write_text('#!/bin/sh\nprintf "REPLACED\\n" >> "$1"\n')
                replacement.chmod(0o700)
                os.replace(replacement, prog)

        self.broker._checkpoint = checkpoint
        result = self.launch(
            command=[str(prog), str(self.marker)],
            admission=controller, admission_packet=packet,
            activation_evidence=self._managed_activation,
        )
        self.assertEqual(result.process.wait(timeout=3), 0)
        self.assertEqual(self.marker.read_bytes(), b'ORIGINAL\n')
        intent = json.loads((self.root / 'intent.json').read_text())
        self.assertEqual(
            intent['executable'],
            [str(prog), orig_stat.st_dev, orig_stat.st_ino, orig_stat.st_size, orig_stat.st_mtime_ns],
        )

    def test_missing_or_non_executable_command_holds_before_spawn(self):
        missing = self.base / 'no-such-prog'
        with self.assertRaises(invocation.Hold) as caught:
            self.launch(command=[str(missing)])
        self.assertEqual(caught.exception.code, 'invalid_executable')
        self.assertIsNone(caught.exception.child_token)

        non_exec = self.base / 'not-exec.sh'
        non_exec.write_text('#!/bin/sh\nexit 0\n')
        non_exec.chmod(0o600)
        with self.assertRaises(invocation.Hold) as caught2:
            self.launch(command=[str(non_exec)])
        self.assertEqual(caught2.exception.code, 'invalid_executable')
        self.assertIsNone(caught2.exception.child_token)

    def test_cycle19b_backward_stepped_wall_clock_refuses_stale_grant(self):
        # Controller wall clock is 3600s ahead of child OS wall clock, so child's
        # wall clock is 3600s behind the absolute deadline. After sleeping 3s (past
        # 2s lifetime), monotonic elapsed + skew margin must still refuse the grant.
        future_now = int(time.time()) + 3600
        with patch.object(time, 'time', lambda: future_now):
            # the authority's clock is the same stepped clock from the mint onwards
            self.tearDown()
            self.setUp()
            lease, controller, packet, attempt = self.managed_admission(
                ttl_s=2, lease_ttl_s=30,
            )

            def delay_past_lifetime(phase):
                if phase == 'after_grant_write':
                    time.sleep(3)

            self.broker._checkpoint = delay_past_lifetime
            receipt = self.launch(
                admission=controller, admission_packet=packet,
                activation_evidence=self._managed_activation,
            )
        self.assertEqual(receipt.process.wait(timeout=5), 125)
        self.assertFalse(self.marker.exists())
        self.assertEqual(lease.get_lease(attempt).state, LeaseState.STARTING)

    def test_cycle19b_missing_receipt_monotonic_holds_with_fixed_reason(self):
        lease, controller, packet, _attempt = self.managed_admission(ttl_s=30, lease_ttl_s=30)
        # Control: normal monotonic clock succeeds.
        ctrl_receipt = self.launch(
            admission=controller, admission_packet=packet,
            activation_evidence=self._managed_activation,
        )
        self.assertEqual(ctrl_receipt.process.wait(timeout=3), 0)
        self.assertEqual(self.marker.read_bytes(), b'one\n')

        # Missing/unverifiable receipt monotonic time holds with fixed named reason.
        self.tearDown()
        self.setUp()
        lease2, controller2, packet2, _attempt2 = self.managed_admission(ttl_s=30, lease_ttl_s=30)
        with patch.object(invocation._lease_clock, 'suspend_inclusive_seconds', return_value=None):
            with self.assertRaises(invocation.Hold) as caught:
                self.launch(
                    admission=controller2, admission_packet=packet2,
                    activation_evidence=self._managed_activation,
                )
        self.assertEqual(caught.exception.code, 'grant_receipt_time_unverifiable')

    def test_cycle20f_controller_wall_clock_far_ahead_still_accepts(self):
        # Authority issues grant with remaining_ms on its own clock; controller wall
        # clock is 86400s ahead (far past valid_until). Both controller and barrier
        # must still accept while monotonic elapsed + skew_margin < remaining_ms.
        lease, controller, packet, attempt = self.managed_admission(ttl_s=30, lease_ttl_s=30)
        real_now = int(time.time())
        with patch.object(invocation.time, 'time', lambda: real_now + 86400), \
                patch.object(type(controller), 'clock_is_wall', new_callable=lambda: property(lambda _s: True)):
            receipt = self.launch(
                admission=controller, admission_packet=packet,
                activation_evidence=self._managed_activation,
            )
        self.assertEqual(receipt.process.wait(timeout=3), 0)
        self.assertEqual(self.marker.read_bytes(), b'one\n')
        self.assertEqual(lease.get_lease(attempt).state, LeaseState.STARTING)

        # Also prove _BARRIER itself does not compare time.time() against deadline_s.
        deadline_s = real_now - 3600  # already in the past on wall clock!
        receipt_mono_ms = int(invocation._lease_clock.suspend_inclusive_seconds() * 1000)
        grant = (f"PG{deadline_s:012d}:{30000:012d}:{receipt_mono_ms:016d}").encode()
        r_grant, w_grant = os.pipe()
        os.write(w_grant, grant)
        os.close(w_grant)
        env_fd = os.memfd_create('ygg-test-barrier-env', os.MFD_CLOEXEC)
        env_bytes = json.dumps({'PATH': '/usr/bin:/bin'}).encode()
        os.write(env_fd, env_bytes)
        os.lseek(env_fd, 0, os.SEEK_SET)
        exec_fd = os.open('/bin/true', os.O_RDONLY)
        try:
            proc = subprocess.Popen(
                [sys.executable, '-c', invocation._BARRIER,
                 str(r_grant), str(env_fd), str(exec_fd), 'PG', '/bin/true'],
                pass_fds=(r_grant, env_fd, exec_fd),
            )
        finally:
            os.close(r_grant)
            os.close(env_fd)
            os.close(exec_fd)
        self.assertEqual(proc.wait(timeout=5), 0)

    def test_cycle20f_controller_wall_clock_far_behind_still_accepts(self):
        lease, controller, packet, attempt = self.managed_admission(ttl_s=30, lease_ttl_s=30)
        real_now = int(time.time())
        with patch.object(invocation.time, 'time', lambda: max(1, real_now - 86400)), \
                patch.object(type(controller), 'clock_is_wall', new_callable=lambda: property(lambda _s: True)):
            receipt = self.launch(
                admission=controller, admission_packet=packet,
                activation_evidence=self._managed_activation,
            )
        self.assertEqual(receipt.process.wait(timeout=3), 0)
        self.assertEqual(self.marker.read_bytes(), b'one\n')
        self.assertEqual(lease.get_lease(attempt).state, LeaseState.STARTING)

    def test_cycle20f_elapsed_monotonic_past_remaining_ms_refuses(self):
        # Even with controller wall clock far behind, monotonic elapsed >= remaining_ms
        # refuses before grant write with managed_release_held.
        lease, controller, packet, _attempt = self.managed_admission(ttl_s=30, lease_ttl_s=30)
        real_now = int(time.time())
        mono_calls = [100.0, 140.0]  # receipt, then past 30s remaining_ms
        idx = {'i': 0}

        def fake_mono():
            i = idx['i']
            idx['i'] = min(i + 1, len(mono_calls) - 1)
            return mono_calls[i]

        with patch.object(invocation.time, 'time', lambda: max(1, real_now - 86400)), \
                patch.object(type(controller), 'clock_is_wall', new_callable=lambda: property(lambda _s: True)), \
                patch.object(invocation._lease_clock, 'suspend_inclusive_seconds', fake_mono):
            with self.assertRaises(invocation.Hold) as caught:
                self.launch(
                    admission=controller, admission_packet=packet,
                    activation_evidence=self._managed_activation,
                )
        self.assertEqual(caught.exception.code, 'managed_release_held')
        self.assertFalse(self.marker.exists())

    def test_cycle21j_delayed_begin_delivery_refuses(self):
        # Controller monotonic clock starts BEFORE admission.begin() so transit/
        # descheduling longer than remaining_ms - margin refuses instead of granting.
        lease, controller, packet, _attempt = self.managed_admission(ttl_s=30, lease_ttl_s=30)
        mono = [1000.0]
        orig_begin = controller.begin

        def slow_begin(*args, **kwargs):
            res = orig_begin(*args, **kwargs)
            mono[0] += 29.6  # 29.6s transit on a 30s grant leaves < 500ms margin
            return res

        with patch.object(invocation._lease_clock, 'suspend_inclusive_seconds', lambda: mono[0]), \
                patch.object(controller, 'begin', side_effect=slow_begin):
            with self.assertRaises(invocation.Hold) as caught:
                self.launch(
                    admission=controller, admission_packet=packet,
                    activation_evidence=self._managed_activation,
                )
        self.assertEqual(caught.exception.code, 'managed_release_held')
        self.assertFalse(self.marker.exists())


def setUpModule():
    from tools.swarmharness.test_scheduler_fixture import SchedulerFixture
    global _scheduler_fixture
    _scheduler_fixture = SchedulerFixture()


def tearDownModule():
    _scheduler_fixture.close()


if __name__=='__main__':unittest.main()
