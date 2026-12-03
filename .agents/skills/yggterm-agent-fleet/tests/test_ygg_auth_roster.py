#!/usr/bin/env python3
"""ygg-auth roster: accounts appear everywhere, forgets converge, and the API never leaks a token.

Three hosts (a, b, c) share one fake provider through a fake ssh. Screens:
  • A brand-new account signed in on A reaches a host that never held it, at once (propagate),
    and also reaches a host that missed the push (discovery), with no sign-in there.
  • `forget` removes the account everywhere; the stored file is moved aside, not deleted; the
    live account is refused; a peer that was offline converges when it next syncs.
  • A re-login AFTER a forget wins: a tombstone never resurrects-over or blocks a newer copy.
  • The account API serves the merged fleet view with no token in it.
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


def cred(access, refresh, exp_in_s=7 * 3600):
    return {"claudeAiOauth": {"accessToken": access, "refreshToken": refresh,
                              "expiresAt": int((time.time() + exp_in_s) * 1000), "refreshTokenExpiresAt": 1_900_000_000_000 + (sum(map(ord, refresh)) % 100000),
                              "scopes": ["user:inference"], "subscriptionType": "pro", "rateLimitTier": "t"}}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--script", default=os.path.join(os.path.dirname(__file__), "..", "ygg-auth.py"))
    script = os.path.abspath(ap.parse_args().script)
    names = ("hosta", "hostb", "hostc")
    with tempfile.TemporaryDirectory() as root:
        hosts = {}
        for name in names:
            base = os.path.join(root, name)
            cfg = os.path.join(base, ".claude")
            os.makedirs(cfg)
            os.environ.update(YGG_AUTH_HOME=os.path.join(base, "auth"), CLAUDE_CONFIG_DIR=cfg, HOME=base)
            os.makedirs(os.environ["YGG_AUTH_HOME"], exist_ok=True)
            m = load(script, name)
            m.time.sleep = lambda *_: None
            live, cj = os.path.join(cfg, ".credentials.json"), os.path.join(cfg, ".claude.json")
            m.HARNESSES["claude"]["auth_file"] = (lambda p: (lambda h: p))(live)
            m.claude_json_path = (lambda p: (lambda: p))(cj)
            m.HOSTNAME = name
            m.load_fleet_hosts = lambda: list(names)
            m.ssh_dest_candidates = lambda h: [h]
            m.remember_ssh_dest = lambda d: None
            hosts[name] = types.SimpleNamespace(m=m, live=live, cj=cj, base=base, up=True)
        A, B, C = (hosts[n] for n in names)

        def call(h, argv):
            # each call runs inside the target host's sandbox
            os.environ.update(YGG_AUTH_HOME=os.path.join(h.base, "auth"), CLAUDE_CONFIG_DIR=os.path.dirname(h.live), HOME=h.base)
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
                rc = h.m.main(list(argv))
            return rc, buf.getvalue()

        def wire(src):
            def ssh_script(dest, argv, script_bytes, timeout=40):
                peer = hosts[dest]
                if not peer.up:
                    return None
                cwd = dict(os.environ)
                rc, out = call(peer, argv)
                os.environ.clear(); os.environ.update(cwd)
                return types.SimpleNamespace(returncode=rc, stdout=out.encode(), stderr=b"")
            src.m.ssh_script = ssh_script
        for h in hosts.values():
            wire(h)
        prov_calls = []

        def prov(method, url, access=None, body=None, timeout=15):
            prov_calls.append(url)
            if url.endswith("/v1/oauth/token"):
                return 200, {"access_token": "at-new", "refresh_token": "rt-new", "expires_in": 28800}
            if url.endswith("/api/oauth/usage"):
                return 200, {"five_hour": {"utilization": 11, "resets_at": "2099-01-01T00:00:00+00:00"},
                             "seven_day": {"utilization": 3, "resets_at": "2099-01-01T00:00:00+00:00"}}
            return 404, None
        for h in hosts.values():
            h.m.claude_http = prov

        def stage(h, slug, email, access, refresh):
            os.environ.update(YGG_AUTH_HOME=os.path.join(h.base, "auth"), CLAUDE_CONFIG_DIR=os.path.dirname(h.live), HOME=h.base)
            json.dump(cred(access, refresh), open(h.live, "w")); os.chmod(h.live, 0o600)
            json.dump({"oauthAccount": {"accountUuid": "u-" + slug, "emailAddress": email, "organizationUuid": "o",
                                        "displayName": slug}}, open(h.cj, "w"))
            return call(h, ["--harness", "claude", "capture"])

        # ---- a new account on A reaches B and C that have never held it
        rc, out = stage(A, "x", "x@example.test", "at-x", "rt-x")
        check("A captures a new account", rc == 0 and "x_example.test" in out, out)
        slug = "x_example.test"
        os.environ.update(YGG_AUTH_HOME=os.path.join(A.base, "auth"), CLAUDE_CONFIG_DIR=os.path.dirname(A.live), HOME=A.base)
        res = A.m.fleet_propagate("claude", slug)
        got = {r["host"]: r["state"] for r in res}
        check("propagate installs the account on a host that never held it",
              got.get("hostb") == "installed" and got.get("hostc") == "installed", str(got))
        for h in (B, C):
            rec = json.load(open(os.path.join(h.base, "auth", "claude", slug + ".json")))["claudeAiOauth"]
            check("a new host holds a reader copy, not the grant", rec["refreshToken"].startswith("ygg-reader:"))

        # ---- a host that was offline during the push catches up by discovery
        D = types.SimpleNamespace()
        C.up = False
        rc, out = stage(A, "y", "y@example.test", "at-y", "rt-y")
        os.environ.update(YGG_AUTH_HOME=os.path.join(A.base, "auth"), CLAUDE_CONFIG_DIR=os.path.dirname(A.live), HOME=A.base)
        res = {r["host"]: r["state"] for r in A.m.fleet_propagate("claude", "y_example.test")}
        check("an unreachable host is reported, not hidden", res.get("hostc") == "unreachable", str(res))
        C.up = True
        rc, out = call(C, ["--harness", "claude", "sync", "--now", "--json"])
        check("the missed account arrives by discovery on the next sync",
              os.path.exists(os.path.join(C.base, "auth", "claude", "y_example.test.json")), out[:300])

        # ---- the account API: merged view, no token anywhere
        os.environ.update(YGG_AUTH_HOME=os.path.join(A.base, "auth"), CLAUDE_CONFIG_DIR=os.path.dirname(A.live), HOME=A.base)
        doc = A.m.fleet_accounts(("claude",), measure=True)
        rows = {a["slug"]: a for a in doc["accounts"]}
        check("fleet view lists both accounts held by all three hosts",
              set(rows) == {"x_example.test", "y_example.test"} and all(len(r["held_by"]) == 3 for r in rows.values()),
              json.dumps({k: list(v["held_by"]) for k, v in rows.items()}))
        check("fleet view names the writer and the live host", rows["y_example.test"]["writer"] == "hosta"
              and rows["y_example.test"]["live_on"] == ["hosta"], str(rows["y_example.test"]["writer"]))
        check("fleet view carries a measured reading", rows["y_example.test"]["usage"].get("measured")
              and rows["y_example.test"]["usage"]["five_hour"]["used_percent"] == 11.0)
        blob = json.dumps(doc)
        check("the API document holds no token", not any(t in blob for t in ("rt-x", "rt-y", "at-x", "at-y", "rt-new", "at-new", "ygg-reader:")))

        # ---- a reader that never measured an account still gets a recent reading from its writer
        os.environ.update(YGG_AUTH_HOME=os.path.join(A.base, "auth"), CLAUDE_CONFIG_DIR=os.path.dirname(A.live), HOME=A.base)
        A.m.claude_measure("y_example.test", "somebody_else", allow_refresh=False, use_cache=False)   # A (writer) measures
        os.environ.update(YGG_AUTH_HOME=os.path.join(B.base, "auth"), CLAUDE_CONFIG_DIR=os.path.dirname(B.live), HOME=B.base)
        cache_b = os.path.join(B.base, "auth", "claude", ".usage-cache.json")
        if os.path.exists(cache_b):
            os.unlink(cache_b)
        call(B, ["--harness", "claude", "sync", "--slug", "y_example.test", "--now", "--json"])
        got = (json.load(open(cache_b)) if os.path.exists(cache_b) else {}).get("y_example.test", {})
        check("a reader receives its writer's last reading with the pull",
              got.get("snap", {}).get("from_peer") == "hosta" and got["snap"]["primary"]["used_percent"] == 11.0, str(got)[:200])

        # ---- a NATIVE login (written by the CLI itself, never captured) is announced by the host's next sync
        os.environ.update(YGG_AUTH_HOME=os.path.join(C.base, "auth"), CLAUDE_CONFIG_DIR=os.path.dirname(C.live), HOME=C.base)
        json.dump(cred("at-n", "rt-n"), open(C.live, "w")); os.chmod(C.live, 0o600)
        json.dump({"oauthAccount": {"accountUuid": "u-n", "emailAddress": "n@example.test", "organizationUuid": "o",
                                    "displayName": "n"}}, open(C.cj, "w"))
        rc, out = call(C, ["--harness", "claude", "sync", "--json"])
        check("a native login is announced to the other hosts by the host's next sync",
              all(os.path.exists(os.path.join(h.base, "auth", "claude", "n_example.test.json")) for h in (A, B)), out[:300])

        # ---- forget: live is refused; elsewhere it converges, the file is kept aside
        rc, out = call(A, ["--harness", "claude", "forget", "y_example.test"])
        check("forget refuses the live account", rc != 0 and "live account" in out, out)
        rc, out = stage(A, "z", "z@example.test", "at-z", "rt-z")         # A is live on z now
        rc, out = call(A, ["--harness", "claude", "forget", "x_example.test", "--json"])
        check("forget on A succeeds and reports the peers", rc == 0 and "hostb" in out, out)
        for h in hosts.values():
            check(f"{os.path.basename(h.base)}: the forgotten account is gone from the store",
                  not os.path.exists(os.path.join(h.base, "auth", "claude", "x_example.test.json")))
        kept = os.listdir(os.path.join(B.base, "auth", "claude", ".forgotten"))
        check("the stored file was moved aside, not deleted", any(k.startswith("x_example.test.") for k in kept), str(kept))
        os.environ.update(YGG_AUTH_HOME=os.path.join(A.base, "auth"), CLAUDE_CONFIG_DIR=os.path.dirname(A.live), HOME=A.base)
        A.m.discover_accounts("claude", A.m._self_bytes(), force=True)
        check("discovery does not bring a forgotten account back",
              not os.path.exists(os.path.join(A.base, "auth", "claude", "x_example.test.json")))

        # a host offline during the forget converges later
        # ---- re-login after a forget wins over the tombstone
        time.sleep(1.1)
        rc, out = stage(B, "x", "x@example.test", "at-x2", "rt-x2")
        check("a re-login after a forget re-creates the account", rc == 0 and os.path.exists(os.path.join(B.base, "auth", "claude", "x_example.test.json")), out)
        os.environ.update(YGG_AUTH_HOME=os.path.join(A.base, "auth"), CLAUDE_CONFIG_DIR=os.path.dirname(A.live), HOME=A.base)
        C.up = True
        res = A.m.discover_accounts("claude", A.m._self_bytes(), force=True)
        check("peers install the re-created account despite the old tombstone",
              os.path.exists(os.path.join(A.base, "auth", "claude", "x_example.test.json")), str(res))
        # ---- a host that is offline during a forget converges when it next syncs
        stage(B, "w", "w@example.test", "at-w", "rt-w")
        os.environ.update(YGG_AUTH_HOME=os.path.join(B.base, "auth"), CLAUDE_CONFIG_DIR=os.path.dirname(B.live), HOME=B.base)
        B.m.fleet_propagate("claude", "w_example.test")
        stage(B, "v", "v@example.test", "at-v", "rt-v")                 # B is no longer live on w
        have_c = os.path.exists(os.path.join(C.base, "auth", "claude", "w_example.test.json"))
        C.up = False
        rc, out = call(A, ["--harness", "claude", "forget", "w_example.test"])
        check("forget with an offline peer succeeds and reports it unreachable", rc == 0 and "unreachable" in out, out[:300])
        C.up = True
        check("the offline host still holds it until it syncs", have_c and os.path.exists(os.path.join(C.base, "auth", "claude", "w_example.test.json")))
        call(C, ["--harness", "claude", "sync", "--now", "--json"])
        check("the offline host drops it on its next sync",
              not os.path.exists(os.path.join(C.base, "auth", "claude", "w_example.test.json")))
    print(f"\n{len(PASS)} passed, {len(FAIL)} failed")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
