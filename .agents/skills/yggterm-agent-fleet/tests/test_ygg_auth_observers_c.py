#!/usr/bin/env python3
"""ygg-auth observers (vercel, opencode, jev), structural guarantees: one label rule for every credential-store harness,
strict numeric text, a cache that never carries forward what an older build wrote, record-shape validation, a
descriptor/path identity check, and one shared record-open budget."""
import builtins, contextlib, hashlib, http.server as httpserver, importlib.util, io, json, os, re, shutil, sys, tempfile, threading, time
from datetime import datetime, timezone
from types import SimpleNamespace

PASS, FAIL = [], []
def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name); print(("PASS " if cond else "FAIL ") + name + (" — " + detail if detail and not cond else ""))

def h8(text):
    return hashlib.sha256(text.encode()).hexdigest()[:8]

_real_os_open, _real_open = os.open, builtins.open

with tempfile.TemporaryDirectory() as d:
    FEED = os.path.join(d, "jev", "usage-view.json")
    os.environ.update(YGG_AUTH_HOME=os.path.join(d, "auth"), HOME=d, YGG_JEV_USAGE_VIEW=FEED,
                      CODEX_HOME=os.path.join(d, "codex"), CLAUDE_CONFIG_DIR=os.path.join(d, "claude"))
    spec = importlib.util.spec_from_file_location("ya", os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "ygg-auth.py"))
    m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)

    calls = []
    mode = {"balance": "4.25"}
    def http(method, url, headers=None, body=None, timeout=12):
        auth = (headers or {}).get("Authorization")
        calls.append((method, url, auth))
        if url == "https://ai-gateway.vercel.sh/v1/credits":
            return 200, {"balance": mode["balance"], "total_used": "0.75"}
        if "opencode.ai" in url:
            return 200, {"object": "list", "data": [{"id": "model-a"}]}
        return 404, None
    real_http, m.observer_http = m.observer_http, http

    OPENED = []
    def _spy_os_open(path, *a, **k):
        OPENED.append(os.fsdecode(path)); return _real_os_open(path, *a, **k)
    def _spy_open(path, *a, **k):
        if isinstance(path, (str, bytes, os.PathLike)): OPENED.append(os.fsdecode(path))
        return _real_open(path, *a, **k)
    os.open = _spy_os_open
    builtins.open = _spy_open
    def record_opens(*harnesses):
        return [p for p in OPENED if any(os.sep + h + os.sep in p for h in harnesses) and p.endswith(".json") and not os.path.basename(p).startswith(".")]

    def put(harness, name, rec):
        p = os.path.join(d, "auth", harness); os.makedirs(p, exist_ok=True)
        with _real_open(os.path.join(p, name + ".json"), "w") as f: json.dump(rec, f)
    def reset_store(h):
        shutil.rmtree(os.path.join(d, "auth", h), ignore_errors=True)
    def cache_path(h): return os.path.join(d, "auth", h, ".usage-cache.json")
    def cache_of(h):
        with _real_open(cache_path(h)) as f: return json.load(f)
    def write_cache(h, c):
        with _real_open(cache_path(h), "w") as f: json.dump(c, f)
    def expire(h):
        c = cache_of(h)
        for e in c.values(): e["at"] = 0
        write_cache(h, c)
    def cli(*argv):
        buf, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(err):
            rc = m.main(list(argv) + ["--json"])
        return rc, buf.getvalue() + err.getvalue()

    # ── 1. ONE label rule for every credential-store harness: <harness>-<8 hex of sha256(stem)>, no exceptions ──
    for h in ("vercel", "opencode"):
        check(f"label rule ({h}): a plain short name is hashed too — there is no 'looks safe' heuristic",
              m.public_label(h, "team-a") == f"{h}-{h8('team-a')}" and m.public_label(h, "VK-test-AbC123") == f"{h}-{h8('VK-test-AbC123')}")
    check("label rule: the stem is the only input", set(m.public_label.__code__.co_varnames[:m.public_label.__code__.co_argcount]) == {"harness", "stem"})
    check("label rule: the credential-store harnesses are exactly vercel and opencode",
          tuple(sorted(m.LABELLED_HARNESSES)) == ("opencode", "vercel"))

    STEMS = {"vercel": ("VK-test-credfile-AbC123", "team-a"), "opencode": ("free-OC-test-AbC123", "go-main")}
    for h in STEMS: reset_store(h)
    for h, (keyish, plain) in STEMS.items():
        mk = lambda stem, n: ({"tier": stem.split("-")[0], "key": f"OC-test-k{n}"} if h == "opencode" else {"key": f"VK-test-k{n}"})
        put(h, keyish, mk(keyish, 1)); put(h, plain, mk(plain, 2))
    m.local_accounts(("vercel", "opencode"), measure=True)       # caches exist too
    real_hosts_fn = m.load_fleet_hosts
    m.load_fleet_hosts = lambda: []
    for h, (keyish, plain) in STEMS.items():
        outs = {}
        ns = SimpleNamespace(harness=h)
        outs["accounts"] = json.dumps(m.local_accounts((h,), measure=False))
        outs["status"] = json.dumps(m.cmd_status(ns)); outs["list"] = json.dumps(m.cmd_list(ns)); outs["slugs"] = json.dumps(m.cmd_slugs(ns))
        outs["fleet"] = json.dumps(m.cmd_fleet(SimpleNamespace(harness=h, hosts=None, save=False)))
        for verb in ("status", "list", "slugs"): outs["main " + verb] = cli("--harness", h, verb)[1]
        outs["main accounts"] = cli("accounts", "--only", h)[1]
        outs["main fleet"] = cli("--harness", h, "fleet")[1]
        outs["status all"] = cli("--harness", "all", "status")[1]
        outs["harnesses"] = json.dumps(m.cmd_harnesses(None))
        outs["cache"] = _real_open(cache_path(h)).read()
        pub_k, pub_p = f"{h}-{h8(keyish)}", f"{h}-{h8(plain)}"
        outs["evidence"] = cli("--harness", h, "evidence", "--slug", pub_k)[1]
        outs["evidence raw"] = cli("--harness", h, "evidence", "--slug", keyish)[1]
        leaks = {k: v[:60] for k, v in outs.items() if keyish in v or "AbC123" in v or plain in v.replace(pub_p, "")}
        check(f"every verb ({h}): neither storage name appears in any output or the cache", not leaks, str(leaks)[:300])
        for verb in ("accounts", "status", "list", "slugs", "fleet", "main status", "main list", "main slugs", "main accounts", "main fleet"):
            check(f"every verb ({h}): {verb} lists both hashed labels", pub_k in outs[verb] and pub_p in outs[verb], outs[verb][:120])
        check(f"evidence ({h}): the public label resolves; the storage name does not",
              '"absent"' not in outs["evidence"] and '"absent"' in outs["evidence raw"], outs["evidence"][:100] + outs["evidence raw"][:100])
        check(f"resolver ({h}): the one catalogue maps a label back to its stem",
              m.resolve_slug(h, pub_k) == keyish and m.resolve_slug(h, keyish) is None)
    OPENED.clear(); m.resolve_slug("vercel", f"vercel-{h8('team-a')}")
    check("resolver: it stats paths, no record file is opened", not record_opens("vercel", "opencode"), str(OPENED[:3]))
    m.load_fleet_hosts = real_hosts_fn
    for h in STEMS: reset_store(h)

    # ── 2. numeric amounts: ASCII digits, full match, and never anything containing a stored credential ──
    m.observer_http = http
    reset_store("vercel"); put("vercel", "team-a", {"key": "VK-test-a"})
    for label, bal in (("a trailing newline", "4.25\n"), ("non-ASCII digits", "٤.٢٥"), ("a leading space", " 4.25"), ("an exponent", "4.25e3"), ("empty", "")):
        mode["balance"] = bal
        r = m.local_accounts(("vercel",), measure=True)["accounts"][0]
        check(f"amounts: {label} is no reading", not r["usage"]["measured"] and "credits" not in r["usage"], str(r["usage"])[:120])
    mode["balance"] = "4.25"; reset_store("vercel")
    put("vercel", "team-a", {"key": "425"})
    r = m.local_accounts(("vercel",), measure=True)["accounts"][0]
    check("amounts: a reading whose text does not contain the stored key is kept", r["usage"]["measured"], str(r["usage"])[:120])
    mode["balance"] = "1425.5"; expire("vercel")
    r = m.local_accounts(("vercel",), measure=True)["accounts"][0]
    check("amounts: a reading containing the stored key is refused and the previous reading survives as stale",
          r["usage"]["stale"] and r["usage"]["credits"]["balance_text"] == "4.25" and "1425" not in json.dumps(r) + _real_open(cache_path("vercel")).read(), str(r["usage"])[:200])
    mode["balance"] = "4.25"; reset_store("vercel")

    # ── 3. the cache: only the current version is read, and nothing older is merged or rewritten ──
    check("cache: the version is newer than the one earlier builds wrote", m.OBSERVER_CACHE_VERSION >= 3)
    for old in (None, 1, 2):
        reset_store("vercel"); put("vercel", "team-b", {"key": "VK-test-b"}); put("vercel", "team-a", {"key": "VK-test-a"})
        poisoned = {"at": time.time(), "usage": {"measured": True, "observed_at": time.time(), "windows": [{"name": "POISON-MARKER", "used_percent": 1}],
                    "credits": {"kind": "balance", "balance_text": "9", "used_text": "9"}, "error": None, "stale": False}}
        if old is not None: poisoned["v"] = old
        write_cache("vercel", {f"vercel-{h8('team-a')}": poisoned, "zz-orphan": dict(poisoned)})
        r = {x["slug"]: x for x in m.local_accounts(("vercel",), measure=False)["accounts"]}
        check(f"cache (v={old}): a legacy entry is not served", not r[f"vercel-{h8('team-a')}"]["usage"]["measured"] and "POISON" not in json.dumps(r))
        m.local_accounts(("vercel",), measure=True)
        on_disk = _real_open(cache_path("vercel")).read()
        check(f"cache (v={old}): a refresh does not carry the legacy entries into the new file",
              "POISON-MARKER" not in on_disk and "zz-orphan" not in cache_of("vercel"), on_disk[:200])
        check(f"cache (v={old}): the rewritten entries carry the current version", all(e.get("v") == m.OBSERVER_CACHE_VERSION for e in cache_of("vercel").values()))
    with _real_open(cache_path("vercel"), "w") as f: f.write("[1, 2, 3]")
    check("cache: a file that is not an object is ignored, not merged", m.local_accounts(("vercel",), measure=True)["accounts"][0]["usage"]["measured"])
    reset_store("vercel")

    # ── 4. record shape is validated before any helper touches nested values ──
    put("vercel", "t1", {"key": 5}); put("vercel", "t2", {"key": ["x"]}); put("opencode", "free-a", {"tier": 5, "key": "OC-test-a"}); put("opencode", "free-b", {"tier": "free", "key": {"k": 1}})
    try:
        rows = m.local_accounts(("vercel", "opencode"), measure=True)["accounts"]; raised = None
    except Exception as exc:
        rows, raised = [], repr(exc)
    check("shape (vercel, opencode): wrong-typed fields are unmeasured rows, never an exception", raised is None and len(rows) == 4 and not any(r["usage"]["measured"] for r in rows), str(raised))
    reset_store("vercel"); reset_store("opencode")

    # ── 5. after the bounded reread the PATH is checked against the descriptor: device, inode, mtime ──
    put("vercel", "team-a", {"key": "VK-test-a"})
    ent = m._observed_store("vercel")[0]
    try:
        check("reread: an unchanged record reads back", ent.reread() == {"key": "VK-test-a"})
        real_stat = os.stat
        class Skewed:
            def __init__(s, st): s.st_dev, s.st_ino, s.st_mtime_ns, s.st_size, s.st_mode = st.st_dev, st.st_ino, st.st_mtime_ns + 7, st.st_size, st.st_mode
        os.stat = lambda p, *a, **k: Skewed(real_stat(p, *a, **k)) if str(p).endswith("team-a.json") else real_stat(p, *a, **k)
        try: skew = ent.reread()
        finally: os.stat = real_stat
        check("reread: a path whose mtime differs from the descriptor's discards the reading", skew is None, str(skew))
        os.replace(os.path.join(d, "auth", "vercel", "team-a.json"), os.path.join(d, "auth", "vercel", "x.tmp"))
        put("vercel", "team-a", {"key": "VK-test-a"})
        check("reread: a path replaced by another file (same content) discards the reading", ent.reread() is None)
    finally:
        ent.close()
    reset_store("vercel")

    # ── 6. ONE record-open budget per accounts call, shared by every credential-store observer ──
    for i in range(6):
        put("vercel", f"v{i}", {"key": f"VK-test-b{i}"}); put("opencode", f"free-o{i}", {"tier": "free", "key": f"OC-test-b{i}"})
    OPENED.clear(); calls.clear()
    doc = m.local_accounts(("vercel", "opencode"), measure=True)
    opened = record_opens("vercel", "opencode")
    over = [r for r in doc["accounts"] if r["usage"].get("error") == m.OBSERVE_OVER_BOUND]
    check("budget: at most 8 credential records are opened across vercel + opencode in one call", len(opened) <= 8, f"{len(opened)} opens")
    check("budget: every label is still listed, the rest named over-bound", len(doc["accounts"]) == 12 and len(over) >= 4, f"{len(doc['accounts'])} rows, {len(over)} over")
    check("budget: at most 8 credentialed requests", len([c for c in calls if c[2]]) <= 8, str(len(calls)))
    OPENED.clear()
    m.local_accounts(("vercel",), measure=False)
    check("budget: a following call starts with a fresh budget", len(record_opens("vercel")) == 6, str(len(record_opens("vercel"))))
    for h in ("vercel", "opencode"): reset_store(h)

    # ── 9. a record named like a schema key changes no document shape, and no storage path or name is printed ──
    SCHEMA_NAMES = ("usage", "schema", "accounts", "harness", "measured", "credits", "profiles", "slugs")
    def shapes(rows_doc, status_doc):
        row = rows_doc["accounts"][0]
        return (sorted(rows_doc), sorted(row), sorted(row["usage"]), sorted(status_doc), sorted(status_doc["profiles"][0]))
    def survey(names):
        for h in ("vercel", "opencode"): reset_store(h)
        for n in names:
            put("vercel", n, {"key": "VK-test-" + n}); put("opencode", "free-" + n, {"tier": "free", "key": "OC-test-" + n})
        v = (m.local_accounts(("vercel",), measure=True), m.cmd_status(SimpleNamespace(harness="vercel")))
        o = (m.local_accounts(("opencode",), measure=True), m.cmd_status(SimpleNamespace(harness="opencode")))
        return v, o
    base_v, base_o = survey(("team-a",))
    odd_v, odd_o = survey(SCHEMA_NAMES)
    check("schema-key names (vercel): the document and row shapes equal those of an ordinary name", shapes(*odd_v) == shapes(*base_v), str(shapes(*odd_v)))
    check("schema-key names (opencode): the document and row shapes equal those of an ordinary name", shapes(*odd_o) == shapes(*base_o), str(shapes(*odd_o)))
    check("schema-key names: every row slug is a hashed label and every record has a row",
          sorted(r["slug"] for r in odd_v[0]["accounts"]) == sorted(f"vercel-{h8(n)}" for n in SCHEMA_NAMES)
          and all(r["usage"]["measured"] for r in odd_v[0]["accounts"]))
    printed = {}
    for h in ("vercel", "opencode"):
        for verb in (("status",), ("list",), ("slugs",), ("evidence", "--slug", "usage"), ("switch", "usage"), ("capture", "--name", "usage"),
                     ("rotate", "--fast"), ("give", "peer", "usage"), ("fetch", "peer", "usage"), ("assign", "usage", "peer"), ("doctor",)):
            try:
                printed[f"{h} {' '.join(verb)}"] = cli("--harness", h, *verb)[1]
            except SystemExit as exc:      # a verb shape the parser refuses is a test bug, not something to hide
                check(f"schema-key names: `{verb[0]}` parses", False, repr(exc))
        printed[f"{h} accounts"] = cli("accounts", "--only", h)[1]
    leaks = {k: v[:80] for k, v in printed.items() if d in v or os.sep + "auth" + os.sep in v
             or any(re.search(r"(?<![A-Za-z0-9-])" + re.escape(x) + r"(?![A-Za-z0-9-])", v) for x in ("free-usage", "free-credits", "free-slugs"))}
    check("schema-key names: no verb (failing ones included) prints a storage path or a storage name", not leaks, str(leaks)[:300])
    for h in ("vercel", "opencode"): reset_store(h)

    # ── 12. jev: every field is validated against the schema's type before anything is rendered ──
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
    ok = jev_row(lambda doc: None)
    check("jev fields: the valid document is accepted with the exact counters",
          ok["usage"]["measured"] and ok["usage"]["counters"]["values"] == {"calls": 10, "successes": 8, "failures": 2, "input_tokens": 1200,
                                                                            "output_tokens": 300, "http_2xx": 8, "http_5xx": 2}, str(ok["usage"])[:200])
    def setter(path, value):
        def f(doc):
            node = doc
            for k in path[:-1]: node = node[k]
            node[path[-1]] = value
        return f
    CASES = [("coverage.complete", ("coverage", "complete"), ("yes", 1, 0, "false", [], {}), "feed_coverage_invalid"),
             ("balance.state", ("balance", "state"), ("granted", 5, True, ["unknown"], {}, ""), "feed_balance_invalid"),
             ("totals.calls", ("totals", "calls"), ("10", True, -1, 1.5, 10 ** 14, [10]), "feed_count_invalid"),
             ("totals.input_tokens", ("totals", "input_tokens"), ("5", False, -3, 2.0, 10 ** 14), "feed_count_invalid"),
             ("totals.output_tokens", ("totals", "output_tokens"), ("5", True, -3, 7.5, 10 ** 400), "feed_count_invalid"),
             ("http class count", ("totals", "http_status_classes", "2xx"), ("8", True, -1, 8.5), "feed_count_invalid"),
             ("latency.count", ("totals", "latency_ms", "count"), ("10", True, -1, 1.5), "feed_count_invalid"),
             ("latency.p95", ("totals", "latency_ms", "p95"), ("420", True, -1, 4_000_000, 10 ** 400), "feed_latency_invalid")]
    for name, path, bad_values, reason in CASES:
        for bad in bad_values:
            try:
                row = jev_row(setter(path, bad))
                err, shown = row["usage"].get("error"), "counters" in row["usage"] or row["usage"]["measured"]
            except Exception as exc:
                err, shown = repr(exc), True
            check(f"jev fields: {name} = {bad!r:.30} is refused as {reason} and renders no figures", err == reason and not shown, f"{err} {shown}")
    row = jev_row(setter(("coverage", "complete"), True))
    check("jev fields: a bool coverage.complete is accepted but never rendered as complete", row["usage"]["measured"] and row["usage"]["counters"]["complete"] is False)
    os.remove(FEED)

    # ── 13. the real transport against a real handler: the request ARRIVED, and the result is exactly what was sanitized ──
    for k in ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY", "all_proxy", "ALL_PROXY"): os.environ.pop(k, None)
    os.environ.update(no_proxy="127.0.0.1,localhost", NO_PROXY="127.0.0.1,localhost")
    arrived = []
    class Origin(httpserver.BaseHTTPRequestHandler):
        def do_GET(self):
            arrived.append((self.path, self.headers.get("Authorization")))
            if self.path == "/v1/credits":
                body = {"balance": "4.25", "total_used": "0.75", "note": "REMOTE-PROSE-MARKER", "extra": {"x": 1}}
            elif self.path == "/models":
                body = {"object": "list", "data": [{"id": "model-a", "owner": "REMOTE-PROSE-MARKER"}, {"id": "model-b"}, {"name": "no-id"}]}
            else:
                self.send_response(404); self.end_headers(); return
            raw = json.dumps(body).encode()
            self.send_response(200); self.send_header("Content-Length", str(len(raw))); self.end_headers(); self.wfile.write(raw)
        def log_message(self, *a): pass
    srv = httpserver.ThreadingHTTPServer(("127.0.0.1", 0), Origin)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    real_base, real_cat = m.VERCEL_BASE, m.OPENCODE_CATALOGUE_URL
    m.observer_http = real_http
    m.VERCEL_BASE, m.OPENCODE_CATALOGUE_URL = f"http://127.0.0.1:{srv.server_port}", f"http://127.0.0.1:{srv.server_port}/models"
    try:
        for h in ("vercel", "opencode"): reset_store(h)
        put("vercel", "team-a", {"key": "VK-test-e2e"}); put("opencode", "free-main", {"tier": "free", "key": "OC-test-e2e"})
        vr = m.local_accounts(("vercel",), measure=True)["accounts"][0]
        check("e2e (vercel): the handler received the credentialed request for the credits path", arrived == [("/v1/credits", "Bearer VK-test-e2e")], str(arrived))
        check("e2e (vercel): the result is exactly the two decimal texts, nothing else the provider said",
              vr["usage"]["credits"] == {"kind": "balance", "balance_text": "4.25", "used_text": "0.75"} and vr["usage"]["measured"]
              and "REMOTE-PROSE-MARKER" not in json.dumps(vr) + _real_open(cache_path("vercel")).read(), str(vr["usage"])[:200])
        arrived.clear()
        orow = m.local_accounts(("opencode",), measure=True)["accounts"][0]
        check("e2e (opencode): the handler received ONE catalogue request and it carried no credential", arrived == [("/models", None)], str(arrived))
        probe = dict(orow["usage"]["probe"]); probe.pop("observed_at")
        check("e2e (opencode): the result is exactly the probe counts, nothing the catalogue said",
              probe == {"reachable": True, "http": 200, "models": 2, "key_checked": False} and not orow["usage"]["measured"]
              and "REMOTE-PROSE-MARKER" not in json.dumps(orow) + _real_open(cache_path("opencode")).read(), str(orow["usage"])[:200])
    finally:
        m.VERCEL_BASE, m.OPENCODE_CATALOGUE_URL = real_base, real_cat
        m.observer_http = http
        srv.shutdown()
        for h in ("vercel", "opencode"): reset_store(h)

    # ── 8. repository hygiene: no internal planning vocabulary in the tests or the skill text ──
    here = os.path.dirname(os.path.abspath(__file__))
    pattern = r"(?i)\bround ?\d|original" + r" brief|lane" + r" brief|\brepair" + r"[ -]rounds?\b|\breview" + r"[ -]rounds?\b"
    texts = {n: _real_open(os.path.join(here, n)).read() for n in os.listdir(here) if n.startswith("test_ygg_auth_observ")}
    skill = _real_open(os.path.join(here, "..", "SKILL.md")).read()
    texts["SKILL.md (observed harnesses)"] = skill[skill.index("### Observed harnesses"):skill.index("### One home")]
    hits = {n: re.findall(pattern, t)[:2] for n, t in texts.items()}
    check("hygiene: no internal round or brief names", not any(hits.values()), str({k: v for k, v in hits.items() if v}))

    os.open = _real_os_open; builtins.open = _real_open

print(f"\n{len(PASS)} passed, {len(FAIL)} failed"); sys.exit(1 if FAIL else 0)
