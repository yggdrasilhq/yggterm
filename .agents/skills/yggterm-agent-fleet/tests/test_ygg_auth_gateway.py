#!/usr/bin/env python3
"""ygg-auth gateway: a remote key runs allowlisted sentences, and nothing else."""
import importlib.util, io, contextlib, os, sys, tempfile, json

spec = importlib.util.spec_from_file_location("ya", os.path.join(os.path.dirname(__file__), "..", "ygg-auth.py"))
m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
PASS, FAIL = [], []
def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name); print(("PASS " if cond else "FAIL ") + name + (" — " + detail if detail and not cond else ""))
def refused(scope, s):
    try: m.gateway_argv(scope, s); return False
    except m.AuthError: return True

check("read scope accepts accounts and forces --json", m.gateway_argv("read", "accounts --fleet") == ["accounts", "--fleet", "--json"])
check("a leading tool name is ignored", m.gateway_argv("read", "ygg auth usage --harness claude")[:3] == ["usage", "--harness", "claude"])
check("--harness before the verb is skipped to find the verb", m.gateway_argv("read", "--harness claude status")[2] == "status")
for bad in ("access --harness claude --slug x --for-reader", "give dev x", "exec -- sh", "import /etc/passwd", "refresh", "fetch dev x"):
    check(f"never allowed: {bad.split()[0]}", refused("control", bad))
for bad in ("switch x", "rotate", "forget x", "redeem y"):
    check(f"read scope refuses control verb: {bad.split()[0]}", refused("read", bad))
for ok in ("switch x_example.test --harness claude", "rotate --harness codex", "forget x_example.test"):
    check(f"control scope accepts: {ok.split()[0]}", not refused("control", ok))
for bad in ("accounts; id", "accounts | cat", "accounts $(id)", "accounts `id`", "accounts > /tmp/x", "usage /etc/shadow", "usage ../x", "accounts\nid"):
    check(f"punctuation/path refused: {bad[:14]!r}", refused("control", bad))
check("empty sentence is refused", refused("read", "") and refused("read", "   "))
check("unbalanced quote is refused", refused("read", 'accounts "x'))
# end to end: the gateway entry runs a verb and prints JSON
with tempfile.TemporaryDirectory() as d:
    os.environ.update(YGG_AUTH_HOME=d, HOME=d, SSH_ORIGINAL_COMMAND="harnesses")
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = m.main(["gateway", "--scope", "read"])
    check("gateway runs an allowed sentence end to end", rc == 0 and "claude" in buf.getvalue(), buf.getvalue()[:100])
    os.environ["SSH_ORIGINAL_COMMAND"] = "exec -- id"
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = m.main(["gateway", "--scope", "control"])
    check("gateway refuses a forbidden sentence with a typed error", rc == 6 and '"outcome": "error"' in buf.getvalue(), buf.getvalue()[:100])
print(f"\n{len(PASS)} passed, {len(FAIL)} failed"); sys.exit(1 if FAIL else 0)
