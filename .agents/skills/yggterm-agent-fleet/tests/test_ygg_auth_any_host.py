#!/usr/bin/env python3
"""Any host may switch to any account: a home assignment is advisory, and the default policy filters nothing by home."""
import importlib.util, os, sys, tempfile, json

PASS, FAIL = [], []
def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name); print(("PASS " if cond else "FAIL ") + name + (" - " + detail if detail and not cond else ""))

HERE = os.path.dirname(os.path.abspath(__file__))
with tempfile.TemporaryDirectory() as d:
    os.environ.update(YGG_AUTH_HOME=os.path.join(d, "auth"), HOME=d, CLAUDE_CONFIG_DIR=os.path.join(d, "claude"), CODEX_HOME=os.path.join(d, "codex"))
    spec = importlib.util.spec_from_file_location("ya", os.path.join(HERE, "..", "ygg-auth.py"))
    m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
    os.makedirs(os.path.join(m.STORE_ROOT, "claude"))
    json.dump({"acct-b": {"host": "some-other-host", "since": "x", "by": "x/x"}}, open(m.ASSIGNMENTS_FILE, "w"))
    check("a home is recorded for another host", m.assignment_of("acct-b") == "some-other-host")
    class A: harness = "claude"; slug = "acct-b"; force = False; json = True
    try:
        m.cmd_switch(A())
        msg = ""
    except m.AuthError as e:
        msg = str(e)
    except Exception as e:
        msg = type(e).__name__
    check("switch is never refused for a home assignment (it may fail for other reasons, not that one)", "deterministic home" not in msg and "home" not in msg.split("-")[0], msg)
    # lineage: a full (non-reader) copy for an account whose writer is another host is refused; a reader copy and a home-here writer are not
    rec = {"tokens": {"access_token": "AT-x", "refresh_token": "RT-x", "account_id": "id-x"}}
    sp = os.path.join(m.STORE_ROOT, "claude", "acct-b.json"); json.dump(rec, open(sp, "w"))
    m.get_writer = lambda h, s: "some-other-host"
    m._store_is_reader = lambda h, s: False
    try: m.cmd_switch(A()); m2 = ""
    except m.AuthError as e: m2 = str(e)
    except Exception as e: m2 = type(e).__name__
    check("a second full grant for another host's lineage is still refused", "single-writer" in m2, m2)
    m._store_is_reader = lambda h, s: True
    try: m.cmd_switch(A()); m3 = ""
    except m.AuthError as e: m3 = str(e)
    except Exception as e: m3 = type(e).__name__
    check("a reader copy is never refused for lineage", "single-writer" not in m3, m3)
    m._store_is_reader = lambda h, s: False; m.get_writer = lambda h, s: m.HOSTNAME
    try: m.cmd_switch(A()); m4 = ""
    except m.AuthError as e: m4 = str(e)
    except Exception as e: m4 = type(e).__name__
    check("the writer host is never refused, whatever the home table says", "single-writer" not in m4 and "home" not in m4, m4)
    check("the legacy default policy filters nothing by home", m.rotation_policy("claude")["mode"] == "any")
    json.dump({"version": 1, "mode": "assignment", "host": m.HOSTNAME, "profiles": ["acct-b"], "source_authority": "owner", "automatic_fallback": False},
              open(os.path.join(m.STORE_ROOT, "claude", ".policy.json"), "w"))
    check("an owner may still opt in to the assignment mode", m.rotation_policy("claude")["mode"] == "assignment")
print(f"\n{len(PASS)} passed, {len(FAIL)} failed"); sys.exit(1 if FAIL else 0)
