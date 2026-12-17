#!/usr/bin/env python3
"""Falsifier suite for ygg v1 `join`, `status`, `remote` and the release installer.

Every test names the finding it closes. All hosts, keys and identities are
invented; each test runs in a throwaway HOME against a loopback stand-in for
ssh that runs the real peer code in a second throwaway HOME.
"""
from __future__ import annotations

import gzip
import hashlib
import io
import importlib.util
import json
import os
from pathlib import Path
import re
import runpy
import shlex
import shutil
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from v1_fixtures import (LOGIN, REPO_ROOT, SKILL_DIR, V1Base, iso, make_key, tree_snapshot,  # noqa: E402
                         ygg_command_tree, ygg_v1)


def codes(doc) -> list:
    return [e["error_code"] for e in doc["errors"]]


# ---------------------------------------------------------------------------
# Wire validator (findings 8, 9) - pure functions, no processes
# ---------------------------------------------------------------------------

class WireValidatorTests(unittest.TestCase):
    def host_row(self, **over):
        row = {"name": "host-b", "host_id": "id-b", "root_id": "root-b", "ssh_login": "user",
               "reachability": "reachable", "as_of": "2026-12-01T10:00:00Z", "ttl_seconds": 30,
               "effective_ttl_seconds": 30, "sample_nonce": "n-1", "latency_ms": 5, "ygg_version": "1.0.0",
               "services": {"daemon": "unknown", "dispatch": "live"},
               "sessions_summary": ygg_v1.empty_sessions_summary(), "leases_active": 0, "error_code": None}
        row.update(over)
        return row

    def status_env(self, **row_over):
        row = self.host_row(**row_over)
        return {"schema_version": 1, "ok": True, "command": ["status"], "as_of": "2026-12-01T10:00:00Z",
                "coverage": [], "errors": [],
                "data": {"snapshot_id": "snap-1", "config_hash": "0" * 64,
                         "totals": {"live_hosts": 1, "non_live_hosts": 0, "scope": "live_only",
                                    "sessions_summary": ygg_v1.empty_sessions_summary(), "leases_active": 0},
                         "hosts": [row]}}

    def test_a_well_formed_status_envelope_passes(self):
        ygg_v1.validate_envelope(self.status_env(), "status")

    def test_finding8_every_constraint_rejects(self):
        bad_rows = [
            {"ygg_version": "../../etc/passwd"}, {"ygg_version": "1.0"}, {"sample_nonce": "a b"},
            {"sample_nonce": "x" * 65}, {"host_id": "a/b"}, {"ssh_login": "Root!"}, {"latency_ms": 60001},
            {"ttl_seconds": 86401}, {"as_of": "2026-13-01T10:00:00Z"}, {"as_of": "yesterday"},
            {"leases_active": ygg_v1.MAX_COUNT + 1}, {"leases_active": True}, {"reachability": "up"},
            {"services": {"daemon": "live", "dispatch": "live", "extra": "x"}},
            {"sessions_summary": dict(ygg_v1.empty_sessions_summary(), running=ygg_v1.MAX_COUNT + 1)},
            {"sessions_summary": dict(ygg_v1.empty_sessions_summary(), extra=1)},
            {"error_code": "not_in_catalogue"}, {"name": "UPPER"},
        ]
        for over in bad_rows:
            with self.assertRaises(ValueError, msg=str(over)):
                ygg_v1.validate_envelope(self.status_env(**over), "status")

    def test_counts_above_ten_thousand_are_exact_and_valid(self):
        """A host with more exited sessions than the old clamp reports the exact count."""
        import ygg_agent
        rows = [{"attention": "exited"}] * 15348
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(ygg_v1, "read_root_json", return_value={"host_id": "id-a", "root_id": "root-a"}), \
                mock.patch.object(ygg_agent, "scan_host", return_value=(rows, None, ())):
            row, cov, _ = ygg_v1._local_row(Path(tmp), "host-a", "n-1", time.time())
        self.assertEqual(row["sessions_summary"]["exited"], 15348)
        ygg_v1.validate_envelope(self.status_env(sessions_summary=row["sessions_summary"]), "status")
        pairs = [(dict(row), {"quality": "live"}), (dict(row), {"quality": "live"})]
        self.assertEqual(ygg_v1.compute_totals(pairs)["sessions_summary"]["exited"], 30696)

    def test_finding8_envelope_level_rejections(self):
        base = self.status_env()
        mutations = [
            lambda e: e.update(command=["status", "not-a-declared-word"]),
            lambda e: e.update(command=["status"] * 9),
            lambda e: e.update(schema_version=True), lambda e: e.update(schema_version=2),
            lambda e: e.update(extra=1), lambda e: e.update(ok="yes"),
            lambda e: e["errors"].append({"source": "x", "error_code": "identity_drift", "remediation": "free text"}),
            lambda e: e["coverage"].append({"source": "x", "quality": "live", "reason": "ok",
                                            "as_of": "2026-12-01T10:00:00Z", "ttl_seconds": 86401}),
            lambda e: e["data"].update(extra=1),
            lambda e: e["data"].update(config_hash="G" * 64),
            lambda e: e["data"]["totals"].update(scope="all"),
            lambda e: e["data"]["totals"].update(live_hosts=257),
        ]
        for mutate in mutations:
            env = json.loads(json.dumps(base))
            mutate(env)
            with self.assertRaises(ValueError):
                ygg_v1.validate_envelope(env, "status")

    def test_finding8_peer_json_is_strict(self):
        for raw in (b'{"a": 1, "a": 2}', b"NaN", b"\xff\xfe", b"x" * (ygg_v1.MAX_PEER_REPLY_BYTES + 1), b"[" * 5000):
            with self.assertRaises(ValueError):
                ygg_v1.parse_peer_json(raw)

    def test_finding9_every_failure_has_a_catalogued_code(self):
        for code in ("host_unreachable", "ssh_auth_failed", "ssh_host_key_untrusted", "tailscale_policy_denied"):
            self.assertIn(code, ygg_v1.ERROR_CATALOG)
            ygg_v1.V1Error(code)  # constructible: no ValueError at the raise site
        self.assertEqual(ygg_v1.classify_ssh_failure(b"ssh: connect to host x port 22: Connection refused"), "host_unreachable")
        self.assertEqual(ygg_v1.classify_ssh_failure(b"x: Permission denied (publickey)."), "ssh_auth_failed")
        self.assertEqual(ygg_v1.classify_ssh_failure(b"Host key verification failed."), "ssh_host_key_untrusted")
        self.assertEqual(ygg_v1.classify_ssh_failure(b"Connection timed out"), "host_unreachable")


# ---------------------------------------------------------------------------
# Remote execution, pinning and the pre-effect order (findings 1-7, 10-12)
# ---------------------------------------------------------------------------

class RemoteExecutionTests(V1Base):
    PEERS = ("host-b", "host-c")

    def test_successful_whoami_without_identity_refuses_cleanly(self):
        payload = json.dumps({
            "schema_version": 1, "ok": True, "command": ["whoami"], "as_of": iso(),
            "coverage": [], "errors": [], "data": {}}).encode()
        with mock.patch.object(ygg_v1, "ssh_call", return_value=(0, payload)):
            with self.assertRaises(ygg_v1.V1Error) as error:
                ygg_v1.remote_whoami(mock.Mock(alias="host-b"))
        self.assertEqual(error.exception.error_code, "contract_hash_mismatch")

    def test_finding1_row4_each_call_is_one_shlex_quoted_command_string(self):
        self.pin("host-b")
        r = self.join("host-b", "--check-only")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        calls = self.ssh_calls()
        wrapper = ["sh", "-c", 'PATH="$PATH:$HOME/.local/bin"; export PATH; exec "$@"', "sh"]
        self.assertEqual([c["command"] for c in calls], [
            shlex.join(ygg_v1.PYTHON_PROBE),
            shlex.join([*wrapper, "env", "YGG_REMOTE_HOP=1", "ygg", "whoami", "--json"]),
            shlex.join([*wrapper, "env", "YGG_REMOTE_HOP=1", "ygg", "version", "--json"])])
        for c in calls:
            sep = c["argv"].index("--")
            self.assertEqual(len(c["argv"]) - sep, 3, "host then exactly one command string")
        # The python probe contains spaces and a semicolon: it only succeeds
        # when the peer's shell receives it quoted as one argv.
        self.assertIn("; sys.exit", calls[0]["command"])

    def test_finding1_user_text_never_reaches_the_peer_shell(self):
        self.enroll()
        self.ssh_log.unlink(missing_ok=True)
        for tail in (["whoami", ";", "touch", "pwned"], ["status", "--local", "$(id)"], ["dream", "ls"], ["sh", "-c", "id"]):
            r = self.ygg("remote", "host-b", "--", *tail)
            self.assertEqual(r.returncode, 2, tail)
        self.assertEqual(self.ssh_calls(), [])

    def test_finding6_peer_output_is_validated_and_reserialized(self):
        self.enroll()
        canary = "CANARY-raw-peer-text"
        ps = self.peer_state("host-b")
        ps["stderr_canary"] = f"fatal: {canary} /srv/CANARY_PATH"
        self.save()
        r = self.ygg("remote", "host-b", "--", "whoami", "--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn(canary, r.stdout + r.stderr)
        doc = json.loads(r.stdout)
        ygg_v1.validate_envelope(doc, "whoami")
        self.assertEqual(set(doc["data"]), {"host_id", "root_id", "ssh_login"})
        # A hostile reply: extra field + canary text. Refused; nothing echoed.
        evil = json.dumps({"schema_version": 1, "ok": True, "command": ["whoami"], "as_of": iso(), "coverage": [],
                           "errors": [], "data": {"host_id": "host-id-host-b", "root_id": "root-id-host-b",
                                                  "ssh_login": LOGIN, "native_home": canary}})
        ps["override_stdout"] = evil
        self.save()
        r = self.ygg("remote", "host-b", "--", "whoami", "--json")
        self.assertEqual(r.returncode, 3)
        self.assertNotIn(canary, r.stdout + r.stderr)
        ygg_v1.validate_envelope(json.loads(r.stdout), None)

    def test_finding28_no_peer_text_reaches_anything_the_local_root_keeps(self):
        """Cache leakage: raw peer stderr and hostile reply fields must not be
        retained in any file under the local root, cached snapshots included."""
        self.enroll()
        canary = "CANARY-cache-leak-7f3a"
        ps = self.peer_state("host-b")
        ps["stderr_canary"] = f"fatal: {canary}"
        self.save()
        self.assertEqual(self.ygg("remote", "host-b", "--", "whoami", "--json").returncode, 0)
        self.ygg("status", "--refresh", "--json")
        hostile = json.loads(self.child_envelope("host-b"))
        hostile["data"]["hosts"][0]["ygg_version"] = canary
        hostile["data"]["hosts"][0]["name"] = canary
        ps["override_stdout"] = json.dumps(hostile)
        self.save()
        self.ygg("status", "--refresh", "--json")
        self.ygg("status", "--json")
        ps.pop("override_stdout")
        ps["override_stdout"] = "garbage " + canary
        self.save()
        self.ygg("status", "--refresh", "--json")
        kept = [p for p in self.root.rglob("*") if p.is_file()]
        self.assertTrue(any("snapshots" in str(p) for p in kept), "the cache under test exists")
        for p in kept:
            self.assertNotIn(canary.encode(), p.read_bytes(), str(p.relative_to(self.root)))

    def test_finding6_direct_remote_whoami_is_compared_with_the_pinned_identity(self):
        self.enroll()
        ps = self.peer_state("host-b")
        ps["override_stdout"] = json.dumps({"schema_version": 1, "ok": True, "command": ["whoami"], "as_of": iso(),
                                            "coverage": [], "errors": [],
                                            "data": {"host_id": "host-id-evil", "root_id": "root-id-host-b", "ssh_login": LOGIN}})
        self.save()
        r = self.ygg("remote", "host-b", "--", "whoami", "--json")
        self.assertEqual(r.returncode, 3)
        self.assertEqual(codes(json.loads(r.stdout)), ["identity_drift"])

    def test_finding7_no_local_path_or_peer_root_crosses_the_wire(self):
        self.pin("host-b")
        self.assertEqual(self.join("host-b").returncode, 0)
        for c in self.ssh_calls():
            self.assertNotIn(str(self.home), c["command"])
            self.assertNotIn("root.json", c["command"])
            self.assertNotIn("getpwuid", c["command"])
            self.assertNotIn(".ygg", c["command"])

    def test_finding7_peer_supplied_identifiers_are_validated_before_use(self):
        self.pin("host-b")
        ps = self.peer_state("host-b")
        for who in ({"host_id": "../../x", "root_id": "r", "ssh_login": LOGIN},
                    {"host_id": "h", "root_id": "r", "ssh_login": "someone-else"}):
            ps["override_stdout"] = json.dumps({"schema_version": 1, "ok": True, "command": ["whoami"], "as_of": iso(),
                                                "coverage": [], "errors": [], "data": who})
            self.save()
            r = self.join("host-b")
            self.assertEqual(r.returncode, 3, who)
            self.assertFalse((self.root / "config" / "fleet" / "hosts.json").exists())

    def test_finding10_parse_failures_and_components_answer_json(self):
        r = self.ygg("status", "--bogus", "--json")
        self.assertEqual(r.returncode, 2)
        ygg_v1.validate_envelope(json.loads(r.stdout), None)
        r = self.ygg("join", "--json")
        self.assertEqual(r.returncode, 2)
        self.assertFalse(json.loads(r.stdout)["ok"])
        other = self.base / "other-root"
        r = self.ygg("whoami", "--json", "--root", str(other))
        self.assertEqual(r.returncode, 3)
        self.assertEqual(codes(json.loads(r.stdout)), ["fs_root_uninitialized"])
        self.init_root(other, "host-id-other", "root-id-other")
        r = self.ygg("whoami", "--json", "--root", str(other))
        self.assertEqual(json.loads(r.stdout)["data"]["host_id"], "host-id-other")

    def test_finding10_peer_root_is_the_peers_own_configuration(self):
        # The peer keeps its identity in a relocated root; join resolves it
        # through the peer's own configuration, with no root path sent.
        peer = self.peers["host-b"]
        moved = peer["home"] / "elsewhere"
        shutil.move(str(peer["root"]), str(moved))
        cfg = peer["home"] / ".config" / "ygg"
        cfg.mkdir(parents=True)
        (cfg / "root-location.json").write_text(json.dumps({"path": str(moved)}))
        self.pin("host-b")
        r = self.join("host-b", "--check-only")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(json.loads(r.stdout)["data"]["host_id"], "host-id-host-b")

    def test_finding11_help_and_completion_are_answered_locally(self):
        self.enroll()
        self.ssh_log.unlink(missing_ok=True)
        for words in (["--help"], ["help", "status"], ["status", "--help"], ["complete", "--", "sta"]):
            for hop in ({}, {"YGG_REMOTE_HOP": "1"}):
                r = self.ygg("remote", "host-b", "--", *words, env=hop)
                self.assertEqual(r.returncode, 0, (words, hop, r.stderr))
                self.assertTrue(r.stdout.strip())
        self.assertEqual(self.ssh_calls(), [])
        # usage is checked before the hop refusal
        r = self.ygg("remote", "host-b", env={"YGG_REMOTE_HOP": "1"})
        self.assertEqual(r.returncode, 2)
        r = self.ygg("remote", "host-b", "--", "whoami", env={"YGG_REMOTE_HOP": "1"})
        self.assertEqual(r.returncode, 3)
        self.assertIn("YGG_REMOTE_HOP", r.stderr)
        self.assertEqual(self.ssh_calls(), [])


class PinningTests(V1Base):
    PEERS = ("host-b",)

    def test_row4_isolated_trust_flags_defeat_poisoned_user_and_global_trust(self):
        evil = make_key("attacker")
        self.peer_state("host-b")["key"] = evil          # the server now presents another key
        self.save()
        ssh_dir = self.home / ".ssh"
        ssh_dir.mkdir(mode=0o700)
        host = self.peers["host-b"]["host"]
        (ssh_dir / "known_hosts").write_text(f"{host} ssh-ed25519 {evil}\n")
        (self.base / "etc_known_hosts").write_text(f"{host} ssh-ed25519 {evil}\n")
        (ssh_dir / "config").write_text(f"Host *\n  KnownHostsCommand /bin/echo {host} ssh-ed25519 {evil}\n")
        self.pin("host-b", key=make_key("server-host-b"))  # the pin names the real key
        os.environ["ANTHROPIC_API_KEY"] = "sk-secret"
        os.environ["MY_SECRET_TOKEN"] = "tok"
        r = self.join("host-b", "--check-only")
        self.assertEqual(r.returncode, 3, r.stdout)
        self.assertEqual(codes(json.loads(r.stdout)), ["ssh_host_key_untrusted"])
        for c in self.ssh_calls():
            self.assertNotIn("ANTHROPIC_API_KEY", c["env_keys"])
            self.assertNotIn("MY_SECRET_TOKEN", c["env_keys"])
            for flag in ("GlobalKnownHostsFile=/dev/null", "KnownHostsCommand=none", "StrictHostKeyChecking=yes",
                         "UpdateHostKeys=no", "VerifyHostKeyDNS=no", "CheckHostIP=no", "BatchMode=yes",
                         "ForwardAgent=no", "ForwardX11=no", "ClearAllForwardings=yes", "PermitLocalCommand=no"):
                self.assertIn(flag, c["argv"])
            self.assertIn("-F", c["argv"])
        # and the same server with the right key connects, proving the refusal was the pin
        self.peer_state("host-b")["key"] = make_key("server-host-b")
        self.save()
        self.assertEqual(self.join("host-b", "--check-only").returncode, 0)

    def test_row4_tampered_ssh_config_refuses_before_ssh_runs(self):
        self.enroll()
        self.ssh_log.unlink(missing_ok=True)
        cfg = self.root / "config" / "fleet" / "ssh_config"
        cfg.write_text(cfg.read_text() + "ForwardAgent yes\n")
        r = self.ygg("remote", "host-b", "--", "whoami", "--json")
        self.assertEqual((r.returncode, codes(json.loads(r.stdout))), (3, ["ssh_config_tampered"]))
        self.assertEqual(self.ssh_calls(), [])
        cfg.unlink()                                       # missing is refused too, never /dev/null
        r = self.join("host-b", "--check-only")
        self.assertEqual(codes(json.loads(r.stdout)), ["ssh_config_tampered"])
        self.assertEqual(self.ssh_calls(), [])

    def test_row4_whoami_mismatch_stops_every_effect(self):
        self.enroll()
        # the peer is now a different machine behind the same name and key
        ps = self.peer_state("host-b")
        self.init_root(self.peers["host-b"]["root"], "host-id-impostor", "root-id-host-b")
        self.save()
        r = self.join("host-b", "--install", env={"YGG_RELEASE_BUNDLE": str(self.base / "nope")})
        self.assertEqual((r.returncode, codes(json.loads(r.stdout))), (3, ["identity_drift"]))
        self.assertFalse(any("release" in c["command"] for c in self.ssh_calls()))
        self.assertFalse((self.peers["host-b"]["root"] / "config" / "trust").exists())
        self.assertEqual(self.hosts_doc()["hosts"]["host-b"]["host_id"], "host-id-host-b")

    def test_finding3_pin_file_holds_one_entry_and_the_fingerprint_is_checked_every_call(self):
        pin = self.root / "config" / "fleet" / "known_hosts" / "host-b.pub"
        host = self.peers["host-b"]["host"]
        ygg_v1.atomic_write_bytes(pin, f"{host} ssh-ed25519 {make_key('server-host-b')}\n{host} ssh-ed25519 {make_key('other')}\n".encode())
        r = self.join("host-b", "--check-only")
        self.assertEqual(codes(json.loads(r.stdout)), ["ssh_host_key_untrusted"])
        for bad in (f"@cert-authority * ssh-ed25519 {make_key('ca')}\n", f"{host} ssh-ed25519-cert-v01@openssh.com {make_key('c')}\n",
                    f"*.example.test ssh-ed25519 {make_key('w')}\n", f"{host} ssh-ed25519 !!!notbase64\n"):
            ygg_v1.atomic_write_bytes(pin, bad.encode())
            self.assertEqual(self.join("host-b", "--check-only").returncode, 3, bad)
        self.enroll()
        self.assertEqual(len(pin.read_text().splitlines()), 1)
        # later calls: the stored fingerprint is verified, not the mutable file's say-so
        ygg_v1.atomic_write_bytes(pin, f"{host} ssh-ed25519 {make_key('swapped')}\n".encode())
        self.peer_state("host-b")["key"] = make_key("swapped")    # ssh itself is now satisfied by the swapped pin
        self.save()
        r = self.ygg("remote", "host-b", "--", "whoami", "--json")
        self.assertEqual(codes(json.loads(r.stdout)), ["ssh_host_key_untrusted"])
        r = self.ygg("status", "--refresh", "--json")
        self.assertIn("ssh_host_key_untrusted", codes(json.loads(r.stdout)))
        # ordinary rejoin does not silently accept the changed key
        r = self.join("host-b")
        self.assertEqual(codes(json.loads(r.stdout)), ["ssh_host_key_untrusted"])
        self.assertEqual(self.hosts_doc()["hosts"]["host-b"]["host_key_fingerprint"],
                         ygg_v1.parse_pinned_key(f"{host} ssh-ed25519 {make_key('server-host-b')}")["fingerprint"])
        # --re-enroll accepts it once the server really presents that key
        r = self.join("host-b", "--re-enroll")
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertEqual(self.hosts_doc()["hosts"]["host-b"]["host_key_fingerprint"],
                         ygg_v1.parse_pinned_key(pin.read_text())["fingerprint"])

    def test_finding9_transport_faults_are_classified_not_raised(self):
        self.pin("host-b")
        ps = self.peer_state("host-b")
        for flag, code in (("down", "host_unreachable"), ("auth_failed", "ssh_auth_failed")):
            ps.pop("down", None)
            ps.pop("auth_failed", None)
            ps[flag] = True
            self.save()
            r = self.join("host-b", "--check-only")
            self.assertEqual((r.returncode, codes(json.loads(r.stdout))), (3, [code]), flag)
            self.assertNotIn("Traceback", r.stderr)
        ps.pop("auth_failed")
        ps["hang"] = True
        self.save()
        self.enroll_direct()
        with self.assertRaises(ygg_v1.V1Error) as ctx:
            ygg_v1.ssh_call(self.enrollment(), "whoami", timeout=0.5)
        self.assertEqual(ctx.exception.error_code, "host_unreachable")

    def enroll_direct(self):
        host = self.peers["host-b"]["host"]
        pin = ygg_v1.parse_pinned_key(f"{host} ssh-ed25519 {self.peers['host-b']['key']}")
        ygg_v1.atomic_write_json(self.root / "config" / "fleet" / "hosts.json", {
            "schema_version": 1, "last_tx_id": "tx-test", "self": {"name": "host-a"}, "hosts": {"host-b": {
                "host_id": "host-id-host-b", "root_id": "root-id-host-b", "ssh_target": f"{LOGIN}@{host}",
                "ssh_login": LOGIN, "transport": "ssh", "host_key_fingerprint": pin["fingerprint"],
                "host_key_algorithm": "ssh-ed25519"}}})

    def enrollment(self):
        return ygg_v1.Enrollment(self.root, "host-b", self.hosts_doc()["hosts"]["host-b"])

    def test_finding9_remote_python_and_path_are_distinguished(self):
        self.pin("host-b")
        shim = self.peers["host-b"]["home"] / "shim"
        shim.mkdir()
        (shim / "python3").write_text("#!/bin/sh\nexit 1\n")
        (shim / "python3").chmod(0o755)
        ps = self.peer_state("host-b")
        real_path = ps["path"]
        ps["path"] = f"{shim}:{real_path}"
        self.save()
        self.assertEqual(codes(json.loads(self.join("host-b", "--check-only").stdout)), ["remote_python"])
        ps["path"] = "/usr/bin:/bin"                       # python is fine, ygg is not on the PATH
        self.save()
        self.assertEqual(codes(json.loads(self.join("host-b", "--check-only").stdout)), ["remote_path_missing"])


class TailscaleTests(V1Base):
    PEERS = ("host-b",)

    def setUp(self):
        super().setUp()
        self.host = "host-b.tailnet-example.ts.net"
        self.add_peer("host-b", self.host)                 # re-register under the tailnet name
        self.ts["peers"] = [
            {"ID": "nodeB1", "DNSName": self.host + ".", "HostName": "host-b", "UserID": 1, "Online": True},
            {"ID": "nodeX9", "DNSName": "other.tailnet-example.ts.net.", "HostName": "host-b-alias", "UserID": 1, "Online": True}]
        self.save()
        self.pin("host-b")

    def test_finding4_tailscale_only_when_named_or_requested(self):
        r = self.ygg("join", f"{LOGIN}@{self.host}", "--json", "--via", "ssh", "--check-only")
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertFalse(self.ts_log.exists(), "ssh transport must not consult tailscale")
        r = self.ygg("join", f"{LOGIN}@{self.host}", "--json", "--check-only")
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertTrue(self.ts_log.exists())
        self.assertEqual(json.loads(r.stdout)["data"]["transport"], "tailscale_ssh")

    def test_finding4_plain_target_ignores_an_installed_tailscale(self):
        plain = self.add_peer("host-c")
        self.pin("host-c")
        self.save()
        r = self.join("host-c", "--check-only")
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertFalse(self.ts_log.exists())
        self.assertEqual(json.loads(r.stdout)["data"]["transport"], "ssh")

    def test_finding4_matching_is_by_destination_not_alias(self):
        # `--name host-b-alias` must not pick the peer whose HostName is host-b-alias
        shutil.copy(self.root / "config" / "fleet" / "known_hosts" / "host-b.pub",
                    self.root / "config" / "fleet" / "known_hosts" / "host-b-alias.pub")
        r = self.ygg("join", f"{LOGIN}@{self.host}", "--json", "--name", "host-b-alias")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.hosts_doc()["hosts"]["host-b-alias"]["tailscale_node_id"], "nodeB1")

    def test_finding4_node_id_is_required_and_login_and_drift_are_verified(self):
        del self.ts["peers"][0]["ID"]
        self.save()
        self.assertEqual(codes(json.loads(self.ygg("join", f"{LOGIN}@{self.host}", "--json", "--check-only").stdout)),
                         ["tailscale_policy_denied"])
        self.ts["peers"][0]["ID"] = "nodeB1"
        self.save()
        self.assertEqual(self.ygg("join", f"{LOGIN}@{self.host}", "--json").returncode, 0)
        entry = self.hosts_doc()["hosts"]["host-b"]
        self.assertEqual((entry["tailscale_node_id"], entry["tailscale_login"]), ("nodeB1", "owner@example.test"))
        # node id drift
        self.ts["peers"][0]["ID"] = "nodeNEW"
        self.save()
        r = self.ygg("status", "--refresh", "--json")
        self.assertIn("tailscale_identity_drift", codes(json.loads(r.stdout)))
        r = self.ygg("join", f"{LOGIN}@{self.host}", "--json")
        self.assertEqual(codes(json.loads(r.stdout)), ["tailscale_identity_drift"])
        # --re-enroll is the only way through
        r = self.ygg("join", f"{LOGIN}@{self.host}", "--json", "--re-enroll")
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertEqual(self.hosts_doc()["hosts"]["host-b"]["tailscale_node_id"], "nodeNEW")
        # login drift
        self.ts["users"]["1"]["LoginName"] = "someone-else@example.test"
        self.save()
        r = self.ygg("remote", "host-b", "--", "whoami", "--json")
        self.assertEqual(codes(json.loads(r.stdout)), ["tailscale_identity_drift"])

    def test_finding9_a_hung_tailscale_client_is_a_policy_refusal(self):
        self.ts["hang"] = True
        self.save()
        old = ygg_v1.subprocess.run
        def quick(*a, **k):
            k["timeout"] = 0.5
            return old(*a, **k)
        ygg_v1.subprocess.run = quick
        self.addCleanup(setattr, ygg_v1.subprocess, "run", old)
        with self.assertRaises(ygg_v1.V1Error) as ctx:
            ygg_v1.tailscale_peer(self.host, "host-b")
        self.assertEqual(ctx.exception.error_code, "tailscale_policy_denied")


class JoinOrderAndDurabilityTests(V1Base):
    PEERS = ("host-b", "host-c")

    def test_pin_crash_is_journaled_and_rolled_back(self):
        self.pin("host-b")
        path = self.root / "config" / "fleet" / "known_hosts" / "host-b.pub"
        old = path.read_bytes()
        new = old.replace(b"host-b", b"host-c", 1)

        def crash(stage):
            if stage == "after_pin_write":
                raise RuntimeError("crash")

        with self.assertRaises(RuntimeError):
            ygg_v1.commit_fleet_views(self.root, "join", "host-b", lambda h, p, t: (h, p),
                                      fault_hook=crash, pin_next=new)
        self.assertTrue((self.root / "config" / "fleet" / "journal.json").exists())
        self.assertEqual(path.read_bytes(), new)
        ygg_v1.read_fleet_views(self.root)
        self.assertEqual(path.read_bytes(), old)

    def test_row5_check_only_is_strictly_read_only(self):
        self.pin("host-b")
        lock = self.root / "config" / "fleet" / ".fleet.lock"
        before = tree_snapshot(self.root)
        self.assertFalse(lock.exists())
        r = self.join("host-b", "--check-only")
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertFalse(lock.exists())
        self.assertEqual(before, tree_snapshot(self.root))
        # a pending journal is refused, not recovered
        ygg_v1.atomic_write_json(self.root / "config" / "fleet" / "journal.json", {
            "schema_version": 1, "tx_id": "tx-x", "hosts_next": {"hosts": {}}, "peers_next": {"peers": {"p": {}}}}, 0o600)
        before = tree_snapshot(self.root)
        r = self.join("host-b", "--check-only")
        self.assertEqual((r.returncode, codes(json.loads(r.stdout))), (3, ["fleet_journal_pending"]))
        self.assertEqual(before, tree_snapshot(self.root))
        (self.root / "config" / "fleet" / "journal.json").unlink()
        # a targetless repair under --check-only reports and writes nothing
        cfg = self.root / "config" / "fleet" / "ssh_config"
        cfg.write_text("tampered\n")
        before = tree_snapshot(self.root)
        r = self.ygg("join", "--repair-ssh-config", "--check-only", "--json")
        self.assertEqual((r.returncode, codes(json.loads(r.stdout))), (3, ["ssh_config_tampered"]))
        self.assertEqual(before, tree_snapshot(self.root))
        r = self.ygg("join", "--repair-ssh-config", "--json")
        self.assertEqual(r.returncode, 0)
        self.assertTrue(ygg_v1.ssh_config_ok(self.root))

    def disperse_peer(self, alias: str) -> Path:
        """The layout the dispersal leaves: a replica, linked into ~/.local/bin,
        which is where the peer's non-interactive PATH finds `ygg`."""
        peer = self.peers[alias]
        replica = peer["home"] / ".yggterm" / "bin" / "ygg"
        replica.mkdir(parents=True, exist_ok=True)
        self.write_launcher(replica)
        (peer["bin"] / "ygg").unlink()
        link = peer["home"] / ".local" / "bin" / "ygg"
        link.parent.mkdir(parents=True, exist_ok=True)
        link.symlink_to(replica / "ygg")
        return link

    def peer_runs(self, link: Path) -> str:
        return link.resolve().read_text().splitlines()[1]

    def install(self, bundle: Path):
        sha = hashlib.sha256((self.root / "config" / "trust" / "release-signing.pub").read_bytes()).hexdigest()
        return self.join("host-b", "--install", "--trust-key-sha256", sha, env={"YGG_RELEASE_BUNDLE": str(bundle)})

    def test_a_same_version_reissue_reaches_the_peer(self):
        keys = Release(self)
        keys.trust_locally()
        peer_root = self.peers["host-b"]["root"]
        link = self.disperse_peer("host-b")
        self.pin("host-b")
        r = self.install(keys.bundle("first", "1.0.1", 10, tag="first"))
        self.assertEqual((r.returncode, self.peer_runs(link)), (0, "# first"), r.stdout + r.stderr)
        r = self.install(keys.bundle("fixed", "1.0.1", 11, tag="fixed"))
        self.assertEqual((r.returncode, self.peer_runs(link)), (0, "# fixed"), r.stdout + r.stderr)
        state = json.loads((peer_root / "config" / "trust" / "release-state.json").read_text())
        self.assertEqual(state["min_release_seq"], 11)

    def test_join_fails_when_the_peers_older_installer_leaves_the_dispersed_copy_on_path(self):
        keys = Release(self)
        keys.trust_locally()
        link = self.disperse_peer("host-b")
        # that peer's copy: its installer records the activation and repoints
        # nothing, and `version` answers from the record
        older = self.base / "older-ygg.py"
        older.write_text(
            "import json, runpy, sys\n"
            f"sys.path.insert(0, {str(SKILL_DIR)!r})\n"
            "import ygg_v1\n"
            "ygg_v1.claim_entry_point = lambda active: False\n"
            "def recorded():\n"
            "    path = ygg_v1.resolve_ygg_root() / 'config' / 'trust' / 'release-state.json'\n"
            "    return json.loads(path.read_text())['last_installed_version'] if path.exists() else None\n"
            "ygg_v1.bundle_version = recorded\n"
            f"sys.argv[0] = {str(SKILL_DIR / 'ygg-inspect.py')!r}\n"
            "runpy.run_path(sys.argv[0], run_name='__main__')\n")
        link.resolve().write_text(f'#!/bin/sh\nexec /usr/bin/python3 -B "{older}" "$@"\n')
        self.pin("host-b")
        r = self.install(keys.bundle("b101", "1.0.1", 10))
        state = json.loads((self.peers["host-b"]["root"] / "config" / "trust" / "release-state.json").read_text())
        self.assertEqual(state["last_installed_version"], "1.0.1", "the old installer did record it")
        self.assertEqual((r.returncode, codes(json.loads(r.stdout))), (3, ["contract_hash_mismatch"]), r.stdout)
        self.assertFalse((self.root / "config" / "fleet" / "hosts.json").exists())

    def test_join_does_not_report_success_over_a_peer_entry_point_it_may_not_repoint(self):
        keys = Release(self)
        keys.trust_locally()
        self.pin("host-b")  # the peer's `ygg` is its own launcher, not a dispersal link
        launcher = (self.peers["host-b"]["bin"] / "ygg").read_text()
        r = self.install(keys.bundle("b101", "1.0.1", 10))
        self.assertEqual((r.returncode, codes(json.loads(r.stdout))), (3, ["contract_hash_mismatch"]), r.stdout)
        self.assertEqual((self.peers["host-b"]["bin"] / "ygg").read_text(), launcher)
        self.assertFalse((self.root / "config" / "fleet" / "hosts.json").exists())

    def test_finding2_install_activates_on_the_peer_after_pre_effect_whoami(self):
        keys = Release(self)
        keys.trust_locally()
        peer_root = self.peers["host-b"]["root"]
        link = self.disperse_peer("host-b")
        self.write_peer_state(peer_root, "1.0.0", 9)
        self.pin("host-b")
        bundle = keys.bundle("b101", "1.0.1", 10, tag="released")
        sha = hashlib.sha256((self.root / "config" / "trust" / "release-signing.pub").read_bytes()).hexdigest()
        caller_bin = self.root / "bin" / "ygg"
        r = self.join("host-b", "--install", "--trust-key-sha256", sha, env={"YGG_RELEASE_BUNDLE": str(bundle)})
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        state = json.loads((peer_root / "config" / "trust" / "release-state.json").read_text())
        self.assertEqual((state["last_installed_version"], state["min_release_seq"]), ("1.0.1", 10))
        self.assertTrue((peer_root / "bin" / "ygg").is_symlink())
        self.assertEqual((link.resolve(), self.peer_runs(link)), ((peer_root / "bin" / "ygg").resolve(), "# released"))
        self.assertFalse(caller_bin.exists(), "the caller's own binary must not be replaced")
        self.assertFalse((self.root / "config" / "trust" / "release-state.json").exists())
        order = [c["command"] for c in self.ssh_calls()]
        self.assertLess(next(i for i, c in enumerate(order) if "whoami" in c), next(i for i, c in enumerate(order) if "release" in c))
        # an exact repeat is sent again and accepted: the peer decides what it already has
        r = self.join("host-b", "--install", "--trust-key-sha256", sha, env={"YGG_RELEASE_BUNDLE": str(bundle)})
        self.assertEqual(r.returncode, 0, r.stdout)

    def write_peer_state(self, peer_root: Path, version: str, floor: int):
        ygg_v1.atomic_write_json(peer_root / "config" / "trust" / "release-state.json", {
            "schema_version": 1, "min_release_seq": floor, "last_installed_version": version,
            "last_installed_sha256": "", "pending": None, "updated_at": iso()})

    def test_finding2_an_untrusted_or_old_bundle_activates_nothing(self):
        keys = Release(self)
        keys.trust_locally()
        peer_root = self.peers["host-b"]["root"]
        self.write_peer_state(peer_root, "1.0.0", 9)
        self.pin("host-b")
        bundle = keys.bundle("b101", "1.0.1", 10)
        # no --trust-key-sha256 and no pinned key on the peer: the peer refuses
        r = self.join("host-b", "--install", env={"YGG_RELEASE_BUNDLE": str(bundle)})
        self.assertEqual((r.returncode, codes(json.loads(r.stdout))), (3, ["release_signature_invalid"]))
        self.assertFalse((peer_root / "bin" / "ygg").exists())
        self.assertFalse((self.root / "config" / "fleet" / "hosts.json").exists())
        # a bundle below the peer's floor
        self.write_peer_state(peer_root, "1.0.0", 20)
        sha = hashlib.sha256((self.root / "config" / "trust" / "release-signing.pub").read_bytes()).hexdigest()
        r = self.join("host-b", "--install", "--trust-key-sha256", sha, env={"YGG_RELEASE_BUNDLE": str(bundle)})
        self.assertEqual(codes(json.loads(r.stdout)), ["release_rollback_rejected"])

    def test_finding12_drift_is_checked_under_the_writer_lock(self):
        self.pin("host-b")
        real = ygg_v1.commit_fleet_views

        def racing_winner(root, op, alias, transform, **kwargs):
            # another writer enrolls a different identity under the same alias
            # AFTER this join verified, BEFORE it takes the lock
            def other(h, p, t):
                hm = dict(h.get("hosts") or {})
                hm["host-b"] = {"host_id": "host-id-winner", "root_id": "root-id-winner", "ssh_login": LOGIN,
                                "ssh_target": f"{LOGIN}@{self.peers['host-b']['host']}", "transport": "ssh",
                                "host_key_fingerprint": ygg_v1.read_pin_file(self.root, "host-b")["fingerprint"],
                                "host_key_algorithm": "ssh-ed25519"}
                return dict(h, hosts=hm), dict(p)
            real(root, "join", "host-b", other)
            return real(root, op, alias, transform, **kwargs)

        ygg_v1.commit_fleet_views = racing_winner
        self.addCleanup(setattr, ygg_v1, "commit_fleet_views", real)
        code = ygg_v1.run_verb(["join"], {"json": True, "target": self.target("host-b")}, ygg_v1.cmd_join)
        self.assertEqual(code, 3)
        self.assertEqual(self.hosts_doc()["hosts"]["host-b"]["host_id"], "host-id-winner")

    def test_finding12_reenroll_drops_the_old_admission(self):
        self.enroll()
        ygg_v1.atomic_write_json(self.root / "kernel" / "swarm" / "peers.json", {
            "schema_version": 1, "last_tx_id": "t", "peers": {"host-b": {"host_id": "host-id-host-b"}, "host-z": {"host_id": "z"}}})
        self.init_root(self.peers["host-b"]["root"], "host-id-replaced", "root-id-replaced")
        r = self.join("host-b")
        self.assertEqual(codes(json.loads(r.stdout)), ["identity_drift"])
        r = self.join("host-b", "--re-enroll")
        self.assertEqual(r.returncode, 0, r.stdout)
        peers = json.loads((self.root / "kernel" / "swarm" / "peers.json").read_text())["peers"]
        self.assertEqual(sorted(peers), ["host-z"])
        self.assertFalse(json.loads(r.stdout)["data"]["admitted_dispatch"])

    def test_finding14_admit_dispatch_surface_is_gone(self):
        r = self.ygg("join", self.target("host-b"), "--admit-dispatch")
        self.assertEqual(r.returncode, 2)
        self.assertNotIn("admit-dispatch", self.ygg("join", "--help").stdout)
        self.enroll()
        self.assertEqual(json.loads((self.root / "kernel" / "swarm" / "peers.json").read_text())["peers"], {})

    def test_row5_a_reader_never_sees_a_pair_a_writer_is_changing(self):
        self.enroll()
        ygg_v1.atomic_write_json(self.root / "kernel" / "swarm" / "peers.json", {
            "schema_version": 1, "last_tx_id": "t", "peers": {"host-b": {"host_id": "host-id-host-b"}}})
        real = ygg_v1.read_bytes_or_none
        hosts_path = str(ygg_v1.fleet_paths(self.root)["hosts"])
        started = {}

        def tx(h, p, t):
            return dict(h, hosts={}), dict(p, peers={})

        def interleaved(path):
            data = real(path)
            if str(path) == hosts_path and "t" not in started:
                # a writer starts exactly between the reader's two file reads
                started["t"] = threading.Thread(target=lambda: ygg_v1.commit_fleet_views(self.root, "remove", "host-b", tx))
                started["t"].start()
                started["t"].join(1.0)
            return data

        ygg_v1.read_bytes_or_none = interleaved
        try:
            hosts, peers, _ = ygg_v1.read_fleet_views(self.root)
        finally:
            ygg_v1.read_bytes_or_none = real
        started["t"].join(10)
        self.assertEqual("host-b" in hosts["hosts"], "host-b" in peers["peers"], "torn pair")

    def test_row5_two_writers_forced_to_overlap_serialize(self):
        self.enroll()
        gate, entered = threading.Event(), threading.Event()

        def adding(alias):
            def tx(h, p, t):
                hm = dict(h.get("hosts") or {})
                hm[alias] = {"host_id": alias}
                return dict(h, hosts=hm), dict(p)
            return tx

        def hook(stage):
            if stage == "after_journal_write":
                entered.set()
                gate.wait(10)

        a = threading.Thread(target=lambda: ygg_v1.commit_fleet_views(self.root, "join", "x", adding("x"), fault_hook=hook))
        a.start()
        self.assertTrue(entered.wait(10))
        b = threading.Thread(target=lambda: ygg_v1.commit_fleet_views(self.root, "join", "y", adding("y")))
        b.start()
        time.sleep(0.5)
        self.assertTrue(b.is_alive(), "the second writer waits for the first")
        gate.set()
        a.join(10)
        b.join(10)
        self.assertTrue({"x", "y"} <= set(self.hosts_doc()["hosts"]))
        self.assertFalse((self.root / "config" / "fleet" / "journal.json").exists())

    def test_row5_crash_points_roll_back_and_forward_through_the_reader(self):
        self.enroll()
        ygg_v1.atomic_write_json(self.root / "kernel" / "swarm" / "peers.json", {
            "schema_version": 1, "last_tx_id": "t", "peers": {"host-b": {"host_id": "host-id-host-b"}}})

        class Crash(Exception):
            pass

        def tx(h, p, t):
            return dict(h, hosts={}), dict(p, peers={})

        def crash_at(stage):
            def hook(s):
                if s == stage:
                    raise Crash()
            return hook

        with self.assertRaises(Crash):
            ygg_v1.commit_fleet_views(self.root, "remove", "host-b", tx, fault_hook=crash_at("after_journal_write"))
        hosts, peers, _ = ygg_v1.read_fleet_views(self.root)
        self.assertIn("host-b", hosts["hosts"])
        self.assertIn("host-b", peers["peers"], "rolled back: both views keep the old membership")
        with self.assertRaises(Crash):
            ygg_v1.commit_fleet_views(self.root, "remove", "host-b", tx, fault_hook=crash_at("after_hosts_rename"))
        hosts, peers, _ = ygg_v1.read_fleet_views(self.root)
        self.assertNotIn("host-b", hosts["hosts"])
        self.assertNotIn("host-b", peers["peers"], "rolled forward: peers.json follows hosts.json")
        self.assertFalse((self.root / "config" / "fleet" / "journal.json").exists())
        # the writer re-plants a journal after every recovery: bounded, then busy
        jpath = self.root / "config" / "fleet" / "journal.json"
        plant = lambda: ygg_v1.atomic_write_json(jpath, {"schema_version": 1, "tx_id": "tx-s", "hosts_next": {}, "peers_next": {}}, 0o600)  # noqa: E731
        plant()
        with self.assertRaises(ygg_v1.V1Error) as ctx:
            ygg_v1.read_fleet_views(self.root, fault_hook=lambda s: plant())
        self.assertEqual(ctx.exception.error_code, "fleet_view_busy")

    def test_row5_cli_level_join_and_remove_serialize(self):
        self.pin("host-b")
        self.pin("host-c")
        procs = [subprocess.Popen(["/usr/bin/python3", "-B", str(SKILL_DIR / "ygg-inspect.py"), "join", self.target(a), "--json"],
                                  env=dict(os.environ), stdout=subprocess.PIPE, stderr=subprocess.PIPE) for a in ("host-b", "host-c")]
        self.assertEqual([p.wait(60) for p in procs], [0, 0])
        self.assertEqual(sorted(self.hosts_doc()["hosts"]), ["host-b", "host-c"])
        self.assertFalse((self.root / "config" / "fleet" / "journal.json").exists())
        r = self.ygg("join", "remove", "host-b", "--json")
        self.assertEqual(r.returncode, 0)
        self.assertEqual(sorted(self.hosts_doc()["hosts"]), ["host-c"])
        r = self.ygg("join", "remove", "host-b", "--json")
        self.assertEqual((r.returncode, codes(json.loads(r.stdout))), (3, ["not_found"]))

    def test_finding13_recovery_fails_closed_on_read_errors_and_keeps_the_journal(self):
        self.enroll()
        paths = ygg_v1.fleet_paths(self.root)
        ygg_v1.atomic_write_json(paths["journal"], {"schema_version": 1, "tx_id": "tx-1",
                                                   "hosts_next": {}, "peers_next": {"peers": {}}}, 0o600)
        hosts_bytes = paths["hosts"].read_bytes()
        paths["hosts"].unlink()
        paths["hosts"].mkdir()                             # present but unreadable: EISDIR, not ENOENT
        with self.assertRaises(ygg_v1.V1Error) as ctx:
            ygg_v1.read_fleet_views(self.root)
        self.assertEqual(ctx.exception.error_code, "fleet_journal_pending")
        self.assertTrue(paths["journal"].exists(), "an unreadable hosts.json is not an uncommitted transaction")
        paths["hosts"].rmdir()
        paths["hosts"].write_bytes(hosts_bytes)
        paths["journal"].write_text("{not json")
        with self.assertRaises(ygg_v1.V1Error):
            ygg_v1.read_fleet_views(self.root)
        self.assertTrue(paths["journal"].exists())
        paths["hosts"].unlink()                            # genuinely absent: a rollback
        paths["journal"].write_text(json.dumps({"tx_id": "tx-2", "hosts_next": {}, "peers_next": {"peers": {}}}))
        ygg_v1.read_fleet_views(self.root)
        self.assertFalse(paths["journal"].exists())

    def test_finding20_alias_equal_to_this_hosts_name_is_refused(self):
        self.enroll()
        me = ygg_v1.self_name(self.hosts_doc())
        self.pin("host-c")
        r = self.ygg("join", self.target("host-c"), "--name", me, "--json")
        self.assertEqual(r.returncode, 2)
        self.assertEqual(sorted(self.hosts_doc()["hosts"]), ["host-b"])
        # a hand-edited registry that smuggles it in cannot lend its live quality to another row
        doc = self.hosts_doc()
        doc["hosts"][me] = dict(doc["hosts"]["host-b"])
        (self.root / "config" / "fleet" / "hosts.json").write_text(json.dumps(doc))
        self.set_session_authority()
        self.write_authority(self.root, running=5, leases=1)
        r = self.ygg("status", "--refresh", "--json")
        env = json.loads(r.stdout)
        sources = [c["source"] for c in env["coverage"]]
        self.assertEqual(len(sources), len(set(sources)), "coverage sources are unique")
        self.assertEqual({c["source"]: c["quality"] for c in env["coverage"]}[me], "live")
        self.assertIn("identity_drift", codes(env))
        self.assertEqual(env["data"]["totals"]["sessions_summary"]["running"], 5)

    def test_finding22_alias_derives_from_the_tailscale_host_and_capabilities_are_not_invented(self):
        host = "box9.tailnet-example.ts.net"
        self.add_peer("box9", host)
        self.ts["peers"] = [{"ID": "n9", "DNSName": host + ".", "HostName": "box9", "UserID": 1, "Online": True}]
        self.save()
        self.pin("box9")
        r = self.ygg("join", f"{LOGIN}@{host}", "--json")
        self.assertEqual(json.loads(r.stdout)["data"]["alias"], "box9")
        caps = self.hosts_doc()["hosts"]["box9"]["capabilities"]
        self.assertEqual((caps["ygg"], caps["claude"], caps["codex"], caps["systemd_user"]), (True, None, None, None))
        r = self.ygg("join", f"{LOGIN}@192.0.2.7", "--json")
        self.assertEqual(r.returncode, 2, "an address needs --name")


class Release:
    """Signed release bundles for the installer tests."""

    def __init__(self, case: V1Base):
        self.case = case
        self.priv = case.base / "priv.pem"
        self.pub = case.base / "pub.pem"
        subprocess.run(["openssl", "genpkey", "-algorithm", "Ed25519", "-out", str(self.priv)], check=True, capture_output=True)
        subprocess.run(["openssl", "pkey", "-in", str(self.priv), "-pubout", "-out", str(self.pub)], check=True, capture_output=True)

    def trust_locally(self, root: Path | None = None):
        dest = (root or self.case.root) / "config" / "trust" / "release-signing.pub"
        ygg_v1.atomic_write_bytes(dest, self.pub.read_bytes())

    def bundle(self, name: str, version: str, seq: int, *, tag: str = "", unsafe: str | None = None,
               manifest_over: dict | None = None, bad_sig: bool = False) -> Path:
        bdir = self.case.base / name
        bdir.mkdir(exist_ok=True)
        version_doc = json.dumps({"schema_version": 1,
                                  "frontend": {"name": "ygg-python-compat", "version": version, "os": "linux"},
                                  "command_contract": {"name": "ygg4-cli", "schema_version": 1,
                                                       "sha256": ygg_v1.contract_hash()}})
        script = (f'#!/bin/sh\n# {tag}\nif [ "$1" = version ]; then echo \'{version_doc}\'; exit 0; fi\n'
                  f'exec /usr/bin/python3 -B "{SKILL_DIR}/ygg-inspect.py" "$@"\n').encode()
        tar_path = bdir / f"ygg-{version}-{ygg_v1.local_arch()}.tar.gz"
        # deterministic bytes: the same inputs must give the same digest, or an
        # "exact reinstall" is only exact when the clock ticks the same second
        with open(tar_path, "wb") as raw, gzip.GzipFile(filename="", mode="wb", fileobj=raw, mtime=0) as gz, \
                tarfile.open(fileobj=gz, mode="w") as tf:
            ti = tarfile.TarInfo("ygg")
            ti.size, ti.mode = len(script), 0o755
            tf.addfile(ti, io.BytesIO(script))
            if unsafe == "traversal":
                bad = tarfile.TarInfo("../escape")
                bad.size = 1
                tf.addfile(bad, io.BytesIO(b"x"))
            elif unsafe == "symlink":
                bad = tarfile.TarInfo("badlink")
                bad.type, bad.linkname = tarfile.SYMTYPE, "/etc/passwd"
                tf.addfile(bad)
        manifest = {"schema_version": 1, "version": version, "arch": ygg_v1.local_arch(), "release_seq": seq,
                    "sha256": hashlib.sha256(tar_path.read_bytes()).hexdigest()}
        manifest.update(manifest_over or {})
        (bdir / "manifest.json").write_text(json.dumps(manifest))
        subprocess.run(["openssl", "pkeyutl", "-sign", "-inkey", str(self.priv), "-rawin", "-in", str(bdir / "manifest.json"),
                        "-out", str(bdir / "manifest.json.sig")], check=True, capture_output=True)
        if bad_sig:
            (bdir / "manifest.json.sig").write_bytes(b"corrupt")
        return bdir


class InstallerTests(V1Base):
    PEERS = ()

    def setUp(self):
        super().setUp()
        self.rel = Release(self)
        self.rel.trust_locally()

    def install(self, bdir, **kw):
        return ygg_v1.install_release_bundle(self.root, bdir, **kw)

    def test_signed_manifest_version_must_match_staged_binary(self):
        bundle = self.rel.bundle("mismatch", "1.0.0", 10, manifest_over={"version": "1.0.1"})
        with self.assertRaises(ygg_v1.V1Error) as error:
            ygg_v1.install_release(self.root, (bundle / "manifest.json").read_bytes(),
                                   (bundle / "manifest.json.sig").read_bytes(),
                                   next(bundle.glob("*.tar.gz")).read_bytes())
        self.assertEqual(error.exception.error_code, "contract_hash_mismatch")
        self.assertFalse((self.root / "bin" / "ygg").exists())

    def test_row6_crash_points_reconcile_and_the_floor_is_enforced(self):
        class Crash(Exception):
            pass

        def crash_at(stage):
            def hook(s):
                if s == stage:
                    raise Crash()
            return hook

        b10 = self.rel.bundle("b10", "1.0.0", 10)
        self.assertEqual(self.install(b10)["min_release_seq"], 10)
        b11 = self.rel.bundle("b11", "1.0.1", 11)
        with self.assertRaises(Crash):
            self.install(b11, fault_hook=crash_at("after_pending"))
        st = ygg_v1.reconcile_release_state(self.root)                # activation absent: pending discarded
        self.assertEqual((st["min_release_seq"], st["pending"], st["last_installed_version"]), (10, None, "1.0.0"))
        with self.assertRaises(Crash):
            self.install(b11, fault_hook=crash_at("after_symlink"))
        st = ygg_v1.reconcile_release_state(self.root)                # activation present: committed WITHOUT a later install
        self.assertEqual((st["min_release_seq"], st["pending"], st["last_installed_version"]), (11, None, "1.0.1"))
        self.assertEqual(st["last_installed_sha256"], json.loads((b11 / "manifest.json").read_text())["sha256"])
        with self.assertRaises(ygg_v1.V1Error) as ctx:                # the recovered floor really is 11
            self.install(self.rel.bundle("b10again", "1.0.0", 10))
        self.assertEqual(ctx.exception.error_code, "release_rollback_rejected")

    def test_row6_same_sequence_same_version_different_digest_is_rejected(self):
        self.install(self.rel.bundle("b12", "1.0.2", 12))
        with self.assertRaises(ygg_v1.V1Error) as ctx:
            self.install(self.rel.bundle("b12x", "1.0.2", 12, tag="different bytes"))
        self.assertEqual(ctx.exception.error_code, "release_rollback_rejected")
        self.install(self.rel.bundle("b12", "1.0.2", 12))              # exact reinstall succeeds

    def test_row6_rejections_leave_the_active_binary_intact(self):
        self.install(self.rel.bundle("b12", "1.0.2", 12))
        active = os.path.realpath(self.root / "bin" / "ygg")
        for name, kw, code in (
                ("bad-sig", dict(bad_sig=True), "release_signature_invalid"),
                ("trav", dict(unsafe="traversal"), "unsafe_archive_entry"),
                ("sym", dict(unsafe="symlink"), "unsafe_archive_entry"),
                ("arch", dict(manifest_over={"arch": "not-this-arch"}), "release_signature_invalid"),
                ("ver", dict(manifest_over={"version": "../../x"}), "release_signature_invalid"),
                ("seqstr", dict(manifest_over={"release_seq": "13"}), "release_signature_invalid"),
                ("seqbool", dict(manifest_over={"release_seq": True}), "release_signature_invalid"),
                ("extra", dict(manifest_over={"extra": 1}), "release_signature_invalid"),
                ("sha", dict(manifest_over={"sha256": "0" * 64}), "release_signature_invalid")):
            with self.assertRaises(ygg_v1.V1Error, msg=name) as ctx:
                self.install(self.rel.bundle(name, "1.0.3", 13, **kw))
            self.assertEqual(ctx.exception.error_code, code, name)
            self.assertEqual(os.path.realpath(self.root / "bin" / "ygg"), active)
        with self.assertRaises(ygg_v1.V1Error) as ctx:
            self.install(self.rel.bundle("lowseq", "0.9.0", 9))
        self.assertEqual(ctx.exception.error_code, "release_rollback_rejected")

    def test_row6_competing_installers_serialize_on_install_lock(self):
        b11, b12 = self.rel.bundle("b11", "1.0.1", 11), self.rel.bundle("b12", "1.0.2", 12)
        paused, gate, out = threading.Event(), threading.Event(), {}

        def hook(stage):
            if stage == "after_pending":
                paused.set()
                gate.wait(10)

        first = threading.Thread(target=lambda: out.update(a=self.install(b11, fault_hook=hook)))
        first.start()
        self.assertTrue(paused.wait(10))
        with self.assertRaises(ygg_v1.V1Error) as ctx:
            self.install(b12, non_blocking=True)
        self.assertEqual(ctx.exception.error_code, "install_lock_held")
        second = threading.Thread(target=lambda: out.update(b=self.install(b12)))
        second.start()
        time.sleep(0.3)
        self.assertNotIn("b", out, "the blocking installer waits for the lock")
        gate.set()
        first.join(10)
        second.join(10)
        self.assertEqual(out["b"]["min_release_seq"], 12)
        self.assertIn("1.0.2", os.path.realpath(self.root / "bin" / "ygg"))
        state = ygg_v1.load_release_state(ygg_v1.trust_paths(self.root)["state"])
        active_version = Path(os.path.realpath(self.root / "bin" / "ygg")).parent.name.split("-")[0]
        self.assertEqual((state["min_release_seq"], state["last_installed_version"], active_version),
                         (12, "1.0.2", "1.0.2"))

    def test_row6_a_lower_sequence_waiting_behind_a_higher_one_is_rejected_under_the_lock(self):
        """Competing sequences: the higher release holds the lock, the lower one
        queues behind it. The floor must be read after the lock is won, so the
        lower one is refused and floor and active release end up aligned."""
        b11, b12 = self.rel.bundle("b11", "1.0.1", 11), self.rel.bundle("b12", "1.0.2", 12)
        paused, gate, out = threading.Event(), threading.Event(), {}

        def hook(stage):
            if stage == "after_pending":
                paused.set()
                gate.wait(10)

        def low():
            try:
                out["low"] = self.install(b11)
            except ygg_v1.V1Error as exc:
                out["low_error"] = exc.error_code

        high = threading.Thread(target=lambda: out.update(high=self.install(b12, fault_hook=hook)))
        high.start()
        self.assertTrue(paused.wait(10))
        waiter = threading.Thread(target=low)
        waiter.start()
        time.sleep(0.3)
        self.assertNotIn("low", out)
        self.assertNotIn("low_error", out, "the waiting installer has not decided yet")
        gate.set()
        high.join(10)
        waiter.join(10)
        self.assertEqual(out.get("low_error"), "release_rollback_rejected")
        self.assertNotIn("low", out)
        state = ygg_v1.load_release_state(ygg_v1.trust_paths(self.root)["state"])
        active = Path(os.path.realpath(self.root / "bin" / "ygg")).parent.name.split("-")[0]
        self.assertEqual((state["min_release_seq"], state["last_installed_version"], state["pending"], active),
                         (12, "1.0.2", None, "1.0.2"), "the floor and the active release agree")

    def test_finding15_each_input_is_read_once_and_the_verified_bytes_are_used(self):
        bdir = self.rel.bundle("b10", "1.0.0", 10)
        reads = []
        real = Path.read_bytes

        def counting(self_path):
            if str(self_path).startswith(str(bdir)):
                reads.append(self_path.name)
            return real(self_path)

        Path.read_bytes = counting
        try:
            self.install(bdir)
        finally:
            Path.read_bytes = real
        self.assertEqual(sorted(reads), sorted(set(reads)), "no bundle file is read twice")
        self.assertEqual(len(reads), 3)
        # an attacker swapping the archive on disk after the signature check changes nothing
        original = (bdir / f"ygg-1.0.0-{ygg_v1.local_arch()}.tar.gz").read_bytes()
        b11 = self.rel.bundle("b11", "1.0.1", 11)
        archive = b11 / f"ygg-1.0.1-{ygg_v1.local_arch()}.tar.gz"
        good = archive.read_bytes()
        real_verify = ygg_v1._verify_signature

        def swap_after_verify(*a, **k):
            real_verify(*a, **k)
            archive.write_bytes(b"evil")

        ygg_v1._verify_signature = swap_after_verify
        self.addCleanup(setattr, ygg_v1, "_verify_signature", real_verify)
        self.install(b11)
        staged = Path(os.path.realpath(self.root / "bin" / "ygg"))
        self.assertIn(b"exec /usr/bin/python3", staged.read_bytes())
        self.assertNotEqual(good, b"evil")
        self.assertEqual(original[:2], b"\x1f\x8b")

    def test_finding16_staging_parent_is_durable_before_the_link_and_the_floor(self):
        events = []
        real_fsync, real_replace = ygg_v1._fsync_dir, os.replace

        def fsync(path):
            events.append(("fsync", str(path)))
            return real_fsync(path)

        def replace(src, dst):
            events.append(("replace", str(dst)))
            return real_replace(src, dst)

        ygg_v1._fsync_dir, os.replace = fsync, replace
        try:
            self.install(self.rel.bundle("b10", "1.0.0", 10))
        finally:
            ygg_v1._fsync_dir, os.replace = real_fsync, real_replace
        staging = str(self.root / "staging")
        link = str(self.root / "bin" / "ygg")
        state = str(self.root / "config" / "trust" / "release-state.json")
        i_link = events.index(("replace", link))
        i_commit = max(i for i, e in enumerate(events) if e == ("replace", state))
        depth = staging.count(os.sep) + 1
        i_dir = max(i for i, e in enumerate(events) if e[0] == "fsync" and e[1].startswith(staging + os.sep)
                    and e[1].count(os.sep) == depth)                    # the extracted release directory
        i_parent = max(i for i, e in enumerate(events) if e == ("fsync", staging) and i < i_link)
        self.assertLess(i_dir, i_parent, "the parent is synced AFTER the new entry is complete")
        self.assertLess(i_parent, i_link)
        self.assertLess(i_link, i_commit)

    def test_finding15_unreadable_release_state_refuses_instead_of_assuming_a_zero_floor(self):
        self.install(self.rel.bundle("b10", "1.0.0", 10))
        (self.root / "config" / "trust" / "release-state.json").write_text("{broken")
        with self.assertRaises(ygg_v1.V1Error) as ctx:
            self.install(self.rel.bundle("b11", "1.0.1", 11))
        self.assertEqual(ctx.exception.error_code, "release_rollback_rejected")


# ---------------------------------------------------------------------------
# status (findings 14, 17-21)
# ---------------------------------------------------------------------------

class JoinInstallTests(V1Base):
    """D15: `join --install` bootstraps a peer that has no ygg through the
    one existing dispersal installer, then continues the join."""

    def test_installer_ssh_uses_enrollment_pin_and_isolated_config(self):
        spec = importlib.util.spec_from_file_location("disperse_test", SKILL_DIR / "ygg-disperse.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        self.pin("host-b")
        pin = self.root / "config" / "fleet" / "known_hosts" / "host-b.pub"
        config = self.root / "config" / "fleet" / "ssh_config"
        with mock.patch.object(module.subprocess, "run") as run:
            module.ssh_run(self.target("host-b"), ["true"], b"", ssh_pin=(config, pin, "ssh-ed25519"))
        argv = run.call_args.args[0]
        self.assertIn(str(config), argv)
        for option in (f"UserKnownHostsFile={pin}", "GlobalKnownHostsFile=/dev/null",
                       "KnownHostsCommand=none", "StrictHostKeyChecking=yes", "HostKeyAlgorithms=ssh-ed25519"):
            self.assertIn(option, argv)

    def test_installed_launcher_is_found_outside_noninteractive_path(self):
        self.pin("host-b")
        env = self.fake_installer("host-b")
        install_dir = self.peers["host-b"]["home"] / ".local" / "bin"
        install_dir.mkdir(parents=True)
        env["FAKE_INST_BIN"] = str(install_dir)
        self.peer_state("host-b")["path"] = "/usr/bin:/bin"
        self.save()
        r = self.join("host-b", "--install", env=env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(json.loads(self.ygg("status", "--json").stdout)["data"]["hosts"][1]["reachability"], "reachable")

    def test_install_bootstraps_a_peer_without_ygg_then_enrols_it(self):
        self.pin("host-b")
        env = self.fake_installer("host-b")
        r = self.join("host-b", "--install", env=env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        calls = self.installer_calls()
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["argv"], ["install", "--hosts", self.target("host-b"), "--json",
                         "--ssh-config", str(self.root / "config/fleet/ssh_config"),
                         "--ssh-known-hosts", str(self.root / "config/fleet/known_hosts/host-b.pub"),
                         "--ssh-host-key-algorithm", "ssh-ed25519"])
        self.assertEqual(json.loads(r.stdout)["data"]["host_id"], "host-id-host-b")
        self.assertEqual(self.hosts_doc()["hosts"]["host-b"]["host_id"], "host-id-host-b")

    def test_without_install_a_missing_ygg_is_refused_and_nothing_is_run(self):
        self.pin("host-b")
        env = self.fake_installer("host-b")
        r = self.join("host-b", env=env)
        self.assertEqual((r.returncode, codes(json.loads(r.stdout))), (3, ["remote_path_missing"]))
        self.assertEqual(self.installer_calls(), [])
        self.assertFalse((self.root / "config" / "fleet" / "hosts.json").exists())

    def test_check_only_never_installs(self):
        self.pin("host-b")
        env = self.fake_installer("host-b")
        r = self.join("host-b", "--install", "--check-only", env=env)
        self.assertEqual(codes(json.loads(r.stdout)), ["remote_path_missing"])
        self.assertEqual(self.installer_calls(), [])
        self.assertFalse((self.peers["host-b"]["bin"] / "ygg").exists())

    def test_a_peer_that_already_has_ygg_is_not_touched(self):
        self.pin("host-b")
        env = self.fake_installer("host-b")
        self.write_launcher(self.peers["host-b"]["bin"])
        r = self.join("host-b", "--install", env=env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.installer_calls(), [])

    def test_a_failed_installer_is_refused_without_relaying_its_output(self):
        self.pin("host-b")
        env = self.fake_installer("host-b", mode="fail")
        r = self.join("host-b", "--install", env=env)
        self.assertEqual((r.returncode, codes(json.loads(r.stdout))), (3, ["remote_path_missing"]))
        self.assertNotIn("secret-peer-text", r.stdout + r.stderr)
        self.assertFalse((self.root / "config" / "fleet" / "hosts.json").exists())

    def test_an_installer_that_leaves_ygg_missing_does_not_enrol(self):
        self.pin("host-b")
        env = self.fake_installer("host-b", mode="noop")
        r = self.join("host-b", "--install", env=env)
        self.assertEqual((r.returncode, codes(json.loads(r.stdout))), (3, ["remote_path_missing"]))
        self.assertEqual(len(self.installer_calls()), 1, "installed once, never in a loop")
        self.assertFalse((self.root / "config" / "fleet" / "hosts.json").exists())

    def test_the_installer_does_not_receive_secret_environment(self):
        self.pin("host-b")
        env = self.fake_installer("host-b")
        env["EXAMPLE_API_TOKEN"] = "not-for-the-installer"
        self.join("host-b", "--install", env=env)
        self.assertNotIn("EXAMPLE_API_TOKEN", self.installer_calls()[0]["env_keys"])


class TailnetOwnerTests(V1Base):
    """D15: one tailnet account owns the fleet; the peer's tailnet login must
    equal the local node's. The OS login is checked separately by whoami."""

    def setUp(self):
        super().setUp()
        self.host = "host-b.tailnet-example.ts.net"
        self.add_peer("host-b", self.host)
        self.ts["peers"] = [{"ID": "nodeB1", "DNSName": self.host + ".", "HostName": "host-b", "UserID": 1, "Online": True}]
        self.save()
        self.pin("host-b")
        self.tgt = f"{LOGIN}@{self.host}"

    def test_a_peer_under_another_tailnet_account_is_refused_showing_domains_only(self):
        self.ts["users"]["2"] = {"LoginName": "visitor.name@other-domain.test"}
        self.ts["peers"][0]["UserID"] = 2
        self.save()
        before = tree_snapshot(self.root)
        r = self.ygg("join", self.tgt, "--check-only")
        self.assertEqual(r.returncode, 3)
        self.assertIn("@other-domain.test", r.stderr)
        self.assertIn("@example.test", r.stderr)
        for full in ("visitor.name", "owner@"):
            self.assertNotIn(full, r.stdout + r.stderr)
        self.assertEqual(before, tree_snapshot(self.root), "a refused preflight changes nothing")
        r = self.ygg("join", self.tgt, "--json")
        doc = json.loads(r.stdout)
        self.assertEqual(codes(doc), ["tailscale_policy_denied"])
        self.assertNotIn("visitor.name", r.stdout)
        self.assertNotIn("owner@", r.stdout)
        self.assertFalse((self.root / "config" / "fleet" / "hosts.json").exists(), "a refused join enrols nothing")
        self.assertEqual(self.ssh_calls(), [], "refused before any ssh contact")

    def test_a_peer_under_the_same_tailnet_account_is_admitted(self):
        self.assertEqual(self.ygg("join", self.tgt, "--json").returncode, 0)

    def test_a_node_that_cannot_name_its_own_owner_is_refused(self):
        for broken in (None, {"ID": "nSelf"}, {"ID": "nSelf", "UserID": 99}):
            self.ts["self"] = broken
            self.save()
            r = self.ygg("join", self.tgt, "--json", "--check-only")
            self.assertEqual(codes(json.loads(r.stdout)), ["tailscale_policy_denied"], broken)

    def test_re_enroll_does_not_bypass_the_owner_check(self):
        self.ygg("join", self.tgt, "--json")
        self.ts["users"]["2"] = {"LoginName": "x@other-domain.test"}
        self.ts["peers"][0]["UserID"] = 2
        self.save()
        r = self.ygg("join", self.tgt, "--json", "--re-enroll")
        self.assertEqual(codes(json.loads(r.stdout)), ["tailscale_policy_denied"])

    def test_domain_helper_never_returns_the_local_part(self):
        self.assertEqual(ygg_v1.login_domain("a.b@c.example.test"), "c.example.test")
        self.assertEqual(ygg_v1.login_domain("tagged-devices"), "(no domain)")
        self.assertEqual(ygg_v1.login_domain("x@bad domain"), "(no domain)")


class DispatchStateTests(V1Base):
    """`services.dispatch` is read from what an install leaves in the home."""

    def local_dispatch(self) -> str:
        r = self.ygg("status", "--local", "--json")
        doc = json.loads(r.stdout)
        host = doc["data"]["hosts"][0]
        # the session scan succeeded, so the row is live; nothing counts leases,
        # which alone never fails the command, but an unobserved dispatch does
        dispatch = host["services"]["dispatch"]
        self.assertEqual((r.returncode, doc["ok"], doc["coverage"][0]["quality"], host["leases_active"],
                          host["error_code"], doc["data"]["totals"]["live_hosts"]),
                         (3, False, "live", "unknown", None, 1) if dispatch == "unknown"
                         else (0, True, "live", "unknown", None, 1))
        return dispatch

    def test_nothing_installed_is_off(self):
        self.assertEqual(self.local_dispatch(), "off")
        self.assertIn("dispatch=off", self.ygg("status", "--local").stdout)

    def test_unrelated_units_are_not_dispatch(self):
        units = self.home / ".config" / "systemd" / "user"
        units.mkdir(parents=True)
        (units / "backup.service").write_text(f"[Unit]\nDescription=not {ygg_v1.DISPATCH_BOOTSTRAP}\n"
                                              "[Service]\nExecStart=/bin/true\n")
        (units / "backup.timer").write_text("[Timer]\nOnCalendar=daily\n")
        (units / "masked.service").symlink_to("/dev/null")
        (units / "dangling.service").symlink_to(self.home / "gone")
        self.assertEqual(self.local_dispatch(), "off")

    def test_any_install_artefact_alone_is_installed(self):
        for rel in (*ygg_v1.DISPATCH_FILES, ygg_v1.DISPATCH_STATE_DIR + "/" + ygg_v1.DISPATCH_MARKER):
            path = self.home / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("{}")
            self.assertEqual(self.local_dispatch(), "installed", rel)
            path.unlink()

    def test_the_timer_decides_between_installed_and_live(self):
        for state, want in (("inactive", "installed"), ("failed", "installed"), ("active", "live")):
            self.install_dispatch(self.home, state)
            self.assertEqual(self.local_dispatch(), want, state)

    def test_effective_values_decide_not_the_unit_files(self):
        timer, service = "example-review.timer", "example-review.service"
        active = {"ActiveState": "active", "Triggers": service}
        # a drop-in replaced ExecStart: the file may still name the bootstrap
        self.systemd(self.home, {timer: active, service: {"ExecStart": self.exec_start("/opt/example/other.py")}})
        (self.home / ".config" / "systemd" / "user" / service).write_text(
            f"[Service]\nExecStart=/opt/example/{ygg_v1.DISPATCH_BOOTSTRAP}\n")
        self.assertEqual(self.local_dispatch(), "off")
        # the timer's effective Unit= points elsewhere
        self.systemd(self.home, {timer: {"ActiveState": "active", "Triggers": "other.service"},
                                 service: {"ExecStart": self.exec_start()},
                                 "other.service": {"ExecStart": self.exec_start("/opt/example/other.py")}})
        self.assertEqual(self.local_dispatch(), "installed")
        # and a drop-in may be what makes a plainly named pair run the bootstrap
        self.systemd(self.home, {timer: active, service: {"ExecStart": self.exec_start()}})
        self.assertEqual(self.local_dispatch(), "live")

    def test_a_template_unit_file_does_not_blind_the_probe(self):
        self.install_dispatch(self.home)
        (self.home / ".config" / "systemd" / "user" / "worker@.service").write_text("")
        self.assertEqual(self.local_dispatch(), "live")

    def test_an_answer_with_a_failed_exit_is_not_an_answer(self):
        self.install_dispatch(self.home)
        doc = json.loads((self.home / "systemd.json").read_text())
        self.systemd(self.home, doc["units"], rc=1)  # still prints `active`
        self.assertIsNone(ygg_v1.systemctl_show(("Id", "ActiveState"), ["example-review.timer"]))
        self.assertEqual(self.local_dispatch(), "unknown", "systemd could not be asked: an install in custom paths would be invisible")
        pin = self.home / ygg_v1.DISPATCH_FILES[0]
        pin.parent.mkdir(parents=True)
        pin.write_text("{}")
        self.assertEqual(self.local_dispatch(), "unknown")

    def one_host_down(self):
        self.add_peer("host-c")
        self.save()
        self.enroll("host-c")
        self.peer_state("host-c")["down"] = True
        self.save()

    def test_an_unobservable_dispatch_exits_3_though_every_scan_succeeded(self):
        self.enroll("host-b")
        for broken, home in (("local", self.home), ("host-b", self.peers["host-b"]["home"])):
            self.systemd(home, {}, rc=1)
            r = self.ygg("status", "--refresh", "--json")
            doc = json.loads(r.stdout)
            self.assertEqual((r.returncode, doc["ok"], doc["errors"]), (3, False, []), broken)
            self.assertEqual({c["quality"] for c in doc["coverage"]}, {"live"}, broken)
            self.assertEqual(sorted(h["services"]["dispatch"] for h in doc["data"]["hosts"]), ["off", "unknown"])
            self.assertEqual(doc["data"]["totals"]["sessions_summary"], ygg_v1.empty_sessions_summary())
            self.systemd(home, {})
        self.assertEqual(self.ygg("status", "--refresh", "--json").returncode, 0)

    def test_a_cached_snapshot_does_not_replay_a_stopped_local_timer(self):
        self.one_host_down()
        self.install_dispatch(self.home)
        first = json.loads(self.ygg("status", "--refresh", "--json").stdout)
        self.assertEqual(first["data"]["hosts"][0]["services"]["dispatch"], "live")
        self.install_dispatch(self.home, "inactive")
        again = json.loads(self.ygg("status", "--json").stdout)
        self.assertEqual(again["data"]["snapshot_id"], first["data"]["snapshot_id"], "served from the cache")
        self.assertEqual(again["data"]["hosts"][0]["services"]["dispatch"], "installed")

    def test_a_cached_snapshot_does_not_replay_a_peers_live(self):
        self.one_host_down()
        self.enroll("host-b")
        home = self.peers["host-b"]["home"]
        self.install_dispatch(home)
        first = json.loads(self.ygg("status", "--refresh", "--json").stdout)
        self.install_dispatch(home, "inactive")
        again = json.loads(self.ygg("status", "--json").stdout)
        self.assertNotEqual(again["data"]["snapshot_id"], first["data"]["snapshot_id"])
        rows = {h["name"]: h for h in again["data"]["hosts"]}
        self.assertEqual(rows["host-b"]["services"]["dispatch"], "installed")
        # nothing is live now, so the next call may use the cache again
        third = json.loads(self.ygg("status", "--json").stdout)
        self.assertEqual(third["data"]["snapshot_id"], again["data"]["snapshot_id"])

    def test_what_cannot_be_read_is_unknown_never_off(self):
        for exc in (PermissionError, RuntimeError):
            with mock.patch.object(ygg_v1.os, "listdir", side_effect=exc):
                self.assertEqual(ygg_v1.dispatch_state(), "unknown")

    def test_a_hung_or_missing_systemctl_cannot_be_asked(self):
        for exc in (subprocess.TimeoutExpired("systemctl", 1), FileNotFoundError()):
            with mock.patch.object(ygg_v1.subprocess, "run", side_effect=exc):
                self.assertIsNone(ygg_v1.systemctl_show(("Id",), ["example-review.timer"]))

    def test_a_peers_dispatch_state_crosses_the_wire_with_its_leases_unknown(self):
        self.enroll("host-b")
        self.install_dispatch(self.peers["host-b"]["home"])
        r = self.ygg("status", "--refresh", "--json")
        doc = json.loads(r.stdout)
        rows = {h["name"]: h for h in doc["data"]["hosts"]}
        self.assertEqual(rows["host-b"]["services"]["dispatch"], "live")
        self.assertEqual(rows["host-b"]["leases_active"], "unknown")
        self.assertEqual((r.returncode, {c["quality"] for c in doc["coverage"]}), (0, {"live"}))
        text = self.ygg("status", "--refresh").stdout
        self.assertIn("host-b: reachable (live) dispatch=live sessions=none", text)
        self.assertIn("dispatch=off", text)
        # a peer whose scan fails still says what it saw of dispatch
        store = self.peers["host-b"]["home"] / ".claude" / "projects"
        store.mkdir(parents=True)
        store.chmod(0)
        self.addCleanup(store.chmod, 0o700)
        doc = json.loads(self.ygg("status", "--refresh", "--json").stdout)
        row = next(h for h in doc["data"]["hosts"] if h["name"] == "host-b")
        self.assertEqual((row["error_code"], row["sessions_summary"], row["services"]["dispatch"]),
                         ("store_unreadable", "unknown", "live"))

    def test_a_peer_on_an_older_release_still_renders(self):
        self.enroll("host-b")
        error = {"source": "host-b", "error_code": "ledger_unavailable",
                 "remediation": ygg_v1.ERROR_CATALOG["ledger_unavailable"]}
        self.peer_state("host-b")["override_stdout"] = self.child_envelope(
            "host-b", ok=False, errors=[error],
            coverage=[{"source": "host-b", "quality": "unknown", "reason": "ledger_unavailable",
                       "as_of": iso(), "ttl_seconds": 30}],
            row={"services": {"daemon": "unknown", "dispatch": "unknown"}, "leases_active": "unknown",
                 "error_code": "ledger_unavailable"})
        self.peer_state("host-b")["override_rc"] = 3
        self.save()
        text = self.ygg("status", "--refresh").stdout
        self.assertIn("host-b: reachable (unknown) dispatch=unknown sessions=unknown\n", text)

    def test_a_peer_without_a_root_is_named_as_that_not_as_drift(self):
        self.enroll("host-b")
        (self.peers["host-b"]["root"] / "root.json").unlink()
        doc = json.loads(self.ygg("status", "--refresh", "--json").stdout)
        cov = next(c for c in doc["coverage"] if c["source"] == "host-b")
        self.assertEqual((cov["quality"], cov["reason"]), ("unknown", "fs_root_uninitialized"))

    def test_the_artefact_names_match_the_installer(self):
        sys.path.insert(0, str(REPO_ROOT))
        from tools.swarmharness import composer_review, stage_managed_composer
        tick = runpy.run_path(str(REPO_ROOT / "tools" / "swarmharness" / ygg_v1.DISPATCH_BOOTSTRAP))
        self.assertEqual(stage_managed_composer.BOOTSTRAP_NAME, ygg_v1.DISPATCH_BOOTSTRAP)
        self.assertEqual(tick["default_config_path"](), str(self.home / ygg_v1.DISPATCH_FILES[0]))
        self.assertEqual(composer_review.MANAGED_ENROLLED_MARKER_NAME, ygg_v1.DISPATCH_MARKER)


class StatusTests(V1Base):
    """The fleet join over live rows, which only the fixture's stand-in session
    authority can produce."""
    PEERS = ("host-b", "host-c")

    def setUp(self):
        super().setUp()
        self.set_session_authority()

    def live_fleet(self):
        self.enroll("host-b")
        self.enroll("host-c")
        for root in (self.root, self.peers["host-b"]["root"], self.peers["host-c"]["root"]):
            self.write_authority(root, running=1, leases=1)

    def status(self, *a):
        r = self.ygg("status", "--json", *a)
        return r, json.loads(r.stdout)

    def test_failed_peer_exit_cannot_claim_live(self):
        self.live_fleet()
        peer = self.peer_state("host-b")
        peer["override_stdout"] = self.child_envelope("host-b")
        for rc in (1, 3):  # a crash, and an `ok: true` body under the not-ok status
            peer["override_rc"] = rc
            self.save()
            result, doc = self.status("--refresh")
            self.assertEqual(result.returncode, 3, rc)
            cov = next(c for c in doc["coverage"] if c["source"] == "host-b")
            self.assertEqual((cov["quality"], cov["reason"]), ("unknown", "contract_hash_mismatch"), rc)

    def test_row7_ttl_cap_exclusion_replay_and_registry_invalidation(self):
        self.live_fleet()
        r, doc = self.status("--refresh")
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertEqual(doc["data"]["totals"]["live_hosts"], 3)
        self.assertEqual(doc["data"]["totals"]["sessions_summary"]["running"], 3)
        # ttl 86400 with a 65s-old sample is capped to 60 and stale
        ps = self.peer_state("host-b")
        ps["override_stdout"] = self.child_envelope("host-b", row={"as_of": iso(-65), "ttl_seconds": 86400, "effective_ttl_seconds": 86400})
        self.save()
        r, doc = self.status("--refresh")
        self.assertEqual(r.returncode, 3)
        hb = next(h for h in doc["data"]["hosts"] if h["name"] == "host-b")
        cov = next(c for c in doc["coverage"] if c["source"] == "host-b")
        self.assertEqual((hb["effective_ttl_seconds"], cov["quality"], cov["reason"]), (60, "stale", "ttl_expired"))
        self.assertEqual(doc["data"]["totals"]["sessions_summary"]["running"], 2, "the stale host adds nothing")
        self.assertEqual(doc["data"]["totals"]["leases_active"], "unknown")
        for row, reason in (({"as_of": iso(120)}, "future_clock_skew"), ({"ttl_seconds": 0}, "invalid_ttl"),
                            ({"sample_nonce": "replayed"}, "nonce_mismatch")):
            ps["override_stdout"] = self.child_envelope("host-b", row=row)
            self.save()
            r, doc = self.status("--refresh")
            cov = next(c for c in doc["coverage"] if c["source"] == "host-b")
            self.assertEqual((cov["quality"], cov["reason"]), ("stale", reason), row)
            self.assertEqual(doc["data"]["totals"]["sessions_summary"]["running"], 2)
        ps["override_stdout"] = self.child_envelope("host-b", row={"host_id": "host-id-impostor"})
        self.save()
        r, doc = self.status("--refresh")
        cov = next(c for c in doc["coverage"] if c["source"] == "host-b")
        self.assertEqual((cov["quality"], cov["reason"]), ("unknown", "identity_drift"))
        self.assertEqual(next(h for h in doc["data"]["hosts"] if h["name"] == "host-b")["reachability"], "unknown")

    def test_finding18_the_child_envelope_is_honoured_and_one_bad_host_never_aborts_the_fleet(self):
        self.live_fleet()
        ps = self.peer_state("host-b")
        cases = {
            "child says failed": dict(ok=False, errors=[{"source": "host-b", "error_code": "ledger_unavailable",
                                                          "remediation": ygg_v1.ERROR_CATALOG["ledger_unavailable"]}]),
            "child coverage not live": dict(coverage=[{"source": "host-b", "quality": "stale", "reason": "ttl_expired",
                                                       "as_of": iso(), "ttl_seconds": 30}]),
            "bad schema": dict(schema_version=2),
            "bad config hash": None,
            "two rows": None,
            "garbage rows": None,
        }
        for label, over in cases.items():
            if label == "bad config hash":
                body = json.loads(self.child_envelope("host-b"))
                body["data"]["config_hash"] = "nothex"
                text = json.dumps(body)
            elif label == "two rows":
                body = json.loads(self.child_envelope("host-b"))
                body["data"]["hosts"].append(body["data"]["hosts"][0])
                text = json.dumps(body)
            elif label == "garbage rows":
                body = json.loads(self.child_envelope("host-b"))
                body["data"]["hosts"] = [1]
                text = json.dumps(body)
            else:
                text = self.child_envelope("host-b", **over)
            ps["override_stdout"] = text
            self.save()
            r, doc = self.status("--refresh")
            self.assertNotIn("Traceback", r.stderr, label)
            by = {c["source"]: c["quality"] for c in doc["coverage"]}
            self.assertNotEqual(by["host-b"], "live", label)
            self.assertEqual(by["host-c"], "live", label)
            self.assertEqual(r.returncode, 3, label)
        # persisted snapshots only ever hold validated content
        for f in (self.root / "run" / "status" / "snapshots").glob("*.json"):
            ygg_v1.validate_snapshot_doc(json.loads(f.read_text()))

    def test_finding9_one_unreachable_host_does_not_abort_the_others(self):
        self.live_fleet()
        self.peer_state("host-b")["down"] = True
        self.save()
        r, doc = self.status("--refresh")
        by = {c["source"]: (c["quality"], c["reason"]) for c in doc["coverage"]}
        self.assertEqual(by["host-b"], ("unreachable", "host_unreachable"))
        self.assertEqual(by["host-c"], ("live", "ok"))
        self.assertIn("host_unreachable", codes(doc))

    def test_finding19_cache_is_keyed_by_registry_filter_and_row_ttl(self):
        self.live_fleet()
        for _ in range(2):  # a healthy answer is asked again, never replayed
            r, healthy = self.status()
            self.assertEqual((r.returncode, {c["quality"] for c in healthy["coverage"]}), (0, {"live"}))
        self.peer_state("host-b")["down"] = True
        self.save()
        r, first = self.status("--refresh")
        self.assertEqual(r.returncode, 3)
        r, cached = self.status()
        self.assertEqual(r.returncode, 3)
        self.assertEqual({c["source"]: c["quality"] for c in cached["coverage"]}["host-c"], "cached_fresh")
        self.assertEqual(cached["data"]["totals"]["live_hosts"], 0)
        self.assertEqual(cached["data"]["totals"]["sessions_summary"], "unknown", "cached counts are never totalled")
        self.assertEqual(cached["data"]["snapshot_id"], first["data"]["snapshot_id"])
        # a single-host snapshot must not answer another scope
        r, one = self.status("--host", "host-b", "--refresh")
        self.assertEqual([h["name"] for h in one["data"]["hosts"]], ["host-b"])
        r, allh = self.status()
        self.assertEqual(len(allh["data"]["hosts"]), 3)
        r, bad = self.status("--host", "no-such-host")
        self.assertEqual((r.returncode, codes(bad)), (3, ["not_found"]))
        # per-row TTL: stale/unreachable rows are not relabelled cached_fresh
        snaps = [p for p in (self.root / "run" / "status" / "snapshots").glob("*.json")
                 if json.loads(p.read_text())["host_filter"] == "all"]
        newest = max(snaps, key=lambda p: p.stat().st_mtime_ns)
        doc = json.loads(newest.read_text())
        for row, cov in zip(doc["hosts"], doc["coverage"]):
            if row["name"] == "host-c":
                row["as_of"], row["effective_ttl_seconds"] = iso(-50), 10      # sample expired within a fresh snapshot
            if row["name"] == "host-b":
                cov["quality"], cov["reason"], row["reachability"] = "unreachable", "host_unreachable", "unreachable"
        newest.write_text(json.dumps(doc))
        r, cached = self.status()
        by = {c["source"]: (c["quality"], c["reason"]) for c in cached["coverage"]}
        self.assertEqual(by["host-c"], ("stale", "ttl_expired"))
        self.assertEqual(by["host-b"], ("unreachable", "host_unreachable"))
        # editing the registry invalidates the cache
        p = self.root / "config" / "fleet" / "hosts.json"
        p.write_text(p.read_text() + "\n")
        r, fresh = self.status()
        self.assertTrue(all(c["quality"] != "cached_fresh" for c in fresh["coverage"]))
        self.assertNotEqual(fresh["data"]["snapshot_id"], cached["data"]["snapshot_id"])

    def test_finding21_snapshot_takes_an_id_and_local_retains_a_real_hash(self):
        self.enroll("host-b")
        for bad in ("../x", "a/b", "snap 1", ".." + os.sep + "etc", "x" * 65):
            r = self.ygg("status", "--snapshot", bad, "--json")
            self.assertEqual(r.returncode, 2, bad)
        r, doc = self.status("--local")
        host_hash = hashlib.sha256((self.root / "config" / "fleet" / "hosts.json").read_bytes()).hexdigest()
        self.assertEqual(doc["data"]["config_hash"], host_hash)
        self.assertNotEqual(host_hash, hashlib.sha256(b"").hexdigest())
        sid = doc["data"]["snapshot_id"]
        self.assertTrue((self.root / "run" / "status" / "snapshots" / f"{sid}.json").is_file())
        r, hist = self.status("--snapshot", sid)
        self.assertEqual(r.returncode, 3)
        self.assertEqual({c["quality"] for c in hist["coverage"]}, {"cached_historical"})
        self.assertEqual(hist["data"]["totals"]["live_hosts"], 0)
        r, miss = self.status("--snapshot", "snap-doesnotexist")
        self.assertEqual((r.returncode, codes(miss)), (3, ["not_found"]))

    def test_row12_packaged_launcher_and_leaf_flags(self):
        # the INSTALLED launcher, from files the dispersal list actually ships
        env = {"HOME": str(self.base / "pkg-home"), "PATH": os.environ["PATH"]}
        (self.base / "pkg-home").mkdir()
        inst = subprocess.run(["/usr/bin/python3", "-B", str(SKILL_DIR / "ygg-disperse.py"), "install", "--repo", str(SKILL_DIR), "--local"],
                              env=env, capture_output=True, text=True)
        self.assertEqual(inst.returncode, 0, inst.stdout + inst.stderr)
        launcher = self.base / "pkg-home" / ".yggterm" / "bin" / "ygg" / "ygg"
        self.assertTrue(launcher.is_file())
        self.init_root(self.base / "pkg-home" / ".ygg", "pkg-host", "pkg-root")
        r = subprocess.run([str(launcher), "status", "--local", "--nonce", "abc", "--json"], env=env, capture_output=True, text=True)
        self.assertEqual(json.loads(r.stdout)["data"]["hosts"][0]["sample_nonce"], "abc")
        r = subprocess.run([str(launcher), "status", "--since", "1h"], env=env, capture_output=True, text=True)
        self.assertEqual(r.returncode, 2)
        r = subprocess.run([str(launcher), "remote", "host-b", "--", "status", "--local"], env=dict(env, YGG_REMOTE_HOP="1"),
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 3)
        self.assertIn("YGG_REMOTE_HOP", r.stderr)
        r = subprocess.run([str(launcher), "whoami", "--root", str(self.root), "--json"], env=env, capture_output=True, text=True)
        self.assertEqual(json.loads(r.stdout)["data"]["host_id"], "host-id-a")

    def test_finding9_one_hung_host_costs_one_timeout_not_the_fleet(self):
        self.live_fleet()
        self.peer_state("host-b")["hang"] = True
        self.save()
        enr = ygg_v1.Enrollment(self.root, "host-b", self.hosts_doc()["hosts"]["host-b"])
        t0 = time.time()
        with self.assertRaises(ygg_v1.V1Error) as ctx:
            ygg_v1.ssh_call(enr, "status_local", nonce="n1", timeout=0.5)
        self.assertEqual(ctx.exception.error_code, "host_unreachable")
        self.assertLess(time.time() - t0, 5)


# ---------------------------------------------------------------------------
# init and release text (rows 13, 14)
# ---------------------------------------------------------------------------

class InitAndWalkthroughTests(V1Base):
    PEERS = ("host-b",)

    def test_finding22_clean_cli_only_host_initializes_without_gui_tier_files(self):
        shipped = self.base / "cli-tier"
        shipped.mkdir()
        for name in ("ygg-fs.py", "ygg_v1.py", "ygg_command_tree.py", "ygg-init.sh", "ygg-inspect.py", "ygg-disperse.py", "commands.json", "ygg-fs-locations.json"):
            src = SKILL_DIR / name
            (shipped / name).write_bytes(src.read_bytes())
        self.assertFalse((shipped / "ygg_row.py").exists())
        fresh = self.base / "fresh-home"
        fresh.mkdir()
        r = subprocess.run(["bash", str(shipped / "ygg-init.sh"), "init"], env={"HOME": str(fresh), "PATH": os.environ["PATH"],
                                                                                "YGG_BIN_DIR": str(shipped)},
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertNotIn("FAIL", r.stdout)
        self.assertTrue((fresh / ".ygg" / "root.json").is_file())
        self.assertTrue(ygg_v1.ssh_config_ok(fresh / ".ygg"))

    def test_item1_a_failed_root_initialization_names_its_cause(self):
        shipped = self.base / "cli-tier-fail"
        shipped.mkdir()
        for name in ("ygg-fs.py", "ygg-init.sh", "commands.json", "ygg-fs-locations.json"):
            (shipped / name).write_bytes((SKILL_DIR / name).read_bytes())
        (shipped / "ygg-fs.py").write_text("import sys\nsys.stderr.write('ygg-fs: cannot create the root: no space left\\n')\nsys.exit(7)\n")
        fresh = self.base / "fresh-home-fail"
        fresh.mkdir()
        r = subprocess.run(["bash", str(shipped / "ygg-init.sh"), "init"], env={"HOME": str(fresh), "PATH": os.environ["PATH"],
                                                                                "YGG_BIN_DIR": str(shipped)},
                           capture_output=True, text=True)
        self.assertIn("FAIL root identity initialization failed (exit 7)", r.stdout)
        self.assertIn("no space left", r.stdout)

    def test_row13_clean_host_walkthrough_refusal_first_then_remediation(self):
        host = self.peers["host-b"]["host"]
        ts_host = "host-b.tailnet-example.ts.net"
        self.add_peer("host-b", ts_host)
        target = f"{LOGIN}@{ts_host}"
        before = tree_snapshot(self.root)
        # 1. denied Tailscale ACL
        self.ts.update(peers=[{"ID": "nB", "DNSName": ts_host + ".", "HostName": "host-b", "UserID": 1, "Online": True}], denied=True)
        self.save()
        r = self.ygg("join", target, "--check-only", "--json")
        self.assertEqual(codes(json.loads(r.stdout)), ["tailscale_policy_denied"])
        self.assertEqual(before, tree_snapshot(self.root))
        # 2. ACL fixed, no pinned key
        self.ts["denied"] = False
        self.save()
        r = self.ygg("join", target, "--check-only", "--json")
        self.assertEqual(codes(json.loads(r.stdout)), ["ssh_host_key_untrusted"])
        # 3. key pinned, peer root missing
        self.pin("host-b")
        peer_root = self.peers["host-b"]["root"]
        (peer_root / "root.json").rename(peer_root / "root.json.bak")
        r = self.ygg("join", target, "--check-only", "--json")
        self.assertEqual(codes(json.loads(r.stdout)), ["fs_root_uninitialized"])
        # 4. root initialised, ygg off the non-interactive PATH
        (peer_root / "root.json.bak").rename(peer_root / "root.json")
        ps = self.peer_state("host-b")
        good_path = ps["path"]
        ps["path"] = "/usr/bin:/bin"
        self.save()
        r = self.ygg("join", target, "--check-only", "--json")
        self.assertEqual(codes(json.loads(r.stdout)), ["remote_path_missing"])
        self.assertFalse((self.root / "config" / "fleet" / "hosts.json").exists())
        self.assertFalse((self.root / "config" / "fleet" / ".fleet.lock").exists())
        # 5. PATH fixed but ygg never installed on the peer: --install bootstraps it
        ps["path"] = good_path
        self.save()
        env = self.fake_installer("host-b")
        self.assertEqual(self.ygg("join", target, "--check-only", "--install", "--json", env=env).returncode, 3)
        self.assertEqual(self.installer_calls(), [], "a preflight installs nothing")
        r = self.ygg("join", target, "--install", "--json", env=env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(len(self.installer_calls()), 1)
        # 6. enrolled: preflight and join are idempotent from here
        self.assertEqual(self.ygg("join", target, "--check-only", "--json").returncode, 0)
        self.assertEqual(self.ygg("join", target, "--json").returncode, 0)
        self.assertEqual(len(self.installer_calls()), 1, "an enrolled peer is not re-installed")
        # 7. status: both hosts answer and scan their sessions; neither has dispatch
        r = self.ygg("status", "--json")
        doc = json.loads(r.stdout)
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertEqual({c["quality"] for c in doc["coverage"]}, {"live"})
        self.assertEqual({h["reachability"] for h in doc["data"]["hosts"]}, {"reachable"})
        self.assertEqual({h["services"]["dispatch"] for h in doc["data"]["hosts"]}, {"off"})


class PrivateDenylistScanTests(V1Base):
    """The release text is scanned against a denylist of private names. The
    list below is invented: the method is what is under test, and a real list
    never belongs in a public file."""
    PEERS = ()
    DENYLIST = SKILL_DIR / "tests" / "fixtures" / "invented-private-denylist.json"

    @classmethod
    def load(cls) -> tuple:
        doc = json.loads(cls.DENYLIST.read_text(encoding="utf-8"))
        return tuple(t.lower() for t in doc["terms"]), tuple(re.compile(p, re.I) for p in doc["patterns"])

    @classmethod
    def hits(cls, text: str) -> list:
        terms, patterns = cls.load()
        low = text.lower()
        return [t for t in terms if t in low] + [p.pattern for p in patterns if p.search(text)]

    def spec_and_doc_texts(self) -> dict:
        texts = {}
        names = ("SKILL.md", "ygg_v1.py", "ygg-init.sh", "ygg-inspect.py", "commands.json", "ygg-verbs.json")
        for name in names:
            texts[name] = (SKILL_DIR / name).read_text(encoding="utf-8")
        # tests are not release text: they name the invented terms on purpose
        for rel in ("docs/spec-ygg-verb-dispersal.md", "docs/README.md", "tools/swarmharness/introspection/commands.json"):
            if (REPO_ROOT / rel).is_file():
                texts[rel] = (REPO_ROOT / rel).read_text(encoding="utf-8")
        texts["catalogue"] = json.dumps(ygg_v1.ERROR_CATALOG)
        for words in (["join", "--help"], ["status", "--help"], ["whoami", "--help"]):
            texts["help " + " ".join(words)] = self.ygg(*words).stdout
        return texts

    def test_the_denylist_is_real_and_the_scanner_uses_it(self):
        terms, patterns = self.load()
        self.assertGreaterEqual(len(terms), 3)
        self.assertGreaterEqual(len(patterns), 2)
        for sample in ("see zz-lab-gateway for it", "use QQ-VAULT-ALPHA", "at zz-edge-host-12 today", "the qq-meshgraph store"):
            self.assertTrue(self.hits(sample), sample)
        self.assertEqual(self.hits("host-b.example.test and a plain sentence"), [])

    def test_spec_and_docs_name_nothing_on_the_denylist(self):
        texts = self.spec_and_doc_texts()
        self.assertIn("SKILL.md", texts)
        self.assertIn("ygg_v1.py", texts)
        for where, text in texts.items():
            self.assertEqual(self.hits(text), [], where)


class ReleaseTextScanTests(V1Base):
    PEERS = ("host-b",)
    CLASSES = {
        "private IPv4": re.compile(r"\b(?:10\.\d{1,3}|192\.168|172\.(?:1[6-9]|2\d|3[01]))\.\d{1,3}\.\d{1,3}\b"),
        "home path": re.compile(r"/(?:home|Users)/[A-Za-z0-9_.-]+"),
        "email address": re.compile(r"\b[\w.+-]+@(?!example\.test\b|example\.com\b|openssh\.com\b)[\w-]+\.[a-z]{2,}\b"),
        "private suffix": re.compile(r"\.(?:lan|internal|corp|home\.arpa)\b"),
    }

    @classmethod
    def scan(cls, text: str) -> list:
        return [name for name, rx in cls.CLASSES.items() if rx.search(text)]

    def test_row14_scanner_catches_each_class_so_a_clean_result_means_something(self):
        for name, sample in (("private IPv4", "peer at 192.168." + "7.9"), ("home path", "see /home/someone/x"),
                             ("email address", "mail a@corp-mail.net"), ("private suffix", "box.internal")):
            self.assertIn(name, self.scan(sample))

    def test_row14_shipped_text_help_errors_and_installed_artifacts_are_clean(self):
        texts = {}
        for rel in ("tools/swarmharness/introspection/commands.json", ".agents/skills/yggterm-agent-fleet/ygg_v1.py",
                    ".agents/skills/yggterm-agent-fleet/ygg-inspect.py", ".agents/skills/yggterm-agent-fleet/ygg-init.sh",
                    ".agents/skills/yggterm-agent-fleet/tests/v1_fixtures.py"):
            texts[rel] = (REPO_ROOT / rel).read_text(encoding="utf-8")
        for words in (["join", "--help"], ["join", "remove", "--help"], ["status", "--help"], ["whoami", "--help"],
                      ["remote", "h", "--", "--help"], ["help", "join"]):
            texts["help " + " ".join(words)] = self.ygg(*words).stdout
        for words in (["status", "--bogus"], ["join", "x@y", "--bogus"], ["remote", "nohost", "--", "whoami"]):
            r = self.ygg(*words)
            texts["error " + " ".join(words)] = r.stdout + r.stderr
        texts["catalogue"] = json.dumps(ygg_v1.ERROR_CATALOG)
        installed = self.base / "installed"
        installed.mkdir()
        subprocess.run(["/usr/bin/python3", "-B", str(SKILL_DIR / "ygg-disperse.py"), "install", "--repo", str(SKILL_DIR), "--local"],
                       env={"HOME": str(installed), "PATH": os.environ["PATH"]}, capture_output=True, check=True)
        for name in ("ygg_v1.py", "ygg-init.sh", "commands.json"):
            texts["installed " + name] = (installed / ".yggterm" / "bin" / "ygg" / name).read_text()
        for where, text in texts.items():
            self.assertEqual(self.scan(text), [], where)


if __name__ == "__main__":
    unittest.main()
