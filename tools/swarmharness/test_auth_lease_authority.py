import dataclasses
import hashlib
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import uuid
from unittest import mock

from . import auth_lease_authority as ala
from .auth_lease_authority import (
    AuthorityConfig, AuthorityHoldCause, LeaseAuthorityUnavailable, ProcessTransport,
    RemoteLeaseStore, RouteError, RoutingTable, TransportError, serve_one,
)
from .auth_run_admission import AdmissionController
from . import auth_run_lease as arl
from .auth_run_lease import HoldCause, LeaseRecord, LeaseState, LeaseStore, StartRefused
from .native_auth_observation import (
    TrustedAcquisitionLog, producer_instance_digest, register_provenance_verifier,
)
from .test_auth_run_admission import binding
from . import composer_managed_entry as cme
from . import composer_managed_runner as cmr
from . import composer_review as cr
from . import test_composer_managed_runner as runner_tests
from .test_composer_managed_callsite import _CallsiteBase
from .test_native_auth_observation import NOW as EVIDENCE_NOW, HarnessCaseMixin
from .test_id_fixtures import ENROLLED_BINDING_IDS, fixture_binding, fixture_reserve_job_id

REPO_ROOT = str(Path(__file__).resolve().parents[2])
DIGEST = "ab" * 32


class _BootDomain:
    """The authority's lease-lifetime clock in tests: the host's real boot-time clock
    plus a movable offset. A test that wants time to pass for a lease moves THIS; a
    test that wants the wall clock to jump passes a different ``clock=`` and leaves
    this alone (gate 9, item 6: wall time decides no expiry)."""
    offset = 0.0


BOOT = _BootDomain()


def _boot_clock() -> float:
    return arl.suspend_inclusive_seconds() + BOOT.offset


REAL_BOOT = dict(boot_clock=_boot_clock, boot_id=arl.read_boot_id)


_attempts = {}
_attempt_store = None


def _att(name: str) -> str:
    if name not in _attempts:
        _attempts[name] = _attempt_store.mint_attempt()
    return _attempts[name]


def _job(name: str) -> str:
    return hashlib.sha256(f"job:{name}".encode()).hexdigest()
INSTANCE = "cd" * 32
PRODUCER = "codex_ro"
CONTROLLER = "ctl-1"
NO_SLEEP = lambda _s: None  # noqa: E731
BASE_ROUTES = [("pool-1", "host-1", "slot-1"), ("pool-2", "host-2", "slot-2"),
               ("pool-0", "host-1", "slot-1"), ("pool-2", "host-1", "slot-1"),
               ("pool-3", "host-1", "slot-1")]


def _packet(now, number=1, host=None, slot="slot-1"):
    item = binding(number)
    if host is not None:
        item = dict(item, host_id=host)
    obs = {**item, "auth": "valid", "capacity": "available", "observed_at": now,
           "valid_until": now + 120, "reset_at": None}
    return dict(current=item["binding_id"], candidates=[item], observations=[obs],
                pool_witnesses=[], slots={item["binding_id"]: slot},
                policy_revision=1, stop_generation=0)


class Fixture(unittest.TestCase):
    authority_id = "auth-a"

    def setUp(self):
        global _attempt_store
        root = Path(os.environ.get("TMPDIR") or Path.home() / ".ygg" / "scratchpad")
        root.mkdir(parents=True, exist_ok=True)
        scratch = tempfile.TemporaryDirectory(dir=root)
        self.addCleanup(scratch.cleanup)
        self.home = scratch.name
        self.store_path = os.path.join(self.home, "leases.sqlite")
        self.local = LeaseStore(self.store_path)
        self.local.initialize(1, 0)
        _attempts.clear()
        BOOT.offset = 0.0
        _attempt_store = self.local
        os.chmod(self.store_path, 0o600)
        st = os.stat(self.store_path)
        self.identity = (st.st_dev, st.st_ino)
        self.config_path = os.path.join(self.home, "authority.json")
        self.routing_path = os.path.join(self.home, "routing.json")
        self.set_routes(BASE_ROUTES)
        # a new authority is initialized EXPLICITLY (gate 8, item 7)
        ala.initialize_authority(self.config)

    def set_routes(self, routes, bindings=ENROLLED_BINDING_IDS):
        self.routes = list(dict.fromkeys(routes))
        self.bindings = tuple(dict.fromkeys(bindings))
        self.config = AuthorityConfig(self.authority_id, self.store_path, CONTROLLER,
                                      tuple(self.routes), bindings=self.bindings)
        self._write_private(self.config_path, {
            "schema_version": 1, "authority_id": self.authority_id,
            "controller_id": CONTROLLER, "store_path": self.store_path,
            "routing_path": self.routing_path,
            "bindings": list(self.bindings),
            "routes": [{"pool_id": p, "host_id": h, "slot_id": s} for p, h, s in self.routes]})
        self.write_routing(self.routes)

    def write_routing(self, routes, others=()):
        """The fleet routing file the subprocess server checks at startup."""
        authorities = [{"authority_id": self.authority_id, "host": "lease-a.example.test",
                        "forced_command": "ygg-lease-authority",
                        "db_identity": list(self.identity)}]
        table = [dict(pool_id=p, host_id=h, slot_id=s, authority_id=self.authority_id)
                 for p, h, s in routes]
        for authority_id, other_routes in others:
            authorities.append({"authority_id": authority_id, "host": "lease-b.example.test",
                                "forced_command": "ygg-lease-authority",
                                "db_identity": [1, 2]})
            table += [dict(pool_id=p, host_id=h, slot_id=s, authority_id=authority_id)
                      for p, h, s in other_routes]
        self._write_private(self.routing_path, {
            "schema_version": 1, "controller_id": CONTROLLER,
            "authorities": authorities, "routes": table})

    def _write_private(self, path, data):
        with open(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as handle:
            handle.write(data if isinstance(data, str) else json.dumps(data))

    def subprocess_transport(self, timeout_s=30.0):
        env = {"HOME": self.home, "PATH": os.environ.get("PATH", "/usr/bin")}
        return ProcessTransport(
            [sys.executable, "-B", "-m", "tools.swarmharness.auth_lease_authority",
             "serve-one", "--config", self.config_path],
            timeout_s=timeout_s, cwd=REPO_ROOT, env=env)

    def remote(self, transport=None, **kwargs):
        kwargs.setdefault("sleep", NO_SLEEP)
        kwargs.setdefault("expected_identity", self.identity)
        kwargs.setdefault("controller_id", CONTROLLER)
        return RemoteLeaseStore(transport or self.subprocess_transport(),
                                kwargs.pop("authority_id", self.authority_id), **kwargs)

    def req(self, op, args, op_id=None, **override):
        body = {"v": 1, "op": op, "args": args, "authority_id": self.authority_id,
                "db_identity": list(self.identity), "controller_id": CONTROLLER}
        if op_id is not None:
            body["op_id"] = op_id
        body.update(override)
        return json.dumps(body).encode()

    def run_server(self, raw: bytes, **kwargs) -> dict:
        for key, value in REAL_BOOT.items():
            kwargs.setdefault(key, value)
        return json.loads(serve_one(raw, self.config, **kwargs))

    def forge(self, request, *, ok=True, result=None, code=None):
        """A syntactically perfect reply to ``request`` carrying chosen content."""
        env = {"v": 1, "ok": ok, "authority_id": self.authority_id,
               "db_identity": list(self.identity), "clock_is_wall": True,
               "lifetime_clock_is_boot": True,
               "echo": hashlib.sha256(request.rstrip(b"\n")).hexdigest()}
        if ok:
            env.update(replayed=False, result=result)
        else:
            env["code"] = code
        return json.dumps(env).encode() + b"\n"

    @staticmethod
    def reserve_args(attempt=None, job=None, pool="pool-1", host="host-1",
                     slot="slot-1", now=None, binding_id="binding-1"):
        if attempt is None:
            attempt = _att("attempt")
        now = int(time.time()) if now is None else now
        fields = dict(provider="openai", pool_id=pool, host_id=host, slot_id=slot,
                      binding_id=binding_id, evidence_digest=DIGEST, valid_until=now + 120,
                      policy_revision=1, stop_generation=0, producer_code=PRODUCER,
                      producer_instance_id=INSTANCE, review_job_id=_job("review"))
        if job is None:
            job = fixture_reserve_job_id({**fields, "attempt_id": attempt})
        return fields, attempt, job

    def reserve(self, remote, attempt=None, job=None, **kwargs):
        args, attempt, job = self.reserve_args(attempt, job, **kwargs)
        receipt = remote.reserve(attempt, job, **args)
        self.assertTrue(receipt.ok, receipt.hold)
        return receipt.lease

    @staticmethod
    def evidence_fields(lease, **override):
        """Sealed activation evidence (wire fields) consistent with a reservation."""
        code, tag, _nonce = lease.activation_challenge.split(":")
        # the challenge names the instance by its tag; the evidence names the instance
        assert tag == ala.challenge_instance_tag(code, INSTANCE)
        fields = dict(
            lease_id=lease.attempt_id, lease_expires_at=lease.valid_until,
            activation_challenge=lease.activation_challenge, producer_code=code,
            producer_instance_id=INSTANCE, report_seal="e" * 64,
            acquired_at=lease.challenge_issued_at, observed_at=lease.challenge_issued_at,
            valid_until=lease.valid_until, binding_id=lease.binding_id)
        fields.update(override)
        return fields

    def evidence(self, lease, **override):
        return ala.activation_wire(self.evidence_fields(lease, **override))

    def begin(self, remote, lease, evidence=None, evidence_digest=DIGEST, **kwargs):
        # ``evidence_digest`` is the caller's PLAN digest; the lease stores the
        # authority-derived one (gate 8, item 11)
        return remote.begin(
            lease.attempt_id, policy_revision=1, stop_generation=0,
            evidence_digest=evidence_digest, expected_reservation=lease,
            activation_challenge=lease.activation_challenge,
            activation_valid_until=lease.valid_until,
            activation_evidence=self.evidence(lease) if evidence is None else evidence, **kwargs)

    def begin_args(self, lease, **override):
        args = dict(attempt_id=lease.attempt_id, policy_revision=1, stop_generation=0,
                    evidence_digest=DIGEST,
                    expected_reservation=ala.encode_lease(lease),
                    activation_challenge=lease.activation_challenge,
                    activation_valid_until=lease.valid_until,
                    activation_evidence=self.evidence(lease))
        args.update(override)
        return args

    def granted(self, remote, **kwargs):
        lease = self.reserve(remote, **kwargs)
        begun = self.begin(remote, lease)
        self.assertTrue(begun.launch_granted, begun.hold)
        return begun.lease


class Crash(BaseException):
    """A process death: nothing in the server catches it."""


class InProcessTransport:
    """Runs the real server entry in-process (so a test can steer its clock)."""

    def __init__(self, config, *, clock=time.time, terminal_verifier=None):
        self.config, self.clock, self.verifier = config, clock, terminal_verifier
        self.requests = []
        self.drop_replies = 0   # execute, then lose the reply (lost-reply recovery)
        self.drop_all = False

    def _serve(self, raw):
        return serve_one(raw, self.config, clock=self.clock, terminal_verifier=self.verifier,
                         **REAL_BOOT)

    def exchange(self, request):
        self.requests.append(request)
        reply = self._serve(request.rstrip(b"\n")) + b"\n"
        if self.drop_all or self.drop_replies > 0:
            self.drop_replies = max(0, self.drop_replies - 1)
            raise TransportError("timeout")
        return reply

class ScriptedTransport:
    def __init__(self, *replies):
        self.replies, self.calls = list(replies), 0

    def exchange(self, request):
        self.calls += 1
        reply = self.replies[min(self.calls - 1, len(self.replies) - 1)]
        if isinstance(reply, Exception):
            raise reply
        return reply(request) if callable(reply) else reply


class BoundFlow(HarnessCaseMixin, Fixture):
    """The production-bound AdmissionController over the remote store with REAL
    activation evidence (a steerable clock, the authority in-process)."""

    def _world(self):
        _name, bind, pcode, group, buckets, make_prod, make_ver = self._harness_cases()[0]
        self.set_routes(
            BASE_ROUTES + [(bind["pool_id"], bind["host_id"], "slot-1")],
            bindings=(*ENROLLED_BINDING_IDS, bind["binding_id"]),
        )
        clock = {"t": EVIDENCE_NOW - 60}
        transport = InProcessTransport(self.config, clock=lambda: clock["t"])
        remote = self.remote(transport)
        controller = AdmissionController(remote, clock=lambda: float(clock["t"]))
        log = TrustedAcquisitionLog(clock=lambda: EVIDENCE_NOW, log_id="bound-flow-log")
        prod, ver = make_prod(log), register_provenance_verifier(make_ver())
        digest = producer_instance_digest(pcode, prod.instance_id,
                                          prod.acquisition_log.instance_id, ver.instance_id)
        packet = dict(
            current=bind["binding_id"], candidates=[dict(bind)], pool_witnesses=[],
            slots={bind["binding_id"]: "slot-1"}, policy_revision=1, stop_generation=0,
            observations=[dict(bind, auth="valid", capacity="available",
                               observed_at=EVIDENCE_NOW - 60, valid_until=EVIDENCE_NOW + 120,
                               reset_at=None)])
        return clock, transport, remote, controller, packet, (
            bind, pcode, group, buckets, prod, ver, digest)

    def test_full_flow_through_production_admission_with_real_evidence(self):
        clock, transport, remote, controller, packet, w = self._world()
        bind, pcode, group, buckets, prod, ver, digest = w
        canon_job = controller.canonical_job_id(
            _att("attempt-b"), packet, review_job_id=_job("review"), producer_code=pcode, producer_instance_id=digest)
        reserved = controller.reserve(_att("attempt-b"), canon_job, packet, review_job_id=_job("review"), binding=fixture_binding(_att("attempt-b"), canon_job, _job("review")), producer_code=pcode,
                                      producer_instance_id=digest)
        self.assertTrue(reserved.reservation.ok, reserved.decision)
        stored = remote.get_lease(_att("attempt-b"))
        # the challenge binds the instance by the store's tag, never echoing it (item 11)
        self.assertTrue(stored.activation_challenge.startswith(
            f"{pcode}:{ala.challenge_instance_tag(pcode, digest)}:"))
        self.assertNotIn(digest, stored.activation_challenge)
        clock["t"] = EVIDENCE_NOW
        evidence = self._managed_evidence(bind, pcode, group, buckets, prod, ver, stored)
        begun = controller.begin(_att("attempt-b"), canon_job, packet, activation_evidence=evidence)
        self.assertTrue(begun.launch_granted, begun.decision)
        with controller.guard_start(begun):
            pass
        again = controller.begin(_att("attempt-b"), _job("job-b"), packet, activation_evidence=evidence)
        self.assertFalse(again.launch_granted)   # the challenge is single use
        self.assertEqual(self.local.get_lease(_att("attempt-b")).state, LeaseState.STARTING)

    def test_code_only_reservation_never_reaches_the_authority(self):
        clock, transport, remote, controller, packet, w = self._world()
        refused = controller.reserve(_att("attempt-c"), _job("job-c"), packet, review_job_id=_job("review"), binding=fixture_binding(_att("attempt-c"), _job("job-c"), _job("review")), producer_code=w[1])
        self.assertEqual(refused.decision.reason, "instance_binding_required")
        with self.assertRaises(ValueError):
            remote.reserve(_att("attempt-c"), _job("job-c"), **{k: v for k, v in self.reserve_args()[0].items()
                                                    if k != "producer_instance_id"})
        self.assertEqual(transport.requests, [])


class AdmissionOverRemote(Fixture):
    def test_bound_reserve_begin_guard_release_over_a_real_subprocess(self):
        remote = self.remote()
        now = int(time.time())
        controller = AdmissionController(remote)
        request = _packet(now)
        canon_job = controller.canonical_job_id(
            _att("attempt"), request, review_job_id=_job("review"), producer_code=PRODUCER, producer_instance_id=INSTANCE)
        reserved = controller.reserve(_att("attempt"), canon_job, request, review_job_id=_job("review"), binding=fixture_binding(_att("attempt"), canon_job, _job("review")), producer_code=PRODUCER,
                                      producer_instance_id=INSTANCE)
        self.assertTrue(reserved.reservation.ok)
        self.assertFalse(reserved.launch_granted)
        self.assertEqual(remote.bound_identity, self.identity)
        self.assertEqual(remote.verify_authority(), self.identity)
        lease = remote.get_lease(_att("attempt"))
        begun = self.begin(remote, lease, evidence_digest=controller._plan(
            _att("attempt"), canon_job, request)[1]["evidence_digest"])
        self.assertTrue(begun.launch_granted)
        self.assertEqual(begun.lease.state, LeaseState.STARTING)
        with controller.guard_start(type(reserved)(reserved.decision, begun)):
            pass
        # The authority's own database holds the truth; the client held no copy.
        self.assertEqual(self.local.get_lease(_att("attempt")).state, LeaseState.STARTING)
        # Without evidence the authority cannot verify a terminal reference.
        refused = remote.release(_att("attempt"), terminal_ref=DIGEST)
        self.assertFalse(refused.ok)
        self.assertEqual(refused.hold.cause, HoldCause.TERMINAL_UNVERIFIED)

    def test_terminal_release_through_the_real_cli_verifier(self):
        remote = self.remote()
        lease = self.granted(remote)
        digest = hashlib.sha256(b"private terminal record").hexdigest()
        evidence = {"attempt_id": _att("attempt"), "job_id": lease.job_id, "binding_id": "binding-1",
                    "terminal_digest": digest}
        for bad, why in ((dict(evidence, attempt_id=_att("other")), "evidence for another attempt"),
                         (dict(evidence, terminal_digest="0" * 64), "digest of another record"),
                         (dict(evidence, exit_code=0), "more than the minimal binding"),
                         ({k: v for k, v in evidence.items() if k != "job_id"}, "no job")):
            with self.subTest(why):
                refused = remote.release(_att("attempt"), terminal_ref=digest, terminal_evidence=bad)
                self.assertFalse(refused.ok)
                self.assertEqual(refused.hold.cause, HoldCause.TERMINAL_UNVERIFIED)
                self.assertEqual(self.local.get_lease(_att("attempt")).state, LeaseState.STARTING)
        released = remote.release(_att("attempt"), terminal_ref=digest, terminal_evidence=evidence)
        self.assertTrue(released.ok and released.released)
        self.assertEqual(released.lease.terminal_ref, digest)
        self.assertEqual(self.local.get_lease(_att("attempt")).state, LeaseState.RELEASED)
        self.assertEqual(lease.attempt_id, _att("attempt"))

    def test_cancel_and_verified_release_round_trip(self):
        transport = InProcessTransport(self.config, terminal_verifier=lambda rec, ref: True)
        remote = self.remote(transport)
        self.reserve(remote)
        cancelled = remote.release(_att("attempt"))
        self.assertTrue(cancelled.ok and cancelled.released)
        self.assertEqual(remote.get_lease(_att("attempt")).state, LeaseState.RELEASED)
        self.assertEqual(remote.get_metadata().policy_revision, 1)
        self.assertEqual(remote.verify_authority(), self.identity)


class LaunchAuthorization(Fixture):
    """``begin`` commits STARTING at the authority BEFORE the client may write the
    launch byte; there is no long-lived remote hold, and a later fence or stop change
    never revokes a STARTING lease."""

    def test_starting_is_durable_before_the_client_can_write_the_launch_byte(self):
        remote = self.remote()
        lease = self.granted(remote)
        # The grant is in the receipt; the authority's own database already holds it.
        self.assertEqual(self.local.get_lease(_att("attempt")).state, LeaseState.STARTING)
        self.assertEqual(self.local.get_lease(_att("attempt")), lease)
        with remote.guard_start(lease):
            pass       # the only moment the caller writes the byte

    def test_the_guard_never_holds_the_authority(self):
        remote = self.remote()
        lease = self.granted(remote)
        finished = []

        def advance():
            self.local.advance_fence(expected_policy_revision=1, expected_stop_generation=0,
                                     policy_revision=1, stop_generation=1)
            finished.append(time.monotonic())

        with remote.guard_start(lease):
            worker = threading.Thread(target=advance)
            worker.start()
            worker.join(10)
            self.assertEqual(len(finished), 1, "the guard held the authority's fence")

    def test_the_guard_is_local_and_makes_no_remote_call(self):
        transport = InProcessTransport(self.config)
        remote = self.remote(transport)
        lease = self.granted(remote)
        before = len(transport.requests)
        with remote.guard_start(lease):
            with remote.guard_start(lease):      # P and G take it twice, by design
                pass
        self.assertEqual(len(transport.requests), before)
        self.assertFalse(hasattr(ala, "_HOLD_S"))
        self.assertFalse(hasattr(ala.ProcessTransport, "open_session"))

    def test_a_later_fence_or_stop_change_never_revokes_a_starting_lease(self):
        remote = self.remote()
        lease = self.granted(remote)
        self.local.advance_fence(expected_policy_revision=1, expected_stop_generation=0,
                                 policy_revision=2, stop_generation=1)
        with remote.guard_start(lease):          # still the granted, committed STARTING lease
            pass
        self.assertEqual(remote.get_lease(_att("attempt")).state, LeaseState.STARTING)
        digest = cmr._canonical_digest({"private": "record"})
        evidence = {"attempt_id": _att("attempt"), "job_id": lease.job_id, "binding_id": "binding-1",
                    "terminal_digest": digest}
        released = remote.release(_att("attempt"), terminal_ref=digest, terminal_evidence=evidence)
        self.assertTrue(released.ok and released.released)       # terminal release settles it

    def test_the_guard_refuses_a_lease_this_client_was_not_granted(self):
        remote = self.remote()
        reserved = self.reserve(remote)
        with self.assertRaises(StartRefused) as raised:
            with remote.guard_start(reserved):                    # not STARTING
                pass
        self.assertEqual(str(raised.exception), "starting_lease_required")
        lease = self.begin(remote, reserved).lease
        with self.assertRaises(StartRefused) as raised:           # another process's client
            with self.remote().guard_start(lease):
                pass
        self.assertEqual(str(raised.exception), "launch_not_granted")
        with self.assertRaises(StartRefused):                     # a changed lease
            with remote.guard_start(dataclasses.replace(lease, valid_until=lease.valid_until + 1)):
                pass

    def test_a_body_failure_propagates(self):
        remote = self.remote()
        lease = self.granted(remote)
        with self.assertRaises(KeyError):
            with remote.guard_start(lease):
                raise KeyError("barrier write failed")

    def test_cycle21j_remote_guard_refuses_delayed_delivery_and_expiry(self):
        # 1. Delayed delivery: monotonic time advances during begin() past remaining_ms - margin.
        remote = self.remote()
        reserved = self.reserve(remote)
        mono = [1000.0]
        orig_call = remote._call

        def delayed_begin(op, args, dec):
            res = orig_call(op, args, dec)
            if op == "begin":
                mono[0] += 119.6  # 119.6s transit on a 120s grant
            return res

        with mock.patch.object(ala, "suspend_inclusive_seconds", lambda: mono[0]), \
                mock.patch.object(remote, "_call", side_effect=delayed_begin):
            receipt = self.begin(remote, reserved)
        self.assertTrue(receipt.launch_granted)
        with mock.patch.object(ala, "suspend_inclusive_seconds", lambda: mono[0]):
            with self.assertRaises(StartRefused) as raised:
                with remote.guard_start(receipt.lease):
                    pass
        self.assertEqual(str(raised.exception), "starting_deadline_reached")

        # 2. Expiry between grant and consumption refuses; wall clock skew is irrelevant.
        remote2 = self.remote()
        reserved2 = self.reserve(remote2, attempt=_att("attempt-k3-2"),
                                 pool="pool-2", host="host-2", slot="slot-2")
        mono2 = [2000.0]
        with mock.patch.object(ala, "suspend_inclusive_seconds", lambda: mono2[0]):
            receipt2 = self.begin(remote2, reserved2)
        self.assertTrue(receipt2.launch_granted)
        # Wall clock far behind or ahead does not affect guard_start while monotonic is within bound.
        with mock.patch.object(ala, "suspend_inclusive_seconds", lambda: mono2[0] + 1.0), \
                mock.patch.object(ala.time, "time", lambda: 1.0):
            with remote2.guard_start(receipt2.lease):
                pass
        # Advancing monotonic past remaining_ms - margin refuses at consumption.
        mono2[0] += 119.6
        with mock.patch.object(ala, "suspend_inclusive_seconds", lambda: mono2[0]):
            with self.assertRaises(StartRefused) as raised2:
                with remote2.guard_start(receipt2.lease):
                    pass
        self.assertEqual(str(raised2.exception), "starting_deadline_reached")


class IdempotencyAndRecovery(Fixture):
    def ledger(self):
        return ala._Ledger(self.store_path + ".ops.sqlite3")

    def ledger_row(self, op_id):
        conn = sqlite3.connect(self.store_path + ".ops.sqlite3")
        try:
            # (cycle 6) the ledger is keyed by the DIGEST of the op id
            return conn.execute("SELECT state, outcome, request, pre FROM ops WHERE op_id = ?",
                                (ala._op_key(op_id),)).fetchone()
        finally:
            conn.close()

    def test_lost_reply_retry_returns_recorded_result_and_never_re_executes(self):
        transport = InProcessTransport(self.config)
        remote = self.remote(transport)
        reserved = self.reserve(remote)
        transport.drop_replies = 1   # reserve-like loss on a read-modify op: release a cancel
        cancel = remote.release(_att("attempt"))
        self.assertTrue(cancel.ok and cancel.released)
        releases = [r for r in transport.requests if b'"op":"release"' in r]
        self.assertEqual(len(releases), 2)
        self.assertEqual(releases[0], releases[1])   # the SAME operation id
        self.assertEqual(self.local.get_lease(_att("attempt")).state, LeaseState.RELEASED)
        self.assertEqual(reserved.attempt_id, _att("attempt"))

    def test_a_lost_begin_reply_never_grants_and_the_slot_stays_held(self):
        transport = InProcessTransport(self.config)
        remote = self.remote(transport)
        reserved = self.reserve(remote)
        transport.drop_replies = 1   # begin executes at the authority, its reply is lost
        begun = self.begin(remote, reserved)
        # The retry carried the SAME operation id and was answered from the ledger:
        # STARTING is committed, the single-use token is gone, nothing re-grants.
        self.assertFalse(begun.launch_granted)
        self.assertTrue(begun.already_started)
        self.assertIsNone(begun.launch_token)
        begin_requests = [r for r in transport.requests if b'"op":"begin"' in r]
        self.assertEqual(len(begin_requests), 2)
        self.assertEqual(begin_requests[0], begin_requests[1])
        self.assertEqual(self.local.get_lease(_att("attempt")).state, LeaseState.STARTING)
        with self.assertRaises(StartRefused):
            with remote.guard_start(self.local.get_lease(_att("attempt"))):
                pass

    def test_replay_marks_replayed_and_a_changed_request_conflicts(self):
        op_id = "op-" + "1" * 20
        raw = self.req("release", {"attempt_id": _att("none")}, op_id)
        first, second = self.run_server(raw), self.run_server(raw)
        self.assertEqual((first["replayed"], second["replayed"]), (False, True))
        self.assertEqual(first["result"], second["result"])
        other = self.req("release", {"attempt_id": _att("other")}, op_id)
        self.assertEqual(self.run_server(other)["code"], "op_conflict")

    def test_ambiguous_failure_is_never_success(self):
        transport = InProcessTransport(self.config)
        remote = self.remote(transport)
        reserved = self.reserve(remote)
        transport.drop_all = True
        begun = self.begin(remote, reserved)
        self.assertFalse(begun.ok or begun.launch_granted)
        self.assertEqual(begun.hold.cause, AuthorityHoldCause.LEASE_AUTHORITY_UNAVAILABLE)
        self.assertEqual(begun.hold.detail, "timeout")
        # The authority committed it; the slot stays held pending reconciliation.
        self.assertEqual(self.local.get_lease(_att("attempt")).state, LeaseState.STARTING)

    # -- B2: recovery re-derives only what durable state proves ---------------

    def _crash_after_commit(self, raw):
        real_finish = ala._Ledger.finish
        with mock.patch.object(ala._Ledger, "finish", side_effect=Crash()):
            with self.assertRaises(Crash):
                serve_one(raw, self.config)
        self.assertIs(real_finish, ala._Ledger.finish)

    def begin_raw(self, reserved, op_char):
        return self.req("begin", self.begin_args(reserved), "op-" + op_char * 20)

    def test_crash_after_a_committed_begin_settles_as_already_started(self):
        remote = self.remote()
        reserved = self.reserve(remote)
        raw = self.begin_raw(reserved, "3")
        op_id = "op-" + "3" * 20
        self._crash_after_commit(raw)
        self.assertEqual(self.local.get_lease(_att("attempt")).state, LeaseState.STARTING)
        pending = self.ledger().pending()
        self.assertEqual([(r.op_id, r.op, r.attempt_id) for r in pending],
                         [(ala._op_key(op_id), "begin", _att("attempt"))])  # an attempt reference exists
        state, outcome, request, pre = self.ledger_row(op_id)
        self.assertEqual((state, outcome), ("pending", None))     # request recorded, outcome not
        self.assertEqual(json.loads(request)["activation_challenge"],
                         reserved.activation_challenge)
        replay = self.run_server(raw)
        self.assertTrue(replay["ok"] and replay["replayed"], replay)
        self.assertFalse(replay["result"]["launch_granted"])        # the token was never delivered
        self.assertTrue(replay["result"]["already_started"])
        self.assertIsNone(replay["result"]["launch_token"])
        self.assertEqual(replay["result"]["lease"]["state"], "starting")
        self.assertEqual(self.ledger().pending(), [])
        self.assertEqual(self.ledger_row(op_id)[0], "done")

    def test_a_pending_row_never_blocks_other_operations(self):
        remote = self.remote()
        reserved = self.reserve(remote)
        self._crash_after_commit(self.begin_raw(reserved, "4"))
        other = self.reserve(self.remote(), attempt=_att("attempt-2"),
                             pool="pool-2", host="host-2", slot="slot-2")
        self.assertEqual(other.state, LeaseState.RESERVED)
        self.assertEqual(self.ledger().pending(), [])

    def test_crash_before_the_effect_is_held_unknown_never_re_executed(self):
        remote = self.remote()
        reserved = self.reserve(remote)
        raw = self.begin_raw(reserved, "5")
        with mock.patch.object(ala.LeaseAuthorityServer, "_execute", side_effect=Crash()):
            with self.assertRaises(Crash):
                serve_one(raw, self.config)
        self.assertEqual(self.local.get_lease(_att("attempt")).state, LeaseState.RESERVED)
        replay = self.run_server(raw)
        self.assertEqual((replay["ok"], replay["code"]), (False, "op_outcome_unknown"))
        self.assertEqual(self.local.get_lease(_att("attempt")).state, LeaseState.RESERVED)
        again = self.run_server(raw)                       # and it stays held, not deleted
        self.assertEqual(again["code"], "op_outcome_unknown")
        state, outcome, request, _pre = self.ledger_row("op-" + "5" * 20)
        self.assertEqual((state, outcome), ("unknown", None))
        self.assertIsNotNone(request)

    def test_a_refusal_lost_before_it_was_recorded_never_executes_on_replay(self):
        remote = self.remote()
        self.reserve(remote)                               # attempt holds the slot
        args, attempt, job = self.reserve_args(attempt=_att("attempt-2"))
        raw = self.req("reserve", dict(args, attempt_id=attempt, job_id=job), "op-" + "f" * 20)
        self._crash_after_commit(raw)                      # refused (resource_in_use), unrecorded
        self.assertIsNone(self.local.get_lease(_att("attempt-2")))
        self.assertTrue(remote.release(_att("attempt")).released)    # the conflict clears
        replay = self.run_server(raw)
        self.assertEqual((replay["ok"], replay["code"]), (False, "op_outcome_unknown"))
        self.assertIsNone(self.local.get_lease(_att("attempt-2")))   # NEVER executed
        self.assertEqual(self.ledger_row("op-" + "f" * 20)[0], "unknown")

    def test_a_recorded_refusal_replays_as_the_same_refusal(self):
        remote = self.remote()
        self.reserve(remote)
        args, attempt, job = self.reserve_args(attempt=_att("attempt-2"))
        raw = self.req("reserve", dict(args, attempt_id=attempt, job_id=job), "op-" + "e" * 20)
        first = self.run_server(raw)
        self.assertEqual(first["result"]["hold"]["detail"], "resource_in_use")
        self.assertTrue(remote.release(_att("attempt")).released)
        replay = self.run_server(raw)
        self.assertTrue(replay["replayed"])
        self.assertEqual(replay["result"], first["result"])
        self.assertIsNone(self.local.get_lease(_att("attempt-2")))

    def test_an_ownership_refusal_is_recorded_before_it_is_returned(self):
        args, attempt, job = self.reserve_args(pool="pool-1", host="host-2", slot="slot-1")
        raw = self.req("reserve", dict(args, attempt_id=attempt, job_id=job), "op-" + "d" * 20)
        self.assertEqual(self.run_server(raw)["code"], "route_not_owned")
        self.set_routes(BASE_ROUTES + [("pool-1", "host-2", "slot-1")])   # ownership changes
        replay = self.run_server(raw)
        self.assertEqual((replay["ok"], replay["code"]), (False, "route_not_owned"))
        self.assertIsNone(self.local.get_lease(attempt))

    def test_crash_after_committed_reserve_and_release(self):
        args, attempt, job = self.reserve_args()
        raw = self.req("reserve", dict(args, attempt_id=attempt, job_id=job),
                       "op-" + "6" * 20)
        self._crash_after_commit(raw)
        replay = self.run_server(raw)
        self.assertTrue(replay["ok"] and replay["result"]["created"], replay)
        self.assertTrue(replay["result"]["ok"])
        self.assertEqual(replay["result"]["lease"]["state"], "reserved")
        release = self.req("release", {"attempt_id": _att("attempt")}, "op-" + "7" * 20)
        self._crash_after_commit(release)
        replay = self.run_server(release)
        self.assertTrue(replay["result"]["released"], replay)
        self.assertEqual(self.local.get_lease(_att("attempt")).state, LeaseState.RELEASED)

    def test_recovery_checks_the_reserved_deadline(self):
        args, attempt, job = self.reserve_args()
        raw = self.req("reserve", dict(args, attempt_id=attempt, job_id=job), "op-" + "9" * 20)
        self._crash_after_commit(raw)
        BOOT.offset += 200.0               # the lease's 120 s run out on the authority's own clock
        replay = self.run_server(raw)
        self.assertTrue(replay["ok"])
        self.assertFalse(replay["result"]["ok"], "an expired reservation is not a recovered success")
        self.assertEqual(replay["result"]["hold"], {"cause": "expired", "detail": "deadline_reached"})
        self.assertEqual(self.local.get_lease(_att("attempt")).state, LeaseState.EXPIRED)
        remote = self.remote(InProcessTransport(self.config))
        self.assertFalse(remote.reserve(attempt, job, **args).ok)

    def test_a_cached_reserve_replay_never_outlives_the_reserved_row(self):
        args, attempt, job = self.reserve_args()
        raw = self.req("reserve", dict(args, attempt_id=attempt, job_id=job), "op-" + "8" * 20)
        first = self.run_server(raw)
        self.assertTrue(first["ok"] and first["result"]["ok"], first)
        reserved = self.remote().get_lease(attempt)
        self.assertTrue(self.begin(self.remote(), reserved).launch_granted)
        self.assertEqual(self.local.get_lease(attempt).state, LeaseState.STARTING)
        for clock in (None, lambda: float(args["valid_until"] + 1)):    # in and past deadline
            kwargs = {} if clock is None else {"clock": clock}
            replay = self.run_server(raw, **kwargs)
            self.assertTrue(replay["ok"] and replay["replayed"], replay)
            self.assertFalse(replay["result"]["ok"], "stale reservation success")
            self.assertFalse(replay["result"]["launch_granted"])
            self.assertEqual(replay["result"]["lease"]["state"], "starting")
            self.assertEqual(replay["result"]["hold"]["cause"], "invalid_state")
            self.assertEqual(self.local.get_lease(attempt).state, LeaseState.STARTING)

    def test_an_underivable_effect_is_held_unknown(self):
        args, attempt, job = self.reserve_args()
        raw = self.req("reserve", dict(args, attempt_id=attempt, job_id=job), "op-" + "a" * 20)
        self._crash_after_commit(raw)
        self.local.release(attempt)       # an out-of-band edit: the row no longer shows the effect
        replay = self.run_server(raw)
        self.assertEqual((replay["ok"], replay["code"]), (False, "op_outcome_unknown"))

    # -- B3 (round 4): the lease row carries the operation id that wrote it --------

    def _crash_before_effect(self, raw):
        with mock.patch.object(ala.LeaseAuthorityServer, "_execute", side_effect=Crash()):
            with self.assertRaises(Crash):
                serve_one(raw, self.config)

    def test_every_mutation_stamps_its_operation_id_on_the_lease_row(self):
        args, attempt, job = self.reserve_args()
        reserve = self.req("reserve", dict(args, attempt_id=attempt, job_id=job), "op-" + "1" * 19 + "a")
        reserved = self.run_server(reserve)["result"]["lease"]
        self.assertEqual(self.local.get_op_id(attempt), ala._op_key("op-" + "1" * 19 + "a"))
        lease = ala.decode_lease(reserved)
        self.run_server(self.begin_raw(lease, "2"))
        self.assertEqual(self.local.get_op_id(attempt), ala._op_key("op-" + "2" * 20))
        # A reservation cancelled through the authority is stamped by the release op;
        # a direct (unstamped) store write names no writer at all.
        args2, attempt2, job2 = self.reserve_args(attempt=_att("attempt-2"),
                                                  pool="pool-2", host="host-2", slot="slot-2")
        self.run_server(self.req("reserve", dict(args2, attempt_id=attempt2, job_id=job2),
                                 "op-" + "4" * 19 + "b"))
        self.run_server(self.req("release", {"attempt_id": attempt2}, "op-" + "3" * 20))
        self.assertEqual(self.local.get_op_id(attempt2), ala._op_key("op-" + "3" * 20))
        self.assertIsNone(self.local.get_op_id(_att("no-such-attempt")))
        args3, attempt3, job3 = self.reserve_args(attempt=_att("attempt-3"),
                                                  pool="pool-3", host="host-3", slot="slot-3")
        self.local.reserve(attempt3, job3, **args3)
        self.assertIsNone(self.local.get_op_id(attempt3))

    def test_an_out_of_band_matching_reserve_is_not_attributed_to_the_pending_operation(self):
        args, attempt, job = self.reserve_args()
        raw = self.req("reserve", dict(args, attempt_id=attempt, job_id=job), "op-" + "4" * 20)
        self._crash_before_effect(raw)
        self.assertIsNone(self.local.get_lease(attempt))
        # Someone else writes a row that matches EVERY field the recovery compares.
        self.assertTrue(self.local.reserve(attempt, job, **args).ok)
        replay = self.run_server(raw)
        self.assertEqual((replay["ok"], replay.get("code")), (False, "op_outcome_unknown"), replay)
        self.assertEqual(self.ledger_row("op-" + "4" * 20)[0], "unknown")

    def test_an_out_of_band_matching_begin_is_not_attributed_to_the_pending_operation(self):
        reserved = self.reserve(self.remote())
        raw = self.begin_raw(reserved, "5")
        self._crash_before_effect(raw)
        self.assertEqual(self.local.get_lease(_att("attempt")).state, LeaseState.RESERVED)
        out_of_band = self.local.begin(
            _att("attempt"), policy_revision=1, stop_generation=0,
            evidence_digest=DIGEST, expected_reservation=reserved,
            activation_challenge=reserved.activation_challenge,
            activation_valid_until=reserved.valid_until)
        self.assertTrue(out_of_band.launch_granted)
        replay = self.run_server(raw)
        self.assertEqual((replay["ok"], replay.get("code")), (False, "op_outcome_unknown"), replay)

    def test_an_out_of_band_matching_release_is_not_attributed_to_the_pending_operation(self):
        self.reserve(self.remote())
        raw = self.req("release", {"attempt_id": _att("attempt")}, "op-" + "6" * 20)
        self._crash_before_effect(raw)
        self.assertTrue(self.local.release(_att("attempt")).released)
        replay = self.run_server(raw)
        self.assertEqual((replay["ok"], replay.get("code")), (False, "op_outcome_unknown"), replay)

    def test_an_out_of_band_expiry_is_not_attributed_to_the_pending_operation(self):
        args, _attempt, _job = self.reserve_args()
        self.reserve(self.remote())
        late = int(args["valid_until"]) + 1
        raw = self.req("expire_if_due", {"attempt_id": _att("attempt"), "observed_at": late},
                       "op-" + "7" * 20)
        self._crash_before_effect(raw)
        BOOT.offset += 200.0
        late_store = LeaseStore(self.store_path, **REAL_BOOT)
        self.assertEqual(late_store.expire_if_due(_att("attempt")).state, LeaseState.EXPIRED)
        replay = self.run_server(raw)
        self.assertEqual((replay["ok"], replay.get("code")), (False, "op_outcome_unknown"), replay)

    def test_a_committed_expiry_is_recovered_only_through_its_own_stamp(self):
        args, _attempt, _job = self.reserve_args()
        self.reserve(self.remote())
        late = int(args["valid_until"]) + 1
        raw = self.req("expire_if_due", {"attempt_id": _att("attempt"), "observed_at": late},
                       "op-" + "9" * 20)
        BOOT.offset += 200.0
        with mock.patch.object(ala._Ledger, "finish", side_effect=Crash()):
            with self.assertRaises(Crash):
                serve_one(raw, self.config, **REAL_BOOT)
        self.assertEqual(self.local.get_op_id(_att("attempt")), ala._op_key("op-" + "9" * 20))
        replay = self.run_server(raw)
        self.assertTrue(replay["ok"], replay)
        self.assertEqual(replay["result"]["lease"]["state"], "expired")

    def test_a_stamped_effect_is_still_recovered(self):
        args, attempt, job = self.reserve_args()
        raw = self.req("reserve", dict(args, attempt_id=attempt, job_id=job), "op-" + "8" * 20)
        self._crash_after_commit(raw)
        self.assertEqual(self.local.get_op_id(attempt), ala._op_key("op-" + "8" * 20))
        replay = self.run_server(raw)
        self.assertTrue(replay["ok"] and replay["result"]["ok"], replay)

    # -- B3 (round 4): a recorded reservation success is revalidated on every replay -----

    def _reserve_raw(self, op_char="c"):
        args, attempt, job = self.reserve_args()
        raw = self.req("reserve", dict(args, attempt_id=attempt, job_id=job), "op-" + op_char * 20)
        return raw, args

    def test_a_cached_reserve_success_is_expired_after_the_deadline(self):
        raw, args = self._reserve_raw("c")
        first = self.run_server(raw)
        self.assertTrue(first["result"]["ok"], first)
        early = self.run_server(raw)
        self.assertTrue(early["replayed"] and early["result"]["ok"], early)   # before expiry: success
        BOOT.offset += 200.0
        replay = self.run_server(raw)
        self.assertTrue(replay["ok"] and replay["replayed"], replay)
        self.assertFalse(replay["result"]["ok"], "a cached success must not outlive its deadline")
        self.assertFalse(replay["result"]["launch_granted"])
        self.assertEqual(replay["result"]["hold"], {"cause": "expired", "detail": "deadline_reached"})
        self.assertEqual(replay["result"]["lease"]["state"], "expired")
        self.assertEqual(self.local.get_lease(_att("attempt")).state, LeaseState.EXPIRED)
        BOOT.offset += 5.0
        again = self.run_server(raw)                               # and it stays expired
        self.assertFalse(again["result"]["ok"])

    def test_a_recovered_reserve_success_is_expired_on_a_later_replay(self):
        raw, args = self._reserve_raw("d")
        self._crash_after_commit(raw)
        recovered = self.run_server(raw)
        self.assertTrue(recovered["result"]["ok"], recovered)
        BOOT.offset += 200.0
        replay = self.run_server(raw)
        self.assertFalse(replay["result"]["ok"], replay)
        self.assertEqual(replay["result"]["hold"]["cause"], "expired")
        self.assertEqual(self.local.get_lease(_att("attempt")).state, LeaseState.EXPIRED)

    def test_a_cached_reserve_success_over_a_released_lease_is_not_success(self):
        raw, _args = self._reserve_raw("e")
        self.assertTrue(self.run_server(raw)["result"]["ok"])
        self.assertTrue(self.local.release(_att("attempt")).released)
        replay = self.run_server(raw)
        self.assertFalse(replay["result"]["ok"], replay)
        self.assertEqual(replay["result"]["hold"]["detail"], "already_released")

    def test_the_remote_client_never_reads_a_cached_expired_success_as_a_grant(self):
        raw, args = self._reserve_raw("f")
        self.run_server(raw)
        BOOT.offset += 200.0
        remote = self.remote(InProcessTransport(self.config))
        receipt = remote.reserve(_att("attempt"), fixture_reserve_job_id({**args, "attempt_id": _att("attempt")}), **args)
        self.assertFalse(receipt.ok)

    # -- B3: a recorded grant is history; the launch token is single use --------

    def test_the_first_begin_grants_once_and_a_replay_never_re_grants(self):
        remote = self.remote()
        reserved = self.reserve(remote)
        raw = self.begin_raw(reserved, "b")
        first = self.run_server(raw)
        self.assertTrue(first["ok"] and first["result"]["launch_granted"], first)
        token = first["result"]["launch_token"]
        self.assertRegex(token, r"^[0-9a-f]{32}$")
        second = self.run_server(raw)
        self.assertTrue(second["ok"] and second["replayed"])
        self.assertFalse(second["result"]["launch_granted"])
        self.assertTrue(second["result"]["already_started"])
        self.assertIsNone(second["result"]["launch_token"])
        self.assertEqual(second["result"]["lease"], first["result"]["lease"])   # the original lease
        self.assertEqual(second["result"]["hold"]["detail"], "already_started")
        # A different operation id cannot begin it again either (the store agrees).
        other = self.run_server(self.req("begin", self.begin_args(reserved), "op-" + "c" * 20))
        self.assertFalse(other["result"]["launch_granted"])

    def test_the_historical_receipt_is_preserved_and_the_token_is_never_stored(self):
        remote = self.remote()
        reserved = self.reserve(remote)
        raw = self.begin_raw(reserved, "1")
        token = self.run_server(raw)["result"]["launch_token"]
        self.run_server(raw)
        conn = sqlite3.connect(self.store_path + ".ops.sqlite3")
        outcome, token_digest = conn.execute(
            "SELECT outcome, token_digest FROM ops WHERE op = 'begin'").fetchone()
        conn.close()
        self.assertTrue(json.loads(outcome)["result"]["launch_granted"])    # history kept
        self.assertNotIn(token, outcome)
        self.assertEqual(token_digest, hashlib.sha256(token.encode()).hexdigest())


class Enrollment(Fixture):
    """Authority, store and controller identity are enforced by the server BEFORE
    dispatch; a fresh client trusts nothing on first use."""

    def assertNoEffect(self, attempt=None):
        if attempt is None:
            attempt = _att("attempt")
        self.assertIsNone(self.local.get_lease(attempt))
        ledger = self.store_path + ".ops.sqlite3"
        if os.path.exists(ledger):
            conn = sqlite3.connect(ledger)
            try:
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM ops").fetchone()[0], 0)
            finally:
                conn.close()

    def reserve_request(self, **override):
        args, attempt, job = self.reserve_args()
        return self.req("reserve", dict(args, attempt_id=attempt, job_id=job),
                        "op-" + "8" * 20, **override)

    def test_server_refuses_a_misrouted_request_before_dispatch(self):
        for override, code in ((dict(authority_id="auth-z"), "authority_mismatch"),
                               (dict(db_identity=[self.identity[0], self.identity[1] + 1]),
                                "identity_mismatch"),
                               (dict(controller_id="ctl-9"), "controller_mismatch")):
            with self.subTest(code):
                reply = self.run_server(self.reserve_request(**override))
                self.assertEqual((reply["ok"], reply["code"]), (False, code))
                self.assertNoEffect()

    def test_a_misconfigured_client_never_causes_a_commit(self):
        for kwargs, detail in ((dict(authority_id="auth-b"), "authority_mismatch"),
                               (dict(expected_identity=(self.identity[0], self.identity[1] + 1)),
                                "authority_identity_changed"),
                               (dict(controller_id="ctl-9"), "controller_mismatch")):
            with self.subTest(detail):
                remote = self.remote(InProcessTransport(self.config), **kwargs)
                args, attempt, job = self.reserve_args()
                receipt = remote.reserve(attempt, job, **args)
                self.assertFalse(receipt.ok)
                self.assertEqual(receipt.hold.detail, detail)
                self.assertNoEffect()

    def test_a_fresh_client_must_enroll_the_identities(self):
        transport = InProcessTransport(self.config)
        with self.assertRaises(TypeError):
            RemoteLeaseStore(transport, "auth-a", controller_id=CONTROLLER)
        with self.assertRaises(TypeError):
            RemoteLeaseStore(transport, "auth-a", expected_identity=self.identity)
        with self.assertRaises(ValueError):
            RemoteLeaseStore(transport, "auth-a", expected_identity=None,
                             controller_id=CONTROLLER)

    def test_the_wire_requires_the_enrollment_fields(self):
        for key in ("authority_id", "db_identity", "controller_id"):
            body = json.loads(self.reserve_request())
            del body[key]
            reply = self.run_server(json.dumps(body).encode())
            self.assertEqual(reply["code"], "bad_request", key)
        self.assertNoEffect()


class LedgerBinding(Fixture):
    def test_a_replaced_database_never_inherits_an_old_success(self):
        remote = self.remote()
        self.reserve(remote)
        raw = self.req("release", {"attempt_id": _att("attempt")}, "op-" + "9" * 20)
        self.assertTrue(self.run_server(raw)["result"]["released"])
        # A new database incarnation at a NEW inode, honestly re-enrolled by the client.
        fresh = os.path.join(self.home, "fresh.sqlite")
        LeaseStore(fresh).initialize(1, 0)
        os.chmod(fresh, 0o600)
        os.replace(fresh, self.store_path)
        st = os.stat(self.store_path)
        replay = self.run_server(self.req(
            "release", {"attempt_id": _att("attempt")}, "op-" + "9" * 20,
            db_identity=[st.st_dev, st.st_ino]))
        self.assertEqual((replay["ok"], replay["code"]), (False, "ledger_mismatch"))

    def test_a_database_replaced_in_place_is_a_new_incarnation_too(self):
        remote = self.remote()
        self.reserve(remote)
        raw = self.req("release", {"attempt_id": _att("attempt")}, "op-" + "a" * 20)
        self.assertTrue(self.run_server(raw)["result"]["released"])
        fresh = os.path.join(self.home, "fresh.sqlite")
        LeaseStore(fresh).initialize(1, 0)
        with open(fresh, "rb") as src, open(self.store_path, "r+b") as dst:
            dst.truncate(0)
            dst.write(src.read())            # SAME inode, a brand-new database
        replay = self.run_server(raw)
        self.assertEqual((replay["ok"], replay["code"]), (False, "ledger_mismatch"))

    def test_a_lost_ledger_beside_an_enrolled_database_is_refused(self):
        remote = self.remote()
        self.reserve(remote)
        os.unlink(self.store_path + ".ops.sqlite3")
        raw = self.req("release", {"attempt_id": _att("attempt")}, "op-" + "b" * 20)
        self.assertEqual(self.run_server(raw)["code"], "ledger_mismatch")

    def test_an_interrupted_initialization_is_refused_until_init_resumes_it(self):
        fresh = os.path.join(self.home, "fresh")
        os.mkdir(fresh, 0o700)
        path = os.path.join(fresh, "leases.sqlite")
        LeaseStore(path).initialize(1, 0)
        os.chmod(path, 0o600)
        config = dataclasses.replace(self.config, store_path=path)
        st = os.stat(path)
        raw = self.req("release", {"attempt_id": _att("none")}, "op-" + "c" * 20,
                       db_identity=[st.st_dev, st.st_ino])
        # never initialized: reported, and nothing is created by serving
        self.assertEqual(json.loads(serve_one(raw, config))["code"], "authority_uninitialized")
        with mock.patch.object(ala.LeaseAuthorityServer, "_write_token", side_effect=Crash()):
            with self.assertRaises(Crash):
                ala.initialize_authority(config)
        self.assertEqual(json.loads(serve_one(raw, config))["code"], "ledger_mismatch")
        ala.initialize_authority(config)       # the explicit verb resumes it
        self.assertTrue(json.loads(serve_one(raw, config))["ok"])

    def test_completed_rows_are_tombstoned_never_deleted(self):
        raw = self.req("release", {"attempt_id": _att("none")}, "op-" + "d" * 20)
        self.assertTrue(self.run_server(raw)["ok"])
        later = float(time.time() + ala._LEDGER_KEEP_S + 60)
        other = self.req("release", {"attempt_id": _att("none-2")}, "op-" + "e" * 20)
        self.assertTrue(self.run_server(other, clock=lambda: later)["ok"])    # compaction runs
        replay = self.run_server(raw, clock=lambda: later)
        self.assertEqual((replay["ok"], replay["code"]), (False, "op_expired"))
        conn = sqlite3.connect(self.store_path + ".ops.sqlite3")
        row = conn.execute("SELECT state, outcome, pre FROM ops WHERE op_id = ?",
                           (ala._op_key("op-" + "d" * 20),)).fetchone()
        conn.close()
        self.assertEqual(row, ("expired", None, None))


class RouteOwnership(Fixture):
    def test_the_server_refuses_resources_outside_its_routes(self):
        remote = self.remote()
        for pool, host, slot in (("pool-9", "host-1", "slot-1"),
                                 ("pool-1", "host-9", "slot-1"),
                                 ("pool-1", "host-1", "slot-9")):
            with self.subTest((pool, host, slot)):
                args, attempt, job = self.reserve_args(pool=pool, host=host, slot=slot)
                with self.assertRaises(ValueError):
                    remote.reserve(attempt, job, **args)
                self.assertIsNone(self.local.get_lease(attempt))
        args, attempt, job = self.reserve_args(pool="pool-1", host="host-2", slot="slot-2")
        receipt = remote.reserve(attempt, job, **args)
        self.assertFalse(receipt.ok)
        self.assertEqual(receipt.hold.detail, "route_not_owned")
        self.assertIsNone(self.local.get_lease(attempt))

    def test_two_authorities_cannot_both_serve_a_slot(self):
        data = {
            "schema_version": 1, "controller_id": CONTROLLER,
            "authorities": [
                {"authority_id": "auth-a", "host": "a.example.test", "forced_command": "x",
                 "db_identity": [1, 2]},
                {"authority_id": "auth-b", "host": "b.example.test", "forced_command": "x",
                 "db_identity": [1, 3]}],
            "routes": [
                {"pool_id": "pool-1", "host_id": "host-1", "slot_id": "slot-1",
                 "authority_id": "auth-a"},
                {"pool_id": "pool-2", "host_id": "host-1", "slot_id": "slot-1",
                 "authority_id": "auth-b"}]}
        with self.assertRaises(ValueError):
            RoutingTable.from_mapping(data)
        data["routes"][1]["host_id"] = "host-2"
        table = RoutingTable.from_mapping(data)
        config = table.authority_config("auth-a", "/srv/leases.sqlite", "/srv/routing.json")
        self.assertEqual(config["routes"], [{"pool_id": "pool-1", "host_id": "host-1",
                                             "slot_id": "slot-1"}])
        self.assertEqual(config["controller_id"], CONTROLLER)
        self.assertEqual(config["routing_path"], "/srv/routing.json")

    # -- N1 (finding 6): a startup check against overlapping servers ------------

    def startup(self, routes, others=()):
        """What a real serve-one answers when its config and the routing file are these."""
        self.set_routes(routes)
        self.write_routing(routes, others)
        proc = subprocess.run(
            [sys.executable, "-B", "-m", "tools.swarmharness.auth_lease_authority",
             "serve-one", "--config", self.config_path],
            input=self.req("identity", {}) + b"\n", capture_output=True, cwd=REPO_ROOT,
            timeout=60, env={"HOME": self.home, "PATH": os.environ.get("PATH", "/usr/bin")})
        return json.loads(proc.stdout)

    def test_a_server_serves_when_its_routes_are_exclusive(self):
        reply = self.startup(BASE_ROUTES, others=[("auth-b", [("pool-7", "host-7", "slot-7")])])
        self.assertTrue(reply["ok"], reply)

    def test_a_server_refuses_to_serve_overlapping_another_authority(self):
        cases = {
            "pool": [("pool-1", "host-8", "slot-8")],        # pool-1 is also auth-a's
            "slot": [("pool-8", "host-1", "slot-1")],        # (host-1, slot-1) is auth-a's
        }
        for name, theirs in cases.items():
            with self.subTest(name):
                self.set_routes(BASE_ROUTES)
                data = {"schema_version": 1, "controller_id": CONTROLLER, "authorities": [
                    {"authority_id": "auth-a", "host": "a.example.test", "forced_command": "x",
                     "db_identity": [1, 2]},
                    {"authority_id": "auth-b", "host": "b.example.test", "forced_command": "x",
                     "db_identity": [1, 3]}],
                    "routes": [dict(pool_id="pool-5", host_id="host-5", slot_id="slot-5",
                                    authority_id="auth-a")]
                    + [dict(pool_id=p, host_id=h, slot_id=sl, authority_id="auth-b")
                       for p, h, sl in theirs]}
                self._write_private(self.routing_path, data)
                proc = subprocess.run(
                    [sys.executable, "-B", "-m", "tools.swarmharness.auth_lease_authority",
                     "serve-one", "--config", self.config_path],
                    input=self.req("identity", {}) + b"\n", capture_output=True, cwd=REPO_ROOT,
                    timeout=60, env={"HOME": self.home, "PATH": os.environ.get("PATH", "/usr/bin")})
                self.assertEqual(json.loads(proc.stdout)["code"], "authority_misconfigured")
                self.assertNotIn(b"auth-b", proc.stdout)         # fixed code, no detail

    def test_a_server_not_listed_in_the_routing_file_refuses(self):
        self.set_routes(BASE_ROUTES)
        self.write_routing([], others=[("auth-b", [("pool-7", "host-7", "slot-7")])])
        with open(self.routing_path) as handle:
            data = json.load(handle)
        data["authorities"] = data["authorities"][1:]
        data["routes"] = [r for r in data["routes"] if r["authority_id"] != "auth-a"]
        self._write_private(self.routing_path, data)
        proc = subprocess.run(
            [sys.executable, "-B", "-m", "tools.swarmharness.auth_lease_authority",
             "serve-one", "--config", self.config_path],
            input=self.req("identity", {}) + b"\n", capture_output=True, cwd=REPO_ROOT,
            timeout=60, env={"HOME": self.home, "PATH": os.environ.get("PATH", "/usr/bin")})
        self.assertEqual(json.loads(proc.stdout)["code"], "authority_misconfigured")

    def test_the_check_runs_in_process_too(self):
        config = dataclasses.replace(self.config, routing_path=self.routing_path)
        table = RoutingTable.from_mapping({
            "schema_version": 1, "controller_id": CONTROLLER, "authorities": [
                {"authority_id": "auth-a", "host": "a.example.test", "forced_command": "x",
                 "db_identity": [1, 2]},
                {"authority_id": "auth-b", "host": "b.example.test", "forced_command": "x",
                 "db_identity": [1, 3]}],
            "routes": [dict(pool_id="pool-77", host_id="host-77", slot_id="slot-77", authority_id="auth-b")]})
        ala.verify_exclusive_routes(config, table)       # nothing of auth-b's is claimed
        clash = dataclasses.replace(config, routes=config.routes + (("pool-77", "host-9", "slot-9"),))
        with self.assertRaises(ValueError):
            ala.verify_exclusive_routes(clash, table)


class ActivationBinding(Fixture):
    _serial = [0]

    def begin_request(self, lease, drop=(), **override):
        args = self.begin_args(lease, **override)
        for key in drop:
            del args[key]
        self._serial[0] += 1
        return self.req("begin", args, "op-%020d" % self._serial[0])

    def test_a_begin_must_name_the_reservation_the_challenge_and_its_deadline(self):
        lease = self.reserve(self.remote())
        for drop in (("expected_reservation",), ("activation_challenge",),
                     ("activation_valid_until",)):
            with self.subTest(drop):
                self.assertEqual(self.run_server(self.begin_request(lease, drop))["code"],
                                 "bad_args")
        wrong = self.run_server(self.begin_request(lease, activation_challenge="x" * 40))
        self.assertFalse(wrong["result"]["launch_granted"])
        self.assertIsNone(wrong["result"]["launch_token"])     # a refusal never carries a token
        stale = self.run_server(self.begin_request(lease, policy_revision=9))  # the STORE refuses
        self.assertFalse(stale["result"]["launch_granted"])
        self.assertEqual(stale["result"]["hold"]["cause"], "stale_fence")
        self.assertIsNone(stale["result"]["launch_token"])
        other = dict(ala.encode_lease(lease), attempt_id="someone-else")
        self.assertEqual(self.run_server(self.begin_request(
            lease, expected_reservation=other))["code"], "bad_args")
        self.assertEqual(self.local.get_lease(_att("attempt")).state, LeaseState.RESERVED)
        with self.assertRaises(ValueError):
            self.remote().begin(_att("attempt"), policy_revision=1, stop_generation=0,
                                evidence_digest=DIGEST)

    def test_a_reservation_must_carry_the_producer_instance_binding(self):
        args, attempt, job = self.reserve_args()
        base = dict(args, attempt_id=attempt, job_id=job)
        for n, drop in enumerate(("producer_code", "producer_instance_id")):
            with self.subTest(drop):
                body = {k: v for k, v in base.items() if k != drop}
                # one operation id per distinct request: since cycle 5d a refused
                # request still owns its id, and a reuse with other arguments conflicts
                self.assertEqual(self.run_server(self.req("reserve", body,
                                                          "op-" + "cd"[n] * 20))["code"],
                                 "bad_args")
        short = dict(base, producer_instance_id="abc")
        self.assertEqual(self.run_server(self.req("reserve", short, "op-" + "2" * 20))["code"],
                         "bad_args")
        self.assertIsNone(self.local.get_lease(_att("attempt")))

    # -- N1 (finding 7): the server verifies the sealed activation evidence -------

    def test_a_begin_without_sealed_evidence_is_refused_by_the_server(self):
        lease = self.reserve(self.remote())
        reply = self.run_server(self.begin_request(lease, ("activation_evidence",)))
        self.assertEqual((reply["ok"], reply["code"]), (False, "bad_args"))
        self.assertEqual(self.local.get_lease(_att("attempt")).state, LeaseState.RESERVED)
        with self.assertRaises(ValueError):
            self.remote().begin(_att("attempt"), policy_revision=1, stop_generation=0,
                                evidence_digest=lease.evidence_digest, expected_reservation=lease,
                                activation_challenge=lease.activation_challenge,
                                activation_valid_until=lease.valid_until)

    def test_evidence_that_does_not_bind_to_the_reservation_is_refused(self):
        lease = self.reserve(self.remote())
        issued = lease.challenge_issued_at
        tampered = self.evidence(lease)
        tampered["report_seal"] = "f" * 64                       # digest no longer matches
        wrong_digest = dict(self.evidence(lease), evidence_digest="0" * 64)
        cases = {
            "tampered fields": tampered,
            "forged digest": wrong_digest,
            "another attempt": self.evidence(lease, lease_id=_att("attempt-2")),
            "another challenge": self.evidence(lease, activation_challenge=PRODUCER + ":" + INSTANCE + ":zz"),
            "another producer": self.evidence(lease, producer_code="claude_ro"),
            "another instance": self.evidence(lease, producer_instance_id="12" * 32),
            "another binding": self.evidence(lease, binding_id="binding-9"),
            "another lease deadline": self.evidence(lease, lease_expires_at=lease.valid_until + 1),
            "no seal": self.evidence(lease, report_seal="not-a-seal"),
            "acquired before the challenge": self.evidence(
                lease, acquired_at=issued - 5, observed_at=issued - 5),
            "observed after acquired": self.evidence(lease, observed_at=issued + 1),
            "acquired in the future": self.evidence(
                lease, acquired_at=time.time() + 600, observed_at=issued),
            "outlives the lease": self.evidence(lease, valid_until=lease.valid_until + 5),
            "already expired": self.evidence(lease, valid_until=int(issued) - 1),
            "extra field": dict(self.evidence(lease), extra=1),
            "missing field": {k: v for k, v in self.evidence(lease).items() if k != "binding_id"},
            "not text": dict(self.evidence(lease), binding_id=7),
        }
        for name, ev in cases.items():
            with self.subTest(name):
                reply = self.run_server(self.begin_request(lease, activation_evidence=ev))
                self.assertTrue(reply["ok"], reply)
                self.assertFalse(reply["result"]["launch_granted"], name)
                self.assertEqual(reply["result"]["hold"]["cause"], "evidence_mismatch")
                self.assertIsNone(reply["result"]["launch_token"])
                self.assertEqual(self.local.get_lease(_att("attempt")).state, LeaseState.RESERVED)

    def test_stale_evidence_is_refused_against_the_authority_clock(self):
        # A long lease, so only the evidence AGE can refuse it (not the lease deadline).
        args, attempt, job = self.reserve_args(now=int(time.time()) + 3000)
        lease = self.remote().reserve(attempt, job, **args).lease
        fresh = lease.challenge_issued_at + ala._MAX_ACTIVATION_AGE_S - 1
        late = lease.challenge_issued_at + ala._MAX_ACTIVATION_AGE_S + 1
        # the authority's WALL clock moves (evidence freshness is wall time); its lease
        # lifetime clock is the host's own boot clock and does not
        boot = {"boot_clock": arl.suspend_inclusive_seconds, "boot_id": arl.read_boot_id}
        reply = self.run_server(self.begin_request(lease), clock=lambda: late, **boot)
        self.assertFalse(reply["result"]["launch_granted"])
        self.assertEqual(reply["result"]["hold"]["detail"], "activation_evidence_stale")
        self.assertEqual(self.local.get_lease(_att("attempt")).state, LeaseState.RESERVED)
        ok = self.run_server(self.begin_request(lease), clock=lambda: fresh, **boot)
        self.assertTrue(ok["result"]["launch_granted"], ok)

    def test_the_client_never_stores_a_refused_grant(self):
        remote = self.remote()
        lease = self.reserve(remote)
        refused = self.begin(remote, lease, evidence=self.evidence(lease, binding_id=_att("other")))
        self.assertFalse(refused.launch_granted)
        self.assertEqual(refused.hold.cause, HoldCause.EVIDENCE_MISMATCH)
        self.assertEqual(self.local.get_lease(_att("attempt")).state, LeaseState.RESERVED)
        granted = self.begin(remote, lease)                 # the correct evidence still begins
        self.assertTrue(granted.launch_granted, granted.hold)

    def test_a_verified_evidence_refusal_is_recorded_and_replays_as_refused(self):
        lease = self.reserve(self.remote())
        raw = self.begin_request(lease, activation_evidence=self.evidence(lease, binding_id="x"))
        first = self.run_server(raw)
        self.assertFalse(first["result"]["launch_granted"])
        replay = self.run_server(raw)
        self.assertTrue(replay["replayed"])
        self.assertEqual(replay["result"], first["result"])


class HoldsAdmission(Fixture):
    def assertUnavailable(self, remote, detail=None, *, never_executed=True):
        args, attempt, job = self.reserve_args()
        receipt = remote.reserve(attempt, job, **args)
        self.assertFalse(receipt.ok or receipt.launch_granted)
        self.assertEqual(receipt.hold.cause.value, "lease_authority_unavailable")
        if detail:
            self.assertEqual(receipt.hold.detail, detail)
        with self.assertRaises(LeaseAuthorityUnavailable):
            remote.get_lease(attempt)
        if never_executed:   # never a local fallback: the local store saw nothing
            self.assertIsNone(self.local.get_lease(attempt))

    def test_timeout_holds_and_is_bounded(self):
        stall = ProcessTransport([sys.executable, "-c", "import time; time.sleep(60)"],
                                 timeout_s=0.4)
        started = time.monotonic()
        self.assertUnavailable(self.remote(stall, max_attempts=2), "timeout")
        self.assertLess(time.monotonic() - started, 10)

    def test_unreachable_holds(self):
        gone = ProcessTransport(["/nonexistent/ssh-binary"], timeout_s=1)
        self.assertUnavailable(self.remote(gone), "spawn_failed")
        failing = ProcessTransport([sys.executable, "-c", "raise SystemExit(255)"], timeout_s=5)
        self.assertUnavailable(self.remote(failing), "exit_nonzero")

    def test_malformed_replies_hold(self):
        good = serve_one(self.req("identity", {}), self.config)
        envelope = json.loads(good)
        variants = {
            "garbage": b"not json\n",
            "empty": b"",
            "truncated": good[:20],
            "duplicate": b'{"v":1,"v":1}\n',
            "extra_key": json.dumps({**envelope, "extra": 1}).encode() + b"\n",
            "wrong_echo": json.dumps({**envelope, "echo": "0" * 64}).encode() + b"\n",
            "bool_version": json.dumps({**envelope, "v": True}).encode() + b"\n",
            "nan": good.replace(b'"clock_is_wall":false', b'"clock_is_wall":NaN') + b"\n",
            "oversized": b"x" * (ala.MAX_RESPONSE_BYTES + 1),
        }
        for name, reply in variants.items():
            with self.subTest(name):
                transport = ScriptedTransport(reply)
                remote = self.remote(transport, max_attempts=2)
                self.assertUnavailable(remote)
                self.assertGreaterEqual(transport.calls, 2)   # retried, then held

    def test_unhashable_error_codes_and_reasons_hold_instead_of_raising(self):
        for code in ([1], {"a": 1}, 7, None, "not_a_code"):
            with self.subTest(code=code):
                transport = ScriptedTransport(
                    lambda request, code=code: self.forge(request, ok=False, code=code))
                self.assertUnavailable(self.remote(transport, max_attempts=1),
                                       "malformed_response", never_executed=False)

    def test_admission_controller_holds_when_authority_is_down(self):
        transport = InProcessTransport(self.config)
        remote = self.remote(transport)
        now = int(time.time())
        controller = AdmissionController(remote, clock=time.time)
        request = _packet(now)
        transport.drop_all = True
        canon_job = controller.canonical_job_id(
            _att("attempt"), request, review_job_id=_job("review"), producer_code=PRODUCER, producer_instance_id=INSTANCE)
        result = controller.reserve(_att("attempt"), canon_job, request, review_job_id=_job("review"), binding=fixture_binding(_att("attempt"), canon_job, _job("review")), producer_code=PRODUCER,
                                    producer_instance_id=INSTANCE)
        self.assertFalse(result.launch_granted)
        self.assertEqual(result.reservation.hold.detail, "timeout")
        with self.assertRaises(LeaseAuthorityUnavailable):
            controller.begin(_att("attempt"), canon_job, request, activation_evidence=object())
        # The reply was lost after the effect: it is held, never reported granted.
        self.assertEqual(self.local.get_lease(_att("attempt")).state, LeaseState.RESERVED)


class ReceiptsAreCheckedAgainstTheRequest(Fixture):
    """A reply that is well formed but answers a DIFFERENT request is malformed."""

    def hold_detail(self, call, result):
        transport = ScriptedTransport(lambda request: self.forge(request, result=result))
        return call(self.remote(transport, max_attempts=1))

    def starting(self):
        return ala.encode_lease(self.granted(self.remote()))

    def test_release_flagged_released_with_a_starting_lease_is_refused(self):
        starting = self.starting()
        for result, why in (
                ({"ok": True, "released": True, "lease": starting, "hold": None}, "starting"),
                ({"ok": True, "released": False, "lease": starting, "hold": None}, "starting"),
                ({"ok": False, "released": True, "lease": starting,
                  "hold": {"cause": "conflict", "detail": ""}}, "flags")):
            with self.subTest(why, result=result["ok"]):
                receipt = self.hold_detail(
                    lambda store: store.release(_att("attempt"), terminal_ref=DIGEST), result)
                self.assertFalse(receipt.ok or receipt.released)
                self.assertEqual(receipt.hold.detail, "malformed_response")

    def test_release_must_carry_the_requested_terminal_reference(self):
        remote = self.remote(InProcessTransport(self.config))
        self.reserve(remote)
        released = ala.encode_lease(remote.release(_att("attempt")).lease)    # terminal_ref None
        receipt = self.hold_detail(lambda s: s.release(_att("attempt"), terminal_ref=DIGEST),
                                   {"ok": True, "released": True, "lease": released, "hold": None})
        self.assertEqual(receipt.hold.detail, "malformed_response")

    def test_a_begin_grant_for_another_attempt_or_terms_is_refused(self):
        remote = self.remote()
        reserved = self.reserve(remote)
        granted = ala.encode_lease(self.begin(remote, reserved).lease)
        token = "ab" * 16
        cases = {
            "other attempt": dict(granted, attempt_id=_att("attempt-2")),
            "reserved state": dict(granted, state="reserved"),
            "unconsumed": dict(granted, challenge_consumed=False),
            "other challenge": dict(granted, activation_challenge="zz" * 20),
            "other deadline": dict(granted, activation_valid_until=1),
            "other fence": dict(granted, policy_revision=9),
            "other evidence": dict(granted, evidence_digest="ef" * 32),
            "other slot": dict(granted, slot_id="slot-9"),
        }
        for name, lease in cases.items():
            with self.subTest(name):
                receipt = self.hold_detail(
                    lambda s: self.begin(s, reserved),
                    {"ok": True, "launch_granted": True, "lease": lease, "hold": None,
                     "already_started": False, "launch_token": token})
                self.assertFalse(receipt.launch_granted)
                self.assertEqual(receipt.hold.detail, "malformed_response")
        receipt = self.hold_detail(lambda s: self.begin(s, reserved),
                                   {"ok": True, "launch_granted": False, "lease": granted,
                                    "hold": None, "already_started": False, "launch_token": None})
        self.assertEqual(receipt.hold.detail, "malformed_response")
        hold = {"cause": "invalid_state", "detail": "already_started"}
        for name, result in {
                "grant without a token": {"ok": True, "launch_granted": True, "lease": granted,
                                          "hold": None, "already_started": False,
                                          "launch_token": None},
                "grant with a malformed token": {"ok": True, "launch_granted": True,
                                                 "lease": granted, "hold": None,
                                                 "already_started": False, "launch_token": "x"},
                "grant that is also already started": {
                    "ok": True, "launch_granted": True, "lease": granted, "hold": None,
                    "already_started": True, "launch_token": token},
                "refusal carrying a token": {"ok": False, "launch_granted": False,
                                             "lease": granted, "hold": hold,
                                             "already_started": True, "launch_token": token},
                "already started without a lease": {
                    "ok": False, "launch_granted": False, "lease": None, "hold": hold,
                    "already_started": True, "launch_token": None}}.items():
            with self.subTest(name):
                receipt = self.hold_detail(lambda s: self.begin(s, reserved), result)
                self.assertFalse(receipt.launch_granted)
                self.assertEqual(receipt.hold.detail, "malformed_response")
        fine = self.hold_detail(lambda s: self.begin(s, reserved), {
            "ok": False, "launch_granted": False, "lease": granted, "hold": hold,
            "already_started": True, "launch_token": None})
        self.assertTrue(fine.already_started and not fine.launch_granted)

    def test_a_reserve_success_for_other_terms_is_refused(self):
        remote = self.remote()
        lease = self.reserve(remote, attempt=_att("attempt-x"))
        for name, mutated in (("other attempt", lease),
                              ("other job", dict(ala.encode_lease(lease), attempt_id=_att("attempt"),
                                                 job_id=_job("job-z")))):
            body = mutated if isinstance(mutated, dict) else ala.encode_lease(mutated)
            args, attempt, job = self.reserve_args()
            receipt = self.hold_detail(
                lambda s: s.reserve(attempt, job, **args),
                {"ok": True, "created": True, "launch_granted": False, "lease": body,
                 "hold": None})
            self.assertEqual(receipt.hold.detail, "malformed_response", name)
        args, attempt, job = self.reserve_args()
        receipt = self.hold_detail(
            lambda s: s.reserve(attempt, job, **args),
            {"ok": True, "created": True, "launch_granted": True,
             "lease": ala.encode_lease(lease), "hold": None})
        self.assertEqual(receipt.hold.detail, "malformed_response")

    def test_a_refusal_naming_another_attempt_is_refused(self):
        other = ala.encode_lease(self.reserve(self.remote(), attempt=_att("attempt-2")))
        hold = {"cause": "conflict", "detail": "resource_in_use"}
        receipt = self.hold_detail(lambda s: s.release(_att("attempt")),
                                   {"ok": False, "released": False, "lease": other, "hold": hold})
        self.assertEqual(receipt.hold.detail, "malformed_response")
        args, attempt, job = self.reserve_args()
        receipt = self.hold_detail(
            lambda s: s.reserve(attempt, job, **args),
            {"ok": False, "created": False, "launch_granted": False, "lease": other, "hold": hold})
        self.assertEqual(receipt.hold.detail, "malformed_response")

    def test_lease_reads_naming_another_attempt_are_refused(self):
        lease = ala.encode_lease(self.reserve(self.remote()))
        transport = ScriptedTransport(lambda r: self.forge(r, result={"lease": lease}))
        with self.assertRaises(LeaseAuthorityUnavailable):
            self.remote(transport, max_attempts=1).get_lease("another-attempt")


class ServeOneRejections(Fixture):
    def code(self, raw: bytes) -> str:
        reply = self.run_server(raw)
        self.assertFalse(reply["ok"])
        self.assertIn(reply["code"], ala.ERROR_CODES)
        self.assertEqual(set(reply) - {"v", "ok", "authority_id", "db_identity", "echo",
                                        "clock_is_wall", "lifetime_clock_is_boot", "code"}, set())
        return reply["code"]

    def test_malformed_and_oversized_requests(self):
        enroll = ('"authority_id":"auth-a","db_identity":[%d,%d],"controller_id":"ctl-1"'
                  % self.identity).encode()
        for raw in (b"", b"nope", b"[]", b"1", b'{"v":1', b"\xff\xfe",
                    b'{"v":1,"op":"get_metadata","args":{},"args":{},' + enroll + b"}",
                    b'{"v":1,"op":"get_metadata","args":{},"extra":1,' + enroll + b"}",
                    b'{"v":true,"op":"get_metadata","args":{},' + enroll + b"}",
                    b'{"v":2,"op":"get_metadata","args":{},' + enroll + b"}",
                    b'{"v":1,"op":"get_metadata","args":{"a":NaN},' + enroll + b"}",
                    b'{"v":1,"op":"get_metadata",' + enroll + b"}",
                    b'{"v":1,"op":"get_metadata","args":{},"op_id":"' + b"a" * 20 + b'",' + enroll + b"}",
                    b'{"v":1,"op":"release","args":{"attempt_id":"x"},' + enroll + b"}",
                    b'{"v":1,"op":"release","op_id":"short","args":{"attempt_id":"x"},' + enroll + b"}",
                    b'{"v":1,"op":"release","op_id":"bad id with spaces!!","args":{"attempt_id":"x"},' + enroll + b"}",
                    b"[" * 30000):
            with self.subTest(raw=raw[:40]):
                self.assertEqual(self.code(raw), "bad_request")
        self.assertEqual(self.code(b"x" * (ala.MAX_REQUEST_BYTES + 1)), "oversized")
        big = self.req("get_lease", {"attempt_id": "a" * 600})
        self.assertEqual(self.code(big), "bad_args")

    def test_bad_arguments(self):
        for args in ({}, {"attempt_id": 5}, {"attempt_id": "a", "extra": 1},
                     {"attempt_id": ["a"]}, {"attempt_id": True}, {"attempt_id": 1.5}):
            with self.subTest(args=args):
                self.assertEqual(self.code(self.req("get_lease", args)), "bad_args")
        record = self.req("begin", {"expected_reservation": {"attempt_id": "x"}}, "o" * 20)
        self.assertIn(self.code(record), ("bad_args", "bad_request"))
        self.assertEqual(self.local.get_metadata().stop_generation, 0)

    def test_operations_outside_the_allowlist(self):
        for op in ("advance_fence", "initialize", "bind_identity", "_tx", "__class__",
                   "guard_start", "check_start", "RESERVE", "", "reserve ", "get_lease;ls"):
            with self.subTest(op=op):
                raw = self.req(op, {}, "o" * 20)
                self.assertEqual(self.code(raw), "unknown_op")
        self.assertEqual(self.local.get_metadata().policy_revision, 1)
        self.assertEqual(set(ala._OPS), {"mint_attempt", "reserve", "begin", "release", "expire_if_due",
                                         "get_lease", "get_metadata", "identity"})

    def test_there_is_no_held_start_operation(self):
        lease = self.granted(self.remote())
        raw = self.req("hold_start", {"accepted": ala.encode_lease(lease)})
        self.assertEqual(self.code(raw), "unknown_op")

    def test_oversized_stdin_over_a_real_subprocess(self):
        proc = subprocess.run(
            [sys.executable, "-B", "-m", "tools.swarmharness.auth_lease_authority",
             "serve-one", "--config", self.config_path],
            input=b"x" * 500_000, capture_output=True, cwd=REPO_ROOT, timeout=30,
            env={"HOME": self.home, "PATH": os.environ.get("PATH", "/usr/bin")})
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(json.loads(proc.stdout)["code"], "oversized")

    def test_entry_takes_no_caller_supplied_arguments(self):
        for argv in ([], ["serve-one"], ["serve-one", "--config"], ["serve-one", "--config", "a", "b"],
                     ["serve-all", "--config", "a"], ["serve-one", "--store", "/x"]):
            with self.subTest(argv=argv), mock.patch.object(sys, "stderr", io.StringIO()):
                self.assertEqual(ala.main(argv, io.BytesIO(b""), io.BytesIO()), 2)

    def test_misconfiguration_answers_with_a_fixed_code_only(self):
        out = io.BytesIO()
        self.assertEqual(ala.main(["serve-one", "--config", os.path.join(self.home, _att("missing"))],
                                  io.BytesIO(b"{}\n"), out), 0)
        self.assertEqual(json.loads(out.getvalue()),
                         {"v": 1, "ok": False, "code": "authority_misconfigured"})
        os.chmod(self.store_path, 0o644)
        loose = serve_one(self.req("identity", {}), self.config)
        self.assertEqual(json.loads(loose)["code"], "authority_misconfigured")
        remote = self.remote(InProcessTransport(self.config), max_attempts=1)
        with self.assertRaises(LeaseAuthorityUnavailable) as raised:
            remote.get_metadata()
        self.assertEqual(raised.exception.detail, "authority_misconfigured")

    def test_config_schema_is_strict(self):
        good = {"schema_version": 1, "authority_id": "a", "controller_id": "c",
                "store_path": "/x", "routing_path": "/r",
                "routes": [{"pool_id": "p", "host_id": "h", "slot_id": "s"}]}
        with mock.patch.dict(os.environ, {"HOME": self.home}):
            self.assertEqual(ala.load_authority_config(self.config_path),
                             dataclasses.replace(self.config, routing_path=self.routing_path))
            bad = [
                '{"schema_version":1,"authority_id":"a","authority_id":"b","controller_id":"c","store_path":"/x","routes":[]}',
                dict(good, extra=1), dict(good, authority_id="a b"), dict(good, store_path="relative"),
                dict(good, schema_version=2), dict(good, controller_id="a b"),
                {k: v for k, v in good.items() if k != "routing_path"},
                dict(good, routing_path="relative.json"),
                {k: v for k, v in good.items() if k != "routes"}, dict(good, routes=[]),
                dict(good, routes=good["routes"] * 2),
                dict(good, routes=[{"pool_id": "p", "host_id": "h"}]),
                dict(good, routes=[{"pool_id": "p", "host_id": "h", "slot_id": ""}])]
            for body in bad:
                self._write_private(self.config_path, body)
                with self.subTest(body=str(body)[:50]), self.assertRaises(ValueError):
                    ala.load_authority_config(self.config_path)
            self._write_private(self.config_path, "{}")
            os.chmod(self.config_path, 0o644)
            with self.assertRaises(ValueError):
                ala.load_authority_config(self.config_path)


class Contention(Fixture):
    def test_concurrent_clients_through_production_admission_get_one_usable_grant(self):
        clients = 4
        barrier = threading.Barrier(clients)
        now = int(time.time())
        results = {}
        plans = {}

        def contend(number):
            controller = AdmissionController(self.remote())   # production-bound, own transport
            request = _packet(now, number=number, host="host-1", slot="slot-1")
            request["candidates"][0]["pool_id"] = f"pool-{number}"
            request["observations"][0]["pool_id"] = f"pool-{number}"
            canon_job = controller.canonical_job_id(
                _att(f"attempt-{number}"), request, review_job_id=_job("review"), producer_code=PRODUCER,
                producer_instance_id=INSTANCE)
            plans[number] = controller._plan(_att(f"attempt-{number}"), canon_job,
                                             request)[1]["evidence_digest"]
            barrier.wait()
            results[number] = controller.reserve(_att(f"attempt-{number}"), canon_job, request, review_job_id=_job("review"), binding=fixture_binding(_att(f"attempt-{number}"), canon_job, _job("review")), producer_code=PRODUCER,
                producer_instance_id=INSTANCE)

        threads = [threading.Thread(target=contend, args=(n,)) for n in range(clients)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(60)
        self.assertEqual(len(results), clients)
        reserved = [n for n, r in results.items() if r.reservation.ok]
        self.assertEqual(len(reserved), 1)
        for number, loser in results.items():
            if number not in reserved:
                self.assertEqual((loser.reservation.hold.cause, loser.reservation.hold.detail),
                                 (HoldCause.CONFLICT, "resource_in_use"))
        winner = reserved[0]
        remote = self.remote()
        lease = remote.get_lease(_att(f"attempt-{winner}"))
        self.assertEqual(lease.state, LeaseState.RESERVED)
        # Exactly one usable launch authorization: the winner's, and nobody else's.
        begun = self.begin(remote, lease, evidence_digest=plans[winner])
        self.assertTrue(begun.launch_granted)
        with remote.guard_start(begun.lease):
            pass
        for number in results:
            if number != winner:
                self.assertIsNone(remote.get_lease(_att(f"attempt-{number}")))
        again = self.begin(remote, lease)
        self.assertFalse(again.launch_granted)


class Routing(Fixture):
    def table(self, **override):
        data = {
            "schema_version": 1, "controller_id": CONTROLLER,
            "authorities": [
                {"authority_id": "auth-a", "host": "lease-a.example.test",
                 "forced_command": "ygg-lease-authority", "db_identity": [7, 11]},
                {"authority_id": "auth-b", "host": "lease-b.example.test",
                 "forced_command": "ygg-lease-authority", "db_identity": [7, 12]}],
            "routes": [
                {"pool_id": "pool-1", "host_id": "host-1", "slot_id": "slot-1", "authority_id": "auth-a"},
                {"pool_id": "pool-1", "host_id": "host-2", "slot_id": "slot-1", "authority_id": "auth-a"},
                {"pool_id": "pool-2", "host_id": "host-3", "slot_id": "slot-1", "authority_id": "auth-b"}],
        }
        data.update(override)
        return data

    def test_resolution_and_ssh_argv(self):
        table = RoutingTable.from_mapping(self.table())
        endpoint = table.resolve("pool-1", "host-2", "slot-1")
        self.assertEqual(endpoint.authority_id, "auth-a")
        self.assertEqual(endpoint.db_identity, (7, 11))
        self.assertEqual(endpoint.ssh_argv()[:3], ["ssh", "-o", "BatchMode=yes"])
        self.assertEqual(endpoint.ssh_argv()[-2:], ["lease-a.example.test", "ygg-lease-authority"])
        self.assertEqual(table.resolve("pool-2", "host-3", "slot-1").authority_id, "auth-b")
        for unknown in (("pool-9", "host-1", "slot-1"), ("pool-1", "host-9", "slot-1"),
                        ("pool-1", "host-3", "slot-1")):
            with self.assertRaises(RouteError):
                table.resolve(*unknown)
        store = table.remote_store("pool-1", "host-1", "slot-1",
                                   transport_factory=lambda ep: InProcessTransport(self.config))
        self.assertEqual((store.authority_id, store.bound_identity), ("auth-a", (7, 11)))

    def test_an_unlisted_tuple_is_unknown_even_if_each_half_resolves(self):
        data = self.table(routes=[
            {"pool_id": "pool-1", "host_id": "host-1", "slot_id": "slot-1", "authority_id": "auth-a"},
            {"pool_id": "pool-2", "host_id": "host-2", "slot_id": "slot-2", "authority_id": "auth-a"}])
        table = RoutingTable.from_mapping(data)
        self.assertEqual(table.resolve("pool-2", "host-2", "slot-2").authority_id, "auth-a")
        with self.assertRaises(RouteError):
            table.resolve("pool-1", "host-2", "slot-2")     # pool-1 -> a, (host-2, slot-2) -> a

    def test_exactly_one_authority_per_pool_and_slot(self):
        base = self.table()
        pool_split = dict(base, routes=base["routes"] + [
            {"pool_id": "pool-1", "host_id": "host-4", "slot_id": "slot-1", "authority_id": "auth-b"}])
        slot_split = dict(base, routes=base["routes"] + [
            {"pool_id": "pool-5", "host_id": "host-1", "slot_id": "slot-1", "authority_id": "auth-b"}])
        duplicate = dict(base, routes=base["routes"] + [base["routes"][0]])
        unknown = dict(base, routes=[dict(base["routes"][0], authority_id="auth-z")])
        for name, bad in (("pool", pool_split), ("slot", slot_split),
                          ("dup", duplicate), ("unknown", unknown)):
            with self.subTest(name), self.assertRaises(ValueError):
                RoutingTable.from_mapping(bad)

    def test_schema_is_strict(self):
        base = self.table()
        for host in ("-oProxyCommand=x", "host with space", "", "h;rm", "h\nx"):
            authorities = [dict(base["authorities"][0], host=host)]
            with self.subTest(host=host), self.assertRaises(ValueError):
                RoutingTable.from_mapping(dict(base, authorities=authorities, routes=[]))
        for command in ("", "-x", "a;b", "a\nb", "a|b", "$(x)"):
            authorities = [dict(base["authorities"][0], forced_command=command)]
            with self.subTest(command=command), self.assertRaises(ValueError):
                RoutingTable.from_mapping(dict(base, authorities=authorities, routes=[]))
        for ident in (None, [1], [1, "2"], [-1, 2], [True, 2]):
            authorities = [dict(base["authorities"][0], db_identity=ident)]
            with self.subTest(ident=ident), self.assertRaises(ValueError):
                RoutingTable.from_mapping(dict(base, authorities=authorities, routes=[]))
        for bad in (dict(base, extra=1), dict(base, schema_version=2), [], dict(base, routes={}),
                    dict(base, controller_id="a b"),
                    {k: v for k, v in base.items() if k != "controller_id"}):
            with self.assertRaises(ValueError):
                RoutingTable.from_mapping(bad)

    def test_trusted_read(self):
        path = os.path.join(self.home, "routing.json")
        with mock.patch.dict(os.environ, {"HOME": self.home}):
            self._write_private(path, self.table())
            self.assertEqual(RoutingTable.load(path).resolve("pool-1", "host-1", "slot-1").host,
                             "lease-a.example.test")
            self._write_private(path, '{"schema_version":1,"schema_version":1}')
            with self.assertRaises(ValueError):
                RoutingTable.load(path)
            self._write_private(path, self.table())
            os.chmod(path, 0o666)
            with self.assertRaises(ValueError):
                RoutingTable.load(path)
            with self.assertRaises(ValueError):
                RoutingTable.load("/etc/passwd")
            with self.assertRaises(ValueError):
                RoutingTable.load("relative.json")


class ManagedEnrollmentOverRemote(_CallsiteBase):
    """Managed admission, execution and receipt verification all use the ONE enrolled
    remote store; an unavailable or mismatched authority holds enrollment."""

    def setUp(self):
        super().setUp()
        global _attempt_store
        authority_dir = self.base / "authority"
        authority_dir.mkdir(mode=0o700)
        self.store_path = str(authority_dir / "leases.sqlite")
        LeaseStore(self.store_path).initialize(1, 0)
        _attempt_store = LeaseStore(self.store_path)
        _attempts.clear()
        os.chmod(self.store_path, 0o600)
        st = os.stat(self.store_path)
        self.identity = (st.st_dev, st.st_ino)
        self.server_config = AuthorityConfig(
            "auth-m", self.store_path, "ctl-m", (("pool-m", "host-m", "slot-m"),),
            bindings=ENROLLED_BINDING_IDS)
        ala.initialize_authority(self.server_config)     # explicit (gate 8, item 7)
        self.transport = InProcessTransport(self.server_config)
        self.routing_path = self.home / "lease-routing.json"
        self.write_routing()

    def write_routing(self, **override):
        endpoint = {"authority_id": "auth-m", "host": "lease.example.test",
                    "forced_command": "ygg-lease-authority",
                    "db_identity": list(self.identity)}
        data = {"schema_version": 1, "controller_id": "ctl-m", "authorities": [endpoint],
                "routes": [{"pool_id": "pool-m", "host_id": "host-m", "slot_id": "slot-m",
                            "authority_id": "auth-m"}]}
        data.update(override)
        self._write_private(self.routing_path, json.dumps(data))

    def remote_spec(self, **override):
        spec = {"routing_path": str(self.routing_path), "pool_id": "pool-m",
                "host_id": "host-m", "slot_id": "slot-m"}
        spec.update(override)
        return spec

    def build(self, **enrollment):
        enrollment.setdefault("lease_authority_path", None)
        enrollment.setdefault("lease_authority_remote", self.remote_spec())
        self._write_enrollment(**enrollment)
        deps = cme.ManagedDependencies(
            prepare=lambda _req: {}, native_decoder=lambda _raw: None,
            producer=runner_tests._STACK_PRODUCER, verifier=runner_tests._STACK_VERIFIER,
            lease_transport_factory=lambda endpoint: self.transport)
        return cme.build_managed_dispatch({"enrollment_path": str(self.enrollment_path)},
                                          dependencies=deps)

    def assertHeld(self, built, reason):
        self.assertIsInstance(built, cme.UnavailableManagedRunner)
        self.assertEqual((built.hold_code, built.reason), ("managed_not_enrolled", reason))
        self.assertFalse(cr.managed_enrolled())

    def test_one_remote_store_serves_admission_runner_and_receipts(self):
        built = self.build()
        self.assertIsInstance(built, cme.ManagedDispatch)
        store = built.receipt_authority.lease_store
        self.assertIsInstance(store, RemoteLeaseStore)
        self.assertEqual(store.bound_identity, self.identity)
        authority = built.runner.lease_authority
        self.assertIsInstance(authority, cme.RemoteLeaseAuthority)
        built.runner._require_lease_bound(store, store.release)   # the runner accepts it
        other = RemoteLeaseStore(self.transport, "auth-m", expected_identity=self.identity,
                                 controller_id="ctl-m")
        built.runner._require_lease_bound(other, other.release)    # the same enrolled authority
        elsewhere = RemoteLeaseStore(self.transport, "auth-m", controller_id="ctl-m",
                                     expected_identity=(self.identity[0], self.identity[1] + 1))
        for imposter, release in ((store, other.release),            # release of another store
                                  (elsewhere, elsewhere.release)):    # another database identity
            with self.assertRaises(cmr.ManagedRunnerHold):
                built.runner._require_lease_bound(imposter, release)
        self.assertTrue(cr.managed_enrolled())

    # -- N1 (finding 8): dispatch assembly is a known limitation, the factory is not ----

    def test_the_factory_constructs_the_remote_store_from_the_enrollment(self):
        seen = []

        def factory(endpoint):
            seen.append(endpoint)
            return self.transport

        enrollment = dict(lease_authority_path=None, lease_authority_remote=self.remote_spec())
        self._write_enrollment(**enrollment)
        deps = cme.ManagedDependencies(
            prepare=lambda _req: {}, native_decoder=lambda _raw: None,
            producer=runner_tests._STACK_PRODUCER, verifier=runner_tests._STACK_VERIFIER,
            lease_transport_factory=factory)
        built = cme.build_managed_dispatch({"enrollment_path": str(self.enrollment_path)},
                                           dependencies=deps)
        self.assertIsInstance(built, cme.ManagedDispatch)
        store = built.receipt_authority.lease_store
        self.assertIsInstance(store, RemoteLeaseStore)
        self.assertEqual([e.authority_id for e in seen], ["auth-m"])
        self.assertEqual((store.authority_id, store.controller_id, store.bound_identity),
                         ("auth-m", "ctl-m", self.identity))     # all from the enrollment
        # Admission built on this authority is pointed at the SAME store.
        controller = AdmissionController(store)
        self.assertIs(controller._store, store)
        self.assertTrue(controller.require_instance_binding)

    def test_without_a_factory_the_enrollment_dials_its_ssh_endpoint(self):
        table, endpoint = cme._resolve_remote_route(self.remote_spec())
        with mock.patch.object(cme, "ProcessTransport") as transport:
            transport.return_value.exchange.side_effect = TransportError("spawn_failed")
            with self.assertRaises(cme._Untrusted):       # nothing answers: it holds
                cme._open_remote_authority(table, endpoint, None)
        transport.assert_called_once_with(
            ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5",
             "lease.example.test", "ygg-lease-authority"])

    def test_the_production_tick_without_dependencies_never_opens_the_authority(self):
        self._write_enrollment(lease_authority_path=None,
                               lease_authority_remote=self.remote_spec())
        built = cme.build_managed_dispatch({"enrollment_path": str(self.enrollment_path)})
        self.assertIsInstance(built, cme.UnavailableManagedRunner)
        self.assertEqual(built.reason, "dispatch_assembly_unavailable")   # the known limitation
        self.assertEqual(self.transport.requests, [])

    def test_an_unavailable_authority_holds_enrollment_with_no_local_fallback(self):
        self.transport.drop_all = True
        self.assertHeld(self.build(), "lease_authority_unavailable")
        self.transport.drop_all = False
        self.write_routing(authorities=[{
            "authority_id": "auth-m", "host": "lease.example.test",
            "forced_command": "ygg-lease-authority",
            "db_identity": [self.identity[0], self.identity[1] + 1]}])
        self.assertHeld(self.build(), "lease_authority_unavailable")

    def test_the_enrolled_route_must_resolve_exactly(self):
        self.assertHeld(self.build(lease_authority_remote=self.remote_spec(slot_id="slot-x")),
                        "lease_authority_route_unresolved")
        self.assertHeld(self.build(lease_authority_remote=self.remote_spec(extra=1)),
                        "lease_authority_remote_schema")
        self.assertHeld(self.build(lease_authority_remote=self.remote_spec(
            routing_path=str(self.home / "absent.json"))), "lease_authority_route_unresolved")

    def test_exactly_one_authority_kind_is_enrolled(self):
        self.assertHeld(self.build(lease_authority_path=str(self.lease_path)),
                        "enrollment_missing_lease_authority")
        self.assertHeld(self.build(lease_authority_remote=None),
                        "enrollment_missing_lease_authority")

    def test_an_outage_reading_the_authority_row_is_a_typed_hold(self):
        class Down:
            def get_lease(self, _attempt):
                raise LeaseAuthorityUnavailable("timeout")

        with self.assertRaises(cmr.ManagedRunnerHold) as raised:
            cmr._lease_row(Down(), _att("attempt"), "lease_release_failed")
        self.assertEqual(raised.exception.code, "lease_release_failed")
        self.assertEqual(raised.exception.detail["reason"], "lease_authority_unavailable")

    def test_a_release_carries_the_evidence_the_authority_verifies(self):
        remote = RemoteLeaseStore(self.transport, "auth-m", expected_identity=self.identity,
                                  controller_id="ctl-m", sleep=NO_SLEEP)
        self.assertTrue(remote.accepts_terminal_evidence)
        args, attempt, job = Fixture.reserve_args(pool="pool-m", host="host-m", slot="slot-m",
                                                  binding_id="binding-m")
        lease = remote.reserve(attempt, job, **args).lease
        started = remote.begin(attempt, policy_revision=1, stop_generation=0,
                               evidence_digest=DIGEST, expected_reservation=lease,
                               activation_challenge=lease.activation_challenge,
                               activation_valid_until=lease.valid_until,
                               activation_evidence=Fixture.evidence_fields(lease)).lease
        digest = cmr._canonical_digest({"private": "record"})
        evidence = {"attempt_id": attempt, "job_id": job, "binding_id": "binding-m",
                    "terminal_digest": digest}
        released = remote.release(attempt, terminal_ref=digest, terminal_evidence=evidence)
        self.assertTrue(released.ok and released.released)
        self.assertEqual(started.state, LeaseState.STARTING)
        self.assertEqual(remote.get_lease(attempt).terminal_ref, digest)

    def test_g2a_recovery_cancel_tombstones_attempt_and_refuses_late_reserve(self) -> None:
        dispatch = self.build()
        remote = dispatch.receipt_authority.lease_store
        # 1. Confirming absence of an unreserved attempt writes a cancelled tombstone:
        att_absent = _att("attempt-g2a-absent")
        rel1 = remote.release(att_absent)
        self.assertFalse(rel1.ok)
        args1 = dict(provider="anthropic", pool_id="pool-m", host_id="host-m", slot_id="slot-m",
                     binding_id="bind-1", evidence_digest="a" * 64,
                     valid_until=int(time.time()) + 600, policy_revision=1, stop_generation=0,
                     producer_code="claude_native", producer_instance_id="0" * 64,
                     review_job_id=_job("review"))
        late1 = remote.reserve(
            att_absent, fixture_reserve_job_id({**args1, "attempt_id": att_absent}), **args1,
        )
        self.assertFalse(late1.ok)
        self.assertEqual(late1.hold.detail, "attempt_cancelled")
        # 2. Cancelling a reserved attempt also writes a cancelled tombstone:
        att_res = _att("attempt-g2a-reserved")
        args2 = dict(args1, binding_id="bind-2")
        job2 = fixture_reserve_job_id({**args2, "attempt_id": att_res})
        res2 = remote.reserve(att_res, job2, **args2)
        self.assertTrue(res2.ok)
        rel2 = remote.release(att_res)
        self.assertTrue(rel2.ok)
        late2 = remote.reserve(att_res, job2, **args2)
        self.assertFalse(late2.ok)
        self.assertEqual(late2.hold.detail, "attempt_cancelled")


class Cycle15AuthLeaseAuthorityTests(Fixture):
    def _remote(self, *, clock=time.time):
        transport = InProcessTransport(self.config, clock=clock)
        return RemoteLeaseStore(
            transport, self.authority_id, expected_identity=self.identity,
            controller_id=CONTROLLER, sleep=NO_SLEEP,
        )

    def _call_op(self, authority, op, op_id, args):
        return json.loads(authority.handle(self.req(op, args, op_id=op_id)))

    def test_cycle15_cached_and_recovered_reserve_enforce_current_fence(self):
        now = 1_700_000_000
        authority = ala.LeaseAuthorityServer(self.config, clock=lambda: now, **REAL_BOOT)
        self.enterContext(authority._incarnation_verified())
        args, attempt, job = self.reserve_args(now=now)
        reserve_args = dict(args, attempt_id=attempt, job_id=job)

        # 1. Cached reserve: reserve succeeds at (1, 0), fence advances to (2, 0),
        #    replay of the same op_id must be rejected with stale_fence.
        r1 = self._call_op(authority, "reserve", "op-c15-cached-0001", reserve_args)
        self.assertTrue(r1["ok"] and r1["result"]["ok"], r1)
        adv1 = self.local.advance_fence(
            expected_policy_revision=1, expected_stop_generation=0,
            policy_revision=2, stop_generation=0,
        )
        self.assertTrue(adv1.ok)
        r1_replay = self._call_op(authority, "reserve", "op-c15-cached-0001", reserve_args)
        self.assertTrue(r1_replay["ok"] and r1_replay["replayed"])
        self.assertFalse(r1_replay["result"]["ok"])
        self.assertEqual(r1_replay["result"]["hold"]["cause"], "stale_fence")
        self.assertEqual(r1_replay["result"]["hold"]["detail"], "fence_mismatch")

        # 2. Recovered reserve: reserve committed to store with pending ledger row
        #    at (2, 0), fence advances to (3, 0), replay recovers via _derive_outcome
        #    and must also enforce the current fence.
        args2, attempt2, job2 = self.reserve_args(
            attempt=_att("attempt-2"), job=_job("job-2"), pool="pool-2", host="host-2", slot="slot-2", now=now
        )
        args2["policy_revision"] = 2
        job2 = fixture_reserve_job_id({**args2, "attempt_id": attempt2})
        reserve_args2 = dict(args2, attempt_id=attempt2, job_id=job2)
        op2 = "op-c15-recovered-2"
        digest2 = hashlib.sha256(ala._dumps(["reserve", reserve_args2])).hexdigest()
        req2 = ala._ledger_projection("reserve", reserve_args2, ala._reserve_recorded_args(reserve_args2, reserve_args2), None).decode("ascii")
        authority._ledger.begin(op2, digest2, now, "reserve", attempt2, None, req2, None)
        res2 = authority._store.reserve(
            attempt2, job2, provider=args2["provider"], pool_id=args2["pool_id"],
            host_id=args2["host_id"], slot_id=args2["slot_id"],
            binding_id=args2["binding_id"], evidence_digest=args2["evidence_digest"],
            valid_until=args2["valid_until"], policy_revision=2, stop_generation=0,
            producer_code=args2["producer_code"],
            producer_instance_id=args2["producer_instance_id"],
            review_job_id=args2["review_job_id"],
            op_id=ala._op_key(op2),
        )
        self.assertTrue(res2.ok)
        adv2 = self.local.advance_fence(
            expected_policy_revision=2, expected_stop_generation=0,
            policy_revision=3, stop_generation=0,
        )
        self.assertTrue(adv2.ok)
        r2_replay = self._call_op(authority, "reserve", op2, reserve_args2)
        self.assertTrue(r2_replay["ok"] and r2_replay["replayed"])
        self.assertFalse(r2_replay["result"]["ok"])
        self.assertEqual(r2_replay["result"]["hold"]["cause"], "stale_fence")
        self.assertEqual(r2_replay["result"]["hold"]["detail"], "fence_mismatch")

    def test_cycle15_idempotent_release_validates_terminal_digest_binding(self):
        remote = self._remote()
        args, attempt, job = self.reserve_args()
        lease = remote.reserve(attempt, job, **args).lease
        remote.begin(
            attempt, policy_revision=1, stop_generation=0,
            evidence_digest=DIGEST, expected_reservation=lease,
            activation_challenge=lease.activation_challenge,
            activation_valid_until=lease.valid_until,
            activation_evidence=self.evidence_fields(lease),
        )
        digest1 = "11" * 32
        digest2 = "22" * 32
        ev_ok = {
            "attempt_id": attempt, "job_id": job,
            "binding_id": lease.binding_id, "terminal_digest": digest1,
        }
        rel1 = remote.release(attempt, terminal_ref=digest1, terminal_evidence=ev_ok)
        self.assertTrue(rel1.ok and rel1.released)

        # Idempotent release on the already-released row with matching IDs and
        # matching terminal_ref, but inconsistent terminal_digest in evidence.
        ev_bad = {
            "attempt_id": attempt, "job_id": job,
            "binding_id": lease.binding_id, "terminal_digest": digest2,
        }
        rel2 = remote.release(attempt, terminal_ref=digest1, terminal_evidence=ev_bad)
        self.assertFalse(rel2.ok)
        self.assertFalse(rel2.released)
        self.assertEqual(rel2.hold.cause, HoldCause.TERMINAL_UNVERIFIED)
        self.assertEqual(rel2.hold.detail, "terminal_binding_mismatch")

    def test_cycle15_store_mutations_stamp_op_digest_key_and_read_legacy(self):
        now = 1_700_000_000
        authority = ala.LeaseAuthorityServer(self.config, clock=lambda: now, **REAL_BOOT)
        self.enterContext(authority._incarnation_verified())
        args, attempt, job = self.reserve_args(now=now)
        op_res = "op-caller-secret-res-1"
        r_res = self._call_op(authority, "reserve", op_res, dict(args, attempt_id=attempt, job_id=job))
        self.assertTrue(r_res["ok"] and r_res["result"]["ok"])
        stamp_res = authority._store.get_op_id(attempt)
        self.assertEqual(stamp_res, ala._op_key(op_res))
        self.assertNotEqual(stamp_res, op_res)

        lease = ala.decode_lease(r_res["result"]["lease"])
        op_beg = "op-caller-secret-beg-2"
        r_beg = self._call_op(authority, "begin", op_beg, {
            "attempt_id": attempt,
            "policy_revision": 1,
            "stop_generation": 0,
            "evidence_digest": DIGEST,
            "expected_reservation": r_res["result"]["lease"],
            "activation_challenge": lease.activation_challenge,
            "activation_valid_until": lease.valid_until,
            "activation_evidence": ala.activation_wire(self.evidence_fields(lease)),
        })
        self.assertTrue(r_beg["ok"] and r_beg["result"]["launch_granted"])
        self.assertEqual(authority._store.get_op_id(attempt), ala._op_key(op_beg))

        op_rel = "op-caller-secret-rel-3"
        digest = "33" * 32
        r_rel = self._call_op(authority, "release", op_rel, {
            "attempt_id": attempt,
            "terminal_ref": digest,
            "terminal_evidence": {
                "attempt_id": attempt, "job_id": job,
                "binding_id": lease.binding_id, "terminal_digest": digest,
            },
        })
        self.assertTrue(r_rel["ok"] and r_rel["result"]["released"])
        self.assertEqual(authority._store.get_op_id(attempt), ala._op_key(op_rel))

        # Legacy raw op_id stamped in the lease database still recovers.
        args2, attempt2, job2 = self.reserve_args(
            attempt=_att("attempt-2"), job=_job("job-2"), pool="pool-2", host="host-2", slot="slot-2", now=now
        )
        job2 = fixture_reserve_job_id({**args2, "attempt_id": attempt2})
        raw_legacy_op = "op-legacy-raw-unhashed"
        req2 = dict(args2, attempt_id=attempt2, job_id=job2)
        digest2 = hashlib.sha256(ala._dumps(["reserve", req2])).hexdigest()
        proj2 = ala._ledger_projection("reserve", req2, ala._reserve_recorded_args(req2, req2), None).decode("ascii")
        authority._ledger.begin(raw_legacy_op, digest2, now, "reserve", attempt2, None, proj2, None)
        res2 = authority._store.reserve(
            attempt2, job2, provider=args2["provider"], pool_id=args2["pool_id"],
            host_id=args2["host_id"], slot_id=args2["slot_id"],
            binding_id=args2["binding_id"], evidence_digest=args2["evidence_digest"],
            valid_until=args2["valid_until"], policy_revision=1, stop_generation=0,
            producer_code=args2["producer_code"],
            producer_instance_id=args2["producer_instance_id"],
            review_job_id=args2["review_job_id"],
            op_id=raw_legacy_op,
        )
        self.assertTrue(res2.ok)
        r_leg = self._call_op(authority, "reserve", raw_legacy_op, req2)
        self.assertTrue(r_leg["ok"] and r_leg["replayed"] and r_leg["result"]["ok"])

    def test_cycle19b_remote_rejects_fake_starting_reserve_reply(self):
        remote = self._remote()
        args, attempt, job = self.reserve_args()
        reserved = remote.reserve(attempt, job, **args)
        self.assertTrue(reserved.ok)  # control: RESERVED succeeds
        begun = remote.begin(
            attempt, policy_revision=1, stop_generation=0,
            evidence_digest=DIGEST, expected_reservation=reserved.lease,
            activation_challenge=reserved.lease.activation_challenge,
            activation_valid_until=reserved.lease.valid_until,
            activation_evidence=self.evidence_fields(reserved.lease),
        )
        self.assertTrue(begun.launch_granted)
        fake_reply = {
            "ok": True, "created": False, "launch_granted": False,
            "lease": ala.encode_lease(begun.lease), "hold": None, "remaining_ms": 60000,
        }
        want = {k: v for k, v in args.items() if k not in ("producer_code", "producer_instance_id", "review_job_id")}
        want.update(attempt_id=attempt, job_id=job, evidence_digest=reserved.lease.evidence_digest)
        stored = {"producer_code": PRODUCER,
                  "instance_tag": ala.challenge_instance_tag(PRODUCER, INSTANCE)}
        sent_at = ala._suspend_clock_or_none()
        # control: the genuine RESERVED lease decodes as a success
        genuine = dict(fake_reply, lease=ala.encode_lease(reserved.lease))
        self.assertTrue(remote._dec_reserve(genuine, want, stored, sent_at).ok)
        with self.assertRaises(ala._Malformed):
            remote._dec_reserve(fake_reply, want, stored, sent_at)

    def test_cycle19b_fresh_reserve_deadline_crossed_during_ledger_sync(self):
        now = 1_700_000_000
        args, attempt, job = self.reserve_args(now=now)
        # Control: without clock jump during finish, reserve succeeds.
        ctrl_auth = ala.LeaseAuthorityServer(self.config, clock=lambda: now, **REAL_BOOT)
        self.enterContext(ctrl_auth._incarnation_verified())
        ctrl_args, ctrl_att, ctrl_job = self.reserve_args(
            attempt=_att("attempt-ctrl"),
            pool="pool-2", host="host-2", slot="slot-2", now=now,
        )
        ctrl_res = self._call_op(ctrl_auth, "reserve", "op-ctrl-sync-" + "a" * 16,
                                 dict(ctrl_args, attempt_id=ctrl_att, job_id=ctrl_job))
        self.assertTrue(ctrl_res["ok"] and ctrl_res["result"]["ok"])

        cur_now = [now]
        authority = ala.LeaseAuthorityServer(self.config, clock=lambda: cur_now[0], **REAL_BOOT)
        self.enterContext(authority._incarnation_verified())
        orig_finish = authority._ledger.finish

        def advance_on_finish(op_id, outcome):
            orig_finish(op_id, outcome)
            BOOT.offset += 200.0

        authority._ledger.finish = advance_on_finish
        res = self._call_op(authority, "reserve", "op-sync-cross-" + "b" * 16,
                            dict(args, attempt_id=attempt, job_id=job))
        self.assertTrue(res["ok"])
        self.assertFalse(res["result"]["ok"])
        self.assertEqual(res["result"]["hold"]["cause"], "expired")
        self.assertEqual(authority._store.get_lease(attempt).state, LeaseState.EXPIRED)

    def test_cycle19b_idempotent_release_with_terminal_ref_without_evidence_refused(self):
        remote = self._remote()
        args, attempt, job = self.reserve_args()
        lease = remote.reserve(attempt, job, **args).lease
        remote.begin(
            attempt, policy_revision=1, stop_generation=0,
            evidence_digest=DIGEST, expected_reservation=lease,
            activation_challenge=lease.activation_challenge,
            activation_valid_until=lease.valid_until,
            activation_evidence=self.evidence_fields(lease),
        )
        digest = "44" * 32
        ev_ok = {
            "attempt_id": attempt, "job_id": job,
            "binding_id": lease.binding_id, "terminal_digest": digest,
        }
        rel1 = remote.release(attempt, terminal_ref=digest, terminal_evidence=ev_ok)
        self.assertTrue(rel1.ok and rel1.released)
        # Control: idempotent release WITH complete terminal_evidence succeeds.
        rel_ctrl = remote.release(attempt, terminal_ref=digest, terminal_evidence=ev_ok)
        self.assertTrue(rel_ctrl.ok and not rel_ctrl.released)
        # Defect: idempotent release with matching terminal_ref but NO evidence is refused.
        rel_bad = remote.release(attempt, terminal_ref=digest)
        self.assertFalse(rel_bad.ok)
        self.assertFalse(rel_bad.released)
        self.assertEqual(rel_bad.hold.cause, HoldCause.TERMINAL_UNVERIFIED)

    def test_cycle19b_token_shaped_producer_code_refused_before_store(self):
        now = 1_700_000_000
        authority = ala.LeaseAuthorityServer(self.config, clock=lambda: now, **REAL_BOOT)
        self.enterContext(authority._incarnation_verified())
        args, attempt, job = self.reserve_args(now=now)
        # Control: enrolled producer_code succeeds.
        ctrl_args, ctrl_att, ctrl_job = self.reserve_args(
            attempt=_att("attempt-ctrl"),
            pool="pool-2", host="host-2", slot="slot-2", now=now,
        )
        ctrl = self._call_op(authority, "reserve", "op-prod-ctrl-" + "c" * 16,
                             dict(ctrl_args, attempt_id=ctrl_att, job_id=ctrl_job))
        self.assertTrue(ctrl["ok"] and ctrl["result"]["ok"])
        # Defect: token-shaped producer_code passes _ID_RE, must be refused before store.
        bad = self._call_op(authority, "reserve", "op-prod-bad-" + "d" * 16,
                            dict(args, attempt_id=attempt, job_id=job,
                                 producer_code="tok_private_secret_123"))
        self.assertFalse(bad["ok"])
        self.assertEqual(bad["code"], "bad_args")
        self.assertIsNone(authority._store.get_lease(attempt))

    def test_cycle20f_begin_grant_carries_remaining_ms(self):
        now = [1_700_000_000.25]
        authority = ala.LeaseAuthorityServer(self.config, clock=lambda: now[0], **REAL_BOOT)
        self.enterContext(authority._incarnation_verified())
        args, attempt, job = self.reserve_args(now=int(now[0]))
        res = self._call_op(authority, "reserve", "op-rem-res-" + "a" * 16,
                            dict(args, attempt_id=attempt, job_id=job))
        self.assertTrue(res["ok"] and res["result"]["ok"])
        lease = ala.decode_lease(res["result"]["lease"])
        BOOT.offset += 10.0  # 10s elapsed on the authority's lifetime clock, 110s of 120s remain
        beg = self._call_op(authority, "begin", "op-rem-beg-" + "b" * 16,
                            self.begin_args(lease))
        self.assertTrue(beg["ok"] and beg["result"]["launch_granted"])
        # 119.75 s lease minus 10 s offset, less the real milliseconds the test took
        self.assertTrue(109_000 < beg["result"]["remaining_ms"] <= 109_750, beg["result"])

    def test_cycle20f_k5_authority_refuses_arbitrary_identifiers_before_reservation(self):
        now = 1_700_000_000
        authority = ala.LeaseAuthorityServer(self.config, clock=lambda: now, **REAL_BOOT)
        self.enterContext(authority._incarnation_verified())
        args, attempt, job = self.reserve_args(now=now)
        secret = "sk_live_SECRET_PAYLOAD_12345"
        bad_reserve_cases = [
            ("attempt_id", dict(args, attempt_id=secret, job_id=job)),
            ("attempt_id_slug", dict(args, attempt_id="attempt-not-uuid", job_id=job)),
            ("job_id", dict(args, attempt_id=attempt, job_id=secret)),
            ("job_id_slug", dict(args, attempt_id=attempt, job_id="job-not-sha256")),
            ("provider", dict(args, attempt_id=attempt, job_id=job, provider=secret)),
            ("provider_unknown", dict(args, attempt_id=attempt, job_id=job, provider="evil-ai")),
            ("binding_id", dict(args, attempt_id=attempt, job_id=job, binding_id=secret)),
            ("binding_id_colon", dict(args, attempt_id=attempt, job_id=job, binding_id="b:secret")),
            ("pool_id", dict(args, attempt_id=attempt, job_id=job, pool_id=secret)),
            ("host_id", dict(args, attempt_id=attempt, job_id=job, host_id=secret)),
            ("slot_id", dict(args, attempt_id=attempt, job_id=job, slot_id=secret)),
        ]
        for idx, (label, bad_args) in enumerate(bad_reserve_cases):
            with self.subTest(case=label):
                reply = self._call_op(authority, "reserve", f"op-k5-bad-{idx:02d}-" + "a" * 16, bad_args)
                self.assertFalse(reply["ok"])
                self.assertEqual(reply["code"], "bad_args")
                self.assertNotIn(secret, json.dumps(reply))
        with sqlite3.connect(self.local._path) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM leases").fetchone()[0], 0)
        # Also verify release expect_job_id / expect_binding_id / get_lease reject arbitrary text
        for idx, (op, bad_args) in enumerate((
            ("get_lease", {"attempt_id": secret}),
            ("expire_if_due", {"attempt_id": secret, "observed_at": now}),
            ("release", {"attempt_id": attempt, "expect_job_id": secret}),
            ("release", {"attempt_id": attempt, "expect_binding_id": secret}),
        )):
            with self.subTest(op=op, idx=idx):
                if op == "get_lease":
                    raw = json.dumps({
                        "v": ala.PROTOCOL_VERSION, "op": op, "args": bad_args,
                        "authority_id": self.authority_id, "db_identity": list(self.identity),
                        "controller_id": CONTROLLER,
                    }).encode()
                    reply = json.loads(ala.serve_one(raw, self.config, clock=lambda: now, **REAL_BOOT))
                else:
                    reply = self._call_op(authority, op, f"op-k5-rel-{idx:02d}-" + "b" * 16, bad_args)
                self.assertFalse(reply["ok"])
                self.assertEqual(reply["code"], "bad_args")
                self.assertNotIn(secret, json.dumps(reply))

    def test_cycle21j_k5_enrolled_config_and_minted_ids(self):
        now = 1_700_000_000
        authority = ala.LeaseAuthorityServer(self.config, clock=lambda: now, **REAL_BOOT)
        self.enterContext(authority._incarnation_verified())
        args, attempt, job = self.reserve_args(now=now)
        # 1. Unknown config ids (even slug-shaped / secret-shaped) are refused with fixed bad_args.
        for field, bad_val in (
            ("pool_id", "secret-slug-pool"),
            ("host_id", "secret-slug-host"),
            ("slot_id", "secret-slug-slot"),
            ("binding_id", "secret-slug-binding"),
        ):
            bad_args = dict(args, attempt_id=attempt, **{field: bad_val})
            bad_args["job_id"] = fixture_reserve_job_id(bad_args)
            res = self._call_op(authority, "reserve", f"op-k5-cfg-{field}-" + "a" * 16, bad_args)
            self.assertFalse(res["ok"])
            self.assertEqual(res["code"], "bad_args")
            self.assertNotIn(bad_val, json.dumps(res))
            self.assertIsNone(authority._store.get_lease(attempt))

        # 2. Caller-asserted job_id that does not match authority recomputation is refused.
        bad_job_args = dict(args, attempt_id=attempt, job_id=_job("caller-asserted"))
        res_job = self._call_op(authority, "reserve", "op-k5-job-" + "a" * 16, bad_job_args)
        self.assertFalse(res_job["ok"])
        self.assertEqual(res_job["code"], "bad_args")
        self.assertIsNone(authority._store.get_lease(attempt))

        # 3. Valid enrolled reserve succeeds, and replay with a different op_id is rejected.
        good_res = self._call_op(authority, "reserve", "op-k5-good-" + "a" * 16,
                                 dict(args, attempt_id=attempt, job_id=job))
        self.assertTrue(good_res["ok"] and good_res["result"]["ok"])
        replay_res = self._call_op(authority, "reserve", "op-k5-replay-" + "b" * 16,
                                   dict(args, attempt_id=attempt, job_id=job))
        self.assertTrue(replay_res["ok"])
        self.assertFalse(replay_res["result"]["ok"])
        self.assertEqual(replay_res["result"]["hold"]["detail"], "attempt_id_replay")

        # 4. Non-reserve expire_if_due on unknown attempt_id writes nothing to store.
        unknown_att = _att("unknown-k5")
        exp_res = self._call_op(authority, "expire_if_due", "op-k5-exp-" + "c" * 16,
                                {"attempt_id": unknown_att, "observed_at": now})
        self.assertTrue(exp_res["ok"])
        self.assertIsNone(exp_res["result"]["lease"])
        self.assertIsNone(authority._store.get_lease(unknown_att))

    def test_cycle21j_k5_dataflow_completeness(self):
        """Superseded by the typed boundary (cycle 22): every store write and every
        reply goes through one sink per table/reply that accepts only qualified typed
        values. The structural checks live in test_cycle22_authority; this keeps the
        enrolment-order requirements of the authority's request path."""
        import ast
        from . import auth_run_lease as arl
        from .test_cycle22_authority import (
            AUTH_SRC, LEASE_SRC, lease_boundary_violations, reply_boundary_violations)

        self.assertFalse(hasattr(ala, "_ID_RE"))
        self.assertFalse(hasattr(arl, "_ID_RE"))
        self.assertEqual(lease_boundary_violations(LEASE_SRC), [])
        self.assertEqual(reply_boundary_violations(AUTH_SRC), [])

        def _method(tree, cls_name, fn_name):
            for node in ast.walk(tree):
                if isinstance(node, ast.ClassDef) and node.name == cls_name:
                    for item in node.body:
                        if isinstance(item, ast.FunctionDef) and item.name == fn_name:
                            return item
            raise AssertionError(f"Missing {cls_name}.{fn_name}")

        def _enrolment_errors(a_src: str) -> list[str]:
            tree = ast.parse(a_src)
            errors = []
            # handle and _mutate qualify enrolment after the schema checks and before
            # any execution
            for fn_name in ("_dispatch", "_mutate"):
                seg = ast.get_source_segment(a_src, _method(tree, "LeaseAuthorityServer", fn_name)) or ""
                if "_qualify_enrolled(" not in seg:
                    errors.append(f"{fn_name}: missing _qualify_enrolled")
                    continue
                if seg.index("_qualify_enrolled(") < seg.index("_validate_nested("):
                    errors.append(f"{fn_name}: _qualify_enrolled before _validate_nested")
                if seg.index("_qualify_enrolled(") > seg.index("_execute("):
                    errors.append(f"{fn_name}: _qualify_enrolled after _execute")
            qe = ast.get_source_segment(
                a_src, _method(tree, "LeaseAuthorityServer", "_qualify_enrolled")) or ""
            for expected in ("qualify_pool_id", "qualify_host_id", "qualify_slot_id",
                             "qualify_binding_id", "compute_job_id"):
                if expected not in qe:
                    errors.append(f"_qualify_enrolled: missing {expected}")
            return errors

        self.assertEqual(_enrolment_errors(AUTH_SRC), [])
        self.assertNotEqual(_enrolment_errors(
            AUTH_SRC.replace("self._qualify_enrolled(op, args)", "pass", 1)), [])


def setUpModule():
    from tools.swarmharness.test_scheduler_fixture import SchedulerFixture
    global _scheduler_fixture
    _scheduler_fixture = SchedulerFixture()


def tearDownModule():
    _scheduler_fixture.close()


if __name__ == "__main__":
    unittest.main()
