#!/usr/bin/env python3
"""ygg-auth roster: an interrupted reader install settles to ONE writer, and two boundary refusals.

  1. Installing a reader copy is three writes: the sidecar with the incoming writer marked `pending`,
     the credential, the sidecar with the marker cleared. A crash before each of them (and the
     ordinary failure of the first and of the last) leaves state that the next public `sync` settles
     by what the credential on disk is: still the old one -> the old writer is asked, the new one is
     installed -> the new writer is asked. No marker survives a sync, and a marker that is not
     well-formed is refused like any other corrupt sidecar.
  2. `fetch` for a harness that has no reader copies (zcode, autoclaw, agy) is refused locally with
     `unsupported_operation` before any request is made, and the installer never falls back to the
     codex shape for a harness it does not know.
  3. claude's usage cache is only a hit when its stamp is a usable one: an entry stamped in the future
     is not fresh, so a measurement is taken.
"""
import argparse, base64, importlib.util, json, os, sys, tempfile, time

PASS, FAIL = [], []


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(("PASS " if cond else "FAIL ") + name + ((" — " + detail) if detail and not cond else ""))


os.environ.pop("YGG_AUTH_GATEWAY_KEY", None)
root = tempfile.mkdtemp(prefix="ygg-roster-recovery-")
AUTH = os.path.join(root, "auth")
ENV = dict(os.environ, YGG_AUTH_HOME=AUTH, HOME=root, CLAUDE_CONFIG_DIR=os.path.join(root, ".claude"),
           CODEX_HOME=os.path.join(root, ".codex"), ZCODE_AUTH_FILE=os.path.join(root, "zcode", "provider_config.json"),
           AUTOCLAW_PLAN_FILE=os.path.join(root, "autoclaw.json"), AGY_OAUTH_TOKEN=os.path.join(root, "agy-token"))
os.environ.update(ENV)
SCRIPT = os.path.abspath(os.environ.get("YGG_AUTH_SCRIPT") or os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "ygg-auth.py"))
os.makedirs(AUTH, exist_ok=True)
open(os.path.join(AUTH, ".host-alias"), "w").write("hosta")
open(os.path.join(AUTH, ".fleet-hosts"), "w").write("hosta,hostb,hostc")
spec = importlib.util.spec_from_file_location("ya_recovery", SCRIPT)
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)
assert m.STORE_ROOT.startswith(root), "test must never touch a real store"


class Crash(BaseException):
    """The process dying: not an Exception, so nothing in the code under test may catch it."""


def _no_http(*a, **k):
    raise AssertionError("unexpected HTTP call")


import urllib.request
urllib.request.urlopen = _no_http
m.observer_http = _no_http

PEER_CALLS = []


def _no_peer(*a, **k):
    PEER_CALLS.append(a)
    return None


m.peer_call = _no_peer
m.ssh_script = _no_peer


def enc(d):
    return base64.urlsafe_b64encode(json.dumps(d).encode()).decode().rstrip("=")


def jwt(claims):
    return enc({"alg": "none"}) + "." + enc(claims) + ".sig"


def iso(epoch):
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(epoch)) + ".000000000Z"


EMAIL, SLUG, ACCT = "r@example.test", "r_example.test", "acct-r"


def bundle(exp_in):
    auth = {"chatgpt_account_id": ACCT, "chatgpt_plan_type": "plus"}
    return {"access_token": jwt({"exp": int(time.time() + exp_in), "https://api.openai.com/profile": {"email": EMAIL},
                                 "https://api.openai.com/auth": auth}),
            "id_token": jwt({"email": EMAIL, "https://api.openai.com/auth": auth}),
            "account_id": ACCT, "last_refresh": iso(time.time() - 60), "access_expires_at": None}


store = os.path.join(AUTH, "codex")
CRED = os.path.join(store, SLUG + ".json")
SIDE = os.path.join(store, ".provenance.json")


def reset():
    for name in os.listdir(store) if os.path.isdir(store) else ():
        os.unlink(os.path.join(store, name))


def install_old():
    """This host holds a reader copy of the account from hostb."""
    reset()
    m.apply_reader_bundle("codex", SLUG, bundle(5 * 86400), "hostb")


def crash_install(k, writer="hostc", slug_bundle=None):
    """Install a different bundle from `writer`, with the process dying instead of the k-th write."""
    real, seen = m.atomic_write_json, [0]

    def dying(path, record, mode=0o600):
        seen[0] += 1
        if seen[0] == k:
            raise Crash(k)
        return real(path, record, mode)
    m.atomic_write_json = dying
    try:
        m.apply_reader_bundle("codex", SLUG, slug_bundle or bundle(9 * 86400), writer)
        return "completed"
    except Crash:
        return "crashed"
    finally:
        m.atomic_write_json = real


def public_sync():
    """The public sync verb, with the peer plane stubbed: returns the writer a pull was asked of."""
    asked = []
    real = m.pull_access

    def fake_pull(harness, slug, writer, script_bytes):
        asked.append(writer)
        raise m.AuthError(5, "no peer in this test", {"reason": "pull_failed"})
    m.pull_access = fake_pull
    try:
        m.cmd_sync(argparse.Namespace(harness="codex", slug=SLUG, now=True, discover_only=False))
    finally:
        m.pull_access = real
    return asked


def on_disk_markers():
    try:
        return [s for s, e in json.load(open(SIDE)).items() if "pending" in e]
    except (OSError, ValueError):
        return []


# ---- 1. the three writes, and a crash before each ---------------------------------------------------
install_old()
check("setup: the old copy names hostb", m.get_writer("codex", SLUG) == "hostb")
old_cred = open(CRED, "rb").read()

for k, label, want_writer, want_new_cred in (
        (1, "before the marker", "hostb", False),
        (2, "after the marker, before the credential", "hostb", False),
        (3, "after the credential, before the marker is cleared", "hostc", True)):
    install_old()
    old_cred = open(CRED, "rb").read()
    outcome = crash_install(k)
    check(f"[{label}] the install was cut short", outcome == "crashed")
    check(f"[{label}] the credential on disk is {'the new one' if want_new_cred else 'the old one'}",
          (open(CRED, "rb").read() != old_cred) == want_new_cred)
    check(f"[{label}] every reader of the sidecar already sees {want_writer}", m.get_writer("codex", SLUG) == want_writer
          and m.cmd_provenance(argparse.Namespace(harness="codex"))[SLUG]["writer"] == want_writer,
          str(m.load_provenance("codex").get(SLUG)))
    asked = public_sync()
    check(f"[{label}] the next public sync asks {want_writer}", asked == [want_writer], str(asked))
    check(f"[{label}] and leaves no marker on disk", on_disk_markers() == [], str(on_disk_markers()))
    check(f"[{label}] the settled entry is a complete reader entry", m.load_provenance("codex")[SLUG].get("role") == "reader"
          and "pending" not in m.load_provenance("codex")[SLUG])

# an account this host had never held
for k, label, present in ((2, "after the marker, before the credential", False), (3, "after the credential", True)):
    reset()
    outcome = crash_install(k)
    check(f"[new account, {label}] cut short", outcome == "crashed")
    seen = m.load_provenance("codex").get(SLUG)
    check(f"[new account, {label}] the account is {'held, from hostc' if present else 'absent, as before'}",
          (seen is not None and seen["writer"] == "hostc" and os.path.exists(CRED)) if present
          else (seen is None and not os.path.exists(CRED)), str(seen))
    public_sync()
    check(f"[new account, {label}] no marker survives a sync", on_disk_markers() == [])

# a marker whose credential was replaced by something else meanwhile does not claim it
install_old()
crash_install(2)
m.atomic_write_json(CRED, json.load(open(CRED)) | {"note": "replaced by something else"})
check("a marker settles by the credential that is there: a third copy is not the pending one", m.get_writer("codex", SLUG) == "hostb")

# ordinary failures
install_old()
before = (open(CRED, "rb").read(), open(SIDE, "rb").read())
real_save = m.save_provenance
m.save_provenance = lambda *a, **k: (_ for _ in ()).throw(OSError("disk"))
try:
    m.apply_reader_bundle("codex", SLUG, bundle(9 * 86400), "hostc")
    reason = "no error"
except m.AuthError as exc:
    reason = exc.details.get("reason")
finally:
    m.save_provenance = real_save
check("the marker cannot be written: typed refusal and not one byte changed",
      reason == "sidecar_failed" and (open(CRED, "rb").read(), open(SIDE, "rb").read()) == before, reason)

install_old()
before_cred = open(CRED, "rb").read()
real_stamp = m.stamp_provenance
m.stamp_provenance = lambda *a, **k: (_ for _ in ()).throw(OSError("disk"))
try:
    m.apply_reader_bundle("codex", SLUG, bundle(9 * 86400), "hostc")
    reason = "no error"
except m.AuthError as exc:
    reason = exc.details.get("reason")
finally:
    m.stamp_provenance = real_stamp
check("the marker cannot be cleared: typed refusal, the old credential is back", reason == "sidecar_failed" and open(CRED, "rb").read() == before_cred, reason)
check("and the old writer stands with no marker left", m.get_writer("codex", SLUG) == "hostb" and on_disk_markers() == [])

# a malformed marker is a corrupt sidecar
install_old()
doc = json.load(open(SIDE))
for label, bad in (("not an object", "x"), ("a writer with a newline", {"writer": "a\nb", "content_hash": "0" * 16}),
                   ("a hash that is not a hash", {"writer": "hostc", "content_hash": "zz"})):
    doc[SLUG]["pending"] = bad
    json.dump(doc, open(SIDE, "w"))
    try:
        m.load_provenance("codex")
        reason = "no error"
    except m.AuthError as exc:
        reason = exc.details.get("reason")
    check(f"a marker that is {label} is invalid_metadata", reason == "invalid_metadata", reason)

# ---- 2. unsupported harnesses are refused before any request -----------------------------------------
for harness in ("zcode", "autoclaw", "agy"):
    PEER_CALLS.clear()
    try:
        m.fetch_remote("hostb", harness, "zai-aaaa1111")
        reason = "no error"
    except m.AuthError as exc:
        reason = exc.details.get("reason")
    check(f"public fetch for {harness} is unsupported_operation", reason == "unsupported_operation", reason)
    check(f"  and made no request to any peer", PEER_CALLS == [], str(PEER_CALLS))
    try:
        m.cmd_fetch(argparse.Namespace(harness=harness, host="hostb", slug="zai-aaaa1111", activate=False))
        reason = "no error"
    except m.AuthError as exc:
        reason = exc.details.get("reason")
    check(f"  the CLI verb says the same for {harness}", reason == "unsupported_operation", reason)
    reset()
    try:
        m.apply_reader_bundle(harness, "zai-aaaa1111", bundle(86400), "hostb")
        reason = "no error"
    except m.AuthError as exc:
        reason = exc.details.get("reason")
    check(f"the installer refuses {harness} instead of reading the codex shape", reason == "unsupported_operation"
          and not os.path.exists(os.path.join(AUTH, harness)), reason)

# ---- 3. a future-dated claude cache entry is not a hit -------------------------------------------------
CSLUG = "c_example.test"
cstore = m.store_dir("claude")
os.makedirs(cstore, mode=0o700, exist_ok=True)
m.atomic_write_json(os.path.join(cstore, CSLUG + ".json"),
                    {"claudeAiOauth": {"accessToken": "ZK-test-claude-access", "refreshToken": "ZK-test-claude-grant",
                                       "expiresAt": int((time.time() + 3600) * 1000)}})
CCACHE = os.path.join(cstore, ".usage-cache.json")
win = lambda pct: {"used_percent": pct, "reset_at": time.time() + 3600}
snap = lambda pct: {"ok": True, "primary": win(pct), "secondary": win(pct), "evidence": "quota", "observed_at": time.time()}
m.claude_identity = lambda rec: {"slug": CSLUG, "email": "c@example.test"}
measured = []
m.claude_usage_snapshot = lambda rec, ident=None: (measured.append(1), snap(61))[1]

m.atomic_write_json(CCACHE, {CSLUG: {"at": time.time() - 5, "snap": snap(10)}})
got = m.claude_measure(CSLUG, None, allow_refresh=False, use_cache=True)
check("a recent entry is a hit and measures nothing", got.get("cached") is True and not measured, str(got)[:200])
for label, at in (("a day in the future", time.time() + 86400), ("a year in the future", time.time() + 365 * 86400),
                  ("not a number", "tomorrow"), ("missing", None)):
    measured.clear()
    entry = {"snap": snap(10)} if at is None else {"at": at, "snap": snap(10)}
    m.atomic_write_json(CCACHE, {CSLUG: entry})
    got = m.claude_measure(CSLUG, None, allow_refresh=False, use_cache=True)
    check(f"an entry stamped {label} triggers a fresh measurement", measured == [1] and got["primary"]["used_percent"] == 61, f"{measured} {str(got)[:160]}")
measured.clear()
m.atomic_write_json(CCACHE, {CSLUG: ["not", "an", "entry"]})
got = m.claude_measure(CSLUG, None, allow_refresh=False, use_cache=True)
check("an entry that is not an object triggers a fresh measurement instead of failing", measured == [1], str(got)[:160])

print(f"\n{len(PASS)} passed, {len(FAIL)} failed")
sys.exit(1 if FAIL else 0)
