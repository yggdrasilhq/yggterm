#!/usr/bin/env python3
"""`ygg auth status`, against stand-in `claude`, `codex` and `ssh` programs in
throwaway homes. No real CLI is run and nothing leaves this machine. Every
name here is invented."""
from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import v1_fixtures as fx  # noqa: E402
import ygg_auth_status  # noqa: E402

CANARY = "canary-secret-value"
LOGGED_IN = {"loggedIn": True, "authMethod": "claude.ai", "apiProvider": "firstParty",
             "email": "sam@example.org", "subscriptionType": "pro", "loginExpiresAt": "2099-01-01T00:00:00.000Z"}

FAKE_CLAUDE = r'''#!/usr/bin/env python3
import json, os, sys, time
from pathlib import Path
home = Path(os.environ["HOME"])
state = json.loads((home / "fake-claude.json").read_text())
with open(home / "claude.log", "a") as fh:
    fh.write(json.dumps({"argv": sys.argv[1:], "env": sorted(os.environ)}) + "\n")
if sys.argv[1:3] == ["auth", "status"]:
    sys.stdout.write(state["status"] if isinstance(state["status"], str) else json.dumps(state["status"]))
    sys.exit(0)
if state.get("renew") is not None:
    path = home / ".claude.json"
    doc = json.loads(path.read_text()) if path.exists() else {"oauthAccount": {"accountUuid": "uuid-1"}}
    doc["cachedUsageUtilization"] = {"fetchedAtMs": int(time.time() * 1000), "accountUuid": "uuid-1",
                                     "utilization": state["renew"]}
    path.write_text(json.dumps(doc))
answer = state.get("usage") or {"is_error": False, "result": "Current session: 1% used\\nCurrent week (all models): 2% used"}
print(json.dumps({"type": "result", "num_turns": 0, **answer}))
'''

FAKE_CODEX = r'''#!/usr/bin/env python3
import json, os, sys, time
from pathlib import Path
home = Path(os.environ["HOME"])
store = Path(os.environ.get("CODEX_HOME") or home)
state = json.loads((store / "fake-codex.json").read_text())
assert sys.argv[1:] == ["app-server"]
for line in sys.stdin:
    msg = json.loads(line)
    with open(home / "codex.log", "a") as fh:
        fh.write(line)
    if state.get("hang"):
        time.sleep(60)
    if msg.get("method") == "account/read":
        print(json.dumps({"method": "example/notification", "params": {}}))
        print(json.dumps({"id": msg["id"], "result": state["account"]}), flush=True)
    elif msg.get("method") == "account/rateLimits/read":
        print(json.dumps({"id": msg["id"], **state["limits"]}), flush=True)
'''


def usage(five=40, weekly=70, five_reset=3600, week_reset=86400):
    return {"five_hour": {"utilization": five, "resets_at": fx.iso(five_reset)},
            "seven_day": {"utilization": weekly, "resets_at": fx.iso(week_reset)}}


def claude_state(home: Path, age: float = 0, utilization=None, owner="uuid-1", cached_for="uuid-1"):
    (home / ".claude.json").write_text(json.dumps({
        "oauthAccount": {"accountUuid": owner},
        "cachedUsageUtilization": {"fetchedAtMs": int((time.time() - age) * 1000), "accountUuid": cached_for,
                                   "utilization": utilization or usage()}}))


def codex_signed_in(**limits):
    return {"account": {"account": {"type": "chatgpt", "email": "sam@example.org", "planType": "plus"},
                        "requiresOpenaiAuth": True},
            "limits": limits or {"result": {"rateLimits": {
                "primary": {"usedPercent": 12, "windowDurationMins": 300, "resetsAt": int(time.time()) + 600},
                "secondary": {"usedPercent": 34, "windowDurationMins": 10080, "resetsAt": None}}}}}


def install(bin_dir: Path, home: Path, status=None, renew=None, codex=None, answer=None):
    for name, text in (("claude", FAKE_CLAUDE), ("codex", FAKE_CODEX)):
        (bin_dir / name).write_text(text)
        (bin_dir / name).chmod(0o755)
    (home / "fake-claude.json").write_text(json.dumps({"status": status or LOGGED_IN, "renew": renew,
                                                     "usage": answer}))
    (home / "fake-codex.json").write_text(json.dumps(codex or codex_signed_in()))


class AuthBase(fx.V1Base):
    def setUp(self):
        super().setUp()
        for k in ("CLAUDE_CONFIG_DIR", "CODEX_HOME"):
            os.environ.pop(k, None)
        install(self.bin, self.home)

    def run_json(self, *args, rc=0, env=None):
        r = self.ygg("auth", "status", "--json", *args, env=env)
        self.assertEqual(r.returncode, rc, r.stdout + r.stderr)
        self.assertNotIn(CANARY, r.stdout + r.stderr)
        return json.loads(r.stdout)

    def row(self, harness, *args, **kw):
        env = self.run_json("--local", "--harness", harness, *args, **kw)
        self.assertEqual([a["harness"] for a in env["data"]["accounts"]], [harness])
        return env["data"]["accounts"][0]

    def claude_runs(self, home=None):
        log = (home or self.home) / "claude.log"
        return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []

    def usage_runs(self):
        return [c for c in self.claude_runs() if c["argv"][:1] == ["-p"]]


class ClaudeTests(AuthBase):
    def test_a_recent_reading_is_served_without_asking_again(self):
        claude_state(self.home, age=60)
        row = self.row("claude-code")
        self.assertEqual((row["auth_health"], row["account"], row["plan"]), ("ok", "sam_example.org", "pro"))
        q = row["quota"]
        self.assertEqual((q["state"], q["reason"]), ("measured", "ok"))
        self.assertEqual([(w["window"], w["used_pct"]) for w in q["windows"]], [("5h", 40), ("weekly", 70)])
        self.assertEqual(self.usage_runs(), [])

    def test_an_old_reading_is_renewed_by_the_cli_without_hooks_or_a_saved_session(self):
        claude_state(self.home, age=5000)
        install(self.bin, self.home, renew=usage(five=5, weekly=6))
        q = self.row("claude-code")["quota"]
        self.assertEqual((q["state"], [w["used_pct"] for w in q["windows"]]), ("measured", [5, 6]))
        [run] = self.usage_runs()
        self.assertIn("--safe-mode", run["argv"])
        self.assertIn("--no-session-persistence", run["argv"])

    def test_the_figure_shown_is_the_one_the_cli_displays(self):
        reading = usage()
        reading["five_hour"].update(utilization=42, utilization_precise=41.2)
        claude_state(self.home, utilization=reading)
        self.assertEqual(self.row("claude-code")["quota"]["windows"][0]["used_pct"], 42)

    def test_refresh_asks_even_when_the_reading_is_recent(self):
        claude_state(self.home, age=1)
        self.row("claude-code", "--refresh")
        self.assertEqual(len(self.usage_runs()), 1)

    def test_a_reading_the_cli_did_not_renew_is_stale_and_drops_rolled_over_windows(self):
        claude_state(self.home, age=7200, utilization=usage(five_reset=-60))
        q = self.row("claude-code")["quota"]
        self.assertEqual((q["state"], q["reason"]), ("stale", "observation_stale"))
        self.assertEqual([w["window"] for w in q["windows"]], ["weekly"])
        self.assertLess(fx.ygg_v1.parse_iso_utc(q["as_of"]), time.time() - 7000)

    def test_a_sign_in_the_usage_probe_cannot_confirm_is_not_called_ok(self):
        no_figures = {"is_error": False, "result": "What's contributing to your usage?"}
        for answer, health, reason in (
                (no_figures, "unknown", "probe_failed"),
                ({"is_error": True, "result": "network unreachable " + CANARY}, "unknown", "probe_failed"),
                ({"is_error": True, "result": "API Error: 401. Please run /login " + CANARY},
                 "reauthorization_required", "provider_rejected")):
            with self.subTest(result=answer["result"]):
                claude_state(self.home, age=5000)
                install(self.bin, self.home, answer=answer)
                row = self.row("claude-code")
                self.assertEqual((row["auth_health"], row["health_reason"]), (health, reason))
                self.assertNotEqual(row["quota"]["state"], "measured")

    def test_the_hosts_own_store_is_read_whatever_the_session_points_at(self):
        claude_state(self.home)
        other = self.base / "session-config"
        other.mkdir()
        claude_state(other, utilization=usage(five=99, weekly=99))
        row = self.row("claude-code", env={"CLAUDE_CONFIG_DIR": str(other)})
        self.assertEqual([w["used_pct"] for w in row["quota"]["windows"]], [40, 70])
        self.assertNotIn("CLAUDE_CONFIG_DIR", self.claude_runs()[0]["env"])

    def test_another_accounts_reading_is_never_shown(self):
        claude_state(self.home, owner="uuid-2")
        q = self.row("claude-code")["quota"]
        self.assertEqual((q["state"], q["reason"], q["windows"]), ("unknown", "identity_fingerprint_changed", []))

    def test_no_reading_at_all_is_unknown(self):
        q = self.row("claude-code")["quota"]
        self.assertEqual((q["state"], q["reason"]), ("unknown", "no_admitted_native_observation"))

    def test_sign_in_states(self):
        claude_state(self.home)
        for status, health, reason in (
                ({"loggedIn": False, "authMethod": "none"}, "reauthorization_required", "not_signed_in"),
                (dict(LOGGED_IN, loginExpiresAt="2000-01-01T00:00:00Z"), "expired", "login_expired"),
                ("not json " + CANARY, "unknown", "probe_failed"),
                (dict(LOGGED_IN, authMethod="api_key"), "unknown", "unverified")):
            with self.subTest(reason=reason, health=health):
                install(self.bin, self.home, status=status)
                row = self.row("claude-code")
                self.assertEqual((row["auth_health"], row["health_reason"]), (health, reason))
                self.assertEqual(row["quota"]["state"], "unknown")
        self.assertEqual(self.usage_runs(), [])

    def test_the_cli_is_asked_without_keys_or_a_surrounding_sessions_variables(self):
        claude_state(self.home)
        self.row("claude-code", env={"ANTHROPIC_API_KEY": CANARY, "CLAUDECODE": "1",
                                     "CLAUDE_CODE_ENTRYPOINT": "cli", "EXAMPLE_TOKEN": CANARY})
        seen = set(self.claude_runs()[0]["env"])
        self.assertFalse(seen & {"ANTHROPIC_API_KEY", "CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT", "EXAMPLE_TOKEN"})


class CodexTests(AuthBase):
    def test_a_signed_in_account_reports_both_windows(self):
        row = self.row("codex")
        self.assertEqual((row["auth_health"], row["account"], row["plan"]), ("ok", "sam_example.org", "plus"))
        self.assertEqual([(w["window"], w["used_pct"]) for w in row["quota"]["windows"]],
                         [("5h", 12), ("weekly", 34)])
        read = [json.loads(x) for x in (self.home / "codex.log").read_text().splitlines()]
        [account] = [m for m in read if m.get("method") == "account/read"]
        self.assertEqual(account["params"], {"refreshToken": False})

    def test_the_hosts_own_store_is_read_whatever_the_session_points_at(self):
        (self.home / "fake-codex.json").write_text(json.dumps(codex_signed_in()))
        proxy = self.base / "proxy-store"
        proxy.mkdir()
        other = codex_signed_in()
        other["account"]["account"]["email"] = "proxy@example.org"
        (proxy / "fake-codex.json").write_text(json.dumps(other))
        self.assertEqual(self.row("codex", env={"CODEX_HOME": str(proxy)})["account"], "sam_example.org")

    def test_a_stored_key_is_not_called_ok(self):
        install(self.bin, self.home, codex={"account": {"account": {"type": "apiKey"}, "requiresOpenaiAuth": True},
                                            "limits": {"result": {}}})
        row = self.row("codex")
        self.assertEqual((row["auth_health"], row["health_reason"]), ("unknown", "unverified"))

    def test_a_window_of_another_length_is_not_shown(self):
        install(self.bin, self.home, codex=codex_signed_in(result={"rateLimits": {
            "primary": {"usedPercent": 9, "windowDurationMins": 43200, "resetsAt": None},
            "secondary": {"usedPercent": 34, "windowDurationMins": 10080, "resetsAt": None}}}))
        self.assertEqual([w["window"] for w in self.row("codex")["quota"]["windows"]], ["weekly"])

    def test_refusals_are_classified_and_their_text_dropped(self):
        for state, health, reason in (
                ({"account": {"account": None, "requiresOpenaiAuth": True}, "limits": {"result": {}}},
                 "reauthorization_required", "not_signed_in"),
                (codex_signed_in(error={"code": -1, "message": "401 Unauthorized " + CANARY}),
                 "reauthorization_required", "provider_rejected"),
                (codex_signed_in(error={"code": -1, "message": "connection reset " + CANARY}),
                 "unknown", "probe_failed")):
            with self.subTest(reason=reason):
                install(self.bin, self.home, codex=state)
                row = self.row("codex")
                self.assertEqual((row["auth_health"], row["health_reason"]), (health, reason))
                self.assertEqual((row["quota"]["state"], row["quota"]["windows"]), ("unknown", []))

    def test_a_server_that_never_answers_is_bounded(self):
        install(self.bin, self.home, codex=dict(codex_signed_in(), hang=True))
        started = time.monotonic()
        with patch.object(ygg_auth_status, "APP_SERVER_TIMEOUT_S", 1):
            [row] = ygg_auth_status.local_rows("host-a", "codex", False)
        self.assertEqual((row["auth_health"], row["health_reason"]), ("unknown", "probe_failed"))
        self.assertLess(time.monotonic() - started, 20)

    def test_a_host_without_the_clis_says_so(self):
        empty = self.base / "empty-bin"
        empty.mkdir()
        env = self.run_json("--local", env={"PATH": str(empty)})
        self.assertEqual({a["health_reason"] for a in env["data"]["accounts"]}, {"unsupported_binary"})


class FleetTests(AuthBase):
    def setUp(self):
        super().setUp()
        claude_state(self.home)
        peer = self.peers["host-b"]
        install(peer["bin"], peer["home"], status={"loggedIn": False})
        self.enroll("host-b")

    def test_each_host_answers_for_itself_over_the_pinned_path(self):
        env = self.run_json()
        rows = {(a["host"], a["harness"]): a["auth_health"] for a in env["data"]["accounts"]}
        self.assertEqual(rows[("host-b", "claude-code")], "reauthorization_required")
        self.assertEqual(rows[("host-b", "codex")], "ok")
        self.assertEqual(len(rows), 4)
        self.assertTrue(env["ok"])
        sent = [c for c in self.ssh_calls() if "auth status" in c["command"]]
        self.assertEqual(len(sent), 1)
        self.assertIn("--local --harness all --json", sent[0]["command"])
        self.assertEqual(sent[0]["stdin_len"], 0)

    def test_an_unreachable_host_is_named_and_the_others_still_answer(self):
        self.peer_state("host-b")["down"] = True
        self.save()
        env = self.run_json(rc=3)
        self.assertFalse(env["ok"])
        self.assertEqual([e["source"] for e in env["errors"]], ["host-b"])
        self.assertEqual(len(env["data"]["accounts"]), 2)
        r = self.ygg("auth", "status", "--host", "host-b")
        self.assertIn("host-b  unknown (", r.stdout)

    def test_a_peer_reply_outside_the_contract_is_refused_whole(self):
        peer = self.peers["host-b"]
        reply = self.base / "reply.json"
        reply.write_text(json.dumps({
            "schema_version": 1, "ok": True, "command": ["auth", "status"], "as_of": fx.iso(), "coverage": [],
            "data": {"accounts": [{"token": CANARY}]}, "errors": []}))
        (peer["bin"] / "ygg").write_text(
            f'#!/bin/sh\n[ "$1" = auth ] && exec cat "{reply}"\n'
            f'exec /usr/bin/python3 -B "{self.entry_script}" "$@"\n')
        env = self.run_json("--host", "host-b", rc=3)
        self.assertEqual([e["error_code"] for e in env["errors"]], ["contract_hash_mismatch"])
        self.assertEqual(env["data"]["accounts"], [])

    def test_arguments(self):
        for args, rc in ((("--local", "--host", "host-b"), 2), (("--harness", "other"), 2),
                         (("--host", "host-z"), 3), (("--harness", "claude", "--local"), 0)):
            with self.subTest(args=args):
                self.run_json(*args, rc=rc)

    def test_text_output_names_state_and_age(self):
        r = self.ygg("auth", "status")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("  claude-code  sam_example.org (pro)  sign-in: ok", r.stdout)
        self.assertIn("5h 40% used", r.stdout)
        self.assertIn("sign-in: reauthorization_required (not_signed_in)", r.stdout)


if __name__ == "__main__":
    unittest.main()
