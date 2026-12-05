"""ygg ask: grants, the forced-command gateway, the watcher, the caller side.

Every test runs in throwaway HOMEs with stub `ssh`, `claude`, `codex` and
`msgboard` binaries first on PATH. The stub ssh behaves like sshd with a
forced command: it finds the authorized_keys line whose key matches `-i`, and
runs that line's command="..." with SSH_ORIGINAL_COMMAND set to what the
client asked for. No real key, host, board or timer is touched. Host and
caller names are invented (buildbox, helper-agent).

Each test names, in a comment, what it would observe if its feature were
removed; those mutations were also run by hand while writing them.
"""
import base64
import json
import os
import secrets
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

SKILL = Path(__file__).resolve().parents[1]
TOOL = SKILL / "ygg-ask.py"
sys.path.insert(0, str(SKILL))

FAKE_SSH = r'''#!/usr/bin/env python3
import json, os, re, subprocess, sys
args = sys.argv[1:]
key, i = None, 0
while i < len(args):
    a = args[i]
    if a == "--":
        i += 1
        break
    if a == "-i":
        key, i = args[i + 1], i + 2
    elif a in ("-o", "-F", "-l"):
        i += 2
    elif a.startswith("-"):
        i += 1
    else:
        break
host, command = args[i], " ".join(args[i + 1:])
with open(os.environ["FAKE_SSH_LOG"], "a") as fh:
    fh.write(json.dumps({"argv": args, "host": host, "command": command}) + "\n")
target_home = os.environ["FAKE_TARGET_HOME"]
body = open(key + ".pub").read().split()[1]
try:
    lines = open(os.path.join(target_home, ".ssh", "authorized_keys")).read().splitlines()
except OSError:
    lines = []
for line in lines:
    if body in line.split():
        m = re.match(r'command="([^"]*)"', line)
        if not m:
            sys.exit(subprocess.call(["sh", "-c", command]))
        env = dict(os.environ, HOME=target_home, SSH_ORIGINAL_COMMAND=command)
        sys.exit(subprocess.call(["sh", "-c", m.group(1)], env=env))
sys.stderr.write("Permission denied (publickey).\n")
sys.exit(255)
'''

FAKE_HARNESS = r'''#!/bin/sh
prompt=$(cat)
printf '%s\n' "$(basename "$0") $* | cwd=$(pwd) | caller=$YGG_ASK_CALLER" >> "$FAKE_HARNESS_LOG"
sleep "${FAKE_HARNESS_SLEEP:-0}"
case "$prompt" in
  *please-decline*) echo "DECLINED: not doing that"; exit 0 ;;
esac
echo "stub answer from $(basename "$0")"
'''

FAKE_MSGBOARD = r'''#!/bin/sh
printf '%s\n' "$*" >> "$FAKE_BOARD_LOG"
exit "${FAKE_BOARD_RC:-0}"
'''


def fake_pubkey():
    blob = (len(b"ssh-ed25519").to_bytes(4, "big") + b"ssh-ed25519"
            + (32).to_bytes(4, "big") + secrets.token_bytes(32))
    return "ssh-ed25519 " + base64.b64encode(blob).decode() + " helper-agent@laptop\n"


class AskBase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        self.target = self.base / "buildbox-home"
        self.caller_home = self.base / "laptop-home"
        self.bin = self.base / "bin"
        for d in (self.target, self.caller_home, self.bin):
            d.mkdir()
        self.repo = self.target / "work" / "repo"
        (self.repo / "sub").mkdir(parents=True)
        (self.target / "work" / "other").mkdir()
        for name, body in (("ssh", FAKE_SSH), ("claude", FAKE_HARNESS), ("codex", FAKE_HARNESS),
                           ("msgboard", FAKE_MSGBOARD)):
            (self.bin / name).write_text(body)
            (self.bin / name).chmod(0o755)
        self.key = self.caller_home / "id_helper"
        self.key.write_text("not a real private key\n")
        (self.caller_home / "id_helper.pub").write_text(fake_pubkey())
        self.logs = {n: self.base / (n + ".log") for n in ("ssh", "harness", "board")}

    def tearDown(self):
        self._tmp.cleanup()

    def env(self, home, **extra):
        env = {k: v for k, v in os.environ.items()
               if k not in ("YGG_ROOT", "XDG_CONFIG_HOME", "YGG_ASK_GATEWAY_BIN", "YGG_ASK_KEY",
                            "YGG_ASK_AUDIT_BOARD", "SSH_ORIGINAL_COMMAND", "YGG_ASK_YGG_BIN")}
        env.update(HOME=str(home), PATH=str(self.bin) + ":/usr/bin:/bin",
                   FAKE_SSH_LOG=str(self.logs["ssh"]), FAKE_HARNESS_LOG=str(self.logs["harness"]),
                   FAKE_BOARD_LOG=str(self.logs["board"]), FAKE_TARGET_HOME=str(self.target))
        env.update(extra)
        return env

    def run_tool(self, *args, home=None, stdin=None, **extra):
        return subprocess.run([sys.executable, "-B", str(TOOL), *args], input=stdin,
                              env=self.env(home or self.target, **extra), capture_output=True, text=True,
                              timeout=60)

    def grant(self, *more, caller="helper-agent", scope=None, key=True):
        args = ["fleet-grant", caller, "--harness", "claude,codex", "--class", "read,repo-check",
                "--scope", scope or (str(self.repo) + ":ro"), "--expires", "30d",
                "--gateway-bin", str(TOOL), "--json", *more]
        if key:
            args += ["--key", str(self.caller_home / "id_helper.pub")]
        return self.run_tool(*args)

    def gateway(self, command, stdin="", caller="helper-agent"):
        r = self.run_tool("ask", "gateway", "--caller", caller, stdin=stdin, SSH_ORIGINAL_COMMAND=command)
        return r.returncode, json.loads(r.stdout)

    def request(self, **change):
        req = {"harness": "codex", "class": "read", "scope": str(self.repo / "sub") + ":ro",
               "task": "List the files and say which one is largest."}
        req.update(change)
        return json.dumps(req)

    def serve(self, *more, **extra):
        r = self.run_tool("serve", "--once", *more, **extra)
        self.assertEqual(r.returncode, 0, r.stderr)
        return json.loads(r.stdout)

    def done(self, receipt):
        return json.loads((self.target / ".ygg" / "ask" / "done" / (receipt + ".json")).read_text())

    def harness_calls(self):
        p = self.logs["harness"]
        return p.read_text().splitlines() if p.exists() else []


class GrantTests(AskBase):
    def test_grant_revoke_expiry_and_never_grantable_classes(self):
        # Without grant storage the grant file and ledger assertions fail;
        # without the never-grantable set `--class mail` reports "unknown"
        # (or is stored); without the expiry flag `grants` reports active.
        r = self.grant(key=False)
        self.assertEqual(r.returncode, 0, r.stderr)
        gfile = self.target / ".ygg" / "fleet" / "grants" / "helper-agent.json"
        self.assertEqual(stat.S_IMODE(gfile.stat().st_mode), 0o600)
        g = json.loads(gfile.read_text())
        self.assertEqual(g["scopes"], [str(self.repo.resolve()) + ":ro"])
        self.assertAlmostEqual(g["expires_at"] - g["granted_at"], 30 * 86400, delta=2)
        for klass in ("mail", "spend", "filing", "credential-export", "account-switch", "message"):
            r = self.run_tool("fleet-grant", "other-agent", "--harness", "claude", "--class", "read," + klass,
                              "--scope", str(self.repo) + ":ro", "--expires", "1d")
            self.assertEqual(r.returncode, 6, klass)
            self.assertIn("never grantable", r.stderr)
        self.assertFalse((gfile.parent / "other-agent.json").exists())
        r = self.run_tool("fleet-grant", "other-agent", "--harness", "claude", "--class", "read",
                          "--scope", str(self.repo) + ":ro")
        self.assertEqual(r.returncode, 2)
        self.assertIn("--expires is required", r.stderr)
        self.assertEqual(self.run_tool("fleet-grant", "other-agent", "--harness", "claude", "--class", "read",
                                       "--scope", str(self.repo) + ":ro", "--expires", "400d").returncode, 2)

        g["expires_at"] = time.time() - 5
        gfile.write_text(json.dumps(g))
        rows = json.loads(self.run_tool("fleet-grants", "--json").stdout)["grants"]
        self.assertEqual([(x["caller"], x["state"]) for x in rows], [("helper-agent", "expired")])

        r = self.run_tool("fleet-revoke", "helper-agent", "--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse(gfile.exists())
        self.assertEqual(json.loads(self.run_tool("fleet-grants", "--json").stdout)["grants"], [])
        events = [json.loads(x)["event"] for x in
                  (self.target / ".ygg" / "fleet" / "grants.ledger.jsonl").read_text().splitlines()]
        self.assertEqual(events, ["grant", "revoke"])

    def test_authorized_keys_line_installed_and_removed_idempotently(self):
        # Without the marker-based edit, a second grant appends a duplicate
        # line or rewrites the file (a second backup); without the
        # untouched-lines rule the unrelated entries change.
        ssh_dir = self.target / ".ssh"
        ssh_dir.mkdir(mode=0o700)
        ak = ssh_dir / "authorized_keys"
        admin = " ".join(fake_pubkey().split()[:2])
        others = [admin + " laptop-admin", "# a comment line",
                  'from="*.example.test" ssh-rsa AAAAB3NzaC1yc2EAAAAOther2 deploy']
        ak.write_text("\n".join(others) + "\n")
        r = self.grant()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(r.stdout)["authorized_keys"], "installed")
        lines = ak.read_text().splitlines()
        self.assertEqual(lines[:3], others)
        self.assertEqual(len(lines), 4)
        self.assertTrue(lines[3].startswith('command="'))
        self.assertIn("ask gateway --caller helper-agent", lines[3])
        for opt in ("no-pty", "no-port-forwarding", "no-agent-forwarding", "no-X11-forwarding", "restrict"):
            self.assertIn(opt, lines[3])
        self.assertTrue(lines[3].endswith(" ygg-ask:helper-agent"))
        backups = sorted(ssh_dir.glob("authorized_keys.bak-ygg-ask-*"))
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].read_text().splitlines(), others)

        before = ak.read_bytes()
        r = self.grant()
        self.assertEqual(json.loads(r.stdout)["authorized_keys"], "unchanged")
        self.assertEqual(ak.read_bytes(), before)
        self.assertEqual(len(list(ssh_dir.glob("authorized_keys.bak-ygg-ask-*"))), 1)

        # a new key for the same caller replaces its line in place
        (self.caller_home / "id_helper.pub").write_text(fake_pubkey())
        time.sleep(1.1)   # distinct backup stamp
        self.assertEqual(json.loads(self.grant().stdout)["authorized_keys"], "replaced")
        lines = ak.read_text().splitlines()
        self.assertEqual(lines[:3], others)
        self.assertEqual(sum(1 for x in lines if x.endswith("ygg-ask:helper-agent")), 1)
        self.assertEqual(stat.S_IMODE(ak.stat().st_mode), 0o600)

        # the same key already present without the forced command is refused
        (self.caller_home / "id_helper.pub").write_text(admin + " x\n")
        r = self.grant(caller="sneaky-agent")
        self.assertEqual(r.returncode, 6)
        self.assertIn("without the ygg ask forced command", r.stdout)
        self.assertEqual(ak.read_text().splitlines()[:3], others)

        time.sleep(1.1)
        r = self.run_tool("fleet-revoke", "helper-agent", "--json")
        self.assertEqual(json.loads(r.stdout)["authorized_keys"], "removed")
        self.assertEqual(ak.read_text().splitlines(), others)
        r = self.run_tool("fleet-revoke", "helper-agent", "--json")
        self.assertEqual(json.loads(r.stdout)["authorized_keys"], "absent")
        self.assertEqual(ak.read_text().splitlines(), others)


class GatewayTests(AskBase):
    def setUp(self):
        super().setUp()
        self.assertEqual(self.grant(key=False).returncode, 0)

    def inbox(self):
        d = self.target / ".ygg" / "ask" / "inbox"
        return sorted(p.name for p in d.glob("*.json")) if d.is_dir() else []

    def test_gateway_refuses_unknown_commands(self):
        # Without the two-word allowlist any of these would reach a parser
        # or a shell; the refusal text is fixed and nothing is spooled.
        for cmd in ("", "sh", "submit extra", "result", "result a b", "bash -c id", "submit; id",
                    "status", "serve --once", "fleet-grant x", "result ../../etc/passwd"):
            code, out = self.gateway(cmd, stdin=self.request())
            self.assertEqual(code, 6, cmd)
            self.assertFalse(out["ok"])
        code, out = self.gateway("bash -c id")
        self.assertEqual(out["error"], "gateway: only `submit` and `result <receipt>` are accepted")
        self.assertEqual(self.inbox(), [])

    def test_gateway_refuses_oversize_input(self):
        # Without the bounded read a 1 MiB body is parsed and (task aside)
        # spooled; the bound refuses before parsing.
        code, out = self.gateway("submit", stdin=self.request(task="x" * (1 << 20)))
        self.assertEqual(code, 6)
        self.assertIn("too large", out["error"])
        code, out = self.gateway("submit", stdin=self.request(task="y" * 70000))
        self.assertEqual(code, 6)
        self.assertEqual(self.inbox(), [])

    def test_gateway_refuses_scope_outside_grant_and_expired_grant(self):
        # Without the synchronous grant check these are queued (exit 0) and
        # only the watcher would notice.
        cases = [{"scope": str(self.target / "work" / "other") + ":ro"},
                 {"scope": str(self.repo / "sub") + ":rw"},
                 {"scope": str(self.repo / ".." / "other") + ":ro"},
                 {"class": "mail"}, {"harness": "grok"}]
        for change in cases:
            code, out = self.gateway("submit", stdin=self.request(**change))
            self.assertEqual((code, out["status"]), (6, "refused-by-grant"), change)
        code, out = self.gateway("submit", stdin=self.request(), caller="stranger-agent")
        self.assertEqual(out["status"], "refused-by-grant")
        gfile = self.target / ".ygg" / "fleet" / "grants" / "helper-agent.json"
        g = json.loads(gfile.read_text())
        g["expires_at"] = time.time() - 1
        gfile.write_text(json.dumps(g))
        code, out = self.gateway("submit", stdin=self.request())
        self.assertEqual((code, out["status"], out["error"]), (6, "refused-by-grant", "grant expired"))
        self.assertEqual(self.inbox(), [])

    def test_gateway_result_is_scoped_to_the_callers_own_receipts(self):
        # Without the caller comparison, other-agent reads helper-agent's
        # queued request status (and later its result).
        code, out = self.gateway("submit", stdin=self.request())
        self.assertEqual(code, 0, out)
        receipt = out["receipt"]
        self.assertEqual(self.inbox(), [receipt + ".json"])
        self.assertEqual(self.gateway("result " + receipt)[1]["status"], "queued")
        self.assertEqual(self.run_tool("fleet-grant", "other-agent", "--harness", "codex", "--class", "read",
                                       "--scope", str(self.repo) + ":ro", "--expires", "1d").returncode, 0)
        code, other = self.gateway("result " + receipt, caller="other-agent")
        missing = self.gateway("result " + "0" * 32, caller="other-agent")[1]
        self.assertEqual(code, 6)
        self.assertEqual(other["error"], missing["error"])   # no oracle
        self.serve()
        code, other = self.gateway("result " + receipt, caller="other-agent")
        self.assertEqual(code, 6)
        self.assertNotIn("result", other)


class ServeTests(AskBase):
    def setUp(self):
        super().setUp()
        self.assertEqual(self.grant(key=False).returncode, 0)

    def submit(self, **change):
        code, out = self.gateway("submit", stdin=self.request(**change))
        self.assertEqual(code, 0, out)
        return out["receipt"]

    def test_serve_runs_the_stub_harness_and_stores_done(self):
        # Without serve the receipt stays queued; without the scoped cwd and
        # the read-only sandbox flag the harness log shows otherwise.
        receipt = self.submit()
        declined = self.submit(harness="claude", task="please-decline this")
        out = self.serve()
        self.assertEqual(sorted((x["receipt"], x["status"]) for x in out["served"]),
                         sorted([(receipt, "done"), (declined, "declined")]))
        d = self.done(receipt)
        self.assertEqual(d["status"], "done")
        self.assertIn("stub answer from codex", d["result"])
        self.assertEqual(len(d["result_sha256"]), 64)
        calls = self.harness_calls()
        self.assertEqual(len(calls), 2)
        codex = [c for c in calls if c.startswith("codex ")][0]
        self.assertIn("--sandbox read-only", codex)
        self.assertIn("cwd=" + str((self.repo / "sub").resolve()), codex)
        self.assertIn("caller=helper-agent", codex)
        claude = [c for c in calls if c.startswith("claude ")][0]
        self.assertIn("--disallowedTools Bash", claude)
        self.assertEqual(self.done(declined)["reason"], "not doing that")
        self.assertEqual(self.serve()["served"], [])           # nothing runs twice
        self.assertEqual(len(self.harness_calls()), 2)
        self.assertEqual(self.gateway("result " + receipt)[1]["status"], "done")

    def test_revoke_between_submit_and_serve_yields_refused_by_grant(self):
        # Without the re-check at serve time the stub harness runs.
        receipt = self.submit()
        self.assertEqual(self.run_tool("fleet-revoke", "helper-agent").returncode, 0)
        out = self.serve()
        self.assertEqual(out["served"], [{"receipt": receipt, "status": "refused-by-grant"}])
        self.assertEqual(self.done(receipt)["reason"], "grant revoked")
        self.assertEqual(self.harness_calls(), [])

    def test_concurrent_serve_processes_each_request_once(self):
        # Removing the serve lock fails this test (no server reports busy;
        # with the rename claim also removed the slow stub runs twice). The
        # rename claim alone is defence in depth under the lock.
        receipts = {self.submit(), self.submit()}
        cmd = [sys.executable, "-B", str(TOOL), "serve", "--once"]
        env = self.env(self.target, FAKE_HARNESS_SLEEP="1")
        procs = [subprocess.Popen(cmd, env=env, stdout=subprocess.PIPE, text=True) for _ in range(3)]
        outs = [json.loads(p.communicate(timeout=60)[0]) for p in procs]
        served = [x["receipt"] for o in outs for x in o["served"]]
        self.assertEqual(sorted(served), sorted(receipts))
        self.assertEqual(len(self.harness_calls()), 2)
        self.assertGreaterEqual(sum(1 for o in outs if o["busy"]), 1)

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
    def test_end_to_end_through_the_forced_command(self):
        # The caller never names itself: the stub sshd picks the identity
        # from the key's authorized_keys line. Without the --key install the
        # submit fails with ssh_failed; without --result there is no answer.
        self.assertEqual(self.grant().returncode, 0)
        task = self.caller_home / "task.md"
        task.write_text("Summarise the repository layout.")
        r = self.run_tool("ask", "buildbox:codex", "--task-file", str(task), "--scope", str(self.repo),
                          "--key", str(self.key), "--json", home=self.caller_home)
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        reply = json.loads(r.stdout)
        self.assertEqual((reply["status"], reply["host"], reply["transport"]), ("queued", "buildbox", "ssh-config"))
        sent = json.loads(self.logs["ssh"].read_text().splitlines()[-1])
        self.assertEqual(sent["command"], "submit")
        self.assertIn("IdentitiesOnly=yes", sent["argv"])
        self.serve()
        r = self.run_tool("ask", "--result", "buildbox", reply["receipt"], "--key", str(self.key),
                          home=self.caller_home)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("status done", r.stdout)
        self.assertIn("stub answer from codex", r.stdout)
        # an outside scope is refused synchronously, end to end
        r = self.run_tool("ask", "buildbox:codex", "--task-file", str(task), "--scope",
                          str(self.target / "work" / "other"), "--key", str(self.key), "--json",
                          home=self.caller_home)
        self.assertEqual((r.returncode, json.loads(r.stdout)["status"]), (6, "refused-by-grant"))
        # after revoke the key no longer opens anything
        self.run_tool("fleet-revoke", "helper-agent")
        r = self.run_tool("ask", "--result", "buildbox", reply["receipt"], "--key", str(self.key),
                          home=self.caller_home)
        self.assertEqual(r.returncode, 3)
        self.assertIn("Permission denied", r.stderr)

    def test_shortcuts_generated_and_pruned(self):
        # Without generation the wrappers are missing; without pruning
        # claude-buildbox survives its removal from --pairs; a file that is
        # not a generated shortcut is never removed.
        dots = self.caller_home / ".ygg" / "dots"
        r = self.run_tool("ask", "shortcuts", "--pairs", "buildbox:claude,buildbox:codex,builder@laptop:codex",
                          "--key", str(self.key), "--ygg-bin", "/opt/example/ygg", "--json", home=self.caller_home)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(sorted(p.name for p in dots.iterdir()), ["claude-buildbox", "codex-buildbox", "codex-laptop"])
        body = (dots / "codex-laptop").read_text()
        self.assertIn("exec /opt/example/ygg ask builder@laptop:codex --key", body)
        self.assertTrue(os.access(dots / "codex-laptop", os.X_OK))
        (dots / "my-notes").write_text("#!/bin/sh\necho mine\n")
        r = self.run_tool("ask", "shortcuts", "--pairs", "buildbox:codex", "--key", str(self.key),
                          "--ygg-bin", "/opt/example/ygg", "--json", home=self.caller_home)
        out = json.loads(r.stdout)
        self.assertEqual(sorted(out["pruned"]), ["claude-buildbox", "codex-laptop"])
        self.assertEqual(sorted(p.name for p in dots.iterdir()), ["codex-buildbox", "my-notes"])

    def test_shortcut_runs_through_the_gateway(self):
        # The generated wrapper is a working door, not just a file.
        self.assertEqual(self.grant().returncode, 0)
        dots = self.caller_home / ".ygg" / "dots"
        self.run_tool("ask", "shortcuts", "--pairs", "buildbox:claude", "--key", str(self.key),
                      "--ygg-bin", str(TOOL), home=self.caller_home)
        task = self.caller_home / "t.md"
        task.write_text("Read the README.")
        r = subprocess.run([str(dots / "claude-buildbox"), "--task-file", str(task), "--scope", str(self.repo),
                            "--json"], env=self.env(self.caller_home), capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        receipt = json.loads(r.stdout)["receipt"]
        r = subprocess.run([str(dots / "claude-buildbox"), "--result", receipt, "--json"],
                           env=self.env(self.caller_home), capture_output=True, text=True, timeout=60)
        self.assertEqual(json.loads(r.stdout)["status"], "queued")


class RegistrationTests(unittest.TestCase):
    def test_verbs_are_registered_in_the_router_and_the_shipment(self):
        # Without the commands.json records `ygg ask` and `ygg fleet grant`
        # are unknown words; without ygg-verbs.json the tool is not dispersed.
        import ygg_command_tree as tree
        path, _, rest = tree.parse(["ask", "buildbox:claude", "--task-file", "t.md", "--scope", "/srv/x"])
        self.assertEqual((path, tree.TREE[path].legacy), (("ask",), ("ygg-ask.py",)))
        self.assertEqual(rest[0], "buildbox:claude")
        self.assertEqual(tree.parse(["ask", "gateway", "--caller", "helper-agent"])[2][0], "gateway")
        for word in ("grant", "revoke", "grants"):
            path, _, _ = tree.parse(["fleet", word])
            self.assertEqual(tree.TREE[path].legacy, ("ygg-ask.py", "fleet-" + word))
            self.assertEqual(tree.TREE[path].component, "ask")
        repo = SKILL.parents[2]
        self.assertEqual((SKILL / "commands.json").read_bytes(),
                         (repo / "tools/swarmharness/introspection/commands.json").read_bytes())
        spec = json.loads((SKILL / "ygg-verbs.json").read_text())
        self.assertIn("ygg-ask.py", spec["tier_base"])
        self.assertIn("ygg-ask.py", spec["executable"])
        self.assertIn("ygg_ask_policy.py", spec["tier_data"])
        for unit in ("ygg-ask-serve.service", "ygg-ask-serve.timer"):
            self.assertTrue((SKILL / "systemd" / unit).is_file(), unit)


if __name__ == "__main__":
    unittest.main()
