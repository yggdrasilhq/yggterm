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
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import uuid
from unittest import mock

from . import broker_worker_adapter as bwa
from . import composer_managed_entry as cme
from . import composer_review as cr
from . import native_auth_observation as nao
from . import swarmconfig as sc
from . import test_auth_lease_authority as tala
from . import test_composer_managed_callsite as callsite
from . import test_composer_managed_dispatch as dispatch_tests
from . import test_composer_managed_runner as rt
from .auth_run_lease import LeaseState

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
        self.journal.append("opened", requested={}, fingerprint="f" * 64)
        self.dispatcher = bwa.Dispatcher.for_recovery(self.root)

    def _record(self, pid, *, token=None, boot=None, group=None):
        info = bwa._proc_stat(pid)
        root = Path(self.dispatcher.broker.storage.root)
        root.mkdir(parents=True, exist_ok=True)
        (root / "broker.json").write_text(json.dumps({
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

    def test_every_liveness_check_skips_zombies(self):
        # structural: each /proc group scan in the closed set excludes zombie states
        for module, function in (("broker_worker_adapter.py", "_group_running"),
                                 ("broker_worker_adapter.py", "_launch_liveness"),
                                 ("worker_entry.py", "_group_running")):
            tree = ast.parse((HERE / module).read_text())
            fn = next(n for n in ast.walk(tree)
                      if isinstance(n, ast.FunctionDef) and n.name == function)
            self.assertIn("'Z'", ast.unparse(fn), f"{module}:{function}")


# ===================================================================== items 2/3
class _RealAcceptedWorld(callsite._CallsiteBase):
    """One REAL managed dispatch through enrollment, the factory-built authority and
    main: the marker it publishes carries the full acceptance."""

    def accepted(self):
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
        built = cme.build_managed_dispatch(
            {"enrollment_path": str(enrollment)},
            dependencies=cme.ManagedDependencies(
                prepare=lambda _req: dict(ctx), native_decoder=world._decode_native,
                producer=rt._STACK_PRODUCER, verifier=rt._STACK_VERIFIER,
                allow_local_lease_authority=True))
        rc = cr.main(managed_review=built.runner, receipt_authority=built.receipt_authority)
        self.assertEqual(rc, 0, cr._emit.call_args_list[-3:])
        self.world, self.built, self.ctx = world, built, ctx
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

    def test_every_belief_point_routes_through_accepted_attempt(self):
        source = (HERE / "composer_review.py").read_text()
        tree = ast.parse(source)
        for function in ("read_managed_artifact", "_accepted_durably", "_dispatch_run"):
            fn = next(n for n in ast.walk(tree)
                      if isinstance(n, ast.FunctionDef) and n.name == function)
            self.assertIn("accepted_attempt", ast.unparse(fn), function)
        self.assertIn("lease_released", cr._ACCEPTED_TERMINAL_REQUIRE)
        self.assertTrue({"exit", "captures", "terminal_file"} <= cr._ACCEPTED_TERMINAL_REQUIRE)


# ======================================================================== item 5
# Creates/appends whose directory entry must be durable. A function that creates
# and syncs no directory itself is allowed only with a reviewed category.
#   lock         - a lock file; its contents carry no state and its loss is harmless
#   caller_syncs - every closed-set call site sits in a function that syncs a directory
#   legacy_direct- the unmanaged legacy reviewer, outside the managed durability contract
#   report       - board / hold / diagnostic text; no decision rests on it
DURABILITY_ALLOWLIST = {
    ("auth_lease_authority.py", "_flock"): "lock",
    ("broker_worker_adapter.py", "_op_lock"): "lock",
    ("composer_managed_assembly.py", "_private_mkdir"): "caller_syncs",
    ("composer_review.py", "record_hold"): "report",
    ("composer_review.py", "read_managed_artifact"): "lock",
    ("composer_review.py", "post_board"): "report",
    ("composer_review.py", "_write_evidence"): "legacy_direct",
    ("composer_review.py", "_legacy_lock_held"): "lock",
    ("composer_review.py", "_managed_presence_check"): "lock",
    ("composer_review.py", "_main"): "lock",
    ("native_auth_observation.py", "_lock"): "lock",
    ("review_snapshot.py", "_write"): "caller_syncs",
    ("session_review.py", "tip_from_intake"): "lock",
    ("session_review.py", "adoption_state"): "lock",
    ("session_review.py", "adopt_legacy"): "lock",
    ("swarmconfig.py", "_acceptance_lock"): "lock",
    ("composer_review.py", "ensure_private_dir"): "caller_syncs",
    ("review_snapshot.py", "_lock"): "lock",
}
_DIR_SYNC_HELPERS = frozenset({
    "_sync_dir_path", "_fsync_directory", "_syncdir", "_fsync_dir", "_sync_dir",
    "durable_write_text", "mkdir_durable", "_mkdir_durable", "_private_mkdir_durable",
    "_write_recovery_file", "atomic_write", "atomic_write_json", "_write", "_append_line",
    "_publish_intent", "_replace_marker", "_record_recovery_decision",
})
_CREATE_ATTRS = frozenset({"rename", "replace", "link", "mkdir", "makedirs", "hardlink_to",
                           "touch", "write_text", "write_bytes", "symlink"})


def _call_name(call):
    f = call.func
    return f.attr if isinstance(f, ast.Attribute) else getattr(f, "id", "")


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
                                          or "_private_dir_fd" in names)
        if not (names & (_DIR_SYNC_HELPERS - {fn.name}) or dir_fsync):
            flagged[fn.name] = True
    return flagged


class DurabilityItem5(unittest.TestCase):
    def test_the_acquisition_append_syncs_its_directory_before_returning(self):
        base = Path(tempfile.mkdtemp(prefix="c5-acq-"))
        self.addCleanup(lambda: subprocess.run(["rm", "-rf", str(base)]))
        log_dir = base / "private" / "acq"
        log = nao.TrustedAcquisitionLog(log_dir / "acquisitions.jsonl")
        synced = []
        real = os.fsync

        def recording(fd):
            synced.append(os.readlink(f"/proc/self/fd/{fd}"))
            return real(fd)

        with mock.patch.object(nao.os, "fsync", side_effect=recording):
            log.append(payload={"invented": 1}, nonce="nonce-example-1")
        file_at = synced.index(str(log_dir / "acquisitions.jsonl"))
        self.assertIn(str(log_dir), synced[file_at + 1:], "directory never synced after the append")
        self.assertIn(str(log_dir.parent), synced, "a created directory's parent never synced")

    def test_a_failed_directory_sync_never_exposes_the_acquisition(self):
        base = Path(tempfile.mkdtemp(prefix="c5-acq-"))
        self.addCleanup(lambda: subprocess.run(["rm", "-rf", str(base)]))
        log = nao.TrustedAcquisitionLog(base / "acq" / "acquisitions.jsonl")
        with mock.patch.object(nao, "_fsync_dir", side_effect=OSError(errno.EIO, "invented")):
            with self.assertRaises(OSError):
                log.append(payload={"invented": 2}, nonce="nonce-example-2",
                           acquisition_id="acq-2")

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

    def test_caller_syncs_entries_are_proven_at_every_call_site(self):
        from .test_absence_vs_error import closed_module_set
        trees = {m: ast.parse((HERE / m).read_text()) for m in closed_module_set()}
        for (module, function), category in DURABILITY_ALLOWLIST.items():
            if category != "caller_syncs":
                continue
            sites = 0
            for m, tree in trees.items():
                for fn in ast.walk(tree):
                    if not isinstance(fn, ast.FunctionDef) or fn.name == function:
                        continue
                    calls = [c for c in ast.walk(fn) if isinstance(c, ast.Call)]
                    if not any(_call_name(c) == function for c in calls):
                        continue
                    if function == "_write" and m != module and "storage" not in ast.unparse(fn) \
                            and "capture" not in ast.unparse(fn):
                        continue                    # another module's own _write
                    sites += 1
                    with self.subTest(callee=function, caller=f"{m}:{fn.name}"):
                        names = {_call_name(c) for c in calls}
                        self.assertTrue(names & (_DIR_SYNC_HELPERS - {function}),
                                        f"{m}:{fn.name} calls {function} without a dir sync")
            self.assertGreater(sites, 0, function)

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
        self.addCleanup(lambda: subprocess.run(["rm", "-rf", str(self.sd)]))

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
class AuthorityPersistsOnlyApprovedProjectionItem8(tala.Fixture):
    CANARY = "invented-private-session-canary"

    def _ledger_bytes(self):
        path = self.store_path + ".ops.sqlite3"
        if not os.path.exists(path):
            return ""                       # no ledger at all: nothing was persisted
        conn = sqlite3.connect(path)
        try:
            if conn.execute("SELECT name FROM sqlite_master WHERE name = 'ops'").fetchone() is None:
                return ""
            return json.dumps(conn.execute("SELECT * FROM ops").fetchall())
        finally:
            conn.close()

    def test_a_rejected_full_terminal_record_is_never_written(self):
        remote = self.remote(tala.InProcessTransport(self.config))
        self.granted(remote)
        digest = hashlib.sha256(b"invented terminal").hexdigest()
        private = {"attempt_id": "attempt", "job_id": "job", "binding_id": "binding-1",
                   "terminal_digest": digest, "session": self.CANARY,
                   "native_stdout": self.CANARY}
        refused = remote.release("attempt", terminal_ref=digest, terminal_evidence=private)
        self.assertFalse(refused.ok)
        self.assertNotIn(self.CANARY, self._ledger_bytes())
        self.assertEqual(self.local.get_lease("attempt").state, LeaseState.STARTING)

    def test_an_accepted_release_keeps_only_the_projection(self):
        remote = self.remote(tala.InProcessTransport(self.config))
        self.granted(remote)
        digest = hashlib.sha256(b"invented terminal").hexdigest()
        evidence = {"attempt_id": "attempt", "job_id": "job", "binding_id": "binding-1",
                    "terminal_digest": digest}
        self.assertTrue(remote.release("attempt", terminal_ref=digest,
                                       terminal_evidence=evidence).ok)
        conn = sqlite3.connect(self.store_path + ".ops.sqlite3")
        try:
            rows = [json.loads(r[0]) for r in conn.execute(
                "SELECT request FROM ops WHERE op = 'release'")]
        finally:
            conn.close()
        self.assertEqual(len(rows), 1)
        # exactly the approved projection: ids VERIFIED against the stored lease are
        # kept, the claimed digests (not yet verified) only as digests (cycle 5c)
        self.assertEqual(set(rows[0]), {"attempt_id", "terminal_ref", "terminal_evidence"})
        self.assertEqual({k: rows[0]["terminal_evidence"][k]
                          for k in ("attempt_id", "job_id", "binding_id")},
                         {k: evidence[k] for k in ("attempt_id", "job_id", "binding_id")})
        self.assertNotIn(digest, json.dumps(rows))
        self.assertTrue(rows[0]["terminal_ref"].startswith("sha256:"))

    # cycle 5b (items 6 + 11): private text in APPROVED fields. Two shapes per field:
    # free text (fails the closed id format) and a single-token canary (passes the
    # format, but is not the stored lease's value). Neither is persisted, both refuse.
    FREE_TEXT = "invented private session text"
    TOKEN = "invented-private-canary-token"

    def _op(self):
        return "c5b-" + uuid.uuid4().hex

    def _assert_nothing_persisted(self):
        dump = self._ledger_bytes()
        self.assertNotIn(self.FREE_TEXT, dump)
        self.assertNotIn(self.TOKEN, dump)

    def test_private_text_in_terminal_binding_fields_is_never_persisted(self):
        remote = self.remote(tala.InProcessTransport(self.config))
        lease = self.granted(remote)
        digest = hashlib.sha256(b"invented terminal").hexdigest()
        good = {"attempt_id": lease.attempt_id, "job_id": lease.job_id,
                "binding_id": lease.binding_id, "terminal_digest": digest}
        for field in ("job_id", "binding_id"):
            for value in (self.FREE_TEXT, self.TOKEN):
                with self.subTest(field=field, value=value):
                    reply = self.run_server(self.req("release", {
                        "attempt_id": lease.attempt_id, "terminal_ref": digest,
                        "terminal_evidence": dict(good, **{field: value})}, op_id=self._op()))
                    result = reply.get("result") or {}
                    self.assertFalse(reply.get("ok") and result.get("ok"), reply)
        self._assert_nothing_persisted()
        self.assertEqual(self.local.get_lease(lease.attempt_id).state, LeaseState.STARTING)

    def test_private_text_in_the_expected_reservation_is_never_persisted(self):
        remote = self.remote(tala.InProcessTransport(self.config))
        lease = self.reserve(remote)
        from . import auth_lease_authority as ala
        for field in ("job_id", "binding_id", "pool_id", "host_id", "provider"):
            for value in (self.FREE_TEXT, self.TOKEN):
                with self.subTest(field=field, value=value):
                    args = self.begin_args(lease)
                    args["expected_reservation"] = dict(ala.encode_lease(lease), **{field: value})
                    reply = self.run_server(self.req("begin", args, op_id=self._op()))
                    result = reply.get("result") or {}
                    self.assertFalse(result.get("launch_granted"), reply)
        self._assert_nothing_persisted()
        self.assertEqual(self.local.get_lease(lease.attempt_id).state, LeaseState.RESERVED)

    def test_private_free_text_in_reserve_ids_is_refused_before_persistence(self):
        for field in ("job_id", "binding_id", "host_id"):
            with self.subTest(field=field):
                args, attempt, job = self.reserve_args("attempt-c5b-" + field, "job-c5b")
                args.update(attempt_id=attempt, job_id=job)
                args[field] = self.FREE_TEXT
                reply = self.run_server(self.req("reserve", args, op_id=self._op()))
                self.assertEqual((reply.get("ok"), reply.get("code")), (False, "bad_args"))
        self.assertNotIn(self.FREE_TEXT, self._ledger_bytes())

    # ---- cycle 5c: TABLE-DRIVEN over every field of every mutating verb's schema
    ID_TOKEN = "invprivtoken"                      # a format-valid identifier
    HEX_TOKEN = "abad1dea" * 8                     # a format-valid sha256 digest
    INT_TOKEN = 424242424242                       # a format-valid (in-range) integer

    def _whole_ledger(self):
        path = self.store_path + ".ops.sqlite3"
        if not os.path.exists(path):
            return ""
        conn = sqlite3.connect(path)
        try:
            return "\n".join(conn.iterdump())
        finally:
            conn.close()

    def _canaries(self, kind, field):
        tag = field.replace("_", "")[:10]
        if kind == "id":
            return [(self.FREE_TEXT, self.FREE_TEXT), (self.ID_TOKEN + tag, self.ID_TOKEN + tag)]
        if kind == "hex":
            return [(self.FREE_TEXT, self.FREE_TEXT), (self.HEX_TOKEN, self.HEX_TOKEN)]
        return [(self.FREE_TEXT, self.FREE_TEXT), (self.INT_TOKEN, str(self.INT_TOKEN))]

    RESERVE_SCHEMA = {"attempt_id": "id", "job_id": "id", "provider": "id", "pool_id": "id",
                      "host_id": "id", "slot_id": "id", "binding_id": "id",
                      "producer_code": "id", "evidence_digest": "hex",
                      "producer_instance_id": "hex", "valid_until": "int",
                      "policy_revision": "int", "stop_generation": "int"}
    RECORD_SCHEMA = {"attempt_id": "id", "job_id": "id", "provider": "id", "pool_id": "id",
                     "host_id": "id", "slot_id": "id", "binding_id": "id",
                     "evidence_digest": "hex", "activation_challenge": "id",
                     "valid_until": "int", "policy_revision": "int", "stop_generation": "int"}

    def _cases(self):
        """(verb, path, kind) for every request field (nested ones by path)."""
        cases = [("reserve", (f,), k) for f, k in self.RESERVE_SCHEMA.items()]
        cases += [("begin", (f,), k) for f, k in (
            ("attempt_id", "id"), ("evidence_digest", "hex"), ("activation_challenge", "id"),
            ("policy_revision", "int"), ("stop_generation", "int"),
            ("activation_valid_until", "int"))]
        cases += [("begin", ("expected_reservation", f), k) for f, k in self.RECORD_SCHEMA.items()]
        cases += [("begin", ("activation_evidence", f), "id") for f in (
            "lease_id", "producer_code", "report_seal", "binding_id", "evidence_digest")]
        cases += [("release", ("attempt_id",), "id"), ("release", ("terminal_ref",), "hex")]
        cases += [("release", ("terminal_evidence", f), k) for f, k in (
            ("attempt_id", "id"), ("job_id", "id"), ("binding_id", "id"),
            ("terminal_digest", "hex"))]
        cases += [("expire_if_due", ("attempt_id",), "id"),
                  ("expire_if_due", ("observed_at",), "int")]
        return cases

    def _request(self, verb, lease, n):
        from . import auth_lease_authority as ala
        if verb == "reserve":
            args, attempt, job = self.reserve_args("attempt-c5c-%d" % n, "job-c5c")
            return dict(args, attempt_id=attempt, job_id=job)
        if verb == "begin":
            return self.begin_args(lease)
        if verb == "release":
            digest = hashlib.sha256(b"invented terminal").hexdigest()
            return {"attempt_id": lease.attempt_id, "terminal_ref": digest,
                    "terminal_evidence": {"attempt_id": lease.attempt_id, "job_id": lease.job_id,
                                          "binding_id": lease.binding_id,
                                          "terminal_digest": digest}}
        return {"attempt_id": lease.attempt_id, "observed_at": int(time.time())}

    def test_no_request_field_of_any_verb_reaches_the_ledger(self):
        remote = self.remote(tala.InProcessTransport(self.config))
        lease = self.reserve(remote)                       # the stored lease the verbs name
        n = 0
        for verb, path, kind in self._cases():
            for value, needle in self._canaries(kind, path[-1]):
                n += 1
                with self.subTest(verb=verb, field=".".join(path), value=value):
                    args = self._request(verb, lease, n)
                    target = args
                    for key in path[:-1]:
                        target[key] = dict(target[key])
                        target = target[key]
                    target[path[-1]] = value
                    self.run_server(self.req(verb, args, op_id=self._op()))
                    self.assertNotIn(str(needle), self._whole_ledger())
                    current = self.local.get_lease(lease.attempt_id)
                    if current is None or current.state != LeaseState.RESERVED:
                        lease = self.reserve(remote, attempt="attempt-c5c-fresh-%d" % n) \
                            if current is not None else self.reserve(remote)
        self.assertGreater(n, 60)

    def test_an_op_id_answered_without_effect_is_bound_to_its_request(self):
        # cycle 5c item 15: even an unrecorded (no-effect) refusal binds op id -> digest
        remote = self.remote(tala.InProcessTransport(self.config))
        lease = self.granted(remote)
        digest = hashlib.sha256(b"invented terminal").hexdigest()
        good = {"attempt_id": lease.attempt_id, "job_id": lease.job_id,
                "binding_id": lease.binding_id, "terminal_digest": digest}
        op = self._op()
        refused = self.run_server(self.req("release", {
            "attempt_id": lease.attempt_id, "terminal_ref": digest,
            "terminal_evidence": dict(good, job_id="another-job")}, op_id=op))
        self.assertFalse(refused["result"]["ok"])
        again = self.run_server(self.req("release", {
            "attempt_id": lease.attempt_id, "terminal_ref": digest,
            "terminal_evidence": dict(good, job_id="another-job")}, op_id=op))
        self.assertTrue(again["replayed"])                  # same request: same refusal
        self.assertFalse(again["result"]["ok"])
        reused = self.run_server(self.req("release", {
            "attempt_id": lease.attempt_id, "terminal_ref": digest,
            "terminal_evidence": good}, op_id=op))         # changed, VALID arguments
        self.assertEqual((reused["ok"], reused.get("code")), (False, "op_conflict"))
        self.assertEqual(self.local.get_lease(lease.attempt_id).state, LeaseState.STARTING)

    def test_a_schema_invalid_request_binds_its_op_id_before_validation(self):
        # cycle 5d item 15: refused at the schema, the id is still bound; reusing it
        # with corrected, VALID arguments conflicts and never releases the lease
        remote = self.remote(tala.InProcessTransport(self.config))
        lease = self.granted(remote)
        digest = hashlib.sha256(b"invented terminal").hexdigest()
        good = {"attempt_id": lease.attempt_id, "job_id": lease.job_id,
                "binding_id": lease.binding_id, "terminal_digest": digest}
        for label, invalid in (
                ("terminal schema", {"attempt_id": lease.attempt_id, "terminal_ref": digest,
                                     "terminal_evidence": dict(good, job_id=7)}),
                ("bad args", {"attempt_id": lease.attempt_id, "terminal_ref": "NOT-HEX",
                              "terminal_evidence": good})):
            with self.subTest(label):
                op = self._op()
                first = self.run_server(self.req("release", invalid, op_id=op))
                self.assertFalse((first.get("result") or {}).get("ok", False))
                reused = self.run_server(self.req("release", {
                    "attempt_id": lease.attempt_id, "terminal_ref": digest,
                    "terminal_evidence": good}, op_id=op))
                self.assertEqual((reused["ok"], reused.get("code")), (False, "op_conflict"))
                self.assertEqual(self.local.get_lease(lease.attempt_id).state,
                                 LeaseState.STARTING)

    def test_malformed_nested_types_are_refused_before_persistence(self):
        remote = self.remote(tala.InProcessTransport(self.config))
        self.granted(remote)
        before = json.loads(self._ledger_bytes() or "[]")
        for bad in ({"attempt_id": "attempt", "job_id": 7, "binding_id": "b",
                     "terminal_digest": "a" * 64},
                    {"attempt_id": "attempt", "job_id": "job", "binding_id": "b",
                     "terminal_digest": "NOT-HEX"}):
            with self.subTest(bad=bad):
                self.assertFalse(remote.release("attempt", terminal_ref="a" * 64,
                                                terminal_evidence=bad).ok)
        # (cycle 5d) each refused request binds its op id to its request DIGEST; the
        # new rows carry no request value (no request column, no claimed digest)
        rows = json.loads(self._ledger_bytes())
        added = [r for r in rows if r not in before]
        self.assertEqual(len(added), 2)
        for row in added:
            self.assertIsNone(row[7])                    # pre column: nothing
            self.assertIsNone(row[8])                    # request column: nothing
            self.assertNotIn("NOT-HEX", json.dumps(row))
            self.assertNotIn("a" * 64, json.dumps(row))


# ======================================================================== item 9
class CrossHostRefusalItem9(callsite._ManagedRunBase):
    def test_no_host_name_reaches_the_hold_args(self):
        captured = []
        real = cr._route_hold

        def capture(h, batch=None):
            captured.append(h)
            return real(h, batch)
        remote = dict(self.selection, host_id="invented-remote-host")
        self._fresh_run("cross-host", select=lambda host, now: (remote, {}, 1),
                        extra_patches=(mock.patch.object(cr, "_route_hold", side_effect=capture),))
        self.assertEqual([h.code for h in captured], ["route_host_not_local"])
        text = repr(captured[0].args) + str(captured[0]) + str(captured[0].detail)
        for name in ("invented-remote-host", "example-host"):
            self.assertNotIn(name, text)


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

    def test_the_append_and_repair_run_under_the_ledger_lock(self):
        src = ast.unparse(next(n for n in ast.walk(ast.parse((HERE / "composer_review.py").read_text()))
                               if isinstance(n, ast.FunctionDef)
                               and n.name == "_record_recovery_decision"))
        self.assertLess(src.index("flock"), src.index("_repair_recovery_ledger_tail"))


if __name__ == "__main__":
    unittest.main()
