# test_native_auth_observation.py
"""Unit tests for tools/swarmharness/native_auth_observation.py."""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime
import gc
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock
import weakref

try:
    from tools.swarmharness.auth_pool import decide_prelaunch
    from tools.swarmharness.auth_run_admission import AdmissionController, _test_only_unbound_admission
    from tools.swarmharness.auth_run_lease import LeaseStore
    from tools.swarmharness.test_id_fixtures import mint_attempt_id
    from tools.swarmharness.native_auth_observation import (
        NativeAuthObservation,
        TrustedAcquisitionLog,
        TrustedProducer,
        _freeze_value,
        observe_native_auth,
        producer_instance_digest,
        register_provenance_verifier,
        registered_instance_is,
        resolve_executable_identity,
        require_activation_evidence,
        seal_report,
    )
except ImportError:  # pragma: no cover - direct local import fallback
    from auth_pool import decide_prelaunch
    from auth_run_admission import AdmissionController, _test_only_unbound_admission
    from auth_run_lease import LeaseStore
    from test_id_fixtures import mint_attempt_id
    from native_auth_observation import (
        NativeAuthObservation,
        TrustedAcquisitionLog,
        TrustedProducer,
        _freeze_value,
        observe_native_auth,
        producer_instance_digest,
        register_provenance_verifier,
        registered_instance_is,
        resolve_executable_identity,
        require_activation_evidence,
        seal_report,
    )

NOW = int(datetime.fromisoformat("2026-11-29T13:00:00+00:00").timestamp())
OBSERVED_AT = NOW - 30
OBSERVED_AT_UTC = "2026-11-29T12:59:30Z"
RESET_5H_UTC = "2026-11-29T17:59:30Z"
RESET_WEEK_UTC = "2026-12-06T12:59:30Z"
RESET_5H_EPOCH = int(datetime.fromisoformat("2026-11-29T17:59:30+00:00").timestamp())
RESET_WEEK_EPOCH = int(datetime.fromisoformat("2026-12-06T12:59:30+00:00").timestamp())
AG_BUCKETS = ("gemini-5h", "gemini-weekly", "3p-5h", "3p-weekly")


def _fp(account_id: str) -> str:
    return hashlib.sha256(f"sub:{account_id}".encode("utf-8")).hexdigest()[:16]


def _codex_binding():
    return {
        "binding_id": "bind-codex-1",
        "harness": "codex",
        "provider": "openai",
        "account_id": "acct-codex-1",
        "host_id": "dev",
        "pool_id": "pool-main",
    }


def _ag_binding():
    return {
        "binding_id": "bind-ag-1",
        "harness": "antigravity",
        "provider": "google",
        "account_id": "acct-ag-1",
        "host_id": "host-b",
        "pool_id": "pool-main",
    }


def _active_lease(binding):
    return {
        "lease_id": "lease-1",
        "binding_id": binding["binding_id"],
        "account_id": binding["account_id"],
        "host_id": binding["host_id"],
        "active": True,
        "expires_at": NOW + 600,
    }


def _codex_envelope(binding, *, activation=None, acquisition_log=None, **prov_overrides):
    prov = {
        "producer_code": "codex_ro",
        "source": "codex_readonly_status",
        "observed_at_utc": OBSERVED_AT_UTC,
        "scope": "account",
        "status_only": False,
        "billing_tier": "subscription",
        "group": "codex-default",
        "account_id": binding["account_id"],
        "host_id": binding["host_id"],
        "pool_id": binding["pool_id"],
        "account_fingerprint": _fp(binding["account_id"]),
    }
    if activation is not None:
        prov["lease_id"] = activation["lease_id"]
        prov["lease_expires_at"] = activation["expires_at"]
        prov["challenge"] = activation["challenge"]
        prov["acquired_at"] = NOW
    prov.update(prov_overrides)
    payload = {
        "ok": True,
        "auth": "valid",
        "windows": {
            "five_hour": {"used_fraction": 0.25, "reset_at_utc": RESET_5H_UTC},
            "weekly": {"used_percent": 40.0, "reset_at": RESET_WEEK_EPOCH},
        },
    }
    if activation is not None and acquisition_log is not None and "acquisition_id" not in prov:
        prov["acquisition_id"] = acquisition_log.append(
            nonce=activation["challenge"],
            payload=payload,
            observed_at=OBSERVED_AT,
            binding_id=binding["binding_id"],
            account_fingerprint=prov["account_fingerprint"],
            executable=resolve_executable_identity(sys.executable),
        )["acquisition_id"]
    return {
        "identity": dict(binding),
        "provenance": prov,
        "payload": payload,
    }


def _ag_envelope(binding, *, activation=None, acquisition_log=None, **prov_overrides):
    prov = {
        "producer_code": "ag_native",
        "source": "antigravity_native_meter",
        "observed_at": OBSERVED_AT,
        "scope": "account",
        "independently_attested": True,
        "billing_tier": "subscription",
        "group": "ag-four-group",
        "account_id": binding["account_id"],
        "host_id": binding["host_id"],
        "pool_id": binding["pool_id"],
        "account_fingerprint": _fp(binding["account_id"]),
    }
    if activation is not None:
        prov["lease_id"] = activation["lease_id"]
        prov["lease_expires_at"] = activation["expires_at"]
        prov["challenge"] = activation["challenge"]
        prov["acquired_at"] = NOW
    prov.update(prov_overrides)
    quota = {
        "gemini-5h": {"remaining_fraction": 0.8, "reset_time": RESET_5H_UTC},
        "gemini-weekly": {"remaining_fraction": 0.9, "reset_time": RESET_WEEK_UTC},
        "3p-5h": {"remaining_fraction": 0.5, "reset_time": RESET_5H_UTC},
        "3p-weekly": {"remaining_fraction": 1.0, "reset_time": RESET_WEEK_UTC},
    }
    payload = {"auth": "valid", "quota": quota}
    if activation is not None and acquisition_log is not None and "acquisition_id" not in prov:
        prov["acquisition_id"] = acquisition_log.append(
            nonce=activation["challenge"],
            payload=payload,
            observed_at=OBSERVED_AT,
            binding_id=binding["binding_id"],
            account_fingerprint=prov["account_fingerprint"],
            executable=resolve_executable_identity(sys.executable),
        )["acquisition_id"]
    return {"identity": dict(binding), "provenance": prov, "payload": payload}


def _verifier(envelope, contract, binding, *, activation=None, acquisition_log=None):
    json.dumps(envelope)  # Verifier receives plain JSON-shaped dicts/lists, not MappingProxyType.
    out = {
        "verified": True,
        "report_seal": seal_report(envelope["identity"], envelope["provenance"], envelope["payload"]),
        "account_fingerprint": _fp(binding["account_id"]),
        "host_id": binding["host_id"],
        "trust_class": contract.trust_class,
    }
    if activation is not None:
        acq_id = envelope["provenance"].get("acquisition_id")
        rec = acquisition_log.lookup(acq_id) if acquisition_log is not None and isinstance(acq_id, str) else None
        out["lease_id"] = activation["lease_id"]
        out["lease_expires_at"] = activation["expires_at"]
        out["acquisition_id"] = acq_id
        if rec is not None:
            out["nonce"] = rec["nonce"]
            out["acquired_at"] = rec["acquired_at"]
            out["payload_sha256"] = rec["payload_sha256"]
    return out


def _default_trusted_producers():
    log = TrustedAcquisitionLog(clock=lambda: NOW)
    return {
        "codex_ro": TrustedProducer(_codex_envelope, log),
        "ag_native": TrustedProducer(_ag_envelope, log),
    }


TRUSTED_PRODUCERS = _default_trusted_producers()
# Activation evidence qualifies only for registered producer, log and verifier instances.
# TrustedProducer and TrustedAcquisitionLog register themselves at construction.
register_provenance_verifier(_verifier)


class HarnessCaseMixin:
    """Producer, log and verifier builders for every harness (codex, antigravity, claude)."""

    # ---- Instance registry: one mechanism (registered instance ids), exact `is` identity ----

    def _claude_case(self):
        from tools.swarmharness.native_claude_producer import (
            NativeClaudeProducer,
            claude_account_fingerprint,
        )

        cfg_tmp = tempfile.TemporaryDirectory()
        self.addCleanup(cfg_tmp.cleanup)
        cfg = cfg_tmp.name
        claude_fp = claude_account_fingerprint("org-ex-1", "worker1@example.test")

        def runner(argv, env):
            if argv[1:3] == ["auth", "status"]:
                return 0, json.dumps({
                    "loggedIn": True, "authMethod": "claude.ai", "apiProvider": "firstParty",
                    "loginExpiresAt": "2026-12-10T08:57:22.678Z", "email": "worker1@example.test",
                    "orgId": "org-ex-1", "planTier": "pro", "configDirectory": cfg,
                }).encode("utf-8")
            return 0, json.dumps({
                "type": "result", "is_error": False, "num_turns": 0, "total_cost_usd": 0,
                "result": (
                    "Current session: 20% used · resets Nov 30, 10:40am (Asia/Kolkata)\n"
                    "Current week (all models): 40% used · resets Dec 3, 10:30am (Asia/Kolkata)\n"
                ),
            }).encode("utf-8")

        def make_verifier():
            def _v(env, c, b, *, activation=None, acquisition_log=None):
                acq_id = env["provenance"].get("acquisition_id")
                rec = acquisition_log.lookup(acq_id) if acquisition_log is not None else None
                return {
                    "verified": True,
                    "report_seal": seal_report(env["identity"], env["provenance"], env["payload"]),
                    "account_fingerprint": claude_fp, "host_id": b["host_id"],
                    "trust_class": c.trust_class, "lease_id": activation["lease_id"],
                    "lease_expires_at": activation["expires_at"], "acquisition_id": acq_id,
                    **({"nonce": rec["nonce"], "acquired_at": rec["acquired_at"],
                        "payload_sha256": rec["payload_sha256"]} if rec else {}),
                }
            return _v

        binding = {"binding_id": "bind-claude-obj", "harness": "claude", "provider": "anthropic",
                   "account_id": "acct-claude-obj", "host_id": "host-1", "pool_id": "pool-claude"}

        def make_producer(log):
            return NativeClaudeProducer(runner=runner, config_dir=cfg, acquisition_log=log,
                                        clock=lambda: NOW, executable=sys.executable)

        return binding, "claude_native", "claude-default", None, make_producer, make_verifier

    def _harness_cases(self):
        def plain_verifier():
            def _v(env, c, b, *, activation=None, acquisition_log=None):
                return _verifier(env, c, b, activation=activation, acquisition_log=acquisition_log)
            return _v

        return [
            ("codex", _codex_binding(), "codex_ro", "codex-default", None,
             lambda log: TrustedProducer(_codex_envelope, log, executable=sys.executable), plain_verifier),
            ("antigravity", _ag_binding(), "ag_native", "ag-four-group", AG_BUCKETS,
             lambda log: TrustedProducer(_ag_envelope, log, executable=sys.executable), plain_verifier),
            ("claude", *self._claude_case()),
        ]

    def _activate(self, binding, pcode, group, buckets, producer, verifier, challenge):
        extra = {"required_buckets": buckets} if buckets is not None else {}
        return observe_native_auth(
            binding, producer_code=pcode, trusted_producers={pcode: producer},
            provenance_verifier=verifier, now=NOW, lease=_active_lease(binding),
            purpose="activation", activation_challenge=challenge,
            requested_group=group, requested_plan="subscription", **extra,
        )


    # ---- Managed-path world: lease store, admission and evidence for any harness ----

    def _scratch_dir(self):
        root = Path(os.environ.get("TMPDIR") or Path.home() / ".ygg" / "scratchpad")
        root.mkdir(parents=True, exist_ok=True)
        scratch = tempfile.TemporaryDirectory(dir=root)
        self.addCleanup(scratch.cleanup)
        return Path(scratch.name)

    def _managed_world(self, binding, *, require_instance_binding=True):
        """A lease store, an admission controller and an admission packet for one binding.

        The clock sits 60 s before NOW at reserve so the producer's observation and
        acquisition (dated in 30 s and 0 s before NOW) follow the challenge issue time."""
        clock = {"t": NOW - 60}
        store = LeaseStore(self._scratch_dir() / "leases.sqlite", clock=lambda: clock["t"])
        store.initialize(1, 0)
        make = AdmissionController if require_instance_binding else _test_only_unbound_admission
        controller = make(store, clock=lambda: float(clock["t"]))
        packet = dict(
            current=binding["binding_id"], candidates=[dict(binding)], pool_witnesses=[],
            slots={binding["binding_id"]: "slot-1"}, policy_revision=1, stop_generation=0,
            observations=[dict(binding, auth="valid", capacity="available",
                               observed_at=NOW - 60, valid_until=NOW + 120, reset_at=None)],
        )
        return clock, store, controller, packet

    def _managed_evidence(self, binding, pcode, group, buckets, producer, verifier, stored):
        extra = {"required_buckets": buckets} if buckets is not None else {}
        lease = {
            "lease_id": stored.attempt_id, "binding_id": binding["binding_id"],
            "account_id": binding["account_id"], "host_id": binding["host_id"],
            "active": True, "expires_at": stored.valid_until,
            "challenge_issued_at": stored.challenge_issued_at,
        }
        return observe_native_auth(
            binding, producer_code=pcode, trusted_producers={pcode: producer},
            provenance_verifier=verifier, now=NOW, lease=lease, purpose="activation",
            activation_challenge=stored.activation_challenge,
            requested_group=group, requested_plan="subscription", **extra,
        )

    def _distinct_registered_substitutes(self, make_prod, make_ver, log, prod, ver):
        """Producer, log and verifier objects that are properly registered and distinct."""
        yield "producer", make_prod(log), ver
        yield "log", make_prod(TrustedAcquisitionLog(clock=lambda: NOW, log_id=log.log_id)), ver
        yield "verifier", prod, register_provenance_verifier(make_ver())


class NativeAuthObservationTests(HarnessCaseMixin, unittest.TestCase):
    def _obs(self, binding, *, producer_code="codex_ro", producers=None, verifier=_verifier, **kw):
        defaults = {"requested_group": "codex-default" if binding["harness"] == "codex" else "ag-four-group", "requested_plan": "subscription"}
        defaults.update(kw)
        if defaults.get("purpose") == "activation" and "activation_challenge" not in defaults:
            defaults["activation_challenge"] = "chal-1"
        # The observer samples the producer log's trusted clock after acquisition, so a
        # bare acquisition function is paired with a log on the suite's fixed clock.
        trusted = {
            code: fn if hasattr(fn, "acquisition_log") else TrustedProducer(
                fn, TrustedAcquisitionLog(clock=lambda: NOW))
            for code, fn in (producers or TRUSTED_PRODUCERS).items()
        }
        return observe_native_auth(
            binding,
            producer_code=producer_code,
            trusted_producers=trusted,
            provenance_verifier=verifier,
            now=NOW,
            **defaults,
        )

    def test_codex_and_ag_valid_with_lease_and_planning_unleased(self):
        b = _codex_binding()
        res = self._obs(b, lease=_active_lease(b), purpose="activation")
        self.assertIsInstance(res, NativeAuthObservation)
        obs = res.observation
        self.assertEqual((obs["auth"], obs["capacity"], obs["observed_at"], obs["valid_until"]), ("valid", "available", OBSERVED_AT, OBSERVED_AT + 300))
        self.assertEqual((res.evidence, res.lease_id, res.producer_code, res.purpose), ("lease_bound", "lease-1", "codex_ro", "activation"))
        self.assertIsNotNone(res.report_seal)
        self.assertEqual(require_activation_evidence(res, lease_id="lease-1", lease_expires_at=NOW + 600, now=NOW), obs)

        res_plan = self._obs(b, lease=None, purpose="planning")
        obs_plan = res_plan.observation
        self.assertEqual((obs_plan["auth"], obs_plan["capacity"]), ("valid", "available"))
        self.assertEqual((res_plan.evidence, res_plan.lease_id, res_plan.producer_code, res_plan.purpose), ("prelaunch", None, "codex_ro", "planning"))
        self.assertNotEqual(res_plan, res)
        decision = decide_prelaunch(b["binding_id"], [b], [dict(obs_plan)], now_epoch=NOW)
        self.assertEqual((decision.action, decision.binding_id), ("keep", b["binding_id"]))

        ag = _ag_binding()
        res_ag = self._obs(ag, producer_code="ag_native", lease=_active_lease(ag), purpose="activation", required_buckets=AG_BUCKETS)
        obs_ag = res_ag.observation
        self.assertEqual((obs_ag["auth"], obs_ag["capacity"], obs_ag["observed_at"], obs_ag["valid_until"]), ("valid", "available", OBSERVED_AT, OBSERVED_AT + 300))
        self.assertEqual((res_ag.evidence, res_ag.lease_id, res_ag.producer_code, res_ag.purpose), ("lease_bound", "lease-1", "ag_native", "activation"))

    def test_planning_rejected_by_activation_gate_and_valid_until_clamped_to_lease(self):
        b = _codex_binding()
        res_plan = self._obs(b, lease=None, purpose="planning")
        with self.assertRaises(ValueError):
            require_activation_evidence(res_plan, lease_id="lease-1", lease_expires_at=NOW + 600, now=NOW)

        res_unleased_act = self._obs(b, lease=None, purpose="activation")
        self.assertEqual(res_unleased_act.observation["capacity"], "unknown")
        self.assertEqual((res_unleased_act.evidence, res_unleased_act.lease_id, res_unleased_act.report_seal), ("prelaunch", None, None))
        with self.assertRaises(ValueError):
            require_activation_evidence(res_unleased_act, lease_id="lease-1", lease_expires_at=NOW + 600, now=NOW)

        short_lease = {**_active_lease(b), "expires_at": NOW + 1}
        res_clamped = self._obs(b, lease=short_lease, purpose="activation")
        self.assertEqual(res_clamped.observation["valid_until"], NOW + 1)
        self.assertEqual(res_plan.observation["valid_until"], OBSERVED_AT + 300)
        self.assertEqual(
            require_activation_evidence(res_clamped, lease_id="lease-1", lease_expires_at=NOW + 1, now=NOW)["valid_until"],
            NOW + 1,
        )

    def test_f1_mislabelled_producer_and_unconfounded_agy_usage_json_hold(self):
        b = _codex_binding()
        self.assertEqual(self._obs(b, producers={"codex_ro": lambda x: _codex_envelope(x, source="codex_native_status")}).observation["capacity"], "unknown")
        self.assertEqual(self._obs(b, producer_code="ag_native").observation["capacity"], "unknown")

        ag = _ag_binding()
        for src in ("agy_usage_json", "statusline_callback"):
            obs = self._obs(
                ag, producer_code="ag_native",
                producers={"ag_native": lambda x, s=src: _ag_envelope(x, source=s)},
                required_buckets=AG_BUCKETS,
            ).observation
            self.assertEqual((obs["auth"], obs["capacity"]), ("unknown", "unknown"))

    def test_f2_echoing_wrong_account_and_missing_account_id_hold(self):
        b = _codex_binding()
        wrong_fp = self._obs(b, producers={"codex_ro": lambda x: _codex_envelope(x, account_fingerprint=_fp("acct-other"))}).observation
        self.assertEqual((wrong_fp["auth"], wrong_fp["capacity"]), ("unknown", "unknown"))

        def omitted_account(x):
            env = _codex_envelope(x)
            del env["provenance"]["account_id"]
            return env

        self.assertEqual(self._obs(b, producers={"codex_ro": omitted_account}).observation["capacity"], "unknown")

    def test_negative_verifier_cases_each_hold(self):
        b = _codex_binding()
        cases = (
            lambda env, c, bind: {**_verifier(env, c, bind), "verified": False},
            lambda env, c, bind: {**_verifier(env, c, bind), "report_seal": "0" * 64},
            lambda env, c, bind: {**_verifier(env, c, bind), "host_id": "other-host"},
            lambda env, c, bind: {**_verifier(env, c, bind), "trust_class": "untrusted"},
            lambda env, c, bind: {**_verifier(env, c, bind), "account_fingerprint": _fp("different-acct")},
        )
        for bad_verifier in cases:
            res = self._obs(b, lease=_active_lease(b), purpose="activation", verifier=bad_verifier)
            self.assertEqual((res.observation["auth"], res.observation["capacity"]), ("unknown", "unknown"))
            self.assertIsNone(res.report_seal)
            self.assertEqual(res.evidence, "prelaunch")

    def test_f3_lease_activation_and_closed_field_validation(self):
        b = _codex_binding()
        self.assertEqual(self._obs(b, lease=None, purpose="activation").observation["capacity"], "unknown")
        for bad_lease in (
            {"lease_id": "x", "expires_at": NOW + 10},
            {**_active_lease(b), "active": "true"},
            {**_active_lease(b), "active": False},
            {**_active_lease(b), "expires_at": NOW + 100000},
            {**_active_lease(b), "extra": 1},
        ):
            self.assertEqual(self._obs(b, lease=bad_lease, purpose="activation").observation["capacity"], "unknown")

    def test_f4_explicit_group_plan_allowlist_and_unhashable_plan(self):
        b = _codex_binding()
        with self.assertRaises(ValueError):
            observe_native_auth(b, producer_code="codex_ro", trusted_producers=TRUSTED_PRODUCERS, provenance_verifier=_verifier, now=NOW, requested_group="", requested_plan="subscription")
        with self.assertRaises(ValueError):
            observe_native_auth(b, producer_code="codex_ro", trusted_producers=TRUSTED_PRODUCERS, provenance_verifier=_verifier, now=NOW, requested_group="codex-default", requested_plan="")
        self.assertEqual(self._obs(b, requested_group="other").observation["auth"], "unknown")
        self.assertEqual(self._obs(b, requested_plan="enterprise").observation["auth"], "unknown")
        for bad_tier in ("PAID_3P", "metered-3p", ["subscription"]):
            self.assertEqual(self._obs(b, producers={"codex_ro": lambda x, t=bad_tier: _codex_envelope(x, billing_tier=t)}).observation["capacity"], "unknown")

    def test_f5_units_resets_flags_and_required_windows(self):
        b = _codex_binding()
        with self.assertRaises(ValueError):
            self._obs(b, required_windows=())

        def bad_dual_unit(x):
            env = _codex_envelope(x)
            env["payload"]["windows"]["weekly"] = {"used_percent": 150, "used_fraction": 0.1, "reset_at": RESET_WEEK_EPOCH}
            return env

        def conflicting_reset(x):
            env = _codex_envelope(x)
            env["payload"]["windows"]["weekly"]["reset_at_utc"] = RESET_5H_UTC
            return env

        def stale_reset(x):
            env = _codex_envelope(x)
            env["payload"]["windows"]["weekly"]["reset_at"] = OBSERVED_AT
            return env

        def missing_ok(x):
            env = _codex_envelope(x)
            del env["payload"]["ok"]
            return env

        def bad_allowed(x):
            env = _codex_envelope(x)
            env["payload"]["allowed"] = "false"
            return env

        for fn in (bad_dual_unit, conflicting_reset, stale_reset, missing_ok, bad_allowed):
            self.assertEqual(self._obs(b, producers={"codex_ro": fn}).observation["capacity"], "unknown")

    def test_non_blocking_restamped_aliases_fractional_reset_and_freeze(self):
        b = _codex_binding()
        for bad_restamp in (True, "yes", 1, None):
            self.assertEqual(
                self._obs(b, producers={"codex_ro": lambda x, r=bad_restamp: _codex_envelope(x, restamped=r)}).observation["capacity"],
                "unknown",
            )
        self.assertEqual(
            self._obs(b, producers={"codex_ro": lambda x: _codex_envelope(x, restamped=False)}).observation["capacity"],
            "available",
        )

        def both_primary_aliases(x):
            env = _codex_envelope(x)
            env["payload"]["windows"]["primary"] = {"used_fraction": 0.25, "reset_at_utc": RESET_5H_UTC}
            return env

        def windows_and_top_level(x):
            env = _codex_envelope(x)
            env["payload"]["primary"] = {"used_fraction": 0.25, "reset_at_utc": RESET_5H_UTC}
            return env

        for fn in (both_primary_aliases, windows_and_top_level):
            self.assertEqual(self._obs(b, producers={"codex_ro": fn}).observation["capacity"], "unknown")

        def fractional_exhausted_reset(x):
            env = _codex_envelope(x)
            env["payload"]["windows"]["five_hour"] = {
                "used_fraction": 1.0,
                "reset_at_utc": "2026-11-29T17:59:30.250Z",
            }
            return env

        frac_obs = self._obs(b, producers={"codex_ro": fractional_exhausted_reset}).observation
        self.assertEqual((frac_obs["capacity"], frac_obs["reset_at"]), ("exhausted", RESET_5H_EPOCH + 1))

        # Freeze check: benign nested mutation on frozen structure raises TypeError,
        # while verification of the unchanged report succeeds.
        frozen = _freeze_value({"nested": {"benign": "value"}})
        with self.assertRaises(TypeError):
            frozen["nested"]["benign"] = "mutated"
        res_ok = self._obs(b, lease=_active_lease(b), purpose="activation")
        with self.assertRaises(TypeError):
            res_ok.observation["capacity"] = "unknown"
        self.assertEqual(
            require_activation_evidence(res_ok, lease_id="lease-1", lease_expires_at=NOW + 600, now=NOW)["capacity"],
            "available",
        )

        # Verifier receives a plain JSON-shaped deep copy; benign mutation after sealing
        # does not affect observe_native_auth's internal state.
        def benign_verifier_copy_check(env, c, bind, *, activation=None):
            ver = _verifier(env, c, bind, activation=activation)
            env["provenance"]["benign_note"] = "mutated-in-verifier"
            return ver

        self.assertEqual(self._obs(b, verifier=benign_verifier_copy_check).observation["capacity"], "available")

    def test_future_epoch_nested_markers_exceptions_and_validation_order(self):
        b = _codex_binding()
        future_obs = self._obs(b, producers={"codex_ro": lambda x: _codex_envelope(x, observed_at_utc="2026-11-29T13:05:00Z")}).observation
        self.assertEqual((future_obs["auth"], future_obs["capacity"], future_obs["observed_at"], future_obs["valid_until"]), ("unknown", "unknown", 0, 0))

        def nested_marker(x):
            env = _codex_envelope(x)
            env["payload"]["windows"]["five_hour"]["status_only"] = True
            return env

        self.assertEqual(self._obs(b, producers={"codex_ro": nested_marker}).observation["capacity"], "unknown")
        self.assertEqual(self._obs(b, producers={"codex_ro": lambda x: (_ for _ in ()).throw(RuntimeError("boom"))}).observation["capacity"], "unknown")

        called = False

        def tracking_producer(x):
            nonlocal called
            called = True
            return _ag_envelope(x)

        with self.assertRaises(ValueError):
            self._obs(_ag_binding(), producer_code="ag_native", producers={"ag_native": tracking_producer}, required_buckets=())
        self.assertFalse(called)
        with self.assertRaises(ValueError):
            self._obs(b, ttl_s=999999)

    def test_round2_f1_lease_bound_challenge_and_replay_holds(self):
        b = _codex_binding()
        lease = _active_lease(b)

        # Replayed planning report (no lease_id/challenge) under a valid lease holds.
        replayed_plan = self._obs(
            b, lease=lease, purpose="activation", activation_challenge="chal-fresh",
            producers={"codex_ro": lambda x: _codex_envelope(x)},
        )
        self.assertEqual((replayed_plan.evidence, replayed_plan.observation["capacity"]), ("prelaunch", "unknown"))

        # Report attesting another lease_id holds.
        wrong_lease = self._obs(
            b, lease=lease, purpose="activation", activation_challenge="chal-fresh",
            producers={"codex_ro": lambda x, activation=None: _codex_envelope(x, activation=activation, lease_id="lease-other")},
        )
        self.assertEqual((wrong_lease.evidence, wrong_lease.observation["capacity"]), ("prelaunch", "unknown"))

        # Stale/reused challenge holds.
        stale_chal = self._obs(
            b, lease=lease, purpose="activation", activation_challenge="chal-fresh",
            producers={"codex_ro": lambda x, activation=None: _codex_envelope(x, activation=activation, challenge="chal-old")},
        )
        self.assertEqual((stale_chal.evidence, stale_chal.observation["capacity"]), ("prelaunch", "unknown"))

        # Missing activation_challenge holds.
        no_chal = observe_native_auth(
            b, producer_code="codex_ro", trusted_producers=TRUSTED_PRODUCERS, provenance_verifier=_verifier,
            now=NOW, lease=lease, purpose="activation", activation_challenge=None,
            requested_group="codex-default", requested_plan="subscription",
        )
        self.assertEqual((no_chal.evidence, no_chal.observation["capacity"]), ("prelaunch", "unknown"))

    def test_round2_f2_require_activation_evidence_validation_and_immutability(self):
        b = _codex_binding()
        res = self._obs(b, lease=_active_lease(b), purpose="activation")
        with self.assertRaises(ValueError):
            require_activation_evidence(res, lease_id="lease-other", lease_expires_at=NOW + 600, now=NOW)
        with self.assertRaises(ValueError):
            require_activation_evidence(res, lease_id="lease-1", lease_expires_at=NOW + 600, now=NOW + 600)
        with self.assertRaises(ValueError):
            require_activation_evidence(res, lease_id="lease-1", lease_expires_at=NOW + 600, now=OBSERVED_AT + 300)

        # Relabeled planning result cannot pass require_activation_evidence.
        res_plan = self._obs(b, lease=None, purpose="planning")
        relabeled = replace(
            res_plan, evidence="lease_bound", lease_id="lease-1",
            lease_expires_at=NOW + 600, purpose="activation",
        )
        with self.assertRaises(ValueError):
            require_activation_evidence(relabeled, lease_id="lease-1", lease_expires_at=NOW + 600, now=NOW)

        # Returned observation is immutable.
        validated = require_activation_evidence(res, lease_id="lease-1", lease_expires_at=NOW + 600, now=NOW)
        with self.assertRaises(TypeError):
            validated["valid_until"] = NOW + 9999

    def test_require_activation_evidence_uses_single_immutable_snapshot(self):
        from collections.abc import Mapping
        b = _codex_binding()
        res = self._obs(b, lease=_active_lease(b), purpose="activation")
        attested_obs = dict(res.observation)
        tampered_obs = {**attested_obs, "capacity": "exhausted", "account_id": "other-acct"}

        class ChangingMapping(Mapping):
            def __init__(self, first, second):
                self._first = first
                self._second = second
                self._calls = 0

            def __getitem__(self, key):
                return self._first[key] if self._calls <= 1 else self._second[key]

            def __iter__(self):
                self._calls += 1
                snap = self._first if self._calls == 1 else self._second
                return iter(snap)

            def __len__(self):
                return len(self._first if self._calls <= 1 else self._second)

        # First read is valid and attested; second read would return tampered data.
        changing_valid_first = replace(res, observation=ChangingMapping(attested_obs, tampered_obs))
        validated = require_activation_evidence(
            changing_valid_first, lease_id="lease-1", lease_expires_at=NOW + 600, now=NOW,
            expected_challenge=res.activation_challenge,
        )
        self.assertEqual(validated["capacity"], "available")
        self.assertEqual(validated["account_id"], b["account_id"])

        # First read is tampered; second read would return valid attested data.
        changing_tampered_first = replace(res, observation=ChangingMapping(tampered_obs, attested_obs))
        with self.assertRaises(ValueError):
            require_activation_evidence(
                changing_tampered_first, lease_id="lease-1", lease_expires_at=NOW + 600, now=NOW,
                expected_challenge=res.activation_challenge,
            )

    def test_round2_f3_midcall_lease_mutation_cannot_change_result(self):
        b = _codex_binding()
        lease = {**_active_lease(b), "expires_at": NOW + 5}

        def mutating_producer(binding, *, activation=None, acquisition_log=None):
            lease["lease_id"] = "lease-hijacked"
            lease["expires_at"] = NOW + 99999
            return _codex_envelope(binding, activation=activation, acquisition_log=acquisition_log)

        mut_log = TrustedAcquisitionLog(clock=lambda: NOW)
        mut_prod = TrustedProducer(mutating_producer, mut_log)
        res = self._obs(
            b, lease=lease, purpose="activation",
            producers={"codex_ro": mut_prod},
        )
        self.assertEqual(res.evidence, "lease_bound")
        self.assertEqual(res.lease_id, "lease-1")
        self.assertEqual(res.observation["valid_until"], NOW + 5)

    def test_round2_f5_fractional_reset_rounds_expiry_down_and_retry_up(self):
        b = _codex_binding()

        def reset_250ms_after_now(x):
            env = _codex_envelope(x)
            env["payload"]["windows"]["five_hour"] = {
                "used_fraction": 1.0,
                "reset_at_utc": "2026-11-29T13:00:00.250Z",
            }
            return env

        obs = self._obs(b, producers={"codex_ro": reset_250ms_after_now}).observation
        self.assertEqual(obs["capacity"], "exhausted")
        self.assertLessEqual(obs["valid_until"], NOW)
        self.assertGreaterEqual(obs["reset_at"], NOW + 1)
        self.assertEqual((obs["valid_until"], obs["reset_at"]), (NOW, NOW + 1))

    def test_round2_f7_canonical_seal_literal_and_type_rejections(self):
        expected_digest = "cdd326e48d5f11c9787519ed1527a559c0c05a2fabfad987f4712732e0ec7796"
        ident = {"binding_id": "bind-1", "harness": "codex", "provider": "openai", "account_id": "acct-1", "host_id": "dev", "pool_id": "pool-1"}
        prov = {"producer_code": "codex_ro", "source": "codex_readonly_status"}
        payload = {"ok": True, "auth": "valid"}
        self.assertEqual(seal_report(ident, prov, payload), expected_digest)

        self.assertIsNone(seal_report(ident, {1: "non-str-key"}, payload))
        self.assertIsNone(seal_report(ident, {"tup": ("a", "b")}, payload))
        self.assertIsNone(seal_report(ident, {"bad_set": {1, 2}}, payload))
        self.assertIsNone(seal_report(ident, {"nan": float("nan")}, payload))

        b = _codex_binding()
        for bad_val in ({1: "non-str-key"}, ("tuple", "item"), {1, 2}):
            res = self._obs(b, producers={"codex_ro": lambda x, v=bad_val: _codex_envelope(x, extra=v)})
            self.assertEqual(res.observation["capacity"], "unknown")
            self.assertIsNone(res.report_seal)

    def test_require_activation_evidence_rejects_subclass_and_mutating_wrapper(self):
        b = _codex_binding()
        lease = _active_lease(b)
        res = self._obs(b, lease=lease, purpose="activation", activation_challenge="chal-ok")
        self.assertEqual(res.evidence, "lease_bound")

        class SubObs(NativeAuthObservation):
            pass

        sub = SubObs(
            observation=res.observation,
            evidence=res.evidence,
            lease_id=res.lease_id,
            report_seal=res.report_seal,
            producer_code=res.producer_code,
            purpose=res.purpose,
            lease_expires_at=res.lease_expires_at,
            activation_challenge=res.activation_challenge,
            acquired_at=res.acquired_at,
            _attestation=res._attestation,
        )
        with self.assertRaises(ValueError):
            require_activation_evidence(
                sub, lease_id="lease-1", lease_expires_at=NOW + 600, now=NOW,
                expected_challenge="chal-ok",
            )

        class MutatingWrapper:
            def __init__(self, inner):
                self._inner = inner
                self._reads = 0

            @property
            def activation_challenge(self):
                self._reads += 1
                return "chal-ok" if self._reads == 1 else "chal-other"

            def __getattr__(self, name):
                return getattr(self._inner, name)

        with self.assertRaises(ValueError):
            require_activation_evidence(
                MutatingWrapper(res), lease_id="lease-1", lease_expires_at=NOW + 600, now=NOW,
                expected_challenge="chal-ok",
            )

    def test_activation_rejects_acquired_at_before_challenge_issued_at(self):
        b = _codex_binding()
        lease = {**_active_lease(b), "challenge_issued_at": NOW}
        stale_log = TrustedAcquisitionLog(clock=lambda: NOW - 5)
        stale_res = self._obs(
            b, lease=lease, purpose="activation", activation_challenge="chal-old",
            producers={"codex_ro": TrustedProducer(lambda x, *, activation=None, acquisition_log=None: _codex_envelope(x, activation=activation, acquisition_log=acquisition_log), stale_log)},
        )
        self.assertEqual(stale_res.evidence, "prelaunch")
        self.assertEqual(stale_res.observation["capacity"], "unknown")

    def test_activation_rejects_relabeled_old_envelope_with_current_nonce_and_fresh_timestamp(self):
        b = _codex_binding()
        lease = {**_active_lease(b), "challenge_issued_at": NOW - 10}
        log = TrustedAcquisitionLog(clock=lambda: NOW - 100)
        old_env = _codex_envelope(b)
        old_rec = log.append(nonce="chal-old", payload=old_env["payload"], acquired_at=NOW - 100)

        def relabeled_old_producer(x, *, activation=None):
            env = _codex_envelope(
                x,
                acquisition_id=old_rec["acquisition_id"],
                challenge=activation["challenge"],
                acquired_at=NOW,
                lease_id=activation["lease_id"],
                lease_expires_at=activation["expires_at"],
            )
            return env

        res = self._obs(
            b, lease=lease, purpose="activation", activation_challenge="chal-current",
            producers={"codex_ro": TrustedProducer(relabeled_old_producer, log)},
        )
        self.assertEqual(res.evidence, "prelaunch")
        self.assertEqual(res.observation["capacity"], "unknown")

        # Also reject forged acquisition_id not present in the producer log.
        res_forged = self._obs(
            b, lease=lease, purpose="activation", activation_challenge="chal-current",
            producers={"codex_ro": TrustedProducer(lambda x, *, activation=None: _codex_envelope(x, acquisition_id="forged-uuid"), log)},
        )
        self.assertEqual(res_forged.evidence, "prelaunch")
        self.assertEqual(res_forged.observation["capacity"], "unknown")
        self.assertEqual(res_forged.hold_reason, "acquisition_unrecorded")

    def test_activation_rejects_replay_without_acquisition_id_and_prechallenge_payload(self):
        b = _codex_binding()
        lease = {**_active_lease(b), "challenge_issued_at": NOW - 10}
        log = TrustedAcquisitionLog(clock=lambda: NOW)
        pre_challenge_env = _codex_envelope(b)
        pre_challenge_env["provenance"].pop("acquisition_id", None)

        # Read-only probe: the observation must hold on an unrecorded report and
        # must not append an acquisition record for it.
        records_before = len(log._records)
        res_pre = self._obs(
            b, lease=lease, purpose="activation", activation_challenge="chal-current",
            producers={"codex_ro": TrustedProducer(lambda x, *, activation=None: pre_challenge_env, log)},
        )
        self.assertEqual(res_pre.evidence, "prelaunch")
        self.assertEqual(res_pre.observation["capacity"], "unknown")
        self.assertEqual(res_pre.hold_reason, "acquisition_unrecorded")
        self.assertEqual(len(log._records), records_before)

        # Replay of a previously acquired envelope with acquisition_id stripped must also hold.
        live_env = _codex_envelope(
            b,
            activation={"lease_id": lease["lease_id"], "expires_at": lease["expires_at"], "challenge": "chal-old"},
            acquisition_log=log,
        )
        stripped_env = {
            "identity": dict(live_env["identity"]),
            "provenance": {k: v for k, v in live_env["provenance"].items() if k != "acquisition_id"},
            "payload": dict(live_env["payload"]),
        }
        records_before = len(log._records)
        res_stripped = self._obs(
            b, lease=lease, purpose="activation", activation_challenge="chal-current",
            producers={"codex_ro": TrustedProducer(lambda x, *, activation=None: stripped_env, log)},
        )
        self.assertEqual(res_stripped.evidence, "prelaunch")
        self.assertEqual(res_stripped.observation["capacity"], "unknown")
        self.assertEqual(res_stripped.hold_reason, "acquisition_unrecorded")
        self.assertEqual(len(log._records), records_before)


    def test_observation_dated_300s_after_logged_acquisition_holds(self):
        # Acquisition logged at NOW-300; the report claims an observation at NOW,
        # exactly 300 s later. The freshness window alone accepts it: the
        # observation must not be dated after the record of its acquisition.
        b = _codex_binding()
        acquired = NOW - 300
        log = TrustedAcquisitionLog(clock=lambda: acquired)

        def late_observation(x, *, activation=None, acquisition_log=None):
            env = _codex_envelope(x)
            env["provenance"].pop("observed_at_utc", None)
            env["provenance"]["observed_at"] = NOW
            env["provenance"]["acquisition_id"] = acquisition_log.append(
                nonce=activation["challenge"], payload=env["payload"],
            )["acquisition_id"]
            return env

        res = self._obs(
            b, lease=_active_lease(b), purpose="activation", activation_challenge="chal-1",
            producers={"codex_ro": TrustedProducer(late_observation, log)},
        )
        self.assertEqual(res.evidence, "prelaunch")
        self.assertEqual(res.observation["capacity"], "unknown")

    def test_acquisition_record_seals_observation_time_and_binding(self):
        b = _codex_binding()
        acquired = NOW - 300
        before = acquired  # honest observation at acquisition; the freshness window is exactly 300 s

        def run(sealed_observed_at, claimed_observed_at, *, sealed_binding=None, sealed_fingerprint=None):
            log = TrustedAcquisitionLog(clock=lambda: acquired)

            def producer(x, *, activation=None, acquisition_log=None):
                env = _codex_envelope(x)
                env["provenance"].pop("observed_at_utc", None)
                env["provenance"]["observed_at"] = claimed_observed_at
                env["provenance"]["acquisition_id"] = acquisition_log.append(
                    nonce=activation["challenge"], payload=env["payload"],
                    observed_at=sealed_observed_at,
                    binding_id=sealed_binding if sealed_binding is not None else x["binding_id"],
                    account_fingerprint=sealed_fingerprint if sealed_fingerprint is not None else _fp(x["account_id"]),
                )["acquisition_id"]
                return env

            tp = TrustedProducer(producer, log)
            return self._obs(
                b, lease=_active_lease(b), purpose="activation", activation_challenge="chal-1",
                producers={"codex_ro": tp},
            )

        # Honest control: claimed and sealed observation times agree and do not postdate acquisition.
        self.assertEqual(run(before, before).evidence, "lease_bound")
        # Claimed observation +300 s after the logged acquisition, sealed earlier: hold.
        self.assertEqual(run(before, NOW).evidence, "prelaunch")
        # Sealed observation dated after acquisition (even when the claim agrees): hold.
        late = run(NOW, NOW)
        self.assertEqual((late.evidence, late.observation["capacity"]), ("prelaunch", "unknown"))
        # Binding and account fingerprint must match the sealed record.
        self.assertEqual(run(before, before, sealed_binding="bind-other").evidence, "prelaunch")
        self.assertEqual(run(before, before, sealed_fingerprint="0" * 16).evidence, "prelaunch")

    def test_observation_before_challenge_issuance_logged_after_holds(self):
        b = _codex_binding()
        issued_at = NOW
        logged_at = NOW + 5
        observed_before = NOW - 10
        log = TrustedAcquisitionLog(clock=lambda: logged_at)

        def producer(x, *, activation=None, acquisition_log=None):
            env = _codex_envelope(x)
            env["provenance"].pop("observed_at_utc", None)
            env["provenance"]["observed_at"] = observed_before
            env["provenance"]["acquisition_id"] = acquisition_log.append(
                nonce=activation["challenge"], payload=env["payload"],
                observed_at=observed_before,
                binding_id=x["binding_id"],
                account_fingerprint=_fp(x["account_id"]),
            )["acquisition_id"]
            return env

        lease = _active_lease(b)
        lease["challenge_issued_at"] = issued_at
        res = observe_native_auth(
            b,
            producer_code="codex_ro",
            trusted_producers={"codex_ro": TrustedProducer(producer, log)},
            provenance_verifier=_verifier,
            now=logged_at,
            ttl_s=300,
            lease=lease,
            purpose="activation",
            activation_challenge="chal-1",
            requested_group="codex-default",
            requested_plan="subscription",
        )
        self.assertEqual((res.evidence, res.observation["capacity"]), ("prelaunch", "unknown"))

    def test_same_second_subsecond_observation_before_challenge_holds(self):
        b = _codex_binding()
        issued_at = NOW + 0.5
        observed_before = NOW + 0.2
        observed_after = NOW + 0.6
        logged_at = NOW + 0.7
        now_ts = NOW + 0.8

        def run_at(obs_ts):
            log = TrustedAcquisitionLog(clock=lambda: logged_at)

            def producer(x, *, activation=None, acquisition_log=None):
                env = _codex_envelope(x)
                env["provenance"].pop("observed_at_utc", None)
                env["provenance"]["observed_at"] = obs_ts
                env["provenance"]["acquisition_id"] = acquisition_log.append(
                    nonce=activation["challenge"], payload=env["payload"],
                    observed_at=obs_ts,
                    binding_id=x["binding_id"],
                    account_fingerprint=_fp(x["account_id"]),
                )["acquisition_id"]
                return env

            lease = _active_lease(b)
            lease["challenge_issued_at"] = issued_at
            tp = TrustedProducer(producer, log)
            return observe_native_auth(
                b,
                producer_code="codex_ro",
                trusted_producers={"codex_ro": tp},
                provenance_verifier=_verifier,
                now=now_ts,
                ttl_s=300,
                lease=lease,
                purpose="activation",
                activation_challenge="chal-subsec",
                requested_group="codex-default",
                requested_plan="subscription",
            )

        held = run_at(observed_before)
        self.assertEqual((held.evidence, held.observation["capacity"]), ("prelaunch", "unknown"))
        ok = run_at(observed_after)
        self.assertEqual(ok.evidence, "lease_bound")

    def test_file_backed_acquisition_log_enforces_private_modes_and_rejects_insecure(self):
        import os
        import stat
        import tempfile
        from pathlib import Path

        self.addCleanup(os.umask, os.umask(0o022))
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            priv_dir = root / "priv-acq"
            log_file = priv_dir / "acq.jsonl"
            log = TrustedAcquisitionLog(path=log_file, clock=lambda: NOW)
            rec = log.append(nonce="n1", payload={"ok": True}, observed_at=NOW)
            self.assertEqual(stat.S_IMODE(priv_dir.stat().st_mode), 0o700)
            self.assertEqual(stat.S_IMODE(log_file.stat().st_mode), 0o600)
            self.assertEqual(log.lookup(rec["acquisition_id"])["nonce"], "n1")

            # Permissive file mode (0o644) is rejected on open/lookup/append.
            log_file.chmod(0o644)
            with self.assertRaises(ValueError):
                TrustedAcquisitionLog(path=log_file)
            with self.assertRaises(ValueError):
                log.lookup(rec["acquisition_id"])
            log_file.chmod(0o600)

            # Permissive directory mode (0o755) is rejected.
            priv_dir.chmod(0o755)
            with self.assertRaises(ValueError):
                TrustedAcquisitionLog(path=log_file)
            with self.assertRaises(ValueError):
                log.append(nonce="n2", payload={"ok": True}, observed_at=NOW)
            priv_dir.chmod(0o700)

            # Symlink file is rejected.
            sym = priv_dir / "sym.jsonl"
            sym.symlink_to(log_file)
            with self.assertRaises((ValueError, OSError)):
                TrustedAcquisitionLog(path=sym)


    def test_exact_registered_instances_qualify_and_every_substitute_diverges_or_holds_all_harnesses(self):
        for harness, binding, pcode, group, buckets, make_prod, make_ver in self._harness_cases():
            with self.subTest(harness=harness):
                log = TrustedAcquisitionLog(clock=lambda: NOW, log_id=f"shared-log-{harness}")
                prod1 = make_prod(log)
                ver1 = register_provenance_verifier(make_ver())
                ver1.verifier_id = f"shared-ver-{harness}"
                ok = self._activate(binding, pcode, group, buckets, prod1, ver1, "chal-obj-1")
                self.assertEqual(ok.evidence, "lease_bound")
                expected = producer_instance_digest(pcode, prod1.instance_id, log.instance_id, ver1.instance_id)
                self.assertEqual(ok.producer_instance_id, expected)

                def held(res):
                    return (res.evidence, res.observation["capacity"]) == ("prelaunch", "unknown")

                # A verifier that copies the registered verifier's instance id and label.
                claimed_ver = make_ver()
                claimed_ver.verifier_id = ver1.verifier_id
                claimed_ver.instance_id = ver1.instance_id
                self.assertTrue(held(self._activate(binding, pcode, group, buckets, prod1, claimed_ver, "chal-obj-2")))

                # A producer that copies the registered producer's instance id.
                claimed_prod = make_prod(log)
                claimed_prod.instance_id = prod1.instance_id
                self.assertTrue(held(self._activate(binding, pcode, group, buckets, claimed_prod, ver1, "chal-obj-3")))

                # A log object that copies the registered log's id and log_id label.
                claimed_log = TrustedAcquisitionLog(clock=lambda: NOW, log_id=log.log_id)
                claimed_log.instance_id = log.instance_id
                claimed_log_prod = make_prod(claimed_log)
                self.assertTrue(held(self._activate(binding, pcode, group, buckets, claimed_log_prod, ver1, "chal-obj-4")))

                # A verifier that is not registered at all, even with the same label.
                unreg_ver = make_ver()
                unreg_ver.verifier_id = ver1.verifier_id
                self.assertTrue(held(self._activate(binding, pcode, group, buckets, prod1, unreg_ver, "chal-obj-5")))

                # Genuinely distinct registered objects are distinct instances: their
                # evidence carries a different instance digest, which the admission
                # and runner bind check refuses against the configured instance.
                other_prod = make_prod(log)
                res_prod = self._activate(binding, pcode, group, buckets, other_prod, ver1, "chal-obj-6")
                self.assertEqual(res_prod.evidence, "lease_bound")
                self.assertNotEqual(res_prod.producer_instance_id, expected)
                other_log = TrustedAcquisitionLog(clock=lambda: NOW, log_id=log.log_id)
                res_log = self._activate(binding, pcode, group, buckets, make_prod(other_log), ver1, "chal-obj-7")
                self.assertEqual(res_log.evidence, "lease_bound")
                self.assertNotEqual(res_log.producer_instance_id, expected)
                other_ver = register_provenance_verifier(make_ver())
                other_ver.verifier_id = ver1.verifier_id
                res_ver = self._activate(binding, pcode, group, buckets, prod1, other_ver, "chal-obj-8")
                self.assertEqual(res_ver.evidence, "lease_bound")
                self.assertNotEqual(res_ver.producer_instance_id, expected)

    def test_unregistered_instance_holds_and_registration_survives_gc(self):
        b = _codex_binding()

        def make_ver():
            def _v(env, c, b_arg, *, activation=None, acquisition_log=None):
                return _verifier(env, c, b_arg, activation=activation, acquisition_log=acquisition_log)
            return _v

        def activate(prod, ver, challenge):
            return observe_native_auth(
                b, producer_code="codex_ro", trusted_producers={"codex_ro": prod},
                provenance_verifier=ver, now=NOW, lease=_active_lease(b), purpose="activation",
                activation_challenge=challenge, requested_group="codex-default",
                requested_plan="subscription",
            )

        def held(res):
            return (res.evidence, res.observation["capacity"]) == ("prelaunch", "unknown")

        log = TrustedAcquisitionLog(clock=lambda: NOW, log_id="unreg-log-1")
        prod = TrustedProducer(_codex_envelope, log)
        # Never registered: a plain verifier (with or without a label) never qualifies.
        unreg = make_ver()
        self.assertTrue(held(activate(prod, unreg, "chal-unreg-1")))
        unreg.verifier_id = "unreg-ver-1"
        self.assertTrue(held(activate(prod, unreg, "chal-unreg-2")))
        # An id that names nothing in the registry never qualifies.
        unreg.instance_id = "f" * 64
        self.assertTrue(held(activate(prod, unreg, "chal-unreg-3")))
        # A plain callable producer carries no registered identity and never qualifies.
        self.assertTrue(held(activate(_codex_envelope, register_provenance_verifier(make_ver()), "chal-unreg-4")))

        # Register in a nested scope, drop every local reference, collect: the registry's
        # strong references keep the instances alive and bound to their ids.
        def register_and_drop():
            l1 = TrustedAcquisitionLog(clock=lambda: NOW, log_id="gc-log-1")
            p1 = TrustedProducer(_codex_envelope, l1)
            v1 = register_provenance_verifier(make_ver())
            return (weakref.ref(p1), weakref.ref(l1), weakref.ref(v1),
                    p1.instance_id, l1.instance_id, v1.instance_id)

        wp, wl, wv, pid, lid, vid = register_and_drop()
        gc.collect()
        for ref, iid in ((wp, pid), (wl, lid), (wv, vid)):
            self.assertIsNotNone(ref())
            self.assertTrue(registered_instance_is(iid, ref()))

        # A distinct triple with the same labels and copied ids still holds after gc.
        l2 = TrustedAcquisitionLog(clock=lambda: NOW, log_id="gc-log-1")
        l2.instance_id = lid
        p2 = TrustedProducer(_codex_envelope, l2)
        p2.instance_id = pid
        v2 = make_ver()
        v2.instance_id = vid
        self.assertTrue(held(activate(p2, v2, "chal-gc-2")))

        # The surviving registered triple still issues lease-bound evidence.
        res_ok = activate(wp(), wv(), "chal-gc-3")
        self.assertEqual(res_ok.evidence, "lease_bound")
        self.assertEqual(res_ok.producer_instance_id,
                         producer_instance_digest("codex_ro", pid, lid, vid))

    def test_concurrent_instance_binding_is_atomic_and_contested_id_holds(self):
        try:
            import tools.swarmharness.native_auth_observation as nao
        except ImportError:  # pragma: no cover - direct local import fallback
            import native_auth_observation as nao

        b = _codex_binding()
        target = "race-instance-" + "0" * 50

        def make_triple():
            log = TrustedAcquisitionLog(clock=lambda: NOW)
            prod = TrustedProducer(_codex_envelope, log)

            def _ver(env, c, b_arg, *, activation=None, acquisition_log=None):
                return _verifier(env, c, b_arg, activation=activation, acquisition_log=acquisition_log)

            return prod, register_provenance_verifier(_ver)

        def activate(prod, ver, challenge):
            return observe_native_auth(
                b, producer_code="codex_ro", trusted_producers={"codex_ro": prod},
                provenance_verifier=ver, now=NOW, lease=_active_lease(b), purpose="activation",
                activation_challenge=challenge, requested_group="codex-default",
                requested_plan="subscription",
            )

        def race(objs, registry_factory=None):
            barrier = threading.Barrier(len(objs))
            results = [None] * len(objs)

            def worker(i):
                barrier.wait(timeout=5.0)
                results[i] = nao.bind_instance(target, objs[i])

            threads = [threading.Thread(target=worker, args=(i,)) for i in range(len(objs))]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=5.0)
                self.assertFalse(t.is_alive())
            return results

        class SlowGetDict(dict):
            # Pauses inside the read so an unlocked check-then-set lets both threads see "unbound".
            def get(self, key, default=None):
                val = super().get(key, default)
                if key == target:
                    time.sleep(0.02)
                return val

        # 1. Deterministic race window on the module registry itself: two contenders for
        # one id, exactly one binds. The contenders are real producers claiming the id.
        triples = [make_triple() for _ in range(2)]
        for prod, _ver in triples:
            prod.instance_id = target
        orig = nao._INSTANCE_REGISTRY
        slow = SlowGetDict(orig)
        nao._INSTANCE_REGISTRY = slow
        try:
            results = race([p for p, _ in triples])
        finally:
            orig.update(slow)
            nao._INSTANCE_REGISTRY = orig
        self.assertEqual(sorted(results), [False, True])
        win = results.index(True)
        lose = 1 - win
        # The losing producer's claimed id names the winner: its evidence holds.
        res_lose = activate(triples[lose][0], triples[lose][1], "chal-contested-1")
        self.assertEqual((res_lose.evidence, res_lose.observation["capacity"]), ("prelaunch", "unknown"))
        res_win = activate(triples[win][0], triples[win][1], "chal-winner-1")
        self.assertEqual(res_win.evidence, "lease_bound")
        # Rebinding the same id to the same object is idempotent; to another object it stays refused.
        self.assertTrue(nao.bind_instance(target, triples[win][0]))
        self.assertFalse(nao.bind_instance(target, triples[lose][0]))
        self.assertTrue(nao.registered_instance_is(target, triples[win][0]))
        self.assertFalse(nao.registered_instance_is(target, triples[lose][0]))

        # 2. Barrier-synchronized contention: many contenders, exactly one winner.
        target = "race-many-" + "0" * 54
        many = [object() for _ in range(8)]
        results = race(many)
        self.assertEqual(results.count(True), 1)
        self.assertEqual(results.count(False), 7)
        self.assertTrue(nao.registered_instance_is(target, many[results.index(True)]))

        # 3. Concurrent minting never hands out one id twice and each id names its object.
        minted: list[tuple[str, object]] = []
        mint_lock = threading.Lock()
        mint_barrier = threading.Barrier(8)

        def mint():
            mint_barrier.wait(timeout=5.0)
            for _ in range(50):
                o = object()
                iid = nao.register_instance(o)
                with mint_lock:
                    minted.append((iid, o))

        threads = [threading.Thread(target=mint) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10.0)
            self.assertFalse(t.is_alive())
        self.assertEqual(len({iid for iid, _ in minted}), 400)
        self.assertTrue(all(nao.registered_instance_is(iid, o) for iid, o in minted))

    def test_registered_instance_is_not_rebindable_through_verifier_registration(self):
        # Registering a verifier twice returns the same instance and keeps its id; a
        # non-callable or attribute-less object is refused.
        def v(env, c, b, **kw):
            return {}

        first = register_provenance_verifier(v)
        iid = first.instance_id
        self.assertIs(register_provenance_verifier(v), v)
        self.assertEqual(v.instance_id, iid)
        with self.assertRaises(ValueError):
            register_provenance_verifier("not-callable")  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            register_provenance_verifier(len)  # builtins cannot take an instance_id


    def test_g2a_torn_last_row_truncated_under_lock_and_recorded(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pdir = Path(tmp) / "priv"
            pdir.mkdir(mode=0o700)
            log_path = pdir / "acq.jsonl"
            log = TrustedAcquisitionLog(log_path, clock=lambda: 1000.0)
            r1 = log.append(nonce="n1", payload={"a": 1})
            before_size = log_path.stat().st_size
            with log_path.open("ab") as fh:
                fh.write(b'{"acquisition_id":"partial-torn')
            calls = []
            real_fsync, real_truncate = os.fsync, os.ftruncate

            def fsync(fd):
                calls.append(("fsync", os.fstat(fd).st_ino))
                return real_fsync(fd)

            def truncate(fd, size):
                calls.append(("truncate", os.fstat(fd).st_ino))
                return real_truncate(fd, size)

            with mock.patch.object(os, "fsync", side_effect=fsync), \
                    mock.patch.object(os, "ftruncate", side_effect=truncate):
                reloaded = TrustedAcquisitionLog(log_path, clock=lambda: 1001.0)
            self.assertEqual(len(reloaded.truncations), 1)
            self.assertEqual(reloaded.last_truncation["kept_bytes"], before_size)
            self.assertEqual(log_path.stat().st_size, before_size)
            self.assertEqual(reloaded.lookup(r1["acquisition_id"])["nonce"], "n1")
            repair_path = log_path.with_name(log_path.name + ".repairs.jsonl")
            self.assertEqual(json.loads(repair_path.read_text()), reloaded.last_truncation)
            truncate_index = calls.index(("truncate", log_path.stat().st_ino))
            self.assertIn(("fsync", repair_path.stat().st_ino), calls[:truncate_index])
            self.assertIn(("fsync", pdir.stat().st_ino), calls[:truncate_index])
            self.assertIn(("fsync", log_path.stat().st_ino), calls[truncate_index + 1:])

    def test_complete_corrupt_last_row_is_not_truncated(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pdir = Path(tmp) / "priv"
            pdir.mkdir(mode=0o700)
            log_path = pdir / "acq.jsonl"
            log = TrustedAcquisitionLog(log_path)
            log.append(nonce="n1", payload={"a": 1})
            with log_path.open("ab") as fh:
                fh.write(b'{"acquisition_id":\n')
            original = log_path.read_bytes()
            with self.assertRaisesRegex(ValueError, "corrupt acquisition log row"):
                TrustedAcquisitionLog(log_path)
            self.assertEqual(log_path.read_bytes(), original)
            self.assertFalse(log_path.with_name(log_path.name + ".repairs.jsonl").exists())

    def test_failed_repair_log_sync_does_not_truncate(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pdir = Path(tmp) / "priv"
            pdir.mkdir(mode=0o700)
            log_path = pdir / "acq.jsonl"
            log = TrustedAcquisitionLog(log_path)
            log.append(nonce="n1", payload={"a": 1})
            with log_path.open("ab") as fh:
                fh.write(b'{"partial"')
            original = log_path.read_bytes()
            with mock.patch.object(os, "fsync", side_effect=OSError("sync failed")):
                with self.assertRaises(OSError):
                    TrustedAcquisitionLog(log_path)
            self.assertEqual(log_path.read_bytes(), original)

    def test_partial_repair_write_is_removed_before_verified_retry(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pdir = Path(tmp) / "priv"
            pdir.mkdir(mode=0o700)
            log_path = pdir / "acq.jsonl"
            log = TrustedAcquisitionLog(log_path)
            log.append(nonce="n1", payload={"a": 1})
            kept = log_path.read_bytes()
            with log_path.open("ab") as fh:
                fh.write(b'{"partial"')
            original = log_path.read_bytes()
            repair_path = log_path.with_name(log_path.name + ".repairs.jsonl")
            real_write, real_truncate = os.write, os.ftruncate

            def short_write(fd, data):
                if os.fstat(fd).st_ino == repair_path.stat().st_ino:
                    return real_write(fd, data[:10])
                return real_write(fd, data)

            with mock.patch.object(os, "write", side_effect=short_write):
                with self.assertRaisesRegex(OSError, "short write"):
                    TrustedAcquisitionLog(log_path)
            self.assertEqual(log_path.read_bytes(), original)
            self.assertFalse(repair_path.read_bytes().endswith(b"\n"))

            def truncate(fd, size):
                if os.fstat(fd).st_ino == log_path.stat().st_ino:
                    lines = repair_path.read_bytes().splitlines()
                    self.assertEqual(len(lines), 1)
                    self.assertEqual(json.loads(lines[-1])["kept_bytes"], len(kept))
                return real_truncate(fd, size)

            with mock.patch.object(os, "ftruncate", side_effect=truncate):
                reloaded = TrustedAcquisitionLog(log_path)
            self.assertEqual(log_path.read_bytes(), kept)
            lines = repair_path.read_bytes().splitlines()
            self.assertEqual(len(lines), 1)
            self.assertEqual(json.loads(lines[0]), reloaded.last_truncation)

    def test_failed_repair_record_readback_does_not_truncate(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pdir = Path(tmp) / "priv"
            pdir.mkdir(mode=0o700)
            log_path = pdir / "acq.jsonl"
            log = TrustedAcquisitionLog(log_path)
            log.append(nonce="n1", payload={"a": 1})
            with log_path.open("ab") as fh:
                fh.write(b'{"partial"')
            original = log_path.read_bytes()
            repair_path = log_path.with_name(log_path.name + ".repairs.jsonl")
            real_read = os.read

            def corrupt_read(fd, size):
                data = real_read(fd, size)
                if data and repair_path.exists() and os.fstat(fd).st_ino == repair_path.stat().st_ino:
                    return b'{}\n'
                return data

            with mock.patch.object(os, "read", side_effect=corrupt_read):
                with self.assertRaisesRegex(ValueError, "record mismatch"):
                    TrustedAcquisitionLog(log_path)
            self.assertEqual(log_path.read_bytes(), original)


def _bound_reserve(controller, store, packet, *, attempt=None, label="job-1", **kwargs):
    """Reserve an attempt MINTED by ``store`` under its canonical lease job id, checked
    against the binding a managed dispatch writes first."""
    from tools.swarmharness.test_id_fixtures import (
        fixture_binding, fixture_job_id, fixture_review_job_id, mint_attempt_id)
    attempt = mint_attempt_id(store) if attempt is None else attempt
    review = fixture_review_job_id(label)
    job = controller.canonical_job_id(
        attempt, packet, review_job_id=review, producer_code=kwargs.get("producer_code"),
        producer_instance_id=kwargs.get("producer_instance_id")) or fixture_job_id(label)
    return attempt, job, controller.reserve(attempt, job, packet, review_job_id=review,
                                            binding=fixture_binding(attempt, job, review),
                                            **kwargs)


class InstanceBoundAdmissionTests(HarnessCaseMixin, unittest.TestCase):
    """Admission refuses a distinct-but-registered producer, log or verifier, and every
    code-only reservation, for each harness."""

    def _reserved(self, binding, pcode, prod, ver, **world_kw):
        clock, store, controller, packet = self._managed_world(binding, **world_kw)
        digest = producer_instance_digest(
            pcode, prod.instance_id, prod.acquisition_log.instance_id, ver.instance_id)
        _attempt, _job, reserved = _bound_reserve(controller, store, packet,
                                                  producer_code=pcode, producer_instance_id=digest)
        self.assertTrue(reserved.reservation.ok, reserved.decision)
        clock["t"] = NOW
        return clock, store, controller, packet, reserved.reservation.lease, digest

    def test_exact_instances_admit_and_every_distinct_registered_substitute_is_refused(self):
        for harness, binding, pcode, group, buckets, make_prod, make_ver in self._harness_cases():
            log = TrustedAcquisitionLog(clock=lambda: NOW, log_id=f"adm-log-{harness}")
            prod = make_prod(log)
            ver = register_provenance_verifier(make_ver())
            with self.subTest(harness=harness, case="exact"):
                _c, _s, controller, packet, stored, digest = self._reserved(binding, pcode, prod, ver)
                ev = self._managed_evidence(binding, pcode, group, buckets, prod, ver, stored)
                self.assertEqual(ev.producer_instance_id, digest)
                self.assertTrue(controller.begin(stored.attempt_id, stored.job_id, packet,
                                                 activation_evidence=ev).launch_granted)
            for label, sub_prod, sub_ver in self._distinct_registered_substitutes(
                    make_prod, make_ver, log, prod, ver):
                with self.subTest(harness=harness, substitute=label):
                    _c, _s, controller, packet, stored, digest = self._reserved(binding, pcode, prod, ver)
                    ev = self._managed_evidence(binding, pcode, group, buckets, sub_prod, sub_ver, stored)
                    # The substitute is itself qualified evidence, bound to a different instance.
                    self.assertEqual(ev.evidence, "lease_bound")
                    self.assertNotEqual(ev.producer_instance_id, digest)
                    refused = controller.begin(stored.attempt_id, stored.job_id, packet,
                                               activation_evidence=ev)
                    self.assertFalse(refused.launch_granted)
                    self.assertEqual(refused.decision.reason, "activation_binding_mismatch")

    def test_code_only_reservation_and_challenge_never_admit_on_the_managed_path(self):
        for harness, binding, pcode, group, buckets, make_prod, make_ver in self._harness_cases():
            with self.subTest(harness=harness):
                log = TrustedAcquisitionLog(clock=lambda: NOW, log_id=f"code-only-{harness}")
                prod = make_prod(log)
                ver = register_provenance_verifier(make_ver())
                digest = producer_instance_digest(pcode, prod.instance_id, log.instance_id, ver.instance_id)
                _clock, _store, controller, packet = self._managed_world(binding)
                attempt_c = mint_attempt_id(_store)
                # Neither a bare reservation, a code-only one, nor a malformed digest reserves.
                for kwargs in ({}, {"producer_code": pcode},
                               {"producer_instance_id": digest},
                               {"producer_code": pcode, "producer_instance_id": "not-a-digest"}):
                    _a, _j, res = _bound_reserve(controller, _store, packet, attempt=attempt_c,
                                                 label="job-c", **kwargs)
                    self.assertIsNone(res.reservation)
                    self.assertEqual(res.decision.reason, "instance_binding_required")
                self.assertIsNone(_store.get_lease(attempt_c))
                # A code-only challenge issued elsewhere never begins on a binding-required controller.
                legacy = _test_only_unbound_admission(_store, clock=lambda: float(NOW - 60))
                attempt_l, job_l, legacy_res = _bound_reserve(legacy, _store, packet, label="job-l",
                                                              producer_code=pcode)
                self.assertTrue(legacy_res.reservation.ok)
                stored = _store.get_lease(attempt_l)
                _clock["t"] = NOW
                ev = self._managed_evidence(binding, pcode, group, buckets, prod, ver, stored)
                refused = controller.begin(attempt_l, job_l, packet, activation_evidence=ev)
                self.assertFalse(refused.launch_granted)
                self.assertEqual(refused.decision.reason, "instance_binding_required")


class InstanceRegistrySentinelTests(unittest.TestCase):
    def test_none_is_never_a_stored_object_and_absent_is_not_none(self):
        import tools.swarmharness.native_auth_observation as nao

        # None cannot be bound or registered.
        self.assertFalse(nao.bind_instance("none-bind-" + "0" * 54, None))
        self.assertNotIn("none-bind-" + "0" * 54, nao._INSTANCE_REGISTRY)
        with self.assertRaises(ValueError):
            nao.register_instance(None)
        # An unknown id does not identify None, and None never matches a bound id.
        self.assertFalse(nao.registered_instance_is("unknown-id-" + "0" * 53, None))
        owner = object()
        iid = nao.register_instance(owner)
        self.assertFalse(nao.registered_instance_is(iid, None))
        # Even a corrupted registry entry holding None is a stored object, not an absent id:
        # it can neither be rebound to another object nor identify None.
        corrupt = "none-entry-" + "0" * 53
        nao._INSTANCE_REGISTRY[corrupt] = None
        try:
            other = object()
            self.assertFalse(nao.bind_instance(corrupt, other))
            self.assertFalse(nao.registered_instance_is(corrupt, other))
            self.assertFalse(nao.registered_instance_is(corrupt, None))
            self.assertIsNone(nao._INSTANCE_REGISTRY[corrupt])
        finally:
            del nao._INSTANCE_REGISTRY[corrupt]


if __name__ == "__main__":
    unittest.main()
