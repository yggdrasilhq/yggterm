#!/usr/bin/env python3
"""ygg-auth roster readers: provenance printing, installer schema, strict bundle decoding, usage ordering.

  1. A reader-scope sentence (`evidence`, `access`) never prints a raw provenance field. A writer
     recorded in the sidecar is printed only as a roster host name; anything else is the fixed code
     `unlisted_writer`; a sidecar that cannot be read is one fixed message that names no path. Both
     output streams are scanned, with a fixture grant planted in the field.
  2. The installer's schema comes from the harness that was ASKED for. A response whose own `kind`
     disagrees is refused before anything is written (a claude-shaped response to a codex pull leaves
     the claude sidecar untouched, and the other way round).
  3. The codex bundle validator decodes both tokens strictly: an access token for another account is
     rejected even when the id token matches, an expiry too large for a float is rejected without an
     exception, an undecodable payload is `bad_bundle`, a token pair that omits the account claim is
     accepted on the stored account id, and an offset outside a day is rejected.
  4. A local usage measurement is compared against the cache INSIDE the fleet lock, by the time the
     reading was taken: a peer reading that landed while the probe was in flight and is newer is kept.
     The same holds for claude's measurement, which used to stamp its reading at commit time.
  5. A peer's answer is data: the connection for a pull comes from this host's own roster, never from a
     field of the response, and a writer name the roster does not hold is a fixed error.
  6. The reader-scope `access` serves a stored record only when its tokens name the requested account,
     and tells a malformed record from one that merely needs renewing.
  7. A weekly remainder is derived from a validated window; an out-of-range window leaves none.
  8. Installing a reader copy is one unit (credential and provenance); an unrecognized discriminator on a
     codex response is refused; strict matching covers trailing newlines and both tokens' expiry.
  9. The account document, generated for real, carries none of the planted values.
"""
import base64, importlib.util, json, os, subprocess, sys, tempfile, time

PASS, FAIL = [], []


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(("PASS " if cond else "FAIL ") + name + ((" — " + detail) if detail and not cond else ""))


os.environ.pop("YGG_AUTH_GATEWAY_KEY", None)
root = tempfile.mkdtemp(prefix="ygg-roster-readers-")
AUTH = os.path.join(root, "auth")
ENV = dict(os.environ, YGG_AUTH_HOME=AUTH, HOME=root, CLAUDE_CONFIG_DIR=os.path.join(root, ".claude"),
           CODEX_HOME=os.path.join(root, ".codex"), ZCODE_AUTH_FILE=os.path.join(root, "zcode", "provider_config.json"),
           AUTOCLAW_PLAN_FILE=os.path.join(root, "autoclaw.json"), AGY_OAUTH_TOKEN=os.path.join(root, "agy-token"))
os.environ.update(ENV)
SCRIPT = os.path.abspath(os.environ.get("YGG_AUTH_SCRIPT") or os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "ygg-auth.py"))
os.makedirs(AUTH, exist_ok=True)
open(os.path.join(AUTH, ".host-alias"), "w").write("hosta")
open(os.path.join(AUTH, ".fleet-hosts"), "w").write("hosta,hostb")

spec = importlib.util.spec_from_file_location("ya_readers", SCRIPT)
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)
assert m.STORE_ROOT.startswith(root), "test must never touch a real store"


class UnexpectedHttp(BaseException):
    pass


def _no_http(*a, **k):
    raise UnexpectedHttp("unexpected HTTP call")


import urllib.request
urllib.request.urlopen = _no_http
m.observer_http = _no_http


def enc(d):
    return base64.urlsafe_b64encode(json.dumps(d).encode()).decode().rstrip("=")


def jwt(claims):
    return enc({"alg": "none"}) + "." + enc(claims) + ".sig"


def iso(epoch):
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(epoch)) + ".000000000Z"


EMAIL, SLUG, ACCT = "r@example.test", "r_example.test", "acct-r"
GRANT = "ZK-test-refresh-readers-0001"
auth_claim = {"chatgpt_account_id": ACCT, "chatgpt_plan_type": "plus"}


def tokens(exp_in=10 * 86400, id_claims=None, access_claims=None):
    access = {"exp": int(time.time() + exp_in), "https://api.openai.com/profile": {"email": EMAIL},
              "https://api.openai.com/auth": auth_claim}
    ident = {"email": EMAIL}
    access.update(access_claims or {})
    ident.update(id_claims or {})
    return jwt(ident), jwt(access)


def record(exp_in=10 * 86400, grant=GRANT):
    idt, acc = tokens(exp_in)
    return {"auth_mode": "chatgpt", "OPENAI_API_KEY": None,
            "tokens": {"id_token": idt, "access_token": acc, "refresh_token": grant, "account_id": ACCT},
            "last_refresh": iso(time.time() - 3600)}


def bundle_of(rec):
    t = rec["tokens"]
    return {"access_token": t["access_token"], "id_token": t["id_token"], "account_id": t["account_id"],
            "last_refresh": rec["last_refresh"], "access_expires_at": m.access_expiry(rec)}


def gateway(sentence, scope="reader"):
    env = dict(ENV, SSH_ORIGINAL_COMMAND=sentence)
    p = subprocess.run([sys.executable, SCRIPT, "gateway", "--scope", scope], env=env, capture_output=True, timeout=60)
    return p.returncode, p.stdout.decode("utf-8", "replace"), p.stderr.decode("utf-8", "replace")


def tree(path):
    out = {}
    for dp, _d, fs in os.walk(path):
        for f in fs:
            out[os.path.join(dp, f)] = open(os.path.join(dp, f), "rb").read()
    return out


# ---- 1. reader sentences never print a raw provenance field -------------------------------------
store = os.path.join(AUTH, "codex")
os.makedirs(store, mode=0o700, exist_ok=True)
rec = record()
json.dump(rec, open(os.path.join(store, SLUG + ".json"), "w"))
prov_path = os.path.join(store, ".provenance.json")
LEAK = "ZK-test-refresh-leaked-in-writer-field"


def set_prov(writer):
    json.dump({SLUG: {"writer": writer, "role": "writer", "source": "sync"}}, open(prov_path, "w"))


def sentences():
    return {"evidence": f"evidence --harness codex --slug {SLUG}",
            "access": f"access --harness codex --slug {SLUG} --for-reader"}


set_prov(LEAK)
blob = ""
for name, sentence in sentences().items():
    rc, out, err = gateway(sentence)
    blob += out + err
    check(f"{name}: a foreign writer that is not on the roster is not printed on either stream", LEAK not in out + err, (out + err)[-300:])
    check(f"{name}: it is reported as the fixed code", "unlisted_writer" in out + err, (out + err)[-300:])
set_prov("hostb")
rc, out, err = gateway(sentences()["evidence"])
ev = json.loads(out) if rc == 0 else {}
check("a writer that IS on the roster is still reported, by name", ev.get("of_record") == "hostb" and ev.get("kind") == "orphan", out[-300:])
rc, out, err = gateway(sentences()["access"])
check("the access refusal names a roster writer by name", rc == 6 and "hostb" in err, err[-300:])
set_prov("tester@hostb")
rc, out, err = gateway(sentences()["evidence"])
check("a user@host writer resolves to the bare roster name", json.loads(out).get("of_record") == "hostb" and "tester" not in out, out[-300:])
# a reader copy whose writer field holds junk
reader_rec = {"auth_mode": "chatgpt", "OPENAI_API_KEY": None,
              "tokens": {**rec["tokens"], "refresh_token": "ygg-reader:" + LEAK}, "last_refresh": rec["last_refresh"]}
json.dump(reader_rec, open(os.path.join(store, SLUG + ".json"), "w"))
set_prov(LEAK)
for name, sentence in sentences().items():
    rc, out, err = gateway(sentence)
    blob += out + err
    check(f"{name}: a reader copy's writer field is not printed either", LEAK not in out + err, (out + err)[-300:])
json.dump(rec, open(os.path.join(store, SLUG + ".json"), "w"))
# a sidecar that cannot be used: one fixed message, no path
for label, body in (("unparseable", "{not json"), ("malformed", json.dumps([1, 2])),
                    ("a writer with a control character", json.dumps({SLUG: {"writer": "host\x01" + LEAK}}))):
    open(prov_path, "w").write(body)
    for name, sentence in sentences().items():
        rc, out, err = gateway(sentence)
        blob += out + err
        check(f"{name}: {label} sidecar gives the fixed message and no path or field",
              rc == 5 and "lineage metadata is invalid" in out + err and root not in out + err and LEAK not in out + err and "provenance.json" not in out + err,
              f"{rc} {(out + err)[-300:]}")
check("no stream of any of these sentences carried the planted value or the refresh grant", LEAK not in blob and GRANT not in blob)
os.unlink(prov_path)

# ---- 2. the installer schema follows the harness that was asked for -----------------------------
CLAUDE_STORE = m.store_dir("claude")
claude_resp = {"kind": "claude", "access_token": "ZK-test-claude-access-marker", "expires_at_ms": int((time.time() + 3600) * 1000),
               "account": {"email": EMAIL, "plan": "pro"}, "family": "fam-marker"}
codex_before = tree(store)
sidecar_before = tree(CLAUDE_STORE) if os.path.exists(CLAUDE_STORE) else {}
try:
    m.apply_reader_bundle("codex", SLUG, claude_resp, "hostb")
    reason = "no error"
except m.AuthError as exc:
    reason = exc.details.get("reason")
check("a claude-shaped response to a codex pull is refused as a bad bundle", reason == "bad_bundle", str(reason))
check("and nothing was written: the claude sidecar and the codex store are untouched",
      (tree(CLAUDE_STORE) if os.path.exists(CLAUDE_STORE) else {}) == sidecar_before and tree(store) == codex_before)
check("no file of the store holds the marker", "ZK-test-claude-access-marker" not in json.dumps(
    {p: b.decode("utf-8", "replace") for p, b in tree(AUTH).items()}))
docp = subprocess.run([sys.executable, SCRIPT, "accounts", "--only", "codex,claude", "--json"], env=ENV, capture_output=True, timeout=120)
doc_text = docp.stdout.decode("utf-8", "replace") + docp.stderr.decode("utf-8", "replace")
try:
    acct_doc = json.loads(docp.stdout.decode("utf-8"))
except ValueError:
    acct_doc = None
check("the account document was really generated (exit 0, schema, the fixture's account listed)",
      docp.returncode == 0 and isinstance(acct_doc, dict) and acct_doc.get("schema") == "YGG-AUTH-ACCOUNTS/1"
      and SLUG in json.dumps(acct_doc), f"{docp.returncode} {doc_text[:200]}")
check("the marker, the grant and the claude family marker are not in the generated document",
      all(x not in doc_text for x in ("ZK-test-claude-access-marker", GRANT, "fam-marker")))
# through the public pull path as well
m._remote_evidence = lambda host, harness, slug, sb: {"kind": "writer"}
m.pull_access = lambda harness, slug, writer, sb: claude_resp
try:
    m.fetch_remote("hostb", "codex", SLUG)
    reason = "no error"
except m.AuthError as exc:
    reason = exc.details.get("reason")
check("fetch of a codex account refuses the same response", reason == "bad_bundle", str(reason))
check("and again writes nothing", (tree(CLAUDE_STORE) if os.path.exists(CLAUDE_STORE) else {}) == sidecar_before and tree(store) == codex_before)
for resp, label in ((bundle_of(rec), "a codex-shaped response to a claude pull"), ({**bundle_of(rec), "kind": "codex"}, "a response of an unknown kind to a claude pull")):
    try:
        m.apply_reader_bundle("claude", "c_example.test", resp, "hostb")
        reason = "no error"
    except m.AuthError as exc:
        reason = exc.details.get("reason")
    check(f"{label} is refused as well", reason == "bad_bundle", str(reason))
try:
    m.apply_reader_bundle("codex", SLUG, {**bundle_of(rec), "kind": "claude"}, "hostb")
    reason = "no error"
except m.AuthError as exc:
    reason = exc.details.get("reason")
check("a codex bundle that CLAIMS to be claude is refused, not reinterpreted", reason == "bad_bundle", str(reason))

# ---- 3. strict bundle decoding ------------------------------------------------------------------
V = m.validated_codex_bundle
good = bundle_of(rec)
check("a well-formed bundle validates", V(good) is not None)
idt, acc = tokens(access_claims={"https://api.openai.com/auth": {"chatgpt_account_id": "acct-other"}})
check("an access token for another account is rejected when the id token matches",
      V({**good, "id_token": jwt({"email": EMAIL, "https://api.openai.com/auth": auth_claim}), "access_token": acc}) is None)
check("an id token for another account is rejected when the access token matches",
      V({**good, "id_token": jwt({"email": EMAIL, "https://api.openai.com/auth": {"chatgpt_account_id": "acct-other"}})}) is None)
check("a claim that is not a string is rejected",
      V({**good, "access_token": jwt({"exp": int(time.time() + 86400), "https://api.openai.com/auth": {"chatgpt_account_id": ["x"]}})}) is None)
noclaim_acc = jwt({"exp": int(time.time() + 86400), "https://api.openai.com/profile": {"email": EMAIL}})
noclaim = {**good, "id_token": jwt({"email": EMAIL}), "access_token": noclaim_acc, "access_expires_at": None}
check("tokens that omit the optional account claim are accepted on the stored account id", V(noclaim) is not None)
check("...but not without a stored account id", V({**noclaim, "account_id": None}) is None)
huge = 10 ** 400
try:
    r1 = V({**good, "access_token": jwt({"exp": huge, "https://api.openai.com/auth": auth_claim}), "access_expires_at": None})
    r2 = V({**good, "access_expires_at": huge})
    err = None
except Exception as exc:    # the property is that it does not raise
    r1 = r2 = "raised"
    err = type(exc).__name__
check("an integer expiry too large for a float is rejected without an exception", r1 is None and r2 is None, str(err))
check("a non-numeric token expiry is rejected", V({**good, "access_token": jwt({"exp": "soon", "https://api.openai.com/auth": auth_claim}), "access_expires_at": None}) is None)
check("a boolean token expiry is rejected", V({**good, "access_token": jwt({"exp": True, "https://api.openai.com/auth": auth_claim}), "access_expires_at": None}) is None)
try:
    exp_huge = m.access_expiry({"tokens": {"access_token": jwt({"exp": huge})}})
except Exception as exc:
    exp_huge = type(exc).__name__
check("reading a stored token's expiry cannot raise on a huge integer either", exp_huge is None, str(exp_huge))
for label, payload in (("a payload that is not JSON", "AAAA"), ("a payload that is a JSON list", enc([1, 2]).rstrip("=")),
                       ("a payload that is a JSON string", enc("hello").rstrip("=")), ("an empty payload", ""),
                       ("a payload that is not UTF-8", "_-8")):
    bad = enc({"alg": "none"}) + "." + payload + ".sig"
    check(f"{label} in the id token is rejected", V({**good, "id_token": bad}) is None)
    check(f"{label} in the access token is rejected", V({**good, "access_token": bad}) is None)
for off in ("+24:00", "+05:60", "-99:00"):
    check(f"a last_refresh offset of {off} is rejected", V({**good, "last_refresh": "2026-01-01T00:00:00" + off}) is None)
check("a valid non-UTC offset is accepted and rewritten to UTC", (V({**good, "last_refresh": "2026-01-01T05:30:00+05:30"}) or {}).get("last_refresh", "").startswith("2026-01-01T00:00:00"))
try:
    m.apply_reader_bundle("codex", SLUG, {**good, "id_token": enc({"alg": "none"}) + ".AAAA.sig"}, "hostb")
    reason = "no error"
except m.AuthError as exc:
    reason = exc.details.get("reason")
check("the installer turns an undecodable token into bad_bundle", reason == "bad_bundle", str(reason))

# ---- 4. a local measurement is compared against the cache inside the lock -----------------------
CACHE = os.path.join(m.store_dir("codex"), ".usage-cache.json")
now = time.time()
win = lambda pct: {"used_percent": pct, "window_minutes": 300, "reset_at": now + 3600, "reset_in_minutes": 60}
snap_of = lambda pct: {"ok": True, "plan_type": "plus", "primary": win(pct), "secondary": win(pct)}
m.atomic_write_json(CACHE, {})
live_rec = record()
stale_at = now - 4 * 3600          # due for a measurement
m.atomic_write_json(CACHE, {SLUG: {"at": stale_at, "snap": snap_of(5)}})


def probe_with_peer_landing(local_pct, peer_pct, peer_at):
    """Stand in for the provider call; while it is 'in flight' a peer's reading lands (the handshake:
    the interleaving happens exactly between the local reading being taken and its commit)."""
    def fake(_rec):
        m._merge_peer_usage("codex", SLUG, {"at": peer_at(), "snap": snap_of(peer_pct)}, "hostw")
        return snap_of(local_pct)
    return fake


m.usage_snapshot = probe_with_peer_landing(20, 80, lambda: time.time() + 1)
m._account_usage("codex", SLUG, live_rec, None, True)
held = json.load(open(CACHE))[SLUG]
check("a peer reading that landed during the probe and is newer is kept over the older local one",
      held["snap"]["primary"]["used_percent"] == 80 and held["snap"].get("from_peer") == "hostw", str(held)[:200])
m.atomic_write_json(CACHE, {SLUG: {"at": stale_at, "snap": snap_of(5)}})
m.usage_snapshot = probe_with_peer_landing(20, 80, lambda: stale_at + 10)
m._account_usage("codex", SLUG, live_rec, None, True)
held = json.load(open(CACHE))[SLUG]
check("a peer reading older than the local one does not displace it", held["snap"]["primary"]["used_percent"] == 20 and "from_peer" not in held["snap"], str(held)[:200])
check("the local entry is stamped with the time the reading was taken, not the time it was written", held["at"] <= time.time() and held["at"] > stale_at)
m.atomic_write_json(CACHE, {SLUG: {"at": stale_at, "snap": snap_of(5)}})
m.usage_snapshot = lambda _r: snap_of(33)
m._account_usage("codex", SLUG, live_rec, None, True)
check("with nothing newer in the cache a local reading still replaces the old one", json.load(open(CACHE))[SLUG]["snap"]["primary"]["used_percent"] == 33)

# ---- 4b. the same ordering holds for claude's measurement ---------------------------------------
CSLUG = "c_example.test"
cstore = m.store_dir("claude")
os.makedirs(cstore, mode=0o700, exist_ok=True)
m.atomic_write_json(os.path.join(cstore, CSLUG + ".json"),
                    {"claudeAiOauth": {"accessToken": "ZK-test-claude-access-2", "refreshToken": "ZK-test-claude-grant-2",
                                       "expiresAt": int((time.time() + 3600) * 1000)}})
CCACHE = os.path.join(cstore, ".usage-cache.json")
cwin = lambda pct: {"used_percent": pct, "reset_at": time.time() + 3600}
csnap = lambda pct: {"ok": True, "primary": cwin(pct), "secondary": cwin(pct), "evidence": "quota", "observed_at": time.time()}
m.claude_identity = lambda rec: {"slug": CSLUG, "email": "c@example.test"}


def claude_probe(local_pct, peer_pct, peer_at):
    def fake(_rec, _ident=None):
        m._merge_peer_usage("claude", CSLUG, {"at": peer_at(), "snap": csnap(peer_pct)}, "hostw")
        return csnap(local_pct)
    return fake


m.atomic_write_json(CCACHE, {})
m.claude_usage_snapshot = claude_probe(22, 77, lambda: time.time() + 1)
got = m.claude_measure(CSLUG, None, allow_refresh=False, use_cache=False)
held = json.load(open(CCACHE))[CSLUG]
check("claude: a newer peer reading that landed during the probe is kept in the cache", held["snap"]["primary"]["used_percent"] == 77 and held["snap"].get("from_peer") == "hostw", str(held)[:200])
check("claude: and the call returns the retained reading, not the older local one", got["primary"]["used_percent"] == 77, str(got)[:200])
m.atomic_write_json(CCACHE, {})
m.claude_usage_snapshot = claude_probe(22, 77, lambda: time.time() - 3600)
got = m.claude_measure(CSLUG, None, allow_refresh=False, use_cache=False)
held = json.load(open(CCACHE))[CSLUG]
check("claude: a peer reading older than the local one does not displace it", held["snap"]["primary"]["used_percent"] == 22 and got["primary"]["used_percent"] == 22, str(held)[:200])
m.atomic_write_json(CCACHE, {})
t_before = time.time()
m.claude_usage_snapshot = lambda _rec, _ident=None: (time.sleep(0.3), csnap(41))[1]
m.claude_measure(CSLUG, None, allow_refresh=False, use_cache=False)
check("claude: the entry is stamped with the time the reading was taken, not the time it was committed",
      json.load(open(CCACHE))[CSLUG]["at"] < t_before + 0.25)

# ---- 5. a peer's answer is data, never a destination ----------------------------------------------
HOSTS = os.path.join(AUTH, ".fleet-hosts")
open(HOSTS, "w").write("hosta,tester@hostb")
real_evidence, real_pull, real_apply = m._remote_evidence, m.pull_access, m.apply_reader_bundle
calls = {"pull": [], "apply": []}
m.pull_access = lambda harness, slug, writer, sb: (calls["pull"].append(writer), bundle_of(rec))[1]
m.apply_reader_bundle = lambda harness, slug, bundle, writer, **kw: (calls["apply"].append(writer), {"slug": slug})[1]
EVIL = "mallory@evil.example.test -oProxyCommand=ZK-test-marker"
for label, named in (("a user@host form of an unlisted host", EVIL), ("a bare unlisted name", "evil.example.test"),
                     ("a non-string", ["hostb"]), ("an overlong string", "h" * 4000)):
    calls["pull"].clear(); calls["apply"].clear()
    m._remote_evidence = lambda host, harness, slug, sb, named=named: {"kind": "reader", "writer": named}
    try:
        out = m.fetch_remote("hostb", "codex", SLUG)
        res, msg = "no error", json.dumps(out)
    except m.AuthError as exc:
        res, msg = exc.details.get("reason"), str(exc)
    check(f"fetch: {label} named by the peer as the writer is refused with a fixed code", res == "unlisted_writer", f"{res} {msg[:160]}")
    check(f"fetch: {label}: nothing was dialled, installed, printed or stored from it",
          not calls["pull"] and not calls["apply"] and "evil" not in msg and "ZK-test-marker" not in msg, str(calls))
calls["pull"].clear(); calls["apply"].clear()
m._remote_evidence = lambda host, harness, slug, sb: {"kind": "reader", "writer": "mallory@hostb"}
out = m.fetch_remote("hosta", "codex", SLUG)
check("fetch: a peer that names a roster host by another user@host form is dialled at this host's OWN roster entry",
      calls["pull"] == ["tester@hostb"] and calls["apply"] == ["tester@hostb"] and out.get("fetched_from") == "tester@hostb", f"{calls} {out}")
m._remote_evidence = lambda host, harness, slug, sb: {"kind": "reader", "writer": m.UNLISTED_WRITER}
calls["pull"].clear(); calls["apply"].clear()
try:
    m.fetch_remote("hostb", "codex", SLUG)
    res = "no error"
except m.AuthError as exc:
    res = exc.details.get("reason")
check("fetch: the fixed code a peer prints for an unlisted writer ends the pull with that typed refusal (the peer is a reader: it is not asked)",
      res == "unlisted_writer" and not calls["pull"] and not calls["apply"], f"{res} {calls}")
m._remote_evidence, m.pull_access, m.apply_reader_bundle = real_evidence, real_pull, real_apply
open(HOSTS, "w").write("hosta,hostb")

# ---- 6. reader `access` checks the identity of what it serves --------------------------------------
store = os.path.join(AUTH, "codex")
OTHER_EMAIL, OTHER_ACCT = "o@example.test", "acct-o"
other_tokens = {"id_token": jwt({"email": OTHER_EMAIL, "https://api.openai.com/auth": {"chatgpt_account_id": OTHER_ACCT}}),
                "access_token": jwt({"exp": int(time.time() + 10 * 86400), "https://api.openai.com/profile": {"email": OTHER_EMAIL},
                                      "https://api.openai.com/auth": {"chatgpt_account_id": OTHER_ACCT}}),
                "refresh_token": "ZK-test-refresh-other-0002", "account_id": OTHER_ACCT}
other_rec = {"auth_mode": "chatgpt", "OPENAI_API_KEY": None, "tokens": other_tokens, "last_refresh": iso(time.time() - 3600)}
json.dump(other_rec, open(os.path.join(store, SLUG + ".json"), "w"))
rc, out, err = gateway(sentences()["access"])
check("access: a store file named for one account that holds another, consistent, login is refused",
      rc == 5 and out == "" and "not the requested account" in err, f"{rc} {(out + err)[:200]}")
check("access: neither stream carries the other account's tokens, identity or grant",
      all(x not in out + err for x in (other_tokens["access_token"], other_tokens["id_token"], OTHER_EMAIL, OTHER_ACCT, "ZK-test-refresh-other-0002")))
json.dump(rec, open(os.path.join(store, SLUG + ".json"), "w"))
rc, out, err = gateway(sentences()["access"])
served = json.loads(out) if rc == 0 else {}
check("access: the right account is still served", rc == 0 and served.get("account_id") == ACCT and GRANT not in out, f"{rc} {err[:200]}")
undecodable = {**rec, "tokens": {**rec["tokens"], "access_token": enc({"alg": "none"}) + ".AAAA.sig"}}
json.dump(undecodable, open(os.path.join(store, SLUG + ".json"), "w"))
rc, out, err = gateway(sentences()["access"])
check("access: an access token that cannot be decoded is a bad record, not 'renew on the writer'",
      rc == 5 and "renew_on_writer" not in out + err and "valid access bundle" in err, f"{rc} {(out + err)[:200]}")
json.dump(record(exp_in=60), open(os.path.join(store, SLUG + ".json"), "w"))
rc, out, err = gateway(sentences()["access"])
check("access: a valid token that is near expiry is still 'renew on the writer'", rc == 5 and "renew_on_writer" in err, f"{rc} {(out + err)[:200]}")
json.dump(rec, open(os.path.join(store, SLUG + ".json"), "w"))

# ---- 7. no remainder from an invalid window ---------------------------------------------------------
class FakeResp:
    def __init__(self, doc):
        self.doc = doc
    def __enter__(self):
        return self
    def __exit__(self, *a):
        return False
    def read(self):
        return json.dumps(self.doc).encode()


def provider(payload):
    urllib.request.urlopen = lambda *a, **k: FakeResp(payload)


bad_week = {"plan_type": "plus", "rate_limit": {"secondary_window": {"used_percent": 150, "limit_window_seconds": 604800,
                                                                        "reset_at": int(time.time() + 3600), "reset_after_seconds": 3600}}}
spec2 = importlib.util.spec_from_file_location("ya_readers_fresh", SCRIPT)
fresh_mod = importlib.util.module_from_spec(spec2)
spec2.loader.exec_module(fresh_mod)       # the shipped usage_snapshot: section 4 replaced this module's
provider(bad_week)
snap = fresh_mod.usage_snapshot(rec)
check("usage_snapshot: a 150% secondary window gives no weekly remainder", snap.get("banked_weekly_left") is None, str(snap)[:300])
check("usage_snapshot: and that response is not quota evidence", snap.get("evidence") == "none", str(snap)[:300])
provider({**bad_week, "rate_limit": {"secondary_window": {**bad_week["rate_limit"]["secondary_window"], "used_percent": 35}}})
snap = fresh_mod.usage_snapshot(rec)
check("usage_snapshot: a valid window still gives the remainder", snap.get("banked_weekly_left") == 65, str(snap)[:300])
urllib.request.urlopen = _no_http
check("the peer validator drops the same shape entirely (a remainder of 0 beside a 150% window is not a reading)",
      m._typed_usage_snap({"ok": True, "plan_type": "plus", "secondary": {"used_percent": 150}, "banked_weekly_left": 0}) is None)
check("a remainder with no window behind it is not a reading", m._typed_usage_snap({"ok": True, "plan_type": "plus", "banked_weekly_left": 40}) is None)
CACHE2 = os.path.join(m.store_dir("codex"), ".usage-cache.json")
m.atomic_write_json(CACHE2, {SLUG: {"at": time.time() - 600, "snap": snap_of(12)}})
bytes_before = open(CACHE2, "rb").read()
m._merge_peer_usage("codex", SLUG, {"at": time.time() - 1, "snap": {"ok": True, "plan_type": "plus", "secondary": {"used_percent": 150},
                                                                      "banked_weekly_left": 0}}, "hostw")
check("a newer peer reading whose only window is 150% (remainder 0) does not replace a good cached reading",
      open(CACHE2, "rb").read() == bytes_before)

# ---- 8. the installer is one unit, and strict matching is strict ------------------------------------
fresh = lambda **kw: {**bundle_of(rec), "last_refresh": iso(time.time() - 60), **kw}
store_before, prov_before = tree(store), None
json.dump(rec, open(os.path.join(store, SLUG + ".json"), "w"))
m.save_provenance("codex", {SLUG: {"writer": "hosta", "role": "writer", "source": "capture"}})
before = tree(store)
real_save = m.save_provenance
SIDE = "ZK-test-sidecar-failure-detail"


def broken_save(harness, prov):
    raise OSError(SIDE)


m.save_provenance = broken_save
try:
    m.apply_reader_bundle("codex", SLUG, fresh(), "hostb")
    reason, msg = "no error", ""
except m.AuthError as exc:
    reason, msg = exc.details.get("reason"), str(exc)
m.save_provenance = real_save
check("a sidecar that cannot be saved is a typed refusal that says nothing about the failure", reason == "sidecar_failed" and SIDE not in msg, f"{reason} {msg}")
check("and the credential and the sidecar are exactly as they were", tree(store) == before)
m.apply_reader_bundle("codex", SLUG, fresh(), "hostb")
check("a retry installs the reader copy and records it", m.is_reader_record(json.load(open(os.path.join(store, SLUG + ".json"))))
      and m.get_writer("codex", SLUG) == "hostb" and m.load_provenance("codex")[SLUG]["role"] == "reader")
NEWSLUG = "n_example.test"
n_tokens = lambda: (jwt({"email": "n@example.test", "https://api.openai.com/auth": {"chatgpt_account_id": "acct-n"}}),
                    jwt({"exp": int(time.time() + 5 * 86400), "https://api.openai.com/auth": {"chatgpt_account_id": "acct-n"}}))
nid, nacc = n_tokens()
nb = {"id_token": nid, "access_token": nacc, "account_id": "acct-n", "last_refresh": iso(time.time() - 60), "access_expires_at": None}
prov_text = open(os.path.join(store, ".provenance.json")).read()
m.save_provenance = broken_save
try:
    m.apply_reader_bundle("codex", NEWSLUG, nb, "hostb")
    reason = "no error"
except m.AuthError as exc:
    reason = exc.details.get("reason")
m.save_provenance = real_save
check("with no earlier copy, a sidecar failure leaves no credential behind either",
      reason == "sidecar_failed" and not os.path.exists(os.path.join(store, NEWSLUG + ".json")) and open(os.path.join(store, ".provenance.json")).read() == prov_text)
open(os.path.join(store, ".provenance.json"), "w").write("{not json")
before = tree(store)
try:
    m.apply_reader_bundle("codex", SLUG, fresh(last_refresh=iso(time.time() - 30)), "hostb")
    reason = "no error"
except m.AuthError as exc:
    reason = exc.details.get("reason")
check("a corrupt sidecar refuses BEFORE the credential changes", reason == "invalid_metadata" and tree(store) == before, str(reason))
m.save_provenance("codex", {SLUG: {"writer": "hostb", "role": "reader", "source": "sync"}})

before = tree(store)
for label, resp in (("an unrecognized kind", {**fresh(), "kind": "zzz"}), ("an explicit null kind", {**fresh(), "kind": None}),
                    ("an empty kind", {**fresh(), "kind": ""})):
    try:
        m.apply_reader_bundle("codex", SLUG, resp, "hostb")
        reason = "no error"
    except m.AuthError as exc:
        reason = exc.details.get("reason")
    check(f"a codex response with {label} is refused and leaves the credential and sidecars untouched", reason == "bad_bundle" and tree(store) == before, str(reason))
try:
    m.apply_reader_bundle("codex", SLUG, fresh(access_token=jwt({"exp": int(time.time() + 86400), "https://api.openai.com/auth": {"chatgpt_account_id": "acct-other"}})), "hostb")
    reason = "no error"
except m.AuthError as exc:
    reason = exc.details.get("reason")
check("a bundle whose tokens name another account keeps its public name, identity_mismatch", reason == "identity_mismatch" and tree(store) == before, str(reason))

for label, field, value in (("an access token", "access_token", good["access_token"] + "\n"), ("an id token", "id_token", good["id_token"] + "\n"),
                            ("an account id", "account_id", ACCT + "\n"), ("a refresh time", "last_refresh", iso(time.time() - 60) + "\n")):
    check(f"{label} followed by a newline is not the bare value", V({**good, field: value}) is None)
check("the same values without the newline validate", V({**good, "last_refresh": iso(time.time() - 60)}) is not None)
idt_exp = lambda exp: jwt({"email": EMAIL, "exp": exp, "https://api.openai.com/auth": auth_claim})
check("an id token with a sane expiry validates", V({**good, "id_token": idt_exp(int(time.time() + 86400))}) is not None)
for label, exp in (("a string", "soon"), ("a boolean", True), ("a huge integer", 10 ** 400), ("zero", 0), ("a negative", -5),
                   ("far in the future", int(time.time() + 10 ** 10)), ("a list", [1])):
    try:
        res = V({**good, "id_token": idt_exp(exp)})
    except Exception as exc:
        res = type(exc).__name__
    check(f"an id token whose exp is {label} is rejected", res is None, str(res))

print(f"\n{len(PASS)} passed, {len(FAIL)} failed")
sys.exit(1 if FAIL else 0)
