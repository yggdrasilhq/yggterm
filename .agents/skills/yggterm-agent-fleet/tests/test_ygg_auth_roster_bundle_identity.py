#!/usr/bin/env python3
"""ygg-auth roster: what an accepted reader bundle may put in the account document, and which identity
a token pair must agree on.

  1. The account document renders `plan` from a fixed vocabulary and `email` only when it is an
     address-shaped string; anything else is omitted (null). A plan claim that is an object, or a
     string outside the vocabulary, or an email claim carrying other text, never reaches the document,
     whether the pair arrived through a reader install or was already in the store.
  2. A token pair whose id token and access token name DIFFERENT logins is `identity_mismatch`, even
     when both name the same account id: neither the reader-scope `access` serves it nor the installer
     stores it. A claim that is present but not a string is a bad bundle.
"""
import base64, importlib.util, json, os, subprocess, sys, tempfile, time

PASS, FAIL = [], []


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(("PASS " if cond else "FAIL ") + name + ((" — " + detail) if detail and not cond else ""))


os.environ.pop("YGG_AUTH_GATEWAY_KEY", None)
root = tempfile.mkdtemp(prefix="ygg-roster-identity-")
AUTH = os.path.join(root, "auth")
ENV = dict(os.environ, YGG_AUTH_HOME=AUTH, HOME=root, CLAUDE_CONFIG_DIR=os.path.join(root, ".claude"),
           CODEX_HOME=os.path.join(root, ".codex"), ZCODE_AUTH_FILE=os.path.join(root, "zcode", "provider_config.json"),
           AUTOCLAW_PLAN_FILE=os.path.join(root, "autoclaw.json"), AGY_OAUTH_TOKEN=os.path.join(root, "agy-token"))
os.environ.update(ENV)
SCRIPT = os.path.abspath(os.environ.get("YGG_AUTH_SCRIPT") or os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "ygg-auth.py"))
os.makedirs(AUTH, exist_ok=True)
open(os.path.join(AUTH, ".host-alias"), "w").write("hosta")
open(os.path.join(AUTH, ".fleet-hosts"), "w").write("hosta,hostb")
spec = importlib.util.spec_from_file_location("ya_identity", SCRIPT)
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)
assert m.STORE_ROOT.startswith(root), "test must never touch a real store"


def _no_http(*a, **k):
    raise AssertionError("unexpected HTTP call")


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
GRANT = "ZK-test-refresh-identity-0001"
MARK = "ZK-test-claim-marker"
store = os.path.join(AUTH, "codex")
os.makedirs(store, mode=0o700, exist_ok=True)


def pair(plan="plus", id_email=EMAIL, profile_email=EMAIL, top_email=None, exp_in=10 * 86400, acct=ACCT):
    auth = {"chatgpt_account_id": acct}
    if plan is not None:
        auth["chatgpt_plan_type"] = plan
    access = {"exp": int(time.time() + exp_in), "https://api.openai.com/auth": auth}
    if profile_email is not None:
        access["https://api.openai.com/profile"] = {"email": profile_email}
    if top_email is not None:
        access["email"] = top_email
    ident = {"https://api.openai.com/auth": auth}
    if id_email is not None:
        ident["email"] = id_email
    return jwt(ident), jwt(access)


def bundle(**kw):
    idt, acc = pair(**kw)
    return {"access_token": acc, "id_token": idt, "account_id": ACCT, "last_refresh": iso(time.time() - 60), "access_expires_at": None}


def gateway(sentence):
    env = dict(ENV, SSH_ORIGINAL_COMMAND=sentence)
    p = subprocess.run([sys.executable, SCRIPT, "gateway", "--scope", "reader"], env=env, capture_output=True, timeout=60)
    return p.returncode, p.stdout.decode("utf-8", "replace"), p.stderr.decode("utf-8", "replace")


def accounts_text():
    p = subprocess.run([sys.executable, SCRIPT, "accounts", "--only", "codex", "--json"], env=ENV, capture_output=True, timeout=120)
    return p.returncode, p.stdout.decode("utf-8", "replace"), p.stderr.decode("utf-8", "replace")


def row_of(text):
    doc = json.loads(text)
    doc = doc.get("data", doc)
    rows = [a for a in doc["accounts"] if a["slug"] == SLUG]
    return rows[0] if rows else None


def put_store(rec):
    json.dump(rec, open(os.path.join(store, SLUG + ".json"), "w"))


def reason_of(call):
    try:
        call()
        return "no error"
    except m.AuthError as exc:
        return exc.details.get("reason")


def stored_rec(idt, acc, grant=GRANT):
    return {"auth_mode": "chatgpt", "OPENAI_API_KEY": None,
            "tokens": {"id_token": idt, "access_token": acc, "refresh_token": grant, "account_id": ACCT},
            "last_refresh": iso(time.time() - 3600)}


# ---- 1. the account document is rebuilt from typed values ---------------------------------------------
m.apply_reader_bundle("codex", SLUG, bundle(plan="plus"), "hostb")
rc, out, err = accounts_text()
row = row_of(out) if rc == 0 else None
check("a plan in the vocabulary is rendered", row is not None and row["plan"] == "plus" and row["email"] == EMAIL, f"{rc} {err[-200:]}")

os.unlink(os.path.join(store, SLUG + ".json"))
if os.path.exists(os.path.join(store, ".provenance.json")):
    os.unlink(os.path.join(store, ".provenance.json"))
r = reason_of(lambda: m.apply_reader_bundle("codex", SLUG, bundle(plan={"nested": MARK}), "hostb"))
check("a plan claim that is an object is a bad bundle and is not installed", r == "bad_bundle"
      and not os.path.exists(os.path.join(store, SLUG + ".json")), str(r))
m.apply_reader_bundle("codex", SLUG, bundle(plan=MARK), "hostb")
rc, out, err = accounts_text()
row = row_of(out) if rc == 0 else None
check("an installed plan string outside the vocabulary is omitted, not rendered", row is not None and row["plan"] is None, f"{rc} {out[-300:]}")
check("and the marker is nowhere in the document", MARK not in out and MARK not in err)

# a pair that is already in the store (written by something else), hostile in every claim
for label, kw in (("an object plan", dict(plan={"deep": [MARK]})), ("a list plan", dict(plan=[MARK])),
                  ("a long plan", dict(plan="plus" + "x" * 5000))):
    put_store(stored_rec(*pair(**kw)))
    rc, out, err = accounts_text()
    row = row_of(out) if rc == 0 else None
    check(f"a stored pair with {label}: the document is produced, plan omitted, no marker",
          rc == 0 and row is not None and row["plan"] is None and MARK not in out, f"{rc} {(out + err)[-300:]}")
for label, em in (("an email claim that is free text", f"{MARK} not an address"), ("an email claim over the bound", "a" * 400 + "@example.test")):
    put_store(stored_rec(*pair(id_email=em, profile_email=EMAIL)))
    rc, out, err = accounts_text()
    doc_ok = rc == 0 and MARK not in out
    check(f"a stored pair with {label}: no marker reaches the document", doc_ok, f"{rc} {(out + err)[-300:]}")
    rows = [a for a in json.loads(out).get("data", json.loads(out))["accounts"]] if rc == 0 else []
    check(f"  and no row carries that text as its email", all(a.get("email") in (None, EMAIL) for a in rows), str(rows)[:300])
put_store(stored_rec(*pair(id_email={"x": MARK}, profile_email=None)))
rc, out, err = accounts_text()
check("a stored pair whose email claim is an object does not break the document and leaks nothing",
      rc == 0 and MARK not in out and MARK not in err, f"{rc} {(out + err)[-300:]}")

# the fleet merge treats a peer's document as data too
merged = m.fleet_accounts.__doc__ is not None
peer_doc = {"schema": m.ACCOUNTS_SCHEMA, "host": "hostb", "generated_at": time.time(),
            "accounts": [{"harness": "codex", "slug": "p_example.test", "email": {"x": MARK}, "plan": {"y": MARK},
                          "role": "writer", "live": False}]}
clean = m._public_account_fields({"email": peer_doc["accounts"][0]["email"], "plan": peer_doc["accounts"][0]["plan"]})
check("the shared renderer drops a peer's object email and plan", clean == {"email": None, "plan": None}, str(clean))
check("it keeps an address and a vocabulary plan", m._public_account_fields({"email": EMAIL, "plan": "pro"}) == {"email": EMAIL, "plan": "pro"})

# ---- 2. both tokens must name the same login ----------------------------------------------------------
if os.path.exists(os.path.join(store, SLUG + ".json")):
    os.unlink(os.path.join(store, SLUG + ".json"))
other = "o@example.test"
before = os.listdir(store)
for label, kw in (("profile email differs from the id token's", dict(profile_email=other)),
                  ("a top-level access email differs from the id token's", dict(top_email=other)),
                  ("the id token has no email and the access token's own claims disagree", dict(id_email=None, profile_email=EMAIL, top_email=other))):
    r = reason_of(lambda kw=kw: m.apply_reader_bundle("codex", SLUG, bundle(**kw), "hostb"))
    check(f"the installer refuses a pair where {label}: identity_mismatch", r == "identity_mismatch", str(r))
check("and none of them stored anything", sorted(os.listdir(store)) == sorted(before))
check("an email that differs only in case is the same login", reason_of(lambda: m.apply_reader_bundle(
    "codex", SLUG, bundle(profile_email=EMAIL.upper()), "hostb")) == "no error")
r = reason_of(lambda: m.apply_reader_bundle("codex", SLUG, bundle(profile_email=["x"]), "hostb"))
check("an email claim that is present but not a string is a bad bundle", r == "bad_bundle", str(r))

def clear_provenance():
    path = os.path.join(store, ".provenance.json")
    if os.path.exists(path):
        os.unlink(path)


clear_provenance()      # a record this host holds as its own is the only kind the reader scope serves
put_store(stored_rec(*pair(profile_email=other)))
rc, out, err = gateway(f"access --harness codex --slug {SLUG} --for-reader")
check("reader-scope access refuses a conflicting pair with the typed reason and serves nothing",
      rc == 5 and out == "" and "identity_mismatch" in err or (rc == 5 and out == "" and "not the requested account" in err),
      f"{rc} {(out + err)[:200]}")
check("and neither stream carries either address or the grant", all(x not in out + err for x in (other, EMAIL, GRANT)))
put_store(stored_rec(*pair()))
rc, out, err = gateway(f"access --harness codex --slug {SLUG} --for-reader")
check("a consistent pair is still served", rc == 0 and json.loads(out).get("account_id") == ACCT and GRANT not in out, f"{rc} {err[:200]}")

print(f"\n{len(PASS)} passed, {len(FAIL)} failed")
sys.exit(1 if FAIL else 0)
