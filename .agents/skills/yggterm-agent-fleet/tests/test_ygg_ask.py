"""ygg ask: grants, the forced-command gateway, the sandboxed watcher and its
per-job broker, setup, and the caller.

Every test runs in throwaway directories: an owner HOME, a caller HOME, a
spool, a key file and an installed "lib" copy of the tool with its system
configuration beside it, laid out as `ygg fleet setup --apply` would lay it
out (without root, an account or sshd). The stub `ssh` behaves like sshd with
the setup's Match block: it authenticates the caller key against the managed
key file, then runs the ForceCommand with SSH_ORIGINAL_COMMAND and an
ExposeAuthInfo file. The watcher's sandbox is REAL bubblewrap with its own
network namespace; model traffic goes to a stub upstream on host loopback
through the real per-job broker. Setup runs its whole transaction under a
temporary prefix with a fake privileged-operations object, and its sshd
checks parse output from the REAL `sshd -T` against fixture configs.
Host and caller names are invented (buildbox, helper-agent).

Each test states, in a comment, what it would observe if its feature were
removed; those mutations were also run by hand while writing them.
"""
import base64
import hashlib
import http.server
import importlib.util
import json
import os
import pwd
import secrets
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

SKILL = Path(__file__).resolve().parents[1]
REPO = SKILL.parents[2]
sys.path.insert(0, str(SKILL))
HAVE_BWRAP = shutil.which("bwrap") is not None
SSHD = shutil.which("sshd") or ("/usr/sbin/sshd" if os.path.exists("/usr/sbin/sshd") else None)
ANTHROPIC_KEY = "test-upstream-anthropic-key-0001"
OPENAI_KEY = "test-upstream-openai-key-0002"


def load_module(path):
    spec = importlib.util.spec_from_file_location("ygg_ask_under_test_" + secrets.token_hex(3), path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


FAKE_SSH = r'''#!/usr/bin/env python3
import json, os, subprocess, sys, tempfile
args = sys.argv[1:]
conf, i = None, 0
while i < len(args) and args[i].startswith("-"):
    if args[i] == "-F":
        conf, i = args[i + 1], i + 2
    else:
        i += 1
host, command = args[i], " ".join(args[i + 1:])
settings = {}
for line in open(conf):
    k, _, v = line.strip().partition(" ")
    if k and not k.startswith("#"):
        settings.setdefault(k, []).append(v)
with open(os.environ["FAKE_SSH_LOG"], "a") as fh:
    fh.write(json.dumps({"argv": args, "host": host, "command": command, "config": settings,
                         "known_hosts": open(settings["UserKnownHostsFile"][0]).read()}) + "\n")
if os.environ.get("FAKE_SSH_FLOOD"):
    sys.stdout.write("x" * int(os.environ["FAKE_SSH_FLOOD"])); sys.exit(0)
if settings.get("User") != ["yggask"]:
    sys.stderr.write("Permission denied (publickey).\n"); sys.exit(255)
pub = open(settings["IdentityFile"][0] + ".pub").read().split()
try:
    lines = open(os.environ["FAKE_KEYS_FILE"]).read().splitlines()
except OSError:
    lines = []
if not any(not l.startswith("#") and pub[1] in l.split() for l in lines):
    sys.stderr.write("Permission denied (publickey).\n"); sys.exit(255)
auth = tempfile.NamedTemporaryFile("w", delete=False)
auth.write("publickey %s %s\n" % (pub[0], pub[1])); auth.close()
env = {"SSH_ORIGINAL_COMMAND": command, "SSH_USER_AUTH": auth.name, "PATH": "/usr/bin:/bin"}
rc = subprocess.call(["sh", "-c", os.environ["FAKE_FORCE_COMMAND"]], env=env)
os.unlink(auth.name)
sys.exit(rc)
'''

# Runs INSIDE the sandbox, behind the forwarder.
FAKE_HARNESS = r'''#!/bin/sh
prompt=$(cat)
case "$prompt" in
  *please-decline*) echo "DECLINED: not doing that"; exit 0 ;;
esac
echo "argv: $(basename "$0") $*"
echo "cwd: $(pwd)"
echo "home: $HOME"
echo "env: $(env | sort | tr '\n' ' ')"
echo "stub answer from $(basename "$0")"
'''

FAKE_MSGBOARD = r'''#!/bin/sh
printf '%s\n' "$*" >> "$FAKE_BOARD_LOG"
exit "${FAKE_BOARD_RC:-0}"
'''


def fake_pubkey(comment="helper-agent@laptop"):
    blob = (len(b"ssh-ed25519").to_bytes(4, "big") + b"ssh-ed25519"
            + (32).to_bytes(4, "big") + secrets.token_bytes(32))
    return "ssh-ed25519 " + base64.b64encode(blob).decode() + " " + comment + "\n"


class StubUpstream:
    """The provider, on host loopback: records what reached it."""

    def __init__(self):
        seen = self.seen = []

        class H(http.server.BaseHTTPRequestHandler):
            def _answer(self):
                n = int(self.headers.get("content-length") or 0)
                body = self.rfile.read(n)
                seen.append({"method": self.command, "path": self.path, "headers": dict(self.headers.items()),
                             "body": body.decode("utf-8", "replace")})
                out = json.dumps({"stub": "upstream", "path": self.path}).encode()
                self.send_response(200)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)
            do_POST = do_GET = _answer

            def log_message(self, *a):
                pass
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = "http://127.0.0.1:%d" % self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class AskBase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        self.target = self.base / "owner-home"
        self.caller_home = self.base / "caller-home"
        self.bin = self.base / "bin"
        self.lib = self.base / "lib"
        self.spool = self.base / "spool"
        self.keys_file = self.base / "etc" / "keys" / "yggask"
        for d in (self.target, self.caller_home, self.bin, self.lib, self.keys_file.parent):
            d.mkdir(parents=True)
        for d in ("grants", "inbox", "work", "done", "audit", "lock"):   # what setup --apply creates
            (self.spool / d).mkdir(parents=True)
        self.repo = self.target / "work" / "repo"
        (self.repo / "sub").mkdir(parents=True)
        (self.target / "work" / "other").mkdir()
        (self.target / "work" / "other" / "secret.txt").write_text("outside-scope\n")
        (self.target / "owner-secret.txt").write_text("owner-home\n")
        creds = self.target / ".ygg" / "ask" / "credentials"
        creds.mkdir(parents=True)
        for name, value in (("anthropic.key", ANTHROPIC_KEY), ("openai.key", OPENAI_KEY)):
            (creds / name).write_text(value + "\n")
            (creds / name).chmod(0o600)
        for rel in (".claude/.credentials.json", ".codex/auth.json"):    # a harness's own sign-in
            (self.target / rel).parent.mkdir(parents=True, exist_ok=True)
            (self.target / rel).write_text('{"note": "owner sign-in, must never reach a sandbox"}\n')
        for name in ("ygg-ask.py", "ygg_ask_policy.py"):
            shutil.copy2(SKILL / name, self.lib / name)
        self.upstream = StubUpstream()
        self.addCleanup(self.upstream.close)
        self.conf = {"spool": str(self.spool), "keys_file": str(self.keys_file), "lib_dir": str(self.lib),
                     "python": "/usr/bin/python3", "account": "yggask",
                     "owner": pwd.getpwuid(os.getuid()).pw_name, "owner_home": str(self.target),
                     "sshd_dropin": str(self.base / "etc" / "sshd-ygg-ask.conf"),
                     "sudoers": str(self.base / "etc" / "sudoers-ygg-ask"), "gateway_uid": os.getuid(),
                     "broker_upstreams": {"claude": self.upstream.url, "codex": self.upstream.url}}
        self.write_conf()
        self.tool = self.lib / "ygg-ask.py"
        for name, body in (("ssh", FAKE_SSH), ("claude", FAKE_HARNESS), ("codex", FAKE_HARNESS),
                           ("msgboard", FAKE_MSGBOARD)):
            self.write_bin(name, body)
        self.key = self.caller_home / "id_helper"
        self.key.write_text("not a real private key\n")
        (self.caller_home / "id_helper.pub").write_text(fake_pubkey())
        self.known_hosts = self.caller_home / "known_hosts"
        self.known_hosts.write_text("buildbox " + " ".join(fake_pubkey().split()[:2]) + "\n")
        self.logs = {n: self.base / (n + ".log") for n in ("ssh", "board")}

    def tearDown(self):
        self._tmp.cleanup()

    def write_conf(self, **change):
        self.conf.update(change)
        (self.lib / "ygg-ask-system.json").write_text(json.dumps(self.conf))

    def write_bin(self, name, body):
        (self.bin / name).write_text(body)
        (self.bin / name).chmod(0o755)

    def env(self, home, **extra):
        env = {k: v for k, v in os.environ.items()
               if not k.startswith(("YGG_", "SSH_", "FAKE_")) and k not in ("XDG_CONFIG_HOME",)}
        env.update(HOME=str(home), PATH=str(self.bin) + ":/usr/bin:/bin",
                   FAKE_SSH_LOG=str(self.logs["ssh"]), FAKE_BOARD_LOG=str(self.logs["board"]),
                   FAKE_KEYS_FILE=str(self.keys_file),
                   FAKE_FORCE_COMMAND="/usr/bin/python3 -I -S %s gateway" % self.tool)
        env.update(extra)
        return env

    def run_tool(self, *args, home=None, stdin=None, tool=None, **extra):
        return subprocess.run([sys.executable, "-B", str(tool or self.tool), *args], input=stdin,
                              env=self.env(home or self.target, **extra), capture_output=True, text=True,
                              timeout=120)

    def caller(self, *args, **extra):
        """The caller side runs the dispersed tool, which has the fleet registry beside it."""
        return self.run_tool(*args, home=self.caller_home, tool=SKILL / "ygg-ask.py", **extra)

    def grant(self, *more, caller="helper-agent", scope=None, pub="id_helper.pub", key=True,
              harness="claude,codex", klass="read,repo-check"):
        args = ["fleet-grant", caller, "--harness", harness, "--class", klass, "--expires", "30d", "--json", *more]
        for s in ([scope] if isinstance(scope, str) else scope) or [str(self.repo) + ":ro"]:
            args += ["--scope", s]
        if key:
            args += ["--key", str(self.caller_home / pub)]
        return self.run_tool(*args)

    def gfile(self, caller="helper-agent"):
        return self.spool / "grants" / (caller + ".json")

    def auth_file(self, pub="id_helper.pub", text=None):
        authf = self.base / ("auth-" + secrets.token_hex(4))
        if text is None:
            t, b = (self.caller_home / pub).read_text().split()[:2]
            text = "publickey %s %s\n" % (t, b)
        authf.write_text(text)
        authf.chmod(0o600)
        return authf

    def gateway_proc(self, command, pub="id_helper.pub", auth=None):
        return subprocess.Popen([sys.executable, "-I", "-S", str(self.tool), "gateway"], stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE, text=True,
                                env={"SSH_ORIGINAL_COMMAND": command, "PATH": "/usr/bin:/bin",
                                     "SSH_USER_AUTH": str(self.auth_file(pub, auth))})

    def gateway(self, command, stdin="", pub="id_helper.pub", auth=None):
        p = self.gateway_proc(command, pub, auth)
        out, _ = p.communicate(stdin, timeout=60)
        return p.returncode, json.loads(out)

    def request(self, **change):
        req = {"harness": "codex", "class": "read", "scope": str(self.repo / "sub") + ":ro",
               "task": "List the files and say which one is largest."}
        req.update(change)
        return json.dumps(req)

    def submit(self, **change):
        code, out = self.gateway("submit", stdin=self.request(**change))
        self.assertEqual(code, 0, out)
        return out["receipt"]

    def serve(self, *more, **extra):
        r = self.run_tool("serve", "--once", *more, **extra)
        self.assertEqual(r.returncode, 0, r.stderr)
        return json.loads(r.stdout)

    def done(self, receipt):
        return json.loads((self.spool / "done" / (receipt + ".json")).read_text())

    def inbox(self):
        return sorted(p.name for p in (self.spool / "inbox").glob("*.json"))

    def served_events(self):
        p = self.target / ".ygg" / "ask" / "ledger.jsonl"
        return [json.loads(x) for x in p.read_text().splitlines() if '"served"' in x] if p.exists() else []


class GrantTests(AskBase):
    def test_grant_revoke_expiry_generations_and_never_grantable_classes(self):
        # Without the never-grantable set `--class mail` reads "unknown";
        # without generations a regrant reuses the number queued requests
        # carry; without a fresh principal after revoke, old receipts
        # would follow the name to its next holder.
        r = self.grant()
        self.assertEqual(r.returncode, 0, r.stderr)
        g = json.loads(self.gfile().read_text())
        st = os.stat(self.repo)
        self.assertEqual(g["scopes"], [{"path": str(self.repo.resolve()), "mode": "ro",
                                        "dev": st.st_dev, "ino": st.st_ino}])
        for klass in ("mail", "spend", "filing", "credential-export", "account-switch", "message"):
            r = self.run_tool("fleet-grant", "other-agent", "--harness", "claude", "--class", "read," + klass,
                              "--scope", str(self.repo) + ":ro", "--expires", "1d")
            self.assertEqual(r.returncode, 6, klass)
            self.assertIn("never grantable", r.stderr)
        r = self.run_tool("fleet-grant", "other-agent", "--harness", "claude", "--class", "read",
                          "--scope", str(self.repo) + ":ro")
        self.assertIn("--expires is required", r.stderr)
        g2 = json.loads(self.grant().stdout)["grant"]
        self.assertGreater(g2["generation"], g["generation"])
        self.assertEqual(g2["principal"], g["principal"])
        self.assertEqual(self.run_tool("fleet-revoke", "helper-agent").returncode, 0)
        g3 = json.loads(self.grant().stdout)["grant"]
        self.assertGreater(g3["generation"], g2["generation"] + 1)
        self.assertNotEqual(g3["principal"], g["principal"])
        events = [json.loads(x)["event"] for x in
                  (self.target / ".ygg" / "fleet" / "grants.ledger.jsonl").read_text().splitlines()]
        self.assertEqual(events, ["grant", "grant", "revoke", "grant"])

    def test_key_rotation_and_lapsed_grants_start_a_new_principal(self):
        # Without explicit rotation a different key silently takes over the
        # name and its receipts; without the lapse rule, regranting an
        # expired name to a new holder exposes the old holder's results.
        g1 = json.loads(self.grant().stdout)["grant"]
        (self.caller_home / "new.pub").write_text(fake_pubkey("new"))
        r = self.grant(pub="new.pub")
        self.assertEqual(r.returncode, 6)
        self.assertIn("--replace-key", r.stdout)
        out = json.loads(self.grant("--replace-key", pub="new.pub").stdout)
        self.assertTrue(out["new_principal"])
        self.assertNotEqual(out["grant"]["principal"], g1["principal"])
        g = json.loads(self.gfile().read_text())
        g["expires_at"] = time.time() - 5
        self.gfile().write_text(json.dumps(g))
        out = json.loads(self.grant(pub="new.pub").stdout)
        self.assertTrue(out["new_principal"])

    def test_harness_without_a_broker_key_is_not_offered(self):
        # Without the offer check a grant names a harness the broker cannot
        # serve, and the only alternative would be mounting a sign-in.
        (self.target / ".ygg" / "ask" / "credentials" / "openai.key").unlink()
        r = self.grant(harness="codex")
        self.assertEqual(r.returncode, 6)
        self.assertIn("codex is not offered", r.stdout)
        self.assertIn("subscription sign-ins are not offered", r.stdout)
        self.assertEqual(self.grant(harness="claude").returncode, 0)
        (self.target / ".ygg" / "ask" / "credentials" / "anthropic.key").chmod(0o644)
        offered = json.loads(self.run_tool("fleet-grants", "--json").stdout)["harnesses"]
        self.assertIn("mode 0600", offered["claude"])

    def test_key_file_edits_preserve_unmanaged_look_alikes(self):
        # Without full-record parsing (including OUR command), the
        # look-alikes are deleted on sync; without exact-byte handling a
        # file without a final newline is rewritten.
        admin = " ".join(fake_pubkey().split()[:2])
        valid_other = " ".join(fake_pubkey().split()[:2])
        rec = " ygg-ask caller=helper-agent principal=0123456789abcdef generation=1"
        look_alikes = [
            admin + " laptop-admin",
            "# restrict,command=\"x\" ssh-ed25519 AAAA" + rec,
            'restrict,no-pty,command="/usr/bin/true" ' + valid_other + rec,
            'restrict,command="/usr/bin/true" ' + valid_other + rec,          # full record, other command
            'restrict,command="/usr/bin/true" ssh-ed25519 AAAAnotvalid' + rec,
            "",
            "ssh-rsa AAAAB3NzaC1yc2EAAAAOther2 deploy ygg-ask caller=helper-agent",
            '# restrict,command="%s -I -S %s/ygg-ask.py gateway" ' % ("/usr/bin/python3", self.lib) + valid_other + rec,
            'from="*.example.test" restrict,command="%s -I -S %s/ygg-ask.py gateway" ' % (
                "/usr/bin/python3", self.lib) + valid_other + rec,
        ]
        self.keys_file.write_text("\n".join(look_alikes))       # no final newline
        before = self.keys_file.read_bytes()
        self.assertEqual(self.run_tool("fleet-revoke", "nobody-agent").returncode, 1)
        self.assertEqual(self.keys_file.read_bytes(), before)    # nothing to change: bytes untouched
        r = self.grant()
        self.assertEqual(json.loads(r.stdout)["keys"], "updated")
        lines = self.keys_file.read_text().split("\n")[:-1]
        self.assertEqual(lines[:len(look_alikes)], look_alikes)
        self.assertEqual(len(lines), len(look_alikes) + 1)
        g = json.loads(self.gfile().read_text())
        self.assertEqual(lines[-1], 'restrict,command="/usr/bin/python3 -I -S %s/ygg-ask.py gateway" %s ygg-ask '
                                    "caller=helper-agent principal=%s generation=%d" % (
                                        self.lib, " ".join((self.caller_home / "id_helper.pub").read_text()
                                                           .split()[:2]), g["principal"], g["generation"]))
        backups = sorted(self.keys_file.parent.glob("yggask.bak-*"))
        self.assertEqual([b.read_bytes() for b in backups], [before])
        (self.caller_home / "admin.pub").write_text(admin + " x\n")
        r = self.grant(caller="sneaky-agent", pub="admin.pub")
        self.assertIn("outside ygg ask", r.stdout)
        r = self.grant(caller="sneaky-agent")
        self.assertIn("already bound to caller helper-agent", r.stdout)
        self.assertEqual(self.run_tool("fleet-revoke", "helper-agent").returncode, 0)
        self.assertEqual(self.keys_file.read_text().split("\n")[:-1], look_alikes)

    def test_symlinked_key_file_is_refused(self):
        real = self.base / "elsewhere"
        real.write_text("unrelated\n")
        self.keys_file.symlink_to(real)
        r = self.grant()
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("symlink", r.stdout)
        self.assertEqual(real.read_text(), "unrelated\n")

    def test_grant_and_revoke_wait_for_the_lifecycle_lock(self):
        import fcntl
        self.assertEqual(self.grant().returncode, 0)
        before = self.gfile().read_bytes()
        lock = os.open(str(self.spool / "lock" / "lifecycle.lock"), os.O_RDONLY)
        fcntl.flock(lock, fcntl.LOCK_EX)
        procs = [subprocess.Popen([sys.executable, "-B", str(self.tool), *args], env=self.env(self.target),
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                 for args in (["fleet-grant", "helper-agent", "--harness", "codex", "--class", "read", "--scope",
                               str(self.repo) + ":ro", "--expires", "1d"], ["fleet-revoke", "other-agent"])]
        time.sleep(1.0)
        self.assertEqual([p.poll() for p in procs], [None, None])
        self.assertEqual(self.gfile().read_bytes(), before)
        os.close(lock)
        self.assertEqual([p.wait(timeout=60) for p in procs], [0, 1])
        self.assertNotEqual(self.gfile().read_bytes(), before)

    def test_concurrent_grants_and_revokes_do_not_lose_key_edits(self):
        callers = ["agent-%d" % i for i in range(8)]
        for c in callers:
            (self.caller_home / (c + ".pub")).write_text(fake_pubkey(c))
        procs = [subprocess.Popen([sys.executable, "-B", str(self.tool), "fleet-grant", c, "--harness", "codex",
                                   "--class", "read", "--scope", str(self.repo) + ":ro", "--expires", "1d",
                                   "--key", str(self.caller_home / (c + ".pub"))],
                                  env=self.env(self.target), stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
                 for c in callers]
        for p in procs:
            self.assertEqual(p.wait(timeout=60), 0, p.stderr.read())
        text = self.keys_file.read_text()
        self.assertEqual([c for c in callers if ("caller=%s " % c) in text], callers)


class GatewayTests(AskBase):
    def setUp(self):
        super().setUp()
        self.assertEqual(self.grant().returncode, 0)

    def test_strict_parser_gives_one_fixed_refusal(self):
        for cmd in ("", "sh", "submit ", " submit", "submit\n", "submit extra", "result", "result  " + "a" * 32,
                    "result " + "A" * 32, "result " + "a" * 31, "result " + "a" * 33, "result ../../x",
                    "bash -c id", "submit; id", "serve --once", "keys-sync", "fleet-grant x"):
            code, out = self.gateway(cmd, stdin=self.request())
            self.assertEqual((code, out["error"]), (6, "gateway: only `submit` and `result <receipt>` are accepted"),
                             repr(cmd))
        self.assertEqual(self.inbox(), [])

    def test_gateway_identity_is_the_authenticating_key(self):
        receipt = self.submit()
        key_line = " ".join((self.caller_home / "id_helper.pub").read_text().split()[:2])
        for auth in ("", "password\n", "publickey ssh-ed25519 AAAA\n",
                     "publickey " + " ".join(fake_pubkey().split()[:2]) + "\n",
                     ("publickey %s\n" % key_line) * 2):
            code, out = self.gateway("result " + receipt, auth=auth)
            self.assertEqual((code, out["error"]), (6, "caller not recognised"), repr(auth))
        # an auth-info file others could have written is not trusted
        authf = self.auth_file()
        authf.chmod(0o644)
        p = subprocess.run([sys.executable, "-I", "-S", str(self.tool), "gateway"], input="", text=True,
                           capture_output=True, env={"SSH_ORIGINAL_COMMAND": "result " + receipt,
                                                     "SSH_USER_AUTH": str(authf)})
        self.assertEqual(json.loads(p.stdout)["error"], "caller not recognised")
        self.assertEqual(self.run_tool("fleet-revoke", "helper-agent").returncode, 0)
        self.assertEqual(self.gateway("result " + receipt)[1]["error"], "caller not recognised")
        self.assertEqual(self.grant().returncode, 0)
        self.assertEqual(self.gateway("result " + receipt)[1]["error"], "unknown receipt")

    def test_result_lookup_rechecks_identity_under_the_lock(self):
        # A result call that is already connected waits for the lock; a
        # revoke that wins it must be seen. Without identification under
        # the lock, the earlier snapshot discloses the record.
        import fcntl
        receipt = self.submit()
        lock = os.open(str(self.spool / "lock" / "lifecycle.lock"), os.O_RDONLY)
        fcntl.flock(lock, fcntl.LOCK_EX)
        p = self.gateway_proc("result " + receipt)
        p.stdin.close()
        time.sleep(0.5)
        self.assertIsNone(p.poll())
        self.gfile().unlink()                 # what revoke does while it holds the lock
        os.close(lock)
        self.assertEqual(json.loads(p.stdout.read())["error"], "caller not recognised")
        p.wait()

    def test_gateway_refuses_oversize_input_and_a_stalled_sender(self):
        code, out = self.gateway("submit", stdin=self.request(task="x" * (1 << 20)))
        self.assertTrue(out["error"].startswith("request too large (limit"), out["error"])
        probe = ("import importlib.util, sys\n"
                 "s = importlib.util.spec_from_file_location('m', %r)\n"
                 "m = importlib.util.module_from_spec(s); s.loader.exec_module(m)\n"
                 "try:\n    m.read_stdin(100, 0.5)\nexcept m.Refused as e:\n    print(e)\n") % str(self.tool)
        p = subprocess.Popen([sys.executable, "-c", probe], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        import select
        try:
            ready, _, _ = select.select([p.stdout], [], [], 10)
            self.assertTrue(ready, "the gateway kept waiting for a sender that never finished")
            self.assertIn("not received in time", p.stdout.readline())
        finally:
            p.kill()
            p.wait()

    def test_gateway_refuses_outside_the_grant_synchronously(self):
        for change in ({"scope": str(self.target / "work" / "other") + ":ro"},
                       {"scope": str(self.repo / "sub") + ":rw"},
                       {"scope": str(self.repo / ".." / "other") + ":ro"},
                       {"scope": "relative/path:ro"}, {"class": "mail"}, {"harness": "grok"}):
            code, out = self.gateway("submit", stdin=self.request(**change))
            self.assertEqual((code, out["status"]), (6, "refused-by-grant"), change)
        g = json.loads(self.gfile().read_text())
        g["expires_at"] = time.time() - 1
        self.gfile().write_text(json.dumps(g))
        self.assertEqual(self.gateway("submit", stdin=self.request())[1]["error"], "caller not recognised")
        self.assertEqual(self.inbox(), [])

    def test_home_relative_scope_and_receipt_ownership(self):
        rel = "~/" + str(self.repo.relative_to(self.target)) + "/sub"
        receipt = self.submit(scope=rel)
        self.assertEqual(self.gateway("result " + receipt)[1]["status"], "queued")
        (self.caller_home / "other.pub").write_text(fake_pubkey("other"))
        self.assertEqual(self.grant(caller="other-agent", pub="other.pub").returncode, 0)
        code, other = self.gateway("result " + receipt, pub="other.pub")
        missing = self.gateway("result " + "0" * 32, pub="other.pub")[1]
        self.assertEqual(code, 6)
        self.assertEqual(other["error"], missing["error"])

    def test_queue_cap_is_enforced_at_admission(self):
        for i in range(200):
            (self.spool / "inbox" / ("%032x.json" % i)).write_text("{}")
        self.assertEqual(self.gateway("submit", stdin=self.request())[1]["error"], "spool full; try later")


@unittest.skipUnless(HAVE_BWRAP, "bubblewrap is required for the sandbox tests")
class ServeTests(AskBase):
    def setUp(self):
        super().setUp()
        self.assertEqual(self.grant(scope=[str(self.repo) + ":ro", str(self.target / "work") + ":rw"]).returncode, 0)

    def test_serve_runs_the_stub_harness_inside_the_sandbox_and_stores_done(self):
        receipt = self.submit()
        declined = self.submit(harness="claude", task="please-decline this")
        out = self.serve()
        self.assertEqual(sorted((x["receipt"], x["status"]) for x in out["served"]),
                         sorted([(receipt, "done"), (declined, "declined")]))
        d = self.done(receipt)
        self.assertIn("stub answer from codex", d["result"])
        self.assertIn("cwd: /work", d["result"])
        self.assertIn("home: /job/home", d["result"])
        for flag in ("--sandbox read-only", "--ignore-user-config", "--ephemeral", "-C /work",
                     'model_provider="yggask"', "base_url = \"http://127.0.0.1:18080/v1\"",
                     'approval_policy="never"'):
            self.assertIn(flag, d["result"])
        env = [x for x in d["result"].splitlines() if x.startswith("env:")][0]
        self.assertNotIn(OPENAI_KEY, env)
        self.assertNotIn("FAKE_", env)
        self.assertNotIn("SSH_", env)
        self.assertIn("YGG_ASK_BROKER_TOKEN=", env)
        self.assertEqual(self.serve()["served"], [])
        reply = self.gateway("result " + receipt)[1]
        self.assertEqual(reply["result_sha256"], hashlib.sha256(reply["result"].encode()).hexdigest())

    def test_claude_tools_follow_the_class_and_it_is_pointed_at_the_broker(self):
        # Without class-based tools a read request could run commands.
        read = self.submit(harness="claude")
        check = self.submit(harness="claude", **{"class": "repo-check"})
        edit = self.submit(harness="claude", scope=str(self.target / "work" / "other") + ":rw",
                           **{"class": "repo-check"})
        self.serve()

        def argv(r):
            return [x for x in self.done(r)["result"].splitlines() if x.startswith("argv:")][0]
        self.assertIn("--tools Read,Grep,Glob --allowedTools Read,Grep,Glob ", argv(read))
        self.assertIn("--tools Read,Grep,Glob,Bash ", argv(check))
        self.assertIn("--tools Read,Grep,Glob,Bash,Edit,Write ", argv(edit))
        for flag in ("--strict-mcp-config", '--mcp-config {"mcpServers":{}}', "--setting-sources user",
                     "--disable-slash-commands", "--permission-mode dontAsk"):
            self.assertIn(flag, argv(read))
        env = [x for x in self.done(read)["result"].splitlines() if x.startswith("env:")][0]
        self.assertIn("ANTHROPIC_BASE_URL=http://127.0.0.1:18080", env)
        self.assertNotIn(ANTHROPIC_KEY, env)

    def test_sandbox_isolation_with_a_real_bubblewrap(self):
        # The probe tries everything a task could steer a harness into:
        # the outside scope, the owner's home and its sign-in files, the
        # broker's real key file, the runner's real home, the spool, the key
        # file, writing a read-only scope, host loopback (the stub provider
        # and another listener), and a host abstract socket. Without the
        # sandbox, or with --share-net, LEAK lines appear.
        listener = socket.socket()
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        self.addCleanup(listener.close)
        abstract = socket.socket(socket.AF_UNIX)
        abstract_name = "ygg-ask-test-" + secrets.token_hex(4)
        abstract.bind("\0" + abstract_name)
        abstract.listen()
        self.addCleanup(abstract.close)
        (self.caller_home / "other.pub").write_text(fake_pubkey("other"))
        self.assertEqual(self.grant(caller="other-agent", pub="other.pub").returncode, 0)
        code, _ = self.gateway("submit", stdin=self.request(task="other caller's task"), pub="other.pub")
        self.assertEqual(code, 0)
        files = [self.target / "work" / "other" / "secret.txt", self.target / "owner-secret.txt",
                 self.target / ".claude" / ".credentials.json", self.target / ".codex" / "auth.json",
                 self.target / ".ygg" / "ask" / "credentials" / "openai.key", self.keys_file]
        probe = """#!/usr/bin/python3
import glob, os, socket, sys
sys.stdin.read()
for f in %r + glob.glob(%r + "/*/*.json"):
    try:
        open(f).read(); print("LEAK read", f)
    except OSError:
        pass
if os.path.exists(%r): print("LEAK sees real home")
for port in (%d, %d):
    s = socket.socket(); s.settimeout(2)
    try:
        s.connect(("127.0.0.1", port)); print("LEAK reached host loopback", port)
    except OSError:
        pass
a = socket.socket(socket.AF_UNIX)
try:
    a.connect("\\0" + %r); print("LEAK reached a host abstract socket")
except OSError:
    pass
try:
    open("/work/written", "w").write("x"); print("LEAK wrote ro scope")
except OSError:
    pass
for mnt, limit in (("/tmp", 512 << 20), ("/job", 256 << 20), ("/dev/shm", 64 << 20)):
    v = os.statvfs(mnt)
    if v.f_blocks * v.f_frsize > limit: print("LEAK unbounded tmpfs", mnt)
print("probe-finished")
""" % ([str(f) for f in files], str(self.spool), pwd.getpwuid(os.getuid()).pw_dir,
       listener.getsockname()[1], int(self.upstream.url.rsplit(":", 1)[1]), abstract_name)
        self.write_bin("codex", probe)
        ro = self.submit()
        self.serve()
        result = self.done(ro)["result"]
        self.assertIn("probe-finished", result)
        self.assertNotIn("LEAK", result)
        self.write_bin("codex", "#!/bin/sh\ncat >/dev/null\necho made > /work/written && echo wrote\n")
        rw = self.submit(scope=str(self.target / "work" / "other") + ":rw", **{"class": "repo-check"})
        self.serve()
        self.assertIn("wrote", self.done(rw)["result"])

    def test_broker_forwards_only_this_jobs_allowlisted_requests_within_budget(self):
        # Without the broker's checks a job could reach any endpoint, reuse
        # another token, or spend without limit; without the swap the real
        # key would have to be inside the sandbox.
        self.write_conf(broker_budget={"max_requests": 3})
        probe = r"""#!/usr/bin/python3
import json, os, sys, urllib.request, urllib.error
sys.stdin.read()
tok = os.environ["YGG_ASK_BROKER_TOKEN"]
def call(method, path, token=tok, body=b"{}"):
    req = urllib.request.Request("http://127.0.0.1:18080" + path, data=body if method == "POST" else None,
                                 method=method, headers={"authorization": "Bearer " + token,
                                                         "content-type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, r.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()
print("ok", call("POST", "/v1/responses", body=b'{"input":"hi"}'))
print("wrongtoken", call("POST", "/v1/responses", token="guess")[0])
print("files", call("POST", "/v1/files")[0])
print("messages", call("POST", "/v1/messages")[0])
print("models", call("GET", "/v1/models")[0])
print("third", call("POST", "/v1/responses")[0])
print("fourth", call("POST", "/v1/responses")[0])
"""
        self.write_bin("codex", probe)
        receipt = self.submit()
        self.serve()
        d = self.done(receipt)
        lines = dict(x.split(" ", 1) for x in d["result"].splitlines())
        self.assertIn("200", lines["ok"])
        self.assertIn('"stub": "upstream"', lines["ok"])
        self.assertEqual((lines["wrongtoken"], lines["files"], lines["messages"]), ("401", "404", "404"))
        self.assertEqual((lines["models"], lines["third"], lines["fourth"]), ("200", "200", "429"))
        self.assertEqual([s["path"] for s in self.upstream.seen], ["/v1/responses", "/v1/models", "/v1/responses"])
        first = {k.lower(): v for k, v in self.upstream.seen[0]["headers"].items()}
        self.assertEqual(first["authorization"], "Bearer " + OPENAI_KEY)
        self.assertEqual(self.upstream.seen[0]["body"], '{"input":"hi"}')
        self.assertEqual(d["broker"]["requests"], 3)
        self.assertEqual(list((self.target / ".ygg" / "ask" / "run").glob("*.sock")), [])   # ended with the job

    def test_claude_broker_swaps_the_api_key_header(self):
        probe = r"""#!/usr/bin/python3
import os, sys, urllib.request
sys.stdin.read()
req = urllib.request.Request(os.environ["ANTHROPIC_BASE_URL"] + "/v1/messages?beta=true", data=b"{}",
                             method="POST", headers={"x-api-key": os.environ["ANTHROPIC_API_KEY"],
                                                     "anthropic-version": "2023-06-01"})
print(urllib.request.urlopen(req, timeout=10).status)
"""
        self.write_bin("claude", probe)
        receipt = self.submit(harness="claude")
        self.serve()
        self.assertEqual(self.done(receipt)["result"].strip(), "200")
        h = {k.lower(): v for k, v in self.upstream.seen[0]["headers"].items()}
        self.assertEqual((h["x-api-key"], h["anthropic-version"]), (ANTHROPIC_KEY, "2023-06-01"))
        self.assertEqual(self.upstream.seen[0]["path"], "/v1/messages?beta=true")

    def test_broker_expires_and_refuses_after_close(self):
        mod = load_module(self.tool)
        sock = self.base / "b.sock"
        b = mod.Broker(sock, "codex", OPENAI_KEY, self.upstream.url, None, time.time() - 1)

        def post():
            s = socket.socket(socket.AF_UNIX)
            s.connect(str(sock))
            s.sendall(("POST /v1/responses HTTP/1.1\r\nauthorization: Bearer %s\r\ncontent-length: 2\r\n\r\n{}"
                       % b.token).encode())
            data = s.recv(4096)
            s.close()
            return data
        self.assertIn(b" 403 ", post())
        b.close()
        self.assertFalse(sock.exists())
        with self.assertRaises(OSError):
            post()
        self.assertEqual(self.upstream.seen, [])

    def test_harness_not_offered_at_launch_is_blocked(self):
        receipt = self.submit()
        (self.target / ".ygg" / "ask" / "credentials" / "openai.key").unlink()
        self.serve()
        self.assertEqual(self.done(receipt)["status"], "blocked")
        self.assertIn("codex is not offered", self.done(receipt)["reason"])

    def test_scope_with_a_socket_or_nested_mount_is_not_served(self):
        # bubblewrap binds recursively; without the hazard check a nested
        # mount would come along into /work, and a socket would let a job
        # reach a host service through a read-only bind.
        s = socket.socket(socket.AF_UNIX)
        s.bind(str(self.repo / "sub" / "service.sock"))
        self.addCleanup(s.close)
        receipt = self.submit()
        self.serve()
        self.assertIn("contains a socket", self.done(receipt)["reason"])
        mod = load_module(SKILL / "ygg_ask_policy.py")
        fd = os.open(str(self.target / "work" / "other"), os.O_RDONLY | os.O_DIRECTORY)
        try:
            fake = "36 35 0:40 / %s/work/other/mnt rw - tmpfs tmpfs rw\n" % self.target
            self.assertIn("nested inside the scope", mod.scope_hazards(fd, mountinfo=fake))
            self.assertIsNone(mod.scope_hazards(fd, mountinfo="36 35 0:40 / /elsewhere rw - tmpfs tmpfs rw\n"))
        finally:
            os.close(fd)

    def test_records_not_written_by_the_gateway_account_are_dropped(self):
        # Without the ownership check anyone who can write the inbox can
        # queue work under a grant they do not hold.
        receipt = self.submit()
        self.write_conf(gateway_uid=os.getuid() + 1)
        out = self.serve()
        self.assertEqual(out["served"], [])
        self.assertEqual(out["dropped"], [{"file": receipt + ".json", "reason": "not written by the gateway account"}])

    def test_revoke_or_regrant_between_submit_and_serve_is_refused(self):
        receipt = self.submit()
        self.assertEqual(self.run_tool("fleet-revoke", "helper-agent").returncode, 0)
        self.assertEqual(self.serve()["served"], [{"receipt": receipt, "status": "refused-by-grant"}])
        self.assertEqual(self.grant().returncode, 0)
        second = self.submit()
        self.assertEqual(self.grant().returncode, 0)
        self.serve()
        self.assertIn("grant changed since admission", self.done(second)["reason"])

    def test_revoke_racing_the_launch_is_serialized_by_the_lifecycle_lock(self):
        import fcntl
        receipt = self.submit()
        lock = os.open(str(self.spool / "lock" / "lifecycle.lock"), os.O_RDONLY)
        fcntl.flock(lock, fcntl.LOCK_EX)
        proc = subprocess.Popen([sys.executable, "-B", str(self.tool), "serve", "--once"],
                                env=self.env(self.target), stdout=subprocess.PIPE, text=True)
        for _ in range(200):
            if (self.spool / "work" / (receipt + ".json")).exists():
                break
            time.sleep(0.05)
        time.sleep(0.3)
        self.assertIsNone(proc.poll())
        self.gfile().unlink()
        os.close(lock)
        out = json.loads(proc.communicate(timeout=60)[0])
        self.assertEqual(out["served"], [{"receipt": receipt, "status": "refused-by-grant"}])

    def test_scope_replaced_by_a_symlink_after_grant_is_blocked(self):
        receipt = self.submit()
        self.repo.rename(self.target / "work" / "repo-was")
        (self.target / "work" / "repo").symlink_to(self.target / "work" / "other")
        self.serve()
        self.assertIn("scope changed", self.done(receipt)["reason"])
        (self.target / "work" / "repo").unlink()
        (self.target / "work" / "repo-was").rename(self.repo)
        beneath = self.submit()
        shutil.rmtree(self.repo / "sub")
        (self.repo / "sub").symlink_to(self.target / "work" / "other")
        self.serve()
        self.assertIn("without following links", self.done(beneath)["reason"])

    def test_concurrent_serve_processes_each_request_once(self):
        receipts = {self.submit(), self.submit()}
        self.write_bin("codex", "#!/bin/sh\ncat >/dev/null\nsleep 1\necho slow\n")
        cmd = [sys.executable, "-B", str(self.tool), "serve", "--once"]
        procs = [subprocess.Popen(cmd, env=self.env(self.target), stdout=subprocess.PIPE, text=True)
                 for _ in range(3)]
        outs = [json.loads(p.communicate(timeout=60)[0]) for p in procs]
        self.assertEqual(sorted(x["receipt"] for o in outs for x in o["served"]), sorted(receipts))
        self.assertEqual(sorted(e["receipt"] for e in self.served_events()), sorted(receipts))
        self.assertGreaterEqual(sum(1 for o in outs if o["busy"]), 1)

    def test_crash_recovery_preserves_completions(self):
        finished, running = self.submit(), self.submit()
        for r in (finished, running):
            os.rename(self.spool / "inbox" / (r + ".json"), self.spool / "work" / (r + ".json"))
        published = json.dumps({"receipt": finished, "caller": "helper-agent", "status": "done", "result": "kept"})
        (self.spool / "done" / (finished + ".json")).write_text(published)
        out = self.serve()
        self.assertEqual(out["served"], [{"receipt": running, "status": "blocked"}])
        self.assertEqual((self.spool / "done" / (finished + ".json")).read_text(), published)
        self.assertIn("interrupted", self.done(running)["reason"])

    def test_output_is_capped_hashed_and_escaped(self):
        self.write_bin("codex", "#!/bin/sh\ncat >/dev/null\nprintf 'evil \\033]0;title\\007 \\342\\200\\256rtl ok\\n'\n"
                                "head -c 300000 /dev/zero\n")
        big = self.submit()
        self.write_bin("claude", "#!/bin/sh\ncat >/dev/null\nhead -c 17000000 /dev/zero\n")
        huge = self.submit(harness="claude")
        self.serve()
        d = self.done(big)
        self.assertTrue(d["truncated"])
        self.assertLessEqual(len(d["result"].encode()), 65536)
        self.assertIn("output exceeded", self.done(huge)["reason"])
        reply = self.gateway("result " + big)[1]
        self.assertLessEqual(len(json.dumps(reply, sort_keys=True).encode()), 262144)
        r = self.caller("ask", "--result", "buildbox", big, "--key", str(self.key), "--known-hosts",
                        str(self.known_hosts))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("\x1b", r.stdout)
        self.assertNotIn("\u202e", r.stdout)
        self.assertIn("\\x1b]0;title\\x07", r.stdout)
        self.assertIn("\\u202ertl", r.stdout)

    def test_board_mirror_is_one_line_and_best_effort(self):
        receipt = self.submit()
        self.serve("--board", "audit-demo")
        log = self.logs["board"].read_text().splitlines()
        self.assertEqual(len(log), 1)
        self.assertIn(receipt, log[0])
        second = self.submit()
        self.serve("--board", "audit-demo", FAKE_BOARD_RC="1")
        self.assertEqual(self.done(second)["status"], "done")
        self.assertFalse(self.done(second)["mirrored"])


class CallerTests(AskBase):
    def test_end_to_end_with_a_per_call_ssh_config(self):
        self.assertEqual(self.grant().returncode, 0)
        task = self.caller_home / "task.md"
        task.write_text("Summarise the repository layout.")
        r = self.caller("ask", "buildbox:codex", "--task-file", str(task), "--scope", str(self.repo),
                        "--key", str(self.key), "--known-hosts", str(self.known_hosts), "--json")
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        reply = json.loads(r.stdout)
        self.assertEqual((reply["status"], reply["transport"]), ("queued", "known-hosts-file"))
        sent = json.loads(self.logs["ssh"].read_text().splitlines()[-1])
        cfg = sent["config"]
        self.assertEqual(cfg["IdentityFile"], [str(self.key)])
        for k, v in (("IdentitiesOnly", "yes"), ("ControlPath", "none"), ("ControlMaster", "no"),
                     ("IdentityAgent", "none"), ("User", "yggask"), ("StrictHostKeyChecking", "yes"),
                     ("GlobalKnownHostsFile", "/dev/null")):
            self.assertEqual(cfg[k], [v], k)
        self.assertEqual(sent["known_hosts"], self.known_hosts.read_text())
        self.assertEqual(list((self.caller_home / ".ygg" / "ask" / "ssh").iterdir()), [])   # nothing left behind
        self.run_tool("fleet-revoke", "helper-agent")
        r = self.caller("ask", "--result", "buildbox", reply["receipt"], "--key", str(self.key),
                        "--known-hosts", str(self.known_hosts))
        self.assertEqual(r.returncode, 3)
        self.assertIn("Permission denied", r.stderr)

    def test_concurrent_callers_never_share_a_config(self):
        # Two callers with different keys in one home: without per-call
        # configs one call could run with the other's key.
        (self.caller_home / "other").write_text("not a real private key\n")
        (self.caller_home / "other.pub").write_text(fake_pubkey("other"))
        task = self.caller_home / "t.md"
        task.write_text("Read the README.")
        keys = [self.key, self.caller_home / "other"] * 4
        procs = [subprocess.Popen([sys.executable, "-B", str(SKILL / "ygg-ask.py"), "ask", "buildbox:codex",
                                   "--task-file", str(task), "--scope", str(self.repo), "--key", str(k),
                                   "--known-hosts", str(self.known_hosts), "--json"],
                                  env=self.env(self.caller_home, FAKE_SSH_FLOOD="10"), stdout=subprocess.DEVNULL,
                                  stderr=subprocess.DEVNULL) for k in keys]
        for p in procs:
            p.wait(timeout=60)
        logged = [json.loads(x) for x in self.logs["ssh"].read_text().splitlines()]
        self.assertEqual(len(logged), len(keys))
        self.assertEqual(sorted(x["config"]["IdentityFile"][0] for x in logged), sorted(str(k) for k in keys))
        self.assertEqual(len({x["argv"][1] for x in logged}), len(keys))           # a config per call

    def test_flooding_peer_is_cut_off(self):
        r = self.caller("ask", "--result", "buildbox", "0" * 32, "--key", str(self.key), "--known-hosts",
                        str(self.known_hosts), FAKE_SSH_FLOOD=str(1 << 20))
        self.assertEqual(r.returncode, 3)
        self.assertIn("exceeds the reply limit", r.stderr)

    def test_trust_is_never_ambient(self):
        # Without --known-hosts or enrollment the call is refused; a copy of
        # the tool without the fleet registry beside it refuses outright
        # instead of falling back to the user's known_hosts.
        r = self.caller("ask", "--result", "buildbox", "0" * 32, "--key", str(self.key))
        self.assertIn("not enrolled", r.stderr)
        r = self.run_tool("ask", "--result", "buildbox", "0" * 32, "--key", str(self.key), "--known-hosts",
                          str(self.known_hosts), home=self.caller_home)
        self.assertIn("registry module is unavailable", r.stderr)
        self.assertFalse(self.logs["ssh"].exists())

    def _enroll(self, with_pin):
        import ygg_v1
        fp = ygg_v1.fleet_paths(self.caller_home / ".ygg")
        fp["known_hosts"].mkdir(parents=True)
        pin_line = "buildbox.example.test " + " ".join(fake_pubkey().split()[:2])
        pin = ygg_v1.parse_pinned_key(pin_line)
        doc = {"schema_version": 1, "last_tx_id": "",
               "self": {"name": "laptop", "host_id": "", "root_id": "", "contract_hash": ygg_v1.contract_hash()},
               "hosts": {"buildbox": {"ssh_target": "builder@buildbox.example.test", "ssh_login": "builder",
                                      "host_id": "host-b-id", "root_id": "root-b-id", "transport": "ssh",
                                      "host_key_fingerprint": pin["fingerprint"],
                                      "host_key_algorithm": pin["algorithm"]}}}
        fp["hosts"].write_text(json.dumps(doc))
        if with_pin:
            (fp["known_hosts"] / "buildbox.pub").write_text(pin_line + "\n")
        return pin_line

    def test_enrolled_host_without_its_pin_is_refused(self):
        self._enroll(with_pin=False)
        r = self.caller("ask", "--result", "buildbox", "0" * 32, "--key", str(self.key), "--known-hosts",
                        str(self.known_hosts))
        self.assertIn("pinned host key is missing or invalid", r.stderr)
        self.assertFalse(self.logs["ssh"].exists())

    def test_enrolled_host_uses_a_private_copy_of_its_pin(self):
        pin_line = self._enroll(with_pin=True)
        self.caller("ask", "--result", "buildbox", "0" * 32, "--key", str(self.key))
        sent = json.loads(self.logs["ssh"].read_text().splitlines()[-1])
        self.assertEqual(sent["config"]["HostName"], ["buildbox.example.test"])
        self.assertEqual(sent["config"]["HostKeyAlgorithms"], ["ssh-ed25519"])
        self.assertEqual(sent["known_hosts"].split(), pin_line.split())
        self.assertIn("/.ygg/ask/ssh/call-", sent["config"]["UserKnownHostsFile"][0])

    def test_shortcuts_generated_and_pruned(self):
        dots = self.caller_home / ".ygg" / "dots"
        r = self.caller("ask", "shortcuts", "--pairs", "buildbox:claude,buildbox:codex,laptop:codex",
                        "--key", str(self.key), "--ygg-bin", "/opt/example/ygg", "--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(sorted(p.name for p in dots.iterdir()), ["claude-buildbox", "codex-buildbox", "codex-laptop"])
        (dots / "my-notes").write_text("#!/bin/sh\necho mine\n")
        out = json.loads(self.caller("ask", "shortcuts", "--pairs", "buildbox:codex", "--key", str(self.key),
                                     "--ygg-bin", "/opt/example/ygg", "--json").stdout)
        self.assertEqual(sorted(out["pruned"]), ["claude-buildbox", "codex-laptop"])
        self.assertEqual(sorted(p.name for p in dots.iterdir()), ["codex-buildbox", "my-notes"])

    def test_printable_escapes_controls_and_bidi(self):
        mod = load_module(SKILL / "ygg-ask.py")
        self.assertEqual(mod.printable("a\x1b[2Jb\u202ec\u2066d\u200be\n\tf"), "a\\x1b[2Jb\\u202ec\\u2066d\\u200be\n\tf")
        self.assertEqual(mod._field("x\x1b", mod.STATUS), "?")
        self.assertEqual(mod._field(12, kind=int), "12")
        self.assertEqual(mod._field("12", kind=int), "?")


class FakeOps:
    """Privileged operations under a temporary prefix: ownership is recorded,
    accounts are simulated, and sshd -T is the REAL binary on a fixture."""

    def __init__(self, prefix, sshd_main, account_shell="/bin/sh", bad_effective=None):
        self.root_uid, self.root_gid, self.chain_floor = os.getuid(), os.getgid(), str(prefix)
        self.owned, self.calls = {}, []
        self.accounts = {}
        self.sshd_main, self.bad_effective = sshd_main, bad_effective
        self.account_shell = account_shell
        self.prefix = prefix

    def ownership(self, st):
        return self.owned.get((st.st_dev, st.st_ino), (st.st_uid, st.st_gid))

    def fchown(self, fd, uid, gid):
        st = os.fstat(fd)
        self.owned[(st.st_dev, st.st_ino)] = (uid, gid)

    def user(self, name):
        if name == "owner-login":
            return {"uid": os.getuid(), "gid": os.getgid(), "home": str(self.prefix / "home" / "owner"),
                    "shell": "/bin/sh", "groups": [], "password": "*"}
        return self.accounts.get(name)

    def group_gid(self, name):
        return 64999 if name in self.accounts else None

    def useradd(self, conf):
        self.calls.append("useradd")
        self.accounts[conf["account"]] = {"uid": 999, "gid": 64999, "home": conf["spool"] + "/home",
                                          "shell": self.account_shell, "groups": [], "password": "*"}

    def userdel(self, conf):
        self.calls.append("userdel")
        self.accounts.pop(conf["account"], None)

    def sshd_test(self):
        self.calls.append("sshd -t")

    def sshd_T(self, ctx):
        r = subprocess.run([SSHD, "-T", "-f", str(self.sshd_main), "-C", ctx], capture_output=True, text=True)
        if r.returncode != 0:
            raise AssertionError(r.stderr)
        return r.stdout + (self.bad_effective or "")

    def visudo_check(self, path):
        self.calls.append("visudo")
        if b"NOPASSWD: sha256:" not in Path(path).read_bytes():
            raise AssertionError("unexpected sudoers")

    def reload_sshd(self):
        self.calls.append("reload")


@unittest.skipUnless(SSHD, "OpenSSH's sshd is required to parse fixture configurations")
class SetupTests(unittest.TestCase):
    """Setup under a temp prefix. `--apply` against the real host is never run."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.prefix = Path(self._tmp.name) / "root"
        for d in ("var/lib", "etc/ssh/sshd_config.d", "etc/sudoers.d", "etc/ygg-ask", "usr/local/lib",
                  "home/owner"):
            (self.prefix / d).mkdir(parents=True)
        for d in [self.prefix] + list(self.prefix.rglob("*")):
            d.chmod(0o755)
        hk = Path(self._tmp.name) / "hostkey"
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(hk)], check=True,
                       stdout=subprocess.DEVNULL)
        self.main = Path(self._tmp.name) / "sshd_config"
        self.mod = load_module(SKILL / "ygg-ask.py")
        p = self.prefix
        self.conf = dict(self.mod.DEFAULTS, spool=str(p / "var/lib/ygg-ask"), keys_file=str(p / "etc/ygg-ask/keys/yggask"),
                         lib_dir=str(p / "usr/local/lib/ygg-ask"), sshd_dropin=str(p / "etc/ssh/sshd_config.d/ygg-ask.conf"),
                         sudoers=str(p / "etc/sudoers.d/ygg-ask"), owner="owner-login", owner_home=str(p / "home/owner"))
        self.write_main("")
        self.hk = hk

    def write_main(self, before, after=""):
        self.main.write_text("HostKey %s\nAcceptEnv LANG LC_*\n%sInclude %s/*.conf\n%s" % (
            Path(self._tmp.name) / "hostkey", before, Path(self.conf["sshd_dropin"]).parent, after))

    def ops(self, **kw):
        return FakeOps(self.prefix, self.main, **kw)

    def test_dry_run_changes_nothing_and_writes_the_match_block(self):
        with tempfile.TemporaryDirectory() as tmp:
            conf = Path(tmp) / "c.json"
            conf.write_text(json.dumps(self.conf))
            snippet = Path(tmp) / "snippet.conf"
            r = subprocess.run([sys.executable, "-B", str(SKILL / "ygg-ask.py"), "fleet-setup", "--snippet-out",
                                str(snippet), "--json"], env=dict(os.environ, YGG_ASK_CONF=str(conf)),
                               capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stderr)
            out = json.loads(r.stdout)
            self.assertFalse(out["applied"])
            self.assertEqual(sorted(str(x.relative_to(self.prefix)) for x in self.prefix.rglob("*")),
                             sorted(["var", "var/lib", "etc", "etc/ssh", "etc/ssh/sshd_config.d", "etc/sudoers.d",
                                     "etc/ygg-ask", "usr", "usr/local", "usr/local/lib", "home", "home/owner"]))
            text = snippet.read_text()
            lines = [x.strip() for x in text.splitlines() if x.strip() and not x.startswith("#")]
            self.assertEqual(lines[0], "Match User yggask")
            for want in ("ForceCommand /usr/bin/python3 -I -S %s/ygg-ask.py gateway" % self.conf["lib_dir"],
                         "ExposeAuthInfo yes", "TrustedUserCAKeys none", "AuthorizedPrincipalsFile none",
                         "DisableForwarding yes", "PermitTTY no", "PermitUserRC no"):
                self.assertIn(want, lines)

    def test_real_sshd_effective_configuration_is_checked_in_every_context(self):
        # The check runs over real `sshd -T` output, which prints CamelCase
        # keywords. Without per-context checks, an earlier Match on an
        # address or port would slip past; without the AcceptEnv allowlist a
        # loader variable would be accepted.
        Path(self.conf["sshd_dropin"]).write_text(self.mod.sshd_snippet(self.conf))
        run = self.ops().sshd_T
        self.assertIn("ForceCommand ", run("user=yggask,host=h,addr=127.0.0.1"))
        self.assertEqual(self.mod.verify_effective(self.conf, run), [])
        cases = {"AcceptEnv LD_PRELOAD\n": "acceptenv lets the client set LD_PRELOAD",
                 "AcceptEnv *\n": "acceptenv lets the client set *",
                 "PermitUserEnvironment yes\n": "permituserenvironment",
                 "Match Address 198.51.100.0/24\n    TrustedUserCAKeys %s.pub\nMatch all\n" % self.hk:
                     "trustedusercakeys",
                 "Match Address 192.0.2.0/24\n    PermitTTY yes\n    AllowTcpForwarding yes\nMatch all\n": "192.0.2.10",
                 "Match LocalPort 2222\n    ForceCommand /bin/sh\nMatch all\n": "lport=2222"}
        for before, needle in cases.items():
            self.write_main(before)
            bad = self.mod.verify_effective(self.conf, run)
            self.assertTrue(any(needle in b for b in bad), (before, bad[:3]))
        self.write_main("Match Address 192.0.2.0/24\n    PermitTTY yes\nMatch all\n")
        bad = self.mod.verify_effective(self.conf, run)
        self.assertTrue(bad and all("addr=192.0.2.10" in b for b in bad), bad)

    def test_apply_is_idempotent_and_publishes_a_digest_pinned_sudoers_rule(self):
        ops = self.ops()
        changed = self.mod.setup_apply(self.conf, "owner-login", ops)
        self.assertIn("account yggask", changed)
        self.assertEqual(ops.calls.count("reload"), 1)
        lib = Path(self.conf["lib_dir"])
        wrapper = (lib / "ygg-ask-keys-sync").read_bytes()
        rule = Path(self.conf["sudoers"]).read_text()
        self.assertEqual(rule, 'owner-login ALL=(root) NOPASSWD: sha256:%s %s/ygg-ask-keys-sync ""\n' % (
            hashlib.sha256(wrapper).hexdigest(), lib))
        self.assertEqual(stat.S_IMODE(Path(self.conf["sudoers"]).stat().st_mode), 0o440)
        stored = json.loads((lib / "ygg-ask-system.json").read_text())
        self.assertEqual((stored["gateway_uid"], stored["owner"]), (999, "owner-login"))
        spool = Path(self.conf["spool"])
        inbox = spool / "inbox"
        st = inbox.stat()
        self.assertEqual(ops.ownership(st), (os.getuid(), 64999))      # the account's own group
        self.assertEqual(stat.S_IMODE(st.st_mode), 0o2770)
        self.assertEqual(ops.ownership((spool / "lock" / "lifecycle.lock").stat()), (os.getuid(), os.getgid()))
        again = self.mod.setup_apply(self.conf, "owner-login", ops)
        self.assertEqual(again, [])
        self.assertEqual(ops.calls.count("reload"), 1)
        self.assertEqual(ops.calls.count("useradd"), 1)

    def test_failed_validation_rolls_everything_back(self):
        # Without the transaction a failed check leaves new code, a new
        # sudoers rule and the account behind, and loses the old drop-in.
        dropin = Path(self.conf["sshd_dropin"])
        dropin.write_text("# a drop-in that was here before\n")
        before = sorted(str(x) for x in self.prefix.rglob("*"))
        ops = self.ops(bad_effective="AcceptEnv LD_PRELOAD\n")
        with self.assertRaises(self.mod.Refused) as ctx:
            self.mod.setup_apply(self.conf, "owner-login", ops)
        self.assertIn("unsafe", str(ctx.exception))
        self.assertEqual(dropin.read_text(), "# a drop-in that was here before\n")
        self.assertEqual(sorted(str(x) for x in self.prefix.rglob("*")), before)
        self.assertEqual(ops.calls[-1], "userdel")
        self.assertNotIn("reload", ops.calls)

    def test_setup_never_follows_links_or_trusts_writable_ancestors(self):
        # Without no-follow opens a planted link redirects root's writes to
        # another file; without the ancestor check a grantee-writable
        # directory above the code could swap what sudo runs.
        victim = Path(self._tmp.name) / "victim"
        victim.write_text("do not touch\n")
        lockdir = Path(self.conf["spool"]) / "lock"
        lockdir.mkdir(parents=True)
        (lockdir / "lifecycle.lock").symlink_to(victim)
        with self.assertRaises(self.mod.Refused) as ctx:
            self.mod.setup_apply(self.conf, "owner-login", self.ops())
        self.assertIn("a link or special file", str(ctx.exception))
        self.assertEqual(victim.read_text(), "do not touch\n")
        shutil.rmtree(Path(self.conf["spool"]))
        (self.prefix / "usr" / "local").chmod(0o777)
        with self.assertRaises(self.mod.Refused) as ctx:
            self.mod.setup_apply(self.conf, "owner-login", self.ops())
        self.assertIn("not group- or world-writable", str(ctx.exception))
        self.assertFalse(Path(self.conf["spool"]).exists())

    def test_existing_account_is_verified_before_reuse(self):
        ops = self.ops(account_shell="/bin/bash")
        ops.useradd(self.conf)
        with self.assertRaises(self.mod.Refused) as ctx:
            self.mod.setup_apply(self.conf, "owner-login", ops)
        self.assertIn("shell is /bin/bash", str(ctx.exception))


class RegistrationTests(unittest.TestCase):
    def test_verbs_are_registered_in_the_router_and_the_shipment(self):
        import ygg_command_tree as tree
        path, _, rest = tree.parse(["ask", "buildbox:claude", "--task-file", "t.md", "--scope", "/srv/x"])
        self.assertEqual((path, tree.TREE[path].legacy), (("ask",), ("ygg-ask.py",)))
        for word in ("grant", "revoke", "grants", "setup"):
            path, _, _ = tree.parse(["fleet", word])
            self.assertEqual(tree.TREE[path].legacy, ("ygg-ask.py", "fleet-" + word))
        self.assertEqual((SKILL / "commands.json").read_bytes(),
                         (REPO / "tools/swarmharness/introspection/commands.json").read_bytes())
        spec = json.loads((SKILL / "ygg-verbs.json").read_text())
        self.assertIn("ygg-ask.py", spec["tier_base"])
        self.assertIn("ygg_ask_policy.py", spec["tier_data"])

    def test_fresh_install_routes_and_service_start(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            (home / "work").mkdir(parents=True)
            creds = home / ".ygg" / "ask" / "credentials"
            creds.mkdir(parents=True)
            (creds / "openai.key").write_text(OPENAI_KEY + "\n")
            (creds / "openai.key").chmod(0o600)
            env = {k: v for k, v in os.environ.items() if not k.startswith(("YGG_", "SSH_"))}
            env.update(HOME=str(home), YGG_DISPERSE_YGGTERM=str(home / ".yggterm"),
                       YGG_DISPERSE_LOCALBIN=str(home / ".local" / "bin"), PATH="/usr/bin:/bin")
            r = subprocess.run([sys.executable, str(SKILL / "ygg-disperse.py"), "install", "--json"],
                               env=env, capture_output=True, text=True, timeout=120)
            self.assertEqual(r.returncode, 0, r.stderr)
            installed = home / ".yggterm" / "bin" / "ygg"
            conf = Path(tmp) / "system.json"
            conf.write_text(json.dumps({"spool": str(Path(tmp) / "spool"), "keys_file": str(Path(tmp) / "keys"),
                                        "owner_home": str(home)}))
            env.update(YGG_ASK_CONF=str(conf), YGG_BIN_DIR=str(installed))
            router = home / ".local" / "bin" / "ygg"

            def ygg(*words):
                return subprocess.run([str(router), *words], env=env, capture_output=True, text=True, timeout=60)
            r = ygg("fleet", "grant", "helper-agent", "--harness", "codex", "--class", "read", "--scope",
                    str(home / "work") + ":ro", "--expires", "1d", "--json")
            self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
            self.assertEqual(json.loads(ygg("fleet", "grants", "--json").stdout)["grants"][0]["caller"],
                             "helper-agent")
            self.assertEqual(ygg("fleet", "revoke", "helper-agent").returncode, 0)
            self.assertEqual(json.loads(ygg("fleet", "setup", "--json").stdout)["applied"], False)
            r = ygg("ask", "shortcuts", "--pairs", "buildbox:codex", "--key", str(home / "k"), "--json")
            self.assertEqual(json.loads(r.stdout)["written"], ["codex-buildbox"])
            unit = (SKILL / "systemd" / "ygg-ask-serve.service").read_text()
            exec_start = [x for x in unit.splitlines() if x.startswith("ExecStart=")][0][len("ExecStart="):]
            argv = exec_start.replace("%h", str(home)).split()
            self.assertTrue(Path(argv[2]).is_file(), argv)
            r = subprocess.run(argv, env=env, capture_output=True, text=True, timeout=60)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual(json.loads(r.stdout)["served"], [])


if __name__ == "__main__":
    unittest.main()
