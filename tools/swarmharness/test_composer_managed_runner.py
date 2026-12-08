"""Real integration tests for ManagedComposerRunner against Dispatcher, Store, and LeaseStore."""

from contextlib import ExitStack
from dataclasses import asdict, replace
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import time
from types import MappingProxyType
from unittest import TestCase, mock
import uuid

from . import broker_worker_adapter as bwa
from . import composer_review as cr
from . import review_jobs as jobs
from . import test_native_auth_observation as tnao
from . import test_broker_worker_adapter as fixtures
from .test_id_fixtures import fixture_binding, fixture_review_job_id, mint_attempt_id
from .auth_run_admission import AdmissionController, _test_only_unbound_admission
from .auth_run_lease import HoldCause, LeaseState, LeaseStore, ReleaseReceipt
from .native_auth_observation import (
    TrustedAcquisitionLog,
    TrustedProducer,
    observe_native_auth,
    register_provenance_verifier,
    resolve_executable_identity,
    seal_report,
)
from .composer_managed_runner import (
    ExpectedNativeIdentity,
    ManagedComposerRunner,
    ManagedRunnerHold,
    QualifiedNativeEvidence,
    QualifiedProducerRegistration,
    _canonical_digest,
)
from .review_completion import Admission

_NATIVE_STORE_DEFAULTS = {
    "account_id": "example-account",
    "host_id": "example-host",
    "source": "codex_turn_context",
    "model": "example-model-1",
    "effort": "high",
}

# One registered producer, log and verifier stack, shared by every test in this module.
# Its closures read the per-run clock and window values from _STACK_STATE, set by
# _activation_evidence, so the registered instances (and their digest) stay stable while
# each run issues fresh evidence for its own lease.
_STACK_STATE: dict = {"obs_now": 0.0, "now": 0}


def _stack_fp(account_id: str) -> str:
    return hashlib.sha256(f"sub:{account_id}".encode()).hexdigest()[:16]


def _stack_producer(b, *, activation=None, acquisition_log=None):
    obs_now, now = _STACK_STATE["obs_now"], _STACK_STATE["now"]
    prov = {
        "producer_code": "codex_ro",
        "source": "codex_readonly_status",
        "observed_at": obs_now,
        "acquired_at": obs_now,
        "scope": "account",
        "status_only": False,
        "billing_tier": "subscription",
        "group": "codex-default",
        "account_id": b["account_id"],
        "host_id": b["host_id"],
        "pool_id": b["pool_id"],
        "account_fingerprint": _stack_fp(b["account_id"]),
    }
    payload = {
        "ok": True,
        "auth": "valid",
        "windows": {
            "five_hour": {"used_fraction": 0.1, "reset_at": now + 18000},
            "weekly": {"used_percent": 10.0, "reset_at": now + 604800},
        },
    }
    if activation is not None:
        prov["lease_id"] = activation["lease_id"]
        prov["lease_expires_at"] = activation["expires_at"]
        prov["challenge"] = activation["challenge"]
        if acquisition_log is not None:
            prov["acquisition_id"] = acquisition_log.append(
                nonce=activation["challenge"], payload=payload,
                observed_at=prov["observed_at"], binding_id=b["binding_id"],
                account_fingerprint=prov["account_fingerprint"],
                executable=resolve_executable_identity(sys.executable),
            )["acquisition_id"]
    return {"identity": dict(b), "provenance": prov, "payload": payload}


def _stack_verifier(env, contract, b, *, activation=None, acquisition_log=None):
    out = {
        "verified": True,
        "report_seal": seal_report(env["identity"], env["provenance"], env["payload"]),
        "account_fingerprint": _stack_fp(b["account_id"]),
        "host_id": b["host_id"],
        "trust_class": contract.trust_class,
    }
    if activation is not None:
        acq_id = env["provenance"].get("acquisition_id")
        rec = acquisition_log.lookup(acq_id) if acquisition_log is not None and isinstance(acq_id, str) else None
        out["lease_id"] = activation["lease_id"]
        out["lease_expires_at"] = activation["expires_at"]
        out["acquisition_id"] = acq_id
        if rec is not None:
            out["nonce"] = rec["nonce"]
            out["acquired_at"] = rec["acquired_at"]
            out["payload_sha256"] = rec["payload_sha256"]
    return out


_STACK_LOG = TrustedAcquisitionLog(clock=lambda: _STACK_STATE["obs_now"])
_STACK_PRODUCER = TrustedProducer(_stack_producer, _STACK_LOG, executable=sys.executable)
_STACK_VERIFIER = register_provenance_verifier(_stack_verifier)
_STACK_REGISTRATION = QualifiedProducerRegistration("codex_ro", _STACK_PRODUCER, _STACK_VERIFIER)

# The route harness is qualified only through an instance-bound registration.
QUALIFIED_PRODUCERS = {"codex": _STACK_REGISTRATION}


def _runner(**kwargs):
    kwargs.setdefault("qualified_producers", QUALIFIED_PRODUCERS)
    return ManagedComposerRunner(**kwargs)


_CHILD_SCRIPT = """
import json, os, sys, uuid
from pathlib import Path

cfg = json.loads(sys.argv[1])
body = sys.stdin.buffer.read()
assert 'Proposal snapshot' in body.decode()
Path(cfg['marker']).write_bytes(body)
if cfg.get('stderr_bytes', 0):
    sys.stderr.buffer.write(b'e' * cfg['stderr_bytes'])
    sys.stderr.buffer.flush()
if cfg.get('raw_only'):
    sys.stdout.buffer.write(cfg['body'].encode())
else:
    store_data = json.loads(Path(cfg['native_store']).read_text())
    session_id = f"native-{uuid.uuid4().hex[:12]}"
    native_meta = {
        'session': session_id,
        'account_id': store_data.get('account_id'),
        'host_id': store_data.get('host_id'),
        'source': store_data.get('source'),
        'model': store_data.get('model'),
        'effort': store_data.get('effort'),
        'request_sha256': cfg['request_sha256'],
    }
    native_path = Path(cfg['native_session_dir']) / f"native-session-{cfg['operation_id']}-{os.getpid() + cfg.get('record_pid_offset', 0)}.json"
    native_path.write_text(json.dumps(native_meta))
    readback_session = cfg['readback_session'] if 'readback_session' in cfg else session_id
    sys.stdout.buffer.write(
        json.dumps({'provider': cfg.get('provider'), 'session': readback_session, 'native_session_file': str(native_path)}).encode()
        + b'\\n' + cfg['body'].encode()
    )
if cfg.get('extra_bytes', 0):
    sys.stdout.buffer.write(b'x' * cfg['extra_bytes'])
sys.stdout.buffer.flush()
"""


class _LazyReceiptAuthority(cr.ManagedReceiptAuthority):
    """The real journal-and-lease verification, resolved from the test's own record of the
    controller it prepared (the runner object is never consulted)."""

    def __init__(self, owner):
        object.__setattr__(self, "_owner", owner)

    @property
    def dispatch_root(self):
        return self._owner.last_dispatch_root.parent

    @property
    def lease_store(self):
        return self._owner.last_lease

    def verify(self, term, **current):
        owner = self._owner
        return cr.ManagedReceiptAuthority(
            dispatch_root=owner.last_dispatch_root.parent, lease_store=owner.last_lease).verify(term, **current)


class ComposerManagedRunnerTests(TestCase):
    def setUp(self) -> None:
        self.worker = fixtures.DispatchTests()
        self.addCleanup(self.worker.doCleanups)
        self.worker.setUp()
        self.paths = self.worker.base / "composer"
        self.paths.mkdir(mode=0o700)
        # Wall-clock epoch: the start barrier enforces the activation deadline with time.time().
        self.now = int(time.time())
        self.selection = {
            "role": "reviewer", "profile_ref": "example-profile", "harness": "codex",
            "binding_ref": "example-binding", "account_id": "example-account",
            "reasoning": "high", "adapter_ref": "example-adapter",
            "model": "example-model-1", "native_effort": "high",
            "host_id": "example-host", "digest": "d" * 64,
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
        stack.enter_context(mock.patch.object(cr, "resolve_transport", side_effect=AssertionError("direct path")))
        self.proposal = {"kind": "claim_proposal", "pattern_id": "example-fault",
                         "hypothesis": "An invented pattern needs a second measurement."}
        cr.OUTBOX.write_bytes(json.dumps(self.proposal).encode() + b"\n")
        self.native_store_path = self.paths / "native-account-store.json"
        self._native_store_written = False

    def _authority(self):
        return _LazyReceiptAuthority(self)

    def _write_native_store(self, **overrides) -> None:
        data = dict(_NATIVE_STORE_DEFAULTS)
        for key, val in overrides.items():
            if val is None:
                data.pop(key, None)
            else:
                data[key] = val
        self.native_store_path.write_text(json.dumps(data))
        self._native_store_written = True

    def _child_cfg(self, req: cr.ManagedReviewRequest, **overrides) -> dict:
        store_keys = {"account_id", "host_id", "source", "model", "effort"}
        store_overrides = {}
        for key in list(overrides.keys()):
            if key in store_keys:
                store_overrides[key] = overrides.pop(key)
        self._write_native_store(**store_overrides)
        cfg = {
            "marker": str(self.worker.marker),
            "provider": overrides.pop("provider", "openai"),
            "raw_only": bool(overrides.pop("raw_only", False)),
            "body": self._valid_stdout_body(req).decode(),
            "native_store": str(self.native_store_path),
            "native_session_dir": str(self.paths),
            "request_sha256": req.digest,
        }
        cfg.update(overrides)
        return cfg

    def _activation_evidence(self, binding: dict, *, lease_id: str, expires_at: int,
                             purpose: str = "activation", challenge: str | None = None,
                             producer=None, verifier=None):
        """Evidence issued by the registered stack (or a given producer and verifier)."""
        _STACK_STATE["obs_now"] = time.time()
        _STACK_STATE["now"] = self.now
        kwargs = dict(
            producer_code="codex_ro",
            trusted_producers={"codex_ro": producer or _STACK_PRODUCER},
            provenance_verifier=verifier or _STACK_VERIFIER,
            now=_STACK_STATE["obs_now"],
            ttl_s=30,
            requested_group="codex-default",
            requested_plan="subscription",
        )
        if purpose == "activation":
            kwargs.update(
                lease={
                    "lease_id": lease_id,
                    "binding_id": binding["binding_id"],
                    "account_id": binding["account_id"],
                    "host_id": binding["host_id"],
                    "active": True,
                    "expires_at": expires_at,
                },
                purpose="activation",
                activation_challenge=challenge,
            )
        else:
            kwargs["purpose"] = purpose
        return observe_native_auth(binding, **kwargs)

    def _prepare_context(self, request: cr.ManagedReviewRequest, *, child_cfg: dict | None = None,
                         authorize=None, reserve_producer: str | None = "codex_ro",
                         bind_instance: bool = True) -> dict:
        # Each prepared run gets a fresh 30 s activation window: the barrier enforces it against wall time.
        self.now = int(time.time())
        route = json.loads(request.route)
        brief_sha = hashlib.sha256(request.brief).hexdigest()
        route_sha = hashlib.sha256(request.route).hexdigest()
        unique = fixtures.uid()[:8]
        run_root = self.paths / f"run-{unique}"
        run_root.mkdir(mode=0o700)
        inv_root = run_root / "invocation"
        inv_root.mkdir(mode=0o700)
        controller_root = run_root / "controller"
        controller_root.mkdir(mode=0o700)

        envelope = dict(self.worker.store.get().state["envelope"])
        admission_obj = replace(Admission(**envelope["admission"]), prompt_sha256=brief_sha)
        envelope.update(
            admission=asdict(admission_obj),
            admission_digest=admission_obj.digest,
            original_request_sha256=request.digest,
            artifact_sha256=request.snapshot_sha256,
        )
        store = jobs.Store(run_root / "job")
        store.admit(envelope)
        # the attempt is minted by the lease authority the runner reserves at
        lease_path = run_root / "review-lease.sqlite"
        LeaseStore(lease_path).initialize(1, 0)
        claim = store.change(
            "claim", operation_id=fixtures.uid(), expected_revision=0,
            generation=0, attempt_id=mint_attempt_id(LeaseStore(lease_path)),
            data={"lease_seconds": 300},
        ).state
        attempt_id = claim["attempt"]["attempt_id"]
        token = claim["attempt"]["token"]
        staged = store.change(
            "stage", operation_id=fixtures.uid(), expected_revision=1, token=token,
            generation=0, data={"local_subject_digest": request.snapshot_sha256},
        ).state
        operation_id = fixtures.uid()

        def readback(data: bytes):
            if b"\n" not in data:
                return None
            head = data.split(b"\n", 1)[0]
            try:
                meta = json.loads(head)
            except ValueError:
                return None
            if not isinstance(meta, dict):
                return None
            native_meta = {}
            native_file = meta.get("native_session_file")
            if isinstance(native_file, str) and Path(native_file).is_file():
                native_meta = json.loads(Path(native_file).read_text())
            return {
                "model": native_meta.get("model"),
                "provider": meta.get("provider"),
                "effort": native_meta.get("effort"),
            }

        dispatcher = bwa.Dispatcher(
            controller_root,
            broker=fixtures.invocation.Broker(
                inv_root,
                worker_workspace=self.worker.workspace,
                qualified_local=True,
            ),
            policy_refs=dict(
                state_dir=str(self.worker.policy_state),
                live_yaml=str(self.worker.live),
                host_ref="example-host",
            ),
            gate=self.worker.dispatcher.gate,
            readback=readback,
        )

        cfg = child_cfg if child_cfg is not None else self._child_cfg(request)
        cfg["operation_id"] = operation_id

        def verify_terminal(lease_rec, terminal_ref: str) -> bool:
            # the lease job is the canonical hash that binds the review job
            if lease_rec.attempt_id != attempt_id or lease_rec.job_id != lease_job:
                return False
            if type(terminal_ref) is not str or len(terminal_ref) != 64:
                return False
            job_state = store.get().state
            if not isinstance(job_state, dict) or job_state.get("job_id") != staged["job_id"]:
                return False
            attempt = job_state.get("attempt") or {}
            reaped_exit = attempt.get("reaped_exit") or {}
            env = job_state.get("envelope") or {}
            if (attempt.get("attempt_id") != lease_rec.attempt_id
                    or env.get("original_request_sha256") != request.digest
                    or env.get("artifact_sha256") != request.snapshot_sha256):
                return False
            journal = bwa.Journal(Path(dispatcher._op_dir(operation_id)) / "journal.jsonl")
            journal.read()
            started_row = journal.last("child_started")
            exited_row = journal.last("child_exited")
            outcome_row = journal.last("outcome")
            if not started_row or not exited_row or not outcome_row:
                return False
            inv_digest = started_row.get("invocation_digest")
            exit_digest = hashlib.sha256(jobs._bytes(exited_row)).hexdigest()
            outcome_digest = hashlib.sha256(jobs._bytes(outcome_row)).hexdigest()
            if (reaped_exit.get("dispatch_operation_id") != operation_id
                    or reaped_exit.get("start_receipt_sha256") != attempt.get("receipt_sha256")
                    or reaped_exit.get("invocation_sha256") != inv_digest
                    or reaped_exit.get("child_exit_sha256") != exit_digest
                    or reaped_exit.get("exit_code") != 0):
                return False
            raw_stdout = (Path(started_row["broker_evidence"]) / "stdout").read_bytes()
            native = self._decode_native(raw_stdout)
            if native is None or native.attestation is None:
                return False
            if native.record_key != (operation_id, (started_row.get("child") or {}).get("pid")):
                return False
            expected_payload = dict(
                job_id=job_state["job_id"],
                attempt_id=attempt_id,
                operation_id=operation_id,
                start_receipt_sha256=attempt["receipt_sha256"],
                invocation_sha256=inv_digest,
                child_exit_sha256=exit_digest,
                request_sha256=request.digest,
                snapshot_sha256=request.snapshot_sha256,
                brief_sha256=brief_sha,
                route_sha256=route_sha,
                outbox_sha256=request.outbox_sha256,
                journal_digest=outcome_digest,
                stdout_sha256=hashlib.sha256(raw_stdout).hexdigest(),
                native_stdout_sha256=hashlib.sha256(native.stdout).hexdigest(),
                exit_code=0,
                session=native.session,
                account_id=native.account_id,
                host_id=native.host_id,
                binding_id=lease_rec.binding_id,
                attestation_sha256=_canonical_digest(asdict(native.attestation)),
            )
            return terminal_ref == _canonical_digest(expected_payload)

        lease = LeaseStore(
            lease_path,
            terminal_verifier=verify_terminal,
            pin_authority=True,
        )
        lease.initialize(1, 0)
        controller = (AdmissionController(lease) if bind_instance else _test_only_unbound_admission(lease))
        binding = dict(
            binding_id=route["binding_ref"], provider="openai",
            account_id=route["account_id"], host_id=route["host_id"],
            harness=route["harness"], pool_id="example-pool",
        )
        packet = dict(
            current=binding["binding_id"], candidates=[binding], pool_witnesses=[],
            slots={binding["binding_id"]: "example-slot"}, policy_revision=1,
            stop_generation=0, observations=[dict(
                binding, auth="valid", capacity="available",
                observed_at=self.now, valid_until=self.now + 30, reset_at=None,
            )],
        )
        instance = (_STACK_REGISTRATION.instance_id
                    if reserve_producer is not None and bind_instance else None)
        lease_job = controller.canonical_job_id(
            attempt_id, packet, review_job_id=staged["job_id"],
            producer_code=reserve_producer, producer_instance_id=instance)
        reserved = controller.reserve(
            attempt_id, lease_job, packet, review_job_id=staged["job_id"],
            binding=fixture_binding(attempt_id, lease_job, staged["job_id"]),
            producer_code=reserve_producer, producer_instance_id=instance)
        self.assertTrue(reserved.reservation.ok)
        self.now = reserved.reservation.lease.challenge_issued_at
        activation_ev = self._activation_evidence(
            binding, lease_id=attempt_id, expires_at=reserved.reservation.lease.valid_until,
            challenge=reserved.reservation.lease.activation_challenge,
        )

        stdin_path = run_root / "stdin"
        stdin_path.write_bytes(request.brief)
        stdin_path.chmod(0o400)

        self.last_store = store
        self.last_lease = lease
        self.last_controller = controller
        self.last_attempt = attempt_id
        self.last_inv_root = inv_root
        self.last_dispatch_root = dispatcher.root
        self.last_binding = binding
        return dict(
            dispatcher=dispatcher,
            store=store,
            admission=controller,
            admission_packet=packet,
            lease_release=lease.release,
            attempt_id=attempt_id,
            operation_id=operation_id,
            expected_revision=staged["revision"],
            token=token,
            generation=0,
            command=[sys.executable, "-I", "-c", _CHILD_SCRIPT, json.dumps(cfg)],
            environment=dict(self.worker.options["environment"]),
            cwd=self.worker.options["cwd"],
            stdin_path=stdin_path,
            expected_identity=ExpectedNativeIdentity(
                account_id=route["account_id"],
                host_id=route["host_id"], provider="openai",
                harness=route["harness"], binding_id=route["binding_ref"],
                pool_id="example-pool",
            ),
            expected_job_id=staged["job_id"],
            expected_lease_job_id=lease_job,
            authorize=(lambda _p, _s: True) if authorize is None else authorize,
            activation_evidence=activation_ev,
        )

    def _request(self, batch: str) -> cr.ManagedReviewRequest:
        # The request carries no session: the child generates its own native session.
        return cr.ManagedReviewRequest(
            batch=batch, batch_dir=self.paths / batch,
            outbox_sha256=hashlib.sha256(cr.OUTBOX.read_bytes()).hexdigest(),
            snapshot_sha256=hashlib.sha256(b"Proposal snapshot").hexdigest(),
            snapshot=b"Proposal snapshot", brief=b"Proposal snapshot",
            route=json.dumps(self.selection).encode(),
        )

    def _valid_stdout_body(self, request: cr.ManagedReviewRequest) -> bytes:
        identifier = cr.proposal_identity(self.proposal)
        return (
            f"VERDICT {identifier} defer - more independent observations required\n"
            f"BATCH {request.batch} reviewed=1 accepts=0 rebut=0 defers=1\n"
        ).encode()

    def _decode_native(self, raw: bytes) -> QualifiedNativeEvidence | None:
        if b"\n" not in raw:
            return None
        head = raw.split(b"\n", 1)[0]
        try:
            header = json.loads(head)
        except ValueError:
            return None
        if not isinstance(header, dict):
            return None
        native_file = header.get("native_session_file")
        if not isinstance(native_file, str) or not Path(native_file).is_file():
            return None
        meta = json.loads(Path(native_file).read_text())
        if not isinstance(meta, dict):
            return None
        readback_session = header.get("session")
        native_session = meta.get("session")
        if not all(isinstance(v, str) and bool(v) and v == v.strip() for v in (readback_session, native_session)):
            return None
        if readback_session != native_session:
            raise ManagedRunnerHold("native_binding_mismatch", reason="session_mismatch")
        source = meta.get("source")
        model = meta.get("model")
        effort = meta.get("effort")
        attestation = cr.br.Attestation(source, model, effort) if all(
            isinstance(v, str) and v for v in (source, model, effort)
        ) else None
        # The record is keyed by (operation_id, pid) in its file name; report that
        # key so the runner can refuse a record written for another invocation.
        keyed = re.fullmatch(r"native-session-(?P<op>.+)-(?P<pid>[0-9]+)\.json", Path(native_file).name)
        record_key = (keyed.group("op"), int(keyed.group("pid"))) if keyed else None
        return QualifiedNativeEvidence(
            session=native_session,
            account_id=meta.get("account_id") or "",
            host_id=meta.get("host_id") or "",
            attestation=attestation,
            request_sha256=meta.get("request_sha256"),
            stdout=raw,
            record_key=record_key,
        )

    def test_verified_exit_real_child_releases_exactly_once(self) -> None:
        release_calls: list[str] = []

        def prepare(req: cr.ManagedReviewRequest) -> dict:
            ctx = self._prepare_context(req)
            orig_release = self.last_lease.release

            def tracked_release(attempt_id, *, terminal_ref=None):
                release_calls.append(attempt_id)
                return orig_release(attempt_id, terminal_ref=terminal_ref)

            ctx["lease_release"] = tracked_release
            return ctx

        runner = _runner(prepare=prepare, native_decoder=self._decode_native)
        self.assertEqual(cr.main(managed_review=runner, receipt_authority=self._authority()), 0)
        self.assertEqual(cr.read_marker()["status"], "advisory-ok")
        self.assertTrue(self.worker.marker.is_file())
        self.assertEqual(release_calls, [self.last_attempt])
        self.assertEqual(self.last_lease.get_lease(self.last_attempt).state, LeaseState.RELEASED)

    def test_terminal_verifier_rejects_mismatched_64_hex_ref(self) -> None:
        def prepare(req: cr.ManagedReviewRequest) -> dict:
            ctx = self._prepare_context(req)
            orig_release = self.last_lease.release

            def bad_ref_release(attempt_id, *, terminal_ref=None):
                bad = orig_release(attempt_id, terminal_ref="f" * 64)
                self.assertFalse(bad.ok)
                self.assertFalse(bad.released)
                self.assertEqual(bad.hold.cause, HoldCause.TERMINAL_UNVERIFIED)
                return bad

            ctx["lease_release"] = bad_ref_release
            return ctx

        runner = _runner(prepare=prepare, native_decoder=self._decode_native)
        with self.assertRaises(ManagedRunnerHold) as raised:
            runner(self._request("b-badref"))
        self.assertEqual(raised.exception.code, "lease_release_failed")
        self.assertEqual(self.last_lease.get_lease(self.last_attempt).state, LeaseState.STARTING)

    def test_missing_opaque_attestation_gates_at_unknown_identity(self) -> None:
        def prepare(req: cr.ManagedReviewRequest) -> dict:
            return self._prepare_context(req, child_cfg=self._child_cfg(req, raw_only=True))

        runner = _runner(prepare=prepare, native_decoder=self._decode_native)
        with self.assertRaises(ManagedRunnerHold) as raised:
            runner(self._request("b1"))
        self.assertEqual(raised.exception.code, "unknown_native_identity")
        self.assertFalse(cr.MARKER.exists())
        self.assertEqual(self.last_lease.get_lease(self.last_attempt).state, LeaseState.STARTING)

        # Missing provider in child readback must also hold even with an otherwise valid attestation.
        def prepare_no_provider(req: cr.ManagedReviewRequest) -> dict:
            return self._prepare_context(req, child_cfg=self._child_cfg(req, provider=None))

        runner2 = _runner(prepare=prepare_no_provider, native_decoder=self._decode_native)
        with self.assertRaises(ManagedRunnerHold) as raised2:
            runner2(self._request("b1b"))
        self.assertEqual(raised2.exception.code, "child_failed")
        self.assertIn("execution_identity_unattested", raised2.exception.detail.get("reasons", ()))
        self.assertEqual(self.last_lease.get_lease(self.last_attempt).state, LeaseState.STARTING)

    def test_wrong_native_session_refuses_lease_release(self) -> None:
        # Readback session must match the child-generated native-session record.
        def prepare(req: cr.ManagedReviewRequest) -> dict:
            return self._prepare_context(req, child_cfg=self._child_cfg(req, readback_session="sess-mismatch"))

        runner = _runner(prepare=prepare, native_decoder=self._decode_native)
        with self.assertRaises(ManagedRunnerHold) as raised:
            runner(self._request("b2"))
        self.assertEqual(raised.exception.code, "native_binding_mismatch")
        self.assertFalse(cr.MARKER.exists())
        self.assertEqual(self.last_lease.get_lease(self.last_attempt).state, LeaseState.STARTING)

    def test_native_record_for_another_invocation_refuses_lease_release(self) -> None:
        # Rendezvous: the request has no session expectation, and a native record
        # written under another pid is refused even though its session is well formed.
        req = self._request("b2r")
        self.assertFalse(hasattr(req, "session"))

        def prepare(req: cr.ManagedReviewRequest) -> dict:
            return self._prepare_context(req, child_cfg=self._child_cfg(req, record_pid_offset=1))

        runner = _runner(prepare=prepare, native_decoder=self._decode_native)
        with self.assertRaises(ManagedRunnerHold) as raised:
            runner(req)
        self.assertEqual(raised.exception.code, "native_binding_mismatch")
        self.assertEqual(raised.exception.detail.get("reason"), "record_key_mismatch")
        self.assertFalse(cr.MARKER.exists())
        self.assertEqual(self.last_lease.get_lease(self.last_attempt).state, LeaseState.STARTING)

    def test_route_and_lease_binding_mismatch_hold_before_release(self) -> None:
        # 1. Caller override of immutable request route is refused pre-effect.
        def prepare_override(req: cr.ManagedReviewRequest) -> dict:
            ctx = self._prepare_context(req)
            ctx["requested"] = {"model": "other-model"}
            return ctx

        runner_override = _runner(prepare=prepare_override, native_decoder=self._decode_native)
        with self.assertRaises(ManagedRunnerHold) as raised:
            runner_override(self._request("b2a"))
        self.assertEqual(raised.exception.code, "pre_effect_refused")
        self.assertEqual(self.last_lease.get_lease(self.last_attempt).state, LeaseState.RESERVED)

        # 2. Attestation source mismatch against immutable request route holds before release.
        def prepare_bad_source(req: cr.ManagedReviewRequest) -> dict:
            return self._prepare_context(req, child_cfg=self._child_cfg(req, source="other_source"))

        runner_source = _runner(prepare=prepare_bad_source, native_decoder=self._decode_native)
        with self.assertRaises(ManagedRunnerHold) as raised_source:
            runner_source(self._request("b2b"))
        self.assertEqual(raised_source.exception.code, "native_binding_mismatch")
        self.assertEqual(raised_source.exception.detail.get("reason"), "attestation_source_mismatch")
        self.assertEqual(self.last_lease.get_lease(self.last_attempt).state, LeaseState.STARTING)

        # 3. Account/host mismatch against admitted lease binding holds before release.
        def prepare_bad_account(req: cr.ManagedReviewRequest) -> dict:
            return self._prepare_context(req, child_cfg=self._child_cfg(req, account_id="wrong-account"))

        runner_account = _runner(prepare=prepare_bad_account, native_decoder=self._decode_native)
        with self.assertRaises(ManagedRunnerHold) as raised_acct:
            runner_account(self._request("b2c"))
        self.assertEqual(raised_acct.exception.code, "native_binding_mismatch")
        self.assertEqual(self.last_lease.get_lease(self.last_attempt).state, LeaseState.STARTING)

    def test_pre_effect_refusal_does_not_launch_or_fabricate_proof(self) -> None:
        def prepare_missing_release(req: cr.ManagedReviewRequest) -> dict:
            ctx = self._prepare_context(req)
            ctx["lease_release"] = None
            return ctx

        runner = _runner(prepare=prepare_missing_release, native_decoder=self._decode_native)
        with self.assertRaises(ManagedRunnerHold) as raised:
            runner(self._request("b3a"))
        self.assertEqual(raised.exception.code, "pre_effect_refused")
        self.assertFalse(self.worker.marker.exists())
        self.assertFalse(cr.MARKER.exists())
        self.assertEqual(self.last_lease.get_lease(self.last_attempt).state, LeaseState.RESERVED)

        def prepare(req: cr.ManagedReviewRequest) -> dict:
            return self._prepare_context(req, authorize=lambda _p, _s: False)

        runner = _runner(prepare=prepare, native_decoder=self._decode_native)
        with self.assertRaises(ManagedRunnerHold) as raised:
            runner(self._request("b3"))
        self.assertEqual(raised.exception.code, "pre_effect_refused")
        self.assertEqual(raised.exception.detail.get("dispatcher_code"), "controller_verifier_refused")
        self.assertFalse(self.worker.marker.exists())
        self.assertFalse(cr.MARKER.exists())
        self.assertEqual(self.last_lease.get_lease(self.last_attempt).state, LeaseState.RESERVED)

    def test_ambiguous_launch_refuses_release(self) -> None:
        # 1. Real dispatcher launch_reconciliation_required before STARTING.
        def prepare_before_begin(req: cr.ManagedReviewRequest) -> dict:
            ctx = self._prepare_context(req)
            (self.last_inv_root / "stale.json").write_text("{}")
            return ctx

        runner = _runner(prepare=prepare_before_begin, native_decoder=self._decode_native)
        with self.assertRaises(ManagedRunnerHold) as raised:
            runner(self._request("b4a"))
        self.assertEqual(raised.exception.code, "ambiguous_launch")
        self.assertEqual(raised.exception.detail.get("dispatcher_code"), "launch_reconciliation_required")
        self.assertFalse(self.worker.marker.exists())
        self.assertFalse(cr.MARKER.exists())
        self.assertEqual(self.last_lease.get_lease(self.last_attempt).state, LeaseState.RESERVED)

        # 2. Real dispatcher launch_reconciliation_required after STARTING (STARTING retained).
        def prepare_after_begin(req: cr.ManagedReviewRequest) -> dict:
            ctx = self._prepare_context(req)
            self.assertTrue(
                ctx["admission"].begin(
                    ctx["attempt_id"],
                    ctx["expected_lease_job_id"],
                    ctx["admission_packet"],
                    activation_evidence=ctx["activation_evidence"],
                ).launch_granted
            )
            (self.last_inv_root / "intent.json").write_text("{}")
            return ctx

        runner = _runner(prepare=prepare_after_begin, native_decoder=self._decode_native)
        with self.assertRaises(ManagedRunnerHold) as raised:
            runner(self._request("b4b"))
        self.assertEqual(raised.exception.code, "ambiguous_launch")
        self.assertEqual(raised.exception.detail.get("dispatcher_code"), "launch_reconciliation_required")
        self.assertFalse(self.worker.marker.exists())
        self.assertFalse(cr.MARKER.exists())
        self.assertEqual(self.last_lease.get_lease(self.last_attempt).state, LeaseState.STARTING)

    def test_oversized_child_output_is_bounded_and_runner_cap_enforced(self) -> None:
        # 1. Real child writes oversized stdout -> bounded on disk while running; dispatcher fails child.
        def prepare_big_stdout(req: cr.ManagedReviewRequest) -> dict:
            return self._prepare_context(req, child_cfg=self._child_cfg(req, extra_bytes=1024 * 1024 + 64))

        runner = _runner(prepare=prepare_big_stdout, native_decoder=self._decode_native)
        with self.assertRaises(ManagedRunnerHold) as raised:
            runner(self._request("b5a"))
        self.assertEqual(raised.exception.code, "child_failed")
        self.assertLessEqual((self.last_inv_root / "stdout").stat().st_size, 1024 * 1024 + 1)
        self.assertEqual(self.last_lease.get_lease(self.last_attempt).state, LeaseState.STARTING)

        # 2. Real child writes oversized stderr -> bounded on disk while running.
        def prepare_big_stderr(req: cr.ManagedReviewRequest) -> dict:
            return self._prepare_context(req, child_cfg=self._child_cfg(req, stderr_bytes=1024 * 1024 + 64))

        runner_err = _runner(prepare=prepare_big_stderr, native_decoder=self._decode_native)
        with self.assertRaises(ManagedRunnerHold) as raised_err:
            runner_err(self._request("b5b"))
        self.assertEqual(raised_err.exception.code, "child_failed")
        self.assertLessEqual((self.last_inv_root / "stderr").stat().st_size, 1024 * 1024 + 1)
        self.assertEqual(self.last_lease.get_lease(self.last_attempt).state, LeaseState.STARTING)

        # 3. Runner's own bounded read independently rejects > _MAX_STDOUT_BYTES.
        req = self._request("b5c")
        ctx = self._prepare_context(req)
        runner_cap = _runner(native_decoder=self._decode_native)
        real_dispatch = ctx["dispatcher"].dispatch

        def dispatch_with_unbounded_file(*args, **kwargs):
            outcome = real_dispatch(*args, **kwargs)
            (Path(outcome.evidence_directory) / "stdout").write_bytes(b"a" * (1024 * 1024 + 16))
            return outcome

        self.enterContext(mock.patch.object(ctx["dispatcher"], "dispatch", side_effect=dispatch_with_unbounded_file))
        with self.assertRaises(ManagedRunnerHold) as raised_cap:
            runner_cap.run(request=req, **ctx)
        self.assertEqual(raised_cap.exception.code, "unknown_native_identity")
        self.assertEqual(raised_cap.exception.detail.get("reason"), "stdout_output_cap")
        self.assertEqual(self.last_lease.get_lease(self.last_attempt).state, LeaseState.STARTING)

    def test_missing_and_mismatched_waiter_receipt_refuses_lease_release(self) -> None:
        # 1. Missing reaped_exit holds with waiter_receipt_unverified.
        def prepare_missing(req: cr.ManagedReviewRequest) -> dict:
            ctx = self._prepare_context(req)
            orig_get = ctx["store"].get

            def get_without_reaped_exit():
                snap = orig_get()
                state = dict(snap.state)
                attempt = dict(state["attempt"])
                attempt.pop("reaped_exit", None)
                state["attempt"] = attempt
                return replace(snap, state=state)

            self.enterContext(mock.patch.object(ctx["store"], "get", side_effect=get_without_reaped_exit))
            return ctx

        runner = _runner(prepare=prepare_missing, native_decoder=self._decode_native)
        with self.assertRaises(ManagedRunnerHold) as raised:
            runner(self._request("b6a"))
        self.assertEqual(raised.exception.code, "waiter_receipt_unverified")
        self.assertEqual(self.last_lease.get_lease(self.last_attempt).state, LeaseState.STARTING)

        # 2. Valid-looking (64-hex) but mismatched child_exit_sha256 holds with waiter_receipt_mismatch.
        def prepare_mismatched(req: cr.ManagedReviewRequest) -> dict:
            ctx = self._prepare_context(req)
            orig_get = ctx["store"].get

            def get_with_mismatched_digest():
                snap = orig_get()
                state = dict(snap.state)
                attempt = dict(state["attempt"])
                if "reaped_exit" in attempt:
                    reaped = dict(attempt["reaped_exit"])
                    reaped["child_exit_sha256"] = "e" * 64
                    attempt["reaped_exit"] = reaped
                state["attempt"] = attempt
                return replace(snap, state=state)

            self.enterContext(mock.patch.object(ctx["store"], "get", side_effect=get_with_mismatched_digest))
            return ctx

        runner2 = _runner(prepare=prepare_mismatched, native_decoder=self._decode_native)
        with self.assertRaises(ManagedRunnerHold) as raised2:
            runner2(self._request("b6b"))
        self.assertEqual(raised2.exception.code, "waiter_receipt_mismatch")
        self.assertEqual(self.last_lease.get_lease(self.last_attempt).state, LeaseState.STARTING)

    def test_release_receipt_validation_and_idempotent_replay(self) -> None:
        # 1. Empty/unknown release response holds.
        def prepare_empty_release(req: cr.ManagedReviewRequest) -> dict:
            ctx = self._prepare_context(req)
            ctx["lease_release"] = lambda _attempt_id, *, terminal_ref=None: None
            return ctx

        runner = _runner(prepare=prepare_empty_release, native_decoder=self._decode_native)
        with self.assertRaises(ManagedRunnerHold) as raised:
            runner(self._request("b7a"))
        self.assertEqual(raised.exception.code, "lease_release_failed")
        self.assertEqual(self.last_lease.get_lease(self.last_attempt).state, LeaseState.STARTING)

        # 2. Real idempotent replay (ok=True, released=False) succeeds when confirming same attempt+ref.
        req = self._request("b7b")
        ctx = self._prepare_context(req)
        orig_release = self.last_lease.release

        def replay_release(attempt_id, *, terminal_ref=None):
            first = orig_release(attempt_id, terminal_ref=terminal_ref)
            self.assertTrue(first.ok and first.released)
            replay = orig_release(attempt_id, terminal_ref=terminal_ref)
            self.assertTrue(replay.ok and not replay.released)
            return replay

        ctx["lease_release"] = replay_release
        result = _runner(native_decoder=self._decode_native).run(request=req, **ctx)
        self.assertTrue(result.release_receipt.ok)
        self.assertFalse(result.release_receipt.released)
        self.assertEqual(result.release_receipt.lease.terminal_ref, result.terminal_digest)
        self.assertEqual(self.last_lease.get_lease(self.last_attempt).state, LeaseState.RELEASED)

    def test_missing_or_prelaunch_activation_evidence_holds_managed_admission(self) -> None:
        # 1. Missing activation_evidence holds at managed_admission_held without launching child.
        def prepare_missing_activation(req: cr.ManagedReviewRequest) -> dict:
            ctx = self._prepare_context(req)
            ctx["activation_evidence"] = None
            return ctx

        runner = _runner(prepare=prepare_missing_activation, native_decoder=self._decode_native)
        with self.assertRaises(ManagedRunnerHold) as raised:
            runner(self._request("b8a"))
        self.assertEqual(raised.exception.code, "managed_admission_held")
        self.assertFalse(self.worker.marker.exists())
        self.assertFalse(cr.MARKER.exists())
        self.assertEqual(self.last_lease.get_lease(self.last_attempt).state, LeaseState.RESERVED)

        # 2. Prelaunch-only (purpose="planning") evidence is rejected at begin.
        def prepare_prelaunch_only(req: cr.ManagedReviewRequest) -> dict:
            ctx = self._prepare_context(req)
            ctx["activation_evidence"] = self._activation_evidence(
                self.last_binding,
                lease_id=ctx["attempt_id"],
                expires_at=self.now + 30,
                purpose="planning",
            )
            return ctx

        # Planning evidence names no producer instance, so the instance-bound runner
        # refuses it before admission is even asked (admission itself rejecting planning
        # evidence is covered in test_auth_run_admission).
        runner2 = _runner(prepare=prepare_prelaunch_only, native_decoder=self._decode_native)
        with self.assertRaises(ManagedRunnerHold) as raised2:
            runner2(self._request("b8b"))
        self.assertEqual(raised2.exception.code, "pre_effect_refused")
        self.assertEqual(raised2.exception.detail.get("reason"), "producer_instance_mismatch")
        self.assertFalse(self.worker.marker.exists())
        self.assertFalse(cr.MARKER.exists())
        self.assertEqual(self.last_lease.get_lease(self.last_attempt).state, LeaseState.RESERVED)

    def test_broker_attempt_mismatch_and_invalid_receipt_contract_hold_before_release(self) -> None:
        # 1. Broker plan whose attempt_id differs from the validated lease is refused before release.
        req = self._request("b9a")
        ctx = self._prepare_context(req)
        bad_store = mock.MagicMock()
        bad_store.root = ctx["store"].root
        bad_state = json.loads(json.dumps(ctx["store"].get().state))
        bad_state["attempt"]["attempt_id"] = "different-attempt"
        bad_store.get.return_value = mock.Mock(state=bad_state)
        ctx_bad = dict(ctx, store=bad_store)
        with self.assertRaises(ManagedRunnerHold) as raised:
            _runner(native_decoder=self._decode_native).run(request=req, **ctx_bad)
        self.assertEqual(raised.exception.code, "pre_effect_refused")
        self.assertFalse(self.worker.marker.exists())
        self.assertEqual(self.last_lease.get_lease(self.last_attempt).state, LeaseState.RESERVED)

        # 2. Invalid Composer receipt contract (stdout is str instead of bytes) holds before release.
        req2 = self._request("b9b")
        ctx2 = self._prepare_context(req2)
        released_calls = []
        orig_release = ctx2["lease_release"]
        ctx2["lease_release"] = lambda *a, **kw: (released_calls.append(1), orig_release(*a, **kw))[1]

        def bad_stdout_decoder(raw: bytes) -> QualifiedNativeEvidence:
            ev = self._decode_native(raw)
            return QualifiedNativeEvidence(
                session=ev.session, account_id=ev.account_id, host_id=ev.host_id,
                attestation=ev.attestation, request_sha256=ev.request_sha256,
                stdout="not-bytes", record_key=ev.record_key,  # type: ignore[arg-type]
            )

        with self.assertRaises(ManagedRunnerHold) as raised2:
            _runner(native_decoder=bad_stdout_decoder).run(request=req2, **ctx2)
        self.assertEqual(raised2.exception.code, "unknown_native_identity")
        self.assertEqual(released_calls, [])
        self.assertEqual(self.last_lease.get_lease(self.last_attempt).state, LeaseState.STARTING)

    def test_second_authorization_refusal_and_post_release_hold_classify_correctly(self) -> None:
        # 1. Refusal at the second authorization check maps to pre_effect_refused (not child_failed).
        req = self._request("b10a")
        calls = []

        def fail_second(_plan, _state):
            calls.append(1)
            return len(calls) == 1

        ctx = self._prepare_context(req, authorize=fail_second)
        with self.assertRaises(ManagedRunnerHold) as raised:
            _runner(native_decoder=self._decode_native).run(request=req, **ctx)
        self.assertEqual(raised.exception.code, "pre_effect_refused")
        self.assertEqual(raised.exception.detail.get("dispatcher_code"), "controller_verifier_refused")
        self.assertEqual(self.last_lease.get_lease(self.last_attempt).state, LeaseState.RESERVED)

        # 2. Hold after barrier release (record_start fails after G write) maps to ambiguous_launch and retains STARTING.
        req2 = self._request("b10b")
        ctx2 = self._prepare_context(req2)
        orig_change = ctx2["store"].change

        def fail_record_start(action, **kwargs):
            if action == "record_start":
                raise jobs.Hold("post_release_store_lost")
            return orig_change(action, **kwargs)

        with mock.patch.object(ctx2["store"], "change", side_effect=fail_record_start):
            with self.assertRaises(ManagedRunnerHold) as raised2:
                _runner(native_decoder=self._decode_native).run(request=req2, **ctx2)
        self.assertEqual(raised2.exception.code, "ambiguous_launch")
        self.assertEqual(self.last_lease.get_lease(self.last_attempt).state, LeaseState.STARTING)

    def test_release_replay_across_intervening_job_revision(self) -> None:
        req = self._request("b11")
        ctx = self._prepare_context(req)
        runner = _runner(native_decoder=self._decode_native)
        first = runner.run(request=req, **ctx)
        self.assertTrue(first.release_receipt.ok)
        self.assertTrue(first.release_receipt.released)

        # Intervening suspend increments job revision after record_exit.
        state = self.last_store.get().state
        self.last_store.change(
            "suspend", operation_id=fixtures.uid(),
            expected_revision=state["revision"], generation=state["generation"],
            token=state["attempt"]["token"],
        )
        replay = runner.run(request=req, **ctx)
        self.assertTrue(replay.release_receipt.ok)
        self.assertFalse(replay.release_receipt.released)
        self.assertEqual(replay.terminal_digest, first.terminal_digest)

    def test_unqualified_route_harness_holds_activation_route_unqualified(self) -> None:
        req = self._request("b12")
        ctx = self._prepare_context(req)
        claude_route = {**json.loads(req.route), "harness": "claude"}
        claude_req = replace(req, route=json.dumps(claude_route, sort_keys=True).encode())
        with self.assertRaises(ManagedRunnerHold) as raised:
            _runner(native_decoder=self._decode_native).run(request=claude_req, **ctx)
        self.assertEqual(raised.exception.code, "activation_route_unqualified")
        self.assertFalse(self.worker.marker.exists())
        self.assertEqual(self.last_lease.get_lease(self.last_attempt).state, LeaseState.RESERVED)

    # ------------------------------------------------ gate-review fixes (items 3-8)

    def test_supplied_authorizer_must_return_literal_true(self) -> None:
        # A truthy refusal such as {"allowed": False} or 1 is not approval.
        for index, verdict in enumerate(({"allowed": False}, 1)):
            with self.subTest(verdict=verdict):
                req = self._request(f"b14{index}")
                ctx = self._prepare_context(req, authorize=lambda _p, _s, _v=verdict: _v)
                with self.assertRaises(ManagedRunnerHold) as raised:
                    _runner(native_decoder=self._decode_native).run(request=req, **ctx)
                self.assertEqual(raised.exception.code, "pre_effect_refused")
                self.assertEqual(raised.exception.detail.get("dispatcher_code"), "controller_verifier_refused")
                self.assertFalse(self.worker.marker.exists())
                self.assertEqual(self.last_lease.get_lease(self.last_attempt).state, LeaseState.RESERVED)

    def test_release_receipt_without_durable_authority_release_holds(self) -> None:
        # The callback reports a matching release, but the pinned authority row is still STARTING.
        def prepare(req: cr.ManagedReviewRequest) -> dict:
            ctx = self._prepare_context(req)

            def claims_release(attempt_id, *, terminal_ref=None):
                row = self.last_lease.get_lease(attempt_id)
                return ReleaseReceipt(True, True, replace(row, state=LeaseState.RELEASED, terminal_ref=terminal_ref))

            ctx["lease_release"] = claims_release
            return ctx

        runner = _runner(prepare=prepare, native_decoder=self._decode_native)
        with self.assertRaises(ManagedRunnerHold) as raised:
            runner(self._request("b15"))
        self.assertEqual(raised.exception.code, "lease_release_failed")
        self.assertEqual(raised.exception.detail.get("reason"), "authority_row_unreleased")
        self.assertEqual(self.last_lease.get_lease(self.last_attempt).state, LeaseState.STARTING)

    def test_stream_altered_after_reap_holds_before_release(self) -> None:
        # The reaped-exit row binds both captured streams; bytes changed after reap must hold.
        mutations = (
            ("stdout", "shortened", lambda raw: raw[:-5]),
            ("stdout", "replaced", lambda raw: raw.replace(b"VERDICT", b"VERDICX")),
            ("stderr", "appended", lambda raw: raw + b"x"),
        )
        for index, (stream, label, mutate) in enumerate(mutations):
            with self.subTest(stream=stream, change=label):
                req = self._request(f"b16{index}")
                ctx = self._prepare_context(
                    req, child_cfg=self._child_cfg(req, stderr_bytes=16) if stream == "stderr" else None
                )
                released = []
                orig_release = ctx["lease_release"]
                ctx["lease_release"] = lambda *a, _o=orig_release, **kw: (released.append(1), _o(*a, **kw))[1]
                real_dispatch = ctx["dispatcher"].dispatch

                def dispatch_then_alter(*args, _real=real_dispatch, _stream=stream, _mutate=mutate, **kwargs):
                    outcome = _real(*args, **kwargs)
                    path = Path(outcome.evidence_directory) / _stream
                    path.write_bytes(_mutate(path.read_bytes()))
                    return outcome

                with mock.patch.object(ctx["dispatcher"], "dispatch", side_effect=dispatch_then_alter):
                    with self.assertRaises(ManagedRunnerHold) as raised:
                        _runner(native_decoder=self._decode_native).run(request=req, **ctx)
                self.assertEqual(raised.exception.code, "waiter_receipt_mismatch")
                self.assertEqual(raised.exception.detail.get("reason"), "capture_mismatch")
                self.assertEqual(released, [])
                self.assertEqual(self.last_lease.get_lease(self.last_attempt).state, LeaseState.STARTING)

    def test_padded_or_control_session_refused_before_release(self) -> None:
        sessions = (" native-x", "native-x ", "native\nx", "native\x00x", "native\tx", "")
        for index, session in enumerate(sessions):
            with self.subTest(session=session):
                req = self._request(f"b17{index}")
                ctx = self._prepare_context(req)
                released = []
                orig_release = ctx["lease_release"]
                ctx["lease_release"] = lambda *a, _o=orig_release, **kw: (released.append(1), _o(*a, **kw))[1]

                def decoder(raw: bytes, _session=session) -> QualifiedNativeEvidence:
                    return replace(self._decode_native(raw), session=_session)

                with self.assertRaises(ManagedRunnerHold) as raised:
                    _runner(native_decoder=decoder).run(request=req, **ctx)
                self.assertEqual(raised.exception.code, "unknown_native_identity")
                self.assertEqual(released, [])
                self.assertEqual(self.last_lease.get_lease(self.last_attempt).state, LeaseState.STARTING)

    def test_unqualified_route_holds_before_dispatch_preparation(self) -> None:
        # With no configured qualified producer for the harness, preparation never runs.
        prepare = mock.Mock(side_effect=AssertionError("dispatch preparation reached"))
        runner = ManagedComposerRunner(prepare=prepare, native_decoder=self._decode_native)
        with self.assertRaises(ManagedRunnerHold) as raised:
            runner(self._request("b18a"))
        self.assertEqual(raised.exception.code, "activation_route_unqualified")
        prepare.assert_not_called()

        # A contract entry alone is not a configured producer.
        with self.assertRaises(ValueError):
            ManagedComposerRunner(qualified_producers={"codex": "not_a_producer"})

    def test_unqualified_route_hold_survives_cr_main(self) -> None:
        claude_selection = {**self.selection, "harness": "claude"}
        self.enterContext(mock.patch.object(cr, "select_route", return_value=(claude_selection, {}, 1)))
        runner = ManagedComposerRunner(
            prepare=mock.Mock(side_effect=AssertionError("dispatch preparation reached")),
            native_decoder=self._decode_native,
        )
        self.assertEqual(cr.main(managed_review=runner, receipt_authority=self._authority()), 2)
        emitted = cr._emit.call_args[0][0]
        self.assertEqual(emitted["status"], "hold:activation_route_unqualified")
        self.assertFalse(self.worker.marker.exists())

    def test_managed_release_holds_on_legacy_5_field_reaped_exit(self) -> None:
        req = self._request("b-legacy")
        ctx = self._prepare_context(req)
        real_get = ctx["store"].get

        def get_legacy():
            receipt = real_get()
            state = dict(receipt.state)
            attempt = dict(state["attempt"])
            if "reaped_exit" in attempt:
                reaped = dict(attempt["reaped_exit"])
                for k in ("stdout_bytes", "stdout_sha256", "stderr_bytes", "stderr_sha256"):
                    reaped.pop(k, None)
                attempt["reaped_exit"] = reaped
                state["attempt"] = attempt
            return replace(receipt, state=state)

        self.enterContext(mock.patch.object(ctx["store"], "get", side_effect=get_legacy))
        with self.assertRaises(ManagedRunnerHold) as raised:
            _runner(native_decoder=self._decode_native).run(request=req, **ctx)
        self.assertEqual(raised.exception.code, "waiter_receipt_unverified")
        self.assertEqual(raised.exception.detail.get("reason"), "missing_stream_digests")
        self.assertEqual(self.last_lease.get_lease(self.last_attempt).state, LeaseState.STARTING)

    def test_configured_codex_ro_rejects_codex_native_evidence(self) -> None:
        req = self._request("b-prod-mismatch")
        ctx = self._prepare_context(req)
        ev = ctx["activation_evidence"]
        ctx["activation_evidence"] = replace(ev, producer_code="codex_native")
        runner = ManagedComposerRunner(
            native_decoder=self._decode_native,
            qualified_producers=QUALIFIED_PRODUCERS,
        )
        with self.assertRaises(ManagedRunnerHold) as raised:
            runner.run(request=req, **ctx)
        self.assertEqual(raised.exception.code, "pre_effect_refused")
        self.assertEqual(raised.exception.detail.get("reason"), "producer_code_mismatch")
        self.assertFalse(self.last_lease.get_lease(self.last_attempt).challenge_consumed)

    def test_omitted_authorizer_holds_authorizer_required(self) -> None:
        req = self._request("b-no-auth")
        ctx = self._prepare_context(req)
        ctx["authorize"] = None
        with self.assertRaises(ManagedRunnerHold) as raised:
            _runner(native_decoder=self._decode_native).run(request=req, **ctx)
        self.assertEqual(raised.exception.code, "pre_effect_refused")
        self.assertEqual(raised.exception.detail.get("reason"), "authorizer_required")
        self.assertFalse(self.worker.marker.exists())

    def test_authorizer_receives_complete_plan_and_route(self) -> None:
        req = self._request("b-auth-plan")
        seen = []

        def inspect_and_approve(plan, _state):
            seen.append(dict(plan))
            return True

        ctx = self._prepare_context(req, authorize=inspect_and_approve)
        result = _runner(native_decoder=self._decode_native).run(request=req, **ctx)
        self.assertEqual(result.review_result.returncode, 0)
        self.assertTrue(seen)
        for plan in seen:
            self.assertEqual(plan["argv"], tuple(ctx["command"]))
            self.assertEqual(dict(plan["env"]), ctx["environment"])
            self.assertIsInstance(plan["cwd"], tuple)
            self.assertEqual(len(plan["cwd"]), 3)
            self.assertEqual(plan["cwd"][0], str(ctx["cwd"]))
            self.assertEqual(plan["stdin_digest"], hashlib.sha256(req.brief).hexdigest())
            self.assertEqual(dict(plan["route"], skipped=list(plan["route"]["skipped"])), json.loads(req.route))

    def test_replay_with_different_decoder_output_holds(self) -> None:
        req = self._request("b-replay-dec")
        ctx = self._prepare_context(req)
        orig_decode = self._decode_native
        first_decoder = lambda raw: orig_decode(raw)
        second_decoder = lambda raw: replace(orig_decode(raw), stdout=b"verdict-two\n")
        # The fixture's terminal verifier re-derives the evidence through self._decode_native,
        # so the decoder in force for the first release is the one it must match.
        self._decode_native = first_decoder
        res1 = _runner(native_decoder=first_decoder).run(request=req, **ctx)
        self.assertTrue(res1.release_receipt.ok)
        self.assertTrue(len(res1.review_result.stdout) > 0)
        with self.assertRaises(ManagedRunnerHold) as raised:
            _runner(native_decoder=second_decoder).run(request=req, **ctx)
        self.assertEqual(raised.exception.code, "lease_release_failed")

    def test_unbound_activation_challenge_holds_before_dispatch(self) -> None:
        req = self._request("b-unbound")
        ctx = self._prepare_context(req, reserve_producer=None, bind_instance=False)
        with self.assertRaises(ManagedRunnerHold) as raised:
            _runner(native_decoder=self._decode_native).run(request=req, **ctx)
        self.assertEqual(raised.exception.code, "pre_effect_refused")
        self.assertEqual(raised.exception.detail.get("reason"), "producer_code_unbound")
        self.assertFalse(self.worker.marker.exists())

    def test_mutating_caller_containers_after_dispatch_cannot_alter_authorized_plan(self) -> None:
        req = self._request("b-frozen-plan")
        seen = []

        def inspect_immutable(plan, state):
            self.assertIsInstance(plan, MappingProxyType)
            self.assertIsInstance(plan["argv"], tuple)
            self.assertIsInstance(plan["env"], MappingProxyType)
            self.assertIsInstance(plan["cwd"], tuple)
            self.assertEqual(len(plan["cwd"]), 3)
            self.assertIsInstance(plan["route"], MappingProxyType)
            with self.assertRaises(TypeError):
                plan["argv"] = ()
            with self.assertRaises(TypeError):
                plan["env"]["TAMPER"] = "1"
            seen.append(plan)
            return True

        ctx = self._prepare_context(req, authorize=inspect_immutable)
        orig_command = list(ctx["command"])
        orig_env = dict(ctx["environment"])
        saved_ev = ctx.pop("activation_evidence")

        def mutating_observer(_lease_rec, _binding):
            # Mutate the caller's containers after run() has been entered.
            ctx["command"].append("TAMPERED_ARG")
            ctx["environment"]["TAMPERED_ENV"] = "1"
            return saved_ev

        result = _runner(native_decoder=self._decode_native).run(
            request=req, activation_observer=mutating_observer, **ctx,
        )
        self.assertEqual(result.review_result.returncode, 0)
        self.assertTrue(seen)
        self.assertEqual(seen[0]["argv"], tuple(orig_command))
        self.assertEqual(dict(seen[0]["env"]), orig_env)

    def test_distinct_registered_substitute_for_producer_log_or_verifier_is_refused_codex(self) -> None:
        # Producer, log and verifier are registered instances and the challenge binds the
        # digest of the exact registered triple. A distinct but properly registered
        # producer, log or verifier issues genuine lease-bound evidence for a different
        # digest; both the runner and admission refuse it.
        for label in ("producer", "log", "verifier"):
            with self.subTest(substitute=label):
                req = self._request(f"b-inst-{label}")
                ctx = self._prepare_context(req)
                lease_rec = self.last_lease.get_lease(self.last_attempt)
                sub_log = (TrustedAcquisitionLog(clock=lambda: _STACK_STATE["obs_now"])
                           if label == "log" else _STACK_LOG)
                sub_producer = (_STACK_PRODUCER if label == "verifier"
                                else TrustedProducer(_stack_producer, sub_log, executable=sys.executable))
                sub_verifier = (register_provenance_verifier(
                    lambda *a, **k: _stack_verifier(*a, **k))
                    if label == "verifier" else _STACK_VERIFIER)
                evidence = self._activation_evidence(
                    self.last_binding, lease_id=self.last_attempt,
                    expires_at=lease_rec.valid_until, challenge=lease_rec.activation_challenge,
                    producer=sub_producer, verifier=sub_verifier)
                self.assertEqual(evidence.evidence, "lease_bound")
                self.assertNotEqual(evidence.producer_instance_id, _STACK_REGISTRATION.instance_id)
                ctx["activation_evidence"] = evidence
                # Admission alone refuses it, without any help from the runner.
                refused = ctx["admission"].begin(
                    self.last_attempt, lease_rec.job_id, ctx["admission_packet"],
                    activation_evidence=evidence)
                self.assertFalse(refused.launch_granted)
                self.assertEqual(refused.decision.reason, "activation_binding_mismatch")
                with self.assertRaises(ManagedRunnerHold) as raised:
                    _runner(native_decoder=self._decode_native).run(request=req, **ctx)
                self.assertEqual(raised.exception.code, "pre_effect_refused")
                self.assertEqual(raised.exception.detail.get("reason"), "producer_instance_mismatch")
                self.assertFalse(self.last_lease.get_lease(self.last_attempt).challenge_consumed)
                self.assertFalse(self.worker.marker.exists())

        # The registered instances themselves qualify and run to a verified release.
        req_ok = self._request("b-inst-ok")
        ctx_ok = self._prepare_context(req_ok)
        out = _runner(native_decoder=self._decode_native).run(request=req_ok, **ctx_ok)
        self.assertEqual(out.review_result.returncode, 0)

    def test_code_only_registration_and_reservation_are_refused_on_the_managed_path(self) -> None:
        # A plain producer-code entry is refused at construction.
        with self.assertRaises(ValueError):
            ManagedComposerRunner(qualified_producers={"codex": "codex_ro"})
        # A registration whose reservation carries only the producer code, or whose
        # admission does not require instance binding, never dispatches.
        req = self._request("b-code-only-reservation")
        ctx = self._prepare_context(req, bind_instance=False)
        with self.assertRaises(ManagedRunnerHold) as raised:
            _runner(native_decoder=self._decode_native).run(request=req, **ctx)
        self.assertEqual(raised.exception.code, "pre_effect_refused")
        self.assertEqual(raised.exception.detail.get("reason"), "producer_instance_mismatch")
        self.assertFalse(self.worker.marker.exists())
        # Even a correctly bound reservation is refused when the admission authority
        # does not itself require instance binding.
        req2 = self._request("b-code-only-admission")
        ctx2 = self._prepare_context(req2)
        ctx2["admission"]._require_instance_binding = False
        with self.assertRaises(ManagedRunnerHold) as raised2:
            _runner(native_decoder=self._decode_native).run(request=req2, **ctx2)
        self.assertEqual(raised2.exception.detail.get("reason"), "admission_instance_binding_required")
        self.assertFalse(self.worker.marker.exists())
        # The test-only seam is a module constant production never sets.
        import tools.swarmharness.composer_managed_runner as runner_module
        self.assertIs(runner_module._CODE_ONLY_REGISTRATIONS_ALLOWED, False)
        with mock.patch.object(runner_module, "_CODE_ONLY_REGISTRATIONS_ALLOWED", True):
            ManagedComposerRunner(qualified_producers={"codex": "codex_ro"})

    def test_release_barrier_sync_failure_holds_without_release(self) -> None:
        req = self._request("b-release-barrier")
        ctx = self._prepare_context(req)
        evidence_root = ctx["dispatcher"].root.parent
        real_syncdir = bwa.storage._syncdir
        real_confirm = bwa.Dispatcher.confirm_durable
        # Armed AT the release barrier: first-use directory creation also syncs the
        # evidence root's entry through its established ancestors (every attempt), so
        # a failure armed from the start would stop the dispatch before launch instead.
        armed = {"on": False}

        def fail_evidence_root_sync(path):
            if armed["on"] and str(path) == str(evidence_root):
                raise OSError("injected evidence root fsync failure")
            return real_syncdir(path)

        def confirm_durable(self_dispatcher, operation_id):
            armed["on"] = True
            return real_confirm(self_dispatcher, operation_id)

        with mock.patch.object(bwa.storage, "_syncdir", side_effect=fail_evidence_root_sync), \
                mock.patch.object(bwa.Dispatcher, "confirm_durable", confirm_durable):
            with self.assertRaises(ManagedRunnerHold) as raised:
                _runner(native_decoder=self._decode_native).run(request=req, **ctx)
        self.assertEqual(raised.exception.code, "lease_release_failed")
        self.assertEqual(raised.exception.detail.get("reason"), "evidence_ancestry_unsynced")
        self.assertEqual(self.last_lease.get_lease(self.last_attempt).state, LeaseState.STARTING)

    def test_verify_terminal_receipt_only_accepts_what_this_runner_issued(self) -> None:
        req = self._request("b-verify-issued")
        ctx = self._prepare_context(req)
        runner = _runner(native_decoder=self._decode_native)
        term = runner.run(request=req, **ctx).review_result.terminal_receipt
        self.assertTrue(runner.verify_terminal_receipt(term))
        self.assertFalse(runner.verify_terminal_receipt(replace(term, journal_digest="0" * 64)))
        self.assertFalse(runner.verify_terminal_receipt(replace(term, child_exit_sha256="1" * 64)))
        self.assertFalse(_runner(native_decoder=self._decode_native).verify_terminal_receipt(term))
        # The identical receipt is refused once the pinned journal path holds a different
        # journal with the same operation: the reaped exit row and outcome must match.
        pinned = runner._issued[term.terminal_digest]
        original_path = pinned["journal_path"]
        foreign_dir = self.worker.base / "foreign-journal"
        foreign_dir.mkdir(mode=0o700)
        foreign = bwa.Journal(foreign_dir / "journal.jsonl")
        foreign.append("child_exited", child=dict(operation_id=term.operation_id, pid=1),
                       exit=1, timed_out=False, reasons=[], broker_cause=None,
                       native_effect=None, capture_seal=None)
        foreign.append("outcome", outcome=dict(exit=1))
        pinned["journal_path"] = foreign.path
        self.assertFalse(runner.verify_terminal_receipt(term))
        pinned["journal_path"] = original_path
        self.assertTrue(runner.verify_terminal_receipt(term))

    def test_terminal_evidence_survives_a_short_write(self) -> None:
        import tools.swarmharness.composer_managed_runner as runner_module
        req = self._request("b-short-write")
        ctx = self._prepare_context(req)
        real_write = os.write
        calls = []

        def short_write(fd, data):
            if not _is_evidence_fd(fd):
                return real_write(fd, data)
            calls.append(len(data))
            return real_write(fd, bytes(data)[:7])

        with mock.patch.object(runner_module.os, "write", side_effect=short_write):
            result = _runner(native_decoder=self._decode_native).run(request=req, **ctx)
        self.assertGreater(len(calls), 1)
        record = Path(ctx["dispatcher"]._op_dir(result.outcome.operation_id)) / cr._TERMINAL_EVIDENCE
        self.assertEqual(runner_module._terminal_evidence_digest(record), result.terminal_digest)
        self.assertEqual(self.last_lease.get_lease(self.last_attempt).state, LeaseState.RELEASED)

    def test_tampered_terminal_evidence_blocks_release(self) -> None:
        import tools.swarmharness.composer_managed_runner as runner_module
        req = self._request("b-evidence-tamper")
        ctx = self._prepare_context(req)
        real_write_exclusive = runner_module.durable_fs.write_exclusive_durable

        def tamper_after_publish(path, data, stop_at=None, *, mode=0o600):
            target = real_write_exclusive(path, data, stop_at=stop_at, mode=mode)
            if Path(target).name == cr._TERMINAL_EVIDENCE:
                parsed = json.loads(Path(target).read_bytes())
                parsed["exit_code"] = 99
                Path(target).write_bytes(
                    json.dumps(parsed, sort_keys=True, separators=(",", ":")).encode())
            return target

        with mock.patch.object(
            runner_module.durable_fs, "write_exclusive_durable", side_effect=tamper_after_publish
        ):
            with self.assertRaises(ManagedRunnerHold) as raised:
                _runner(native_decoder=self._decode_native).run(request=req, **ctx)
        self.assertEqual(raised.exception.code, "lease_release_failed")
        self.assertEqual(raised.exception.detail.get("reason"), "terminal_evidence_unwritten")
        self.assertEqual(self.last_lease.get_lease(self.last_attempt).state, LeaseState.STARTING)

    def test_a_zero_progress_write_is_refused_not_looped(self) -> None:
        import tools.swarmharness.composer_managed_runner as runner_module
        req = self._request("b-zero-write")
        ctx = self._prepare_context(req)
        real_write = os.write

        def zero_write(fd, data):
            return 0 if _is_evidence_fd(fd) else real_write(fd, data)

        with mock.patch.object(runner_module.os, "write", side_effect=zero_write):
            with self.assertRaises(ManagedRunnerHold) as raised:
                _runner(native_decoder=self._decode_native).run(request=req, **ctx)
        self.assertEqual(raised.exception.detail.get("reason"), "terminal_evidence_unwritten")
        self.assertEqual(self.last_lease.get_lease(self.last_attempt).state, LeaseState.STARTING)

    def test_terminal_verifier_reads_the_evidence_file(self) -> None:
        req = self._request("b-verify-reads-file")
        ctx = self._prepare_context(req)
        runner = _runner(native_decoder=self._decode_native)
        result = runner.run(request=req, **ctx)
        term = result.review_result.terminal_receipt
        self.assertTrue(runner.verify_terminal_receipt(term))
        record = runner._issued[term.terminal_digest]["evidence_path"]
        original = record.read_bytes()
        data = json.loads(original)
        data["exit_code"] = 5
        record.write_bytes(json.dumps(data, sort_keys=True, separators=(",", ":")).encode())
        self.assertFalse(runner.verify_terminal_receipt(term))
        record.unlink()
        self.assertFalse(runner.verify_terminal_receipt(term))
        record.write_bytes(original)
        self.assertTrue(runner.verify_terminal_receipt(term))


def _is_evidence_fd(fd) -> bool:
    try:
        return os.readlink("/proc/self/fd/%d" % fd).endswith(cr._TERMINAL_EVIDENCE)
    except OSError:
        return False


class _Reached(Exception):
    code = "invalid_dispatch_input"


class _StubDispatcher:
    """Never launches: records that the runner got past every producer gate."""

    def __init__(self) -> None:
        self.reached = False

    def dispatch(self, *args, **kwargs):
        self.reached = True
        raise _Reached()


class RunnerInstanceBindingAllHarnessTests(tnao.HarnessCaseMixin, TestCase):
    """The runner and admission refuse a distinct-but-registered producer, log or verifier
    on codex, antigravity and claude (before any dispatch)."""

    def _run_case(self, binding, harness, pcode, group, buckets, make_prod, make_ver,
                  producer, verifier, reg):
        clock, store, controller, packet = self._managed_world(binding)
        attempt_r = mint_attempt_id(store)
        review_r = fixture_review_job_id("job-r")
        digest = reg.instance_id
        job_r = controller.canonical_job_id(attempt_r, packet, review_job_id=review_r,
                                            producer_code=pcode, producer_instance_id=digest)
        reserved = controller.reserve(attempt_r, job_r, packet, review_job_id=review_r,
                                      binding=fixture_binding(attempt_r, job_r, review_r),
                                      producer_code=pcode, producer_instance_id=digest)
        self.assertTrue(reserved.reservation.ok)
        self.last_run_case = (attempt_r, job_r)
        stored = store.get_lease(attempt_r)
        clock["t"] = tnao.NOW
        evidence = self._managed_evidence(binding, pcode, group, buckets, producer, verifier, stored)
        route = dict(harness=harness, model="example-model-1", provider=binding["provider"],
                     native_effort="high", account_id=binding["account_id"],
                     host_id=binding["host_id"], native_source="example_source",
                     binding_ref=binding["binding_id"])
        snapshot = b"Proposal snapshot"
        request = cr.ManagedReviewRequest(
            batch="b-sub", batch_dir=Path("/var/tmp/example-batch"), outbox_sha256="a" * 64,
            snapshot_sha256=hashlib.sha256(snapshot).hexdigest(), snapshot=snapshot,
            brief=b"brief", route=json.dumps(route, sort_keys=True).encode())
        dispatcher = _StubDispatcher()
        runner = ManagedComposerRunner(qualified_producers={harness: reg})
        kwargs = dict(
            request=request, dispatcher=dispatcher, store=object(), admission=controller,
            admission_packet=packet, lease_release=lambda attempt_id, **kw: None,
            attempt_id=attempt_r, operation_id=str(uuid.uuid4()), expected_revision=1,
            token="token", generation=0, command=[sys.executable, "-I", "-c", "pass"],
            environment=(reg.producer.credential_context()
                         if callable(getattr(reg.producer, "credential_context", None)) else {}),
            cwd="/", stdin_path="/dev/null",
            expected_identity=ExpectedNativeIdentity(
                account_id=binding["account_id"], host_id=binding["host_id"],
                provider=binding["provider"], binding_id=binding["binding_id"]),
            native_decoder=lambda raw: None, authorize=lambda plan, state: True,
            activation_evidence=evidence,
        )
        return runner, kwargs, dispatcher, controller, evidence, packet

    def test_exact_instances_pass_the_producer_gate_and_each_substitute_is_refused(self) -> None:
        for harness, binding, pcode, group, buckets, make_prod, make_ver in self._harness_cases():
            log = TrustedAcquisitionLog(clock=lambda: tnao.NOW, log_id=f"run-log-{harness}")
            prod = make_prod(log)
            ver = register_provenance_verifier(make_ver())
            reg = QualifiedProducerRegistration(pcode, prod, ver)
            with self.subTest(harness=harness, substitute="none"):
                runner, kwargs, dispatcher, *_ = self._run_case(
                    binding, harness, pcode, group, buckets, make_prod, make_ver, prod, ver, reg)
                with self.assertRaises(ManagedRunnerHold) as raised:
                    runner.run(**kwargs)
                self.assertTrue(dispatcher.reached)
                self.assertEqual(raised.exception.detail.get("dispatcher_code"), "invalid_dispatch_input")
            for label, sub_prod, sub_ver in self._distinct_registered_substitutes(
                    make_prod, make_ver, log, prod, ver):
                with self.subTest(harness=harness, substitute=label):
                    runner, kwargs, dispatcher, controller, evidence, packet = self._run_case(
                        binding, harness, pcode, group, buckets, make_prod, make_ver,
                        sub_prod, sub_ver, reg)
                    self.assertEqual(evidence.evidence, "lease_bound")
                    self.assertNotEqual(evidence.producer_instance_id, reg.instance_id)
                    with self.assertRaises(ManagedRunnerHold) as raised:
                        runner.run(**kwargs)
                    self.assertEqual(raised.exception.code, "pre_effect_refused")
                    self.assertEqual(raised.exception.detail.get("reason"), "producer_instance_mismatch")
                    self.assertFalse(dispatcher.reached)
                    refused = controller.begin(*self.last_run_case, packet, activation_evidence=evidence)
                    self.assertFalse(refused.launch_granted)
                    self.assertEqual(refused.decision.reason, "activation_binding_mismatch")


class ClaudeRouteQualificationTests(TestCase):
    def test_claude_route_proceeds_with_claude_native_and_holds_without(self) -> None:
        req = cr.ManagedReviewRequest(
            batch="b-claude-route",
            batch_dir=Path("/var/tmp/example-batch"),
            outbox_sha256="a" * 64,
            snapshot_sha256="b" * 64,
            snapshot=b"Proposal snapshot",
            brief=b"brief",
            route=json.dumps({"harness": "claude", "profile": "example"}, sort_keys=True).encode(),
        )
        unwired = ManagedComposerRunner(
            prepare=mock.Mock(side_effect=AssertionError("prepare should not run")),
            qualified_producers=QUALIFIED_PRODUCERS,
        )
        with self.assertRaises(ManagedRunnerHold) as raised:
            unwired(req)
        self.assertEqual(raised.exception.code, "activation_route_unqualified")

        prepare = mock.Mock(side_effect=RuntimeError("passed_route_gate"))
        wired = ManagedComposerRunner(
            prepare=prepare,
            qualified_producers={"claude": QualifiedProducerRegistration(
                "claude_native",
                TrustedProducer(lambda b: {}, TrustedAcquisitionLog()),
                register_provenance_verifier(lambda *a, **k: {}))},
        )
        with self.assertRaisesRegex(RuntimeError, "passed_route_gate"):
            wired(req)
        prepare.assert_called_once_with(req)


def setUpModule():
    from tools.swarmharness.test_scheduler_fixture import SchedulerFixture
    global _scheduler_fixture
    _scheduler_fixture = SchedulerFixture()


def tearDownModule():
    _scheduler_fixture.close()
