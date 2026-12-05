"""ygg ask: grants, the forced-command gateway, the sandboxed watcher, the caller.

Every test runs in throwaway directories: an owner HOME, a caller HOME, a
spool, a key file and an installed "lib" copy of the tool with its system
configuration beside it, exactly as `ygg fleet setup --apply` would lay it
out (without root, an account or sshd). The stub `ssh` behaves like sshd with
the setup's Match block: it authenticates the caller key against the managed
key file, then runs the ForceCommand with SSH_ORIGINAL_COMMAND and an
ExposeAuthInfo file. The watcher's sandbox is REAL bubblewrap; the harnesses
are stub scripts that run inside it and report only through their output.
Host and caller names are invented (buildbox, helper-agent).

Each test states, in a comment, what it would observe if its feature were
removed; those mutations were also run by hand while writing them.
"""
import base64
import json
import os
import pwd
import secrets
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

SKILL = Path(__file__).resolve().parents[1]
REPO = SKILL.parents[2]
sys.path.insert(0, str(SKILL))
HAVE_BWRAP = shutil.which("bwrap") is not None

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
    fh.write(json.dumps({"argv": args, "host": host, "command": command, "config": settings}) + "\n")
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

# Runs INSIDE the sandbox: reports argv, cwd and environment through stdout.
FAKE_HARNESS = r'''#!/bin/sh
prompt=$(cat)
case "$prompt" in
  *please-decline*) echo "DECLINED: not doing that"; exit 0 ;;
esac
echo "argv: $(basename "$0") $*"
echo "cwd: $(pwd)"
echo "home: $HOME"
echo "envkeys: $(env | cut -d= -f1 | sort | tr '\n' ' ')"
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
        self.repo = self.target / "work" / "repo"
        (self.repo / "sub").mkdir(parents=True)
        (self.target / "work" / "other").mkdir()
        (self.target / "work" / "other" / "secret.txt").write_text("outside-scope\n")
        (self.target / "owner-secret.txt").write_text("owner-home\n")
        for d in ("grants", "inbox", "work", "done", "audit"):   # what setup --apply creates
            (self.spool / d).mkdir(parents=True)
        for name in ("ygg-ask.py", "ygg_ask_policy.py"):
            shutil.copy2(SKILL / name, self.lib / name)
        self.conf = {"spool": str(self.spool), "keys_file": str(self.keys_file), "lib_dir": str(self.lib),
                     "python": sys.executable, "account": "yggask", "owner": pwd.getpwuid(os.getuid()).pw_name,
                     "owner_home": str(self.target), "sshd_dropin": str(self.base / "etc" / "sshd-ygg-ask.conf"),
                     "sudoers": str(self.base / "etc" / "sudoers-ygg-ask")}
        (self.lib / "ygg-ask-system.json").write_text(json.dumps(self.conf))
        self.tool = self.lib / "ygg-ask.py"
        for name, body in (("ssh", FAKE_SSH), ("claude", FAKE_HARNESS), ("codex", FAKE_HARNESS),
                           ("msgboard", FAKE_MSGBOARD)):
            (self.bin / name).write_text(body)
            (self.bin / name).chmod(0o755)
        self.key = self.caller_home / "id_helper"
        self.key.write_text("not a real private key\n")
        (self.caller_home / "id_helper.pub").write_text(fake_pubkey())
        self.logs = {n: self.base / (n + ".log") for n in ("ssh", "board")}

    def tearDown(self):
        self._tmp.cleanup()

    def env(self, home, **extra):
        env = {k: v for k, v in os.environ.items()
               if not k.startswith(("YGG_", "SSH_", "FAKE_")) and k not in ("XDG_CONFIG_HOME",)}
        env.update(HOME=str(home), PATH=str(self.bin) + ":/usr/bin:/bin",
                   FAKE_SSH_LOG=str(self.logs["ssh"]), FAKE_BOARD_LOG=str(self.logs["board"]),
                   FAKE_KEYS_FILE=str(self.keys_file),
                   FAKE_FORCE_COMMAND="%s -I -S %s gateway" % (sys.executable, self.tool))
        env.update(extra)
        return env

    def run_tool(self, *args, home=None, stdin=None, **extra):
        return subprocess.run([sys.executable, "-B", str(self.tool), *args], input=stdin,
                              env=self.env(home or self.target, **extra), capture_output=True, text=True,
                              timeout=120)

    def grant(self, *more, caller="helper-agent", scope=None, pub="id_helper.pub", key=True):
        args = ["fleet-grant", caller, "--harness", "claude,codex", "--class", "read,repo-check",
                "--expires", "30d", "--json", *more]
        for s in ([scope] if isinstance(scope, str) else scope) or [str(self.repo) + ":ro"]:
            args += ["--scope", s]
        if key:
            args += ["--key", str(self.caller_home / pub)]
        return self.run_tool(*args)

    def gfile(self, caller="helper-agent"):
        return self.spool / "grants" / (caller + ".json")

    def gateway(self, command, stdin="", pub="id_helper.pub", auth=None):
        authf = self.base / ("auth-" + secrets.token_hex(4))
        if auth is None:
            t, b = (self.caller_home / pub).read_text().split()[:2]
            auth = "publickey %s %s\n" % (t, b)
        authf.write_text(auth)
        r = subprocess.run([sys.executable, "-I", "-S", str(self.tool), "gateway"], input=stdin,
                           env={"SSH_ORIGINAL_COMMAND": command, "SSH_USER_AUTH": str(authf),
                                "PATH": "/usr/bin:/bin"}, capture_output=True, text=True, timeout=60)
        return r.returncode, json.loads(r.stdout)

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
        d = self.spool / "inbox"
        return sorted(p.name for p in d.glob("*.json")) if d.is_dir() else []

    def served_events(self):
        p = self.target / ".ygg" / "ask" / "ledger.jsonl"
        return [json.loads(x) for x in p.read_text().splitlines()] if p.exists() else []


class GrantTests(AskBase):
    def test_grant_revoke_expiry_generations_and_never_grantable_classes(self):
        # Without the never-grantable set `--class mail` reads "unknown";
        # without generations a regrant reuses the number queued requests
        # carry; without a fresh principal after revoke, old receipts
        # would follow the name to its next holder.
        r = self.grant()
        self.assertEqual(r.returncode, 0, r.stderr)
        g = json.loads(self.gfile().read_text())
        self.assertEqual(stat.S_IMODE(self.gfile().stat().st_mode), 0o640)
        st = os.stat(self.repo)
        self.assertEqual(g["scopes"], [{"path": str(self.repo.resolve()), "mode": "ro",
                                        "dev": st.st_dev, "ino": st.st_ino}])
        self.assertAlmostEqual(g["expires_at"] - g["granted_at"], 30 * 86400, delta=2)
        for klass in ("mail", "spend", "filing", "credential-export", "account-switch", "message"):
            r = self.run_tool("fleet-grant", "other-agent", "--harness", "claude", "--class", "read," + klass,
                              "--scope", str(self.repo) + ":ro", "--expires", "1d")
            self.assertEqual(r.returncode, 6, klass)
            self.assertIn("never grantable", r.stderr)
        self.assertFalse(self.gfile("other-agent").exists())
        r = self.run_tool("fleet-grant", "other-agent", "--harness", "claude", "--class", "read",
                          "--scope", str(self.repo) + ":ro")
        self.assertEqual(r.returncode, 2)
        self.assertIn("--expires is required", r.stderr)

        g2 = json.loads(self.grant().stdout)["grant"]
        self.assertGreater(g2["generation"], g["generation"])
        self.assertEqual(g2["principal"], g["principal"])
        self.assertEqual(self.run_tool("fleet-revoke", "helper-agent").returncode, 0)
        self.assertFalse(self.gfile().exists())
        g3 = json.loads(self.grant().stdout)["grant"]
        self.assertGreater(g3["generation"], g2["generation"] + 1)   # revoke consumed one
        self.assertNotEqual(g3["principal"], g["principal"])

        g3["expires_at"] = time.time() - 5
        self.gfile().write_text(json.dumps(g3))
        rows = json.loads(self.run_tool("fleet-grants", "--json").stdout)["grants"]
        self.assertEqual([(x["caller"], x["state"]) for x in rows], [("helper-agent", "expired")])
        events = [json.loads(x)["event"] for x in
                  (self.target / ".ygg" / "fleet" / "grants.ledger.jsonl").read_text().splitlines()]
        self.assertEqual(events, ["grant", "grant", "revoke", "grant"])

    def test_key_file_edits_preserve_unmanaged_look_alikes(self):
        # Without full-record parsing, the look-alike lines (same marker
        # text, a comment, an extra option, a broken key) are deleted on
        # sync; without the unmanaged-key check a second copy of an already
        # authorized key is added; without exclusive backups a backup is
        # overwritten.
        admin = " ".join(fake_pubkey().split()[:2])
        valid_other = " ".join(fake_pubkey().split()[:2])
        look_alikes = [
            admin + " laptop-admin",
            "# restrict,command=\"x\" ssh-ed25519 AAAA ygg-ask caller=helper-agent principal=0123456789abcdef generation=1",
            'restrict,no-pty,command="/usr/bin/true" ' + valid_other +
            " ygg-ask caller=helper-agent principal=0123456789abcdef generation=1",
            'restrict,command="/usr/bin/true" ssh-ed25519 AAAAnotvalid ygg-ask caller=helper-agent '
            "principal=0123456789abcdef generation=1",
            "",
            "ssh-rsa AAAAB3NzaC1yc2EAAAAOther2 deploy ygg-ask caller=helper-agent",
            '# restrict,command="/usr/bin/true" ' + valid_other +
            " ygg-ask caller=helper-agent principal=0123456789abcdef generation=1",
            'from="*.example.test" restrict,command="/usr/bin/true" ' + valid_other +
            " ygg-ask caller=helper-agent principal=0123456789abcdef generation=1",
        ]
        self.keys_file.write_text("\n".join(look_alikes) + "\n")
        r = self.grant()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(r.stdout)["keys"], "updated")
        lines = self.keys_file.read_text().split("\n")[:-1]
        self.assertEqual(lines[:len(look_alikes)], look_alikes)
        self.assertEqual(len(lines), len(look_alikes) + 1)
        g = json.loads(self.gfile().read_text())
        self.assertEqual(lines[-1], 'restrict,command="%s -I -S %s/ygg-ask.py gateway" %s ygg-ask caller=helper-agent '
                                    "principal=%s generation=%d" % (
                                        sys.executable, self.lib, " ".join((self.caller_home / "id_helper.pub")
                                                                          .read_text().split()[:2]),
                                        g["principal"], g["generation"]))
        backups = sorted(self.keys_file.parent.glob("yggask.bak-*"))
        self.assertEqual([b.read_text() for b in backups], ["\n".join(look_alikes) + "\n"])

        before = self.keys_file.read_bytes()
        self.assertEqual(self.run_tool("keys-sync").returncode, 0)
        self.assertEqual(self.keys_file.read_bytes(), before)
        self.assertEqual(len(list(self.keys_file.parent.glob("yggask.bak-*"))), 1)

        # a key already authorized by an unmanaged line, or bound to another caller, is refused
        (self.caller_home / "admin.pub").write_text(admin + " x\n")
        r = self.grant(caller="sneaky-agent", pub="admin.pub")
        self.assertEqual(r.returncode, 6)
        self.assertIn("outside ygg ask", r.stdout)
        r = self.grant(caller="sneaky-agent")
        self.assertIn("already bound to caller helper-agent", r.stdout)

        self.assertEqual(self.run_tool("fleet-revoke", "helper-agent").returncode, 0)
        self.assertEqual(self.keys_file.read_text().split("\n")[:-1], look_alikes)
        self.assertEqual(len(list(self.keys_file.parent.glob("yggask.bak-*"))), 2)

    def test_symlinked_key_file_is_refused(self):
        # Without the symlink check the edit follows the link and rewrites
        # whatever it points at.
        real = self.base / "elsewhere"
        real.write_text("unrelated\n")
        self.keys_file.symlink_to(real)
        r = self.grant()
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("symlink", r.stdout)
        self.assertEqual(real.read_text(), "unrelated\n")

    def test_grant_and_revoke_wait_for_the_lifecycle_lock(self):
        # Without the lock the grant writes its file while another holder
        # (a launch, a revoke, the gateway's admission) is mid-decision.
        import fcntl
        self.assertEqual(self.grant().returncode, 0)
        before = self.gfile().read_bytes()
        lock = os.open(str(self.spool / "grants" / ".lifecycle.lock"), os.O_RDWR)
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
        # Without the lifecycle lock around read-modify-write, concurrent
        # syncs overwrite each other and some managed lines go missing.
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
        for c in callers:
            self.assertIn("ygg-ask caller=%s " % c, text)
        gens = [json.loads(self.gfile(c).read_text())["generation"] for c in callers]
        self.assertEqual(len(set(gens)), len(gens))
        procs = [subprocess.Popen([sys.executable, "-B", str(self.tool), "fleet-revoke", c],
                                  env=self.env(self.target), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                 for c in callers[:4]]
        for p in procs:
            p.wait(timeout=60)
        text = self.keys_file.read_text()
        self.assertEqual([c for c in callers if ("caller=%s " % c) in text], callers[4:])


class GatewayTests(AskBase):
    def setUp(self):
        super().setUp()
        self.assertEqual(self.grant().returncode, 0)

    def test_strict_parser_gives_one_fixed_refusal(self):
        # Without the full-command match, whitespace variants and malformed
        # receipts reach the handlers and answer with other errors.
        for cmd in ("", "sh", "submit ", " submit", "submit\n", "submit extra", "result", "result  " + "a" * 32,
                    "result " + "A" * 32, "result " + "a" * 31, "result " + "a" * 33, "result ../../x",
                    "bash -c id", "submit; id", "serve --once", "keys-sync", "fleet-grant x"):
            code, out = self.gateway(cmd, stdin=self.request())
            self.assertEqual((code, out["error"]), (6, "gateway: only `submit` and `result <receipt>` are accepted"),
                             repr(cmd))
        self.assertEqual(self.inbox(), [])
        # extra argv to the forced command is refused the same way
        r = subprocess.run([sys.executable, "-I", "-S", str(self.tool), "gateway", "--caller", "x"],
                           env={"SSH_ORIGINAL_COMMAND": "submit"}, capture_output=True, text=True, input="")
        self.assertEqual(json.loads(r.stdout)["error"], "gateway: only `submit` and `result <receipt>` are accepted")

    def test_gateway_identity_is_the_authenticating_key(self):
        # Without ExposeAuthInfo identification, a session whose key was
        # revoked (an established connection) or a second offered key could
        # still act; without principals, a regrant under the same name would
        # inherit the old receipts.
        receipt = self.submit()
        for auth in ("", "password\n", "publickey ssh-ed25519 AAAA\n",
                     "publickey " + " ".join(fake_pubkey().split()[:2]) + "\n",
                     ("publickey %s\n" % " ".join((self.caller_home / "id_helper.pub").read_text().split()[:2])) * 2):
            code, out = self.gateway("result " + receipt, auth=auth)
            self.assertEqual((code, out["error"]), (6, "caller not recognised"), repr(auth))
        self.assertEqual(self.run_tool("fleet-revoke", "helper-agent").returncode, 0)
        code, out = self.gateway("result " + receipt)
        self.assertEqual((code, out["error"]), (6, "caller not recognised"))
        self.assertEqual(self.grant().returncode, 0)
        code, out = self.gateway("result " + receipt)
        self.assertEqual((code, out["error"]), (6, "unknown receipt"))

    def test_gateway_refuses_oversize_input_and_a_stalled_sender(self):
        # Without the bounded read a 1 MiB body is parsed; without the
        # deadline a sender that never closes stdin holds the gateway.
        code, out = self.gateway("submit", stdin=self.request(task="x" * (1 << 20)))
        self.assertEqual(code, 6)
        self.assertTrue(out["error"].startswith("request too large (limit"), out["error"])
        self.assertEqual(self.inbox(), [])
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
        # Without the synchronous admission these are queued (exit 0).
        for change in ({"scope": str(self.target / "work" / "other") + ":ro"},
                       {"scope": str(self.repo / "sub") + ":rw"},
                       {"scope": str(self.repo / ".." / "other") + ":ro"},
                       {"scope": "relative/path:ro"}, {"class": "mail"}, {"harness": "grok"}):
            code, out = self.gateway("submit", stdin=self.request(**change))
            self.assertEqual((code, out["status"]), (6, "refused-by-grant"), change)
        g = json.loads(self.gfile().read_text())
        g["expires_at"] = time.time() - 1
        self.gfile().write_text(json.dumps(g))
        code, out = self.gateway("submit", stdin=self.request())
        self.assertEqual((code, out["error"]), (6, "grant expired"))
        self.assertEqual(self.inbox(), [])

    def test_home_relative_scope_and_receipt_ownership(self):
        # `~/` is the owner's home on the target. Without the principal
        # comparison other-agent reads helper-agent's queued request.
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
        # Without the count under the lifecycle lock the 201st request queues.
        (self.spool / "inbox").mkdir(parents=True, exist_ok=True)
        for i in range(200):
            (self.spool / "inbox" / ("%032x.json" % i)).write_text("{}")
        code, out = self.gateway("submit", stdin=self.request())
        self.assertEqual((code, out["error"]), (6, "spool full; try later"))


@unittest.skipUnless(HAVE_BWRAP, "bubblewrap is required for the sandbox tests")
class ServeTests(AskBase):
    def setUp(self):
        super().setUp()
        self.assertEqual(self.grant(scope=[str(self.repo) + ":ro", str(self.target / "work") + ":rw"]).returncode, 0)

    def test_serve_runs_the_stub_harness_inside_the_sandbox_and_stores_done(self):
        # Without the sandbox the stub sees the host cwd, HOME and the
        # test's environment; without the harness flags the argv differs.
        receipt = self.submit()
        declined = self.submit(harness="claude", task="please-decline this")
        out = self.serve()
        self.assertEqual(sorted((x["receipt"], x["status"]) for x in out["served"]),
                         sorted([(receipt, "done"), (declined, "declined")]))
        d = self.done(receipt)
        self.assertIn("stub answer from codex", d["result"])
        self.assertIn("cwd: /work", d["result"])
        self.assertIn("home: /job/home", d["result"])
        for flag in ("--sandbox read-only", "--ignore-user-config", "--ephemeral", "-C /work"):
            self.assertIn(flag, d["result"])
        env_line = [x for x in d["result"].splitlines() if x.startswith("envkeys:")][0]
        self.assertNotIn("FAKE_", env_line)
        self.assertNotIn("SSH_", env_line)
        self.assertIn("CODEX_HOME", env_line)
        self.assertEqual(len(d["result_sha256"]), 64)
        self.assertEqual(self.serve()["served"], [])           # nothing runs twice
        code, reply = self.gateway("result " + receipt)
        self.assertEqual(reply["status"], "done")
        import hashlib
        self.assertEqual(reply["result_sha256"], hashlib.sha256(reply["result"].encode()).hexdigest())

    def test_claude_runs_without_mcp_settings_or_a_shell(self):
        receipt = self.submit(harness="claude")
        self.serve()
        argv = [x for x in self.done(receipt)["result"].splitlines() if x.startswith("argv:")][0]
        for flag in ("--tools Read,Grep,Glob", "--strict-mcp-config", '--mcp-config {"mcpServers":{}}',
                     "--setting-sources user", "--disable-slash-commands", "--permission-mode dontAsk"):
            self.assertIn(flag, argv)
        self.assertNotIn("Bash", argv)

    def test_sandbox_isolation_with_a_real_bubblewrap(self):
        # A probe harness tries to read outside its scope, the owner's home,
        # the runner's real home, and another caller's spool entry, and to
        # write into a read-only scope. Each must fail. Without the sandbox
        # (run the harness directly) every LEAK line appears.
        (self.caller_home / "other.pub").write_text(fake_pubkey("other"))
        self.assertEqual(self.grant(caller="other-agent", pub="other.pub").returncode, 0)
        code, other = self.gateway("submit", stdin=self.request(task="other caller's private task"), pub="other.pub")
        self.assertEqual(code, 0)
        probe = """#!/bin/sh
cat >/dev/null
for f in "{outside}" "{owner}" "{spool}"/inbox/*.json "{spool}"/work/*.json "{spool}"/done/*.json \
         "{spool}"/grants/*.json "{keys}"; do
  if cat "$f" >/dev/null 2>&1; then echo "LEAK read $f"; fi
done
if [ -e "{realhome}" ]; then echo "LEAK sees real home"; fi
if ls "{target}" >/dev/null 2>&1; then echo "LEAK lists owner home"; fi
if touch /work/written 2>/dev/null; then echo "LEAK wrote ro scope"; fi
echo probe-finished
""".format(outside=self.target / "work" / "other" / "secret.txt", owner=self.target / "owner-secret.txt",
           spool=self.spool, keys=self.keys_file, realhome=pwd.getpwuid(os.getuid()).pw_dir,
           target=self.target)
        (self.bin / "codex").write_text(probe)
        ro = self.submit()
        self.serve()
        result = self.done(ro)["result"]
        self.assertIn("probe-finished", result)
        self.assertNotIn("LEAK", result)
        self.assertFalse((self.repo / "sub" / "written").exists())

        (self.bin / "codex").write_text("#!/bin/sh\ncat >/dev/null\necho made > /work/written && echo wrote\n")
        rw = self.submit(scope=str(self.target / "work" / "other") + ":rw")
        self.serve()
        self.assertIn("wrote", self.done(rw)["result"])
        self.assertEqual((self.target / "work" / "other" / "written").read_text(), "made\n")

    def test_revoke_or_regrant_between_submit_and_serve_is_refused(self):
        # Without the generation check at launch, a regrant (even to the
        # same caller) lets a request admitted under the old grant run.
        receipt = self.submit()
        self.assertEqual(self.run_tool("fleet-revoke", "helper-agent").returncode, 0)
        self.assertEqual(self.serve()["served"], [{"receipt": receipt, "status": "refused-by-grant"}])
        self.assertEqual(self.done(receipt)["reason"], "grant revoked")
        self.assertEqual(self.grant().returncode, 0)
        second = self.submit()
        self.assertEqual(self.grant().returncode, 0)
        self.serve()
        self.assertIn("grant changed since admission", self.done(second)["reason"])

    def test_revoke_racing_the_launch_is_serialized_by_the_lifecycle_lock(self):
        # The watcher has claimed the request and waits for the lifecycle
        # lock; a revoke that wins the lock first must stop the launch.
        # Without the final check under the lock the stub runs.
        import fcntl
        receipt = self.submit()
        lock = os.open(str(self.spool / "grants" / ".lifecycle.lock"), os.O_RDWR)
        fcntl.flock(lock, fcntl.LOCK_EX)
        proc = subprocess.Popen([sys.executable, "-B", str(self.tool), "serve", "--once"],
                                env=self.env(self.target), stdout=subprocess.PIPE, text=True)
        for _ in range(200):
            if (self.spool / "work" / (receipt + ".json")).exists():
                break
            time.sleep(0.05)
        self.assertTrue((self.spool / "work" / (receipt + ".json")).exists())
        time.sleep(0.3)
        self.assertIsNone(proc.poll())        # blocked on the lock, not launched
        self.gfile().unlink()                 # what revoke does while it holds the lock
        os.close(lock)
        out = json.loads(proc.communicate(timeout=60)[0])
        self.assertEqual(out["served"], [{"receipt": receipt, "status": "refused-by-grant"}])

    def test_scope_replaced_by_a_symlink_after_grant_is_blocked(self):
        # Without the pinned identity and the no-follow walk, the launch
        # follows the swapped names into the other directory.
        receipt = self.submit()
        self.repo.rename(self.target / "work" / "repo-was")
        (self.target / "work" / "repo").symlink_to(self.target / "work" / "other")
        self.serve()
        self.assertEqual(self.done(receipt)["status"], "blocked")
        self.assertIn("scope changed", self.done(receipt)["reason"])
        # a symlink BENEATH the pinned root is refused by the no-follow walk
        (self.target / "work" / "repo").unlink()
        self.repo = self.target / "work" / "repo-was"
        os.rename(self.target / "work" / "repo-was", self.target / "work" / "repo")
        self.repo = self.target / "work" / "repo"
        beneath = self.submit()
        shutil.rmtree(self.repo / "sub")
        (self.repo / "sub").symlink_to(self.target / "work" / "other")
        self.serve()
        self.assertEqual(self.done(beneath)["status"], "blocked")
        self.assertIn("without following links", self.done(beneath)["reason"])
        (self.repo / "sub").unlink()
        # a fresh directory at the old name has a different identity
        self.repo.rename(self.target / "work" / "repo-was")
        (self.target / "work" / "repo" / "sub").mkdir(parents=True)
        second = self.submit()
        self.serve()
        self.assertIn("granted directory was replaced", self.done(second)["reason"])

    def test_concurrent_serve_processes_each_request_once(self):
        # Removing the serve lock fails this test (no server reports busy;
        # with the rename claim also removed, requests are served twice).
        receipts = {self.submit(), self.submit()}
        (self.bin / "codex").write_text("#!/bin/sh\ncat >/dev/null\nsleep 1\necho slow\n")
        cmd = [sys.executable, "-B", str(self.tool), "serve", "--once"]
        procs = [subprocess.Popen(cmd, env=self.env(self.target), stdout=subprocess.PIPE, text=True)
                 for _ in range(3)]
        outs = [json.loads(p.communicate(timeout=60)[0]) for p in procs]
        served = [x["receipt"] for o in outs for x in o["served"]]
        self.assertEqual(sorted(served), sorted(receipts))
        self.assertEqual(sorted(e["receipt"] for e in self.served_events()), sorted(receipts))
        self.assertGreaterEqual(sum(1 for o in outs if o["busy"]), 1)

    def test_crash_recovery_preserves_completions(self):
        # A server that died after publishing done but before removing its
        # work entry must not overwrite the result; one that died mid-run
        # closes the request as interrupted and never re-runs it.
        finished, running = self.submit(), self.submit()
        for r in (finished, running):
            os.rename(self.spool / "inbox" / (r + ".json"), self.spool / "work" / (r + ".json"))
        published = json.dumps({"receipt": finished, "caller": "helper-agent", "status": "done", "result": "kept"})
        (self.spool / "done" / (finished + ".json")).write_text(published)
        out = self.serve()
        self.assertEqual(out["served"], [{"receipt": running, "status": "blocked"}])
        self.assertEqual((self.spool / "done" / (finished + ".json")).read_text(), published)
        self.assertIn("interrupted", self.done(running)["reason"])
        self.assertEqual(list((self.spool / "work").glob("*.json")), [])
        self.assertEqual(self.serve()["served"], [])

    def test_output_is_capped_hashed_and_escaped(self):
        # Without the streaming cap the whole output is stored; without the
        # reply cap the gateway answer can exceed what the caller reads;
        # without escaping the caller's terminal receives raw controls.
        (self.bin / "codex").write_text("#!/bin/sh\ncat >/dev/null\nprintf 'evil \\033]0;title\\007 ok\\n'\n"
                                        "head -c 300000 /dev/zero\n")   # NULs: 6 bytes each in JSON
        big = self.submit()
        (self.bin / "claude").write_text("#!/bin/sh\ncat >/dev/null\nhead -c 17000000 /dev/zero\n")
        huge = self.submit(harness="claude")
        self.serve()
        d = self.done(big)
        self.assertEqual(d["output_bytes"], 300000 + len("evil \x1b]0;title\x07 ok\n"))
        self.assertTrue(d["truncated"])
        self.assertLessEqual(len(d["result"].encode()), 65536)
        self.assertEqual(self.done(huge)["status"], "blocked")
        self.assertIn("output exceeded", self.done(huge)["reason"])
        code, reply = self.gateway("result " + big)
        self.assertLessEqual(len(json.dumps(reply, sort_keys=True).encode()), 262144)
        r = self.run_tool("ask", "--result", "buildbox", big, "--key", str(self.key), home=self.caller_home)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("\x1b", r.stdout)
        self.assertIn("\\x1b]0;title\\x07", r.stdout)

    def test_board_mirror_is_one_line_and_best_effort(self):
        # Without the mirror no msgboard call is logged; a failing board
        # must not change the stored status.
        receipt = self.submit()
        self.serve("--board", "audit-demo")
        log = self.logs["board"].read_text().splitlines()
        self.assertEqual(len(log), 1)
        self.assertIn("post audit-demo --kind note", log[0])
        self.assertIn(receipt, log[0])
        self.assertTrue(self.done(receipt)["mirrored"])
        second = self.submit()
        self.serve("--board", "audit-demo", FAKE_BOARD_RC="1")
        self.assertEqual(self.done(second)["status"], "done")
        self.assertFalse(self.done(second)["mirrored"])


class CallerTests(AskBase):
    def test_end_to_end_through_the_forced_command_with_a_dedicated_ssh_config(self):
        # Without the generated config ssh would read the user's own config,
        # could reuse a master connection and offer other identities.
        self.assertEqual(self.grant().returncode, 0)
        task = self.caller_home / "task.md"
        task.write_text("Summarise the repository layout.")
        r = self.run_tool("ask", "buildbox:codex", "--task-file", str(task), "--scope", str(self.repo),
                          "--key", str(self.key), "--json", home=self.caller_home)
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        reply = json.loads(r.stdout)
        self.assertEqual((reply["status"], reply["host"], reply["transport"]), ("queued", "buildbox", "known-hosts"))
        sent = json.loads(self.logs["ssh"].read_text().splitlines()[-1])
        self.assertEqual(sent["command"], "submit")
        self.assertEqual(sent["argv"][:2], ["-F", str(self.caller_home / ".ygg" / "ask" / "ssh" / "buildbox.conf")])
        cfg = sent["config"]
        self.assertEqual(cfg["IdentityFile"], [str(self.key)])
        for k, v in (("IdentitiesOnly", "yes"), ("ControlPath", "none"), ("ControlMaster", "no"),
                     ("IdentityAgent", "none"), ("User", "yggask"), ("StrictHostKeyChecking", "yes"),
                     ("PasswordAuthentication", "no"), ("ForwardAgent", "no"), ("GlobalKnownHostsFile", "/dev/null")):
            self.assertEqual(cfg[k], [v], k)
        # outside scope refused synchronously, end to end
        r = self.run_tool("ask", "buildbox:codex", "--task-file", str(task), "--scope",
                          str(self.target / "work" / "other"), "--key", str(self.key), "--json",
                          home=self.caller_home)
        self.assertEqual((r.returncode, json.loads(r.stdout)["status"]), (6, "refused-by-grant"))
        if HAVE_BWRAP:
            self.run_tool("serve", "--once")
            r = self.run_tool("ask", "--result", "buildbox", reply["receipt"], "--key", str(self.key),
                              home=self.caller_home)
            self.assertIn("status done", r.stdout)
        # after revoke the key no longer authenticates at all
        self.run_tool("fleet-revoke", "helper-agent")
        r = self.run_tool("ask", "--result", "buildbox", reply["receipt"], "--key", str(self.key),
                          home=self.caller_home)
        self.assertEqual(r.returncode, 3)
        self.assertIn("Permission denied", r.stderr)

    def _enroll(self, with_pin):
        import ygg_v1
        root = self.caller_home / ".ygg"
        fp = ygg_v1.fleet_paths(root)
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
        return fp

    def caller_from_repo(self, *args):
        # ygg_v1 lives beside the dispersed tool, not in the target's lib copy
        return subprocess.run([sys.executable, "-B", str(SKILL / "ygg-ask.py"), *args],
                              env=self.env(self.caller_home), capture_output=True, text=True, timeout=60)

    def test_enrolled_host_without_its_pin_is_refused(self):
        # Without the enrollment-first lookup a missing pin silently falls
        # back to the caller's ambient known_hosts.
        self._enroll(with_pin=False)
        r = self.caller_from_repo("--result", "buildbox", "0" * 32, "--key", str(self.key))
        self.assertEqual(r.returncode, 3)
        self.assertIn("pinned host key is missing or invalid", r.stderr)
        self.assertFalse(self.logs["ssh"].exists())

    def test_enrolled_host_uses_its_pin(self):
        fp = self._enroll(with_pin=True)
        self.caller_from_repo("--result", "buildbox", "0" * 32, "--key", str(self.key))
        cfg = json.loads(self.logs["ssh"].read_text().splitlines()[-1])["config"]
        self.assertEqual(cfg["HostName"], ["buildbox.example.test"])
        self.assertEqual(cfg["UserKnownHostsFile"], [str(fp["known_hosts"] / "buildbox.pub")])
        self.assertEqual(cfg["HostKeyAlgorithms"], ["ssh-ed25519"])

    def test_shortcuts_generated_and_pruned(self):
        # Without pruning claude-buildbox survives its removal from --pairs;
        # a file that is not a generated shortcut is never removed.
        dots = self.caller_home / ".ygg" / "dots"
        r = self.run_tool("ask", "shortcuts", "--pairs", "buildbox:claude,buildbox:codex,laptop:codex",
                          "--key", str(self.key), "--ygg-bin", "/opt/example/ygg", "--json", home=self.caller_home)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(sorted(p.name for p in dots.iterdir()), ["claude-buildbox", "codex-buildbox", "codex-laptop"])
        self.assertIn("exec /opt/example/ygg ask laptop:codex --key", (dots / "codex-laptop").read_text())
        self.assertTrue(os.access(dots / "codex-laptop", os.X_OK))
        (dots / "my-notes").write_text("#!/bin/sh\necho mine\n")
        out = json.loads(self.run_tool("ask", "shortcuts", "--pairs", "buildbox:codex", "--key", str(self.key),
                                       "--ygg-bin", "/opt/example/ygg", "--json", home=self.caller_home).stdout)
        self.assertEqual(sorted(out["pruned"]), ["claude-buildbox", "codex-laptop"])
        self.assertEqual(sorted(p.name for p in dots.iterdir()), ["codex-buildbox", "my-notes"])

    def test_shortcut_runs_through_the_gateway(self):
        self.assertEqual(self.grant().returncode, 0)
        dots = self.caller_home / ".ygg" / "dots"
        self.run_tool("ask", "shortcuts", "--pairs", "buildbox:claude", "--key", str(self.key),
                      "--ygg-bin", str(self.tool), home=self.caller_home)
        task = self.caller_home / "t.md"
        task.write_text("Read the README.")
        r = subprocess.run([str(dots / "claude-buildbox"), "--task-file", str(task), "--scope", str(self.repo),
                            "--json"], env=self.env(self.caller_home), capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        receipt = json.loads(r.stdout)["receipt"]
        r = subprocess.run([str(dots / "claude-buildbox"), "--result", receipt, "--json"],
                           env=self.env(self.caller_home), capture_output=True, text=True, timeout=60)
        self.assertEqual(json.loads(r.stdout)["status"], "queued")


class SetupTests(AskBase):
    def test_dry_run_changes_nothing_and_writes_the_match_block(self):
        # The dry run is the only setup path exercised here; --apply is never
        # run by tests. Without the Match block clauses the snippet would
        # leave a tty, forwarding, or the key's identity hidden.
        snippet = self.base / "snippet.conf"
        r = self.run_tool("fleet-setup", "--snippet-out", str(snippet), "--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        out = json.loads(r.stdout)
        self.assertFalse(out["applied"])
        self.assertIn("--apply", out["apply"])
        self.assertFalse(Path(self.conf["sshd_dropin"]).exists())
        self.assertFalse(Path(self.conf["sudoers"]).exists())
        self.assertFalse(self.keys_file.exists())
        self.assertEqual(sorted(p.name for p in self.lib.iterdir()),
                         ["ygg-ask-system.json", "ygg-ask.py", "ygg_ask_policy.py"])
        text = snippet.read_text()
        self.assertEqual(text, out["sshd_snippet"])
        lines = [x.strip() for x in text.splitlines() if x.strip() and not x.startswith("#")]
        self.assertEqual(lines[0], "Match User yggask")
        for want in ("AuthorizedKeysFile %s" % self.keys_file, "AuthorizedKeysCommand none",
                     "AuthenticationMethods publickey", "PasswordAuthentication no",
                     "ForceCommand %s -I -S %s/ygg-ask.py gateway" % (sys.executable, self.lib),
                     "ExposeAuthInfo yes", "PermitTTY no", "PermitUserRC no", "DisableForwarding yes",
                     "AllowTcpForwarding no", "AllowAgentForwarding no", "X11Forwarding no", "PermitTunnel no"):
            self.assertIn(want, lines)
        steps = " ".join(s["step"] for s in out["steps"])
        for want in ("useradd --system", "2770 %s/inbox" % self.spool, "sshd -t", "visudo -cf", "keys-sync"):
            self.assertIn(want, steps)

    def test_effective_sshd_configuration_check(self):
        # Without the check, setup would accept a host whose global settings
        # let a client set its environment or that ignores the Match block.
        import importlib.util
        spec = importlib.util.spec_from_file_location("ygg_ask_mod", self.tool)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        conf = mod.load_conf()
        good = "\n".join([
            "forcecommand " + mod.gateway_command(conf), "authorizedkeysfile " + conf["keys_file"],
            "authorizedkeyscommand none", "exposeauthinfo yes", "permittty no", "permituserrc no",
            "permituserenvironment no", "allowtcpforwarding no", "allowagentforwarding no", "x11forwarding no",
            "passwordauthentication no", "kbdinteractiveauthentication no", "strictmodes yes",
            "acceptenv LANG", "acceptenv LC_*"])
        self.assertEqual(mod.check_effective(good, conf), [])
        for bad in (good.replace("permituserenvironment no", "permituserenvironment yes"),
                    good + "\nacceptenv *", good + "\nacceptenv PYTHONPATH",
                    good.replace("forcecommand ", "forcecommand_missing "),
                    good.replace("exposeauthinfo yes", "exposeauthinfo no")):
            self.assertNotEqual(mod.check_effective(bad, conf), [], bad[-40:])


class RegistrationTests(unittest.TestCase):
    def test_verbs_are_registered_in_the_router_and_the_shipment(self):
        import ygg_command_tree as tree
        path, _, rest = tree.parse(["ask", "buildbox:claude", "--task-file", "t.md", "--scope", "/srv/x"])
        self.assertEqual((path, tree.TREE[path].legacy), (("ask",), ("ygg-ask.py",)))
        self.assertEqual(rest[0], "buildbox:claude")
        for word in ("grant", "revoke", "grants", "setup"):
            path, _, _ = tree.parse(["fleet", word])
            self.assertEqual(tree.TREE[path].legacy, ("ygg-ask.py", "fleet-" + word))
            self.assertEqual(tree.TREE[path].component, "ask")
        self.assertEqual((SKILL / "commands.json").read_bytes(),
                         (REPO / "tools/swarmharness/introspection/commands.json").read_bytes())
        spec = json.loads((SKILL / "ygg-verbs.json").read_text())
        self.assertIn("ygg-ask.py", spec["tier_base"])
        self.assertIn("ygg-ask.py", spec["executable"])
        self.assertIn("ygg_ask_policy.py", spec["tier_data"])

    def test_fresh_install_routes_and_service_start(self):
        # Install with the real disperser into a throwaway HOME, then drive
        # every route through the packaged router and start the service's
        # ExecStart line. Without the catalog records the router refuses the
        # words; without the shipment the service path does not exist.
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            (home / "work").mkdir(parents=True)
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
            self.assertEqual(r.returncode, 0, r.stderr)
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
