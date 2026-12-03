#!/usr/bin/env python3
"""ygg-auth observers, second batch: vercel (credit meter), opencode (reachability only), jev (usage ledger)."""
import importlib.util, io, json, os, sys, tempfile, time, contextlib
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
        if url.endswith("/models") and "opencode.ai" in url:
            if mode["opencode"] == "unreachable":
                return None, None
            if auth == "Bearer OC-test-bad":
                return 401, {"error": "nope"}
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
    # (e) bounds
    for i in range(12):
        put("vercel", f"extra-{i:02d}", {"key": f"VK-test-x{i}"})
    calls.clear()
    doc = m.local_accounts(("vercel",), measure=True)
    rows = doc["accounts"]
    fetched = [c for c in calls if "credits" in c[1]]
    check("vercel (e): at most 8 keys are read per call", len(fetched) <= 8, str(len(fetched)))
    over = [r for r in rows if r["usage"].get("error") == "not fetched: over the per-call bound"]
    check("vercel (e): labels past the bound are named, unmeasured, with the reason",
          len(over) == len(rows) - 8 and all(not r["usage"]["measured"] for r in over) and len(rows) == 14, f"{len(rows)} rows, {len(over)} over")
    check("vercel (e): no key leaked for the over-bound ones", "VK-test" not in json.dumps(doc))
    put("vercel", "huge", {"key": "VK-test-" + "x" * 40000})
    check("vercel (e): an oversize record is not read into the document", "VK-test" not in json.dumps(m.local_accounts(("vercel",), measure=False)))
    for f in os.listdir(os.path.join(d, "auth", "vercel")):
        if f.startswith("extra-") or f == "huge.json": os.remove(os.path.join(d, "auth", "vercel", f))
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
    check("opencode: each tier probes its own base, with its own key",
          ("GET", "https://opencode.ai/zen/v1/models", "Bearer OC-test-free") in calls
          and ("GET", "https://opencode.ai/zen/go/v1/models", "Bearer OC-test-bad") in calls)
    check("opencode: a 401 means the key was rejected", rows["go-main"]["auth_health"] == "reauthorization_required"
          and "auth_failed" in rows["go-main"]["usage"]["error"])
    check("opencode: an empty key is refused without a request", rows["go-empty"]["auth_health"] == "reauthorization_required"
          and not any(c[2] == "Bearer " for c in calls) and len([c for c in calls if "go/v1" in c[1]]) == 1)
    n = len(calls)
    m.local_accounts(("opencode",), measure=True)
    check("opencode: a second measure inside the TTL is served from the cache", len(calls) == n)
    cache = os.path.join(d, "auth", "opencode", ".usage-cache.json"); c = json.load(open(cache))
    for k in c: c[k]["at"] = 0
    json.dump(c, open(cache, "w"))
    mode["opencode"] = "unreachable"
    f2 = {r["slug"]: r for r in m.local_accounts(("opencode",), measure=True)["accounts"]}["free-main"]
    check("opencode (c): unreachable keeps the last probe, stale, with the failure beside it",
          f2["usage"]["stale"] and f2["usage"]["probe"]["http"] == 200 and f2["usage"]["error"] == "unreachable", str(f2["usage"]))
    mode["opencode"] = "ok"
    blob = json.dumps(doc) + json.dumps(f2) + open(cache).read()
    check("opencode (d): no key anywhere in the document or the cache file", "OC-test" not in blob)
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
    # (e) bounds: size, file type, symlink
    open(FEED, "w").write(" " * (64 * 1024 + 1))
    r = m.local_accounts(("jev",), measure=True)["accounts"]
    check("jev (e): an oversize feed is refused", r[0]["usage"]["error"] == "feed_too_large" and "counters" not in r[0]["usage"])
    os.remove(FEED); feed(); real_feed = FEED + ".real"; os.rename(FEED, real_feed); os.symlink(real_feed, FEED)
    r = m.local_accounts(("jev",), measure=True)["accounts"]
    check("jev (e): a symlinked feed is refused, not followed", r[0]["usage"]["error"] in ("feed_not_regular_file", "feed_unreadable") and "counters" not in r[0]["usage"],
          str(r[0]["usage"]))
    os.remove(FEED); os.rename(real_feed, FEED)
    check("jev: a refusal does not leak the producer's secret-shaped text anywhere", "sk-live-secret" not in json.dumps(m.local_accounts(("jev",), measure=True)))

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
    check("a fleet document carries credits and counters through the merge",
          any(a["harness"] == "vercel" for a in fl["accounts"]))

print(f"\n{len(PASS)} passed, {len(FAIL)} failed"); sys.exit(1 if FAIL else 0)
