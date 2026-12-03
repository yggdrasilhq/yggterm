#!/usr/bin/env python3
"""ygg-auth reader cache: bundle validation, ssh config, usage bounds and the usage cache lock.

  1. A codex access bundle is validated against the native field types on BOTH sides of the wire:
     account_id and last_refresh are canonicalized, the renewal fields (last_refresh and the token
     expiry) are type-checked, a malformed bundle is rejected before anything is stored, and the
     writer refuses to serve a record whose bundle would carry anything credential-bearing.
  2. The restricted reader key's ssh invocation uses a dedicated minimal config: only that identity,
     no agent, no connection sharing.
  3. A usage reading is bounded per field (a percentage is 0..100, a timestamp is not in the future)
     and a newer BAD reading never replaces a good one: a typed peer reading that keeps no usable quota,
     and a local response that lacks quota evidence (a local response carrying a verdict flag is taken as sent).
  4. The usage cache is read-compared-written under the fleet lock: a peer merge and a local
     measurement racing each other cannot lose either update.
"""
import base64, contextlib, importlib.util, io, json, os, subprocess, sys, tempfile, textwrap, time

PASS, FAIL = [], []


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(("PASS " if cond else "FAIL ") + name + (" — " + detail if detail and not cond else ""))


os.environ.pop("YGG_AUTH_GATEWAY_KEY", None)
root = tempfile.mkdtemp(prefix="ygg-roster-cache-")
os.environ.update(YGG_AUTH_HOME=os.path.join(root, "auth"), HOME=root,
                  CLAUDE_CONFIG_DIR=os.path.join(root, ".claude"), CODEX_HOME=os.path.join(root, ".codex"),
                  ZCODE_AUTH_FILE=os.path.join(root, "zcode", "provider_config.json"),
                  AUTOCLAW_PLAN_FILE=os.path.join(root, "autoclaw.json"),
                  AGY_OAUTH_TOKEN=os.path.join(root, "agy-token"))
SCRIPT = os.path.abspath(os.environ.get("YGG_AUTH_SCRIPT") or os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "ygg-auth.py"))


def load(tag):
    spec = importlib.util.spec_from_file_location("ya_" + tag, SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


m = load("main")
assert m.STORE_ROOT.startswith(root), "test must never touch a real store"


class UnexpectedHttp(BaseException):
    pass


def _no_http(req, *a, **k):
    raise UnexpectedHttp("unexpected HTTP call: " + str(getattr(req, "full_url", req))[:80])


import urllib.request
urllib.request.urlopen = _no_http
m.observer_http = lambda *a, **k: _no_http("observer_http")


def jwt(claims):
    enc = lambda d: base64.urlsafe_b64encode(json.dumps(d).encode()).decode().rstrip("=")
    return enc({"alg": "none"}) + "." + enc(claims) + ".sig"


def iso(epoch, frac="000000000"):
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(epoch)) + "." + frac + "Z"


EMAIL, SLUG = "r@example.test", "r_example.test"
ACCT = "acct-r"
GRANT = "ZK-test-refresh-cache-0001"


def record(exp_in=10 * 86400, refreshed_ago=3600, grant=GRANT, account_id=ACCT):
    access = jwt({"exp": int(time.time() + exp_in), "https://api.openai.com/profile": {"email": EMAIL},
                  "https://api.openai.com/auth": {"chatgpt_account_id": ACCT, "chatgpt_plan_type": "plus"}})
    return {"auth_mode": "chatgpt", "OPENAI_API_KEY": None,
            "tokens": {"id_token": jwt({"email": EMAIL}), "access_token": access, "refresh_token": grant, "account_id": account_id},
            "last_refresh": iso(time.time() - refreshed_ago)}


def stored(path_slug=SLUG):
    p = os.path.join(m.store_dir("codex"), path_slug + ".json")
    return json.load(open(p)) if os.path.exists(p) else None


def reset_store():
    p = os.path.join(m.store_dir("codex"), SLUG + ".json")
    if os.path.exists(p):
        os.unlink(p)


def apply(bundle, writer="hostw"):
    try:
        m.apply_reader_bundle("codex", SLUG, bundle, writer)
        return None
    except m.AuthError as exc:
        return exc


# ---- 1. the bundle against the native field types ---------------------------------------------
good = m.access_bundle(record(), "codex", SLUG)
reset_store()
err = apply(good)
rec = stored()
check("a well-formed bundle installs a reader copy", err is None and rec and "ygg-reader:hostw" in json.dumps(rec), str(err))
check("the installed copy holds no grant", rec and GRANT not in json.dumps(rec))
reset_store()

SENT = "ZK-test-sentinel-cache"
bad_cases = {
    "account_id is an object": {"account_id": {"id": SENT}},
    "account_id is a number": {"account_id": 7},
    "account_id has a newline": {"account_id": "acct-r\nx"},
    "account_id has a space": {"account_id": "acct r"},
    "account_id is far too long": {"account_id": "a" * 500},
    "account_id disagrees with the token's claim": {"account_id": "acct-other"},
    "last_refresh is a number": {"last_refresh": 1790000000},
    "last_refresh is not a time": {"last_refresh": "yesterday-ish"},
    "last_refresh has no zone": {"last_refresh": "2026-12-01T00:00:00"},
    "last_refresh is in the future": {"last_refresh": iso(time.time() + 3 * 86400)},
    "last_refresh is an object": {"last_refresh": {"t": SENT}},
    "the renewal expiry is text": {"access_expires_at": "soon"},
    "the renewal expiry is a bool": {"access_expires_at": True},
    "the renewal expiry is not finite": {"access_expires_at": float("inf")},
    "the renewal expiry is an object": {"access_expires_at": {"t": SENT}},
    "the renewal expiry is absurd": {"access_expires_at": 1e18},
    "the renewal expiry disagrees with the token": {"access_expires_at": time.time() + 900 * 86400},
    "access_token has whitespace": {"access_token": good["access_token"] + "\n" + SENT},
    "access_token is huge": {"access_token": "a." * 40000},
    "id_token is an object": {"id_token": {"t": SENT}},
}
for label, patch in bad_cases.items():
    reset_store()
    err = apply({**good, **patch})
    check(f"rejected: {label}", err is not None and err.details.get("reason") in ("bad_bundle", "identity_mismatch") and stored() is None,
          str(err) + str(stored())[:100])
    check(f"rejected, and the message echoes nothing of it: {label}", err is not None and SENT not in str(err) + json.dumps(err.details, default=str))

# canonical forms
reset_store()
ago = time.time() - 7200
off = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(ago + 5.5 * 3600)) + ".25+05:30"
canon = apply({**good, "last_refresh": off})
rec = stored() or {}
want = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(ago)) + ".250000000Z"
check("a non-UTC last_refresh is stored in codex's own UTC form (Z, nine digits)", canon is None and rec.get("last_refresh") == want, str(rec.get("last_refresh")) + " != " + want)
reset_store()
for native in (iso(ago), iso(ago, "123456789"), time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(ago)) + ".123456+00:00"):
    err = apply({**good, "last_refresh": native})
    check(f"a UTC last_refresh is kept exactly as written: {native[-16:]}", err is None and (stored() or {}).get("last_refresh") == native, str(err))
    reset_store()
reset_store()
extra = apply({**good, "refresh_token": SENT, "tokens": {"refresh_token": SENT}, "note": SENT})
check("keys outside the bundle shape are ignored, never stored", extra is None and SENT not in json.dumps(stored() or {}))
reset_store()
check("a missing renewal expiry is fine (the token's own claim is the authority)",
      apply({k: v for k, v in good.items() if k != "access_expires_at"}) is None)
reset_store()

# the reader-key door serves a stored bundle only if a reader would accept it, and nothing credential-bearing leaves it
os.makedirs(m.store_dir("codex"), exist_ok=True)


def serve(rec_, slug=SLUG):
    m.atomic_write_json(os.path.join(m.store_dir("codex"), slug + ".json"), rec_)
    m.stamp_provenance("codex", slug, record=rec_, writer=m.HOSTNAME, role="writer", source="capture", writer_updated_at=time.time())
    out, errb = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(errb):
        try:
            rc = m.main(["--harness", "codex", "access", "--slug", slug, "--for-reader", "--stored-only"])
        except SystemExit as exc:
            rc = exc.code if isinstance(exc.code, int) else 2
    return rc, out.getvalue(), errb.getvalue()


open(m.FLEET_HOSTS_FILE, "w").write(m.HOSTNAME)
rc, o_, e_ = serve(record())
b_ = json.loads(o_) if rc == 0 and o_.strip().startswith("{") else {}
check("the writer serves a well-formed bundle", rc == 0 and b_.get("access_token"), (o_ + e_)[:200])
check("the served bundle holds exactly the five native fields", set(b_) <= {"access_token", "id_token", "account_id", "last_refresh", "access_expires_at", "usage"}
      and {"access_token", "id_token", "account_id", "last_refresh"} <= set(b_), str(sorted(b_)))
for label, rec_ in (
        ("an account_id holding the refresh grant", record(account_id=GRANT)),
        ("an account_id that is an object", {**record(), "tokens": {**record()["tokens"], "account_id": {"g": GRANT}}}),
        ("a last_refresh that is not a time", {**record(), "last_refresh": "not a time " + GRANT}),
        ("an id_token carrying the grant as text", {**record(), "tokens": {**record()["tokens"], "id_token": "x.y." + GRANT}})):
    rc, o_, e_ = serve(rec_)
    check(f"the stored-only door refuses a record with {label}", rc != 0 and GRANT not in o_ + e_ and not o_.strip(), (o_ + e_)[:200])

# the validator's typed refusals: a malformed token or time is a typed None, never an exception
def _tok(claims_raw):
    enc = lambda b: base64.urlsafe_b64encode(b).decode().rstrip("=")
    return enc(b'{"alg":"none"}') + "." + enc(claims_raw) + ".sig"
good_b = {"access_token": record()["tokens"]["access_token"], "id_token": record()["tokens"]["id_token"],
          "account_id": ACCT, "last_refresh": record()["last_refresh"]}
check("the fixture bundle itself validates", m.validated_codex_bundle(good_b) is not None)
for label, bad in (
        ("a list as the id token payload", {**good_b, "id_token": _tok(b"[1,2]")}),
        ("a scalar as the access token payload", {**good_b, "access_token": _tok(b"7")}),
        ("an access token with no account claim anywhere", {**good_b, "id_token": _tok(b'{"x":1}'), "access_token": _tok(b'{"exp":4102444800}')}),
        ("a non-finite access token expiry", {**good_b, "access_token": _tok(b'{"exp":NaN,"https://api.openai.com/auth":{"chatgpt_account_id":"%s"}}' % ACCT.encode())}),
        ("an access token expiry far beyond any real lifetime", {**good_b, "access_token": _tok(b'{"exp":99999999999,"https://api.openai.com/auth":{"chatgpt_account_id":"%s"}}' % ACCT.encode())}),
        ("a time zone offset of 99:99", {**good_b, "last_refresh": "2026-12-01T00:00:00.000000000+99:99"}),
        ("a time zone offset of 05:75", {**good_b, "last_refresh": "2026-12-01T00:00:00+05:75"})):
    try:
        got = m.validated_codex_bundle(bad)
        check(f"the validator returns None for {label}", got is None, str(got)[:80])
    except Exception as exc:
        check(f"the validator returns None for {label}", False, "raised " + type(exc).__name__)

# ---- 2. the restricted key's ssh invocation ----------------------------------------------------
calls = []


kwargs_seen = []


def fake_run(cmd, **kw):
    kwargs_seen.append(kw)
    calls.append(list(cmd))
    return subprocess.CompletedProcess(cmd, 0, b"{}", b"")


m.subprocess = type("S", (), {"run": staticmethod(fake_run), "TimeoutExpired": subprocess.TimeoutExpired,
                              "CompletedProcess": subprocess.CompletedProcess, "PIPE": subprocess.PIPE,
                              "DEVNULL": subprocess.DEVNULL})
m.ssh_gateway("user@peer.example.test", "slugs --harness codex", "/k/reader-key")
cmd = calls[-1]
opts = {}
for i, a in enumerate(cmd):
    if a == "-o":
        k, _, v = cmd[i + 1].partition("=")
        opts[k.lower()] = v
check("the reader key's ssh reads no user config (-F /dev/null)", "-F" in cmd and cmd[cmd.index("-F") + 1] == "/dev/null", str(cmd))
check("only the named identity is offered", "-i" in cmd and cmd[cmd.index("-i") + 1] == "/k/reader-key" and opts.get("identitiesonly") == "yes", str(cmd))
check("no agent is consulted", opts.get("identityagent") == "none", str(opts))
check("no connection is shared with another login", opts.get("controlmaster") == "no" and opts.get("controlpath") == "none", str(opts))
check("batch mode and no forwarding", opts.get("batchmode") == "yes" and opts.get("clearallforwardings") == "yes" and opts.get("forwardagent") in (None, "no"), str(opts))
check("the request runs with its stdin closed: nothing the caller's stdin holds can be forwarded",
      kwargs_seen[-1].get("stdin") == subprocess.DEVNULL, str(kwargs_seen[-1]))
check("the destination and the bare sentence are the last two arguments", cmd[-2:] == ["user@peer.example.test", "slugs --harness codex"], str(cmd[-3:]))
m.subprocess = subprocess

# ---- 3. numeric bounds, and a newer bad reading never replaces a good one -----------------------
CACHE = os.path.join(m.store_dir("codex"), ".usage-cache.json")
now = time.time()
okwin = {"used_percent": 40, "window_minutes": 300, "reset_at": now + 3600, "reset_in_minutes": 60}
goodsnap = {"ok": True, "plan_type": "plus", "primary": okwin, "secondary": {**okwin, "used_percent": 10}}
T = m._typed_usage_snap
check("a percentage inside 0..100 survives, edges included",
      all((T({**goodsnap, "primary": {"used_percent": v}}) or {}).get("primary", {}).get("used_percent") == v for v in (0, 0.5, 100, 99.99)))
for v in (-1, -0.001, 100.001, 101, 1000, 1e9, float("nan"), float("inf")):
    t = T({**goodsnap, "primary": {"used_percent": v}, "secondary": {"used_percent": v}})
    check(f"a percentage of {v} is not a reading", t is None, str(t))
t = T({**goodsnap, "primary": {"used_percent": 500}})
check("one bad window drops that window and keeps the good one", t and "primary" not in t and t["secondary"]["used_percent"] == 10, str(t))
t = T({**goodsnap, "banked_weekly_left": 250})
check("a stated weekly remainder is never copied: it is derived from the validated secondary window",
      t and t.get("banked_weekly_left") == 90, str(t))
t = T({**goodsnap, "banked_weekly_left": 3, "secondary": None})
check("a weekly remainder with no validated secondary window behind it is dropped", t and "banked_weekly_left" not in t, str(t))
t = T({**goodsnap, "primary": {**okwin, "window_minutes": -5, "reset_in_minutes": -1}})
check("a negative duration is dropped, the percentage stays", t and t["primary"] == {"used_percent": 40, "reset_at": okwin["reset_at"]}, str(t))
claude_snap = {**goodsnap, "observed_at": now - 30}
check("a claude reading keeps a past observed_at", (T(claude_snap, "claude") or {}).get("observed_at") == claude_snap["observed_at"])
check("a claude reading observed in the future is not a reading", T({**goodsnap, "observed_at": now + 3600}, "claude") is None)
check("observed_at inside the clock-skew allowance is kept", (T({**goodsnap, "observed_at": now + 30}, "claude") or {}).get("observed_at") is not None)

os.makedirs(os.path.dirname(CACHE), exist_ok=True)
t0 = now - 600
m.atomic_write_json(CACHE, {SLUG: {"at": t0, "snap": goodsnap}})
before = open(CACHE, "rb").read()
for label, usage in (("a percentage of 900", {"at": now, "snap": {**goodsnap, "primary": {"used_percent": 900}, "secondary": {"used_percent": -4}}}),
                     ("a future observed_at", {"at": now, "snap": {**goodsnap, "observed_at": now + 86400}}),
                     ("a future at", {"at": now + 86400, "snap": goodsnap})):
    m._merge_peer_usage("codex", SLUG, usage, "hostw")
    check(f"a newer peer reading with {label} replaces nothing", open(CACHE, "rb").read() == before)
# a held entry dated in the future is not a good reading and must not shut out real ones
m.atomic_write_json(CACHE, {SLUG: {"at": now + 10 ** 7, "snap": goodsnap}})
m._merge_peer_usage("codex", SLUG, {"at": now - 5, "snap": {**goodsnap, "primary": {"used_percent": 61}}}, "hostw")
kept = json.load(open(CACHE))[SLUG]
check("an entry stamped in the future does not shut out a real peer reading", kept["snap"]["primary"]["used_percent"] == 61 and kept["at"] <= time.time() + 60, str(kept)[:200])

# a local measurement that is not a quota reading keeps the good entry (HTTP ok, no evidence)
m.atomic_write_json(CACHE, {SLUG: {"at": now - 4000, "snap": goodsnap}})
rec_ = record()
m.usage_snapshot = lambda r: {"ok": True, "plan_type": "plus"}          # success status, no quota evidence at all
view = m._account_usage("codex", SLUG, rec_, None, True)
held = json.load(open(CACHE))[SLUG]
check("an ok response with no quota evidence does not replace the good cached reading", held["snap"].get("primary") == okwin and held["at"] == now - 4000, str(held)[:200])
check("and the document still shows the last good reading, not an empty one", (view.get("five_hour") or {}).get("used_percent") == 40, str(view)[:200])
m.usage_snapshot = lambda r: {"ok": True, "plan_type": "plus", "primary": {"used_percent": 250}}   # out of range
m._account_usage("codex", SLUG, rec_, None, True)
# the boundary: a local response that carries NO quota evidence (here, its only window is out of range
# and it has no boolean verdict) keeps the held reading. A local response that does carry a verdict
# flag is quota evidence and is taken as the provider sent it; that path is not range-checked.
check("a local response whose only window is out of range, with no verdict flag, does not replace it either",
      json.load(open(CACHE))[SLUG]["snap"].get("primary") == okwin)
m.usage_snapshot = lambda r: {"ok": True, "plan_type": "plus", "primary": {"used_percent": 22}}
m._account_usage("codex", SLUG, rec_, None, True)
check("a good local reading does replace it", json.load(open(CACHE))[SLUG]["snap"]["primary"]["used_percent"] == 22)

# ---- 4. read-compare-write under the fleet lock -----------------------------------------------
with m.fleet_lock():
    with m.fleet_lock():
        pass
check("the fleet lock can be taken again by the process that holds it (no self-deadlock)", True)
fd = os.open(m.LOCK_FILE, os.O_RDWR)
import fcntl
try:
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    free = True
    fcntl.flock(fd, fcntl.LOCK_UN)
except OSError:
    free = False
os.close(fd)
check("the lock is free once the outermost holder leaves", free)

# Two processes race on one cache file. A is a local measurement whose critical section is held open
# until released; B is a peer merge that starts while A is inside it. Both touch the SAME slug: A's entry
# is the older one, B's is newer, so the lock decides the answer. With the lock B waits, reads A's entry
# inside its own section and replaces it; without it B reads the file before A writes, and A's write
# lands over B's (the newer reading is lost).
m.atomic_write_json(CACHE, {})
env = dict(os.environ)
runner = textwrap.dedent('''\
    import importlib.util, sys, time, json, fcntl
    spec = importlib.util.spec_from_file_location("y", sys.argv[1]); y = importlib.util.module_from_spec(spec); spec.loader.exec_module(y)
    role, marker, release, started = sys.argv[2], sys.argv[3], sys.argv[4], sys.argv[5]
    import os
    now = time.time()
    snap = lambda pct: {"ok": True, "plan_type": "plus", "primary": {"used_percent": pct}}
    if role == "local":
        def decide(cache):
            open(marker, "w").write("inside")      # critical section entered, cache loaded
            for _ in range(400):                   # held open until the test releases it
                if os.path.exists(release):
                    break
                time.sleep(0.05)
            cache["local_example.test"] = {"at": now, "snap": snap(33)}
            cache["shared_example.test"] = {"at": now - 200, "snap": snap(33)}
            return True
        y._usage_cache_commit("codex", decide)
    else:
        real_flock = fcntl.flock
        def flock(fd, op):                          # the acquisition attempt itself is what is announced
            open(started, "w").write("acquiring")
            return real_flock(fd, op)
        y.fcntl.flock = flock
        y._merge_peer_usage("codex", "shared_example.test", {"at": now - 100, "snap": snap(44)}, "hostw")
''')
rp = os.path.join(root, "runner.py")
open(rp, "w").write(runner)
marker = os.path.join(root, "inside.marker")
release, started = os.path.join(root, "release.marker"), os.path.join(root, "started.marker")


def wait_for(cond, seconds=15):
    end = time.time() + seconds
    while time.time() < end:
        if cond():
            return True
        time.sleep(0.02)
    return False


def blocked_on_a_lock(pid):
    """True when /proc/locks lists `pid` as a WAITER (a row introduced by `->`): the kernel's own record
    that it is blocked in flock, rather than merely not yet scheduled."""
    try:
        return any("->" in row and f" {pid} " in row for row in open("/proc/locks").read().splitlines())
    except OSError:
        return None


pa = subprocess.Popen([sys.executable, rp, SCRIPT, "local", marker, release, started], env=env)
check("the local writer entered its critical section", wait_for(lambda: os.path.exists(marker)))
pb = subprocess.Popen([sys.executable, rp, SCRIPT, "peer", marker, release, started], env=env)
check("the peer reached its lock acquisition", wait_for(lambda: os.path.exists(started)))
if blocked_on_a_lock(pb.pid) is None:
    time.sleep(1.0)       # no /proc/locks on this platform: the best available stand-in for the handshake
    waiting = pb.poll() is None
else:
    waiting = wait_for(lambda: blocked_on_a_lock(pb.pid))
check("the peer is BLOCKED on the lock the local writer holds (the kernel lists it as a waiter)", waiting)
blocked = pb.poll() is None and "shared_example.test" not in json.load(open(CACHE))
open(release, "w").write("go")
pa.wait(); pb.wait()
final = json.load(open(CACHE))
check("both racing writers exited cleanly", pa.returncode == 0 and pb.returncode == 0, f"{pa.returncode} {pb.returncode}")
check("the local writer's other entry is in the cache", "local_example.test" in final, str(sorted(final)))
check("the peer merge could not complete while the local writer held the lock", blocked)
shared = final.get("shared_example.test") or {}
check("the NEWER peer reading for the same slug is the one retained (the local write did not land over it)",
      (shared.get("snap") or {}).get("primary", {}).get("used_percent") == 44 and (shared.get("snap") or {}).get("from_peer") == "hostw", str(shared)[:200])

# the same pair of writers in the order the lock allows, with the peer FIRST and the reload inside the section
m.atomic_write_json(CACHE, {"older_example.test": {"at": now, "snap": goodsnap}})
m._merge_peer_usage("codex", "peer_example.test", {"at": time.time() - 1, "snap": goodsnap}, "hostw")
y_ = json.load(open(CACHE))
check("a merge keeps every other slug's entry", {"older_example.test", "peer_example.test"} <= set(y_))
check("no temp file is left beside the cache", not [f for f in os.listdir(os.path.dirname(CACHE)) if f.startswith(".tmp-auth-")])

print(f"\n{len(PASS)} passed, {len(FAIL)} failed")
sys.exit(1 if FAIL else 0)
