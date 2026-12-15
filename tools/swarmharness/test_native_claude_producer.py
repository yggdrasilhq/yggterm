# tools/swarmharness/test_native_claude_producer.py
"""Unit tests for tools/swarmharness/native_claude_producer.py (invented fixtures only)."""
from __future__ import annotations

from datetime import datetime
import json
import os
import sys
from pathlib import Path
import tempfile
import unittest
from unittest import mock
from zoneinfo import ZoneInfo

try:
    from tools.swarmharness import composer_review as cr
    from tools.swarmharness.auth_pool import decide_prelaunch
    from tools.swarmharness.composer_managed_runner import (
        ManagedComposerRunner,
        ManagedRunnerHold,
        QualifiedProducerRegistration,
    )
    from tools.swarmharness.native_auth_observation import (
        ACQUISITION_UNRECORDED,
        PRODUCER_CONTRACTS,
        TrustedAcquisitionLog,
        observe_native_auth,
        register_provenance_verifier,
        require_activation_evidence,
        seal_report,
    )
    from tools.swarmharness.native_claude_producer import (
        CLAUDE_CREDENTIAL_FILENAMES,
        CLAUDE_PRODUCER_CODE,
        ClaudeProducerHold,
        NativeClaudeProducer,
        claude_account_fingerprint,
    )
except ImportError:  # pragma: no cover - direct local import fallback
    import composer_review as cr
    from auth_pool import decide_prelaunch
    from composer_managed_runner import ManagedComposerRunner, ManagedRunnerHold, QualifiedProducerRegistration
    from native_auth_observation import (
        ACQUISITION_UNRECORDED,
        PRODUCER_CONTRACTS,
        TrustedAcquisitionLog,
        observe_native_auth,
        register_provenance_verifier,
        require_activation_evidence,
        seal_report,
    )
    from native_claude_producer import (
        CLAUDE_CREDENTIAL_FILENAMES,
        CLAUDE_PRODUCER_CODE,
        ClaudeProducerHold,
        NativeClaudeProducer,
        claude_account_fingerprint,
    )

# The real measured /usage text, line for line: the measured sample had every digit
# masked, and plausible digits are put back here. Only the invented skill names differ
# from the measured text. The structure that matters is kept: a lead line before the
# quota lines, a blank line, the two quota lines, then a footer of header, summary
# and indented percentage lines, "Top skills" lines and a second window block.
MEASURED_USAGE_TEXT = (
    "You are currently using your subscription to power your Claude Code usage\n"
    "\n"
    "Current session: 25% used \u00b7 resets Nov 30, 10:40am (Asia/Kolkata)\n"
    "Current week (all models): 69% used \u00b7 resets Dec 3, 10:30am (Asia/Kolkata)\n"
    "\n"
    "What's contributing to your usage?\n"
    "Approximate \u00b7 sessions on this machine only \u00b7 shares overlap\n"
    "\n"
    "Last 24h \u00b7 1342 requests \u00b7 17 sessions\n"
    "  41%  Start fresh when you switch tasks \u00b7 run /clear\n"
    "  33%  Review sessions active over many hours \u00b7 whole sessions with requests in 3 or more separate hours\n"
    "  27%  Trim ~/.claude/CLAUDE.md \u00b7 12k tokens per request\n"
    "  18%  Run fewer sessions at once \u00b7 up to 4 at once\n"
    "  12%  Run /example-skill-a on a cheaper model\n"
    "  Top skills: /example-skill-a 38%, /example-skill-b 7%\n"
    "\n"
    "Last 7d \u00b7 8416 requests \u00b7 52 sessions\n"
    "  45%  Start fresh when you switch tasks \u00b7 run /clear\n"
    "  31%  Check which models your subagents use \u00b7 share covers whole sessions, not only subagents\n"
    "  26%  Review sessions active over many hours \u00b7 whole sessions with requests in 5 or more separate hours\n"
    "  22%  Trim ~/.claude/CLAUDE.md \u00b7 12k tokens per request\n"
    "  15%  Run fewer sessions at once \u00b7 up to 12 at once\n"
    "  Top skills: /example-skill-a 9%, /example-skill-b 4%, /example-skill-c 2%\n"
)

NOW = int(datetime.fromisoformat("2026-11-30T03:45:00+00:00").timestamp())
EXE = sys.executable
CONFIG_DIR = "/var/tmp/example-claude-cfg"
ORG_ID = "org-example-001"
EMAIL = "worker1@example.test"
PLAN_TIER = "pro"
EXPECTED_FP = claude_account_fingerprint(ORG_ID, EMAIL)


def _claude_binding(account_id: str = "acct-claude-1", binding_id: str = "bind-claude-1") -> dict[str, str]:
    return {
        "binding_id": binding_id,
        "harness": "claude",
        "provider": "anthropic",
        "account_id": account_id,
        "host_id": "example-host",
        "pool_id": "pool-claude",
    }


def _active_lease(binding: dict[str, str], *, now: int = NOW) -> dict[str, object]:
    return {
        "lease_id": "lease-claude-1",
        "binding_id": binding["binding_id"],
        "account_id": binding["account_id"],
        "host_id": binding["host_id"],
        "active": True,
        "expires_at": now + 600,
    }


def _status_bytes(
    *,
    logged_in: bool = True,
    auth_method: str = "claude.ai",
    api_provider: str = "firstParty",
    login_expires_at: str = "2026-12-10T08:57:22.678Z",
    email: str = EMAIL,
    org_id: str = ORG_ID,
    plan_tier: str = PLAN_TIER,
) -> bytes:
    return json.dumps({
        "loggedIn": logged_in,
        "authMethod": auth_method,
        "apiProvider": api_provider,
        "loginExpiresAt": login_expires_at,
        "email": email,
        "orgId": org_id,
        "orgName": "Example Org",
        "subscriptionType": plan_tier,
        "planTier": plan_tier,
        "configDirectory": CONFIG_DIR,
    }).encode("utf-8")


def _usage_bytes(
    *,
    session_pct: int = 25,
    session_reset: str = "Nov 30, 10:40am (Asia/Kolkata)",
    weekly_pct: int = 69,
    weekly_reset: str = "Dec 3, 10:30am (Asia/Kolkata)",
    is_error: bool = False,
    num_turns: int = 0,
    total_cost_usd: float | int = 0,
    result_override: str | None = None,
) -> bytes:
    text = (
        result_override
        if result_override is not None
        else (
            "You are currently using your subscription to power your Claude Code usage\n\n"
            f"Current session: {session_pct}% used \u00b7 resets {session_reset}\n"
            f"Current week (all models): {weekly_pct}% used \u00b7 resets {weekly_reset}\n"
        )
    )
    return json.dumps({
        "type": "result",
        "subtype": "success",
        "is_error": is_error,
        "num_turns": num_turns,
        "total_cost_usd": total_cost_usd,
        "result": text,
        "session_id": "00000000-0000-4000-8000-000000000001",
    }).encode("utf-8")


def _make_verifier(fp_map: dict[str, str]):
    def verifier(envelope, contract, binding, *, activation=None, acquisition_log=None):
        out = {
            "verified": True,
            "report_seal": seal_report(envelope["identity"], envelope["provenance"], envelope["payload"]),
            "account_fingerprint": fp_map[binding["account_id"]],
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

    return verifier


class NativeClaudeProducerTests(unittest.TestCase):
    def setUp(self) -> None:
        self._cfg_tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._cfg_tmp.cleanup)
        cfg_patch = mock.patch(f"{__name__}.CONFIG_DIR", self._cfg_tmp.name)
        cfg_patch.start()
        self.addCleanup(cfg_patch.stop)

    def _observe(
        self,
        runner,
        *,
        now: int = NOW,
        binding: dict[str, str] | None = None,
        expected_fps: dict[str, str] | None = None,
        challenge: str = "chal-claude-1",
        ttl_s: int = 300,
    ):
        b = binding or _claude_binding()
        log = TrustedAcquisitionLog(clock=lambda: now)
        producer = NativeClaudeProducer(
            runner=runner,
            config_dir=CONFIG_DIR,
            acquisition_log=log,
            clock=lambda: now,
            expected_fingerprints=expected_fps,
            executable=EXE,
        )
        verifier = _make_verifier({b["account_id"]: EXPECTED_FP})
        register_provenance_verifier(verifier)
        res = observe_native_auth(
            b,
            producer_code=CLAUDE_PRODUCER_CODE,
            trusted_producers={CLAUDE_PRODUCER_CODE: producer},
            provenance_verifier=verifier,
            now=now,
            ttl_s=ttl_s,
            lease=_active_lease(b, now=now),
            purpose="activation",
            activation_challenge=challenge,
            requested_group="claude-default",
            requested_plan="subscription",
        )
        return res, log, b

    def test_contract_pinned_and_happy_path_produces_lease_bound_evidence(self):
        contract = PRODUCER_CONTRACTS["claude_native"]
        self.assertEqual(contract.harness, "claude")
        self.assertEqual(contract.source, "claude_native_usage")
        self.assertEqual(contract.trust_class, "native_readonly")

        calls: list[tuple[list[str], dict[str, str]]] = []

        def runner(argv, env):
            calls.append((list(argv), dict(env)))
            if argv == [EXE, "auth", "status"]:
                return 0, _status_bytes()
            if argv == [EXE, "-p", "/usage", "--output-format", "json"]:
                return 0, _usage_bytes()
            raise AssertionError(f"unexpected argv: {argv}")

        res, log, b = self._observe(runner, expected_fps={b_id: EXPECTED_FP for b_id in ("acct-claude-1",)})
        self.assertEqual(
            [c[0] for c in calls],
            [
                [EXE, "auth", "status"],
                [EXE, "-p", "/usage", "--output-format", "json"],
                [EXE, "auth", "status"],
            ],
        )
        for _, env in calls:
            self.assertEqual(env.get("CLAUDE_CONFIG_DIR"), CONFIG_DIR)

        self.assertEqual(res.evidence, "lease_bound")
        self.assertEqual(res.producer_code, "claude_native")
        obs = require_activation_evidence(
            res,
            lease_id="lease-claude-1",
            lease_expires_at=NOW + 600,
            now=NOW,
            expected_challenge="chal-claude-1",
            expected_producer_code="claude_native",
        )
        self.assertEqual(obs["auth"], "valid")
        self.assertEqual(obs["capacity"], "available")
        self.assertEqual(obs["observed_at"], NOW)
        self.assertEqual(obs["valid_until"], NOW + 300)
        self.assertIsNone(obs["reset_at"])

        # Raw email and orgId must never appear in observation or acquisition log.
        obs_json = json.dumps({k: v for k, v in obs.items()})
        self.assertNotIn(EMAIL, obs_json)
        self.assertNotIn(ORG_ID, obs_json)
        self.assertEqual(len(log._records), 1)
        rec = next(iter(log._records.values()))
        self.assertEqual(rec["nonce"], "chal-claude-1")
        self.assertEqual(rec["acquired_at"], NOW)
        self.assertEqual(rec["account_fingerprint"], EXPECTED_FP)
        self.assertNotIn(EMAIL, json.dumps(rec))
        self.assertNotIn(ORG_ID, json.dumps(rec))

    def test_identity_change_between_brackets_holds(self):
        for field, alt in (("org_id", "org-other-999"), ("email", "other@example.test"), ("plan_tier", "max")):
            with self.subTest(field=field):
                status_count = 0

                def runner(argv, env, _field=field, _alt=alt):
                    nonlocal status_count
                    if argv == [EXE, "auth", "status"]:
                        status_count += 1
                        if status_count == 1:
                            return 0, _status_bytes()
                        return 0, _status_bytes(**{_field: _alt})
                    return 0, _usage_bytes()

                res, _, _ = self._observe(runner)
                self.assertEqual(res.observation["capacity"], "unknown")
                self.assertEqual(res.observation["auth"], "unknown")

    def test_logged_out_and_expired_login_hold(self):
        def logged_out_runner(argv, env):
            return 0, _status_bytes(logged_in=False)

        res_out, _, _ = self._observe(logged_out_runner)
        self.assertEqual(res_out.observation["capacity"], "unknown")

        def expired_runner(argv, env):
            return 0, _status_bytes(login_expires_at="2026-11-30T03:45:00Z")

        res_exp, _, _ = self._observe(expired_runner)
        self.assertEqual(res_exp.observation["auth"], "unavailable")
        self.assertEqual(res_exp.observation["capacity"], "unknown")

    def test_nonzero_turns_cost_error_rc_or_non_json_hold(self):
        cases = (
            ("rc_nonzero", lambda argv, env: (0, _status_bytes()) if argv[1] == "auth" else (1, _usage_bytes())),
            ("non_json", lambda argv, env: (0, _status_bytes()) if argv[1] == "auth" else (0, b"not json")),
            ("is_error", lambda argv, env: (0, _status_bytes()) if argv[1] == "auth" else (0, _usage_bytes(is_error=True))),
            ("nonzero_turns", lambda argv, env: (0, _status_bytes()) if argv[1] == "auth" else (0, _usage_bytes(num_turns=1))),
            ("nonzero_cost", lambda argv, env: (0, _status_bytes()) if argv[1] == "auth" else (0, _usage_bytes(total_cost_usd=0.01))),
            ("third_party_provider", lambda argv, env: (0, _status_bytes(api_provider="bedrock")) if argv[1] == "auth" else (0, _usage_bytes())),
            ("non_claude_ai", lambda argv, env: (0, _status_bytes(auth_method="apiKey")) if argv[1] == "auth" else (0, _usage_bytes())),
        )
        for name, runner in cases:
            with self.subTest(case=name):
                res, _, _ = self._observe(runner)
                self.assertEqual(res.observation["capacity"], "unknown")

    def test_malformed_missing_duplicate_windows_and_bad_zone_hold(self):
        s_ok = "Current session: 25% used \u00b7 resets Nov 30, 10:40am (Asia/Kolkata)"
        w_ok = "Current week (all models): 69% used \u00b7 resets Dec 3, 10:30am (Asia/Kolkata)"
        bad_results = (
            ("missing_session", w_ok),
            ("missing_weekly", s_ok),
            ("dup_session", f"{s_ok}\n{s_ok}\n{w_ok}"),
            ("dup_weekly", f"{s_ok}\n{w_ok}\n{w_ok}"),
            ("bad_session_shape", f"Current session: 25% left \u00b7 resets Nov 30, 10:40am (Asia/Kolkata)\n{w_ok}"),
            ("bad_weekly_shape", f"{s_ok}\nCurrent week (opus): 10% used \u00b7 resets Dec 3, 10:30am (Asia/Kolkata)"),
            ("unknown_current_line", f"{s_ok}\n{w_ok}\nCurrent month: 5% used \u00b7 resets Dec 3, 10:30am (Asia/Kolkata)"),
            ("pct_over_100", f"Current session: 101% used \u00b7 resets Nov 30, 10:40am (Asia/Kolkata)\n{w_ok}"),
            ("bad_zone", f"Current session: 25% used \u00b7 resets Nov 30, 10:40am (Mars/Olympus)\n{w_ok}"),
        )
        for name, text in bad_results:
            with self.subTest(case=name):
                def runner(argv, env, _text=text):
                    if argv[1] == "auth":
                        return 0, _status_bytes()
                    return 0, _usage_bytes(result_override=_text)

                res, _, _ = self._observe(runner)
                self.assertEqual(res.observation["capacity"], "unknown")

    def test_dec_to_jan_year_rollover_and_beyond_8_days_hold(self):
        dec_now = int(datetime.fromisoformat("2026-12-30T10:00:00+05:30").timestamp())
        expected_jan2 = int(datetime(2027, 1, 2, 10, 30, tzinfo=ZoneInfo("Asia/Kolkata")).timestamp())

        def rollover_runner(argv, env):
            if argv[1] == "auth":
                return 0, _status_bytes(login_expires_at="2027-01-15T00:00:00Z")
            return 0, _usage_bytes(
                session_pct=100,
                session_reset="Dec 30, 2:00pm (Asia/Kolkata)",
                weekly_pct=40,
                weekly_reset="Jan 2, 10:30am (Asia/Kolkata)",
            )

        res, _, _ = self._observe(rollover_runner, now=dec_now)
        self.assertEqual(res.observation["auth"], "valid")
        self.assertEqual(res.observation["capacity"], "exhausted")

        # Now make weekly reset 100% and on Jan 2 to inspect exact resolved reset_at epoch.
        def rollover_weekly_full(argv, env):
            if argv[1] == "auth":
                return 0, _status_bytes(login_expires_at="2027-01-15T00:00:00Z")
            return 0, _usage_bytes(
                session_pct=10,
                session_reset="Dec 30, 2:00pm (Asia/Kolkata)",
                weekly_pct=100,
                weekly_reset="Jan 2, 10:30am (Asia/Kolkata)",
            )

        res_full, _, _ = self._observe(rollover_weekly_full, now=dec_now)
        self.assertEqual(res_full.observation["reset_at"], expected_jan2)

        # Reset beyond 8 days -> hold.
        def beyond_8_days(argv, env):
            if argv[1] == "auth":
                return 0, _status_bytes(login_expires_at="2027-01-30T00:00:00Z")
            return 0, _usage_bytes(
                session_reset="Dec 30, 2:00pm (Asia/Kolkata)",
                weekly_reset="Jan 10, 10:30am (Asia/Kolkata)",
            )

        res_far, _, _ = self._observe(beyond_8_days, now=dec_now)
        self.assertEqual(res_far.observation["capacity"], "unknown")

    def test_percent_100_exhausted_causes_chooser_no_capacity(self):
        expected_reset = int(datetime(2026, 11, 30, 10, 40, tzinfo=ZoneInfo("Asia/Kolkata")).timestamp())

        def runner(argv, env):
            if argv[1] == "auth":
                return 0, _status_bytes()
            return 0, _usage_bytes(session_pct=100)

        res, _, b = self._observe(runner)
        obs = require_activation_evidence(
            res,
            lease_id="lease-claude-1",
            lease_expires_at=NOW + 600,
            now=NOW,
            expected_challenge="chal-claude-1",
        )
        self.assertEqual(obs["auth"], "valid")
        self.assertEqual(obs["capacity"], "exhausted")
        self.assertEqual(obs["reset_at"], expected_reset)

        decision = decide_prelaunch(
            b["binding_id"],
            [b],
            [dict(obs)],
            now_epoch=NOW,
        )
        self.assertEqual(decision.action, "hold")
        self.assertEqual(decision.reason, "no_healthy_alternate")
        self.assertEqual(decision.retry_at, expected_reset)

    def test_relabel_and_replay_hold_via_acquisition_log(self):
        b = _claude_binding()
        log = TrustedAcquisitionLog(clock=lambda: NOW)

        def runner(argv, env):
            if argv[1] == "auth":
                return 0, _status_bytes()
            return 0, _usage_bytes()

        producer = NativeClaudeProducer(
            runner=runner,
            config_dir=CONFIG_DIR,
            acquisition_log=log,
            clock=lambda: NOW,
            executable=EXE,
        )
        # First acquisition under chal-1.
        env1 = producer.acquire(b, activation={"lease_id": "lease-claude-1", "expires_at": NOW + 600, "challenge": "chal-1"})

        # Replay the old envelope under a new challenge "chal-2" -> nonce mismatch -> holds!
        replay_res = observe_native_auth(
            b,
            producer_code=CLAUDE_PRODUCER_CODE,
            trusted_producers={CLAUDE_PRODUCER_CODE: type("Replay", (), {"acquire": lambda _self, _b, activation=None: env1, "acquisition_log": log})()},
            provenance_verifier=_make_verifier({b["account_id"]: EXPECTED_FP}),
            now=NOW,
            lease=_active_lease(b),
            purpose="activation",
            activation_challenge="chal-2",
            requested_group="claude-default",
            requested_plan="subscription",
        )
        self.assertEqual(replay_res.observation["capacity"], "unknown")
        self.assertEqual(replay_res.evidence, "prelaunch")

        # Stripped acquisition_id (wrapper never appends) -> ACQUISITION_UNRECORDED!
        stripped = {
            "identity": dict(env1["identity"]),
            "provenance": {k: v for k, v in env1["provenance"].items() if k != "acquisition_id"},
            "payload": dict(env1["payload"]),
        }
        unrec_res = observe_native_auth(
            b,
            producer_code=CLAUDE_PRODUCER_CODE,
            trusted_producers={CLAUDE_PRODUCER_CODE: type("Unrec", (), {"acquire": lambda _self, _b, activation=None: stripped, "acquisition_log": log})()},
            provenance_verifier=_make_verifier({b["account_id"]: EXPECTED_FP}),
            now=NOW,
            lease=_active_lease(b),
            purpose="activation",
            activation_challenge="chal-1",
            requested_group="claude-default",
            requested_plan="subscription",
        )
        self.assertEqual(unrec_res.hold_reason, ACQUISITION_UNRECORDED)
        self.assertEqual(unrec_res.observation["capacity"], "unknown")

    def test_managed_runner_claude_route_gate_with_and_without_producer(self):
        from pathlib import Path

        def _req(harness: str) -> cr.ManagedReviewRequest:
            return cr.ManagedReviewRequest(
                batch="b-claude-1",
                batch_dir=Path("/var/tmp/example-batch"),
                outbox_sha256="a" * 64,
                snapshot_sha256="b" * 64,
                snapshot=b"Proposal snapshot",
                brief=b"brief",
                route=json.dumps({"harness": harness, "profile": "example"}, sort_keys=True).encode(),
            )

        def _registration(code: str) -> QualifiedProducerRegistration:
            # Instance-bound: the registered producer, its log and the verifier.
            from tools.swarmharness.native_auth_observation import TrustedProducer
            return QualifiedProducerRegistration(
                code, TrustedProducer(lambda b: {}, TrustedAcquisitionLog()),
                register_provenance_verifier(lambda *a, **k: {}))

        req = _req("claude")
        # Without claude producer -> holds activation_route_unqualified before prepare runs.
        prepare_unwired = mock.Mock(side_effect=AssertionError("prepare should not run"))
        runner_unwired = ManagedComposerRunner(
            prepare=prepare_unwired,
            qualified_producers={"codex": _registration("codex_ro")},
        )
        with self.assertRaises(ManagedRunnerHold) as raised:
            runner_unwired(req)
        self.assertEqual(raised.exception.code, "activation_route_unqualified")
        prepare_unwired.assert_not_called()

        # Unknown harness still holds activation_route_unqualified even when claude is wired.
        unknown_req = _req("unknown_cli")
        prepare_wired = mock.Mock(side_effect=RuntimeError("passed_route_gate"))
        runner_wired = ManagedComposerRunner(
            prepare=prepare_wired,
            qualified_producers={"claude": _registration("claude_native")},
        )
        with self.assertRaises(ManagedRunnerHold) as raised_unk:
            runner_wired(unknown_req)
        self.assertEqual(raised_unk.exception.code, "activation_route_unqualified")
        prepare_wired.assert_not_called()

        # Claude route WITH claude_native wired -> proceeds past route gate into prepare.
        with self.assertRaisesRegex(RuntimeError, "passed_route_gate"):
            runner_wired(req)
        prepare_wired.assert_called_once_with(req)

    def test_config_directory_mismatch_and_login_expires_change_hold(self) -> None:
        from tools.swarmharness.native_claude_producer import ClaudeProducerHold

        def _seq_runner(responses):
            it = iter(responses)
            return lambda _argv, _env: next(it)

        binding = _claude_binding()
        bad_cfg_status = json.dumps({
            "loggedIn": True,
            "authMethod": "claude.ai",
            "apiProvider": "firstParty",
            "loginExpiresAt": "2026-12-10T08:57:22.678Z",
            "email": EMAIL,
            "orgId": ORG_ID,
            "planTier": PLAN_TIER,
            "configDirectory": "/var/tmp/other-claude-cfg",
        }).encode("utf-8")

        # Pre-status configDirectory mismatch holds.
        log1 = TrustedAcquisitionLog(clock=lambda: NOW)
        p1 = NativeClaudeProducer(
            runner=_seq_runner([(0, bad_cfg_status), (0, _usage_bytes()), (0, _status_bytes())]),
            config_dir=CONFIG_DIR,
            acquisition_log=log1,
            clock=lambda: NOW,
            executable=EXE,
        )
        with self.assertRaises(ClaudeProducerHold):
            p1.acquire(binding)

        # Post-status configDirectory mismatch holds.
        log2 = TrustedAcquisitionLog(clock=lambda: NOW)
        p2 = NativeClaudeProducer(
            runner=_seq_runner([(0, _status_bytes()), (0, _usage_bytes()), (0, bad_cfg_status)]),
            config_dir=CONFIG_DIR,
            acquisition_log=log2,
            clock=lambda: NOW,
            executable=EXE,
        )
        with self.assertRaises(ClaudeProducerHold):
            p2.acquire(binding)

        # loginExpiresAt changing across bracket holds.
        log3 = TrustedAcquisitionLog(clock=lambda: NOW)
        p3 = NativeClaudeProducer(
            runner=_seq_runner([
                (0, _status_bytes(login_expires_at="2026-12-10T08:57:22.678Z")),
                (0, _usage_bytes()),
                (0, _status_bytes(login_expires_at="2026-12-11T08:57:22.678Z")),
            ]),
            config_dir=CONFIG_DIR,
            acquisition_log=log3,
            clock=lambda: NOW,
            executable=EXE,
        )
        with self.assertRaises(ClaudeProducerHold):
            p3.acquire(binding)

    def test_post_status_fresh_clock_and_valid_until_capped_at_login_expiry(self) -> None:
        def _seq_runner(responses):
            it = iter(responses)
            return lambda _argv, _env: next(it)

        binding = _claude_binding()
        exp_epoch = NOW + 5
        exp_iso = datetime.fromtimestamp(exp_epoch, tz=ZoneInfo("UTC")).strftime("%Y-%m-%dT%H:%M:%SZ")
        status = _status_bytes(login_expires_at=exp_iso)
        usage = _usage_bytes()

        # 5s remaining login validity vs 300s evidence lifetime -> valid_until capped at NOW + 5.
        log = TrustedAcquisitionLog(clock=lambda: NOW)
        producer = NativeClaudeProducer(
            runner=_seq_runner([(0, status), (0, usage), (0, status)]),
            config_dir=CONFIG_DIR,
            acquisition_log=log,
            clock=lambda: NOW,
            executable=EXE,
        )
        ver = _make_verifier({binding["account_id"]: EXPECTED_FP})
        register_provenance_verifier(ver)
        obs = observe_native_auth(
            binding,
            producer_code=CLAUDE_PRODUCER_CODE,
            trusted_producers={CLAUDE_PRODUCER_CODE: producer},
            provenance_verifier=ver,
            now=NOW,
            ttl_s=300,
            lease=_active_lease(binding),
            purpose="activation",
            activation_challenge="chal-exp-cap",
            requested_group="claude-default",
            requested_plan="subscription",
        )
        self.assertEqual(obs.evidence, "lease_bound")
        self.assertEqual(obs.observation["valid_until"], exp_epoch)

        # Post-status check uses a fresh clock sample AFTER post-status call: if login expires
        # by post_now, the result must be unavailable (not valid).
        clocks = iter([NOW, NOW + 1, NOW + 6])
        log2 = TrustedAcquisitionLog(clock=lambda: NOW + 1)
        producer2 = NativeClaudeProducer(
            runner=_seq_runner([(0, status), (0, usage), (0, status)]),
            config_dir=CONFIG_DIR,
            acquisition_log=log2,
            clock=lambda: next(clocks),
            executable=EXE,
        )
        env2 = producer2.acquire(binding)
        self.assertEqual((env2["payload"]["ok"], env2["payload"]["auth"]), (False, "unavailable"))

    def test_dst_gap_rejected_and_fold_selects_earliest_future(self) -> None:
        from tools.swarmharness.native_claude_producer import parse_claude_usage_windows

        # Spring-forward gap in America/New_York: 2026-03-08 02:30 does not exist.
        ny_before_gap = int(datetime.fromisoformat("2026-03-08T01:30:00-05:00").timestamp())
        gap_text = (
            "Current session: 10% used \u00b7 resets Mar 8, 2:30am (America/New_York)\n"
            "Current week (all models): 20% used \u00b7 resets Mar 10, 10:00am (America/New_York)\n"
        )
        self.assertIsNone(parse_claude_usage_windows(gap_text, ny_before_gap))

        # Fall-back fold in America/New_York: 2026-11-01 01:30 occurs twice (EDT fold=0, EST fold=1).
        fold_text = (
            "Current session: 15% used \u00b7 resets Nov 1, 1:30am (America/New_York)\n"
            "Current week (all models): 30% used \u00b7 resets Nov 3, 10:00am (America/New_York)\n"
        )
        before_fold0 = int(datetime.fromisoformat("2026-11-01T01:00:00-04:00").timestamp())
        between_folds = int(datetime.fromisoformat("2026-11-01T01:45:00-04:00").timestamp())
        expected_fold0 = int(datetime(2026, 11, 1, 1, 30, fold=0, tzinfo=ZoneInfo("America/New_York")).timestamp())
        expected_fold1 = int(datetime(2026, 11, 1, 1, 30, fold=1, tzinfo=ZoneInfo("America/New_York")).timestamp())

        w0 = parse_claude_usage_windows(fold_text, before_fold0)
        self.assertIsNotNone(w0)
        self.assertEqual(w0["five_hour"]["reset_at"], expected_fold0)

        w1 = parse_claude_usage_windows(fold_text, between_folds)
        self.assertIsNotNone(w1)
        self.assertEqual(w1["five_hour"]["reset_at"], expected_fold1)

        # Measured Asia/Kolkata case still resolves accurately.
        kol_text = (
            "Current session: 25% used \u00b7 resets Nov 30, 10:40am (Asia/Kolkata)\n"
            "Current week (all models): 69% used \u00b7 resets Dec 3, 10:30am (Asia/Kolkata)\n"
        )
        w_kol = parse_claude_usage_windows(kol_text, NOW)
        self.assertIsNotNone(w_kol)
        self.assertEqual(
            w_kol["five_hour"]["reset_at"],
            int(datetime(2026, 11, 30, 10, 40, tzinfo=ZoneInfo("Asia/Kolkata")).timestamp()),
        )

    def test_whitespace_prefixed_and_malformed_quota_lines_rejected_with_footer_allowed(self) -> None:
        from tools.swarmharness.native_claude_producer import parse_claude_usage_windows

        # An informational footer after the two quota lines is allowed. The full
        # measured footer shape is covered by MEASURED_USAGE_TEXT below.
        sample_now = int(datetime(2026, 11, 30, 0, 30, tzinfo=ZoneInfo("Asia/Kolkata")).timestamp())
        self.assertIsNotNone(parse_claude_usage_windows(MEASURED_USAGE_TEXT, sample_now))

        # Whitespace-prefixed duplicate/contradictory quota lines must be rejected.
        ws_dup = (
            "Current session: 25% used \u00b7 resets Nov 30, 10:40am (Asia/Kolkata)\n"
            "  Current session: 100% used \u00b7 resets Nov 30, 10:40am (Asia/Kolkata)\n"
            "Current week (all models): 69% used \u00b7 resets Dec 3, 10:30am (Asia/Kolkata)\n"
        )
        self.assertIsNone(parse_claude_usage_windows(ws_dup, NOW))

        ws_malformed = (
            "  Current session: bad\n"
            "Current session: 25% used \u00b7 resets Nov 30, 10:40am (Asia/Kolkata)\n"
            "Current week (all models): 69% used \u00b7 resets Dec 3, 10:30am (Asia/Kolkata)\n"
        )
        self.assertIsNone(parse_claude_usage_windows(ws_malformed, NOW))

    def test_measured_footer_fixture_parses_and_every_footer_line_is_allowed(self) -> None:
        from tools.swarmharness.native_claude_producer import (
            _parse_usage_response,
            parse_claude_usage_windows,
        )

        now = int(datetime(2026, 11, 30, 0, 30, tzinfo=ZoneInfo("Asia/Kolkata")).timestamp())
        windows = parse_claude_usage_windows(MEASURED_USAGE_TEXT, now)
        self.assertIsNotNone(windows)
        self.assertEqual(windows["five_hour"]["used_percent"], 25)
        self.assertEqual(windows["weekly"]["used_percent"], 69)
        self.assertEqual(
            windows["five_hour"]["reset_at"],
            int(datetime(2026, 11, 30, 10, 40, tzinfo=ZoneInfo("Asia/Kolkata")).timestamp()))
        self.assertEqual(
            windows["weekly"]["reset_at"],
            int(datetime(2026, 12, 3, 10, 30, tzinfo=ZoneInfo("Asia/Kolkata")).timestamp()))

        # The fixture reaches the parser the way the CLI delivers it: inside the result JSON.
        body = json.dumps({"type": "result", "is_error": False, "num_turns": 0,
                           "total_cost_usd": 0, "result": MEASURED_USAGE_TEXT}).encode()
        self.assertEqual(_parse_usage_response(0, body, now), windows)

        # Every non-quota line of the measured footer is allowed on its own beside the
        # two quota lines: the header and summary lines, the "Last ..." blocks, the
        # indented percentage lines and the "Top skills" lines.
        lines = MEASURED_USAGE_TEXT.splitlines()
        quota = [line for line in lines if line.startswith(("Current session:", "Current week"))]
        self.assertEqual(len(quota), 2)
        structured = [line for line in lines
                      if line.strip() and line not in quota]
        self.assertEqual(len(structured), 17)
        for line in structured:
            with self.subTest(footer_line=line):
                self.assertEqual(
                    parse_claude_usage_windows("\n".join(quota + [line]) + "\n", now), windows)
        # A footer cannot smuggle a second quota line: a contradictory one rejects the lot.
        self.assertIsNone(parse_claude_usage_windows(
            MEASURED_USAGE_TEXT + "Current session: 99% used \u00b7 resets Nov 30, 10:40am (Asia/Kolkata)\n", now))

    def test_current_cli_progress_note_and_on_the_hour_reset_parse(self) -> None:
        # Shape of a later CLI release (invented values): a progress note sits between
        # the percentage and the reset, and an on-the-hour reset has no minutes.
        from tools.swarmharness.native_claude_producer import parse_claude_usage_windows

        utc = ZoneInfo("UTC")
        now = int(datetime(2026, 11, 30, 0, 30, tzinfo=utc).timestamp())
        session = "Current session: 37% used \u00b7 2h 5m of 5h \u00b7 resets Nov 30, 9am (UTC)"
        weekly = "Current week (all models): 61% used \u00b7 day 2 of 7 \u00b7 resets Dec 3, 6:15pm (UTC)"
        text = ("You are currently using your subscription to power your Claude Code usage\n\n"
                + session + "\n" + weekly + "\n")
        windows = parse_claude_usage_windows(text, now)
        self.assertIsNotNone(windows)
        self.assertEqual(windows["five_hour"]["used_percent"], 37)
        self.assertEqual(windows["weekly"]["used_percent"], 61)
        self.assertEqual(windows["five_hour"]["reset_at"],
                         int(datetime(2026, 11, 30, 9, 0, tzinfo=utc).timestamp()))
        self.assertEqual(windows["weekly"]["reset_at"],
                         int(datetime(2026, 12, 3, 18, 15, tzinfo=utc).timestamp()))
        # the note cannot smuggle a second figure or reset
        for bad in ("Current session: 37% used \u00b7 9% used of 5h \u00b7 resets Nov 30, 9am (UTC)",
                    "Current session: 37% used \u00b7 2h 5m of 5h \u00b7 resets Nov 30, 9am \u00b7 resets Nov 30, 10am (UTC)",
                    "Current session: 37% used \u00b7 resets Nov 30, 9:7am (UTC)"):
            with self.subTest(line=bad):
                self.assertIsNone(parse_claude_usage_windows(bad + "\n" + weekly + "\n", now))

    def test_an_unopened_window_at_zero_percent_has_no_reset_and_parses(self) -> None:
        # Invented values: an idle account's session window has not started, so the CLI
        # prints the percentage with no reset at all.
        from tools.swarmharness.native_claude_producer import parse_claude_usage_windows

        utc = ZoneInfo("UTC")
        now = int(datetime(2026, 11, 30, 0, 30, tzinfo=utc).timestamp())
        weekly = "Current week (all models): 61% used \u00b7 day 2 of 7 \u00b7 resets Dec 3, 6:15pm (UTC)"
        windows = parse_claude_usage_windows("Current session: 0% used\n" + weekly + "\n", now)
        self.assertIsNotNone(windows)
        self.assertEqual(windows["five_hour"],
                         {"used_percent": 0, "remaining_fraction": 1.0, "reset_at": now + 5 * 3600})
        self.assertEqual(windows["weekly"]["used_percent"], 61)
        # only an unopened window may omit its reset; a duplicate still rejects
        for bad in ("Current session: 12% used\n" + weekly,
                    "Current session: 0% used\nCurrent session: 0% used\n" + weekly):
            with self.subTest(text=bad):
                self.assertIsNone(parse_claude_usage_windows(bad + "\n", now))

    def test_duplicate_json_keys_rejected_in_status_and_usage(self) -> None:
        from tools.swarmharness.native_claude_producer import ClaudeProducerHold

        def _seq_runner(responses):
            it = iter(responses)
            return lambda _argv, _env: next(it)

        binding = _claude_binding()
        dup_status = (
            b'{"loggedIn":true,"authMethod":"claude.ai","apiProvider":"firstParty",'
            b'"loginExpiresAt":"2026-12-10T08:57:22.678Z","email":"other@example.test",'
            b'"email":"' + EMAIL.encode("utf-8") + b'","orgId":"' + ORG_ID.encode("utf-8") + b'",'
            b'"planTier":"' + PLAN_TIER.encode("utf-8") + b'",'
            b'"configDirectory":"' + CONFIG_DIR.encode("utf-8") + b'"}'
        )
        log1 = TrustedAcquisitionLog(clock=lambda: NOW)
        p1 = NativeClaudeProducer(
            runner=_seq_runner([(0, dup_status), (0, _usage_bytes()), (0, _status_bytes())]),
            config_dir=CONFIG_DIR,
            acquisition_log=log1,
            clock=lambda: NOW,
            executable=EXE,
        )
        with self.assertRaises(ClaudeProducerHold):
            p1.acquire(binding)

        dup_usage = (
            b'{"type":"result","is_error":false,"num_turns":0,"total_cost_usd":0,'
            b'"total_cost_usd":5,"result":"Current session: 25% used \xc2\xb7 resets Nov 30, 10:40am (Asia/Kolkata)\\n'
            b'Current week (all models): 69% used \xc2\xb7 resets Dec 3, 10:30am (Asia/Kolkata)\\n"}'
        )
        log2 = TrustedAcquisitionLog(clock=lambda: NOW)
        p2 = NativeClaudeProducer(
            runner=_seq_runner([(0, _status_bytes()), (0, dup_usage), (0, _status_bytes())]),
            config_dir=CONFIG_DIR,
            acquisition_log=log2,
            clock=lambda: NOW,
            executable=EXE,
        )
        env2 = p2.acquire(binding)
        self.assertEqual((env2["payload"]["ok"], env2["payload"]["auth"]), (False, "unknown"))

    def test_runner_failures_sanitized_across_all_three_calls(self) -> None:
        from tools.swarmharness.native_claude_producer import ClaudeProducerHold

        binding = _claude_binding()

        def _make_stage_runner(fail_stage: int, exc_factory):
            calls = 0

            def _runner(_argv, _env):
                nonlocal calls
                calls += 1
                if calls == fail_stage:
                    raise exc_factory()
                if calls in (1, 3):
                    return 0, _status_bytes()
                return 0, _usage_bytes()

            return _runner

        for stage in (1, 2, 3):
            # SystemExit carrying captured CLI output -> bounded SystemExit(1), no secret, no context.
            log = TrustedAcquisitionLog(clock=lambda: NOW)
            p = NativeClaudeProducer(
                runner=_make_stage_runner(stage, lambda: SystemExit("SECRET_CLI_OUTPUT worker1@example.test")),
                config_dir=CONFIG_DIR,
                acquisition_log=log,
                clock=lambda: NOW,
                executable=EXE,
            )
            with self.assertRaises(SystemExit) as se_ctx:
                p.acquire(binding)
            self.assertEqual(se_ctx.exception.code, 1)
            self.assertNotIn("SECRET_CLI_OUTPUT", repr(se_ctx.exception.args))
            self.assertIsNone(se_ctx.exception.__context__)

            # Integer exit codes in 0..255 preserved; out-of-range mapped to 1.
            p_42 = NativeClaudeProducer(
                runner=_make_stage_runner(stage, lambda: SystemExit(42)),
                config_dir=CONFIG_DIR,
                acquisition_log=TrustedAcquisitionLog(clock=lambda: NOW),
                clock=lambda: NOW,
                executable=EXE,
            )
            with self.assertRaises(SystemExit) as se42:
                p_42.acquire(binding)
            self.assertEqual(se42.exception.code, 42)

            p_300 = NativeClaudeProducer(
                runner=_make_stage_runner(stage, lambda: SystemExit(300)),
                config_dir=CONFIG_DIR,
                acquisition_log=TrustedAcquisitionLog(clock=lambda: NOW),
                clock=lambda: NOW,
                executable=EXE,
            )
            with self.assertRaises(SystemExit) as se300:
                p_300.acquire(binding)
            self.assertEqual(se300.exception.code, 1)

            # KeyboardInterrupt -> fresh KeyboardInterrupt with no args or context.
            p_ki = NativeClaudeProducer(
                runner=_make_stage_runner(stage, lambda: KeyboardInterrupt("SECRET_KI")),
                config_dir=CONFIG_DIR,
                acquisition_log=TrustedAcquisitionLog(clock=lambda: NOW),
                clock=lambda: NOW,
                executable=EXE,
            )
            with self.assertRaises(KeyboardInterrupt) as ki_ctx:
                p_ki.acquire(binding)
            self.assertEqual(ki_ctx.exception.args, ())
            self.assertIsNone(ki_ctx.exception.__context__)

            # Other BaseException / Exception -> ClaudeProducerHold with fixed code, no secret.
            p_rt = NativeClaudeProducer(
                runner=_make_stage_runner(stage, lambda: RuntimeError("SECRET_RUNTIME_ERR")),
                config_dir=CONFIG_DIR,
                acquisition_log=TrustedAcquisitionLog(clock=lambda: NOW),
                clock=lambda: NOW,
                executable=EXE,
            )
            with self.assertRaises(ClaudeProducerHold) as rt_ctx:
                p_rt.acquire(binding)
            self.assertNotIn("SECRET_RUNTIME_ERR", str(rt_ctx.exception))
            self.assertIsNone(rt_ctx.exception.__context__)

    def test_credential_stability_across_bracket(self):
        self.assertIn(".credentials.json", CLAUDE_CREDENTIAL_FILENAMES)
        binding = _claude_binding()

        def _status_for_dir(cfg_dir: str) -> bytes:
            return json.dumps({
                "loggedIn": True,
                "authMethod": "claude.ai",
                "apiProvider": "firstParty",
                "loginExpiresAt": "2026-12-10T08:57:22.678Z",
                "email": EMAIL,
                "orgId": ORG_ID,
                "orgName": "Example Org",
                "subscriptionType": PLAN_TIER,
                "planTier": PLAN_TIER,
                "configDirectory": cfg_dir,
            }).encode("utf-8")

        with tempfile.TemporaryDirectory() as td:
            cfg_path = Path(td) / "claude-cfg"
            cfg_path.mkdir(mode=0o700)
            cred_file = cfg_path / ".credentials.json"
            cred_file.write_text('{"token":"acct-1"}', encoding="utf-8")

            # 1. Switch-and-restore simulation: mutate file during /usage with same byte length.
            def runner_mutate(argv, env):
                if argv == [EXE, "auth", "status"]:
                    return 0, _status_for_dir(str(cfg_path))
                cred_file.write_text('{"token":"acct-2"}', encoding="utf-8")
                cred_file.write_text('{"token":"acct-1"}', encoding="utf-8")
                return 0, _usage_bytes()

            p_mut = NativeClaudeProducer(
                runner=runner_mutate,
                config_dir=str(cfg_path),
                acquisition_log=TrustedAcquisitionLog(clock=lambda: NOW),
                clock=lambda: NOW,
                executable=EXE,
            )
            with self.assertRaisesRegex(ClaudeProducerHold, "credential_changed_during_bracket"):
                p_mut.acquire(binding)

            # 2. Added credential file during /usage holds.
            cred_file.unlink()

            def runner_add(argv, env):
                if argv == [EXE, "auth", "status"]:
                    return 0, _status_for_dir(str(cfg_path))
                cred_file.write_text('{"token":"added"}', encoding="utf-8")
                return 0, _usage_bytes()

            p_add = NativeClaudeProducer(
                runner=runner_add,
                config_dir=str(cfg_path),
                acquisition_log=TrustedAcquisitionLog(clock=lambda: NOW),
                clock=lambda: NOW,
                executable=EXE,
            )
            with self.assertRaisesRegex(ClaudeProducerHold, "credential_changed_during_bracket"):
                p_add.acquire(binding)

            # 3. Removed credential file during /usage holds.
            def runner_remove(argv, env):
                if argv == [EXE, "auth", "status"]:
                    return 0, _status_for_dir(str(cfg_path))
                cred_file.unlink()
                return 0, _usage_bytes()

            p_rem = NativeClaudeProducer(
                runner=runner_remove,
                config_dir=str(cfg_path),
                acquisition_log=TrustedAcquisitionLog(clock=lambda: NOW),
                clock=lambda: NOW,
                executable=EXE,
            )
            with self.assertRaisesRegex(ClaudeProducerHold, "credential_changed_during_bracket"):
                p_rem.acquire(binding)

            # 4. Symlink credential file holds.
            target_file = Path(td) / "real-creds.json"
            target_file.write_text('{"token":"sym"}', encoding="utf-8")
            cred_file.symlink_to(target_file)
            p_sym = NativeClaudeProducer(
                runner=lambda argv, env: (0, _status_for_dir(str(cfg_path))) if argv[1] == "auth" else (0, _usage_bytes()),
                config_dir=str(cfg_path),
                acquisition_log=TrustedAcquisitionLog(clock=lambda: NOW),
                clock=lambda: NOW,
                executable=EXE,
            )
            with self.assertRaises(ClaudeProducerHold):
                p_sym.acquire(binding)
            cred_file.unlink()

            # 5. Unreadable regular credential file (contents never read) with clean dir succeeds;
            # writing an unrelated file in the same config dir does NOT hold (the CLI does it on every run).
            cred_file.write_text('{"token":"unreadable"}', encoding="utf-8")
            os.chmod(cred_file, 0o000)
            self.addCleanup(lambda: os.chmod(cred_file, 0o600) if cred_file.exists() else None)

            p_ok = NativeClaudeProducer(
                runner=lambda argv, env: (0, _status_for_dir(str(cfg_path))) if argv[1] == "auth" else (0, _usage_bytes()),
                config_dir=str(cfg_path),
                acquisition_log=TrustedAcquisitionLog(clock=lambda: NOW),
                clock=lambda: NOW,
                executable=EXE,
            )
            env_out = p_ok.acquire(binding)
            self.assertTrue(env_out["payload"]["ok"])

            def runner_unrelated(argv, env):
                if argv == [EXE, "auth", "status"]:
                    return 0, _status_for_dir(str(cfg_path))
                (cfg_path / "debug.log").write_text("unrelated\n", encoding="utf-8")
                return 0, _usage_bytes()

            p_unrelated = NativeClaudeProducer(
                runner=runner_unrelated,
                config_dir=str(cfg_path),
                acquisition_log=TrustedAcquisitionLog(clock=lambda: NOW),
                clock=lambda: NOW,
                executable=EXE,
            )
            # the real CLI rewrites its own state file beside the credentials on every
            # run; that moves the directory's timestamps and must not hold the bracket
            self.assertTrue(p_unrelated.acquire(binding)["payload"]["ok"])

            # 6. (A credential file added and removed inside one bracket is same-UID
            # tampering, out of scope (C12): the directory timestamps are not compared.)
            os.chmod(cred_file, 0o600)
            cred_file.unlink()

            # 7. Non-directory and symlinked config_dir hold.
            file_cfg = Path(td) / "not-a-dir"
            file_cfg.write_text("plain file", encoding="utf-8")
            p_file_cfg = NativeClaudeProducer(
                runner=lambda argv, env: (0, _status_for_dir(str(file_cfg))) if argv[1] == "auth" else (0, _usage_bytes()),
                config_dir=str(file_cfg),
                acquisition_log=TrustedAcquisitionLog(clock=lambda: NOW),
                clock=lambda: NOW,
                executable=EXE,
            )
            with self.assertRaisesRegex(ClaudeProducerHold, "credential_config_dir_not_dir"):
                p_file_cfg.acquire(binding)

            sym_cfg = Path(td) / "sym-cfg"
            sym_cfg.symlink_to(cfg_path)
            p_sym_cfg = NativeClaudeProducer(
                runner=lambda argv, env: (0, _status_for_dir(str(sym_cfg))) if argv[1] == "auth" else (0, _usage_bytes()),
                config_dir=str(sym_cfg),
                acquisition_log=TrustedAcquisitionLog(clock=lambda: NOW),
                clock=lambda: NOW,
                executable=EXE,
            )
            with self.assertRaisesRegex(ClaudeProducerHold, "credential_symlink_not_allowed"):
                p_sym_cfg.acquire(binding)

    def test_claude_registers_through_the_single_instance_registry_and_binds_the_runner(self) -> None:
        from tools.swarmharness.composer_managed_runner import QualifiedProducerRegistration
        from tools.swarmharness.native_auth_observation import (
            producer_instance_digest,
            registered_instance_is,
        )

        b = _claude_binding()
        log = TrustedAcquisitionLog(clock=lambda: NOW)
        producer = NativeClaudeProducer(
            runner=lambda argv, env: (0, _status_bytes()) if argv[1] == "auth" else (0, _usage_bytes()),
            config_dir=CONFIG_DIR, acquisition_log=log, clock=lambda: NOW,
            executable=EXE,
        )
        self.assertTrue(registered_instance_is(producer.instance_id, producer))
        verifier = register_provenance_verifier(_make_verifier({b["account_id"]: EXPECTED_FP}))

        # Labels and unregistered verifiers are refused; the registered objects qualify.
        with self.assertRaises(ValueError):
            QualifiedProducerRegistration(CLAUDE_PRODUCER_CODE, "claude-log", "claude-verifier")
        with self.assertRaises(ValueError):
            QualifiedProducerRegistration(
                CLAUDE_PRODUCER_CODE, producer, _make_verifier({b["account_id"]: EXPECTED_FP}))
        reg = QualifiedProducerRegistration(CLAUDE_PRODUCER_CODE, producer, verifier)
        digest = producer_instance_digest(
            CLAUDE_PRODUCER_CODE, producer.instance_id, log.instance_id, verifier.instance_id)
        self.assertEqual(reg.instance_id, digest)

        # The evidence the producer yields for activation carries exactly that digest.
        res = observe_native_auth(
            b, producer_code=CLAUDE_PRODUCER_CODE, trusted_producers={CLAUDE_PRODUCER_CODE: producer},
            provenance_verifier=verifier, now=NOW, lease=_active_lease(b), purpose="activation",
            activation_challenge="chal-claude-reg", requested_group="claude-default",
            requested_plan="subscription",
        )
        self.assertEqual(res.evidence, "lease_bound")
        self.assertEqual(res.producer_instance_id, reg.instance_id)

        # A second Claude producer object over the same log is a different instance.
        other = NativeClaudeProducer(
            runner=lambda argv, env: (0, _status_bytes()) if argv[1] == "auth" else (0, _usage_bytes()),
            config_dir=CONFIG_DIR, acquisition_log=log, clock=lambda: NOW,
            executable=EXE,
        )
        self.assertNotEqual(QualifiedProducerRegistration(CLAUDE_PRODUCER_CODE, other, verifier).instance_id,
                            reg.instance_id)



def setUpModule():
    from tools.swarmharness.test_scheduler_fixture import SchedulerFixture
    global _scheduler_fixture
    _scheduler_fixture = SchedulerFixture()


def tearDownModule():
    _scheduler_fixture.close()

if __name__ == "__main__":
    unittest.main()
