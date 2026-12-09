#!/usr/bin/env python3
"""ygg-auth claude fleet sync: one writer per account, readers everywhere, no second sign-in.

    python3 tests/test_ygg_auth_claude_fleet.py [--script <path to ygg-auth.py>]

Two independent copies of the script (host A, host B) run in one process, each in its own
credential sandbox, wired together through a fake ssh that executes the peer's `main`. The
provider is fake and enforces refresh-token rotation (a spent refresh token is rejected),
so a second writer is visible as a failure. Screens:

  • Install without sign-in. B discovers A's account and holds an ACCESS-ONLY copy: A's
    refresh token never appears in B's files, and B resolves the account's identity.
  • Single writer. B never calls the refresh grant; A refreshes when its access token is
    inside the window, and B receives the result by pulling.
  • Quiet when fresh. A reader with plenty of access left makes no ssh call.
  • Re-login anywhere refreshes everywhere. A new login on B makes B the writer and demotes
    A to a reader at once, without waiting for any token to run down.
  • A sleeping peer does not freeze refresh (claude access tokens live hours, not days).
  • The refresh grant never crosses: no output or peer file holds a token.
"""
import argparse, contextlib, importlib.util, io, json, os, sys, tempfile, time, types

PASS, FAIL = [], []


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(("PASS " if cond else "FAIL ") + name + ((" — " + detail) if detail and not cond else ""))


def load(script, tag):
    spec = importlib.util.spec_from_file_location("ygg_auth_" + tag, script)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def cred(access, refresh, exp_in_s, family):
    return {"claudeAiOauth": {"accessToken": access, "refreshToken": refresh,
                              "expiresAt": int((time.time() + exp_in_s) * 1000), "refreshTokenExpiresAt": family,
                              "scopes": ["user:inference"], "subscriptionType": "pro", "rateLimitTier": "t"}}


class Provider:
    """Fake Anthropic with rotating refresh tokens: a refresh token works once."""
    def __init__(self):
        self.valid = {}          # refresh token -> True
        self.refreshes = []      # (refresh token presented) in order
        self.n = 0

    def __call__(self, method, url, access=None, body=None, timeout=15):
        if url.endswith("/v1/oauth/token"):
            if body.get("grant_type") == "authorization_code":
                self.n += 1
                rt = f"rt-login-{self.n}"
                self.valid[rt] = True
                return 200, {"access_token": "xx", "refresh_token": rt, "expires_in": 28800, "scope": "user:inference"}
            rt = body.get("refresh_token")
            self.refreshes.append(rt)
            if not self.valid.pop(rt, False):
                return 400, {"error": "invalid_grant"}
            self.n += 1
            new = f"rt-{self.n}"
            self.valid[new] = True
            return 200, {"access_token": f"at-{self.n}", "refresh_token": new, "expires_in": 28800}
        if url.endswith("/api/oauth/profile"):
            return 200, {"account": {"uuid": "u-xx", "email": "xx@example.test", "has_claude_pro": True},
                         "organization": {"uuid": "o-xx", "organization_type": "claude_pro"}}
        if url.endswith("/api/oauth/usage"):
            return 200, {"five_hour": {"utilization": 5, "resets_at": "2099-01-01T00:00:00+00:00"},
                         "seven_day": {"utilization": 5, "resets_at": "2099-01-01T00:00:00+00:00"}}
        return 404, None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--script", default=os.path.join(os.path.dirname(__file__), "..", "ygg-auth.py"))
    script = os.path.abspath(ap.parse_args().script)
    prov = Provider()
    with tempfile.TemporaryDirectory() as root:
        hosts = {}
        for name in ("hosta", "hostb"):
            base = os.path.join(root, name)
            cfg = os.path.join(base, ".claude")
            os.makedirs(cfg)
            os.makedirs(os.path.join(base, "auth"))
            with open(os.path.join(base, "auth", ".host-alias"), "w") as f:
                f.write(name)
            os.environ.update(YGG_AUTH_HOME=os.path.join(base, "auth"), CLAUDE_CONFIG_DIR=cfg, HOME=base)
            m = load(script, name)
            m.claude_http = prov
            m.time.sleep = lambda *_: None
            live, cj = os.path.join(cfg, ".credentials.json"), os.path.join(cfg, ".claude.json")
            m.HARNESSES["claude"]["auth_file"] = (lambda p: (lambda h: p))(live)
            m.claude_json_path = (lambda p: (lambda: p))(cj)
            m.load_fleet_hosts = lambda: ["hosta", "hostb"]
            m.ssh_dest_candidates = lambda h: [h]
            m.remember_ssh_dest = lambda d: None
            hosts[name] = types.SimpleNamespace(m=m, live=live, cj=cj, base=base)
        A, B = hosts["hosta"], hosts["hostb"]
        calls = {"ssh": 0}

        def run(h, *argv):
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
                rc = h.m.main(list(argv))
            return rc, buf.getvalue()

        def fake_ssh(src):
            def ssh_script(dest, argv, script_bytes, timeout=40):
                calls["ssh"] += 1
                peer = hosts[dest]
                out, err = io.StringIO(), io.StringIO()
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    rc = peer.m.main(list(argv))
                return types.SimpleNamespace(returncode=rc, stdout=out.getvalue().encode(), stderr=err.getvalue().encode())
            return ssh_script
        A.m.ssh_script, B.m.ssh_script = fake_ssh(A), fake_ssh(B)

        # ---- A holds account xx live, as a writer
        prov.valid["rt-a-0"] = True
        with open(A.live, "w") as f:
            json.dump(cred("at-a-0", "rt-a-0", 7 * 3600, 1_900_000_000_001), f)
        os.chmod(A.live, 0o600)
        with open(A.cj, "w") as f:
            json.dump({"oauthAccount": {"accountUuid": "u-xx", "emailAddress": "xx@example.test",
                                        "organizationUuid": "o-xx", "displayName": "xx"}}, f)
        rc, out = run(A, "--harness", "claude", "capture")
        check("A captures its live account", rc == 0 and "xx_example.test" in out, out)
        slug = "xx_example.test"

        # ---- B discovers it and installs a reader copy: no sign-in
        rc, out = run(B, "--harness", "claude", "sync", "--now")
        stored_b = json.load(open(os.path.join(B.m.store_dir("claude"), slug + ".json")))["claudeAiOauth"]
        check("B installs the account from A without a sign-in", rc == 0 and "installed" in out, out)
        check("B holds a READER copy (sentinel in place of the refresh grant)",
              stored_b["refreshToken"].startswith("ygg-reader:") and stored_b["accessToken"] == "at-a-0")
        allb = "".join(open(os.path.join(dp, f)).read() for dp, _, fs in os.walk(B.base) for f in fs if not f.startswith(".recovery"))
        check("A's refresh token never reaches B", "rt-a-0" not in allb)
        check("B resolves the account identity offline",
              B.m.identity_of(json.load(open(os.path.join(B.m.store_dir("claude"), slug + ".json"))), "claude")["slug"] == slug)

        # ---- B activates it: live file + display block follow
        with open(B.cj, "w") as f:
            json.dump({"numStartups": 3}, f)
        rc, out = run(B, "--harness", "claude", "switch", slug)
        cjb = json.load(open(B.cj))
        check("B can switch onto the pulled account and its display block follows",
              rc == 0 and cjb.get("oauthAccount", {}).get("emailAddress") == "xx@example.test", out)

        # ---- quiet while fresh
        before = calls["ssh"]
        rc, out = run(B, "--harness", "claude", "sync")
        check("a reader with plenty of access left makes no ssh call", calls["ssh"] == before and "reader_fresh" in out, out)

        # ---- an unreachable peer must not freeze the writer's refresh
        for h in (A, B):
            h.m.load_fleet_hosts = lambda: ["hosta", "hostb", "ghost"]
        real = A.m.ssh_script
        A.m.ssh_script = lambda dest, *a, **k: None if dest == "ghost" else real(dest, *a, **k)
        B.m.ssh_script = (lambda r: lambda dest, *a, **k: None if dest == "ghost" else r(dest, *a, **k))(B.m.ssh_script)

        # ---- A's access runs inside the window: the next pull makes A (the writer) refresh once
        for path in (A.live, os.path.join(A.m.store_dir("claude"), slug + ".json")):
            rec = json.load(open(path)); rec["claudeAiOauth"]["expiresAt"] = int((time.time() + 2 * 3600) * 1000)
            json.dump(rec, open(path, "w"))
        rec = json.load(open(os.path.join(B.m.store_dir("claude"), slug + ".json"))); rec["claudeAiOauth"]["expiresAt"] = int((time.time() + 2 * 3600) * 1000)
        json.dump(rec, open(os.path.join(B.m.store_dir("claude"), slug + ".json"), "w"))
        json.dump(rec, open(B.live, "w"))
        n0 = len(prov.refreshes)
        rc, out = run(B, "--harness", "claude", "sync")
        check("B pulls; A refreshes once, B never presents a refresh grant",
              "reader_pulled" in out and prov.refreshes[n0:] == ["rt-a-0"], f"{out} {prov.refreshes}")
        live_b = json.load(open(B.live))["claudeAiOauth"]
        check("B's live credential now carries the fresh access token and still no grant",
              live_b["accessToken"].startswith("at-") and live_b["refreshToken"].startswith("ygg-reader:"))
        live_a = json.load(open(A.live))["claudeAiOauth"]
        check("A's rotated grant is the one in A's live file", live_a["refreshToken"].startswith("rt-") and live_a["refreshToken"] != "rt-a-0")

        # ---- re-login on B: B becomes the writer, A is demoted immediately
        for h in (A, B):
            h.m.load_fleet_hosts = lambda: ["hosta", "hostb"]
        A.m.ssh_script, B.m.ssh_script = fake_ssh(A), fake_ssh(B)
        B.m.claude_fetch_profile = lambda record: {"email": "xx@example.test", "plan": "pro", "account_uuid": "u-xx",
                                                     "organization_uuid": "o-xx", "rate_limit_tier": "t", "display_name": "xx"}
        rc, out = run(B, "--harness", "claude", "login")
        rc, out = run(B, "--harness", "claude", "login", "--code", "CODE#" + json.load(open(os.path.join(B.m.store_dir("claude"), ".login-pending.json")))["state"])
        check("a new login on B reports the push to the other host", rc == 0 and "hosta" in out, out)
        a_rec = json.load(open(os.path.join(A.m.store_dir("claude"), slug + ".json")))["claudeAiOauth"]
        check("A is demoted to a reader of B at once", a_rec["refreshToken"] == "ygg-reader:hostb", a_rec["refreshToken"][:24])
        a_live = json.load(open(A.live))["claudeAiOauth"]
        check("A's live credential was replaced too", a_live["refreshToken"] == "ygg-reader:hostb")
        check("B is the single writer afterwards", B.m.get_writer("claude", slug) == "hostb" and A.m.get_writer("claude", slug) == "hostb")

        allout = "".join(open(os.path.join(dp, f)).read() for dp, _, fs in os.walk(A.base) for f in fs
                         if f == ".provenance.json" or f == ".accounts.json")
        check("sidecars hold no token", "rt-" not in allout and "at-" not in allout)
    print(f"\n{len(PASS)} passed, {len(FAIL)} failed")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
