"""Qualification of the signed per-user release bundle.

A bundle is built with a throwaway key, delivered to a directory of its own and
installed into an empty HOME with a PATH holding only the declared commands: no
repository, no GUI, no proxy. The installed copy is then driven as a user would.

The Rust binaries are stand-ins unless $YGG_BUNDLE_BIN_DIR names prebuilt ones;
nothing is compiled here and nothing reaches the network or a service manager.
"""
from __future__ import annotations

import ast
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib
import unittest

SKILL_DIR = Path(__file__).resolve().parents[1]
REPO_ROOT = SKILL_DIR.parents[2]
sys.path.insert(0, str(SKILL_DIR))
import ygg_v1  # noqa: E402

BUILDER = REPO_ROOT / "scripts" / "package-ygg-bundle.py"
INSTALLER = REPO_ROOT / "scripts" / "ygg-bundle-install.py"
VERSION = tomllib.loads((REPO_ROOT / "Cargo.toml").read_text())["workspace"]["package"]["version"]
# What a bundle declares it needs, plus what `ygg init` checks for.
HOST_COMMANDS = ("bash", "sh", "env", "python3", "openssl", "readlink", "dirname", "flock")


def fake_binaries(where: Path, version: str) -> Path:
    where.mkdir()
    for name in ("yggterm-headless", "ynpm"):
        (where / name).write_text(f"#!/bin/sh\necho {version}\n")
        (where / name).chmod(0o755)
    return where


def make_key(where: Path) -> Path:
    subprocess.run(["openssl", "genpkey", "-algorithm", "Ed25519", "-out", str(where)], check=True, capture_output=True)
    return where


def build(out: Path, key: Path, bin_dir: Path, seq: int = 1) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, "-B", str(BUILDER), "--release-seq", str(seq), "--key", str(key),
                           "--bin-dir", str(bin_dir), "--out", str(out)], capture_output=True, text=True, timeout=120)


class CleanHost:
    def __init__(self, base: Path):
        self.home = base / "home"
        self.home.mkdir(parents=True, mode=0o700)
        path = base / "path"
        path.mkdir()
        # the install script arrives by its own channel, never with the bundle
        self.installer = Path(shutil.copy2(INSTALLER, base / "ygg-bundle-install.py"))
        for name in HOST_COMMANDS:
            found = shutil.which(name)
            if found is None:
                raise unittest.SkipTest(f"{name} is not available")
            (path / name).symlink_to(found)
        (path / "ssh").write_text("#!/bin/sh\nexit 255\n")  # present, and reaches nothing
        (path / "ssh").chmod(0o755)
        (path / "systemctl").write_text("#!/bin/sh\nexit 0\n")  # a user systemd with no units
        (path / "systemctl").chmod(0o755)
        self.env = {"HOME": str(self.home), "PATH": str(path)}

    def run(self, *argv):
        return subprocess.run([str(a) for a in argv], env=self.env, cwd=str(self.home), capture_output=True,
                              text=True, timeout=120, stdin=subprocess.DEVNULL)

    def ygg(self, *argv):
        return self.run(self.home / ".local" / "bin" / "ygg", *argv)

    def install(self, bundle: Path, pin: str):
        return self.run("python3", "-I", "-B", self.installer, "--bundle", bundle, "--trust-key-sha256", pin)


class BundleQualification(unittest.TestCase):
    """One build and one install, shared by every observation of it."""

    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory(prefix="ygg-bundle-test-")
        cls.addClassCleanup(tmp.cleanup)
        cls.base = Path(tmp.name)
        prebuilt = os.environ.get("YGG_BUNDLE_BIN_DIR")
        cls.bin_dir = Path(prebuilt) if prebuilt else fake_binaries(cls.base / "built", VERSION)
        cls.key = make_key(cls.base / "key.pem")
        made = build(cls.base / "out", cls.key, cls.bin_dir)
        assert made.returncode == 0, made.stdout + made.stderr
        cls.bundle = Path(shutil.copytree(cls.base / "out", cls.base / "delivered"))
        cls.pin = hashlib.sha256((cls.bundle / "release-signing.pub").read_bytes()).hexdigest()
        cls.host = CleanHost(cls.base / "host")
        cls.installed = cls.host.install(cls.bundle, cls.pin)
        assert cls.installed.returncode == 0, cls.installed.stdout + cls.installed.stderr
        cls.init = cls.host.ygg("init")
        cls.release = (cls.host.home / ".ygg" / "bin" / "ygg").resolve().parent

    def test_first_run_commands_work_from_the_installed_copy(self):
        self.assertEqual(self.init.returncode, 0, self.init.stdout + self.init.stderr)
        shown = self.host.ygg("--help")
        self.assertEqual((shown.returncode, "Next words:" in shown.stdout), (0, True), shown.stderr)
        who = self.host.ygg("whoami", "--json")
        self.assertEqual(who.returncode, 0, who.stdout + who.stderr)
        self.assertTrue(json.loads(who.stdout)["ok"])
        version = json.loads(self.host.ygg("version", "--json").stdout)
        self.assertEqual(version["frontend"]["version"], VERSION)

    def test_local_status_is_the_documented_healthy_answer(self):
        """A fresh install scans its own (empty) session stores, so it is live
        and exits 0; nothing counts leases. Anything else is a failed install."""
        who = json.loads(self.host.ygg("whoami", "--json").stdout)["data"]
        result = self.host.ygg("status", "--local", "--json")
        doc = json.loads(result.stdout)
        ygg_v1.validate_envelope(doc, "status")
        self.assertEqual((result.returncode, doc["ok"], doc["errors"]), (0, True, []), result.stderr)
        self.assertEqual([(c["quality"], c["reason"]) for c in doc["coverage"]], [("live", "ok")])
        [row] = doc["data"]["hosts"]
        self.assertEqual({k: row[k] for k in ("host_id", "root_id", "ssh_login", "reachability", "ygg_version",
                                              "sessions_summary", "leases_active", "services", "error_code")},
                         {**who, "reachability": "reachable", "ygg_version": VERSION,
                          "sessions_summary": ygg_v1.empty_sessions_summary(), "leases_active": "unknown",
                          "services": {"daemon": "unknown", "dispatch": "off"}, "error_code": None})
        self.assertEqual(doc["data"]["totals"]["live_hosts"], 1)
        documented = (REPO_ROOT / "docs" / "release-bundle.md").read_text()
        self.assertIn("A healthy `ygg status --local --json` exits 0", documented)

    def test_the_bundle_carries_nothing_that_runs_before_the_pin_is_checked(self):
        arch = ygg_v1.local_arch()
        self.assertEqual(sorted(p.name for p in (self.base / "out").iterdir()),
                         ["manifest.json", "manifest.json.sig", "release-signing.pub", f"ygg-{VERSION}-{arch}.tar.gz"])

    def test_no_deployment_value_is_shipped(self):
        """A deployment's own names stay out of this public file: its release
        process points $YGG_DEPLOYMENT_PATTERNS at a private list, one regular
        expression per line, added to the generic check here."""
        forbidden = [r"-home-(?!user\b)[a-z]+-"]  # a namespace made from a real home
        listed = os.environ.get("YGG_DEPLOYMENT_PATTERNS")
        if listed:
            forbidden += [p for p in Path(listed).read_text().splitlines() if p and not p.startswith("#")]
        found = []
        for path in sorted(self.release.rglob("*")):
            if path.name in ("yggterm-headless", "ynpm") or not path.is_file() or "__pycache__" in path.parts:
                continue
            for number, line in enumerate(path.read_text().splitlines(), 1):
                if any(re.search(pattern, line) for pattern in forbidden):
                    found.append(f"{path.relative_to(self.release)}:{number}: {line.strip()[:90]}")
        self.assertEqual(found, [])

    def test_deployment_values_come_from_the_local_site_file(self):
        probe = ("import sys, json; sys.path.insert(0, sys.argv[1]); import ygg_site as s;"
                 "print(json.dumps([s.primary_host(), s.fleet_hosts(), s.checkouts()]))")
        host = CleanHost(self.base / "site")
        unset = json.loads(host.run("python3", "-B", "-c", probe, self.release).stdout)
        me = ygg_v1.socket.gethostname().split(".")[0]
        self.assertEqual(unset, [me, [me], ["~/src"]])
        site = host.home / ".ygg" / "config" / "site.json"
        site.parent.mkdir(parents=True)
        site.write_text(json.dumps({"primary_host": "host-a", "fleet_hosts": ["host-a", "host-b"],
                                    "checkouts": ["~/code"]}))
        self.assertEqual(json.loads(host.run("python3", "-B", "-c", probe, self.release).stdout),
                         ["host-a", ["host-a", "host-b"], ["~/code"]])

    def test_admission_defers_without_a_readable_authority(self):
        probe = ("import importlib.util as u, sys, json; from pathlib import Path;"
                 "s = u.spec_from_file_location('m', sys.argv[1]); m = u.module_from_spec(s); s.loader.exec_module(m);"
                 "print(json.dumps(m.budget_op(Path(sys.argv[2]), {'action': 'status'})))")
        host = CleanHost(self.base / "budget")
        site = host.home / ".ygg" / "config" / "site.json"
        site.parent.mkdir(parents=True)

        def ask():
            result = host.run("python3", "-B", "-c", probe, self.release / "ygg-memory.py", host.home / "hub")
            self.assertEqual(result.returncode, 0, result.stderr)
            return json.loads(result.stdout).get("error")

        self.assertEqual(ask(), "authority-unreachable")  # nothing names one
        site.write_text('{"primary_host": "host-a",}')  # a hand edit that does not parse
        self.assertEqual(ask(), "authority-unreachable")
        site.write_text('{"primary_host": "local"}')
        self.assertIsNone(ask())

    def test_the_other_local_verbs_load_their_modules(self):
        for argv in (("memory", "now"), ("ynpm", "--version"), ("fs", "status"),
                     ("agents", "ps", "--json")):
            result = self.host.ygg(*argv)
            self.assertEqual(result.returncode, 0, f"{argv}: {result.stdout}{result.stderr}")
        # 3: an honest "unknown" or "absent" on a bare host, never a failed import
        for argv in (("ledger", "list"), ("dream", "status"), ("swarm", "status")):
            result = self.host.ygg(*argv)
            self.assertIn(result.returncode, (0, 3), f"{argv}: {result.stderr}")
            self.assertNotIn("Traceback", result.stderr, argv)
            self.assertNotIn("adapter_unavailable", result.stdout, argv)

    def test_every_shipped_module_compiles_on_the_host_interpreter(self):
        # run the suite with the declared minimum first on PATH to hold that floor
        probe = ("import pathlib, sys\n"
                 "for p in pathlib.Path(sys.argv[1]).rglob('*.py'): compile(p.read_bytes(), str(p), 'exec')")
        result = self.host.run("python3", "-B", "-c", probe, self.release)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_every_import_resolves_inside_the_bundle_or_is_declared(self):
        inventory = json.loads((self.release / "bundle.json").read_text())
        declared = set(inventory["requirements"]["python"]["optional_modules"])
        kernel = self.release / "swarmharness"
        missing = []
        for source in self.release.rglob("*.py"):
            for node in ast.walk(ast.parse(source.read_bytes())):
                names = [a.name for a in node.names] if isinstance(node, ast.Import) else \
                    [node.module] if isinstance(node, ast.ImportFrom) and node.level == 0 else []
                for top in (n.split(".")[0] for n in names):
                    if top in sys.stdlib_module_names or top in declared:
                        continue
                    if not any((d / f"{top}.py").is_file() or (d / top / "__init__.py").is_file()
                               for d in (source.parent, self.release, kernel)):
                        missing.append(f"{source.relative_to(self.release)}: {top}")
        self.assertEqual(missing, [])

    def test_the_inventory_matches_what_was_installed(self):
        inventory = json.loads((self.release / "bundle.json").read_text())
        for item in inventory["files"]:
            self.assertEqual(hashlib.sha256((self.release / item["path"]).read_bytes()).hexdigest(),
                             item["sha256"], item["path"])
        self.assertEqual(inventory["version"], VERSION)
        self.assertEqual(inventory["requirements"]["python"]["modules"], [])
        paths = {item["path"] for item in inventory["files"]}
        self.assertLessEqual({"ygg", "yggterm-headless", "ynpm", "swarmharness/introspection/adapters.py"}, paths)
        self.assertEqual([p for p in paths if Path(p).name.startswith("test_")], [])

    def test_the_installed_release_can_bootstrap_a_peer(self):
        probe = ("import importlib.util as u, sys;"
                 "s = u.spec_from_file_location('d', sys.argv[1]); d = u.module_from_spec(s); s.loader.exec_module(d);"
                 "r = d.resolve_ssot(None); d.load_shipment(r); print(r, d.repo_commit(r))")
        result = self.host.run("python3", "-B", "-c", probe, self.release / "ygg-disperse.py")
        self.assertEqual((result.returncode, result.stdout.split()), (0, [str(self.release), "unknown"]),
                         result.stderr)

    def test_a_later_release_replaces_the_active_one_and_an_earlier_one_cannot(self):
        host = CleanHost(self.base / "upgrade")
        later = self.base / "later"
        made = build(later, self.key, self.bin_dir, seq=2)
        self.assertEqual(made.returncode, 0, made.stderr)
        self.assertEqual(host.install(self.bundle, self.pin).returncode, 0)
        self.assertEqual(host.install(later, self.pin).returncode, 0)
        old = host.install(self.bundle, self.pin)
        self.assertEqual(old.returncode, 1, old.stdout)
        self.assertEqual(host.run(host.home / ".local" / "bin" / "yggterm-headless", "--version").returncode, 0)

    def test_an_installed_host_accepts_the_stream_a_joining_host_sends(self):
        host = CleanHost(self.base / "peer")
        self.assertEqual(host.install(self.bundle, self.pin).returncode, 0)
        later = self.base / "pushed"
        self.assertEqual(build(later, self.key, self.bin_dir, seq=3).returncode, 0)
        # the sender is the installed host above, trusting the key it pinned
        stream, _ = ygg_v1.stage_release_for_peer(later, self.host.home / ".ygg", self.pin)
        result = subprocess.run([str(host.home / ".local" / "bin" / "ygg"), "release", "install", "--stdin", "--json"],
                                env=host.env, cwd=str(host.home), input=stream, capture_output=True, timeout=120)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        state = json.loads((host.home / ".ygg" / "config" / "trust" / "release-state.json").read_text())
        self.assertEqual(state["min_release_seq"], 3)

    def test_an_unpinned_key_or_altered_bytes_install_nothing(self):
        host = CleanHost(self.base / "refused")
        altered = Path(shutil.copytree(self.bundle, self.base / "altered"))
        with open(next(altered.glob("*.tar.gz")), "ab") as fh:
            fh.write(b"x")
        edited = Path(shutil.copytree(self.bundle, self.base / "edited"))
        (edited / "manifest.json").write_bytes((edited / "manifest.json").read_bytes().replace(b'"release_seq": 1',
                                                                                              b'"release_seq": 9'))
        for bundle, pin in ((self.bundle, "0" * 64), (altered, self.pin), (edited, self.pin)):
            result = host.install(bundle, pin)
            self.assertEqual(result.returncode, 1, result.stdout)
            self.assertFalse((host.home / ".ygg" / "bin").exists())
            self.assertFalse((host.home / ".local").exists())


class BuilderRefusals(unittest.TestCase):
    def test_a_sequence_no_fresh_host_accepts_is_not_built(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            result = build(base / "out", make_key(base / "key.pem"), fake_binaries(base / "bin", VERSION), seq=0)
            self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
            self.assertFalse((base / "out").exists())

    def test_stale_binaries_are_not_packaged(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            result = build(base / "out", make_key(base / "key.pem"), fake_binaries(base / "old", "0.0.1"))
            self.assertEqual(result.returncode, 1, result.stdout)
            self.assertIn("rebuild the binaries", result.stderr)
            self.assertFalse((base / "out").exists())


if __name__ == "__main__":
    unittest.main()
