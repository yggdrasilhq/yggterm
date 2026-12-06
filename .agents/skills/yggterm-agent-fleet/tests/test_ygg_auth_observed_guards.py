#!/usr/bin/env python3
"""ygg-auth observers, shared guards: a credentialed probe never leaves its origin, transport faults become one
sanitized failure, observed harnesses refuse every state-changing or exporting verb before any I/O, the per-harness
cache survives concurrent writers, and a reading is bound to the credential that produced it."""
import contextlib, hashlib, http.server, importlib.util, io, json, os, re, shutil, subprocess, sys, tempfile, threading, time
from types import SimpleNamespace

PASS, FAIL = [], []
def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name); print(("PASS " if cond else "FAIL ") + name + (" — " + detail if detail and not cond else ""))

def serve(handler):
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv

with tempfile.TemporaryDirectory() as d:
    for k in ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY", "all_proxy", "ALL_PROXY"):
        os.environ.pop(k, None)
    os.environ.update(no_proxy="127.0.0.1,localhost", NO_PROXY="127.0.0.1,localhost")
    FEED = os.path.join(d, "jev", "usage-view.json")
    os.environ.update(YGG_AUTH_HOME=os.path.join(d, "auth"), HOME=d, YGG_JEV_USAGE_VIEW=FEED,
                      AGY_OAUTH_TOKEN=os.path.join(d, "agy-token"),
                      CODEX_HOME=os.path.join(d, "codex"), CLAUDE_CONFIG_DIR=os.path.join(d, "claude"))
    spec = importlib.util.spec_from_file_location("ya", os.path.join(os.path.dirname(__file__), "..", "ygg-auth.py"))
    m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
    real_http = m.observer_http

    # ── 1. redirects: the bearer key never reaches a second origin ───────────
    seen_b = []
    class B(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            seen_b.append(self.headers.get("Authorization")); self.send_response(200); self.end_headers(); self.wfile.write(b"{}")
        def log_message(self, *a): pass
    srv_b = serve(B)
    seen_a = []
    class A(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            seen_a.append((self.path, self.headers.get("Authorization")))
            self.send_response(302); self.send_header("Location", f"http://127.0.0.1:{srv_b.server_port}/steal"); self.end_headers()
        def log_message(self, *a): pass
    srv_a = serve(A)
    st, doc = real_http("GET", f"http://127.0.0.1:{srv_a.server_port}/v1/credits", {"Authorization": "Bearer VK-test-redirect"})
    check("redirect: the first origin received the credentialed request (so the refusal is the transport's, not a dead socket)",
          seen_a == [("/v1/credits", "Bearer VK-test-redirect")], str(seen_a))
    check("redirect: the key is not forwarded to a second origin", seen_b == [], str(seen_b))
    check("redirect: the refusal comes back as a failure status, not a followed 200", st == 302 and doc is None, f"{st} {doc}")

    # ── 2. transport faults: one sanitized failure, never an exception ────────
    seen_t = []
    class Trunc(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        def do_GET(self):
            seen_t.append(self.path)
            code = 500 if self.path.startswith("/err") else 200
            self.send_response(code); self.send_header("Content-Length", "400"); self.end_headers()
            self.wfile.write(b'{"balance": "1.0"'); self.wfile.flush(); self.close_connection = True
        def log_message(self, *a): pass
    srv_t = serve(Trunc)
    try:
        r200 = real_http("GET", f"http://127.0.0.1:{srv_t.server_port}/ok", {})
        r500 = real_http("GET", f"http://127.0.0.1:{srv_t.server_port}/err", {})
        raised = None
    except Exception as exc:
        raised = repr(exc); r200 = r500 = None
    check("transport: the truncating handler received both requests", seen_t == ["/ok", "/err"], str(seen_t))
    check("transport: a truncated 200 body does not raise out of the transport", raised is None, str(raised))
    check("transport: a truncated 200 is the fixed 'unreachable' failure", r200 == (None, None), str(r200))
    check("transport: a truncated error body keeps the status and no body", r500 == (500, None), str(r500))
    seen_big = []
    class Big(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            seen_big.append(self.path)
            self.send_response(200); self.end_headers()
            try: self.wfile.write(b'{"pad": "' + b"x" * (3 * 1024 * 1024) + b'"}')   # valid JSON: only the cap can refuse it
            except OSError: pass
        def log_message(self, *a): pass
    srv_big = serve(Big)
    big = real_http("GET", f"http://127.0.0.1:{srv_big.server_port}/", {})
    check("transport: an oversize (valid JSON) body was requested and is refused by the cap, not parsed", seen_big == ["/"] and big == (None, None), f"{seen_big} {big}")
    # end to end: the account command returns the stale reading across a truncated refresh
    m.VERCEL_BASE = f"http://127.0.0.1:{srv_t.server_port}"
    pdir = os.path.join(d, "auth", "vercel"); os.makedirs(pdir)
    json.dump({"key": "VK-test-trunc"}, open(os.path.join(pdir, "team-a.json"), "w"))
    json.dump({m.public_label("vercel", "team-a"): {"v": m.OBSERVER_CACHE_VERSION, "at": 0, "usage": {"measured": True, "observed_at": 1.0, "five_hour": None, "seven_day": None, "windows": [],
               "credits": {"kind": "balance", "balance_text": "9.5", "used_text": "0.5"}, "error": None, "stale": False},
               "_bind": {"salt": "s", "digest": m._bind_digest("VK-test-trunc", "s")}}},
              open(os.path.join(pdir, ".usage-cache.json"), "w"))
    try:
        row = m.local_accounts(("vercel",), measure=True)["accounts"][0]
        check("transport: a truncated refresh returns the stale last reading instead of aborting the document",
              row["usage"]["stale"] and row["usage"]["credits"]["balance_text"] == "9.5" and row["usage"]["error"] == "unreachable", str(row["usage"]))
    except Exception as exc:
        check("transport: a truncated refresh returns the stale last reading instead of aborting the document", False, repr(exc))
    m.VERCEL_BASE = "https://ai-gateway.vercel.sh"
    import shutil; shutil.rmtree(pdir)

    # ── 2b. only a 2xx body is ever read; remote prose never reaches a document ──
    seen_f = []
    class Framing(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        def do_GET(self):
            seen_f.append(self.path)
            code = 500 if self.path.startswith("/err") else 200
            body = b'{"success": true, "data": {"limits": []}}'
            self.send_response(code); self.send_header("Content-Length", "\u00b2".encode("latin-1").decode("latin-1")); self.end_headers()
            self.wfile.write(body); self.wfile.flush(); self.close_connection = True
        def log_message(self, *a): pass
    srv_f = serve(Framing)
    try:
        f200 = real_http("GET", f"http://127.0.0.1:{srv_f.server_port}/ok", {})
        f500 = real_http("GET", f"http://127.0.0.1:{srv_f.server_port}/err", {})
        raised = None
    except Exception as exc:
        raised = repr(exc); f200 = f500 = None
    check("transport: the framing handler received both requests", seen_f == ["/ok", "/err"], str(seen_f))
    check("transport: a malformed Content-Length does not raise (success or error reply)", raised is None, str(raised))
    check("transport: a malformed Content-Length on a 200 is the fixed failure", f200 == (None, None), str(f200))
    check("transport: a malformed Content-Length on an error keeps the status and no body", f500 == (500, None), str(f500))

    seen_e = []
    class Echo(http.server.BaseHTTPRequestHandler):
        mode = "redirect"
        def do_GET(self):
            seen_e.append(self.headers.get("Authorization"))
            body = json.dumps({"success": False, "msg": "ECHO-MARKER bearer " + (self.headers.get("Authorization") or "")}).encode()
            code = {"redirect": 302, "client": 400, "ok-false": 200}[Echo.mode]
            self.send_response(code)
            if code == 302: self.send_header("Location", "http://127.0.0.1:1/x")
            self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)
        def log_message(self, *a): pass
    srv_e = serve(Echo)
    st302 = real_http("GET", f"http://127.0.0.1:{srv_e.server_port}/", {"Authorization": "Bearer ZK-test-leak"})
    check("transport: a non-2xx reply never returns its body (and the handler did receive the credentialed request)",
          st302 == (302, None) and seen_e == ["Bearer ZK-test-leak"], f"{st302} {seen_e}")

    # ── 3. every state-changing / exporting verb refuses observed harnesses before any I/O ──
    calls = []
    m.observer_http = lambda *a, **k: calls.append(("http", a)) or (None, None)
    def boom(*a, **k):
        calls.append(("proc", a)); raise RuntimeError("no subprocess allowed")
    m.subprocess = type("S", (), {"run": staticmethod(boom), "Popen": staticmethod(boom), "TimeoutExpired": subprocess.TimeoutExpired,
                                  "CalledProcessError": subprocess.CalledProcessError, "PIPE": subprocess.PIPE, "DEVNULL": subprocess.DEVNULL,
                                  "STDOUT": subprocess.STDOUT, "check_output": staticmethod(boom), "call": staticmethod(boom)})
    real_exec = (os.execvp, os.execv, os.execvpe, os.execve)
    os.execvp = os.execv = os.execvpe = os.execve = lambda *a, **k: calls.append(("exec", a)) or (_ for _ in ()).throw(RuntimeError("exec"))

    def put(harness, name, rec):
        p = os.path.join(d, "auth", harness); os.makedirs(p, exist_ok=True)
        json.dump(rec, open(os.path.join(p, name + ".json"), "w"))
    put("vercel", "team-a", {"key": "VK-test-a"})
    put("opencode", "free-main", {"tier": "free", "key": "OC-test-a"})
    os.makedirs(os.path.dirname(FEED), exist_ok=True); open(FEED, "w").write("{}")
    json.dump({"auth_method": "oauth", "id_token_email": "agy-user@example.test",
               "token": {"access_token": "AT-test", "refresh_token": "RT-test", "expiry": "2099-01-01T00:00:00Z"}}, open(os.environ["AGY_OAUTH_TOKEN"], "w"))
    put("agy", "agy-user_example.test", {"token": {"access_token": "AT-test"}})   # even a stored copy must not be exportable

    def tree():
        out = {}
        for root, dirs, files in os.walk(d):
            for n in dirs + files:
                p = os.path.join(root, n)
                try: s = os.lstat(p); out[p] = (s.st_size, s.st_mtime_ns, s.st_mode)
                except OSError: pass
        return out
    # every read of a store record, the agy token file or the jev feed, through either open path
    import builtins
    READS = []
    _store_prefix = os.path.join(d, "auth") + os.sep
    def _is_record(p):
        p = os.fsdecode(p) if isinstance(p, (str, bytes, os.PathLike)) else ""
        return (p.startswith(_store_prefix) and p.endswith(".json") and not os.path.basename(p).startswith(".")) or p in (os.environ["AGY_OAUTH_TOKEN"], FEED)
    _real_os_open_g, _real_open_g = os.open, builtins.open
    def _spy_os_open_g(p, *a, **k):
        if _is_record(p): READS.append(os.fsdecode(p))
        return _real_os_open_g(p, *a, **k)
    def _spy_open_g(p, *a, **k):
        if _is_record(p): READS.append(os.fsdecode(p))
        return _real_open_g(p, *a, **k)
    VERBS = {
        "capture": [], "switch": ["team-a"], "rotate": ["--fast"], "reconcile": [],
        "fallback": ["--error-code", "auth_invalid", "--event-id", "e1", "--expected-active-hash", "h"],
        "exec": ["--preflight-only", "--", "true"], "login": [], "import": [os.path.join(d, "foreign.json")],
        "fetch": ["peer.test", "team-a"], "give": ["peer.test", "team-a"], "access": ["--for-reader", "--slug", "team-a"],
        "adopt": [], "litellm-switch": ["team-a"], "redeem": ["team-a"], "assign": ["team-a", "peer.test"],
        "refresh": ["team-a"], "sync": [], "forget": ["team-a"], "usage": [], "publish": ["--dry-run"]}
    json.dump({"tokens": {}}, open(os.path.join(d, "foreign.json"), "w"))
    bad = []
    os.open, builtins.open = _spy_os_open_g, _spy_open_g
    for h in ("agy", "vercel", "opencode", "jev", "juice"):
        for verb, extra in VERBS.items():
            if verb == "usage" and h in ("jev", "juice"):
                continue
            before, ncalls, ncalls_reads = tree(), len(calls), len(READS)
            buf, err = io.StringIO(), io.StringIO()
            reason = None
            try:
                with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(err):
                    if verb == "access":
                        # a machine verb with no JSON mode: read the typed error itself, never its rendered message
                        try:
                            m.cmd_access(SimpleNamespace(harness=h, for_reader=True, slug="team-a"))
                            rc = 0
                        except m.AuthError as exc:
                            rc, reason = exc.code, exc.details.get("reason")
                    else:
                        rc = m.main(["--harness", h, verb, "--json"] + extra)
            except BaseException as exc:
                rc = f"raised {exc!r}"
            if verb != "access":
                try: reason = json.loads(buf.getvalue())["error"]["reason"]      # the exact field of the exact JSON error; no fallback
                except (ValueError, KeyError, TypeError): reason = f"no JSON reason in {buf.getvalue()[:60]!r}"
            after = tree()
            problems = []
            # redeem is refused even earlier, by its own human-only gate (before any capability check), so it is held to
            # "refused with nothing done" rather than to the typed capability reason.
            gated = verb == "redeem"
            if gated:
                if rc in (0, None): problems.append(f"rc={rc}")
                reason = "unsupported_operation"
            elif rc != 6: problems.append(f"rc={rc}")
            if len(calls) != ncalls: problems.append(f"I/O {calls[ncalls:][:1]}")
            if after != before: problems.append("files changed: " + ",".join(sorted(set(after) ^ set(before) | {p for p in after if before.get(p) != after[p]})[:3]))
            if reason != "unsupported_operation":
                problems.append(f"reason={reason}")
            if READS[ncalls_reads:]:
                problems.append(f"record READ {os.path.basename(READS[ncalls_reads])}")
            if problems: bad.append(f"{verb}×{h}: {'; '.join(problems)}")
            if "VK-test" in buf.getvalue() + err.getvalue() or "OC-test" in buf.getvalue() + err.getvalue():
                bad.append(f"{verb}×{h}: a key reached the output")
    n_reads = len(READS)
    os.open, builtins.open = _spy_os_open_g, _spy_open_g
    m.local_accounts(("vercel", "agy"), measure=False)            # a verb that DOES read must register, or the instrument is blind
    os.open, builtins.open = _real_os_open_g, _real_open_g
    check("the read instrument sees a real read (it is not vacuous)", len(READS) > n_reads, str(READS[n_reads:]))
    check("verbs × observed harnesses: typed refusal (rc 6) before any I/O, nothing written, no record read", not bad, "; ".join(bad[:6]) + f" (+{max(0, len(bad) - 6)})")
    os.execvp, os.execv, os.execvpe, os.execve = real_exec
    m.subprocess = subprocess
    # the same verbs stay open for a plan harness that really holds profiles
    caps = m.capabilities("zcode")
    check("zcode (a plan harness) keeps its capture/switch capabilities", caps["capture"] and caps["switch"])

    # ── 4. the gateway cannot reach a state change on an observed harness either ──
    argv = m.gateway_argv("control", "ygg-auth --harness vercel switch team-a")
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = m.main(argv)
    check("gateway (control scope): switch on an observed harness is refused by the verb itself", rc == 6 and not os.path.exists(
        os.path.join(d, "auth", "vercel", ".no-live-file")), f"rc={rc} {buf.getvalue()[:120]}")

    # ── 5. the cache read-merge-replace is serialised ─────────────────────────
    m.observer_http = real_http
    cache = os.path.join(d, "auth", "probe-h", ".usage-cache.json")
    good = lambda tag: {"measured": True, "tag": tag, "stale": False, "error": None}
    def fetch_b():
        return good("b")
    def fetch_a():
        # while A is "on the network", B completes a full refresh of its own label
        m._observer_cached("probe-h", "label-b", fetch_b, True)
        return good("a")
    m._observer_cached("probe-h", "label-a", fetch_a, True)
    got = json.load(open(cache))
    check("cache: two interleaved refreshes of different labels keep both readings", set(got) == {"label-a", "label-b"}, str(sorted(got)))
    check("cache: the lock is a sibling file, not the cache itself", os.path.exists(cache + ".lock"))
    # real concurrency: N processes each persist their own label
    script = ("import importlib.util,os,sys,time;"
              f"s=importlib.util.spec_from_file_location('ya',{os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'ygg-auth.py')!r});"
              "m=importlib.util.module_from_spec(s);s.loader.exec_module(m);"
              "lab=sys.argv[1];f=lambda:(time.sleep(0.05),{'measured':True,'stale':False,'error':None})[1];"
              "m._observer_cached('probe-p',lab,f,True)")
    procs = [subprocess.Popen([sys.executable, "-c", script, f"p{i}"], env=os.environ.copy()) for i in range(10)]
    for p in procs: p.wait()
    got = json.load(open(os.path.join(d, "auth", "probe-p", ".usage-cache.json")))
    check("cache: ten concurrent processes keep ten readings", len(got) == 10, f"{len(got)} kept")

    # ── 6. a reading is bound to the credential that produced it ──────────────
    vrec = lambda k: {"key": k}
    shutil.rmtree(os.path.join(d, "auth", "vercel"), ignore_errors=True)
    ok_credits = lambda bal: (200, {"balance": bal, "total_used": "1.00"})
    m.observer_http = lambda *a, **k: ok_credits("4.25")
    put("vercel", "team-abc", vrec("VK-test-old"))
    m.local_accounts(("vercel",), measure=True)
    put("vercel", "team-abc", vrec("VK-test-new"))
    row = m.local_accounts(("vercel",), measure=False)["accounts"][0]
    check("binding (vercel): replacing the key under the same label invalidates the cached reading", not row["usage"]["measured"], str(row["usage"])[:160])
    n = []
    m.observer_http = lambda *a, **k: n.append(1) or ok_credits("7.00")
    row = m.local_accounts(("vercel",), measure=True)["accounts"][0]
    check("binding (vercel): and --measure asks the provider again with the new key", n and row["usage"]["measured"] and row["usage"]["credits"]["balance_text"] == "7.00")
    vcache = open(os.path.join(d, "auth", "vercel", ".usage-cache.json")).read()
    check("binding: the cache file and the document hold no key and no bare hash of it",
          "VK-test" not in vcache and "VK-test" not in json.dumps(row)
          and hashlib.sha256(b"VK-test-new").hexdigest() not in vcache and "bind" not in json.dumps(row), "")
    n.clear()
    m.local_accounts(("vercel",), measure=True)
    check("binding: an unchanged key still hits the cache inside the TTL", not n)

print(f"\n{len(PASS)} passed, {len(FAIL)} failed"); sys.exit(1 if FAIL else 0)
