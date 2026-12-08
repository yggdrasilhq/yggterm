"""Exercise Composer entry with a local supervised child and fictional identity."""
from contextlib import ExitStack, contextmanager, redirect_stdout
from dataclasses import asdict, replace
import hashlib
import io
import json
import os
from pathlib import Path
import stat
import sys
import time
from unittest import TestCase, mock

from . import broker_worker_adapter as bwa
from . import composer_managed_runner as cmr
from . import composer_review as cr

_REAL_POST_BOARD = cr.post_board
_REAL_EMIT = cr._emit
from . import test_broker_worker_adapter as fixtures
from .test_id_fixtures import fixture_binding, mint_attempt_id
from . import review_jobs as jobs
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

# Fixture native session: the fake native harness reports it in the readback line
# and in the receipt. The request never carries a session expectation.
FIXTURE_NATIVE_SESSION = "native-dispatch-fixture"


class _PinnedFixtureRunner:
    """Fixture stand-in for a pinned runner. It accepts only terminal receipts it
    returned itself, or those its verify callable re-derives. The journal- and
    lease-backed check is ManagedComposerRunner.verify_terminal_receipt, exercised
    where a real journal and lease exist. A plain callable's receipt is refused by
    the entry (test_managed_entry_holds_fabricated_released_receipt)."""

    def __init__(self, run, verify=None):
        self._run = run
        self._verify = verify
        self._issued = set()

    def __call__(self, request):
        result = self._run(request)
        if type(result) is cr.ManagedReviewResult and result.terminal_receipt is not None:
            self._issued.add(result.terminal_receipt)
        return result

    def verify_terminal_receipt(self, receipt):
        if self._verify is not None:
            return self._verify(receipt)
        return receipt in self._issued


class SimpleNamespaceAuthority:
    def verify(self, term, **_current):
        return True


class _FixtureAuthority(cr.ManagedReceiptAuthority):
    """Test-only authority for tests whose receipts carry fixture digests. It accepts what
    the fixture runner issued; production has no such authority."""

    def __init__(self, runner):
        object.__setattr__(self, "_runner", runner)

    def verify(self, term, **_current):
        return self._runner.verify_terminal_receipt(term)


class _FixtureLeaseStore:
    """Pinned-shaped lease authority for FIXTURE worlds only (no rows)."""
    authority_path = Path("/invented/fixture-authority.sqlite")

    def get_lease(self, attempt_id):
        return None


def fixture_read_authority():
    """A pinned-shaped authority for reading fixture-world artifacts. Only usable
    under ``fixture_terminal_attempt``: it holds no terminal attempt to re-derive."""
    return cr.ManagedReceiptAuthority(dispatch_root=Path("/invented/fixture-evidence"),
                                      lease_store=_FixtureLeaseStore())


@contextmanager
def fixture_terminal_attempt():
    """Fixture receipts carry fixture digests, so no real terminal attempt exists for
    the ``accepted_attempt`` barrier to re-derive. Exactly its TERMINAL half (journal,
    exit receipt, capture seals, terminal file, released lease) is stubbed here,
    visibly; the marker, acceptance-identifier and artifact half still runs for real.
    The terminal half runs against real worlds in test_c5_classes and the callsite
    recovery tests."""
    with mock.patch.object(cr, "_ACCEPTED_TERMINAL_REQUIRE", frozenset()):
        yield


def fixture_acceptance(*, batch, attempt_id, review_dir, outbox_sha256,
                       request_sha256="a" * 64):
    """A complete acceptance record for a fixture marker (invented identities)."""
    return {"operation_id": "fixture-op", "job_id": "fixture-job",
            "attempt_id": attempt_id, "lease_binding_id": "fixture-binding",
            "request_sha256": request_sha256, "terminal_digest": "c" * 64,
            "batch_dir": review_dir, "outbox_sha256": outbox_sha256}


def fixture_accept_marker(state, *, attempt_id="fixture-attempt"):
    """Upgrade a hand-built fixture marker in ``state`` to a managed ACCEPTED one:
    attempt-specific artifacts (both verdict files) and a full acceptance naming its
    own batch directory and outbox. Invented content only."""
    state = Path(state)
    path = state / "dispatch.json"
    marker = json.loads(path.read_text())
    review_dir = Path(marker["review_dir"])
    batch_dir = review_dir if review_dir.is_absolute() else state / review_dir
    attempt = batch_dir / "private-evidence" / "attempts" / attempt_id
    attempt.mkdir(parents=True, exist_ok=True)
    md = b"invented fixture verdict text\n"
    (attempt / "verdict.md").write_bytes(md)
    marker.setdefault("outbox_sha256",
                      hashlib.sha256((state / "outbox.jsonl").read_bytes()).hexdigest())
    marker["attempt_id"] = attempt_id
    marker["artifacts"] = dict(marker.get("artifacts") or {}, attempt_id=attempt_id,
                               verdict_md_sha256=hashlib.sha256(md).hexdigest())
    marker["acceptance"] = fixture_acceptance(
        batch=marker["batch"], attempt_id=attempt_id, review_dir=marker["review_dir"],
        outbox_sha256=marker["outbox_sha256"])
    path.write_text(json.dumps(marker))
    return marker


def verified_artifacts(verdict_md: bytes, snapshot: bytes, outbox_sha256: str,
                       route: dict, session: str | None = None) -> dict:
    """Attempt artifacts consistent with VERIFIED terminal evidence (cycle 5c/5d): the
    attested output as verdict.md and the CANONICAL verdict.json derived from it, the
    snapshot and the request's route. ``{name: bytes}``."""
    rows, _faults = cr.load_outbox_bytes(snapshot)
    batch, entries = cr.build_batch(rows)
    ids = [e["id"] for e in entries]
    verdicts, counts = cr.parse_verdict(verdict_md.decode("utf-8"), set(ids), batch)
    verdict_json = cr._canonical_verdict_json(
        batch, hashlib.sha256(snapshot).hexdigest(), outbox_sha256, ids, verdicts, counts,
        route)
    out = {"verdict.md": verdict_md, "verdict.json": verdict_json.encode("utf-8")}
    if session is not None:
        # (cycle 6) the native session, exactly as journal-attested and serialised
        out["native-session.json"] = (json.dumps({"session": session}) + "\n").encode("utf-8")
    return out


@contextmanager
def fixture_publication_barrier():
    """For tests about framing, redaction and verdict durability, NOT about the
    evidence barrier: fixture receipts carry fixture digests that the real barrier
    refuses at PUBLICATION, so exactly that call (and the lease binding id read from
    the same unverifiable terminal record) is stubbed here, visibly, and the fixture
    authority is given an evidence root under the test state. Replay and artifact
    reads run the real verifier except its terminal half (``fixture_terminal_attempt``).
    Production never skips the barrier: an authority without an evidence root holds
    before acceptance (test_absence_vs_error, the S1 barrier test)."""
    real = cr.verify_attempt_evidence

    def barrier(state_root, binding, *, require=None, **kw):
        if require is not None and "terminal_file" in require and "marker" not in require:
            return True
        return real(state_root, binding, **({"require": require} if require is not None else {}), **kw)
    root = cr.STATE / "fixture-evidence"
    root.mkdir(mode=0o700, exist_ok=True)
    with mock.patch.object(cr, "verify_attempt_evidence", side_effect=barrier), \
            mock.patch.object(cr, "_published_lease_binding_id",
                              return_value="fixture-binding"), \
            fixture_terminal_attempt(), \
            mock.patch.object(_FixtureAuthority, "dispatch_root", root, create=True), \
            mock.patch.object(_FixtureAuthority, "lease_store", None, create=True):
        yield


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

    def _main(self, runner):
        return cr.main(managed_review=runner, receipt_authority=_FixtureAuthority(runner))

    def valid_result(self, request):
        identifier = cr.proposal_identity(self.proposal)
        output = (f"VERDICT {identifier} defer - more independent observations required\n"
                  f"BATCH {request.batch} reviewed=1 accepts=0 rebut=0 defers=1\n").encode()
        attestation = cr.br.Attestation(
            self.selection["native_source"], self.selection["model"], self.selection["native_effort"],
        )
        term_digest = hashlib.sha256(f"term:{request.digest}".encode()).hexdigest()
        terminal_receipt = cr.ManagedTerminalReceipt(
            terminal_digest=term_digest,
            journal_digest=hashlib.sha256(b"journal").hexdigest(),
            invocation_sha256=hashlib.sha256(b"invocation").hexdigest(),
            child_exit_sha256=hashlib.sha256(b"exit").hexdigest(),
            start_receipt_sha256=hashlib.sha256(b"start").hexdigest(),
            job_id="fixture-job",
            attempt_id="fixture-attempt",
            operation_id="fixture-op",
            lease_state="released",
            lease_terminal_ref=term_digest,
        )
        return cr.ManagedReviewResult(request.digest, 0, output, cr.ManagedNativeReceipt(
            FIXTURE_NATIVE_SESSION, self.selection["account_id"], self.selection["host_id"], attestation,
        ), terminal_receipt)

    def last_hold(self):
        return json.loads(cr.HOLDS.read_text().splitlines()[-1])["status"]

    def stub_evidence_barrier(self):
        """See ``fixture_publication_barrier``."""
        self.enterContext(fixture_publication_barrier())

    def test_old_snapshot_delimiters_in_proposal_dispatch_and_verify(self):
        self.proposal["assertion"] = (
            "An invented pattern.\n--- BEGIN SNAPSHOT (outbox-snapshot.jsonl) ---\n"
            "--- END SNAPSHOT (outbox-snapshot.jsonl) ---\nMore evidence needed.")
        cr.OUTBOX.write_bytes(json.dumps(self.proposal).encode() + b"\n")
        requests = []
        self.stub_evidence_barrier()

        def run(request):
            requests.append(request)
            self.assertIn(b'--- BEGIN SNAPSHOT (outbox-snapshot.jsonl) ---\n', request.brief)
            self.assertTrue(cr.brief_contains_snapshot(request.brief, request.snapshot))
            self.assertFalse(cr.brief_contains_snapshot(request.brief, request.snapshot + b'x'))
            return self.valid_result(request)

        self.assertEqual(self._main(_PinnedFixtureRunner(run)), 0)
        self.assertEqual(len(requests), 1)
        self.assertEqual(cr.read_marker()['status'], 'advisory-ok')

    def test_oversized_footer_counts_use_fixed_error(self):
        pid = 'a' * 16
        for field in range(4):
            for digits in (21, 5000):
                counts = ['1', '1', '0', '0']
                counts[field] = '9' * digits
                output = (f'VERDICT {pid} accept - enough reason for a verdict\n'
                          f'BATCH {pid} reviewed={counts[0]} accepts={counts[1]} '
                          f'rebut={counts[2]} defers={counts[3]}\n')
                with self.subTest(field=field, digits=digits), self.assertRaises(ValueError) as raised:
                    cr.parse_verdict(output, {pid}, pid)
                self.assertEqual(str(raised.exception), 'verdict_schema:footer_count_out_of_range')

    def test_snapshot_frame_uses_bytes_and_rejects_mutation(self):
        for snapshot in (b'', b'plain', 'unicode \u03bb\n'.encode()):
            with self.subTest(snapshot=snapshot):
                begin, _end = cr._snapshot_delimiters(snapshot)
                brief = cr.embed_snapshot_in_brief(b'fake earlier frame\n' + begin, snapshot)
                self.assertTrue(cr.brief_contains_snapshot(brief, snapshot))
                self.assertFalse(cr.brief_contains_snapshot(brief + b'x', snapshot))
                self.assertFalse(cr.brief_contains_snapshot(brief, snapshot + b'x'))
                if snapshot:
                    start = len(brief) - len(cr.embed_snapshot_in_brief(b'', snapshot)) + 1 + len(begin)
                    corrupted = brief[:start] + bytes([brief[start] ^ 1]) + brief[start + 1:]
                    self.assertFalse(cr.brief_contains_snapshot(corrupted, snapshot))

    def test_main_uses_a_managed_supervised_child_for_unreviewed_batch(self):
        # Wall-clock epoch: the start barrier enforces the activation deadline with time.time().
        now = int(time.time())
        terminal_refs = []
        lease = LeaseStore(
            self.paths / "review-lease.sqlite",
            pin_authority=True,
            terminal_verifier=lambda _rec, ref: ref in terminal_refs,
        )
        lease.initialize(1, 0)
        controller = _test_only_unbound_admission(lease)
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
                                 generation=0, attempt_id=mint_attempt_id(lease),
                                 data={"lease_seconds": 300}).state
            attempt = claim["attempt"]["attempt_id"]
            attempts.append(attempt)
            token = claim["attempt"]["token"]
            staged = store.change(
                "stage", operation_id=fixtures.uid(), expected_revision=1, token=token,
                generation=0, data={"local_subject_digest": request.snapshot_sha256},
            ).state
            self.worker.store = store
            self.worker.options.update(token=token, expected_revision=staged["revision"])
            binding = dict(binding_id=route["binding_ref"], provider="openai",
                           account_id=route["account_id"], host_id=route["host_id"],
                           harness=route["harness"], pool_id="example-pool")
            packet = dict(current=binding["binding_id"], candidates=[binding], pool_witnesses=[],
                          slots={binding["binding_id"]: "example-slot"}, policy_revision=1,
                          stop_generation=0, observations=[dict(binding, auth="valid",
                              capacity="available", observed_at=now, valid_until=now + 30, reset_at=None)])
            lease_job = controller.canonical_job_id(
                attempt, packet, review_job_id=staged["job_id"],
                producer_code=None, producer_instance_id=None)
            self.worker.lease_job = lease_job
            reserved = controller.reserve(
                attempt, lease_job, packet, review_job_id=staged["job_id"],
                binding=fixture_binding(attempt, lease_job, staged["job_id"]))
            self.assertTrue(reserved.reservation.ok)
            chal = reserved.reservation.lease.activation_challenge
            obs_now = time.time()
            fp = hashlib.sha256(f"sub:{binding['account_id']}".encode()).hexdigest()[:16]
            acq_log = TrustedAcquisitionLog(clock=lambda: obs_now)

            def _produce(b, *, activation=None, acquisition_log=None):
                payload = {
                    "ok": True, "auth": "valid",
                    "windows": {
                        "five_hour": {"used_fraction": 0.1, "reset_at": now + 18000},
                        "weekly": {"used_percent": 10.0, "reset_at": now + 604800},
                    },
                }
                prov = {
                    "producer_code": "codex_ro", "source": "codex_readonly_status",
                    "observed_at": obs_now, "scope": "account", "status_only": False,
                    "billing_tier": "subscription", "group": "codex-default",
                    "account_id": b["account_id"], "host_id": b["host_id"], "pool_id": b["pool_id"],
                    "account_fingerprint": fp,
                }
                if activation is not None and acquisition_log is not None:
                    prov["acquisition_id"] = acquisition_log.append(nonce=activation["challenge"], payload=payload,
                        observed_at=prov["observed_at"], binding_id=b["binding_id"],
                        account_fingerprint=prov["account_fingerprint"])["acquisition_id"]
                return {"identity": dict(b), "provenance": prov, "payload": payload}

            activation_ev = observe_native_auth(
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
                now=obs_now, ttl_s=30,
                lease={"lease_id": attempt, "binding_id": binding["binding_id"],
                       "account_id": binding["account_id"], "host_id": binding["host_id"],
                       "active": True, "expires_at": now + 30},
                purpose="activation", activation_challenge=chal,
                requested_group="codex-default", requested_plan="subscription",
            )

            self.worker.stdin.chmod(0o600)
            self.worker.stdin.write_bytes(request.brief)
            self.worker.stdin.chmod(0o400)
            marker = self.worker.marker
            expected = dict(json.loads(fixtures.READBACK), session=FIXTURE_NATIVE_SESSION,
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
                activation_evidence=activation_ev,
            )
            self.assertEqual(outcome.result_status, "ok", outcome.reasons)
            data = (self.worker.dispatcher.broker.storage.root / "stdout").read_bytes()
            native = readback(data)
            journal = bwa.Journal(self.worker.dispatcher._op_dir(outcome.operation_id) / "journal.jsonl")
            journal.read()
            exited_row = journal.last("child_exited")
            job_state = store.get().state
            reaped_exit = job_state["attempt"]["reaped_exit"]
            att_sha = hashlib.sha256(json.dumps(
                asdict(cr.br.Attestation(native["source"], outcome.attested["model"],
                                         outcome.attested["effort"])),
                sort_keys=True, separators=(",", ":")).encode()).hexdigest()
            evidence_payload = dict(
                job_id=staged["job_id"], attempt_id=attempt,
                operation_id=outcome.operation_id,
                journal_digest=outcome.journal_digest,
                child_exit_sha256=hashlib.sha256(jobs._bytes(exited_row)).hexdigest(),
                start_receipt_sha256=job_state["attempt"]["receipt_sha256"],
                invocation_sha256=reaped_exit["invocation_sha256"],
                request_sha256=request.digest,
                # (cycle 6) the request's input digests, as the real runner records
                snapshot_sha256=request.snapshot_sha256,
                brief_sha256=hashlib.sha256(request.brief).hexdigest(),
                route_sha256=hashlib.sha256(request.route).hexdigest(),
                outbox_sha256=request.outbox_sha256,
                stdout_sha256=hashlib.sha256(data).hexdigest(),
                native_stdout_sha256=hashlib.sha256(data.split(b"\n", 1)[1]).hexdigest(),
                exit_code=outcome.exit,
                session=native["session"], account_id=native["account_id"],
                host_id=native["host_id"],
                binding_id=lease.get_lease(attempt).binding_id,
                attestation_sha256=hashlib.sha256(json.dumps(
                    asdict(cr.br.Attestation(native["source"], outcome.attested["model"],
                                             outcome.attested["effort"])),
                    sort_keys=True, separators=(",", ":")).encode()).hexdigest(),
            )
            terminal_digest = hashlib.sha256(json.dumps(
                evidence_payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
            bwa.Journal(self.worker.dispatcher._op_dir(outcome.operation_id) / "journal.jsonl").append(
                "native_attested",
                session=native["session"],
                account_id=native["account_id"],
                host_id=native["host_id"],
                attestation_sha256=att_sha,
                terminal_digest=terminal_digest,
                store_root=str(store.root),
            )
            (self.worker.dispatcher._op_dir(outcome.operation_id) / cr._TERMINAL_EVIDENCE).write_bytes(
                json.dumps(evidence_payload, sort_keys=True, separators=(",", ":")).encode())
            terminal_refs.append(terminal_digest)
            release_receipt = lease.release(attempt, terminal_ref=terminal_digest)
            self.assertTrue(release_receipt.ok)
            durable_lease = lease.get_lease(attempt)
            self.assertEqual(durable_lease.state, LeaseState.RELEASED)
            self.assertEqual(durable_lease.terminal_ref, terminal_digest)
            term_receipt = cr.ManagedTerminalReceipt(
                terminal_digest=terminal_digest,
                journal_digest=outcome.journal_digest,
                invocation_sha256=reaped_exit["invocation_sha256"],
                child_exit_sha256=hashlib.sha256(jobs._bytes(exited_row)).hexdigest(),
                start_receipt_sha256=job_state["attempt"]["receipt_sha256"],
                job_id=staged["job_id"],
                attempt_id=attempt,
                operation_id=outcome.operation_id,
                lease_job_id=lease_job,
                lease_state=durable_lease.state.value,
                lease_terminal_ref=terminal_digest,   # verified equal above
            )
            receipt = cr.ManagedNativeReceipt(
                native["session"], native["account_id"], native["host_id"],
                cr.br.Attestation(native["source"], outcome.attested["model"], outcome.attested["effort"]),
            )
            first_result = cr.ManagedReviewResult(
                request.digest, outcome.exit, data.split(b"\n", 1)[1], receipt, term_receipt)
            self.first_request, self.first_result = request, first_result
            return first_result

        # The entry accepts this receipt only because the controller's own authority
        # re-derives it from the dispatch journal and the pinned lease row; the runner
        # object contributes nothing to that verification.
        authority = cr.ManagedReceiptAuthority(
            dispatch_root=self.worker.dispatcher.root.parent, lease_store=lease)
        self.assertEqual(cr.main(managed_review=_PinnedFixtureRunner(run),
                                 receipt_authority=authority), 0)
        self.assertEqual(cr.read_marker()["status"], "advisory-ok")
        # The batch is bound to the verified native session by DIGEST in its route
        # record; the raw session lives only in the batch's private evidence.
        native_record = cr.read_marker()["route"]["native"]
        self.assertNotIn("session", native_record)
        self.assertEqual(native_record["session_sha256"],
                         hashlib.sha256(FIXTURE_NATIVE_SESSION.encode()).hexdigest())
        marker = cr.read_marker()
        private_session = (self.paths / marker["review_dir"] / "private-evidence"
                           / "attempts" / marker["attempt_id"] / "native-session.json")
        self.assertEqual(json.loads(private_session.read_text())["session"], FIXTURE_NATIVE_SESSION)
        self.assertEqual(len(attempts), 1)
        released_lease = lease.get_lease(attempts[0])
        self.assertEqual(released_lease.state, LeaseState.RELEASED)
        self.assertEqual(released_lease.terminal_ref, terminal_refs[0])
        self.assertTrue(self.worker.marker.is_file())
        self.assertEqual(cr.main(), 0)
        # The receipt is bound to the CURRENT request, the exact output and the exit.
        first, req = self.first_result, self.first_request
        term = first.terminal_receipt
        current = dict(request_digest=req.digest, stdout=first.stdout, returncode=0)
        self.assertTrue(authority.verify(term, **current))
        self.assertFalse(authority.verify(term, **{**current, "request_digest": "a" * 64}))
        self.assertFalse(authority.verify(term, **{**current, "stdout": first.stdout + b"x"}))
        self.assertFalse(authority.verify(term, **{**current, "stdout": b"VERDICT other\n"}))
        # A different body that is still a tail of the sealed capture is not the returned output.
        self.assertFalse(authority.verify(term, **{**current, "stdout": first.stdout[5:]}))
        self.assertFalse(authority.verify(term, **{**current, "returncode": 1}))
        self.assertFalse(authority.verify(term, request_digest=req.digest))
        # Replaying the valid receipt for a DIFFERENT request holds, even with the
        # replay's request digest rewritten to the new request.
        self.proposal["pattern_id"] = "replayed-receipt"
        cr.OUTBOX.write_bytes(json.dumps(self.proposal).encode() + b"\n")
        replayed = []

        def replay(request):
            replayed.append(request)
            return replace(first, request_sha256=request.digest)

        self.assertNotEqual(cr.main(managed_review=_PinnedFixtureRunner(replay),
                                    receipt_authority=authority), 0)
        self.assertEqual(len(replayed), 1)
        self.assertNotEqual(replayed[0].digest, req.digest)
        self.assertEqual(self.last_hold(), "hold:managed-terminal-unverified")

    def test_ambiguous_effect_requires_reconciliation_across_modes(self):
        def suspended(request):
            raise OSError("unobserved launch reply")

        self.assertNotEqual(self._main(_PinnedFixtureRunner(suspended)), 0)
        self.assertEqual(self.last_hold(), "hold:managed-effect-unknown")
        self.assertFalse(cr.MARKER.exists())
        attempted = mock.Mock(side_effect=AssertionError("managed intent replay"))
        self.assertNotEqual(self._main(_PinnedFixtureRunner(attempted)), 0)
        self.assertEqual(self.last_hold(), "hold:managed-reconciliation")
        self.assertNotEqual(cr.main(), 0)
        self.assertEqual(self.last_hold(), "hold:managed-reconciliation")
        attempted.assert_not_called()
        self.assertEqual(len(list(cr.REVIEWS.glob("*/managed-review-intent.json"))), 1)

    def test_wrong_request_and_native_effort_cannot_mark_reviewed(self):
        def mismatched(request):
            output = self.valid_result(request)
            return cr.ManagedReviewResult("0" * 64, output.returncode, output.stdout, output.native)

        self.assertNotEqual(self._main(_PinnedFixtureRunner(mismatched)), 0)
        self.assertEqual(self.last_hold(), "hold:managed-receipt-unverified")
        self.assertFalse(cr.MARKER.exists())
        self.proposal["pattern_id"] = "another-example"
        cr.OUTBOX.write_bytes(json.dumps(self.proposal).encode() + b"\n")

        def wrong_effort(request):
            output = self.valid_result(request)
            return replace(output, native=replace(
                output.native, attestation=replace(output.native.attestation, effort="low"),
            ))

        self.assertNotEqual(self._main(_PinnedFixtureRunner(wrong_effort)), 0)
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

        self.assertNotEqual(self._main(_PinnedFixtureRunner(unmanaged_receipt)), 0)
        self.assertEqual(self.last_hold(), "hold:managed-attestation-unverified")
        self.assertFalse(cr.MARKER.exists())

    def test_native_receipt_for_another_binding_cannot_mark_reviewed(self):
        for field, bad_val in (("session", ""), ("account_id", "other"), ("host_id", "other")):
            with self.subTest(field=field):
                self.proposal["pattern_id"] = "another-" + field
                cr.OUTBOX.write_bytes(json.dumps(self.proposal).encode() + b"\n")

                def unrelated(request, _field=field, _bad_val=bad_val):
                    result = self.valid_result(request)
                    return replace(result, native=replace(result.native, **{_field: _bad_val}))

                self.assertNotEqual(self._main(_PinnedFixtureRunner(unrelated)), 0)
                self.assertEqual(self.last_hold(), "hold:managed-native-binding-mismatch")
                self.assertFalse(cr.MARKER.exists())

    def test_control_or_padded_native_session_cannot_mark_reviewed(self):
        # The one shared session validator refuses sessions a receipt may not carry,
        # including control characters the old strip-only check let through.
        for index, session in enumerate((" native-x", "native\nx", "native\x00x", "")):
            with self.subTest(session=session):
                self.proposal["pattern_id"] = f"control-session-{index}"
                cr.OUTBOX.write_bytes(json.dumps(self.proposal).encode() + b"\n")

                def unvalidated(request, _session=session):
                    result = self.valid_result(request)
                    return replace(result, native=replace(result.native, session=_session))

                self.assertNotEqual(self._main(_PinnedFixtureRunner(unvalidated)), 0)
                self.assertEqual(self.last_hold(), "hold:managed-native-binding-mismatch")
                self.assertFalse(cr.MARKER.exists())

    def test_explicitly_unavailable_runner_cannot_use_direct_path(self):
        self.assertNotEqual(cr.main(managed_review=None), 0)
        self.assertEqual(self.last_hold(), "hold:managed-runner-unqualified")
        self.assertFalse(cr.MARKER.exists())

    def test_outbox_drift_after_managed_verdict_holds(self):
        # cycle 25 items 2/8 (frozen scenario E4, restored): the miner updates its REAL
        # outbox through its REAL writer, under the writer lock, while the review runs;
        # acceptance rechecks that outbox and holds stale-basis
        def stale(request):
            verdict = self.valid_result(request)
            _real_miner_append(cr.OUTBOX.parent, "later-example")
            return verdict

        self.assertNotEqual(self._main(_PinnedFixtureRunner(stale)), 0)
        self.assertEqual(self.last_hold(), "stale-basis")
        self.assertFalse(cr.MARKER.exists())

    def test_managed_entry_refuses_unreleased_lease_or_missing_terminal_receipt(self):
        for index, (case, expected_hold) in enumerate((
            ("missing", "hold:managed-terminal-unverified"),
            ("starting", "hold:managed-lease-unreleased"),
            ("wrong_ref", "hold:managed-lease-unreleased"),
        )):
            with self.subTest(case=case):
                self.proposal["pattern_id"] = f"term-gate-{index}"
                cr.OUTBOX.write_bytes(json.dumps(self.proposal).encode() + b"\n")

                def runner(request, _case=case):
                    res = self.valid_result(request)
                    if _case == "missing":
                        return replace(res, terminal_receipt=None)
                    if _case == "starting":
                        return replace(res, terminal_receipt=replace(res.terminal_receipt, lease_state="STARTING"))
                    return replace(res, terminal_receipt=replace(res.terminal_receipt, lease_terminal_ref="f" * 64))

                self.assertNotEqual(self._main(_PinnedFixtureRunner(runner)), 0)
                self.assertEqual(self.last_hold(), expected_hold)
                self.assertFalse(cr.MARKER.exists())

    def _real_authority(self):
        lease = LeaseStore(self.paths / "authority-lease.sqlite", pin_authority=True,
                           terminal_verifier=lambda _rec, _ref: True)
        lease.initialize(1, 0)
        return cr.ManagedReceiptAuthority(
            dispatch_root=self.worker.dispatcher.root.parent, lease_store=lease)

    def test_managed_entry_holds_fabricated_released_receipt(self):
        # A plain callable issues a self-consistent "released" receipt that no journal
        # or lease authority backs. The fields pass; the pinned verification must refuse.
        self.proposal["pattern_id"] = "fabricated-released"
        cr.OUTBOX.write_bytes(json.dumps(self.proposal).encode() + b"\n")
        self.assertNotEqual(cr.main(managed_review=lambda request: self.valid_result(request),
                                    receipt_authority=self._real_authority()), 0)
        self.assertEqual(self.last_hold(), "hold:managed-terminal-unverified")
        self.assertFalse(cr.MARKER.exists())

    def test_runner_that_fabricates_a_receipt_and_verifies_itself_holds(self):
        # The runner issues a receipt no journal or lease row backs and answers True from
        # its own verifier. The runner is not an authority: the controller-pinned journal
        # and lease authorities, independent of the runner object, refuse the receipt.
        class SelfVerifyingRunner:
            def __init__(inner):
                inner.verify_calls = 0

            def __call__(inner, request):
                return self.valid_result(request)

            def verify_terminal_receipt(inner, receipt):
                inner.verify_calls += 1
                return True

        runner = SelfVerifyingRunner()
        self.assertNotEqual(cr.main(managed_review=runner,
                                    receipt_authority=self._real_authority()), 0)
        self.assertEqual(self.last_hold(), "hold:managed-terminal-unverified")
        self.assertEqual(runner.verify_calls, 0)  # the runner's own verifier is never consulted
        self.assertFalse(cr.MARKER.exists())

    def test_managed_entry_requires_an_independently_pinned_receipt_authority(self):
        ran = []

        def runner(request):
            ran.append(request)
            return self.valid_result(request)

        # No authority: nothing runs, so no effect can precede the refusal.
        self.assertNotEqual(cr.main(managed_review=runner), 0)
        self.assertEqual(self.last_hold(), "hold:managed-receipt-authority-unpinned")
        self.assertEqual(ran, [])
        # A runner that offers its own object, or a duck-typed verifier, is not an authority.
        for fake in (runner, _PinnedFixtureRunner(runner), SimpleNamespaceAuthority()):
            self.assertNotEqual(cr.main(managed_review=runner, receipt_authority=fake), 0)
            self.assertEqual(self.last_hold(), "hold:managed-receipt-authority-unpinned")
        self.assertEqual(ran, [])
        # An unpinned lease store cannot become an authority.
        with self.assertRaises(ValueError):
            cr.ManagedReceiptAuthority(
                dispatch_root=self.worker.dispatcher.root.parent,
                lease_store=LeaseStore(self.paths / "unpinned.sqlite"))

    def test_managed_review_redacts_board_stdout_and_holds_and_stores_private_evidence(self):
        fake_home = self.worker.base / "home"
        board = fake_home / "data/msggraph/boards/infra/meta/board.jsonl"
        board.parent.mkdir(parents=True, exist_ok=True)
        board.write_text("", encoding="utf-8")
        secret_reason = "SECRET_RAW_REVIEWER_TEXT_TOKEN"
        self.stub_evidence_barrier()
        self.addCleanup(os.umask, os.umask(0o022))
        buf = io.StringIO()
        with (
            mock.patch.object(cr, "SILENT", False),
            mock.patch.object(cr.Path, "home", return_value=fake_home),
            mock.patch.object(cr, "post_board", side_effect=_REAL_POST_BOARD),
            mock.patch.object(cr, "_emit", side_effect=_REAL_EMIT),
            redirect_stdout(buf),
        ):
            def run_with_secret(request):
                identifier = cr.proposal_identity(self.proposal)
                output = (f"VERDICT {identifier} defer - {secret_reason} needs second check\n"
                          f"BATCH {request.batch} reviewed=1 accepts=0 rebut=0 defers=1\n").encode()
                return replace(self.valid_result(request), stdout=output)

            self.assertEqual(self._main(_PinnedFixtureRunner(run_with_secret)), 0)

        board_text = board.read_text(encoding="utf-8")
        stdout_text = buf.getvalue()
        holds_text = cr.HOLDS.read_text(encoding="utf-8") if cr.HOLDS.exists() else ""
        self.assertIn("posted", stdout_text)
        self.assertNotIn(secret_reason, board_text)
        self.assertNotIn(secret_reason, stdout_text)
        self.assertNotIn(secret_reason, holds_text)
        batch_dir = next(cr.REVIEWS.glob("batch-*"))
        self.assertFalse((batch_dir / "verdict.md").exists())
        priv_dir = batch_dir / "private-evidence"
        priv_file = priv_dir / "attempts" / cr.read_marker()["attempt_id"] / "verdict.md"
        self.assertTrue(priv_file.is_file())
        self.assertIn(secret_reason, priv_file.read_text(encoding="utf-8"))
        self.assertEqual(stat.S_IMODE(priv_dir.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(priv_file.stat().st_mode), 0o600)

    def test_managed_malformed_verdict_redacts_stdout_and_hold_log(self):
        secret_malformed = "SECRET_MALFORMED_LINE_TOKEN"
        self.addCleanup(os.umask, os.umask(0o022))
        buf = io.StringIO()
        with mock.patch.object(cr, "_emit", side_effect=_REAL_EMIT), redirect_stdout(buf):
            def run_malformed(request):
                bad = f"VERDICT bad {secret_malformed}\n".encode()
                return replace(self.valid_result(request), stdout=bad)

            self.assertNotEqual(self._main(_PinnedFixtureRunner(run_malformed)), 0)
        stdout_text = buf.getvalue()
        holds_text = cr.HOLDS.read_text(encoding="utf-8")
        self.assertNotIn(secret_malformed, stdout_text)
        self.assertNotIn(secret_malformed, holds_text)
        self.assertEqual(self.last_hold(), "review-rejected:verdict-schema")
        batch_dir = next(cr.REVIEWS.glob("batch-*"))
        priv_dir = batch_dir / "private-evidence"
        priv_rej = priv_dir / "verdict-rejected.txt"
        self.assertTrue(priv_rej.is_file())
        self.assertIn(secret_malformed, priv_rej.read_text(encoding="utf-8"))
        self.assertEqual(stat.S_IMODE(priv_dir.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(priv_rej.stat().st_mode), 0o600)

    def test_managed_intent_syncs_parent_dir_and_restart_refuses_redispatch(self):
        synced_paths = []
        orig_sync = cr._sync_dir_path
        runner = mock.Mock(side_effect=AssertionError("runner called despite parent sync failure"))

        def fail_reviews_parent_sync(path):
            synced_paths.append(str(path))
            if str(path) == str(cr.REVIEWS) and list(cr.REVIEWS.glob("*/managed-review-intent.json")):
                raise OSError("injected parent dir fsync failure")
            return orig_sync(path)

        with mock.patch.object(cr, "_sync_dir_path", side_effect=fail_reviews_parent_sync):
            self.assertNotEqual(self._main(_PinnedFixtureRunner(runner)), 0)
        self.assertEqual(self.last_hold(), "hold:managed-intent-unavailable")
        runner.assert_not_called()
        self.assertIn(str(cr.REVIEWS), synced_paths)

        # Now allow sync to succeed, crash in runner, and verify restart refuses re-dispatch.
        self.proposal["pattern_id"] = "restart-fence"
        cr.OUTBOX.write_bytes(json.dumps(self.proposal).encode() + b"\n")
        synced_paths.clear()

        def track_sync(path):
            synced_paths.append(str(path))
            return orig_sync(path)

        def crash_runner(_request):
            raise RuntimeError("simulated power loss after intent")

        with mock.patch.object(cr, "_sync_dir_path", side_effect=track_sync):
            self.assertNotEqual(self._main(_PinnedFixtureRunner(crash_runner)), 0)
        self.assertIn(str(cr.REVIEWS), synced_paths)
        replayed = mock.Mock(side_effect=AssertionError("re-dispatch after restart"))
        self.assertNotEqual(self._main(_PinnedFixtureRunner(replayed)), 0)
        self.assertEqual(self.last_hold(), "hold:managed-reconciliation")
        replayed.assert_not_called()


def setUpModule():
    from tools.swarmharness.test_scheduler_fixture import SchedulerFixture
    global _scheduler_fixture
    _scheduler_fixture = SchedulerFixture()


def tearDownModule():
    _scheduler_fixture.close()


def _real_miner_append(state, pattern_id, *, locked=True):
    """Frozen scenario E4: the miner's REAL writer (``composer.propose_claims``)
    appends to the real ``outbox.jsonl``, under the outbox-writer lock exactly as the
    installed wrapper takes it (``locked=False`` is a legacy, unlocked miner)."""
    import fcntl
    import os
    from . import composer
    from . import durable_fs
    state = Path(state)
    ranked = [{"pattern_id": pattern_id, "detector_id": "invented-detector",
               "detector_version": 1, "independent_incidents": 2, "opportunities": 3,
               "strata": ["invented"], "lane": "demand", "evidence": []}]
    fd = (durable_fs.open_fd_lock(state / "outbox.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW,
                                  0o600) if locked else None)
    try:
        if fd is not None:
            fcntl.flock(fd, fcntl.LOCK_EX)
        emitted, _report = composer.propose_claims(str(state), ranked, cap=1)
    finally:
        if fd is not None:
            os.close(fd)
    assert emitted, "the real writer appended nothing"
