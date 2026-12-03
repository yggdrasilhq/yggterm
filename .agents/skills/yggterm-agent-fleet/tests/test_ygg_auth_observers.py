#!/usr/bin/env python3
"""ygg-auth observers: antigravity and zcode appear in the account document with real usage shapes."""
import importlib.util, json, os, sys, tempfile, time

PASS, FAIL = [], []
def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name); print(("PASS " if cond else "FAIL ") + name + (" — " + detail if detail and not cond else ""))

with tempfile.TemporaryDirectory() as d:
    os.environ.update(YGG_AUTH_HOME=os.path.join(d, "auth"), HOME=d, AGY_OAUTH_TOKEN=os.path.join(d, "agy-token"),
                      CODEX_HOME=os.path.join(d, "codex"), CLAUDE_CONFIG_DIR=os.path.join(d, "claude"))
    spec = importlib.util.spec_from_file_location("ya", os.path.join(os.path.dirname(__file__), "..", "ygg-auth.py"))
    m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
    calls = []
    def http(method, url, headers=None, body=None, timeout=12):
        calls.append((method, url, (headers or {}).get("Authorization")))
        if "retrieveUserQuotaSummary" in url:
            if (headers or {}).get("Authorization") == "Bearer expired":
                return 401, {"error": "x"}
            return 200, {"groups": [{"displayName": "Gemini", "buckets": [
                {"bucketId": "g-week", "window": "week", "remainingFraction": 0.74, "resetTime": "2099-01-01T00:00:00Z"},
                {"bucketId": "g-5h", "window": "5h", "remainingFraction": 0.12, "resetTime": "2099-01-01T05:00:00Z"}]}]}
        if url.endswith("/api/monitor/usage/quota/limit"):
            return 200, {"success": True, "data": {"level": "pro", "limits": [
                {"unit": 3, "percentage": 40, "nextResetTime": 4_102_444_800_000, "usage": 100, "currentValue": 40, "remaining": 60},
                {"unit": 6, "percentage": 10, "nextResetTime": 4_102_444_800_000}]}}
        return 404, None
    m.observer_http = http
    json.dump({"auth_method": "oauth", "id_token_email": "agy-user@example.test",
               "token": {"access_token": "AT-agy-1", "refresh_token": "RT-agy", "expiry": "2099-01-01T00:00:00Z"}}, open(os.environ["AGY_OAUTH_TOKEN"], "w"))
    zrec = {"schemaVersion": 1, "config": {"providerConfigRules": {"providerRules": [{"providerId": "zai-api", "config": {
        "access": {"type": "api-key", "apiKey": "ZK-secret-key"}}}]}}}
    os.makedirs(os.path.join(d, "auth", "zcode")); json.dump(zrec, open(os.path.join(d, "auth", "zcode", "zai-abc.json"), "w"))

    doc = m.local_accounts(("agy", "zcode"), measure=False)
    check("without --measure nothing touches the network", not calls and all(not r["usage"].get("measured") for r in doc["accounts"]))
    doc = m.local_accounts(("agy", "zcode"), measure=True)
    rows = {r["harness"]: r for r in doc["accounts"]}
    a = rows["agy"]
    check("antigravity: identity comes from the CLI's own token file", a["email"] == "agy-user@example.test" and a["slug"] == "agy-user_example.test")
    check("antigravity: buckets become windows with USED percent", {w["name"]: w["used_percent"] for w in a["usage"]["windows"]}
          == {"Gemini · week": 26.0, "Gemini · 5h": 88.0}, str(a["usage"]["windows"]))
    check("antigravity: 5h bucket is NOT forced into five_hour (names differ), windows list is the truth", a["usage"]["measured"] and len(a["usage"]["windows"]) == 2)
    z = rows["zcode"]
    check("zcode: the plan key from ygg auth's own store measures the quota", z["usage"]["five_hour"]["used_percent"] == 40.0
          and z["usage"]["seven_day"]["used_percent"] == 10.0 and z["usage"]["level"] == "pro", str(z["usage"])[:200])
    check("zcode: points ride along on the window", z["usage"]["windows"][0]["points"]["remaining"] == 60)
    check("the key and token were sent as bearer only to their own endpoints",
          ("POST", m.AGY_RPC_URL, "Bearer AT-agy-1") in calls and any(c[2] == "Bearer ZK-secret-key" and "z.ai" in c[1] for c in calls))
    blob = json.dumps(doc)
    check("the document holds no token, key or refresh grant", not any(t in blob for t in ("AT-agy-1", "RT-agy", "ZK-secret-key")))
    n = len(calls)
    m.local_accounts(("agy", "zcode"), measure=True)
    check("a second measure inside the TTL is served from the cache", len(calls) == n)
    # an expired token is reported as such and keeps the last good reading
    json.dump({"auth_method": "oauth", "id_token_email": "agy-user@example.test", "token": {"access_token": "expired", "refresh_token": "RT-agy", "expiry": "2020-01-01T00:00:00Z"}},
              open(os.environ["AGY_OAUTH_TOKEN"], "w"))
    cache = os.path.join(d, "auth", "agy", ".usage-cache.json"); c = json.load(open(cache)); c[next(iter(c))]["at"] = 0; json.dump(c, open(cache, "w"))
    a2 = m.local_accounts(("agy",), measure=True)["accounts"][0]
    check("a 401 keeps the last good reading, flagged stale, with the failure beside it",
          a2["usage"]["stale"] and "auth_failed" in a2["usage"]["error"] and len(a2["usage"]["windows"]) == 2)
    check("a 401 on a CLI-refreshed token is unknown, not a lost login", a2["auth_health"] == "unknown", a2["auth_health"])
    json.dump({"auth_method": "oauth", "id_token_email": "agy-user@example.test", "token": {"access_token": "x", "expiry": "2020-01-01T00:00:00Z"}},
              open(os.environ["AGY_OAUTH_TOKEN"], "w"))
    check("a token file with no refresh grant at all does need the owner",
          m.local_accounts(("agy",), measure=False)["accounts"][0]["auth_health"] == "reauthorization_required")
    check("capabilities say agy is observed, not switchable", not m.capabilities("agy")["switch"] and m.capabilities("agy")["quota_measurement"])
print(f"\n{len(PASS)} passed, {len(FAIL)} failed"); sys.exit(1 if FAIL else 0)
