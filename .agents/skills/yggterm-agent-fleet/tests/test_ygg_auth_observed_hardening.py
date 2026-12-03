#!/usr/bin/env python3
"""ygg-auth observed key stores, cache hardening: a cached balance that carries its own credential is never served or
carried forward; a transient read failure of the locked cache never erases the last good reading; an astronomically
large JSON integer is a refusal, not a crash, wherever a timestamp is read; a cache file's top-level keys must be
public labels; `fleet` for a this-host harness never touches the shared roster; the legacy peer request is exactly
`status --json`; the opencode probe is exact (HTTP 200, typed fields) and discarded, never coerced."""
import builtins, errno, importlib.util, json, os, shutil, sys, tempfile, time
from types import SimpleNamespace

PASS, FAIL = [], []
def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name); print(("PASS " if cond else "FAIL ") + name + (" — " + detail if detail and not cond else ""))

_real_open = builtins.open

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
    def cache_text(h):
        with _real_open(cache_file(h)) as f: return f.read()

    NUM_KEY = "2718281828"           # a key that is also a legal decimal text
    VK = "VK-test-a"
    now = time.time()
    VLAB = m.public_label("vercel", "team-a")
    good = {"measured": True, "observed_at": 100.0, "credits": {"kind": "balance", "balance_text": "9.5", "used_text": "0.5"}, "error": None, "stale": False}
    def bind(secret, salt="ab12"): return {"salt": salt, "digest": m._bind_digest(secret, salt)}
    def ventry(**kw): return {"v": m.OBSERVER_CACHE_VERSION, "at": 100.0, "usage": good, "_bind": bind(VK), **kw}
    def serve_vercel(entry, key=VK, measure=False, doc=None):
        reset_store("vercel"); put("vercel", "team-a", {"key": key})
        write_cache("vercel", doc if doc is not None else {VLAB: entry})
        return m.local_accounts(("vercel",), measure=measure)["accounts"][0]["usage"]

    # ── 1. a cached balance whose text carries the credential ──
    leaky = {**good, "credits": {"kind": "balance", "balance_text": NUM_KEY + ".5", "used_text": "1"}}
    u = serve_vercel({**ventry(), "usage": leaky, "_bind": bind(NUM_KEY)}, key=NUM_KEY)
    check("leaky cache: a passive read serves no figure carrying the credential", NUM_KEY not in json.dumps(u) and not u.get("credits"), json.dumps(u)[:200])
    u = serve_vercel({**ventry(), "usage": leaky, "at": 0, "_bind": bind(NUM_KEY)}, key=NUM_KEY, measure=True)
    check("leaky cache: a failed refresh does not carry it forward in the response", NUM_KEY not in json.dumps(u), json.dumps(u)[:200])
    check("leaky cache: a failed refresh does not carry it forward on disk", NUM_KEY not in cache_text("vercel"), cache_text("vercel")[:300])
    u = serve_vercel({**ventry(), "usage": {**good, "credits": {"kind": "balance", "balance_text": "12.5", "used_text": "1"}}, "_bind": bind(NUM_KEY)}, key=NUM_KEY)
    check("leaky cache: a balance that merely differs from the credential is still served", u.get("credits", {}).get("balance_text") == "12.5", json.dumps(u)[:200])

    # ── 2. a transient read failure of the locked cache never erases the last good reading ──
    stale_entry = ventry(at=0)
    reset_store("vercel"); put("vercel", "team-a", {"key": VK}); write_cache("vercel", {VLAB: stale_entry})
    before = cache_text("vercel")
    reads = []
    real_read = m.read_json
    def flaky(path):
        if path == cache_file("vercel"):
            reads.append(path)
            if len(reads) >= 2:
                raise OSError(errno.EIO, "Input/output error")
        return real_read(path)
    m.read_json = flaky
    try:
        u = m.local_accounts(("vercel",), measure=True)["accounts"][0]["usage"]
    finally:
        m.read_json = real_read
    check("EIO on the locked reread: the pre-fetch reading is still in the response, marked stale",
          u.get("credits", {}).get("balance_text") == "9.5" and u.get("stale") is True, json.dumps(u)[:240])
    check("EIO on the locked reread: nothing on disk was replaced", cache_text("vercel") == before, cache_text("vercel")[:240])
    # a missing cache is a missing cache, not a read failure
    reset_store("vercel"); put("vercel", "team-a", {"key": VK})
    m.observer_http = lambda *a, **k: (200, {"balance": "3.5", "total_used": "1.5"})
    try:
        u = m.local_accounts(("vercel",), measure=True)["accounts"][0]["usage"]
    finally:
        m.observer_http = lambda *a, **k: (503, None)
    check("a missing cache file is simply empty: the first reading is measured and stored",
          u.get("credits", {}).get("balance_text") == "3.5" and "3.5" in cache_text("vercel"), json.dumps(u)[:200])

    # ── 3. a huge JSON integer is a refusal, never a crash ──
    BIG = 10 ** 400
    for label, entry in (("entry.at", ventry(at=BIG)),
                         ("usage.observed_at", {**ventry(), "usage": {**good, "observed_at": BIG}}),
                         ("refresh.at", ventry(refresh={"ok": True, "at": BIG})),
                         ("entry.at (just over the bound)", ventry(at=10 ** 15 + 1))):
        try:
            u = serve_vercel(entry, measure=False)
            check(f"huge integer in {label}: `accounts` still produces a row, the entry is not served", not u.get("credits"), json.dumps(u)[:200])
            u = serve_vercel(entry, measure=True)
            check(f"huge integer in {label}: `accounts --measure` still produces a row", isinstance(u, dict), json.dumps(u)[:200])
        except Exception as exc:
            check(f"huge integer in {label}: no exception", False, repr(exc))
    check("one bounded-number helper: huge ints, floats, booleans and text", [m._obs_num(v) for v in (BIG, True, "1", float("inf"), 5, 2.5, -10 ** 15)] == [None, None, None, None, 5, 2.5, -10 ** 15])
    check("the cache timestamp predicate is that helper", all(m._finite_number(v) == (m._obs_num(v) is not None) for v in (BIG, 1, 1.5, True, None, float("nan"), 10 ** 15 + 1)))

    # ── 4. only public labels are keys of the cache file ──
    SYN = "VK-test-synthetic-cache-key-AbC"
    for h in ("vercel",):
        u = serve_vercel(None, measure=True, doc={VLAB: ventry(at=0), SYN: ventry(), "vercel-zz": ventry(), "opencode-0badc0de": ventry()})
        text = cache_text("vercel")
        check("cache keys: a synthetic key of the cache file does not survive a refresh", SYN not in text and "vercel-zz" not in text and "opencode-0badc0de" not in text, text[:300])
        check("cache keys: the public label's own entry does", VLAB in json.loads(text), text[:200])
    OLAB = m.public_label("opencode", "free-main")
    probe = {"reachable": True, "http": 200, "models": 7, "observed_at": 100.0, "key_checked": False}
    okp = {"measured": False, "observed_at": 100.0, "windows": [], "error": m.OPENCODE_NO_QUOTA, "probe": probe, "stale": False}
    obind = bind("free\0OC-test-a", "cd34")
    def oentry(**kw): return {"v": m.OBSERVER_CACHE_VERSION, "at": 100.0, "usage": okp, "_bind": obind, **kw}
    def serve_opencode(entry, measure=False, doc=None):
        reset_store("opencode"); put("opencode", "free-main", {"tier": "free", "key": "OC-test-a"})
        write_cache("opencode", doc if doc is not None else {OLAB: entry})
        return m.local_accounts(("opencode",), measure=measure)["accounts"][0]["usage"]
    serve_opencode(None, measure=True, doc={OLAB: oentry(at=0), SYN: oentry()})
    check("cache keys (opencode): a synthetic key does not survive a refresh", SYN not in cache_text("opencode"), cache_text("opencode")[:300])

    # ── 5. `fleet` for a this-host harness never touches the shared roster ──
    calls = []
    saved = (m.load_fleet_hosts, m.save_fleet_hosts, m.ssh_script, m.ssh_dest_candidates, m.remember_ssh_dest, m._self_bytes)
    def peer(dest, argv, sb, timeout=60):
        calls.append(list(argv))
        return SimpleNamespace(returncode=0, stdout=json.dumps({"profiles": []}).encode(), stderr=b"")
    def spy(fn):
        m.load_fleet_hosts = lambda: calls.append("load") or ["peer-a"]
        m.save_fleet_hosts = lambda hosts: calls.append(("save", list(hosts)))
        m.ssh_script, m.ssh_dest_candidates, m.remember_ssh_dest, m._self_bytes = peer, (lambda h: [h]), (lambda dest: None), (lambda: b"")
        del calls[:]
        try:
            return fn()
        finally:
            m.load_fleet_hosts, m.save_fleet_hosts, m.ssh_script, m.ssh_dest_candidates, m.remember_ssh_dest, m._self_bytes = saved
    for h in ("vercel", "opencode", "jev"):
        spy(lambda: m.cmd_fleet(SimpleNamespace(harness=h, hosts=None, save=False)))
        check(f"fleet ({h}): the roster is not even read", calls == [], str(calls))
        try:
            spy(lambda: m.cmd_fleet(SimpleNamespace(harness=h, hosts="peer-a,peer-b", save=True))); err = None
        except m.AuthError as exc:
            err = exc
        check(f"fleet ({h}) --save: refused, and the roster is not written", err is not None and not [c for c in calls if isinstance(c, tuple)], f"{err!r} {calls}")
    spy(lambda: m.cmd_fleet(SimpleNamespace(harness="agy", hosts="peer-a", save=True)))
    check("fleet (agy) --save: unchanged, the roster is saved", ("save", ["peer-a"]) in calls, str(calls))

    # ── 6. the legacy peer request is exactly the base one ──
    for h in ("agy", "zcode", "claude"):
        spy(lambda: m.cmd_fleet(SimpleNamespace(harness=h, hosts="peer-a", save=False)))
        check(f"fleet ({h}): the peer is asked exactly `status --json`", ["status", "--json"] in calls and not any(isinstance(c, list) and "--harness" in c for c in calls), str(calls))

    # ── 7. the opencode probe is exact; a malformed cached probe is discarded, never coerced ──
    u = serve_opencode(oentry())
    check("opencode cache: a well-formed probe is served", u.get("probe", {}).get("models") == 7, json.dumps(u)[:200])
    bad = {"reachable (a list)": {"reachable": [1]}, "reachable (an object)": {"reachable": {"a": 1}}, "reachable (false)": {"reachable": False},
           "reachable (text)": {"reachable": "yes"}, "reachable (missing)": {"reachable": None},
           "observed_at (a list)": {"observed_at": [1]}, "observed_at (text)": {"observed_at": "now"}, "observed_at (a boolean)": {"observed_at": True},
           "observed_at (missing)": {"observed_at": None}, "observed_at (huge)": {"observed_at": BIG},
           "http (a boolean)": {"http": True}, "http (202)": {"http": 202}, "http (text)": {"http": "200"},
           "models (a boolean)": {"models": True}, "models (zero)": {"models": 0}, "models (float)": {"models": 7.0}, "models (huge)": {"models": 10 ** 7}}
    for label, patch in bad.items():
        u = serve_opencode(oentry(usage={**okp, "probe": {**probe, **patch}}))
        check(f"opencode cache, invalid {label}: the old probe is discarded", "probe" not in u and not u.get("stale"), json.dumps(u)[:200])
    for label, patch in (("observed_at (a list)", [1]), ("observed_at (text)", "x"), ("observed_at (a boolean)", True), ("observed_at (huge)", BIG)):
        u = serve_opencode(oentry(usage={**okp, "observed_at": patch}))
        check(f"opencode cache, invalid reading {label}: the old probe is discarded", "probe" not in u, json.dumps(u)[:200])
    # the live probe requires the router's exact status
    cat = {"data": [{"id": "model-one"}, {"id": "model-two"}]}
    for status, expect_cached in ((200, True), (202, False), (204, False)):
        m.observer_http = lambda *a, status=status, **k: (status, cat)
        try:
            reset_store("opencode"); put("opencode", "free-main", {"tier": "free", "key": "OC-test-a"})
            u = m.local_accounts(("opencode",), measure=True)["accounts"][0]["usage"]
        finally:
            m.observer_http = lambda *a, **k: (503, None)
        stored = json.loads(cache_text("opencode")).get(OLAB, {}) if os.path.exists(cache_file("opencode")) else {}
        check(f"opencode live probe, HTTP {status}: {'cached as the last good probe' if expect_cached else 'not a good probe, not cached as one'}",
              ("usage" in stored) == expect_cached, json.dumps(stored)[:200])

print(f"\n{len(PASS)} passed, {len(FAIL)} failed"); sys.exit(1 if FAIL else 0)
