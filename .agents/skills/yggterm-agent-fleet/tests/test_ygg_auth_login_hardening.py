#!/usr/bin/env python3
"""ygg-auth login: the provider boundary, the resumable finalization, and where the user code may live.

Four properties of the codex device login, blocking and stepped:
  * nothing the provider says about a failure (an HTTP reason phrase, a transport message, a body) leaves the
    process: not into the flow file, not into the returned document, not into a notification;
  * a malformed device-code, poll or token reply is a typed, sanitized error, never an untyped exception;
  * the grant is stored once, and a failure AFTER it is stored (clearing the forget marker, telling the fleet)
    is retried by the next status call without exchanging the code again; `ok` is published only when finished;
  * the stepped flow's user code lives in the UI response and the pending flow file only, is deleted when the
    flow ends, and is never handed to a notification sink.
The provider is stubbed; nothing here touches the real network or the real ~/.ygg.
"""
import base64, contextlib, importlib.util, io, json, os, sys, tempfile, time, urllib.error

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


SECRET = "SYNTH-SECRET-reason-7f3a"      # a synthetic marker standing in for provider-controlled text
USER_CODE = "WXYZ-9876"

with tempfile.TemporaryDirectory() as d:
    os.environ.update(YGG_AUTH_HOME=os.path.join(d, "auth"), HOME=d, CODEX_HOME=os.path.join(d, "codex"),
                      CLAUDE_CONFIG_DIR=os.path.join(d, "claude"))
    spec = importlib.util.spec_from_file_location("ya", os.path.join(os.path.dirname(__file__), "..", "ygg-auth.py"))
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)

    P = {"usercode": "ok", "poll": "pending", "exchange": "ok", "interval": 1, "email": "hard@example.test"}
    calls = []

    def urlopen(req, timeout=None):
        url = req.full_url
        calls.append(url)
        if url.endswith("/deviceauth/usercode"):
            mode = P["usercode"]
            if mode == "urlerror":
                raise urllib.error.URLError(SECRET)
            if mode == "http":
                raise urllib.error.HTTPError(url, 503, SECRET, {}, None)
            if mode == "list":
                return FakeResp(b"[]")
            if mode == "string":
                return FakeResp(b'"just text"')
            if mode == "badjson":
                return FakeResp(b"<html>" + SECRET.encode())
            body = {"device_auth_id": "dev-auth-9", "user_code": USER_CODE, "interval": P["interval"]}
            if mode == "no-id":
                body.pop("device_auth_id")
            if mode == "int-code":
                body["user_code"] = 12345
            if mode == "empty-code":
                body["user_code"] = ""
            if mode == "list-id":
                body["device_auth_id"] = ["x"]
            if mode == "long-code":
                body["user_code"] = "A" * 5000
            if mode == "ctl-code":
                body["user_code"] = "AB\x1b[31mCD"
            if mode == "no-interval":
                body.pop("interval")
            return FakeResp(json.dumps(body).encode())
        if url.endswith("/deviceauth/token"):
            mode = P["poll"]
            if mode == "pending":
                raise urllib.error.HTTPError(url, 403, SECRET, {}, None)
            if mode == "http":
                raise urllib.error.HTTPError(url, 500, SECRET, {}, None)
            if mode == "offline":
                raise urllib.error.URLError(SECRET)
            if mode == "list":
                return FakeResp(b"[]")
            if mode == "number":
                return FakeResp(b"7")
            return FakeResp(json.dumps({"authorization_code": "AC-9", "code_challenge": "cc", "code_verifier": "cv"}).encode())
        if url.endswith("/oauth/token"):
            mode = P["exchange"]
            if mode == "http":
                raise urllib.error.HTTPError(url, 400, SECRET, {}, None)
            if mode == "urlerror":
                raise urllib.error.URLError(SECRET)
            if mode == "list":
                return FakeResp(b"[]")
            if mode == "badjson":
                return FakeResp(b"not json " + SECRET.encode())
            if mode == "non-string":
                return FakeResp(json.dumps({"access_token": 1, "refresh_token": ["r"], "id_token": {"a": 1}}).encode())
            return FakeResp(json.dumps({
                "access_token": jwt({"exp": int(time.time() + 9 * 86400)}), "refresh_token": "RT-hard",
                "id_token": jwt({"email": P["email"],
                                 "https://api.openai.com/auth": {"chatgpt_plan_type": "plus", "chatgpt_account_id": "acct-9"}})}).encode())
        raise AssertionError("unexpected url " + url)

    m.urllib.request.urlopen = urlopen
    sink, propagated = [], []
    m._msgboard_post = lambda args: (sink.append(list(args)) or "card-1")
    m.fleet_propagate = lambda harness, slug=None, *a, **k: (propagated.append((harness, slug)) or [{"host": "peer", "state": "synced"}])
    m.stop_codex_daemons = lambda home, *a, **k: []
    m.time.sleep = lambda s: None
    err_buf = io.StringIO()

    def run(*argv):
        buf, eb = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(eb):
            try:
                rc = m.main(list(argv))
            except Exception as exc:     # an untyped exception reaching the caller is itself the failure under test
                return -1, {"UNTYPED": type(exc).__name__}
        err_buf.write(eb.getvalue())
        text = buf.getvalue()
        try:
            return rc, json.loads(text)
        except ValueError:
            pass
        try:
            return rc, json.loads(text[text.index("\n{") + 1:])
        except ValueError:
            return rc, text

    def flows():
        directory = m.store_dir("codex")
        return sorted(os.path.join(directory, f) for f in os.listdir(directory) if f.startswith(".login-") and f.endswith(".json")) \
            if os.path.isdir(directory) else []

    def flow_text(lid=None):
        return "".join(open(p).read() for p in flows() if lid is None or lid in p)

    def start(name):
        P.update(usercode="ok")
        rc, out = run("login", "--harness", "codex", "--start", "--force", "--name", name, "--json")
        assert rc == 0, out
        return out["login_id"]

    def status(login_id):
        for p in flows():     # the provider's own pacing is not under test here
            doc = json.load(open(p))
            if doc.get("last_polled_at"):
                doc["last_polled_at"] = 0
                json.dump(doc, open(p, "w"))
        return run("login", "--harness", "codex", "--status", login_id, "--json")

    def everything(*docs):
        return json.dumps(docs, default=str) + flow_text() + err_buf.getvalue() + json.dumps(sink)

    # ---- finding: the provider's words never leave the process ---------------------------------------
    lid = start("hard@example.test")
    P["poll"] = "ready"; P["exchange"] = "http"
    rc, st = status(lid)
    check("a rejected exchange is an error state with a fixed message and the numeric status",
          st.get("state") == "error" and st.get("error") == "token exchange failed: HTTP 400", str(st))
    check("the exchange failure text reaches no sink: flow file, returned document, stderr, notification",
          SECRET not in everything(st), everything(st)[:200])
    rc, again = status(lid)
    check("the error is sticky and still clean", again.get("state") == "error" and SECRET not in everything(again))
    check("a stepped flow never posts to a notification sink", sink == [], str(sink))

    for mode in ("urlerror", "badjson", "list", "non-string"):
        lid = start("hard@example.test")
        P["poll"] = "ready"; P["exchange"] = mode
        rc, st = status(lid)
        check(f"exchange {mode}: an error state, typed and sanitized", st.get("state") == "error" and SECRET not in everything(st)
              and isinstance(st.get("error"), str) and st["error"].startswith("token exchange"), str(st))
        check(f"exchange {mode}: nothing was stored", not os.path.exists(os.path.join(m.store_dir("codex"), "hard_example.test.json")))

    lid = start("hard@example.test")
    P["poll"] = "http"
    rc, st = status(lid)
    check("a poll refusal is an error with the numeric status only",
          st.get("state") == "error" and st.get("error") == "device poll failed: HTTP 500" and SECRET not in everything(st), str(st))
    lid = start("hard@example.test")
    P["poll"] = "offline"
    rc, st = status(lid)
    check("a network blip on poll stays pending with a fixed warning and none of the transport's words",
          st.get("state") == "pending" and st.get("warning") and SECRET not in everything(st), str(st))
    for mode in ("list", "number"):
        P["poll"] = mode
        rc, st = status(lid)
        check(f"a malformed poll reply ({mode}) is not an untyped exception and keeps the flow alive",
              rc == 0 and st.get("state") == "pending" and "UNTYPED" not in st, str(st))
    P["poll"] = "pending"

    # the blocking login: same boundary
    for ex in ("http", "urlerror", "badjson"):
        P.update(usercode="ok", poll="ready", exchange=ex)
        rc, out = run("login", "--harness", "codex", "--force", "--name", "hard@example.test", "--no-notify", "--json")
        check(f"blocking login, exchange {ex}: typed error and no provider text in it", rc == 5 and SECRET not in json.dumps(out), str(out)[:200])
    P.update(usercode="http", poll="ready", exchange="ok")
    rc, out = run("login", "--harness", "codex", "--force", "--name", "hard@example.test", "--no-notify", "--json")
    check("blocking login, device-code request refused: fixed message with the status", rc == 5 and SECRET not in json.dumps(out)
          and "HTTP 503" in out["error"]["message"], str(out)[:200])
    P.update(usercode="urlerror")
    rc, out = run("login", "--harness", "codex", "--force", "--name", "hard@example.test", "--no-notify", "--json")
    check("blocking login, device-code transport failure: nothing from the transport", rc == 5 and SECRET not in json.dumps(out), str(out)[:200])
    P.update(poll="http", usercode="ok")
    rc, out = run("login", "--harness", "codex", "--force", "--name", "hard@example.test", "--no-notify", "--json")
    check("blocking login, poll refused: numeric status only", rc == 5 and SECRET not in json.dumps(out) and "HTTP 500" in out["error"]["message"], str(out)[:200])

    # ---- finding: a malformed device-code reply is a typed error from --start ---------------------------
    for mode in ("list", "string", "badjson", "no-id", "int-code", "empty-code", "list-id", "long-code", "ctl-code", "urlerror", "http"):
        P.update(usercode=mode, interval=1)
        before = flows()
        rc, out = run("login", "--harness", "codex", "--start", "--force", "--name", "hard@example.test", "--json")
        check(f"start, device-code reply {mode}: a typed error in JSON, nothing persisted",
              rc == 5 and out.get("outcome") == "error" and "UNTYPED" not in out and SECRET not in json.dumps(out) and flows() == before, f"{rc} {out}")
    for bad in ("soon", None, True, [5], {"s": 5}, float("nan"), -3, 10 ** 30, "5; rm"):
        P.update(usercode="ok", interval=bad)
        rc, out = run("login", "--harness", "codex", "--start", "--force", "--name", "hard@example.test", "--json")
        if bad in (-3, 10 ** 30):
            ok = rc == 0 and 1 <= out["interval"] <= 60
            check(f"start, interval {bad!r}: accepted and clamped into [1, 60]", ok, f"{rc} {out}")
        elif bad is None:
            check("start, interval null: the default interval", rc == 0 and out["interval"] == m.POLL_INTERVAL_SECONDS, f"{rc} {out}")
        else:
            check(f"start, interval {bad!r}: a typed error, not an exception", rc == 5 and "UNTYPED" not in out, f"{rc} {out}")
    P.update(usercode="ok", interval="7")
    rc, out = run("login", "--harness", "codex", "--start", "--force", "--name", "hard@example.test", "--json")
    check("start, interval as a numeric string (the provider's own habit): accepted", rc == 0 and out["interval"] == 7, f"{rc} {out}")
    P.update(usercode="no-interval")
    rc, out = run("login", "--harness", "codex", "--start", "--force", "--name", "hard@example.test", "--json")
    check("start, no interval at all: the default", rc == 0 and out["interval"] == m.POLL_INTERVAL_SECONDS, f"{rc} {out}")
    P.update(interval=1)

    # ---- finding: finalization is resumable; ok only when it has finished -----------------------------------
    P.update(usercode="ok", poll="pending", exchange="ok", email="fin@example.test")
    lid = start("fin@example.test")
    m._set_forgotten("codex", "fin_example.test")
    real_forgotten, real_propagate = m._set_forgotten, m.fleet_propagate
    boom = {"on": True}

    def flaky_forgotten(harness, slug, clear=False):
        if boom["on"]:
            raise OSError("synthetic finalization failure " + SECRET)
        return real_forgotten(harness, slug, clear=clear)

    m._set_forgotten = flaky_forgotten
    P["poll"] = "ready"
    exch = lambda: len([c for c in calls if c.endswith("/oauth/token")])
    n_ex, n_prop = exch(), len(propagated)
    rc, st = status(lid)
    check("a failure after the grant is stored does not publish ok", st.get("state") == "pending" and rc == 0, str(st))
    check("the pending answer says the login is stored and finalization will retry, in fixed words, with no code",
          st.get("stage") == "finalizing" and st.get("warning") and SECRET not in everything(st) and "user_code" not in st and USER_CODE not in flow_text(lid) + json.dumps(st), str(st))
    check("the grant WAS stored and went live", os.path.exists(os.path.join(m.store_dir("codex"), "fin_example.test.json"))
          and os.path.exists(os.path.join(d, "codex", "auth.json")))
    disk = flow_text(lid)
    check("the resumable state holds no token, no device id and no user code",
          not any(t in disk for t in ("RT-hard", "access_token", "refresh_token", "id_token", "dev-auth-9", USER_CODE)))
    n_poll = len([c for c in calls if c.endswith("/deviceauth/token")])
    rc, st = status(lid)
    check("a retry while the failure persists stays pending", st.get("state") == "pending" and st.get("stage") == "finalizing", str(st))
    rc, plain = run("login", "--harness", "codex", "--status", lid)
    check("the plain-text form of a finalizing flow prints no code and does not crash",
          rc == 0 and isinstance(plain, str) and "finishing up" in plain and USER_CODE not in plain, str(plain)[:200])
    boom["on"] = False
    rc, st = status(lid)
    check("the next status call finishes the finalization and publishes ok", st.get("state") == "ok" and st.get("logged_in") == "fin_example.test", str(st))
    check("finalization cleared the forget marker", "fin_example.test" not in m.load_forgotten("codex"))
    check("the retry did not exchange the code again and did not poll the provider again",
          exch() == n_ex + 1 and len([c for c in calls if c.endswith("/deviceauth/token")]) == n_poll)
    check("the fleet was told exactly once, after finalization", len(propagated) == n_prop + 1 and st.get("propagated"), str(propagated))
    rc, st2 = status(lid)
    check("ok is sticky and repeats without more work", st2.get("state") == "ok" and exch() == n_ex + 1 and len(propagated) == n_prop + 1)

    # the same, with the propagate step as the failing one
    P.update(poll="pending", email="prop@example.test")
    lid = start("prop@example.test")
    P["poll"] = "ready"
    n_ex = exch()
    flaky = {"on": True}

    def flaky_propagate(harness, slug=None, *a, **k):
        if flaky["on"]:
            raise m.AuthError(5, "synthetic propagate failure " + SECRET)
        return real_propagate(harness, slug, *a, **k)

    m.fleet_propagate = flaky_propagate
    rc, st = status(lid)
    check("a propagate failure also holds ok back, and none of its words are kept",
          st.get("state") == "pending" and st.get("stage") == "finalizing" and SECRET not in everything(st), str(st))
    flaky["on"] = False
    rc, st = status(lid)
    check("and the retry completes it without a second exchange", st.get("state") == "ok" and exch() == n_ex + 1, str(st))
    m._set_forgotten, m.fleet_propagate = real_forgotten, real_propagate

    # ---- finding: the user code lives only in the UI response and the pending flow --------------------------
    P.update(poll="pending", email="code@example.test", usercode="ok")
    sink.clear()
    rc, out = run("login", "--harness", "codex", "--start", "--force", "--name", "code@example.test", "--json")
    lid = out["login_id"]
    check("start (notifications not disabled): the code is in the UI response", out.get("user_code") == USER_CODE)
    check("start: the code is in the pending flow file", USER_CODE in flow_text())
    check("start: no notification sink was handed the code, or anything", sink == [], str(sink))
    rc, st = status(lid)
    check("status while pending still shows the code", st.get("user_code") == USER_CODE)
    P["poll"] = "ready"
    rc, st = status(lid)
    check("completion: the response and the flow file no longer carry the code",
          st.get("state") == "ok" and "user_code" not in st and USER_CODE not in flow_text(lid), str(st))
    check("completion: still no sink was used", sink == [], str(sink))

    P.update(poll="pending", email="exp@example.test")
    lid = start("exp@example.test")
    path = [p for p in flows() if lid in p][0]
    doc = json.load(open(path)); doc["expires_at"] = time.time() - 5; json.dump(doc, open(path, "w"))
    rc, st = status(lid)
    check("expiry: the code is gone from the response and the flow file",
          st.get("state") == "expired" and "user_code" not in st and USER_CODE not in open(path).read(), str(st))
    P.update(poll="http", email="err@example.test")
    lid = start("err@example.test")
    rc, st = status(lid)
    check("error: the code is gone from the response and the flow file",
          st.get("state") == "error" and "user_code" not in st and USER_CODE not in flow_text(lid), str(st))
    check("the code was never in a notification across the whole run", USER_CODE not in json.dumps(sink))

    # the old private-integration helpers do not exist in the stepped path any more
    check("the stepped path has no notification helper of its own", not hasattr(m, "_device_card") and not hasattr(m, "_login_close_card"))

print(f"\n{len(PASS)} passed, {len(FAIL)} failed")
sys.exit(1 if FAIL else 0)
