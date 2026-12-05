#!/usr/bin/env python3
"""ygg-auth codex usage: a reading is accepted only with quota evidence, and the plan is a closed vocabulary.

An HTTP 200 whose body is an error object (or an empty or malformed rate_limit) is not a measurement: it must
not become the stored reading, must not replace a good one with zero credits, and must say so in fixed words.
The plan label that reaches the account document and the peer hand-off passes through a fixed vocabulary.
The network is stubbed; nothing here touches the real provider or the real ~/.ygg.
"""
import base64, importlib.util, io, json, os, sys, tempfile, time

PASS, FAIL = [], []


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(("PASS " if cond else "FAIL ") + name + ((" — " + detail) if detail and not cond else ""))


def b64u(obj):
    return base64.urlsafe_b64encode(json.dumps(obj).encode()).rstrip(b"=").decode()


def jwt(claims):
    return f"{b64u({'alg': 'none'})}.{b64u(claims)}.sig"


class FakeResp(io.BytesIO):
    status = 200

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


SECRET = "SYNTH-SECRET-body-text-51c2"

with tempfile.TemporaryDirectory() as d:
    os.environ.update(YGG_AUTH_HOME=os.path.join(d, "auth"), HOME=d, CODEX_HOME=os.path.join(d, "codex"),
                      CLAUDE_CONFIG_DIR=os.path.join(d, "claude"))
    spec = importlib.util.spec_from_file_location("ya", os.path.join(os.path.dirname(__file__), "..", "ygg-auth.py"))
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)

    payload = {}

    def urlopen(req, timeout=None):
        return FakeResp(json.dumps(payload).encode())

    m.urllib.request.urlopen = urlopen

    def good(plan="plus", credits=2, used=30):
        return {"email": "val@example.test", "plan_type": plan, "reset_credits": {"available_count": credits},
                "rate_limit": {"limit_reached": False, "allowed": True,
                               "primary_window": {"used_percent": 10, "limit_window_seconds": 18000, "reset_at": 1_900_000_000, "reset_after_seconds": 60},
                               "secondary_window": {"used_percent": used, "limit_window_seconds": 604800, "reset_at": 1_900_100_000, "reset_after_seconds": 600}}}

    slug = "val_example.test"
    record = {"auth_mode": "chatgpt", "OPENAI_API_KEY": None, "tokens": {
        "id_token": jwt({"email": "val@example.test", "https://api.openai.com/auth": {"chatgpt_plan_type": "plus"}}),
        "access_token": jwt({"exp": int(time.time() + 5 * 86400)}), "refresh_token": "RT-test", "account_id": "acct-1"},
        "last_refresh": "2099-01-01T00:00:00Z"}
    os.makedirs(m.store_dir("codex"), exist_ok=True)
    m.atomic_write_json(os.path.join(m.store_dir("codex"), slug + ".json"), record)
    cache_path = m._usage_cache_file("codex")

    def row(measure=True):
        return m.local_accounts(("codex",), measure=measure)["accounts"][0]["usage"]

    def age():
        c = json.load(open(cache_path)); c[slug]["at"] = 0; json.dump(c, open(cache_path, "w"))

    payload = good()
    u = row()
    check("a valid reading is measured and cached", u["measured"] is True and u["banked_reset_credits"] == 2 and u["banked_weekly_left"] == 70, str(u))
    stored = open(cache_path).read()

    for label, body in (("an error object with HTTP 200", {"error": {"message": SECRET, "code": "x"}}),
                        ("an empty object", {}),
                        ("an empty rate_limit", {"plan_type": "plus", "rate_limit": {}}),
                        ("a rate_limit with no numeric window", {"plan_type": "plus", "reset_credits": {"available_count": 0},
                                                                  "rate_limit": {"primary_window": {"used_percent": SECRET}, "secondary_window": "x"}}),
                        ("a rate_limit that is not an object", {"plan_type": "plus", "rate_limit": [SECRET]}),
                        ("a non-finite percent", {"plan_type": "plus", "rate_limit": {"primary_window": {"used_percent": 1e999}}}),
                        ("a percent out of range", {"plan_type": "plus", "rate_limit": {"primary_window": {"used_percent": 400}}})):
        payload = body
        age()
        before = open(cache_path).read()
        u = row()
        check(f"{label}: the stored reading is not replaced", json.load(open(cache_path))[slug]["snap"] == json.loads(before)[slug]["snap"]
              and json.load(open(cache_path))[slug]["at"] == 0, "cache changed")
        check(f"{label}: the document keeps the last good credits and says it is not a fresh measurement",
              u["measured"] is False and u["banked_reset_credits"] == 2 and u["banked_weekly_left"] == 70
              and u["five_hour"] is not None, str(u))
        check(f"{label}: a fixed error, none of the body", isinstance(u["error"], str) and SECRET not in json.dumps(u)
              and "evidence" in u["error"], str(u["error"]))

    # with nothing stored the failure is simply unmeasured, unknown credits, and nothing is cached
    os.unlink(cache_path)
    payload = {"error": {"message": SECRET}}
    u = row()
    check("an error object with no prior reading: unmeasured, unknown credits, nothing cached",
          u["measured"] is False and u["banked_reset_credits"] is None and not os.path.exists(cache_path) and SECRET not in json.dumps(u), str(u))
    check("the snapshot function itself still reports what the rotation path relies on",
          m.usage_snapshot(record).get("evidence") == "none" and m.usage_snapshot(record).get("ok") is True)

    # ---- the plan label ----------------------------------------------------------------------------------
    for plan in ("free", "plus", "pro", "team", "business", "enterprise", "edu", "unknown"):
        payload = good(plan=plan)
        if os.path.exists(cache_path):
            os.unlink(cache_path)
        check(f"plan {plan} passes through", row()["plan_type"] == plan)
    for odd in ("<b>" + SECRET + "</b>", "PRO\n", "x" * 5000, 7, ["pro"], None, ""):
        payload = good(plan=odd)
        os.unlink(cache_path)
        u = row()
        check(f"plan {str(odd)[:12]!r} becomes unknown in the document", u["plan_type"] == "unknown" and SECRET not in json.dumps(u), str(u.get("plan_type")))
    payload = good(plan="<b>" + SECRET + "</b>", credits=3)
    os.unlink(cache_path)
    u = row()
    check("an unknown plan with credits is not known redeemable", u["redeemable"] is False)
    peer = m._peer_usage("codex", slug)
    check("the peer hand-off carries the clean plan label, not the provider's text",
          peer and SECRET not in json.dumps(peer) and peer["snap"].get("plan_type") == "unknown", str(peer))
    payload = good(plan="free", credits=3)
    os.unlink(cache_path)
    check("a free plan stays not redeemable", row()["redeemable"] is False)

    # a peer's evidence-free reading is not merged either
    os.unlink(cache_path)
    m._merge_peer_usage("codex", slug, {"at": time.time(), "snap": {"ok": True, "plan_type": "plus", "primary": None, "secondary": None,
                                                                  "reset_credits": {"available_count": 9}}}, "peer-host")
    check("a peer reading with no quota evidence is not merged", not os.path.exists(cache_path) or slug not in json.load(open(cache_path)))
    m._merge_peer_usage("codex", slug, {"at": time.time(), "snap": {"ok": True, "plan_type": "plus", "primary": None,
                                                                  "secondary": {"used_percent": 20}}}, "peer-host")
    check("a peer reading with a window is merged", slug in json.load(open(cache_path)))

print(f"\n{len(PASS)} passed, {len(FAIL)} failed")
sys.exit(1 if FAIL else 0)
