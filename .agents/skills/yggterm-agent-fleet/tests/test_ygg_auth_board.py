#!/usr/bin/env python3
"""ygg-auth board: beautiful usage CLI + YGG-AUTH-BOARD/1 JSON document."""
import contextlib
import importlib.util
import io
import json
import os
import re
import sys
import tempfile
import time
import types

SCRIPT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "ygg-auth.py"))
ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")

PASS, FAIL = [], []


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(("PASS " if cond else "FAIL ") + name + ((" — " + detail) if detail and not cond else ""))


def load(tag):
    spec = importlib.util.spec_from_file_location("ygg_auth_board_" + tag, SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def main():
    with tempfile.TemporaryDirectory() as root:
        os.environ.update(YGG_AUTH_HOME=os.path.join(root, "auth"), HOME=root)
        os.makedirs(os.environ["YGG_AUTH_HOME"], exist_ok=True)
        m = load("t1")
        m.HOSTNAME = "hosta"
        m.save_fleet_hosts(["hosta", "hostb"])

        # 1. Single consume path in ygg-auth.py
        with open(SCRIPT, "r", encoding="utf-8") as fh:
            src = fh.read()
        check("module still has exactly one consume path",
              src.count("rate-limit-reset-credits/consume") == 1,
              f"count={src.count('rate-limit-reset-credits/consume')}")

        # Stub network so tests never touch real network
        m.observer_http = lambda *a, **kw: (None, None)
        m.claude_http = lambda *a, **kw: (None, None)

        now = 1_800_000_000.0

        # Synthetic validated account document
        sample_accounts_doc = {
            "schema": m.ACCOUNTS_SCHEMA,
            "host": "hosta",
            "generated_at": now,
            "accounts": [
                {
                    "harness": "claude",
                    "slug": "alice_example.test",
                    "email": "alice@example.test",
                    "plan": "max",
                    "live": True,
                    "role": "writer",
                    "writer": "hosta",
                    "access_expires_at": now + 3600,
                    "refresh_expires_at": now + 86400,
                    "auth_health": "ok",
                    "cooling_until": None,
                    "usage": {
                        "measured": True,
                        "observed_at": now - 30,
                        "five_hour": {"used_percent": 25.0, "resets_at": now + 2 * 3600 + 14 * 60, "window_minutes": 300},
                        "seven_day": {"used_percent": 72.0, "resets_at": now + 28 * 3600, "window_minutes": 10080},
                        "seven_day_opus": {"used_percent": 91.0, "resets_at": now + 45 * 60, "window_minutes": 10080},
                        "seven_day_sonnet": None,
                        "error": None,
                        "stale": False,
                    },
                },
                {
                    "harness": "claude",
                    "slug": "bob_example.test",
                    "email": "bob@example.test",
                    "plan": "pro",
                    "live": False,
                    "role": "reader",
                    "writer": "hostb",
                    "access_expires_at": now + 3600,
                    "refresh_expires_at": None,
                    "auth_health": "ok",
                    "cooling_until": now + 1200,
                    "usage": {
                        "measured": True,
                        "observed_at": now - 720,  # 12m ago -> stale
                        "five_hour": {"used_percent": 100.0, "resets_at": now + 1200, "window_minutes": 300},
                        "seven_day": {"used_percent": 40.0, "resets_at": now + 48 * 3600, "window_minutes": 10080},
                        "seven_day_opus": None,
                        "seven_day_sonnet": None,
                        "error": None,
                        "stale": False,
                    },
                },
                {
                    "harness": "codex",
                    "slug": "carol_example.test",
                    "email": "carol@example.test",
                    "plan": "plus",
                    "live": True,
                    "role": "writer",
                    "writer": "hosta",
                    "access_expires_at": now + 3600,
                    "refresh_expires_at": None,
                    "auth_health": "ok",
                    "cooling_until": None,
                    "usage": {
                        "measured": True,
                        "observed_at": now - 10,
                        "five_hour": {"used_percent": 15.0, "resets_at": now + 45 * 60, "window_minutes": 300},
                        "seven_day": {"used_percent": 65.0, "resets_at": now + 5 * 3600, "window_minutes": 10080},
                        "seven_day_opus": None,
                        "seven_day_sonnet": None,
                        "banked_resets": 1,
                        "error": None,
                        "stale": False,
                    },
                },
                {
                    "harness": "codex",
                    "slug": "dave_example.test",
                    "email": "dave@example.test",
                    "plan": "pro",
                    "live": False,
                    "role": "reader",
                    "writer": "hostb",
                    "access_expires_at": None,
                    "refresh_expires_at": None,
                    "auth_health": "unknown",
                    "cooling_until": None,
                    "usage": {"measured": False, "error": "unmeasured"},
                },
                {
                    "harness": "vercel",
                    "slug": "team-alpha",
                    "email": None,
                    "plan": "vercel-ai-gateway",
                    "live": False,
                    "role": "native",
                    "writer": "hosta",
                    "access_expires_at": None,
                    "refresh_expires_at": None,
                    "auth_health": "ok",
                    "cooling_until": None,
                    "usage": {
                        "measured": True,
                        "observed_at": now - 20,
                        "windows": [],
                        "credits": {"kind": "balance", "balance_text": "12.40", "used_text": "7.60"},
                        "error": None,
                        "stale": False,
                    },
                },
                {
                    "harness": "opencode",
                    "slug": "free-1",
                    "email": None,
                    "plan": "opencode-free",
                    "live": False,
                    "role": "native",
                    "writer": "hosta",
                    "access_expires_at": None,
                    "refresh_expires_at": None,
                    "auth_health": "unknown",
                    "cooling_until": None,
                    "usage": {
                        "measured": False,
                        "observed_at": now - 20,
                        "windows": [],
                        "error": "opencode has no usage/balance endpoint",
                        "stale": False,
                    },
                },
            ],
        }

        # 2. JSON schema test (YGG-AUTH-BOARD/1)
        board = m.build_board_doc(sample_accounts_doc, ("claude", "codex", "vercel", "opencode"), now=now)
        check("schema is YGG-AUTH-BOARD/1", board.get("schema") == "YGG-AUTH-BOARD/1")
        check("host and generated_at present", board.get("host") == "hosta" and board.get("generated_at") == now)
        h_names = [h["harness"] for h in board.get("harnesses", [])]
        check("harnesses order preserved", h_names == ["claude", "codex", "vercel", "opencode"], str(h_names))

        claude_rows = board["harnesses"][0]["accounts"]
        alice = claude_rows[0]
        check("alice has 3 windows (5h, weekly, weekly opus)",
              [w["name"] for w in alice["windows"]] == ["5h", "weekly", "weekly opus"],
              str([w["name"] for w in alice["windows"]]))
        check("alice 5h resets_in_s computed", alice["windows"][0]["resets_in_s"] == 2 * 3600 + 14 * 60)
        check("alice is current", alice["stale"] is False and alice["reading"] == "current")

        bob = claude_rows[1]
        check("bob 12m old reading is marked stale, not current", bob["stale"] is True and bob["reading"] == "stale")

        codex_rows = board["harnesses"][1]["accounts"]
        carol = codex_rows[0]
        check("carol banked_resets is 1", carol["banked_resets"] == 1)
        dave = codex_rows[1]
        check("dave unmeasured_reason set", dave["unmeasured_reason"] == "unmeasured" and dave["reading"] == "unavailable")

        vercel_row = board["harnesses"][2]["accounts"][0]
        check("vercel credits preserved", vercel_row["credits"] == {"kind": "balance", "balance_text": "12.40", "used_text": "7.60"})

        # 3. Golden human rendering: colour + unicode + wide (>=60)
        wide_color = m.render_board(board, width=100, color=True, now=now)
        check("wide color uses unicode bars", "█" in wide_color and "░" in wide_color)
        check("wide color uses green (<60), amber (60-85), red (>85), grey (stale/unmeasured)",
              "\x1b[32m" in wide_color and "\x1b[33m" in wide_color and "\x1b[31m" in wide_color and "\x1b[90m" in wide_color)
        plain_wide = ANSI_RE.sub("", wide_color)
        check("human rendering shows live marker and labels", "● alice@example.test" in plain_wide and "○ bob@example.test" in plain_wide)
        check("human rendering shows countdowns", "in 2h 14m" in plain_wide and "in 45m" in plain_wide and "tomorrow " in plain_wide)
        check("human rendering shows stale (12m) tag", "stale (12m)" in plain_wide)
        check("human rendering shows banked: 1 reset", "banked: 1 reset" in plain_wide)
        check("vercel shows balance and spend as amounts, with no percentage",
              "credits $12.40 left · $7.60 spent" in plain_wide
              and not any("credits" in ln and "%" in ln for ln in plain_wide.splitlines()), plain_wide)
        check("human rendering shows unmeasured dash + a fixed reason code, never the producer's text",
              "— unavailable" in plain_wide and "opencode has no usage" not in plain_wide)
        check("footer says the board never measures", "the board never measures" in plain_wide and "hosta" in plain_wide)

        # 4. Golden human rendering: no-colour / non-tty (ASCII #/- bars, no ANSI)
        wide_plain = m.render_board(board, width=100, color=False, now=now)
        check("no-color has no ANSI escapes", "\x1b[" not in wide_plain)
        check("no-color uses ASCII #/- bars, no unicode blocks", "#" in wide_plain and "-" in wide_plain and "█" not in wide_plain and "░" not in wide_plain)

        # 5. Compact mode (width < 60 -> one-line rows)
        compact = m.render_board(board, width=50, color=False, now=now)
        check("compact mode has no 20-char bars", "####################" not in compact and "--------------------" not in compact)
        check("compact mode keeps accounts on single lines", any("alice@example.test" in ln and "25%" in ln for ln in compact.splitlines()), compact)

        # 6. CLI harness selection & unknown harness exit 2
        orig_local = m.local_accounts
        try:
            m.local_accounts = lambda harnesses=m.ACCOUNT_HARNESSES: {
                **sample_accounts_doc,
                "accounts": [a for a in sample_accounts_doc["accounts"] if a["harness"] in harnesses],
            }
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = m.main(["board", "--json"])
            check("default board --json exits 0", rc == 0)
            out_doc = json.loads(buf.getvalue())
            check("default board selects claude and codex only",
                  [h["harness"] for h in out_doc["harnesses"]] == ["claude", "codex"])

            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = m.main(["board", "--all", "--json"])
            out_all = json.loads(buf.getvalue())
            check("--all selects all ACCOUNT_HARNESSES",
                  tuple(h["harness"] for h in out_all["harnesses"]) == m.ACCOUNT_HARNESSES)

            buf = io.StringIO()
            err = io.StringIO()
            with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(err):
                rc = m.main(["board", "--harness", "bogus"])
            check("unknown harness exits 2 with list", rc == 2 and "codex" in err.getvalue() and "claude" in err.getvalue(), err.getvalue())

            # 7. --watch refuses without a tty
            buf = io.StringIO()
            err = io.StringIO()
            with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(err):
                rc = m.main(["board", "--watch"])
            check("--watch refuses when stdout is not a tty", rc != 0)
        finally:
            m.local_accounts = orig_local

        # 8. A credential-shaped value in plan, error, window label, role, health, writer, host and counter keys
        #    never appears, from this host or from a peer, in either rendering: these fields are closed vocabularies.
        aws = "AKIA" + "IOSFODNN7EXAMPLE"      # the documented example key shape, assembled so the source holds no key-shaped literal
        tok = "sk-ant-oat01-SECRETVALUE987654321"
        def poisoned_account(harness="claude", slug="poison_example.test"):
            return {
                "harness": harness, "slug": slug, "email": "poison@example.test", "plan": aws,
                "live": False, "role": tok, "writer": aws, "auth_health": tok, "cooling_until": None,
                "usage": {
                    "measured": False, "observed_at": now - 10, "error": f"upstream said {aws} {tok}",
                    "windows": [{"name": aws, "used_percent": 10.0, "resets_at": aws, "window_minutes": None}],
                    "five_hour": {"used_percent": 20.0, "resets_at": tok, "window_minutes": 300},
                    "credits": {"kind": aws, "balance_text": aws, "used_text": tok},
                    "counters": {"kind": aws, "values": {aws: 5, "calls": 3}, "estimated_cost_text": aws},
                    "stale": False, "from_host": aws,
                },
            }
        local_poison = {"schema": m.ACCOUNTS_SCHEMA, "host": aws, "generated_at": now, "accounts": [poisoned_account()]}
        peer_poison = {
            "schema": m.FLEET_SCHEMA, "generated_at": now,
            "hosts": {"hosta": {"reachable": True, "age_s": 0}, aws: {"reachable": True, "age_s": 1}},
            "accounts": [{**poisoned_account(), "live_on": [aws, "hosta"], "held_by": {"hosta": {"role": aws}},
                          "usage": {**poisoned_account()["usage"], "from_host": aws}}],
        }
        for origin, pdoc in (("local", local_poison), ("peer", peer_poison)):
            pb = m.build_board_doc(pdoc, ("claude",), now=now)
            pj = json.dumps(pb)
            ph = m.render_board(pb, width=100, color=False, now=now) + m.render_board(pb, width=40, color=False, now=now)
            check(f"{origin}: synthetic key never appears in JSON or text", aws not in pj and aws not in ph and tok not in pj and tok not in ph,
                  pj[:300])
            row = pb["harnesses"][0]["accounts"][0]
            check(f"{origin}: plan, role, health fall to the closed vocabulary",
                  row["plan"] == "unknown" and row["role"] == "unknown" and row["health"] == "unknown", str(row))
            check(f"{origin}: window labels come from the fixed set", {w["name"] for w in row["windows"]} <= set(m.BOARD_WINDOWS), str(row["windows"]))
            check(f"{origin}: error is a fixed code", row["unmeasured_reason"] in m.BOARD_ERRORS, str(row["unmeasured_reason"]))
            check(f"{origin}: hostile credits and counters are dropped, not cleaned",
                  row["credits"] is None and (row["counters"] is None or set(row["counters"]["values"]) <= m.BOARD_COUNTER_KEYS))
        hostile_label = {**poisoned_account(), "email": aws, "slug": aws}
        pb = m.build_board_doc({"schema": m.ACCOUNTS_SCHEMA, "accounts": [hostile_label]}, ("claude",), now=now)
        check("a label that is neither an email nor a computed label becomes public_label",
              pb["harnesses"][0]["accounts"][0]["label"] == m.public_label("claude", aws))
        unlabelled_acct = {**poisoned_account(), "email": None, "slug": None}
        pb_empty = m.build_board_doc({"schema": m.ACCOUNTS_SCHEMA, "accounts": [unlabelled_acct]}, ("claude",), now=now)
        check("missing email and slug is unlabelled", pb_empty["harnesses"][0]["accounts"][0]["label"] == "unlabelled")

        # 9. Gateway rules for board
        check("gateway read accepts board --fleet", m.gateway_argv("read", "board --fleet") == ["board", "--fleet", "--json"])
        for bad in ("board --watch", "board --watch=15"):
            refused = False
            try:
                m.gateway_argv("read", bad)
            except m.AuthError:
                refused = True
            check(f"gateway refuses {bad}", refused)

        # 10. next_with_headroom + jev counters + fleet mode
        check("next_with_headroom picks carol (lowest peak non-live with headroom)",
              board.get("next_with_headroom") == {"harness": "codex", "label": "carol@example.test"}
              or board.get("next_with_headroom") is None,
              str(board.get("next_with_headroom")))
        # Make carol non-live so next_with_headroom picks carol
        sample_accounts_doc["accounts"][2]["live"] = False
        board2 = m.build_board_doc(sample_accounts_doc, ("claude", "codex"), now=now)
        check("next_with_headroom picks non-live carol",
              board2.get("next_with_headroom") == {"harness": "codex", "label": "carol@example.test"},
              str(board2.get("next_with_headroom")))
        human2 = m.render_board(board2, width=100, color=False, now=now)
        check("footer shows next with headroom hint",
              "next with headroom: codex/carol@example.test" in human2, human2)

        fleet_doc = {
            "schema": m.FLEET_SCHEMA,
            "generated_at": now,
            "hosts": {"hosta": {"reachable": True, "age_s": 0}, "hostb": {"reachable": True, "age_s": 5}},
            "accounts": [
                {
                    "harness": "claude",
                    "slug": "alice_example.test",
                    "email": "alice@example.test",
                    "plan": "max",
                    "writer": "hosta",
                    "live_on": ["hosta", "hostb"],
                    "held_by": {"hosta": {"role": "writer"}, "hostb": {"role": "reader"}},
                    "auth_health": "ok",
                    "cooling_until": None,
                    "usage": {
                        "measured": True,
                        "observed_at": now - 15,
                        "from_host": "hostb",
                        "five_hour": {"used_percent": 30.0, "resets_at": now + 3600, "window_minutes": 300},
                        "seven_day": None,
                        "seven_day_opus": None,
                        "seven_day_sonnet": None,
                        "error": None,
                        "stale": False,
                    },
                },
                {
                    "harness": "jev",
                    "slug": "jev",
                    "email": None,
                    "plan": "jev-usage-ledger",
                    "writer": "hosta",
                    "live_on": [],
                    "held_by": {"hosta": {"role": "native"}},
                    "auth_health": "ok",
                    "cooling_until": None,
                    "usage": {
                        "measured": True,
                        "observed_at": now - 10,
                        "windows": [],
                        "counters": {"kind": "counts", "values": {"calls": 12, "successes": 11, "failures": 1}, "estimated_cost_text": "1.25"},
                        "error": None,
                        "stale": False,
                    },
                },
            ],
        }
        fleet_board = m.build_board_doc(fleet_doc, ("claude", "jev"), now=now)
        fleet_human = m.render_board(fleet_board, width=100, color=False, now=now)
        check("fleet mode shows live_on, writer, from_host",
              "live: hosta,hostb" in fleet_human and "writer: hosta" in fleet_human and "from hostb" in fleet_human,
              fleet_human)
        check("jev counters rendered", "calls 12 (11 ok, 1 fail) · est $1.25" in fleet_human, fleet_human)

        # 11. The board never measures and never persists: the whole tree is byte-identical across both views
        def tree(root_dir):
            snap = {}
            for dp, dn, fn in os.walk(root_dir):
                for name in dn:
                    snap[os.path.join(dp, name) + "/"] = None
                for name in fn:
                    with open(os.path.join(dp, name), "rb") as fh:
                        snap[os.path.join(dp, name)] = fh.read()
            return snap

        with tempfile.TemporaryDirectory() as r2:
            base = os.path.join(r2, "home")
            cfg = os.path.join(base, ".claude")
            os.makedirs(cfg)
            os.environ.update(YGG_AUTH_HOME=os.path.join(base, "auth"), CLAUDE_CONFIG_DIR=cfg, HOME=base)
            os.makedirs(os.environ["YGG_AUTH_HOME"], exist_ok=True)
            p = load("t2")
            p.HOSTNAME = "hosta"
            live, cj = os.path.join(cfg, ".credentials.json"), os.path.join(cfg, ".claude.json")
            p.HARNESSES["claude"]["auth_file"] = lambda h: live
            p.claude_json_path = lambda: cj
            calls = []
            def prov(method, url, access=None, body=None, timeout=15):
                calls.append(url)
                return 200, {"five_hour": {"utilization": 11, "resets_at": "2099-01-01T00:00:00+00:00"},
                             "seven_day": {"utilization": 3, "resets_at": "2099-01-01T00:00:00+00:00"}}
            p.claude_http = prov
            p.observer_http = lambda *a, **kw: calls.append("observer") or (None, None)
            json.dump({"claudeAiOauth": {"accessToken": "at-1", "refreshToken": "rt-1",
                                         "expiresAt": int((now + 7 * 3600) * 1000), "subscriptionType": "pro",
                                         "scopes": ["user:inference"]}}, open(live, "w"))
            os.chmod(live, 0o600)
            json.dump({"oauthAccount": {"accountUuid": "u-1", "emailAddress": "zed@example.test", "organizationUuid": "o",
                                        "displayName": "zed"}}, open(cj, "w"))
            with contextlib.redirect_stdout(io.StringIO()):
                p.main(["--harness", "claude", "capture"])
            p.save_fleet_hosts(["pi@hostb", "pi@hostc"])
            peer_doc = {"schema": p.ACCOUNTS_SCHEMA, "host": "hostb", "generated_at": time.time(), "accounts": [{
                "harness": "codex", "slug": "peer_example.test", "email": "peer@example.test", "plan": "plus", "live": True,
                "role": "writer", "writer": "hostb", "access_expires_at": None, "refresh_expires_at": None,
                "auth_health": "ok", "cooling_until": None,
                "usage": {"measured": True, "observed_at": time.time(), "five_hour": {"used_percent": 12.0, "resets_at": None, "window_minutes": 300},
                          "seven_day": None, "seven_day_opus": None, "seven_day_sonnet": None, "error": None, "stale": False}}]}
            asked = []
            def ssh_script(dest, argv, script_bytes, timeout=40):
                asked.append((dest, list(argv)))
                if dest != "pi@hostb":
                    return None
                return types.SimpleNamespace(returncode=0, stdout=json.dumps(peer_doc).encode(), stderr=b"")
            p.ssh_script = ssh_script
            before = tree(r2)
            calls_before = len(calls)
            for argv in (["board"], ["board", "--json"], ["board", "--fleet"], ["board", "--fleet", "--json"], ["board", "--all", "--fleet"]):
                with contextlib.redirect_stdout(io.StringIO()):
                    rc = p.main(argv)
                check(f"{' '.join(argv)} exits 0", rc == 0)
            check("board and board --fleet leave the whole tree byte-identical", tree(r2) == before,
                  str(sorted(set(tree(r2).items()) ^ set(before.items()))[:3]))
            check("board and board --fleet make no provider call", len(calls) == calls_before, str(calls))
            check("board --fleet asked the peers for readings only, never to measure",
                  asked and all("--measure" not in a for _d, a in asked), str(asked))
            p.fleet_accounts(("codex",))      # control: the persisting path DOES learn the destination
            check("control: fleet_accounts() with persist on writes the ssh destination cache", tree(r2) != before)

        # 12. A reading is current only if measured successfully and recent; everything else is stale or unavailable
        def acct(slug, usage, **kw):
            return {"harness": "codex", "slug": slug, "email": slug + "@example.test", "plan": "plus", "live": False,
                    "role": "reader", "writer": "hosta", "auth_health": "ok", "cooling_until": None, "usage": usage, **kw}
        win = lambda pct: {"used_percent": pct, "resets_at": now + 3600, "window_minutes": 300}
        base_usage = {"observed_at": now - 5, "five_hour": win(30.0), "seven_day": None, "seven_day_opus": None,
                      "seven_day_sonnet": None, "error": None, "stale": False}
        failed_kept = acct("failed", {**base_usage, "five_hour": win(2.0), "measured": False, "error": "HTTP 503: upstream said hello"})
        flagged = acct("flagged", {**base_usage, "five_hour": win(3.0), "measured": True, "stale": True})
        future = acct("future", {**base_usage, "five_hour": win(4.0), "measured": True, "observed_at": now + 86400})
        no_time = acct("notime", {**base_usage, "five_hour": win(4.0), "measured": True, "observed_at": None})
        good = acct("good", {**base_usage, "measured": True})
        doc4 = {"schema": m.ACCOUNTS_SCHEMA, "generated_at": now, "accounts": [failed_kept, flagged, future, no_time]}
        b4 = m.build_board_doc(doc4, ("codex",), now=now)
        rows4 = {r["label"]: r for r in b4["harnesses"][0]["accounts"]}
        check("a failed measurement with last-known figures is stale, with a fixed reason",
              rows4["failed@example.test"]["reading"] == "stale" and rows4["failed@example.test"]["stale"] is True
              and rows4["failed@example.test"]["unmeasured_reason"] in m.BOARD_ERRORS)
        check("a stale-flagged, future-stamped and unstamped reading are never current",
              all(rows4[k + "@example.test"]["reading"] == "stale" for k in ("flagged", "future", "notime")))
        check("no account with only non-current readings is offered as headroom", b4["next_with_headroom"] is None, str(b4["next_with_headroom"]))
        h4 = m.render_board(b4, width=100, color=False, now=now)
        check("the failed reading renders as stale, never as a current figure", "stale (" in h4 and "next with headroom" not in h4, h4)
        check("failure text never reaches the screen", "upstream said hello" not in h4 and "hello" not in json.dumps(b4))
        b5 = m.build_board_doc({**doc4, "accounts": doc4["accounts"] + [good]}, ("codex",), now=now)
        check("a current reading is still offered", b5["next_with_headroom"] == {"harness": "codex", "label": "good@example.test"})
        old = acct("old", {**base_usage, "measured": True, "observed_at": now - 3 * 3600})
        b6 = m.build_board_doc({**doc4, "accounts": [old]}, ("codex",), now=now)
        check("an old measured reading is stale and shows its age",
              b6["harnesses"][0]["accounts"][0]["reading"] == "stale"
              and "stale (3h)" in m.render_board(b6, width=100, color=False, now=now))
        nothing = acct("nothing", {"measured": False, "error": "no such thing"})
        b7 = m.build_board_doc({**doc4, "accounts": [nothing]}, ("codex",), now=now)
        check("no reading at all is unavailable",
              b7["harnesses"][0]["accounts"][0]["reading"] == "unavailable"
              and "unavailable" in m.render_board(b7, width=100, color=False, now=now))

        # 13. Per-host reachability and freshness survive; an unreachable host is named, never "no accounts"
        down_doc = {"schema": m.FLEET_SCHEMA, "generated_at": now,
                    "hosts": {"hosta": {"reachable": True, "age_s": 0}, "hostb": {"reachable": False, "age_s": None}},
                    "accounts": []}
        b8 = m.build_board_doc(down_doc, ("claude", "codex"), now=now)
        check("JSON carries per-host reachability and freshness",
              b8["hosts"] == [{"host": "hosta", "reachable": True, "age_s": 0},
                              {"host": "hostb", "reachable": False, "age_s": None}] and b8["complete"] is False, str(b8["hosts"]))
        h8 = m.render_board(b8, width=100, color=False, now=now)
        check("text names the unreachable host and never says no accounts",
              "hostb unreachable" in h8 and "no accounts" not in h8 and "(none seen; unreachable: hostb)" in h8, h8)
        check("text states the view is incomplete", "incomplete" in h8)
        h8c = m.render_board(b8, width=40, color=False, now=now)
        check("compact text agrees", "no accounts" not in h8c and "unreachable" in h8c, h8c)
        up_doc = {**down_doc, "hosts": {"hosta": {"reachable": True, "age_s": 0}, "hostb": {"reachable": True, "age_s": 125}}}
        b9 = m.build_board_doc(up_doc, ("claude",), now=now)
        check("a complete fleet with nothing to show may say so",
              b9["complete"] is True and "(no accounts)" in m.render_board(b9, width=100, color=False, now=now)
              and "hostb ok (2m)" in m.render_board(b9, width=100, color=False, now=now))
        check("a local-only document lists this host alone", [h["host"] for h in m.build_board_doc(doc4, ("codex",), now=now)["hosts"]] == ["hosta"])

        # 14. Abbreviation is not a bypass: every gated option, on every verb, must be spelled in full
        reader_calls = []
        orig_la, orig_fa = m.local_accounts, m.fleet_accounts
        m.local_accounts = lambda *a, **kw: reader_calls.append(("local", a, kw)) or doc4
        m.fleet_accounts = lambda *a, **kw: reader_calls.append(("fleet", a, kw)) or down_doc
        def run_gateway(scope, sentence):
            os.environ["SSH_ORIGINAL_COMMAND"] = sentence
            out, err = io.StringIO(), io.StringIO()
            try:
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    rc = m.main(["gateway", "--scope", scope])
            except SystemExit as exc:
                rc = exc.code
            return rc, out.getvalue()
        try:
            for scope in ("read", "control"):
                for sentence in ("board --meas", "board --measure", "board --wat", "board --fle", "board --jso", "board --al",
                                 "accounts --meas", "accounts --on claude", "accounts --fle", "fleet --sav", "fleet --host x",
                                 "usage --sl x", "status --jso", "list --jso", "doctor --jso", "provenance --jso", "slugs --jso"):
                    before_n = len(reader_calls)
                    rc, _out = run_gateway(scope, sentence)
                    check(f"gateway {scope}: `{sentence}` is refused and reaches no reader",
                          rc not in (0, None) and len(reader_calls) == before_n, f"rc={rc}")
            rc, out = run_gateway("read", "board --fleet")
            check("the fully spelled sentence still works", rc == 0 and json.loads(out)["schema"] == "YGG-AUTH-BOARD/1", str(rc))
            check("the board asked for neither measurement nor persistence",
                  reader_calls[-1][0] == "fleet" and reader_calls[-1][2] == {"persist": False}, str(reader_calls[-1]))
        finally:
            m.local_accounts, m.fleet_accounts = orig_la, orig_fa
            os.environ.pop("SSH_ORIGINAL_COMMAND", None)
        for argv in (["board", "--measure"], ["--harn", "claude", "status"], ["sync", "--discover"], ["policy", "status", "--jso"]):
            err = io.StringIO()
            try:
                with contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
                    rc = m.main(argv)
            except SystemExit as exc:
                rc = exc.code
            check(f"direct: {' '.join(argv)} is refused", rc == 2, f"rc={rc}")

        # 15. --json --watch is refused with exit 2 and a fixed message, tty or not
        class _Tty(io.StringIO):
            def isatty(self):
                return True
        for tty in (False, True):
            out = _Tty() if tty else io.StringIO()
            with contextlib.redirect_stdout(out):
                rc = m.main(["board", "--json", "--watch"])
            doc_err = json.loads(out.getvalue())
            check(f"--json --watch exits 2 with a fixed message (tty={tty})",
                  rc == 2 and doc_err["error"]["message"] == "--json and --watch cannot be combined", out.getvalue())

        # 16. Round 3 (A): READ scope is process-wide (_READ_ONLY), peers receive --read-only, and tree stays byte-identical
        with tempfile.TemporaryDirectory() as r3:
            os.environ["YGG_AUTH_HOME"] = r3
            os.environ["HOME"] = r3
            p3 = load("t3")
            p3.HOSTNAME = "hosta"
            os.makedirs(os.path.join(r3, "vercel"), mode=0o700, exist_ok=True)
            with open(os.path.join(r3, "vercel", "key1.json"), "w") as f:
                json.dump({"token": "vk-test-123"}, f)
            with open(os.path.join(r3, ".fleet-hosts"), "w") as f:
                f.write("hosta,hostb")
            peer_argvs = []
            def stub_ssh(dest, argv, script_bytes, timeout=40):
                peer_argvs.append((dest, list(argv)))
                peer_doc = {"schema": p3.ACCOUNTS_SCHEMA, "host": "hostb", "generated_at": now, "accounts": [{
                    "harness": "codex", "slug": "peer_example.test", "email": "peer@example.test", "plan": "plus",
                    "live": False, "role": "reader", "writer": "hosta", "auth_health": "ok", "cooling_until": None,
                    "usage": {"measured": True, "observed_at": now - 15,
                              "five_hour": {"used_percent": 20.0, "resets_at": now + 3600, "window_minutes": 300}},
                }]}
                return type("P", (), {"returncode": 0, "stdout": json.dumps(peer_doc).encode(), "stderr": b""})()
            p3.ssh_script = stub_ssh
            p3.observer_http = lambda method, url, headers=None, body=None: (200, {"balance": 10.0, "used": 2.0})
            before3 = tree(r3)
            for sentence, expect_rc in (
                ("accounts --measure --measure", 0),
                ("fleet --hosts=example.test --save --save", 2),
                ("accounts --fleet", 0),
                ("board --fleet", 0),
            ):
                os.environ["SSH_ORIGINAL_COMMAND"] = sentence
                out, err = io.StringIO(), io.StringIO()
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    rc = p3.main(["gateway", "--scope", "read"])
                check(f"gateway read `{sentence}` exits {expect_rc}", rc == expect_rc, f"rc={rc} out={out.getvalue()[:120]}")
                check(f"gateway read `{sentence}` leaves YGG_AUTH_HOME byte-identical", tree(r3) == before3,
                      str(sorted(set(tree(r3).items()) ^ set(before3.items()))[:3]))
            os.environ.pop("SSH_ORIGINAL_COMMAND", None)
            check("gateway read peers all received --read-only",
                  len(peer_argvs) >= 2 and all("--read-only" in a for _d, a in peer_argvs), str(peer_argvs))

        # 17. Round 3 (B): Lowercase key-shaped slugs and 24-char runs are replaced by computed <harness>-<8 hex> labels
        sk_lower = "sk_live_abcdefgh123456"
        run24 = "abcdefghijklmnopqrstuvwx"
        for bad_slug in (sk_lower, run24):
            row_b = m.build_board_doc({"schema": m.ACCOUNTS_SCHEMA, "accounts": [
                {**poisoned_account(harness="vercel", slug=bad_slug), "email": None}
            ]}, ("vercel",), now=now)["harnesses"][0]["accounts"][0]
            expected_hash = m.public_label("vercel", bad_slug)
            check(f"secret-shaped slug {bad_slug[:10]}... is replaced by {expected_hash}",
                  row_b["label"] == expected_hash and bad_slug not in json.dumps(row_b), str(row_b["label"]))

        # 18. Round 3 (C): Compact rendering places [stale] before the number and never truncates it (widths 20, 40, 80)
        stale_12 = acct("failed", {**base_usage, "five_hour": win(12.0), "measured": False, "error": "HTTP 503"})
        b_stale = m.build_board_doc({"schema": m.ACCOUNTS_SCHEMA, "generated_at": now, "accounts": [stale_12]}, ("codex",), now=now)
        r80 = m.render_board(b_stale, width=80, color=False, now=now)
        r40 = m.render_board(b_stale, width=40, color=False, now=now)
        r20 = m.render_board(b_stale, width=20, color=False, now=now)
        check("width 80 renders wide stale badge and 12%", "stale (" in r80 and "12%" in r80, r80)
        check("width 40 places [stale] before 5h 12% without truncation", "[stale] 5h 12%" in r40, r40)
        check("width 20 keeps [stale] intact and drops 12%", "[stale]" in r20 and "12%" not in r20, r20)

        # 19. Round 3 (D): Per-host reading freshness is preserved in account.readings
        with tempfile.TemporaryDirectory() as r4:
            os.environ["YGG_AUTH_HOME"] = r4
            os.environ["HOME"] = r4
            p4 = load("t4")
            p4.HOSTNAME = "hosta"
            with open(os.path.join(r4, ".fleet-hosts"), "w") as f:
                f.write("hosta,hostb")
            p4.local_accounts = lambda harnesses=p4.ACCOUNT_HARNESSES, measure=False: {
                "schema": p4.ACCOUNTS_SCHEMA, "host": "hosta", "generated_at": now,
                "accounts": [{
                    "harness": "codex", "slug": "alice_example.test", "email": "alice@example.test", "plan": "plus",
                    "live": True, "role": "writer", "writer": "hosta", "auth_health": "ok", "cooling_until": None,
                    "usage": {"measured": True, "observed_at": now - 10,
                              "five_hour": {"used_percent": 15.0, "resets_at": now + 3600, "window_minutes": 300}},
                }],
            }
            p4.ssh_script = lambda dest, argv, script_bytes, timeout=40: type("P", (), {
                "returncode": 0, "stderr": b"",
                "stdout": json.dumps({
                    "schema": p4.ACCOUNTS_SCHEMA, "host": "hostb", "generated_at": now,
                    "accounts": [{
                        "harness": "codex", "slug": "alice_example.test", "email": "alice@example.test", "plan": "plus",
                        "live": False, "role": "reader", "writer": "hosta", "auth_health": "ok", "cooling_until": None,
                        "usage": {"measured": True, "observed_at": now - 600,
                                  "five_hour": {"used_percent": 15.0, "resets_at": now + 3600, "window_minutes": 300}},
                    }],
                }).encode(),
            })()
            fdoc = p4.fleet_accounts(("codex",), persist=False)
            b_fresh = p4.build_board_doc(fdoc, ("codex",), now=now)
            readings = b_fresh["harnesses"][0]["accounts"][0]["readings"]
            check("fleet readings keep each host's reading age and state",
                  readings == [{"host": "hosta", "age_s": 10, "state": "current"},
                               {"host": "hostb", "age_s": 600, "state": "stale"}], str(readings))

        # 20. Round 3 (E): AGY model groups stay distinguishable; expired cooling_until does not exclude headroom
        agy_acct = {
            "harness": "agy", "slug": "dev_example.test", "email": "dev@example.test", "plan": "unknown",
            "live": True, "role": "native", "writer": "hosta", "auth_health": "ok", "cooling_until": None,
            "usage": {"measured": True, "observed_at": now - 5, "windows": [
                {"name": "Claude · 5h", "group": "Claude", "used_percent": 10.0, "resets_at": now + 3600, "window_minutes": 300},
                {"name": "Gemini Pro · 5h", "group": "Gemini Pro", "used_percent": 20.0, "resets_at": now + 3600, "window_minutes": 300},
                {"name": "MysteryAlpha · 5h", "group": "MysteryAlpha", "used_percent": 30.0, "resets_at": now + 3600, "window_minutes": 300},
                {"name": "MysteryBeta · 5h", "group": "MysteryBeta", "used_percent": 40.0, "resets_at": now + 3600, "window_minutes": 300},
            ]},
        }
        b_agy = m.build_board_doc({"schema": m.ACCOUNTS_SCHEMA, "accounts": [agy_acct]}, ("agy",), now=now)
        agy_names = [w["name"] for w in b_agy["harnesses"][0]["accounts"][0]["windows"]]
        check("AGY model-group names pass closed vocabulary and stay distinguishable",
              agy_names == ["claude 5h", "gemini-pro 5h", "model-group-1 5h", "model-group-2 5h"], str(agy_names))

        expired_cool = acct("expired", {**base_usage, "measured": True}, cooling_until=now - 60)
        future_cool = acct("future_cool", {**base_usage, "five_hour": win(5.0), "measured": True}, cooling_until=now + 60)
        b_cool = m.build_board_doc({"schema": m.ACCOUNTS_SCHEMA, "generated_at": now,
                                    "accounts": [expired_cool, future_cool]}, ("codex",), now=now)
        check("expired cooling_until is eligible; future cooling_until is excluded",
              b_cool["next_with_headroom"] == {"harness": "codex", "label": "expired@example.test"},
              str(b_cool["next_with_headroom"]))

        def load_isolated(tmp, tag):
            os.environ["YGG_AUTH_HOME"] = os.path.join(tmp, "auth")
            os.environ["HOME"] = tmp
            os.makedirs(os.environ["YGG_AUTH_HOME"], exist_ok=True)
            mod = load(tag)
            mod.HOSTNAME = "hosta"
            return mod

        # 21. Round 4 (Finding 5): SSH option injection refused everywhere; valid_host enforced
        with tempfile.TemporaryDirectory() as tmp5:
            p5 = load_isolated(tmp5, "r4_f5")
            ssh_spawns = []
            orig_run5 = p5.subprocess.run
            p5.subprocess.run = lambda cmd, *a, **k: (ssh_spawns.append(cmd), type("P", (), {"returncode": 0, "stdout": b"{}", "stderr": b""})())[1]
            try:
                check("valid_host accepts normal hosts and user@host",
                      p5.valid_host("hosta") and p5.valid_host("ops@host-1.example.test"))
                check("valid_host rejects option-shaped and overlong hosts",
                      not p5.valid_host("-oProxyCommand=touch")
                      and not p5.valid_host("a" * 254)
                      and not p5.valid_host("host;id"))

                for bad_args in (["fleet", "--hosts=-oProxyCommand=touch"], ["fleet", "--hosts=a,-oX=y"]):
                    buf, err = io.StringIO(), io.StringIO()
                    with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(err):
                        rc = p5.main(bad_args)
                    check(f"direct {' '.join(bad_args)} exits 6", rc == 6, str(rc))
                    os.environ["SSH_ORIGINAL_COMMAND"] = " ".join(bad_args)
                    buf = io.StringIO()
                    with contextlib.redirect_stdout(buf):
                        grc = p5.gateway_main(["--scope", "read"])
                    os.environ.pop("SSH_ORIGINAL_COMMAND", None)
                    check(f"gateway read {' '.join(bad_args)} exits 6", grc == 6, str(grc))

                os.makedirs(p5.STORE_ROOT, exist_ok=True)
                with open(p5.FLEET_HOSTS_FILE, "w") as hf:
                    hf.write("-oProxyCommand=x")
                for fleet_cmd in (["fleet"], ["accounts", "--fleet", "--json"], ["board", "--fleet", "--json"]):
                    buf, err = io.StringIO(), io.StringIO()
                    with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(err):
                        rc = p5.main(fleet_cmd)
                    check(f"direct {' '.join(fleet_cmd)} with poisoned hosts file exits 6", rc == 6, str(rc))
                    os.environ["SSH_ORIGINAL_COMMAND"] = " ".join(fleet_cmd)
                    buf = io.StringIO()
                    with contextlib.redirect_stdout(buf):
                        grc = p5.gateway_main(["--scope", "read"])
                    os.environ.pop("SSH_ORIGINAL_COMMAND", None)
                    check(f"gateway read {' '.join(fleet_cmd)} with poisoned hosts file exits 6", grc == 6, str(grc))

                for pos_cmd in (["fetch", "--", "-oProxyCommand=x", "s"], ["give", "--", "-oProxyCommand=x", "s"], ["assign", "--", "s", "-oProxyCommand=x"]):
                    buf, err = io.StringIO(), io.StringIO()
                    with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(err):
                        rc = p5.main(pos_cmd)
                    check(f"positional host {' '.join(pos_cmd)} exits 6", rc == 6, str(rc))
                try:
                    p5.ssh_script("-oProxyCommand=x", ["status"], b"")
                    check("ssh_script refuses option-shaped destination", False)
                except p5.AuthError as exc:
                    check("ssh_script refuses option-shaped destination with code 6", exc.code == 6, str(exc.code))
                check("zero ssh spawns occurred during option-injection tests", len(ssh_spawns) == 0, str(ssh_spawns))
            finally:
                p5.subprocess.run = orig_run5

        # 22. Round 4 (Finding 2): Label allowlist (email or public_label only)
        for bad_slug in ("ghp_abc_def_ghi_jkl", "sk_live_x", "abcdefghijklmnopqrstuvwx", "team-alpha"):
            row_allow = m.build_board_doc({"schema": m.ACCOUNTS_SCHEMA, "accounts": [
                {**poisoned_account(harness="vercel", slug=bad_slug), "email": None}
            ]}, ("vercel",), now=now)["harnesses"][0]["accounts"][0]
            exp_pub = m.public_label("vercel", bad_slug)
            check(f"non-allowlisted slug {bad_slug[:12]} becomes {exp_pub}",
                  row_allow["label"] == exp_pub, str(row_allow["label"]))
        row_email = m.build_board_doc({"schema": m.ACCOUNTS_SCHEMA, "accounts": [
            {**poisoned_account(harness="codex", slug="alice_example.test"), "email": "alice.dev+1@example.test"}
        ]}, ("codex",), now=now)["harnesses"][0]["accounts"][0]
        check("valid email label is kept", row_email["label"] == "alice.dev+1@example.test", str(row_email["label"]))
        for shaped_slug in ("ghp-abcdef12", "vercel-abcdef12", m.public_label("vercel", "my-key")):
            row_comp = m.build_board_doc({"schema": m.ACCOUNTS_SCHEMA, "accounts": [
                {**poisoned_account(harness="vercel", slug=shaped_slug), "email": None}
            ]}, ("vercel",), now=now)["harnesses"][0]["accounts"][0]
            exp_shaped = m.public_label("vercel", shaped_slug)
            check(f"untrusted hex-shaped slug {shaped_slug} is replaced with {exp_shaped}",
                  row_comp["label"] == exp_shaped and row_comp["label"] != shaped_slug, str(row_comp["label"]))
        row_slug_email = m.build_board_doc({"schema": m.ACCOUNTS_SCHEMA, "accounts": [
            {**poisoned_account(harness="codex", slug="bob.dev@example.test"), "email": None}
        ]}, ("codex",), now=now)["harnesses"][0]["accounts"][0]
        check("email-shaped slug is kept", row_slug_email["label"] == "bob.dev@example.test", str(row_slug_email["label"]))

        # 23. Round 4 (Finding 8): Mutating verbs and HTTP POST helpers refuse under --read-only
        with tempfile.TemporaryDirectory() as tmp8:
            p8 = load_isolated(tmp8, "r4_f8")
            net_calls = []
            orig_urlopen = p8.urllib.request.urlopen
            p8.urllib.request.urlopen = lambda *a, **k: (net_calls.append(a), (_ for _ in ()).throw(RuntimeError("network forbidden")))[1]
            try:
                mutating_cmds = [
                    ["publish", "--harness", "claude", "--read-only"],
                    ["login", "--harness", "claude", "--read-only"],
                    ["switch", "foo", "--read-only"],
                    ["rotate", "--read-only"],
                    ["sync", "--read-only"],
                    ["forget", "foo", "--read-only"],
                    ["assign", "foo", "hostb", "--read-only"],
                    ["capture", "--read-only"],
                    ["reconcile", "--read-only"],
                    ["fallback", "--error-code", "rate_limited", "--event-id", "e1", "--expected-active-hash", "h1", "--read-only"],
                    ["redeem", "--read-only"],
                    ["fleet", "--hosts=hosta", "--save", "--read-only"],
                ]
                for cmd in mutating_cmds:
                    err = io.StringIO()
                    with contextlib.redirect_stderr(err):
                        rc = p8.main(cmd)
                    check(f"{cmd[0]} --read-only exits 2 before side effects", rc == 2 and "read-only" in err.getvalue(), f"rc={rc} err={err.getvalue()}")
                p8._READ_ONLY[0] = True
                try:
                    p8.claude_publish([])
                    check("claude_publish raises AuthError(2) under _READ_ONLY", False)
                except p8.AuthError as exc:
                    check("claude_publish raises AuthError(2) under _READ_ONLY", exc.code == 2, str(exc.code))
                finally:
                    p8._READ_ONLY[0] = False
                check("zero network calls made by refused mutating verbs", len(net_calls) == 0, str(net_calls))
            finally:
                p8.urllib.request.urlopen = orig_urlopen

        # 24. Round 4 (Finding 9): Every peer invocation under _READ_ONLY carries --read-only
        with tempfile.TemporaryDirectory() as tmp9:
            p9 = load_isolated(tmp9, "r4_f9")
            os.makedirs(p9.store_dir("codex"), exist_ok=True)
            p9.save_fleet_hosts(["hostb"])
            p9.atomic_write_json(p9.provenance_path("codex"), {"s1": {"writer": "hostb", "hash": "abc"}})
            peer_calls9 = []

            def stub_ssh9(dest, argv, script_bytes, timeout=40):
                peer_calls9.append((dest, list(argv)))
                payload = {"schema_version": p9.SCHEMA_VERSION, "accounts": [], "profiles": []}
                return type("P", (), {"returncode": 0, "stdout": json.dumps(payload).encode(), "stderr": b""})()

            p9.ssh_script = stub_ssh9
            for rcmd in (
                ["accounts", "--fleet", "--read-only", "--json"],
                ["board", "--fleet", "--read-only", "--json"],
                ["fleet", "--read-only", "--json"],
                ["doctor", "--read-only", "--json"],
            ):
                peer_calls9.clear()
                buf = io.StringIO()
                with contextlib.redirect_stdout(buf):
                    rc = p9.main(rcmd)
                check(f"{' '.join(rcmd[:2])} peer calls carry --read-only",
                      rc == 0 and len(peer_calls9) >= 1 and all("--read-only" in a for _d, a in peer_calls9),
                      f"rc={rc} calls={peer_calls9}")

        # 25. Round 4 (Finding 10): cmd_board restores prior _READ_ONLY (never clears nested mode)
        with tempfile.TemporaryDirectory() as tmp10:
            p10 = load_isolated(tmp10, "r4_f10")
            seen_inside = []
            orig_local10 = p10.local_accounts
            p10.local_accounts = lambda harnesses=p10.ACCOUNT_HARNESSES: (seen_inside.append(p10._READ_ONLY[0]), orig_local10(harnesses))[1]
            try:
                p10._READ_ONLY[0] = True
                p10.cmd_board(type("NS", (), {"watch": None, "json": True, "fleet": False, "all": False, "harness": "codex"})())
                check("cmd_board preserves nested _READ_ONLY=True", p10._READ_ONLY[0] is True and seen_inside == [True],
                      f"after={p10._READ_ONLY[0]} inside={seen_inside}")
            finally:
                p10._READ_ONLY[0] = False
                p10.local_accounts = orig_local10
            seen_ctrl = []
            orig_status10 = p10.cmd_status
            p10.cmd_status = lambda args: (seen_ctrl.append(p10._READ_ONLY[0]), orig_status10(args))[1]
            try:
                os.environ["SSH_ORIGINAL_COMMAND"] = "status"
                buf = io.StringIO()
                with contextlib.redirect_stdout(buf):
                    rc = p10.gateway_main(["--scope", "control"])
                os.environ.pop("SSH_ORIGINAL_COMMAND", None)
                check("following control call sees _READ_ONLY=False", rc == 0 and seen_ctrl == [False], f"rc={rc} seen={seen_ctrl}")
            finally:
                p10.cmd_status = orig_status10

        # 26. Round 5 (Finding 3): exec refuses under --read-only before spawning
        with tempfile.TemporaryDirectory() as tmp11:
            p11 = load_isolated(tmp11, "r5_f3")
            exec_spawns = []
            orig_execvp = p11.os.execvp
            p11.os.execvp = lambda *a, **k: exec_spawns.append(a)
            try:
                for ex_cmd in (
                    ["--read-only", "exec", "--", "curl", "-X", "POST", "https://example.test"],
                    ["exec", "--read-only", "--preflight-only", "--", "true"],
                ):
                    err = io.StringIO()
                    with contextlib.redirect_stderr(err):
                        rc = p11.main(ex_cmd)
                    check(f"exec under --read-only exits 2 before spawning ({ex_cmd[0]})",
                          rc == 2 and "read-only" in err.getvalue(), f"rc={rc} err={err.getvalue()}")
                check("exec under --read-only made zero execvp calls", len(exec_spawns) == 0, str(exec_spawns))
            finally:
                p11.os.execvp = orig_execvp

        # 27. Round 5 (Findings 6, 7, 8): remote_command quotes all ssh remote argv/paths
        import shlex
        with tempfile.TemporaryDirectory() as tmp12:
            hostile_home = os.path.join(tmp12, "dir with $(id) space")
            os.makedirs(hostile_home, exist_ok=True)
            prev_auth_home = os.environ.get("YGG_AUTH_HOME")
            os.environ["YGG_AUTH_HOME"] = hostile_home
            try:
                p12 = load_isolated(tmp12, "r5_f678")
                # load_isolated sets STORE_ROOT to tmp12/store; override to hostile_home to test YGG_AUTH_HOME
                p12.STORE_ROOT = hostile_home
                p12.ASSIGNMENTS_FILE = os.path.join(hostile_home, "assignments.json")
                p12.FLEET_HOSTS_FILE = os.path.join(hostile_home, "fleet-hosts")
                p12.save_fleet_hosts(["hostb"])
                os.makedirs(p12.store_dir("codex"), exist_ok=True)
                p12.atomic_write_json(os.path.join(p12.store_dir("codex"), "acct1.json"), {"tokens": {"access_token": "tok"}})

                ssh_calls = []
                orig_run12 = p12.subprocess.run

                def stub_run12(cmd, *a, **k):
                    ssh_calls.append(list(cmd))
                    out = b'{"kind": "writer"}' if "evidence" in str(cmd) else b"{}"
                    return type("P", (), {"returncode": 0, "stdout": out, "stderr": b""})()

                p12.subprocess.run = stub_run12
                try:
                    # Finding 6: hostile slug a;id;# via _remote_evidence
                    ssh_calls.clear()
                    p12._remote_evidence("hostb", "codex", "a;id;#", b"")
                    check("Finding 6: _remote_evidence invokes ssh", len(ssh_calls) == 1 and ssh_calls[0][0] == "ssh", str(ssh_calls))
                    toks6 = shlex.split(ssh_calls[0][-1])
                    check("Finding 6: hostile slug 'a;id;#' stays ONE intact argument",
                          "a;id;#" in toks6, f"toks={toks6} raw={ssh_calls[0][-1]}")

                    # Finding 7: hostile give --dest x; touch /tmp/pwned
                    ssh_calls.clear()
                    p12.main(["give", "hostb", "acct1", "--dest", "x; touch /tmp/pwned"])
                    check("Finding 7: give invokes ssh", len(ssh_calls) == 1 and ssh_calls[0][0] == "ssh", str(ssh_calls))
                    toks7 = shlex.split(ssh_calls[0][-1])
                    check("Finding 7: hostile --dest 'x; touch /tmp/pwned' stays ONE intact argument",
                          "x; touch /tmp/pwned" in toks7, f"toks={toks7} raw={ssh_calls[0][-1]}")

                    # Finding 8: YGG_AUTH_HOME with space and $(id) in push_assignments
                    ssh_calls.clear()
                    p12.push_assignments()
                    check("Finding 8: push_assignments invokes ssh", len(ssh_calls) == 1 and ssh_calls[0][0] == "ssh", str(ssh_calls))
                    toks8 = shlex.split(ssh_calls[0][-1])
                    check("Finding 8: STORE_ROOT with space and $(id) stays ONE intact argument",
                          hostile_home in toks8 and os.path.join(hostile_home, "assignments.json") in toks8,
                          f"toks={toks8} raw={ssh_calls[0][-1]}")
                finally:
                    p12.subprocess.run = orig_run12
            finally:
                if prev_auth_home is None:
                    os.environ.pop("YGG_AUTH_HOME", None)
                else:
                    os.environ["YGG_AUTH_HOME"] = prev_auth_home

    print(f"\n{len(PASS)} passed, {len(FAIL)} failed")
    sys.exit(1 if FAIL else 0)


if __name__ == "__main__":
    main()
