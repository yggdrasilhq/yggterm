#!/usr/bin/env python3
"""Spending a banked reset credit is irreversible: every guard must hold, and nothing else may reach the consume call."""
import importlib.util, io, os, re, sys, tempfile

PASS, FAIL = [], []
def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name); print(("PASS " if cond else "FAIL ") + name + (" - " + detail if detail and not cond else ""))

HERE = os.path.dirname(os.path.abspath(__file__))
src = open(os.path.join(HERE, "..", "ygg-auth.py")).read()
check("exactly one place in the tool can reach the consume endpoint", len(re.findall(r"rate-limit-reset-credits/consume", src)) == 1)
check("the gateway carries redeem in no scope", '"redeem"' not in src.split("GATEWAY_READ = ")[1].split("GATEWAY_NAMES")[0])

with tempfile.TemporaryDirectory() as d:
    os.environ.update(YGG_AUTH_HOME=os.path.join(d, "auth"), HOME=d, CODEX_HOME=os.path.join(d, "codex"))
    spec = importlib.util.spec_from_file_location("ya", os.path.join(HERE, "..", "ygg-auth.py"))
    m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
    calls = []
    m.urllib.request.urlopen = lambda *a, **k: calls.append(a) or (_ for _ in ()).throw(AssertionError("network"))
    class A: harness = "codex"; slug = "acct-a"; json = True
    def tty(on):
        class S(io.StringIO):
            def isatty(self): return on
        return S
    def attempt(lock, interactive, typed):
        os.makedirs(m.STORE_ROOT, exist_ok=True)
        lp = os.path.join(m.STORE_ROOT, m.REDEEM_LOCK)
        if lock: open(lp, "w").close()
        elif os.path.exists(lp): os.remove(lp)
        so, se = sys.stdin, sys.stderr
        sys.stdin = tty(interactive)(typed + "\n"); sys.stderr = tty(interactive)()
        try:
            m.cmd_redeem(A()); return "ran"
        except m.AuthError as e:
            return "refused"
        except AssertionError:
            return "network"
        finally:
            sys.stdin, sys.stderr = so, se
    check("lock file present: refused before any I/O, even with a terminal and the right phrase", attempt(True, True, "redeem acct-a") == "refused" and not calls)
    check("no terminal (script/agent/remote): refused before any I/O", attempt(False, False, "redeem acct-a") == "refused" and not calls)
    check("terminal but wrong phrase: refused before any I/O", attempt(False, True, "yes") == "refused" and not calls)
    os.makedirs(os.path.join(m.STORE_ROOT, "codex"), exist_ok=True)
    import json as _j; _j.dump({"tokens": {"access_token": "AT-test", "account_id": "id-test"}}, open(os.path.join(m.STORE_ROOT, "codex", "acct-a.json"), "w"))
    check("terminal, no lock, exact phrase: only then does the code reach the provider", attempt(False, True, "redeem acct-a") == "network" and len(calls) == 1)
print(f"\n{len(PASS)} passed, {len(FAIL)} failed"); sys.exit(1 if FAIL else 0)
