#!/usr/bin/env python3
"""ygg-auth observers: the key-store observers and jev publish no rotation-policy metadata; jev has an
explicit no-profile path that never reaches OAuth profile discovery; a cache that cannot be written falls back to the
newest credential-matched reading seen under the lock; an explicit null `coverage.partial_reasons` is refused."""
import builtins, contextlib, errno, importlib.util, json, os, shutil, sys, tempfile, time
from datetime import datetime, timezone
from types import SimpleNamespace

PASS, FAIL = [], []
def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name); print(("PASS " if cond else "FAIL ") + name + (" — " + detail if detail and not cond else ""))

_real_open = builtins.open

with tempfile.TemporaryDirectory() as d:
    FEED = os.path.join(d, "auth", "jev", "usage-view.json")     # the feed sits UNDER the jev store: the hostile layout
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
    def iso(t): return datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    now = time.time()

    # ── 1. jev has an explicit no-profile path: the feed under its own store is never read as an OAuth profile ──
    MARK = "ACCT-test-unvalidated-id-Zz9"
    reset_store("jev"); os.makedirs(os.path.dirname(FEED), exist_ok=True)
    feed = {"schema": "JEV-USAGE-VIEW/1", "generated_at_utc": iso(now - 60), "account_id": MARK, "email": MARK + "@example.test",
            "window_utc": {"since": "2026-12-01", "until": "2026-12-03", "scope": "recorded_period_monthly_aggregate"},
            "totals": {"calls": 10, "successes": 8, "failures": 2, "http_status_classes": {"2xx": 8, "5xx": 2}, "input_tokens": 1200, "output_tokens": 300,
                       "latency_ms": {"count": 10, "p95": 420, "scope": "retained_raw_events"}, "estimated_cost_usd": "0.0123",
                       "rate": {"usd_per_1m_input_tokens": "0.042", "as_of_utc": iso(now - 86400)}},
            "coverage": {"complete": False, "partial_reasons": ["local_observations_only"], "notes": "x"},
            "balance": {"state": "unknown", "reason": "no_authoritative_source", "value": None, "source": None, "observed_at_utc": None}}
    with _real_open(FEED, "w") as f: json.dump(feed, f)
    for sidecar, body in ((".policy.json", {"version": 1, "mode": "local-pool", "host": m.HOSTNAME, "profiles": [MARK], "source_authority": MARK, "automatic_fallback": False}),
                          (".forgotten.json", {MARK: now - 5}), (".provenance.json", {MARK: {"writer": "host-x", "updated_at": now}}),
                          (".health.json", {MARK: {"state": "ok"}}), (".cooldown.json", {MARK: now + 600})):
        with _real_open(os.path.join(d, "auth", "jev", sidecar), "w") as f: json.dump(body, f)
    outs = {}
    for verb in ("status", "list", "slugs", "provenance", "doctor"):
        try:
            outs[verb] = getattr(m, "cmd_" + verb)(SimpleNamespace(harness="jev"))
        except m.AuthError as e:
            outs[verb] = {"refused": str(e), "details": e.details}
    m.load_fleet_hosts = lambda: [m.HOSTNAME]
    try:
        outs["fleet"] = m.cmd_fleet(SimpleNamespace(harness="jev", hosts=None, save=False))
    finally:
        m.load_fleet_hosts = lambda: []
    outs["accounts"] = m.local_accounts(("jev",), measure=False)
    outs["accounts_measured"] = m.local_accounts(("jev",), measure=True)
    blob = json.dumps(outs, default=str)
    check("jev: no verb prints the feed's unvalidated identifier or any sidecar content", MARK not in blob, blob[:300])
    check("jev: status and list report no profile", outs["status"]["profiles"] == [] and outs["list"]["profiles"] == [], str(outs["status"].get("profiles"))[:200])
    check("jev: the account row still comes from the validated observer", outs["accounts"]["accounts"][0]["usage"].get("counters", {}).get("values", {}).get("calls") == 10, json.dumps(outs["accounts"])[:200])
    check("jev: status carries no rotation policy metadata", outs["status"]["selection"].get("policy") is None, str(outs["status"]["selection"])[:200])
    reset_store("jev")

    # ── 2. vercel, opencode and jev publish no rotation-policy metadata, in status or in the policy verb ──
    PMARK = "PROFILE-test-policy-name-Qq7"
    for h, name, rec in (("vercel", "team-a", {"key": "VK-test-a"}), ("opencode", "free-main", {"tier": "free", "key": "OC-test-a"}), ("jev", "usage-view", feed)):
        reset_store(h); put(h, name, rec)
        with _real_open(os.path.join(d, "auth", h, ".policy.json"), "w") as f:
            json.dump({"version": 1, "mode": "local-pool", "host": m.HOSTNAME, "profiles": [PMARK], "source_authority": PMARK + "-authority", "automatic_fallback": True}, f)
        st = m.cmd_status(SimpleNamespace(harness=h))
        pol = m.cmd_policy(SimpleNamespace(harness=h))
        check(f"policy ({h}): status carries no policy metadata", PMARK not in json.dumps(st) and st["selection"].get("policy") is None, json.dumps(st["selection"])[:200])
        check(f"policy ({h}): the policy verb carries no policy metadata", PMARK not in json.dumps(pol) and pol.get("policy") is None, json.dumps(pol)[:200])
        with _real_open(os.path.join(d, "auth", h, ".policy.json"), "w") as f: f.write("{not json")
        try:
            m.cmd_status(SimpleNamespace(harness=h)); m.cmd_policy(SimpleNamespace(harness=h)); raised = None
        except Exception as e:
            raised = e
        check(f"policy ({h}): a corrupt policy sidecar is never read, so it cannot fail the verbs", raised is None, repr(raised))
        reset_store(h)
    put("codex", "acct-one", {"tokens": {"access_token": "x"}})
    with _real_open(os.path.join(d, "auth", "codex", ".policy.json"), "w") as f:
        json.dump({"version": 1, "mode": "local-pool", "host": m.HOSTNAME, "profiles": ["acct-one"], "source_authority": "owner", "automatic_fallback": False}, f)
    check("policy: an OAuth harness still reports its validated policy", m.cmd_policy(SimpleNamespace(harness="codex"))["policy"]["mode"] == "local-pool")
    reset_store("codex")

    # ── 3. a cache that cannot be written falls back to the newest credential-matched reading seen under the lock ──
    mode = {"v": "ok"}
    def http(method, url, headers=None, body=None, timeout=12):
        if url.endswith("/v1/credits"):
            return (503, None) if mode["v"] == "down" else (200, {"balance": "4.25", "total_used": "0.75"})
        return 404, None
    m.observer_http = http
    reset_store("vercel"); put("vercel", "team-a", {"key": "VK-test-a"})
    m.local_accounts(("vercel",), measure=True)                      # an older good reading (4.25)
    cache_file = os.path.join(d, "auth", "vercel", ".usage-cache.json")
    with _real_open(cache_file) as f: cache = json.load(f)
    for e in cache.values(): e["at"] = 0                              # due for a refresh
    with _real_open(cache_file, "w") as f: json.dump(cache, f)
    mode["v"] = "down"
    real_write, real_lock = m.atomic_write_json, m._observer_cache_lock
    state = {"n": 0}
    @contextlib.contextmanager
    def lock_with_newer_reading(harness):
        # another writer commits a NEWER good balance for the same credential while this call waits for the lock
        with real_lock(harness):
            with _real_open(cache_file) as f: c = json.load(f)
            for k, e in c.items():
                e["usage"] = {**e["usage"], "credits": {"kind": "balance", "balance_text": "9.99", "used_text": "0.01"}}
                e["at"] = 0
            with _real_open(cache_file, "w") as f: json.dump(c, f)
            yield
    def enospc(path, record, mode=0o600): raise OSError(errno.ENOSPC, "No space left on device")
    m._observer_cache_lock, m.atomic_write_json = lock_with_newer_reading, enospc
    try:
        row = m.local_accounts(("vercel",), measure=True)["accounts"][0]["usage"]
    finally:
        m._observer_cache_lock, m.atomic_write_json = real_lock, real_write
    check("cache fallback: the newer credential-matched reading seen under the lock wins over the pre-fetch snapshot",
          row.get("credits", {}).get("balance_text") == "9.99" and row.get("stale") is True and row.get("refresh_failed") is True, str(row)[:240])
    # a lock that cannot be acquired still uses the snapshot read before the fetch
    reset_store("vercel"); put("vercel", "team-a", {"key": "VK-test-a"}); mode["v"] = "ok"
    m.local_accounts(("vercel",), measure=True)
    with _real_open(cache_file) as f: cache = json.load(f)
    for e in cache.values(): e["at"] = 0
    with _real_open(cache_file, "w") as f: json.dump(cache, f)
    mode["v"] = "down"
    @contextlib.contextmanager
    def nolock(harness):
        raise OSError(errno.EACCES, "Permission denied")
        yield
    m._observer_cache_lock = nolock
    try:
        row = m.local_accounts(("vercel",), measure=True)["accounts"][0]["usage"]
    finally:
        m._observer_cache_lock = real_lock
    check("cache fallback: with no lock the snapshot read before the fetch is what is served, flagged stale",
          row.get("credits", {}).get("balance_text") == "4.25" and row.get("stale") is True, str(row)[:240])
    # a credential replaced while the fetch was out: the other credential's figures are never served
    reset_store("vercel"); put("vercel", "team-a", {"key": "VK-test-a"}); mode["v"] = "ok"
    m.local_accounts(("vercel",), measure=True)
    with _real_open(cache_file) as f: cache = json.load(f)
    for e in cache.values(): e["at"] = 0
    with _real_open(cache_file, "w") as f: json.dump(cache, f)
    mode["v"] = "down"
    @contextlib.contextmanager
    def lock_then_rekey(harness):
        with real_lock(harness):
            put("vercel", "team-a", {"key": "VK-test-b"})
            yield
    m._observer_cache_lock, m.atomic_write_json = lock_then_rekey, enospc
    try:
        row = m.local_accounts(("vercel",), measure=True)["accounts"][0]["usage"]
    finally:
        m._observer_cache_lock, m.atomic_write_json = real_lock, real_write
    check("cache fallback: figures made under a replaced credential are not served", row.get("credits", {}).get("balance_text") != "4.25", str(row)[:240])
    reset_store("vercel")

    # ── 4. an explicit null partial_reasons is refused, an absent one is an empty list ──
    def jev_row(mutate):
        doc = json.loads(json.dumps(feed)); doc["generated_at_utc"] = iso(time.time() - 60); mutate(doc)
        os.makedirs(os.path.dirname(FEED), exist_ok=True)
        with _real_open(FEED, "w") as f: json.dump(doc, f)
        return m.local_accounts(("jev",), measure=False)["accounts"][0]["usage"]
    u = jev_row(lambda doc: doc["coverage"].__setitem__("partial_reasons", None))
    check("jev: an explicit null partial_reasons is refused as feed_coverage_invalid, with no counters",
          u.get("error") == "feed_coverage_invalid" and not u.get("measured") and "counters" not in u, str(u)[:200])
    u = jev_row(lambda doc: doc["coverage"].pop("partial_reasons"))
    check("jev: an absent partial_reasons is an empty list", u.get("measured") is True and u["counters"]["partial_reasons"] == [], str(u)[:200])
    reset_store("jev")

print(f"\n{len(PASS)} passed, {len(FAIL)} failed"); sys.exit(1 if FAIL else 0)
