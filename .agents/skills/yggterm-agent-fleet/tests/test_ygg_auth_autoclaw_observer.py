#!/usr/bin/env python3
"""ygg-auth autoclaw observer: the plan's wallet CREDIT balance appears in the account document.

Autoclaw's metric is a credit balance (a number), not rate-limit windows. The balance is read from a local
signing relay (`GET /credits` -> {"code":0,"data":{"total_balance":N}}); the relay is loopback-only and fails
while the account token is mid-rotation, so the last good reading is kept and re-served stale. The network is
stubbed; nothing here touches a real relay or the real ~/.ygg.
"""
import base64, contextlib, importlib.util, io, json, os, sys, tempfile, time

PASS, FAIL = [], []


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(("PASS " if cond else "FAIL ") + name + ((" — " + detail) if detail and not cond else ""))


def b64u(obj):
    return base64.urlsafe_b64encode(json.dumps(obj).encode()).rstrip(b"=").decode()


def jwt(claims):
    return f"{b64u({'alg': 'none'})}.{b64u(claims)}.sig"


def plan(email, user_id=42):
    """A mined autoclaw plan record, with the claim shapes identity_of() reads."""
    return {"schemaVersion": 1, "minedFrom": "example", "minedAt": "2026-01-01T00:00:00Z",
            "identity": {"appId": "app-test", "appKey": "key-test", "product": "autoclaw"},
            "endpoint": {"base": "https://gateway.example.test", "proxyPath": "/p", "modelConfigPath": "/m"},
            "auth": {"accessToken": jwt({"jti": email, "user_id": user_id, "exp": int(time.time() + 86400)}),
                     "refreshToken": "RT-autoclaw-secret", "deviceId": "dev-1", "updatedAt": "2026-01-01T00:00:00Z"},
            "refresh": {"path": "/r", "fallbackPath": "/r2", "sourceId": "s"}, "client": {}}


with tempfile.TemporaryDirectory() as d:
    live_file = os.path.join(d, "autoclaw-plan.json")
    os.environ.update(YGG_AUTH_HOME=os.path.join(d, "auth"), HOME=d, AUTOCLAW_PLAN_FILE=live_file,
                      CODEX_HOME=os.path.join(d, "codex"), CLAUDE_CONFIG_DIR=os.path.join(d, "claude"))
    os.environ.pop("YGG_AUTOCLAW_RELAY", None)
    spec = importlib.util.spec_from_file_location("ya", os.path.join(os.path.dirname(__file__), "..", "ygg-auth.py"))
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)

    relay = {"mode": "ok", "balance": 1234.5}
    calls = []

    def http(method, url, headers=None, body=None, timeout=12, **kw):
        calls.append((method, url, headers))
        if not url.endswith("/credits"):
            return 404, None
        if relay["mode"] == "ok":
            return 200, {"code": 0, "data": {"total_balance": relay["balance"]}}
        if relay["mode"] == "login":
            return 200, {"code": 410000, "msg": "Please log in to continue.", "time": 1, "trace": "t"}
        if relay["mode"] == "down":
            return None, None
        if relay["mode"] == "html":
            return 200, None
        if relay["mode"] == "no-number":
            return 200, {"code": 0, "data": {"total_balance": "plenty"}}
        if relay["mode"] == "bool":
            return 200, {"code": 0, "data": {"total_balance": True}}
        if relay["mode"] == "http500":
            return 500, {"code": 0}
        raise AssertionError(relay["mode"])

    m.observer_http = http

    EMAIL = "ac-user@example.test"
    SLUG = m.slug_for(EMAIL)
    rec = plan(EMAIL)
    os.makedirs(m.store_dir("autoclaw"))
    json.dump(rec, open(os.path.join(m.store_dir("autoclaw"), SLUG + ".json"), "w"))
    json.dump(rec, open(live_file, "w"))

    def row(measure=True):
        rows = m.local_accounts(("autoclaw",), measure=measure)["accounts"]
        assert len(rows) == 1, rows
        return rows[0]

    # ---- registration -----------------------------------------------------------------------------
    check("autoclaw is an account harness and an observer", "autoclaw" in m.ACCOUNT_HARNESSES and "autoclaw" in m.OBSERVERS)
    check("capabilities: autoclaw measures quota (as credits)", m.capabilities("autoclaw")["quota_measurement"] is True)

    # ---- the row ----------------------------------------------------------------------------------
    r = row(measure=False)
    check("without --measure nothing touches the network and the row is unmeasured", not calls and r["usage"]["measured"] is False)
    check("the row names the account from the plan's own claims",
          r["harness"] == "autoclaw" and r["slug"] == SLUG and r["email"] == EMAIL and r["plan"] == "autoclaw-credits" and r["live"] is True, str(r))
    r = row()
    u = r["usage"]
    check("measure: the relay's balance becomes usage.credits",
          u["measured"] is True and u["credits"]["kind"] == "credits" and u["credits"]["balance"] == 1234.5
          and abs(u["credits"]["as_of"] - time.time()) < 30, str(u))
    check("measure: a credit balance has no windows", u["windows"] == [] and u["five_hour"] is None and u["seven_day"] is None)
    check("measure: the document says the account is fine", r["auth_health"] == "ok" and u["stale"] is False and u["error"] is None)
    check("measure: asked the loopback relay's /credits, with no credential",
          calls[-1][:2] == ("GET", "http://127.0.0.1:8731/credits") and not (calls[-1][2] or {}).get("Authorization"), str(calls[-1]))
    blob = json.dumps(m.local_accounts(("autoclaw",), measure=False))
    check("the document holds no token or refresh grant", not any(t in blob for t in ("RT-autoclaw-secret", "accessToken", "refreshToken")))
    n = len(calls)
    row()
    check("a second measure inside the TTL is served from the cache", len(calls) == n)

    # ---- failures keep the last good reading ----------------------------------------------------------
    cache = m._usage_cache_file("autoclaw")
    def age_cache():
        c = json.load(open(cache)); c[SLUG]["at"] = 0; json.dump(c, open(cache, "w"))
    relay["mode"] = "login"; age_cache()
    r = row(); u = r["usage"]
    check("a relay failure re-serves the last good balance, stale, with the error beside it",
          u["stale"] is True and u["credits"]["balance"] == 1234.5 and "rejected" in u["error"] and "log in" not in u["error"], str(u))
    check("a stale reading is unknown health, not a lost login", r["auth_health"] == "unknown", r["auth_health"])
    relay.update(mode="ok", balance=99); age_cache()
    u = row()["usage"]
    check("the next good reading replaces the stale one", u["stale"] is False and u["credits"]["balance"] == 99 and u["error"] is None, str(u))
    relay["balance"] = 0; age_cache()
    check("a zero balance is a measurement, not an absence", row()["usage"]["credits"]["balance"] == 0 and row()["usage"]["measured"] is True)

    # ---- never measured: honest, never a guess -------------------------------------------------------------
    os.unlink(cache)
    for mode, needle in (("down", "unreachable"), ("login", "rejected"), ("html", "unexpected"), ("no-number", "unexpected"),
                         ("bool", "unexpected"), ("http500", "500")):
        relay["mode"] = mode
        u = row()["usage"]
        check(f"relay {mode}: unmeasured with an honest error and no balance",
              u["measured"] is False and "credits" not in u and needle in u["error"], str(u))
        if os.path.exists(cache):
            os.unlink(cache)
    r = row()
    check("an unreachable relay leaves health unknown", r["auth_health"] == "unknown")

    # ---- the relay URL ------------------------------------------------------------------------------
    relay["mode"] = "ok"
    for url, want in (("http://localhost:9000", "http://localhost:9000/credits"), ("http://[::1]:8731/", "http://[::1]:8731/credits"),
                      ("http://127.0.0.2:1", "http://127.0.0.2:1/credits")):
        os.environ["YGG_AUTOCLAW_RELAY"] = url
        calls.clear()
        if os.path.exists(cache):
            os.unlink(cache)
        row()
        check(f"YGG_AUTOCLAW_RELAY {url} is used", calls and calls[0][1] == want, str(calls))
    for url in ("http://192.0.2.5:8731", "http://example.com", "https://127.0.0.1.example.com", "http://127.0.0.1@evil.example.com/",
                "ftp://127.0.0.1", "127.0.0.1:8731", ""):
        os.environ["YGG_AUTOCLAW_RELAY"] = url
        calls.clear()
        if os.path.exists(cache):
            os.unlink(cache)
        u = row()["usage"]
        if url == "":
            check("an empty YGG_AUTOCLAW_RELAY falls back to the default", calls and calls[0][1] == "http://127.0.0.1:8731/credits")
            continue
        check(f"a non-loopback relay is refused without a request ({url})",
              not calls and u["measured"] is False and "loopback" in u["error"], str(u))
    os.environ.pop("YGG_AUTOCLAW_RELAY")

    # ---- whose balance is it ---------------------------------------------------------------------------------
    other = "other-user@example.test"
    json.dump(plan(other, user_id=7), open(os.path.join(m.store_dir("autoclaw"), m.slug_for(other) + ".json"), "w"))
    if os.path.exists(cache):
        os.unlink(cache)
    calls.clear()
    rows = {x["slug"]: x for x in m.local_accounts(("autoclaw",), measure=True)["accounts"]}
    check("the relay's balance goes to the account whose plan this host runs, and to no other",
          rows[SLUG]["usage"]["measured"] is True and rows[m.slug_for(other)]["usage"]["measured"] is False
          and "another account" in rows[m.slug_for(other)]["usage"]["error"] and rows[m.slug_for(other)]["live"] is False, str({k: v["usage"] for k, v in rows.items()}))
    check("an account the relay does not serve costs no request", len(calls) == 1, str(calls))
    os.unlink(live_file)
    os.unlink(cache)
    calls.clear()
    rows = {x["slug"]: x for x in m.local_accounts(("autoclaw",), measure=True)["accounts"]}
    check("with no live plan on this host there is nobody to attribute the balance to",
          not calls and all(not x["usage"]["measured"] and "no live" in x["usage"]["error"] for x in rows.values()), str(calls))

    # ---- the codex-shaped meter is never pointed at a credit balance --------------------------------------------
    def forbidden(_record):
        raise AssertionError("the codex usage endpoint must not be asked about an autoclaw record")
    m.usage_snapshot = forbidden
    check("the exec receipt's meter says unsupported for autoclaw and asks no endpoint",
          m.meter_snapshot("autoclaw", rec, measure=True) == {"measured": False, "state": "unsupported"})
    try:
        target, _report = m.pick_rotate_target("autoclaw", measure=True)
        picked = True
    except m.AuthError:
        picked = True   # nothing eligible is fine; calling the codex endpoint is what must not happen
    check("rotation ranking never measures an autoclaw record through the codex endpoint", picked)

    # ---- through the account API -------------------------------------------------------------------------------------
    json.dump(rec, open(live_file, "w"))
    os.unlink(os.path.join(m.store_dir("autoclaw"), m.slug_for(other) + ".json"))
    m.load_fleet_hosts = lambda: []
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = m.main(["accounts", "--only", "autoclaw", "--measure", "--json"])
    doc = json.loads(buf.getvalue())
    check("`accounts --only autoclaw --measure` serves the credits", rc == 0 and doc["accounts"][0]["usage"]["credits"]["balance"] == 0, buf.getvalue()[:200])
    fleet = m.fleet_accounts(("autoclaw",), measure=False)
    check("the fleet merge carries usage.credits through", fleet["accounts"][0]["usage"]["credits"]["kind"] == "credits", str(fleet["accounts"][0]["usage"]))
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = m.main(["accounts", "--json"])
    check("the default `accounts` document now includes autoclaw", rc == 0 and any(a["harness"] == "autoclaw" for a in json.loads(buf.getvalue())["accounts"]))

print(f"\n{len(PASS)} passed, {len(FAIL)} failed")
sys.exit(1 if FAIL else 0)
