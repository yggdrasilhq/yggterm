#!/usr/bin/env python3
"""ygg-auth router policy: ygg auth owns the small file a codex routing service obeys.

  {"mode": "rotate"|"pinned", "pinned": <slug|null>, "disabled": [<slug>...], "updated_at", "updated_by"}

Screens:
  • the verb prints the policy (a default when nothing was ever set) and `set` writes it atomically (0600)
    after validating mode, pinned and disabled against the accounts this host stores;
  • a refused `set` leaves the file exactly as it was;
  • the account documents (local and fleet) carry it under the codex section;
  • the policy converges across hosts, newest write wins, and a peer's stamp is kept, never re-stamped;
  • the gateway serves the read form to a read key and the `set` form only to a control key.
Everything is isolated in temp dirs; the network is a fake ssh between in-process hosts.
"""
import base64, contextlib, importlib.util, io, json, os, stat, sys, tempfile, time, types

PASS, FAIL = [], []
SCRIPT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "ygg-auth.py"))


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(("PASS " if cond else "FAIL ") + name + ((" — " + detail) if detail and not cond else ""))


def b64u(obj):
    return base64.urlsafe_b64encode(json.dumps(obj).encode()).rstrip(b"=").decode()


def record(email):
    claims = {"email": email, "https://api.openai.com/auth": {"chatgpt_plan_type": "plus", "chatgpt_account_id": "acct-" + email}}
    return {"auth_mode": "chatgpt", "last_refresh": "2026-01-01T00:00:00Z",
            "tokens": {"access_token": "AT-test", "refresh_token": "RT-test", "account_id": "acct-" + email,
                       "id_token": f"{b64u({'alg': 'none'})}.{b64u(claims)}.sig"}}


def load(tag):
    spec = importlib.util.spec_from_file_location("ygg_auth_" + tag, SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def make_host(root, name, slugs):
    base = os.path.join(root, name)
    os.environ.update(YGG_AUTH_HOME=os.path.join(base, "auth"), HOME=base, CODEX_HOME=os.path.join(base, "codex"),
                      CLAUDE_CONFIG_DIR=os.path.join(base, "claude"))
    os.makedirs(os.path.join(base, "auth", "codex"), exist_ok=True)
    m = load(name)
    m.time.sleep = lambda *_: None
    m.HOSTNAME = name
    for slug in slugs:
        m.atomic_write_json(os.path.join(m.store_dir("codex"), f"{slug}.json"), record(slug.replace("_", "@", 1)))
    return types.SimpleNamespace(m=m, base=base, name=name, up=True)


def enter(h):
    os.environ.update(YGG_AUTH_HOME=os.path.join(h.base, "auth"), HOME=h.base, CODEX_HOME=os.path.join(h.base, "codex"),
                      CLAUDE_CONFIG_DIR=os.path.join(h.base, "claude"))


def run(h, argv):
    enter(h)
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
        try:
            rc = h.m.main(list(argv))
        except SystemExit as exc:   # argparse refusing an unknown verb or option
            rc = exc.code if isinstance(exc.code, int) else 2
    return rc, buf.getvalue()


def jrun(h, argv):
    rc, out = run(h, argv)
    try:
        doc = json.loads(out)
    except ValueError:
        return rc, {"_raw": out}
    return rc, doc.get("data", doc) if isinstance(doc, dict) else doc


def policy_file(h):
    return os.path.join(h.base, "auth", "codex", ".router-policy.json")


def read_file(h):
    with open(policy_file(h)) as f:
        return json.load(f)


SLUGS = ["ann_example.test", "bob_example.test", "cy_example.test"]
GET = ["router-policy", "--harness", "codex", "--json"]


def setp(*opts):
    return ["router-policy", "--harness", "codex", "set", *opts, "--json"]


with tempfile.TemporaryDirectory() as root:
    # ---- one host: read, write, validate -------------------------------------------------------
    A = make_host(root, "hosta", SLUGS)
    rc, doc = jrun(A, GET)
    check("a host that never set a policy reports the default", rc == 0 and doc.get("mode") == "rotate"
          and doc.get("pinned") is None and doc.get("disabled") == [], str(doc)[:200])
    check("the default carries no stamp", doc.get("updated_at") is None and doc.get("updated_by") is None)
    check("reading writes nothing", not os.path.exists(policy_file(A)))
    check("the policy file is not an account", ".router-policy" not in "".join(A.m.stored_slugs("codex")) and A.m.stored_slugs("codex") == sorted(SLUGS))

    before = time.time()
    rc, doc = jrun(A, setp("--mode", "pinned", "--pin", SLUGS[0], "--disable", SLUGS[2]))
    check("set pins and disables", rc == 0 and doc.get("mode") == "pinned" and doc.get("pinned") == SLUGS[0]
          and doc.get("disabled") == [SLUGS[2]], str(doc)[:200])
    disk = read_file(A)
    check("the file holds exactly the policy fields", set(disk) == {"mode", "pinned", "disabled", "updated_at", "updated_by"}, str(sorted(disk)))
    check("the file is 0600", stat.S_IMODE(os.stat(policy_file(A)).st_mode) == 0o600)
    check("the write is stamped with the host and the time", disk["updated_by"] == "hosta" and before <= disk["updated_at"] <= time.time() + 1)
    leftovers = [f for f in os.listdir(os.path.dirname(policy_file(A))) if f.startswith(".tmp-")]
    check("the atomic write leaves no temp file", not leftovers, str(leftovers))
    rc, doc = jrun(A, GET)
    check("a read returns what was written", doc.get("pinned") == SLUGS[0] and doc.get("disabled") == [SLUGS[2]] and doc.get("updated_by") == "hosta")

    def refused(name, opts, why=None):
        snapshot = open(policy_file(A)).read()
        rc, doc = jrun(A, setp(*opts))
        out = json.dumps(doc)
        check(f"refused: {name}", rc != 0, f"rc={rc} {out[:160]}")
        check(f"refused leaves the file untouched: {name}", open(policy_file(A)).read() == snapshot)

    refused("an unknown mode", ["--mode", "random"])
    refused("pinning an account this host does not store", ["--pin", "ghost_example.test"])
    refused("disabling an account this host does not store", ["--disable", "ghost_example.test"])
    refused("pinning a disabled account", ["--pin", SLUGS[2]])
    refused("disabling the pinned account", ["--disable", SLUGS[0]])
    refused("pin and unpin together", ["--pin", SLUGS[1], "--unpin"])
    refused("disable and enable of the same account", ["--disable", SLUGS[1], "--enable", SLUGS[1]])
    refused("enabling an account that is neither stored nor disabled", ["--enable", "ghost_example.test"])
    refused("unpinning while the mode is pinned", ["--unpin"])
    refused("a set with nothing to set", [])
    refused("a malformed slug", ["--disable", "../etc/passwd"])

    rc, doc = jrun(A, setp("--mode", "rotate", "--unpin"))
    check("mode rotate with --unpin clears the pin", rc == 0 and doc["mode"] == "rotate" and doc["pinned"] is None and doc["disabled"] == [SLUGS[2]])
    rc, doc = jrun(A, setp("--disable", SLUGS[1], "--disable", SLUGS[2]))
    check("disables accumulate, sorted and de-duplicated", rc == 0 and doc["disabled"] == sorted([SLUGS[1], SLUGS[2]]), str(doc))
    rc, doc = jrun(A, setp("--enable", SLUGS[2]))
    check("enable removes an account from the disabled list", rc == 0 and doc["disabled"] == [SLUGS[1]])
    rc, doc = jrun(A, setp("--mode", "pinned"))
    check("mode pinned with no pin is refused (a pin is what the mode means)", rc != 0)
    rc, doc = jrun(A, setp("--mode", "pinned", "--pin", SLUGS[2]))
    check("pin by slug", rc == 0 and doc["pinned"] == SLUGS[2])
    rc, doc = jrun(A, setp("--pin", "Cy@Example.Test"))
    check("a pin given as the account's email resolves to its slug", rc == 0 and doc["pinned"] == SLUGS[2], str(doc)[:200])

    # an account forgotten after it was disabled can still be cleaned out of the list
    enter(A)
    A.m.atomic_write_json(policy_file(A), {"mode": "rotate", "pinned": None, "disabled": ["gone_example.test"],
                                           "updated_at": 1.0, "updated_by": "hosta"})
    rc, doc = jrun(A, setp("--enable", "gone_example.test"))
    check("a stale disabled entry can be enabled away", rc == 0 and doc["disabled"] == [], str(doc)[:200])

    # a damaged file reads as the default, flagged; a set repairs it
    open(policy_file(A), "w").write("{not json")
    rc, doc = jrun(A, GET)
    check("a damaged file reads as the default and says so", rc == 0 and doc.get("mode") == "rotate" and doc.get("invalid") is True, str(doc)[:200])
    rc, doc = jrun(A, setp("--disable", SLUGS[1]))
    check("a set over a damaged file repairs it", rc == 0 and read_file(A)["disabled"] == [SLUGS[1]])
    json.dump({"mode": "weird", "pinned": 5, "disabled": "x", "updated_at": "now"}, open(policy_file(A), "w"))
    rc, doc = jrun(A, GET)
    check("a file of the wrong shape reads as the default and says so", doc.get("mode") == "rotate" and doc.get("invalid") is True and doc.get("disabled") == [], str(doc)[:200])

    rc, out = run(A, ["router-policy", "--harness", "claude", "--json"])
    check("only codex has a router policy", rc != 0)
    rc, out = run(A, ["router-policy", "--harness", "codex"])
    check("the human rendering names the mode", rc == 0 and "rotate" in out, out[:200])

    # ---- the account documents carry it -------------------------------------------------------
    jrun(A, setp("--mode", "rotate", "--unpin", "--disable", SLUGS[1]))
    enter(A)
    doc = A.m.local_accounts(("codex",))
    pol = ((doc.get("harnesses") or {}).get("codex") or {}).get("router_policy") or {}
    check("the local account document has harnesses.codex.router_policy", pol.get("disabled") == [SLUGS[1]] and pol.get("mode") == "rotate", str(doc.get("harnesses"))[:200])
    check("the account rows are unchanged", [a["slug"] for a in doc["accounts"]] == sorted(SLUGS))
    check("a document that does not ask for codex has no codex section", "codex" not in (A.m.local_accounts(("agy",)).get("harnesses") or {}))

    # ---- the fleet: converge, newest wins -----------------------------------------------------
    names = ("hostb", "hostc", "hostd")
    hosts = {"hosta": A}
    for n in names:
        hosts[n] = make_host(root, n, SLUGS)
    A2, B, C, D = (hosts[n] for n in ("hosta",) + names)
    # a clean slate for the fleet screens
    os.unlink(policy_file(A))
    # a peer that is down answers nothing
    D.up = False

    def wire(src):
        def ssh_script(dest, argv, script_bytes, timeout=40):
            peer = hosts[dest]
            if not peer.up:
                return None
            saved = dict(os.environ)
            try:
                rc, out = run(peer, argv)
            finally:
                os.environ.clear()
                os.environ.update(saved)
            return types.SimpleNamespace(returncode=rc, stdout=out.encode(), stderr=b"")
        src.m.ssh_script = ssh_script
        src.m.load_fleet_hosts = lambda: ["hosta", "hostb", "hostc", "hostd"]
        src.m.ssh_dest_candidates = lambda h: [h]
        src.m.remember_ssh_dest = lambda d: None
    for h in hosts.values():
        wire(h)

    rc, doc = jrun(A, setp("--mode", "pinned", "--pin", SLUGS[0], "--disable", SLUGS[2]))
    check("set on one host succeeds with a peer down", rc == 0, str(doc)[:200])
    stamp = read_file(A)
    check("set propagates to the reachable peers at once", all(os.path.exists(policy_file(h)) for h in (B, C)))
    check("a peer holds the writer's policy", read_file(B)["pinned"] == SLUGS[0] and read_file(B)["disabled"] == [SLUGS[2]])
    check("a peer keeps the writer's stamp, never its own", read_file(B)["updated_by"] == "hosta" and read_file(B)["updated_at"] == stamp["updated_at"])
    check("the unreachable peer has nothing yet", not os.path.exists(policy_file(D)))

    # the peer that was down converges the next time it syncs
    D.up = True
    rc, doc = jrun(D, ["sync", "--harness", "codex", "--discover-only", "--now", "--json"])
    check("a peer that missed the push converges on its next sync", rc == 0 and os.path.exists(policy_file(D)) and read_file(D)["updated_at"] == stamp["updated_at"])

    # newest wins, from any host
    time.sleep(0.02)
    rc, doc = jrun(C, setp("--mode", "rotate", "--unpin", "--enable", SLUGS[2], "--disable", SLUGS[1]))
    check("a later set on another host", rc == 0 and read_file(C)["updated_by"] == "hostc")
    check("the later write reaches every host", all(read_file(h)["updated_by"] == "hostc" and read_file(h)["disabled"] == [SLUGS[1]] for h in (A, B, C, D)),
          str([read_file(h)["updated_by"] for h in (A, B, C, D)]))

    # an older or never-set peer cannot overwrite the newer policy
    fresh = make_host(root, "hoste", SLUGS)
    hosts["hoste"] = fresh
    wire(fresh)
    fresh.m.load_fleet_hosts = lambda: ["hosta", "hostc", "hoste"]
    fresh.m.ssh_dest_candidates = lambda h: [h] if h == "hosta" else []
    rc, _ = jrun(fresh, ["sync", "--harness", "codex", "--discover-only", "--now", "--json"])
    check("a host with no policy adopts the fleet's", rc == 0 and read_file(fresh)["updated_by"] == "hostc")
    enter(A)
    rc, _ = jrun(A, ["sync", "--harness", "codex", "--discover-only", "--now", "--json"])
    check("a host that never set a policy cannot overwrite one", rc == 0 and read_file(A)["updated_by"] == "hostc")
    old = {"mode": "pinned", "pinned": SLUGS[0], "disabled": [], "updated_at": 5.0, "updated_by": "hostb"}
    B.m.atomic_write_json(policy_file(B), old)
    jrun(B, ["sync", "--harness", "codex", "--discover-only", "--now", "--json"])
    check("an older write loses to the newer one", read_file(B)["updated_by"] == "hostc", str(read_file(B)))

    # a tie is broken the same way everywhere, so hosts cannot flip-flop
    tie_a = {"mode": "rotate", "pinned": None, "disabled": [SLUGS[0]], "updated_at": 4_000_000_000.0 - 3e9, "updated_by": "hostb"}
    tie_b = {**tie_a, "disabled": [SLUGS[1]], "updated_by": "hostc"}
    for h, p in ((A, tie_a), (B, tie_b)):
        h.m.atomic_write_json(policy_file(h), p)
        h.m.load_fleet_hosts = lambda: ["hosta", "hostb", "hostc"]
        h.m.ssh_dest_candidates = lambda name: [name] if name in ("hosta", "hostb") else []
    jrun(A, ["sync", "--harness", "codex", "--discover-only", "--now", "--json"])
    jrun(B, ["sync", "--harness", "codex", "--discover-only", "--now", "--json"])
    check("equal stamps converge on one winner", read_file(A) == read_file(B), f"{read_file(A)} vs {read_file(B)}")
    check("the larger writer name wins a tie, on every host", read_file(A)["updated_by"] == "hostc" and read_file(A)["disabled"] == [SLUGS[1]], str(read_file(A)))
    for h in (A, B):
        h.m.load_fleet_hosts = lambda: ["hosta", "hostb", "hostc", "hostd"]
        h.m.ssh_dest_candidates = lambda name: [name]
    for h in (A, B):
        jrun(h, ["sync", "--harness", "codex", "--discover-only", "--now", "--json"])
    check("the fleet's real newest write replaces the fixture stamps", read_file(A)["updated_at"] == read_file(C)["updated_at"] and read_file(B) == read_file(C))

    # a peer's nonsense is ignored
    bogus = {"mode": "pinned", "pinned": None, "disabled": [], "updated_at": time.time() + 10 * 86400, "updated_by": "hostx"}
    B.m.atomic_write_json(policy_file(B), bogus)
    keep = read_file(A)
    jrun(A, ["sync", "--harness", "codex", "--discover-only", "--now", "--json"])
    check("a peer policy stamped far in the future is ignored", read_file(A) == keep)
    B.m.atomic_write_json(policy_file(B), {"mode": "bad", "pinned": 3, "disabled": "z", "updated_at": time.time() + 5, "updated_by": "hostx"})
    jrun(A, ["sync", "--harness", "codex", "--discover-only", "--now", "--json"])
    check("a peer policy of the wrong shape is ignored", read_file(A) == keep)
    B.m.atomic_write_json(policy_file(B), read_file(C))

    # the fleet document
    enter(A)
    fdoc = A.m.fleet_accounts(("codex",))
    fpol = ((fdoc.get("harnesses") or {}).get("codex") or {}).get("router_policy") or {}
    check("the fleet document carries the newest policy", fpol.get("updated_by") == "hostc" and fpol.get("disabled") == [SLUGS[1]], str(fdoc.get("harnesses"))[:200])
    check("the fleet document says which host it came from", fpol.get("from_host") in ("hosta", "hostb", "hostc", "hostd"))
    check("the fleet account rows are unchanged", [a["slug"] for a in fdoc["accounts"]] == sorted(SLUGS))
    check("the policy is the only thing the codex section adds", set((fdoc["harnesses"]["codex"])) == {"router_policy"})

    # ---- the gateway ---------------------------------------------------------------------------
    g = A.m

    def gw(scope, sentence):
        try:
            return g.gateway_argv(scope, sentence)
        except g.AuthError:
            return None

    allowed_read = ["router-policy --harness codex", "router-policy --harness codex --json", "--harness codex router-policy",
                    "ygg auth router-policy --harness codex"]
    for s in allowed_read:
        check(f"read scope allows the read form: {s}", gw("read", s) is not None)
    check("the read form is served json", gw("read", "router-policy --harness codex")[-1] == "--json")
    refused_read = ["router-policy --harness codex set --mode rotate", "router-policy set --pin x", "router-policy --harness codex set",
                    "--harness codex router-policy set --unpin"]
    for s in refused_read:
        check(f"read scope refuses a set: {s}", gw("read", s) is None)
    allowed_control = ["router-policy --harness codex set --mode pinned --pin ann_example.test",
                       "router-policy --harness codex set --mode rotate --unpin",
                       "router-policy --harness codex set --disable bob_example.test --disable cy_example.test",
                       "router-policy --harness codex set --enable bob_example.test",
                       "router-policy --harness codex set --pin ann@example.test",
                       "router-policy --harness codex set --disable bob_example.test --no-propagate",
                       "router-policy --harness codex"]
    for s in allowed_control:
        check(f"control scope allows: {s}", gw("control", s) is not None)
    refused_control = ["router-policy --harness codex set --mode",                       # option without its value
                       "router-policy --harness codex set --mode=rotate",               # = forms are not exact option names
                       "router-policy --harness codex set --pin=ann",
                       "router-policy --harness codex set --nope x",                    # unknown option
                       "router-policy --harness codex set --pin --disable x",           # a value that is an option
                       "router-policy --harness codex set --pin a --pin b",             # one pin at most
                       "router-policy --harness codex set --mode rotate --mode pinned",
                       "router-policy --harness codex set --unpin --pin a",
                       "router-policy --harness codex reset",                           # unknown action
                       "router-policy --harness codex set set",
                       "router-policy --harness codex --disable x",                     # an option without `set`
                       "router-policy --harness codex --mode rotate",
                       "router-policy --harness codex --pin x",
                       "router-policy --harness codex set --disable a;id",              # punctuation
                       "router-policy --harness codex set --disable $(id)",
                       "router-policy --harness codex set --disable ../x",
                       "router-policy --harness codex set --disable ''",
                       "router-policy --harness codex set --disable 'a b'",
                       "router-policy --harness codex set --mode rotate extra",         # stray positional
                       "router-policy --harness codex set --pin " + "a" * 200,          # absurd length
                       "router-policy --verbose --harness codex"]
    for s in refused_control:
        check(f"control scope refuses: {s[:70]}", gw("control", s) is None)

    # end to end through the gateway entry, both scopes
    os.environ["SSH_ORIGINAL_COMMAND"] = "router-policy --harness codex set --disable " + SLUGS[2]
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = A.m.main(["gateway", "--scope", "read"])
    check("a read key's set is refused with a typed error", rc == 6 and '"outcome": "error"' in buf.getvalue(), buf.getvalue()[:160])
    check("and changed nothing", SLUGS[2] not in read_file(A)["disabled"])
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = A.m.main(["gateway", "--scope", "control"])
    check("a control key's set is carried out", rc == 0 and SLUGS[2] in read_file(A)["disabled"], buf.getvalue()[:160])

print(f"\n{len(PASS)} passed, {len(FAIL)} failed")
sys.exit(1 if FAIL else 0)
