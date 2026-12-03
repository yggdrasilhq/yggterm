#!/usr/bin/env python3
"""ygg-auth roster over the REAL transport: a fake `ssh` that really executes the shipped remote
command, with the script on stdin, in a separate process per host.

The in-process roster tests replace `ssh_script` with a function call, which cannot see a failure
that only exists when the script arrives on stdin (no `__file__`, so a nested sentence that needs
its own bytes crashes). Here nothing is replaced: every hop is `ssh <host> <command>` executed by a
shell in the peer's own sandbox (its own HOME / store / fleet host list), exactly as a real ssh
would hand it over. The provider's token endpoint is not reachable from any sandbox: a wrapper
around the shipped script records and refuses every network call.

Screens (codex only; plan harnesses are not rostered):
  • The network guard every sandboxed process loads is itself proven: it is shown to refuse and log a
    request, and each zero-network assertion is accepted only when a process confirmed (in a file the
    guard writes at start-up) that it loaded.
  • Every restricted-key request runs with its stdin closed (/dev/null), though the caller's own stdin
    holds data.
  • `fleet_propagate` runs `sync --now` on peers from stdin and a reader copy installs there.
  • With `YGG_AUTH_GATEWAY_KEY` set, the PUBLIC `fetch` and `sync` entry points send every request
    (evidence, slugs, access) as a bare sentence through the key's forced command, against a peer
    that REJECTS every unrestricted request; nothing falls back to the stdin transport and the
    installed record holds no refresh grant.
  • A claude pull over the reader key is refused and never retried unrestricted; zcode and autoclaw
    stay refused exactly as before.
  • A codex account that exists ONLY as the live file is captured and served through the key.
  • Near expiry, a writer whose roster holds a host it cannot ask unrestricted (the key-only host
    itself) answers exit 5 and makes no network call; a roster it can prove renews (the refresh
    call is attempted, and the sandbox refuses it).
"""
import json, os, shutil, stat, subprocess, sys, tempfile, textwrap, time

os.environ.pop("YGG_AUTH_GATEWAY_KEY", None)   # a restricted-key host's setting must not leak into the fixture

PASS, FAIL = [], []
HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPT = os.path.abspath(os.environ.get("YGG_AUTH_SCRIPT") or os.path.join(HERE, "..", "ygg-auth.py"))


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(("PASS " if cond else "FAIL ") + name + ((" — " + detail) if detail and not cond else ""))


FAKE_SSH = textwrap.dedent('''\
    #!/usr/bin/env python3
    # A stand-in for ssh: parse the option/host/command shape, then run the command through a
    # shell in the named host's sandbox, with our stdin. A key with a forced command behaves like
    # an authorized_keys `command="..."` entry: the client's command arrives as SSH_ORIGINAL_COMMAND.
    import json, os, subprocess, sys
    argv, key, i, pos, opts, conf = sys.argv[1:], None, 0, [], {}, None
    while i < len(argv):
        if argv[i] == "-o":
            k, _, v = argv[i + 1].partition("="); opts[k.lower()] = v; i += 2
        elif argv[i] == "-F":
            conf = argv[i + 1]; i += 2
        elif argv[i] in ("-p", "-l"):
            i += 2
        elif argv[i] == "-i":
            key = argv[i + 1]; i += 2
        elif argv[i].startswith("-") and not pos:
            i += 1
        else:
            pos.append(argv[i]); i += 1
    cfg = json.load(open(os.environ["FAKE_SSH_CONFIG"]))
    host, cmd = pos[0].split("@")[-1], " ".join(pos[1:])
    rejected = host in cfg.get("reject_unrestricted", []) and not key   # per DESTINATION: only some peers are key-only
    # the restricted key must travel in a dedicated minimal invocation: no user config, only that
    # identity, no agent, no shared connection. Anything looser is refused here, as a hardened server would
    minimal = (conf == "/dev/null" and opts.get("identitiesonly") == "yes" and opts.get("identityagent") == "none"
               and opts.get("controlmaster") == "no" and opts.get("controlpath") == "none")
    bad_opts = bool(key) and not minimal
    try:
        stdin_null = os.path.samestat(os.fstat(0), os.stat("/dev/null"))
    except OSError:
        stdin_null = True    # a closed stdin carries nothing either
    open(cfg["log"], "a").write(json.dumps({"host": host, "key": bool(key), "cmd": cmd, "rejected": rejected,
                                            "minimal": minimal, "config": conf, "opts": opts,
                                            "stdin_null": stdin_null}) + "\\n")
    if bad_opts:
        sys.stderr.write("ssh: refused, the restricted key needs the minimal invocation\\n")
        sys.exit(255)
    if rejected:   # a peer that only accepts the restricted key: an unrestricted request never reaches a shell
        sys.stderr.write("Permission denied (publickey).\\n")
        sys.exit(255)
    env = dict(cfg["hosts"][host]["env"])
    env["PATH"], env["FAKE_SSH_CONFIG"] = os.environ["PATH"], os.environ["FAKE_SSH_CONFIG"]   # a peer can ssh onward
    if key and key in cfg.get("forced", {}):
        env["SSH_ORIGINAL_COMMAND"] = cmd
        cmd = cfg["forced"][key]
        # the wire: the client's outer CLI may discard what the gateway printed, so BOTH streams of a
        # restricted-key command are recorded here, at the boundary, before anything can drop them
        proc = subprocess.run(["sh", "-c", cmd], env=env, capture_output=True)
        open(cfg["wire"], "a").write(json.dumps({"host": host, "request": env["SSH_ORIGINAL_COMMAND"], "rc": proc.returncode,
                                                  "stdout": proc.stdout.decode("utf-8", "replace"),
                                                  "stderr": proc.stderr.decode("utf-8", "replace")}) + "\\n")
        sys.stdout.buffer.write(proc.stdout); sys.stdout.flush()
        sys.stderr.buffer.write(proc.stderr); sys.stderr.flush()
        sys.exit(proc.returncode)
    sys.exit(subprocess.run(["sh", "-c", cmd], env=env).returncode)
''')


def main():
    root = tempfile.mkdtemp(prefix="ygg-roster-ssh-")
    try:
        return run(root)
    finally:
        shutil.rmtree(root, ignore_errors=True)


# The generated source is written from a plain (non-raw) string, so every newline the guard itself
# writes is spelled `\\n` here and reaches the file as the two characters `\n`.
SITECUSTOMIZE = textwrap.dedent('''\
    # every python process in a sandbox: the provider's network is not reachable, every attempt is
    # logged, and every start-up that loaded this guard says so (a guard that never loaded proves nothing)
    import os, urllib.request
    def _deny(req=None, *a, **k):
        open(os.environ["NET_LOG"], "a").write("urlopen\\n")
        raise OSError("no network in tests")
    urllib.request.urlopen = _deny
    open(os.environ["NET_LOADED"], "a").write("loaded\\n")
''')


def run(root):
    import base64
    names = ("hosta", "hostb", "hostc")
    cfg = {"log": os.path.join(root, "ssh.log"), "wire": os.path.join(root, "wire.log"), "hosts": {}, "forced": {}}
    netlog = os.path.join(root, "net.log")
    loadedlog = os.path.join(root, "net-loaded.log")
    fakebin = os.path.join(root, "bin")
    os.makedirs(fakebin)
    ssh = os.path.join(fakebin, "ssh")
    open(ssh, "w").write(FAKE_SSH)
    os.chmod(ssh, 0o755)
    sitedir = os.path.join(root, "site")
    os.makedirs(sitedir)
    open(os.path.join(sitedir, "sitecustomize.py"), "w").write(SITECUSTOMIZE)
    for n in names:
        base = os.path.join(root, n)
        os.makedirs(os.path.join(base, "auth"))
        open(os.path.join(base, "auth", ".host-alias"), "w").write(n)
        open(os.path.join(base, "auth", ".fleet-hosts"), "w").write(",".join(names))
        cfg["hosts"][n] = {"env": {"HOME": base, "YGG_AUTH_HOME": os.path.join(base, "auth"),
                                   "ZCODE_AUTH_FILE": os.path.join(base, "zcode-live", "provider_config.json"),
                                   "AUTOCLAW_PLAN_FILE": os.path.join(base, "autoclaw-live.json"),
                                   "AGY_OAUTH_TOKEN": os.path.join(base, "agy-token"),
                                   "CODEX_HOME": os.path.join(base, ".codex"),
                                   "CLAUDE_CONFIG_DIR": os.path.join(base, ".claude"),
                                   "PYTHONPATH": sitedir, "NET_LOG": netlog, "NET_LOADED": loadedlog}}
    cfgpath = os.path.join(root, "fake-ssh.json")

    def save_cfg():
        json.dump(cfg, open(cfgpath, "w"))
    save_cfg()

    def ygg(host, *argv, extra_env=None):
        env = dict(cfg["hosts"][host]["env"])
        env.update(PATH=fakebin + os.pathsep + os.environ["PATH"], FAKE_SSH_CONFIG=cfgpath)
        env.update(extra_env or {})
        # the caller's stdin holds data: no request may forward it
        return subprocess.run(["python3", SCRIPT, *argv], env=env, capture_output=True, timeout=120, input=b"STDIN-MARKER-ZK-test\n")

    def store(host, harness, slug, record, mtime=None):
        path = os.path.join(root, host, "auth", harness, slug + ".json")
        os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
        json.dump(record, open(path, "w"))
        os.chmod(path, 0o600)
        if mtime:
            os.utime(path, (mtime, mtime))
        return path

    def have(host, harness, slug):
        p = os.path.join(root, host, "auth", harness, slug + ".json")
        return json.load(open(p)) if os.path.exists(p) else None

    enc = lambda d: base64.urlsafe_b64encode(json.dumps(d).encode()).decode().rstrip("=")

    def codex_record(email, expires_in, refresh):
        tok = enc({"alg": "none"}) + "." + enc({"exp": int(time.time() + expires_in), "https://api.openai.com/profile": {"email": email},
                                                "https://api.openai.com/auth": {"chatgpt_account_id": "acct-" + email.split("@")[0],
                                                                                "chatgpt_plan_type": "plus"}}) + ".sig"
        return {"auth_mode": "chatgpt", "OPENAI_API_KEY": None,
                "tokens": {"id_token": enc({"alg": "none"}) + "." + enc({"email": email}) + ".sig", "access_token": tok,
                           "refresh_token": refresh, "account_id": "acct-" + email.split("@")[0]},
                "last_refresh": "2026-12-01T00:00:00.000000000Z"}

    def journal():
        return [json.loads(l) for l in open(cfg["log"])] if os.path.exists(cfg["log"]) else []

    def fresh_log():
        open(cfg["log"], "w").close()
        open(netlog, "w").close()
        open(loadedlog, "w").close()

    def wire():
        """Every restricted-key command's request and BOTH output streams, as recorded at the ssh boundary."""
        return [json.loads(l) for l in open(cfg["wire"])] if os.path.exists(cfg["wire"]) else []

    def wire_text():
        return "\n".join(e["request"] + "\n" + e["stdout"] + "\n" + e["stderr"] for e in wire())

    def net_calls():
        return len(open(netlog).read().split()) if os.path.exists(netlog) else 0

    def guard_loads():
        return len(open(loadedlog).read().split()) if os.path.exists(loadedlog) else 0

    def no_network():
        """A zero-call assertion that cannot pass by the guard being absent: the guard must have been
        shown to refuse a request (setup), and some process since the last reset must have loaded it."""
        return guard_proven[0] and guard_loads() >= 1 and net_calls() == 0

    def tree(host):
        out = {}
        for dp, _d, fs in os.walk(os.path.join(root, host, "auth")):
            for f in fs:
                out[os.path.join(dp, f)] = open(os.path.join(dp, f), "rb").read()
        return out

    guard_proven = [False]
    # the guard itself: a sandboxed process that tries the network is refused AND logged, and says it loaded
    open(netlog, "w").close()
    open(loadedlog, "w").close()
    probe = subprocess.run(["python3", "-c", "import urllib.request,sys\ntry:\n urllib.request.urlopen('http://example.invalid/')\nexcept OSError as e:\n print('refused:', e)"],
                           env=dict(cfg["hosts"]["hosta"]["env"], PATH=os.environ["PATH"]), capture_output=True, timeout=60)
    guard_proven[0] = b"refused: no network in tests" in probe.stdout and net_calls() == 1 and guard_loads() >= 1
    check("the network guard loads in a sandboxed process, refuses a request and logs it", guard_proven[0],
          (probe.stdout + probe.stderr).decode()[-300:])
    open(netlog, "w").close()
    open(loadedlog, "w").close()

    refresh = "ZK-test-refresh-codex"
    refresh_live = "ZK-test-refresh-live"
    refresh_old = "ZK-test-refresh-near"
    store("hosta", "codex", "r_example.test", codex_record("r@example.test", 10 * 86400, refresh))
    store("hosta", "claude", "c_example.test",
          {"claudeAiOauth": {"accessToken": "ZK-test-access-claude", "refreshToken": "ZK-test-refresh-claude",
                             "expiresAt": int((time.time() + 7 * 86400) * 1000), "scopes": ["user:inference"]}})

    # ---- propagate over the real transport: the peer runs `sync --now` from stdin (no `__file__` there)
    fresh_log()
    code = ("import importlib.util,sys,json;"
            "s=importlib.util.spec_from_file_location('y',sys.argv[1]);m=importlib.util.module_from_spec(s);s.loader.exec_module(m);"
            "print(json.dumps(m.fleet_propagate('codex',sys.argv[2])))")
    env = dict(cfg["hosts"]["hosta"]["env"], PATH=fakebin + os.pathsep + os.environ["PATH"], FAKE_SSH_CONFIG=cfgpath)
    p = subprocess.run(["python3", "-c", code, SCRIPT, "r_example.test"], env=env, capture_output=True, timeout=120)
    res = {r["host"]: r["state"] for r in json.loads(p.stdout.decode() or "[]")}
    check("propagate reports both peers installed", res.get("hostb") == "installed" and res.get("hostc") == "installed",
          (str(res) + p.stderr.decode())[-400:])
    for h in ("hostb", "hostc"):
        rec = have(h, "codex", "r_example.test")
        check(f"{h}: a reader copy arrived over the real transport", rec is not None and "ygg-reader:hosta" in json.dumps(rec))
        check(f"{h}: the copy holds no refresh grant", rec is not None and refresh not in json.dumps(rec))
    check("the stdin transport made no network call of its own", no_network())
    for h in ("hostb", "hostc"):
        shutil.rmtree(os.path.join(root, h, "auth", "codex"), ignore_errors=True)

    # ---- the restricted reader key: forced command = gateway --scope reader; EVERY request goes through it
    key = os.path.join(root, "reader-key")
    open(key, "w").write("not a real key; the stand-in only reads its path\n")
    cfg["forced"][key] = f"python3 {SCRIPT} gateway --scope reader"
    # from here on the peers that hold only the restricted key refuse a request without it: the writer
    # (every reader pull goes through the key) and the reader host itself (a key-only host the writer
    # cannot ask unrestricted). hostb stays an ordinary, reachable peer.
    cfg["reject_unrestricted"] = ["hosta", "hostc"]
    save_cfg()
    kenv = {"YGG_AUTH_GATEWAY_KEY": key}

    allout = []
    # public `fetch` for codex: evidence, then access, both through the key
    fresh_log()
    p = ygg("hostc", "--harness", "codex", "fetch", "hosta", "r_example.test", "--json", extra_env=kenv)
    allout.append((p.stdout + p.stderr).decode())
    rec = have("hostc", "codex", "r_example.test")
    check("public fetch works through the restricted key", p.returncode == 0 and rec is not None and "ygg-reader:hosta" in json.dumps(rec),
          (p.stdout + p.stderr).decode()[-400:])
    check("the stored reader copy holds no refresh grant", rec is not None and refresh not in json.dumps(rec))
    j = journal()
    check("fetch made requests and every one carried the key", j and all(e["key"] for e in j), str(j))
    check("every one of them used the dedicated minimal ssh invocation (no config file, only that identity, no agent, no shared connection)",
          j and all(e["minimal"] and e["config"] == "/dev/null" for e in j), str(j))
    check("fetch's requests were sentences (evidence, access), never a program",
          {e["cmd"].split()[0] for e in j} == {"evidence", "access"} and not any("python" in e["cmd"] for e in j), str(j))
    check("no request fell back to the unrestricted transport", not any(e["rejected"] for e in j), str(j))
    check("every request ran with its stdin closed, though the caller's stdin held data", all(e["stdin_null"] for e in j), str(j))
    check("a fresh token needed no network at all", no_network())
    # public `sync`: discovery (slugs), evidence, access, all through the key
    shutil.rmtree(os.path.join(root, "hostc", "auth", "codex"), ignore_errors=True)
    fresh_log()
    p = ygg("hostc", "--harness", "codex", "sync", "--now", "--json", extra_env=kenv)
    allout.append((p.stdout + p.stderr).decode())
    rec = have("hostc", "codex", "r_example.test")
    check("public sync discovers and installs through the restricted key", p.returncode == 0 and rec is not None and "ygg-reader:hosta" in json.dumps(rec),
          (p.stdout + p.stderr).decode()[-500:])
    j = journal()
    check("sync asked for the roster (slugs) and the account (evidence, access)",
          {"slugs", "evidence", "access"} <= {e["cmd"].split()[0] for e in j}, str(j))
    check("every sync request carried the key and none was rejected", j and all(e["key"] and not e["rejected"] for e in j), str(j))
    check("no outbound sentence carries --json (the peer's gateway adds it)", not any("--json" in e["cmd"] for e in j), str(j))
    # claude is not reader material: refused by the gateway, never retried unrestricted
    fresh_log()
    p = ygg("hostc", "--harness", "claude", "fetch", "hosta", "c_example.test", "--json", extra_env=kenv)
    allout.append((p.stdout + p.stderr).decode())
    j = journal()
    check("a claude pull over the reader key fails", p.returncode != 0 and have("hostc", "claude", "c_example.test") is None,
          (p.stdout + p.stderr).decode()[-300:])
    check("and nothing about it left the host unrestricted", j and all(e["key"] and not e["rejected"] for e in j), str(j))
    # a peer whose sidecar names a writer the roster does not hold: the peer's own gateway reports the
    # fixed code `unlisted_writer`, and the pull must END there with that typed refusal. It is not
    # permission to ask the peer itself (a reader, which has nothing to serve).
    uslug = "u_example.test"
    ureader = codex_record("u@example.test", 10 * 86400, "ygg-reader:mallory.example")
    store("hostb", "codex", uslug, ureader)
    json.dump({uslug: {"writer": "mallory.example", "role": "reader", "source": "sync"}},
              open(os.path.join(root, "hostb", "auth", "codex", ".provenance.json"), "w"))
    fresh_log()
    cfg["reject_unrestricted"] = ["hosta", "hostc"]
    save_cfg()
    p = ygg("hostc", "--harness", "codex", "fetch", "hostb", uslug, "--json", extra_env=kenv)
    out = (p.stdout + p.stderr).decode()
    allout.append(out)
    try:
        doc = json.loads(p.stdout.decode())
    except ValueError:
        doc = {}
    j = journal()
    check("a peer's unlisted writer ends the pull with the typed refusal, not pull_failed",
          p.returncode != 0 and (doc.get("error") or {}).get("reason") == "unlisted_writer", out[-400:])
    check("the only thing asked of that peer was evidence, and nothing was installed",
          {e["cmd"].split()[0] for e in j} == {"evidence"} and have("hostc", "codex", uslug) is None, str(j))
    check("the peer's gateway really did print the fixed code on the wire",
          any(e["request"].startswith("evidence ") and '"writer": "unlisted_writer"' in e["stdout"] for e in wire()), str(wire())[-300:])
    check("and neither the raw writer nor a host name of the roster is forwarded in the message",
          "mallory" not in out and not any(h in json.dumps(doc) for h in names), out[-300:])

    # plan harnesses are not rostered: sync and forget are refused before any request, and a fetch is
    # refused LOCALLY as unsupported_operation (zero requests, not a refusal the peer happens to give)
    for harness in ("zcode", "autoclaw"):
        for verb in (("sync", "--now"), ("forget", "zai-aaaa1111")):
            fresh_log()
            p = ygg("hostc", "--harness", harness, *verb, "--json", extra_env=kenv)
            allout.append((p.stdout + p.stderr).decode())
            check(f"{harness} {verb[0]} stays refused and reaches no peer", p.returncode != 0 and not journal(), (p.stdout + p.stderr).decode()[-200:])
        fresh_log()
        p = ygg("hostc", "--harness", harness, "fetch", "hosta", "zai-aaaa1111", "--json", extra_env=kenv)
        allout.append((p.stdout + p.stderr).decode())
        j = journal()
        try:
            doc = json.loads(p.stdout.decode())
        except ValueError:
            doc = {}
        check(f"{harness} fetch is unsupported_operation, stores nothing, and sends no request at all",
              p.returncode != 0 and (doc.get("error") or {}).get("reason") == "unsupported_operation"
              and not os.path.exists(os.path.join(root, "hostc", "auth", harness)) and j == [],
              (p.stdout + p.stderr).decode()[-200:] + str(j))

    # ---- a live-only account (no stored copy yet) is served from the live file through the key, and not captured
    fresh_log()
    live = codex_record("live@example.test", 10 * 86400, refresh_live)
    os.makedirs(os.path.join(root, "hosta", ".codex"), exist_ok=True)
    json.dump(live, open(os.path.join(root, "hosta", ".codex", "auth.json"), "w"))
    check("the live-only account is not stored on the writer yet", have("hosta", "codex", "live_example.test") is None)
    p = ygg("hostc", "--harness", "codex", "fetch", "hosta", "live_example.test", "--json", extra_env=kenv)
    allout.append((p.stdout + p.stderr).decode())
    rec = have("hostc", "codex", "live_example.test")
    check("a live-only account is pulled through the restricted key", p.returncode == 0 and rec is not None and "ygg-reader:hosta" in json.dumps(rec),
          (p.stdout + p.stderr).decode()[-400:])
    check("the writer did not capture it: a reader-key pull writes nothing on the writer", have("hosta", "codex", "live_example.test") is None)
    check("the reader holds no grant for it", rec is not None and refresh_live not in json.dumps(rec))
    j = journal()
    check("every request for it carried the key", j and all(e["key"] and not e["rejected"] for e in j), str(j))

    # ---- near expiry: the reader key never renews. A stored token with less life than the margin is
    # refused as exit 5 ("renew_on_writer"), nothing is stored on the reader, the writer's files are
    # untouched, and no request leaves the host except the reader's own, with the key. Renewal is the
    # writer host's own sync timer.
    store("hosta", "codex", "n_example.test", codex_record("n@example.test", 120, refresh_old))
    writer_file = os.path.join(root, "hosta", "auth", "codex", "n_example.test.json")
    writer_bytes = open(writer_file, "rb").read()
    fresh_log()
    p = ygg("hostc", "--harness", "codex", "fetch", "hosta", "n_example.test", "--json", extra_env=kenv)
    out = (p.stdout + p.stderr).decode()
    allout.append(out)
    check("near expiry the pull is refused (exit 5) and the reader stores nothing", p.returncode == 5 and have("hostc", "codex", "n_example.test") is None, out[-400:])
    try:
        doc = json.loads(p.stdout.decode())
    except ValueError:
        doc = {}
    check("public fetch reports the typed reason, not a dead connection",
          (doc.get("error") or {}).get("reason") == "renew_on_writer", out[-400:])
    check("and no host name or remote text is forwarded in its message",
          not any(h in json.dumps(doc) for h in names) and "pull_failed" not in out, out[-400:])
    check("the refusal made no call to the provider", no_network())
    check("the writer's record is byte-identical afterwards", open(writer_file, "rb").read() == writer_bytes)
    j = journal()
    check("every request made carried the key, and the writer asked no peer anything",
          j and all(e["key"] and not e["rejected"] for e in j), str(j))
    w1 = wire()
    held = [e for e in w1 if e["request"].startswith("access ") and e["rc"] == 5]
    check("the access request is on the wire, refused as exit 5, with the fixed reason and nothing on stdout",
          held and all(not e["stdout"].strip() and "renew_on_writer" in e["stderr"] for e in held), str(w1)[-400:])
    check("that reason names no host of the roster", held and not any(h in e["stderr"] for e in held for h in names), str(held)[-300:])
    check("the key's invocation stayed minimal", all(e["minimal"] for e in journal() if e["key"]), str(journal()))

    # the same fetch to an explicit user@host destination: the typed reason survives, and the one
    # thing it writes is client-side metadata (the learned destination), never anything on the writer
    shutil.rmtree(os.path.join(root, "hostc", "auth", "codex"), ignore_errors=True)
    dests_file = os.path.join(root, "hostc", "auth", ".ssh-dests.json")
    if os.path.exists(dests_file):
        os.unlink(dests_file)
    fresh_log()
    p = ygg("hostc", "--harness", "codex", "fetch", "tester@hosta", "n_example.test", "--json", extra_env=kenv)
    out = (p.stdout + p.stderr).decode()
    allout.append(out)
    try:
        doc = json.loads(p.stdout.decode())
    except ValueError:
        doc = {}
    check("fetch to an explicit user@host near expiry is exit 5 with the typed reason",
          p.returncode == 5 and (doc.get("error") or {}).get("reason") == "renew_on_writer", out[-400:])
    check("it stored no account on the reader and left the writer's record untouched",
          have("hostc", "codex", "n_example.test") is None and open(writer_file, "rb").read() == writer_bytes)
    learned = json.load(open(dests_file)) if os.path.exists(dests_file) else {}
    check("the one write is client-side metadata: the destination the successful evidence step reached",
          learned == {"hosta": ["tester@hosta"]}, str(learned))
    check("every request used the key and the wire shows the same fixed refusal",
          journal() and all(e["key"] and not e["rejected"] for e in journal())
          and any(e["request"].startswith("access ") and e["rc"] == 5 for e in wire()))

    blob = "\n".join(allout)
    grants = (refresh, refresh_live, refresh_old, "ZK-test-refresh-claude")
    check("no refresh grant appears in any output of any restricted-key command",
          not any(t in blob for t in grants))
    # the outer CLI discards what the gateway printed, so the wire is the instrument that can see it
    wt = wire_text()
    check("the wire holds every restricted-key command, including the near-expiry ones",
          len(wire()) >= 12 and {"evidence", "access", "slugs"} <= {e["request"].split()[0] for e in wire()}
          and sum(1 for e in wire() if e["request"].startswith("access ") and e["rc"] == 5) >= 1, str(len(wire())))
    check("no refresh grant appears on either gateway stream of any restricted-key command", not any(t in wt for t in grants))
    check("the refused wire holds no grant and no access token either",
          not any(t in "\n".join(e["stdout"] + e["stderr"] for e in wire() if e["rc"] == 5)
                  for t in grants + (have("hosta", "codex", "n_example.test")["tokens"]["access_token"],)))
    check("no refresh grant is on any receiving host's disk",
          not any(t.encode() in b for t in (refresh, refresh_live, refresh_old, "ZK-test-refresh-claude") for h in ("hostb", "hostc") for b in tree(h).values()))
    # and without the key the existing stdin transport is unchanged
    cfg["reject_unrestricted"] = []
    save_cfg()
    fresh_log()
    shutil.rmtree(os.path.join(root, "hostc", "auth", "codex"), ignore_errors=True)
    p = ygg("hostc", "--harness", "codex", "fetch", "hosta", "r_example.test", "--json")
    j = journal()
    check("without the key the existing stdin transport is used", p.returncode == 0 and j and not any(e["key"] for e in j), str(j))

    print(f"\n{len(PASS)} passed, {len(FAIL)} failed")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
