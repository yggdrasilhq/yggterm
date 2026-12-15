"""Shared fixtures for the ygg v1 join/status suite.

The stand-in `ssh` is a loopback peer: it parses OpenSSH-style arguments,
emulates which trust sources the flags enable, joins the remaining words with
spaces exactly as OpenSSH does, and hands the single command string to a real
`sh -c` inside a separate throwaway home that runs the real `ygg`. Every host
name here is an invented example.test name.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
from pathlib import Path
import pwd
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

SKILL_DIR = Path(__file__).resolve().parents[1]
REPO_ROOT = SKILL_DIR.parents[2]
sys.path.insert(0, str(SKILL_DIR))

import ygg_command_tree  # noqa: E402
import ygg_v1  # noqa: E402

LOGIN = pwd.getpwuid(os.getuid()).pw_name

FAKE_SSH = r'''#!/usr/bin/env python3
import json, os, shlex, subprocess, sys, time
from pathlib import Path

state = json.loads(Path(os.environ["FAKE_SSH_STATE"]).read_text())
args = sys.argv[1:]
opts, cfg, login, i = {}, None, None, 0
while i < len(args):
    a = args[i]
    if a == "--":
        i += 1
        break
    if a == "-F":
        cfg, i = args[i + 1], i + 2
    elif a == "-l":
        login, i = args[i + 1], i + 2
    elif a == "-o":
        k, _, v = args[i + 1].partition("=")
        opts[k], i = v, i + 2
    else:
        i += 1
host, command = args[i], " ".join(args[i + 1:])
data = sys.stdin.buffer.read()
with open(os.environ["FAKE_SSH_LOG"], "a") as fh:
    fh.write(json.dumps({"argv": args, "host": host, "command": command, "stdin_len": len(data),
                         "env_keys": sorted(os.environ)}) + "\n")

def read_conf(path):
    out = {}
    try:
        for line in Path(path).read_text().splitlines():
            parts = line.split(None, 1)
            if len(parts) == 2:
                out[parts[0]] = parts[1].strip()
    except OSError:
        pass
    return out

cfgopts = read_conf(cfg or os.path.join(os.environ["HOME"], ".ssh", "config"))
def eff(k):
    return opts.get(k, cfgopts.get(k))

def read_known(path):
    keys = set()
    if not path or path == "/dev/null":
        return keys
    try:
        for line in Path(path).read_text().splitlines():
            p = line.split()
            if len(p) >= 3 and p[0] == host:
                keys.add((p[1], p[2]))
    except OSError:
        pass
    return keys

trusted = set()
trusted |= read_known(eff("UserKnownHostsFile") or os.path.join(os.environ["HOME"], ".ssh", "known_hosts"))
trusted |= read_known(eff("GlobalKnownHostsFile") or state.get("global_known_hosts"))
khc = eff("KnownHostsCommand")
if khc and khc != "none":
    out = subprocess.run(["sh", "-c", khc], capture_output=True, text=True).stdout
    for line in out.splitlines():
        p = line.split()
        if len(p) >= 3:
            trusted.add((p[1], p[2]))

def die(msg, rc=255):
    sys.stderr.write(msg + "\n")
    sys.exit(rc)

peer = state["peers"].get(host)
if peer is None:
    die("ssh: Could not resolve hostname " + host)
if peer.get("down"):
    die("ssh: connect to host " + host + " port 22: Connection refused")
if peer.get("hang"):
    time.sleep(60)
algos = eff("HostKeyAlgorithms")
if algos and peer["algo"] not in algos.split(","):
    die("Unable to negotiate: no matching host key type found.")
if (peer["algo"], peer["key"]) not in trusted and eff("StrictHostKeyChecking") == "yes":
    die("Host key verification failed.")
if peer.get("auth_failed") or login != peer["login"]:
    die(host + ": Permission denied (publickey).")
if peer.get("stderr_canary"):
    sys.stderr.write(peer["stderr_canary"] + "\n")
if peer.get("delay"):
    time.sleep(peer["delay"])
if peer.get("override_stdout") is not None:
    nonce = ""
    words = shlex.split(command)
    if "--nonce" in words:
        nonce = words[words.index("--nonce") + 1]
    sys.stdout.write(peer["override_stdout"].replace("{nonce}", nonce))
    sys.exit(peer.get("override_rc", 0))
env = {"HOME": peer["home"], "PATH": peer["path"], "USER": login, "LOGNAME": login}
res = subprocess.run(["sh", "-c", command], input=data, env=env, capture_output=True)
sys.stdout.buffer.write(res.stdout)
sys.stderr.buffer.write(res.stderr)
sys.exit(res.returncode)
'''

FAKE_TAILSCALE = r'''#!/usr/bin/env python3
import json, os, sys, time
from pathlib import Path
state = json.loads(Path(os.environ["FAKE_TS_STATE"]).read_text())
with open(os.environ["FAKE_TS_LOG"], "a") as fh:
    fh.write(json.dumps(sys.argv[1:]) + "\n")
if state.get("hang"):
    time.sleep(60)
if state.get("denied"):
    sys.stderr.write("tailscale ACL denied\n")
    sys.exit(1)
out = {"Peer": {str(i): p for i, p in enumerate(state["peers"])}, "User": state["users"]}
if state.get("self") is not None:
    out["Self"] = state["self"]
print(json.dumps(out))
'''


# A stand-in for `systemctl --user show`. A test states what the manager would
# answer in `systemd.json` in the caller's home; without it the manager has no
# units. No test reaches a real user manager.
FAKE_SYSTEMCTL = r'''#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
path = Path(os.environ["HOME"]) / "systemd.json"
doc = json.loads(path.read_text()) if path.exists() else {}
units = doc.get("units", {})
args = sys.argv[1:]
wanted = [a.split("=", 1)[1] for a in args if a.startswith("--property=")]
names = []
for name in args[args.index("--") + 1:]:
    if "@." in name:
        sys.stderr.write("neither a valid invocation ID nor unit name\n")
        sys.exit(1)
    if name == "*.timer":
        names += [n for n in units if n.endswith(".timer")]
    else:
        names.append(name)
blocks = []
for name in names:
    known = units.get(name, {"ActiveState": "inactive", "Triggers": ""})
    blocks.append("".join(f"{k}={v}\n" for k, v in [("Id", name), *known.items()] if k in wanted))
sys.stdout.write("\n".join(blocks))
if doc.get("rc", 0):
    sys.stderr.write("Failed to connect to bus\n")
sys.exit(doc.get("rc", 0))
'''


# A stand-in for the dispersal installer: records how it was called and, in
# its default mode, makes `ygg` appear on the peer's non-interactive PATH.
FAKE_INSTALLER = r'''#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
with open(os.environ["FAKE_INST_LOG"], "a") as fh:
    fh.write(json.dumps({"argv": sys.argv[1:], "env_keys": sorted(os.environ)}) + "\n")
mode = os.environ.get("FAKE_INST_MODE", "ok")
if mode == "fail":
    sys.stderr.write("installer failed for 192.0.2.1 secret-peer-text\n")
    sys.exit(1)
if mode == "ok":
    launcher = Path(os.environ["FAKE_INST_BIN"]) / "ygg"
    launcher.write_text('#!/bin/sh\nexec /usr/bin/python3 -B "%s" "$@"\n' % os.environ["FAKE_INST_ENTRY"])
    launcher.chmod(0o755)
print(json.dumps({"hosts": {}}))
'''


def make_key(seed: str, algo: str = "ssh-ed25519") -> str:
    t = algo.encode()
    payload = hashlib.sha256(seed.encode()).digest()
    blob = len(t).to_bytes(4, "big") + t + len(payload).to_bytes(4, "big") + payload
    return base64.b64encode(blob).decode()


def iso(offset: float = 0.0) -> str:
    return ygg_v1.utc_now_iso(time.time() + offset)


def tree_snapshot(path: Path) -> dict:
    out = {}
    for p in sorted(Path(path).rglob("*")):
        st = p.lstat()
        out[str(p.relative_to(path))] = (st.st_mode, st.st_size, st.st_mtime_ns) if p.is_file() else (st.st_mode,)
    return out


class V1Base(unittest.TestCase):
    PEERS = ("host-b",)

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="ygg-v1-test-")
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.home = self.base / "home"
        self.home.mkdir(mode=0o700)
        self.root = self.home / ".ygg"
        self.bin = self.base / "bin"
        self.bin.mkdir()
        self.ssh_log = self.base / "ssh.jsonl"
        self.ts_log = self.base / "ts.jsonl"
        for name, text in (("ssh", FAKE_SSH), ("tailscale", FAKE_TAILSCALE), ("systemctl", FAKE_SYSTEMCTL)):
            (self.bin / name).write_text(text)
            (self.bin / name).chmod(0o755)
        self._env = dict(os.environ)
        self.addCleanup(self._restore)
        os.environ.update({
            "HOME": str(self.home), "XDG_CONFIG_HOME": str(self.home / ".config"),
            "PATH": f"{self.bin}:{self._env['PATH']}",
            "FAKE_SSH_STATE": str(self.base / "ssh.json"), "FAKE_SSH_LOG": str(self.ssh_log),
            "FAKE_TS_STATE": str(self.base / "ts.json"), "FAKE_TS_LOG": str(self.ts_log),
        })
        for k in ("YGG_ROOT", "YGG_REMOTE_HOP", "YGG_RELEASE_BUNDLE"):
            os.environ.pop(k, None)
        self.ssh = {"peers": {}, "global_known_hosts": str(self.base / "etc_known_hosts")}
        self.ts = {"peers": [], "users": {"1": {"LoginName": "owner@example.test"}},
                   "self": {"ID": "nSelf", "HostName": "host-a", "UserID": 1}}
        self.init_root(self.root, "host-id-a", "root-id-a")
        ygg_v1.ensure_ssh_config(self.root)
        self.peers = {}
        for alias in self.PEERS:
            self.add_peer(alias)
        self.save()

    def _restore(self):
        os.environ.clear()
        os.environ.update(self._env)

    # ---- fixtures ---------------------------------------------------------
    def init_root(self, root: Path, host_id: str, root_id: str):
        ygg_v1.ensure_dir(root, 0o700)
        ygg_v1.atomic_write_json(root / "root.json", {
            "schema_version": 1, "contract_version": 1, "layout_epoch": 1,
            "host_id": host_id, "root_id": root_id})

    def add_peer(self, alias: str, host: str | None = None):
        host = host or f"{alias}.example.test"
        phome = self.base / f"peer-{alias}"
        pbin = phome / "bin"
        pbin.mkdir(parents=True, exist_ok=True)
        if alias in self.peers:
            self.ssh["peers"].pop(self.peers[alias]["host"], None)
        self.write_launcher(pbin)
        (pbin / "systemctl").write_text(FAKE_SYSTEMCTL)
        (pbin / "systemctl").chmod(0o755)
        self.init_root(phome / ".ygg", f"host-id-{alias}", f"root-id-{alias}")
        key = make_key("server-" + alias)
        self.ssh["peers"][host] = {"home": str(phome), "path": f"{pbin}:/usr/bin:/bin", "login": LOGIN,
                                   "algo": "ssh-ed25519", "key": key}
        self.peers[alias] = {"home": phome, "root": phome / ".ygg", "host": host, "key": key, "bin": pbin}
        return self.peers[alias]

    @property
    def entry_script(self) -> Path:
        """What a `ygg` invocation runs: the shipped entry point, unless a test
        about live rows opted in with `set_session_authority`."""
        return self.base / "ygg-authority.py" if getattr(self, "authority", False) else SKILL_DIR / "ygg-inspect.py"

    def write_launcher(self, pbin: Path):
        launcher = pbin / "ygg"
        launcher.write_text(f'#!/bin/sh\nexec /usr/bin/python3 -B "{self.entry_script}" "$@"\n')
        launcher.chmod(0o755)

    def set_session_authority(self):
        """No shipped component counts leases, and session counts come from
        real native stores. To exercise the fleet join over chosen numbers, wrap
        the entry point for this host and every test peer: a root holding the
        file that `write_authority` writes reports those counts."""
        (self.base / "ygg-authority.py").write_text(
            "import json, runpy, sys\n"
            f"sys.path.insert(0, {str(SKILL_DIR)!r})\n"
            "import ygg_v1\n"
            "shipped = ygg_v1._local_row\n"
            "def counted(root, name, nonce, now):\n"
            "    row, cov, errors = shipped(root, name, nonce, now)\n"
            "    path = root / 'test-authority.json'\n"
            "    if not path.exists():\n"
            "        return row, cov, errors\n"
            "    row.update(json.loads(path.read_text()), error_code=None)\n"
            "    return row, ygg_v1.make_coverage(name, 'live', 'ok', row['as_of'], row['ttl_seconds']), []\n"
            "ygg_v1._local_row = counted\n"
            f"runpy.run_path({str(SKILL_DIR / 'ygg-inspect.py')!r}, run_name='__main__')\n")
        self.authority = True
        for peer in self.peers.values():
            self.write_launcher(peer["bin"])

    def install_dispatch(self, home: Path, state: str = "active", timer: str = "example-review.timer"):
        """An operator's units and the manager's matching answer for them."""
        service = timer.replace(".timer", ".service")
        self.systemd(home, {timer: {"ActiveState": state, "Triggers": service},
                            service: {"ExecStart": self.exec_start()}})

    def exec_start(self, program: str | None = None) -> str:
        program = program or f"/opt/example/{ygg_v1.DISPATCH_BOOTSTRAP}"
        return f"{{ path=/usr/bin/python3 ; argv[]=/usr/bin/python3 -I -B {program} ; ignore_errors=no }}"

    def systemd(self, home: Path, units: dict, rc: int = 0):
        """Unit files by name (their content is never what decides) and what
        the user manager answers about them."""
        unit_dir = home / ".config" / "systemd" / "user"
        unit_dir.mkdir(parents=True, exist_ok=True)
        for name in units:
            (unit_dir / name).write_text("")
        (home / "systemd.json").write_text(json.dumps({"units": units, "rc": rc}))

    def fake_installer(self, alias: str, mode: str = "ok") -> dict:
        """Env for a join whose peer has no `ygg`: the installer script is the
        injected stand-in, and `ygg` is removed from the peer until it runs."""
        script = self.base / "fake-disperse.py"
        script.write_text(FAKE_INSTALLER)
        self.inst_log = self.base / "installer.jsonl"
        launcher = self.peers[alias]["bin"] / "ygg"
        if launcher.exists():
            launcher.unlink()
        return {"YGG_DISPERSE": str(script), "FAKE_INST_LOG": str(self.inst_log), "FAKE_INST_MODE": mode,
                "FAKE_INST_BIN": str(self.peers[alias]["bin"]), "FAKE_INST_ENTRY": str(self.entry_script)}

    def installer_calls(self) -> list:
        if not getattr(self, "inst_log", None) or not self.inst_log.exists():
            return []
        return [json.loads(line) for line in self.inst_log.read_text().splitlines()]

    def save(self):
        (self.base / "ssh.json").write_text(json.dumps(self.ssh))
        (self.base / "ts.json").write_text(json.dumps(self.ts))

    def peer_state(self, alias: str) -> dict:
        return self.ssh["peers"][self.peers[alias]["host"]]

    def pin(self, alias: str, key: str | None = None, algo: str = "ssh-ed25519"):
        p = self.peers[alias]
        ygg_v1.atomic_write_bytes(self.root / "config" / "fleet" / "known_hosts" / f"{alias}.pub",
                                  f"{p['host']} {algo} {key or p['key']}\n".encode())

    def target(self, alias: str) -> str:
        return f"{LOGIN}@{self.peers[alias]['host']}"

    def ygg(self, *args, env=None, home=None, input=None, timeout=60):
        e = dict(os.environ)
        if home is not None:
            e["HOME"] = str(home)
        e.update(env or {})
        return subprocess.run(["/usr/bin/python3", "-B", str(self.entry_script), *args],
                              env=e, capture_output=True, text=True, input=input, timeout=timeout)

    def join(self, alias: str, *extra, env=None):
        return self.ygg("join", self.target(alias), "--json", *extra, env=env)

    def enroll(self, alias: str = "host-b", *extra):
        self.pin(alias)
        r = self.join(alias, *extra)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        return json.loads(r.stdout)

    def ssh_calls(self) -> list:
        if not self.ssh_log.exists():
            return []
        return [json.loads(line) for line in self.ssh_log.read_text().splitlines()]

    def hosts_doc(self) -> dict:
        return json.loads((self.root / "config" / "fleet" / "hosts.json").read_text())

    def write_authority(self, root: Path, running: int = 0, leases: int = 0):
        (root / "test-authority.json").write_text(json.dumps({
            "sessions_summary": dict(ygg_v1.empty_sessions_summary(), running=running), "leases_active": leases}))

    def child_envelope(self, alias: str, **over) -> str:
        """A well-formed peer reply for `status --local`, as JSON with a {nonce} slot."""
        p = self.peers[alias]
        row = {"name": alias, "host_id": f"host-id-{alias}", "root_id": f"root-id-{alias}", "ssh_login": LOGIN,
               "reachability": "reachable", "as_of": iso(), "ttl_seconds": 30, "effective_ttl_seconds": 30,
               "sample_nonce": "{nonce}", "latency_ms": 1, "ygg_version": "1.0.0",
               "services": {"daemon": "unknown", "dispatch": "live"},
               "sessions_summary": dict(ygg_v1.empty_sessions_summary(), running=2),
               "leases_active": 1, "error_code": None}
        row.update(over.pop("row", {}))
        env = {"schema_version": 1, "ok": True, "command": ["status"], "as_of": iso(),
               "coverage": [{"source": alias, "quality": "live", "reason": "ok", "as_of": iso(), "ttl_seconds": 30}],
               "data": {"snapshot_id": "snap-remote", "config_hash": "0" * 64,
                        "totals": {"live_hosts": 1, "non_live_hosts": 0, "scope": "live_only",
                                   "sessions_summary": row["sessions_summary"], "leases_active": 1},
                        "hosts": [row]},
               "errors": []}
        env.update(over)
        return json.dumps(env)
