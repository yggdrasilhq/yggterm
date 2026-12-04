#!/usr/bin/env python3
"""ygg-auth observers: observed
key stores publish no OAuth roster metadata (forgotten / provenance / slugs sidecars); a cache that cannot be written
or locked degrades to the last good reading, flagged stale; every jev object field present is validated, null
included; a passive opencode row always says why quota is unmeasured; no verb touches a harness's absent live file."""
import builtins, errno, importlib.util, json, os, shutil, sys, tempfile, time
from types import SimpleNamespace

PASS, FAIL = [], []
def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name); print(("PASS " if cond else "FAIL ") + name + (" — " + detail if detail and not cond else ""))

_real_os_open, _real_open, _real_stat, _real_lstat = os.open, builtins.open, os.stat, os.lstat

with tempfile.TemporaryDirectory() as d:
    FEED = os.path.join(d, "jev", "usage-view.json")
    os.environ.update(YGG_AUTH_HOME=os.path.join(d, "auth"), HOME=d, YGG_JEV_USAGE_VIEW=FEED,
                      CODEX_HOME=os.path.join(d, "codex"), CLAUDE_CONFIG_DIR=os.path.join(d, "claude"),
                      AGY_OAUTH_TOKEN=os.path.join(d, "agy-token.json"))
    spec = importlib.util.spec_from_file_location("ya", os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "ygg-auth.py"))
    m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
    m.load_fleet_hosts = lambda: []

    def put(harness, name, rec):
        p = os.path.join(d, "auth", harness); os.makedirs(p, exist_ok=True)
        with _real_open(os.path.join(p, name + ".json"), "w") as f: json.dump(rec, f)
    def reset_store(h): shutil.rmtree(os.path.join(d, "auth", h), ignore_errors=True)
    def cache_path(h): return os.path.join(d, "auth", h, ".usage-cache.json")
    def cache_text(h):
        try:
            with _real_open(cache_path(h)) as f: return f.read()
        except OSError:
            return ""
    def expire(h):
        with _real_open(cache_path(h)) as f: c = json.load(f)
        for e in c.values(): e["at"] = 0
        with _real_open(cache_path(h), "w") as f: json.dump(c, f)

    now = time.time()

    # ── 1. observed key stores publish no OAuth roster metadata ──
    STEM = "VK-test-credential-shaped-stem"
    for h in ("vercel", "opencode"):
        reset_store(h)
        put(h, ("team-a" if h == "vercel" else "free-main"), {"key": "VK-test-x", "tier": "free"})
        p = os.path.join(d, "auth", h)
        with _real_open(os.path.join(p, ".forgotten.json"), "w") as f: json.dump({STEM: now - 60}, f)
        with _real_open(os.path.join(p, ".provenance.json"), "w") as f: json.dump({STEM: {"writer": "host-x", "updated_at": now}}, f)
        out = {"slugs": m.cmd_slugs(SimpleNamespace(harness=h)), "provenance": m.cmd_provenance(SimpleNamespace(harness=h)),
               "status": m.cmd_status(SimpleNamespace(harness=h)), "forgotten": m.load_forgotten(h)}
        check(f"roster metadata ({h}): slugs, provenance and status publish no sidecar name", STEM not in json.dumps(out), json.dumps(out)[:240])
        check(f"roster metadata ({h}): slugs reports an empty forgotten table and provenance an empty one", out["slugs"]["forgotten"] == {} and out["provenance"] == {}, str(out)[:200])
        m._set_forgotten(h, "someone", now)
        check(f"roster metadata ({h}): nothing is written to a forgotten sidecar either", "someone" not in _real_open(os.path.join(p, ".forgotten.json")).read())
        reset_store(h)
    put("codex", "acct-one", {"tokens": {"access_token": "x"}})
    with _real_open(os.path.join(d, "auth", "codex", ".forgotten.json"), "w") as f: json.dump({"acct-gone": now - 60}, f)
    check("roster metadata: an OAuth harness still reports its forgotten table", "acct-gone" in m.cmd_slugs(SimpleNamespace(harness="codex"))["forgotten"])
    reset_store("codex")

    # ── 2. a cache that cannot be written or locked degrades to the last good reading, flagged stale ──
    mode = {"v": "ok"}
    def http(method, url, headers=None, body=None, timeout=12):
        if url.endswith("/v1/credits"):
            return (503, None) if mode["v"] == "down" else (200, {"balance": "4.25", "total_used": "0.75"})
        return 404, None
    m.observer_http = http
    put("vercel", "team-a", {"key": "VK-test-a"})
    m.local_accounts(("vercel",), measure=True)
    before = cache_text("vercel")
    mode["v"] = "down"; expire("vercel"); before = cache_text("vercel")
    real_write, real_lock = m.atomic_write_json, m._observer_cache_lock
    def enospc(path, record, mode=0o600): raise OSError(errno.ENOSPC, "No space left on device")
    import contextlib
    @contextlib.contextmanager
    def nolock(harness):
        raise OSError(errno.EACCES, "Permission denied")
        yield
    for name, patch in (("a full disk", ("atomic_write_json", enospc)), ("an unavailable lock", ("_observer_cache_lock", nolock))):
        setattr(m, *patch)
        try:
            try:
                doc = m.local_accounts(("vercel",), measure=True)
                row = doc["accounts"][0]["usage"]; raised = None
            except Exception as e:
                row, raised = {}, e
        finally:
            setattr(m, "atomic_write_json", real_write); setattr(m, "_observer_cache_lock", real_lock)
        check(f"cache failure ({name}): the document is still produced", raised is None, repr(raised))
        check(f"cache failure ({name}): the last good figures come back flagged stale with a fixed reason",
              row.get("stale") is True and row.get("refresh_failed") is True and row.get("credits", {}).get("balance_text") == "4.25"
              and row.get("error") == "HTTP 503", str(row)[:240])
        check(f"cache failure ({name}): the cache bytes are untouched", cache_text("vercel") == before)
    # a first failure with nothing good to keep, and a good reading that cannot be stored
    reset_store("vercel"); put("vercel", "team-a", {"key": "VK-test-a"})
    setattr(m, "atomic_write_json", enospc)
    try:
        cold = m.local_accounts(("vercel",), measure=True)["accounts"][0]["usage"]
        mode["v"] = "ok"
        fresh = m.local_accounts(("vercel",), measure=True)["accounts"][0]["usage"]
    finally:
        setattr(m, "atomic_write_json", real_write)
    check("cache failure: with no earlier reading the failure is shown as itself, marked", cold.get("refresh_failed") is True and not cold.get("measured"), str(cold)[:200])
    check("cache failure: a good reading that cannot be stored is still shown", fresh.get("measured") is True and fresh.get("credits", {}).get("balance_text") == "4.25", str(fresh)[:200])
    reset_store("vercel")

    # ── 3. jev: an object field that is present must be an object; null is not absent ──
    from datetime import datetime, timezone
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
    def at(path, value):
        def mut(doc):
            o = doc
            for k in path[:-1]: o = o[k]
            if value == "ABSENT": o.pop(path[-1], None)
            else: o[path[-1]] = value
        return mut
    for path, reason in ((("totals", "http_status_classes"), "feed_classes_invalid"), (("totals", "latency_ms"), "feed_totals_invalid"),
                         (("totals", "rate"), "feed_totals_invalid"), (("window_utc",), "feed_shape_invalid"),
                         (("coverage",), "feed_shape_invalid"), (("balance",), "feed_shape_invalid")):
        name = ".".join(path)
        row = jev_row(at(path, None))
        check(f"jev: an explicit null {name} is refused as {reason}, with no figures",
              row["usage"].get("error") == reason and not row["usage"]["measured"] and "counters" not in row["usage"], str(row["usage"])[:200])
        row = jev_row(at(path, "ABSENT"))
        check(f"jev: an absent {name} is not refused for being absent", row["usage"].get("error") != reason or row["usage"].get("error") is None, str(row["usage"])[:200])
    os.remove(FEED)

    # ── 4. no live file: no verb stats or opens the placeholder, and `list` carries no path field ──
    OBSERVED = ("vercel", "opencode", "jev")
    TOUCHED = []
    def note(p):
        if isinstance(p, (str, bytes, os.PathLike)) and os.fsdecode(p).endswith(".no-live-file"): TOUCHED.append(os.fsdecode(p))
    def s_open(p, *a, **k): note(p); return _real_os_open(p, *a, **k)
    def s_bopen(p, *a, **k): note(p); return _real_open(p, *a, **k)
    def s_stat(p, *a, **k): note(p); return _real_stat(p, *a, **k)
    def s_lstat(p, *a, **k): note(p); return _real_lstat(p, *a, **k)
    for h in OBSERVED:
        os.makedirs(os.path.join(d, "auth", h), exist_ok=True)
        with _real_open(os.path.join(d, "auth", h, ".no-live-file"), "w") as f: json.dump({"key": "VK-test-placeholder"}, f)
    os.open, builtins.open, os.stat, os.lstat = s_open, s_bopen, s_stat, s_lstat
    try:
        outs = {}
        for h in OBSERVED:
            ns = SimpleNamespace(harness=h, hosts=None, save=False)
            outs[h] = {"status": m.cmd_status(ns), "list": m.cmd_list(ns), "fleet": m.cmd_fleet(ns), "slugs": m.cmd_slugs(ns), "provenance": m.cmd_provenance(ns)}
        reg = m.cmd_harnesses(SimpleNamespace(harness="all"))
    finally:
        os.open, builtins.open, os.stat, os.lstat = _real_os_open, _real_open, _real_stat, _real_lstat
    check("no live file: no covered verb stats or opens the placeholder", not TOUCHED, str(TOUCHED))
    check("no live file: `list` has no auth_file field and status/registry say null",
          all("auth_file" not in outs[h]["list"] for h in OBSERVED) and all(outs[h]["status"]["auth_file"] is None for h in OBSERVED)
          and all(reg["harnesses"][h]["auth_file"] is None for h in OBSERVED), str({h: list(outs[h]["list"]) for h in OBSERVED}))
    for h in OBSERVED: reset_store(h)

    # ── 5. a passive opencode row after a persisted HTTP failure still says why quota is unmeasured ──
    m.observer_http = lambda *a, **k: (503, None)
    put("opencode", "free-main", {"tier": "free", "key": "OC-test-a"})
    live = m.local_accounts(("opencode",), measure=True)["accounts"][0]["usage"]
    passive = m.local_accounts(("opencode",), measure=False)["accounts"][0]["usage"]
    check("opencode: the live failure names the status and the missing quota", "503" in live["error"] and m.OPENCODE_NO_QUOTA in live["error"], live["error"])
    check("opencode: the passive row after it names both too, with the no-quota reason once",
          "503" in passive["error"] and passive["error"].count(m.OPENCODE_NO_QUOTA) == 1 and passive.get("refresh_failed") is True, str(passive)[:200])
    reset_store("opencode")

print(f"\n{len(PASS)} passed, {len(FAIL)} failed"); sys.exit(1 if FAIL else 0)
