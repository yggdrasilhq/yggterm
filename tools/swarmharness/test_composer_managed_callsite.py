"""Tests for the managed composer callsite (bootstrap tick + composer_managed_entry)."""

from __future__ import annotations

from contextlib import ExitStack
import fcntl
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from . import composer_managed_entry as cme
from . import composer_managed_runner as cmr
from . import composer_review as cr
from . import stage_managed_composer as smc
from . import test_composer_managed_dispatch as dispatch_tests
from . import test_composer_managed_runner as runner_tests


REPO_ROOT = Path(__file__).resolve().parents[2]
MANAGED_TICK_PATH = Path(__file__).resolve().parent / "composer-managed-tick.py"
CONFIG_SCHEMA = "composer-managed-callsite-config-v1"


def _load_managed_tick_module():
    spec = importlib.util.spec_from_file_location("composer_managed_tick", MANAGED_TICK_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _make_tree_writable(root: Path) -> None:
    if not root.exists():
        return
    for cur, dirs, _files in os.walk(root, topdown=True, followlinks=False):
        cur_path = Path(cur)
        os.chmod(cur_path, 0o755)
        for d in dirs:
            dp = cur_path / d
            if not dp.is_symlink():
                os.chmod(dp, 0o755)


# Runs the bootstrap's verifier/finder in an isolated interpreter. The finder
# purges ``tools*`` from sys.modules, so this must never run in the test process.
_FINDER_SCRIPT = r'''
import importlib, importlib.util, json, os, sys
spec = importlib.util.spec_from_file_location("tick", sys.argv[1])
tick = importlib.util.module_from_spec(spec)
spec.loader.exec_module(tick)
gen, digest, mode, poison = sys.argv[2:6]
out = {}
sources = tick.verify_generation(gen, digest)
target = os.path.join(gen, "tools/swarmharness/swarmconfig.py")
if mode == "swap":
    os.chmod(os.path.dirname(target), 0o755)
    os.chmod(target, 0o644)
    with open(target, "w") as handle:
        handle.write("raise RuntimeError('SWAPPED')\n")
if mode == "poison":
    sys.path.insert(0, poison)
tick.install_verified_finder(sources)
mod = importlib.import_module("tools.swarmharness.swarmconfig")
out["has_load"] = hasattr(mod, "load")
out["origin"] = mod.__spec__.origin
for name in ("brain_observations", "tools.swarmharness.not_in_closed_set", "tools.other"):
    try:
        importlib.import_module(name)
        out[name] = "IMPORTED"
    except ImportError:
        out[name] = "refused"
print(json.dumps(out))
'''


class _CallsiteBase(unittest.TestCase):
    def setUp(self) -> None:
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.base = Path(td.name)
        self.addCleanup(_make_tree_writable, self.base)

        self.home = self.base / "home"
        self.home.mkdir(mode=0o700)
        self.composer_state = self.home / ".yggterm/swarm/composer"
        self.composer_state.mkdir(parents=True, mode=0o700)
        self.config_dir = self.home / ".yggterm/config/swarm"
        self.config_dir.mkdir(parents=True, mode=0o700)

        self.private_dir = self.home / "lease-private"
        self.private_dir.mkdir(mode=0o700)
        self.lease_path = self.private_dir / "review-lease.sqlite"
        self.lease_path.write_bytes(b"")
        self.lease_path.chmod(0o600)

        self.dispatch_root = self.home / "dispatch-evidence"
        self.dispatch_root.mkdir(mode=0o700)

        self.enrollment_path = self.config_dir / "managed-enrollment.json"
        env = mock.patch.dict(os.environ, {"HOME": str(self.home)})
        env.start()
        self.addCleanup(env.stop)
        # the bootstrap runs from a trusted absolute path, as activation installs it
        self.bootstrap = Path(smc.install_bootstrap(
            MANAGED_TICK_PATH, self.home / ".yggterm/swarm/composer/managed/bin",
            home=self.home)["path"])
        # no test may ever write the real composer state
        state = mock.patch.object(cr, "STATE", self.composer_state)
        state.start()
        self.addCleanup(state.stop)

        self.selection = {
            "role": "reviewer",
            "profile_ref": "example-profile",
            "harness": "codex",
            "binding_ref": "example-binding",
            "account_id": "example-account",
            "reasoning": "high",
            "adapter_ref": "example-adapter",
            "model": "example-model-1",
            "native_effort": "high",
            "host_id": "example-host",
            "digest": "d" * 64,
            "native_source": "codex_turn_context",
            "skipped": [],
        }
        self.proposal = {
            "kind": "claim_proposal",
            "pattern_id": "example-callsite",
            "hypothesis": "An invented callsite pattern needs a bounded test.",
        }

    def _write_private(self, path: Path, text: str, mode: int = 0o600) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        path.chmod(mode)
        return path

    def _enrollment_data(self, **overrides) -> dict:
        data = {
            "schema_version": 1,
            "enabled": True,
            "route_harness": "codex",
            "producer_code": "codex_ro",
            "qualified_producers": {"codex": "codex_ro"},
            "lease_authority_path": str(self.lease_path),
            "dispatch_root": str(self.dispatch_root),
            "authorizer_policy": {"mode": "strict", "require_plan_binding": True,
                                  "allowed_executables": [os.path.realpath(sys.executable)]},
        }
        data.update(overrides)
        return data

    def _write_enrollment(self, path: Path | None = None, **overrides) -> Path:
        data = self._enrollment_data(**overrides)
        for key in [k for k, v in data.items() if v is None]:
            del data[key]
        return self._write_private(path or self.enrollment_path, json.dumps(data))

    def _patch_review_env(self, *, harness: str = "codex"):
        fields = {
            "STATE": self.composer_state,
            "OUTBOX": self.composer_state / "outbox.jsonl",
            "MARKER": self.composer_state / "dispatch.json",
            "REVIEWS": self.composer_state / "reviews",
            "LOCK": self.composer_state / "lock",
            "ATTEMPTS": self.composer_state / "attempts.json",
            "HOLDS": self.composer_state / "holds.jsonl",
            "LEDGER": self.composer_state / "route.json",
            "OBSERVATIONS": self.composer_state / "observations.jsonl",
            "NEEDS": self.composer_state / "needs.json",
            "CURSORS": self.composer_state / "cursors.json",
        }
        selection = {**self.selection, "harness": harness}
        stack = self.enterContext(ExitStack())
        stack.enter_context(mock.patch.multiple(cr, **fields))
        stack.enter_context(mock.patch.object(cr, "host_id", return_value="example-host"))
        stack.enter_context(mock.patch.object(cr, "select_route", return_value=(selection, {}, 1)))
        stack.enter_context(mock.patch.object(cr, "post_board", return_value="fixture"))
        stack.enter_context(mock.patch.object(cr, "_emit"))
        stack.enter_context(
            mock.patch.object(cr, "resolve_transport", side_effect=AssertionError("direct path"))
        )
        cr.OUTBOX.write_bytes(json.dumps(self.proposal).encode("utf-8") + b"\n")

    def _ready_deps(self) -> cme.ManagedDependencies:
        """TEST SEAM: every dispatch dependency present (production has none): the
        preparation, the decoder and the registered producer and verifier objects."""
        return cme.ManagedDependencies(
            prepare=lambda _req: {}, native_decoder=lambda _raw: None,
            producer=runner_tests._STACK_PRODUCER, verifier=runner_tests._STACK_VERIFIER,
            allow_local_lease_authority=True)

    def _stage_generation(self) -> smc.StagedResult:
        staging_root = self.base / "staging"
        manifest = smc.build_manifest(REPO_ROOT, source_revision="test-callsite-rev")
        return smc.stage_managed_composer(
            REPO_ROOT,
            staging_root,
            manifest,
            generation_id="gen-callsite-1",
        )

    def _write_config(self, staged=None, *, path: Path | None = None, **overrides) -> Path:
        data = {"config_schema": CONFIG_SCHEMA, "enrollment_path": str(self.enrollment_path)}
        if staged is not None:
            data["generation_dir"] = str(staged.generation_dir)
            data["expected_digest"] = staged.package_digest
        data.update(overrides)
        for key in [k for k, v in data.items() if v is None]:
            del data[key]
        return self._write_private(path or (self.config_dir / "composer-managed.json"), json.dumps(data))

    def _run_tick(self, cfg: Path | str, *, extra_env: dict | None = None, cwd: Path | None = None):
        env = {
            "HOME": str(self.home),
            "PATH": os.environ.get("PATH", ""),
            "COMPOSER_STATE": str(self.composer_state),
        }
        env.update(extra_env or {})
        return subprocess.run(
            [sys.executable, "-I", "-B", str(self.bootstrap), "--config", str(cfg)],
            env=env,
            cwd=str(cwd or self.base),
            capture_output=True,
            text=True,
            check=False,
        )


class BootstrapVerifyBeforeLoadTests(_CallsiteBase):
    def test_wrong_and_missing_external_pin_exit_distinct_rc_and_never_import(self) -> None:
        staged = self._stage_generation()
        tick_mod = _load_managed_tick_module()
        missing_cfg = self._write_config(staged, expected_digest=None)
        proc_missing = self._run_tick(missing_cfg)
        self.assertEqual(proc_missing.returncode, tick_mod.EXIT_PIN_ERROR)
        self.assertEqual(proc_missing.stderr.strip(), tick_mod.DIAG_PIN_MISSING)

        wrong_cfg = self._write_config(staged, expected_digest="0" * 64)
        proc_wrong = self._run_tick(wrong_cfg)
        self.assertEqual(proc_wrong.returncode, tick_mod.EXIT_PIN_ERROR)
        self.assertEqual(proc_wrong.stderr.strip(), tick_mod.DIAG_PIN_MISMATCH)
        self.assertFalse((staged.generation_dir / "tools" / "__pycache__").exists())

    def test_correct_pin_reaches_managed_review_under_isolated_interpreter(self) -> None:
        staged = self._stage_generation()
        cfg = self._write_config(staged)
        proc = self._run_tick(cfg)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertNotIn("managed-tick-refused:", proc.stderr)
        self.assertEqual(json.loads(proc.stdout.strip())["review"], "noop")
        self.assertFalse((staged.generation_dir / "tools" / "__pycache__").exists())

        # outbox row + no enrollment -> typed managed_not_enrolled hold, never the direct path
        (self.composer_state / "outbox.jsonl").write_bytes(
            json.dumps(self.proposal).encode("utf-8") + b"\n"
        )
        proc_hold = self._run_tick(cfg)
        self.assertEqual(proc_hold.returncode, 2, proc_hold.stderr)
        self.assertNotIn("managed-tick-refused:", proc_hold.stderr)
        holds = (self.composer_state / "review-holds.jsonl").read_text(encoding="utf-8").splitlines()
        self.assertTrue(holds)

    def test_valid_enrollment_in_isolated_tick_holds_unavailable_and_does_not_mark_enrollment(self) -> None:
        staged = self._stage_generation()
        self._write_enrollment()
        cfg = self._write_config(staged)
        proc = self._run_tick(cfg)
        self.assertEqual(proc.returncode, 0, proc.stderr)  # empty outbox is a noop
        # production dispatch is unavailable: the legacy-blocking marker is NOT published
        self.assertFalse((self.composer_state / cr.MANAGED_ENROLLED_MARKER_NAME).exists())

    def test_manifest_used_as_config_is_refused(self) -> None:
        staged = self._stage_generation()
        tick_mod = _load_managed_tick_module()
        as_config = self.config_dir / "composer-managed.json"
        shutil.copyfile(staged.generation_dir / "MANIFEST.json", as_config)
        as_config.chmod(0o600)
        proc = self._run_tick(as_config)
        self.assertEqual(proc.returncode, tick_mod.EXIT_PIN_ERROR)
        self.assertEqual(proc.stderr.strip(), tick_mod.DIAG_CONFIG_INVALID)

    def test_config_must_be_a_trusted_private_file(self) -> None:
        staged = self._stage_generation()
        tick_mod = _load_managed_tick_module()
        good = self._write_config(staged)
        self.assertEqual(self._run_tick(good).returncode, 0)

        def refused(proc) -> bool:
            return (proc.returncode == tick_mod.EXIT_PIN_ERROR
                    and proc.stderr.strip() == tick_mod.DIAG_CONFIG_INVALID)

        good.chmod(0o660)
        self.assertTrue(refused(self._run_tick(good)), "group-writable config")
        good.chmod(0o604)
        self.assertTrue(refused(self._run_tick(good)), "world-readable config")
        good.chmod(0o600)

        link = self.config_dir / "link.json"
        link.symlink_to(good)
        self.assertTrue(refused(self._run_tick(link)), "symlinked config")

        os.chmod(self.config_dir, 0o770)
        self.assertTrue(refused(self._run_tick(good)), "group-writable ancestor")
        os.chmod(self.config_dir, 0o700)

        outside = self.base / "outside-config.json"
        shutil.copyfile(good, outside)
        outside.chmod(0o600)
        self.assertTrue(refused(self._run_tick(outside)), "config outside $HOME")

        dup = self._write_private(
            self.config_dir / "dup.json",
            '{"config_schema": "%s", "config_schema": "%s", "generation_dir": "/x"}' % (CONFIG_SCHEMA, CONFIG_SCHEMA),
        )
        self.assertTrue(refused(self._run_tick(dup)), "duplicate keys")
        unknown = self._write_config(staged, path=self.config_dir / "unknown.json", extra_key="x")
        self.assertTrue(refused(self._run_tick(unknown)), "unknown keys")

    def test_swapping_a_module_after_verification_cannot_change_executed_code(self) -> None:
        staged = self._stage_generation()
        proc = subprocess.run(
            [sys.executable, "-I", "-B", "-c", _FINDER_SCRIPT, str(MANAGED_TICK_PATH),
             str(staged.generation_dir), staged.package_digest, "swap", ""],
            env={"HOME": str(self.home), "PATH": os.environ.get("PATH", "")},
            cwd=str(self.base), capture_output=True, text=True, check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        out = json.loads(proc.stdout)
        self.assertTrue(out["has_load"], "verified bytes executed, not the swapped file")
        self.assertIn("SWAPPED", (staged.generation_dir / "tools/swarmharness/swarmconfig.py").read_text())

    def test_finder_refuses_unverified_names_and_flat_fallbacks(self) -> None:
        staged = self._stage_generation()
        poison = self.base / "poison"
        (poison / "tools/swarmharness").mkdir(parents=True)
        (poison / "tools/__init__.py").write_text("")
        (poison / "tools/swarmharness/not_in_closed_set.py").write_text("")
        (poison / "tools/other.py").write_text("")
        (poison / "brain_observations.py").write_text("raise RuntimeError('FLAT')\n")
        proc = subprocess.run(
            [sys.executable, "-I", "-B", "-c", _FINDER_SCRIPT, str(MANAGED_TICK_PATH),
             str(staged.generation_dir), staged.package_digest, "poison", str(poison)],
            env={"HOME": str(self.home), "PATH": os.environ.get("PATH", "")},
            cwd=str(self.base), capture_output=True, text=True, check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        out = json.loads(proc.stdout)
        self.assertEqual(out["brain_observations"], "refused")
        self.assertEqual(out["tools.swarmharness.not_in_closed_set"], "refused")
        self.assertEqual(out["tools.other"], "refused")
        self.assertTrue(out["origin"].startswith("<verified:"))

    def test_ambient_pythonpath_and_cwd_modules_are_ignored(self) -> None:
        staged = self._stage_generation()
        cfg = self._write_config(staged)
        poison = self.base / "poison2"
        (poison / "tools").mkdir(parents=True)
        sentinel = poison / "EXECUTED"
        body = f"open({str(sentinel)!r}, 'w').write('x')\n"
        (poison / "tools/__init__.py").write_text(body)
        (poison / "brain_observations.py").write_text(body)
        (poison / "composer_review.py").write_text(body)
        proc = self._run_tick(cfg, extra_env={"PYTHONPATH": str(poison)}, cwd=poison)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertFalse(sentinel.exists(), "ambient code executed")

    def test_extra_missing_or_altered_module_holds_before_any_import(self) -> None:
        tick_mod = _load_managed_tick_module()
        staged = self._stage_generation()
        cfg = self._write_config(staged)
        pkg = staged.generation_dir / "tools" / "swarmharness"
        os.chmod(pkg, 0o755)

        extra = pkg / "extra_module.py"
        extra.write_text("x = 1\n")
        proc = self._run_tick(cfg)
        self.assertEqual((proc.returncode, proc.stderr.strip()),
                         (tick_mod.EXIT_PIN_ERROR, tick_mod.DIAG_GENERATION_UNVERIFIED))
        extra.unlink()

        victim = pkg / "swarmconfig.py"
        original = victim.read_bytes()
        os.chmod(victim, 0o644)
        victim.write_bytes(original + b"# altered\n")
        proc = self._run_tick(cfg)
        self.assertEqual((proc.returncode, proc.stderr.strip()),
                         (tick_mod.EXIT_PIN_ERROR, tick_mod.DIAG_PIN_MISMATCH))
        victim.write_bytes(original)

        victim.unlink()
        proc = self._run_tick(cfg)
        self.assertEqual((proc.returncode, proc.stderr.strip()),
                         (tick_mod.EXIT_PIN_ERROR, tick_mod.DIAG_GENERATION_UNVERIFIED))

    def test_pin_over_a_noncanonical_module_set_holds(self) -> None:
        """A self-consistent manifest naming a smaller module set is refused: the
        closed set is embedded in the bootstrap, not read from the generation."""
        tick_mod = _load_managed_tick_module()
        staged = self._stage_generation()
        gen = staged.generation_dir
        manifest = json.loads((gen / "MANIFEST.json").read_text())
        del manifest["modules"]["worker_entry.py"]
        manifest["package_digest"] = tick_mod._compute_package_digest(
            manifest["layout"], manifest["modules"], manifest["provenance"]["tick_sha256"])
        os.chmod(gen, 0o755)
        os.chmod(gen / "MANIFEST.json", 0o644)
        (gen / "MANIFEST.json").write_text(json.dumps(manifest))
        os.chmod(gen / "tools" / "swarmharness", 0o755)
        (gen / "tools" / "swarmharness" / "worker_entry.py").unlink()
        cfg = self._write_config(staged, expected_digest=manifest["package_digest"])
        proc = self._run_tick(cfg)
        self.assertEqual((proc.returncode, proc.stderr.strip()),
                         (tick_mod.EXIT_PIN_ERROR, tick_mod.DIAG_GENERATION_UNVERIFIED))

    def test_embedded_closed_set_and_initializers_match_the_stager(self) -> None:
        tick_mod = _load_managed_tick_module()
        self.assertEqual(tick_mod.CLOSED_MODULE_SET, smc.CLOSED_MODULE_SET)
        self.assertEqual(len(tick_mod.CLOSED_MODULE_SET), 24)
        self.assertEqual(tick_mod._TOOLS_INIT_BYTES, smc._TOOLS_INIT_BYTES)
        self.assertEqual(tick_mod._SWARMHARNESS_INIT_BYTES, smc._SWARMHARNESS_INIT_BYTES)

    def test_refusal_diagnostics_are_fixed_codes_only(self) -> None:
        tick_mod = _load_managed_tick_module()
        token = "SECRET-NAME-8d3f1c"
        # unreadable / malformed config whose path and content carry a token
        bad = self._write_private(self.config_dir / f"{token}.json", '{"config_schema": "%s", ' % token)
        proc = self._run_tick(bad)
        self.assertEqual(proc.stderr.strip(), tick_mod.DIAG_CONFIG_INVALID)
        missing = self._run_tick(self.config_dir / f"{token}-absent.json")
        self.assertEqual(missing.stderr.strip(), tick_mod.DIAG_CONFIG_INVALID)
        # generation path carrying the token
        cfg = self._write_config(
            None, generation_dir=str(self.base / token), expected_digest="a" * 64)
        gen = self._run_tick(cfg)
        self.assertEqual(gen.stderr.strip(), tick_mod.DIAG_GENERATION_UNVERIFIED)
        for result in (proc, missing, gen):
            self.assertNotIn(token, result.stderr + result.stdout)
            self.assertTrue(result.stderr.startswith("managed-tick-refused:"))
            self.assertEqual(len(result.stderr.strip().splitlines()), 1)


class LegacyCoexistenceTests(_CallsiteBase):
    def test_managed_tick_refuses_while_a_legacy_lock_holder_is_active(self) -> None:
        staged = self._stage_generation()
        tick_mod = _load_managed_tick_module()
        cfg = self._write_config(staged)
        with open(self.composer_state / cr.LEGACY_LOCK_NAME, "a+") as holder:
            fcntl.flock(holder, fcntl.LOCK_EX | fcntl.LOCK_NB)
            proc = self._run_tick(cfg)
        self.assertEqual((proc.returncode, proc.stderr.strip()),
                         (tick_mod.EXIT_LEGACY_ACTIVE, tick_mod.DIAG_LEGACY_ACTIVE))
        self.assertFalse((self.composer_state / cr.MANAGED_ENROLLED_MARKER_NAME).exists())
        self.assertEqual(self._run_tick(cfg).returncode, 0)

    def test_managed_tick_refuses_while_the_legacy_timer_marker_exists(self) -> None:
        staged = self._stage_generation()
        tick_mod = _load_managed_tick_module()
        cfg = self._write_config(staged)
        marker = self.composer_state / cr.LEGACY_TIMER_MARKER_NAME
        marker.write_text("armed\n")
        proc = self._run_tick(cfg)
        self.assertEqual((proc.returncode, proc.stderr.strip()),
                         (tick_mod.EXIT_LEGACY_ACTIVE, tick_mod.DIAG_LEGACY_ACTIVE))
        marker.unlink()
        # the installed legacy systemd timer's enablement link counts for the default state
        wants = self.home / ".config/systemd/user/timers.target.wants"
        wants.mkdir(parents=True)
        (wants / cr.LEGACY_TIMER_UNIT).symlink_to("../composer-tick.timer")
        proc = self._run_tick(cfg)
        self.assertEqual(proc.returncode, tick_mod.EXIT_LEGACY_ACTIVE)

    def test_managed_review_main_holds_when_legacy_is_active(self) -> None:
        self._patch_review_env()
        (self.composer_state / cr.LEGACY_TIMER_MARKER_NAME).write_text("armed\n")
        runner = mock.Mock(side_effect=AssertionError("dispatch reached"))
        self.assertEqual(cr.main(managed_review=runner), 2)
        runner.assert_not_called()
        self.assertEqual(cr._emit.call_args[0][0]["status"], "hold:legacy-review-active")

    def test_legacy_tick_refuses_once_a_managed_enrollment_marker_exists(self) -> None:
        self._patch_review_env()
        self._write_enrollment()
        runner = cme.build_managed_runner({"enrollment_path": str(self.enrollment_path)},
                                          dependencies=self._ready_deps())
        self.assertIsInstance(runner, cmr.ManagedComposerRunner)
        self.assertTrue(cr.managed_enrolled())
        # the legacy (direct) entry now refuses; resolve_transport would raise
        self.assertEqual(cr.main(), 2)
        self.assertEqual(cr._emit.call_args[0][0]["status"], "hold:managed-enrolled-legacy-refused")
        self.assertFalse(cr.MARKER.exists())

    def test_direct_review_holds_the_legacy_presence_lock_while_it_runs(self) -> None:
        self._patch_review_env()
        seen = {}

        def probe(host, managed_review=None, receipt_authority=None):
            seen["held"] = cr._legacy_lock_held()
            return 0

        with mock.patch.object(cr, "_dispatch", side_effect=probe):
            self.assertEqual(cr.main(), 0)
        self.assertTrue(seen["held"])
        self.assertFalse(cr._legacy_lock_held())

    def test_spec_orders_legacy_quiescence_before_enabling_managed_review(self) -> None:
        spec = (REPO_ROOT / "docs/spec-composer-managed-callsite.md").read_text(encoding="utf-8")
        quiesce = spec.index("Quiesce legacy")
        enable = spec.index("Enable managed timer")
        self.assertLess(quiesce, enable)
        self.assertIn(cr.LEGACY_TIMER_UNIT, spec)


class EnrollmentTests(_CallsiteBase):
    def _runner(self, deps=None):
        # these enrollments use the LOCAL lease form, which only the test seam admits
        # (the installed path refuses it: see test_composer_managed_assembly)
        deps = deps or cme.ManagedDependencies(allow_local_lease_authority=True)
        return cme.build_managed_runner({"enrollment_path": str(self.enrollment_path)},
                                        dependencies=deps)

    def _assert_hold(self, runner, code: str, reason: str) -> None:
        self.assertIsInstance(runner, cme.UnavailableManagedRunner)
        self.assertEqual((runner.hold_code, runner.reason), (code, reason))

    def test_no_enrollment_holds_managed_not_enrolled_without_dispatch(self) -> None:
        self._patch_review_env()
        runner = self._runner()
        self._assert_hold(runner, "managed_not_enrolled", "enrollment_absent")
        self.assertEqual(cr.main(managed_review=runner), 2)
        self.assertEqual(cr._emit.call_args[0][0]["status"], "hold:managed_not_enrolled")
        self.assertFalse(cr.MARKER.exists())
        self.assertFalse(cr.managed_enrolled())

    def test_non_private_lease_authority_holds_managed_not_enrolled(self) -> None:
        self.lease_path.chmod(0o644)
        self._write_enrollment()
        self._assert_hold(self._runner(), "managed_not_enrolled", "lease_authority_not_private")

    def test_unqualified_harness_enrollment_holds_activation_route_unqualified(self) -> None:
        self._patch_review_env(harness="claude")
        self._write_enrollment(route_harness="claude", producer_code="claude_ro",
                               qualified_producers={"claude": "claude_ro"})
        runner = self._runner()
        self.assertIsInstance(runner, cme.UnavailableManagedRunner)
        self.assertEqual(runner.hold_code, "activation_route_unqualified")
        self.assertEqual(cr.main(managed_review=runner), 2)
        self.assertEqual(cr._emit.call_args[0][0]["status"], "hold:activation_route_unqualified")
        self.assertFalse(cr.MARKER.exists())

    def test_missing_or_wrong_qualification_decision_is_unqualified(self) -> None:
        for decision in (None, {}, {"codex": "other_ro"}, {"antigravity": "codex_ro"}, ["codex"]):
            with self.subTest(decision=decision):
                self._write_enrollment(qualified_producers=decision)
                runner = self._runner()
                self.assertIsInstance(runner, cme.UnavailableManagedRunner)
                self.assertEqual(runner.hold_code, "activation_route_unqualified")
        self.assertFalse(cr.managed_enrolled())

    def test_enrollment_is_read_through_a_trusted_nofollow_traversal(self) -> None:
        real = self._write_enrollment()
        link = self.config_dir / "enrollment-link.json"
        link.symlink_to(real)
        runner = cme.build_managed_runner({"enrollment_path": str(link)})
        self._assert_hold(runner, "managed_not_enrolled", "enrollment_unreadable")

        real.chmod(0o660)
        self._assert_hold(self._runner(), "managed_not_enrolled", "enrollment_not_private")
        real.chmod(0o600)

        os.chmod(self.config_dir, 0o777)
        self._assert_hold(self._runner(), "managed_not_enrolled", "enrollment_ancestor_untrusted")
        os.chmod(self.config_dir, 0o700)

        outside = self.base / "outside-enrollment.json"
        shutil.copyfile(real, outside)
        outside.chmod(0o600)
        runner = cme.build_managed_runner({"enrollment_path": str(outside)})
        self._assert_hold(runner, "managed_not_enrolled", "enrollment_outside_home")
        self.assertIsInstance(self._runner(self._ready_deps()), cmr.ManagedComposerRunner)

    def test_enrollment_schema_is_strict(self) -> None:
        self._write_private(self.enrollment_path, json.dumps(self._enrollment_data()).replace(
            '"enabled": true', '"enabled": true, "enabled": false'))
        self._assert_hold(self._runner(), "managed_not_enrolled", "enrollment_malformed")
        self._write_enrollment(extra_authority="x")
        self._assert_hold(self._runner(), "managed_not_enrolled", "enrollment_unknown_keys")
        for bad_policy in (
            {"mode": "permissive", "require_plan_binding": True},
            {"mode": "strict", "require_plan_binding": False},
            {"mode": "strict", "require_plan_binding": True, "unknown": 1},
            {"mode": "strict", "require_plan_binding": True, "allowed_executables": ["relative"]},
            {"mode": "strict", "require_plan_binding": True, "allowed_executables": []},
            {"mode": "strict", "require_plan_binding": True},
            {"mode": "strict"},
            {"anything": "goes"},
        ):
            with self.subTest(policy=bad_policy):
                self._write_enrollment(authorizer_policy=bad_policy)
                self._assert_hold(self._runner(), "managed_not_enrolled",
                                  "enrollment_invalid_authorizer_policy")
        self._write_enrollment(schema_version=True)
        self._assert_hold(self._runner(), "managed_not_enrolled", "unsupported_enrollment_schema")

    def test_lease_authority_is_under_a_trusted_local_state_root(self) -> None:
        self._write_enrollment()
        with mock.patch.object(cme, "_filesystem_magic", return_value=0x6969):
            self._assert_hold(self._runner(), "managed_not_enrolled", "lease_authority_not_local_filesystem")
        with mock.patch.object(cme, "_filesystem_magic", return_value=None):
            self._assert_hold(self._runner(), "managed_not_enrolled", "lease_authority_filesystem_unverified")
        os.chmod(self.private_dir, 0o750)
        self._assert_hold(self._runner(), "managed_not_enrolled", "lease_authority_parent_not_private")
        os.chmod(self.private_dir, 0o700)
        elsewhere = self.base / "elsewhere.sqlite"
        elsewhere.write_bytes(b"")
        elsewhere.chmod(0o600)
        self._write_enrollment(lease_authority_path=str(elsewhere))
        self._assert_hold(self._runner(), "managed_not_enrolled", "lease_authority_outside_home")
        link = self.private_dir / "link.sqlite"
        link.symlink_to(self.lease_path)
        self._write_enrollment(lease_authority_path=str(link))
        self._assert_hold(self._runner(), "managed_not_enrolled", "lease_authority_unreadable")

    def test_runner_binds_the_enrolled_lease_identity_and_policy_authorizer(self) -> None:
        self._write_enrollment()
        runner = self._runner(self._ready_deps())
        self.assertIsInstance(runner, cmr.ManagedComposerRunner)
        st = os.stat(self.lease_path)
        self.assertEqual((runner.lease_authority.dev, runner.lease_authority.ino), (st.st_dev, st.st_ino))
        self.assertTrue(runner.lease_authority.still_bound())
        self.assertTrue(callable(runner.authorizer))
        registration = runner.qualified_producers["codex"]
        self.assertIsInstance(registration, cmr.QualifiedProducerRegistration)
        self.assertEqual(registration.producer_code, "codex_ro")
        self.assertEqual(registration.instance_id, runner_tests._STACK_REGISTRATION.instance_id)
        self.assertTrue(registration.verify_live_objects())

    def test_production_mode_refuses_injected_callbacks(self) -> None:
        self._write_enrollment()
        for key in ("prepare", "native_decoder", "qualified_producers", "authorize",
                    "lease_release", "admission"):
            with self.subTest(key=key):
                runner = cme.build_managed_runner(
                    {"enrollment_path": str(self.enrollment_path), key: lambda *_a, **_k: True})
                self._assert_hold(runner, "managed_not_enrolled", "injected_dependency_refused")

    def test_production_without_dispatch_assembly_is_one_typed_hold_and_no_marker(self) -> None:
        self._patch_review_env()
        self._write_enrollment()
        local = dict(allow_local_lease_authority=True)
        for deps in (None, cme.ManagedDependencies(**local),
                     cme.ManagedDependencies(prepare=lambda _r: {}, **local),
                     cme.ManagedDependencies(native_decoder=lambda _b: None, **local),
                     cme.ManagedDependencies(prepare=lambda _r: {}, native_decoder=lambda _b: None,
                                             **local),
                     cme.ManagedDependencies(prepare=lambda _r: {}, native_decoder=lambda _b: None,
                                             producer=runner_tests._STACK_PRODUCER, **local)):
            with self.subTest(deps=deps):
                runner = self._runner(deps)
                self._assert_hold(runner, "managed_dispatch_unavailable", "dispatch_assembly_unavailable")
        self.assertFalse(hasattr(cme, "_unavailable_prepare"))
        runner = self._runner()
        self.assertEqual(cr.main(managed_review=runner), 2)
        # the legacy-blocking enrollment marker is published only once dispatch is ready
        self.assertFalse(cr.managed_enrolled())
        self.assertFalse(cr.MARKER.exists())
        last = cr._emit.call_args[0][0]
        self.assertEqual(last["status"], "hold:managed_dispatch_unavailable")
        self.assertEqual(last["detail"], "reason=dispatch_assembly_unavailable")
        # readiness proven (both dependencies present) -> the marker is published
        self.assertIsInstance(self._runner(self._ready_deps()), cmr.ManagedComposerRunner)
        self.assertTrue(cr.managed_enrolled())

    def test_policy_authorizer_decides_from_the_enrolled_policy(self) -> None:
        auth = cme.build_policy_authorizer(
            {"mode": "strict", "require_plan_binding": True,
             "allowed_executables": [os.path.realpath(sys.executable)]}, "codex")
        plan = {"route": {"harness": "codex"}, "argv": [os.path.realpath(sys.executable), "x"], "env": {}, "cwd": "/w",
                "job_id": "j", "attempt_id": "a"}
        self.assertTrue(auth(plan, {}))
        self.assertFalse(auth({**plan, "argv": ["/usr/bin/other-nonexistent"]}, {}))
        self.assertFalse(auth({**plan, "route": {"harness": "claude"}}, {}))
        self.assertFalse(auth({**plan, "attempt_id": ""}, {}))
        self.assertFalse(auth({}, {}))

    def test_full_dispatch_uses_enrolled_lease_and_policy_and_refuses_substitutes(self) -> None:
        rt = runner_tests.ComposerManagedRunnerTests("test_verified_exit_real_child_releases_exactly_once")
        rt.setUp()
        self.addCleanup(rt.doCleanups)
        # the fixture's own state tree is this test's trusted $HOME
        os.chmod(rt.worker.base, 0o700)
        os.environ["HOME"] = str(rt.worker.base)
        req = rt._request("callsite-ok")
        ctx = rt._prepare_context(req)
        # the enrolled dispatch root is the evidence root the dispatcher is built on
        # (its operations live under <root>/ops): the runner refuses any other layout
        evidence_root = ctx["dispatcher"].root.parent
        self.assertEqual(ctx["dispatcher"].root, evidence_root / "ops")
        lease_file = Path(rt.last_lease.authority_path)
        lease_file.chmod(0o600)

        def bind_store() -> None:
            st_now = os.stat(lease_file)
            rt.last_lease.bind_identity((st_now.st_dev, st_now.st_ino))

        enrollment = rt.worker.base / "enrollment.json"
        self._write_enrollment(enrollment, lease_authority_path=str(lease_file),
                               dispatch_root=str(evidence_root))

        def deps(context):
            return cme.ManagedDependencies(prepare=lambda _req: dict(context),
                                           native_decoder=rt._decode_native,
                                           producer=runner_tests._STACK_PRODUCER,
                                           verifier=runner_tests._STACK_VERIFIER,
                                           allow_local_lease_authority=True)

        # a lease store that does not carry the enrolled identity is refused
        ctx_unbound = {k: v for k, v in ctx.items() if k != "authorize"}
        runner = cme.build_managed_runner({"enrollment_path": str(enrollment)},
                                          dependencies=deps(ctx_unbound))
        with self.assertRaises(cmr.ManagedRunnerHold) as raised:
            runner(req)
        self.assertEqual(raised.exception.detail["reason"], "lease_authority_mismatch")
        bind_store()

        # an injected authorizer is refused in production mode
        runner = cme.build_managed_runner({"enrollment_path": str(enrollment)}, dependencies=deps(ctx))
        self.assertIsInstance(runner, cmr.ManagedComposerRunner)
        with self.assertRaises(cmr.ManagedRunnerHold) as raised:
            runner(req)
        self.assertEqual(raised.exception.detail["reason"], "injected_authorizer_refused")

        # a lease store on a DIFFERENT database than the enrolled one is refused
        other = rt.worker.base / "other-lease.sqlite"
        shutil.copyfile(lease_file, other)
        other.chmod(0o600)
        self._write_enrollment(enrollment, lease_authority_path=str(other),
                               dispatch_root=str(evidence_root))
        ctx_ok = {k: v for k, v in ctx.items() if k != "authorize"}
        runner = cme.build_managed_runner({"enrollment_path": str(enrollment)}, dependencies=deps(ctx_ok))
        with self.assertRaises(cmr.ManagedRunnerHold) as raised:
            runner(req)
        self.assertEqual(raised.exception.detail["reason"], "lease_authority_mismatch")

        # the enrolled database is replaced after enrollment: identity no longer matches
        self._write_enrollment(enrollment, lease_authority_path=str(lease_file),
                               dispatch_root=str(evidence_root))
        runner = cme.build_managed_runner({"enrollment_path": str(enrollment)}, dependencies=deps(ctx_ok))
        swapped = rt.worker.base / "swapped.sqlite"
        shutil.copyfile(lease_file, swapped)
        swapped.chmod(0o600)
        os.replace(swapped, lease_file)
        with self.assertRaises(cmr.ManagedRunnerHold) as raised:
            runner(req)
        self.assertEqual(raised.exception.detail["reason"], "lease_authority_mismatch")
        bind_store()

        # re-enrolling binds the replaced database's identity; the exact enrolled
        # authority and policy now carry a real dispatch to a verified release
        runner = cme.build_managed_runner({"enrollment_path": str(enrollment)}, dependencies=deps(ctx_ok))
        self.assertIsInstance(runner, cmr.ManagedComposerRunner)
        result = runner(req)
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.request_sha256, req.digest)


class _ManagedRunBase(_CallsiteBase):
    """Managed runs against fixture runners. The lane requires a controller-pinned
    receipt authority beside the runner, so every run here wraps its runner in the
    lane's pinned fixture runner and fixture authority (digest-shaped receipts)."""

    @staticmethod
    def _result(request, body: bytes):
        att = cr.br.Attestation("codex_turn_context", "example-model-1", "high")
        receipt = cr.ManagedNativeReceipt("native-session-1", "example-account", "example-host", att)
        term_digest = hashlib.sha256(f"term:{request.digest}".encode()).hexdigest()
        terminal = cr.ManagedTerminalReceipt(
            terminal_digest=term_digest,
            journal_digest=hashlib.sha256(b"journal").hexdigest(),
            invocation_sha256=hashlib.sha256(b"invocation").hexdigest(),
            child_exit_sha256=hashlib.sha256(b"exit").hexdigest(),
            start_receipt_sha256=hashlib.sha256(b"start").hexdigest(),
            job_id="fixture-job", attempt_id="fixture-attempt", operation_id="fixture-op",
            lease_state="released", lease_terminal_ref=term_digest)
        return cr.ManagedReviewResult(request.digest, 0, body, receipt, terminal)

    @staticmethod
    def _managed_main(runner):
        pinned = dispatch_tests._PinnedFixtureRunner(runner)
        return cr.main(managed_review=pinned,
                       receipt_authority=dispatch_tests._FixtureAuthority(pinned))

    def _stub_runner(self, reason: str = "more independent observations required"):
        ident = cr.proposal_identity(self.proposal)

        def runner(request):
            body = (f"VERDICT {ident} defer - {reason}\n"
                    f"BATCH {request.batch} reviewed=1 accepts=0 rebut=0 defers=1\n").encode()
            return self._result(request, body)

        return runner

    def _batch_dir(self, state: Path) -> Path:
        batch, _entries = cr.build_batch([self.proposal])
        return state / "reviews" / f"batch-{batch}"

    def _fresh_run(self, name: str, *, fail_at: int | None = None, fail_from: int | None = None,
                   runner=None, select=None, pre=None, extra_patches=()):
        state = self.base / name
        state.mkdir(mode=0o700)
        fsynced: list[str] = []
        real_fsync = os.fsync
        calls = {"n": 0}

        def recording_fsync(fd):
            calls["n"] += 1
            try:
                target = os.readlink(f"/proc/self/fd/{fd}")
            except OSError:
                target = "?"
            fsynced.append(target)
            if fail_at is not None and calls["n"] == fail_at:
                raise OSError(5, "injected fsync failure")
            if fail_from is not None and calls["n"] >= fail_from:
                raise OSError(5, "injected persistent fsync failure")
            return real_fsync(fd)

        fields = {
            "STATE": state, "OUTBOX": state / "outbox.jsonl", "MARKER": state / "dispatch.json",
            "REVIEWS": state / "reviews", "LOCK": state / "lock", "ATTEMPTS": state / "attempts.json",
            "HOLDS": state / "holds.jsonl", "LEDGER": state / "route.json",
            "OBSERVATIONS": state / "observations.jsonl", "NEEDS": state / "needs.json",
            "CURSORS": state / "cursors.json",
        }
        with ExitStack() as stack:
            stack.enter_context(mock.patch.multiple(cr, **fields))
            stack.enter_context(mock.patch.object(cr, "host_id", return_value="example-host"))
            if select is None:
                stack.enter_context(
                    mock.patch.object(cr, "select_route", return_value=(self.selection, {}, 1)))
            else:
                stack.enter_context(mock.patch.object(cr, "select_route", side_effect=select))
            board = stack.enter_context(
                mock.patch.object(cr, "post_board", return_value="fixture"))
            emit = stack.enter_context(mock.patch.object(cr, "_emit"))
            stack.enter_context(mock.patch.object(cr, "resolve_transport", side_effect=AssertionError("direct")))
            for patch in extra_patches:
                stack.enter_context(patch)
            cr.OUTBOX.write_bytes(json.dumps(self.proposal).encode("utf-8") + b"\n")
            if pre is not None:
                pre(state)
            stack.enter_context(mock.patch.object(cr.os, "fsync", side_effect=recording_fsync))
            rc = self._managed_main(runner or self._stub_runner())
            marker = cr.read_marker()
        self.last_board = board
        self.last_emit = emit
        return rc, [c[0][0] for c in emit.call_args_list], marker, fsynced, state


class DurableVerdictCommitTests(_ManagedRunBase):
    def test_verdict_artifacts_and_marker_are_fsynced_and_renamed_before_advisory_ok(self) -> None:
        rc, emitted, marker, fsynced, state = self._fresh_run("clean")
        self.assertEqual(rc, 0)
        self.assertEqual(emitted[-1]["review"], "advisory-ok")
        self.assertEqual(marker["status"], "advisory-ok")
        names = [Path(p).name for p in fsynced]

        def first(prefix: str) -> int:
            return next(i for i, name in enumerate(names)
                        if name.startswith(prefix) and name.endswith(".tmp"))

        md, js, mk = first(".verdict.md."), first(".verdict.json."), first(".dispatch.json.")
        self.assertLess(md, js)
        self.assertLess(js, mk)
        # the marker's directory entry is made durable too (a directory fsync after it)
        self.assertTrue(any(Path(p).is_dir() for p in fsynced[mk:]))
        evidence = next((state / "reviews").iterdir()) / "private-evidence"
        self.assertTrue((evidence / "verdict.json").exists())
        self.assertTrue((evidence / "verdict.md").exists())
        self.assertFalse((evidence.parent / "verdict.md").exists(), "payload outside private evidence")

    def test_any_injected_fsync_failure_prevents_advisory_ok(self) -> None:
        _rc, _emitted, _marker, fsynced, _state = self._fresh_run("count")
        self.assertGreaterEqual(len(fsynced), 6)
        for index in range(1, len(fsynced) + 1):
            with self.subTest(fail_at=index):
                rc, emitted, marker, _f, _s = self._fresh_run(f"fail-{index}", fail_at=index)
                self.assertNotEqual(rc, 0)
                self.assertTrue(all(row.get("review") != "advisory-ok" for row in emitted), emitted)
                # even the final directory fsync, after the marker rename, must not
                # leave an advisory-ok marker the next review could trust
                self.assertNotEqual(marker.get("status"), "advisory-ok")



class Round3ManagedRunTests(_ManagedRunBase):
    """B5 temp files, item 13 durability chain, item 12 fixed-code diagnostics."""

    SECRET = "SECRET-TOKEN-4f9a"

    def test_verdict_temp_files_are_exclusive_random_private_and_never_follow_links(self) -> None:
        victim = self.base / "victim.txt"
        victim.write_text("original")

        def plant(state: Path) -> None:
            batch_dir = self._batch_dir(state)
            batch_dir.mkdir(parents=True)
            for name in ("verdict.md.tmp", "verdict.json.tmp", "dispatch.json.tmp"):
                (batch_dir / name).symlink_to(victim)
            (state / "dispatch.json.tmp").symlink_to(victim)

        rc, emitted, marker, fsynced, state = self._fresh_run("links", pre=plant)
        self.assertEqual(rc, 0, emitted)
        self.assertEqual(victim.read_text(), "original", "a planted link was followed")
        batch_dir = self._batch_dir(state)
        self.assertEqual(oct(batch_dir.stat().st_mode & 0o777), oct(0o700))
        evidence_dir = batch_dir / "private-evidence"
        self.assertEqual(oct(evidence_dir.stat().st_mode & 0o777), oct(0o700))
        for artifact in (evidence_dir / "verdict.md", evidence_dir / "verdict.json",
                         state / "dispatch.json"):
            self.assertEqual(oct(artifact.stat().st_mode & 0o777), oct(0o600), artifact.name)
        temps = [Path(p).name for p in fsynced if p.endswith(".tmp")]
        self.assertTrue(temps)
        for name in temps:
            self.assertRegex(name, r"^\.[A-Za-z0-9._-]+\.[0-9a-f]{16}\.tmp$")
        _rc, _e, _m, fsynced2, _s = self._fresh_run("links2")
        self.assertFalse(set(temps) & {Path(p).name for p in fsynced2 if p.endswith(".tmp")},
                         "temp names must be random per write")

    def test_temp_creation_is_exclusive_and_a_failed_write_leaves_no_temp_file(self) -> None:
        fixed = "0123456789abcdef"
        names = []

        def plant(state: Path) -> None:
            batch_dir = self._batch_dir(state)
            (batch_dir / "private-evidence").mkdir(parents=True, mode=0o700)
            squatter = batch_dir / "private-evidence" / f".verdict.md.{fixed}.tmp"
            squatter.write_text("squatter")
            names.append(squatter)

        rc, emitted, _marker, _f, state = self._fresh_run(
            "excl", pre=plant,
            extra_patches=[mock.patch.object(cr.secrets, "token_hex", return_value=fixed)])
        self.assertEqual(rc, 2)
        self.assertEqual(emitted[-1]["status"], "hold:storage-failure")
        self.assertEqual(names[0].read_text(), "squatter", "O_EXCL must not reuse an existing temp")
        self.assertFalse((self._batch_dir(state) / "private-evidence" / "verdict.md").exists())
        self.assertFalse((self._batch_dir(state) / "verdict.md").exists())

        # any fsync failure removes this write's temp file
        _rc, _e, _m, fsynced, _s = self._fresh_run("count")
        for index in range(1, len(fsynced) + 1):
            with self.subTest(fail_at=index):
                _rc, _e, _m, _f, st = self._fresh_run(f"clean-{index}", fail_at=index)
                leftovers = [p.name for d in (st, self._batch_dir(st),
                                              self._batch_dir(st) / "private-evidence") if d.exists()
                             for p in d.iterdir() if p.name.endswith(".tmp")]
                self.assertEqual(leftovers, [])

    def test_batch_directory_chain_is_fsynced_before_the_first_verdict_write(self) -> None:
        _rc, _e, _m, fsynced, state = self._fresh_run("chain")
        names = [Path(p).name for p in fsynced]
        first_verdict = next(i for i, n in enumerate(names) if n.startswith(".verdict.md."))
        before = [Path(p) for p in fsynced[:first_verdict]]
        # the entry linking `reviews` (state dir) and the batch dir (reviews dir)
        self.assertIn(state, before, "state directory entry for reviews/ not synced")
        self.assertIn(state / "reviews", before, "reviews directory entry for the batch not synced")
        self.assertIn(self._batch_dir(state), before)

    def test_a_marker_that_may_not_be_durable_is_retracted_even_under_persistent_failure(self) -> None:
        _rc, _e, _m, fsynced, _s = self._fresh_run("count2")
        marker_index = max(i for i, p in enumerate(fsynced, 1)
                           if Path(p).name.startswith(".dispatch.json."))
        for label, kwargs in (("single-final", {"fail_at": len(fsynced)}),
                              ("persistent-from-marker", {"fail_from": marker_index + 1})):
            with self.subTest(label):
                rc, emitted, marker, _f, state = self._fresh_run(f"retract-{label}", **kwargs)
                self.assertNotEqual(rc, 0)
                self.assertNotEqual(marker.get("status"), "advisory-ok", marker)
                self.assertTrue(all(row.get("review") != "advisory-ok" for row in emitted))

    def test_marker_retraction_makes_the_next_tick_review_again(self) -> None:
        _rc, _e, _m, fsynced, _s = self._fresh_run("again-1")
        # the final directory fsync fails after the marker rename
        total = len(fsynced)
        _rc, _e, marker, _f, st = self._fresh_run("again-2", fail_at=total)
        self.assertNotEqual(marker.get("status"), "advisory-ok")
        with ExitStack() as stack:
            stack.enter_context(mock.patch.multiple(cr, STATE=st, OUTBOX=st / "outbox.jsonl",
                                                    MARKER=st / "dispatch.json", REVIEWS=st / "reviews",
                                                    LOCK=st / "lock", ATTEMPTS=st / "attempts.json",
                                                    HOLDS=st / "holds.jsonl", LEDGER=st / "route.json"))
            stack.enter_context(mock.patch.object(cr, "host_id", return_value="example-host"))
            stack.enter_context(mock.patch.object(cr, "select_route",
                                                  return_value=(self.selection, {}, 1)))
            stack.enter_context(mock.patch.object(cr, "post_board", return_value="fixture"))
            stack.enter_context(mock.patch.object(cr, "cooldown_active", return_value=None))
            emit = stack.enter_context(mock.patch.object(cr, "_emit"))
            # the retracted marker no longer short-circuits the batch as reviewed: the
            # next tick reaches the managed path (and stops at the failed run's intent)
            self.assertEqual(self._managed_main(self._stub_runner()), 2)
            self.assertEqual(emit.call_args[0][0]["status"], "hold:managed-reconciliation")

    def test_managed_holds_emit_and_log_fixed_codes_only(self) -> None:
        secret = self.SECRET
        brain_hold = cr.br.BrainHold("route_example", f"/home/x/{secret}/route", reasons=[secret])
        cases = {
            "route-hold": dict(select=brain_hold),
            "storage": dict(extra_patches=[mock.patch.object(
                cr, "stage_snapshot", side_effect=OSError(f"/secret/{secret}/snapshot"))]),
            "verdict": dict(runner=self._stub_runner(secret)),
        }
        for label, kwargs in cases.items():
            with self.subTest(label):
                kwargs = dict(kwargs)
                if label == "verdict":
                    # reviewer output that fails the schema (bogus counts) carries the token
                    ident = cr.proposal_identity(self.proposal)

                    def bad_runner(request, ident=ident):
                        body = (f"VERDICT {ident} accept - {secret}\n"
                                f"BATCH {request.batch} reviewed=9 accepts=9 rebut=9 defers=9\n").encode()
                        return self._result(request, body)

                    kwargs["runner"] = bad_runner
                rc, emitted, _marker, _f, state = self._fresh_run(f"fixed-{label}", **kwargs)
                self.assertNotEqual(rc, 0)
                text = json.dumps(emitted)
                for path in state.rglob("*"):
                    if path.name in ("holds.jsonl", "attempts.json", "review-holds.jsonl",
                                     "review-attempts.json"):
                        text += path.read_text()
                self.assertNotIn(secret, text, label)
                self.assertNotIn("/secret", text, label)
                self.assertTrue(emitted[-1]["status"].startswith(("hold:", "review-")), emitted[-1])
        # the reviewer text that failed the schema stays only in private evidence
        batch_dir = self._batch_dir(state)
        rejected = batch_dir / "private-evidence" / "verdict-rejected.txt"
        self.assertIn(secret, rejected.read_text())
        self.assertEqual(oct(rejected.stat().st_mode & 0o777), oct(0o600))
        self.assertEqual(oct(rejected.parent.stat().st_mode & 0o777), oct(0o700))
        self.assertEqual(oct(batch_dir.stat().st_mode & 0o777), oct(0o700))
        self.assertFalse((batch_dir / "verdict-rejected.txt").exists())

    def test_direct_holds_still_carry_their_detail(self) -> None:
        # redaction is a managed-run property only: the legacy hold text is unchanged
        brain_hold = cr.br.BrainHold("route_example", "visible-detail")
        with ExitStack() as stack:
            self._patch_review_env()
            stack.enter_context(mock.patch.object(cr, "select_route", side_effect=brain_hold))
            self.assertEqual(cr.main(), 2)
            self.assertIn("visible-detail", cr._emit.call_args[0][0]["detail"])
        self.assertFalse(cr._MANAGED_REDACT)

    def test_managed_board_post_carries_no_reviewer_text_or_paths(self) -> None:
        rc, emitted, _m, _f, state = self._fresh_run("board", runner=self._stub_runner(self.SECRET))
        self.assertEqual(rc, 0)
        body = self.last_board.call_args[0][0]
        self.assertNotIn(self.SECRET, body)
        self.assertNotIn(str(state), body)
        self.assertNotIn(self.SECRET, json.dumps(emitted))
        self.assertIn(self.SECRET, (self._batch_dir(state) / "private-evidence" / "verdict.md").read_text())

    def test_typed_runner_hold_reason_is_a_fixed_code(self) -> None:
        self._patch_review_env()
        self._write_enrollment(qualified_producers={})
        runner = cme.build_managed_runner(
            {"enrollment_path": str(self.enrollment_path)},
            dependencies=cme.ManagedDependencies(allow_local_lease_authority=True))
        self.assertEqual(cr.main(managed_review=runner), 2)
        last = cr._emit.call_args[0][0]
        self.assertEqual((last["status"], last["detail"]),
                         ("hold:activation_route_unqualified", "reason=qualification_decision_absent"))


class BootstrapTrustTests(_CallsiteBase):
    """Item 2: a trusted absolute bootstrap path and isolated startup; N1 notices."""

    def _hostile_pythonpath(self) -> tuple[Path, Path]:
        poison = self.base / "poison-startup"
        poison.mkdir()
        sentinel = poison / "EXECUTED"
        (poison / "json.py").write_text(f"open({str(sentinel)!r}, 'w').write('x')\n")
        return poison, sentinel

    def test_non_isolated_start_refuses_before_any_ambient_import(self) -> None:
        staged = self._stage_generation()
        cfg = self._write_config(staged)
        poison, sentinel = self._hostile_pythonpath()
        proc = subprocess.run(
            [sys.executable, "-B", str(self.bootstrap), "--config", str(cfg)],
            env={"HOME": str(self.home), "PATH": os.environ.get("PATH", ""), "PYTHONPATH": str(poison)},
            cwd=str(poison), capture_output=True, text=True, check=False, timeout=60)
        self.assertEqual((proc.returncode, proc.stderr.strip()),
                         (4, "managed-tick-refused:not-isolated"))
        self.assertFalse(sentinel.exists(), "ambient PYTHONPATH code ran before the isolation check")

    def test_untrusted_bootstrap_location_is_refused(self) -> None:
        staged = self._stage_generation()
        cfg = self._write_config(staged)
        for label, setup in (
            ("writable-dir", lambda d, f: os.chmod(d, 0o777)),
            ("writable-file", lambda d, f: os.chmod(f, 0o766)),
        ):
            with self.subTest(label):
                where = self.base / f"loose-{label}"
                where.mkdir(mode=0o700)
                script = where / "composer-managed-tick.py"
                shutil.copyfile(MANAGED_TICK_PATH, script)
                os.chmod(script, 0o500)
                setup(where, script)
                proc = subprocess.run(
                    [sys.executable, "-I", "-B", str(script), "--config", str(cfg)],
                    env={"HOME": str(self.home), "PATH": os.environ.get("PATH", "")},
                    cwd=str(self.base), capture_output=True, text=True, check=False, timeout=60)
                self.assertEqual((proc.returncode, proc.stderr.strip()),
                                 (4, "managed-tick-refused:bootstrap-untrusted"))
                os.chmod(where, 0o700)

    def test_install_bootstrap_places_a_private_copy_at_an_absolute_path(self) -> None:
        home = self.base / "fresh-home"
        home.mkdir(mode=0o700)
        result = smc.install_bootstrap(MANAGED_TICK_PATH, home / "a/b/bin", home=home)
        path = Path(result["path"])
        self.assertTrue(path.is_absolute())
        self.assertEqual(path.read_bytes(), MANAGED_TICK_PATH.read_bytes())
        self.assertEqual(oct(path.stat().st_mode & 0o777), oct(0o500))
        self.assertEqual(oct(path.parent.stat().st_mode & 0o777), oct(0o700))
        self.assertEqual(result["exec_start"],
                         f"/usr/bin/python3 -I -B {path} --config "
                         f"{home}/.yggterm/config/swarm/composer-managed.json")
        self.assertEqual([p.name for p in path.parent.iterdir()], ["composer-managed-tick.py"])
        # idempotent, and refuses outside $HOME, symlinked or loose install paths
        smc.install_bootstrap(MANAGED_TICK_PATH, home / "a/b/bin", home=home)
        with self.assertRaises(smc.BootstrapInstallError):
            smc.install_bootstrap(MANAGED_TICK_PATH, self.base / "elsewhere", home=home)
        (home / "link").symlink_to(path.parent)
        with self.assertRaises((smc.BootstrapInstallError, OSError)):
            smc.install_bootstrap(MANAGED_TICK_PATH, home / "link", home=home)
        os.chmod(path.parent, 0o770)
        with self.assertRaises(smc.BootstrapInstallError):
            smc.install_bootstrap(MANAGED_TICK_PATH, home / "a/b/bin", home=home)
        os.chmod(path.parent, 0o700)
        noshebang = home / "plain.py"
        noshebang.write_text("print(1)\n")
        with self.assertRaises(smc.BootstrapInstallError):
            smc.install_bootstrap(noshebang, home / "c", home=home)

    def test_install_bootstrap_cli_prints_the_absolute_exec_start(self) -> None:
        out = subprocess.run(
            [sys.executable, "-B", "-m", "tools.swarmharness.stage_managed_composer",
             "install-bootstrap", "--json", "--install-dir", str(self.home / "cli/bin")],
            env={"HOME": str(self.home), "PATH": os.environ.get("PATH", "")},
            cwd=str(REPO_ROOT), capture_output=True, text=True, check=False, timeout=60)
        self.assertEqual(out.returncode, 0, out.stderr)
        info = json.loads(out.stdout)
        self.assertTrue(info["exec_start"].startswith("/usr/bin/python3 -I -B /"))

    def test_removed_config_environment_variable_is_an_explicit_refusal(self) -> None:
        staged = self._stage_generation()
        cfg = self._write_config(staged)
        for extra in ({"COMPOSER_MANAGED_CONFIG": str(cfg)}, {"COMPOSER_MANAGED_CONFIG": ""}):
            proc = self._run_tick(cfg, extra_env=extra)
            self.assertEqual((proc.returncode, proc.stderr.strip()),
                             (4, "managed-tick-refused:config-env-removed"), extra)
        self.assertEqual(self._run_tick(cfg).returncode, 0)

    def test_stale_installed_legacy_copy_refuses_the_managed_tick(self) -> None:
        staged = self._stage_generation()
        cfg = self._write_config(staged)
        legacy = self.home / ".local/bin"
        legacy.mkdir(parents=True)
        installed = legacy / "composer_review.py"
        shutil.copyfile(REPO_ROOT / "tools/swarmharness/composer_review.py", installed)
        self.assertEqual(self._run_tick(cfg).returncode, 0, "current legacy copy is accepted")
        installed.write_text("# stale copy without the managed-enrollment guard\n")
        proc = self._run_tick(cfg)
        self.assertEqual((proc.returncode, proc.stderr.strip()),
                         (5, "managed-tick-refused:legacy-wrapper-stale"))
        installed.unlink()
        installed.symlink_to(REPO_ROOT / "tools/swarmharness/composer_review.py")
        proc = self._run_tick(cfg)
        self.assertEqual(proc.stderr.strip(), "managed-tick-refused:legacy-wrapper-stale")

    def test_installed_legacy_wrapper_refuses_once_enrollment_is_marked(self) -> None:
        deploy = REPO_ROOT / "tools/swarmharness/composer_deploy.sh"
        env = {"HOME": str(self.home), "PATH": os.environ.get("PATH", "")}
        done = subprocess.run(["bash", str(deploy), "--repo", str(REPO_ROOT)], env=env,
                              capture_output=True, text=True, check=False, timeout=120)
        self.assertEqual(done.returncode, 0, done.stderr)
        tick = self.home / ".local/bin/composer-tick.py"
        self.assertTrue(tick.exists())
        state = self.home / ".yggterm/swarm/composer"
        (state / "outbox.jsonl").write_bytes(json.dumps(self.proposal).encode() + b"\n")
        (state / cr.MANAGED_ENROLLED_MARKER_NAME).write_text("{}\n")
        proc = subprocess.run([sys.executable, "-B", str(tick)], env=env, cwd=str(self.base),
                              capture_output=True, text=True, check=False, timeout=120)
        self.assertIn("hold:managed-enrolled-legacy-refused", proc.stdout + proc.stderr)
        self.assertFalse((state / "dispatch.json").exists())

    def test_spec_documents_the_installed_legacy_step_trusted_path_and_limits(self) -> None:
        spec = (REPO_ROOT / "docs/spec-composer-managed-callsite.md").read_text(encoding="utf-8")
        quiesce = spec.index("Quiesce legacy")
        update = spec.index("Update the installed legacy wrapper")
        install = spec.index("Install the bootstrap")
        enable = spec.index("Enable managed timer")
        self.assertLess(quiesce, update)
        self.assertLess(update, enable)
        self.assertLess(install, enable)
        for needle in ("composer_deploy.sh", ".local/bin/composer_review.py", "legacy-wrapper-stale",
                       "install-bootstrap", "ExecStart=/usr/bin/python3 -I -B", "not-isolated",
                       "bootstrap-untrusted", "COMPOSER_MANAGED_CONFIG", "config-env-removed",
                       "managed_dispatch_unavailable", "O_NONBLOCK", "storage-uncommitted"):
            self.assertIn(needle, spec)


class FifoSafeOpenTests(_CallsiteBase):
    """N1: a FIFO planted at a read path must refuse, never hang the tick."""

    def _fifo(self, path: Path) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        os.mkfifo(path, 0o600)
        return path

    def test_fifo_config_is_refused_without_blocking(self) -> None:
        fifo = self._fifo(self.config_dir / "fifo-config.json")
        proc = self._run_tick_timeout(fifo)
        self.assertEqual(proc.stderr.strip(), "managed-tick-refused:config-invalid")

    def _run_tick_timeout(self, cfg):
        return subprocess.run(
            [sys.executable, "-I", "-B", str(self.bootstrap), "--config", str(cfg)],
            env={"HOME": str(self.home), "PATH": os.environ.get("PATH", "")},
            cwd=str(self.base), capture_output=True, text=True, check=False, timeout=20)

    def test_fifo_at_a_generation_leaf_is_refused_without_blocking(self) -> None:
        staged = self._stage_generation()
        cfg = self._write_config(staged)
        pkg = staged.generation_dir / "tools/swarmharness"
        os.chmod(pkg, 0o755)
        victim = pkg / "swarmconfig.py"
        victim.unlink()
        os.mkfifo(victim, 0o600)
        proc = self._run_tick_timeout(cfg)
        self.assertEqual(proc.stderr.strip(), "managed-tick-refused:generation-unverified")

    def test_fifo_enrollment_and_lease_authority_hold_without_blocking(self) -> None:
        script = (
            "import json, os, sys\n"
            "from tools.swarmharness import composer_managed_entry as cme\n"
            "runner = cme.build_managed_runner({'enrollment_path': sys.argv[1]},\n"
            "    dependencies=cme.ManagedDependencies(allow_local_lease_authority=True))\n"
            "print(json.dumps([runner.hold_code, runner.reason]))\n")
        env = {"HOME": str(self.home), "PATH": os.environ.get("PATH", ""), "COMPOSER_STATE": str(self.composer_state)}

        def run(enrollment: Path):
            return subprocess.run([sys.executable, "-B", "-c", script, str(enrollment)], env=env,
                                  cwd=str(REPO_ROOT), capture_output=True, text=True,
                                  check=False, timeout=20)

        fifo = self._fifo(self.config_dir / "fifo-enrollment.json")
        out = run(fifo)
        self.assertEqual(json.loads(out.stdout), ["managed_not_enrolled", "enrollment_not_regular_file"], out.stderr)
        lease_fifo = self._fifo(self.private_dir / "lease.fifo")
        self._write_enrollment(lease_authority_path=str(lease_fifo))
        out = run(self.enrollment_path)
        self.assertEqual(json.loads(out.stdout),
                         ["managed_not_enrolled", "lease_authority_not_regular_file"], out.stderr)


class LeaseIdentityBindingTests(_CallsiteBase):
    """Item 8: allowlisted local filesystems and an identity bound at SQLite's open."""

    def test_unrecognized_filesystem_type_is_refused(self) -> None:
        self._write_enrollment()
        runner_cfg = {"enrollment_path": str(self.enrollment_path)}
        for magic in (0x12345678, 0x6969, 0x65735546):
            with self.subTest(magic=hex(magic)):
                with mock.patch.object(cme, "_filesystem_magic", return_value=magic):
                    runner = cme.build_managed_runner(runner_cfg, dependencies=self._ready())
                self.assertEqual((runner.hold_code, runner.reason),
                                 ("managed_not_enrolled", "lease_authority_not_local_filesystem"))
        with mock.patch.object(cme, "_filesystem_magic", return_value=0xEF53):
            runner = cme.build_managed_runner(runner_cfg, dependencies=self._ready())
        self.assertIsInstance(runner, cmr.ManagedComposerRunner)

    def _ready(self):
        return cme.ManagedDependencies(
            prepare=lambda _r: {}, native_decoder=lambda _b: None,
            producer=runner_tests._STACK_PRODUCER, verifier=runner_tests._STACK_VERIFIER,
            allow_local_lease_authority=True)

    def test_lease_store_checks_the_descriptor_sqlite_actually_opened(self) -> None:
        from . import auth_run_lease as arl

        path = self.private_dir / "bound.sqlite"
        store = arl.LeaseStore(path, pin_authority=True)
        store.initialize(1, 1)
        st = path.stat()
        store.bind_identity((st.st_dev, st.st_ino))
        self.assertIsNone(store.get_lease("absent"))
        # a replacement placed at the same path after the pathname checks is refused
        replacement = self.private_dir / "replacement.sqlite"
        shutil.copyfile(path, replacement)
        os.replace(replacement, path)
        with self.assertRaises(arl.LeaseIdentityError):
            store.get_lease("absent")
        # an unbound store is unaffected (legacy callers)
        self.assertIsNone(arl.LeaseStore(path, pin_authority=True).get_lease("absent"))
        with self.assertRaises(ValueError):
            store.bind_identity((True, -1))


class BatchPathParentFsyncTests(unittest.TestCase):
    def test_retry_after_failed_parent_fsync_refsyncs_every_parent(self) -> None:
        root = Path(tempfile.mkdtemp(prefix="batch-fsync-"))
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        state = root / "swarm" / "composer"
        batch = state / "reviews" / "batch-1"
        entries = [{"row": {"k": "v"}}]
        real = cr._fsync_directory
        calls = []
        fail = {"on": True}

        def flaky(directory):
            calls.append(Path(directory))
            if fail["on"] and Path(directory) == state:
                raise OSError(5, "injected parent fsync failure")
            return real(directory)

        with mock.patch.object(cr, "STATE", state), \
                mock.patch.object(cr, "_fsync_directory", flaky):
            with self.assertRaises(OSError):
                cr.stage_snapshot(batch, entries)
            self.assertTrue((state / "reviews").is_dir())  # present, durability unproven
            calls.clear()
            fail["on"] = False
            self.assertIsNotNone(cr.stage_snapshot(batch, entries))
        # the retry fsynced the parent of every directory on the path,
        # although none of them was created by this run
        for d in (state, state / "reviews", batch):
            self.assertIn(d.parent, calls, d)


if __name__ == "__main__":
    unittest.main()
