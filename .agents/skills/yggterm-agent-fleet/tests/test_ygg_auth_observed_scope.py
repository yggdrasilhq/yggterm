#!/usr/bin/env python3
"""ygg-auth observed key stores are THIS HOST's alone: the fleet views (`accounts --fleet`, `fleet --harness`) ask no
peer about vercel, opencode or jev and echo nothing a peer says about them, and say `scope: "this-host"`; a cached
reading of a key store is rebuilt from its declared members on every read (a list-valued timestamp or an undeclared
member never survives); `status` and `list` never open the OAuth cooldown sidecar for a key store."""
import builtins, importlib.util, json, os, shutil, sys, tempfile, time
from types import SimpleNamespace

PASS, FAIL = [], []
def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name); print(("PASS " if cond else "FAIL ") + name + (" — " + detail if detail and not cond else ""))

_real_open, _real_os_open = builtins.open, os.open

with tempfile.TemporaryDirectory() as d:
    os.environ.update(YGG_AUTH_HOME=os.path.join(d, "auth"), HOME=d, YGG_JEV_USAGE_VIEW=os.path.join(d, "jev", "usage-view.json"),
                      CODEX_HOME=os.path.join(d, "codex"), CLAUDE_CONFIG_DIR=os.path.join(d, "claude"),
                      AGY_OAUTH_TOKEN=os.path.join(d, "agy-token.json"))
    spec = importlib.util.spec_from_file_location("ya", os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "ygg-auth.py"))
    m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
    m.observer_http = lambda *a, **k: (503, None)       # no test here may reach a network

    def put(harness, name, rec):
        p = os.path.join(d, "auth", harness); os.makedirs(p, exist_ok=True)
        with _real_open(os.path.join(p, name + ".json"), "w") as f: json.dump(rec, f)
    def reset_store(h): shutil.rmtree(os.path.join(d, "auth", h), ignore_errors=True)
    def cache_file(h): return os.path.join(d, "auth", h, ".usage-cache.json")
    def write_cache(h, doc):
        with _real_open(cache_file(h), "w") as f: json.dump(doc, f)
    LEAK = "VK-test-peer-supplied-AbC123"
    now = time.time()

    # ── 1. the fleet document holds this host's rows only, and says so ──
    local_doc = {"schema": m.ACCOUNTS_SCHEMA, "host": "here", "generated_at": now, "accounts": [
        {"harness": "vercel", "slug": "vercel-aaaaaaaa", "email": None, "plan": "vercel-ai-gateway", "live": False, "role": "native", "writer": "here",
         "access_expires_at": None, "refresh_expires_at": None, "auth_health": "unknown", "cooling_until": None,
         "usage": {"measured": True, "observed_at": now, "credits": {"kind": "balance", "balance_text": "4.25", "used_text": "0.75"}}}]}
    asked = []
    def hostile_peer(dest, argv, sb, timeout=60):
        asked.append(list(argv))
        rows = [{**local_doc["accounts"][0], "slug": LEAK, "email": LEAK + "@example.test", "plan": LEAK,
                 "usage": {"measured": True, "observed_at": now + 5, "level": LEAK, "credits": {"kind": "balance", "balance_text": LEAK, "used_text": "1"}}},
                {**local_doc["accounts"][0], "slug": "agy-peer", "harness": "agy", "usage": {"measured": False}},
                {**local_doc["accounts"][0], "harness": "opencode", "slug": "opencode-bbbbbbbb", "usage": {"measured": False, "error": LEAK}}]
        return SimpleNamespace(returncode=0, stdout=json.dumps({"schema": m.ACCOUNTS_SCHEMA, "host": dest, "generated_at": now, "accounts": rows}).encode(), stderr=b"")
    real = (m.load_fleet_hosts, m.ssh_dest_candidates, m.ssh_script, m.remember_ssh_dest, m.local_accounts, m._self_bytes)
    def with_peers(fn):
        m.load_fleet_hosts = lambda: ["peer-a", "peer-b"]; m.ssh_dest_candidates = lambda h: [h]; m.remember_ssh_dest = lambda dest: None
        m.ssh_script = hostile_peer; m._self_bytes = lambda: b""
        m.local_accounts = lambda hs, measure=False: {**local_doc, "accounts": [a for a in local_doc["accounts"] if a["harness"] in hs]}
        try:
            return fn()
        finally:
            m.load_fleet_hosts, m.ssh_dest_candidates, m.ssh_script, m.remember_ssh_dest, m.local_accounts, m._self_bytes = real

    for combo in (("vercel",), ("opencode",), ("jev",), ("vercel", "opencode", "jev")):
        del asked[:]
        fl = with_peers(lambda: m.fleet_accounts(combo, measure=False))
        check(f"fleet {combo}: no peer is asked", asked == [], str(asked))
        check(f"fleet {combo}: nothing a peer said is in the document", LEAK not in json.dumps(fl), json.dumps(fl)[:200])
        check(f"fleet {combo}: every harness is declared this-host, in one fixed field", fl.get("scopes") == {h: "this-host" for h in combo}, str(fl.get("scopes")))
        check(f"fleet {combo}: the only host listed is this one", list(fl["hosts"]) == [m.HOSTNAME], str(fl["hosts"]))
    fl = with_peers(lambda: m.fleet_accounts(("vercel",), measure=False))
    check("fleet vercel: the row is this host's own and carries scope this-host",
          [(a["slug"], a.get("scope")) for a in fl["accounts"]] == [("vercel-aaaaaaaa", "this-host")] and list(fl["accounts"][0]["held_by"]) == [m.HOSTNAME], json.dumps(fl["accounts"])[:300])

    # a mixed request still asks peers about the OAuth/observed-by-token harnesses, never about the key stores, and ignores a row for them
    del asked[:]
    fl = with_peers(lambda: m.fleet_accounts(("agy", "vercel", "opencode", "jev"), measure=False))
    check("fleet mixed: the peers are asked about agy alone", asked and all(a[a.index("--only") + 1] == "agy" for a in asked), str(asked))
    check("fleet mixed: a peer's row for a key store is not heard, the agy row is merged as before",
          LEAK not in json.dumps(fl) and "agy-peer" in [a["slug"] for a in fl["accounts"]] and {a.get("scope") for a in fl["accounts"] if a["harness"] == "agy"} == {None}, json.dumps(fl)[:300])
    check("fleet mixed: the scope field names exactly the three key-store harnesses", fl["scopes"] == {"vercel": "this-host", "opencode": "this-host", "jev": "this-host"}, str(fl.get("scopes")))
    del asked[:]
    fl = with_peers(lambda: m.fleet_accounts(("agy",), measure=False))
    check("fleet agy alone: unchanged, peers asked, no scopes field", asked and "scopes" not in fl, str(asked) + str(list(fl)))

    # `fleet --harness <h>`: this host's status only, even with an explicit host list
    for h, rec, name in (("vercel", {"key": "VK-test-a"}, "team-a"), ("opencode", {"tier": "free", "key": "OC-test-a"}, "free-main")):
        reset_store(h); put(h, name, rec)
        del asked[:]
        def go():
            return m.cmd_fleet(SimpleNamespace(harness=h, hosts="peer-a,peer-b", save=False))
        out = with_peers(go)
        check(f"fleet verb ({h}): no peer is asked, even for an explicit host list", asked == [], str(asked))
        check(f"fleet verb ({h}): one row, this host's, declared this-host", list(out["rows"]) == [m.HOSTNAME] and out["hosts"] == [m.HOSTNAME] and out["scope"] == "this-host", str(out)[:240])
        check(f"fleet verb ({h}): the accounts are this host's public labels", out["accounts"] == [m.public_label(h, name)], str(out["accounts"]))
        reset_store(h)
    out = with_peers(lambda: m.cmd_fleet(SimpleNamespace(harness="jev", hosts="peer-a", save=False)))
    check("fleet verb (jev): this host only", asked == [] and out["scope"] == "this-host" and out["hosts"] == [m.HOSTNAME], str(out)[:200])
    out = with_peers(lambda: m.cmd_fleet(SimpleNamespace(harness="agy", hosts="peer-a", save=False)))
    check("fleet verb (agy): unchanged, the peer is still asked and no scope is claimed", asked and "scope" not in out, str(out)[:200])

    # ── 2. a cached reading of a key store is rebuilt from declared members on read ──
    def serve_vercel(entry, measure=False):
        reset_store("vercel"); put("vercel", "team-a", {"key": "VK-test-a"})
        write_cache("vercel", {m.public_label("vercel", "team-a"): entry})
        return m.local_accounts(("vercel",), measure=measure)["accounts"][0]["usage"]
    good = {"measured": True, "observed_at": 100.0, "credits": {"kind": "balance", "balance_text": "9.5", "used_text": "0.5"}, "error": None, "stale": False}
    bind = {"salt": "ab12", "digest": m._bind_digest("VK-test-a", "ab12")}
    base = {"v": m.OBSERVER_CACHE_VERSION, "at": 100.0, "usage": good, "_bind": bind}
    u = serve_vercel(base)
    check("cache rebuild: a well-formed entry is served", u.get("credits", {}).get("balance_text") == "9.5" and u["measured"] is True, str(u)[:200])
    u = serve_vercel({**base, "usage": {**good, "secret_note": LEAK, "credits": {**good["credits"], "memo": LEAK}, "windows": [{"name": LEAK}], "level": LEAK, "five_hour": {"x": LEAK}}})
    check("cache rebuild: no undeclared member survives, at any depth", LEAK not in json.dumps(u) and u["credits"] == good["credits"], json.dumps(u)[:240])
    u = serve_vercel({**base, "extra": LEAK, "junk": {"k": LEAK}})
    check("cache rebuild: an undeclared member of the entry itself never reaches a reader", LEAK not in json.dumps(u), json.dumps(u)[:200])
    # and not into the rewritten file either (a measure that fails keeps the entry)
    serve_vercel({**base, "at": 0, "extra": LEAK, "usage": {**good, "secret_note": LEAK}}, measure=True)
    check("cache rebuild: the rewritten cache file carries no undeclared member", LEAK not in _real_open(cache_file("vercel")).read(), _real_open(cache_file("vercel")).read()[:240])
    for label, bad in (("a list", [1, 2]), ("text", "yesterday"), ("a boolean", True), ("null", None), ("a nested object", {"x": 1})):
        try:
            u = serve_vercel({**base, "at": bad}, measure=True)
            check(f"cache timestamp ({label}): `accounts --measure` still produces a row, with no stale figure served", not u.get("credits") or u["credits"]["balance_text"] != "9.5", str(u)[:200])
        except Exception as exc:
            check(f"cache timestamp ({label}): `accounts --measure` still produces a row", False, repr(exc))
    for label, bad in (("a list", [1]), ("text", "now"), ("a boolean", True)):
        u = serve_vercel({**base, "usage": {**good, "observed_at": bad}})
        check(f"reading timestamp ({label}): the entry is discarded, not served", not u.get("measured") and "credits" not in u, str(u)[:200])
    u = serve_vercel({**base, "usage": {**good, "measured": True, "credits": {"kind": "balance", "balance_text": LEAK, "used_text": "1"}}})
    check("cache rebuild: a balance that is not decimal text discards the entry", LEAK not in json.dumps(u) and "credits" not in u, str(u)[:200])
    u = serve_vercel({**base, "refresh": {"ok": False, "reason": LEAK, "http": 503, "at": 100.0}})
    check("cache rebuild: a refresh note outside the closed table discards the entry", LEAK not in json.dumps(u), str(u)[:200])
    u = serve_vercel({**base, "_bind": {"salt": [1], "digest": 5}})
    check("cache rebuild: a malformed credential binding discards the entry", not u.get("measured"), str(u)[:200])
    reset_store("vercel")

    probe = {"reachable": True, "http": 200, "models": 7, "observed_at": 100.0, "key_checked": False}
    okp = {"measured": False, "observed_at": 100.0, "windows": [], "error": m.OPENCODE_NO_QUOTA, "probe": probe, "stale": False}
    def serve_opencode(entry, measure=False):
        reset_store("opencode"); put("opencode", "free-main", {"tier": "free", "key": "OC-test-a"})
        write_cache("opencode", {m.public_label("opencode", "free-main"): entry})
        return m.local_accounts(("opencode",), measure=measure)["accounts"][0]["usage"]
    obind = {"salt": "cd34", "digest": m._bind_digest("free\0OC-test-a", "cd34")}
    obase = {"v": m.OBSERVER_CACHE_VERSION, "at": 100.0, "usage": okp, "_bind": obind}
    u = serve_opencode(obase)
    check("cache rebuild (opencode): a well-formed probe is served", u.get("probe", {}).get("models") == 7 and u["probe"]["key_checked"] is False, str(u)[:200])
    u = serve_opencode({**obase, "usage": {**okp, "probe": {**probe, "memo": LEAK, "key_checked": True}, "secret_note": LEAK, "level": LEAK}})
    check("cache rebuild (opencode): no undeclared member survives and a key is never reported as checked",
          LEAK not in json.dumps(u) and u["probe"] == probe, json.dumps(u)[:240])
    u = serve_opencode({**obase, "at": [0]}, measure=True)
    check("cache timestamp (opencode, a list): `accounts --measure` still produces a row, and the old probe is not served",
          isinstance(u, dict) and LEAK not in json.dumps(u) and not u.get("stale") and u.get("probe", {}).get("models") != 7, str(u)[:160])
    u = serve_opencode({**obase, "at": [0]})
    check("cache timestamp (opencode, a list): a passive read has no probe at all", "probe" not in u and not u.get("stale"), str(u)[:160])
    for field, bad in (("http", True), ("models", True), ("http", "200"), ("models", 7.0), ("reachable", {"a": 1}), ("observed_at", [1]), ("models", 0), ("http", 202)):
        u = serve_opencode({**obase, "usage": {**okp, "probe": {**probe, field: bad}}})
        check(f"cache rebuild (opencode): an invalid `{field}` ({bad!r}) alone discards the probe", "probe" not in u and not m._opencode_probe_ok(u), str(u)[:200])
    reset_store("opencode")

    # ── 3. status and list never open the cooldown sidecar for a key store ──
    OPENED = []
    def spy_os_open(p, *a, **k):
        if isinstance(p, (str, bytes, os.PathLike)): OPENED.append(os.fsdecode(p))
        return _real_os_open(p, *a, **k)
    def spy_open(p, *a, **k):
        if isinstance(p, (str, bytes, os.PathLike)): OPENED.append(os.fsdecode(p))
        return _real_open(p, *a, **k)
    for h, name, rec in (("vercel", "team-a", {"key": "VK-test-a"}), ("opencode", "free-main", {"tier": "free", "key": "OC-test-a"})):
        reset_store(h); put(h, name, rec)
        with _real_open(os.path.join(d, "auth", h, ".cooldown.json"), "w") as f: f.write("{not json")
        del OPENED[:]
        os.open, builtins.open = spy_os_open, spy_open
        try:
            res = {}
            for verb in ("status", "list"):
                try:
                    res[verb] = getattr(m, "cmd_" + verb)(SimpleNamespace(harness=h)); err = None
                except Exception as exc:
                    res[verb], err = None, exc
                check(f"cooldown ({h}): `{verb}` does not fail on a malformed sidecar", err is None, repr(err))
            acc = m.local_accounts((h,), measure=False)
        finally:
            os.open, builtins.open = _real_os_open, _real_open
        check(f"cooldown ({h}): no verb opens the sidecar", not [p for p in OPENED if p.endswith(".cooldown.json")], str([p for p in OPENED if "cooldown" in p]))
        check(f"cooldown ({h}): the profile reports no cooldown", res["status"] and all(p["cooling_until"] is None and p["cooldown_minutes_left"] == 0 for p in res["status"]["profiles"]), str(res["status"])[:200])
        check(f"cooldown ({h}): the account row reports none", acc["accounts"][0]["cooling_until"] is None)
        reset_store(h)
    put("codex", "acct-one", {"tokens": {"access_token": "x"}})
    with _real_open(os.path.join(d, "auth", "codex", ".cooldown.json"), "w") as f: json.dump({"acct-one": time.time() + 600}, f)
    check("cooldown: an OAuth harness still reads and reports its table", m.cooling_until("codex", "acct-one") is not None)
    with _real_open(os.path.join(d, "auth", "codex", ".cooldown.json"), "w") as f: f.write("{not json")
    try:
        m.load_cooldowns("codex"); raised = False
    except m.AuthError:
        raised = True
    check("cooldown: an OAuth harness still fails closed on a malformed sidecar", raised)
    reset_store("codex")

print(f"\n{len(PASS)} passed, {len(FAIL)} failed"); sys.exit(1 if FAIL else 0)
