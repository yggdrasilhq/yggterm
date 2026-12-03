#!/usr/bin/env python3
"""ygg-auth gateway, `reader` scope: a roster member with no login shell may PULL over a restricted
key, through an explicit table of exactly three sentences and nothing else:

    access --harness codex --slug S --for-reader
    slugs --harness codex
    evidence --harness codex --slug S

The scope is NOT derived from `read`. Claude, agy, zcode and autoclaw are not reader material,
every state-changing or fan-out verb is refused, and the output never carries a refresh grant or
any value the writer did not type into a quota field. Abbreviated option names are refused in
every scope, so a flag the allowlist checks by exact name cannot be reached by a shorter spelling.
"""
import base64, contextlib, importlib.util, io, json, os, sys, tempfile, time

PASS, FAIL = [], []


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(("PASS " if cond else "FAIL ") + name + (" — " + detail if detail and not cond else ""))


os.environ.pop("YGG_AUTH_GATEWAY_KEY", None)   # a restricted-key host's setting must not leak into the fixture
root = tempfile.mkdtemp(prefix="ygg-gw-reader-")
# STORE_ROOT is read at import: sandbox the environment BEFORE loading the module
os.environ.update(YGG_AUTH_HOME=os.path.join(root, "auth"), HOME=root,
                  CLAUDE_CONFIG_DIR=os.path.join(root, ".claude"), CODEX_HOME=os.path.join(root, ".codex"),
                  ZCODE_AUTH_FILE=os.path.join(root, "zcode", "provider_config.json"),
                  AUTOCLAW_PLAN_FILE=os.path.join(root, "autoclaw.json"),
                  AGY_OAUTH_TOKEN=os.path.join(root, "agy-token"))
spec = importlib.util.spec_from_file_location("ya", os.environ.get("YGG_AUTH_SCRIPT") or os.path.join(os.path.dirname(__file__), "..", "ygg-auth.py"))
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)
assert m.STORE_ROOT.startswith(root), "test must never touch a real store"


def _no_transport(*a, **k):
    raise AssertionError("an unexpected transport call: " + repr(a)[:120])


# no test here may reach a peer: every transport fails loudly on an unexpected call
m.ssh_script = m.ssh_gateway = m.peer_call = _no_transport


class UnexpectedHttp(BaseException):
    """Not an Exception: no `except Exception` in the code under test can swallow it, so an HTTP
    attempt by a gateway sentence ends the run at the call, never as a quietly handled failure."""


HTTP_CALLS = []


def _no_http(req, *a, **k):
    HTTP_CALLS.append(getattr(req, "full_url", str(req)))
    raise UnexpectedHttp("unexpected HTTP call: " + str(getattr(req, "full_url", req))[:80])


import urllib.request
urllib.request.urlopen = _no_http
m.observer_http = lambda *a, **k: _no_http(a[1] if len(a) > 1 else "observer_http")


def refused(scope, s):
    try:
        m.gateway_argv(scope, s)
        return False
    except m.AuthError:
        return True


def jwt(claims):
    enc = lambda d: base64.urlsafe_b64encode(json.dumps(d).encode()).decode().rstrip("=")
    return enc({"alg": "none"}) + "." + enc(claims) + ".sig"


# ---- the three sentences, table-driven ------------------------------------------------------
S = "x_example.test"
ALLOWED = [
    f"access --harness codex --slug {S} --for-reader",
    f"access --for-reader --slug {S} --harness codex",
    f"--harness codex access --slug {S} --for-reader",
    f"ygg-auth.py access --harness codex --slug a.b-c_d --for-reader",
    "slugs --harness codex", "--harness codex slugs", "ygg auth slugs --harness codex",
    f"evidence --harness codex --slug {S}", f"evidence --slug {S} --harness codex",
]
REFUSED = [
    # the verbs with a missing, repeated, extra or wrong-harness part
    "access", "access --harness codex", f"access --harness codex --slug {S}", "access --harness codex --for-reader",
    f"access --slug {S} --for-reader",   # --harness is required: the sentence is exact
    f"access --harness codex --slug {S} --for-reader --json", f"access --harness codex --slug {S} --for-reader --extra",
    # --json is added by the gateway, never accepted from a caller; so is the stored-only flag
    "slugs --harness codex --json", f"evidence --harness codex --slug {S} --json",
    f"access --harness codex --slug {S} --for-reader --stored-only", f"access --harness codex --slug {S} --for-reader --stored",
    f"access --harness codex --slug {S} --slug y_example.test --for-reader",
    f"access --harness codex --harness codex --slug {S} --for-reader",
    "slugs", "slugs --json", "slugs --harness codex --harness codex", "slugs --harness codex --hosts a,b", "slugs --harness codex --slug x",
    "evidence --harness codex", "evidence --slug x", f"evidence --harness codex --slug {S} --extra",
    # plan harnesses are not rostered: the machine verb that served them is gone from the table
    "plan-record --harness zcode --slug zai-aaaa1111 --for-roster", "plan-record --harness codex --slug x_example.test --for-roster",
    # slug shapes
    f"access --harness codex --slug .hidden --for-reader", "access --harness codex --slug UPPER --for-reader",
    "access --harness codex --slug --for-reader", "access --harness codex --slug ../x --for-reader",
    "access --harness codex --slug ~/x --for-reader", "access --harness codex --slug x;id --for-reader",
    "evidence --harness codex --slug ../x", "evidence --harness codex --slug /etc/shadow",
    # paths, punctuation, newlines, empties, path-qualified tool names
    "slugs --harness codex; id", "slugs --harness codex | cat", "slugs --harness codex $(id)", "slugs --harness codex `id`",
    "slugs --harness codex > /tmp/x", "slugs\nid", f"access --harness codex --slug {S} --for-reader\nid", "", "   ", 'slugs "x',
    "/usr/bin/ygg-auth.py slugs --harness codex", f"/x/ygg-auth access --harness codex --slug {S} --for-reader",
    "./ygg-auth slugs --harness codex", "~/ygg-auth slugs --harness codex", "../ygg-auth slugs --harness codex",
]
for s_ in ALLOWED:
    check(f"reader accepts: {s_}", not refused("reader", s_))
for s_ in REFUSED:
    check(f"reader refuses: {s_[:60]!r}", refused("reader", s_))

# every verb either table knows, plus the machine verbs, against every harness name
HARNESS_WORDS = ["codex", "claude", "agy", "zcode", "autoclaw", "all", "kimi"]
SENTENCES = {
    "access": f"access --harness {{h}} --slug {S} --for-reader",
    "slugs": "slugs --harness {h}",
    "evidence": f"evidence --harness {{h}} --slug {S}",
}
ONLY = {"access": "codex", "slugs": "codex", "evidence": "codex"}
for verb, tmpl in SENTENCES.items():
    for h in HARNESS_WORDS:
        want = h == ONLY[verb]
        check(f"reader {'allows' if want else 'refuses'} {verb} for {h}", refused("reader", tmpl.format(h=h)) is (not want))

# every other verb a scope knows is refused in reader, whatever its arguments; the reason is the
# handler's: what it writes, refreshes or reaches
EVERY_OTHER_VERB = {
    "accounts": "--measure takes provider readings and writes the usage cache",
    "usage": "refreshes stored credentials, writes sidecars",
    "status": "claude: learns profiles over the network, writes the identity sidecar",
    "list": "same handler as status",
    "fleet": "--save rewrites the roster host list; fans out over ssh",
    "doctor": "ssh to peers; records the destinations that answered",
    "harnesses": "static, but not one of the four sentences",
    "policy": "reads one sidecar, but not one of the four sentences",
    "provenance": "reads one sidecar, but not one of the four sentences",
    "switch": "writes the live account", "rotate": "writes the live account", "autoswitch": "writes the live account",
    "sync": "refreshes and installs", "forget": "moves files aside", "redeem": "writes", "assign": "writes",
    "capture": "writes", "reconcile": "writes", "fallback": "writes", "publish": "posts outward", "login": "writes",
}
check("the verb table covers every verb either scope knows",
      set(EVERY_OTHER_VERB) | set(SENTENCES) == set(m.GATEWAY_READ) | set(m.GATEWAY_CONTROL) | set(SENTENCES),
      str((set(EVERY_OTHER_VERB) | set(SENTENCES)) ^ (set(m.GATEWAY_READ) | set(m.GATEWAY_CONTROL) | set(SENTENCES))))
for verb in EVERY_OTHER_VERB:
    for tail in ("", " --harness codex", f" --harness codex --slug {S}", " --json", " --harness codex --json"):
        check(f"reader refuses {verb}{tail!r} ({EVERY_OTHER_VERB[verb][:30]})", refused("reader", verb + tail))
for verb in ("give", "exec", "import", "adopt", "fetch", "refresh", "gateway", "bogus"):
    check(f"reader refuses grant-bearing/unknown verb {verb}", refused("reader", f"{verb} --harness codex") and refused("reader", verb))
check("the reader table is exactly the three verbs", m.GATEWAY_READER == frozenset(SENTENCES), str(m.GATEWAY_READER))

# the other scopes: the machine verbs are in neither; fleet cannot rewrite the roster; paths refused
for scope in ("read", "control"):
    for s_ in (f"access --harness codex --slug {S} --for-reader", "plan-record --harness zcode --slug zai-x --for-roster",
               "give peer.example.test x", "exec -- id", "import x", "adopt", "fetch peer.example.test x", "refresh"):
        check(f"{scope} refuses {s_.split()[0]}", refused(scope, s_))
for s_ in ("fleet --save", "fleet --hosts a,b --save", "fleet --hosts=a,b", "--harness claude fleet --save"):
    check(f"read refuses a roster write: {s_}", refused("read", s_))
check("read still allows a plain fleet matrix", not refused("read", "fleet") and not refused("read", "fleet --harness claude"))
check("control may save the roster host list", not refused("control", "fleet --hosts a,b --save"))
for scope in ("read", "reader", "control"):
    for s_ in ("/usr/local/bin/ygg-auth.py slugs", "/x/ygg harnesses", "../ygg-auth slugs", "~/ygg-auth slugs"):
        check(f"{scope} refuses a path-qualified tool name: {s_}", refused(scope, s_))
check("read and control accept a bare tool name", not refused("read", "ygg-auth.py slugs") and not refused("control", "ygg auth harnesses"))

check("reader forces --json on a read sentence", m.gateway_argv("reader", "slugs --harness codex") == ["slugs", "--harness", "codex", "--json"])
check("reader serves access from the stored token only (the gateway adds the flag; the output is the bundle, not an envelope)",
      m.gateway_argv("reader", f"ygg auth access --harness codex --slug {S} --for-reader")
      == ["access", "--harness", "codex", "--slug", S, "--for-reader", "--stored-only"])


# ---- end to end: real handlers, no refresh grant anywhere in any output, no state change ---
def run_gateway(scope, sentence):
    os.environ["SSH_ORIGINAL_COMMAND"] = sentence
    buf, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(err):
        try:
            rc = m.main(["gateway", "--scope", scope])
        except SystemExit as exc:   # argparse refuses an unknown or abbreviated option this way
            rc = exc.code if isinstance(exc.code, int) else 2
    return rc, buf.getvalue(), err.getvalue()


def snapshot():
    state = {}
    for base in (os.path.join(root, "auth"), os.path.join(root, ".codex"), os.path.join(root, ".claude"), os.path.join(root, "zcode")):
        for dirpath, _d, files in os.walk(base):
            for f in files:
                p = os.path.join(dirpath, f)
                if f == ".lock" or p.endswith(".lock"):
                    continue
                st = os.stat(p)
                state[p] = (st.st_mtime_ns, st.st_size, open(p, "rb").read())
    return state


CODEX_REFRESH, CLAUDE_REFRESH = "ZK-test-refresh-codex-0001", "ZK-test-refresh-claude-0002"
LEAK_NESTED, LEAK_CREDITS = "ZK-test-nested-leak-0003", "ZK-test-credits-key-0004"
access_codex = jwt({"exp": int(time.time()) + 10 * 86400, "https://api.openai.com/profile": {"email": "r@example.test"},
                    "https://api.openai.com/auth": {"chatgpt_account_id": "acct-test", "chatgpt_plan_type": "plus"}})
codex_rec = {"auth_mode": "chatgpt", "OPENAI_API_KEY": None,
             "tokens": {"id_token": jwt({"email": "r@example.test"}), "access_token": access_codex,
                        "refresh_token": CODEX_REFRESH, "account_id": "acct-test"},
             "last_refresh": "2026-12-01T00:00:00.000000000Z"}
claude_rec = {"claudeAiOauth": {"accessToken": "ZK-test-access-claude", "refreshToken": CLAUDE_REFRESH,
                                "expiresAt": int((time.time() + 7 * 86400) * 1000), "scopes": ["user:inference"],
                                "subscriptionType": "pro", "rateLimitTier": "t"}}
zcode_rec = {"schemaVersion": "1", "config": {"providerConfigRules": {"providerRules": [
    {"providerId": "prov-test", "config": {"access": {"type": "api-key", "apiKey": "ZK-test-plan-key"}}}]}}}
m.atomic_write_json(os.path.join(m.store_dir("codex"), "r_example.test.json"), codex_rec)
m.atomic_write_json(os.path.join(m.store_dir("claude"), "c_example.test.json"), claude_rec)
m.atomic_write_json(os.path.join(m.store_dir("zcode"), "zai-aaaa1111.json"), zcode_rec)
open(os.environ["AGY_OAUTH_TOKEN"], "w").write(json.dumps({"access_token": "ZK-test-agy-access", "refresh_token": "ZK-test-agy-refresh"}))
SECRETS = (CODEX_REFRESH, CLAUDE_REFRESH, "ZK-test-agy-refresh", "ZK-test-agy-access", "refresh_token", "refreshToken")

before = snapshot()
rc, out, err = run_gateway("reader", "access --harness codex --slug r_example.test --for-reader")
check("reader pulls a codex bundle", rc == 0 and json.loads(out).get("access_token") == access_codex, (out + err)[:200])
check("the full codex output holds no refresh grant", not any(t in out + err for t in SECRETS), out[:200])
rec = m.reader_record(json.loads(out), "hostw")
check("a reader record built from the bundle holds the sentinel, not the grant",
      rec["tokens"]["refresh_token"] == "ygg-reader:hostw" and CODEX_REFRESH not in json.dumps(rec))
rc, out2, err2 = run_gateway("reader", "slugs --harness codex")
doc = json.loads(out2) if out2.strip().startswith("{") else {}
check("slugs lists names only", rc == 0 and "r_example.test" in doc.get("data", doc).get("slugs", [])
      and not any(t in out2 + err2 for t in SECRETS + (access_codex,)), out2[:200])
rc, out3, err3 = run_gateway("reader", "evidence --harness codex --slug r_example.test")
check("evidence is kinds and times only", rc == 0 and not any(t in out3 + err3 for t in SECRETS + (access_codex,)), out3[:200])
check("the three reader sentences changed no file under the store, the live homes or the sidecars", snapshot() == before,
      str([p for p in set(snapshot()) ^ set(before)][:3]))

# the grant never leaves under any wording the table refuses either
for sentence in (f"access --harness claude --slug c_example.test --for-reader", "access --harness agy --slug x_example.test --for-reader",
                 "access --harness zcode --slug zai-aaaa1111 --for-reader", "access --harness autoclaw --slug x_example.test --for-reader",
                 "slugs --harness claude", "evidence --harness claude --slug c_example.test", "plan-record --harness zcode --slug zai-aaaa1111 --for-roster",
                 "plan-record --harness autoclaw --slug x_example.test --for-roster", "accounts --only claude,codex", "usage --harness claude",
                 "status --harness claude", "exec -- id", "give peer.example.test r_example.test"):
    rc, out, err = run_gateway("reader", sentence)
    check(f"reader '{sentence[:48]}' is refused with a typed error and no credential",
          rc == 6 and '"outcome": "error"' in out and not any(t in out + err for t in SECRETS + (access_codex, "ZK-test-access-claude", "ZK-test-plan-key")), out[:160])
check("refused sentences changed nothing either", snapshot() == before)
for scope, sentence in (("read", f"access --harness codex --slug r_example.test --for-reader"), ("control", f"access --harness codex --slug r_example.test --for-reader"),
                        ("read", "plan-record --harness zcode --slug zai-aaaa1111 --for-roster")):
    rc, out, err = run_gateway(scope, sentence)
    check(f"{scope} gateway refuses '{sentence.split()[0]}' with a typed error and no credential",
          rc == 6 and '"outcome": "error"' in out and CODEX_REFRESH not in out + err and "ZK-test-plan-key" not in out + err, out[:160])

# ---- the usage block is rebuilt from typed quota fields, never the cached object ----------------
# the writer's usage cache is a file; a value in it that is not a known quota field (a nested object,
# a key-shaped string under a provider sub-object) must not ride the bundle to a reader
good = {"ok": True, "email": "r@example.test", "plan_type": "plus", "limit_reached": False, "allowed": True,
        "primary": {"used_percent": 12.5, "window_minutes": 300, "reset_at": 1790000000, "reset_in_minutes": 90},
        "secondary": {"used_percent": 40, "window_minutes": 10080, "reset_at": 1790500000, "reset_in_minutes": 6000},
        "banked": True, "banked_weekly_left": 60, "evidence": "quota"}
dirty = {**good,
         "unexpected": {"deeper": {"note": LEAK_NESTED}},
         "reset_credits": {"available_count": 2, "redeem_token": LEAK_CREDITS, "nested": {"key": LEAK_CREDITS}},
         "primary": {**good["primary"], "extra": LEAK_NESTED},
         "from_peer": LEAK_NESTED, "last_known": {"x": LEAK_NESTED}}
m.atomic_write_json(os.path.join(m.store_dir("codex"), ".usage-cache.json"), {"r_example.test": {"at": time.time(), "snap": dirty}})
before_cache = snapshot()
rc, outu, erru = run_gateway("reader", "access --harness codex --slug r_example.test --for-reader")
bundle = json.loads(outu) if rc == 0 else {}
check("a dirty usage cache still serves the bundle", rc == 0 and bundle.get("access_token") == access_codex, (outu + erru)[:200])
check("neither output stream carries any unexpected cached value",
      not any(t in outu + erru for t in (LEAK_NESTED, LEAK_CREDITS, "redeem_token", "unexpected", "deeper")), outu[:300])
snap_out = (bundle.get("usage") or {}).get("snap") or {}
check("the typed quota fields survive the rebuild",
      snap_out.get("primary") == good["primary"] and snap_out.get("secondary") == good["secondary"] and snap_out.get("plan_type") == "plus"
      and snap_out.get("banked") is True and snap_out.get("banked_weekly_left") == 60 and snap_out.get("limit_reached") is False, str(snap_out))
check("reset credits cross as a count and nothing else", snap_out.get("reset_credits") == {"available_count": 2}, str(snap_out.get("reset_credits")))
check("the usage block holds only the known keys", set(snap_out) <= {"ok", "plan_type", "limit_reached", "allowed", "primary", "secondary",
                                                                     "banked", "banked_weekly_left", "reset_credits", "evidence"}, str(set(snap_out)))
check("an identity field never rides the usage block", "email" not in snap_out and "r@example.test" not in outu, str(snap_out))
check("serving the usage block changed no file", snapshot() == before_cache)
# wrongly typed fields are dropped, not coerced or echoed
junk = {"ok": True, "plan_type": {"k": LEAK_NESTED}, "email": ["x"], "primary": {"used_percent": LEAK_NESTED, "window_minutes": True},
        "secondary": "ZK-test-str", "banked": "yes", "banked_weekly_left": LEAK_NESTED, "limit_reached": "no",
        "reset_credits": {"available_count": LEAK_NESTED}, "evidence": LEAK_NESTED}
m.atomic_write_json(os.path.join(m.store_dir("codex"), ".usage-cache.json"), {"r_example.test": {"at": time.time(), "snap": junk}})
rc, outj, errj = run_gateway("reader", "access --harness codex --slug r_example.test --for-reader")
check("wrongly typed cached fields never reach either stream", rc == 0 and not any(t in outj + errj for t in (LEAK_NESTED, "ZK-test-str")), outj[:300])
os.unlink(os.path.join(m.store_dir("codex"), ".usage-cache.json"))
rc, outn, _ = run_gateway("reader", "access --harness codex --slug r_example.test --for-reader")
check("no cache, no usage block", rc == 0 and "usage" not in json.loads(outn))

# ---- a credential-shaped value in EVERY cached field never reaches either stream -----------------
CACHE = os.path.join(m.store_dir("codex"), ".usage-cache.json")
SHAPED = "ZK-test-credential-shaped-0005"


def serve_with_cache(snap, at=None):
    m.atomic_write_json(CACHE, {"r_example.test": {"at": time.time() if at is None else at, "snap": snap}})
    rc_, out_, err_ = run_gateway("reader", "access --harness codex --slug r_example.test --for-reader")
    return rc_, out_, err_, (json.loads(out_) if rc_ == 0 and out_.strip().startswith("{") else {})


every_field = {"ok": True, "email": SHAPED, "plan_type": SHAPED, "limit_reached": SHAPED, "allowed": SHAPED, "banked": SHAPED,
               "banked_weekly_left": SHAPED, "evidence": SHAPED, "reset_credits": SHAPED, "from_peer": SHAPED, "error": SHAPED,
               "primary": {k: SHAPED for k in ("used_percent", "window_minutes", "reset_at", "reset_in_minutes")},
               "secondary": {k: SHAPED for k in ("used_percent", "window_minutes", "reset_at", "reset_in_minutes")}}
rc, o_, e_, b_ = serve_with_cache(every_field)
check("a snapshot whose every field is credential-shaped still serves the bundle, with nothing of it",
      rc == 0 and b_.get("access_token") == access_codex and SHAPED not in o_ + e_ and "usage" not in b_, (o_ + e_)[:300])
for key in ("email", "plan_type", "evidence"):
    rc, o_, e_, b_ = serve_with_cache({**good, key: SHAPED})
    check(f"a credential-shaped {key} is dropped from both streams", rc == 0 and SHAPED not in o_ + e_, (o_ + e_)[:200])
for plan in ("free", "plus", "pro", "team", "business", "enterprise"):
    rc, o_, e_, b_ = serve_with_cache({**good, "plan_type": plan})
    check(f"plan_type {plan!r} is in the fixed vocabulary and survives", (b_.get("usage") or {}).get("snap", {}).get("plan_type") == plan)
for plan in ("Plus", "plus ", "plus-extra", "x" * 40, "", "chatgpt_plan: ZK-test-plan-leak"):
    rc, o_, e_, b_ = serve_with_cache({**good, "plan_type": plan})
    check(f"plan_type {plan[:20]!r} is outside the vocabulary and omitted", rc == 0 and (b_.get("usage") or {}).get("snap", {}).get("primary") and "plan_type" not in b_["usage"]["snap"] and "ZK-test-plan-leak" not in o_ + e_)
rc, o_, e_, b_ = serve_with_cache({**good, "email": "r@example.test"})
check("a plain email is not a quota field either", rc == 0 and "r@example.test" not in (json.dumps((b_.get("usage") or {}))), o_[:200])

# ---- numbers: bounded, and an invalid optional block cannot take the bundle down ---------------
HUGE = 10 ** 400
for label, snap, at in (
        ("an integer outside the float range in a window", {**good, "primary": {**good["primary"], "used_percent": HUGE}}, None),
        ("an integer outside the float range in banked_weekly_left", {**good, "banked_weekly_left": HUGE}, None),
        ("a value over the bound", {**good, "secondary": {**good["secondary"], "reset_at": 2e15}}, None),
        ("a negative value over the bound", {**good, "secondary": {**good["secondary"], "reset_at": -2e15}}, None),
        ("a huge cache timestamp", good, HUGE), ("a bool cache timestamp", good, True)):
    rc, o_, e_, b_ = serve_with_cache(snap, at=at)
    blk = (b_.get("usage") or {}).get("snap", {})
    check(f"{label}: the bundle is still served", rc == 0 and b_.get("access_token") == access_codex and "Traceback" not in e_, (o_ + e_)[:200])
    check(f"{label}: the invalid number is dropped, never echoed",
          str(HUGE) not in o_ and "2000000000000000" not in o_ and (blk.get("primary") or {}).get("used_percent") != HUGE)
check("a bound number is kept exactly", m._bounded_number(10 ** 15) == 10 ** 15 and m._bounded_number(-1e15) == -1e15
      and m._bounded_number(1e15 + 1e3) is None and m._bounded_number(HUGE) is None and m._bounded_number(True) is None
      and m._bounded_number(float("nan")) is None and m._bounded_number(float("inf")) is None and m._bounded_number("1") is None
      and m._bounded_number(None) is None and m._bounded_number(0) == 0 and m._bounded_number(12.5) == 12.5)
m.atomic_write_json(CACHE, ["not", "a", "dict"])
rc, o_, e_ = run_gateway("reader", "access --harness codex --slug r_example.test --for-reader")
check("a cache file that is not an object leaves the bundle available", rc == 0 and json.loads(o_).get("access_token") == access_codex, (o_ + e_)[:200])
check("no number test made an HTTP call", not HTTP_CALLS, str(HTTP_CALLS))

# ---- merging a peer's block: a reading must carry a usable quota value, or it replaces nothing ----
os.unlink(CACHE)
t0 = time.time() - 600
m.atomic_write_json(CACHE, {"r_example.test": {"at": t0, "snap": good}})
cache_before = open(CACHE, "rb").read()
for label, usage in (
        ("ok with every quota field stripped by validation", {"at": time.time(), "snap": {"ok": True, "plan_type": "plus", "primary": {"used_percent": "x"}, "banked_weekly_left": "y"}}),
        ("ok and nothing else", {"at": time.time(), "snap": {"ok": True}}),
        ("ok with flags only", {"at": time.time(), "snap": {"ok": True, "limit_reached": False, "allowed": True, "evidence": "quota"}}),
        ("a window without a used_percent", {"at": time.time(), "snap": {"ok": True, "primary": {"reset_at": 1790000000}}}),
        ("an out-of-range timestamp", {"at": HUGE, "snap": good}), ("a bool timestamp", {"at": True, "snap": good}),
        ("a future timestamp", {"at": time.time() + 86400, "snap": good}), ("not an object", "ZK-test-str")):
    m._merge_peer_usage("codex", "r_example.test", usage, "hostw")
    check(f"a newer peer reading ({label}) leaves the good entry alone", open(CACHE, "rb").read() == cache_before)
m._merge_peer_usage("codex", "r_example.test", {"at": time.time(), "snap": {**good, "primary": {"used_percent": 77}, "email": SHAPED}}, "hostw")
kept = json.load(open(CACHE))["r_example.test"]["snap"]
check("a newer peer reading with a usable value does replace it, typed, tagged with its source",
      (kept.get("primary") or {}).get("used_percent") == 77 and kept.get("from_peer") == "hostw" and "email" not in kept, str(kept))
check("the merge made no HTTP call", not HTTP_CALLS)

# ---- claude: its own fields survive a reader pull, validated for claude ---------------------------
claude_good = {"ok": True, "observed_at": 1790000000.5, "plan_type": "max",
               "primary": {"used_percent": 10, "window_minutes": 300, "reset_at": 1790003600, "reset_in_minutes": 60},
               "secondary": {"used_percent": 20, "window_minutes": 10080, "reset_at": 1790400000, "reset_in_minutes": 6000},
               "seven_day_opus": {"used_percent": 30, "window_minutes": 10080, "reset_at": 1790400000, "reset_in_minutes": 6000},
               "seven_day_sonnet": {"used_percent": 40, "window_minutes": 10080, "reset_at": None, "reset_in_minutes": None},
               "extra_usage_enabled": True, "limit_reached": False, "allowed": True, "evidence": "quota"}
typed = m._typed_usage_snap(claude_good, "claude")
check("claude's opus and sonnet windows, observed_at and the extra-usage flag survive",
      typed and typed.get("seven_day_opus") == claude_good["seven_day_opus"] and typed.get("observed_at") == 1790000000.5
      and typed.get("extra_usage_enabled") is True and typed.get("seven_day_sonnet") == {"used_percent": 40, "window_minutes": 10080}, str(typed))
check("a claude window with no reset keeps its numbers and drops the nulls", typed and "reset_at" not in typed["seven_day_sonnet"])
check("claude fields are claude's: a codex block does not carry them",
      not ({"seven_day_opus", "seven_day_sonnet", "observed_at", "extra_usage_enabled"} & set(m._typed_usage_snap(claude_good, "codex") or {})))
bad_claude = m._typed_usage_snap({**claude_good, "observed_at": SHAPED, "extra_usage_enabled": SHAPED, "seven_day_opus": SHAPED,
                                  "seven_day_sonnet": {"used_percent": SHAPED}, "plan_type": SHAPED}, "claude") or {}
check("a wrongly typed claude field is dropped, not echoed", SHAPED not in json.dumps(bad_claude) and "seven_day_opus" not in bad_claude and "observed_at" not in bad_claude, str(bad_claude))
os.unlink(CACHE)
cl_cache = os.path.join(m.store_dir("claude"), ".usage-cache.json")
m.atomic_write_json(cl_cache, {"c_example.test": {"at": time.time(), "snap": {**claude_good, "email": SHAPED}}})
peer = m._peer_usage("claude", "c_example.test")
check("a claude writer offers its own typed block to a reader", peer and peer["snap"].get("seven_day_opus") == claude_good["seven_day_opus"] and "email" not in peer["snap"], str(peer))
os.unlink(cl_cache)
m._merge_peer_usage("claude", "c_example.test", {"at": time.time(), "snap": {**claude_good, "email": SHAPED}}, "hostw")
landed = (json.load(open(cl_cache)).get("c_example.test") or {}).get("snap", {})
check("a claude reader keeps them through the merge", landed.get("extra_usage_enabled") is True and landed.get("seven_day_opus") == claude_good["seven_day_opus"]
      and landed.get("observed_at") == 1790000000.5 and landed.get("from_peer") == "hostw" and SHAPED not in json.dumps(landed), str(landed))
view = m.usage_view(landed)
check("and the account document shows them", view.get("measured") and (view.get("seven_day_opus") or {}).get("used_percent") == 30
      and (view.get("seven_day_sonnet") or {}).get("used_percent") == 40, str(view))
os.unlink(cl_cache)

# ---- an orphan: a codex copy whose provenance names ANOTHER writer is not this host's to refresh or capture
open(m.FLEET_HOSTS_FILE, "w").write(m.HOSTNAME)    # a roster this host can prove alone, so only ownership can hold the pull
near = jwt({"exp": int(time.time()) + 3600, "https://api.openai.com/profile": {"email": "o@example.test"},
            "https://api.openai.com/auth": {"chatgpt_account_id": "acct-orphan", "chatgpt_plan_type": "plus"}})
ORPHAN_GRANT = "ZK-test-refresh-orphan-0006"
orphan_rec = {"auth_mode": "chatgpt", "OPENAI_API_KEY": None,
              "tokens": {"id_token": jwt({"email": "o@example.test"}), "access_token": near, "refresh_token": ORPHAN_GRANT, "account_id": "acct-orphan"},
              "last_refresh": "2026-12-01T00:00:00.000000000Z"}
m.atomic_write_json(os.path.join(m.store_dir("codex"), "o_example.test.json"), orphan_rec)
m.stamp_provenance("codex", "o_example.test", record=orphan_rec, writer="otherhost", role="writer", source="refresh")
live_only = {**orphan_rec, "tokens": {**orphan_rec["tokens"], "id_token": jwt({"email": "l@example.test"}), "refresh_token": "ZK-test-refresh-live-orphan-0007",
                                      "account_id": "acct-live-orphan",
                                      "access_token": jwt({"exp": int(time.time()) + 10 * 86400, "https://api.openai.com/profile": {"email": "l@example.test"},
                                                           "https://api.openai.com/auth": {"chatgpt_account_id": "acct-live-orphan"}})}}
os.makedirs(os.environ["CODEX_HOME"], exist_ok=True)
live_file = os.path.join(os.environ["CODEX_HOME"], "auth.json")
live_before = open(live_file).read() if os.path.exists(live_file) else None
m.atomic_write_json(live_file, live_only)
m.stamp_provenance("codex", "l_example.test", writer="otherhost", role="writer", source="refresh")
check("evidence classifies the stored copy as an orphan", m.local_evidence("codex", "o_example.test")["kind"] == "orphan")
orphan_state = snapshot()
HTTP_BEFORE = len(HTTP_CALLS)
for slug in ("o_example.test", "l_example.test"):
    for sentence in (f"access --harness codex --slug {slug} --for-reader", f"evidence --harness codex --slug {slug}"):
        try:
            rc, o_, e_ = run_gateway("reader", sentence)
        except UnexpectedHttp as exc:
            rc, o_, e_ = "HTTP", "", str(exc)
        verb = sentence.split()[0]
        check(f"reader {verb} for an orphan ({slug}) makes no provider call", len(HTTP_CALLS) == HTTP_BEFORE, str(HTTP_CALLS[HTTP_BEFORE:]))
        check(f"reader {verb} for an orphan ({slug}) changes no file", snapshot() == orphan_state, str(sorted(set(snapshot()) ^ set(orphan_state))[:3]))
        if verb == "access":
            check(f"reader access for an orphan ({slug}) is refused with a typed error and no credential",
                  rc == 6 and "belongs to writer" in e_ and not o_.strip(), (o_ + e_)[:160])
            check(f"reader access for an orphan ({slug}) carries no token or grant", not any(t in o_ + e_ for t in (ORPHAN_GRANT, near, "ZK-test-refresh-live-orphan-0007")), o_[:160])
            check(f"reader access for an orphan ({slug}) serves no bundle", "access_token" not in o_, o_[:160])
        else:
            check(f"reader evidence for an orphan ({slug}) still answers, kinds and times only",
                  rc == 0 and '"orphan"' in o_ and ORPHAN_GRANT not in o_ + e_, (o_ + e_)[:200])
check("the orphan's provenance still names its own writer", m.get_writer("codex", "o_example.test") == "otherhost" and m.get_writer("codex", "l_example.test") == "otherhost")
os.unlink(m.FLEET_HOSTS_FILE)
if live_before is None:
    os.unlink(live_file)
else:
    open(live_file, "w").write(live_before)
check("an owned copy is still served by its writer (the gate is ownership, not caution)",
      m.local_evidence("codex", "r_example.test")["kind"] == "writer")
check("no reader sentence made an HTTP call anywhere in this suite", not HTTP_CALLS, str(HTTP_CALLS))

# ---- abbreviations: the allowlist checks exact names, so the parser must not widen them ----------
roster_before = snapshot()
for scope, sentence in (("read", "fleet --sav"), ("read", "fleet --sa"), ("read", "fleet --host a,b --sav"), ("read", "fleet --hos a,b --save"),
                        ("read", "fleet --hosts a,b --sav"), ("read", "fleet --hosts=a,b --sav"), ("read", "accounts --meas"),
                        ("reader", "slugs --harness codex --js"), ("reader", "slugs --harnes codex"),
                        ("reader", f"access --harness codex --slug {S} --for-reade"), ("reader", f"evidence --harnes codex --slug {S}")):
    rc, out, err = run_gateway(scope, sentence)
    check(f"{scope} refuses the abbreviated sentence {sentence!r}", rc != 0, f"rc={rc} {out[:120]} {err[:120]}")
check("no abbreviated sentence changed the roster file or anything else", snapshot() == roster_before)
roster_file = m.FLEET_HOSTS_FILE
check("the roster file was never written", not os.path.exists(roster_file))
check("control still takes the full flag", run_gateway("control", f"fleet --hosts {m.HOSTNAME} --save")[0] == 0
      and open(roster_file).read() == m.HOSTNAME)
os.unlink(roster_file)
rc, out, err = run_gateway("control", "fleet --sav")
check("abbreviations are refused in control as well", rc != 0 and not os.path.exists(roster_file), f"rc={rc} {out[:120]}")
rc, out, err = run_gateway("bogus", "accounts")
check("an unknown scope is refused", rc == 6 and "scope" in out, out[:160])
# ---- the reader sentence never renews: an expired or nearly expired token is exit 5, and nothing moves ----
EXPIRED_GRANT, NEAR_GRANT = "ZK-test-refresh-expired-0008", "ZK-test-refresh-near-0009"
for slug_, exp_in, grant_ in (("e_example.test", -3600, EXPIRED_GRANT), ("n_example.test", 120, NEAR_GRANT)):
    tok_ = jwt({"exp": int(time.time()) + exp_in, "https://api.openai.com/profile": {"email": slug_},
                "https://api.openai.com/auth": {"chatgpt_account_id": "acct-" + slug_[:1], "chatgpt_plan_type": "plus"}})
    rec_ = {"auth_mode": "chatgpt", "OPENAI_API_KEY": None,
            "tokens": {"id_token": jwt({"email": slug_}), "access_token": tok_, "refresh_token": grant_, "account_id": "acct-" + slug_[:1]},
            "last_refresh": "2026-12-01T00:00:00.000000000Z"}
    m.atomic_write_json(os.path.join(m.store_dir("codex"), slug_ + ".json"), rec_)
    m.stamp_provenance("codex", slug_, record=rec_, writer=m.HOSTNAME, role="writer", source="capture")
    open(m.FLEET_HOSTS_FILE, "w").write(m.HOSTNAME)    # a roster this host proves alone: only the reader door's own rule can hold the pull
    state_ = snapshot()
    http_before = len(HTTP_CALLS)
    try:
        rc, o_, e_ = run_gateway("reader", f"access --harness codex --slug {slug_} --for-reader")
    except UnexpectedHttp as exc:
        rc, o_, e_ = "HTTP", "", str(exc)
    check(f"reader access for a token with {exp_in}s left exits 5 with renew_on_writer", rc == 5 and "renew_on_writer" in o_ + e_, f"{rc} {(o_ + e_)[:160]}")
    check(f"  and prints no bundle and no token (left {exp_in}s)", "access_token" not in o_ and tok_ not in o_ + e_, o_[:120])
    check(f"  and the provider stub was called zero times (left {exp_in}s)", len(HTTP_CALLS) == http_before, str(HTTP_CALLS[http_before:]))
    check(f"  and every file is byte-identical, mtimes included (left {exp_in}s)", snapshot() == state_, str(sorted(set(snapshot()) ^ set(state_))[:3]))
    check(f"  and no grant appears on either stream (left {exp_in}s)", grant_ not in o_ + e_ and "refresh_token" not in o_ + e_)
    os.unlink(m.FLEET_HOSTS_FILE)

print(f"\n{len(PASS)} passed, {len(FAIL)} failed")
sys.exit(1 if FAIL else 0)
