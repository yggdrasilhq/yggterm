from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timezone
import hashlib
import os
from pathlib import Path
import sqlite3
from contextlib import closing
import tempfile
import unittest

from .auth_run_admission import AdmissionController, _test_only_unbound_admission
from .auth_run_lease import HoldCause, LeaseState, LeaseStore
from .test_id_fixtures import (
    fixture_binding, fixture_job_id, fixture_review_job_id, mint_attempt_id,
)
from .native_auth_observation import (
    TrustedAcquisitionLog,
    TrustedProducer,
    observe_native_auth,
    register_provenance_verifier,
    seal_report,
)

NOW = 1_700_000_000


def _fp(account_id: str) -> str:
    return hashlib.sha256(f"sub:{account_id}".encode("utf-8")).hexdigest()[:16]


def _activation_evidence(
    identity,
    *,
    lease_id,
    expires_at,
    now,
    observed_at=None,
    acquired_at=None,
    ttl_s=300,
    challenge=None,
    auth="valid",
    capacity="available",
):
    obs_at = now if observed_at is None else observed_at
    acq_at = now if acquired_at is None else acquired_at
    reset_utc = datetime.fromtimestamp(obs_at + 18000, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    use_codex = identity["harness"] == "codex"
    producer_code = "codex_ro" if use_codex else "ag_native"
    lease = {
        "lease_id": lease_id,
        "binding_id": identity["binding_id"],
        "account_id": identity["account_id"],
        "host_id": identity["host_id"],
        "active": True,
        "expires_at": expires_at,
    }

    def producer(b, *, activation=None, acquisition_log=None):
        prov = {
            "producer_code": producer_code,
            "source": "codex_readonly_status" if use_codex else "antigravity_native_meter",
            "observed_at": obs_at,
            "acquired_at": acq_at,
            "scope": "account",
            "status_only": False,
            "billing_tier": "subscription",
            "group": "codex-default" if use_codex else "ag-four-group",
            "account_id": b["account_id"],
            "host_id": b["host_id"],
            "pool_id": b["pool_id"],
            "account_fingerprint": _fp(b["account_id"]),
            "lease_id": activation["lease_id"],
            "lease_expires_at": activation["expires_at"],
            "challenge": activation["challenge"],
        }
        if not use_codex:
            prov["independently_attested"] = True
        if use_codex:
            windows = (
                {
                    "five_hour": {"used_fraction": 1.0, "reset_at": obs_at + 600},
                    "weekly": {"used_percent": 30.0, "reset_at": obs_at + 604800},
                }
                if capacity == "exhausted"
                else {
                    "five_hour": {"used_fraction": 0.2, "reset_at_utc": reset_utc},
                    "weekly": {"used_percent": 30.0, "reset_at": obs_at + 604800},
                }
            )
            payload = {"ok": True, "auth": auth, "windows": windows}
        else:
            payload = {
                "auth": auth,
                "quota": {"flash": {"remaining_fraction": 0.0 if capacity == "exhausted" else 0.8, "reset_at": obs_at + 600}},
            }
        if activation is not None and acquisition_log is not None:
            prov["acquisition_id"] = acquisition_log.append(nonce=activation["challenge"], payload=payload,
                observed_at=prov["observed_at"], binding_id=b["binding_id"],
                account_fingerprint=prov["account_fingerprint"])["acquisition_id"]
        return {"identity": dict(b), "provenance": prov, "payload": payload}

    acq_log = TrustedAcquisitionLog(clock=lambda: acq_at)

    def verifier(env, contract, b, *, activation=None, acquisition_log=None):
        acq_id = env["provenance"].get("acquisition_id")
        rec = acquisition_log.lookup(acq_id) if acquisition_log is not None and isinstance(acq_id, str) else None
        out = {
            "verified": True,
            "report_seal": seal_report(env["identity"], env["provenance"], env["payload"]),
            "account_fingerprint": _fp(b["account_id"]),
            "host_id": b["host_id"],
            "trust_class": contract.trust_class,
            "lease_id": activation["lease_id"],
            "lease_expires_at": activation["expires_at"],
            "acquisition_id": acq_id,
        }
        if rec is not None:
            out["nonce"] = rec["nonce"]
            out["acquired_at"] = rec["acquired_at"]
            out["payload_sha256"] = rec["payload_sha256"]
        return out

    tp = TrustedProducer(producer, acq_log)
    register_provenance_verifier(verifier)
    return observe_native_auth(
        identity,
        producer_code=producer_code,
        trusted_producers={producer_code: tp},
        provenance_verifier=verifier,
        now=now,
        ttl_s=ttl_s,
        lease=lease,
        purpose="activation",
        activation_challenge=challenge,
        requested_group="codex-default" if use_codex else "ag-four-group",
        requested_plan="subscription",
        required_buckets=("flash",) if not use_codex else None,
    )


def binding(number):
    return dict(binding_id=f"binding-{number}", harness="codex", provider="openai",
                pool_id=f"pool-{number}", host_id=f"host-{number}", account_id=f"account-{number}")


def observation(identity, **overrides):
    return {**identity, "auth": "valid", "capacity": "available", "observed_at": NOW,
            "valid_until": NOW + 120, "reset_at": None, **overrides}


def packet():
    first, second = binding(1), binding(2)
    return dict(current=first["binding_id"], candidates=[first, second],
                observations=[observation(first), observation(second)], pool_witnesses=[],
                slots={"binding-1": "slot-1", "binding-2": "slot-2"},
                policy_revision=1, stop_generation=0)


class _MintedFixtures:
    """Attempt ids are minted by the store (per label, per test); a reservation's
    lease job id is the canonical hash of its arguments and review job, and the
    durable binding it is checked against names exactly those."""

    def att(self, label):
        attempts = self.__dict__.setdefault("_attempts", {})
        if label not in attempts:
            attempts[label] = mint_attempt_id(self.store)
        return attempts[label]

    def job(self, label):
        """The lease job id last reserved under ``label`` (else an unreserved digest)."""
        return self.__dict__.setdefault("_jobs", {}).get(label, fixture_job_id(label))

    def reserve_via(self, controller, attempt, label, request, **kwargs):
        review = fixture_review_job_id(label)
        job = controller.canonical_job_id(
            attempt, request, review_job_id=review,
            producer_code=kwargs.get("producer_code"),
            producer_instance_id=kwargs.get("producer_instance_id"))
        if job is None:
            job = fixture_job_id(label)
        self.__dict__.setdefault("_jobs", {})[label] = job
        return controller.reserve(attempt, job, request, review_job_id=review,
                                  binding=fixture_binding(attempt, job, review), **kwargs)


class AdmissionTests(_MintedFixtures, unittest.TestCase):
    def setUp(self):
        root = Path(os.environ.get("TMPDIR") or Path.home() / ".ygg" / "scratchpad")
        root.mkdir(parents=True, exist_ok=True)
        scratch = tempfile.TemporaryDirectory(dir=root)
        self.addCleanup(scratch.cleanup)
        self.now = NOW
        self.path = Path(scratch.name) / "leases.sqlite"
        self.store = LeaseStore(self.path, clock=lambda: self.now)
        self.store.initialize(1, 0)
        self.controller = _test_only_unbound_admission(self.store, clock=lambda: float(self.now))

    def _begin(self, attempt_id, job_id, request, *, binding_num=1, expires_at=NOW + 120, observed_at=None, controller=None):
        ctrl = self.controller if controller is None else controller
        stored = self.store.get_lease(attempt_id)
        challenge = stored.activation_challenge if stored is not None else "chal-missing"
        ev = _activation_evidence(
            binding(binding_num), lease_id=attempt_id, expires_at=expires_at,
            now=self.now, observed_at=observed_at, challenge=challenge,
        )
        return ctrl.begin(attempt_id, job_id, request, activation_evidence=ev)

    def test_keep_reserve_begin_and_lost_reply(self):
        request = packet()
        self.assertFalse(self._begin(self.att("attempt"), self.job("job"), request).launch_granted)
        reserved = self.reserve_via(self.controller, self.att("attempt"), "job", request)
        self.assertEqual(reserved.decision.action, "keep")
        self.assertTrue(reserved.reservation.ok)
        self.assertFalse(reserved.launch_granted)
        self.assertTrue(self._begin(self.att("attempt"), self.job("job"), request).launch_granted)
        self.assertFalse(self._begin(self.att("attempt"), self.job("job"), request).launch_granted)

    def test_five_hour_wall_chooses_alternate_without_extending_evidence(self):
        request = packet()
        request["observations"][0].update(capacity="exhausted", reset_at=NOW + 5 * 3600)
        result = self.reserve_via(self.controller, self.att("attempt"), "job", request)
        self.assertEqual(result.decision.action, "reserve_alternate")
        self.assertEqual(result.reservation.lease.pool_id, "pool-2")
        self.assertEqual(result.reservation.lease.valid_until, NOW + 120)
        self.assertTrue(self._begin(self.att("attempt"), self.job("job"), request, binding_num=2).launch_granted)

    def test_report_from_shared_pool_holds_despite_alternate(self):
        request = packet()
        request["observations"][0].update(capacity="exhausted", reset_at=NOW + 18000)
        witness = {**binding(1), "binding_id": "witness", "host_id": "host-3"}
        request["pool_witnesses"] = [witness]
        request["observations"].append(observation(witness))
        result = self.reserve_via(self.controller, self.att("attempt"), "job", request)
        self.assertEqual(result.decision.reason, "contradictory_evidence")
        self.assertIsNone(self.store.get_lease(self.att("attempt")))

    def test_modified_slot_or_job_cannot_start(self):
        request = packet()
        self.reserve_via(self.controller, self.att("attempt"), "job", request)
        different = deepcopy(request)
        different["slots"]["binding-1"] = "slot-3"
        for job, candidate in ((self.job("job"), different), (self.job("different-job"), request)):
            result = self._begin(self.att("attempt"), job, candidate)
            self.assertEqual(result.reservation.hold.cause, HoldCause.EVIDENCE_MISMATCH)
            self.assertFalse(result.launch_granted)
        self.assertTrue(self._begin(self.att("attempt"), self.job("job"), request).launch_granted)

    def test_exact_reset_and_changed_fence(self):
        request = packet()
        request["observations"][0].update(
            capacity="exhausted", reset_at=NOW + 60, valid_until=NOW + 60)
        self.reserve_via(self.controller, self.att("attempt"), "job", request)
        self.now = NOW + 60
        self.assertFalse(self.controller.begin(self.att("attempt"), self.job("job"), request).launch_granted)
        self.assertEqual(self.store.get_lease(self.att("attempt")).state, LeaseState.EXPIRED)
        self.now = NOW
        self.reserve_via(self.controller, self.att("another-attempt"), "job", request)
        self.store.advance_fence(expected_policy_revision=1, expected_stop_generation=0,
                                 policy_revision=1, stop_generation=1)
        result = self._begin(self.att("another-attempt"), self.job("job"), request, binding_num=2, expires_at=NOW + 60)
        self.assertEqual(result.reservation.hold.cause, HoldCause.STALE_FENCE)

    def test_expiry_observed_before_clock_rollback_is_durable(self):
        request = packet()
        self.reserve_via(self.controller, self.att("attempt"), "job", request)
        self.now = NOW + 120
        self.assertFalse(self.controller.begin(self.att("attempt"), self.job("job"), request).launch_granted)
        self.now = NOW
        reopened = LeaseStore(self.path, clock=lambda: self.now)
        controller = _test_only_unbound_admission(reopened, clock=lambda: self.now)
        self.assertFalse(self._begin(self.att("attempt"), self.job("job"), request, controller=controller).launch_granted)
        self.assertEqual(reopened.get_lease(self.att("attempt")).state, LeaseState.EXPIRED)

    def test_a_fast_controller_clock_refuses_but_never_expires_at_the_store(self):
        # Gate 8, item 10 (supersedes the cycle-era "keep the controller's clock
        # sample" rule): the controller's clock running ahead makes ITS decision a
        # refusal, but only the store's own clock may expire the reservation.
        request = packet()
        for name in ("reserve", "begin"):
            attempt = self.att(name)
            with self.subTest(operation=name):
                res = self.reserve_via(self.controller, attempt, "job", request)
                chal = res.reservation.lease.activation_challenge
                ev = _activation_evidence(binding(1), lease_id=attempt, expires_at=NOW + 120, now=NOW, challenge=chal)

                def fast():
                    return NOW + 120

                changed_clock = _test_only_unbound_admission(self.store, clock=fast)
                if name == "begin":
                    refused = changed_clock.begin(attempt, self.job("job"), request, activation_evidence=ev)
                else:
                    refused = self.reserve_via(changed_clock, attempt, "job", request)
                self.assertFalse(refused.launch_granted)
                self.assertEqual(self.store.get_lease(attempt).state, LeaseState.RESERVED)
                self.assertTrue(self.store.release(attempt).released)

    def test_digest_alone_cannot_cover_inconsistent_stored_fields(self):
        request = packet()
        self.reserve_via(self.controller, self.att("attempt"), "job", request)
        for column, changed, original in (
            ("job_id", self.job("another-job"), self.job("job")), ("slot_id", "another-slot", "slot-1"),
            ("binding_id", "binding-2", "binding-1"), ("valid_until", NOW + 121, NOW + 120),
        ):
            with self.subTest(column=column), closing(sqlite3.connect(self.path)) as db:
                with db:
                    db.execute(f"UPDATE leases SET {column} = ?", (changed,))
                self.assertFalse(self._begin(self.att("attempt"), self.job("job"), request).launch_granted)
                self.assertEqual(self.store.get_lease(self.att("attempt")).state, LeaseState.RESERVED)
                with db:
                    db.execute(f"UPDATE leases SET {column} = ?", (original,))
        self.assertTrue(self._begin(self.att("attempt"), self.job("job"), request).launch_granted)

    def test_future_evidence_or_display_cannot_admit(self):
        request = packet()
        request["observations"][1]["observed_at"] = NOW + 1
        self.assertEqual(self.reserve_via(self.controller, self.att("attempt"), "job", request).decision.reason,
                         "future_observation")
        self.assertIsNone(self.store.get_lease(self.att("attempt")))
        with self.assertRaises(ValueError):
            self.reserve_via(self.controller, self.att("attempt"), "job", {
                "freshness": "unverified", "source": "antigravity_headless_usage", "buckets": {},
            })

    def test_age_boundary_cutoff(self):
        request = packet()
        request["observations"][0]["observed_at"] = NOW - 300
        result = self.reserve_via(self.controller, self.att("attempt"), "job", request)
        self.assertEqual(result.reservation.lease.valid_until, NOW + 1)
        self.now = NOW + 1
        self.assertFalse(self._begin(self.att("attempt"), self.job("job"), request, expires_at=NOW + 1, observed_at=NOW - 300).launch_granted)

    def test_begin_requires_lease_bound_activation_evidence(self):
        request = packet()
        res = self.reserve_via(self.controller, self.att("attempt"), "job", request)
        chal = res.reservation.lease.activation_challenge
        # Missing activation_evidence holds.
        self.assertFalse(self.controller.begin(self.att("attempt"), self.job("job"), request).launch_granted)
        # Wrong lease_id holds.
        wrong_lease = _activation_evidence(
            binding(1), lease_id=self.att("other-attempt"), expires_at=NOW + 120, now=NOW, challenge=chal,
        )
        self.assertFalse(self.controller.begin(self.att("attempt"), self.job("job"), request, activation_evidence=wrong_lease).launch_granted)
        # Relabeled / planning observation holds.
        valid_ev = _activation_evidence(
            binding(1), lease_id=self.att("attempt"), expires_at=NOW + 120, now=NOW, challenge=chal,
        )
        relabeled = replace(valid_ev, evidence="prelaunch", purpose="planning")
        self.assertFalse(self.controller.begin(self.att("attempt"), self.job("job"), request, activation_evidence=relabeled).launch_granted)
        # Valid lease-bound evidence grants launch.
        self.assertTrue(self.controller.begin(self.att("attempt"), self.job("job"), request, activation_evidence=valid_ev).launch_granted)

    def test_begin_rejects_unavailable_exhausted_and_binding_mismatches(self):
        request = packet()
        res = self.reserve_via(self.controller, self.att("attempt"), "job", request)
        chal = res.reservation.lease.activation_challenge
        # Attested unavailable auth holds.
        unavail = _activation_evidence(
            binding(1), lease_id=self.att("attempt"), expires_at=NOW + 120, now=NOW,
            challenge=chal, auth="unavailable",
        )
        res_unavail = self.controller.begin(self.att("attempt"), self.job("job"), request, activation_evidence=unavail)
        self.assertFalse(res_unavail.launch_granted)
        self.assertEqual(res_unavail.decision.action, "hold")
        # Attested exhausted quota holds.
        exhausted = _activation_evidence(
            binding(1), lease_id=self.att("attempt"), expires_at=NOW + 120, now=NOW,
            challenge=chal, capacity="exhausted",
        )
        res_exh = self.controller.begin(self.att("attempt"), self.job("job"), request, activation_evidence=exhausted)
        self.assertFalse(res_exh.launch_granted)
        self.assertEqual(res_exh.decision.action, "hold")
        # Different account_id holds even if binding_id/provider/pool_id/host_id match.
        other_account = {**binding(1), "account_id": "account-other"}
        diff_acct = _activation_evidence(
            other_account, lease_id=self.att("attempt"), expires_at=NOW + 120, now=NOW, challenge=chal,
        )
        res_acct = self.controller.begin(self.att("attempt"), self.job("job"), request, activation_evidence=diff_acct)
        self.assertFalse(res_acct.launch_granted)
        self.assertEqual(res_acct.decision.reason, "activation_binding_mismatch")
        # Different harness/provider holds.
        other_harness = {**binding(1), "harness": "antigravity", "provider": "google"}
        diff_harness = _activation_evidence(
            other_harness, lease_id=self.att("attempt"), expires_at=NOW + 120, now=NOW, challenge=chal,
        )
        res_har = self.controller.begin(self.att("attempt"), self.job("job"), request, activation_evidence=diff_harness)
        self.assertFalse(res_har.launch_granted)
        self.assertEqual(res_har.decision.reason, "activation_binding_mismatch")
        self.assertEqual(self.store.get_lease(self.att("attempt")).state, LeaseState.RESERVED)

    def test_activation_challenge_is_authority_issued_and_single_use(self):
        request = packet()
        r1 = self.reserve_via(self.controller, self.att("attempt-1"), "job", request)
        chal1 = r1.reservation.lease.activation_challenge
        self.assertTrue(isinstance(chal1, str) and len(chal1) >= 16)
        # Caller-chosen challenge is rejected.
        caller_ev = _activation_evidence(
            binding(1), lease_id=self.att("attempt-1"), expires_at=NOW + 120, now=NOW, challenge="caller-chosen",
        )
        self.assertFalse(self.controller.begin(self.att("attempt-1"), self.job("job"), request, activation_evidence=caller_ev).launch_granted)
        # Authority-issued challenge succeeds once.
        ev1 = _activation_evidence(
            binding(1), lease_id=self.att("attempt-1"), expires_at=NOW + 120, now=NOW, challenge=chal1,
        )
        self.assertTrue(self.controller.begin(self.att("attempt-1"), self.job("job"), request, activation_evidence=ev1).launch_granted)
        # Replay of the same activation report on the same attempt holds.
        replayed = self.controller.begin(self.att("attempt-1"), self.job("job"), request, activation_evidence=ev1)
        self.assertFalse(replayed.launch_granted)
        # Reserving a new attempt on a fresh job/binding issues a fresh challenge; old challenge holds.
        req2 = packet()
        req2["current"] = "binding-2"
        r2 = self.reserve_via(self.controller, self.att("attempt-2"), "job-2", req2)
        self.assertTrue(r2.reservation.ok)
        self.assertNotEqual(r2.reservation.lease.activation_challenge, chal1)
        self.assertFalse(self.controller.begin(self.att("attempt-2"), self.job("job-2"), req2, activation_evidence=ev1).launch_granted)

    def test_begin_refuses_activation_observation_aged_301s_via_chooser(self):
        request = packet()
        res = self.reserve_via(self.controller, self.att("attempt-301"), "job-301", request)
        self.assertTrue(res.reservation.ok)
        chal = res.reservation.lease.activation_challenge
        # Observed at NOW-300 (before challenge issuance at NOW); acquired at NOW.
        stale_obs_ev = _activation_evidence(
            binding(1), lease_id=self.att("attempt-301"), expires_at=NOW + 120,
            now=NOW, observed_at=NOW - 300, acquired_at=NOW,
            challenge=chal, ttl_s=400,
        )
        self.assertEqual(stale_obs_ev.evidence, "lease_bound")
        self.now = NOW + 1
        beg = self.controller.begin(self.att("attempt-301"), self.job("job-301"), request, activation_evidence=stale_obs_ev)
        self.assertFalse(beg.launch_granted)
        self.assertEqual(beg.decision.action, "hold")
        self.assertEqual(beg.decision.reason, "missing_activation_evidence")
        self.assertEqual(self.store.get_lease(self.att("attempt-301")).state, LeaseState.RESERVED)

    def test_begin_refuses_older_acquisition_relabeled_with_current_nonce(self):
        request = packet()
        self.now = NOW + 10
        res = self.reserve_via(self.controller, self.att("attempt-old"), "job-old", request)
        self.assertTrue(res.reservation.ok)
        lease = res.reservation.lease
        self.assertEqual(lease.challenge_issued_at, NOW + 10)
        # Older acquisition (NOW, before challenge_issued_at=NOW+10) relabeled with current nonce.
        old_acq_ev = _activation_evidence(
            binding(1), lease_id=self.att("attempt-old"), expires_at=NOW + 120,
            now=NOW + 10, observed_at=NOW, acquired_at=NOW,
            challenge=lease.activation_challenge,
        )
        beg = self.controller.begin(self.att("attempt-old"), self.job("job-old"), request, activation_evidence=old_acq_ev)
        self.assertFalse(beg.launch_granted)
        self.assertEqual(beg.decision.reason, "missing_activation_evidence")
        self.assertEqual(self.store.get_lease(self.att("attempt-old")).state, LeaseState.RESERVED)


class DefaultInstanceBindingTests(_MintedFixtures, unittest.TestCase):
    """A default-constructed controller requires instance binding."""

    setUp = AdmissionTests.setUp
    _begin = AdmissionTests._begin

    def test_default_controller_refuses_code_only_reservation_and_begin(self):
        request = packet()
        default = AdmissionController(self.store, clock=lambda: float(self.now))
        self.assertTrue(default.require_instance_binding)
        for kwargs in ({}, {"producer_code": "codex_ro"}):
            res = self.reserve_via(default, self.att("attempt-d"), "job-d", request, **kwargs)
            self.assertIsNone(res.reservation)
            self.assertEqual(res.decision.reason, "instance_binding_required")
        self.assertIsNone(self.store.get_lease(self.att("attempt-d")))
        # A code-only reservation made elsewhere never begins on the default controller.
        self.assertTrue(self.reserve_via(self.controller, self.att("attempt-e"), "job-e", request,
                                                producer_code="codex_ro").reservation.ok)
        refused = self._begin(self.att("attempt-e"), self.job("job-e"), request, controller=default)
        self.assertFalse(refused.launch_granted)
        self.assertEqual(refused.decision.reason, "instance_binding_required")

    def test_the_binding_flag_has_no_public_switch(self):
        default = AdmissionController(self.store)
        with self.assertRaises(TypeError):
            AdmissionController(self.store, require_instance_binding=False)
        with self.assertRaises(AttributeError):
            default.require_instance_binding = False

    def test_no_production_module_references_the_test_only_seam(self):
        here = Path(__file__).resolve().parent
        offenders = []
        for path in sorted(here.rglob("*.py")):
            if path.name.startswith("test_") or "__pycache__" in path.parts:
                continue
            text = path.read_text(encoding="utf-8", errors="replace")
            if "_test_only_unbound_admission" in text and path.name != "auth_run_admission.py":
                offenders.append(path.name)
            if path.name == "auth_run_admission.py":
                self.assertEqual(text.count("def _test_only_unbound_admission"), 1)
        self.assertEqual(offenders, [])
