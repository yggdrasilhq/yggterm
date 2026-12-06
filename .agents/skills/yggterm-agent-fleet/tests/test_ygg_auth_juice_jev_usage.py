#!/usr/bin/env python3
"""ygg-auth juice & jev quota sources: Infisical piped key (never on argv), fake HTTP,
`usage` (JSON + text), `accounts` / `accounts --fleet` / `board` export, cache & failure hardening."""
import contextlib
import importlib.util
import io
import json
import os
import stat
import sys
import tempfile
import time
from datetime import datetime, timezone
from types import SimpleNamespace

PASS, FAIL = [], []


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(("PASS " if cond else "FAIL ") + name + (" — " + detail if detail and not cond else ""))


def iso(t):
    return datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


FAKE_KEY = "JK-test-fake-juice-key-999"

with tempfile.TemporaryDirectory() as d:
    FEED = os.path.join(d, "jev", "usage-view.json")
    INF_LOG = os.path.join(d, "infisical-calls.log")
    INF_MODE = os.path.join(d, "infisical-mode.txt")
    FAKE_INF = os.path.join(d, "fake-infisical")
    with open(INF_MODE, "w") as f:
        f.write("ok")
    with open(FAKE_INF, "w") as f:
        f.write(
            "#!/usr/bin/env python3\n"
            "import os, sys\n"
            f"with open({INF_LOG!r}, 'a') as lf:\n"
            "    lf.write(' '.join(sys.argv[1:]) + '\\n')\n"
            f"mode = open({INF_MODE!r}).read().strip()\n"
            "if mode == 'fail':\n"
            "    sys.stderr.write('secret-stderr-should-never-surface\\n')\n"
            "    sys.exit(1)\n"
            "if mode == 'empty':\n"
            "    sys.exit(0)\n"
            "if sys.argv[1:4] == ['secrets', 'get', 'JUICE_API_KEY'] and '--plain' in sys.argv:\n"
            f"    sys.stdout.write({FAKE_KEY!r} + '\\n')\n"
            "    sys.exit(0)\n"
            "sys.exit(2)\n"
        )
    os.chmod(FAKE_INF, 0o755)

    os.environ.update(
        YGG_AUTH_HOME=os.path.join(d, "auth"),
        HOME=d,
        YGG_JEV_USAGE_VIEW=FEED,
        YGG_INFISICAL_BIN=FAKE_INF,
        YGG_JUICE_INFISICAL_PROJECT="ai-services-test-proj",
        CODEX_HOME=os.path.join(d, "codex"),
        CLAUDE_CONFIG_DIR=os.path.join(d, "claude"),
        AGY_OAUTH_TOKEN=os.path.join(d, "agy-token.json"),
    )

    spec = importlib.util.spec_from_file_location(
        "ya",
        os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "ygg-auth.py"),
    )
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    m.load_fleet_hosts = lambda: []

    http_calls = []
    http_state = {"mode": "ok"}

    def fake_http(method, url, headers=None, body=None, timeout=12):
        http_calls.append((method, url, dict(headers or {})))
        if url == "https://api.tryjuice.ai/v1/account":
            if (headers or {}).get("Authorization") != f"Bearer {FAKE_KEY}":
                return 401, {"error": "unauthorized"}
            if http_state["mode"] == "down":
                return 503, None
            if http_state["mode"] == "401":
                return 401, None
            if http_state["mode"] == "bad_shape":
                return 200, {"unexpected": True}
            return 200, {
                "credits": {"available_usd": 4.3, "balance_usd": 5.0, "held_usd": 0.7},
                "estimated_per_design_usd": 0.15,
                "limits": {"max_concurrent_jobs": 2, "daily_designs": 50},
                "active_jobs": 1,
            }
        return 404, None

    m.observer_http = fake_http

    # 1. Passive read before any measurement touches neither Infisical nor HTTP
    passive = m.local_accounts(("juice",), measure=False)
    check(
        "juice: passive read touches neither Infisical nor HTTP",
        not os.path.exists(INF_LOG) and not http_calls and passive["accounts"][0]["usage"]["measured"] is False,
        str(passive),
    )

    # 2. `ygg-auth --harness juice usage --json`
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = m.main(["--harness", "juice", "usage", "--json"])
    out_j = json.loads(buf.getvalue())
    acct_j = out_j["accounts"][0]
    cr_j = acct_j["usage"]["credits"]
    inf_calls = open(INF_LOG).read().splitlines()
    check(
        "juice: usage --json returns balance, unit cost, active_jobs, limits, observed_at",
        rc == 0
        and out_j["harness"] == "juice"
        and acct_j["auth_health"] == "ok"
        and acct_j["usage"]["measured"] is True
        and cr_j["available_usd"] == 4.3
        and cr_j["balance_usd"] == 5.0
        and cr_j["held_usd"] == 0.7
        and cr_j["estimated_per_design_usd"] == 0.15
        and cr_j["active_jobs"] == 1
        and cr_j["limits"] == {"max_concurrent_jobs": 2, "daily_designs": 50}
        and isinstance(acct_j["observed_at"], (int, float)),
        buf.getvalue()[:300],
    )
    check(
        "juice: Infisical invoked with --plain --silent --projectId and key never on argv or in output/cache",
        len(inf_calls) == 1
        and "--plain" in inf_calls[0]
        and "--projectId ai-services-test-proj" in inf_calls[0]
        and FAKE_KEY not in inf_calls[0]
        and FAKE_KEY not in buf.getvalue()
        and FAKE_KEY not in open(os.path.join(d, "auth", "juice", ".usage-cache.json")).read(),
        str(inf_calls),
    )

    # 3. `ygg-auth --harness juice usage` (text mode)
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = m.main(["--harness", "juice", "usage"])
    txt_j = buf.getvalue()
    check(
        "juice: usage text shows balance, unit cost, and reading time without key",
        rc == 0
        and "$4.30 available" in txt_j
        and "balance $5.00" in txt_j
        and "$0.15/design" in txt_j
        and "as of 20" in txt_j
        and FAKE_KEY not in txt_j,
        repr(txt_j),
    )

    # 4. `ygg-auth --harness jev usage` (absent feed -> empty accounts, rc 0)
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = m.main(["--harness", "jev", "usage", "--json"])
    check("jev: absent feed returns empty accounts cleanly", rc == 0 and json.loads(buf.getvalue())["accounts"] == [])

    # 5. `ygg-auth --harness jev usage` (valid JEV-USAGE-VIEW/1 feed)
    now = time.time()
    os.makedirs(os.path.dirname(FEED), exist_ok=True)
    with open(FEED, "w") as f:
        json.dump(
            {
                "schema": "JEV-USAGE-VIEW/1",
                "generated_at_utc": iso(now - 30),
                "window_utc": {"since": "2026-12-01", "until": "2026-12-06", "scope": "recorded_period_monthly_aggregate"},
                "totals": {
                    "calls": 10,
                    "successes": 8,
                    "failures": 2,
                    "http_status_classes": {"2xx": 8, "5xx": 2},
                    "input_tokens": 1200,
                    "output_tokens": 300,
                    "latency_ms": {"count": 10, "p95": 420, "scope": "retained_raw_events"},
                    "estimated_cost_usd": "0.0123",
                    "rate": {"usd_per_1m_input_tokens": "0.042", "as_of_utc": iso(now - 3600)},
                },
                "coverage": {"complete": False, "partial_reasons": ["local_observations_only"]},
                "balance": {"state": "unknown", "reason": "no_authoritative_source", "value": None, "source": None, "observed_at_utc": None},
            },
            f,
        )

    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = m.main(["--harness", "jev", "usage", "--json"])
    out_v = json.loads(buf.getvalue())
    check(
        "jev: usage --json returns counters, cost, rate, observed_at",
        rc == 0
        and out_v["harness"] == "jev"
        and out_v["accounts"][0]["usage"]["measured"] is True
        and out_v["accounts"][0]["usage"]["counters"]["values"]["calls"] == 10
        and out_v["accounts"][0]["usage"]["counters"]["estimated_cost_text"] == "0.0123"
        and out_v["accounts"][0]["usage"]["counters"]["rate_usd_per_1m_input_text"] == "0.042",
        buf.getvalue()[:300],
    )

    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = m.main(["--harness", "jev", "usage"])
    txt_v = buf.getvalue()
    check(
        "jev: usage text shows calls, cost, unit rate, and reading time",
        rc == 0 and "10 calls (8 ok, 2 fail)" in txt_v and "est $0.0123" in txt_v and "$0.042/1M input tok" in txt_v and "as of 20" in txt_v,
        repr(txt_v),
    )

    # 6. Export feed (`accounts` / `accounts --fleet` / `board`) includes both juice and jev
    fleet = m.fleet_accounts(("juice", "jev"), measure=False)
    by_h = {a["harness"]: a for a in fleet["accounts"]}
    check(
        "accounts --fleet includes juice and jev with this-host scope",
        set(by_h) == {"juice", "jev"}
        and fleet["scopes"] == {"juice": "this-host", "jev": "this-host"}
        and by_h["juice"]["usage"]["credits"]["available_usd"] == 4.3
        and by_h["jev"]["usage"]["counters"]["values"]["calls"] == 10,
        str(fleet)[:300],
    )

    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = m.main(["board", "--harness", "juice,jev"])
    board_txt = buf.getvalue()
    check(
        "board renders both juice credits and jev counters",
        rc == 0 and "$4.30 left" in board_txt and "calls 10" in board_txt,
        repr(board_txt),
    )

    # 7. Failure hardening: HTTP 503 preserves stale cached reading; 401 marks reauthorization_required; Infisical failure never leaks stderr
    cache_path = os.path.join(d, "auth", "juice", ".usage-cache.json")
    with open(cache_path) as f:
        c = json.load(f)
    for e in c.values():
        e["at"] = 0
    with open(cache_path, "w") as f:
        json.dump(c, f)

    http_state["mode"] = "down"
    stale_row = m.local_accounts(("juice",), measure=True)["accounts"][0]
    check(
        "juice: HTTP 503 keeps last good credits flagged stale",
        stale_row["usage"]["stale"] is True
        and stale_row["usage"]["credits"]["available_usd"] == 4.3
        and stale_row["auth_health"] == "unknown",
        str(stale_row),
    )

    os.unlink(cache_path)
    http_state["mode"] = "401"
    auth_row = m.local_accounts(("juice",), measure=True)["accounts"][0]
    check(
        "juice: HTTP 401 with no cache marks reauthorization_required without key",
        auth_row["auth_health"] == "reauthorization_required" and FAKE_KEY not in json.dumps(auth_row),
        str(auth_row),
    )

    os.unlink(cache_path)
    with open(INF_MODE, "w") as f:
        f.write("fail")
    inf_row = m.local_accounts(("juice",), measure=True)["accounts"][0]
    check(
        "juice: Infisical failure yields infisical_failed without leaking stderr",
        inf_row["usage"]["error"] == "infisical_failed"
        and inf_row["auth_health"] == "reauthorization_required"
        and "secret-stderr" not in json.dumps(inf_row),
        str(inf_row),
    )

print(f"\n{len(PASS)} passed, {len(FAIL)} failed")
sys.exit(1 if FAIL else 0)
