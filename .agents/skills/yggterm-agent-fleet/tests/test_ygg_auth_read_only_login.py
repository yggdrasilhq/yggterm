#!/usr/bin/env python3
"""ygg-auth login (codex): the stepped flow honours the process-wide read-only mode.

Under --read-only, `login --start` and `login --status` are refused before any request or write (at the verb and
again at the function). Nothing touches the real network or ~/.ygg.
"""
import contextlib, importlib.util, io, json, os, sys, tempfile

PASS, FAIL = [], []


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(("PASS " if cond else "FAIL ") + name + ((" — " + detail) if detail and not cond else ""))


with tempfile.TemporaryDirectory() as d:
    os.environ.update(YGG_AUTH_HOME=os.path.join(d, "auth"), HOME=d, CODEX_HOME=os.path.join(d, "codex"),
                      CLAUDE_CONFIG_DIR=os.path.join(d, "claude"))
    spec = importlib.util.spec_from_file_location("ya", os.path.join(os.path.dirname(__file__), "..", "ygg-auth.py"))
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    hits = []

    def urlopen(req, timeout=None):
        hits.append(req.full_url)
        raise AssertionError("no request may be made in read-only mode")

    m.urllib.request.urlopen = urlopen

    def run(*argv):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(io.StringIO()):
            rc = m.main(list(argv))
        try:
            return rc, json.loads(buf.getvalue())
        except ValueError:
            return rc, buf.getvalue()

    check("login is a refused verb in read-only mode", "login" in m.READ_ONLY_REFUSED_VERBS)
    for argv in (("--read-only", "login", "--harness", "codex", "--start", "--force", "--json"),
                 ("--read-only", "login", "--harness", "codex", "--status", "0" * 32, "--json")):
        rc, out = run(*argv)
        check(f"{' '.join(argv[:5])}: refused at the verb", rc == 2 and "read-only" in json.dumps(out), f"{rc} {out}")
    check("no request was made and nothing was written", not hits and not os.path.exists(m.store_dir("codex")))
    # the functions refuse on their own too, whichever way they are reached
    m._READ_ONLY[0] = True
    for fn, args in ((m.device_login_start, ("codex",)), (m.device_login_status, ("0" * 32,))):
        try:
            fn(*args)
            refused = False
        except m.AuthError as exc:
            refused = "read-only" in str(exc)
        check(f"{fn.__name__} refuses when the process is read-only", refused)
    check("still no request and no file", not hits and not os.path.exists(m.store_dir("codex")))
    m._READ_ONLY[0] = False

print(f"\n{len(PASS)} passed, {len(FAIL)} failed")
sys.exit(1 if FAIL else 0)
