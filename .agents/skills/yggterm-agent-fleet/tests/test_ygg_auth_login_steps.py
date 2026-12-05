#!/usr/bin/env python3
"""ygg-auth login in steps: a UI starts the codex device flow, shows the code, and polls.

`login --start` returns at once with the user code and verification URL; `login --status <id>` polls the
provider ONCE per call and reports pending|ok|expired|error. On ok it completes exactly as the blocking login
does. The provider is stubbed; nothing here touches the real network or the real ~/.ygg.
"""
import base64, contextlib, importlib.util, io, json, os, re, stat, sys, tempfile, time, urllib.error

PASS, FAIL = [], []


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(("PASS " if cond else "FAIL ") + name + ((" — " + detail) if detail and not cond else ""))


def b64u(obj):
    return base64.urlsafe_b64encode(json.dumps(obj).encode()).rstrip(b"=").decode()


def jwt(claims):
    return f"{b64u({'alg': 'none'})}.{b64u(claims)}.sig"


class FakeResp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


with tempfile.TemporaryDirectory() as d:
    os.environ.update(YGG_AUTH_HOME=os.path.join(d, "auth"), HOME=d, CODEX_HOME=os.path.join(d, "codex"),
                      CLAUDE_CONFIG_DIR=os.path.join(d, "claude"))
    spec = importlib.util.spec_from_file_location("ya", os.path.join(os.path.dirname(__file__), "..", "ygg-auth.py"))
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)

    # ---- the stubbed provider -------------------------------------------------------------------
    provider = {"poll": "pending", "interval": 0, "exchange": "ok", "email": "juju@example.test"}
    calls = []

    def urlopen(req, timeout=None):
        url = req.full_url
        calls.append(url)
        if url.endswith("/deviceauth/usercode"):
            return FakeResp(json.dumps({"device_auth_id": "dev-auth-1", "user_code": "ABCD-1234",
                                        "interval": provider["interval"]}).encode())
        if url.endswith("/deviceauth/token"):
            if provider["poll"] == "pending":
                raise urllib.error.HTTPError(url, 403, "pending", {}, None)
            if provider["poll"] == "broken":
                raise urllib.error.HTTPError(url, 500, "boom", {}, None)
            if provider["poll"] == "offline":
                raise urllib.error.URLError("offline")
            return FakeResp(json.dumps({"authorization_code": "AC-1", "code_challenge": "cc",
                                        "code_verifier": "cv"}).encode())
        if url.endswith("/oauth/token"):
            if provider["exchange"] != "ok":
                raise urllib.error.HTTPError(url, 400, "bad", {}, None)
            return FakeResp(json.dumps({
                "access_token": jwt({"exp": int(time.time() + 9 * 86400)}), "refresh_token": "RT-test",
                "id_token": jwt({"email": provider["email"],
                                 "https://api.openai.com/auth": {"chatgpt_plan_type": "plus",
                                                                 "chatgpt_account_id": "acct-1"}})}).encode())
        raise AssertionError("unexpected url " + url)

    m.urllib.request.urlopen = urlopen
    notes, propagated, stopped = [], [], []
    m._msgboard_post = lambda args: (notes.append(args) or "card-1")
    m.fleet_propagate = lambda harness, slug=None, *a, **k: (propagated.append((harness, slug)) or [{"host": "peer", "state": "synced"}])
    m.stop_codex_daemons = lambda home, *a, **k: (stopped.append(home) or [])
    slept = []
    m.time.sleep = lambda s: slept.append(s)

    pacing = {"on": False}      # the provider's own pacing is tested once, below; elsewhere a status call is due

    def run(*argv):
        if "--status" in argv and not pacing["on"]:
            for fname in os.listdir(m.store_dir("codex")) if os.path.isdir(m.store_dir("codex")) else []:
                if fname.startswith(".login-") and fname.endswith(".json") and fname[7:-5] in argv:
                    fpath = os.path.join(m.store_dir("codex"), fname)
                    doc = json.load(open(fpath))
                    if doc.get("last_polled_at"):
                        doc["last_polled_at"] = 0
                        json.dump(doc, open(fpath, "w"))
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(io.StringIO()):
            rc = m.main(list(argv))
        text = buf.getvalue()
        try:
            return rc, json.loads(text)
        except ValueError:
            pass
        try:   # the blocking login prints its prompt to stdout ahead of the JSON document
            return rc, json.loads(text[text.index("\n{") + 1:])
        except ValueError:
            return rc, text

    def poll_calls():
        return [c for c in calls if c.endswith("/deviceauth/token")]

    def pending_files():
        directory = m.store_dir("codex")
        return sorted(f for f in os.listdir(directory) if f.startswith(".login-")) if os.path.isdir(directory) else []

    # ---- start ----------------------------------------------------------------------------------
    rc, out = run("login", "--harness", "codex", "--start", "--name", "juju@example.test", "--no-notify", "--json")
    check("start: returns pending at once with the code, the URL, an expiry and an opaque id",
          rc == 0 and out.get("state") == "pending" and out.get("user_code") == "ABCD-1234"
          and out.get("verification_url") == m.CHATGPT_AUTH_BASE + "/codex/device"
          and re.fullmatch(r"[0-9a-f]{32}", out.get("login_id", "")) and out["expires_at"] > time.time() + 600, str(out))
    login_id = out["login_id"]
    check("start: did not poll the provider and did not sleep", not poll_calls() and not slept)
    check("start: nothing was written as an account", not os.path.exists(os.path.join(m.store_dir("codex"), "juju_example.test.json"))
          and not os.path.exists(os.path.join(d, "codex", "auth.json")))
    files = pending_files()
    pend = os.path.join(m.store_dir("codex"), f".login-{login_id}.json")
    check("start: the pending flow is persisted under the store, owner-only",
          os.path.exists(pend) and stat.S_IMODE(os.stat(pend).st_mode) == 0o600, str(files))
    check("start: the pending file holds no token", not any(t in open(pend).read() for t in ("access_token", "refresh_token", "id_token")))
    check("start: --no-notify posts no card", not notes)
    rc, nonjson = run("login", "--harness", "codex", "--start", "--name", "juju@example.test", "--no-notify")
    check("start: the plain (non --json) form prints the code and the URL for a human",
          rc == 0 and isinstance(nonjson, str) and "ABCD-1234" in nonjson and "/codex/device" in nonjson, str(nonjson)[:120])

    rc, out2 = run("login", "--harness", "codex", "--start", "--name", "juju@example.test", "--json")
    check("start: even without --no-notify the code goes to the UI response only, never to a notification sink",
          rc == 0 and out2.get("user_code") == "ABCD-1234" and not notes, str(notes))
    rc, out = run("login", "--harness", "codex", "--start", "--json")
    check("start: without --name or --force the sign-in gate refuses, as the blocking login does",
          rc == 6 and out["error"].get("reason") == "name_required", str(out))
    rc, out = run("login", "--harness", "claude", "--start", "--json")
    check("start: claude is out of scope (its login is two-step already)", rc == 6, str(out))
    rc, out = run("login", "--harness", "codex", "--start", "--status", login_id, "--json")
    check("start and status together are refused", rc == 6, str(out))

    # ---- status: pending, then ok ------------------------------------------------------------------
    rc, st = run("login", "--harness", "codex", "--status", login_id, "--json")
    check("status: pending while the browser step is not done", rc == 0 and st["state"] == "pending"
          and st["login_id"] == login_id and st["user_code"] == "ABCD-1234", str(st))
    check("status: one poll per call", len(poll_calls()) == 1)
    check("status: no account written while pending", not os.path.exists(os.path.join(d, "codex", "auth.json")))

    provider["poll"] = "ready"
    rc, st = run("login", "--harness", "codex", "--status", login_id, "--json")
    check("status: ok once the provider hands over the authorization", rc == 0 and st["state"] == "ok"
          and st["logged_in"] == "juju_example.test" and st["identity"]["email"] == "juju@example.test", str(st)[:300])
    live = json.load(open(os.path.join(d, "codex", "auth.json")))
    stored = json.load(open(os.path.join(m.store_dir("codex"), "juju_example.test.json")))
    check("status ok: the account is stored and live, like the blocking login", live == stored
          and live["tokens"]["refresh_token"] == "RT-test" and live["auth_mode"] == "chatgpt")
    check("status ok: the codex daemon teardown ran, as in the blocking login", stopped)
    check("status ok: provenance names this host the writer", m.get_writer("codex", "juju_example.test") == m.HOSTNAME)
    check("status ok: the same propagate the blocking login triggers", propagated == [("codex", "juju_example.test")], str(propagated))
    check("status ok: the propagate result is reported", st.get("propagated") == [{"host": "peer", "state": "synced"}])
    check("status ok: the document carries no token", not any(t in json.dumps(st) for t in ("RT-test", "access_token", "refresh_token")))

    rc, again = run("login", "--harness", "codex", "--status", login_id, "--json")
    check("status: asking again after completion repeats ok without a second exchange or propagate",
          rc == 0 and again["state"] == "ok" and again["logged_in"] == "juju_example.test"
          and len([c for c in calls if c.endswith("/oauth/token")]) == 1 and len(propagated) == 1, str(again)[:200])
    check("status: the finished record on disk holds no token", not any(
        t in open(pend).read() for t in ("RT-test", "access_token", "refresh_token", "id_token")))

    # a login after a forget clears the tombstone, as the blocking login does
    m._set_forgotten("codex", "gone_example.test")
    provider.update(email="gone@example.test", poll="pending")
    rc, out = run("login", "--harness", "codex", "--start", "--name", "gone@example.test", "--json")
    gone_id = out["login_id"]
    provider["poll"] = "ready"
    n_notes = len(notes)
    rc, st = run("login", "--harness", "codex", "--status", gone_id, "--json")
    check("status ok: a login clears the account's forget tombstone",
          st["state"] == "ok" and "gone_example.test" not in m.load_forgotten("codex"), str(st)[:200])
    check("status ok: the stepped flow touches no notification sink", len(notes) == n_notes and not notes, str(notes[-1:]))

    # ---- status: --no-propagate honoured, throttling, expiry, errors -----------------------------
    provider.update(email="quiet@example.test", poll="pending")
    rc, out = run("login", "--harness", "codex", "--start", "--name", "quiet@example.test", "--no-notify", "--no-propagate", "--json")
    before = len(propagated)
    provider["poll"] = "ready"
    rc, st = run("login", "--harness", "codex", "--status", out["login_id"], "--json")
    check("status: --no-propagate given at start is honoured at completion", st["state"] == "ok" and len(propagated) == before and "propagated" not in st)

    provider.update(email="slow@example.test", poll="pending", interval=30)
    rc, out = run("login", "--harness", "codex", "--start", "--name", "slow@example.test", "--no-notify", "--json")
    n = len(poll_calls())
    pacing["on"] = True
    run("login", "--harness", "codex", "--status", out["login_id"], "--json")
    rc, st = run("login", "--harness", "codex", "--status", out["login_id"], "--json")
    pacing["on"] = False
    check("status: a poll inside the provider's interval is answered pending without asking the provider",
          st["state"] == "pending" and len(poll_calls()) == n + 1, str(st))
    provider["interval"] = 0

    provider.update(email="late@example.test", poll="pending")
    rc, out = run("login", "--harness", "codex", "--start", "--name", "late@example.test", "--json")
    late = os.path.join(m.store_dir("codex"), f".login-{out['login_id']}.json")
    doc = json.load(open(late)); doc["expires_at"] = time.time() - 5; json.dump(doc, open(late, "w"))
    n, notes_before = len(poll_calls()), len(notes)
    rc, st = run("login", "--harness", "codex", "--status", out["login_id"], "--json")
    check("status: expired once the code's lifetime has passed, without asking the provider",
          st["state"] == "expired" and len(poll_calls()) == n, str(st))
    check("status: expiry touches no notification sink", len(notes) == notes_before)
    rc, st = run("login", "--harness", "codex", "--status", out["login_id"], "--json")
    check("status: expired is sticky", st["state"] == "expired")

    provider.update(email="bad@example.test", poll="pending")
    rc, out = run("login", "--harness", "codex", "--start", "--name", "bad@example.test", "--no-notify", "--json")
    provider["poll"] = "broken"
    rc, st = run("login", "--harness", "codex", "--status", out["login_id"], "--json")
    check("status: a provider refusal other than not-yet is an error state", st["state"] == "error" and "500" in st.get("error", ""), str(st))
    rc, st = run("login", "--harness", "codex", "--status", out["login_id"], "--json")
    check("status: error is sticky", st["state"] == "error")

    provider.update(email="net@example.test", poll="pending")
    rc, out = run("login", "--harness", "codex", "--start", "--name", "net@example.test", "--no-notify", "--json")
    provider["poll"] = "offline"
    rc, st = run("login", "--harness", "codex", "--status", out["login_id"], "--json")
    check("status: a network blip keeps the flow pending (with a warning), it does not kill it",
          st["state"] == "pending" and st.get("warning"), str(st))

    provider.update(email="ex@example.test", poll="pending", exchange="bad")
    rc, out = run("login", "--harness", "codex", "--start", "--name", "ex@example.test", "--no-notify", "--json")
    provider["poll"] = "ready"
    rc, st = run("login", "--harness", "codex", "--status", out["login_id"], "--json")
    check("status: a rejected token exchange is an error state and stores nothing",
          st["state"] == "error" and not os.path.exists(os.path.join(m.store_dir("codex"), "ex_example.test.json")), str(st))
    provider["exchange"] = "ok"

    # ---- the id is data: never a path -----------------------------------------------------------------
    for bad in ("../x", "x/y", "", "ZZ", "a" * 31, "g" * 32, "..%2f"):
        rc, out = run("login", "--harness", "codex", "--status", bad, "--json")
        check(f"status: a malformed id is refused ({bad[:8]!r})", rc == 6, str(out)[:120])
    rc, out = run("login", "--harness", "codex", "--status", "0" * 32, "--json")
    check("status: an unknown id is refused, typed", rc == 6 and "unknown" in out["error"]["message"], str(out)[:160])

    # ---- housekeeping ---------------------------------------------------------------------------------
    old = os.path.join(m.store_dir("codex"), ".login-" + "1" * 32 + ".json")
    json.dump({"state": "pending"}, open(old, "w")); os.utime(old, (1, 1))
    provider.update(email="tidy@example.test", poll="pending")
    run("login", "--harness", "codex", "--start", "--name", "tidy@example.test", "--no-notify", "--json")
    check("start: an old finished or abandoned flow is swept", not os.path.exists(old))

    # ---- the blocking login is unchanged ----------------------------------------------------------------
    provider.update(email="block@example.test", poll="ready", exchange="ok")
    before = len(propagated)
    rc, out = run("login", "--harness", "codex", "--name", "block@example.test", "--no-notify", "--json")
    check("blocking login: still waits, stores, goes live and propagates, with the old result shape",
          rc == 0 and out["logged_in"] == "block_example.test" and out["identity"]["email"] == "block@example.test"
          and "captured_before_leaving" in out and out.get("propagated") and len(propagated) == before + 1, str(out)[:240])
    check("blocking login: provenance now names this host the writer", m.get_writer("codex", "block_example.test") == m.HOSTNAME)
    rc, out = run("login", "--harness", "codex", "--no-notify", "--json")
    check("blocking login: the sign-in gate still demands a name", rc == 6 and out["error"].get("reason") == "name_required")

    # ---- through the gateway -------------------------------------------------------------------------------
    def argv(scope, s):
        try:
            return m.gateway_argv(scope, s)
        except m.AuthError:
            return None

    check("gateway: control scope accepts login --start and forces --json",
          argv("control", "login --harness codex --start --name juju@example.test")
          == ["login", "--harness", "codex", "--start", "--name", "juju@example.test", "--json"])
    check("gateway: control scope accepts login --status <id>",
          argv("control", f"login --harness codex --status {login_id} --json") == ["login", "--harness", "codex", "--status", login_id, "--json"])
    check("gateway: read scope refuses login", argv("read", "login --harness codex --start") is None)
    check("gateway: a path in the id is refused before it reaches the verb", argv("control", "login --harness codex --status ../x") is None)
    os.environ["SSH_ORIGINAL_COMMAND"] = f"login --harness codex --status {login_id}"
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = m.main(["gateway", "--scope", "control"])
    check("gateway: a status poll runs end to end and answers JSON", rc == 0 and json.loads(buf.getvalue())["state"] == "ok", buf.getvalue()[:160])

print(f"\n{len(PASS)} passed, {len(FAIL)} failed")
sys.exit(1 if FAIL else 0)
