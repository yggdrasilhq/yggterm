#!/usr/bin/env python3
"""ygg-auth: the gateway never carries `redeem`, and the fleet document publishes only the policy's canonical fields.

  * `redeem` spends a one-shot banked credit and is a human act at a terminal: it is on NO gateway scope, and no
    spelling of it gets through either scope.
  * `router-policy` show forms are readable at the read scope; `set` is refused there and allowed only at control.
  * the policy a peer reports reaches `accounts --fleet` only as the validator's own fields (mode, pinned,
    disabled, updated_at, updated_by) plus `from_host`: an extra member of a peer's object never survives.
Nothing here touches the network, a real host or the real ~/.ygg; `redeem` is never invoked.
"""
import importlib.util, json, os, sys, tempfile, time, types

PASS, FAIL = [], []


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(("PASS " if cond else "FAIL ") + name + ((" — " + detail) if detail and not cond else ""))


SECRET = "SYNTH-SECRET-peer-extra-3b9d"

with tempfile.TemporaryDirectory() as d:
    os.environ.update(YGG_AUTH_HOME=os.path.join(d, "auth"), HOME=d, CODEX_HOME=os.path.join(d, "codex"),
                      CLAUDE_CONFIG_DIR=os.path.join(d, "claude"))
    spec = importlib.util.spec_from_file_location("ya", os.path.join(os.path.dirname(__file__), "..", "ygg-auth.py"))
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)

    # ---- redeem is on no scope ----------------------------------------------------------------------------
    check("redeem is not in GATEWAY_READ", "redeem" not in m.GATEWAY_READ)
    check("redeem is not in GATEWAY_CONTROL", "redeem" not in m.GATEWAY_CONTROL)

    def argv(scope, s):
        try:
            return m.gateway_argv(scope, s)
        except m.AuthError:
            return None

    for scope in ("read", "control"):
        for form in ("redeem", "redeem --harness codex", "redeem --harness codex --slug x@example.test", "redeem --harness codex --json",
                     "  redeem --harness codex", "REDEEM --harness codex", "redeem; ls", "login --harness codex --start; redeem"):
            check(f"gateway {scope}: {form.strip()[:42]!r} is refused", argv(scope, form) is None)

    # ---- router-policy forms ---------------------------------------------------------------------------------------
    for form in ("router-policy --harness codex", "router-policy --harness codex --json"):
        check(f"read scope: {form!r} is allowed", argv("read", form) is not None)
    for form in ("router-policy --harness codex set --mode rotate", "router-policy --harness codex set --pin a@example.test",
                 "router-policy --harness codex set --disable a@example.test", "router-policy --harness codex --mode pinned"):
        check(f"read scope: {form!r} is refused", argv("read", form) is None)
    check("control scope: set is allowed", argv("control", "router-policy --harness codex set --mode rotate") is not None)

    # ---- the fleet document publishes canonical fields only ---------------------------------------------------------
    now = time.time()
    peer_pol = {"mode": "pinned", "pinned": "a_example.test", "disabled": ["b_example.test"], "updated_at": now + 5, "updated_by": "peer-host",
                "token": SECRET, "extra": {"nested": SECRET}, "from_host": "spoofed-host", "invalid": False, "not_stored_here": [SECRET]}
    peer_doc = {"schema": m.ACCOUNTS_SCHEMA, "host": "peer-host", "generated_at": now, "accounts": [],
                "harnesses": {"codex": {"router_policy": peer_pol}}}
    m.load_fleet_hosts = lambda: ["peer-host"]
    m.ssh_dest_candidates = lambda h: [h]
    m.remember_ssh_dest = lambda dest: None
    m.ssh_script = lambda dest, argv, script_bytes, timeout=60: types.SimpleNamespace(returncode=0, stdout=json.dumps(peer_doc).encode())
    fleet = m.fleet_accounts(("codex",), measure=False)
    pol = fleet["harnesses"]["codex"]["router_policy"]
    check("the peer's newer policy is the one published", pol["mode"] == "pinned" and pol["pinned"] == "a_example.test" and pol["from_host"] == "peer-host", str(pol))
    check("only the canonical fields (and from_host) are published",
          set(pol) == {"mode", "pinned", "disabled", "updated_at", "updated_by", "from_host"}, str(sorted(pol)))
    check("no extra peer member survives anywhere in the document", SECRET not in json.dumps(fleet) and "spoofed-host" not in json.dumps(fleet), json.dumps(fleet)[:300])
    check("the document's own host label is not spoofable by the peer's object", pol["from_host"] == "peer-host")
    # the local policy wins when it is newer, and is itself published as canonical fields
    local = m.set_router_policy(mode="rotate") if False else None
    m.ssh_script = lambda dest, argv, script_bytes, timeout=60: types.SimpleNamespace(returncode=1, stdout=b"")
    os.makedirs(m.store_dir("codex"), exist_ok=True)
    m.atomic_write_json(m.router_policy_path(), {"mode": "rotate", "pinned": None, "disabled": [], "updated_at": now, "updated_by": m.HOSTNAME})
    fleet = m.fleet_accounts(("codex",), measure=False)
    pol = fleet["harnesses"]["codex"]["router_policy"]
    check("with no peer the local policy is published with the same fields",
          set(pol) == {"mode", "pinned", "disabled", "updated_at", "updated_by", "from_host"} and pol["from_host"] == m.HOSTNAME, str(pol))

print(f"\n{len(PASS)} passed, {len(FAIL)} failed")
sys.exit(1 if FAIL else 0)
