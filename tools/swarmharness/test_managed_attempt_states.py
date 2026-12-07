"""The managed attempt lifecycle as ONE durable state machine, driven from every state.

``composer_review`` derives an attempt's state from its durable records only
(``_derive_attempt_state``) and runs exactly one action per state
(``_RECOVERY_ACTIONS``). These tests fabricate the durable records of every state in
``ATTEMPT_STATES`` on a real filesystem (intent, binding, kept markers, the
hash-chained operation journal written by the dispatcher's own ``Journal``, terminal
evidence) with a lease authority double, and assert for each state: the derivation,
the single action's result, and which records survive.

Stubs, and only these: the lease authority is an in-memory double (its server and
client have their own suites); the settlement dispatcher is a double in the three
settle states (``Dispatcher.recover`` has its own suite, including the
``authority_state`` classification exercised at the end of this file); and in the two
TERMINAL states the evidence barrier's terminal re-derivation (``_verified_terminal``)
is replaced by a stub returning a fixed digest, because fabricating a sealed native
capture is the subject of the barrier's own suites. Every identity is invented.
"""

from __future__ import annotations

import errno
import json
import os
from contextlib import ExitStack
from dataclasses import replace
from pathlib import Path
import shutil
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from . import broker_worker_adapter as bwa
from . import composer_review as cr
from . import test_auth_lease_authority as tala
from .auth_run_lease import LeaseRecord, LeaseState, ReleaseReceipt

BATCH = "b-example-1"
SHA = "a" * 64
DIGEST = "d" * 64


class FakeLeaseStore:
    """An in-memory lease authority for ONE attempt row."""

    authority_path = Path("/invented/authority.sqlite")
    accepts_terminal_evidence = False

    def __init__(self, row=None, *, in_process=True, ack=False, release_works=True,
                 get_raises=None):
        self.row = row
        self.reservations_in_process = in_process
        self.ack = ack
        self.release_works = release_works
        self.get_raises = get_raises
        self.calls = []

    def get_lease(self, attempt_id):
        self.calls.append(("get", attempt_id))
        if self.get_raises is not None:
            raise self.get_raises
        return self.row if self.row is not None and self.row.attempt_id == attempt_id else None

    def release(self, attempt_id, *, terminal_ref=None, terminal_evidence=None,
                expect_job_id=None, expect_binding_id=None):
        self.calls.append(("release", attempt_id, terminal_ref))
        if not self.release_works:
            return ReleaseReceipt(False, False)
        if self.row is not None and (
                (expect_job_id is not None and self.row.job_id != expect_job_id)
                or (expect_binding_id is not None and self.row.binding_id != expect_binding_id)):
            return ReleaseReceipt(False, False, lease=self.row)      # tuple condition
        if self.row is None:
            return ReleaseReceipt(False, False, cancelled=self.ack)
        if self.row.state in (LeaseState.RESERVED, LeaseState.STARTING):
            self.row = replace(self.row, state=LeaseState.RELEASED, terminal_ref=terminal_ref)
            return ReleaseReceipt(True, True, lease=self.row, cancelled=terminal_ref is None)
        return ReleaseReceipt(False, False, lease=self.row)


def lease(state, *, terminal_ref=None, job_id="job-example-1"):
    return LeaseRecord(
        attempt_id="attempt-example-1", job_id=job_id, provider="example-provider",
        pool_id="example-pool", host_id="example-host", slot_id="example-slot",
        binding_id="lease-binding-example-1", evidence_digest="e" * 64,
        valid_until=4_000_000_000, policy_revision=0, stop_generation=0,
        state=state, terminal_ref=terminal_ref)


class FakeDispatcher:
    """Settlement double: records the authority state it was given, then either holds
    with ``code`` or settles the journal with ``outcome``."""

    def __init__(self, journal_path, *, code=None, outcome=None):
        self.journal_path = journal_path
        self.code = code
        self.outcome = outcome
        self.seen = []

    def recover(self, operation_id, *, wait_timeout, store, authority_state=None):
        self.seen.append(authority_state)
        if self.code is not None:
            raise bwa.Hold(self.code)
        bwa.Journal(self.journal_path).append("outcome", outcome=self.outcome)

    def confirm_durable(self, operation_id):
        return None


class _World(unittest.TestCase):
    def setUp(self):
        base = Path(tempfile.mkdtemp(prefix="attempt-states-"))
        self.addCleanup(shutil.rmtree, base, True)
        self.state = base / "composer"
        self.root = base / "evidence"
        for d in (self.state, self.state / "reviews", self.root, self.root / "ops"):
            d.mkdir(mode=0o700)
        fields = {
            "STATE": self.state, "OUTBOX": self.state / "outbox.jsonl",
            "MARKER": self.state / "dispatch.json", "REVIEWS": self.state / "reviews",
            "LOCK": self.state / "lock", "ATTEMPTS": self.state / "attempts.json",
            "HOLDS": self.state / "holds.jsonl", "LEDGER": self.state / "route.json",
            "OBSERVATIONS": self.state / "observations.jsonl",
            "NEEDS": self.state / "needs.json", "CURSORS": self.state / "cursors.json",
        }
        stack = self.enterContext(ExitStack())
        stack.enter_context(mock.patch.multiple(cr, **fields))
        self.emitted = stack.enter_context(mock.patch.object(cr, "_emit"))
        self.store = FakeLeaseStore()
        self.authority = cr.ManagedReceiptAuthority(dispatch_root=self.root,
                                                    lease_store=self.store)
        self.batch_dir = self.state / "reviews" / f"batch-{BATCH}"
        self.batch_dir.mkdir(mode=0o700)
        self.op_dir = self.root / "ops" / "op-example-1"
        self.journal = self.op_dir / "journal.jsonl"

    # ---- record builders -----------------------------------------------------------
    def intent(self, *, promises=True, raw=None):
        payload = raw if raw is not None else json.dumps(
            {"request_sha256": SHA, "intent_id": "intent-example-1",
             "binding": promises}).encode()
        cr._publish_intent(self.batch_dir, payload)

    def binding(self, **changes):
        record = {"schema": 1, "batch": BATCH, "intent_sha256": SHA,
                  "intent_id": "intent-example-1", "operation_id": "op-example-1",
                  "job_id": "job-example-1", "attempt_id": "attempt-example-1",
                  "lease_binding_id": "lease-binding-example-1",
                  "store_root": str(self.state / "jobs-absent"),
                  "dispatch_root": str(self.root)}
        record.update(changes)
        cr.write_managed_binding(self.root, BATCH, record)

    def journal_rows(self, *events, outcome=None):
        self.op_dir.mkdir(mode=0o700, exist_ok=True)
        j = bwa.Journal(self.journal)
        for event in events:
            if event == "outcome":
                j.append("outcome", outcome=outcome)
            else:
                j.append(event)

    def terminal(self):
        (self.op_dir / cr._TERMINAL_EVIDENCE).write_text("{}")

    def bound(self, *events, outcome=None, row=None):
        """intent + binding + journal(events) + the authority's row."""
        self.intent()
        self.binding()
        if events:
            self.journal_rows(*events, outcome=outcome)
        self.store.row = row

    # ---- observation ---------------------------------------------------------------
    def ledger(self):
        path = self.root / cr._RECOVERY_DIR / cr._RECOVERY_LEDGER_NAME
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text().splitlines() if line]

    def intent_present(self):
        return (self.batch_dir / cr._MANAGED_INTENT).exists()

    def binding_present(self):
        return cr._batch_file(self.root, "binding", BATCH).exists()

    def derive(self, authority=None):
        return cr._derive_attempt_state(self.batch_dir, authority or self.authority)[0]

    def recover(self, authority=None):
        return cr._recover_one_managed_intent(self.batch_dir, authority or self.authority)

    def assert_preserved(self, result, status, outcome=None):
        self.assertIsInstance(result, cr._RecoveryHold)
        self.assertEqual(result[0], status)
        self.assertTrue(self.intent_present(), "the intent must survive a hold")
        if outcome is not None:
            self.assertEqual(self.ledger()[-1]["outcome"], outcome)

    def assert_cleared(self, result, outcome):
        self.assertIsNone(result)
        self.assertFalse(self.intent_present())
        self.assertFalse(self.binding_present())
        self.assertIn(outcome, [e["outcome"] for e in self.ledger()])


class EveryStateHasOneDerivationAndOneAction(_World):
    """Each test fabricates exactly one state; together they cover ATTEMPT_STATES."""

    covered = set()

    @classmethod
    def tearDownClass(cls):
        missing = set(cr.ATTEMPT_STATES) - cls.covered
        if missing and not getattr(cls, "_partial", False):
            raise AssertionError(f"states never driven: {sorted(missing)}")

    def drive(self, state, authority=None):
        self.assertEqual(self.derive(authority), state)
        type(self).covered.add(state)
        return self.recover(authority)

    def test_lookup_error_preserves_everything_and_holds_pending(self):
        self.bound(row=lease(LeaseState.RESERVED))
        target = str(cr._batch_file(self.root, "refused", BATCH))
        real = os.lstat

        def eio(path, *a, **k):
            if os.fspath(path) == target:
                raise OSError(errno.EIO, "injected")
            return real(path, *a, **k)
        with mock.patch.object(cr.os, "lstat", side_effect=eio):
            result = self.drive(cr.ST_LOOKUP_ERROR)
        self.assert_preserved(result, "hold:managed-recovery-pending", "lookup_error")
        self.assertTrue(self.binding_present())
        self.assertEqual([c for c in self.store.calls if c[0] == "release"], [])

    def test_no_evidence_root_holds_for_reconciliation(self):
        self.intent()
        authority = SimpleNamespace(dispatch_root=None, lease_store=self.store)
        result = self.drive(cr.ST_NO_EVIDENCE_ROOT, authority)
        self.assert_preserved(result, "hold:managed-reconciliation")

    def test_absent_intent_needs_nothing(self):
        self.assertIsNone(self.drive(cr.ST_SETTLED_ABSENT))
        self.assertEqual(self.ledger(), [])

    def test_kept_decision_is_never_cleared(self):
        self.bound(row=lease(LeaseState.RESERVED))
        cr._persist_kept(self.root, "refused", BATCH, SHA,
                         intent_id="intent-example-1", attempt_id="attempt-example-1")
        result = self.drive(cr.ST_KEPT)
        self.assert_preserved(result, "hold:managed-reconciliation", "refused_kept")
        self.assertTrue(self.binding_present())

    def test_unreadable_intent_without_binding_holds(self):
        self.intent(raw=b"not json")
        result = self.drive(cr.ST_INTENT_UNREADABLE)
        self.assert_preserved(result, "hold:binding_invalid", "binding_invalid")

    def test_intent_that_promised_no_binding_holds(self):
        self.intent(promises=False)
        result = self.drive(cr.ST_INTENT_NO_PROMISE)
        self.assert_preserved(result, "hold:managed-reconciliation", "reconciliation_required")

    def test_intent_with_confirmed_absent_binding_is_cleared(self):
        self.intent()
        result = self.drive(cr.ST_INTENT_UNBOUND)
        self.assert_cleared(result, "intent_without_binding_cleared")

    def test_mismatched_binding_holds(self):
        self.intent()
        self.binding(intent_sha256="b" * 64)
        result = self.drive(cr.ST_BINDING_INVALID)
        self.assert_preserved(result, "hold:managed-reconciliation", "binding_invalid")
        self.assertTrue(self.binding_present())

    def test_unreachable_authority_holds_pending(self):
        self.bound()
        self.store.get_raises = OSError(errno.ECONNREFUSED, "invented outage")
        result = self.drive(cr.ST_AUTHORITY_UNREACHABLE)
        self.assert_preserved(result, "hold:managed-recovery-pending", "authority_unreachable")

    def test_unopened_reserved_attempt_is_cancelled_then_cleared(self):
        self.bound(row=lease(LeaseState.RESERVED))
        result = self.drive(cr.ST_UNOPENED_CANCELLABLE)
        self.assert_cleared(result, "no_effect_cleared")
        self.assertEqual(self.store.row.state, LeaseState.RELEASED)
        self.assertIsNone(self.store.row.terminal_ref)

    def test_unopened_expired_attempt_is_cleared_without_a_release(self):
        self.bound(row=lease(LeaseState.EXPIRED))
        result = self.drive(cr.ST_UNOPENED_SETTLED)
        self.assert_cleared(result, "no_effect_cleared")
        self.assertEqual([c for c in self.store.calls if c[0] == "release"], [])

    def test_unopened_attempt_with_a_starting_lease_holds(self):
        self.bound(row=lease(LeaseState.STARTING))
        result = self.drive(cr.ST_UNOPENED_CONFLICT)
        self.assert_preserved(result, "hold:managed-reconciliation", "reconciliation_required")
        self.assertEqual(self.ledger()[-1]["detail"], "starting_without_journal")

    def test_malformed_journal_is_settled_by_the_dispatcher_or_held(self):
        self.bound(row=lease(LeaseState.STARTING))
        self.op_dir.mkdir(mode=0o700)
        self.journal.write_bytes(b'{"torn"')
        fake = FakeDispatcher(self.journal, code="journal_malformed")
        with mock.patch.object(cr, "_recovery_dispatcher", return_value=fake):
            result = self.drive(cr.ST_JOURNAL_MALFORMED)
        self.assert_preserved(result, "hold:managed-recovery-pending", "settlement_pending")
        self.assertEqual(self.journal.read_bytes(), b'{"torn"')

    def test_opened_attempt_whose_lease_never_left_reserved_is_cancelled(self):
        self.bound("opened", row=lease(LeaseState.RESERVED))
        result = self.drive(cr.ST_OPENED_PRE_GRANT)
        self.assert_cleared(result, "no_effect_cleared")
        self.assertEqual(self.store.row.state, LeaseState.RELEASED)

    def test_opened_and_granted_attempt_settles_with_the_authority_state(self):
        self.bound("opened", row=lease(LeaseState.STARTING))
        fake = FakeDispatcher(self.journal, code="launch_effect_unresolved")
        with mock.patch.object(cr, "_recovery_dispatcher", return_value=fake):
            result = self.drive(cr.ST_OPENED_GRANTED)
        self.assertEqual(fake.seen, ["starting"])
        self.assert_preserved(result, "hold:managed-reconciliation", "reconciliation_required")
        self.assertEqual(self.ledger()[-1]["detail"], "launch_effect_unresolved")

    def test_opened_attempt_with_a_foreign_lease_holds(self):
        self.bound("opened", row=lease(LeaseState.STARTING, job_id="job-other"))
        result = self.drive(cr.ST_OPENED_CONFLICT)
        self.assert_preserved(result, "hold:managed-reconciliation", "reconciliation_required")

    def test_started_attempt_settles_and_converges_to_kept_unresolved(self):
        self.bound("opened", "child_started", row=lease(LeaseState.STARTING))
        fake = FakeDispatcher(self.journal, outcome={"result_status": "crashed", "exit": None})
        with mock.patch.object(cr, "_recovery_dispatcher", return_value=fake), \
                mock.patch.object(cr, "record_failure") as failure:
            result = self.drive(cr.ST_STARTED)
        self.assert_preserved(result, "hold:managed-reconciliation", "settled_crashed_kept")
        failure.assert_called_once()
        self.assertEqual(self.derive(), cr.ST_KEPT)

    def test_settled_failure_is_kept_and_counted_once(self):
        self.bound("opened", "child_started", "outcome",
                   outcome={"result_status": "failed", "exit": 1}, row=lease(LeaseState.STARTING))
        with mock.patch.object(cr, "record_failure") as failure:
            result = self.drive(cr.ST_SETTLED_NOT_OK)
        self.assert_preserved(result, "hold:managed-reconciliation", "settled_failed_kept")
        failure.assert_called_once()
        self.assertTrue(cr._batch_file(self.root, "unresolved", BATCH).exists())

    def test_ok_outcome_without_terminal_evidence_holds(self):
        self.bound("opened", "child_started", "outcome",
                   outcome={"result_status": "ok", "exit": 0}, row=lease(LeaseState.STARTING))
        result = self.drive(cr.ST_SETTLED_OK_NO_TERMINAL)
        self.assert_preserved(result, "hold:managed-reconciliation", "reconciliation_required")
        self.assertEqual(self.ledger()[-1]["detail"], "missing_terminal_evidence")

    def _terminal_world(self, row):
        self.bound("opened", "child_started", "outcome",
                   outcome={"result_status": "ok", "exit": 0}, row=row)
        self.terminal()

    def _stub_barrier(self):
        # TERMINAL states only: the barrier's re-derivation is stubbed (see module doc)
        term = SimpleNamespace(terminal_digest=DIGEST)
        return mock.patch.object(cr, "_verified_terminal", return_value=(term, None))

    def test_unreleased_terminal_is_released_with_its_digest_then_finished(self):
        self._terminal_world(lease(LeaseState.STARTING))
        fake = FakeDispatcher(self.journal)
        with self._stub_barrier(), mock.patch.object(cr, "_recovery_dispatcher",
                                                     return_value=fake):
            result = self.drive(cr.ST_TERMINAL_UNRELEASED)
        self.assertEqual(self.store.row.state, LeaseState.RELEASED)
        self.assertEqual(self.store.row.terminal_ref, DIGEST)
        # never accepted (no marker): released, then KEPT for reconciliation
        self.assert_preserved(result, "hold:managed-reconciliation",
                              "terminal_released_unaccepted_kept")

    def test_released_terminal_clears_only_with_a_durable_acceptance(self):
        self._terminal_world(lease(LeaseState.RELEASED, terminal_ref=DIGEST))
        with self._stub_barrier(), mock.patch.object(cr, "_accepted_durably",
                                                     return_value=True):
            result = self.drive(cr.ST_TERMINAL_RELEASED)
        self.assert_cleared(result, "terminal_already_released")

    def test_released_terminal_without_acceptance_is_kept(self):
        self._terminal_world(lease(LeaseState.RELEASED, terminal_ref=DIGEST))
        with self._stub_barrier():
            result = self.recover()
        self.assert_preserved(result, "hold:managed-reconciliation",
                              "terminal_already_released_unaccepted_kept")

    def test_released_terminal_with_a_different_reference_is_unverified(self):
        self._terminal_world(lease(LeaseState.RELEASED, terminal_ref="c" * 64))
        with self._stub_barrier():
            result = self.recover()
        self.assert_preserved(result, "hold:managed-terminal-unverified", "terminal_unverified")

    def test_terminal_evidence_beside_any_other_lease_holds(self):
        self._terminal_world(lease(LeaseState.RESERVED))
        result = self.drive(cr.ST_TERMINAL_CONFLICT)
        self.assert_preserved(result, "hold:managed-terminal-unverified", "terminal_unverified")

    def test_the_action_table_is_total_and_one_to_one(self):
        self.assertEqual(set(cr._RECOVERY_ACTIONS), set(cr.ATTEMPT_STATES))
        self.assertEqual(len(cr.ATTEMPT_STATES), len(set(cr.ATTEMPT_STATES)))


class Gate3Items(_World):
    """Gate-3 items 2, 13, 14, 15 and 16."""

    # item 2 --------------------------------------------------------------------------
    def test_item2_released_with_a_terminal_reference_and_no_journal_is_never_cleared(self):
        self.bound(row=lease(LeaseState.RELEASED, terminal_ref=DIGEST))
        for _ in range(2):                                    # idempotently
            self.assertEqual(self.derive(), cr.ST_UNOPENED_CONFLICT)
            result = self.recover()
            self.assert_preserved(result, "hold:managed-reconciliation",
                                  "reconciliation_required")
            self.assertEqual(self.ledger()[-1]["detail"], "terminal_release_without_journal")
        self.assertTrue(self.binding_present())
        self.assertEqual([c for c in self.store.calls if c[0] == "release"], [])

    # item 13 -------------------------------------------------------------------------
    def test_item13_an_absent_lease_without_an_acknowledged_tombstone_holds(self):
        self.bound()
        self.store.reservations_in_process = False           # a remote authority
        self.store.ack = False
        result = self.recover()
        self.assert_preserved(result, "hold:managed-recovery-pending", "release_failed")
        self.assertTrue(self.binding_present())

    def test_item13_an_acknowledged_tombstone_clears(self):
        self.bound()
        self.store.reservations_in_process = False
        self.store.ack = True
        self.assert_cleared(self.recover(), "no_effect_cleared")

    def test_item13_a_release_whose_readback_is_not_cancelled_holds(self):
        self.bound(row=lease(LeaseState.RESERVED))
        self.store.release_works = False
        result = self.recover()
        self.assert_preserved(result, "hold:managed-recovery-pending", "release_failed")
        self.assertEqual(self.store.row.state, LeaseState.RESERVED)

    def test_item13_a_readback_outage_after_release_holds(self):
        self.bound(row=lease(LeaseState.RESERVED))
        real_get = self.store.get_lease
        calls = {"n": 0}

        def flaky(attempt_id):
            calls["n"] += 1
            if calls["n"] > 1:
                raise OSError(errno.ETIMEDOUT, "invented outage")
            return real_get(attempt_id)
        self.store.get_lease = flaky
        result = self.recover()
        self.assert_preserved(result, "hold:managed-recovery-pending", "authority_unreachable")

    # item 14 -------------------------------------------------------------------------
    def test_item14_a_short_write_leaves_no_intent_and_the_next_publish_succeeds(self):
        real_write = os.write

        def stalled(fd, data):
            return 0
        with mock.patch.object(cr.os, "write", side_effect=stalled):
            with self.assertRaises(OSError):
                self.intent()
        self.assertFalse(self.intent_present())
        self.assertEqual(self.derive(), cr.ST_SETTLED_ABSENT)
        leftovers = [n for n in os.listdir(self.batch_dir) if n.endswith(".tmp")]
        self.assertEqual(leftovers, [])
        del real_write
        self.intent()
        self.assertTrue(self.intent_present())

    def test_item14_a_crash_before_the_link_leaves_only_an_ignorable_temp(self):
        with mock.patch.object(cr.os, "link", side_effect=SystemExit("crash")):
            with self.assertRaises(SystemExit):
                self.intent()
        self.assertFalse(self.intent_present())
        # a real crash would leave the temp; the next publish sweeps it
        (self.batch_dir / f".{cr._MANAGED_INTENT}.deadbeef.tmp").write_bytes(b"{")
        self.intent()
        self.assertTrue(self.intent_present())
        self.assertEqual([n for n in os.listdir(self.batch_dir) if n.endswith(".tmp")], [])

    def test_item14_an_existing_intent_is_never_replaced(self):
        self.intent()
        before = (self.batch_dir / cr._MANAGED_INTENT).read_bytes()
        with self.assertRaises(FileExistsError):
            self.intent(raw=b'{"other": true}')
        self.assertEqual((self.batch_dir / cr._MANAGED_INTENT).read_bytes(), before)

    # item 16 -------------------------------------------------------------------------
    def test_item16_a_failure_before_the_rename_keeps_the_previous_marker_byte_identical(self):
        previous = b'{"batch": "' + BATCH.encode() + b'", "status": "accepted"}\n'
        cr.MARKER.write_bytes(previous)
        with mock.patch.object(cr.os, "rename", side_effect=OSError(errno.EIO, "injected")):
            with self.assertRaises(cr._MarkerWriteFailed) as caught:
                cr._replace_marker(b'{"batch": "new"}\n')
        self.assertFalse(caught.exception.renamed)
        self.assertEqual(cr.MARKER.read_bytes(), previous)
        cr._retract_marker(BATCH, attempted=b'{"batch": "new"}\n')
        self.assertEqual(cr.MARKER.read_bytes(), previous)    # not ours: untouched

    def test_item16_after_the_rename_only_the_exact_marker_is_retracted(self):
        attempted = b'{"batch": "new"}\n'
        cr._replace_marker(attempted)
        self.assertEqual(cr.MARKER.read_bytes(), attempted)
        cr._retract_marker("new", attempted=attempted)
        self.assertIn(b"storage-uncommitted", cr.MARKER.read_bytes())

    def test_item16_retraction_never_proceeds_on_a_marker_lookup_error(self):
        cr.MARKER.write_bytes(b"previous\n")
        with mock.patch.object(cr, "_read_exact", side_effect=OSError(errno.EIO, "injected")):
            cr._retract_marker("new", attempted=b"previous\n")
        self.assertEqual(cr.MARKER.read_bytes(), b"previous\n")


class DispatcherAuthorityStateItem15(unittest.TestCase):
    """Item 15: a cut between the grant and ``child_started`` is classified from the
    authority state and the broker identity, never guessed: a lease that never left
    RESERVED is a confirmed pre-grant cut; a broker identity that still names the
    same live process is a live child; anything else is an ambiguous launch that
    settles to a durable unresolved outcome (or holds)."""

    OP = "00000000-0000-4000-8000-0000000000aa"

    def setUp(self):
        base = Path(tempfile.mkdtemp(prefix="grant-cut-"))
        self.addCleanup(shutil.rmtree, base, True)
        self.root = base / "evidence"
        (self.root / "ops" / self.OP).mkdir(parents=True, mode=0o700)
        os.chmod(self.root, 0o700)
        os.chmod(self.root / "ops", 0o700)
        self.journal = bwa.Journal(self.root / "ops" / self.OP / "journal.jsonl")
        self.op_ids = {"intent": "op-intent-example", "authorize": "op-authorize-example",
                       "start": "op-start-example"}
        self.journal.append("opened", requested={}, fingerprint="f" * 64,
                            operation_ids=self.op_ids)
        self.dispatcher = bwa.Dispatcher.for_recovery(self.root)

    def _recover(self, authority_state):
        return self.dispatcher.recover(self.OP, wait_timeout=1, store=None,
                                       authority_state=authority_state)

    def _events(self):
        return [r["event"] for r in self.journal.read()]

    def _broker_record(self, pid, token):
        # (cycle 6) a broker record is joined to this operation through its plan
        from . import review_jobs as jobs
        root = Path(self.dispatcher.broker.storage.root)
        root.mkdir(parents=True, exist_ok=True)
        plan = {"job_id": "job-example-1", "attempt_id": "attempt-example-1",
                "operation_ids": self.op_ids}
        (root / "intent.json").write_bytes(jobs._bytes(plan))
        (root / "broker.json").write_text(json.dumps(
            {"invocation_digest": jobs.digest(plan), "broker_pid": pid,
             "process_start_token": token}))

    def test_item15_a_lease_that_never_left_reserved_is_a_confirmed_pre_grant_cut(self):
        for state in ("absent", "reserved", "cancelled"):
            with self.assertRaises(bwa.Hold) as caught:
                self._recover(state)
            self.assertEqual(caught.exception.code, "pre_grant_cut")
        self.assertEqual(self._events(), ["opened"])          # nothing written

    def test_item15_a_granted_lease_without_a_broker_record_is_never_a_pre_grant_cut(self):
        with self.assertRaises(bwa.Hold) as caught:
            self._recover("starting")
        self.assertNotEqual(caught.exception.code, "pre_grant_cut")
        self.assertEqual(self._events(), ["opened"])

    def test_item15_a_live_broker_identity_is_a_live_child_and_nothing_settles(self):
        info = bwa._proc_stat(os.getpid())
        self._broker_record(os.getpid(), info[2])
        with self.assertRaises(bwa.Hold) as caught:
            self._recover("starting")
        self.assertEqual(caught.exception.code, "launch_child_live")
        self.assertEqual(self._events(), ["opened"])

    def test_item15_a_dead_broker_identity_settles_to_unresolved(self):
        info = bwa._proc_stat(os.getpid())
        self._broker_record(os.getpid(), str(info[2]) + "0")     # same pid, other process
        outcome = self._recover("starting")
        self.assertEqual(self._events()[-1], "outcome")
        self.assertNotEqual(getattr(outcome, "result_status", None), "ok")

    def test_item15_an_unreadable_broker_record_is_an_error_not_absence(self):
        self._broker_record(1, "1")
        target = str(Path(self.dispatcher.broker.storage.root) / "broker.json")
        real = os.lstat

        def eio(path, *a, **k):
            if os.fspath(path) == target:
                raise OSError(errno.EIO, "injected")
            return real(path, *a, **k)
        with mock.patch.object(bwa.os, "lstat", side_effect=eio):
            with self.assertRaises(bwa.Hold) as caught:
                self._recover("starting")
        self.assertEqual(caught.exception.code, "recover_unresolved")
        self.assertEqual(self._events(), ["opened"])


class CancellationAcknowledgementItem13(tala.Fixture):
    """Item 13 at the real authority (server entry in-process, real client decoder):
    a cancellation of an attempt is ACKNOWLEDGED only once its tombstone committed,
    and only an acknowledgement lets recovery clear when it read no lease row."""

    def _remote(self):
        return self.remote(tala.InProcessTransport(self.config))

    def test_item13_the_remote_client_never_claims_in_process_reservations(self):
        self.assertFalse(getattr(self._remote(), "reservations_in_process", False))

    def test_item13_cancelling_an_absent_attempt_is_acknowledged_and_refuses_later_reserves(self):
        remote = self._remote()
        attempt = tala._att("attempt-absent")
        receipt = remote.release(attempt)
        self.assertFalse(receipt.ok)
        self.assertTrue(receipt.cancelled)
        # the attempt was MINTED (a crash between mint and reserve): its late reserve is
        # refused by the cancellation tombstone
        args, attempt, job = self.reserve_args(attempt)
        late = remote.reserve(attempt, job, **args)
        self.assertFalse(late.ok)
        self.assertEqual(late.hold.detail, "attempt_cancelled")
        self.assertIsNone(remote.get_lease(attempt))

    def test_item13_cancelling_a_reserved_attempt_is_acknowledged(self):
        remote = self._remote()
        attempt = tala._att("attempt-r")
        self.reserve(remote, attempt)
        receipt = remote.release(attempt)
        self.assertTrue(receipt.ok and receipt.cancelled)
        self.assertEqual(remote.get_lease(attempt).state, LeaseState.RELEASED)

    def test_item13_a_lost_reply_replays_with_the_same_acknowledgement(self):
        transport = tala.InProcessTransport(self.config)
        remote = self.remote(transport)
        attempt = tala._att("attempt-l")
        self.reserve(remote, attempt)
        transport.drop_replies = 1
        receipt = remote.release(attempt)
        self.assertTrue(receipt.ok and receipt.cancelled)

    def test_item13_a_malformed_acknowledgement_is_never_believed(self):
        attempt = tala._att("attempt-m")
        for result in (
                {"ok": False, "released": False, "lease": None,
                 "hold": {"cause": "not_found", "detail": ""}, "cancelled": False},
                {"ok": False, "released": False, "lease": None,
                 "hold": {"cause": "conflict", "detail": ""}, "cancelled": True}):
            with self.subTest(result=result):
                transport = tala.ScriptedTransport(
                    lambda request, result=result: self.forge(request, result=result))
                receipt = self.remote(transport, max_attempts=1).release(attempt)
                self.assertFalse(receipt.cancelled)
                self.assertEqual(receipt.hold.detail, "malformed_response")



def setUpModule():
    from tools.swarmharness.test_scheduler_fixture import SchedulerFixture
    global _scheduler_fixture
    _scheduler_fixture = SchedulerFixture()


def tearDownModule():
    _scheduler_fixture.close()

if __name__ == "__main__":
    unittest.main()
