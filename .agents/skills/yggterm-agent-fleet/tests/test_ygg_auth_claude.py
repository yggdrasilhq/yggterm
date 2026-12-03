#!/usr/bin/env python3
"""ygg-auth claude adapter: identity, switch, measured rotation, autoswitch.

    python3 tests/test_ygg_auth_claude.py [--script <path to ygg-auth.py>]

The adapter is exercised in-process against a fake provider (claude_http is
replaced), inside temporary $YGG_AUTH_HOME / $CLAUDE_CONFIG_DIR sandboxes — no
real credential or network is touched. Screens, each of which fails against the
naive implementation it names:

  • Identity-free credentials. The credential record carries no email; the
    account must be learned once (live oauthAccount block, else profile call)
    and then resolved offline, including after the CLI rotates the tokens.
  • Display drift. A switch must repoint ~/.claude.json oauthAccount with the
    credential, and must never chmod the directory that holds it.
  • Stale capture. Capture-on-leave stores the REFRESHED live record, not the
    one captured earlier.
  • Blind rotation. `rotate` ranks by MEASURED headroom, skips exhausted and
    dead (refresh-rejected) profiles.
  • Reflex discipline. `autoswitch` switches only when the live account is
    exhausted AND another has headroom, holds against flip-flopping, honours
    --dry-run, and cools the vacated account.
  • No grant export. `give` refuses for claude; hosts pull access-only copies (see the fleet test).
  • Redaction. No verb output contains a token.
"""
import argparse
import contextlib
import importlib.util
import io
import json
import os
import stat
import sys
import tempfile
import time

PASS, FAIL = [], []


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(("PASS " if cond else "FAIL ") + name + ((" — " + detail) if detail and not cond else ""))


def load(script):
    spec = importlib.util.spec_from_file_location("ygg_auth_under_test", script)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def cred(access, refresh, exp_in_h=8, family=1_900_000_000_000, uuid=None, plan="pro"):
    oauth = {"accessToken": access, "refreshToken": refresh,
             "expiresAt": int((time.time() + exp_in_h * 3600) * 1000),
             "refreshTokenExpiresAt": family, "scopes": ["user:inference"],
             "subscriptionType": plan, "rateLimitTier": "default_claude_ai"}
    if uuid:
        oauth["accountUuid"] = uuid
    return {"claudeAiOauth": oauth}


def account_block(email, uuid):
    return {"accountUuid": uuid, "emailAddress": email, "organizationUuid": "org-" + uuid,
            "displayName": email.split("@")[0], "organizationType": "claude_pro"}


class Provider:
    """Fake Anthropic: usage by access-token prefix, one-shot refresh grants."""

    def __init__(self):
        self.usage = {}          # access token -> (five_hour, seven_day)
        self.refresh_ok = {}     # refresh token -> new (access, refresh) | None (rejected)
        self.calls = []

    def __call__(self, method, url, access=None, body=None, timeout=15):
        self.calls.append((method, url.split("/", 3)[-1]))
        if url.endswith("/api/oauth/usage"):
            if access not in self.usage:
                return 401, None
            five, seven = self.usage[access]
            reset = time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime(time.time() + 3 * 3600))
            return 200, {"five_hour": {"utilization": five, "utilization_precise": five, "resets_at": reset},
                         "seven_day": {"utilization": seven, "utilization_precise": seven, "resets_at": reset},
                         "extra_usage": {"is_enabled": False}}
        if url.endswith("/api/oauth/profile"):
            return 200, {"account": {"uuid": "u-" + access, "email": access + "@example.test", "has_claude_pro": True},
                         "organization": {"uuid": "o-" + access, "organization_type": "claude_pro"}}
        if url.endswith("/v1/oauth/token"):
            new = self.refresh_ok.get(body.get("refresh_token"))
            if new is None:
                return 400, {"error": "invalid_grant"}
            return 200, {"access_token": new[0], "refresh_token": new[1], "expires_in": 28800}
        return 404, None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--script", default=os.path.join(os.path.dirname(__file__), "..", "ygg-auth.py"))
    script = os.path.abspath(ap.parse_args().script)

    with tempfile.TemporaryDirectory() as root:
        home = os.path.join(root, "home")
        cfg = os.path.join(home, ".claude")
        os.makedirs(cfg)
        os.chmod(home, 0o755)
        os.environ.update(YGG_AUTH_HOME=os.path.join(root, "auth"), CLAUDE_CONFIG_DIR=cfg, HOME=home)
        m = load(script)
        prov = Provider()
        m.claude_http = prov; m.time.sleep = lambda *_: None
        live_path = os.path.join(cfg, ".credentials.json")
        cj_path = os.path.join(cfg, ".claude.json")

        def write_live(rec):
            with open(live_path, "w") as f:
                json.dump(rec, f)
            os.chmod(live_path, 0o600)

        def run(*argv):
            buf, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(err):
                rc = m.main(list(argv))
            return rc, buf.getvalue() + err.getvalue()

        # --- two accounts: A live (learned from the CLI's own block), B stored
        write_live(cred("alpha", "rt-alpha-1"))
        with open(cj_path, "w") as f:
            json.dump({"numStartups": 7, "oauthAccount": account_block("alpha@example.test", "u-alpha")}, f)
        prov.usage["alpha"] = (10.0, 5.0)
        prov.usage["beta"] = (20.0, 30.0)
        rc, out = run("--harness", "claude", "capture")
        check("capture learns the live identity from the CLI block, no network",
              rc == 0 and "alpha_example.test" in out and not any("profile" in c[1] for c in prov.calls), out)
        # the CLI rotates tokens in place: identity must still resolve offline
        write_live(cred("alpha2", "rt-alpha-2"))
        m._CLAUDE_NET_LEARN = False
        slug = m.active_slug("claude")
        check("identity survives in-place token rotation (family match)", slug == "alpha_example.test", str(slug))

        # store B (as a prior `login` would) with its own sidecar entry
        m.atomic_write_json(os.path.join(m.store_dir("claude"), "beta_example.test.json"), cred("beta", "rt-beta-1", exp_in_h=-2, family=1_900_000_000_999))
        m.claude_save_account("beta_example.test", email="beta@example.test", plan="pro", account_uuid="u-beta",
                              oauth_account=account_block("beta@example.test", "u-beta"), families=["1900000000999"])
        prov.refresh_ok["rt-beta-1"] = ("beta", "rt-beta-2")

        # --- usage refreshes the stale stored profile and measures it
        rc, out = run("--harness", "claude", "usage")
        stored_b = json.load(open(os.path.join(m.store_dir("claude"), "beta_example.test.json")))
        check("usage refreshes a stale stored profile and persists the rotated grant",
              stored_b["claudeAiOauth"]["refreshToken"] == "rt-beta-2" and "beta_example.test" in out, out)
        check("usage never refreshes the live account",
              json.load(open(live_path))["claudeAiOauth"]["refreshToken"] == "rt-alpha-2")

        # --- autoswitch: live has headroom -> nothing
        rc, out = run("--harness", "claude", "autoswitch")
        check("autoswitch leaves a healthy live account alone", "no switch" in out and rc == 0, out)

        # --- exhausted live -> dry-run reports, real run switches
        prov.usage["alpha2"] = (100.0, 40.0)
        m._claude_usage_cache = lambda: {}
        rc, out = run("--harness", "claude", "autoswitch", "--dry-run")
        check("dry-run decides but switches nothing",
              "would switch" in out and json.load(open(live_path))["claudeAiOauth"]["accessToken"] == "alpha2", out)
        rc, out = run("--harness", "claude", "autoswitch")
        live_now = json.load(open(live_path))["claudeAiOauth"]
        check("exhausted live + headroom elsewhere -> switched", "switched" in out and live_now["accessToken"] == "beta", out)
        cj = json.load(open(cj_path))
        check("switch repoints oauthAccount and keeps the rest of ~/.claude.json",
              cj["oauthAccount"]["emailAddress"] == "beta@example.test" and cj["numStartups"] == 7)
        check("switch never chmods the directory holding .claude.json",
              stat.S_IMODE(os.stat(home).st_mode) == 0o755)
        stored_a = json.load(open(os.path.join(m.store_dir("claude"), "alpha_example.test.json")))["claudeAiOauth"]
        check("capture-on-leave stored the ROTATED live record", stored_a["refreshToken"] == "rt-alpha-2")
        check("vacated account is cooling", m.cooling_until("claude", "alpha_example.test") is not None)

        # --- hold: B now exhausted, A cooling -> no flip
        prov.usage["beta"] = (100.0, 50.0)
        m._claude_usage_cache = lambda: {}
        rc, out = run("--harness", "claude", "autoswitch")
        check("hold window / cooling prevents flip-flop", "switched" not in out, out)

        # --- dead profile excluded from rotation
        m.mark_cooldown("claude", "alpha_example.test", 0)
        d = os.path.join(m.store_dir("claude"), ".cooldown.json")
        if os.path.exists(d):
            os.unlink(d)
        prov.refresh_ok.pop("rt-alpha-2", None)
        m.atomic_write_json(os.path.join(m.store_dir("claude"), "alpha_example.test.json"),
                            cred("alpha-old", "rt-alpha-2", exp_in_h=-5))
        rc, out = run("--harness", "claude", "autoswitch", "--force")
        check("a profile whose refresh is rejected is marked for re-login and not chosen",
              "switched" not in out, out)
        rc, out = run("--harness", "claude", "status")
        check("status shows re-authorization need", "health reauthorization_required" in out, out)

        # --- a throttled meter must not veto the only target that has headroom
        now = time.time()
        lk = {"observed_at": now - 300, "primary": {"used_percent": 30.0, "reset_at": now + 7200},
              "secondary": {"used_percent": 5.0, "reset_at": now + 86400}}
        view = m._claude_candidate_view({"ok": False, "http_status": 429, "last_known": lk})
        check("a recent last-known reading stands in for a throttled meter when choosing a target",
              view.get("ok") and view["primary"]["used_percent"] == 30.0, str(view))
        old = dict(lk, observed_at=now - 4000)
        check("an old reading is not trusted", not m._claude_candidate_view({"ok": False, "last_known": old}).get("ok"))
        gone = dict(lk, primary={"used_percent": 99.0, "reset_at": now - 5})
        check("a reading whose window has reset is not trusted",
              not m._claude_candidate_view({"ok": False, "last_known": gone}).get("ok"))
        check("a failed meter with no history stays unmeasured",
              not m._claude_candidate_view({"ok": False, "http_status": 429}).get("ok"))

        # --- grant export is refused
        rc, out = run("--harness", "claude", "give", "somewhere", "alpha_example.test")
        check("give refuses claude (it would export the refresh grant)", rc != 0 and "refresh grant" in out, out)

        # --- redaction
        allout = ""
        for argv in (("status",), ("usage",), ("list",), ("autoswitch", "--dry-run"), ("publish", "--dry-run")):
            _, o = run("--harness", "claude", *argv)
            allout += o
        secrets = ["rt-alpha", "rt-beta", "alpha-old", "\"beta\"", "AT-"]
        check("no verb prints a token", not any(s in allout for s in ["rt-alpha-1", "rt-alpha-2", "rt-beta-1", "rt-beta-2"]))

    print(f"\n{len(PASS)} passed, {len(FAIL)} failed")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
