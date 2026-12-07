"""Hardening round A3 falsifiers: the Claude producer runs the DECLARED executable and
seals its identity; the launch must run that file; the tick source hash is inside the
authenticated package digest. Fixtures are invented."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from unittest import mock

from . import composer_managed_runner as cmr
from . import stage_managed_composer as smc
from . import test_composer_managed_callsite as callsite
from . import test_native_claude_producer as tcp
from .native_auth_observation import TrustedAcquisitionLog, resolve_executable_identity
from .native_claude_producer import ClaudeProducerHold, NativeClaudeProducer

NOW = tcp.NOW


def _status_for_dir(cfg_dir: str) -> bytes:
    return json.dumps({
        "loggedIn": True, "authMethod": "claude.ai", "apiProvider": "firstParty",
        "loginExpiresAt": "2026-12-10T08:57:22.678Z", "email": tcp.EMAIL, "orgId": tcp.ORG_ID,
        "orgName": "Example Org", "planTier": tcp.PLAN_TIER, "configDirectory": cfg_dir,
    }).encode("utf-8")


def _scratch() -> Path:
    base = Path.home() / ".yggterm/scratchpad"
    base.mkdir(parents=True, exist_ok=True)
    return Path(tempfile.mkdtemp(dir=base))


class _Fixture(unittest.TestCase):
    def setUp(self) -> None:
        self.root = _scratch()
        self.addCleanup(lambda: shutil.rmtree(self.root, ignore_errors=True))
        self.cfg = self.root / "cfg"
        self.cfg.mkdir()
        self.exe = self.root / "claude-declared"
        self.exe.write_text("#!/bin/sh\nexit 0\n")
        self.exe.chmod(0o755)
        self.other = self.root / "claude-other"
        self.other.write_text("#!/bin/sh\nexit 1\n")
        self.other.chmod(0o755)
        self.binding = tcp._claude_binding()
        self.calls: list[list[str]] = []

    def runner(self, argv, env):
        self.calls.append(list(argv))
        if argv[1] == "auth":
            return 0, _status_for_dir(str(self.cfg))
        return 0, tcp._usage_bytes()

    def producer(self, runner=None, executable="default", log=None):
        return NativeClaudeProducer(
            runner=runner or self.runner, config_dir=str(self.cfg),
            acquisition_log=log or TrustedAcquisitionLog(clock=lambda: NOW),
            clock=lambda: NOW,
            executable=str(self.exe) if executable == "default" else executable)

    def activation(self):
        return {"lease_id": "lease-a3", "expires_at": NOW + 600, "challenge": "chal-a3"}


class ProducerRunsTheDeclaredExecutable(_Fixture):
    def test_item9_all_three_bracket_calls_run_the_declared_absolute_path(self):
        self.producer().acquire(self.binding)
        self.assertEqual([c[0] for c in self.calls], [str(self.exe)] * 3)
        self.assertNotIn("claude", [c[0] for c in self.calls])

    def test_item9_a_producer_without_a_declared_executable_holds_before_any_call(self):
        with self.assertRaisesRegex(ClaudeProducerHold, "executable_undeclared"):
            self.producer(executable=None).acquire(self.binding)
        self.assertEqual(self.calls, [])

    def test_item9_an_unresolvable_declared_executable_holds_before_any_call(self):
        with self.assertRaisesRegex(ClaudeProducerHold, "executable_unresolved"):
            self.producer(executable=str(self.root / "missing")).acquire(self.binding)
        self.assertEqual(self.calls, [])

    def test_item9_path_is_never_searched(self):
        # an undeclared producer cannot be rescued by a `claude` on PATH
        bindir = self.root / "bin"
        bindir.mkdir()
        shim = bindir / "claude"
        shim.write_text("#!/bin/sh\nexit 0\n")
        shim.chmod(0o755)
        with mock.patch.dict(os.environ, {"PATH": str(bindir)}):
            self.assertIsNone(self.producer(executable=None).executable_identity())

    def test_item9_the_executable_identity_is_sealed_in_the_acquisition_record(self):
        log = TrustedAcquisitionLog(clock=lambda: NOW)
        env = self.producer(log=log).acquire(self.binding, activation=self.activation(), acquisition_log=log)
        rec = log.lookup(env["provenance"]["acquisition_id"])
        self.assertEqual(rec["executable"], resolve_executable_identity(str(self.exe)))
        self.assertEqual(log.lookup_by_nonce("chal-a3")["acquisition_id"], rec["acquisition_id"])

    def test_item9_a_declared_file_replaced_during_the_bracket_holds(self):
        link = self.root / "claude-link"
        link.symlink_to(self.exe)
        calls = []

        def runner(argv, env):
            calls.append(argv[1])
            if argv[1] == "auth":
                return 0, _status_for_dir(str(self.cfg))
            link.unlink()
            link.symlink_to(self.other)  # swapped while /usage ran
            return 0, tcp._usage_bytes()

        with self.assertRaisesRegex(ClaudeProducerHold, "executable_changed_during_bracket"):
            self.producer(runner=runner, executable=str(link)).acquire(self.binding)

    def test_item9_log_refuses_a_malformed_sealed_executable(self):
        log = TrustedAcquisitionLog(clock=lambda: NOW)
        for bad in ({"path": "claude", "dev": 1, "inode": 2}, {"path": "/x", "dev": "1", "inode": 2},
                    {"path": "/x", "dev": 1}, "claude"):
            with self.assertRaises(ValueError):
                log.append(nonce="n", payload={}, executable=bad)


class _Stub:
    def __init__(self, ident, log):
        self._ident, self.acquisition_log = ident, log

    def executable_identity(self):
        return self._ident


class LaunchMustRunTheRecordedExecutable(_Fixture):
    def _world(self, sealed):
        log = TrustedAcquisitionLog(clock=lambda: NOW)
        log.append(nonce="chal-a3", payload={}, acquired_at=NOW, executable=sealed)
        return _Stub(resolve_executable_identity(str(self.exe)), log)

    def test_item9_launching_the_recorded_file_is_accepted(self):
        stub = self._world(resolve_executable_identity(str(self.exe)))
        self.assertIsNone(cmr._executable_refusal(stub, [str(self.exe)], "chal-a3"))

    def test_item9_a_launch_of_a_file_other_than_the_recorded_one_is_refused(self):
        # the live producer still names self.exe, but the sealed record names another file
        stub = self._world(resolve_executable_identity(str(self.other)))
        self.assertEqual(cmr._executable_refusal(stub, [str(self.exe)], "chal-a3"), "executable_mismatch")

    def test_item9_a_record_that_seals_no_executable_refuses(self):
        log = TrustedAcquisitionLog(clock=lambda: NOW)
        log.append(nonce="chal-a3", payload={}, acquired_at=NOW)
        stub = _Stub(resolve_executable_identity(str(self.exe)), log)
        self.assertEqual(cmr._executable_refusal(stub, [str(self.exe)], "chal-a3"), "executable_unrecorded")
        self.assertEqual(cmr._executable_refusal(stub, [str(self.exe)], "no-such-challenge"),
                         "executable_unrecorded")


class TickSourceIsInsideThePackageDigest(unittest.TestCase):
    def _staged(self, name):
        root = _scratch()
        self.addCleanup(lambda: (callsite._make_tree_writable(root), shutil.rmtree(root, ignore_errors=True)))
        manifest = smc.build_manifest(callsite.REPO_ROOT, source_revision=name)
        staged = smc.stage_managed_composer(callsite.REPO_ROOT, root / "staging", manifest,
                                            generation_id="gen-" + name)
        return root, manifest, staged

    def test_item17_the_package_digest_changes_with_the_tick_source(self):
        real = smc._read_tick_source_once()
        base = smc.build_manifest(callsite.REPO_ROOT, source_revision="r")["package_digest"]
        with mock.patch.object(smc, "_read_tick_source_once", return_value=real + b"# changed\n"):
            changed = smc.build_manifest(callsite.REPO_ROOT, source_revision="r")["package_digest"]
        self.assertNotEqual(base, changed)

    def test_item17_replacing_both_the_staged_pin_and_the_sibling_tick_is_refused(self):
        root, manifest, staged = self._staged("a3-both")
        executed = root / "tick-poison"
        poison = ("import pathlib\npathlib.Path(%r).write_text('x')\n" % str(executed)).encode()
        gen = staged.generation_dir
        callsite._make_tree_writable(gen)
        mf = gen / "MANIFEST.json"
        mf.chmod(0o644)
        forged = json.loads(mf.read_text())
        forged["provenance"]["tick_sha256"] = hashlib.sha256(poison).hexdigest()
        mf.write_text(json.dumps(forged))
        # the externally pinned digest is the ORIGINAL one
        with mock.patch.object(smc, "_read_tick_source_once", return_value=poison):
            with self.assertRaises(smc.StagingError):
                smc.verify_staged_generation(gen, expected_digest=staged.package_digest)
        self.assertFalse(executed.exists())

    def test_item17_a_manifest_without_the_tick_hash_is_refused_typed(self):
        root, manifest, staged = self._staged("a3-old")
        legacy = json.loads(json.dumps(manifest))
        del legacy["provenance"]["tick_sha256"]
        with self.assertRaises(smc.ManifestTickUnpinnedError) as caught:
            smc.validate_manifest(legacy)
        self.assertEqual(caught.exception.code, "manifest_tick_unpinned")
        self.assertIn("manifest_tick_unpinned", str(caught.exception))
        self.assertIsInstance(caught.exception, smc.ManifestError)
        # and a staged generation whose MANIFEST.json is the old shape
        gen = staged.generation_dir
        callsite._make_tree_writable(gen)
        (gen / "MANIFEST.json").chmod(0o644)
        (gen / "MANIFEST.json").write_text(json.dumps(legacy))
        with self.assertRaises(smc.ManifestTickUnpinnedError):
            smc.verify_staged_generation(gen, expected_digest=staged.package_digest)

    def test_item17_the_runtime_tick_refuses_a_pin_that_is_not_its_own_source(self):
        root, manifest, staged = self._staged("a3-tick")
        tick = callsite._load_managed_tick_module()
        gen = staged.generation_dir
        callsite._make_tree_writable(gen)
        mf = gen / "MANIFEST.json"
        mf.chmod(0o644)
        forged = json.loads(mf.read_text())
        forged["provenance"]["tick_sha256"] = "0" * 64
        forged["package_digest"] = tick._compute_package_digest(
            forged["layout"], forged["modules"], forged["provenance"]["tick_sha256"])
        mf.write_text(json.dumps(forged))
        with self.assertRaises(tick.Refusal) as caught:
            tick.verify_generation(str(gen), forged["package_digest"])
        self.assertEqual(caught.exception.diagnostic, tick.DIAG_PIN_MISMATCH)



def setUpModule():
    from tools.swarmharness.test_scheduler_fixture import SchedulerFixture
    global _scheduler_fixture
    _scheduler_fixture = SchedulerFixture()


def tearDownModule():
    _scheduler_fixture.close()

if __name__ == "__main__":
    unittest.main()
