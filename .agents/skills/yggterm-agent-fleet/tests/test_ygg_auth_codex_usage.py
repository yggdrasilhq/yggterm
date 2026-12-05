#!/usr/bin/env python3
"""ygg-auth codex usage: banked reset credits ride the usage view, the cache and the peer hand-off.

A reset credit is a grant from the provider (a count of resets the account may redeem), not window
fullness. A reader of the account document needs the count and the weekly headroom to decide whether
to call `redeem`. The network is stubbed; nothing here touches the real provider or the real ~/.ygg.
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


with tempfile.TemporaryDirectory() as d:
    os.environ.update(YGG_AUTH_HOME=os.path.join(d, "auth"), HOME=d, CODEX_HOME=os.path.join(d, "codex"),
                      CLAUDE_CONFIG_DIR=os.path.join(d, "claude"))
    spec = importlib.util.spec_from_file_location("ya", os.path.join(os.path.dirname(__file__), "..", "ygg-auth.py"))
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)

    payload = {}
    hits = []

    def urlopen(req, timeout=None):
        hits.append(req.full_url)
        return FakeResp(json.dumps(payload).encode())

    m.urllib.request.urlopen = urlopen

    def usage_payload(plan="plus", secondary_used=30, credits_key="reset_credits", credits=None):
        doc = {"email": "juju@example.test", "plan_type": plan,
               "rate_limit": {"limit_reached": False, "allowed": True,
                              "primary_window": {"used_percent": 10, "limit_window_seconds": 18000,
                                                 "reset_at": 1_900_000_000, "reset_after_seconds": 600},
                              "secondary_window": {"used_percent": secondary_used, "limit_window_seconds": 604800,
                                                   "reset_at": 1_900_100_000, "reset_after_seconds": 90000}}}
        if credits is not None:
            doc[credits_key] = credits
        return doc

    rec = {"tokens": {"access_token": "AT-test", "account_id": "acct-1"}}

    # 1. the snapshot carries the count and the weekly headroom
    payload = usage_payload(credits={"available_count": 2})
    snap = m.usage_snapshot(rec)
    check("snapshot: the credit count is an int on the snapshot", snap.get("banked_reset_credits") == 2, str(snap.get("banked_reset_credits")))
    check("snapshot: weekly headroom is percent LEFT in the secondary window, rounded", snap.get("banked_weekly_left") == 70)
    check("snapshot: the existing banked verdict is unchanged for a paid plan", snap["banked"] is True)
    check("snapshot: the existing reset_credits object is still passed through",
          snap.get("reset_credits") == {"available_count": 2})

    payload = usage_payload(secondary_used=33.4, credits_key="rate_limit_reset_credits", credits={"available_count": 1})
    snap = m.usage_snapshot(rec)
    check("snapshot: the older payload key is read too", snap["banked_reset_credits"] == 1 and snap["banked"] is True)
    check("snapshot: headroom rounds to a whole percent", snap["banked_weekly_left"] == 67)

    payload = usage_payload()
    snap = m.usage_snapshot(rec)
    check("snapshot: no credits object means unknown", snap["banked_reset_credits"] is None and snap["banked"] is False)

    payload = usage_payload(credits={})
    check("snapshot: an empty credits object means unknown", m.usage_snapshot(rec)["banked_reset_credits"] is None)

    payload = usage_payload(credits={"available_count": "many"})
    check("snapshot: a malformed count means unknown", m.usage_snapshot(rec)["banked_reset_credits"] is None)

    payload = usage_payload(plan="free", credits={"available_count": 3})
    snap = m.usage_snapshot(rec)
    check("snapshot: a free plan reports the count but is not banked (cannot redeem)",
          snap["banked_reset_credits"] == 3 and snap["banked"] is False)

    # 2. the view every consumer reads
    payload = usage_payload(credits={"available_count": 2})
    view = m.usage_view(m.usage_snapshot(rec), cached_at=1.0, with_banked=True)
    check("view: banked_reset_credits and banked_weekly_left are on the usage view",
          view["banked_reset_credits"] == 2 and view["banked_weekly_left"] == 70, str(view))
    check("view: redeemable says count>0 AND plan not free", view["redeemable"] is True and view["plan_type"] == "plus")
    check("view: every existing field is still there",
          all(k in view for k in ("measured", "observed_at", "five_hour", "seven_day", "seven_day_opus",
                                  "seven_day_sonnet", "error", "stale")))
    free = m.usage_view({**m.usage_snapshot(rec), "plan_type": "free", "banked": False}, with_banked=True)
    check("view: a free plan with credits is not redeemable", free["banked_reset_credits"] == 2 and free["redeemable"] is False)
    check("view: without with_banked the shape is exactly what it was",
          "banked_reset_credits" not in m.usage_view(m.usage_snapshot(rec)))
    old_snap = {"ok": True, "plan_type": "plus", "primary": None,
                "secondary": {"used_percent": 40, "window_minutes": 10080, "reset_at": 5},
                "reset_credits": {"available_count": 4}}
    old = m.usage_view(old_snap, with_banked=True)
    check("view: a snapshot cached before this change still yields the count (derived from reset_credits)",
          old["banked_reset_credits"] == 4 and old["banked_weekly_left"] == 60)
    stale = m.usage_view({"ok": False, "error": "HTTP 429", "last_known": old_snap}, with_banked=True)
    check("view: a failed reading serves the last known credits, flagged unmeasured",
          stale["measured"] is False and stale["banked_reset_credits"] == 4)
    nothing = m.usage_view(None, with_banked=True)
    check("view: unmeasured with nothing known has unknown credits", nothing["banked_reset_credits"] is None
          and nothing["banked_weekly_left"] is None and nothing["redeemable"] is False)

    # 3. the account document (codex row), through the cache
    slug = "juju_example.test"
    record = {"auth_mode": "chatgpt", "OPENAI_API_KEY": None, "tokens": {
        "id_token": jwt({"email": "juju@example.test", "https://api.openai.com/auth": {"chatgpt_plan_type": "plus"}}),
        "access_token": jwt({"exp": int(time.time() + 5 * 86400)}), "refresh_token": "RT-test", "account_id": "acct-1"},
        "last_refresh": "2099-01-01T00:00:00Z"}
    os.makedirs(m.store_dir("codex"), exist_ok=True)
    m.atomic_write_json(os.path.join(m.store_dir("codex"), slug + ".json"), record)
    hits.clear()
    cold = m.local_accounts(("codex",), measure=False)["accounts"][0]
    check("document: a cold read without --measure touches no network", not hits)
    check("document: a cold codex row still carries the credit fields (unknown)",
          cold["usage"].get("banked_reset_credits") is None and cold["usage"].get("measured") is False, str(cold["usage"]))
    row = m.local_accounts(("codex",), measure=True)["accounts"][0]
    check("document: --measure puts the credit count on the codex row", row["usage"]["banked_reset_credits"] == 2
          and row["usage"]["banked_weekly_left"] == 70 and row["usage"]["redeemable"] is True, str(row["usage"]))
    hits.clear()
    again = m.local_accounts(("codex",), measure=False)["accounts"][0]
    check("document: the cached reading keeps the credit fields", not hits and again["usage"]["banked_reset_credits"] == 2)
    claude_like = m.usage_view({"ok": True, "primary": None, "secondary": None})
    check("document: usage_view for other harnesses is untouched", "banked_reset_credits" not in claude_like)

    # 4. the writer's last reading travels with the access bundle
    peer = m._peer_usage("codex", slug)
    check("peer hand-off: the snapshot offered to readers carries the count and headroom",
          peer and peer["snap"].get("banked_reset_credits") == 2 and peer["snap"].get("banked_weekly_left") == 70, str(peer))
    # a legacy cache entry (no explicit fields) is normalised on the way out
    cache_path = m._usage_cache_file("codex")
    cache = json.load(open(cache_path))
    for k in ("banked_reset_credits", "banked_weekly_left"):
        cache[slug]["snap"].pop(k, None)
    json.dump(cache, open(cache_path, "w"))
    peer = m._peer_usage("codex", slug)
    check("peer hand-off: a legacy cache entry gains the fields on the way out",
          peer["snap"].get("banked_reset_credits") == 2 and peer["snap"].get("banked_weekly_left") == 70, str(peer))
    # a reader merges it and shows it without ever measuring
    json.dump({}, open(cache_path, "w"))
    m._merge_peer_usage("codex", slug, peer, "writer-host")
    shown = m.local_accounts(("codex",), measure=False)["accounts"][0]["usage"]
    check("peer hand-off: a reader shows the writer's credits with no network call",
          shown["banked_reset_credits"] == 2 and shown["measured"] is True, str(shown))

print(f"\n{len(PASS)} passed, {len(FAIL)} failed")
sys.exit(1 if FAIL else 0)
