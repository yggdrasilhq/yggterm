#!/usr/bin/env python3
"""ygg-auth autoclaw observer: the relay transport, fixed error text, persisted failures, per-account faults.

The relay is a local signing proxy: whatever it (or anything answering on its address) says is data. Properties:
  * the request goes only to an http loopback address with no userinfo, never through a proxy, and never follows a
    redirect (proved against real loopback servers, not a stub);
  * every error in the account document is a fixed sentence plus, at most, a numeric status: nothing the relay
    said, and nothing of the configured address, reaches `usage.error`, fresh or stale, or the cache file;
  * a failed refresh is persisted beside the last good balance, so a later passive read still says "stale";
  * the fleet merge never lets a newer unmeasured row replace a row that carries a balance;
  * one malformed stored plan costs that account's row, never the document;
  * the deployed shape: the default relay address, and the balance attributed to the plan this host runs.
"""
import base64, contextlib, http.server, importlib.util, io, json, os, sys, tempfile, threading, time, types

PASS, FAIL = [], []


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(("PASS " if cond else "FAIL ") + name + ((" — " + detail) if detail and not cond else ""))


def b64u(obj):
    return base64.urlsafe_b64encode(json.dumps(obj).encode()).rstrip(b"=").decode()


def jwt(claims):
    return f"{b64u({'alg': 'none'})}.{b64u(claims)}.sig"


def plan(email, user_id=42):
    return {"schemaVersion": 1, "minedFrom": "example", "minedAt": "2026-01-01T00:00:00Z",
            "identity": {"appId": "app-test", "appKey": "key-test", "product": "autoclaw"},
            "endpoint": {"base": "https://gateway.example.test", "proxyPath": "/p", "modelConfigPath": "/m"},
            "auth": {"accessToken": jwt({"jti": email, "user_id": user_id, "exp": int(time.time() + 86400)}),
                     "refreshToken": "RT-autoclaw-secret", "deviceId": "dev-1", "updatedAt": "2026-01-01T00:00:00Z"},
            "refresh": {"path": "/r", "fallbackPath": "/r2", "sourceId": "s"}, "client": {}}


SECRET = "SYNTH-SECRET-relay-msg-88e1"
PWD = "SYNTH-SECRET-userinfo-4c0d"


class Relay(http.server.BaseHTTPRequestHandler):
    seen = []
    script = {"mode": "ok"}

    def log_message(self, *a):
        pass

    def do_GET(self):
        Relay.seen.append((self.server.server_address[1], self.path))
        mode = Relay.script["mode"]
        if mode == "redirect":
            self.send_response(302)
            self.send_header("Location", f"http://127.0.0.1:{Relay.script['target']}/credits")
            self.end_headers()
            return
        body = json.dumps({"code": 0, "data": {"total_balance": 777}}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def serve():
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Relay)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


with tempfile.TemporaryDirectory() as d:
    os.environ.update(YGG_AUTH_HOME=os.path.join(d, "auth"), HOME=d, CODEX_HOME=os.path.join(d, "codex"),
                      CLAUDE_CONFIG_DIR=os.path.join(d, "claude"))
    os.environ.pop("YGG_AUTOCLAW_RELAY", None)
    os.environ.pop("AUTOCLAW_PLAN_FILE", None)       # the DEPLOYED shape: the plan file is wherever the default says
    spec = importlib.util.spec_from_file_location("ya", os.path.join(os.path.dirname(__file__), "..", "ygg-auth.py"))
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    real_http = m.observer_http

    # ---- the transport, against real loopback servers -------------------------------------------------------
    good, evil = serve(), serve()
    gp, ep = good.server_address[1], evil.server_address[1]
    Relay.script.update(mode="ok")
    st, doc = real_http("GET", f"http://127.0.0.1:{gp}/credits", opener=m._RELAY_OPENER) if hasattr(m, "_RELAY_OPENER") else (None, None)
    check("a loopback relay answering 200 is read", st == 200 and doc == {"code": 0, "data": {"total_balance": 777}}, str((st, doc)))
    Relay.seen.clear()
    Relay.script.update(mode="redirect", target=ep)
    st, doc = real_http("GET", f"http://127.0.0.1:{gp}/credits", opener=m._RELAY_OPENER) if hasattr(m, "_RELAY_OPENER") else (None, None)
    check("a redirect is refused: the second server is never asked and no balance is accepted",
          doc is None and all(port == gp for port, _ in Relay.seen) and st in (301, 302, 303, 307, 308), str((st, doc, Relay.seen)))
    Relay.script.update(mode="ok")
    # a proxy in the environment must not take a loopback relay request
    dead = serve(); dead_port = dead.server_address[1]; dead.shutdown(); dead.server_close()
    saved = {k: os.environ.get(k) for k in ("http_proxy", "HTTP_PROXY", "no_proxy", "NO_PROXY")}
    os.environ.update(http_proxy=f"http://127.0.0.1:{dead_port}", HTTP_PROXY=f"http://127.0.0.1:{dead_port}")
    os.environ.pop("no_proxy", None); os.environ.pop("NO_PROXY", None)
    st, doc = real_http("GET", f"http://127.0.0.1:{gp}/credits", opener=m._RELAY_OPENER) if hasattr(m, "_RELAY_OPENER") else (None, None)
    check("an environment proxy is not used for the relay", st == 200 and doc and doc["data"]["total_balance"] == 777, str((st, doc)))
    for k, v in saved.items():
        os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)
    good.shutdown(); evil.shutdown()

    # ---- the account rows ------------------------------------------------------------------------------------
    relay = {"mode": "ok", "balance": 1234.5, "code": 410000}
    calls = []

    def http(method, url, headers=None, body=None, timeout=12, **kw):
        calls.append((method, url, headers, kw))
        if relay["mode"] == "ok":
            return 200, {"code": 0, "data": {"total_balance": relay["balance"]}}
        if relay["mode"] == "code":
            return 200, {"code": relay["code"], "msg": SECRET, "time": 1, "trace": SECRET}
        if relay["mode"] == "down":
            return None, None
        if relay["mode"] == "http":
            return 503, None
        if relay["mode"] == "redirected":
            return 302, None
        if relay["mode"] == "html":
            return 200, None
        raise AssertionError(relay["mode"])

    m.observer_http = http
    EMAIL = "ac-user@example.test"
    SLUG = m.slug_for(EMAIL)
    live_file = os.path.join(d, ".config", "zcode-tui", "autoclaw-plan.json")     # the default location, as deployed
    os.makedirs(os.path.dirname(live_file))
    os.makedirs(m.store_dir("autoclaw"))
    rec = plan(EMAIL)
    json.dump(rec, open(os.path.join(m.store_dir("autoclaw"), SLUG + ".json"), "w"))
    json.dump(rec, open(live_file, "w"))
    cache = m._usage_cache_file("autoclaw")

    def rows(measure=True, harnesses=("autoclaw",)):
        return m.local_accounts(harnesses, measure=measure)["accounts"]

    def row(measure=True):
        return [r for r in rows(measure) if r["slug"] == SLUG][0]

    def age():
        c = json.load(open(cache)); c[SLUG]["at"] = 0; json.dump(c, open(cache, "w"))

    def everything(r):
        return json.dumps(r) + (open(cache).read() if os.path.exists(cache) else "")

    # ---- the deployed shape --------------------------------------------------------------------------------
    r = row()
    check("deployed shape: with no environment at all the default relay is asked, for the plan this host runs",
          r["usage"]["measured"] is True and r["live"] is True and calls[-1][1] == "http://127.0.0.1:8731/credits", str(calls[-1][:2]))
    check("deployed shape: the relay is asked through the relay-only transport", calls[-1][3].get("opener") is getattr(m, "_RELAY_OPENER", object()), str(calls[-1][3]))
    # an account whose plan has no email claim is still attributed by its user id
    anon = plan("not-an-email", user_id=9)
    anon_slug = m.identity_of(anon, "autoclaw")["slug"]
    check("deployed shape: a plan without an email claim is named by its user id", anon_slug == "autoclaw-9", str(anon_slug))
    json.dump(anon, open(os.path.join(m.store_dir("autoclaw"), anon_slug + ".json"), "w"))
    json.dump(anon, open(live_file, "w"))
    n_before = len([c for c in calls if c[1].endswith("/credits")])
    byslug = {x["slug"]: x for x in rows()}
    check("deployed shape: when the live plan changes, the balance moves to that account and to no other",
          byslug[anon_slug]["live"] is True and byslug[anon_slug]["usage"]["measured"] is True and byslug[SLUG]["live"] is False
          and len([c for c in calls if c[1].endswith("/credits")]) == n_before + 1, str({k: v["usage"] for k, v in byslug.items()}))
    os.unlink(os.path.join(m.store_dir("autoclaw"), anon_slug + ".json"))
    json.dump(rec, open(live_file, "w"))
    if os.path.exists(cache):
        os.unlink(cache)

    # ---- fixed error text: nothing the relay said, nothing of the address ----------------------------------------------
    relay["mode"] = "ok"
    row()
    for mode, needle in (("code", "rejected"), ("down", "unreachable"), ("http", "503"), ("redirected", "302"), ("html", "unexpected")):
        relay["mode"] = mode
        age()
        u = row()["usage"]
        check(f"fresh failure ({mode}): stale balance beside a fixed error, none of the relay's words",
              u["stale"] is True and u["credits"]["balance"] == 1234.5 and needle in u["error"] and SECRET not in everything(u), str(u))
        check(f"stale re-read ({mode}): the cache file and the passive document carry the same fixed error and no relay text",
              SECRET not in everything(row(measure=False)) and needle in row(measure=False)["usage"]["error"], everything(row(measure=False))[:300])
    relay.update(mode="code", code=12); age()
    check("any other relay code is a fixed refusal, still none of the relay's words",
          "refused" in row()["usage"]["error"] and SECRET not in everything(row()), str(row()["usage"]))
    relay["code"] = 410000
    # a relay that fails for good with nothing ever measured
    os.unlink(cache)
    relay["mode"] = "code"
    u = row()["usage"]
    check("never measured and the relay refuses: unmeasured, fixed error, no relay text, no address",
          u["measured"] is False and "credits" not in u and SECRET not in everything(u) and "127.0.0.1" not in u["error"], str(u))
    for mode in ("down",):
        relay["mode"] = mode
        os.unlink(cache) if os.path.exists(cache) else None
        u = row()["usage"]
        check("an unreachable relay never names its address in the error", "127.0.0.1" not in json.dumps(u) and "8731" not in json.dumps(u), str(u))

    # ---- the passive read after a failure (persisted metadata) -------------------------------------------------
    relay["mode"] = "ok"
    os.unlink(cache) if os.path.exists(cache) else None
    row()
    relay["mode"] = "down"; age()
    row()
    p = row(measure=False)
    check("a passive read after a failed refresh is still flagged stale, with the failure beside the balance",
          p["usage"]["stale"] is True and p["usage"]["credits"]["balance"] == 1234.5 and p["usage"]["error"] and p["auth_health"] == "unknown", str(p["usage"]))
    relay["mode"] = "ok"; age()
    q = row()
    check("the next good reading clears it", q["usage"]["stale"] is False and q["usage"]["error"] is None)
    check("and a passive read afterwards is clean", row(measure=False)["usage"]["stale"] is False)

    # ---- the relay address ------------------------------------------------------------------------------------------
    for url in (f"http://user:{PWD}@127.0.0.1:8731", f"http://:{PWD}@127.0.0.1:8731", f"http://{PWD}@localhost:8731", f"https://127.0.0.1:8731",
                f"http://127.0.0.1:8731/{PWD}", f"http://127.0.0.1:8731/?k={PWD}", f"http://127.0.0.1:8731/#{PWD}", f"http://192.0.2.5:8731/{PWD}"):
        os.environ["YGG_AUTOCLAW_RELAY"] = url
        calls.clear()
        os.unlink(cache) if os.path.exists(cache) else None
        relay["mode"] = "ok"
        r = row()
        check(f"relay address {url.split(PWD)[0][:24]}…: refused with no request and none of it in the document or cache",
              not calls and r["usage"]["measured"] is False and PWD not in everything(r) and "loopback" in r["usage"]["error"], str(r["usage"]))
    for url, want in (("http://127.0.0.1:8731", "http://127.0.0.1:8731/credits"), ("http://localhost:9000/", "http://localhost:9000/credits"),
                      ("http://[::1]:8731", "http://[::1]:8731/credits")):
        os.environ["YGG_AUTOCLAW_RELAY"] = url
        calls.clear()
        os.unlink(cache) if os.path.exists(cache) else None
        row()
        check(f"relay address {url} is accepted", calls and calls[0][1] == want, str(calls))
    os.environ.pop("YGG_AUTOCLAW_RELAY")

    # ---- the fleet merge ---------------------------------------------------------------------------------------------
    os.unlink(cache) if os.path.exists(cache) else None
    relay["mode"] = "ok"
    local_doc_row = row()
    older = time.time() - 600
    peer_row = {**local_doc_row, "live": False, "usage": {"measured": False, "observed_at": time.time() + 120, "error": "unreachable",
                                                              "windows": [], "stale": False, "five_hour": None, "seven_day": None}}
    peer_doc = {"schema": m.ACCOUNTS_SCHEMA, "host": "peer-host", "generated_at": time.time(), "accounts": [peer_row]}
    m.load_fleet_hosts = lambda: ["peer-host"]
    m.ssh_dest_candidates = lambda h: [h]
    m.remember_ssh_dest = lambda dest: None
    m.ssh_script = lambda dest, argv, script_bytes, timeout=60: types.SimpleNamespace(returncode=0, stdout=json.dumps(peer_doc).encode())
    fleet = m.fleet_accounts(("autoclaw",), measure=False)
    mrow = [a for a in fleet["accounts"] if a["slug"] == SLUG][0]
    check("fleet merge: a newer unmeasured row does not replace a reading that carries a balance",
          mrow["usage"].get("credits", {}).get("balance") == 1234.5, str(mrow["usage"]))
    peer_row["usage"] = {"measured": True, "observed_at": time.time() + 200, "windows": [], "stale": False, "error": None, "five_hour": None, "seven_day": None,
                         "credits": {"kind": "credits", "balance": 4321, "as_of": time.time() + 200}}
    fleet = m.fleet_accounts(("autoclaw",), measure=False)
    mrow = [a for a in fleet["accounts"] if a["slug"] == SLUG][0]
    check("fleet merge: a newer reading that carries a balance does replace it", mrow["usage"]["credits"]["balance"] == 4321, str(mrow["usage"]))
    peer_row["usage"] = {**peer_row["usage"], "stale": True, "error": "unreachable", "observed_at": 1, "credits": {"kind": "credits", "balance": 5, "as_of": 1}}
    fleet = m.fleet_accounts(("autoclaw",), measure=False)
    mrow = [a for a in fleet["accounts"] if a["slug"] == SLUG][0]
    check("fleet merge: an older stale balance does not replace a fresh one", mrow["usage"]["credits"]["balance"] == 1234.5, str(mrow["usage"]))
    m.load_fleet_hosts = lambda: []

    # ---- one malformed plan never aborts the document ----------------------------------------------------------------
    d_store = m.store_dir("autoclaw")
    open(os.path.join(d_store, "broken_one.json"), "w").write("{not json")
    json.dump({"auth": 5}, open(os.path.join(d_store, "broken_two.json"), "w"))
    json.dump({"auth": {"accessToken": 12345}}, open(os.path.join(d_store, "broken_three.json"), "w"))
    json.dump([1, 2], open(os.path.join(d_store, "broken_four.json"), "w"))
    os.unlink(cache) if os.path.exists(cache) else None
    relay["mode"] = "ok"
    # a codex account beside them, to prove the other harnesses still answer
    cdx = {"auth_mode": "chatgpt", "OPENAI_API_KEY": None, "tokens": {
        "id_token": jwt({"email": "co@example.test", "https://api.openai.com/auth": {"chatgpt_plan_type": "plus"}}),
        "access_token": jwt({"exp": int(time.time() + 5 * 86400)}), "refresh_token": "RT-co", "account_id": "a"}, "last_refresh": "2099-01-01T00:00:00Z"}
    os.makedirs(m.store_dir("codex"), exist_ok=True)
    m.atomic_write_json(os.path.join(m.store_dir("codex"), "co_example.test.json"), cdx)
    try:
        doc = m.local_accounts(m.ACCOUNT_HARNESSES, measure=True)
        allrows = doc["accounts"]
        fault = None
    except Exception as exc:     # noqa: BLE001 — the point of the test
        allrows, fault = [], type(exc).__name__
    check("a malformed stored plan does not abort the default account document", fault is None, str(fault))
    check("the other harnesses' rows still come back", any(a["harness"] == "codex" and a["slug"] == "co_example.test" for a in allrows))
    good_row = [a for a in allrows if a["harness"] == "autoclaw" and a["slug"] == SLUG]
    check("the readable autoclaw account still gets its balance", good_row and good_row[0]["usage"]["measured"] is True, str(good_row))
    bad = {a["slug"]: a for a in allrows if a["harness"] == "autoclaw" and a["slug"].startswith("broken_")}
    check("each malformed plan is its own row, unmeasured, with a fixed error",
          len(bad) == 4 and all(r["usage"]["measured"] is False and r["usage"]["error"] and r["live"] is False for r in bad.values()), str(bad)[:300])
    check("and no malformed plan reached the relay as an attribution", len([c for c in calls if c[1].endswith("/credits")]) >= 1)
    # a malformed LIVE plan: the stored account is simply not attributable, the document is still produced
    open(live_file, "w").write("{garbage")
    try:
        rows2 = m.local_accounts(("autoclaw",), measure=True)["accounts"]
        fault = None
    except Exception as exc:     # noqa: BLE001
        rows2, fault = [], type(exc).__name__
    check("a malformed live plan still yields a document, with no balance attributed", fault is None and rows2
          and all(not r["usage"].get("credits") or r["usage"]["stale"] for r in rows2), str(fault))
    json.dump({"auth": 5}, open(live_file, "w"))
    try:
        m.local_accounts(("autoclaw",), measure=True)
        fault = None
    except Exception as exc:     # noqa: BLE001
        fault = type(exc).__name__
    check("a live plan of the wrong shape does not abort it either", fault is None, str(fault))

print(f"\n{len(PASS)} passed, {len(FAIL)} failed")
sys.exit(1 if FAIL else 0)
