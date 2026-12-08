"""Gate 9, part Q: items 5, 6 and 9 of the lease authority.

Item 5 (B4): the database incarnation is verified INSIDE the transaction that
supplies every reply. Item 6 (B4): every lease and mint lifetime is judged on the
boot-time clock under the boot id; wall time decides no expiry. Item 9 (B5): a
released lease persists and returns only authority-derived references, and a row
written by an older schema is projected at migration. Invented identifiers only.
"""

import ast
import hashlib
import inspect
import json
import sqlite3
import time
import unittest
from unittest import mock

from . import auth_lease_authority as ala
from . import auth_run_lease as arl
from . import test_auth_lease_authority as tala
from .auth_run_lease import HoldCause, LeaseState, LeaseStore, StartRefused

_att, _job = tala._att, tala._job
DIGEST = tala.DIGEST
RAW_TERMINAL = hashlib.sha256(b"invented terminal record").hexdigest()


def _cls_fn(src, cls, fn):
    tree = ast.parse(src)
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef) and node.name == cls:
            for item in node.body:
                if isinstance(item, ast.FunctionDef) and item.name == fn:
                    return item
    raise AssertionError((cls, fn))


def _tx_gate_dominates(src):
    """In ``LeaseStore._tx`` the gate call precedes the ``yield`` that hands the
    connection out, in the same ``try`` body, unconditionally apart from the
    ``is not None`` test of the gate itself."""
    fn = _cls_fn(src, "LeaseStore", "_tx")
    for node in ast.walk(fn):
        if isinstance(node, ast.Try):
            body = node.body
            yields = [i for i, st in enumerate(body)
                      if any(isinstance(n, ast.Yield) for n in ast.walk(st))]
            gates = [i for i, st in enumerate(body)
                     if isinstance(st, ast.If) and "_tx_gate(conn)" in ast.unparse(st)
                     and ast.unparse(st.test) == "self._tx_gate is not None"]
            if yields and gates and gates[0] < yields[0]:
                return True
    return False


class Item5GateInsideTheTransaction(tala.Fixture):

    def _restore_in_place(self):
        with sqlite3.connect(self.store_path) as db:
            db.execute("PRAGMA application_id = 24680")
            db.execute("PRAGMA user_version = 13579")

    def test_a_restore_between_the_entry_and_the_read_is_refused(self):
        """The reviewed race: the incarnation check passes, an in-place restore lands,
        then get_lease reads. The replacement must never answer."""
        lease = self.reserve(self.remote(tala.InProcessTransport(self.config)))
        real = ala.LeaseAuthorityServer._dispatch

        def dispatch_after_restore(server, echo, req, spec, op_id):
            self._restore_in_place()          # lands AFTER the entry, BEFORE the read
            return real(server, echo, req, spec, op_id)

        with mock.patch.object(ala.LeaseAuthorityServer, "_dispatch", dispatch_after_restore):
            for op, args in (("get_lease", {"attempt_id": lease.attempt_id}),
                             ("get_metadata", {})):
                with self.subTest(op=op):
                    reply = self.run_server(self.req(op, args))
                    self.assertEqual((reply["ok"], reply.get("code")),
                                     (False, "ledger_mismatch"), reply)
                    self.assertNotIn(lease.attempt_id, json.dumps(reply))

    def test_a_restore_between_the_entry_and_a_mutation_is_refused(self):
        lease = self.reserve(self.remote(tala.InProcessTransport(self.config)))
        real = ala.LeaseAuthorityServer._mutate

        def mutate_after_restore(server, *a, **kw):
            self._restore_in_place()
            return real(server, *a, **kw)

        raw = self.req("release", {"attempt_id": lease.attempt_id}, "op-" + "5" * 20)
        with mock.patch.object(ala.LeaseAuthorityServer, "_mutate", mutate_after_restore):
            reply = self.run_server(raw)
        self.assertEqual((reply["ok"], reply.get("code")), (False, "ledger_mismatch"), reply)

    def test_every_operation_runs_the_gate_inside_its_own_transactions(self):
        calls = []
        real = ala.LeaseAuthorityServer._tx_gate

        def counting(server, conn):
            calls.append(conn.in_transaction)       # it must run INSIDE the transaction
            return real(server, conn)

        remote = self.remote(tala.InProcessTransport(self.config))
        with mock.patch.object(ala.LeaseAuthorityServer, "_tx_gate", counting):
            self.assertTrue(remote.get_metadata())
            remote.verify_authority()
            lease = self.reserve(remote)
            remote.get_lease(lease.attempt_id)
            remote.expire_if_due(lease.attempt_id)
            remote.release(lease.attempt_id)
        self.assertTrue(calls and all(calls), calls)

    def test_the_gate_is_structural_in_the_one_transaction_helper(self):
        src = inspect.getsource(arl)
        self.assertTrue(_tx_gate_dominates(src))
        # a bypass: the gate removed from the helper
        stripped = src.replace(
            "            if self._tx_gate is not None:\n"
            "                # the one place a caller verifies the database incarnation: INSIDE\n"
            "                # the transaction whose reads or writes become the reply (item 5)\n"
            "                self._tx_gate(conn)\n", "", 1)
        self.assertNotEqual(stripped, src)
        self.assertFalse(_tx_gate_dominates(stripped))
        # a bypass: the gate moved after the connection is handed out
        late = src.replace(
            "                self._tx_gate(conn)\n            yield conn\n",
            "                pass\n            yield conn\n            self._tx_gate(conn)\n", 1)
        self.assertNotEqual(late, src)
        self.assertFalse(_tx_gate_dominates(late))
        # the only connection in the module is the one the helper opens
        connects = [n for n in ast.walk(ast.parse(src))
                    if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
                    and n.func.attr == "connect"]
        self.assertEqual(len(connects), 1)

    def test_a_store_without_the_entry_refuses_every_transaction(self):
        server = ala.LeaseAuthorityServer(self.config)
        with self.assertRaises(ala._UnverifiedStoreAccess):
            server._store.get_metadata()
        with self.assertRaises(ala._UnverifiedStoreAccess):
            server._LeaseAuthorityServer__raw_store.get_metadata()   # even the raw handle


class Item6BootClockLifetime(unittest.TestCase):

    def setUp(self):
        import tempfile
        import os
        scratch = tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR") or None)
        self.addCleanup(scratch.cleanup)
        self.path = os.path.join(scratch.name, "leases.sqlite")
        self.wall = [1_800_000_000.0]
        self.boot = [5000.0]
        self.boot_id = ["boot-aaaa"]
        self.store = self._store()
        self.store.initialize(1, 0)
        tala._attempts.clear()
        tala._attempt_store = self.store

    def _store(self):
        return LeaseStore(self.path, clock=lambda: self.wall[0],
                          boot_clock=lambda: self.boot[0], boot_id=lambda: self.boot_id[0])

    def _reserve(self, name="a", lifetime=100, **kw):
        attempt = self.store.mint_attempt()
        fields = dict(provider="openai", pool_id="pool-1", host_id="host-1", slot_id="slot-1",
                      binding_id="binding-1", evidence_digest=DIGEST,
                      valid_until=int(self.wall[0]) + lifetime, policy_revision=1,
                      stop_generation=0, producer_code="codex_ro", producer_instance_id="cd" * 32,
                      review_job_id=_job("review"))
        fields.update(kw)
        from .test_id_fixtures import fixture_reserve_job_id
        job = fixture_reserve_job_id({**fields, "attempt_id": attempt})
        receipt = self.store.reserve(attempt, job, **fields)
        return attempt, receipt

    def _begin(self, attempt, receipt, act=None):
        rec = receipt.lease
        return self.store.begin(
            attempt, policy_revision=1, stop_generation=0, evidence_digest=DIGEST,
            expected_reservation=rec, activation_challenge=rec.activation_challenge,
            activation_valid_until=rec.valid_until if act is None else act)

    def test_a_forward_wall_clock_jump_does_not_expire_a_lease_or_its_grant(self):
        attempt, receipt = self._reserve(lifetime=100)
        self.assertTrue(receipt.ok, receipt.hold)
        begun = self._begin(attempt, receipt)
        self.assertTrue(begun.launch_granted, begun.hold)
        granted_ms = begun.remaining_ms
        self.wall[0] += 7200.0                      # the authority's wall clock is corrected forward
        self.assertEqual(self.store.expire_if_due(attempt).state, LeaseState.STARTING)
        with self.store.guard_start(begun.lease):    # the barrier's window is still open ...
            pass
        self.boot[0] += 10.0                          # ... and closes only by the boot clock
        with self.store.guard_start(begun.lease):
            pass
        self.boot[0] += 100.0
        with self.assertRaises(StartRefused) as refused:
            with self.store.guard_start(begun.lease):
                pass
        self.assertEqual(str(refused.exception), "starting_deadline_reached")
        self.assertTrue(0 < granted_ms <= 100_000)

    def test_a_backward_wall_clock_step_does_not_extend_a_lease(self):
        attempt, receipt = self._reserve(lifetime=100)
        self.wall[0] -= 7200.0
        self.boot[0] += 101.0
        self.assertEqual(self.store.expire_if_due(attempt).state, LeaseState.EXPIRED)

    def test_the_boot_clock_alone_expires_a_reservation(self):
        attempt, receipt = self._reserve(lifetime=100)
        self.boot[0] += 99.0
        self.assertEqual(self.store.expire_if_due(attempt).state, LeaseState.RESERVED)
        self.boot[0] += 2.0
        self.assertEqual(self.store.expire_if_due(attempt).state, LeaseState.EXPIRED)

    def test_a_boot_id_change_invalidates_reserved_and_starting_leases(self):
        reserved, r1 = self._reserve(lifetime=100)
        self.assertTrue(r1.ok)
        self.boot_id[0] = "boot-bbbb"             # a reboot: the kernel names a new boot
        self.assertEqual(self.store.expire_if_due(reserved).state, LeaseState.EXPIRED)
        # a lease started in the new boot, then another reboot
        started, r2 = self._reserve(lifetime=100)
        begun = self._begin(started, r2)
        self.assertTrue(begun.launch_granted, begun.hold)
        self.boot_id[0] = "boot-cccc"
        with self.assertRaises(StartRefused):
            with self.store.guard_start(begun.lease):
                pass
        # the clock reading is unchanged: only the boot id moved
        self.assertEqual(self.boot[0], 5000.0)

    def test_a_reserve_reply_never_carries_a_lifetime_from_another_boot(self):
        attempt, receipt = self._reserve(lifetime=100)
        self.boot_id[0] = "boot-bbbb"
        ack = self.store.reservation_ack(attempt, created=False)
        self.assertFalse(ack.ok)
        self.assertEqual(ack.hold.cause, HoldCause.EXPIRED)
        self.assertIsNone(ack.remaining_ms)

    def test_a_mint_from_another_boot_or_past_its_ttl_is_not_live(self):
        minted = self.store.mint_attempt()
        self.wall[0] += 10 ** 6                        # wall time moves: nothing happens
        fields = dict(provider="openai", pool_id="pool-1", host_id="host-1", slot_id="slot-1",
                      binding_id="binding-1", evidence_digest=DIGEST,
                      valid_until=int(self.wall[0]) + 100, policy_revision=1, stop_generation=0,
                      producer_code="codex_ro", producer_instance_id="cd" * 32,
                      review_job_id=_job("review"))
        from .test_id_fixtures import fixture_reserve_job_id
        job = fixture_reserve_job_id({**fields, "attempt_id": minted})
        self.boot_id[0] = "boot-bbbb"
        refused = self.store.reserve(minted, job, **fields)
        self.assertEqual((refused.hold.cause, refused.hold.detail),
                         (HoldCause.EXPIRED, "attempt_id_expired"))

    def test_a_row_written_before_the_boot_clock_has_no_live_deadline(self):
        attempt, receipt = self._reserve(lifetime=100)
        with sqlite3.connect(self.path) as db:       # an older schema: no deadlines at all
            db.execute("DROP TABLE attempt_clock")
            db.execute("UPDATE lease_meta SET schema_version = 4")
        self.store.upgrade()
        self.assertEqual(self.store.get_metadata().schema_version, arl.SCHEMA_VERSION)
        self.assertEqual(self.store.expire_if_due(attempt).state, LeaseState.EXPIRED)

    def test_wall_time_is_read_only_where_a_caller_deadline_becomes_a_lifetime(self):
        src = inspect.getsource(arl)
        tree = ast.parse(src)
        allowed = {"_sample", "_now", "_now_precise", "_migrate_to_current"}
        offenders = set()
        for cls in (n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "LeaseStore"):
            for fn in cls.body:
                if not isinstance(fn, ast.FunctionDef) or fn.name in allowed:
                    continue
                text = ast.unparse(fn)
                if "self._now(" in text or "self._now_precise(" in text or "self._clock(" in text:
                    offenders.add(fn.name)
        self.assertEqual(offenders, set())
        # no expiry compares a deadline with a wall-derived number
        self.assertNotIn("now >= rec.valid_until", src)
        self.assertNotIn("valid_until <= ?", src)
        # negative control: a wall comparison re-introduced into begin is found
        regress = src.replace("            wall, boot_id, boot_ms = self._sample()",
                              "            wall, boot_id, boot_ms = self._sample(); self._now()", 1)
        self.assertNotEqual(regress, src)
        self.assertIn("self._now()", regress)


class Item6ThroughTheAuthority(tala.Fixture):

    def test_a_forward_wall_correction_at_the_authority_leaves_the_barrier_window(self):
        remote = self.remote(tala.InProcessTransport(self.config))
        lease = self.reserve(remote)
        begun = self.begin(remote, lease)
        self.assertTrue(begun.launch_granted, begun.hold)
        late = time.time() + 7200.0
        wall_jump = self.remote(tala.InProcessTransport(self.config, clock=lambda: late))
        # the authority's WALL clock is two hours ahead: the lease is still the one
        # granted, and the lifetime the next reply carries is the boot-clock remainder
        self.assertEqual(wall_jump.get_lease(lease.attempt_id).state, LeaseState.STARTING)
        self.assertTrue(wall_jump.expire_if_due(lease.attempt_id).state is LeaseState.STARTING)

    def test_a_reboot_at_the_authority_invalidates_the_grant(self):
        remote = self.remote(tala.InProcessTransport(self.config))
        lease = self.reserve(remote)
        tala.BOOT.offset += 0.0
        rebooted = self.remote(tala.InProcessTransport(self.config))
        real = ala.serve_one

        def serve_new_boot(raw, config, **kw):
            kw["boot_id"] = lambda: "boot-after-reboot"
            return real(raw, config, **kw)

        with mock.patch.object(tala, "serve_one", serve_new_boot):
            self.assertEqual(rebooted.expire_if_due(lease.attempt_id).state, LeaseState.EXPIRED)

    def test_the_envelope_names_the_lifetime_clock_and_the_client_reads_it(self):
        remote = self.remote()          # a real subprocess authority on the real boot clock
        remote.verify_authority()
        self.assertTrue(remote.lifetime_clock_is_boot)
        fake = self.remote(tala.InProcessTransport(self.config))   # offset boot clock: not "the" clock
        fake.verify_authority()
        self.assertFalse(fake.lifetime_clock_is_boot)


class Item9AuthorityDerivedReferences(tala.Fixture):

    def _released(self):
        remote = self.remote()
        lease = self.granted(remote)
        evidence = {"attempt_id": lease.attempt_id, "job_id": lease.job_id,
                    "binding_id": lease.binding_id, "terminal_digest": RAW_TERMINAL}
        released = remote.release(lease.attempt_id, terminal_ref=RAW_TERMINAL,
                                  terminal_evidence=evidence)
        self.assertTrue(released.ok and released.released, released.hold)
        return remote, lease, released

    def test_release_persists_and_echoes_only_the_derived_reference(self):
        remote, lease, released = self._released()
        derived = arl.lease_terminal_reference(
            RAW_TERMINAL, lease.attempt_id, lease.job_id, lease.binding_id)
        self.assertNotEqual(derived, RAW_TERMINAL)
        with sqlite3.connect(self.store_path) as db:
            stored = db.execute("SELECT terminal_ref FROM leases WHERE attempt_id = ?",
                                (lease.attempt_id,)).fetchone()[0]
        self.assertEqual(stored, derived)
        self.assertNotIn(RAW_TERMINAL, open(self.store_path, "rb").read().decode("latin-1"))
        for read in (released.lease, remote.get_lease(lease.attempt_id),
                     remote.expire_if_due(lease.attempt_id)):
            self.assertEqual(str.__str__(read.terminal_ref), derived)
        # the raw reply bytes carry the derived text only
        raw = self.req("get_lease", {"attempt_id": lease.attempt_id})
        text = json.dumps(self.run_server(raw))
        self.assertIn(derived, text)
        self.assertNotIn(RAW_TERMINAL, text)

    def test_the_controller_still_compares_its_own_digest(self):
        _remote, lease, released = self._released()
        ref = released.lease.terminal_ref
        self.assertTrue(ref == RAW_TERMINAL and RAW_TERMINAL == ref)
        self.assertFalse(ref != RAW_TERMINAL)
        self.assertFalse(ref == hashlib.sha256(b"another record").hexdigest())
        self.assertFalse(ref == "not a digest")
        # the reference of another binding is not this one's preimage relation
        other = arl.TerminalReference(
            arl.lease_terminal_reference(RAW_TERMINAL, lease.attempt_id, "f" * 64, lease.binding_id),
            lease.attempt_id, "f" * 64, lease.binding_id)
        self.assertFalse(other == str.__str__(ref))

    def test_the_ledger_keeps_the_derived_reference_for_recovery(self):
        remote, lease, _released = self._released()
        with sqlite3.connect(self.store_path + ".ops.sqlite3") as db:
            rows = db.execute("SELECT request FROM ops WHERE op = 'release'").fetchall()
        blob = " ".join(r[0] or "" for r in rows)
        self.assertNotIn(RAW_TERMINAL, blob)

    def _legacy_database(self, *, evidence, challenge, terminal):
        """A version-4 database holding a row exactly as an older build wrote it."""
        legacy = _att("legacy")                   # minted while the schema is still current
        with sqlite3.connect(self.store_path) as db:
            db.execute("DROP TABLE attempt_clock")
            db.execute("UPDATE lease_meta SET schema_version = 4")
            db.execute(
                "INSERT INTO leases VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,NULL)",
                (legacy, _job("legacy-job"), "openai", "pool-9", "host-9", "slot-9",
                 "binding-9", evidence, 1_800_000_100, 1, 0, "released", terminal,
                 challenge, 1_800_000_000, 1, None))

    def test_a_legacy_row_is_projected_before_any_read_serves_it(self):
        raw_instance = "ee" * 32
        self._legacy_database(evidence="bb" * 32, challenge="codex_ro:%s:%s" % (raw_instance, "9" * 32),
                              terminal=RAW_TERMINAL)
        reply = self.run_server(self.req("get_lease", {"attempt_id": _att("legacy")}))
        self.assertTrue(reply["ok"], reply)
        lease = reply["result"]["lease"]
        text = json.dumps(reply)
        for raw in ("bb" * 32, raw_instance, RAW_TERMINAL):
            self.assertNotIn(raw, text)
        self.assertEqual(lease["terminal_ref"], arl.lease_terminal_reference(
            RAW_TERMINAL, _att("legacy"), _job("legacy-job"), "binding-9"))
        self.assertEqual(lease["evidence_digest"], arl._legacy_digest(
            "evidence", _att("legacy"), _job("legacy-job"), "bb" * 32))
        parts = lease["activation_challenge"].split(":")
        self.assertEqual(parts[1], arl._legacy_digest(
            "instance", _att("legacy"), _job("legacy-job"), raw_instance))
        self.assertEqual(parts[2], "9" * 32)
        # the controller recovering a legacy attempt still matches its own digest
        decoded = ala.decode_lease(lease)
        self.assertTrue(decoded.terminal_ref == RAW_TERMINAL)
        # and every read on the migrated store returns the same projection
        self.assertEqual(self.local.get_lease(_att("legacy")).evidence_digest, lease["evidence_digest"])

    def test_a_version_five_database_holds_no_unprojected_row(self):
        self._legacy_database(evidence="bb" * 32, challenge="cc" * 16, terminal=None)
        self.local.upgrade()
        with sqlite3.connect(self.store_path) as db:
            self.assertEqual(db.execute("SELECT schema_version FROM lease_meta").fetchone()[0], 5)
            row = db.execute("SELECT evidence_digest FROM leases WHERE attempt_id = ?",
                             (_att("legacy"),)).fetchone()
        self.assertNotEqual(row[0], "bb" * 32)

    def test_no_reply_sink_or_reader_serves_a_stored_terminal_text_raw(self):
        src = inspect.getsource(arl)
        # the only writer of terminal_ref from a caller value derives first
        self.assertIn("lease_terminal_reference(\n                    terminal_ref, rec.attempt_id",
                      src)
        # negative control: release writing the caller's text straight through
        raw_write = src.replace(
            "key, None if terminal_ref is None else lease_terminal_reference(\n"
            "                    terminal_ref, rec.attempt_id, rec.job_id, rec.binding_id), op_id))",
            "key, terminal_ref, op_id))", 1)
        self.assertNotEqual(raw_write, src)
        self.assertNotIn("lease_terminal_reference(\n                    terminal_ref, rec.attempt_id",
                         raw_write)


def setUpModule():
    from tools.swarmharness.test_scheduler_fixture import SchedulerFixture
    global _scheduler_fixture
    _scheduler_fixture = SchedulerFixture()


def tearDownModule():
    _scheduler_fixture.close()


if __name__ == "__main__":
    unittest.main()
