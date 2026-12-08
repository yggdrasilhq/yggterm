"""Cycle 23 part P: acceptance and durability fixes (gate 8 items 1, 2, 3, 5, 6, 12, 13).

Every identity here is invented. Each test names the gate-8 item it answers.
"""

from __future__ import annotations

from contextlib import ExitStack
import errno
import hashlib
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from . import composer_review as cr
from . import durable_fs
from . import swarmconfig as sc
from . import test_composer_managed_dispatch as dispatch_tests
from .test_composer_managed_callsite import _ManagedRunBase


def _state_patches(st: Path) -> dict:
    return {"STATE": st, "OUTBOX": st / "outbox.jsonl", "MARKER": st / "dispatch.json",
            "REVIEWS": st / "reviews", "LOCK": st / "lock", "ATTEMPTS": st / "attempts.json",
            "HOLDS": st / "holds.jsonl", "LEDGER": st / "route.json",
            "OBSERVATIONS": st / "observations.jsonl", "NEEDS": st / "needs.json",
            "CURSORS": st / "cursors.json"}


class _Tick(_ManagedRunBase):
    """One managed tick over an EXISTING state directory (the next tick after an
    interruption), with the same fixture seams as ``_fresh_run``."""

    def _tick(self, state: Path, *, extra_patches=()):
        with ExitStack() as stack:
            stack.enter_context(mock.patch.multiple(cr, **_state_patches(state)))
            stack.enter_context(mock.patch.object(cr, "host_id", return_value="example-host"))
            stack.enter_context(mock.patch.object(cr, "select_route",
                                                  return_value=(self.selection, {}, 1)))
            stack.enter_context(mock.patch.object(cr, "post_board", return_value="fixture"))
            stack.enter_context(mock.patch.object(cr, "cooldown_active", return_value=None))
            stack.enter_context(mock.patch.object(cr, "resolve_transport",
                                                  side_effect=AssertionError("direct")))
            emit = stack.enter_context(mock.patch.object(cr, "_emit"))
            for patch in extra_patches:
                stack.enter_context(patch)
            rc = self._managed_main(self._stub_runner())
            marker = cr.read_marker()
        return rc, [c[0][0] for c in emit.call_args_list], marker


# --- item 1 (B2): a published, synced marker is never rolled back ------------------

class Item1PublishedMarkerIsKept(_Tick):

    def _interrupting_publish(self, when: str):
        real = durable_fs.publish_atomic_at

        def publish(dir_fd, name, data, *, mode=0o600, on_rename=None):
            if name != "dispatch.json" or b'"advisory-ok"' not in (
                    data if isinstance(data, bytes) else data.encode()):
                return real(dir_fd, name, data, mode=mode, on_rename=on_rename)
            if when == "after_sync":
                real(dir_fd, name, data, mode=mode, on_rename=on_rename)
                raise KeyboardInterrupt          # rename AND directory fsync completed

            def renamed_then_interrupted():
                if on_rename is not None:
                    on_rename()
                raise KeyboardInterrupt          # rename done, directory fsync not reached
            return real(dir_fd, name, data, mode=mode, on_rename=renamed_then_interrupted)
        return mock.patch.object(cr.durable_fs, "publish_atomic_at", side_effect=publish)

    def _interrupted(self, name: str, when: str):
        with self.assertRaises(KeyboardInterrupt):
            self._fresh_run(name, extra_patches=[self._interrupting_publish(when)])
        state = self.base / name
        marker = json.loads((state / "dispatch.json").read_text())
        intent = self._batch_dir(state) / cr._MANAGED_INTENT
        return state, marker, intent

    def test_item1_an_interrupt_after_the_synced_rename_keeps_marker_and_intent(self):
        state, marker, intent = self._interrupted("after-sync", "after_sync")
        self.assertEqual(marker["status"], "advisory-ok", marker)
        self.assertIn("acceptance", marker)
        self.assertTrue(intent.exists(), "the intent recovery verifies against was removed")
        # R1: the interrupted state is followed by recovery, which verifies the exact
        # kept marker and settles it as ACCEPTED (never released-unaccepted)
        with dispatch_tests.fixture_terminal_attempt():
            rc, emitted, after = self._tick(state)
        self.assertEqual(after.get("status"), "advisory-ok", emitted)
        self.assertEqual(after.get("acceptance"), marker["acceptance"])
        self.assertFalse(any(e.get("outcome") == "released_unaccepted" for e in emitted), emitted)

    def test_item1_an_interrupt_between_rename_and_sync_never_rolls_back(self):
        state, marker, intent = self._interrupted("before-sync", "before_sync")
        self.assertEqual(marker["status"], "advisory-ok", marker)
        self.assertTrue(intent.exists())

    def test_item1_only_a_confirmed_directory_sync_failure_retracts(self):
        calls = []
        real = cr._rollback_marker_exact_bytes
        with mock.patch.object(cr, "_rollback_marker_exact_bytes",
                               side_effect=lambda *a: (calls.append(a), real(*a))[1]):
            for exc in (KeyboardInterrupt(), SystemExit(1), RuntimeError("callback")):
                with self.subTest(exc=type(exc).__name__), tempfile.TemporaryDirectory() as d:
                    marker = Path(d) / "dispatch.json"
                    with mock.patch.object(cr, "MARKER", marker), \
                            mock.patch.object(cr.durable_fs, "publish_atomic_at",
                                              side_effect=self._after_rename(exc)), \
                            self.assertRaises(BaseException):
                        cr.write_marker({"status": "advisory-ok", "batch": "b"})
                    self.assertEqual(json.loads(marker.read_text())["status"], "advisory-ok")
            self.assertEqual(calls, [])
            with tempfile.TemporaryDirectory() as d:
                marker = Path(d) / "dispatch.json"
                with mock.patch.object(cr, "MARKER", marker), \
                        mock.patch.object(cr.durable_fs, "publish_atomic_at",
                                          side_effect=self._after_rename(
                                              durable_fs.PublishSyncFailed(errno.EIO, "x"))), \
                        self.assertRaises(OSError):
                    cr.write_marker({"status": "advisory-ok", "batch": "b"})
                self.assertEqual(json.loads(marker.read_text())["status"], "storage-uncommitted")
            self.assertEqual(len(calls), 1)

    @staticmethod
    def _after_rename(exc):
        def publish(dir_fd, name, data, *, mode=0o600, on_rename=None):
            os.write(os.open(name, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600, dir_fd=dir_fd),
                     data if isinstance(data, bytes) else data.encode())
            if on_rename is not None:
                on_rename()
            raise exc
        return publish

    def test_item1_publish_reports_a_failed_directory_sync_by_type(self):
        with tempfile.TemporaryDirectory() as d:
            fd = os.open(d, os.O_RDONLY | os.O_DIRECTORY)
            try:
                real = os.fsync
                seen = []

                def fsync(target):
                    seen.append(target)
                    if target == fd:
                        raise OSError(errno.EIO, "invented")
                    return real(target)
                with mock.patch.object(durable_fs.os, "fsync", side_effect=fsync), \
                        self.assertRaises(durable_fs.PublishSyncFailed):
                    durable_fs.publish_atomic_at(fd, "x", b"1")
                self.assertTrue((Path(d) / "x").exists())
            finally:
                os.close(fd)


# --- items 2 and 12: every acceptance lookup failure is Retryable -------------------

class Items2And12LookupFailuresAreRetryable(_Tick):

    def test_item2_a_mismatch_cannot_be_built_while_a_lookup_error_is_handled(self):
        def bypass():
            try:
                raise OSError(errno.EIO, "invented")
            except OSError:
                return cr.Mismatch("marker_outside_state")      # the named bypass shape
        with self.assertRaises(cr._LookupMismatchForbidden):
            bypass()
        # absence and oversize are content facts and stay allowed
        for exc in (FileNotFoundError(errno.ENOENT, "x"), cr._RecordOversize(errno.EFBIG, "x")):
            try:
                raise exc
            except OSError:
                self.assertIsInstance(cr.Mismatch("absent"), cr.Mismatch)

    def test_item2_the_classifier_never_turns_a_lookup_error_into_a_mismatch(self):
        import sqlite3
        from .auth_lease_authority import LeaseAuthorityUnavailable
        from . import broker_worker_adapter as bwa
        for exc in (OSError(errno.EIO, "x"), PermissionError(errno.EACCES, "x"),
                    cr._EvidenceUnreadable(errno.EIO, "x"), sqlite3.OperationalError("locked"),
                    LeaseAuthorityUnavailable("transport"), bwa.Hold("journal_unreadable"),
                    cr._LookupMismatchForbidden("x"), RuntimeError("unclassified")):
            with self.subTest(exc=type(exc).__name__):
                self.assertIsInstance(cr._acceptance_evidence_error(exc), cr.Retryable)
                self.assertIsInstance(cr._classify_recovery_or_verify_error(exc), cr.Retryable)
        self.assertIsInstance(cr._acceptance_evidence_error(ValueError("x")), cr.Mismatch)

    def _accepted_world(self, name):
        rc, emitted, marker, _f, state = self._fresh_run(name)
        self.assertEqual(rc, 0, emitted)
        return state, marker

    def _verify(self, state):
        with mock.patch.multiple(cr, **_state_patches(state)), \
                dispatch_tests.fixture_terminal_attempt():
            return cr._verify_attempt_evidence(
                state, {"batch": json.loads((state / "dispatch.json").read_text())["batch"],
                        "marker_path": state / "dispatch.json",
                        "receipt_authority": dispatch_tests.fixture_read_authority()},
                require=("accepted_attempt",))

    def test_item2_a_fault_at_every_lookup_of_the_acceptance_check_is_retryable(self):
        # RUNTIME sweep (not a static proof): an error injected at the n-th call of
        # every lookup primitive the acceptance check uses, for every n, is never a
        # Mismatch (which would retract the only acceptance).
        state, _marker = self._accepted_world("sweep")
        self.assertIsInstance(self._verify(state), cr.Verified)
        primitives = {
            "open": (cr.os, "open"), "stat": (cr.os, "stat"), "lstat": (cr.os, "lstat"),
            "fsync": (cr.os, "fsync"), "read": (cr.os, "read"), "fstat": (cr.os, "fstat"),
            "resolve": (Path, "resolve"),
        }
        exercised = {}
        for label, (owner, attr) in primitives.items():
            real = getattr(owner, attr)
            counter = {"n": 0}

            def counting(*a, **k):
                counter["n"] += 1
                return real(*a, **k)
            with mock.patch.object(owner, attr, counting):
                self._verify(state)
            total = counter["n"]
            exercised[label] = total
            for n in range(1, total + 1):
                calls = {"n": 0}

                def failing(*a, _n=n, **k):
                    calls["n"] += 1
                    if calls["n"] == _n:
                        raise OSError(errno.EIO, "invented lookup fault")
                    return real(*a, **k)
                with self.subTest(primitive=label, call=n), \
                        mock.patch.object(owner, attr, failing):
                    res = self._verify(state)
                    self.assertNotIsInstance(res, cr.Mismatch, (label, n, res))
        # the sweep is not vacuous: the check opens, fsyncs, reads and resolves
        for label in ("open", "fsync", "read", "resolve"):
            self.assertGreater(exercised[label], 0, (label, exercised))

    def test_item2_the_named_sites_are_retryable(self):
        state, marker = self._accepted_world("named")
        real_resolve = Path.resolve

        def resolve_fault(self_path, *a, **k):
            if self_path.name == "dispatch.json":
                raise OSError(errno.EIO, "invented")
            return real_resolve(self_path, *a, **k)
        with mock.patch.object(Path, "resolve", resolve_fault):
            self.assertIsInstance(self._verify(state), cr.Retryable)   # marker path
        review_dir = Path(marker["review_dir"]).name

        def dir_fault(self_path, *a, **k):
            if self_path.name == review_dir:
                raise OSError(errno.ESTALE, "invented")
            return real_resolve(self_path, *a, **k)
        with mock.patch.object(Path, "resolve", dir_fault):
            self.assertIsInstance(self._verify(state), cr.Retryable)   # artifact directory
        # legacy provenance: an unreadable cutover record is never "not legacy"
        authority = dispatch_tests.fixture_read_authority()
        with mock.patch.object(cr, "_format_cutover_record",
                               side_effect=OSError(errno.EIO, "invented")), \
                self.assertRaises(OSError):
            cr._legacy_operation(authority, "op-example", {"session": "s"})

    def test_item2_the_prepublication_binding_read_is_retryable(self):
        runner = mock.Mock(writes_managed_binding=True)
        with tempfile.TemporaryDirectory() as d:
            authority = mock.Mock(spec=cr.ManagedReceiptAuthority)
            with mock.patch.object(cr, "_evidence_root_of", return_value=Path(d)), \
                    mock.patch.object(cr, "_read_exact",
                                      side_effect=OSError(errno.EIO, "invented")), \
                    self.assertRaises(cr._BindingUnreadable):
                cr._acceptance_record(runner, authority, "b", "a" * 64)
        with mock.patch.object(cr, "_verify_attempt_evidence",
                               return_value=cr.Retryable("evidence_unreadable")), \
                self.assertRaises(cr._BindingUnreadable):
            cr._published_lease_binding_id({"operation_id": "op"})

    def _refusal_files(self, state):
        root = dispatch_tests._FixtureAuthority  # noqa: F841 - documents the authority in use
        return [p.name for p in state.rglob("refused-*.json")]

    def test_item12_a_transient_post_release_check_error_is_never_a_durable_refusal(self):
        for label, side in (("oserror", OSError(errno.EIO, "invented")),
                            ("authority", RuntimeError("authority outage"))):
            with self.subTest(label):
                calls = {"n": 0}

                def flaky(self_auth, term, **_current):
                    calls["n"] += 1
                    raise side
                with mock.patch.object(dispatch_tests._FixtureAuthority, "verify", flaky), \
                        mock.patch.object(cr, "_persist_refusal",
                                          side_effect=AssertionError("refusal persisted")):
                    rc, emitted, _m, _f, state = self._fresh_run(f"post-{label}")
                self.assertEqual(rc, 2)
                self.assertEqual(emitted[-1]["status"], "hold:managed-recovery-pending", emitted)
                self.assertTrue((self._batch_dir(state) / cr._MANAGED_INTENT).exists())

    def test_item12_a_refusal_is_persisted_only_after_a_confirmed_retry(self):
        # first answer Mismatch, the retry Verified: unstable evidence is never a
        # confirmed refusal; the tick holds pending with intent kept, nothing refused
        answers = iter([False, True])
        with mock.patch.object(dispatch_tests._FixtureAuthority, "verify",
                               lambda self_auth, term, **_c: next(answers)), \
                mock.patch.object(cr, "_persist_refusal",
                                  side_effect=AssertionError("refusal persisted")):
            rc, emitted, marker, _f, state = self._fresh_run("unstable")
        self.assertEqual(rc, 2, emitted)
        self.assertEqual(emitted[-1]["status"], "hold:managed-recovery-pending")
        self.assertTrue((self._batch_dir(state) / cr._MANAGED_INTENT).exists())
        # the same Mismatch twice: confirmed, the refusal is persisted
        persisted = []
        with mock.patch.object(dispatch_tests._FixtureAuthority, "verify",
                               lambda self_auth, term, **_c: False), \
                mock.patch.object(cr, "_persist_refusal",
                                  side_effect=lambda *a, **k: persisted.append(a) or True):
            rc, emitted, _m, _f, _s = self._fresh_run("confirmed")
        self.assertEqual(rc, 2)
        self.assertEqual(emitted[-1]["status"], "hold:managed-terminal-unverified")
        self.assertEqual(len(persisted), 1)

    def test_item12_confirmed_result_semantics(self):
        seq = iter([cr.Mismatch("a"), cr.Mismatch("b")])
        self.assertIsInstance(cr._confirmed_result(lambda: next(seq)), cr.Retryable)
        seq = iter([cr.Mismatch("a"), cr.Retryable("r")])
        self.assertIsInstance(cr._confirmed_result(lambda: next(seq)), cr.Retryable)
        seq = iter([cr.Mismatch("a"), cr.Mismatch("a")])
        self.assertEqual(cr._confirmed_result(lambda: next(seq)), cr.Mismatch("a"))

        def boom():
            raise OSError(errno.EIO, "invented")
        self.assertIsInstance(cr._confirmed_result(boom), cr.Retryable)


# --- item 5 (B3): a legacy writer cannot address the managed basis ------------------

class Item5ManagedGenerationOutbox(_Tick):

    def _legacy_writer_after_final_probe(self, state_box, appended):
        """Wrap ``write_marker`` so a legacy (unlocked) miner writes the miners'
        outbox AFTER the final fence (probe, scan and basis re-read) passed and
        before the acceptance commits: the window the launcher probe cannot close."""
        real = cr.write_marker

        def write_marker(payload):
            row = dict(self.proposal, title="a proposal a legacy miner wrote late")
            line = (json.dumps(row) + "\n").encode()
            with open(cr.OUTBOX, "ab") as f:               # no lock: a legacy writer
                f.write(line)
            appended.append(line)
            state_box["basis_at_commit"] = cr._basis_path(True).read_bytes()
            return real(payload)
        return mock.patch.object(cr, "write_marker", side_effect=write_marker)

    def test_item5_a_legacy_writer_after_the_final_probe_cannot_change_the_accepted_basis(self):
        box, appended = {}, []
        rc, emitted, marker, _f, state = self._fresh_run(
            "late-legacy", extra_patches=[self._legacy_writer_after_final_probe(box, appended)])
        self.assertEqual(rc, 0, emitted)
        self.assertEqual(marker["status"], "advisory-ok")
        self.assertTrue(appended, "the legacy writer never ran")
        # the INVARIANT: the basis the acceptance names is exactly the managed basis on
        # disk at (and after) the commit, whatever the legacy writer did
        mirror = state / cr.MANAGED_OUTBOX_NAME
        self.assertEqual(hashlib.sha256(box["basis_at_commit"]).hexdigest(),
                         marker["outbox_sha256"])
        self.assertEqual(hashlib.sha256(mirror.read_bytes()).hexdigest(),
                         marker["outbox_sha256"])
        self.assertNotIn(appended[0], mirror.read_bytes())
        self.assertIn(appended[0], (state / "outbox.jsonl").read_bytes())
        # and the legacy write is not lost: the next managed run mirrors it and the new
        # basis is a NEW batch (never replayed as already reviewed)
        rc2, emitted2, _m2 = self._tick(state)
        self.assertIn(appended[0], mirror.read_bytes())
        self.assertNotEqual(emitted2[-1].get("why"), "already-reviewed", emitted2)

    def test_item5_the_mirror_is_written_only_under_the_outbox_writer_lock(self):
        with tempfile.TemporaryDirectory() as d:
            st = Path(d)
            (st / "outbox.jsonl").write_bytes(b'{"a": 1}\n')
            held = []
            real_publish = durable_fs.publish_atomic

            def publish(path, data, *a, **k):
                held.append(bool(cr._HELD_OUTBOX_LOCKS))
                return real_publish(path, data, *a, **k)
            with mock.patch.multiple(cr, **_state_patches(st)), \
                    mock.patch.object(cr.durable_fs, "publish_atomic", side_effect=publish):
                self.assertIsNone(cr._mirror_managed_outbox())
                self.assertEqual(cr._HELD_OUTBOX_LOCKS, [])
            self.assertEqual(held, [True])
            self.assertEqual((st / cr.MANAGED_OUTBOX_NAME).read_bytes(), b'{"a": 1}\n')

    def test_item5_the_kernel_writes_only_the_miners_outbox(self):
        # the structural premise: no miner code path names the managed-generation file
        here = Path(cr.__file__).parent
        for name in ("composer.py", "composer-tick.py", "composer_discovery.py"):
            text = (here / name).read_text()
            self.assertNotIn(cr.MANAGED_OUTBOX_NAME, text, name)
            self.assertNotIn("managed-outbox", text, name)


# --- item 3 (B2): cutover repairs a torn recovery-ledger tail first -----------------

def _attempt_world():
    from .test_c5_classes import CutoverBindsOnlyUnambiguouslyCycle9
    return CutoverBindsOnlyUnambiguouslyCycle9


class Item3CutoverRepairsLedgerTailFirst(_attempt_world()):
    """The cutover world of the cycle-9 tests (inherited for its fixtures only)."""


for _name in [n for n in dir(Item3CutoverRepairsLedgerTailFirst)
              if n.startswith("test_") and not n.startswith("test_item3_")]:
    setattr(Item3CutoverRepairsLedgerTailFirst, _name, None)


def _ledger_path(world):
    return world.root / cr._RECOVERY_DIR / cr._RECOVERY_LEDGER_NAME


def test_item3_torn_tail_is_repaired_before_cutover_reads_kept_decisions(self):
    from .auth_run_lease import LeaseState
    from .test_c5_classes import _lease
    self.bound(row=_lease(LeaseState.RESERVED))
    self._current_kept_row()
    torn = b'{"schema":1,"batch":"b-example-1","outco'
    with open(_ledger_path(self), "ab") as f:
        f.write(torn)
    self._legacy("refused")
    self._cutover()                                   # pre-fix: _CutoverIncomplete
    raw = _ledger_path(self).read_bytes()
    self.assertTrue(raw.endswith(b"\n"))
    self.assertNotIn(torn, raw)
    repairs = (self.root / cr._RECOVERY_DIR / cr._RECOVERY_REPAIRS_NAME).read_text().splitlines()
    self.assertEqual(json.loads(repairs[-1])["truncated_sha256"], hashlib.sha256(torn).hexdigest())
    self.assertEqual(self.derive(), cr.ST_KEPT)
    self.assert_preserved(self.recover(), "hold:managed-legacy-decision-unidentified")


def test_item3_a_complete_corrupt_row_is_preserved_and_holds_by_name(self):
    from .auth_run_lease import LeaseState
    from .test_c5_classes import _lease
    self.bound(row=_lease(LeaseState.RESERVED))
    self._current_kept_row()
    corrupt = b'{"schema":1, not json at all}\n'
    with open(_ledger_path(self), "ab") as f:
        f.write(corrupt)
    self._legacy("refused")
    with self.assertRaises(cr._CutoverIncomplete):
        cr._format_cutover(self.authority)
    self.assertTrue(_ledger_path(self).read_bytes().endswith(corrupt))


def test_item3_every_ledger_reader_repairs_first(self):
    torn = b'{"outcome":"operator_reconcile_int'
    cr._record_recovery_decision(self.root, "b", "a" * 64, None, "x")
    with open(_ledger_path(self), "ab") as f:
        f.write(torn)
    self.assertFalse(cr._ledger_has(self.root, "rid", "operator_reconcile_intent"))
    self.assertTrue(_ledger_path(self).read_bytes().endswith(b"\n"))


Item3CutoverRepairsLedgerTailFirst.test_item3_torn_tail_is_repaired_before_cutover_reads_kept_decisions = \
    test_item3_torn_tail_is_repaired_before_cutover_reads_kept_decisions
Item3CutoverRepairsLedgerTailFirst.test_item3_a_complete_corrupt_row_is_preserved_and_holds_by_name = \
    test_item3_a_complete_corrupt_row_is_preserved_and_holds_by_name
Item3CutoverRepairsLedgerTailFirst.test_item3_every_ledger_reader_repairs_first = \
    test_item3_every_ledger_reader_repairs_first


class Item3DispatchJournalReaders(unittest.TestCase):
    def test_item3_a_torn_dispatch_journal_tail_is_repaired_before_it_is_judged(self):
        from . import broker_worker_adapter as bwa
        with tempfile.TemporaryDirectory() as d:
            op = Path(d) / "op-example"
            op.mkdir(mode=0o700)
            j = bwa.Journal(op / "journal.jsonl")
            j.append("opened")
            j.append("child_started")
            with open(op / "journal.jsonl", "ab") as f:
                f.write(b'{"seq":2,"prev":"')
            res = cr._journal_rows_result(op / "journal.jsonl", durable=True)
            self.assertIsInstance(res, cr.Verified, res)
            self.assertEqual(len(res.info), 2)
            # a complete corrupt row stays a content mismatch and is preserved
            with open(op / "journal.jsonl", "ab") as f:
                f.write(b"not json\n")
            self.assertIsInstance(cr._journal_rows_result(op / "journal.jsonl"), cr.Mismatch)
            self.assertTrue((op / "journal.jsonl").read_bytes().endswith(b"not json\n"))


# --- item 6 (B3): first use syncs through an established ancestor on every attempt ---

class Item6FirstUseFloor(unittest.TestCase):
    def test_item6_a_retry_after_an_unsynced_first_attempt_syncs_the_floor_entry(self):
        with tempfile.TemporaryDirectory() as d:
            base = Path(d) / "home"
            base.mkdir()
            state = base / "swarm"
            synced = []
            fail = {"on": True}

            def sync(path):
                synced.append(Path(path))
                if fail["on"] and Path(path) == base:
                    raise OSError(errno.EIO, "invented sync failure")
                return durable_fs.sync_dir(path)
            # attempt 1: creates the state directory, then its parent sync fails
            with self.assertRaises(OSError):
                durable_fs.make_dirs_durable(state / "config", stop_at=state, sync_dir_fn=sync)
            self.assertTrue(state.is_dir())
            # attempt 2 (retry): the visible state directory must NOT become the floor
            fail["on"] = False
            synced.clear()
            durable_fs.make_dirs_durable(state / "config", stop_at=state, sync_dir_fn=sync)
            self.assertIn(base, synced, "the state directory's entry was never made durable")

    def test_item6_accept_first_use_retry_syncs_the_state_entry(self):
        from . import brain_route_fixture as fx
        with tempfile.TemporaryDirectory() as d:
            parent = Path(d) / "home"
            parent.mkdir()
            state = parent / "swarm-state"
            cfg = fx.fixture_config()
            real = durable_fs.sync_dir
            synced, fail = [], {"on": True}

            def sync(path, **k):
                synced.append(Path(path))
                if fail["on"] and Path(path) == parent:
                    raise OSError(errno.EIO, "invented sync failure")
                return real(path, **k)
            with mock.patch.object(durable_fs, "sync_dir", side_effect=sync):
                with self.assertRaises(OSError):
                    sc.accept(cfg, proposed_by="owner", state_dir=state,
                              change_id=cfg["identity"]["change_id"])
                self.assertTrue(state.is_dir())
                fail["on"] = False
                synced.clear()
                receipt = sc.accept(cfg, proposed_by="owner", state_dir=state,
                                    change_id=cfg["identity"]["change_id"])
            self.assertEqual(receipt["decision"], "accepted", receipt)
            self.assertIn(parent, synced)

    def test_item6_the_walk_stops_at_an_established_ancestor(self):
        synced = []
        with tempfile.TemporaryDirectory() as d:
            leaf = Path(d) / "a" / "b"
            leaf.mkdir(parents=True)
            durable_fs.sync_through_established(leaf, sync_dir_fn=synced.append)
        # every directory owned by this user had its entry synced; the walk stopped
        # at the first ancestor that is not ours (or a mount root, or /)
        self.assertEqual(synced[0], leaf.parent)
        self.assertNotIn(Path("/"), synced[:-1])


# --- item 13 (N1): recovery reads the ENROLLED transcript directory -----------------

class Item13EnrolledProjectsDir(unittest.TestCase):
    def test_item13_the_enrolled_directory_is_pinned_on_the_authority(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d) / "evidence"
            root.mkdir(mode=0o700)
            store = mock.Mock(get_lease=mock.Mock(return_value=None), authority_path=root / "l")
            projects = cr.enrolled_claude_projects_dir(
                {"claude_config_dir": str(root / "claude-config")}, str(root))
            self.assertEqual(projects, root / "claude-config" / "projects")
            self.assertIsNone(cr.enrolled_claude_projects_dir(
                {"claude_config_dir": str(Path(d) / "elsewhere")}, str(root)))
            authority = cr.ManagedReceiptAuthority(root, store, claude_projects_dir=projects)
            self.assertEqual(cr._recovery_projects_dir(authority, {}), projects)
            # a binding cannot redirect a pinned authority, nor name a foreign directory
            self.assertEqual(cr._recovery_projects_dir(
                authority, {"claude_projects_dir": str(Path(d) / "x")}), projects)
            bare = cr.ManagedReceiptAuthority(root, store)
            self.assertIsNone(cr._recovery_projects_dir(
                bare, {"claude_projects_dir": str(Path(d) / "x")}))
            with self.assertRaises(ValueError):
                cr.ManagedReceiptAuthority(root, store, claude_projects_dir=Path(d) / "x")

    def test_item13_recovery_never_falls_back_to_the_home_default(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d) / "evidence"
            root.mkdir(mode=0o700)
            (root / "broker").mkdir(mode=0o700)
            store = mock.Mock(get_lease=mock.Mock(return_value=None), authority_path=root / "l")
            f = {"binding": {"operation_id": "op-1", "provider": "anthropic",
                             "session_id": "00000000-0000-4000-8000-000000000030",
                             "broker_root": str(root / "broker")},
                 "authority": cr.ManagedReceiptAuthority(root, store),
                 "batch_dir": root / "batch", "intent_sha256": "a" * 64,
                 "op_dir": root / "ops" / "op-1"}
            with mock.patch.object(cr, "claude_projects_dir",
                                   side_effect=AssertionError("home default searched")):
                dispatcher = cr._recovery_dispatcher(f)
                with self.assertRaises(ValueError):
                    dispatcher.readback(b"VERDICT x\n")

    def test_item13_the_production_entry_binds_the_enrolled_directory(self):
        import inspect
        from . import composer_managed_entry as cme
        source = inspect.getsource(cme.build_managed_dispatch)
        self.assertIn("claude_projects_dir=cr.enrolled_claude_projects_dir(", source)


def _production_recovery_base():
    from .test_composer_managed_assembly import ProductionTickRecoveryTests
    return ProductionTickRecoveryTests


class Item13InstalledCrashAfterRecordExit(_production_recovery_base()):
    """The INSTALLED tick (no injected dependency, no binding field supplied by the
    test): the controller dies after the job store recorded the reviewer's exit and
    before the outcome and native attestation were journalled. The reviewer's
    transcript is intact where the enrolled Claude CLI wrote it (the enrolled
    ``claude_config_dir/projects``); recovery must read it THERE."""

    def test_item13_recovery_after_record_exit_reads_the_enrolled_transcript(self):
        import sqlite3
        from .auth_run_lease import LeaseStore
        cfg = self._setup_tick()
        proc = self._run_real_tick(cfg)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        op_dir = list((self.dispatch_root / "ops").iterdir())[0]
        journal = op_dir / "journal.jsonl"
        lines = journal.read_bytes().splitlines(keepends=True)
        rows = [json.loads(line)["row"] for line in lines]
        attested = next(r for r in rows if r.get("event") == "native_attested")
        session = attested["session"]
        # the transcript is present ONLY under the enrolled config directory
        transcripts = list(self.claude_config.rglob(f"{session}.jsonl"))
        self.assertEqual(len(transcripts), 1)
        self.assertFalse((self.home / ".claude").exists())
        evidence = json.loads((op_dir / cr._TERMINAL_EVIDENCE).read_text())
        # the crash: journal ends at child_exited (record_exit done, nothing after it)
        cut = next(i for i, r in enumerate(rows) if r.get("event") == "child_exited") + 1
        journal.write_bytes(b"".join(lines[:cut]))
        (op_dir / cr._TERMINAL_EVIDENCE).unlink()
        with sqlite3.connect(self.store_path) as conn:
            conn.execute("UPDATE leases SET state = 'starting', terminal_ref = NULL "
                         "WHERE attempt_id = ?", (evidence["attempt_id"],))
            conn.commit()
        (self.composer_state / "dispatch.json").unlink()
        bdir = self._batch_dir()
        batch = bdir.name[len("batch-"):]
        (bdir / cr._MANAGED_INTENT).write_text(json.dumps(
            {"schema": 1, "request_sha256": evidence["request_sha256"], "intent_id": "i1",
             "binding": True}) + "\n")
        # exactly the fields the production assembly binds (no transcript directory)
        cr.write_managed_binding(self.dispatch_root, batch, {
            "schema": 1, "batch": batch, "intent_sha256": evidence["request_sha256"],
            "intent_id": "i1", "operation_id": evidence["operation_id"],
            "job_id": evidence["job_id"],
            "lease_job_id": LeaseStore(self.store_path).get_lease(evidence["attempt_id"]).job_id,
            "attempt_id": evidence["attempt_id"], "lease_binding_id": evidence["binding_id"],
            "store_root": str(list(self.state_root.glob("run-*"))[0] / "job"),
            "dispatch_root": str(self.dispatch_root), "broker_root": "",
            "session_id": session, "provider": "anthropic",
        })
        proc2 = self._run_real_tick(cfg)
        after = [json.loads(line)["row"] for line in journal.read_text().splitlines()]
        outcomes = [r for r in after if r.get("event") == "outcome"]
        self.assertEqual(len(outcomes), 1, proc2.stdout + proc2.stderr)
        attested_now = outcomes[0]["outcome"].get("attested") or {}
        # the native attestation was reconstructed from the ENROLLED transcript
        self.assertEqual(attested_now.get("provider"), "anthropic", outcomes[0])
        self.assertEqual(attested_now.get("model"), "claude-opus-5-5", outcomes[0])
        self.assertNotIn("unresolved", json.dumps(outcomes[0]), outcomes[0])


# the inherited base classes are used for their fixtures only: their own tests run in
# their own modules
for _cls in (Item13InstalledCrashAfterRecordExit,):
    for _name in [n for n in dir(_cls) if n.startswith("test_") and not n.startswith("test_item13_")]:
        setattr(_cls, _name, None)


def setUpModule():
    from tools.swarmharness.test_scheduler_fixture import SchedulerFixture
    global _scheduler_fixture
    _scheduler_fixture = SchedulerFixture()


def tearDownModule():
    _scheduler_fixture.close()


if __name__ == "__main__":
    unittest.main()
