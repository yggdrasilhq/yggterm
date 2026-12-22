#!/usr/bin/env python3
"""ygg-auth: an unnamed live sign-in, and doctor on reader copies. Invented records only.

    python3 tests/test_ygg_auth_unidentified.py [--script <path to ygg-auth.py>]

  • A live claude sign-in that nothing names is shown as unidentified, with what to do; `status`
    and `usage` still print every stored account.
  • `doctor` compares a reader copy with its writer by access token, not by whole record: a current
    copy is fresh although it holds no refresh grant; an expired, outdated copy is STALE; an expired
    token the writer has not renewed is `expired`.
"""
import argparse, contextlib, importlib.util, io, json, os, sys, tempfile, time, types

FAIL = []


def check(name, cond, detail=""):
    print(("PASS " if cond else "FAIL ") + name + ((" — " + str(detail)) if detail and not cond else ""))
    if not cond:
        FAIL.append(name)


def load(script, tag):
    spec = importlib.util.spec_from_file_location("ygg_auth_" + tag, script)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def cred(access, refresh, exp_in_s, uuid):
    return {"claudeAiOauth": {"accessToken": access, "refreshToken": refresh, "accountUuid": uuid,
                              "expiresAt": int((time.time() + exp_in_s) * 1000),
                              "refreshTokenExpiresAt": 1_900_000_000_000 + len(uuid), "subscriptionType": "pro"}}


def write(path, doc):
    with open(path, "w") as f:
        json.dump(doc, f)
    os.chmod(path, 0o600)


def provider(method, url, access=None, body=None, timeout=15):
    if url.endswith("/api/oauth/usage"):
        window = {"utilization": 5, "resets_at": "2099-01-01T00:00:00+00:00"}
        return 200, {"five_hour": window, "seven_day": window}
    return 429, None      # the profile lookup is refused, so an unknown record stays unnamed


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--script", default=os.path.join(os.path.dirname(__file__), "..", "ygg-auth.py"))
    script = os.path.abspath(ap.parse_args().script)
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
            m.claude_http = provider
            live, cj = os.path.join(cfg, ".credentials.json"), os.path.join(cfg, ".claude.json")
            m.HARNESSES["claude"]["auth_file"] = (lambda p: (lambda h: p))(live)
            m.claude_json_path = (lambda p: (lambda: p))(cj)
            m.load_fleet_hosts = lambda: ["hosta", "hostb"]
            m.ssh_dest_candidates = lambda h: [h]
            m.remember_ssh_dest = lambda d: None
            os.makedirs(m.store_dir("claude"), exist_ok=True)
            hosts[name] = types.SimpleNamespace(m=m, live=live)
        A, B = hosts["hosta"], hosts["hostb"]

        def run(h, *argv):
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
                rc = h.m.main(list(argv))
            return rc, buf.getvalue()

        def ssh_script(dest, argv, script_bytes, timeout=40):
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                rc = hosts[dest].m.main(list(argv))
            return types.SimpleNamespace(returncode=rc, stdout=out.getvalue().encode(), stderr=err.getvalue().encode())
        A.m.ssh_script = B.m.ssh_script = ssh_script

        # ---- unnamed live sign-in beside two stored accounts
        slugs = ("one_example.test", "two_example.test")
        for i, slug in enumerate(slugs):
            write(os.path.join(B.m.store_dir("claude"), slug + ".json"), cred(f"at-{i}", f"rt-{i}", 7200, f"u-{i}"))
            B.m.claude_save_account(slug, email=slug.replace("_", "@"), account_uuid=f"u-{i}", plan="pro")
        write(B.live, cred("at-new", "rt-new", 7200, "u-unknown"))

        rc, out = run(B, "--harness", "claude", "status")
        check("status prints", rc == 0, out)
        check("status says the sign-in is unidentified and what to do",
              "unidentified sign-in" in out and "run `claude` once" in out, out)
        check("status still lists the stored accounts", all(s in out for s in slugs), out)
        rc, out = run(B, "--harness", "claude", "usage")
        check("usage prints", rc == 0, out)
        check("usage shows the unnamed live sign-in with advice",
              "(unidentified sign-in)" in out and "run `claude` once" in out, out)
        check("usage still measures the stored accounts", all(s in out for s in slugs) and "5.0%" in out, out)
        rc, out = run(B, "--harness", "claude", "usage", "--json")
        rows = json.loads(out)["accounts"]
        check("usage --json marks the row", [r.get("unidentified") for r in rows if r["slug"] is None] == [True], out)
        check("no token is printed", "at-" not in out and "rt-" not in out, out)
        rc, out = run(B, "--harness", "claude", "usage", "--slug", slugs[0])
        check("--slug shows only that account", rc == 0 and "unidentified" not in out, out)
        for verb in ("accounts", "board"):
            rc, out = run(B, verb)
            check(f"{verb} survives an unnamed live sign-in", rc == 0, out)

        # an entry without a name must not break the table
        table = B.m.render_table({"live": None, "profiles": [{"slug": None, "plan": None, "live": False,
                                                              "expired": False}]})
        check("render_table accepts an unnamed entry", "(unnamed)" in table, table)

        # ---- doctor: B reads an account whose grant A holds
        slug = "xx_example.test"
        full = cred("at-x", "rt-x", 7200, "u-x")
        os.remove(B.live)
        for h in (A, B):
            h.m.claude_save_account(slug, email="xx@example.test", account_uuid="u-x", plan="pro")
        write(os.path.join(A.m.store_dir("claude"), slug + ".json"), full)
        A.m.stamp_provenance("claude", slug, record=full, writer="hosta")

        def writer_token(access, exp_in_s):
            write(os.path.join(A.m.store_dir("claude"), slug + ".json"), cred(access, "rt-x", exp_in_s, "u-x"))

        def reader(access, exp_in_s):
            rec = cred(access, B.m.READER_RT_PREFIX + "hosta", exp_in_s, "u-x")
            write(os.path.join(B.m.store_dir("claude"), slug + ".json"), rec)
            B.m.stamp_provenance("claude", slug, record=rec, writer="hosta", role="reader")

        def doctor():
            rc, out = run(B, "--harness", "claude", "doctor", "--json")
            assert rc == 0, out
            check("doctor prints no token", "at-x" not in out and "rt-x" not in out, out)
            return next(f for f in json.loads(out)["findings"] if f["slug"] == slug)

        reader("at-x", 7200)
        got = doctor()
        check("a current reader copy is fresh", got["state"] == "fresh", got)
        reader("at-old", 3600)
        got = doctor()
        check("an older token that still works is behind, not STALE", got["state"] == "behind", got)
        reader("at-old", -60)
        got = doctor()
        check("an expired, outdated copy is STALE", got["state"] == "STALE", got)
        writer_token("at-x", -60)
        reader("at-x", -60)
        got = doctor()
        check("a matching but expired token is expired, not fresh",
              got["state"] == "expired" and "hosta" in got["note"], got)
        rc, out = run(B, "--harness", "claude", "doctor")
        check("doctor flags the expired copy", any("⛔" in ln and "expired" in ln for ln in out.splitlines()), out)
        reader("at-old", -120)
        got = doctor()
        check("an expired copy behind an expired writer points at the writer", got["state"] == "expired", got)
        writer_token("at-x", 7200)
        os.remove(os.path.join(A.m.store_dir("claude"), slug + ".json"))
        got = doctor()
        check("a writer without a copy is not called fresh", got["state"] == "writer-unverified", got)
        write(os.path.join(A.m.store_dir("claude"), slug + ".json"),
              cred("at-x", A.m.READER_RT_PREFIX + "elsewhere", 7200, "u-x"))
        reader("at-x", 7200)
        got = doctor()
        check("a writer that gave up the grant is reported", got["state"] == "STALE", got)
    print(f"\n{len(FAIL)} failed")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
