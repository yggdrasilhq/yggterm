#!/usr/bin/env python3
"""ygg-auth router-policy under the process-wide guarantees: read-only, peer forwarding, strict spelling, gateway.

  * `router-policy set` is refused under --read-only (at the verb and at the function), while the show form works;
  * a policy pull from peers writes the local file, so a read-only process makes no peer call and writes nothing;
  * every peer call for the policy goes through peer_script (so a read-only run forwards --read-only, and the
    destination is validated and the command shell-quoted by the shared ssh helper);
  * options are never abbreviated, and an `=` value that starts with `-` never passes the gateway;
  * `redeem` is on no gateway scope. Nothing touches the network, a real host or ~/.ygg; redeem is never invoked.
"""
import contextlib, importlib.util, io, json, os, sys, tempfile, time, types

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
    os.makedirs(m.store_dir("codex"), exist_ok=True)
    rec = {"auth_mode": "chatgpt", "OPENAI_API_KEY": None, "tokens": {"id_token": "a.b.c", "access_token": "a.b.c", "refresh_token": "r", "account_id": "x"}}
    m.atomic_write_json(os.path.join(m.store_dir("codex"), "a_example.test.json"), rec)

    def run(*argv):
        buf = io.StringIO()
        try:
            with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(io.StringIO()):
                rc = m.main(list(argv))
        except SystemExit as exc:
            return exc.code, None
        try:
            return rc, json.loads(buf.getvalue())
        except ValueError:
            return rc, buf.getvalue()

    # ---- read-only ----------------------------------------------------------------------------------------
    rc, out = run("--read-only", "router-policy", "--harness", "codex", "--json")
    check("read-only: the show form still works", rc == 0 and out.get("mode") == "rotate", f"{rc} {out}")
    rc, out = run("--read-only", "router-policy", "--harness", "codex", "set", "--mode", "pinned", "--pin", "a_example.test", "--json")
    check("read-only: `set` is refused at the verb", rc == 2 and "read-only" in json.dumps(out), f"{rc} {out}")
    check("read-only: nothing was written", not os.path.exists(m.router_policy_path()))
    m._READ_ONLY[0] = True
    try:
        m.set_router_policy(mode="rotate")
        refused = False
    except m.AuthError as exc:
        refused = "read-only" in str(exc)
    check("read-only: set_router_policy refuses on its own", refused and not os.path.exists(m.router_policy_path()))
    calls = []
    real_ssh = m.ssh_script
    m.load_fleet_hosts = lambda: ["peer-host"]
    m.ssh_dest_candidates = lambda h: [h]
    m.ssh_script = lambda dest, argv, script_bytes, timeout=40: (calls.append(argv) or None)
    check("read-only: a peer pull makes no peer call and writes nothing", m.sync_router_policy(b"", force=True) is None and not calls)
    m._READ_ONLY[0] = False

    # ---- peer calls go through peer_script -----------------------------------------------------------------------
    m._due = lambda key, every: True
    m.sync_router_policy(b"", force=True)
    check("a policy pull asks the peer through the shared ssh helper", calls and calls[-1][:3] == ["router-policy", "--harness", "codex"], str(calls))
    seen = []
    real_peer = m.peer_script
    m.peer_script = lambda dest, argv, script_bytes, timeout=40: (seen.append(argv) or None)
    m.sync_router_policy(b"", force=True)
    check("and it is peer_script that carries the call", seen and seen[-1][0] == "router-policy", str(seen))
    m.peer_script = real_peer
    m._READ_ONLY[0] = True
    check("peer_argv forwards --read-only to a peer when the process is read-only", "--read-only" in m.peer_argv(["router-policy", "--harness", "codex"]))
    m._READ_ONLY[0] = False
    for bad in ("-oProxyCommand=x", "a b", "", "host;rm", "-h"):
        try:
            real_ssh(bad, ["accounts"], b"")
            ok = False
        except m.AuthError:
            ok = True
        check(f"the ssh helper refuses destination {bad!r}", ok)
    check("the remote command is shell-quoted", m.remote_command(["python3", "-", "router-policy", "--pin", "a b;c"]) == "python3 - router-policy --pin 'a b;c'")

    # ---- strict spelling and the gateway -------------------------------------------------------------------------------
    rc, out = run("router-policy", "--harness", "codex", "set", "--mo", "rotate", "--json")
    check("an abbreviated option is refused by the parser", rc == 2, f"{rc} {out}")
    rc, out = run("router-policy", "--harness", "codex", "se", "--json")
    check("an abbreviated action is refused by the parser", rc == 2, f"{rc} {out}")

    def argv(scope, s):
        try:
            return m.gateway_argv(scope, s)
        except m.AuthError:
            return None

    for form in ("router-policy --harness codex set --pin=-x", "router-policy --harness codex set --mode=-x", "router-policy --harness=-x",
                 "router-policy --harness codex set --disable=-oProxyCommand", "router-policy --harness codex set --mo rotate",
                 "router-policy --harness codex set --pin a --pin b"):
        check(f"gateway control: {form!r} is refused", argv("control", form) is None)
    check("gateway control: a well-formed set passes", argv("control", "router-policy --harness codex set --mode rotate --disable a_example.test") is not None)
    check("gateway read: set never passes", argv("read", "router-policy --harness codex set --mode rotate") is None)
    check("redeem is on no gateway scope", "redeem" not in m.GATEWAY_READ and "redeem" not in m.GATEWAY_CONTROL)
    check("redeem is refused under read-only too", "redeem" in m.READ_ONLY_REFUSED_VERBS)

print(f"\n{len(PASS)} passed, {len(FAIL)} failed")
sys.exit(1 if FAIL else 0)
