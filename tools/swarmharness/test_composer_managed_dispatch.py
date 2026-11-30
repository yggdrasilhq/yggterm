"""Exercise Composer entry with a local supervised child and fictional identity."""
from contextlib import ExitStack
from dataclasses import asdict, replace
import hashlib
import json
import sys
from unittest import TestCase, mock

from . import composer_review as cr
from . import test_broker_worker_adapter as fixtures
from . import review_jobs as jobs
from .review_completion import Admission
from .auth_run_admission import AdmissionController
from .auth_run_lease import LeaseState, LeaseStore


class ManagedComposerTests(TestCase):
    def setUp(self):
        self.worker = fixtures.DispatchTests()
        self.addCleanup(self.worker.doCleanups)
        self.worker.setUp()
        self.paths = self.worker.base / "composer"
        self.paths.mkdir(mode=0o700)
        self.selection = {
            "role": "reviewer", "profile_ref": "example-profile", "harness": "codex",
            "binding_ref": "example-binding", "account_id": "example-account",
            "reasoning": "high",
            "adapter_ref": "example-adapter", "model": "example-model-1",
            "native_effort": "high", "host_id": "example-host", "digest": "d" * 64,
            "native_source": "codex_turn_context", "skipped": [],
        }
        fields = {
            "STATE": self.paths, "OUTBOX": self.paths / "outbox.jsonl",
            "MARKER": self.paths / "dispatch.json", "REVIEWS": self.paths / "reviews",
            "LOCK": self.paths / "lock", "ATTEMPTS": self.paths / "attempts.json",
            "HOLDS": self.paths / "holds.jsonl", "LEDGER": self.paths / "route.json",
            "OBSERVATIONS": self.paths / "observations.jsonl",
            "NEEDS": self.paths / "needs.json", "CURSORS": self.paths / "cursors.json",
        }
        stack = self.enterContext(ExitStack())
        stack.enter_context(mock.patch.multiple(cr, **fields))
        stack.enter_context(mock.patch.object(cr, "host_id", return_value="example-host"))
        stack.enter_context(mock.patch.object(cr, "select_route", return_value=(self.selection, {}, 1)))
        stack.enter_context(mock.patch.object(cr, "post_board", return_value="fixture"))
        stack.enter_context(mock.patch.object(cr, "_emit"))
        stack.enter_context(mock.patch.object(cr, "resolve_transport",
                                             side_effect=AssertionError("direct path entered")))
        self.proposal = {"kind": "claim_proposal", "pattern_id": "example-fault",
                         "hypothesis": "An invented pattern needs a second measurement."}
        self.base_outbox = json.dumps(self.proposal).encode() + b"\n"
        cr.OUTBOX.write_bytes(self.base_outbox)

    def valid_result(self, request):
        identifier = cr.proposal_identity(self.proposal)
        output = (f"VERDICT {identifier} defer - more independent observations required\n"
                  f"BATCH {request.batch} reviewed=1 accepts=0 rebut=0 defers=1\n").encode()
        attestation = cr.br.Attestation(
            self.selection["native_source"], self.selection["model"], self.selection["native_effort"],
        )
        return cr.ManagedReviewResult(request.digest, 0, output, cr.ManagedNativeReceipt(
            request.session, self.selection["account_id"], self.selection["host_id"], attestation,
        ))

    def last_hold(self):
        return json.loads(cr.HOLDS.read_text().splitlines()[-1])["status"]

    def test_main_uses_a_managed_supervised_child_for_unreviewed_batch(self):
        now = 1_700_000_000
        lease = LeaseStore(self.paths / "review-lease.sqlite", clock=lambda: now, pin_authority=True)
        lease.initialize(1, 0)
        controller = AdmissionController(lease, clock=lambda: now)
        attempts = []

        def run(request):
            self.assertFalse(cr.MARKER.exists())
            self.assertFalse((request.batch_dir / "verdict.json").exists())
            self.assertEqual(request.outbox_sha256, hashlib.sha256(self.base_outbox).hexdigest())
            self.assertEqual(request.snapshot_sha256, hashlib.sha256(request.snapshot).hexdigest())
            route = json.loads(request.route)
            brief_sha = hashlib.sha256(request.brief).hexdigest()
            envelope = self.worker.store.get().state["envelope"]
            admission = replace(Admission(**envelope["admission"]), prompt_sha256=brief_sha)
            envelope.update(
                admission=asdict(admission), admission_digest=admission.digest,
                original_request_sha256=request.digest, artifact_sha256=request.snapshot_sha256,
            )
            store = jobs.Store(self.paths / "job")
            store.admit(envelope)
            claim = store.change("claim", operation_id=fixtures.uid(), expected_revision=0,
                                 generation=0, data={"lease_seconds": 300}).state
            attempt = claim["attempt"]["attempt_id"]
            attempts.append(attempt)
            token = claim["attempt"]["token"]
            staged = store.change(
                "stage", operation_id=fixtures.uid(), expected_revision=1, token=token,
                generation=0, data={"local_subject_digest": request.snapshot_sha256},
            ).state
            self.worker.store = store
            self.worker.options.update(token=token, expected_revision=staged["revision"])
            binding = dict(binding_id=route["binding_ref"], provider="example-provider",
                           account_id=route["account_id"], host_id=route["host_id"],
                           harness=route["harness"], pool_id="example-pool")
            packet = dict(current=binding["binding_id"], candidates=[binding], pool_witnesses=[],
                          slots={binding["binding_id"]: "example-slot"}, policy_revision=1,
                          stop_generation=0, observations=[dict(binding, auth="valid",
                              capacity="available", observed_at=now, valid_until=now + 30, reset_at=None)])
            self.assertTrue(controller.reserve(attempt, staged["job_id"], packet).reservation.ok)

            self.worker.stdin.chmod(0o600)
            self.worker.stdin.write_bytes(request.brief)
            self.worker.stdin.chmod(0o400)
            marker = self.worker.marker
            expected = dict(json.loads(fixtures.READBACK), session=request.session,
                            account_id=route["account_id"], host_id=route["host_id"],
                            source=route["native_source"], job_id=staged["job_id"],
                            request_sha256=request.digest)
            script = (
                "import sys; from pathlib import Path; "
                "body=sys.stdin.buffer.read(); "
                "assert 'Proposal snapshot' in body.decode(); "
                "Path(sys.argv[1]).write_bytes(body); "
                "sys.stdout.buffer.write(bytes.fromhex(sys.argv[2]))"
            )
            blob = json.dumps(expected).encode() + b"\n" + self.valid_result(request).stdout

            def bind(plan, state):
                return (plan["stdin_digest"] == brief_sha
                        and plan["local_subject_digest"] == request.snapshot_sha256
                        and plan["job_id"] == staged["job_id"]
                        and state["envelope"]["original_request_sha256"] == request.digest)

            def readback(data):
                observed = json.loads(data.splitlines()[0])
                if observed != expected:
                    raise ValueError("fixture native binding differs")
                return observed

            self.worker.dispatcher.readback = readback
            outcome = self.worker.dispatch(
                command=[sys.executable, "-I", "-c", script, str(marker), blob.hex()],
                authorize=bind, admission=controller, admission_packet=packet,
            )
            self.assertEqual(outcome.result_status, "ok", outcome.reasons)
            data = (self.worker.dispatcher.broker.storage.root / "stdout").read_bytes()
            native = readback(data)
            receipt = cr.ManagedNativeReceipt(
                native["session"], native["account_id"], native["host_id"],
                cr.br.Attestation(native["source"], outcome.attested["model"], outcome.attested["effort"]),
            )
            return cr.ManagedReviewResult(request.digest, outcome.exit, data.split(b"\n", 1)[1], receipt)

        self.assertEqual(cr.main(managed_review=run), 0)
        self.assertEqual(cr.read_marker()["status"], "advisory-ok")
        self.assertEqual(len(attempts), 1)
        self.assertEqual(lease.get_lease(attempts[0]).state, LeaseState.STARTING)
        self.assertTrue(self.worker.marker.is_file())
        self.assertEqual(cr.main(), 0)

    def test_ambiguous_effect_requires_reconciliation_across_modes(self):
        def suspended(request):
            raise OSError("unobserved launch reply")

        self.assertNotEqual(cr.main(managed_review=suspended), 0)
        self.assertEqual(self.last_hold(), "hold:managed-effect-unknown")
        self.assertFalse(cr.MARKER.exists())
        attempted = mock.Mock(side_effect=AssertionError("managed intent replay"))
        self.assertNotEqual(cr.main(managed_review=attempted), 0)
        self.assertEqual(self.last_hold(), "hold:managed-reconciliation")
        self.assertNotEqual(cr.main(), 0)
        self.assertEqual(self.last_hold(), "hold:managed-reconciliation")
        attempted.assert_not_called()
        self.assertEqual(len(list(cr.REVIEWS.glob("*/managed-review-intent.json"))), 1)

    def test_wrong_request_and_native_effort_cannot_mark_reviewed(self):
        def mismatched(request):
            output = self.valid_result(request)
            return cr.ManagedReviewResult("0" * 64, output.returncode, output.stdout, output.native)

        self.assertNotEqual(cr.main(managed_review=mismatched), 0)
        self.assertEqual(self.last_hold(), "hold:managed-receipt-unverified")
        self.assertFalse(cr.MARKER.exists())
        self.proposal["pattern_id"] = "another-example"
        cr.OUTBOX.write_bytes(json.dumps(self.proposal).encode() + b"\n")

        def wrong_effort(request):
            output = self.valid_result(request)
            return replace(output, native=replace(
                output.native, attestation=replace(output.native.attestation, effort="low"),
            ))

        self.assertNotEqual(cr.main(managed_review=wrong_effort), 0)
        self.assertEqual(self.last_hold(), "hold:native_effort_mismatch")
        self.assertFalse(cr.MARKER.exists())

    def test_unbound_native_attestation_cannot_mark_reviewed(self):
        def unmanaged_receipt(request):
            route = json.loads(request.route)
            output = self.valid_result(request)
            return cr.ManagedReviewResult(
                request.digest, 0, output.stdout,
                cr.br.Attestation(route["native_source"], route["model"], route["native_effort"]),
            )

        self.assertNotEqual(cr.main(managed_review=unmanaged_receipt), 0)
        self.assertEqual(self.last_hold(), "hold:managed-attestation-unverified")
        self.assertFalse(cr.MARKER.exists())

    def test_native_receipt_for_another_binding_cannot_mark_reviewed(self):
        for field in ("session", "account_id", "host_id"):
            with self.subTest(field=field):
                self.proposal["pattern_id"] = "another-" + field
                cr.OUTBOX.write_bytes(json.dumps(self.proposal).encode() + b"\n")

                def unrelated(request):
                    result = self.valid_result(request)
                    return replace(result, native=replace(result.native, **{field: "other"}))

                self.assertNotEqual(cr.main(managed_review=unrelated), 0)
                self.assertEqual(self.last_hold(), "hold:managed-native-binding-mismatch")
                self.assertFalse(cr.MARKER.exists())

    def test_explicitly_unavailable_runner_cannot_use_direct_path(self):
        self.assertNotEqual(cr.main(managed_review=None), 0)
        self.assertEqual(self.last_hold(), "hold:managed-runner-unqualified")
        self.assertFalse(cr.MARKER.exists())

    def test_outbox_drift_after_managed_verdict_holds(self):
        def stale(request):
            verdict = self.valid_result(request)
            with cr.OUTBOX.open("ab") as out:
                out.write(json.dumps({**self.proposal, "pattern_id": "later-example"}).encode() + b"\n")
            return verdict

        self.assertNotEqual(cr.main(managed_review=stale), 0)
        self.assertEqual(self.last_hold(), "stale-basis")
        self.assertFalse(cr.MARKER.exists())
