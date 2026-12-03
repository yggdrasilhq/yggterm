#!/usr/bin/env python3
"""ygg-auth observers, second batch: vercel (credit meter), opencode (reachability only), jev (usage ledger)."""
import importlib.util, io, json, os, shutil, sys, tempfile, time, contextlib
from datetime import datetime, timezone

PASS, FAIL = [], []
def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name); print(("PASS " if cond else "FAIL ") + name + (" — " + detail if detail and not cond else ""))

def iso(t):
    return datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

with tempfile.TemporaryDirectory() as d:
    FEED = os.path.join(d, "jev", "usage-view.json")
    os.environ.update(YGG_AUTH_HOME=os.path.join(d, "auth"), HOME=d, YGG_JEV_USAGE_VIEW=FEED,
                      AGY_OAUTH_TOKEN=os.path.join(d, "agy-token"),
                      CODEX_HOME=os.path.join(d, "codex"), CLAUDE_CONFIG_DIR=os.path.join(d, "claude"))
    spec = importlib.util.spec_from_file_location("ya", os.path.join(os.path.dirname(__file__), "..", "ygg-auth.py"))
    m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)

    calls = []
    mode = {"vercel": "ok", "opencode": "ok"}
    def http(method, url, headers=None, body=None, timeout=12):
        auth = (headers or {}).get("Authorization")
        calls.append((method, url, auth))
        if url == "https://ai-gateway.vercel.sh/v1/credits":
            if mode["vercel"] == "down":
                return 503, None
            if mode["vercel"] == "unreachable":
                return None, None
            if auth == "Bearer VK-test-bad":
                return 401, {"error": {"message": "invalid key"}}
            return 200, {"balance": "4.25000000", "total_used": "0.75"}
        if "opencode.ai" in url:
            if url != "https://opencode.ai/zen/v1/models":
                return 404, None                      # the router's contract names exactly one catalogue path
            if mode["opencode"] == "unreachable":
                return None, None
            if mode["opencode"] == "http503":
                return 503, None
            if mode["opencode"] == "http401":
                return 401, None
            if mode["opencode"] == "empty":
                return 200, {"object": "list", "data": []}
            if mode["opencode"] == "noids":
                return 200, {"object": "list", "data": [{"name": "x"}, {"id": ""}, 7]}
            if mode["opencode"] == "nodata":
                return 200, {"object": "list"}
            if mode["opencode"] == "notjson":
                return 200, None
            return 200, {"object": "list", "data": [{"id": "model-a"}, {"id": "model-b"}, {"id": "model-c"}]}
        return 404, None
    m.observer_http = http

    def put(harness, name, rec):
        p = os.path.join(d, "auth", harness); os.makedirs(p, exist_ok=True)
        json.dump(rec, open(os.path.join(p, name + ".json"), "w"))

    # ── registration ────────────────────────────────────────────────────────
    for h in ("vercel", "opencode", "jev"):
        check(f"{h}: a known harness, in the account document's default set", h in m.HARNESSES and h in m.ACCOUNT_HARNESSES)
        caps = m.capabilities(h)
        check(f"{h}: observed, not switchable", not caps["switch"] and not caps["rotate"] and not caps["capture"]
              and not caps["native_exec"] and not caps["login"])
    check("vercel and jev measure something, opencode has no quota to measure",
          m.capabilities("vercel")["quota_measurement"] and m.capabilities("jev")["quota_measurement"]
          and not m.capabilities("opencode")["quota_measurement"])
    check("agy stays observed", not m.capabilities("agy")["switch"])
    check("provider names are public and distinct", m.provider_of("vercel") == "vercel" and m.provider_of("opencode") == "opencode"
          and m.provider_of("jev") == "jev")

    # ── vercel ──────────────────────────────────────────────────────────────
    put("vercel", "team-a", {"key": "VK-test-a"})
    put("vercel", "team-b", {"key": "VK-test-bad"})
    put("vercel", "Bad Label!", {"key": "VK-test-skipped"})        # not a slug: ignored
    doc = m.local_accounts(("vercel",), measure=False)
    check("vercel (a): nothing touches the network without --measure", not calls)
    check("vercel (a): rows exist and are unmeasured before a measurement",
          [r["slug"] for r in doc["accounts"]] == ["team-a", "team-b"] and all(not r["usage"]["measured"] for r in doc["accounts"]))
    doc = m.local_accounts(("vercel",), measure=True)
    rows = {r["slug"]: r for r in doc["accounts"]}
    a = rows["team-a"]
    check("vercel (b): balance and used stay decimal TEXT", a["usage"]["credits"] == {"kind": "balance", "balance_text": "4.25000000", "used_text": "0.75"},
          str(a["usage"].get("credits")))
    check("vercel (b): measured, ok, plan named, no windows, no reset date",
          a["usage"]["measured"] and a["auth_health"] == "ok" and a["plan"] == "vercel-ai-gateway" and a["usage"]["windows"] == []
          and a["usage"]["five_hour"] is None and a["harness"] == "vercel" and a["email"] is None)
    check("vercel (b): the key goes only to its own endpoint, as a bearer",
          ("GET", "https://ai-gateway.vercel.sh/v1/credits", "Bearer VK-test-a") in calls)
    b = rows["team-b"]
    check("vercel: a rejected key needs the owner and says so without the key",
          b["auth_health"] == "reauthorization_required" and "auth_failed" in b["usage"]["error"] and not b["usage"]["measured"], str(b["usage"]))
    check("vercel: balances are never summed across keys", all("total" not in json.dumps(r["usage"]).lower().replace("total_used", "") for r in rows.values())
          and "credits" not in doc and "credits" not in b["usage"])
    good_calls = lambda: len([c for c in calls if c[2] == "Bearer VK-test-a"])
    n = good_calls()
    m.local_accounts(("vercel",), measure=True)
    check("vercel: a second measure inside the TTL is served from the cache (a rejected key is asked again)", good_calls() == n)
    # (c) HTTP error keeps the last good reading, flagged stale
    cache = os.path.join(d, "auth", "vercel", ".usage-cache.json"); c = json.load(open(cache))
    for k in c: c[k]["at"] = 0
    json.dump(c, open(cache, "w"))
    mode["vercel"] = "down"
    a2 = {r["slug"]: r for r in m.local_accounts(("vercel",), measure=True)["accounts"]}["team-a"]
    check("vercel (c): an HTTP error keeps the last good reading, stale, with the failure beside it",
          a2["usage"]["stale"] and a2["usage"]["credits"]["balance_text"] == "4.25000000" and "503" in a2["usage"]["error"], str(a2["usage"]))
    check("vercel (c): a stale reading is not 'ok'", a2["auth_health"] == "unknown", a2["auth_health"])
    mode["vercel"] = "unreachable"
    c = json.load(open(cache))
    for k in c: c[k]["at"] = 0
    json.dump(c, open(cache, "w"))
    a3 = {r["slug"]: r for r in m.local_accounts(("vercel",), measure=True)["accounts"]}["team-a"]
    check("vercel (c): unreachable keeps it too", a3["usage"]["stale"] and a3["usage"]["error"] == "unreachable")
    mode["vercel"] = "ok"
    # unexpected shapes are errors, never guesses
    real = m.observer_http
    m.observer_http = lambda *a, **k: (200, {"balance": 4.25, "total_used": "0.75"})   # a float: precision already lost
    r = m._vercel_fetch("VK-test-a")
    check("vercel: a JSON float balance is refused rather than rendered", not r["measured"] and "credits" not in r, str(r))
    m.observer_http = lambda *a, **k: (200, {"balance": "12 dollars", "total_used": "0"})
    check("vercel: non-decimal text is refused", not m._vercel_fetch("VK-test-a")["measured"])
    m.observer_http = lambda *a, **k: (200, {"balance": 7, "total_used": 3})
    check("vercel: exact JSON integers are kept as text", m._vercel_fetch("VK-test-a")["credits"] == {"kind": "balance", "balance_text": "7", "used_text": "3"})
    m.observer_http = real
    # (d) no secret anywhere in the document
    blob = json.dumps(doc) + json.dumps(a2) + json.dumps(a3) + open(cache).read()
    check("vercel (d): no key in the document, the errors or the cache file", "VK-test" not in blob)
    # (e) bounds — counted in record OPENS, not requests (an unopened record cannot leak or stall)
    opened = []
    real_read_json = m.read_json
    def counting_read_json(path, *a, **k):
        opened.append(path); return real_read_json(path, *a, **k)
    m.read_json = counting_read_json
    for i in range(9):
        put("vercel", f"extra-{i:02d}", {"key": f"VK-test-x{i}"})
    put("vercel", "zz-nokey", {"note": "an out-of-bound record with no key"})
    calls.clear(); opened.clear()
    doc = m.local_accounts(("vercel",), measure=True)
    rows = doc["accounts"]
    fetched = [c for c in calls if "credits" in c[1]]
    recs = [p for p in opened if os.path.basename(p) != ".usage-cache.json" and os.sep + "vercel" + os.sep in p]
    check("vercel (e): at most 8 records are OPENED per call", len(recs) <= 8, f"{len(recs)} opened: {sorted(map(os.path.basename, recs))}")
    check("vercel (e): at most 8 keys are probed per call", len(fetched) <= 8, str(len(fetched)))
    over = [r for r in rows if r["usage"].get("error") == "not fetched: over the per-call bound"]
    check("vercel (e): labels past the bound are named, unmeasured, with the reason — whatever their content",
          len(over) == len(rows) - 8 and all(not r["usage"]["measured"] for r in over) and len(rows) == 12
          and "zz-nokey" in {r["slug"] for r in over}, f"{len(rows)} rows, {[r['slug'] for r in over]}")
    check("vercel (e): no key leaked for the over-bound ones", "VK-test" not in json.dumps(doc))
    m.read_json = real_read_json
    for f in os.listdir(os.path.join(d, "auth", "vercel")):
        if f.startswith("extra-") or f == "zz-nokey.json": os.remove(os.path.join(d, "auth", "vercel", f))
    for i in range(12):
        put("vercel", f"extra-{i:02d}", {"key": f"VK-test-x{i}"})
    rows = m.local_accounts(("vercel",), measure=True)["accounts"]
    put("vercel", "huge", {"key": "VK-test-" + "x" * 40000})
    check("vercel (e): an oversize record is not read into the document", "VK-test" not in json.dumps(m.local_accounts(("vercel",), measure=False)))
    for f in os.listdir(os.path.join(d, "auth", "vercel")):
        if f.startswith("extra-") or f == "huge.json": os.remove(os.path.join(d, "auth", "vercel", f))
    # binding: a replaced key under the same label must not inherit the old key's reading
    put("vercel", "team-a", {"key": "VK-test-a2"})
    r_old = {r["slug"]: r for r in m.local_accounts(("vercel",), measure=False)["accounts"]}["team-a"]
    check("vercel (binding): replacing a key under the same label drops the old reading", not r_old["usage"]["measured"], str(r_old["usage"])[:120])
    calls.clear()
    r_new = {r["slug"]: r for r in m.local_accounts(("vercel",), measure=True)["accounts"]}["team-a"]
    check("vercel (binding): --measure then asks the gateway with the NEW key",
          ("GET", "https://ai-gateway.vercel.sh/v1/credits", "Bearer VK-test-a2") in calls and r_new["usage"]["measured"] and r_new["auth_health"] == "ok")
    check("vercel (binding): the cache file holds neither key", "VK-test" not in open(cache).read())
    put("vercel", "nokey", {"note": "nothing here"})
    nk = {r["slug"]: r for r in m.local_accounts(("vercel",), measure=True)["accounts"]}["nokey"]
    check("vercel: a record without a key needs the owner", nk["auth_health"] == "reauthorization_required" and not nk["usage"]["measured"])

    # ── opencode ────────────────────────────────────────────────────────────
    calls.clear()
    put("opencode", "free-main", {"tier": "free", "key": "OC-test-free"})
    put("opencode", "go-main", {"tier": "go", "key": "OC-test-bad"})
    put("opencode", "go-empty", {"tier": "go", "key": ""})
    put("opencode", "weird-tier", {"tier": "platinum", "key": "OC-test-z"})
    doc = m.local_accounts(("opencode",), measure=False)
    check("opencode (a): nothing touches the network without --measure", not calls)
    rows = {r["slug"]: r for r in doc["accounts"]}
    check("opencode: rows are named by tier and label", {"free-main", "go-main", "go-empty"} <= set(rows) and rows["free-main"]["plan"] == "opencode-free"
          and rows["go-main"]["plan"] == "opencode-go")
    check("opencode: an unknown tier is listed as unusable, never probed", "weird-tier" in rows and rows["weird-tier"]["auth_health"] == "reauthorization_required"
          and "tier" in rows["weird-tier"]["usage"]["error"])
    doc = m.local_accounts(("opencode",), measure=True)
    rows = {r["slug"]: r for r in doc["accounts"]}
    f = rows["free-main"]
    check("opencode (b): a reachable catalogue is NOT a quota — unmeasured, honest error, never 'ok'",
          not f["usage"]["measured"] and "no quota" in f["usage"]["error"] and f["auth_health"] == "unknown", str(f))
    check("opencode (b): the probe is recorded (reachable, model count)", f["usage"]["probe"]["reachable"] is True and f["usage"]["probe"]["http"] == 200
          and f["usage"]["probe"]["models"] == 3)
    oc_calls = [c for c in calls if "opencode.ai" in c[1]]
    check("opencode: every probe is the router's own public catalogue request, and no credential is sent",
          oc_calls and all(c[:2] == ("GET", "https://opencode.ai/zen/v1/models") and c[2] is None for c in oc_calls), str(oc_calls[:2]))
    check("opencode: an empty key is refused without a request", rows["go-empty"]["auth_health"] == "reauthorization_required"
          and len(oc_calls) == 1, str(len(oc_calls)))   # one shared catalogue request per call, whatever the label count
    good_oc = lambda: len([c for c in calls if "opencode.ai" in c[1]])
    n = good_oc()
    m.local_accounts(("opencode",), measure=True)
    check("opencode: a second measure inside the TTL is served from the cache", good_oc() == n)
    cache = os.path.join(d, "auth", "opencode", ".usage-cache.json"); c = json.load(open(cache))
    for k in c: c[k]["at"] = 0
    json.dump(c, open(cache, "w"))
    mode["opencode"] = "unreachable"
    f2 = {r["slug"]: r for r in m.local_accounts(("opencode",), measure=True)["accounts"]}["free-main"]
    check("opencode (c): unreachable keeps the last probe, stale, with the failure beside it",
          f2["usage"]["stale"] and f2["usage"]["probe"]["http"] == 200 and f2["usage"]["error"] == "unreachable", str(f2["usage"]))
    # (c) an HTTP failure (not just an unreachable network) must not replace the last good probe
    mode["opencode"] = "ok"
    for k in c: c[k]["at"] = 0
    json.dump(c, open(cache, "w"))
    m.local_accounts(("opencode",), measure=True)              # a fresh good probe is cached
    c = json.load(open(cache))
    for k in c: c[k]["at"] = 0
    json.dump(c, open(cache, "w"))
    mode["opencode"] = "http503"
    f3 = {r["slug"]: r for r in m.local_accounts(("opencode",), measure=True)["accounts"]}["free-main"]
    check("opencode (c): an HTTP 503 keeps the cached 200 probe, stale, with the failure beside it",
          f3["usage"]["stale"] is True and f3["usage"]["probe"]["http"] == 200 and "503" in f3["usage"]["error"], str(f3["usage"]))
    check("opencode (c): the persisted reading is still the good one", json.load(open(cache))["free-main"]["usage"]["probe"]["http"] == 200)
    # a first-ever failure is shown as itself (nothing good to keep) and is not persisted as good
    os.remove(cache)
    f4 = {r["slug"]: r for r in m.local_accounts(("opencode",), measure=True)["accounts"]}["free-main"]
    check("opencode (c): with nothing good cached, the 503 is reported as itself and not persisted",
          f4["usage"]["probe"]["http"] == 503 and f4["usage"]["stale"] is False and not os.path.exists(cache), str(f4["usage"]))
    mode["opencode"] = "ok"
    os.path.exists(cache) and os.remove(cache)
    pop = m.local_accounts(("opencode",), measure=True)           # populate the cache, then read THAT file
    check("opencode (d): the cache file exists and is populated before it is inspected", os.path.exists(cache) and len(json.load(open(cache))) >= 1)
    blob = json.dumps(doc) + json.dumps(f2) + json.dumps(pop) + open(cache).read()
    check("opencode (d): no key anywhere in the document or the cache file", "OC-test" not in blob)
    put("opencode", "free-list", {"tier": ["free"], "key": "OC-test-l"})
    put("opencode", "free-dict", {"tier": {"free": 1}, "key": "OC-test-d"})
    put("opencode", "go-mismatch", {"tier": "free", "key": "OC-test-m"})
    put("opencode", "plain", {"tier": "free", "key": "OC-test-p"})
    calls.clear()
    try:
        rows = {r["slug"]: r for r in m.local_accounts(("opencode",), measure=True)["accounts"]}
        raised = None
    except Exception as exc:
        raised, rows = repr(exc), {}
    check("opencode (tier): a list/dict tier does not suppress the document", raised is None, str(raised))
    for lab in ("free-list", "free-dict", "go-mismatch", "plain"):
        r = rows.get(lab)
        check(f"opencode (tier): {lab} is a named unmeasured row and is never probed",
              r is not None and not r["usage"]["measured"] and "tier" in (r["usage"].get("error") or "")
              and r["auth_health"] == "reauthorization_required", str(r and r["usage"]))
    check("opencode (tier): none of them reached the network", not any("OC-test-l" in str(c) or "OC-test-d" in str(c) or "OC-test-m" in str(c) or "OC-test-p" in str(c) for c in calls))
    for lab in ("free-list", "free-dict", "go-mismatch", "plain"): os.remove(os.path.join(d, "auth", "opencode", lab + ".json"))
    shutil.rmtree(os.path.join(d, "auth", "opencode"), ignore_errors=True)
    put("opencode", "free-fresh", {"tier": "free", "key": "OC-test-fresh"})
    cold = m.local_accounts(("opencode",), measure=False)["accounts"][0]
    check("opencode: an uncached passive row still states why there is no quota", not cold["usage"]["measured"] and cold["usage"].get("error") == m.OPENCODE_NO_QUOTA, str(cold["usage"]))
    os.remove(os.path.join(d, "auth", "opencode", "free-fresh.json"))
    put("opencode", "free-main", {"tier": "free", "key": "OC-test-free"})
    for i in range(10): put("opencode", f"free-x{i:02d}", {"tier": "free", "key": f"OC-test-x{i}"})
    calls.clear()
    rows = m.local_accounts(("opencode",), measure=True)["accounts"]
    check("opencode (e): at most 8 probes per call", len([c for c in calls if "opencode.ai" in c[1]]) <= 8)
    check("opencode (e): labels past the bound are named with the reason",
          any(r["usage"].get("error") == "not fetched: over the per-call bound" for r in rows))

    # ── jev ─────────────────────────────────────────────────────────────────
    calls.clear()
    check("jev: no feed, no row (jev is simply not here)", m.local_accounts(("jev",), measure=True)["accounts"] == [])
    def feed(**over):
        now = time.time()
        doc = {"schema": "JEV-USAGE-VIEW/1", "generated_at_utc": iso(now - 60),
               "window_utc": {"since": "2026-12-01", "until": "2026-12-03", "scope": "recorded_period_monthly_aggregate"},
               "totals": {"calls": 10, "successes": 8, "failures": 2, "http_status_classes": {"2xx": 8, "5xx": 2},
                          "input_tokens": 1200, "output_tokens": 300,
                          "latency_ms": {"count": 10, "p95": 420, "scope": "retained_raw_events"},
                          "estimated_cost_usd": "0.0123", "rate": {"usd_per_1m_input_tokens": "0.042", "as_of_utc": iso(now - 86400)}},
               "coverage": {"complete": True, "partial_reasons": ["local_observations_only"], "notes": "free text must not survive"},
               "balance": {"state": "ok", "value": "999", "reason": "producer lies", "source": "x", "observed_at_utc": None}}
        for k, v in over.items():
            doc[k] = v
        os.makedirs(os.path.dirname(FEED), exist_ok=True)
        json.dump(doc, open(FEED, "w"))
        return doc
    feed()
    rows = m.local_accounts(("jev",), measure=False)["accounts"]
    check("jev (a): a local read, no network, even without --measure, and a row appears", not calls and len(rows) == 1 and rows[0]["harness"] == "jev")
    j = rows[0]
    cn = j["usage"]["counters"]
    check("jev (b): counts ride in usage.counters, not as percents",
          j["usage"]["measured"] and cn["kind"] == "counts" and cn["values"]["calls"] == 10 and cn["values"]["successes"] == 8
          and cn["values"]["failures"] == 2 and cn["values"]["input_tokens"] == 1200 and cn["values"]["output_tokens"] == 300
          and cn["values"]["http_2xx"] == 8 and cn["values"]["http_5xx"] == 2 and j["usage"]["windows"] == [] and j["usage"]["five_hour"] is None, str(cn))
    check("jev (b): period, latency, cost and rate are carried as data",
          cn["period"] == {"since": "2026-12-01", "until": "2026-12-03", "scope": "recorded_period_monthly_aggregate"}
          and cn["latency_ms"] == {"count": 10, "p95": 420, "scope": "retained_raw_events"} and cn["estimated_cost_text"] == "0.0123"
          and cn["rate_usd_per_1m_input_text"] == "0.042", str(cn))
    check("jev (b): coverage is never claimed complete, and the producer's prose and balance do not pass",
          cn["complete"] is False and cn["partial_reasons"] == ["local_observations_only"]
          and "free text" not in json.dumps(j) and "999" not in json.dumps(j) and "producer lies" not in json.dumps(j))
    check("jev (b): identity is the ledger, auth health ok when the feed is accepted",
          j["slug"] == "jev" and j["plan"] == "jev-usage-ledger" and j["auth_health"] == "ok" and j["email"] is None)
    # refusals: a named reason, NO figures
    def refused(label, reason, mutate=None, raw=None):
        if raw is not None:
            open(FEED, "w").write(raw)
        else:
            dd = feed(); mutate(dd); json.dump(dd, open(FEED, "w"))
        r = m.local_accounts(("jev",), measure=True)["accounts"]
        ok = len(r) == 1 and not r[0]["usage"]["measured"] and r[0]["usage"]["error"] == reason and "counters" not in r[0]["usage"] \
            and r[0]["auth_health"] == "unknown" and "1200" not in json.dumps(r[0])
        check(f"jev (c): {label} -> {reason}, no figures", ok, str(r[0]["usage"] if r else r))
    refused("a stale feed", "feed_stale", lambda x: x.update(generated_at_utc=iso(time.time() - 3 * 3600)))
    refused("a feed from the future", "feed_time_in_future", lambda x: x.update(generated_at_utc=iso(time.time() + 3600)))
    refused("an unknown schema", "feed_unknown_schema", lambda x: x.update(schema="JEV-USAGE-VIEW/2"))
    refused("not json", "feed_not_json", raw="{nope")
    refused("a NaN constant", "feed_non_finite_number", raw='{"schema": "JEV-USAGE-VIEW/1", "x": NaN}')
    refused("incoherent counts", "feed_counts_incoherent", lambda x: x["totals"].update(successes=1))
    refused("a negative count", "feed_count_invalid", lambda x: x["totals"].update(calls=-1))
    refused("a boolean count", "feed_count_invalid", lambda x: x["totals"].update(calls=True))
    refused("a prose-valued enum", "feed_text_invalid", lambda x: x["coverage"].update(partial_reasons=["sk-live-secret"]))
    refused("an unknown status class", "feed_classes_invalid", lambda x: x["totals"].update(http_status_classes={"9xx": 1}))
    refused("a malformed amount", "feed_money_invalid", lambda x: x["totals"].update(estimated_cost_usd="lots"))
    refused("a latency out of range", "feed_latency_invalid", lambda x: x["totals"]["latency_ms"].update(p95=10 ** 12))
    refused("a missing time", "feed_time_invalid", lambda x: x.pop("generated_at_utc"))
    # strictness: present-but-falsy or mistyped fields are validated BEFORE any default is applied
    refused("an empty ARRAY where the status classes object belongs", "feed_classes_invalid", lambda x: x["totals"].update(http_status_classes=[]))
    refused("a populated array for the status classes", "feed_classes_invalid", lambda x: x["totals"].update(http_status_classes=[1]))
    refused("a string for the status classes", "feed_classes_invalid", lambda x: x["totals"].update(http_status_classes="2xx"))
    refused("an impossible calendar date in the window", "feed_text_invalid", lambda x: x["window_utc"].update(since="2026-02-30"))
    refused("an impossible month in the window", "feed_text_invalid", lambda x: x["window_utc"].update(until="2026-13"))
    refused("an impossible calendar instant for generated_at", "feed_time_invalid", lambda x: x.update(generated_at_utc="2026-02-30T00:00:00Z"))
    refused("a null element in partial_reasons", "feed_text_invalid", lambda x: x["coverage"].update(partial_reasons=[None]))
    refused("a number element in partial_reasons", "feed_text_invalid", lambda x: x["coverage"].update(partial_reasons=["local_observations_only", 7]))
    refused("a non-list partial_reasons that is falsy", "feed_coverage_invalid", lambda x: x["coverage"].update(partial_reasons={}))
    refused("a falsy non-object latency", "feed_totals_invalid", lambda x: x["totals"].update(latency_ms=[]))
    refused("a falsy non-object rate", "feed_totals_invalid", lambda x: x["totals"].update(rate=""))
    refused("a falsy non-object window", "feed_shape_invalid", lambda x: x.update(window_utc=[]))
    refused("a falsy non-object coverage", "feed_shape_invalid", lambda x: x.update(coverage=0))
    refused("a falsy non-object balance", "feed_shape_invalid", lambda x: x.update(balance=[]))
    refused("a non-object totals", "feed_totals_invalid", lambda x: x.update(totals=[]))
    refused("an underscore amount", "feed_money_invalid", lambda x: x["totals"].update(estimated_cost_usd="1_0"))
    refused("a padded amount", "feed_money_invalid", lambda x: x["totals"].update(estimated_cost_usd=" 5 "))
    refused("a signed amount", "feed_money_invalid", lambda x: x["totals"].update(estimated_cost_usd="-1"))
    refused("a non-string rate instant", "feed_text_invalid", lambda x: x["totals"]["rate"].update(as_of_utc=123))
    refused("an unknown window scope", "feed_text_invalid", lambda x: x["window_utc"].update(scope="whatever"))
    refused("a non-string schema", "feed_unknown_schema", lambda x: x.update(schema=["JEV-USAGE-VIEW/1"]))
    refused("empty totals", "feed_totals_incomplete", lambda x: x.update(totals={}))
    refused("totals with every count null", "feed_totals_incomplete", lambda x: x.update(totals={"calls": None, "successes": None, "failures": None}))
    refused("totals without calls", "feed_totals_incomplete", lambda x: x["totals"].pop("calls"))
    refused("totals without the success count", "feed_totals_incomplete", lambda x: x["totals"].pop("successes"))
    refused("totals without the failure count", "feed_totals_incomplete", lambda x: x["totals"].update(failures=None))
    # a document shaped like the producer's own output: nulls for what it cannot know, extra keys it may add
    prod = feed(totals={"calls": 3, "successes": 3, "failures": 0, "http_status_classes": {}, "input_tokens": None, "output_tokens": None,
                        "latency_ms": {"count": None, "p95": None, "scope": None}, "estimated_cost_usd": None,
                        "rate": {"usd_per_1m_input_tokens": None, "as_of_utc": None}, "future_field": {"x": 1}},
                window_utc={"since": "2026-12", "until": "2026-12-03T10:00:00Z", "scope": "recorded_period_monthly_aggregate"},
                coverage={"complete": False, "partial_reasons": [], "notes": "local observations only; calls made elsewhere are not observed"},
                balance={"state": "unknown", "reason": "no_authoritative_source", "value": None, "source": None, "observed_at_utc": None})
    pr = m.local_accounts(("jev",), measure=True)["accounts"][0]
    pc = pr["usage"].get("counters") or {}
    check("jev (b): a producer-shaped document with nulls and spare keys is accepted",
          pr["usage"]["measured"] and pc.get("values", {}).get("calls") == 3 and pc["values"]["input_tokens"] is None
          and pc["period"]["since"] == "2026-12" and pc["partial_reasons"] == [] and pr["auth_health"] == "ok", str(pr["usage"])[:200])
    feed()
    # (e) bounds: size, file type, symlink
    dd = feed(); dd["pad"] = "x" * (64 * 1024 + 1); json.dump(dd, open(FEED, "w"))      # valid JSON: only the size bound refuses it
    r = m.local_accounts(("jev",), measure=True)["accounts"]
    check("jev (e): an oversize (valid JSON) feed is refused", r[0]["usage"]["error"] == "feed_too_large" and "counters" not in r[0]["usage"])
    # the read bound itself: the file grows after the stat said it was small
    json.dump({**feed(), "pad": "x" * 70000}, open(FEED, "w"))
    real_lstat, real_osread, got_bytes = os.lstat, os.read, [0]
    def small_lstat(p, *a, **k):
        st = real_lstat(p, *a, **k)
        return os.stat_result((st.st_mode, st.st_ino, st.st_dev, st.st_nlink, st.st_uid, st.st_gid, 100, int(st.st_atime), int(st.st_mtime), int(st.st_ctime))) if p == FEED else st
    def counting_read(fd, n):
        b = real_osread(fd, n); got_bytes[0] += len(b); return b
    os.lstat, os.read = small_lstat, counting_read
    try:
        r = m.local_accounts(("jev",), measure=True)["accounts"]
    finally:
        os.lstat, os.read = real_lstat, real_osread
    check("jev (e): the read itself is bounded when the file outgrows its stat",
          r[0]["usage"]["error"] == "feed_too_large" and got_bytes[0] <= 64 * 1024 + 1, f"{r[0]['usage']['error']} read {got_bytes[0]}")
    os.remove(FEED); feed(); real_feed = FEED + ".real"; os.rename(FEED, real_feed); os.symlink(real_feed, FEED)
    r = m.local_accounts(("jev",), measure=True)["accounts"]
    check("jev (e): a symlinked feed is refused, not followed", r[0]["usage"]["error"] in ("feed_not_regular_file", "feed_unreadable") and "counters" not in r[0]["usage"],
          str(r[0]["usage"]))
    os.remove(FEED); os.rename(real_feed, FEED)
    dd = feed(); dd["coverage"]["partial_reasons"] = ["sk-live-secret"]; json.dump(dd, open(FEED, "w"))
    refusal = m.local_accounts(("jev",), measure=True)
    check("jev: the refusal document itself is a refusal, and carries none of the producer's secret-shaped text",
          refusal["accounts"][0]["usage"]["error"] == "feed_text_invalid" and "sk-live-secret" not in json.dumps(refusal), json.dumps(refusal)[:200])
    feed()

    # ── the whole document, and the verbs that iterate every harness ─────────
    feed()
    doc = m.local_accounts(measure=False)
    check("the default account document carries all three beside the others", {"vercel", "opencode", "jev"} <= {r["harness"] for r in doc["accounts"]})
    check("(d) the full document holds no key from any store", not any(t in json.dumps(doc) for t in ("VK-test", "OC-test")))
    buf = io.StringIO()
    try:
        with contextlib.redirect_stdout(buf):
            st = m.cmd_status(type("A", (), {"harness": "all", "local": True})())
        check("status over every harness does not choke on the observed ones", set(st["harnesses"]) >= {"vercel", "opencode", "jev"})
        check("status never prints a key", "VK-test" not in json.dumps(st) and "OC-test" not in json.dumps(st))
    except Exception as exc:
        check("status over every harness does not choke on the observed ones", False, repr(exc))
    hv = m.cmd_harnesses(None)
    check("harnesses lists them with their capabilities", all(h in hv["harnesses"] and not hv["harnesses"][h]["capabilities"]["switch"] for h in ("vercel", "opencode", "jev")))
    fl = m.fleet_accounts(("jev", "vercel"), measure=False)
    fa = {a["harness"] + "/" + a["slug"]: a for a in fl["accounts"]}
    vcred = [a["usage"].get("credits") for a in fl["accounts"] if a["harness"] == "vercel" and a["usage"].get("credits")]
    jcnt = fa.get("jev/jev", {}).get("usage", {}).get("counters")
    check("a fleet document carries credits through the merge (decimal text intact)", bool(vcred) and all(set(c) == {"kind", "balance_text", "used_text"} for c in vcred), str(vcred))
    check("a fleet document carries counters through the merge", bool(jcnt) and jcnt["values"]["calls"] == 10 and jcnt["kind"] == "counts", str(jcnt))

    # ══ round 2 ═════════════════════════════════════════════════════════════
    import hashlib
    def reset_store(h):
        shutil.rmtree(os.path.join(d, "auth", h), ignore_errors=True)
    def hashed(name):
        return "label-" + hashlib.sha256(name.encode()).hexdigest()[:8]

    # ── labels: a file name that merely LOOKS like a credential is never shown ──
    reset_store("vercel"); mode["vercel"] = "ok"
    names = {"VK-test-leak": "VK-test-leak",                       # a key used as its own file name (vk- prefix)
             "prod-ZZ-test-k9": "ZZ-test-k9",                       # the label contains the stored key
             "AbCdEfGhIjKlMnOpQrStUvWx12": "VK-test-c",             # long mixed-class token shape
             "sk-live-abc": "VK-test-d",                            # common key prefix
             "ghp_AAAA": "VK-test-e"}
    for nm, key in names.items(): put("vercel", nm, {"key": key})
    put("vercel", "team-a", {"key": "VK-test-a"})
    put("vercel", "production-team-eu-west", {"key": "VK-test-f"})   # long, one class: a plain label, kept
    doc = m.local_accounts(("vercel",), measure=True)
    rows = {r["slug"]: r for r in doc["accounts"]}
    blob = json.dumps(doc) + open(os.path.join(d, "auth", "vercel", ".usage-cache.json")).read()
    check("labels: no credential-shaped file name appears in the document or the cache",
          not any(nm in blob for nm in names) and not any(k in blob for k in ("ZZ-test", "VK-test")), blob[:200])
    check("labels: each is replaced by label-<8 hex of sha256> and is still measured with its own key",
          all(hashed(nm) in rows and rows[hashed(nm)]["usage"]["measured"] for nm in names), str(sorted(rows)))
    check("labels: ordinary labels are untouched", "team-a" in rows and "production-team-eu-west" in rows)
    sl = m.cmd_slugs(type("A", (), {"harness": "vercel"})())
    check("labels: the slugs verb and stored_slugs show the same admitted catalogue",
          not any(nm in json.dumps(sl) for nm in names) and hashed("sk-live-abc") in sl["slugs"]
          and not any(nm in m.stored_slugs("vercel") for nm in names), json.dumps(sl)[:200])
    put("vercel", "has space", {"key": "VK-test-g"}); put("vercel", "x" * 65, {"key": "VK-test-h"})
    check("labels: names outside [A-Za-z0-9._-]{1,64} are not listed at all",
          not any(("has space" in r or "x" * 65 in r) for r in (json.dumps(m.local_accounts(("vercel",), measure=False)),)))
    put("opencode", "free-AbCdEfGhIjKlMnOpQrStUvWx12", {"tier": "free", "key": "OC-test-q"})
    oc = m.local_accounts(("opencode",), measure=True)
    ocrow = [r for r in oc["accounts"] if r["slug"] == hashed("free-AbCdEfGhIjKlMnOpQrStUvWx12")]
    check("labels (opencode): a replaced label keeps its tier check (the raw name is compared, never shown)",
          len(ocrow) == 1 and "AbCdEf" not in json.dumps(oc) and "tier" not in (ocrow[0]["usage"].get("error") or "").replace("no quota", ""),
          json.dumps(ocrow)[:200])
    os.remove(os.path.join(d, "auth", "opencode", "free-AbCdEfGhIjKlMnOpQrStUvWx12.json"))

    # ── harness selection is deduplicated; reads are capped, listing is not ─────
    reset_store("vercel")
    for i in range(12): put("vercel", f"dup-{i:02d}", {"key": f"VK-test-d{i}"})
    opened = []
    real_read_json = m.read_json
    m.read_json = lambda path, *a, **k: (opened.append(path), real_read_json(path, *a, **k))[1]
    calls.clear()
    once = m.local_accounts(("vercel",), measure=True)["accounts"]
    n_once = len([c for c in calls if "credits" in c[1]])
    opened.clear(); calls.clear()
    thrice = m.local_accounts(("vercel", "vercel", "vercel"), measure=True)["accounts"]
    recs = [p for p in opened if os.sep + "vercel" + os.sep in p and not os.path.basename(p).startswith(".")]
    check("dedupe: a repeated harness is read once (<= 8 record opens, <= 8 probes in one call)",
          len(recs) <= 8 and len([c for c in calls if "credits" in c[1]]) <= 8, f"{len(recs)} opens")
    check("dedupe: every admitted label is listed exactly once", [r["slug"] for r in thrice] == [r["slug"] for r in once] and len(thrice) == 12)
    opened.clear(); calls.clear()
    cmd = m.cmd_accounts(type("A", (), {"only": "vercel,vercel,vercel,vercel", "fleet": False, "measure": True})())
    recs = [p for p in opened if os.sep + "vercel" + os.sep in p and not os.path.basename(p).startswith(".")]
    check("dedupe: the CLI --only parse deduplicates too", len(recs) <= 8 and len(cmd["accounts"]) == 12, f"{len(recs)} opens, {len(cmd['accounts'])} rows")
    reset_store("vercel")
    for i in range(260): put("vercel", f"lbl-{i:03d}", {"key": f"VK-test-l{i}"})
    opened.clear(); calls.clear()
    big = m.local_accounts(("vercel",), measure=True)["accounts"]
    recs = [p for p in opened if os.sep + "vercel" + os.sep in p and not os.path.basename(p).startswith(".")]
    ov = [r for r in big if r["usage"].get("error") == m.OBSERVE_OVER_BOUND]
    tail = [r for r in big if r["slug"] not in {f"lbl-{i:03d}" for i in range(256)}]
    check("bounds: 256 labels listed, 8 opened, the rest named over-bound", len(recs) <= 8 and len(ov) == 248, f"{len(recs)} opens, {len(ov)} over")
    check("bounds: labels past 256 are summarised in ONE row, not dropped silently",
          len(tail) == 1 and tail[0]["usage"]["error"] == "label overflow: 4 more" and not tail[0]["usage"]["measured"], str([r["slug"] for r in tail]))
    check("bounds: no key in the 260-label document", "VK-test" not in json.dumps(big))
    m.read_json = real_read_json
    reset_store("vercel")

    # ── the cache: a superseded writer cannot evict the newer credential's reading ──
    good = lambda tag: {"measured": True, "tag": tag, "stale": False, "error": None}
    def inflight_old():
        m._observer_cached("probe-s", "lab", lambda: good("new"), True, bind="K2")      # the rotated key's refresh lands first
        return good("old")
    r_old = m._observer_cached("probe-s", "lab", inflight_old, True, bind="K1")
    kept = json.load(open(os.path.join(d, "auth", "probe-s", ".usage-cache.json")))["lab"]
    check("cache: a late refresh for the OLD key does not evict the NEW key's reading", kept["usage"]["tag"] == "new", str(kept["usage"]))
    check("cache: the superseded caller is told so, with no figures", not r_old.get("measured"), str(r_old))
    m._observer_cached("probe-s", "lab2", lambda: good("k1"), True, bind="K1"); time.sleep(0.02)
    m._observer_cached("probe-s", "lab2", lambda: good("k2"), True, bind="K2")
    check("cache: an ordinary rotation (new key after old, sequential) is written",
          json.load(open(os.path.join(d, "auth", "probe-s", ".usage-cache.json")))["lab2"]["usage"]["tag"] == "k2")
    r_nb = m._observer_cached("probe-s", "lab2", lambda: good("never"), True, bind=None)
    check("cache: a caller with no credential never receives a cached reading", not r_nb.get("measured"), str(r_nb))

    # ── zcode: removing the key must not leave the old reading measured ──────────
    zrec = lambda k: {"schemaVersion": 1, "config": {"providerConfigRules": {"providerRules": [{"providerId": "zai-api", "config": {"access": {"type": "api-key", "apiKey": k}}}]}}} if k else {"schemaVersion": 1}
    real_stub = m.observer_http
    m.observer_http = lambda *a, **k: (200, {"success": True, "data": {"level": "pro", "limits": [{"unit": 3, "percentage": 40}]}})
    reset_store("zcode"); put("zcode", "zai-nk", zrec("ZK-test-nk"))
    zr = m.local_accounts(("zcode",), measure=True)["accounts"][0]
    check("zcode: a keyed record is measured", zr["usage"]["measured"], str(zr["usage"]))
    put("zcode", "zai-nk", zrec(None))
    zr = m.local_accounts(("zcode",), measure=False)["accounts"][0]
    check("zcode: removing the key bypasses the cached reading — unmeasured, needs the owner",
          not zr["usage"]["measured"] and zr["auth_health"] == "reauthorization_required" and zr["usage"]["five_hour"] is None, str(zr["usage"])[:200])
    # hostile remote fields in a 2xx body: dropped, never echoed, never raising
    m.observer_http = lambda *a, **k: (200, {"success": True, "data": {"level": "sk-live-" + "A" * 30, "limits": [
        {"unit": 3, "percentage": "forty"}, {"unit": [1], "percentage": 3}, "junk", {"unit": 6, "percentage": 12.5, "usage": "ECHO-MARKER"}]}})
    reset_store("zcode"); put("zcode", "zai-h", zrec("ZK-test-h"))
    try:
        zh = m.local_accounts(("zcode",), measure=True)["accounts"][0]; raised = None
    except Exception as exc:
        zh, raised = None, repr(exc)
    check("zcode: malformed limits, a credential-shaped level and prose never raise or reach the document",
          raised is None and zh["usage"]["level"] is None and [w["name"] for w in zh["usage"]["windows"]] == ["week"]
          and "ECHO-MARKER" not in json.dumps(zh) and "sk-live" not in json.dumps(zh), str(raised or zh["usage"]))
    reset_store("zcode")

    # ── agy: remote window names are admitted by rule, the token is never echoed ─
    json.dump({"auth_method": "oauth", "id_token_email": "agy-user@example.test",
               "token": {"access_token": "AT-test-xyz", "refresh_token": "RT-test", "expiry": "2099-01-01T00:00:00Z"}},
              open(os.environ["AGY_OAUTH_TOKEN"], "w"))
    m.observer_http = lambda *a, **k: (200, {"groups": [
        {"displayName": "Gemini 3 Pro", "buckets": [{"window": "5h", "remainingFraction": 0.75, "resetTime": "2026-12-04T00:00:00Z", "bucketId": "b1"}]},
        {"displayName": "sk-live-" + "B" * 30, "buckets": [{"window": "AT-test-xyz echo", "remainingFraction": 0.5, "resetTime": "ECHO-MARKER\nline", "bucketId": "AT-test-xyz"}]},
        "junk", {"displayName": "Other", "buckets": "not-a-list"}]})
    shutil.rmtree(os.path.join(d, "auth", "agy"), ignore_errors=True)
    ag = m.local_accounts(("agy",), measure=True)
    names_seen = [w["name"] for w in ag["accounts"][0]["usage"]["windows"]]
    check("agy: a plain remote label passes", "Gemini 3 Pro · 5h" in names_seen, str(names_seen))
    check("agy: credential-shaped, echoed-token and prose fields never reach the document or the cache",
          not any(t in json.dumps(ag) + open(os.path.join(d, "auth", "agy", ".usage-cache.json")).read() for t in ("sk-live", "AT-test-xyz", "ECHO-MARKER")), json.dumps(ag)[:300])
    check("agy: a reset time that is not a timestamp is dropped", [w["resets_at"] for w in ag["accounts"][0]["usage"]["windows"]] == ["2026-12-04T00:00:00Z", None])
    json.dump({"id_token_email": "bad email\nnewline", "token": {"access_token": "AT-test-xyz", "refresh_token": "RT-test"}}, open(os.environ["AGY_OAUTH_TOKEN"], "w"))
    check("agy: an identity that is not an e-mail shape yields no row", m.local_accounts(("agy",), measure=False)["accounts"] == [])
    os.remove(os.environ["AGY_OAUTH_TOKEN"]); shutil.rmtree(os.path.join(d, "auth", "agy"), ignore_errors=True)
    m.observer_http = real_stub

    # ── opencode: the router's contract is a parsed, non-empty catalogue ────────
    reset_store("opencode"); put("opencode", "free-main", {"tier": "free", "key": "OC-test-free"})
    mode["opencode"] = "ok"; calls.clear()
    ok0 = m.local_accounts(("opencode",), measure=True)["accounts"][0]
    check("opencode (contract): a catalogue with ids is a good probe", ok0["usage"]["probe"]["models"] == 3 and ok0["usage"]["probe"]["reachable"] is True)
    ocache = os.path.join(d, "auth", "opencode", ".usage-cache.json")
    for shape in ("empty", "noids", "nodata", "notjson"):
        c = json.load(open(ocache))
        for k in c: c[k]["at"] = 0
        json.dump(c, open(ocache, "w")); mode["opencode"] = shape
        r = m.local_accounts(("opencode",), measure=True)["accounts"][0]
        check(f"opencode (contract): a 200 with {shape} keeps the good probe, stale, and does not replace it",
              r["usage"]["stale"] is True and r["usage"]["probe"]["models"] == 3 and "catalogue" in (r["usage"]["error"] or "")
              and json.load(open(ocache))["free-main"]["usage"]["probe"]["models"] == 3, str(r["usage"]))
    os.remove(ocache)
    r = m.local_accounts(("opencode",), measure=True)["accounts"][0]
    check("opencode (contract): with nothing cached, a 200 with no catalogue is reported as a failure and not persisted",
          not r["usage"]["measured"] and "catalogue" in (r["usage"]["error"] or "") and not os.path.exists(ocache), str(r["usage"]))
    mode["opencode"] = "http401"
    r = m.local_accounts(("opencode",), measure=True)["accounts"][0]
    check("opencode (contract): a 401 from the PUBLIC catalogue says nothing about the key — an HTTP failure, never auth_failed",
          r["auth_health"] == "unknown" and "auth_failed" not in (r["usage"]["error"] or "") and "401" in r["usage"]["error"], str(r["usage"]))
    mode["opencode"] = "ok"; reset_store("opencode")

    # ── jev: a document shaped like the router's own whitelisted view is accepted ──
    now = time.time()
    routerview = {"schema": "JEV-USAGE-VIEW/1", "generated_at_utc": iso(now - 120),
                  "window_utc": {"since": "2026-12", "until": "2026-12-03", "scope": "recorded_period_monthly_aggregate"},
                  "totals": {"calls": 40, "successes": 38, "failures": 2, "http_status_classes": {"2xx": 38, "5xx": 2},
                             "input_tokens": 5100, "output_tokens": 900, "latency_ms": {"count": 40, "p95": 310, "scope": "retained_raw_events"},
                             "estimated_cost_usd": "0.0214", "rate": {"usd_per_1m_input_tokens": "0.042", "as_of_utc": iso(now - 86400)}},
                  "coverage": {"complete": False, "partial_reasons": ["local_observations_only", "inferred_event_times"],
                               "notes": "local observations only; calls made elsewhere are not observed"},
                  "balance": {"state": "unknown", "reason": "no_authoritative_source", "value": None, "source": None, "observed_at_utc": None}}
    os.makedirs(os.path.dirname(FEED), exist_ok=True); json.dump(routerview, open(FEED, "w"))
    jr = m.local_accounts(("jev",), measure=False)["accounts"][0]
    check("jev (contract): the router's own view is accepted with every count",
          jr["usage"]["measured"] and jr["usage"]["counters"]["values"]["calls"] == 40 and jr["usage"]["counters"]["values"]["http_5xx"] == 2
          and jr["usage"]["counters"]["partial_reasons"] == ["local_observations_only", "inferred_event_times"], str(jr["usage"])[:200])
    feed()

print(f"\n{len(PASS)} passed, {len(FAIL)} failed"); sys.exit(1 if FAIL else 0)
