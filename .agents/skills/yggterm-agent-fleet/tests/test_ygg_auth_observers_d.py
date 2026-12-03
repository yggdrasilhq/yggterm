#!/usr/bin/env python3
"""ygg-auth observers: observed harnesses have no live file anywhere; failure persistence is opt-in and
stores a fixed reason plus a numeric status only; a failed refresh is an explicit mark; every
jev field present is validated, null included; `slugs` reports real modification times; the shared window helper keeps
its base-branch meaning for the harnesses that were not changed."""
import builtins, contextlib, importlib.util, io, json, os, shutil, sys, tempfile, time
from datetime import datetime, timezone
from types import SimpleNamespace

PASS, FAIL = [], []
def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name); print(("PASS " if cond else "FAIL ") + name + (" — " + detail if detail and not cond else ""))

_real_os_open, _real_open = os.open, builtins.open

with tempfile.TemporaryDirectory() as d:
    FEED = os.path.join(d, "jev", "usage-view.json")
    os.environ.update(YGG_AUTH_HOME=os.path.join(d, "auth"), HOME=d, YGG_JEV_USAGE_VIEW=FEED,
                      CODEX_HOME=os.path.join(d, "codex"), CLAUDE_CONFIG_DIR=os.path.join(d, "claude"),
                      AGY_OAUTH_TOKEN=os.path.join(d, "agy-token.json"))
    spec = importlib.util.spec_from_file_location("ya", os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "ygg-auth.py"))
    m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)

    def put(harness, name, rec):
        p = os.path.join(d, "auth", harness); os.makedirs(p, exist_ok=True)
        with _real_open(os.path.join(p, name + ".json"), "w") as f: json.dump(rec, f)
    def reset_store(h): shutil.rmtree(os.path.join(d, "auth", h), ignore_errors=True)
    def cache_text(h):
        try:
            with _real_open(os.path.join(d, "auth", h, ".usage-cache.json")) as f: return f.read()
        except OSError:
            return ""
    def expire(h):
        p = os.path.join(d, "auth", h, ".usage-cache.json")
        with _real_open(p) as f: c = json.load(f)
        for e in c.values(): e["at"] = 0
        with _real_open(p, "w") as f: json.dump(c, f)

    # ── 1. a harness with no live file has no live file: nothing is looked up, parsed or printed ──
    LEAK = "VK-test-placeholder-leak-AbC123"
    OBSERVED = ("vercel", "opencode", "jev")
    OPENED = []
    def _spy_os_open(p, *a, **k):
        OPENED.append(os.fsdecode(p)) if isinstance(p, (str, bytes, os.PathLike)) else None
        return _real_os_open(p, *a, **k)
    def _spy_open(p, *a, **k):
        OPENED.append(os.fsdecode(p)) if isinstance(p, (str, bytes, os.PathLike)) else None
        return _real_open(p, *a, **k)
    for h in OBSERVED:
        os.makedirs(os.path.join(d, "auth", h), exist_ok=True)
        with _real_open(os.path.join(d, "auth", h, ".no-live-file"), "w") as f:
            json.dump({"account_id": LEAK, "email": "leak@example.test", "key": LEAK, "tokens": {"access_token": LEAK}}, f)
    real_hosts = m.load_fleet_hosts
    m.load_fleet_hosts = lambda: []
    os.open, builtins.open = _spy_os_open, _spy_open
    try:
        outs = {}
        for h in OBSERVED:
            ns = SimpleNamespace(harness=h, hosts=None, save=False)
            outs[h] = {"status": m.cmd_status(ns), "list": m.cmd_list(ns), "fleet": m.cmd_fleet(ns)}
        harnesses = m.cmd_harnesses(SimpleNamespace(harness="all"))
    finally:
        os.open, builtins.open = _real_os_open, _real_open
        m.load_fleet_hosts = real_hosts
    blob = json.dumps({"o": outs, "h": harnesses})
    check("no live file: a populated placeholder never reaches status, list, fleet or harnesses", LEAK not in blob and "leak@example.test" not in blob, blob[:200])
    check("no live file: the placeholder is never opened", not [p for p in OPENED if p.endswith(".no-live-file")], str([p for p in OPENED if "no-live" in p]))
    check("no live file: auth_file is null in every status", all(outs[h]["status"]["auth_file"] is None for h in OBSERVED), str({h: outs[h]["status"]["auth_file"] for h in OBSERVED}))
    check("no live file: auth_file is null in the registry output", all(harnesses["harnesses"][h]["auth_file"] is None for h in OBSERVED), str({h: harnesses["harnesses"][h]["auth_file"] for h in OBSERVED}))
    check("no live file: the registry entry itself has no path", all(m.HARNESSES[h]["auth_file"](h) is None for h in OBSERVED))
    check("no live file: no identity, no active record hash", all(outs[h]["status"]["live"] is None and outs[h]["status"]["active_record_hash"] is None for h in OBSERVED))
    check("plan harnesses keep their live path", isinstance(harnesses["harnesses"]["codex"]["auth_file"], str) and isinstance(harnesses["harnesses"]["agy"]["auth_file"], str))
    check("no live file: the file-age helper copes with a harness that has none", m._slug_mtime("vercel", "nonexistent") == 0.0)
    for h in OBSERVED: reset_store(h)

    # ── 2. failure persistence is opt-in: zcode keeps the base behaviour, vercel and opencode store a code + a number ──
    ZLEAK = "ZK-test-failure-echo-AbC123"
    put("zcode", "zai-abc", {"schemaVersion": 1, "config": {"providerConfigRules": {"providerRules": [{"providerId": "zai-api", "config": {
        "access": {"type": "api-key", "apiKey": "ZK-test-plan-key"}}}]}}})
    mode = {"zcode": "ok", "vercel": "ok"}
    def http(method, url, headers=None, body=None, timeout=12):
        if url.endswith("/api/monitor/usage/quota/limit"):
            if mode["zcode"] == "echo":
                return 200, {"success": False, "msg": "bad key " + ZLEAK}
            return 200, {"success": True, "data": {"level": "pro", "limits": [{"unit": 3, "percentage": 40, "nextResetTime": 4_102_444_800_000}]}}
        if url.endswith("/v1/credits"):
            if mode["vercel"] == "down": return 503, None
            if mode["vercel"] == "denied": return 401, None
            return 200, {"balance": "4.25", "total_used": "0.75"}
        return 404, None
    m.observer_http = http
    m.local_accounts(("zcode",), measure=True)
    mode["zcode"] = "echo"; expire("zcode")
    row = m.local_accounts(("zcode",), measure=True)["accounts"][0]
    passive = m.local_accounts(("zcode",), measure=False)["accounts"][0]
    check("persistence: a zcode failure writes nothing of the provider's text to disk", ZLEAK not in cache_text("zcode"), cache_text("zcode")[:200])
    check("persistence: a zcode failure adds no refresh record (the base behaviour)", '"refresh"' not in cache_text("zcode"), cache_text("zcode")[:200])
    check("persistence: a later passive zcode read does not expose it", ZLEAK not in json.dumps(passive))
    check("persistence: zcode keeps the last good figures and flags the failed refresh as the base branch did",
          row["usage"]["stale"] is True and row["usage"]["five_hour"]["used_percent"] == 40.0, str(row["usage"])[:200])
    reset_store("zcode")

    put("vercel", "team-a", {"key": "VK-test-a"})
    m.local_accounts(("vercel",), measure=True)
    for state, expected in (("down", {"reason": "http_error", "http": 503}), ("denied", {"reason": "auth_failed", "http": 401})):
        mode["vercel"] = state; expire("vercel")
        m.local_accounts(("vercel",), measure=True)
        ent = next(iter(json.loads(cache_text("vercel")).values()))
        ref = ent["refresh"]
        check(f"persistence (vercel, {state}): the stored outcome is exactly a fixed reason code and a numeric status",
              ref.get("ok") is False and ref.get("reason") == expected["reason"] and ref.get("http") == expected["http"]
              and set(ref) == {"ok", "reason", "http", "at"}, str(ref))
        passive = m.local_accounts(("vercel",), measure=False)["accounts"][0]["usage"]
        check(f"persistence (vercel, {state}): a passive read renders the code and status, stale beside the last good figures",
              passive["stale"] is True and str(expected["http"]) in (passive["error"] or "") and passive["credits"]["balance_text"] == "4.25", str(passive)[:200])
    # a cache file whose refresh note carries free text (an older or hostile writer) is rendered as a fixed failure, never as that text
    p = os.path.join(d, "auth", "vercel", ".usage-cache.json")
    c = json.loads(cache_text("vercel"))
    for e in c.values(): e["refresh"] = {"ok": False, "error": "FREE-TEXT-MARKER", "reason": "FREE-TEXT-MARKER", "http": "9" * 50, "at": time.time()}
    with _real_open(p, "w") as f: json.dump(c, f)
    passive = m.local_accounts(("vercel",), measure=False)["accounts"][0]["usage"]
    check("persistence: free text found in a cache refresh note is never rendered", "FREE-TEXT-MARKER" not in json.dumps(passive), json.dumps(passive)[:200])
    reset_store("vercel")

    # ── 3. the refresh outcome is an explicit mark ──
    # the local side sets the flag from the outcome of the refresh, not from the look of the error text
    m.observer_http = lambda *a, **k: (503, None)
    put("opencode", "free-main", {"tier": "free", "key": "OC-test-a"})
    cold = m.local_accounts(("opencode",), measure=False)["accounts"][0]["usage"]
    check("refresh outcome: a passive uncached opencode row carries no failed-refresh mark", not cold.get("refresh_failed"), str(cold)[:160])
    tried = m.local_accounts(("opencode",), measure=True)["accounts"][0]["usage"]
    check("refresh outcome: a refresh that failed carries the mark", tried.get("refresh_failed") is True, str(tried)[:160])
    again = m.local_accounts(("opencode",), measure=False)["accounts"][0]["usage"]
    check("refresh outcome: and a later passive read still carries it", again.get("refresh_failed") is True, str(again)[:160])
    reset_store("opencode")

    # ── 4. jev: a field that is present is validated, an explicit null included ──
    def iso(t): return datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    def jev_doc():
        n = time.time()
        return {"schema": "JEV-USAGE-VIEW/1", "generated_at_utc": iso(n - 60),
                "window_utc": {"since": "2026-12-01", "until": "2026-12-03", "scope": "recorded_period_monthly_aggregate"},
                "totals": {"calls": 10, "successes": 8, "failures": 2, "http_status_classes": {"2xx": 8, "5xx": 2}, "input_tokens": 1200, "output_tokens": 300,
                           "latency_ms": {"count": 10, "p95": 420, "scope": "retained_raw_events"}, "estimated_cost_usd": "0.0123",
                           "rate": {"usd_per_1m_input_tokens": "0.042", "as_of_utc": iso(n - 86400)}},
                "coverage": {"complete": False, "partial_reasons": ["local_observations_only"], "notes": "x"},
                "balance": {"state": "unknown", "reason": "no_authoritative_source", "value": None, "source": None, "observed_at_utc": None}}
    def jev_row(mutate):
        doc = jev_doc(); mutate(doc)
        os.makedirs(os.path.dirname(FEED), exist_ok=True)
        with _real_open(FEED, "w") as f: json.dump(doc, f)
        return m.local_accounts(("jev",), measure=False)["accounts"][0]
    for name, path, reason in (("balance.state", ("balance", "state"), "feed_balance_invalid"),
                               ("coverage.complete", ("coverage", "complete"), "feed_coverage_invalid")):
        def setter(doc, path=path):
            doc[path[0]][path[1]] = None
        row = jev_row(setter)
        check(f"jev null: an explicit null {name} is refused as {reason}, with no figures",
              row["usage"].get("error") == reason and not row["usage"]["measured"] and "counters" not in row["usage"], str(row["usage"])[:200])
        def absent(doc, path=path):
            doc[path[0]].pop(path[1], None)
        row = jev_row(absent)
        check(f"jev null: an absent {name} stays acceptable", row["usage"]["measured"] and "counters" in row["usage"], str(row["usage"])[:200])
    os.remove(FEED)

    # ── 5. slugs: a public label is resolved through the catalogue, and the record is stat-ed, never opened ──
    for h, rec in (("vercel", {"key": "VK-test-s"}), ("opencode", {"tier": "free", "key": "OC-test-s"})):
        reset_store(h)
        stem = "team-a" if h == "vercel" else "free-main"
        put(h, stem, rec)
        os.utime(os.path.join(d, "auth", h, stem + ".json"), (1_700_000_000, 1_700_000_000))
        OPENED.clear()
        os.open, builtins.open = _spy_os_open, _spy_open
        try:
            out = m.cmd_slugs(SimpleNamespace(harness=h))
        finally:
            os.open, builtins.open = _real_os_open, _real_open
        label = m.public_label(h, stem)
        check(f"slugs ({h}): the label reports the record's real modification time", out["slugs"] == [label] and out["modified"] == {label: 1_700_000_000.0}, str(out))
        check(f"slugs ({h}): the record is not opened to learn it", not [p for p in OPENED if p.endswith(stem + ".json")], str(OPENED))
        check(f"slugs ({h}): no storage name is printed", stem not in json.dumps(out))
        reset_store(h)

    # ── 6. the shared window helper keeps its base-branch meaning ──
    u = m._observed_usage([m._win("5h", None)])
    check("helper: a window with no figure is still a measured reading, as on the base branch", u["measured"] is True, str(u)[:160])
    check("helper: no windows is not measured", m._observed_usage([])["measured"] is False)
    check("helper: an error is never measured", m._observed_usage([m._win("5h", 10)], error="x")["measured"] is False)

print(f"\n{len(PASS)} passed, {len(FAIL)} failed"); sys.exit(1 if FAIL else 0)
