"""Cycle-5 classes, one enforcing test group per class (every identity invented).

1   process identity: a recorded launch is (boot, process group, pid, start time);
    zombies and reaped groups are not running; settle once the group is gone.
2/3 acceptance binding: replay, the artifact reader and recovery clearing believe an
    acceptance only through the FULL verifier against the pinned authority, with every
    identifier naming the verified terminal attempt.
5   durability: every create/append in the closed set makes its directory entry
    durable (behavioural for the acquisition log, structural for the class).
7   config: agent-class accepts need a verified predecessor; a corrupt pointer is
    not confirmed absence.
8   authority: nested schemas validated before anything persists; the ledger keeps
    only a projection.
9   no host name reaches exception args (the lint covers the class).
11  managed presence probes are serialized.
15  recovery-ledger torn tails are repaired under the lock, crash-safe.
"""

from __future__ import annotations

import ast
import errno
import hashlib
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import uuid
from unittest import mock
from types import SimpleNamespace

from . import broker_worker_adapter as bwa
from . import composer_managed_entry as cme
from . import composer_review as cr
from . import swarmconfig as sc
from . import test_auth_lease_authority as tala
from . import test_composer_managed_callsite as callsite
from . import test_composer_managed_dispatch as dispatch_tests
from . import test_composer_managed_runner as rt
from .auth_run_lease import LeaseState
from .dispatch_testkit import call_name as _call_name

HERE = Path(__file__).resolve().parent


# ======================================================================== item 1
class ProcessIdentityItem1(unittest.TestCase):
    OP = "00000000-0000-4000-8000-0000000000c1"

    def setUp(self):
        base = Path(tempfile.mkdtemp(prefix="c5-identity-"))
        self.addCleanup(lambda: subprocess.run(["rm", "-rf", str(base)]))
        self.root = base / "evidence"
        (self.root / "ops" / self.OP).mkdir(parents=True, mode=0o700)
        os.chmod(self.root, 0o700)
        os.chmod(self.root / "ops", 0o700)
        self.journal = bwa.Journal(self.root / "ops" / self.OP / "journal.jsonl")
        self.op_ids = {"intent": str(uuid.uuid4()), "authorize": str(uuid.uuid4()),
                       "start": str(uuid.uuid4())}
        self.journal.append("opened", requested={}, fingerprint="f" * 64,
                            operation_ids=self.op_ids)
        self.dispatcher = bwa.Dispatcher.for_recovery(self.root)

    def _record(self, pid, *, token=None, boot=None, group=None, plan_ids=None):
        """broker.json + the broker plan it names (cycle 6: a record is joined to THIS
        operation's ids through its invocation digest before it decides liveness)."""
        from . import review_jobs as jobs
        info = bwa._proc_stat(pid)
        root = Path(self.dispatcher.broker.storage.root)
        root.mkdir(parents=True, exist_ok=True)
        plan = {"job_id": "job-example-1", "attempt_id": "attempt-example-1",
                "operation_ids": plan_ids if plan_ids is not None else self.op_ids}
        (root / "intent.json").write_bytes(jobs._bytes(plan))
        (root / "broker.json").write_text(json.dumps({
            "invocation_digest": jobs.digest(plan),
            "broker_pid": pid,
            "process_start_token": token if token is not None else (info[2] if info else "1"),
            "boot_id": boot if boot is not None else bwa._boot_id(),
            "process_group": group if group is not None else pid}))

    def _recover(self):
        return self.dispatcher.recover(self.OP, wait_timeout=1, store=None,
                                       authority_state="starting")

    def _events(self):
        return [r["event"] for r in self.journal.read()]

    def _spawn(self, script):
        proc = subprocess.Popen(["/bin/sh", "-c", script], start_new_session=True)
        self.addCleanup(self._reap, proc)
        return proc

    @staticmethod
    def _reap(proc):
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            pass
        try:
            proc.wait(timeout=5)
        except Exception:
            pass

    def _until_zombie(self, pid):
        for _ in range(500):
            info = bwa._proc_stat(pid)
            if info is not None and info[0] == "Z":
                return info
            time.sleep(0.01)
        self.fail("leader never became a zombie")


    def test_a_zombie_leader_with_an_empty_group_settles(self):
        proc = self._spawn("exit 0")
        info = self._until_zombie(proc.pid)            # unreaped: the pid is still held
        self._record(proc.pid, token=info[2])
        outcome = self._recover()
        self.assertEqual(self._events()[-1], "outcome")
        self.assertEqual(outcome.result_status, "unresolved")

    def test_a_zombie_leader_with_a_running_member_is_still_live(self):
        proc = self._spawn("sleep 30 & exit 0")
        info = self._until_zombie(proc.pid)
        self._record(proc.pid, token=info[2])
        with self.assertRaises(bwa.Hold) as caught:
            self._recover()
        self.assertEqual(caught.exception.code, "launch_child_live")
        self.assertEqual(self._events(), ["opened"])

    def test_a_reaped_group_settles(self):
        proc = self._spawn("exit 0")
        info = self._until_zombie(proc.pid)
        proc.wait()
        self._record(proc.pid, token=info[2])
        self.assertEqual(self._recover().result_status, "unresolved")

    def test_a_recorded_boot_that_ended_settles_even_with_the_pid_present(self):
        self._record(os.getpid(), boot="00000000-invented-boot")
        self.assertEqual(self._recover().result_status, "unresolved")

    def test_a_running_leader_is_live(self):
        proc = self._spawn("sleep 30")
        for _ in range(200):
            if bwa._proc_stat(proc.pid) is not None:
                break
            time.sleep(0.01)
        self._record(proc.pid)
        with self.assertRaises(bwa.Hold) as caught:
            self._recover()
        self.assertEqual(caught.exception.code, "launch_child_live")

    def test_unknown_group_visibility_never_settles(self):
        proc = self._spawn("exit 0")
        info = self._until_zombie(proc.pid)
        self._record(proc.pid, token=info[2])
        with mock.patch.object(bwa, "_group_running", return_value=None):
            with self.assertRaises(bwa.Hold) as caught:
                self._recover()
        self.assertEqual(caught.exception.code, "child_identity_unverifiable")
        self.assertEqual(self._events(), ["opened"])

    def test_a_started_child_without_a_recorded_group_is_an_identity_error(self):
        # without its group a missing group would read as "empty": refuse instead
        self.journal.append("child_started", child={"pid": os.getpid(),
                                                     "starttime": bwa._proc_stat(os.getpid())[2],
                                                     "boot_id": bwa._boot_id(),
                                                     "operation_id": self.OP},
                            broker_evidence=str(self.root))
        with self.assertRaises(bwa.Hold) as caught:
            self._recover()
        self.assertIn(caught.exception.code, ("broker_worker_adapter:invalid_child_identity",
                                              "recover_unresolved"))
        self.assertNotIn("outcome", self._events())

    # cycle 5b: after child_started, a reused pid settles only once the ORIGINAL group
    # is gone; a missing or corrupt pre-start identity holds, never reads as gone.
    def _started(self, child):
        self.journal.append("child_started", child=dict(child, operation_id=self.OP),
                            broker_evidence=str(self.root))

    def test_a_reused_pid_with_live_original_group_members_never_settles(self):
        member = self._spawn("sleep 30")          # the ORIGINAL group's surviving member
        for _ in range(200):
            if bwa._proc_stat(member.pid) is not None:
                break
            time.sleep(0.01)
        holder = os.getpid()                      # another process now holds the pid
        self._started({"pid": holder, "starttime": "1", "pgid": member.pid,
                       "boot_id": bwa._boot_id()})
        with self.assertRaises(bwa.Hold) as caught:
            self.dispatcher.recover(self.OP, wait_timeout=0.3, store=None,
                                    authority_state="starting")
        self.assertEqual(caught.exception.code, "recovery_hold")
        self.assertNotIn("outcome", self._events())

    def test_a_reused_pid_settles_once_the_original_group_is_gone(self):
        ended = subprocess.Popen(["true"], start_new_session=True)
        ended.wait()
        self._started({"pid": os.getpid(), "starttime": "1", "pgid": ended.pid,
                       "boot_id": bwa._boot_id()})
        outcome = self.dispatcher.recover(self.OP, wait_timeout=1, store=None,
                                          authority_state="starting")
        self.assertEqual(outcome.result_status, "unresolved")
        self.assertIn("recorded_child_pid_reused", outcome.reasons)

    def test_a_missing_or_corrupt_pre_start_identity_holds(self):
        root = Path(self.dispatcher.broker.storage.root)
        root.mkdir(parents=True, exist_ok=True)
        for content in ('{"torn', '[]', json.dumps({"broker_pid": os.getpid()}),
                        json.dumps({"broker_pid": "x", "process_start_token": "1"})):
            with self.subTest(content=content):
                (root / "broker.json").write_text(content)
                with self.assertRaises(bwa.Hold) as caught:
                    self._recover()
                self.assertEqual(caught.exception.code, "launch_identity_unverifiable")
                self.assertEqual(self._events(), ["opened"])     # nothing settled

    # cycle 5c: a malformed identity field (an empty boot id above all) holds; it is
    # never read as "a different boot" and never settles as gone.
    def test_a_malformed_started_identity_holds_without_an_outcome(self):
        own = bwa._proc_stat(os.getpid())
        good = {"pid": os.getpid(), "starttime": own[2], "pgid": own[1],
                "boot_id": bwa._boot_id()}
        for bad in ({"boot_id": ""}, {"boot_id": "not a boot id"}, {"starttime": "abc"},
                    {"pgid": 0}, {"boot_id": 7}):
            with self.subTest(bad=bad):
                self.setUp()
                self._started(dict(good, **bad))
                with self.assertRaises(bwa.Hold) as caught:
                    self.dispatcher.recover(self.OP, wait_timeout=0.2, store=None,
                                            authority_state="starting")
                self.assertIn(caught.exception.code,
                              ("broker_worker_adapter:invalid_child_identity",
                               "recover_unresolved"))
                self.assertNotIn("outcome", self._events())

    def test_a_malformed_pre_start_identity_of_a_live_process_holds(self):
        own = bwa._proc_stat(os.getpid())
        for boot in ("", "not a boot id"):
            with self.subTest(boot=boot):
                self._record(os.getpid(), token=own[2], boot=boot, group=own[1])
                # (the helper treats a falsy boot as "current": write it explicitly)
                root = Path(self.dispatcher.broker.storage.root)
                meta = json.loads((root / "broker.json").read_text())
                meta["boot_id"] = boot
                (root / "broker.json").write_text(json.dumps(meta))
                with self.assertRaises(bwa.Hold) as caught:
                    self._recover()
                self.assertEqual(caught.exception.code, "launch_identity_unverifiable")
                self.assertEqual(self._events(), ["opened"])


# ===================================================================== items 2/3
class _RealAcceptedWorld(callsite._CallsiteBase):
    """One REAL managed dispatch through enrollment, the factory-built authority and
    main: the marker it publishes carries the full acceptance."""

    def accepted(self, live_patch=None, build_patch=None):
        world = rt.ComposerManagedRunnerTests("test_verified_exit_real_child_releases_exactly_once")
        world.setUp()
        self.addCleanup(world.doCleanups)
        os.chmod(world.worker.base, 0o700)
        home = mock.patch.dict(os.environ, {"HOME": str(world.worker.base)})
        home.start()
        self.addCleanup(home.stop)
        captured = {}

        def capture(runner, request, selection, receipt_authority=None):
            captured["request"] = request
            return None, None, 99

        with mock.patch.object(cr, "_run_managed_review", side_effect=capture):
            cr.main(managed_review=lambda request: None,
                    receipt_authority=cr.ManagedReceiptAuthority.__new__(cr.ManagedReceiptAuthority))
        ctx = world._prepare_context(captured["request"])
        ctx.pop("authorize")
        lease_file = Path(world.last_lease.authority_path)
        lease_file.chmod(0o600)
        st = os.stat(lease_file)
        world.last_lease.bind_identity((st.st_dev, st.st_ino))
        enrollment = world.worker.base / "enrollment.json"
        self._write_enrollment(enrollment, lease_authority_path=str(lease_file),
                               dispatch_root=str(ctx["dispatcher"].root.parent))
        def build():
            return cme.build_managed_dispatch(
                {"enrollment_path": str(enrollment)},
                dependencies=cme.ManagedDependencies(
                    prepare=lambda _req: dict(ctx), native_decoder=world._decode_native,
                    producer=rt._STACK_PRODUCER, verifier=rt._STACK_VERIFIER,
                    allow_local_lease_authority=True))
        if build_patch is not None:
            with build_patch:
                self.built_hold = build()
            self.world, self.ctx = world, ctx
            return None
        built = build()
        self.world, self.built, self.ctx = world, built, ctx
        if live_patch is not None:
            with live_patch:
                self.live_rc = cr.main(managed_review=built.runner,
                                       receipt_authority=built.receipt_authority)
            return cr.read_marker()
        rc = cr.main(managed_review=built.runner, receipt_authority=built.receipt_authority)
        self.assertEqual(rc, 0, cr._emit.call_args_list[-3:])
        return cr.read_marker()

    def replay(self):
        cr._emit.reset_mock()
        rc = cr.main(managed_review=self.built.runner,
                     receipt_authority=self.built.receipt_authority)
        return rc, cr._emit.call_args[0][0]


class AcceptanceBindingItems2And3(_RealAcceptedWorld):
    def test_the_acceptance_names_the_whole_terminal_attempt(self):
        marker = self.accepted()
        acceptance = marker["acceptance"]
        self.assertEqual(set(acceptance), cr._ACCEPTANCE_KEYS)
        self.assertEqual(acceptance["attempt_id"], marker["attempt_id"])
        self.assertEqual(acceptance["attempt_id"], marker["artifacts"]["attempt_id"])
        self.assertEqual(acceptance["batch_dir"], marker["review_dir"])
        self.assertEqual(acceptance["outbox_sha256"], marker["outbox_sha256"])
        lease = self.world.last_lease.get_lease(self.world.last_attempt)
        self.assertEqual(lease.state, LeaseState.RELEASED)
        self.assertEqual(acceptance["terminal_digest"], lease.terminal_ref)

    def test_replay_runs_the_full_verifier_against_the_pinned_authority(self):
        self.accepted()
        rc, last = self.replay()
        self.assertEqual((rc, last.get("why")), (0, "already-reviewed"))
        # the enrolled lease authority unavailable: never success
        with mock.patch.object(self.built.receipt_authority.lease_store, "get_lease",
                               side_effect=OSError(errno.EIO, "invented outage")):
            rc, last = self.replay()
        self.assertNotEqual(rc, 0)
        self.assertNotEqual(last.get("why"), "already-reviewed")
        # the job-store exit receipt unavailable: never success
        with mock.patch.object(cr, "verify_job_exit_and_captures",
                               return_value=(False, "waiter_receipt_unverified",
                                             "missing_reaped_exit", None)):
            rc, last = self.replay()
        self.assertEqual(last["status"], "hold:managed-reconciliation")

    def test_replay_without_a_capture_seal_file_is_not_already_reviewed(self):
        self.accepted()
        # the sealed stderr capture of THIS attempt (named by its journal)
        ops = self.ctx["dispatcher"].root
        journal = next(ops.glob("*/journal.jsonl"))
        started = bwa.Journal(journal).last("child_started")
        (Path(started["broker_evidence"]) / "stderr").unlink()
        rc, last = self.replay()
        self.assertEqual(last["status"], "hold:managed-reconciliation")

    def test_the_artifact_reader_requires_the_authority_and_a_matching_acceptance(self):
        marker = self.accepted()
        authority = self.built.receipt_authority
        text = cr.read_managed_artifact("verdict.json", state_root=cr.STATE,
                                        receipt_authority=authority)
        self.assertIn(marker["batch"], text)
        with self.assertRaisesRegex(ValueError, "authority_unpinned"):
            cr.read_managed_artifact("verdict.json", state_root=cr.STATE)
        # a marker accepting one attempt can never read another attempt's artifacts
        forged = dict(marker, artifacts=dict(marker["artifacts"], attempt_id="another-attempt"))
        cr.MARKER.write_text(json.dumps(forged))
        with self.assertRaises((OSError, ValueError)):
            cr.read_managed_artifact("verdict.json", state_root=cr.STATE,
                                     receipt_authority=authority)
        # ... nor return a verdict from a marker with no managed acceptance
        cr.MARKER.write_text(json.dumps({k: v for k, v in marker.items() if k != "acceptance"}))
        with self.assertRaises((OSError, ValueError)):
            cr.read_managed_artifact("verdict.json", state_root=cr.STATE,
                                     receipt_authority=authority)

    def test_consistently_forged_outbox_digest_is_not_covered_by_the_verified_request(self):
        # cycle 5b: both marker copies of the outbox digest altered together; the
        # verified terminal attempt's REQUEST still names the original outbox
        marker = self.accepted()
        cr.OUTBOX.write_bytes(cr.OUTBOX.read_bytes() + b"\n")       # same batch, new bytes
        forged_outbox = hashlib.sha256(cr.OUTBOX.read_bytes()).hexdigest()
        forged = dict(marker, outbox_sha256=forged_outbox,
                      acceptance=dict(marker["acceptance"], outbox_sha256=forged_outbox))
        cr.MARKER.write_text(json.dumps(forged))
        rc, last = self.replay()
        self.assertNotEqual(last.get("why"), "already-reviewed")
        self.assertEqual(last["status"], "hold:managed-reconciliation")
        with self.assertRaises((OSError, ValueError)):
            cr.read_managed_artifact("verdict.json", state_root=cr.STATE,
                                     receipt_authority=self.built.receipt_authority)

    def test_consistently_forged_batch_dir_is_not_covered_by_the_verified_request(self):
        # both copies of the batch directory moved together, with the attempt's
        # artifacts copied there byte for byte: still not the request's batch dir
        marker = self.accepted()
        import shutil
        moved = Path("elsewhere") / Path(marker["review_dir"]).name
        shutil.copytree(cr.STATE / marker["review_dir"], cr.STATE / moved)
        forged = dict(marker, review_dir=str(moved),
                      acceptance=dict(marker["acceptance"], batch_dir=str(moved)))
        cr.MARKER.write_text(json.dumps(forged))
        with self.assertRaisesRegex(ValueError, "acceptance_request_inputs_mismatch"):
            cr.read_managed_artifact("verdict.json", state_root=cr.STATE,
                                     receipt_authority=self.built.receipt_authority)
        rc, last = self.replay()
        self.assertNotEqual(last.get("why"), "already-reviewed")
        # recovery clearing uses the same barrier
        binding = {"operation_id": marker["acceptance"]["operation_id"],
                   "job_id": marker["acceptance"]["job_id"],
                   "attempt_id": marker["acceptance"]["attempt_id"],
                   "lease_binding_id": marker["acceptance"]["lease_binding_id"],
                   "intent_sha256": marker["acceptance"]["request_sha256"]}
        self.assertFalse(cr._accepted_durably(marker["batch"], binding,
                                              self.built.receipt_authority,
                                              marker["acceptance"]["terminal_digest"]))
        cr.MARKER.write_text(json.dumps(marker))
        self.assertTrue(cr._accepted_durably(marker["batch"], binding,
                                             self.built.receipt_authority,
                                             marker["acceptance"]["terminal_digest"]))

    def test_an_artifact_replaced_with_its_marker_digest_is_refused(self):
        # cycle 5c item 3: artifact bytes are checked against the VERIFIED terminal
        # evidence, never against the digest the editable marker carries
        marker = self.accepted()
        attempt_dir = (cr.STATE / marker["review_dir"] / "private-evidence" / "attempts"
                       / marker["attempt_id"])
        key = {"verdict.md": "verdict_md_sha256", "verdict.json": "verdict_json_sha256",
               "native-session.json": "native_session_sha256"}
        forged_bytes = {
            "verdict.md": None,          # a well-formed verdict saying something else
            "verdict.json": None,
            "native-session.json": b'{"session": "invented-other-session"}\n'}
        original = {name: (attempt_dir / name).read_bytes() for name in key
                    if (attempt_dir / name).exists()}
        md = original["verdict.md"].decode()
        forged_bytes["verdict.md"] = md.replace(" defer ", " accept ").replace(
            " accept ", " rebut ", 1).encode() if (" defer " in md or " accept " in md) \
            else md.encode() + b"\n"
        vj = json.loads(original["verdict.json"])
        vj["counts"] = {k: (v + 1 if isinstance(v, int) else v) for k, v in vj["counts"].items()}
        forged_bytes["verdict.json"] = (json.dumps(vj, indent=1) + "\n").encode()
        for name in original:
            with self.subTest(artifact=name):
                (attempt_dir / name).write_bytes(forged_bytes[name])
                forged = dict(marker, artifacts=dict(
                    marker["artifacts"], **{key[name]: hashlib.sha256(forged_bytes[name]).hexdigest()}))
                cr.MARKER.write_text(json.dumps(forged))
                with self.assertRaises((OSError, ValueError)):
                    cr.read_managed_artifact(name if name != "native-session.json" else "verdict.md",
                                             state_root=cr.STATE,
                                             receipt_authority=self.built.receipt_authority)
                rc, last = self.replay()
                self.assertNotEqual(last.get("why"), "already-reviewed")
                (attempt_dir / name).write_bytes(original[name])
                cr.MARKER.write_text(json.dumps(marker))
        rc, last = self.replay()
        self.assertEqual(last.get("why"), "already-reviewed")      # restored: verifies

    def _attempt_dir(self, marker):
        return (cr.STATE / marker["review_dir"] / "private-evidence" / "attempts"
                / marker["attempt_id"])

    def test_verdict_json_is_rederived_canonically_route_and_fields_included(self):
        # cycle 5d item 3: a changed route identity or an added claim in verdict.json
        # is refused whatever the marker digest says
        marker = self.accepted()
        path = self._attempt_dir(marker) / "verdict.json"
        original = path.read_bytes()
        vj = json.loads(original)
        forged_route = dict(vj, route=dict(vj["route"], model="invented-other-model"))
        added = dict(vj, extra_claim="invented additional claim")
        reordered = json.dumps(vj, indent=2).encode() + b"\n"   # same content, other bytes
        for label, data in (("route", (json.dumps(forged_route, sort_keys=True, indent=1) + "\n").encode()),
                            ("added field", (json.dumps(added, sort_keys=True, indent=1) + "\n").encode()),
                            ("non-canonical bytes", reordered)):
            with self.subTest(label):
                path.write_bytes(data)
                cr.MARKER.write_text(json.dumps(dict(marker, artifacts=dict(
                    marker["artifacts"], verdict_json_sha256=hashlib.sha256(data).hexdigest()))))
                with self.assertRaises((OSError, ValueError)):
                    cr.read_managed_artifact("verdict.json", state_root=cr.STATE,
                                             receipt_authority=self.built.receipt_authority)
                rc, last = self.replay()
                self.assertNotEqual(last.get("why"), "already-reviewed")
        path.write_bytes(original)
        # the request's private route record itself forged (and verdict.json made
        # consistent with it): refused, the record's route digest does not match
        route_path = (cr.STATE / marker["review_dir"] / "private-evidence"
                      / cr._route_evidence_name(marker["acceptance"]["request_sha256"]))
        route = json.loads(route_path.read_bytes())
        forged_route_obj = dict(route, model="invented-other-model")
        route_path.write_bytes(json.dumps(forged_route_obj, sort_keys=True).encode())
        consistent = (json.dumps(dict(vj, route=forged_route_obj), sort_keys=True, indent=1)
                      + "\n").encode()
        path.write_bytes(consistent)
        cr.MARKER.write_text(json.dumps(dict(marker, artifacts=dict(
            marker["artifacts"], verdict_json_sha256=hashlib.sha256(consistent).hexdigest()))))
        with self.assertRaises((OSError, ValueError)):
            cr.read_managed_artifact("verdict.json", state_root=cr.STATE,
                                     receipt_authority=self.built.receipt_authority)

    def test_the_bytes_returned_are_the_bytes_verified(self):
        # cycle 5d item 18: a replacement between reads can never make the reader
        # return bytes other than the ones it checked against the verified evidence
        marker = self.accepted()
        md_path = self._attempt_dir(marker) / "verdict.md"
        original = md_path.read_bytes()
        forged = original.replace(b"VERDICT", b"VERDICT", 1) + b"invented extra line\n"
        cr.MARKER.write_text(json.dumps(dict(marker, artifacts=dict(
            marker["artifacts"], verdict_md_sha256=hashlib.sha256(forged).hexdigest()))))
        real = cr._read_capped
        reads = {"n": 0}

        def swapping_read(path, cap, **kw):
            if Path(path).name == "verdict.md":
                reads["n"] += 1
                if reads["n"] <= 4:
                    # forged for every read the old reader did before its separate
                    # verification read (two per barrier phase), original after that
                    return forged
            return real(path, cap, **kw)
        with mock.patch.object(cr, "_read_capped", side_effect=swapping_read):
            try:
                returned = cr.read_managed_artifact(
                    "verdict.md", state_root=cr.STATE,
                    receipt_authority=self.built.receipt_authority).encode()
            except (OSError, ValueError):
                returned = None
        self.assertNotEqual(returned, forged)
        self.assertIn(returned, (None, original))

    def test_the_native_session_is_required_and_verified_on_every_path(self):
        # cycle 6 item 4: no marker digest for the native session = not accepted; a
        # corrupt or missing session file = not accepted (reader, replay, recovery)
        marker = self.accepted()
        session_path = self._attempt_dir(marker) / "native-session.json"
        original = session_path.read_bytes()
        binding = {"operation_id": marker["acceptance"]["operation_id"],
                   "job_id": marker["acceptance"]["job_id"],
                   "attempt_id": marker["acceptance"]["attempt_id"],
                   "lease_binding_id": marker["acceptance"]["lease_binding_id"],
                   "intent_sha256": marker["acceptance"]["request_sha256"]}
        stripped = dict(marker, artifacts={k: v for k, v in marker["artifacts"].items()
                                           if k != "native_session_sha256"})
        for label, marker_value, file_bytes in (
                ("digest removed", stripped, original),
                ("file missing", marker, None),
                ("file corrupt", stripped, b'{"session": "invented-other"}\n')):
            with self.subTest(label):
                cr.MARKER.write_text(json.dumps(marker_value))
                if file_bytes is None:
                    session_path.unlink()
                else:
                    session_path.write_bytes(file_bytes)
                with self.assertRaises((OSError, ValueError)):
                    cr.read_managed_artifact("verdict.md", state_root=cr.STATE,
                                             receipt_authority=self.built.receipt_authority)
                rc, last = self.replay()
                self.assertNotEqual(last.get("why"), "already-reviewed")
                self.assertFalse(cr._accepted_durably(
                    marker["batch"], binding, self.built.receipt_authority,
                    marker["acceptance"]["terminal_digest"]))
                session_path.write_bytes(original)
                cr.MARKER.write_text(json.dumps(marker))

    def _legacy_binding(self, marker):
        return {"operation_id": marker["acceptance"]["operation_id"],
                "job_id": marker["acceptance"]["job_id"],
                "attempt_id": marker["acceptance"]["attempt_id"],
                "lease_binding_id": marker["acceptance"]["lease_binding_id"],
                "intent_sha256": marker["acceptance"]["request_sha256"]}

    def _as_legacy_v1(self, marker):
        """The pre-native-session format: no artifacts version, no session digest,
        no session artifact (the journal still attests the session)."""
        return dict(marker, artifacts={k: v for k, v in marker["artifacts"].items()
                                       if k not in ("version", "native_session_sha256")})

    def _assert_refused_everywhere(self, marker):
        rc, last = self.replay()
        self.assertNotEqual(last.get("why"), "already-reviewed", last)
        self.assertNotEqual(rc, 0)
        with self.assertRaises((OSError, ValueError)):
            cr.read_managed_artifact("verdict.md", state_root=cr.STATE,
                                     receipt_authority=self.built.receipt_authority)
        self.assertFalse(cr._accepted_durably(
            marker["batch"], self._legacy_binding(marker), self.built.receipt_authority,
            marker["acceptance"]["terminal_digest"]))

    def test_item14_a_downgraded_current_acceptance_is_refused(self):
        # a marker stripped of its version and session digest, with its session file
        # deleted, is not an acceptance: no pre-session format is accepted
        marker = self.accepted()
        (self._attempt_dir(marker) / "native-session.json").unlink()
        cr.MARKER.write_text(json.dumps(self._as_legacy_v1(marker)))
        self._assert_refused_everywhere(marker)

    def test_cycle16_a_transient_artifact_read_error_is_retryable(self):
        # gate-6 item 2: an artifact READ error is never "missing": retryable on every
        # path; only confirmed absence stays a non-acceptance
        marker = self.accepted()
        binding = {"operation_id": marker["acceptance"]["operation_id"],
                   "job_id": marker["acceptance"]["job_id"],
                   "attempt_id": marker["acceptance"]["attempt_id"],
                   "lease_binding_id": marker["acceptance"]["lease_binding_id"],
                   "intent_sha256": marker["acceptance"]["request_sha256"]}
        args = (marker["batch"], binding, self.built.receipt_authority,
                marker["acceptance"]["terminal_digest"])
        real = cr._read_exact

        def eio(path, cap, **kw):
            if Path(path).name == "verdict.md":
                raise OSError(errno.EIO, "invented transient read error")
            return real(path, cap, **kw)
        with mock.patch.object(cr, "_read_exact", side_effect=eio):
            self.assertIs(cr._accepted_durably(*args), cr.ACCEPTANCE_UNVERIFIABLE)
            with self.assertRaises(OSError):
                cr.read_managed_artifact("verdict.md", state_root=cr.STATE,
                                         receipt_authority=self.built.receipt_authority)
            rc, last = self.replay()
            self.assertEqual(last.get("status"), "hold:storage-failure")
        self.assertTrue(cr._accepted_durably(*args))                     # recovers
        md = self._attempt_dir(marker) / "verdict.md"
        saved = md.read_bytes()
        md.unlink()                                                      # confirmed absent
        self.assertIs(cr._accepted_durably(*args), False)
        md.write_bytes(saved)

    def test_cycle17_a_transient_stream_read_error_is_retryable(self):
        # delta-16 item 2: EIO on the captured stdout or stderr is unverifiable
        # (the intent is kept, recovery pending), and the retry verifies
        marker = self.accepted()
        args = (marker["batch"], {
            "operation_id": marker["acceptance"]["operation_id"],
            "job_id": marker["acceptance"]["job_id"],
            "attempt_id": marker["acceptance"]["attempt_id"],
            "lease_binding_id": marker["acceptance"]["lease_binding_id"],
            "intent_sha256": marker["acceptance"]["request_sha256"]},
            self.built.receipt_authority, marker["acceptance"]["terminal_digest"])
        real = cr._read_exact
        for stream in ("stdout", "stderr"):
            with self.subTest(stream=stream):
                def eio(path, cap, **kw):
                    if Path(path).name == stream:
                        raise OSError(errno.EIO, "invented transient stream read")
                    return real(path, cap, **kw)
                with mock.patch.object(cr, "_read_exact", side_effect=eio):
                    self.assertIs(cr._accepted_durably(*args), cr.ACCEPTANCE_UNVERIFIABLE)
                self.assertTrue(cr._accepted_durably(*args))             # the retry

    def test_cycle18_first_terminal_stream_eio_surfaces_pending_hold_and_recovers(self):
        # delta-17 item 8 (N1): persistent stream EIO during the FIRST terminal
        # verification surfaces hold:managed-recovery-pending on every tick (never
        # a successful noop on empty/absent outbox), and recovers once EIO clears.
        # Simulate a crash right before clearing the intent so recovery must
        # verify the terminal evidence on the next tick.
        marker = self.accepted(
            live_patch=mock.patch.object(cr, "_clear_managed_intent", return_value=None)
        )
        batch_dir = cr.REVIEWS / f"batch-{marker['batch']}"
        self.assertTrue((batch_dir / cr._MANAGED_INTENT).exists())
        real = cr._read_exact

        def eio(path, cap, **kw):
            if Path(path).name == "stdout":
                raise OSError(errno.EIO, "invented persistent stream error")
            return real(path, cap, **kw)

        # Tick 1 (absent outbox) and Tick 2 (empty outbox) while EIO persists.
        cr.OUTBOX.unlink(missing_ok=True)
        with mock.patch.object(cr, "_read_exact", side_effect=eio):
            cr._emit.reset_mock()
            rc1 = cr.main(managed_review=self.built.runner,
                          receipt_authority=self.built.receipt_authority)
            emitted1 = [c.args[0] for c in cr._emit.call_args_list]
            self.assertNotEqual(rc1, 0)
            self.assertEqual(emitted1[-1].get("status"), "hold:managed-recovery-pending")
            self.assertFalse(any(e.get("review") == "noop" for e in emitted1), emitted1)

            cr.OUTBOX.write_text("", encoding="utf-8")
            cr._emit.reset_mock()
            rc2 = cr.main(managed_review=self.built.runner,
                          receipt_authority=self.built.receipt_authority)
            emitted2 = [c.args[0] for c in cr._emit.call_args_list]
            self.assertNotEqual(rc2, 0)
            self.assertEqual(emitted2[-1].get("status"), "hold:managed-recovery-pending")
            self.assertFalse(any(e.get("review") == "noop" for e in emitted2), emitted2)

        # Tick 3: EIO cleared -> recovery succeeds and clears the intent.
        cr._emit.reset_mock()
        rc3 = cr.main(managed_review=self.built.runner,
                      receipt_authority=self.built.receipt_authority)
        emitted3 = [c.args[0] for c in cr._emit.call_args_list]
        self.assertEqual(rc3, 0)
        self.assertTrue(any(
            e.get("review") == "recovered" and e.get("outcome") == "released"
            for e in emitted3
        ), emitted3)
        self.assertFalse((batch_dir / cr._MANAGED_INTENT).exists())

    def test_the_live_path_runs_the_full_verifier_before_committing(self):
        # cycle 6 item 3: advisory-ok is published, and the intent cleared, only after
        # THE SAME full acceptance verifier passes on what was actually written
        real = cr._write_private_attempt_artifact

        def drifting_write(batch_dir, attempt_id, filename, text):
            if filename == "verdict.json":
                text = text.replace('"advisory": true', '"advisory": true, "extra": 1')
            return real(batch_dir, attempt_id, filename, text)
        marker = self.accepted(live_patch=mock.patch.object(
            cr, "_write_private_attempt_artifact", side_effect=drifting_write))
        self.assertNotEqual(self.live_rc, 0)
        statuses = [c.args[0].get("status") or c.args[0].get("review")
                    for c in cr._emit.call_args_list]
        self.assertNotIn("advisory-ok", statuses)
        self.assertNotEqual(marker.get("status"), "advisory-ok")
        intents = list((cr.STATE / "reviews").glob("batch-*/" + cr._MANAGED_INTENT))
        self.assertEqual(len(intents), 1)                    # the intent is kept

    def test_an_enrollment_write_hold_keeps_the_authority_and_recovers_first(self):
        # cycle 6 item 1: a failing enrollment-marker write still carries the pinned
        # receipt authority, so the installed tick settles pending intents first
        self.accepted(build_patch=mock.patch.object(
            cr, "record_managed_enrollment", side_effect=OSError(28, "invented ENOSPC")))
        hold = self.built_hold
        self.assertIsInstance(getattr(hold, "receipt_authority", None),
                              cr.ManagedReceiptAuthority)
        stale = cr.REVIEWS / "batch-stale00000000c6"
        stale.mkdir(parents=True, mode=0o700)
        cr._publish_intent(stale, json.dumps(
            {"schema": 1, "request_sha256": "a" * 64, "intent_id": "invented-stale",
             "binding": True}).encode() + b"\n")
        cr._emit.reset_mock()
        rc = cr.main(dispatch_factory=lambda: hold)
        self.assertNotEqual(rc, 0)                                  # the typed hold
        self.assertFalse((stale / cr._MANAGED_INTENT).exists())    # recovery ran first


# ======================================================================== item 5
# Creates/appends whose directory entry must be durable. A function that creates
# and syncs no directory itself is allowed only with a reviewed category.
#   lock         - a lock file; its contents carry no state and its loss is harmless
#   caller_syncs - every closed-set call site sits in a function that syncs a directory
#   legacy_direct- the unmanaged legacy reviewer, outside the managed durability contract
#   report       - board / hold / diagnostic text; no decision rests on it
DURABILITY_ALLOWLIST = {
    ("durable_fs.py", "make_dirs_cache"): "explicit_non_durable_cache",
    ("durable_fs.py", "write_cache"): "explicit_non_durable_cache",
    # Retraction must remain possible even after fsync fails; its marker is explicitly uncommitted.
    ("durable_fs.py", "replace_best_effort_at"): "emergency_retraction",
    ("auth_lease_authority.py", "_flock"): "lock",
    ("broker_worker_adapter.py", "_op_lock"): "lock",
}
_DIR_SYNC_HELPERS = frozenset({
    "_sync_dir_path", "_fsync_directory", "_syncdir", "_fsync_dir", "_sync_dir",
    "sync_dir", "sync_dir_chain", "make_dirs_durable", "publish_atomic", "write_exclusive_durable",
    "durable_write_text", "mkdir_durable", "_mkdir_durable", "_private_mkdir_durable",
    "_write_recovery_file", "atomic_write", "atomic_write_json", "_write", "_append_line",
    "_publish_intent", "_replace_marker", "_record_recovery_decision",
})
_CREATE_ATTRS = frozenset({"rename", "replace", "link", "mkdir", "makedirs", "hardlink_to",
                           "touch", "write_text", "write_bytes", "symlink"})


def _creates(call):
    name = _call_name(call)
    if name == "open":
        names = {n.attr if isinstance(n, ast.Attribute) else getattr(n, "id", None)
                 for a in call.args for n in ast.walk(a)}
        if names & {"O_CREAT", "O_APPEND"}:
            return True
        modes = list(call.args[1:2]) + [k.value for k in call.keywords if k.arg == "mode"]
        if isinstance(call.func, ast.Attribute):
            modes += list(call.args[:1])
        return any(isinstance(m, ast.Constant) and isinstance(m.value, str)
                   and set(m.value) & set("xaw") for m in modes)
    return name in _CREATE_ATTRS and isinstance(call.func, ast.Attribute)


def durability_scan_source(source):
    """{function: True} for every function that creates/appends and syncs no
    directory itself (no sync helper, no fsync of an O_DIRECTORY/parent descriptor)."""
    tree = ast.parse(source)
    flagged = {}
    for fn in ast.walk(tree):
        if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        calls = [c for c in ast.walk(fn) if isinstance(c, ast.Call)]
        if not any(_creates(c) for c in calls):
            continue
        names = {_call_name(c) for c in calls}
        text = ast.unparse(fn)
        dir_fsync = "fsync" in names and ("O_DIRECTORY" in text or ".parent" in text
                                          or "_private_dir_fd" in names
                                          or any(_call_name(c) == "fsync" and c.args and
                                                 isinstance(c.args[0], ast.Name) and
                                                 c.args[0].id == "dir_fd" for c in calls))
        if not (names & (_DIR_SYNC_HELPERS - {fn.name}) or dir_fsync):
            flagged[fn.name] = True
    return flagged


class DurabilityItem5(unittest.TestCase):
    def test_every_create_in_the_closed_set_syncs_its_directory(self):
        from .test_absence_vs_error import closed_module_set
        observed = set()
        for module in closed_module_set():
            for function in durability_scan_source((HERE / module).read_text()):
                observed.add((module, function))
        unlisted = sorted(observed - set(DURABILITY_ALLOWLIST))
        stale = sorted(set(DURABILITY_ALLOWLIST) - observed)
        self.assertEqual(unlisted, [], "a create/append whose directory entry is never "
                                       "synced: sync it, or classify it with a reason")
        self.assertEqual(stale, [], "allowlist entries no longer present: remove them")


    def test_the_scanner_catches_an_unsynced_create(self):
        source = ("import os\n"
                  "def bad(p):\n    fd = os.open(p, os.O_WRONLY | os.O_CREAT)\n    os.fsync(fd)\n"
                  "def good(p):\n    fd = os.open(p, os.O_WRONLY | os.O_CREAT)\n    os.fsync(fd)\n"
                  "    _sync_dir(p)\n")
        self.assertEqual(durability_scan_source(source), {"bad": True})


# ======================================================================== item 7
def _genesis():
    return (HERE / "fixtures" / "valid" / "genesis.yaml").read_bytes()


class ConfigPredecessorItem7(unittest.TestCase):
    PRINCIPALS = {"agent:invented-keeper": "core-keeper"}

    def setUp(self):
        self.sd = Path(tempfile.mkdtemp(prefix="c5-config-"))
        self.addCleanup(subprocess.run, ["rm", "-rf", str(self.sd)])     # bound now

    def _agent(self, cfg):
        return sc.accept(cfg, proposed_by="agent:invented-keeper", authority_class="agent",
                         state_dir=self.sd, principal_verifier=self.PRINCIPALS.get,
                         verified_principal="agent:invented-keeper")

    def _child(self):
        cfg, _ = sc.parse_yaml_bytes(_genesis())
        child = json.loads(json.dumps(cfg))
        child["identity"]["revision"] = 2
        child["identity"]["parent_hash"] = sc.content_hash(cfg)
        child["identity"]["change_id"] = str(uuid.uuid4())
        child["supply"]["schedules"] = {"wake_interval_min": 30}
        return cfg, child

    def _found(self):
        r = sc.accept(_genesis(), proposed_by="owner", state_dir=self.sd)
        self.assertEqual(r["decision"], "accepted", r["faults"])
        return r["content_hash"]

    def test_a_verified_predecessor_admits_an_agent_change(self):
        self._found()
        _cfg, child = self._child()
        self.assertEqual(self._agent(child)["decision"], "accepted")

    def test_an_agent_cannot_found_the_chain(self):
        cfg, _ = sc.parse_yaml_bytes(_genesis())
        self.assertEqual(self._agent(cfg)["decision"], "rejected_unauthorized")
        self.assertIsNone(sc.active_head(self.sd))

    def test_a_missing_or_corrupt_predecessor_refuses_an_agent_change(self):
        for damage in ("missing", "corrupt"):
            with self.subTest(damage=damage):
                self.sd = Path(tempfile.mkdtemp(prefix="c5-config-"))
                self.addCleanup(subprocess.run, ["rm", "-rf", str(self.sd)])
                h = self._found()
                release = sc._paths(self.sd)["releases"] / h / "release.json"
                if damage == "missing":
                    release.unlink()
                else:
                    release.write_text('{"not": "the release"}')
                _cfg, child = self._child()
                r = self._agent(child)
                self.assertEqual(r["decision"], "rejected_unauthorized")
                self.assertEqual(sc.active_head(self.sd)["content_hash"], h)

    def test_a_corrupt_pointer_is_not_genesis(self):
        self._found()
        active = sc._paths(self.sd)["active"]
        for text in ("not json", '{"content_hash": "short"}', "[]"):
            with self.subTest(pointer=text):
                active.write_text(text)
                cfg, _ = sc.parse_yaml_bytes(_genesis())
                for r in (self._agent(cfg),
                          sc.accept(_genesis(), proposed_by="owner", state_dir=self.sd)):
                    self.assertTrue(r["decision"].startswith("rejected"), r)
                self.assertEqual(active.read_text(), text)       # never replaced
        self.assertEqual(sc._active_head_state(self.sd), ("corrupt", None))
        active.unlink()
        self.assertEqual(sc._active_head_state(self.sd), ("absent", None))

    def test_a_matching_candidate_is_already_active_only_over_a_verified_release(self):
        # cycle 5b: the matching-candidate path (head == candidate) claims success
        h = self._found()
        cfg, _ = sc.parse_yaml_bytes(_genesis())
        self.assertEqual(sc.accept(_genesis(), proposed_by="owner",
                                   state_dir=self.sd)["decision"], "already_active")
        self.assertEqual(self._agent(cfg)["decision"], "already_active")
        # an agent without a verified principal never gets the success claim
        unverified = sc.accept(cfg, proposed_by="agent:invented-keeper",
                               authority_class="agent", state_dir=self.sd)
        self.assertEqual(unverified["decision"], "rejected_unauthorized")
        release = sc._paths(self.sd)["releases"] / h / "release.json"
        original = release.read_bytes()
        for damage in ("corrupt", "missing"):
            with self.subTest(damage=damage):
                if damage == "corrupt":
                    release.write_text('{"not": "the release"}')
                else:
                    release.unlink()
                for r in (sc.accept(_genesis(), proposed_by="owner", state_dir=self.sd),
                          self._agent(cfg)):
                    self.assertEqual(r["decision"], "rejected_stale", r)
                    self.assertIn("active_corrupt", [f["code"] for f in r["faults"]])
                release.write_bytes(original)


    def test_a_release_lookup_error_is_never_a_fallback(self):
        h = self._found()
        real = sc._read_storage_text
        target = str(sc._paths(self.sd)["releases"] / h / "release.json")

        def eio(path, *a, **k):
            if os.fspath(path) == target:
                raise OSError(errno.EIO, "invented")
            return real(path, *a, **k)
        with mock.patch.object(sc, "_read_storage_text", side_effect=eio):
            with self.assertRaises(OSError):
                sc._read_release(sc._paths(self.sd), h)
            result = sc.load(self.sd, self.sd / "absent.yaml")
        self.assertNotEqual(result["mode"], "last_good")


# ======================================================================== item 8


# ======================================================================== item 9


# ======================================================================= item 11
class ManagedPresenceSerializedItem11(unittest.TestCase):
    def test_simultaneous_managed_ticks_are_busy_never_legacy_active(self):
        base = Path(tempfile.mkdtemp(prefix="c5-presence-"))
        self.addCleanup(lambda: subprocess.run(["rm", "-rf", str(base)]))
        state = base / "state"
        state.mkdir()
        patches = [mock.patch.object(cr, "STATE", state),
                   mock.patch.object(cr, "LOCK", state / "review.lock"),
                   mock.patch.object(cr, "host_id", return_value="example-host"),
                   mock.patch.object(cr, "_legacy_timer_marked", return_value=False)]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        a_probing, b_started, a_dispatching, release_a = (threading.Event() for _ in range(4))
        real_probe = cr._legacy_lock_held

        def probe():
            if threading.current_thread().name == "tick-a":
                fd = os.open(state / cr.LEGACY_LOCK_NAME, os.O_RDWR | os.O_CREAT, 0o600)
                import fcntl
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)    # A's own probe, mid-flight
                a_probing.set()
                b_started.wait(5)
                time.sleep(0.3)                                     # B tries to probe now
                fcntl.flock(fd, fcntl.LOCK_UN)
                os.close(fd)
                return False
            return real_probe()

        def dispatch(host, **_kw):
            if threading.current_thread().name == "tick-a":
                a_dispatching.set()
                release_a.wait(10)
            return 0

        statuses = {}

        def tick(name):
            emitted = []
            with mock.patch.object(cr, "_emit", side_effect=emitted.append):
                rc = cr._main(managed_review=lambda request: None, receipt_authority=None)
            statuses[name] = (rc, emitted[-1] if emitted else None)

        with mock.patch.object(cr, "_legacy_lock_held", side_effect=probe), \
                mock.patch.object(cr, "_dispatch", side_effect=dispatch):
            a = threading.Thread(target=tick, args=("a",), name="tick-a")
            a.start()
            self.assertTrue(a_probing.wait(5))
            b = threading.Thread(target=tick, args=("b",), name="tick-b")
            b.start()
            b_started.set()
            self.assertTrue(a_dispatching.wait(5))
            b.join(10)
            release_a.set()
            a.join(10)
        self.assertEqual(statuses["b"][0], 3, statuses["b"])       # busy, not legacy-active
        self.assertEqual(statuses["b"][1]["review"], "busy")
        self.assertEqual(statuses["a"][0], 0)


# ======================================================================= item 15
class RecoveryLedgerTornTailItem15(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="c5-ledger-"))
        self.addCleanup(lambda: subprocess.run(["rm", "-rf", str(self.root)]))
        os.chmod(self.root, 0o700)
        self.ledger = self.root / cr._RECOVERY_DIR / cr._RECOVERY_LEDGER_NAME

    def _append(self, outcome):
        cr._record_recovery_decision(self.root, "b-example-1", "a" * 64, None, outcome)

    def _rows(self):
        data = self.ledger.read_bytes()
        self.assertTrue(data.endswith(b"\n"))
        return [json.loads(line)["outcome"] for line in data.splitlines()]

    def test_a_torn_tail_is_recorded_and_cut_never_joined(self):
        self._append("first")
        with open(self.ledger, "ab") as f:
            f.write(b'{"schema":1,"outcome":"tor')
        self._append("second")
        self.assertEqual(self._rows(), ["first", "second"])
        repairs = (self.ledger.parent / cr._RECOVERY_REPAIRS_NAME).read_text().splitlines()
        self.assertEqual(json.loads(repairs[-1])["truncated_bytes"], 26)

    def test_a_complete_row_missing_only_its_newline_is_kept(self):
        self._append("first")
        with open(self.ledger, "ab") as f:
            f.write(b'{"outcome":"complete-but-unterminated"}')
        self._append("second")
        self.assertEqual(self._rows(), ["first", "complete-but-unterminated", "second"])

    def test_a_crash_during_the_repair_is_repaired_again(self):
        self._append("first")
        with open(self.ledger, "ab") as f:
            f.write(b'{"outcome":"to')
        with mock.patch.object(cr, "_recovery_repair_checkpoint",
                               side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self._append("lost-with-the-crash")
        self._append("after")
        self.assertEqual(self._rows(), ["first", "after"])
        repairs = (self.ledger.parent / cr._RECOVERY_REPAIRS_NAME).read_text().splitlines()
        self.assertEqual(len(repairs), 2)          # the interrupted repair, then the real one

    def test_a_crash_inside_the_repair_log_append_is_repaired_too(self):
        # cycle 5b item 13: the repair log's own append, cut in the middle
        self._append("first")
        with open(self.ledger, "ab") as f:
            f.write(b'{"outcome":"to')

        def crash(phase):
            if phase == "mid_repair_record":
                raise KeyboardInterrupt
        with mock.patch.object(cr, "_recovery_repair_checkpoint", side_effect=crash):
            with self.assertRaises(KeyboardInterrupt):
                self._append("lost-with-the-crash")
        repairs_path = self.ledger.parent / cr._RECOVERY_REPAIRS_NAME
        self.assertFalse(repairs_path.read_bytes().endswith(b"\n"))   # torn mid-record
        self._append("after")
        self.assertEqual(self._rows(), ["first", "after"])
        data = repairs_path.read_bytes()
        self.assertTrue(data.endswith(b"\n"))
        rows = [json.loads(line) for line in data.splitlines()]          # every row parses
        self.assertEqual([r.get("log") for r in rows], ["repairs", None])

    def test_a_torn_repair_log_is_never_joined_to_the_next_record(self):
        # the state a crash mid repair-record leaves, seeded directly (no seam)
        self._append("first")
        repairs_path = self.ledger.parent / cr._RECOVERY_REPAIRS_NAME
        repairs_path.write_bytes(b'{"schema":1,"truncated_by')
        with open(self.ledger, "ab") as f:
            f.write(b'{"outcome":"to')
        self._append("after")
        self.assertEqual(self._rows(), ["first", "after"])
        rows = [json.loads(line) for line in repairs_path.read_bytes().splitlines()]
        self.assertEqual(len(rows), 2)

    def test_a_crash_between_the_repair_log_cut_and_its_record_keeps_the_audit(self):
        # cycle 5c item 13: the cut of the repair log's own torn tail is write-ahead
        self._append("first")
        repairs_path = self.ledger.parent / cr._RECOVERY_REPAIRS_NAME
        repairs_path.write_bytes(b'{"schema":1,"truncated_by')          # torn repair log
        with open(self.ledger, "ab") as f:
            f.write(b'{"outcome":"to')
        real = cr._write_all

        def crash_on_the_cut_record(fd, data):
            if b'"log":"repairs"' in data:
                raise KeyboardInterrupt          # after the truncation, before its record
            return real(fd, data)
        with mock.patch.object(cr, "_write_all", side_effect=crash_on_the_cut_record):
            with self.assertRaises(KeyboardInterrupt):
                self._append("lost-with-the-crash")
        self._append("after")
        self.assertEqual(self._rows(), ["first", "after"])
        rows = [json.loads(line) for line in repairs_path.read_bytes().splitlines()]
        cuts = [r for r in rows if r.get("log") == "repairs"]
        self.assertEqual(len(cuts), 1, rows)                        # the cut stays audited
        self.assertEqual(cuts[0]["truncated_bytes"], len(b'{"schema":1,"truncated_by'))
        self.assertFalse((self.ledger.parent / cr._RECOVERY_REPAIRS_INTENT).exists())

    def test_a_crash_before_the_intent_is_removed_never_duplicates_a_cut(self):
        # cycle 5d item 19: events synced, intent not yet unlinked, then a crash
        self._append("first")
        repairs_path = self.ledger.parent / cr._RECOVERY_REPAIRS_NAME
        repairs_path.write_bytes(b'{"schema":1,"truncated_by')            # torn repair log
        with open(self.ledger, "ab") as f:
            f.write(b'{"outcome":"to')
        intent = str(self.ledger.parent / cr._RECOVERY_REPAIRS_INTENT)
        real_unlink = os.unlink

        def crash_at_intent_unlink(path, *a, **k):
            if os.fspath(path) == intent:
                raise KeyboardInterrupt
            return real_unlink(path, *a, **k)
        with mock.patch.object(cr.os, "unlink", side_effect=crash_at_intent_unlink):
            with self.assertRaises(KeyboardInterrupt):
                self._append("lost-with-the-crash")
        self._append("after")
        self.assertEqual(self._rows(), ["first", "after"])
        rows = [json.loads(line) for line in repairs_path.read_bytes().splitlines()]
        self.assertEqual(len([r for r in rows if r.get("log") == "repairs"]), 1, rows)
        self.assertEqual(len([r for r in rows if r.get("log") is None]), 1, rows)

    def test_a_failed_repair_log_sync_is_redone_before_the_ledger_is_cut(self):
        # cycle 6 item 12: entry written, its fsync failed; the retry finds the cut id
        # already present and must STILL sync the repair log before truncating
        self._append("first")
        with open(self.ledger, "ab") as f:
            f.write(b'{"outcome":"to')
        repairs = str(self.ledger.parent / cr._RECOVERY_REPAIRS_NAME)
        real_fsync, real_trunc = os.fsync, os.ftruncate
        state = {"failed": False}

        def failing_fsync(fd):
            if not state["failed"] and os.readlink(f"/proc/self/fd/{fd}") == repairs:
                state["failed"] = True
                raise OSError(5, "invented EIO")
            return real_fsync(fd)
        with mock.patch.object(cr.os, "fsync", side_effect=failing_fsync):
            with self.assertRaises(OSError):
                self._append("lost-with-the-failed-sync")
        order = []

        def recording_fsync(fd):
            order.append(("fsync", os.readlink(f"/proc/self/fd/{fd}")))
            return real_fsync(fd)

        def recording_trunc(fd, n):
            order.append(("truncate", os.readlink(f"/proc/self/fd/{fd}")))
            return real_trunc(fd, n)
        with mock.patch.object(cr.os, "fsync", side_effect=recording_fsync), \
                mock.patch.object(cr.os, "ftruncate", side_effect=recording_trunc):
            self._append("after")
        cut = order.index(("truncate", str(self.ledger)))
        self.assertIn(("fsync", repairs), order[:cut])
        self.assertEqual(self._rows(), ["first", "after"])


# ======================================================================= cycle 6
from .test_managed_attempt_states import _World as _AttemptWorld, lease as _lease


class RecoveryEmitsFixedCodesItem8(_AttemptWorld):
    CANARY = "invented private journal text"

    def test_an_unexpected_journal_status_never_reaches_output_or_the_ledger(self):
        # cycle 6 item 8: a hash-valid outcome row with an unexpected result_status
        self.bound("opened", "child_started", "outcome",
                   outcome={"result_status": self.CANARY, "exit": 1},
                   row=_lease(LeaseState.STARTING))
        result = self.recover()
        self.assertIsInstance(result, cr._RecoveryHold)
        emitted = json.dumps([c.args for c in self.emitted.call_args_list])
        self.assertNotIn(self.CANARY, emitted)
        self.assertNotIn(self.CANARY, json.dumps(self.ledger()))
        self.assertIn("settled_invalid_outcome", emitted)


class NewlineFramingItem3(unittest.TestCase):
    """cycle 6 item 3: records are delimited by \\n only; an escaped U+2028/U+2029 in a
    row, written literally by canonicalisation, is never a record boundary."""

    def test_line_separators_inside_a_row_survive_the_snapshot_round_trip(self):
        rows = [{"pattern_id": "invented-a", "note": "before\u2028after"},
                {"pattern_id": "invented-b", "note": "x\u2029y\x85z\x1cw"}]
        outbox = b"".join(json.dumps(r).encode() + b"\n" for r in rows)  # escaped on disk
        parsed, faults = cr.load_outbox_bytes(outbox)
        self.assertEqual((parsed, faults), (rows, []))
        batch, entries = cr.build_batch(parsed)
        snapshot = "".join(cr._canonical(e["row"]) + "\n" for e in entries).encode("utf-8")
        again, faults = cr.load_outbox_bytes(snapshot)
        self.assertEqual(faults, [])
        self.assertEqual(cr.build_batch(again)[0], batch)

    def test_a_verdict_reason_with_a_line_separator_is_one_line(self):
        rows = [{"pattern_id": "invented-c"}]
        batch, entries = cr.build_batch(rows)
        ident = entries[0]["id"]
        text = (f"VERDICT {ident} defer - invented reason\u2028still the same reason\n"
                f"BATCH {batch} reviewed=1 accepts=0 rebut=0 defers=1\n")
        verdicts, counts = cr.parse_verdict(text, {ident}, batch)
        self.assertEqual(counts["defers"], 1)


class InstalledTickPresenceItem10(unittest.TestCase):
    def test_two_installed_ticks_overlapping_are_busy_not_legacy_active(self):
        # cycle 6 item 10: the INSTALLED entry point (run_managed_tick) uses the one
        # serialized presence check; generation verification is stubbed, visibly
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            "c6_installed_tick", HERE / "composer-managed-tick.py")
        tick = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(tick)
        base = Path(tempfile.mkdtemp(prefix="c6-tick-"))
        self.addCleanup(lambda: subprocess.run(["rm", "-rf", str(base)]))
        state = base / "state"
        state.mkdir()
        fake_entry = mock.Mock()
        fake_entry.build_managed_dispatch.return_value = mock.Mock(
            runner=mock.Mock(), receipt_authority=None, quota_source_factory=None)
        real_import = tick.importlib.import_module
        patches = [mock.patch.object(cr, "STATE", state),
                   mock.patch.object(cr, "LOCK", state / "review.lock"),
                   mock.patch.object(cr, "host_id", return_value="example-host"),
                   mock.patch.object(cr, "_legacy_timer_marked", return_value=False),
                   mock.patch.object(tick, "verify_generation", return_value={}),
                   mock.patch.object(tick, "_legacy_wrapper_current", return_value=True),
                   mock.patch.object(tick, "activate_generation", return_value=None),
                   mock.patch.object(tick.importlib, "import_module", side_effect=lambda n: (
                       cr if n.endswith("composer_review") else
                       fake_entry if n.endswith("composer_managed_entry") else real_import(n)))]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)
        a_probing, b_started, a_dispatching, release_a = (threading.Event() for _ in range(4))
        real_probe = cr._legacy_lock_held

        def probe():
            if threading.current_thread().name == "tick-a":
                import fcntl
                fd = os.open(state / cr.LEGACY_LOCK_NAME, os.O_RDWR | os.O_CREAT, 0o600)
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                a_probing.set()
                b_started.wait(5)
                time.sleep(0.3)
                fcntl.flock(fd, fcntl.LOCK_UN)
                os.close(fd)
                return False
            return real_probe()

        def dispatch(host, **_kw):
            if threading.current_thread().name == "tick-a":
                a_dispatching.set()
                release_a.wait(10)
            return 0

        results = {}

        def run(name):
            emitted = []
            try:
                with mock.patch.object(cr, "_emit", side_effect=emitted.append):
                    results[name] = (tick.run_managed_tick(
                        {"expected_digest": "a" * 64, "generation_dir": str(base),
                         "enrollment_path": str(base / "enrollment.json")}), emitted)
            except Exception as error:                 # a Refusal from the tick
                results[name] = (type(error).__name__, getattr(error, "args", ()))

        with mock.patch.object(cr, "_legacy_lock_held", side_effect=probe), \
                mock.patch.object(cr, "_dispatch", side_effect=dispatch):
            a = threading.Thread(target=run, args=("a",), name="tick-a")
            a.start()
            self.assertTrue(a_probing.wait(5))
            b = threading.Thread(target=run, args=("b",), name="tick-b")
            b.start()
            b_started.set()
            self.assertTrue(a_dispatching.wait(5))
            b.join(10)
            release_a.set()
            a.join(10)
        self.assertEqual(results["b"][0], 3, results["b"])        # busy
        self.assertEqual(results["a"][0], 0, results["a"])


class KeptMarkersBindToTheAttemptItem11(_AttemptWorld):
    def _kept(self, kind, **fields):
        record = {"schema": 1, "batch": "b-example-1", "intent_sha256": "a" * 64, **fields}
        cr._write_recovery_file(self.root, cr._batch_file(self.root, kind, "b-example-1").name,
                                record)

    def test_a_stale_kept_marker_never_short_circuits_another_attempt(self):
        # cycle 6 item 11: a refusal kept for an OLDER intent/attempt of the batch
        self.bound(row=_lease(LeaseState.RESERVED))
        self._kept("refused", intent_id="an-older-intent", attempt_id="an-older-attempt")
        self.assertNotEqual(self.derive(), cr.ST_KEPT)
        self.assertEqual(self.derive(), cr.ST_UNOPENED_CANCELLABLE)
        # the current attempt's own kept decision still holds
        self._kept("refused", intent_id="intent-example-1", attempt_id="attempt-example-1")
        self.assertEqual(self.derive(), cr.ST_KEPT)

    def test_kept_markers_are_written_with_the_intent_and_attempt(self):
        self.bound(row=_lease(LeaseState.STARTING))
        cr._persist_kept(self.root, "unresolved", "b-example-1", "a" * 64,
                         intent_id="intent-example-1", attempt_id="attempt-example-1")
        record = json.loads(cr._batch_file(self.root, "unresolved", "b-example-1").read_text())
        self.assertEqual((record["intent_id"], record["attempt_id"]),
                         ("intent-example-1", "attempt-example-1"))


class ProbeHeldPastTheTimeoutItem10(unittest.TestCase):
    """cycle 7 item 10 (N1): another managed tick holding the presence probe PAST the
    bound is reported as busy (rc 3), never as legacy-active."""

    def setUp(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            "c7_installed_tick", HERE / "composer-managed-tick.py")
        self.tick = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.tick)
        base = Path(tempfile.mkdtemp(prefix="c7-probe-"))
        self.addCleanup(lambda: subprocess.run(["rm", "-rf", str(base)]))
        self.base, self.state = base, base / "state"
        self.state.mkdir()
        self.emitted = []
        fake_entry = mock.Mock()
        real_import = self.tick.importlib.import_module
        for patch in (mock.patch.object(cr, "STATE", self.state),
                      mock.patch.object(cr, "LOCK", self.state / "review.lock"),
                      mock.patch.object(cr, "host_id", return_value="example-host"),
                      mock.patch.object(cr, "_legacy_timer_marked", return_value=False),
                      mock.patch.object(cr, "_PROBE_WAIT_S", 0.2),
                      mock.patch.object(cr, "_emit", side_effect=self.emitted.append),
                      mock.patch.object(cr, "_dispatch", return_value=0),
                      mock.patch.object(self.tick, "verify_generation", return_value={}),
                      mock.patch.object(self.tick, "_legacy_wrapper_current", return_value=True),
                      mock.patch.object(self.tick, "activate_generation", return_value=None),
                      mock.patch.object(self.tick.importlib, "import_module", side_effect=lambda n: (
                          cr if n.endswith("composer_review") else
                          fake_entry if n.endswith("composer_managed_entry") else real_import(n)))):
            patch.start()
            self.addCleanup(patch.stop)
        import fcntl
        # another managed tick's probe, held for the whole test (well past 0.2 s)
        fd = os.open(self.state / cr.MANAGED_PROBE_LOCK_NAME, os.O_RDWR | os.O_CREAT, 0o600)
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def test_the_installed_tick_reports_busy_when_the_probe_outlasts_the_bound(self):
        started = time.monotonic()
        try:
            rc = self.tick.run_managed_tick(
                {"expected_digest": "a" * 64, "generation_dir": str(self.base),
                 "enrollment_path": str(self.base / "enrollment.json")})
        except self.tick.Refusal as refusal:
            rc = ("refusal", refusal.args)
        self.assertGreaterEqual(time.monotonic() - started, 0.2)   # it did wait the bound
        self.assertEqual(rc, 3, rc)
        self.assertEqual(self.emitted[-1]["review"], "busy")

    def test_a_managed_main_reports_busy_never_legacy_active(self):
        rc = cr._main(managed_review=lambda request: None, receipt_authority=None)
        self.assertEqual(rc, 3)
        self.assertEqual(self.emitted[-1]["review"], "busy")
        self.assertNotIn("hold:legacy-review-active",
                         [e.get("status") for e in self.emitted])


class UnboundKeptMarkersAreIgnoredCycle9(_AttemptWorld):
    """A kept marker with no intent or attempt identity decides nothing: the attempt's
    own records settle it. A journal that attests a session without the current
    artifacts format refuses the tick (fixed status, no migration)."""

    def _marker(self, kind="refused"):
        return cr._batch_file(self.root, kind, "b-example-1")

    def _legacy(self, kind="refused", **record):
        cr._write_recovery_file(self.root, self._marker(kind).name,
                                record or {"schema": 1, "batch": "b-example-1",
                                           "intent_sha256": "a" * 64})

    def _journal(self, op, **attested):
        d = self.root / "ops" / op
        d.mkdir(mode=0o700, exist_ok=True)
        j = bwa.Journal(d / "journal.jsonl")
        j.append("opened")
        j.append("native_attested", session="s", **attested)
        return d / "journal.jsonl"

    def test_item3_an_old_unbound_marker_never_keeps_the_new_attempt(self):
        # cycle 10: NO trace of the older attempt survives (no ledger row): absence of
        # other records is not proof the marker belongs to the new attempt
        self._legacy("unresolved")                   # the older attempt's decision
        self.bound(row=_lease(LeaseState.RESERVED))  # a NEWER same-digest attempt
        self.assertEqual(self.derive(), cr.ST_UNOPENED_CANCELLABLE)
        self.assert_cleared(self.recover(), "no_effect_cleared")

    def test_item2_a_completed_attempt_with_an_unbound_marker_reaches_its_terminal(self):
        from types import SimpleNamespace
        from .test_managed_attempt_states import DIGEST
        self._legacy("unresolved")    # an older attempt's decision (cycle 13: a refusal is never settled by terminal evidence)                      # no trace of its own attempt
        self.bound("opened", "child_started", "outcome",
                   outcome={"result_status": "ok", "exit": 0},
                   row=_lease(LeaseState.RELEASED, terminal_ref=DIGEST))
        (self.op_dir / cr._TERMINAL_EVIDENCE).write_text(json.dumps(
            {"request_sha256": "a" * 64, "attempt_id": "attempt-example-1"}))
        # cycle 12: a RELEASED attempt with its terminal record settles through its
        # own records, with no operator step
        self.assertEqual(self.derive(), cr.ST_TERMINAL_RELEASED)
        term = SimpleNamespace(terminal_digest=DIGEST)
        with mock.patch.object(cr, "_verified_terminal", return_value=(term, None)), \
                mock.patch.object(cr, "_accepted_durably", return_value=True):
            result = self.recover()
        self.assert_cleared(result, "terminal_already_released")

    def test_cycle12_an_attempt_with_a_terminal_record_settles_without_an_operator(self):
        from types import SimpleNamespace
        from .test_managed_attempt_states import DIGEST, FakeDispatcher
        self._legacy("unresolved")    # an older attempt's decision (cycle 13: a refusal is never settled by terminal evidence)
        self.bound("opened", "child_started", "outcome",
                   outcome={"result_status": "ok", "exit": 0},
                   row=_lease(LeaseState.STARTING))             # not yet released
        (self.op_dir / cr._TERMINAL_EVIDENCE).write_text(json.dumps(
            {"request_sha256": "a" * 64, "attempt_id": "attempt-example-1"}))
        self.assertEqual(self.derive(), cr.ST_TERMINAL_UNRELEASED)
        term = SimpleNamespace(terminal_digest=DIGEST)
        with mock.patch.object(cr, "_verified_terminal", return_value=(term, None)), \
                mock.patch.object(cr, "_recovery_dispatcher",
                                  return_value=FakeDispatcher(self.journal)), \
                mock.patch.object(cr, "_accepted_durably", return_value=True):
            result = self.recover()
        self.assertIsNone(result)
        self.assertFalse(self.intent_present())
        self.assertEqual(self.store.row.state, LeaseState.RELEASED)

    def test_cycle12_a_released_attempt_is_never_held_for_a_legacy_marker(self):
        from .test_managed_attempt_states import DIGEST
        self._legacy("unresolved")    # an older attempt's decision (cycle 13: a refusal is never settled by terminal evidence)
        self.bound("opened", "child_started", "outcome",
                   outcome={"result_status": "ok", "exit": 0},
                   row=_lease(LeaseState.RELEASED, terminal_ref=DIGEST))
        self.assertNotEqual(self.derive(), cr.ST_KEPT)

    def _accepted_released_terminal_attempt(self):
        from .test_managed_attempt_states import DIGEST
        self.bound("opened", "child_started", "outcome",
                   outcome={"result_status": "ok", "exit": 0},
                   row=_lease(LeaseState.RELEASED, terminal_ref=DIGEST))
        (self.op_dir / cr._TERMINAL_EVIDENCE).write_text(json.dumps(
            {"request_sha256": "a" * 64, "attempt_id": "attempt-example-1"}))
        cr.MARKER.write_text(json.dumps({"status": "advisory-ok", "acceptance": {
            "attempt_id": "attempt-example-1"}}))          # THIS attempt was accepted

    def _settles(self):
        from types import SimpleNamespace
        from .test_managed_attempt_states import DIGEST
        self.assertEqual(self.derive(), cr.ST_TERMINAL_RELEASED)
        term = SimpleNamespace(terminal_digest=DIGEST)
        with mock.patch.object(cr, "_verified_terminal", return_value=(term, None)), \
                mock.patch.object(cr, "_accepted_durably", return_value=True):
            self.assert_cleared(self.recover(), "terminal_already_released")

    def test_cycle14_an_older_refusal_beside_an_accepted_attempt_settles(self):
        # delta-11 item 6 for a REFUSAL: another attempt's refusal next to an accepted,
        # released, terminal current attempt settles with no operator step
        self._legacy("refused")
        self._accepted_released_terminal_attempt()
        self._settles()

    def test_cycle14_a_stale_kept_row_never_holds_an_accepted_attempt(self):
        # an earlier transient verification failure left a *_kept row for THIS
        # attempt; its acceptance later verified: no hold, terminal settlement
        self._legacy("refused")
        self._accepted_released_terminal_attempt()
        cr._record_recovery_decision(self.root, "b-example-1", "a" * 64, {
            "operation_id": "op-example-1", "job_id": "job-example-1",
            "attempt_id": "attempt-example-1",
            "lease_binding_id": "lease-binding-example-1"},
            "terminal_already_released_unaccepted_kept")
        self._settles()

    def test_a_journal_without_the_artifacts_format_refuses_the_tick(self):
        self._journal("op-unversioned-1")                     # attested, no artifacts_format
        self._journal("op-current-1", artifacts_format=cr.JOURNAL_ARTIFACTS_FORMAT)
        self.assertEqual(cr._unversioned_journals(self.authority), ["op-unversioned-1"])
        rc, _deferred = cr._recover_pending_managed_intents(self.authority)
        self.assertNotIn(rc, (None, 0))
        held = self.emitted.call_args[0][0]
        self.assertEqual(held["status"], "hold:managed-journal-format-unsupported")
        self.assertFalse((self.root / cr._RECOVERY_DIR / "format-cutover.json").exists())

    def test_current_and_torn_tail_journals_pass_the_format_check_unchanged(self):
        path = self._journal("op-current-1", artifacts_format=cr.JOURNAL_ARTIFACTS_FORMAT)
        with open(path, "ab") as f:
            f.write(b'{"seq": 2, "prev": "')                  # a crash mid-append
        before = path.read_bytes()
        self.assertEqual(cr._unversioned_journals(self.authority), [])
        self.assertEqual(cr._recover_pending_managed_intents(self.authority)[0], None)
        self.assertEqual(path.read_bytes(), before)           # nothing cut, nothing held


class Gate6Cycle15(_AttemptWorld):
    """cycle 15 (gate 6, items 1, 2, 3, 4, 9, 10, 12): every identity invented."""

    def test_cycle15_a_transient_acceptance_read_error_is_not_released_unaccepted(self):
        from types import SimpleNamespace
        from .test_managed_attempt_states import DIGEST
        self.bound("opened", "child_started", "outcome",
                   outcome={"result_status": "ok", "exit": 0},
                   row=_lease(LeaseState.RELEASED, terminal_ref=DIGEST))
        (self.op_dir / cr._TERMINAL_EVIDENCE).write_text("{}")
        term = SimpleNamespace(terminal_digest=DIGEST)
        with mock.patch.object(cr, "_verified_terminal", return_value=(term, None)), \
                mock.patch.object(cr, "_verify_attempt_evidence_detail",
                                  side_effect=OSError(errno.EIO, "invented artifact read")):
            result = self.recover()
        self.assertEqual(result[0], "hold:managed-recovery-pending")   # ends the tick
        outcomes = [e["outcome"] for e in self.ledger()]
        self.assertFalse([o for o in outcomes if "unaccepted" in o], outcomes)
        self.assertTrue(self.intent_present())

    def test_cycle15_another_batchs_acceptance_marker_is_never_replaced(self):
        cr.MARKER.write_text(json.dumps({"protocol": cr.REVIEW_PROTOCOL, "batch": "b-other-1",
                                         "status": "advisory-ok",
                                         "acceptance": {"attempt_id": "other-attempt"}}))
        other = cr.REVIEWS / "batch-b-other-1"
        other.mkdir(mode=0o700)
        cr._publish_intent(other, json.dumps({"request_sha256": "c" * 64,
                                              "intent_id": "other-intent",
                                              "binding": True}).encode())
        cr.OUTBOX.write_text(json.dumps({"kind": "claim_proposal",
                                         "pattern_id": "example-c15",
                                         "hypothesis": "invented"}) + "\n")
        before = cr.MARKER.read_bytes()
        with mock.patch.object(cr, "_recover_pending_managed_intents", return_value=(None, {})):
            rc = cr._dispatch_run("example-host", managed_review=lambda request: None,
                                  receipt_authority=self.authority)
        self.assertNotEqual(rc, 0)
        self.assertEqual(self.emitted.call_args[0][0]["status"],
                         "hold:managed-acceptance-recovery-pending")
        self.assertEqual(cr.MARKER.read_bytes(), before)

    def test_cycle15_outbox_writers_are_excluded_until_the_acceptance_commits(self):
        # the miner runs through composer-tick.py, whose kernel call holds the outbox
        # lock; the kernel (composer.py) is byte-pinned, so its tick is stubbed with
        # an append and the INSTALLED wrapper's main() is driven
        import importlib.util
        spec = importlib.util.spec_from_file_location("c15_miner", HERE / "composer-tick.py")
        if str(HERE) not in sys.path:
            sys.path.insert(0, str(HERE))
        miner = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(miner)
        lock = getattr(cr, "_lock_outbox_writers", lambda: True)
        release = getattr(cr, "_release_outbox_writers", lambda: None)
        manifest = cr.STATE / "manifest.json"
        manifest.write_text(json.dumps({"sources": {}, "bounds": {}}))

        def kernel_tick(*a, **k):
            with cr.OUTBOX.open("a") as f:
                f.write(json.dumps({"id": "late"}) + "\n")
            return {}
        self.assertTrue(lock())
        done = threading.Event()

        def run_miner():
            with mock.patch.object(miner, "MANIFEST", manifest), \
                    mock.patch.object(miner, "STATE", cr.STATE), \
                    mock.patch.object(miner, "LOG", cr.STATE / "miner.log"), \
                    mock.patch.object(miner.composer, "tick", side_effect=kernel_tick), \
                    mock.patch.object(miner.composer_discovery, "expand_enrollments",
                                      return_value=({}, {"files_known_total": 0,
                                                         "files_enrolled_total": 0,
                                                         "newly_discovered_total": 0,
                                                         "coverage": 0})), \
                    mock.patch.dict(sys.modules, {"composer_review": mock.Mock(
                        main=mock.Mock(return_value=0))}):
                miner.main()
            done.set()
        writer = threading.Thread(target=run_miner)
        writer.start()
        try:
            self.assertFalse(done.wait(0.5), "the miner wrote during the commit window")
        finally:
            release()
            writer.join(5)
        self.assertTrue(done.is_set())

    def test_cycle15_settlement_rests_on_a_synced_exact_journal_outcome(self):
        self.bound("opened", "child_started", "outcome",
                   outcome={"result_status": "failed", "exit": 1},
                   row=_lease(LeaseState.STARTING))
        loads = []
        real = cr._journal_load

        def spy(path, **kw):
            loads.append(kw.get("durable", False))
            return real(path, **kw)
        persisted = []
        real_persist = cr._persist_kept
        with mock.patch.object(cr, "_journal_load", side_effect=spy), \
                mock.patch.object(cr, "_persist_kept",
                                  side_effect=lambda *a, **k: (persisted.append(list(loads)),
                                                               real_persist(*a, **k))[1]), \
                mock.patch.object(cr, "record_failure"):
            self.recover()
        self.assertTrue(loads and all(loads), loads)            # every journal read synced
        self.assertTrue(persisted and persisted[0].count(True) >= 2)   # re-validated first

    def test_cycle15_cancellation_is_conditional_on_the_exact_tuple(self):
        from .auth_run_lease import LeaseStore
        store = LeaseStore(self.root / "lease.sqlite3", clock=lambda: 1000)
        store.initialize(1, 1)
        # a DIFFERENT tuple's reservation arrived under this attempt id
        from .test_id_fixtures import reserve_for_review
        att_id = store.mint_attempt()
        self.assertTrue(reserve_for_review(
            store, att_id, review_job_id=tala._job("another-job"), provider="openai",
            pool_id="pool-a", host_id="h1", slot_id="s1",
            binding_id="another-binding", evidence_digest="e" * 64,
            valid_until=1060, policy_revision=1, stop_generation=1).ok)
        authority = SimpleNamespace(dispatch_root=self.root, lease_store=store)
        self.intent()
        self.binding()
        facts = {"batch": "b-example-1", "batch_dir": self.batch_dir, "authority": authority,
                 "root": self.root, "intent_sha256": "a" * 64, "intent_id": "intent-example-1",
                 "binding": json.loads(cr._batch_file(self.root, "binding",
                                                      "b-example-1").read_text())}
        cr._act_cancel_and_clear(cr.ST_UNOPENED_CANCELLABLE)(facts)
        self.assertEqual(store.get_lease(att_id).state, LeaseState.RESERVED)

    def test_cycle15_a_lease_mismatch_holds_before_any_journal_mutation(self):
        self.bound("opened", "child_started",
                   row=_lease(LeaseState.STARTING, job_id="another-job"))
        with self.journal.open("ab") as f:
            f.write(b'{"seq": 3, "prev"')                        # torn tail
        before = self.journal.read_bytes()
        self.assertNotEqual(self.derive(), cr.ST_JOURNAL_MALFORMED)
        with mock.patch.object(cr, "_recovery_dispatcher",
                               side_effect=AssertionError("dispatcher reached")):
            result = self.recover()
        self.assertEqual(result[0], "hold:managed-reconciliation")
        self.assertEqual(self.journal.read_bytes(), before)

    def test_cycle15_review_artifacts_need_a_private_state_ancestry(self):
        ensure = getattr(cr, "_ensure_private_review_ancestry", None)
        self.assertIsNotNone(ensure)
        self.addCleanup(getattr(cr, "_release_review_dirs", lambda: None))
        os.chmod(cr.STATE, 0o755)
        ensure(cr.REVIEWS / "batch-b-example-2")
        for d in (cr.STATE, cr.REVIEWS, cr.REVIEWS / "batch-b-example-2"):
            self.assertEqual(os.stat(d).st_mode & 0o077, 0, d)
        outside = Path(tempfile.mkdtemp(prefix="c15-outside-"))
        self.addCleanup(lambda: subprocess.run(["rm", "-rf", str(outside)]))
        (cr.REVIEWS / "batch-b-linked").symlink_to(outside)
        with self.assertRaises(OSError):
            ensure(cr.REVIEWS / "batch-b-linked")


class PinnedReviewAncestryCycle16(_AttemptWorld):
    """cycle 16 (gate-6 item 12): the review directory is reached and written BY
    DESCRIPTOR from /, with every ancestor above STATE non-replaceable."""

    def setUp(self):
        super().setUp()
        self.addCleanup(getattr(cr, "_release_review_dirs", lambda: None))

    def test_cycle16_a_replaceable_ancestor_above_state_is_refused(self):
        parent = cr.STATE.parent
        mode = os.stat(parent).st_mode & 0o7777
        os.chmod(parent, 0o777)                    # group/other-writable, not sticky
        self.addCleanup(os.chmod, parent, mode)
        with self.assertRaises(OSError):
            cr._ensure_private_review_ancestry(cr.REVIEWS / "batch-b-example-3")

    def test_cycle17_an_earlier_ancestor_sharing_states_name_is_validated(self):
        # delta-16 item 16: the exemption is by POSITION (STATE itself), not by name
        unsafe = cr.STATE.parent / "composer-ancestor" / "composer"
        unsafe.mkdir(parents=True)
        os.chmod(unsafe, 0o777)                    # replaceable, same basename as STATE
        self.addCleanup(os.chmod, unsafe, 0o700)
        state = unsafe / "inner" / "composer"
        state.mkdir(parents=True, mode=0o700)
        with mock.patch.multiple(cr, STATE=state, REVIEWS=state / "reviews"):
            with self.assertRaises(OSError):
                cr._ensure_private_review_ancestry(state / "reviews" / "batch-b-example-4")

    def test_cycle16_artifacts_are_written_through_the_held_directory(self):
        batch = cr.REVIEWS / "batch-b-example-3"
        wdir = cr._ensure_private_review_ancestry(batch)
        self.assertIsNotNone(wdir)
        moved = cr.REVIEWS / "batch-b-example-3.moved"
        os.rename(batch, moved)                    # the checked path is swapped
        batch.mkdir(mode=0o700)
        cr.durable_write_text(wdir / "brief.md", "invented brief\n", private=True)
        cr._write_private_attempt_artifact(wdir, "attempt-example-1", "verdict.md", "v\n")
        self.assertTrue((moved / "brief.md").exists())
        self.assertTrue((moved / "private-evidence" / "attempts" / "attempt-example-1"
                         / "verdict.md").exists())
        self.assertEqual(list(batch.iterdir()), [])  # nothing reached the replacement


class RemoteConditionalCancelCycle15(tala.Fixture):
    """cycle 15 (gate 6, item 9, REMOTE path): the authority client forwards the
    exact tuple and the authority checks it inside its own mutation transaction."""

    def test_cycle15_remote_cancel_never_touches_another_tuple(self):
        remote = self.remote(tala.InProcessTransport(self.config))
        # another tuple's reservation under the same attempt id
        att_id = tala._att("attempt")
        args, _att_id, other_job = self.reserve_args(attempt=att_id, binding_id="binding-2")
        job_ex = tala._job("job-example-1")
        receipt_r = remote.reserve(att_id, other_job, **args)
        self.assertTrue(receipt_r.ok, receipt_r.hold)
        binding = {"attempt_id": att_id, "job_id": job_ex,
                   "lease_binding_id": "binding-1"}
        receipt = cr._cancel_exact_tuple(remote, binding)
        self.assertIsNotNone(receipt, "the remote client offers no conditional cancel")
        self.assertFalse(receipt.released)
        self.assertEqual(remote.get_lease(att_id).state, LeaseState.RESERVED)
        # the exact tuple still cancels
        receipt = cr._cancel_exact_tuple(remote, {"attempt_id": att_id,
                                                  "job_id": other_job,
                                                  "lease_binding_id": "binding-2"})
        self.assertTrue(receipt.ok and receipt.released)
        self.assertEqual(remote.get_lease(att_id).state, LeaseState.RELEASED)


def setUpModule():
    from tools.swarmharness.test_scheduler_fixture import SchedulerFixture
    global _scheduler_fixture
    _scheduler_fixture = SchedulerFixture()


def tearDownModule():
    _scheduler_fixture.close()


if __name__ == "__main__":
    unittest.main()
