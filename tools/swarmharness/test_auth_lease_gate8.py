"""Gate 8, lease authority side: items 4, 7, 8, 10, 11 and 15.

Every test here names the realistic failure it guards and fails on the tree before
this round (recorded in REPORT.md). Invented identifiers only.
"""

import ast
import dataclasses
import inspect
import json
import os
import sqlite3
import time
import unittest
from unittest import mock

from . import auth_lease_authority as ala
from . import auth_lease_enroll as enroll
from . import auth_run_lease as arl
from . import review_invocation as invocation
from . import test_auth_lease_authority as tala
from .auth_run_admission import AdmissionController
from .auth_run_lease import HoldCause, LeaseState, LeaseStore, StartRefused
from .test_id_fixtures import fixture_binding, fixture_reserve_job_id

_att, _job = tala._att, tala._job
DIGEST, INSTANCE, PRODUCER = tala.DIGEST, tala.INSTANCE, tala.PRODUCER
# a caller-chosen 64-hex value that must never be persisted or echoed (item 11)
SECRET_EVIDENCE = "5e" * 32
SECRET_INSTANCE = "a7" * 32


class _SlowReads:
    """Each lease or fence read taken while ``on`` advances the store clock by
    ``step`` seconds: a read that stalls (I/O, a lock wait, a paused process)."""

    def __init__(self, clock, step):
        self.clock, self.step, self.on = clock, step, False
        real_meta, real_lease = LeaseStore._read_meta, LeaseStore._lease_at
        slow = self

        def read_meta(store, conn):
            out = real_meta(store, conn)
            if slow.on:
                slow.clock[0] += slow.step
            return out

        def lease_at(store, conn, key):
            out = real_lease(store, conn, key)
            if slow.on:
                slow.clock[0] += slow.step
            return out

        self.patches = (mock.patch.object(LeaseStore, "_read_meta", read_meta),
                        mock.patch.object(LeaseStore, "_lease_at", lease_at))

    def __enter__(self):
        for patch in self.patches:
            patch.start()
        return self

    def __exit__(self, *exc):
        for patch in self.patches:
            patch.stop()


def _boottime_jump(seconds):
    """Simulate a host suspend of ``seconds``: CLOCK_MONOTONIC stands still (it
    excludes suspend), CLOCK_BOOTTIME advances by the suspended span."""
    real = time.clock_gettime
    boot = getattr(time, "CLOCK_BOOTTIME", None)

    def clock_gettime(clock_id):
        value = real(clock_id)
        return value + seconds if boot is not None and clock_id == boot else value
    return mock.patch.object(time, "clock_gettime", clock_gettime)


class ReplyLifetimeItem4(tala.Fixture):
    """Item 4 (B3): every reserve reply path samples the authority clock AFTER its
    final lease and fence reads, and the client enforces the reply lifetime."""

    def _reserve_raw(self, now, op_id):
        args, attempt, job = self.reserve_args(now=now)
        return self.req("reserve", dict(args, attempt_id=attempt, job_id=job), op_id), args

    def test_fresh_reply_whose_final_read_crosses_the_deadline_is_not_a_success(self):
        clock = [float(int(time.time()))]
        raw, args = self._reserve_raw(int(clock[0]), "op-g8-fresh-" + "a" * 12)
        slow = _SlowReads(clock, 70.0)
        real_finish = ala._Ledger.finish

        def finish(ledger, op_id, outcome):
            real_finish(ledger, op_id, outcome)
            slow.on = True               # every read after the ledger write stalls

        with slow, mock.patch.object(ala._Ledger, "finish", finish):
            reply = json.loads(serve_one_clocked(raw, self.config, clock))
        self.assertTrue(reply["ok"], reply)
        self.assertFalse(reply["result"]["ok"], reply["result"])
        self.assertEqual(reply["result"]["hold"],
                         {"cause": "expired", "detail": "deadline_crossed_before_ack"})
        self.assertIsNone(reply["result"]["remaining_ms"])
        self.assertEqual(self.local.get_lease(_att("attempt")).state, LeaseState.EXPIRED)

    def test_a_cached_success_is_true_at_its_final_read(self):
        # Each read of the replay's revalidation stalls 50 s on a 120 s reservation.
        # A success may be claimed only if the deadline was still ahead when the LAST
        # read returned, with a lifetime no longer than what was left then.
        clock = [float(int(time.time()))]
        raw, args = self._reserve_raw(int(clock[0]), "op-g8-cached-" + "b" * 12)
        first = json.loads(serve_one_clocked(raw, self.config, clock))
        self.assertTrue(first["result"]["ok"], first)
        slow = _SlowReads(clock, 50.0)
        real_replay = ala.LeaseAuthorityServer._replay_result

        def replay_result(server, op, result):
            slow.on = True               # the revalidation's own reads stall
            return real_replay(server, op, result)

        with slow, mock.patch.object(ala.LeaseAuthorityServer, "_replay_result", replay_result):
            replay = json.loads(serve_one_clocked(raw, self.config, clock))
        self.assertTrue(replay["ok"] and replay["replayed"], replay)
        if replay["result"]["ok"]:
            self.assertLess(clock[0], args["valid_until"], "success claimed past the deadline")
            self.assertLessEqual(replay["result"]["remaining_ms"],
                                 (args["valid_until"] - clock[0]) * 1000)
        else:
            self.assertEqual(replay["result"]["hold"]["cause"], "expired")

    def test_store_acknowledgement_samples_the_clock_after_its_reads(self):
        clock = [1000.0]
        store = LeaseStore(self.store_path, clock=lambda: clock[0])
        attempt = store.mint_attempt()
        fields = dict(provider="openai", pool_id="pool-1", host_id="host-1", slot_id="slot-1",
                      binding_id="binding-1", evidence_digest=DIGEST, valid_until=1120,
                      policy_revision=1, stop_generation=0, producer_code=PRODUCER,
                      producer_instance_id=INSTANCE, review_job_id=_job("review"))
        job = fixture_reserve_job_id({**fields, "attempt_id": attempt})
        slow = _SlowReads(clock, 70.0)
        real_sink = arl._sink_minted

        def sink(conn, change):
            out = real_sink(conn, change)
            if type(change) is arl._MintConsumption:
                slow.on = True           # reads after the reservation's insert stall
            return out

        with slow, mock.patch.object(arl, "_sink_minted", sink):
            receipt = store.reserve(attempt, job, **fields)
        self.assertFalse(receipt.ok, receipt)
        self.assertEqual((receipt.hold.cause, receipt.hold.detail),
                         (HoldCause.EXPIRED, "deadline_crossed_before_ack"))

    def test_the_client_refuses_a_reserve_reply_that_outlived_its_lifetime(self):
        inner = tala.InProcessTransport(self.config)

        class Slow:
            requests = []

            def exchange(self, request):
                reply = inner.exchange(request)
                time.sleep(2.6)          # the reply travels slower than its lifetime
                return reply

        remote = self.remote(Slow())
        now = int(time.time())
        args, attempt, job = self.reserve_args(now=now)
        args["valid_until"] = now + 3
        job = fixture_reserve_job_id({**args, "attempt_id": attempt})
        receipt = remote.reserve(attempt, job, **args)
        self.assertFalse(receipt.ok, receipt)
        self.assertEqual((receipt.hold.cause, receipt.hold.detail),
                         (HoldCause.EXPIRED, "deadline_crossed_before_ack"))

    def test_the_client_refuses_a_begin_grant_that_outlived_its_lifetime(self):
        lease = self.reserve(self.remote(tala.InProcessTransport(self.config)))
        inner = tala.InProcessTransport(self.config)

        class Slow:
            def exchange(self, request):
                reply = inner.exchange(request)
                time.sleep(2.1)
                return reply

        remote = self.remote(Slow())
        # an activation deadline 1.5 s out: the grant is issued with < 1.5 s left
        receipt = remote.begin(
            lease.attempt_id, policy_revision=1, stop_generation=0, evidence_digest=DIGEST,
            expected_reservation=lease, activation_challenge=lease.activation_challenge,
            activation_valid_until=int(time.time()) + 2,
            activation_evidence=self.evidence(lease, valid_until=lease.valid_until))
        self.assertFalse(receipt.launch_granted, receipt)
        self.assertIsNone(receipt.launch_token)

    def test_a_success_reply_without_a_lifetime_cannot_be_built(self):
        lease = self.reserve(self.remote(tala.InProcessTransport(self.config)))
        ala._Reply("reserve", {"ok": True, "created": True, "launch_granted": False,
                               "lease": ala.encode_lease(lease), "hold": None,
                               "remaining_ms": 5000})          # control: well formed
        with self.assertRaises(ValueError):
            ala._Reply("reserve", {"ok": True, "created": True, "launch_granted": False,
                                   "lease": ala.encode_lease(lease), "hold": None,
                                   "remaining_ms": None})
        with self.assertRaises(ValueError):
            ala._Reply("reserve", {"ok": False, "created": False, "launch_granted": False,
                                   "lease": None, "hold": {"cause": "conflict",
                                                           "detail": "resource_in_use"},
                                   "remaining_ms": 5})


_CLOCK_START = {}


def serve_one_clocked(raw, config, clock):
    """Serve with ``clock`` as the wall clock; the lifetime (boot) clock follows the
    same elapsed time on the host's real boot clock, so a stall is a stall on both."""
    start = _CLOCK_START.setdefault(id(clock), clock[0])
    return ala.serve_one(raw, config, clock=lambda: clock[0],
                         boot_clock=lambda: arl.suspend_inclusive_seconds() + (clock[0] - start),
                         boot_id=arl.read_boot_id)


class IncarnationItem7(tala.Fixture):
    """Item 7 (B4): EVERY op, reads included, passes the incarnation check."""

    def _restore_with_other_token(self):
        # an in-place restore of a copy from another incarnation: same inode,
        # different header token
        with sqlite3.connect(self.store_path) as db:
            db.execute("PRAGMA application_id = 12345")
            db.execute("PRAGMA user_version = 67891")

    def test_reads_refuse_a_store_restored_in_place_with_another_token(self):
        lease = self.reserve(self.remote(tala.InProcessTransport(self.config)))
        self._restore_with_other_token()
        for op, args in (("identity", {}), ("get_metadata", {}),
                         ("get_lease", {"attempt_id": lease.attempt_id})):
            with self.subTest(op=op):
                reply = self.run_server(self.req(op, args))
                self.assertEqual((reply["ok"], reply.get("code")), (False, "ledger_mismatch"),
                                 reply)
        remote = self.remote(tala.InProcessTransport(self.config))
        with self.assertRaises(ala.LeaseAuthorityUnavailable):
            remote.verify_authority()
        with self.assertRaises(ala.LeaseAuthorityUnavailable):
            remote.get_lease(lease.attempt_id)

    def test_a_new_authority_is_initialized_explicitly_never_by_serving(self):
        fresh = os.path.join(self.home, "fresh")
        os.mkdir(fresh, 0o700)
        path = os.path.join(fresh, "leases.sqlite")
        LeaseStore(path).initialize(1, 0)
        os.chmod(path, 0o600)
        config = dataclasses.replace(self.config, store_path=path)
        st = os.stat(path)
        for op, args, op_id in (("identity", {}, None), ("mint_attempt", {}, "op-g8-init-" + "c" * 12)):
            with self.subTest(op=op):
                reply = json.loads(ala.serve_one(
                    self.req(op, args, op_id, db_identity=[st.st_dev, st.st_ino]), config))
                self.assertEqual(reply.get("code"), "authority_uninitialized", reply)
        self.assertFalse(os.path.exists(path + ".ops.sqlite3"))
        ala.initialize_authority(config)
        ala.initialize_authority(config)          # idempotent
        reply = json.loads(ala.serve_one(self.req("identity", {}, None,
                                                  db_identity=[st.st_dev, st.st_ino]), config))
        self.assertTrue(reply["ok"], reply)

    def test_the_store_is_unreachable_outside_the_verified_entry(self):
        server = ala.LeaseAuthorityServer(self.config)
        with self.assertRaises(ala._UnverifiedStoreAccess):
            server._store.get_metadata()
        # the reviewed bypass at run time: identity served without the entry
        with self.assertRaises(ala._UnverifiedStoreAccess):
            server._execute("identity", {})
        with self.assertRaises(ala._UnverifiedStoreAccess):
            server._execute("get_lease", {"attempt_id": _att("attempt")})
        with server._incarnation_verified():
            self.assertEqual(server._store.get_metadata().policy_revision, 1)

    def test_only_the_entry_functions_name_the_raw_store(self):
        self.assertEqual(_raw_store_users(inspect.getsource(ala)), set())
        # negative controls: realistic bypasses, including the reviewed one
        src = inspect.getsource(ala)
        read_bypass = src.replace(
            '        if op == "get_lease":\n            return _reply_lease(op, s.get_lease(a["attempt_id"]))',
            '        if op == "get_lease":\n            return _reply_lease(op, self.__raw_store.get_lease(a["attempt_id"]))', 1)
        self.assertNotEqual(read_bypass, src)
        self.assertEqual(_raw_store_users(read_bypass), {"_execute"})
        handle_bypass = src.replace(
            "            with self._incarnation_verified():\n                return self._dispatch(echo, req, spec, op_id)",
            "            if True:\n                self._verified_depth += 1\n"
            "                return self._dispatch(echo, req, spec, op_id)", 1)
        self.assertNotEqual(handle_bypass, src)
        self.assertIn("handle: raises the verified depth itself", _entry_errors(handle_bypass))
        self.assertIn("handle: _dispatch outside the verified entry", _entry_errors(handle_bypass))
        self.assertEqual(_entry_errors(src), [])


_RAW_ALLOWED = {"__init__", "_store", "_verify_incarnation", "_enroll", "_write_token"}


def _raw_store_users(src):
    """Functions of LeaseAuthorityServer that name the raw store, outside the entry."""
    tree = ast.parse(src)
    users = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef) and node.name == "LeaseAuthorityServer":
            for fn in node.body:
                if isinstance(fn, ast.FunctionDef) and "__raw_store" in ast.unparse(fn):
                    users.add(fn.name)
    return users - _RAW_ALLOWED


def _entry_errors(src):
    """Only ``_incarnation_verified`` raises the verified depth, and ``handle``
    reaches ``_dispatch`` only inside it."""
    tree = ast.parse(src)
    errors = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef) and node.name == "LeaseAuthorityServer":
            for fn in node.body:
                if not isinstance(fn, ast.FunctionDef):
                    continue
                for sub in ast.walk(fn):
                    if (isinstance(sub, ast.AugAssign) and isinstance(sub.target, ast.Attribute)
                            and sub.target.attr == "_verified_depth"
                            and isinstance(sub.op, ast.Add)
                            and fn.name != "_incarnation_verified"):
                        errors.append(f"{fn.name}: raises the verified depth itself")
                if fn.name == "handle":
                    for sub in ast.walk(fn):
                        if (isinstance(sub, ast.Call) and isinstance(sub.func, ast.Attribute)
                                and sub.func.attr == "_dispatch"):
                            inside = any(
                                isinstance(w, ast.With) and any(
                                    "_incarnation_verified" in ast.unparse(i.context_expr)
                                    for i in w.items) and sub in list(ast.walk(w))
                                for w in ast.walk(fn))
                            if not inside:
                                errors.append("handle: _dispatch outside the verified entry")
    return errors


class SuspendClockItem8(tala.Fixture):
    """Item 8 (B4): one suspend-inclusive clock for the client and the barrier."""

    @unittest.skipUnless(hasattr(time, "CLOCK_BOOTTIME"), "Linux CLOCK_BOOTTIME")
    def test_the_helper_is_the_boot_clock(self):
        before = time.clock_gettime(time.CLOCK_BOOTTIME)
        value = arl.suspend_inclusive_seconds()
        after = time.clock_gettime(time.CLOCK_BOOTTIME)
        self.assertTrue(before <= value <= after)
        with _boottime_jump(500.0):
            self.assertGreaterEqual(arl.suspend_inclusive_seconds(), before + 500.0)

    def test_the_helper_fails_closed_without_a_suspend_inclusive_clock(self):
        with mock.patch.object(time, "CLOCK_BOOTTIME", None, create=True), \
                mock.patch("sys.platform", "sunos5"):
            with self.assertRaises(OSError):
                arl.suspend_inclusive_seconds()

    @unittest.skipUnless(hasattr(time, "CLOCK_BOOTTIME"), "Linux CLOCK_BOOTTIME")
    def test_the_client_guard_counts_suspended_time(self):
        remote = self.remote(tala.InProcessTransport(self.config))
        lease = self.reserve(remote)
        receipt = self.begin(remote, lease)
        self.assertTrue(receipt.launch_granted)
        with _boottime_jump(3600.0):            # the controller slept past the deadline
            with self.assertRaises(StartRefused):
                with remote.guard_start(receipt.lease):
                    pass

    @unittest.skipUnless(hasattr(time, "CLOCK_BOOTTIME"), "Linux CLOCK_BOOTTIME")
    def test_the_controller_grant_clock_counts_suspended_time(self):
        start = invocation._read_monotonic()
        with _boottime_jump(3600.0):
            self.assertGreaterEqual(invocation._read_monotonic() - start, 3600.0)

    def test_the_barrier_embeds_the_helper_and_rechecks_at_execution(self):
        barrier = invocation._BARRIER
        self.assertTrue(barrier.startswith(arl.SUSPEND_CLOCK_SOURCE))
        self.assertNotIn("time.monotonic", barrier)
        lines = [line for line in barrier.splitlines() if line.strip()]
        execve = next(i for i, line in enumerate(lines) if "os.execve(" in line)
        self.assertIn("grant_lifetime_left(", lines[execve - 1])
        self.assertIn("os._exit(125)", lines[execve - 1])

    @unittest.skipUnless(hasattr(time, "CLOCK_BOOTTIME"), "Linux CLOCK_BOOTTIME")
    def test_the_barrier_refuses_a_grant_received_before_a_suspend(self):
        import subprocess
        import sys
        # the receipt time on the boot clock, 40 s ago: a 30 s grant has lapsed
        receipt_ms = int((arl.suspend_inclusive_seconds() - 40.0) * 1000)
        for receipt, expected in ((receipt_ms, 125), (receipt_ms + 40_000, 0)):
            grant = f"PG{int(time.time()) + 60:012d}:{30000:012d}:{receipt:016d}".encode()
            r_grant, w_grant = os.pipe()
            os.write(w_grant, grant)
            os.close(w_grant)
            env_fd = os.memfd_create("ygg-test-barrier-env", os.MFD_CLOEXEC)
            os.write(env_fd, json.dumps({"PATH": "/usr/bin:/bin"}).encode())
            os.lseek(env_fd, 0, os.SEEK_SET)
            exec_fd = os.open("/bin/true", os.O_RDONLY)
            try:
                proc = subprocess.Popen(
                    [sys.executable, "-I", "-c", invocation._BARRIER, str(r_grant), str(env_fd),
                     str(exec_fd), "PG", "/bin/true"], pass_fds=(r_grant, env_fd, exec_fd))
            finally:
                os.close(r_grant)
                os.close(env_fd)
                os.close(exec_fd)
            with self.subTest(expected=expected):
                self.assertEqual(proc.wait(timeout=10), expected)


class AuthorityTimeExpiryItem10(tala.Fixture):
    """Item 10 (B4): only the authority's clock expires a reservation."""

    def test_a_fast_controller_clock_never_expires_at_the_authority(self):
        lease = self.reserve(self.remote(tala.InProcessTransport(self.config)))
        far = lease.valid_until + 100_000
        reply = self.run_server(self.req("expire_if_due",
                                         {"attempt_id": lease.attempt_id, "observed_at": far},
                                         "op-g8-expire-" + "d" * 12))
        self.assertTrue(reply["ok"], reply)
        self.assertEqual(reply["result"]["lease"]["state"], "reserved")
        self.assertEqual(self.local.get_lease(lease.attempt_id).state, LeaseState.RESERVED)

    def test_admission_with_a_fast_clock_holds_but_leaves_the_reservation(self):
        remote = self.remote(tala.InProcessTransport(self.config))
        now = int(time.time())
        request = tala._packet(now)
        canon = AdmissionController(remote).canonical_job_id(
            _att("attempt"), request, review_job_id=_job("review"), producer_code=PRODUCER,
            producer_instance_id=INSTANCE)
        reserved = AdmissionController(remote).reserve(
            _att("attempt"), canon, request, review_job_id=_job("review"),
            binding=fixture_binding(_att("attempt"), canon, _job("review")),
            producer_code=PRODUCER, producer_instance_id=INSTANCE)
        self.assertTrue(reserved.reservation.ok, reserved.decision)
        fast = AdmissionController(remote, clock=lambda: now + 10_000)
        held = fast.begin(_att("attempt"), canon, request)
        self.assertFalse(held.launch_granted)
        self.assertEqual(self.local.get_lease(_att("attempt")).state, LeaseState.RESERVED)

    def test_the_store_takes_only_its_own_observations(self):
        clock = [1000.0]
        store = LeaseStore(self.store_path, clock=lambda: clock[0])
        other = LeaseStore(self.store_path, clock=lambda: 10.0 ** 9)
        attempt = store.mint_attempt()
        fields = dict(provider="openai", pool_id="pool-1", host_id="host-1", slot_id="slot-1",
                      binding_id="binding-1", evidence_digest=DIGEST, valid_until=1100,
                      policy_revision=1, stop_generation=0, producer_code=PRODUCER,
                      producer_instance_id=INSTANCE, review_job_id=_job("review"))
        job = fixture_reserve_job_id({**fields, "attempt_id": attempt})
        self.assertTrue(store.reserve(attempt, job, **fields).ok)
        with self.assertRaises(TypeError):
            store.expire_if_due(attempt, observed_at=10 ** 9)          # caller time
        with self.assertRaises(TypeError):
            store.expire_if_due(attempt, observation=other.observe())   # another issuer
        with self.assertRaises(TypeError):
            store.expire_if_due(attempt, observation=arl.AuthorityObservation(
                10.0 ** 9, object()))                                   # a forged one
        self.assertEqual(store.get_lease(attempt).state, LeaseState.RESERVED)
        clock[0] = 1200.0
        seen = store.observe()                   # the store itself saw the deadline pass
        clock[0] = 900.0                         # ... then its clock stepped backwards
        self.assertEqual(store.expire_if_due(attempt, observation=seen).state,
                         LeaseState.EXPIRED)


class AuthorityDerivedValuesItem11(tala.Fixture):
    """Item 11 (B5): the lease persists and echoes only authority-derived values."""

    def test_caller_hex_is_never_persisted_or_echoed(self):
        transport = tala.InProcessTransport(self.config)
        remote = self.remote(transport)
        now = int(time.time())
        args, attempt, _job_id = self.reserve_args(now=now)
        args.update(evidence_digest=SECRET_EVIDENCE, producer_instance_id=SECRET_INSTANCE)
        job = fixture_reserve_job_id({**args, "attempt_id": attempt})
        raw = self.req("reserve", dict(args, attempt_id=attempt, job_id=job),
                       "op-g8-derive-" + "e" * 12)
        reply = ala.serve_one(raw, self.config)
        decoded = json.loads(reply)
        self.assertTrue(decoded["result"]["ok"], decoded)
        lease = remote.get_lease(attempt)
        self.assertEqual(lease.evidence_digest,
                         arl.lease_evidence_digest(SECRET_EVIDENCE, attempt, job))
        code, tag, _nonce = lease.activation_challenge.split(":")
        self.assertEqual(tag, arl.challenge_instance_tag(code, SECRET_INSTANCE))
        for secret in (SECRET_EVIDENCE, SECRET_INSTANCE):
            with self.subTest(secret=secret):
                self.assertNotIn(secret, reply.decode())
                for path in (self.store_path, self.store_path + ".ops.sqlite3"):
                    with open(path, "rb") as handle:
                        self.assertNotIn(secret.encode(), handle.read())

    def test_the_sealed_instance_is_bound_by_the_tag(self):
        remote = self.remote(tala.InProcessTransport(self.config))
        lease = self.reserve(remote)
        self.assertNotIn(INSTANCE, lease.activation_challenge)
        # the evidence names another instance: refused before anything commits
        refused = self.begin(remote, lease, evidence=self.evidence(
            lease, producer_instance_id="9" * 64))
        self.assertFalse(refused.launch_granted)
        self.assertEqual(refused.hold.detail, "activation_evidence_mismatch")
        self.assertTrue(self.begin(remote, lease).launch_granted)

    def test_a_deadline_beyond_the_authority_bound_is_refused(self):
        remote = self.remote(tala.InProcessTransport(self.config))
        now = int(time.time())
        args, attempt, _job_id = self.reserve_args(now=now)
        args["valid_until"] = now + arl.MAX_RESERVATION_S + 600
        job = fixture_reserve_job_id({**args, "attempt_id": attempt})
        refused = remote.reserve(attempt, job, **args)
        self.assertFalse(refused.ok)
        self.assertEqual(refused.hold.detail, "valid_until_out_of_bounds")
        self.assertIsNone(self.local.get_lease(attempt))


class EnrollmentUpgradeItem15(tala.Fixture):
    """Item 15 (N1): a config without bindings is reported at startup, and the
    verified upgrade enrols the bindings of the leases the store still holds."""

    def _legacy_config(self):
        with open(self.config_path) as handle:
            data = json.load(handle)
        data.pop("bindings")
        self._write_private(self.config_path, data)
        return ala.load_authority_config(self.config_path)

    def test_a_starting_lease_is_settled_after_the_verified_upgrade(self):
        remote = self.remote(tala.InProcessTransport(self.config))
        lease = self.granted(remote)
        legacy = self._legacy_config()
        self.assertIsNone(legacy.bindings)
        reply = json.loads(ala.serve_one(self.req("identity", {}), legacy))
        self.assertEqual(reply.get("code"), "authority_unenrolled", reply)
        report = ala.startup_report(legacy)
        self.assertEqual((report["ok"], report["problem"], report["live_leases"]),
                         (False, "authority_unenrolled", 1))
        self.assertEqual(enroll.enroll_bindings(self.config_path), ("binding-1",))
        upgraded = ala.load_authority_config(self.config_path)
        self.assertEqual(upgraded.bindings, ("binding-1",))
        self.assertTrue(ala.startup_report(upgraded)["ok"])
        settle = self.remote(tala.InProcessTransport(upgraded))
        settle._grants = remote._grants
        digest = tala.cmr._canonical_digest({"private": "record"})
        evidence = {"attempt_id": lease.attempt_id, "job_id": lease.job_id,
                    "binding_id": "binding-1", "terminal_digest": digest}
        released = settle.release(lease.attempt_id, terminal_ref=digest, terminal_evidence=evidence)
        self.assertTrue(released.ok and released.released, released)

    def test_the_upgrade_refuses_a_live_lease_on_a_route_it_does_not_own(self):
        lease = self.reserve(self.remote(tala.InProcessTransport(self.config)))
        self.set_routes([("pool-2", "host-2", "slot-2")])   # the lease's route is gone
        self._legacy_config()
        with self.assertRaises(ValueError) as refused:
            enroll.enroll_bindings(self.config_path)
        self.assertEqual(str(refused.exception), "enrollment_lease_route_not_owned")
        self.assertNotIn("bindings", json.load(open(self.config_path)))
        self.assertEqual(self.local.get_lease(lease.attempt_id).state, LeaseState.RESERVED)

    def test_the_operator_verbs(self):
        self._legacy_config()
        out = __import__("io").BytesIO()
        self.assertEqual(ala.main(["check", "--config", self.config_path], stdout=out), 1)
        self.assertEqual(json.loads(out.getvalue())["problem"], "authority_unenrolled")
        out = __import__("io").BytesIO()
        self.assertEqual(enroll.main(["enroll-bindings", "--config", self.config_path,
                                      "binding-1"], stdout=out), 0)
        self.assertEqual(json.loads(out.getvalue())["bindings"], ["binding-1"])
        out = __import__("io").BytesIO()
        self.assertEqual(ala.main(["check", "--config", self.config_path], stdout=out), 0)


def setUpModule():
    from tools.swarmharness.test_scheduler_fixture import SchedulerFixture
    global _scheduler_fixture
    _scheduler_fixture = SchedulerFixture()


def tearDownModule():
    _scheduler_fixture.close()


if __name__ == "__main__":
    unittest.main()
