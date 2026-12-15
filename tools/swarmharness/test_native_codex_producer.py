# tools/swarmharness/test_native_codex_producer.py
"""Unit tests for tools/swarmharness/native_codex_producer.py.

Invented fixtures only: the app-server replies are built here in the shape the CLI's
published JSON-RPC schema gives them, the runner is a fake, and the Codex home is a
temporary directory. No CLI is started and nothing touches the network."""
from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import tempfile
import unittest

try:
    from tools.swarmharness import composer_managed_assembly as cma
    from tools.swarmharness.native_auth_observation import (
        PRODUCER_CONTRACTS,
        TrustedAcquisitionLog,
        observe_native_auth,
        register_provenance_verifier,
        require_activation_evidence,
    )
    from tools.swarmharness.native_codex_producer import (
        CODEX_PRODUCER_CODE,
        CodexProducerHold,
        NativeCodexProducer,
        codex_account_fingerprint,
        parse_app_server_replies,
        parse_codex_rate_limits,
    )
except ImportError:  # pragma: no cover - direct local import fallback
    import composer_managed_assembly as cma
    from native_auth_observation import (
        PRODUCER_CONTRACTS,
        TrustedAcquisitionLog,
        observe_native_auth,
        register_provenance_verifier,
        require_activation_evidence,
    )
    from native_codex_producer import (
        CODEX_PRODUCER_CODE,
        CodexProducerHold,
        NativeCodexProducer,
        codex_account_fingerprint,
        parse_app_server_replies,
        parse_codex_rate_limits,
    )

NOW = 1_796_000_000
EXE = sys.executable
EMAIL = "worker1@example.test"
FP = codex_account_fingerprint(EMAIL)


def _binding() -> dict[str, str]:
    return {"binding_id": "bind-codex-1", "harness": "codex", "provider": "openai",
            "account_id": "acct-codex-1", "host_id": "host-a", "pool_id": "pool-codex"}


def _lease(binding) -> dict[str, object]:
    return {"lease_id": "lease-codex-1", "binding_id": binding["binding_id"],
            "account_id": binding["account_id"], "host_id": binding["host_id"],
            "active": True, "expires_at": NOW + 600}


def _account(email=EMAIL, *, kind="chatgpt", plan="plus", signed_in=True):
    if not signed_in:
        return {"account": None, "requiresOpenaiAuth": True}
    return {"account": {"type": kind, "email": email, "planType": plan},
            "requiresOpenaiAuth": True}


def _limits(*, primary=20, secondary=55, allowed=True, reached=None, drop=None):
    limits = {
        "primary": {"usedPercent": primary, "windowDurationMins": 300,
                    "resetsAt": NOW + 3600},
        "secondary": {"usedPercent": secondary, "windowDurationMins": 10080,
                      "resetsAt": NOW + 3 * 86400},
        "rateLimitReachedType": reached, "planType": "plus",
    }
    if drop:
        limits.pop(drop)
    return {"rateLimits": limits, "ordinaryUsageAllowed": allowed}


def _replies(before=None, limits=None, after=None, *, extra=b"") -> bytes:
    lines = [
        {"id": 1, "result": {"userAgent": "codex/0.0"}},
        {"method": "account/updated", "params": {}},
        {"id": 2, "result": before if before is not None else _account()},
        {"id": 3, "result": limits if limits is not None else _limits()},
        {"id": 4, "result": after if after is not None else _account()},
    ]
    return b"".join(json.dumps(line).encode() + b"\n" for line in lines) + extra


class NativeCodexProducerTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = os.path.join(tmp.name, "codex-home")
        os.mkdir(self.home, 0o700)
        Path(self.home, "auth.json").write_text("{}")

    def _observe(self, runner, *, expected=None):
        binding = _binding()
        log = TrustedAcquisitionLog(clock=lambda: NOW)
        producer = NativeCodexProducer(
            runner=runner, codex_home=self.home, acquisition_log=log, clock=lambda: NOW,
            expected_fingerprints=expected if expected is not None else {binding["account_id"]: FP},
            executable=EXE)
        verifier = cma.make_codex_verifier({binding["account_id"]: FP})
        register_provenance_verifier(verifier)
        res = observe_native_auth(
            binding, producer_code=CODEX_PRODUCER_CODE,
            trusted_producers={CODEX_PRODUCER_CODE: producer},
            provenance_verifier=verifier, now=NOW, ttl_s=300, lease=_lease(binding),
            purpose="activation", activation_challenge="chal-codex-1",
            requested_group="codex-default", requested_plan="subscription")
        return res, log, producer

    def test_bracket_produces_lease_bound_evidence_without_leaking_identity(self) -> None:
        contract = PRODUCER_CONTRACTS[CODEX_PRODUCER_CODE]
        self.assertEqual((contract.harness, contract.source), ("codex", "codex_native_status"))
        calls = []

        def runner(argv, env, requests):
            calls.append((argv, env, requests))
            return _replies()

        res, log, producer = self._observe(runner)
        self.assertEqual(len(calls), 1)
        argv, env, requests = calls[0]
        self.assertEqual(argv, [EXE, "app-server"])
        self.assertEqual(env["CODEX_HOME"], self.home)
        self.assertEqual([r.get("method") for r in requests],
                         ["initialize", "initialized", "account/read",
                          "account/rateLimits/read", "account/read"])
        # never a token refresh
        self.assertTrue(all(r["params"]["refreshToken"] is False
                            for r in requests if r.get("method") == "account/read"))
        self.assertEqual(res.evidence, "lease_bound")
        obs = require_activation_evidence(
            res, lease_id="lease-codex-1", lease_expires_at=NOW + 600, now=NOW,
            expected_challenge="chal-codex-1", expected_producer_code=CODEX_PRODUCER_CODE)
        self.assertEqual((obs["auth"], obs["capacity"]), ("valid", "available"))
        self.assertNotIn(EMAIL, json.dumps(dict(obs), default=dict))
        rec = next(iter(log._records.values()))
        self.assertEqual(rec["account_fingerprint"], FP)
        self.assertNotIn(EMAIL, json.dumps(rec))
        self.assertEqual(producer.credential_context(), {"CODEX_HOME": self.home})

    def test_identity_must_hold_across_the_quota_read(self) -> None:
        for after in (_account("other@example.test"), _account(plan="pro"),
                      _account(signed_in=False), _account(kind="apiKey")):
            with self.subTest(after=after):
                res, _, _ = self._observe(lambda a, e, r, _after=after: _replies(after=_after))
                self.assertNotEqual(res.evidence, "lease_bound")
                self.assertEqual(res.observation["capacity"], "unknown")

    def test_unenrolled_sign_in_holds(self) -> None:
        res, _, _ = self._observe(lambda a, e, r: _replies(),
                                  expected={"acct-codex-1": codex_account_fingerprint("x@example.test")})
        self.assertNotEqual(res.evidence, "lease_bound")

    def test_credential_file_changing_during_the_bracket_holds(self) -> None:
        def runner(argv, env, requests):
            Path(self.home, "auth.json").write_text('{"refreshed": true}')
            return _replies()

        res, _, _ = self._observe(runner)
        self.assertNotEqual(res.evidence, "lease_bound")
        # ... while the CLI writing its own state beside the credential does not
        def writes_state(argv, env, requests):
            Path(self.home, "state.json").write_text("{}")
            return _replies()

        res, _, _ = self._observe(writes_state)
        self.assertEqual(res.evidence, "lease_bound")

    def test_runner_failures_and_unreadable_replies_hold(self) -> None:
        def raises(argv, env, requests):
            raise OSError("secret detail /home/user/.codex")

        producer = NativeCodexProducer(
            runner=raises, codex_home=self.home,
            acquisition_log=TrustedAcquisitionLog(clock=lambda: NOW), executable=EXE)
        with self.assertRaises(CodexProducerHold) as caught:
            producer.acquire(_binding())
        self.assertEqual(str(caught.exception), "runner_failed:app_server")
        for out in (b"not json\n", _replies(extra=b'{"id": 2, "result": {}}\n'),
                    b'{"id": 2, "id": 2}\n'):
            producer = NativeCodexProducer(
                runner=lambda a, e, r, _out=out: _out, codex_home=self.home,
                acquisition_log=TrustedAcquisitionLog(clock=lambda: NOW), executable=EXE)
            with self.subTest(out=out[:20]), self.assertRaises(CodexProducerHold):
                producer.acquire(_binding())

    def test_rate_limit_parsing(self) -> None:
        ok = parse_codex_rate_limits({"result": _limits()})
        self.assertEqual(ok["windows"]["primary"], {"used_percent": 20, "reset_at": NOW + 3600})
        self.assertEqual((ok["allowed"], ok["limit_reached"]), (True, False))
        reached = parse_codex_rate_limits({"result": _limits(allowed=False, reached="primary")})
        self.assertEqual((reached["allowed"], reached["limit_reached"]), (False, True))
        silent = parse_codex_rate_limits({"result": _limits(allowed=None)})
        self.assertNotIn("allowed", silent)
        self.assertNotIn("limit_reached", silent)
        for bad in (_limits(drop="secondary"), _limits(primary=101), _limits(primary=20.5),
                    _limits(reached=7)):
            with self.subTest(bad=bad):
                self.assertIsNone(parse_codex_rate_limits({"result": bad}))
        self.assertIsNone(parse_codex_rate_limits({"error": {"code": -1}}))

    def test_exhausted_window_reports_no_capacity(self) -> None:
        res, _, _ = self._observe(lambda a, e, r: _replies(
            limits=_limits(primary=100, allowed=False, reached="primary")))
        self.assertEqual(res.evidence, "lease_bound")
        self.assertNotEqual(res.observation["capacity"], "available")

    def test_missing_quota_is_unknown_not_available(self) -> None:
        res, _, _ = self._observe(lambda a, e, r: _replies(limits={"rateLimits": None}))
        self.assertNotEqual(res.observation["capacity"], "available")

    def test_reply_parser_skips_notifications_and_server_requests(self) -> None:
        out = (b'{"method": "x", "id": 9, "params": {}}\n'
               b'{"id": 2, "result": {"a": 1}}\n\n')
        self.assertEqual(parse_app_server_replies(out), {2: {"id": 2, "result": {"a": 1}}})

    def test_binding_must_be_a_codex_binding(self) -> None:
        producer = NativeCodexProducer(
            runner=lambda a, e, r: _replies(), codex_home=self.home,
            acquisition_log=TrustedAcquisitionLog(clock=lambda: NOW), executable=EXE)
        with self.assertRaises(ValueError):
            producer.acquire({**_binding(), "harness": "claude", "provider": "anthropic"})


def setUpModule():
    from tools.swarmharness.test_scheduler_fixture import SchedulerFixture
    global _scheduler_fixture
    _scheduler_fixture = SchedulerFixture()


def tearDownModule():
    _scheduler_fixture.close()


if __name__ == "__main__":
    unittest.main()
