#!/usr/bin/env python3
"""ygg-auth juice & jev quota sources: Infisical / env key (never on argv), fake HTTP,
`usage` (JSON + text), `accounts --measure --json` / `accounts --fleet --json` / `board` export,
allowlisted limits, partial readings (never invented), and failure hardening."""
import contextlib
import importlib.util
import io
import json
import os
import re
import subprocess
import socket
import threading
import http.client
import sys
import tempfile
import time
from unittest.mock import patch
from datetime import datetime, timezone

PASS, FAIL = [], []


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(("PASS " if cond else "FAIL ") + name + (" — " + detail if detail and not cond else ""))


def iso(t):
    return datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


FAKE_KEY = "ms_test_ExampleJuiceKey0001"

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
            "import sys\n"
            f"with open({INF_LOG!r}, 'a') as lf:\n"
            "    lf.write(' '.join(sys.argv[1:]) + '\\n')\n"
            f"mode = open({INF_MODE!r}).read().strip()\n"
            "if mode == 'fail':\n"
            "    sys.stderr.write('secret-stderr-should-never-surface\\n')\n"
            "    sys.exit(1)\n"
            "if mode == 'empty':\n"
            "    sys.exit(0)\n"
            "if mode == 'invalid_stdout':\n"
            "    sys.stdout.buffer.write(b'sensitive-\\xff')\n"
            "    sys.exit(0)\n"
            "if mode == 'invalid_stderr':\n"
            "    sys.stderr.buffer.write(b'sensitive-\\xff')\n"
            "    sys.exit(0)\n"
            "if sys.argv[1:4] == ['secrets', 'get', 'JUICE_API_KEY'] and '--plain' in sys.argv:\n"
            f"    sys.stdout.write({FAKE_KEY!r} + '\\n')\n"
            "    sys.exit(0)\n"
            "sys.exit(2)\n"
        )
    os.chmod(FAKE_INF, 0o755)

    os.environ.pop("JUICE_API_KEY", None)
    os.environ.pop("YGG_JUICE_INFISICAL_PROJECT", None)
    os.environ.pop("YGG_SKILLS_DIR", None)
    os.environ["XDG_CONFIG_HOME"] = os.path.join(d, "config")
    os.environ.update(
        YGG_AUTH_HOME=os.path.join(d, "auth"),
        HOME=d,
        YGG_JEV_USAGE_VIEW=FEED,
        YGG_INFISICAL_BIN=FAKE_INF,
        JUICE_INFISICAL_PROJECT="example-proj-id",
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

    def rpc(doc):
        doc = dict(doc)
        credits = dict(doc.get("credits", {}))
        if "estimated_per_design_usd" in doc:
            credits["estimated_per_design_usd"] = doc.pop("estimated_per_design_usd")
        doc["credits"] = credits
        return {"jsonrpc": "2.0", "id": 1, "result": {"structuredContent": doc}}

    http_calls = []
    http_state = {"mode": "ok"}

    def fake_http_raw(method, url, headers=None, body=None, timeout=12):
        http_calls.append((method, url, dict(headers or {}), body))
        if url == "https://api.tryjuice.ai/mcp":
            if (headers or {}).get("Authorization") != f"Bearer {FAKE_KEY}":
                return 401, {"error": "unauthorized"}
            if http_state["mode"] == "down":
                return 503, None
            if http_state["mode"] == "401":
                return 401, None
            if http_state["mode"] == "bad_shape":
                return 200, {"unexpected": True}
            if http_state["mode"] == "partial_no_avail":
                return 200, {
                    "credits": {"balance_usd": 19.25},
                    "estimated_per_design_usd": 0.27,
                    "active_jobs": 2,
                }
            if http_state["mode"] == "partial_no_held":
                return 200, {
                    "credits": {"available_usd": 8.40},
                    "estimated_per_design_usd": 0.27,
                }
            if http_state["mode"] == "unit_only":
                return 200, {"estimated_per_design_usd": 0.27}
            if http_state["mode"] == "derived":
                return 200, {"credits": {"available_usd": 8, "balance_usd": 10}}
            return 200, {
                "credits": {"available_usd": 12.34, "balance_usd": 15.79, "held_usd": 3.45},
                "estimated_per_design_usd": 0.27,
                "limits": {
                    "max_active_jobs": 4,
                    "retention_days": 80,
                    FAKE_KEY: 99,
                    "unexpected_limit_key": 7,
                },
                "active_jobs": 3,
            }
        return 404, None

    def fake_http(method, url, headers=None, body=None, timeout=12):
        status, doc = fake_http_raw(method, url, headers, body, timeout)
        return status, rpc(doc) if status == 200 else doc

    real_observer_http = m.observer_http
    m.observer_http = fake_http

    # 1. Passive read before any measurement touches neither Infisical nor HTTP
    passive = m.local_accounts(("juice",), measure=False)
    check(
        "juice: passive read verifies credential without HTTP",
        os.path.exists(INF_LOG) and not http_calls and passive["accounts"][0]["usage"]["measured"] is False,
        str(passive),
    )

    # 2. `ygg-auth --harness juice usage --json` + allowlisted limits (drops secret-shaped key)
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = m.main(["--harness", "juice", "usage", "--json"])
    out_j = json.loads(buf.getvalue())
    acct_j = out_j["accounts"][0]
    cr_j = acct_j["usage"]["credits"]
    inf_calls = open(INF_LOG).read().splitlines()
    cache_raw = open(os.path.join(d, "auth", "juice", ".usage-cache.json")).read()
    check(
        "juice: usage --json returns balance, unit cost, active_jobs, allowlisted limits, observed_at",
        rc == 0
        and out_j["harness"] == "juice"
        and acct_j["auth_health"] == "ok"
        and acct_j["usage"]["measured"] is True
        and cr_j["available_usd"] == 12.34
        and cr_j["balance_usd"] == 15.79
        and cr_j["held_usd"] == 3.45
        and cr_j["estimated_per_design_usd"] == 0.27
        and cr_j["active_jobs"] == 3
        and cr_j["limits"] == {"max_active_jobs": 4, "retention_days": 80}
        and type(acct_j["observed_at"]) is int
        and type(acct_j["usage"]["observed_at"]) is int
        and type(json.loads(cache_raw)["juice"]["usage"]["observed_at"]) is int
        and type(json.loads(cache_raw)["juice"]["at"]) is int
        and type(json.loads(cache_raw)["juice"]["refresh"]["at"]) is int,
        buf.getvalue()[:300],
    )
    check(
        "juice: secret-shaped and unknown limits keys dropped before output and cache",
        FAKE_KEY not in buf.getvalue()
        and FAKE_KEY not in cache_raw
        and "unexpected_limit_key" not in buf.getvalue()
        and "unexpected_limit_key" not in cache_raw,
        cache_raw[:300],
    )
    check(
        "juice: Infisical invoked with --plain --silent --projectId via JUICE_INFISICAL_PROJECT",
        len(inf_calls) >= 1
        and "--plain" in inf_calls[0]
        and "--projectId example-proj-id" in inf_calls[0]
        and FAKE_KEY not in inf_calls[0],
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
        and "$12.34 available" in txt_j
        and "balance $15.79" in txt_j
        and "held $3.45" in txt_j
        and "$0.27/design" in txt_j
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
                "window_utc": {"since": "2026-11-01", "until": "2026-11-07", "scope": "recorded_period_monthly_aggregate"},
                "totals": {
                    "calls": 17,
                    "successes": 14,
                    "failures": 3,
                    "http_status_classes": {"2xx": 14, "5xx": 3},
                    "input_tokens": 4500,
                    "output_tokens": 900,
                    "latency_ms": {"count": 17, "p95": 310, "scope": "retained_raw_events"},
                    "estimated_cost_usd": "0.0345",
                    "rate": {"usd_per_1m_input_tokens": "0.089", "as_of_utc": iso(now - 3600)},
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
        "jev: usage --json returns counters, cost, rate, period, coverage, observed_at",
        rc == 0
        and out_v["harness"] == "jev"
        and out_v["accounts"][0]["usage"]["measured"] is True
        and out_v["accounts"][0]["usage"]["counters"]["values"]["calls"] == 17
        and out_v["accounts"][0]["usage"]["counters"]["estimated_cost_text"] == "0.0345"
        and out_v["accounts"][0]["usage"]["counters"]["rate_usd_per_1m_input_text"] == "0.089"
        and out_v["accounts"][0]["usage"]["counters"]["complete"] is False,
        buf.getvalue()[:300],
    )

    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = m.main(["--harness", "jev", "usage"])
    txt_v = buf.getvalue()
    check(
        "jev: usage text labels partial with coverage and recorded period, never bare ok",
        rc == 0
        and "  jev                  partial " in txt_v
        and "17 calls (14 ok, 3 fail)" in txt_v
        and "est $0.0345" in txt_v
        and "$0.089/1M input tok" in txt_v
        and "partial (local_observations_only)" in txt_v
        and "period 2026-11-01..2026-11-07 (recorded_period_monthly_aggregate)" in txt_v
        and "as of 20" in txt_v,
        repr(txt_v),
    )

    # 6. Real export paths: timer (`accounts --measure --json`) & dashboard (`accounts --fleet --json`) + `board`
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = m.main(["accounts", "--measure", "--only", "juice,jev", "--json"])
    timer_doc = json.loads(buf.getvalue())
    timer_by_h = {a["harness"]: a for a in timer_doc["accounts"]}
    check(
        "timer export (accounts --measure --json) serializes juice and jev",
        rc == 0
        and timer_doc["schema"] == m.ACCOUNTS_SCHEMA
        and timer_by_h["juice"]["usage"]["credits"]["available_usd"] == 12.34
        and timer_by_h["jev"]["usage"]["counters"]["values"]["calls"] == 17,
        buf.getvalue()[:300],
    )

    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = m.main(["accounts", "--fleet", "--only", "juice,jev", "--json"])
    fleet_doc = json.loads(buf.getvalue())
    fleet_by_h = {a["harness"]: a for a in fleet_doc["accounts"]}
    check(
        "dashboard export (accounts --fleet --json) serializes juice and jev with this-host scope",
        rc == 0
        and fleet_doc["schema"] == m.FLEET_SCHEMA
        and set(fleet_by_h) == {"juice", "jev"}
        and fleet_doc["scopes"] == {"juice": "this-host", "jev": "this-host"}
        and fleet_by_h["juice"]["usage"]["credits"]["available_usd"] == 12.34
        and fleet_by_h["jev"]["usage"]["counters"]["values"]["calls"] == 17,
        buf.getvalue()[:300],
    )

    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = m.main(["board", "--harness", "juice,jev"])
    board_txt = buf.getvalue()
    check(
        "board renders both juice credits and jev partial counters with period",
        rc == 0
        and "$12.34 left" in board_txt
        and "$3.45 held" in board_txt and "$3.45 spent" not in board_txt
        and "calls 17 (14 ok, 3 fail)" in board_txt
        and "partial (local_observations_only)" in board_txt
        and "2026-11-01..2026-11-07" in board_txt,
        repr(board_txt),
    )

    # 7. Partial readings: never substitute balance_usd for available_usd or invent 0 for used_text
    cache_path = os.path.join(d, "auth", "juice", ".usage-cache.json")
    os.unlink(cache_path)
    http_state["mode"] = "partial_no_avail"
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = m.main(["accounts", "--fleet", "--measure", "--only", "juice,jev", "--json"])
    p1_doc = json.loads(buf.getvalue())
    p1_cr = {a["harness"]: a for a in p1_doc["accounts"]}["juice"]["usage"]["credits"]
    check(
        "partial juice (no available_usd): stays unknown, never substituted with balance_usd",
        rc == 0
        and p1_cr["available_usd"] is None
        and p1_cr["balance_usd"] == 19.25
        and p1_cr["balance_text"] is None
        and p1_cr["used_text"] is None,
        str(p1_cr),
    )
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        m.main(["--harness", "juice", "usage"])
    p1_usage_txt = buf.getvalue()
    buf_b = io.StringIO()
    with contextlib.redirect_stdout(buf_b):
        m.main(["board", "--harness", "juice"])
    p1_board_txt = buf_b.getvalue()
    check(
        "partial juice (no available_usd): usage & board render unknown fields, not $19.25 available",
        "available unknown" in p1_usage_txt
        and "held unknown" in p1_usage_txt
        and "$19.25 available" not in p1_usage_txt
        and "available unknown" in p1_board_txt
        and "held unknown" in p1_board_txt
        and "total $19.25" in p1_board_txt,
        repr((p1_usage_txt, p1_board_txt)),
    )

    os.unlink(cache_path)
    http_state["mode"] = "partial_no_held"
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = m.main(["accounts", "--measure", "--only", "juice", "--json"])
    p2_cr = json.loads(buf.getvalue())["accounts"][0]["usage"]["credits"]
    check(
        "partial juice (no held_usd/balance_usd): used_text stays None, never invented 0",
        rc == 0 and p2_cr["available_usd"] == 8.4 and p2_cr["held_usd"] is None and p2_cr["used_text"] is None,
        str(p2_cr),
    )
    buf_b = io.StringIO()
    with contextlib.redirect_stdout(buf_b):
        m.main(["board", "--harness", "juice"])
    check(
        "partial juice (no held_usd/balance_usd): board renders available + held/spent unknown",
        "$8.40 left" in buf_b.getvalue() and "held unknown" in buf_b.getvalue(),
        repr(buf_b.getvalue()),
    )

    os.unlink(cache_path)
    http_state["mode"] = "derived"
    m.local_accounts(("juice",), measure=True)
    buf_b = io.StringIO()
    with contextlib.redirect_stdout(buf_b):
        m.main(["board", "--harness", "juice"])
    check("board labels derived difference", "$2.00 balance minus available" in buf_b.getvalue()
          and "$2.00 spent" not in buf_b.getvalue(), repr(buf_b.getvalue()))

    # 8. Absent readings through real export path (`accounts --fleet --measure --json`)
    os.unlink(FEED)
    os.unlink(cache_path)
    http_state["mode"] = "ok"
    os.environ["JUICE_API_KEY"] = FAKE_KEY
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = m.main(["accounts", "--fleet", "--measure", "--only", "juice,jev", "--json"])
    abs_doc = json.loads(buf.getvalue())
    abs_by_h = {a["harness"]: a for a in abs_doc["accounts"]}
    check(
        "export path handles absent jev feed and reads JUICE_API_KEY env like juice-gen.sh",
        rc == 0
        and "jev" not in abs_by_h
        and abs_by_h["juice"]["usage"]["credits"]["available_usd"] == 12.34
        and FAKE_KEY not in buf.getvalue(),
        buf.getvalue()[:300],
    )
    os.environ.pop("JUICE_API_KEY", None)

    # 9. Failure hardening: HTTP 503 preserves stale cached reading; 401 marks reauthorization_required; Infisical failure never leaks stderr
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
        and stale_row["usage"]["credits"]["available_usd"] == 12.34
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

    # Board JSON is the dashboard publisher in this checkout. Exercise its
    # real CLI path with complete, partial and absent observations.
    def board_json():
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            result = m.main(["board", "--harness", "juice,jev", "--json"])
        return result, {b["harness"]: b["accounts"] for b in json.loads(output.getvalue())["harnesses"]}

    with open(FEED, "w") as f:
        json.dump({"schema": "JEV-USAGE-VIEW/1", "generated_at_utc": iso(time.time()),
                   "totals": {"calls": 2, "successes": 2, "failures": 0},
                   "coverage": {"complete": False, "partial_reasons": ["local_observations_only"]}}, f)
    with open(INF_MODE, "w") as f:
        f.write("ok")
    http_state["mode"] = "ok"
    if os.path.exists(cache_path):
        os.unlink(cache_path)
    m.local_accounts(("juice",), measure=True)
    rc, published = board_json()
    check("publisher: full juice and partial jev", rc == 0 and published["juice"][0]["credits"]["used_kind"] == "held"
          and published["juice"][0]["credits"]["unit_cost_text"] == "0.27"
          and published["jev"][0]["counters"]["complete"] is False, str(published))
    with open(FEED) as f:
        feed = json.load(f)
    feed["coverage"] = {"complete": True, "partial_reasons": []}
    with open(FEED, "w") as f:
        json.dump(feed, f)
    rc, published = board_json()
    check("publisher: full jev reading", rc == 0 and published["jev"][0]["counters"]["values"]["calls"] == 2,
          str(published))
    os.unlink(cache_path)
    http_state["mode"] = "partial_no_avail"
    m.local_accounts(("juice",), measure=True)
    rc, published = board_json()
    check("publisher: partial juice stays unknown", rc == 0 and published["juice"][0]["credits"]["balance_text"] is None,
          str(published))
    os.unlink(cache_path)
    http_state["mode"] = "unit_only"
    unit_row = m.local_accounts(("juice",), measure=True)["accounts"][0]
    rc, published = board_json()
    unit_board = published["juice"][0]
    check("publisher: unit-cost-only reading survives cache and board JSON",
          rc == 0 and unit_row["usage"]["measured"] and unit_board["reading"] == "current"
          and unit_board["credits"]["unit_cost_text"] == "0.27"
          and unit_board["credits"]["balance_text"] is None
          and type(unit_board["observed_at"]) is int, str(unit_board))
    display_errors = []
    def compare_display(harness, case):
        usage_out, board_out = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(usage_out):
            m.main(["--harness", harness, "usage"])
        with contextlib.redirect_stdout(board_out):
            m.main(["board", "--harness", harness])
        rc, feed_rows = board_json()
        if rc or not feed_rows[harness]:
            display_errors.append((case, "missing board row"))
            return
        row = feed_rows[harness][0]
        c = row["credits"] if harness == "juice" else row["counters"]
        # Each rule consumes one rendered field and checks its corresponding
        # export. Unconsumed text fails: adding a display field requires adding
        # its export comparison, rather than silently skipping a new marker.
        rules = [
            (r"as of (\S+)", lambda x: iso(row["observed_at"]) == x),
            (r"(refresh failed)", lambda x: m._board_error_code(x, None) == row["unmeasured_reason"]),
            (r"(ok|partial|stale)(?=\s+(?:\$|\d|available))",
             lambda x: row["reading"] == ("stale" if x == "stale" else "current")),
        ]
        if harness == "juice":
            rules += [
                (r"\$(\d+\.\d+) available", lambda x: float(x) == c.get("available_usd")),
                (r"balance \$(\d+\.\d+)", lambda x: float(x) == c.get("balance_usd")),
                (r"held \$(\d+\.\d+)", lambda x: float(x) == c.get("held_usd")),
                (r"\$(\d+\.\d+)/design", lambda x: x == c.get("unit_cost_text")),
                (r"(\d+) active", lambda x: int(x) == c.get("active_jobs")),
                (r"\$(\d+\.\d+) left", lambda x: float(x) == float(c["balance_text"])),
                (r"\$(\d+\.\d+) held", lambda x: float(x) == float(c["used_text"]) and c.get("used_kind") == "held"),
                (r"(available unknown)", lambda x: c.get("balance_text") is None),
                (r"(held unknown)", lambda x: c.get("held_usd") is None if surface == "usage" else c.get("used_text") is None),
                (r"(unit cost \?)", lambda x: c.get("unit_cost_text") is None),
                (r"\$(\d+\.\d+) balance minus available", lambda x: float(x) == float(c["used_text"]) and c.get("used_kind") == "balance_minus_available"),
                (r"total \$(\d+\.\d+)", lambda x: float(x) == float(c["total_text"])),
            ]
        else:
            rules += [
                (r"(\d+) calls", lambda x: int(x) == c["values"].get("calls")),
                (r"calls (\d+)", lambda x: int(x) == c["values"].get("calls")),
                (r"(\d+) ok", lambda x: int(x) == c["values"].get("successes")),
                (r"(\d+) fail", lambda x: int(x) == c["values"].get("failures")),
                (r"est \$([\d.]+)", lambda x: x == c.get("estimated_cost_text")),
                (r"\$([\d.]+)/1M input tok", lambda x: x == c.get("rate_usd_per_1m_input_text")),
                (r"partial \(([^)]+)\)", lambda x: c.get("complete") is False and x.split(", ") == c.get("partial_reasons")),
                (r"(partial)(?=\s*[|·])", lambda x: c.get("complete") is False and not c.get("partial_reasons")),
                (r"(?:period )?(\d{4}-\d{2}-\d{2}\.\.\d{4}-\d{2}-\d{2})",
                 lambda x: x.split("..") == [c["period"].get("since"), c["period"].get("until")]),
                (r"(recorded_period_monthly_aggregate)\)", lambda x: x == c["period"].get("scope")),
            ]
        usage_lines = usage_out.getvalue().splitlines()
        board_lines = board_out.getvalue().splitlines()
        # Strip only the fixed account/section framing, not field content.
        if len(usage_lines) != 1 or len(board_lines) < 3 or board_lines[0] != harness.upper():
            display_errors.append((harness, "unexpected framing", usage_lines, board_lines))
            return
        usage_text = re.sub(r" \(unexpected_juice_shape\)$", "", usage_lines[0])
        usage_text = re.sub(r"^\s*\S+\s+", "", usage_text, count=1)
        try:
            section_end = board_lines.index("", 2)
        except ValueError:
            display_errors.append((harness, "missing board section boundary", board_lines))
            return
        header = board_lines[1]
        if row["reading"] == "stale":
            header = re.sub(r"\s+stale \([^)]*\)\s*$", "", header)
        if not re.fullmatch(r"\s*[○●]\s+" + re.escape(row["label"]) + r"\s*", header):
            display_errors.append((harness, "unrecognized account header", board_lines[1]))
        board_text = " ".join(board_lines[2:section_end]).strip()
        if harness == "juice":
            board_text = re.sub(r"^credits\s+", "", board_text, count=1)
        for surface, text in (("usage", usage_text), ("board", board_text)):
            while text:
                text = text.lstrip(" ,|·()")
                if not text:
                    break
                for pattern, exported in rules:
                    match = re.match(pattern, text)
                    if match:
                        if not exported(match.group(1)):
                            display_errors.append((case, harness, surface, match.group(0), "not exported"))
                        text = text[match.end():]
                        break
                else:
                    display_errors.append((case, harness, surface, "unrecognized displayed field", text))
                    break

    # Every subset passes through parsing, cache sanitization, disk reload and
    # the actual board command; absent source fields remain unknown at each step.
    fields = {"available_usd": 11.25, "balance_usd": 14.5, "held_usd": 2.25,
              "estimated_per_design_usd": 0.31, "limits": {"retention_days": 19}, "active_jobs": 3}
    subset_errors = []
    for mask in range(1, 1 << len(fields)):
        selected = {k: v for i, (k, v) in enumerate(fields.items()) if mask & (1 << i)}
        doc = {k: v for k, v in selected.items() if k not in ("available_usd", "balance_usd", "held_usd")}
        doc["credits"] = {k: selected[k] for k in ("available_usd", "balance_usd", "held_usd") if k in selected}
        if os.path.exists(cache_path):
            os.unlink(cache_path)
        with patch.object(m, "observer_http", return_value=(200, rpc(doc))), patch.object(m, "_juice_read_key", return_value=(FAKE_KEY, None)):
            parsed = m._juice_fetch(FAKE_KEY)
            cleaned = m._clean_juice_usage(parsed)
            m.observe_juice(measure=True, require=True)
            reloaded = m.observe_juice(require=True)[0]["usage"]
            rc, feed_rows = board_json()
            compare_display("juice", "subset %d" % mask)
        stages = (parsed.get("credits"), (cleaned or {}).get("credits"), reloaded.get("credits"), feed_rows["juice"][0]["credits"])
        if rc or any(stage is None or any(stage.get(k) != selected.get(k) for k in fields) for stage in stages):
            subset_errors.append((mask, stages))
    check("all Juice field subsets survive parse, cache clean, reload and board JSON", not subset_errors, str(subset_errors[:1]))

    # A failed refresh preserves each prior partial or complete reading as stale.
    for mask in range(1, 1 << len(fields)):
        selected = {k: v for i, (k, v) in enumerate(fields.items()) if mask & (1 << i)}
        doc = {k: v for k, v in selected.items() if k not in ("available_usd", "balance_usd", "held_usd")}
        doc["credits"] = {k: selected[k] for k in ("available_usd", "balance_usd", "held_usd") if k in selected}
        if os.path.exists(cache_path):
            os.unlink(cache_path)
        with patch.object(m, "_juice_read_key", return_value=(FAKE_KEY, None)):
            with patch.object(m, "observer_http", return_value=(200, rpc(doc))):
                m.observe_juice(measure=True, require=True)
            with open(cache_path) as f:
                cached = json.load(f)
            cached["juice"]["at"] = 0
            with open(cache_path, "w") as f:
                json.dump(cached, f)
            with patch.object(m, "observer_http", return_value=(200, {})):
                m.observe_juice(measure=True, require=True)
                compare_display("juice", "stale subset %d" % mask)

    # Exercise complete and partial Jev, with and without stale state.
    for complete in (True, False):
        with open(FEED, "w") as f:
            json.dump({"schema": "JEV-USAGE-VIEW/1", "generated_at_utc": iso(time.time()),
                       "window_utc": {"since": "2026-11-01", "until": "2026-11-07", "scope": "recorded_period_monthly_aggregate"},
                       "totals": {"calls": 17, "successes": 14, "failures": 3, "estimated_cost_usd": "0.0345",
                                  "rate": {"usd_per_1m_input_tokens": "0.089"}},
                       "coverage": {"complete": complete, "partial_reasons": [] if complete else ["local_observations_only"]}}, f)
        compare_display("jev", "jev complete=%s" % complete)
        rows = m.observe_jev(measure=True)
        rows[0]["usage"]["stale"] = True
        with patch.object(m, "observe_jev", return_value=rows), patch.dict(m.OBSERVERS, {"jev": lambda measure=False: rows}):
            compare_display("jev", "jev stale complete=%s" % complete)
    check("every conditional human display field is represented in board JSON", not display_errors, str(display_errors[:25]))

    # Empty or unrecognized limits cannot create a reading, including on reload.
    for limits in ({}, {"unrecognized": 2}, {"retention_days": -1}):
        if os.path.exists(cache_path):
            os.unlink(cache_path)
        with patch.object(m, "_juice_read_key", return_value=(FAKE_KEY, None)), \
             patch.object(m, "observer_http", return_value=(200, rpc({"limits": limits}))):
            reading = m.observe_juice(measure=True, require=True)[0]["usage"]
            reloaded = m.observe_juice(require=True)[0]["usage"]
            rc, published = board_json()
        check("empty sanitized limits stay unmeasured through cache and board: " + repr(limits),
              not reading.get("measured") and not reloaded.get("measured")
              and published["juice"][0]["reading"] == "unavailable"
              and published["juice"][0]["credits"] is None, str(published))
        stored = {"measured": True, "observed_at": int(time.time()), "credits": {"kind": "balance", "limits": limits}}
        check("cached limits alone cannot be a reading: " + repr(limits), m._clean_juice_usage(stored) is None)

    os.unlink(FEED)
    os.unlink(cache_path)
    rc, published = board_json()
    check("publisher: absent readings stay absent", rc == 0 and not published["jev"]
          and published["juice"][0]["credits"] is None, str(published))

    # A key echoed into any serialized numeric field is rejected before cache.
    for field in ("limits", "active_jobs", "balance_usd"):
        key = "987654"
        os.environ["JUICE_API_KEY"] = key
        doc = {"credits": {"available_usd": 20, "balance_usd": 30}, "limits": {}, "active_jobs": 1}
        if field == "limits":
            doc["limits"]["retention_days"] = int(key)
        elif field == "balance_usd":
            doc["credits"][field] = int(key)
        else:
            doc[field] = int(key)
        with patch.object(m, "observer_http", return_value=(200, rpc(doc))) as request:
            row = m.local_accounts(("juice",), measure=True)["accounts"][0]
        check("invalid numeric key makes no request", not request.called and "unconfigured" in row["usage"]["error"])
        cache = open(cache_path).read() if os.path.exists(cache_path) else ""
        check("numeric key rejected in " + field, not row["usage"]["measured"]
              and key not in json.dumps(row) and key not in cache, str(row))
        if os.path.exists(cache_path):
            os.unlink(cache_path)
    os.environ.pop("JUICE_API_KEY", None)

    for mode in ("invalid_stdout", "invalid_stderr"):
        with open(INF_MODE, "w") as f:
            f.write(mode)
        failure = m._juice_fetch()
        check("secret store " + mode + " is sanitized", failure.get("error") == "infisical_failed"
              and "sensitive" not in json.dumps(failure), str(failure))
    with open(INF_MODE, "w") as f:
        f.write("ok")

    for key in ("ms_test_short", "12345678901234567890", "wrong_ExampleKey12345678"):
        with patch.object(m, "observer_http") as request:
            reading = m._juice_fetch(key)
        check("invalid key refused before request: " + key, not request.called
              and "unconfigured" in reading["error"] and "JUICE_API_KEY" in reading["error"])
    with patch.object(m.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "123456789", "")), \
         patch.object(m, "observer_http") as request:
        reading = m._juice_fetch()
    check("invalid secret-store key refused before request", not request.called and "unconfigured" in reading["error"])
    with patch.object(m, "observer_http", return_value=(200, rpc({"credits": {"available_usd": 5}}))) as request:
        reading = m._juice_fetch("ms_live_Example-Key_12345678")
    check("URL-safe key reaches request", request.called and reading["measured"])

    # Reject non-number and implausible values without coercing secret-like strings.
    for value in ("654321", "00654321", 10 ** 7):
        doc = {"credits": {"available_usd": value, "balance_usd": 22},
               "limits": {"retention_days": value}, "active_jobs": value}
        with patch.object(m, "observer_http", return_value=(200, rpc(doc))):
            reading = m._juice_fetch("ms_test_abcdefghijklmnop")
        credits = reading["credits"]
        check("invalid numeric field dropped: " + repr(value), credits["available_usd"] is None
              and credits["active_jobs"] is None and credits["limits"] is None)
    check("partial key fragment rejected case-insensitively",
          m._juice_echoed({"field": "prefix-ABCDEFGHIJKL-suffix"}, "ms_test_abcdefghijklmnop"))

    # Round before returning or persisting any numeric reading.
    fragment = "123456" + "789012"
    key = "ms_test_" + fragment + "secretABCD"
    doc = {"credits": {"available_usd": float("0." + fragment)},
           "limits": {"retention_days": int(fragment), "wait_timeout_max_ms": 3.5}}
    os.environ["JUICE_API_KEY"] = key
    with patch.object(m, "observer_http", return_value=(200, rpc(doc))):
        rounded = m.observe_juice(measure=True, require=True)[0]["usage"]
    with open(cache_path) as f:
        rounded_cache = f.read()
    serialized = json.dumps(rounded)
    cached_reading = json.loads(rounded_cache)['juice']
    cached_reading.pop('_bind', None)
    check("numeric fragments quantized before output and cache",
          rounded["credits"]["available_usd"] == 0.12 and rounded["credits"]["limits"] is None
          and fragment not in serialized and fragment not in rounded_cache
          and not re.search(r'\d[eE][+-]?\d', json.dumps(rounded['credits'])
                            + json.dumps(cached_reading)))
    os.unlink(cache_path)
    os.environ.pop("JUICE_API_KEY", None)

    class Body:
        headers = {}
        def __init__(self, data): self.data = data
        def read(self, size): return self.data
    check("juice JSON rejects exponent forms and non-finite numbers",
          m._observer_body(Body(b'{"available_usd":1e-2}'), reject_exponents=True) is None
          and m._juice_num(float("nan")) is None and m._juice_num(float("inf")) is None)

    # Resolution reads private files as data, and preserves the stated precedence.
    os.environ.pop("JUICE_INFISICAL_PROJECT", None)
    config_path = os.path.join(d, "config", "ygg", "juice.env")
    script_path = os.path.join(d, ".claude", "skills", "juice", "scripts", "juice-gen.sh")
    os.makedirs(os.path.dirname(config_path), exist_ok=True)
    os.makedirs(os.path.dirname(script_path), exist_ok=True)
    with open(script_path, "w") as f:
        f.write('PROJECT_ID="${JUICE_INFISICAL_PROJECT:-example-script-project}"\n')
    with open(config_path, "w") as f:
        f.write('JUICE_INFISICAL_PROJECT=example-file-project\n')
    with patch.object(m.subprocess, "run") as call:
        call.return_value = subprocess.CompletedProcess([], 0, FAKE_KEY, "")
        m._juice_read_key()
        check("private env file takes precedence over skill script",
              call.call_args.args[0][-1] == "example-file-project" and call.call_args.kwargs["timeout"] == 10)
        os.unlink(config_path)
        m._juice_read_key()
        check("installed skill default supplies project", call.call_args.args[0][-1] == "example-script-project")
        os.unlink(script_path)
        missing_key, missing_error = m._juice_read_key()
        check("missing project reports unconfigured with hint", missing_key is None
              and "unconfigured" in missing_error and "JUICE_INFISICAL_PROJECT" in missing_error
              and call.call_count == 2)
    layouts = [os.path.join(d, ".yggterm", "skills"), os.path.join(d, ".claude", "skills"),
               os.path.join(d, "custom-skills")]
    os.environ["YGG_SKILLS_DIR"] = layouts[2]
    for index, root in enumerate(layouts):
        path = os.path.join(root, "juice", "scripts", "juice-gen.sh")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            f.write('PROJECT_ID="${JUICE_INFISICAL_PROJECT:-example-layout-%d}"\n' % index)
        check("project discovered in layout %d" % index, m._juice_project() == "example-layout-%d" % index)
        os.unlink(path)
    for index, root in enumerate(layouts):
        path = os.path.join(root, "juice", "scripts", "juice-gen.sh")
        with open(path, "w") as f:
            f.write('PROJECT_ID="${JUICE_INFISICAL_PROJECT:-example-layout-%d}"\n' % index)
    check("skill layouts use specified order", m._juice_project() == "example-layout-0")
    os.unlink(os.path.join(layouts[0], "juice", "scripts", "juice-gen.sh"))
    check("claude layout precedes custom skills", m._juice_project() == "example-layout-1")
    for root in layouts[1:]:
        os.unlink(os.path.join(root, "juice", "scripts", "juice-gen.sh"))
    os.environ.pop("YGG_SKILLS_DIR", None)
    os.environ["JUICE_INFISICAL_PROJECT"] = "example-proj-id"

    original_usage = m._observed_usage
    def contaminated(*args, **kwargs):
        result = original_usage(*args, **kwargs)
        result["level"] = "prefix-ABCDEFGHIJKL-suffix"
        return result
    with patch.object(m, "_observed_usage", side_effect=contaminated), \
         patch.object(m, "observer_http", return_value=(200, rpc({"credits": {"available_usd": 5}}))):
        echo_result = m._juice_fetch("ms_test_abcdefghijklmnop")
    check("partial key fragment rejected in emitted string", not echo_result["measured"])

    key_a, key_b = "ms_test_credentialalpha123", "ms_test_credentialbravo123"
    os.environ["JUICE_API_KEY"] = key_a
    with patch.object(m, "observer_http", return_value=(200, rpc({"credits": {"available_usd": 77}}))):
        first = m.observe_juice(measure=True, require=True)[0]["usage"]
    with open(cache_path) as f:
        binding = json.load(f)["juice"]["_bind"]
    import hashlib, hmac
    expected = hmac.new(key_a.encode(), b"ygg-auth juice usage cache v1", hashlib.sha256).hexdigest()[:32]
    check("cache stores truncated HMAC, never credential", binding == {"salt": "juicehmac", "digest": expected})
    with open(cache_path) as f:
        old_entry = json.load(f)
    del old_entry["juice"]["_bind"]
    with open(cache_path, "w") as f:
        json.dump(old_entry, f)
    missing = m.observe_juice(require=True)[0]["usage"]
    check("cache without fingerprint is unknown", not missing.get("measured"))
    old_entry["juice"]["_bind"] = binding
    with open(cache_path, "w") as f:
        json.dump(old_entry, f)
    os.environ["JUICE_API_KEY"] = key_b
    rotated = m.observe_juice(require=True)[0]["usage"]
    with patch.object(m, "observer_http", return_value=(200, rpc({"credits": {"available_usd": key_b}}))):
        rejected = m.observe_juice(measure=True, require=True)[0]["usage"]
    check("rotation discards cached reading", first.get("measured") and not rotated.get("measured")
          and not rotated.get("stale"))
    check("rejected reading cannot fall back across keys", not rejected.get("measured")
          and not rejected.get("credits") and not rejected.get("stale"))
    os.environ.pop("JUICE_API_KEY", None)

    started = time.monotonic()
    with patch.object(m.subprocess, "run", side_effect=subprocess.TimeoutExpired(["fake"], 10)) as call:
        failure = m._juice_fetch()
    check("secret store timeout is bounded and sanitized", time.monotonic() - started < 2
          and call.call_args.kwargs["timeout"] == 10 and failure["error"] == "infisical_unavailable"
          and FAKE_KEY not in json.dumps(failure), str(failure))

    class TimeoutOpener:
        def open(self, request, timeout):
            self.timeout = timeout
            raise TimeoutError(FAKE_KEY)
    opener = TimeoutOpener()
    started = time.monotonic()
    with patch.object(m, "_juice_read_key", return_value=(FAKE_KEY, None)):
        with patch.object(m, "_OBSERVER_OPENER", opener), patch.object(m, "observer_http", real_observer_http):
            failure = m._juice_fetch()
    check("HTTP timeout is bounded and sanitized", time.monotonic() - started < 2
          and opener.timeout == 12 and failure["error"] == "unreachable"
          and FAKE_KEY not in json.dumps(failure), str(failure))

    # Exercise the actual bounded HTTP parser with invented MCP responses and no network.
    account = {"auth": {"type": "key", "id": "private-id", "name": "private-name", "prefix": "private-prefix"},
               "enabled": True, "active_jobs": 2,
               "limits": {"retention_days": 30, "wait_timeout_max_ms": 60000, "max_active_jobs": 4},
               "credits": {"available_usd": 7.5, "balance_usd": 8.5, "held_usd": 1,
                           "estimated_per_design_usd": 0.25, "designs_left": 30, "in_flight_designs": 2,
                           "billing_exempt": False, "billing_url": "https://example.test/private-billing"}}
    class Response:
        status = 200
        headers = {}
        def __init__(self, payload): self.payload = io.BytesIO(payload)
        def read(self, size): return self.payload.read(size)
        def read1(self, size): return self.payload.read(size)
        def __enter__(self): return self
        def __exit__(self, *args): pass
    class FakeOpener:
        def __init__(self, payload): self.payload = payload
        def open(self, request, timeout):
            self.request, self.timeout = request, timeout
            return Response(self.payload)
    for framing in ("json", "sse"):
        payload = json.dumps(rpc(account)).encode()
        if framing == "sse":
            payload = b"event: message\ndata: " + payload + b"\n\n"
        opener = FakeOpener(payload)
        with patch.object(m, "_OBSERVER_OPENER", opener), patch.object(m, "observer_http", real_observer_http):
            reading = m._juice_fetch(FAKE_KEY)
        req = opener.request
        cr = reading.get("credits", {})
        check("MCP " + framing + " request and sanitized reading", req.full_url == "https://api.tryjuice.ai/mcp"
              and req.get_method() == "POST" and opener.timeout == 12
              and req.get_header("Authorization") == "Bearer " + FAKE_KEY
              and req.get_header("Content-type") == "application/json"
              and req.get_header("Accept") == "application/json, text/event-stream"
              and re.fullmatch(r"ygg-auth/[0-9.]+", req.get_header("User-agent"))
              and json.loads(req.data) == {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                            "params": {"name": "get_account", "arguments": {}}}
              and cr.get("designs_left") == 30 and cr.get("in_flight_designs") == 2
              and cr.get("limits") == account["limits"]
              and "private" not in json.dumps(reading)
              and m._clean_juice_usage(reading)["credits"]["designs_left"] == 30
              and m._board_credits(reading, "juice")["in_flight_designs"] == 2)
    opener = FakeOpener(json.dumps({"jsonrpc": "2.0", "id": 1,
                                    "error": {"code": -1, "message": "private-error"}}).encode())
    with patch.object(m, "_OBSERVER_OPENER", opener), patch.object(m, "observer_http", real_observer_http):
        failure = m._juice_fetch(FAKE_KEY)
    check("MCP error is fixed and sanitized", failure.get("error") == "juice_rpc_error"
          and "private-error" not in json.dumps(failure))
    progress = {"jsonrpc": "2.0", "method": "notifications/progress", "params": {"progress": 1}}
    payload = (b"data: " + json.dumps(progress).encode() + b"\n\n: heartbeat\n\n"
               + b"data: " + json.dumps(rpc(account)).encode() + b"\n\n")
    with patch.object(m, "_OBSERVER_OPENER", FakeOpener(payload)), patch.object(m, "observer_http", real_observer_http):
        reading = m._juice_fetch(FAKE_KEY)
    check("MCP SSE skips progress and heartbeats", reading.get("measured") is True)

    for label, payload in (
        ("CR-only", b"data: " + json.dumps(rpc(account)).encode() + b"\r\r"),
        ("mixed", b": heartbeat\r\ndata: " + json.dumps(rpc(account)).encode() + b"\r\n\r"),
    ):
        # Deliver single bytes so CRLF pairs can cross read boundaries.
        class ByteResponse(Response):
            def read1(self, size): return self.payload.read(1)
        class ByteOpener(FakeOpener):
            def open(self, request, timeout): return ByteResponse(self.payload)
        with patch.object(m, "_OBSERVER_OPENER", ByteOpener(payload)), patch.object(m, "observer_http", real_observer_http):
            reading = m._juice_fetch(FAKE_KEY)
        check("MCP SSE " + label + " line endings", reading.get("measured") is True)

    client, server = socket.socketpair()
    server.settimeout(1)
    class SocketConnection:
        sock = client
    class SlowHeaderOpener:
        def __init__(self, watchdog): watchdog.register(SocketConnection())
        def open(self, request, timeout):
            response = http.client.HTTPResponse(client)
            response.begin()
            return response
    def slow_headers():
        try:
            for byte in b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n\r\n":
                server.send(bytes([byte]))
                time.sleep(0.02)
        except OSError:
            pass
        finally:
            server.close()
    sender = threading.Thread(target=slow_headers, daemon=True)
    sender.start()
    started = time.monotonic()
    with patch.object(m, "_juice_opener", side_effect=SlowHeaderOpener):
        status, document = real_observer_http("POST", m.JUICE_BASE + "/mcp", body={"id": 1}, timeout=0.15,
                                               opener=m._ORIGINAL_OBSERVER_OPENER)
    elapsed = time.monotonic() - started
    sender.join(timeout=1)
    client.close()
    check("MCP slow headers obey absolute deadline", status is None and document is None
          and elapsed < 0.45 and not sender.is_alive(), str(elapsed))

    class Heartbeats(Response):
        def read1(self, size): return b": heartbeat\n\n"
    class HeartbeatOpener(FakeOpener):
        def open(self, request, timeout): return Heartbeats(b"")
    ticks = iter((0, 0, 1, 2, 3, 4, 12))
    with patch.object(m, "_OBSERVER_OPENER", HeartbeatOpener(b"")), patch.object(m, "observer_http", real_observer_http), \
            patch.object(m.time, "monotonic", side_effect=lambda: next(ticks, 12)):
        failure = m._juice_fetch(FAKE_KEY)
    check("MCP SSE heartbeat stream has a wall deadline", failure.get("error") == "unreachable")

    payload = b": heartbeat\n" * (m.OBSERVE_MAX_BODY // 12 + 2)
    with patch.object(m, "_OBSERVER_OPENER", FakeOpener(payload)), patch.object(m, "observer_http", real_observer_http):
        failure = m._juice_fetch(FAKE_KEY)
    check("MCP SSE stream has a total byte bound", failure.get("error") == "unreachable")

    for label, envelope, expected in (
        ("mismatched id", {**rpc(account), "id": 2}, "unexpected_juice_shape"),
        ("wrong version", {**rpc(account), "jsonrpc": "1.0"}, "unexpected_juice_shape"),
        ("tool error with content", {"jsonrpc": "2.0", "id": 1, "result":
                                      {"isError": True, "structuredContent": account}}, "juice_rpc_error"),
    ):
        with patch.object(m, "_OBSERVER_OPENER", FakeOpener(json.dumps(envelope).encode())), \
                patch.object(m, "observer_http", real_observer_http):
            failure = m._juice_fetch(FAKE_KEY)
        check("MCP " + label + " rejected", failure.get("error") == expected and "private" not in json.dumps(failure))

    mismatch = b"data: " + json.dumps({**rpc(account), "id": 2}).encode() + b"\n\n"
    with patch.object(m, "_OBSERVER_OPENER", FakeOpener(mismatch)), patch.object(m, "observer_http", real_observer_http):
        failure = m._juice_fetch(FAKE_KEY)
    check("MCP SSE mismatched id rejected", failure.get("error") == "unexpected_juice_shape")
    check("MCP bounded counts reject invalid values", all(m._juice_count(x) is None
          for x in (-1, 1000001, True, 1.5, "2")))

    def _generate_self_signed_cert(cert_dir):
        cert_path = os.path.join(cert_dir, "cert.pem")
        key_path = os.path.join(cert_dir, "key.pem")
        try:
            import ipaddress
            from datetime import timedelta
            from cryptography import x509
            from cryptography.hazmat.primitives import hashes, serialization
            from cryptography.hazmat.primitives.asymmetric import rsa
            from cryptography.x509.oid import NameOID
            key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
            subject = issuer = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "127.0.0.1")])
            now = datetime.now(timezone.utc)
            cert = (
                x509.CertificateBuilder()
                .subject_name(subject)
                .issuer_name(issuer)
                .public_key(key.public_key())
                .serial_number(x509.random_serial_number())
                .not_valid_before(now - timedelta(hours=1))
                .not_valid_after(now + timedelta(days=1))
                .add_extension(
                    x509.SubjectAlternativeName([x509.IPAddress(ipaddress.IPv4Address("127.0.0.1"))]),
                    critical=False,
                )
                .sign(key, hashes.SHA256())
            )
            with open(key_path, "wb") as f:
                f.write(key.private_bytes(
                    serialization.Encoding.PEM,
                    serialization.PrivateFormat.TraditionalOpenSSL,
                    serialization.NoEncryption(),
                ))
            with open(cert_path, "wb") as f:
                f.write(cert.public_bytes(serialization.Encoding.PEM))
            return cert_path, key_path
        except ImportError:
            pass
        try:
            subprocess.run(
                [
                    "openssl", "req", "-x509", "-newkey", "rsa:2048",
                    "-keyout", key_path, "-out", cert_path,
                    "-days", "1", "-nodes",
                    "-subj", "/CN=127.0.0.1",
                    "-addext", "subjectAltName=IP:127.0.0.1",
                ],
                check=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=10,
            )
            return cert_path, key_path
        except (FileNotFoundError, subprocess.SubprocessError):
            return None, None

    with tempfile.TemporaryDirectory() as tls_dir:
        cert_path, key_path = _generate_self_signed_cert(tls_dir)
        if not cert_path:
            print("SKIP MCP real TLS opener end-to-end: neither cryptography nor openssl is available")
        else:
            import http.server
            import ssl

            class _TlsMcpHandler(http.server.BaseHTTPRequestHandler):
                def log_message(self, format, *args):
                    pass

                def do_POST(self):
                    length = int(self.headers.get("Content-Length") or 0)
                    req_body = json.loads(self.rfile.read(length).decode())
                    if self.path != "/mcp" or req_body.get("params", {}).get("name") != "get_account":
                        self.send_response(404)
                        self.end_headers()
                        return
                    payload_bytes = json.dumps(rpc(account)).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(payload_bytes)))
                    self.end_headers()
                    self.wfile.write(payload_bytes)

            server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _TlsMcpHandler)
            tls_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            tls_ctx.load_cert_chain(certfile=cert_path, keyfile=key_path)
            server.socket = tls_ctx.wrap_socket(server.socket, server_side=True)
            srv_thread = threading.Thread(target=server.serve_forever, daemon=True)
            srv_thread.start()
            prev_cert_file = os.environ.get("SSL_CERT_FILE")
            os.environ["SSL_CERT_FILE"] = cert_path
            try:
                with patch.object(m, "JUICE_BASE", f"https://127.0.0.1:{server.server_address[1]}"), \
                        patch.object(m, "observer_http", real_observer_http):
                    tls_reading = m._juice_fetch(FAKE_KEY)
            finally:
                if prev_cert_file is None:
                    os.environ.pop("SSL_CERT_FILE", None)
                else:
                    os.environ["SSL_CERT_FILE"] = prev_cert_file
                server.shutdown()
                server.server_close()
                srv_thread.join(timeout=2)
            check(
                "MCP real TLS opener end-to-end parses full get_account reply",
                tls_reading.get("measured") is True
                and tls_reading.get("error") is None
                and tls_reading.get("credits", {}).get("available_usd") == 7.5
                and tls_reading.get("credits", {}).get("balance_usd") == 8.5
                and tls_reading.get("credits", {}).get("held_usd") == 1.0
                and tls_reading.get("credits", {}).get("estimated_per_design_usd") == 0.25
                and tls_reading.get("credits", {}).get("active_jobs") == 2
                and tls_reading.get("credits", {}).get("designs_left") == 30
                and tls_reading.get("credits", {}).get("in_flight_designs") == 2
                and tls_reading.get("credits", {}).get("limits") == {"retention_days": 30, "wait_timeout_max_ms": 60000, "max_active_jobs": 4},
                str(tls_reading),
            )

            slow_srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            slow_srv.bind(("127.0.0.1", 0))
            slow_srv.listen(1)
            slow_port = slow_srv.getsockname()[1]

            def slow_tls_headers():
                tls_sock = None
                conn = None
                try:
                    conn, _ = slow_srv.accept()
                    tls_sock = tls_ctx.wrap_socket(conn, server_side=True)
                    tls_sock.settimeout(1.0)
                    tls_sock.recv(4096)
                    for byte in b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n\r\n":
                        tls_sock.send(bytes([byte]))
                        time.sleep(0.02)
                except (OSError, ssl.SSLError):
                    pass
                finally:
                    for s in (tls_sock, conn, slow_srv):
                        if s is not None:
                            try:
                                s.close()
                            except OSError:
                                pass

            slow_thread = threading.Thread(target=slow_tls_headers, daemon=True)
            slow_thread.start()
            os.environ["SSL_CERT_FILE"] = cert_path
            try:
                started = time.monotonic()
                with patch.object(m, "JUICE_BASE", f"https://127.0.0.1:{slow_port}"):
                    slow_status, slow_doc = real_observer_http(
                        "POST",
                        f"https://127.0.0.1:{slow_port}/mcp",
                        body={"id": 1},
                        timeout=0.15,
                        opener=m._ORIGINAL_OBSERVER_OPENER,
                    )
                slow_elapsed = time.monotonic() - started
            finally:
                if prev_cert_file is None:
                    os.environ.pop("SSL_CERT_FILE", None)
                else:
                    os.environ["SSL_CERT_FILE"] = prev_cert_file
                slow_thread.join(timeout=1)
            check(
                "MCP real TLS opener slow headers obey absolute deadline",
                slow_status is None and slow_doc is None and slow_elapsed < 0.45 and not slow_thread.is_alive(),
                f"status={slow_status} elapsed={slow_elapsed}",
            )

    legacy = os.path.join(d, ".ygg", "jev", "usage-view.json")
    default = os.path.join(d, "auth", "jev", "usage-view.json")
    for path, calls in ((legacy, 11), (default, 22), (FEED, 33)):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            json.dump({"schema": "JEV-USAGE-VIEW/1", "generated_at_utc": iso(time.time()),
                       "totals": {"calls": calls, "successes": calls, "failures": 0}}, f)
    def jev_calls(): return m.observe_jev()[0]["usage"]["counters"]["values"]["calls"]
    check("Jev override wins over default and fallback", jev_calls() == 33)
    os.environ.pop("YGG_JEV_USAGE_VIEW")
    check("Jev auth-store default wins over legacy", jev_calls() == 22)
    os.unlink(default)
    check("Jev falls back when auth-store feed is absent", jev_calls() == 11)
    with open(default, "w") as f: f.write("invalid")
    check("Jev malformed default does not silently fall back", not m.observe_jev()[0]["usage"]["measured"])
    os.environ["YGG_JEV_USAGE_VIEW"] = FEED

    with open(m.__file__, encoding="utf-8") as f:
        source = f.read()
    project_lines = "\n".join(line for line in source.splitlines() if "project" in line.lower())
    juice_source = source[source.index("def _juice_infisical_bin"):source.index("def observe_juice")]
    check("public source has no UUID-shaped project identifier", not re.search(
        r"(?i)\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", project_lines + juice_source))

print(f"\n{len(PASS)} passed, {len(FAIL)} failed")
sys.exit(1 if FAIL else 0)
