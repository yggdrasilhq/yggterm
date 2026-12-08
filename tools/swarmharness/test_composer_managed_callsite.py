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
    def test_installed_tick_holds_for_enabled_fake_timer(self):
        staged = self._stage_generation()
        cfg = self._write_config(staged)
        with tempfile.TemporaryDirectory() as tmp:
            systemctl = Path(tmp) / "systemctl"
            systemctl.write_text(
                '#!/bin/sh\nif [ "$2" = "is-enabled" ] && [ "$3" = "composer-tick.timer" ]; then echo enabled; exit 0; fi\necho not-found; exit 4\n',
                encoding="utf-8")
            systemctl.chmod(0o755)
            proc = self._run_tick(cfg, extra_env={"PATH": tmp + os.pathsep + os.environ["PATH"]})
        self.assertEqual((proc.returncode, proc.stderr.strip()),
                         (5, "managed-tick-held:legacy-miner-launcher-active"))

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
        self.assertTrue(_held_by_name(proc), proc.stdout + proc.stderr)   # cycle 7 item 15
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
        self.assertTrue(_held_by_name(proc), proc.stdout + proc.stderr)  # held by name (item 15)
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
        self.assertTrue(_held_by_name(self._run_tick(good)))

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
        self.assertTrue(_held_by_name(proc), proc.stdout + proc.stderr)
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
            manifest["layout"], manifest["modules"], manifest["provenance"]["tick_sha256"],
            manifest["provenance"]["miner_sha256"])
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
        self.assertEqual(len(tick_mod.CLOSED_MODULE_SET), 25)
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


def _held_by_name(proc) -> bool:
    """The installed tick ran to the review stage and reported the enrollment's own
    named hold. Since cycle 7 (item 15) an unavailable or unenrolled managed dispatch
    with nothing to review is that nonzero hold, never a successful noop."""
    lines = [line for line in proc.stdout.splitlines() if line.startswith("{")]
    last = json.loads(lines[-1]) if lines else {}
    return (proc.returncode == 2 and "managed-tick-refused:" not in proc.stderr
            and last.get("review") == "hold"
            and last.get("status") in ("hold:managed_not_enrolled",
                                       "hold:managed_dispatch_unavailable"))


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
        self.assertTrue(_held_by_name(self._run_tick(cfg)))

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
            job_id="fixture-job", attempt_id=f"fixture-attempt-{cr.uuid.uuid4().hex[:8]}", operation_id="fixture-op",
            lease_state="released", lease_terminal_ref=term_digest)
        return cr.ManagedReviewResult(request.digest, 0, body, receipt, terminal)

    @staticmethod
    def _managed_main(runner):
        pinned = dispatch_tests._PinnedFixtureRunner(runner)
        # fixture-digest receipts: only the PUBLICATION barrier call is stubbed, see
        # dispatch_tests.fixture_publication_barrier
        with dispatch_tests.fixture_publication_barrier():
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

        md = next(i for i, name in enumerate(names) if name == "verdict.md")
        js = next(i for i, name in enumerate(names) if name == "verdict.json")
        mk = first(cr.durable_fs.atomic_temp_prefix("dispatch.json"))
        self.assertLess(md, js)
        self.assertLess(js, mk)
        # the marker's directory entry is made durable too (a directory fsync after it)
        self.assertTrue(any(Path(p).is_dir() for p in fsynced[mk:]))
        evidence = next((state / "reviews").iterdir()) / "private-evidence"
        attempt_dir = evidence / "attempts" / marker["attempt_id"]
        self.assertTrue((attempt_dir / "verdict.json").exists())
        self.assertTrue((attempt_dir / "verdict.md").exists())
        self.assertFalse((evidence.parent / "verdict.md").exists(), "payload outside private evidence")

    def test_any_injected_fsync_failure_prevents_advisory_ok(self) -> None:
        _rc, _emitted, _marker, fsynced, _state = self._fresh_run("count")
        self.assertGreaterEqual(len(fsynced), 6)
        marker_dir_fsync = max(i for i, p in enumerate(fsynced, 1)
                               if Path(p).name.startswith(cr.durable_fs.atomic_temp_prefix("dispatch.json"))) + 1
        for index in range(1, len(fsynced) + 1):
            with self.subTest(fail_at=index):
                rc, emitted, marker, _f, _s = self._fresh_run(f"fail-{index}", fail_at=index)
                self.assertNotEqual(rc, 0)
                self.assertTrue(all(row.get("review") != "advisory-ok" for row in emitted), emitted)
                if index < marker_dir_fsync:
                    # a failure before the marker rename never publishes it
                    self.assertNotEqual(marker.get("status"), "advisory-ok")
                elif index == marker_dir_fsync:
                    # the rename was issued: a failed directory sync of it is NOT proof
                    # it is undurable, so the marker (and the intent) are kept and the
                    # run holds for recovery to verify (cycle 24 item 1)
                    self.assertEqual(marker.get("status"), "advisory-ok")
                    self.assertEqual(emitted[-1]["status"], "hold:managed-recovery-pending")
                else:
                    # K2: a retryable error during post-marker verification or cleanup
                    # preserves the valid marker and holds pending
                    self.assertEqual(marker.get("status"), "advisory-ok")
                    self.assertEqual(emitted[-1]["status"], "hold:managed-recovery-pending")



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
        attempt_dir = evidence_dir / "attempts" / marker["attempt_id"]
        self.assertEqual(oct(attempt_dir.stat().st_mode & 0o777), oct(0o700))
        for artifact in (attempt_dir / "verdict.md", attempt_dir / "verdict.json",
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
            squatter = state / f"{cr.durable_fs.atomic_temp_prefix('dispatch.json')}{fixed}.tmp"
            squatter.write_text("squatter")
            names.append(squatter)

        rc, emitted, _marker, _f, state = self._fresh_run(
            "excl", pre=plant,
            extra_patches=[mock.patch.object(cr.secrets, "token_hex", return_value=fixed)])
        self.assertEqual(rc, 2)
        self.assertEqual(emitted[-1]["status"], "hold:storage-failure")
        self.assertEqual(names[0].read_text(), "squatter", "O_EXCL must not reuse an existing temp")
        self.assertFalse((state / "dispatch.json").exists())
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
        first_verdict = next(i for i, n in enumerate(names) if n == "verdict.md")
        before = [Path(p) for p in fsynced[:first_verdict]]
        # the entry linking `reviews` (state dir) and the batch dir (reviews dir)
        self.assertIn(state, before, "state directory entry for reviews/ not synced")
        self.assertIn(state / "reviews", before, "reviews directory entry for the batch not synced")
        self.assertIn(self._batch_dir(state), before)

    def test_a_published_marker_is_kept_even_under_persistent_sync_failure(self) -> None:
        _rc, _e, _m, fsynced, _s = self._fresh_run("count2")
        marker_index = max(i for i, p in enumerate(fsynced, 1)
                           if Path(p).name.startswith(cr.durable_fs.atomic_temp_prefix("dispatch.json")))
        # marker_index + 1 is the marker's own directory fsync: the rename was issued, so
        # the marker and intent are kept and the run holds for recovery (cycle 24 item 1);
        # len(fsynced) is the post-verification cleanup fsync (K2: preserves marker, holds pending).
        rc, emitted, marker, _f, state = self._fresh_run(
            "keep-persistent-from-marker", fail_from=marker_index + 1)
        self.assertNotEqual(rc, 0)
        self.assertEqual(marker.get("status"), "advisory-ok", marker)
        self.assertEqual(emitted[-1]["status"], "hold:managed-recovery-pending")
        self.assertTrue((self._batch_dir(state) / cr._MANAGED_INTENT).exists())
        self.assertTrue(all(row.get("review") != "advisory-ok" for row in emitted))

        rc2, emitted2, marker2, _f2, _state2 = self._fresh_run(
            "preserve-single-final", fail_at=len(fsynced))
        self.assertNotEqual(rc2, 0)
        self.assertEqual(marker2.get("status"), "advisory-ok", marker2)
        self.assertEqual(emitted2[-1]["status"], "hold:managed-recovery-pending")
        self.assertTrue(all(row.get("review") != "advisory-ok" for row in emitted2))

    def test_marker_retraction_makes_the_next_tick_review_again(self) -> None:
        _rc, _e, _m, fsynced, _s = self._fresh_run("again-1")
        # K2: a cleanup fsync failure after durable marker publication preserves the
        # valid marker (advisory-ok), so the next tick replays already-reviewed.
        total = len(fsynced)
        _rc, _e, marker, _f, st = self._fresh_run("again-2", fail_at=total)
        self.assertEqual(marker.get("status"), "advisory-ok")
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
            self.assertEqual(self._managed_main(self._stub_runner()), 0)
            self.assertEqual(emit.call_args[0][0]["review"], "noop")
            self.assertEqual(emit.call_args[0][0]["why"], "already-reviewed")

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
        with dispatch_tests.fixture_terminal_attempt():
            self.assertIn(self.SECRET, cr.read_managed_artifact(
                "verdict.md", marker=_m, state_root=state,
                receipt_authority=dispatch_tests.fixture_read_authority()))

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

    def test_g2b_verdict_parser_fixed_codes_and_canary_isolated_to_private_evidence(self) -> None:
        canary = "CANARY-SECRET-PAYLOAD-9a3f"
        with self.assertRaises(ValueError) as raised:
            cr.parse_verdict(
                f"VERDICT bad {canary}\nBATCH b-1 reviewed=1 accepts=1 rebut=0 defers=0\n",
                {"p1"}, "b-1",
            )
        msg = str(raised.exception)
        self.assertTrue(msg.startswith("verdict_schema:"), msg)
        code = msg.split(":", 1)[1]
        self.assertIn(code, cr._VERDICT_SCHEMA_CODES)
        self.assertNotIn(canary, msg)
        self.assertNotIn(canary, repr(raised.exception.args))

        bad_stdout = f"VERDICT bad {canary}\nBATCH b-1 reviewed=1 accepts=1 rebut=0 defers=0\n"
        out_buf = __import__("io").StringIO()
        err_buf = __import__("io").StringIO()
        with mock.patch("sys.stdout", out_buf), mock.patch("sys.stderr", err_buf):
            rc, emitted, _m, _f, state = self._fresh_run(
                "canary-isolated", runner=self._stub_runner(bad_stdout),
            )
        self.assertEqual(rc, 2)
        self.assertEqual(emitted[-1]["status"], "review-rejected:verdict-schema")
        self.assertNotIn(canary, out_buf.getvalue())
        self.assertNotIn(canary, err_buf.getvalue())
        self.assertNotIn(canary, json.dumps(emitted))
        for path in state.rglob("*"):
            if path.name in ("holds.jsonl", "attempts.json", "review-holds.jsonl", "review-attempts.json"):
                self.assertNotIn(canary, path.read_text())
        rejected = self._batch_dir(state) / "private-evidence" / "verdict-rejected.txt"
        self.assertIn(canary, rejected.read_text())

    def test_g2b_rereview_storage_failure_preserves_old_marker_and_artifacts(self) -> None:
        rc1, emitted1, marker1, _f, state = self._fresh_run("rereview-base")
        self.assertEqual(rc1, 0, emitted1)
        batch_dir = self._batch_dir(state)
        attempt1 = marker1["attempt_id"]
        auth = dispatch_tests.fixture_read_authority()
        with mock.patch.object(cr, "MARKER", state / "dispatch.json"), \
                dispatch_tests.fixture_terminal_attempt():
            md1 = cr.read_managed_artifact("verdict.md", marker=marker1, state_root=state,
                                           receipt_authority=auth)
            js1 = cr.read_managed_artifact("verdict.json", marker=marker1, state_root=state,
                                           receipt_authority=auth)

        # Attempting to overwrite an existing attempt artifact via O_CREAT|O_EXCL fails
        with self.assertRaises(FileExistsError):
            cr._write_private_attempt_artifact(batch_dir, attempt1, "verdict.md", "overwritten")

        # Trigger a re-review of the same canonical batch (trailing newline changes
        # outbox_sha256 while keeping the exact same canonical snapshot) with a
        # storage failure on attempt 2's verdict.json
        outbox = state / "outbox.jsonl"
        outbox.write_bytes(outbox.read_bytes() + b"\n")
        real_write = cr._write_private_attempt_artifact

        def fail_on_verdict_json(bdir, att_id, fname, text):
            if fname == "verdict.json":
                raise OSError("simulated ENOSPC on re-review")
            return real_write(bdir, att_id, fname, text)

        emitted2 = []
        fields = {
            "STATE": state, "OUTBOX": outbox, "MARKER": state / "dispatch.json",
            "REVIEWS": state / "reviews", "LOCK": state / "lock", "ATTEMPTS": state / "attempts.json",
            "HOLDS": state / "holds.jsonl", "LEDGER": state / "route.json",
            "OBSERVATIONS": state / "observations.jsonl", "NEEDS": state / "needs.json",
            "CURSORS": state / "cursors.json",
        }
        with ExitStack() as stack:
            stack.enter_context(mock.patch.multiple(cr, **fields))
            stack.enter_context(mock.patch.object(cr, "host_id", return_value="example-host"))
            stack.enter_context(mock.patch.object(cr, "select_route", return_value=(self.selection, {}, 1)))
            stack.enter_context(mock.patch.object(cr, "_emit", side_effect=emitted2.append))
            stack.enter_context(mock.patch.object(cr, "_write_private_attempt_artifact", side_effect=fail_on_verdict_json))
            rc2 = self._managed_main(self._stub_runner())
        self.assertEqual(rc2, 2)
        self.assertEqual(emitted2[-1]["status"], "hold:storage-failure")
        with mock.patch.object(cr, "MARKER", state / "dispatch.json"), \
                dispatch_tests.fixture_terminal_attempt():
            self.assertEqual(cr.read_marker(), marker1)
            self.assertEqual(cr.read_managed_artifact("verdict.md", state_root=state,
                                                      receipt_authority=auth), md1)
            self.assertEqual(cr.read_managed_artifact("verdict.json", state_root=state,
                                                      receipt_authority=auth), js1)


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
        self.assertTrue(_held_by_name(self._run_tick(cfg)))

    def test_stale_installed_legacy_copy_refuses_the_managed_tick(self) -> None:
        staged = self._stage_generation()
        cfg = self._write_config(staged)
        legacy = self.home / ".local/bin"
        legacy.mkdir(parents=True)
        installed = legacy / "composer_review.py"
        shutil.copyfile(REPO_ROOT / "tools/swarmharness/composer_review.py", installed)
        self.assertTrue(_held_by_name(self._run_tick(cfg)), "current legacy copy is accepted")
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
        from tools.swarmharness.test_id_fixtures import fixture_attempt_id
        absent_id = fixture_attempt_id("absent")
        self.assertIsNone(store.get_lease(absent_id))
        # a replacement placed at the same path after the pathname checks is refused
        replacement = self.private_dir / "replacement.sqlite"
        shutil.copyfile(path, replacement)
        os.replace(replacement, path)
        with self.assertRaises(arl.LeaseIdentityError):
            store.get_lease(absent_id)
        # an unbound store is unaffected (legacy callers)
        self.assertIsNone(arl.LeaseStore(path, pin_authority=True).get_lease(absent_id))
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


class ManagedRecoveryCallsiteTests(unittest.TestCase):
    """D2 recovery tests runnable without pyyaml or /tmp root ownership."""

    def setUp(self) -> None:
        from . import auth_run_lease as arl
        from . import broker_worker_adapter as bwa
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.base = Path(td.name)
        self.state = self.base / "state"
        self.state.mkdir(mode=0o700)
        self.dispatch_root = self.base / "dispatch"
        self.dispatch_root.mkdir(mode=0o700)
        (self.dispatch_root / "ops").mkdir(mode=0o700)
        self.lease_path = self.base / "leases.sqlite"
        arl.LeaseStore(str(self.lease_path)).initialize(1, 0)
        os.chmod(self.lease_path, 0o600)
        st = os.stat(self.lease_path)
        self.lease_store = arl.LeaseStore(str(self.lease_path), pin_authority=True,
                                          bound_identity=(st.st_dev, st.st_ino),
                                          terminal_verifier=lambda _rec, _ref: True)
        self.authority = cr.ManagedReceiptAuthority(self.dispatch_root, self.lease_store)
        self.proposal = {"pattern_id": "d2-recovery-example", "note": "example"}
        (self.state / "outbox.jsonl").write_bytes(json.dumps(self.proposal).encode() + b"\n")
        rows, _ = cr.load_outbox_bytes((self.state / "outbox.jsonl").read_bytes())
        self.batch, _ = cr.build_batch(rows)
        self.batch_dir = self.state / "reviews" / f"batch-{self.batch}"
        self.bwa = bwa
        self.arl = arl

    def _run_managed(self, runner, selection=None):
        sel = selection or {
            "role": "reviewer", "profile_ref": "p1", "harness": "claude",
            "binding_ref": "b1", "adapter_ref": "consult-claude-v1",
            "model": "claude-opus-5-5", "reasoning": "high", "native_effort": "high",
            "account_id": "acct-1", "host_id": "example-host",
            "digest": "0" * 64, "native_source": "claude_output_config",
            "skipped": [],
        }
        emitted = []
        with ExitStack() as stack:
            stack.enter_context(mock.patch.multiple(
                cr, STATE=self.state, OUTBOX=self.state / "outbox.jsonl",
                MARKER=self.state / "dispatch.json", REVIEWS=self.state / "reviews",
                LOCK=self.state / "lock", ATTEMPTS=self.state / "attempts.json",
                HOLDS=self.state / "holds.jsonl", LEDGER=self.state / "route.json"))
            stack.enter_context(mock.patch.object(cr, "host_id", return_value="example-host"))
            stack.enter_context(mock.patch.object(cr, "select_route", return_value=(sel, {}, 1)))
            stack.enter_context(mock.patch.object(cr, "post_board", return_value="fixture"))
            stack.enter_context(mock.patch.object(cr, "_emit", side_effect=emitted.append))
            rc = cr.main(managed_review=runner, receipt_authority=self.authority)
        return rc, emitted

    def _fresh(self):
        """The tick's OWN new work: a binding runner that refuses before any effect.
        Recovery must settle the old operation without relaunching it, and then the
        tick goes on to this."""
        class Fresh:
            writes_managed_binding = True

            def __init__(self):
                self.calls = 0

            def __call__(self, request):
                self.calls += 1
                raise cr.ManagedHold("managed_dispatch_unavailable",
                                     reason="dispatch_assembly_planning_held")
        return Fresh()

    @staticmethod
    def _recovered(emitted):
        found = [e for e in emitted if isinstance(e, dict) and e.get("review") == "recovered"]
        assert len(found) == 1, emitted
        return found[0]

    def _binding_path(self):
        return cr._batch_file(self.dispatch_root, "binding", self.batch)

    def _ledger(self):
        # the ledger and the bindings live INSIDE the enrolled private evidence root
        p = self.dispatch_root / cr._RECOVERY_DIR / cr._RECOVERY_LEDGER_NAME
        if not p.exists():
            return []
        return [json.loads(line) for line in p.read_text().splitlines() if line.strip()]

    def test_intent_without_binding_cleared_no_effect(self) -> None:
        self.batch_dir.mkdir(parents=True, mode=0o700)
        digest = hashlib.sha256(b"unbound").hexdigest()
        (self.batch_dir / cr._MANAGED_INTENT).write_text(
            json.dumps({"schema": 1, "request_sha256": digest, "intent_id": "i1", "binding": True}) + "\n")
        runner = self._fresh()
        rc, emitted = self._run_managed(runner)
        self.assertEqual(self._recovered(emitted)["outcome"], "intent_without_binding_cleared")
        self.assertFalse((self.batch_dir / cr._MANAGED_INTENT).exists())
        self.assertEqual(runner.calls, 1)           # the tick went on to its own work
        self.assertEqual(self._ledger()[0]["outcome"], "intent_without_binding_cleared")

    def test_old_intent_without_id_and_binding_is_held(self) -> None:
        self.batch_dir.mkdir(parents=True, mode=0o700)
        intent = self.batch_dir / cr._MANAGED_INTENT
        intent.write_text(json.dumps({"schema": 1, "request_sha256": "a" * 64,
                                      "binding": True}) + "\n")
        runner = self._fresh()
        rc, emitted = self._run_managed(runner)
        self.assertEqual(rc, 2)
        self.assertEqual(emitted[-1]["status"], "hold:binding_invalid")
        self.assertEqual(self._ledger()[-1]["outcome"], "binding_invalid")
        self.assertTrue(intent.exists())
        self.assertEqual(runner.calls, 0)

    def test_prepare_time_hold_clears_intent_and_next_tick_proceeds(self) -> None:
        calls = []

        class Binding:
            """A runner that binds the batch before its effect (like the real one)."""
            writes_managed_binding = True

            def __init__(self, fn):
                self.fn = fn

            def __call__(self, request):
                return self.fn(request)

        def prepare_hold(_req):
            calls.append("hold")
            raise cmr.ManagedRunnerHold("managed_dispatch_unavailable",
                                        reason="dispatch_assembly_planning_held")

        rc, emitted = self._run_managed(Binding(prepare_hold))
        self.assertEqual(rc, 2)
        self.assertEqual(emitted[-1]["status"], "hold:managed_dispatch_unavailable")
        self.assertFalse((self.batch_dir / cr._MANAGED_INTENT).exists())
        self.assertEqual(self._ledger()[-1]["outcome"], "prepare_hold_cleared")

        def ok_runner(req):
            calls.append("run")
            raise cmr.ManagedRunnerHold("managed_dispatch_unavailable",
                                        reason="dispatch_assembly_activation_held")

        rc2, _ = self._run_managed(Binding(ok_runner))
        self.assertEqual(rc2, 2)
        self.assertEqual(calls, ["hold", "run"])

    def test_crash_after_binding_before_launch_clears_and_cancels_reservation(self) -> None:
        self.batch_dir.mkdir(parents=True, mode=0o700)
        digest = hashlib.sha256(b"bound-prelaunch").hexdigest()
        (self.batch_dir / cr._MANAGED_INTENT).write_text(
            json.dumps({"schema": 1, "request_sha256": digest, "intent_id": "i1", "binding": True}) + "\n")
        from tools.swarmharness.test_id_fixtures import (
            fixture_job_id, mint_attempt_id, reserve_for_review)
        op_id = "11111111-1111-4111-8111-111111111111"
        att_id = mint_attempt_id(self.lease_store)
        job_id = fixture_job_id("bound-prelaunch")
        reserve_for_review(
            self.lease_store, att_id, review_job_id=job_id, binding_id="b1", host_id="example-host",
            provider="anthropic", pool_id="p1", slot_id="s1",
            evidence_digest="a" * 64,
            policy_revision=1, stop_generation=0, valid_until=9999999999,
            producer_code="claude_native", producer_instance_id="e" * 64)
        run_job = self.base / "run-1" / "job"
        run_job.mkdir(parents=True, mode=0o700)
        cr.write_managed_binding(self.dispatch_root, self.batch, {
            "schema": 1, "batch": self.batch, "intent_sha256": digest, "intent_id": "i1",
            "operation_id": op_id, "job_id": job_id, "attempt_id": att_id,
            "lease_job_id": self.lease_store.get_lease(att_id).job_id,
            "lease_binding_id": "b1", "store_root": str(run_job),
            "dispatch_root": str(self.dispatch_root), "broker_root": "",
        })
        runner = self._fresh()
        rc, emitted = self._run_managed(runner)
        self.assertEqual(self._recovered(emitted)["outcome"], "no_effect_cleared")
        self.assertFalse((self.batch_dir / cr._MANAGED_INTENT).exists())
        self.assertFalse(self._binding_path().exists())
        self.assertEqual(self.lease_store.get_lease(att_id).state, self.arl.LeaseState.RELEASED)
        self.assertEqual(runner.calls, 1)

    def test_crash_after_child_started_settles_unresolved_and_idempotent(self) -> None:
        self.batch_dir.mkdir(parents=True, mode=0o700)
        digest = hashlib.sha256(b"child-started").hexdigest()
        (self.batch_dir / cr._MANAGED_INTENT).write_text(
            json.dumps({"schema": 1, "request_sha256": digest, "intent_id": "i1", "binding": True}) + "\n")
        from tools.swarmharness.test_id_fixtures import (
            fixture_job_id, mint_attempt_id, reserve_for_review)
        op_id = "44444444-4444-4444-8444-444444444444"
        att_id = mint_attempt_id(self.lease_store)
        job_id = fixture_job_id("child-started")
        op_dir = self.dispatch_root / "ops" / op_id
        op_dir.mkdir(parents=True, mode=0o700)
        j = self.bwa.Journal(op_dir / "journal.jsonl")
        j.append("opened", requested={"model": "m", "provider": "anthropic", "effort": "high"},
                 fingerprint="f" * 64)
        j.append("child_started", invocation_digest="a" * 64, broker_evidence=str(op_dir),
                 child={"operation_id": op_id, "pid": 999999, "pgid": 999999,
                        "starttime": "1", "boot_id": self.bwa._boot_id()})
        res = reserve_for_review(
            self.lease_store, att_id, review_job_id=job_id, binding_id="b1", host_id="example-host",
            provider="anthropic", pool_id="p1", slot_id="s1",
            evidence_digest="a" * 64,
            policy_revision=1, stop_generation=0, valid_until=9999999999,
            producer_code="claude_native", producer_instance_id="e" * 64)
        b1 = self.lease_store.begin(
            att_id, policy_revision=1, stop_generation=0, evidence_digest="a" * 64,
            activation_challenge=res.lease.activation_challenge, activation_valid_until=9999999999)
        self.assertTrue(b1.ok, b1.hold)
        run_job = self.base / "run-2" / "job"
        run_job.mkdir(parents=True, mode=0o700)
        cr.write_managed_binding(self.dispatch_root, self.batch, {
            "schema": 1, "batch": self.batch, "intent_sha256": digest, "intent_id": "i1",
            "operation_id": op_id, "job_id": job_id, "attempt_id": att_id,
            "lease_job_id": self.lease_store.get_lease(att_id).job_id,
            "lease_binding_id": "b1", "store_root": str(run_job),
            "dispatch_root": str(self.dispatch_root), "broker_root": "",
        })
        runner = self._fresh()
        rc, emitted = self._run_managed(runner)
        self.assertIn(self._recovered(emitted)["outcome"], ("settled_unresolved", "settled_not_accepted"))
        # A crashed attempt is settled in the journal, recorded ONCE as a failed attempt,
        # and PRESERVED: its intent, binding and an "unresolved" marker stay until an
        # operator reconciles it with its STARTING lease. It is never cleared as
        # "recovered", and the batch is not dispatched again meanwhile.
        self.assertEqual(rc, 2)
        self.assertEqual(emitted[-1]["status"], "hold:managed-reconciliation")
        self.assertEqual(runner.calls, 0)
        self.assertTrue((self.batch_dir / cr._MANAGED_INTENT).exists())
        self.assertTrue(self._binding_path().exists())
        self.assertTrue(cr._batch_file(self.dispatch_root, "unresolved", self.batch).exists())
        self.assertEqual(json.loads((self.state / "attempts.json").read_text())
                         .get("consecutive_failures"), 1)
        j0 = self.bwa.Journal(op_dir / "journal.jsonl")
        self.assertEqual(sum(1 for r in j0.read() if r.get("event") == "child_started"), 1)
        j.read()
        self.assertIn(j.last("outcome")["outcome"]["result_status"], ("unresolved", "not_accepted"))
        self.assertEqual(self.lease_store.get_lease(att_id).state, self.arl.LeaseState.STARTING)
        # a second tick keeps holding the same decision and records no second failure
        rc2, emitted2 = self._run_managed(runner)
        self.assertEqual(rc2, 2)
        self.assertEqual(emitted2[-1]["status"], "hold:managed-reconciliation")
        self.assertEqual(runner.calls, 0)
        self.assertEqual(json.loads((self.state / "attempts.json").read_text())
                         .get("consecutive_failures"), 1)
        self.assertTrue((self.batch_dir / cr._MANAGED_INTENT).exists())
        # Idempotent recover:
        d = self.bwa.Dispatcher.for_recovery(self.dispatch_root)
        self.assertIn(d.recover(op_id, wait_timeout=1).result_status, ("unresolved", "not_accepted"))

    def test_crash_after_terminal_evidence_and_authority_unreachable(self) -> None:
        from . import review_jobs as jobs
        self.batch_dir.mkdir(parents=True, mode=0o700)
        # cycle 5b: the terminal record's request digest is DERIVED from its inputs
        # (batch, outbox, batch dir, snapshot, brief, route), as a real request's is
        inp = hashlib.sha256(b"term-ev-inputs").hexdigest()
        # cycle 5c: a REAL snapshot of this batch (artifacts are re-derived from it)
        rows, _faults = cr.load_outbox_bytes((self.state / "outbox.jsonl").read_bytes())
        _batch, entries = cr.build_batch(rows)
        snapshot = "".join(cr._canonical(e["row"]) + "\n" for e in entries).encode()
        snap_sha = hashlib.sha256(snapshot).hexdigest()
        (self.batch_dir / cr.SNAPSHOT_NAME).write_bytes(snapshot)
        route = {"invented": "route-of-this-request"}
        route_bytes = json.dumps(route, sort_keys=True).encode()
        route_sha = hashlib.sha256(route_bytes).hexdigest()
        digest = hashlib.sha256(json.dumps(
            ["composer-managed-review-v1", self.batch, inp, str(self.batch_dir),
             snap_sha, snap_sha, inp, route_sha], separators=(",", ":")).encode()).hexdigest()
        # (cycle 5d) the request's route record, as the tick writes it before launch
        cr._write_private_evidence(self.batch_dir, cr._route_evidence_name(digest),
                                   route_bytes.decode())
        from tools.swarmharness.test_id_fixtures import (
            fixture_job_id, mint_attempt_id, reserve_for_review)
        op_id = "77777777-7777-4777-8777-777777777777"
        att_id = mint_attempt_id(self.lease_store)
        job_id = fixture_job_id("terminal-unreachable")
        op_dir = self.dispatch_root / "ops" / op_id
        op_dir.mkdir(parents=True, mode=0o700)
        stdout_bytes = (f"VERDICT {entries[0]['id']} defer - invented reviewer reason text\n"
                        f"BATCH {self.batch} reviewed=1 accepts=0 rebut=0 defers=1\n").encode()
        (op_dir / "stdout").write_bytes(stdout_bytes)
        (op_dir / "stderr").write_bytes(b"")
        seal = {
            "stdout": {"bytes": len(stdout_bytes), "sha256": hashlib.sha256(stdout_bytes).hexdigest()},
            "stderr": {"bytes": 0, "sha256": hashlib.sha256(b"").hexdigest()},
        }
        j = self.bwa.Journal(op_dir / "journal.jsonl")
        j.append("opened", requested={"model": "m", "provider": "anthropic", "effort": "high"},
                 fingerprint="f" * 64)
        inv_digest = hashlib.sha256(b"inv").hexdigest()
        start_digest = hashlib.sha256(b"start").hexdigest()
        j.append("child_started", invocation_digest=inv_digest, broker_evidence=str(op_dir),
                 child={"operation_id": op_id, "pid": 123, "pgid": 123, "starttime": "1",
                        "boot_id": self.bwa._boot_id()})
        j.append("child_exited", child={"operation_id": op_id, "pid": 123},
                 exit=0, timed_out=False, capture_seal=seal)
        j.append("outcome", outcome={
            "requested": {"model": "m"}, "attested": {"model": "m"},
            "child": {"operation_id": op_id, "pid": 123}, "exit": 0,
            "result_status": "ok", "reasons": [], "warnings": [],
            "task_acceptance": "PENDING", "review_ready": True,
            "evidence_directory": str(op_dir), "broker_cause": None,
            "native_effect": "RELEASED",
        })
        j.read()
        exited = j.last("child_exited")
        outcome_row = j.last("outcome")
        att_sha = hashlib.sha256(b"att").hexdigest()
        ev_payload = {
            "job_id": job_id, "attempt_id": att_id, "operation_id": op_id,
            "start_receipt_sha256": start_digest, "invocation_sha256": inv_digest,
            "child_exit_sha256": hashlib.sha256(jobs._bytes(exited)).hexdigest(),
            "request_sha256": digest, "snapshot_sha256": snap_sha,
            "brief_sha256": inp, "route_sha256": route_sha, "outbox_sha256": inp,
            "journal_digest": hashlib.sha256(jobs._bytes(outcome_row)).hexdigest(),
            "stdout_sha256": seal["stdout"]["sha256"],
            "native_stdout_sha256": seal["stdout"]["sha256"],
            "exit_code": 0, "session": "sess-1", "account_id": "acct-1",
            "host_id": "example-host", "binding_id": "b1",
            "attestation_sha256": att_sha,
        }
        term_digest = hashlib.sha256(json.dumps(
            ev_payload, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest()
        run_job = self.base / "run-3" / "job"
        run_job.mkdir(parents=True, mode=0o700)
        j.append("native_attested", session="sess-1", account_id="acct-1",
                 host_id="example-host", attestation_sha256=att_sha,
                 terminal_digest=term_digest, store_root=str(run_job))
        (op_dir / cr._TERMINAL_EVIDENCE).write_text(
            json.dumps(ev_payload, sort_keys=True, separators=(",", ":"), allow_nan=False) + "\n")
        res3 = reserve_for_review(
            self.lease_store, att_id, review_job_id=job_id, binding_id="b1", host_id="example-host",
            provider="anthropic", pool_id="p1", slot_id="s1",
            evidence_digest="a" * 64,
            policy_revision=1, stop_generation=0, valid_until=9999999999,
            producer_code="claude_native", producer_instance_id="e" * 64)
        b3 = self.lease_store.begin(
            att_id, policy_revision=1, stop_generation=0, evidence_digest="a" * 64,
            activation_challenge=res3.lease.activation_challenge, activation_valid_until=9999999999)
        self.assertTrue(b3.ok, b3.hold)
        (self.batch_dir / cr._MANAGED_INTENT).write_text(
            json.dumps({"schema": 1, "request_sha256": digest, "intent_id": "i1", "binding": True}) + "\n")
        cr.write_managed_binding(self.dispatch_root, self.batch, {
            "schema": 1, "batch": self.batch, "intent_sha256": digest, "intent_id": "i1",
            "operation_id": op_id, "job_id": job_id, "attempt_id": att_id,
            "lease_job_id": self.lease_store.get_lease(att_id).job_id,
            "lease_binding_id": "b1", "store_root": str(run_job),
            "dispatch_root": str(self.dispatch_root), "broker_root": "",
        })
        runner = self._fresh()
        # Authority unreachable -> hold, intent kept (and idempotent on retry):
        with mock.patch.object(self.lease_store, "get_lease", side_effect=OSError("down")):
            rc_down, emitted_down = self._run_managed(runner)
            self.assertEqual(rc_down, 2)
            self.assertEqual(emitted_down[-1]["status"], "hold:managed-recovery-pending")
            self.assertTrue((self.batch_dir / cr._MANAGED_INTENT).exists())
            self.assertEqual(runner.calls, 0)        # the pending recovery held all new work
        # Authority reachable -> releases once with the exact digest. The result was
        # never ACCEPTED by the controller (no durable marker), so the intent is kept
        # and the batch is not dispatched again until an operator reconciles it.
        verified_stub = (True, "", "", {
            "raw_stdout": stdout_bytes, "raw_stderr": b"",
            "start_receipt_sha256": start_digest, "invocation_sha256": inv_digest,
            "child_exit_sha256": ev_payload["child_exit_sha256"],
            "journal_digest": ev_payload["journal_digest"], "child_pid": 123,
        })
        with mock.patch.object(cr, "verify_job_exit_and_captures", return_value=verified_stub):
            rc_ok, emitted_ok = self._run_managed(runner)
        self.assertEqual(self._recovered(emitted_ok)["outcome"], "released_unaccepted")
        row = self.lease_store.get_lease(att_id)
        self.assertEqual(row.state, self.arl.LeaseState.RELEASED)
        self.assertEqual(row.terminal_ref, term_digest)
        self.assertEqual(rc_ok, 2)
        self.assertEqual(emitted_ok[-1]["status"], "hold:managed-reconciliation")
        self.assertTrue((self.batch_dir / cr._MANAGED_INTENT).exists())
        self.assertEqual(runner.calls, 0)
        # ... only a durable acceptance marker that matches the CURRENT binding in ALL
        # THREE fields accepts it; every other marker is ignored for acceptance
        binding = json.loads(self._binding_path().read_text())

        def full_acceptance(**changes):
            fields = {"lease_binding_id": binding["lease_binding_id"],
                      "attempt_id": binding["attempt_id"],
                      "request_sha256": binding["intent_sha256"],
                      "operation_id": binding["operation_id"], "job_id": binding["job_id"],
                      "terminal_digest": term_digest, "batch_dir": str(self.batch_dir),
                      "outbox_sha256": inp}
            fields.update(changes)
            return fields

        def marker(**acceptance):
            fields = full_acceptance(**acceptance)
            (self.state / "dispatch.json").write_text(json.dumps({
                "protocol": cr.REVIEW_PROTOCOL, "batch": self.batch, "status": "advisory-ok",
                "acceptance": fields}) + "\n")

        def held(expected_status="hold:managed-reconciliation"):
            rc, emitted = self._run_managed(runner)
            self.assertEqual(rc, 2, emitted)
            self.assertEqual(emitted[-1]["status"], expected_status)
            self.assertTrue((self.batch_dir / cr._MANAGED_INTENT).exists())

        with mock.patch.object(cr, "verify_job_exit_and_captures", return_value=verified_stub):
            marker(attempt_id="an-older-attempt")                  # older attempt
            held()
            marker(request_sha256="e" * 64)                        # another request
            held()
            marker(lease_binding_id="another-binding")             # another binding
            held()
            (self.state / "dispatch.json").write_text(json.dumps({  # no acceptance fields at all
                "protocol": cr.REVIEW_PROTOCOL, "batch": self.batch, "status": "advisory-ok"}) + "\n")
            held()
        # a refusal outranks even a matching acceptance
        marker()
        cr._persist_kept(self.dispatch_root, "refused", self.batch, binding["intent_sha256"],
                         intent_id=binding["intent_id"], attempt_id=binding["attempt_id"])
        held()
        self._record_unlink("refused")
        # a matching marker that cannot be proven durable (crash before its sync) is not
        # accepted either (K2: holds pending without clearing intent)
        marker()
        with mock.patch.object(cr, "verify_job_exit_and_captures", return_value=verified_stub), \
             mock.patch.object(cr, "_marker_durable", return_value=False):
            held()
        # a matching, durable marker WITHOUT the attempt's artifacts is not an acceptance
        # either: THE evidence barrier verifies them at every accept point
        marker()
        with mock.patch.object(cr, "verify_job_exit_and_captures", return_value=verified_stub):
            held()
        # ... and a matching, durable one whose attempt artifacts verify is what finally
        # clears the intent
        art_dir = self.batch_dir / "private-evidence" / "attempts" / binding["attempt_id"]
        art_dir.mkdir(parents=True, mode=0o700)
        digests = {}
        # (cycle 5c) the artifacts are the ones the verified evidence implies
        artifacts = dispatch_tests.verified_artifacts(stdout_bytes, snapshot, inp, route,
                                                      session="sess-1")
        for name, key in (("verdict.md", "verdict_md_sha256"),
                          ("verdict.json", "verdict_json_sha256"),
                          ("native-session.json", "native_session_sha256")):
            data = artifacts[name]
            (art_dir / name).write_bytes(data)
            digests[key] = hashlib.sha256(data).hexdigest()
        def accepted_marker(**changes):
            fields = {
                "protocol": cr.REVIEW_PROTOCOL, "batch": self.batch, "status": "advisory-ok",
                "attempt_id": binding["attempt_id"], "review_dir": str(self.batch_dir),
                "outbox_sha256": inp, "snapshot_sha256": snap_sha,
                "artifacts": {"attempt_id": binding["attempt_id"], **digests},
                "acceptance": full_acceptance()}
            fields.update(changes)
            (self.state / "dispatch.json").write_text(json.dumps(fields) + "\n")

        # the old three-field acceptance (no operation, terminal reference, batch dir
        # or outbox) accepts nothing, and every identifier must name THIS attempt
        for changes in (
                {"acceptance": {"lease_binding_id": binding["lease_binding_id"],
                                "attempt_id": binding["attempt_id"],
                                "request_sha256": binding["intent_sha256"]}},
                {"acceptance": full_acceptance(operation_id="another-operation")},
                {"acceptance": full_acceptance(job_id="another-job")},
                {"acceptance": full_acceptance(terminal_digest="e" * 64)},
                {"acceptance": full_acceptance(outbox_sha256="e" * 64)},
                {"acceptance": full_acceptance(batch_dir="reviews/batch-another")},
                {"artifacts": {"attempt_id": "another-attempt", **digests}}):
            with self.subTest(changes=sorted(changes)):
                accepted_marker(**changes)
                with mock.patch.object(cr, "verify_job_exit_and_captures",
                                       return_value=verified_stub):
                    held()
        # ... and with the exit receipt / job store unavailable, a fully matching
        # marker holds pending (K2: job-store lookup error is Retryable, never released_unaccepted)
        accepted_marker()
        held("hold:managed-recovery-pending")
        accepted_marker()
        with mock.patch.object(cr, "verify_job_exit_and_captures", return_value=verified_stub):
            rc_acc, emitted_acc = self._run_managed(runner)
        self.assertEqual(self._recovered(emitted_acc)["outcome"], "released")
        self.assertFalse((self.batch_dir / cr._MANAGED_INTENT).exists())
        self.assertFalse(self._binding_path().exists())

    def _record_unlink(self, kind):
        cr._batch_file(self.dispatch_root, kind, self.batch).unlink()

    def test_recovery_continues_the_tick_after_settling_a_stale_intent(self) -> None:
        """Recovery is not the tick's work: a stale intent of ANOTHER batch is settled
        and the tick still runs the batch it was asked to review."""
        stale = self.state / "reviews" / "batch-stale0000000001"
        stale.mkdir(parents=True, mode=0o700)
        (stale / cr._MANAGED_INTENT).write_text(
            json.dumps({"schema": 1, "request_sha256": "a" * 64, "intent_id": "stale-id", "binding": True}) + "\n")
        calls = []

        def runner(_req):
            calls.append("ran")
            raise cmr.ManagedRunnerHold("pre_effect_refused", reason="test")

        rc, emitted = self._run_managed(runner)
        self.assertEqual(calls, ["ran"])                  # the tick went on to its own batch
        self.assertNotEqual(rc, 0)
        self.assertFalse((stale / cr._MANAGED_INTENT).exists())
        self.assertEqual(self._ledger()[0]["outcome"], "intent_without_binding_cleared")

    def test_an_intent_from_a_runner_that_never_binds_is_not_cleared(self) -> None:
        """No binding proves nothing unless the runner promised one before its effect."""
        self.batch_dir.mkdir(parents=True, mode=0o700)
        (self.batch_dir / cr._MANAGED_INTENT).write_text(
            json.dumps({"schema": 1, "request_sha256": "b" * 64, "intent_id": "unbound-id"}) + "\n")
        runner = mock.Mock(side_effect=AssertionError("must not run"))
        rc, emitted = self._run_managed(runner)
        self.assertEqual(rc, 2)
        self.assertEqual(emitted[-1]["status"], "hold:managed-reconciliation")
        self.assertTrue((self.batch_dir / cr._MANAGED_INTENT).exists())
        self.assertEqual(self._ledger()[-1]["outcome"], "reconciliation_required")

    def test_a_refused_result_is_never_forgiven_by_recovery(self) -> None:
        """A binding runner whose returned result the controller refuses leaves a
        durable refusal: the next tick reports it and does not clear or re-dispatch."""
        class Binding:
            writes_managed_binding = True

            def __call__(self, request):
                # a result that does not cover this request: refused after it returned
                return cr.ManagedReviewResult("0" * 64, 0, b"", None, None)

        rc, emitted = self._run_managed(Binding())
        self.assertEqual(rc, 2)
        self.assertEqual(emitted[-1]["status"], "hold:managed-receipt-unverified")
        self.assertTrue(cr._batch_file(self.dispatch_root, "refused", self.batch).exists())
        self.assertTrue((self.batch_dir / cr._MANAGED_INTENT).exists())
        again = mock.Mock(side_effect=AssertionError("re-dispatch of a refused result"))
        rc2, emitted2 = self._run_managed(again)
        self.assertEqual(rc2, 2)
        self.assertEqual(emitted2[-1]["status"], "hold:managed-reconciliation")
        self.assertTrue((self.batch_dir / cr._MANAGED_INTENT).exists())
        self.assertEqual(self._ledger()[-1]["outcome"], "refused_kept")
        again.assert_not_called()

    # ---- D2c: durability of the binding, crash-safe cleanup, refusals persisted first ----

    def _payload(self, **over):
        from tools.swarmharness.test_id_fixtures import (
            fixture_job_id, mint_attempt_id, reserve_for_review)
        payload = {
            "schema": 1, "batch": self.batch, "intent_sha256": "a" * 64, "intent_id": "i1",
            "operation_id": "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
            "job_id": fixture_job_id("callsite-job"),
            "attempt_id": "cccccccc-cccc-4ccc-8ccc-cccccccccccc",
            "lease_binding_id": "b1", "store_root": str(self.base / "store"),
            "dispatch_root": str(self.dispatch_root), "broker_root": "",
        }
        payload.update(over)
        return payload

    def test_every_binding_attempt_syncs_the_evidence_root_before_the_file(self) -> None:
        """B2 (power loss): the order of durability barriers, recorded."""
        synced = []
        real = os.fsync

        def spy(fd):
            synced.append(os.readlink(f"/proc/self/fd/{fd}"))
            return real(fd)

        with mock.patch.object(os, "fsync", spy):
            cr.write_managed_binding(self.dispatch_root, self.batch, self._payload())
            first = list(synced)
            synced.clear()
            cr.write_managed_binding(self.dispatch_root, self.batch, self._payload())  # a retry
        root = str(self.dispatch_root)
        recovery = root + "/recovery"
        for sequence in (first, synced):
            self.assertEqual(sequence[0], root)                   # the parent FIRST
            # cycle 23 item 6: then the root's own entry through its established
            # ancestors (every attempt), all before the binding file
            at = next(i for i, p in enumerate(sequence) if p.startswith(recovery + "/" + cr.durable_fs.ATOMIC_TEMP_PREFIX + "binding-"))
            self.assertTrue(all(Path(root).is_relative_to(Path(p)) for p in sequence[1:at]),
                            sequence)
            self.assertEqual(sequence[-1], recovery)              # then the directory entry

    def test_a_failed_parent_sync_then_a_retry_still_syncs_before_launch(self) -> None:
        real = cr._sync_dir_path

        def failing(path):
            raise OSError("injected parent sync failure")

        with mock.patch.object(cr, "_sync_dir_path", failing):
            with self.assertRaises(OSError):
                cr.write_managed_binding(self.dispatch_root, self.batch, self._payload())
        self.assertFalse(self._binding_path().exists())           # nothing may launch on it
        self.assertTrue((self.dispatch_root / cr._RECOVERY_DIR).is_dir())   # the dir now exists
        calls = []

        def spy(path):
            calls.append(str(path))
            return real(path)

        with mock.patch.object(cr, "_sync_dir_path", spy):
            cr.write_managed_binding(self.dispatch_root, self.batch, self._payload())
        self.assertEqual(calls[0], str(self.dispatch_root))        # the retry did NOT skip it
        self.assertTrue(self._binding_path().exists())

    def test_the_runner_never_launches_when_the_binding_is_not_durable(self) -> None:
        from . import test_composer_managed_runner as runner_tests

        rt = runner_tests.ComposerManagedRunnerTests("test_verified_exit_real_child_releases_exactly_once")
        rt.setUp()
        self.addCleanup(rt.doCleanups)
        req = rt._request("sync-fail")
        ctx = rt._prepare_context(req)
        launched = []
        real_dispatch = ctx["dispatcher"].dispatch
        ctx["dispatcher"].dispatch = lambda *a, **k: (launched.append(1), real_dispatch(*a, **k))[1]
        runner = runner_tests._runner(native_decoder=rt._decode_native)
        with mock.patch.object(cr, "write_managed_binding", side_effect=OSError("sync failed")):
            with self.assertRaises(cmr.ManagedRunnerHold) as raised:
                runner.run(request=req, **ctx)
        self.assertEqual(raised.exception.detail["reason"], "binding_unwritten")
        self.assertEqual(launched, [])

    def _seed_intent(self, *, marker: str | None = None) -> None:
        shutil.rmtree(self.batch_dir, ignore_errors=True)
        shutil.rmtree(self.dispatch_root / cr._RECOVERY_DIR, ignore_errors=True)
        self.batch_dir.mkdir(parents=True, mode=0o700)
        (self.batch_dir / cr._MANAGED_INTENT).write_text(
            json.dumps({"schema": 1, "request_sha256": "a" * 64, "intent_id": "i1", "binding": True}) + "\n")
        cr.write_managed_binding(self.dispatch_root, self.batch, self._payload())
        if marker is not None:
            cr._persist_kept(self.dispatch_root, marker, self.batch, "a" * 64)

    def test_cleanup_interrupted_anywhere_never_strands_an_intent_without_its_binding(self) -> None:
        """B3: the cleanup order (intent first, then binding and markers), interrupted
        after EVERY unlink and EVERY directory sync."""
        class Crash(BaseException):
            pass

        state = {"n": 0, "at": None}
        real_unlink, real_sync = Path.unlink, cr._sync_dir_path

        def step():
            state["n"] += 1
            if state["n"] == state["at"]:
                raise Crash()

        def unlink(path_self, *a, **k):
            result = real_unlink(path_self, *a, **k)
            step()
            return result

        def sync(path):
            result = real_sync(path)
            step()
            return result

        def run_cleanup():
            with mock.patch.object(Path, "unlink", unlink), mock.patch.object(cr, "_sync_dir_path", sync):
                cr._clear_managed_intent(self.batch_dir, self.dispatch_root)

        self._seed_intent(marker="refused")
        state.update(n=0, at=None)
        run_cleanup()                                    # uninterrupted: count the steps
        total = state["n"]
        self.assertGreaterEqual(total, 4)
        for k in range(1, total + 1):
            with self.subTest(interrupted_after_step=k):
                self._seed_intent(marker="refused")
                state.update(n=0, at=k)
                try:
                    run_cleanup()
                except Crash:
                    pass
                intent = (self.batch_dir / cr._MANAGED_INTENT).exists()
                if intent:      # a surviving intent never lost its binding or its decision
                    self.assertTrue(self._binding_path().exists())
                    self.assertTrue(cr._batch_file(self.dispatch_root, "refused", self.batch).exists())
                # the next tick finishes what was interrupted, and never reads
                # "intent without binding" as "no effect"
                state["at"] = None
                with mock.patch.object(cr, "REVIEWS", self.state / "reviews"):
                    cr._sweep_orphan_records(self.dispatch_root)
                if not intent:
                    self.assertFalse(self._binding_path().exists())
                    self.assertFalse(cr._batch_file(self.dispatch_root, "refused", self.batch).exists())

    def _recorded(self, fn):
        events = []
        real_unlink, real_sync = Path.unlink, cr._sync_dir_path

        def unlink(path_self, *a, **k):
            events.append(("unlink", str(path_self)))
            return real_unlink(path_self, *a, **k)

        def sync(path):
            events.append(("sync", str(path)))
            return real_sync(path)

        with mock.patch.object(Path, "unlink", unlink), mock.patch.object(cr, "_sync_dir_path", sync):
            fn()
        return events

    def test_the_normal_cleanup_and_the_orphan_sweep_run_the_same_order(self) -> None:
        intent = self.batch_dir / cr._MANAGED_INTENT
        binding = str(self._binding_path())
        refused = str(cr._batch_file(self.dispatch_root, "refused", self.batch))
        batch, recovery = str(self.batch_dir), str(self.dispatch_root / cr._RECOVERY_DIR)
        with mock.patch.object(cr, "REVIEWS", self.state / "reviews"):
            self._seed_intent(marker="refused")
            normal = self._recorded(
                lambda: cr._clear_managed_intent(self.batch_dir, self.dispatch_root))
            self.assertEqual(normal, [("unlink", str(intent)), ("sync", batch),
                                      ("unlink", binding), ("unlink", refused), ("sync", recovery)])
            # an interrupted cleanup left the records but not the intent: the sweep syncs
            # the batch directory FIRST (the intent's absence durable), only then removes
            self._seed_intent(marker="refused")
            intent.unlink()
            swept = self._recorded(lambda: cr._sweep_orphan_records(self.dispatch_root))
            self.assertEqual(swept, [("sync", batch), ("unlink", binding),
                                     ("unlink", refused), ("sync", recovery)])
            self.assertFalse(self._binding_path().exists())

    def test_the_orphan_sweep_interrupted_anywhere_loses_nothing_it_still_needs(self) -> None:
        class Crash(BaseException):
            pass

        state = {"n": 0, "at": None}
        real_unlink, real_sync = Path.unlink, cr._sync_dir_path

        def step():
            state["n"] += 1
            if state["n"] == state["at"]:
                raise Crash()

        def unlink(path_self, *a, **k):
            result = real_unlink(path_self, *a, **k)
            step()
            return result

        def sync(path):
            result = real_sync(path)
            step()
            return result

        def sweep():
            with mock.patch.object(Path, "unlink", unlink), mock.patch.object(cr, "_sync_dir_path", sync):
                cr._sweep_orphan_records(self.dispatch_root)

        with mock.patch.object(cr, "REVIEWS", self.state / "reviews"):
            self._seed_intent(marker="unresolved")
            (self.batch_dir / cr._MANAGED_INTENT).unlink()
            state.update(n=0, at=None)
            sweep()
            total = state["n"]
            self.assertGreaterEqual(total, 4)
            for k in range(1, total + 1):
                with self.subTest(interrupted_after_step=k):
                    self._seed_intent(marker="unresolved")
                    (self.batch_dir / cr._MANAGED_INTENT).unlink()
                    state.update(n=0, at=k)
                    try:
                        sweep()
                    except Crash:
                        pass
                    # (intent + binding) or (no intent): here the intent is gone, and
                    # whatever the interrupted sweep left, the next one finishes
                    self.assertFalse((self.batch_dir / cr._MANAGED_INTENT).exists())
                    state["at"] = None
                    sweep()
                    self.assertFalse(self._binding_path().exists())
                    self.assertFalse(cr._batch_file(self.dispatch_root, "unresolved", self.batch).exists())

    def _refusing_binding_runner(self):
        class Binding:
            writes_managed_binding = True

            def __call__(self, request):
                return cr.ManagedReviewResult("0" * 64, 0, b"", None, None)   # refused
        return Binding()

    def test_a_refusal_is_persisted_before_it_is_reported(self) -> None:
        order = []
        real = cr._hold_exit

        def spy(status, detail, batch=None, rc=2):
            order.append((status, cr._batch_file(self.dispatch_root, "refused", self.batch).exists()))
            return real(status, detail, batch, rc)

        with mock.patch.object(cr, "_hold_exit", spy):
            rc, emitted = self._run_managed(self._refusing_binding_runner())
        self.assertEqual(rc, 2)
        self.assertEqual(order[-1], ("hold:managed-receipt-unverified", True))   # durable first

    def test_a_refusal_that_cannot_be_persisted_is_a_named_hold_that_keeps_the_intent(self) -> None:
        with mock.patch.object(cr, "_persist_kept", side_effect=OSError("disk full")):
            rc, emitted = self._run_managed(self._refusing_binding_runner())
        self.assertEqual(rc, 2)
        self.assertEqual(emitted[-1]["status"], "hold:managed-refusal-unpersisted")
        self.assertTrue((self.batch_dir / cr._MANAGED_INTENT).exists())          # never cleared
        self.assertFalse(cr._batch_file(self.dispatch_root, "refused", self.batch).exists())

    def test_a_binding_whose_reservation_was_never_made_clears_as_no_effect(self) -> None:
        """A crash between the early binding and the lease reservation: nothing to cancel."""
        self.batch_dir.mkdir(parents=True, mode=0o700)
        (self.batch_dir / cr._MANAGED_INTENT).write_text(
            json.dumps({"schema": 1, "request_sha256": "a" * 64, "intent_id": "i1", "binding": True}) + "\n")
        (self.base / "run-9" / "job").mkdir(parents=True, mode=0o700)
        cr.write_managed_binding(self.dispatch_root, self.batch, self._payload(
            store_root=str(self.base / "run-9" / "job")))
        runner = self._fresh()
        rc, emitted = self._run_managed(runner)
        self.assertEqual(self._recovered(emitted)["outcome"], "no_effect_cleared")
        self.assertFalse(self._binding_path().exists())
        self.assertEqual(runner.calls, 1)

    def test_write_managed_binding_is_private_durable_and_atomic(self) -> None:
        self.batch_dir.mkdir(parents=True, mode=0o700)
        payload = {
            "schema": 1, "batch": self.batch,
            "intent_sha256": hashlib.sha256(b"x").hexdigest(),
            "operation_id": "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
            "job_id": "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb",
            "attempt_id": "cccccccc-cccc-4ccc-8ccc-cccccccccccc",
            "lease_binding_id": "b1",
            "store_root": str(self.base / "store"),
            "dispatch_root": str(self.dispatch_root),
            "broker_root": "",
        }
        cr.write_managed_binding(self.dispatch_root, self.batch, payload)
        bp = self._binding_path()
        self.assertEqual(bp.parent, self.dispatch_root / cr._RECOVERY_DIR)
        self.assertEqual(bp.parent.stat().st_mode & 0o777, 0o700)
        self.assertTrue(bp.is_file())
        self.assertEqual(bp.stat().st_mode & 0o777, 0o600)
        self.assertEqual(json.loads(bp.read_text()), payload)
        self.assertEqual(list(bp.parent.glob("*.tmp")), [])
        self.assertEqual(list(self.batch_dir.glob("*binding*")), [])

    def test_g2a_corrupt_binding_after_run_holds_without_advisory_ok_and_keeps_intent(self) -> None:
        from . import test_composer_managed_runner as runner_tests

        rt = runner_tests.ComposerManagedRunnerTests("test_verified_exit_real_child_releases_exactly_once")
        rt.setUp()
        self.addCleanup(rt.doCleanups)
        runner = runner_tests._runner(prepare=rt._prepare_context, native_decoder=rt._decode_native)

        class BindingCorruptingRunner:
            writes_managed_binding = True

            def __call__(self, r):
                res = runner(r)
                # Corrupt the binding file right after the run returns
                bp = cr._batch_file(rt.last_dispatch_root.parent, "binding", r.batch)
                bp.write_text("{corrupt-json", encoding="utf-8")
                return res

        # Drive through cr.main using rt's outbox/state and _LazyReceiptAuthority
        emitted = []
        orig_emit = cr._emit
        with mock.patch.object(cr, "_emit", side_effect=lambda d: (emitted.append(d), orig_emit(d))):
            rc = cr.main(managed_review=BindingCorruptingRunner(), receipt_authority=rt._authority())
        self.assertEqual(rc, 2)
        self.assertFalse(any(e.get("review") == "advisory-ok" for e in emitted))
        self.assertEqual(emitted[-1]["status"], "hold:binding_invalid")
        bdir = cr.REVIEWS / f"batch-{cr.build_batch(cr.load_outbox_bytes(cr.OUTBOX.read_bytes())[0])[0]}"
        self.assertTrue((bdir / cr._MANAGED_INTENT).exists())
        self.assertFalse(cr.MARKER.exists())

    def test_different_binding_from_verified_terminal_holds_and_keeps_intent(self) -> None:
        from . import test_composer_managed_runner as runner_tests

        rt = runner_tests.ComposerManagedRunnerTests("test_verified_exit_real_child_releases_exactly_once")
        rt.setUp()
        self.addCleanup(rt.doCleanups)
        runner = runner_tests._runner(prepare=rt._prepare_context, native_decoder=rt._decode_native)

        class BindingChangingRunner:
            writes_managed_binding = True

            def __call__(self, request):
                result = runner(request)
                path = cr._batch_file(rt.last_dispatch_root.parent, "binding", request.batch)
                binding = json.loads(path.read_text())
                binding["lease_binding_id"] = "different-lease-binding"
                path.write_text(json.dumps(binding) + "\n")
                return result

        emitted = []
        orig_emit = cr._emit
        with mock.patch.object(cr, "_emit", side_effect=lambda d: (emitted.append(d), orig_emit(d))):
            rc = cr.main(managed_review=BindingChangingRunner(), receipt_authority=rt._authority())
        self.assertEqual(rc, 2)
        self.assertEqual(emitted[-1]["status"], "hold:binding_invalid")
        self.assertFalse(any(e.get("review") == "advisory-ok" for e in emitted))
        batch = cr.build_batch(cr.load_outbox_bytes(cr.OUTBOX.read_bytes())[0])[0]
        self.assertTrue((cr.REVIEWS / f"batch-{batch}" / cr._MANAGED_INTENT).exists())
        self.assertFalse(cr.MARKER.exists())

    def test_g2a_stale_binding_with_different_intent_id_holds_binding_invalid(self) -> None:
        self.batch_dir.mkdir(parents=True, mode=0o700)
        digest = hashlib.sha256(b"same-request").hexdigest()
        (self.batch_dir / cr._MANAGED_INTENT).write_text(
            json.dumps({"schema": 1, "request_sha256": digest, "intent_id": "current-intent-id", "binding": True}) + "\n")
        cr.write_managed_binding(self.dispatch_root, self.batch, self._payload(
            intent_sha256=digest, intent_id="stale-intent-id",
            store_root=str(self.base / "run-stale" / "job")))
        runner = self._fresh()
        rc, emitted = self._run_managed(runner)
        self.assertEqual(rc, 2)
        self.assertEqual(emitted[-1]["status"], "hold:managed-reconciliation")
        self.assertEqual(self._ledger()[-1]["outcome"], "binding_invalid")
        self.assertEqual(runner.calls, 0)
        self.assertTrue((self.batch_dir / cr._MANAGED_INTENT).exists())

    def test_g2a_no_journal_lease_tuple_mismatch_refuses_cancellation(self) -> None:
        self.batch_dir.mkdir(parents=True, mode=0o700)
        digest = hashlib.sha256(b"tuple-mismatch").hexdigest()
        (self.batch_dir / cr._MANAGED_INTENT).write_text(
            json.dumps({"schema": 1, "request_sha256": digest, "intent_id": "i-tuple", "binding": True}) + "\n")
        from tools.swarmharness.test_id_fixtures import (
            fixture_job_id, mint_attempt_id, reserve_for_review)
        op_id = "11111111-1111-4111-8111-111111111112"
        att_id = mint_attempt_id(self.lease_store)
        job_id_lease = fixture_job_id("tuple-lease")
        job_id_binding = fixture_job_id("tuple-binding")
        reserve_for_review(
            self.lease_store, att_id, review_job_id=job_id_lease, binding_id="b-lease", host_id="example-host",
            provider="anthropic", pool_id="p1", slot_id="s1",
            evidence_digest="a" * 64,
            policy_revision=1, stop_generation=0, valid_until=9999999999,
            producer_code="claude_native", producer_instance_id="e" * 64)
        run_job = self.base / "run-tuple" / "job"
        run_job.mkdir(parents=True, mode=0o700)
        cr.write_managed_binding(self.dispatch_root, self.batch, {
            "schema": 1, "batch": self.batch, "intent_sha256": digest, "intent_id": "i-tuple",
            "operation_id": op_id, "job_id": job_id_binding, "attempt_id": att_id,
            "lease_binding_id": "b-lease", "store_root": str(run_job),
            "dispatch_root": str(self.dispatch_root), "broker_root": "",
        })
        runner = self._fresh()
        rc, emitted = self._run_managed(runner)
        self.assertEqual(rc, 2)
        self.assertEqual(emitted[-1]["status"], "hold:managed-reconciliation")
        self.assertEqual(self._ledger()[-1]["outcome"], "lease_tuple_mismatch")
        # Reservation was NOT cancelled!
        self.assertEqual(self.lease_store.get_lease(att_id).state, self.arl.LeaseState.RESERVED)

    def test_g2b_older_same_outbox_marker_with_refused_or_unresolved_intent_holds(self) -> None:
        outbox_digest = hashlib.sha256((self.state / "outbox.jsonl").read_bytes()).hexdigest()
        (self.state / "dispatch.json").write_text(json.dumps({
            "protocol": cr.REVIEW_PROTOCOL, "batch": self.batch,
            "snapshot_sha256": outbox_digest, "outbox_sha256": outbox_digest,
            "proposal_ids": ["p1"], "counts": {"reviewed": 1, "accepts": 1, "rebut": 0, "defers": 0},
            "route": {}, "status": "advisory-ok",
            "acceptance": {"lease_binding_id": "old-b", "attempt_id": "old-att", "request_sha256": "0" * 64},
            "dispatched_at": "2026-01-01T00:00:00Z", "review_dir": str(self.batch_dir),
        }) + "\n")
        self.batch_dir.mkdir(parents=True, mode=0o700)
        digest = hashlib.sha256(b"current-req").hexdigest()
        (self.batch_dir / cr._MANAGED_INTENT).write_text(
            json.dumps({"schema": 1, "request_sha256": digest, "intent_id": "i-cur", "binding": True}) + "\n")
        for kind in ("refused", "unresolved"):
            with self.subTest(kind=kind):
                for p in (self.dispatch_root / "recovery").glob("*.json"):
                    p.unlink()
                # a decision BOUND to the current intent (cycle 10: an unbound legacy
                # marker proves no attempt and is not what this test is about)
                cr._persist_kept(self.dispatch_root, kind, self.batch, digest, intent_id="i-cur")
                runner = self._fresh()
                rc, emitted = self._run_managed(runner)
                self.assertEqual(rc, 2)
                self.assertEqual(emitted[-1]["status"], "hold:managed-reconciliation")
                self.assertTrue(all(e.get("review") != "advisory-ok" and e.get("review") != "noop" for e in emitted))
                self.assertTrue((self.batch_dir / cr._MANAGED_INTENT).exists())
                self.assertEqual(runner.calls, 0)

    def test_g2b_substituted_terminal_native_fields_after_crash_refused_by_recovery(self) -> None:
        self.batch_dir.mkdir(parents=True, mode=0o700)
        digest = hashlib.sha256(b"sub-native").hexdigest()
        from tools.swarmharness.test_id_fixtures import (
            fixture_job_id, mint_attempt_id, reserve_for_review)
        op_id = "11111111-1111-4111-8111-111111111199"
        att_id = mint_attempt_id(self.lease_store)
        job_id = fixture_job_id("g2b-substituted")
        op_dir = self.dispatch_root / "ops" / op_id
        op_dir.mkdir(parents=True, mode=0o700)
        stdout_bytes = b"ok\n"
        (op_dir / "stdout").write_bytes(stdout_bytes)
        (op_dir / "stderr").write_bytes(b"")
        seal = {
            "stdout": {"bytes": len(stdout_bytes), "sha256": hashlib.sha256(stdout_bytes).hexdigest()},
            "stderr": {"bytes": 0, "sha256": hashlib.sha256(b"").hexdigest()},
        }
        j = self.bwa.Journal(op_dir / "journal.jsonl")
        j.append("opened", requested={"model": "m", "provider": "anthropic", "effort": "high"},
                 fingerprint="f" * 64)
        inv_digest = hashlib.sha256(b"inv").hexdigest()
        start_digest = hashlib.sha256(b"start").hexdigest()
        j.append("child_started", invocation_digest=inv_digest, broker_evidence=str(op_dir),
                 child={"operation_id": op_id, "pid": 123, "pgid": 123, "starttime": "1",
                        "boot_id": self.bwa._boot_id()})
        j.append("child_exited", child={"operation_id": op_id, "pid": 123},
                 exit=0, timed_out=False, capture_seal=seal)
        j.append("outcome", outcome={
            "requested": {"model": "m"}, "attested": {"model": "m"},
            "child": {"operation_id": op_id, "pid": 123}, "exit": 0,
            "result_status": "ok", "reasons": [], "warnings": [],
            "task_acceptance": "PENDING", "review_ready": True,
            "evidence_directory": str(op_dir), "broker_cause": None,
            "native_effect": "RELEASED",
        })
        att_real = hashlib.sha256(b"att-real").hexdigest()
        j.append("native_attested", session="sess-real", account_id="acct-1",
                 host_id="example-host", attestation_sha256=att_real,
                 terminal_digest=hashlib.sha256(b"term-real").hexdigest())
        j.read()
        exited = j.last("child_exited")
        outcome_row = j.last("outcome")
        from tools.swarmharness import review_jobs as jobs
        ev_payload = {
            "job_id": job_id, "attempt_id": att_id, "operation_id": op_id,
            "start_receipt_sha256": start_digest, "invocation_sha256": inv_digest,
            "child_exit_sha256": hashlib.sha256(jobs._bytes(exited)).hexdigest(),
            "request_sha256": digest, "snapshot_sha256": digest,
            "brief_sha256": digest, "route_sha256": digest, "outbox_sha256": digest,
            "journal_digest": hashlib.sha256(jobs._bytes(outcome_row)).hexdigest(),
            "stdout_sha256": seal["stdout"]["sha256"],
            "native_stdout_sha256": seal["stdout"]["sha256"],
            "exit_code": 0,
            # Substituted native fields in terminal-evidence.json!
            "session": "sess-forged", "account_id": "acct-1",
            "host_id": "example-host", "binding_id": "b1",
            "attestation_sha256": hashlib.sha256(b"att-forged").hexdigest(),
        }
        (op_dir / cr._TERMINAL_EVIDENCE).write_text(
            json.dumps(ev_payload, sort_keys=True, separators=(",", ":"), allow_nan=False) + "\n")
        res = reserve_for_review(
            self.lease_store, att_id, review_job_id=job_id, binding_id="b1", host_id="example-host",
            provider="anthropic", pool_id="p1", slot_id="s1",
            evidence_digest="a" * 64,
            policy_revision=1, stop_generation=0, valid_until=9999999999,
            producer_code="claude_native", producer_instance_id="e" * 64)
        self.assertTrue(self.lease_store.begin(
            att_id, policy_revision=1, stop_generation=0, evidence_digest="a" * 64,
            activation_challenge=res.lease.activation_challenge, activation_valid_until=9999999999).ok)
        (self.batch_dir / cr._MANAGED_INTENT).write_text(
            json.dumps({"schema": 1, "request_sha256": digest, "intent_id": "i-sub", "binding": True}) + "\n")
        run_job = self.base / "run-sub" / "job"
        run_job.mkdir(parents=True, mode=0o700)
        cr.write_managed_binding(self.dispatch_root, self.batch, {
            "schema": 1, "batch": self.batch, "intent_sha256": digest, "intent_id": "i-sub",
            "operation_id": op_id, "job_id": job_id, "attempt_id": att_id,
            "lease_job_id": self.lease_store.get_lease(att_id).job_id,
            "lease_binding_id": "b1", "store_root": str(run_job),
            "dispatch_root": str(self.dispatch_root), "broker_root": "",
        })
        verified_stub = (True, "", "", {
            "raw_stdout": stdout_bytes, "raw_stderr": b"",
            "start_receipt_sha256": start_digest, "invocation_sha256": inv_digest,
            "child_exit_sha256": ev_payload["child_exit_sha256"],
            "journal_digest": ev_payload["journal_digest"], "child_pid": 123,
        })
        runner = self._fresh()
        with mock.patch.object(cr, "verify_job_exit_and_captures", return_value=verified_stub):
            rc, emitted = self._run_managed(runner)
        self.assertEqual(rc, 2)
        self.assertEqual(emitted[-1]["status"], "hold:managed-reconciliation")
        self.assertEqual(self.lease_store.get_lease(att_id).state, self.arl.LeaseState.STARTING)
        self.assertTrue((self.batch_dir / cr._MANAGED_INTENT).exists())
        self.assertEqual(runner.calls, 0)


class Cycle15ManagedTickTests(unittest.TestCase):
    def test_cycle15_legacy_wrapper_check_uses_strict_lstat(self) -> None:
        import errno
        tick = _load_managed_tick_module()
        sources = {"tools.swarmharness.composer_review": (b"expected-bytes", False)}
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            with mock.patch.dict(os.environ, {"HOME": str(home)}):
                with mock.patch.object(
                    tick.os, "lstat", side_effect=PermissionError(errno.EACCES, "denied")
                ):
                    self.assertFalse(tick._legacy_wrapper_current(sources))
                with mock.patch.object(
                    tick.os, "lstat", side_effect=OSError(errno.EIO, "io error")
                ):
                    self.assertFalse(tick._legacy_wrapper_current(sources))
                with mock.patch.object(
                    tick.os, "lstat", side_effect=FileNotFoundError(errno.ENOENT, "absent")
                ):
                    self.assertTrue(tick._legacy_wrapper_current(sources))


class Cycle16MinerPinTests(_CallsiteBase):
    def _managed_config(self) -> dict:
        staged = self._stage_generation()
        return {
            "expected_digest": staged.package_digest,
            "generation_dir": str(staged.generation_dir),
            "enrollment_path": str(self.enrollment_path),
        }

    def test_cycle16_old_unlocked_miner_refuses_managed_startup(self) -> None:
        tick = _load_managed_tick_module()
        cfg = self._managed_config()
        legacy_bin = self.home / ".local/bin"
        legacy_bin.mkdir(parents=True, exist_ok=True)
        (legacy_bin / "composer-tick.py").write_text(
            "#!/usr/bin/env python3\n# legacy unlocked miner\n", encoding="utf-8"
        )
        with self.assertRaises(tick.Refusal) as caught:
            tick.run_managed_tick(cfg)
        self.assertEqual(caught.exception.diagnostic, "managed-tick-refused:legacy-miner-stale")
        self.assertEqual(caught.exception.code, tick.EXIT_LEGACY_ACTIVE)

    def test_cycle16_lock_aware_miner_allows_managed_startup(self) -> None:
        tick = _load_managed_tick_module()
        cfg = self._managed_config()
        legacy_bin = self.home / ".local/bin"
        legacy_bin.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(
            REPO_ROOT / "tools/swarmharness/composer-tick.py",
            legacy_bin / "composer-tick.py",
        )
        orig_meta_path = list(sys.meta_path)
        orig_tools_modules = {k: v for k, v in sys.modules.items()
                              if k == "tools" or k.startswith("tools.")}
        def _restore_import_state() -> None:
            sys.meta_path[:] = orig_meta_path
            for k in list(sys.modules):
                if k == "tools" or k.startswith("tools."):
                    del sys.modules[k]
            sys.modules.update(orig_tools_modules)
        self.addCleanup(_restore_import_state)
        # Reaches review stage (returns non-zero hold when unenrolled, never a miner refusal).
        rc = tick.run_managed_tick(cfg)
        self.assertEqual(rc, 2)

    def test_cycle16_unreadable_miner_refuses_managed_startup(self) -> None:
        import errno
        tick = _load_managed_tick_module()
        cfg = self._managed_config()
        legacy_bin = self.home / ".local/bin"
        legacy_bin.mkdir(parents=True, exist_ok=True)
        miner = legacy_bin / "composer-tick.py"
        shutil.copyfile(REPO_ROOT / "tools/swarmharness/composer-tick.py", miner)
        miner.chmod(0o000)
        self.addCleanup(lambda: miner.chmod(0o600) if miner.exists() else None)
        with self.assertRaises(tick.Refusal) as caught:
            tick.run_managed_tick(cfg)
        self.assertEqual(caught.exception.diagnostic, "managed-tick-refused:legacy-miner-stale")
        self.assertEqual(caught.exception.code, tick.EXIT_LEGACY_ACTIVE)

        # Strict lstat: any non-ENOENT error (e.g. EACCES, EIO) refuses; only ENOENT is absent.
        with mock.patch.object(
            tick.os, "lstat", side_effect=PermissionError(errno.EACCES, "denied")
        ):
            self.assertFalse(tick._legacy_miner_current({}))
        with mock.patch.object(
            tick.os, "lstat", side_effect=OSError(errno.EIO, "io error")
        ):
            self.assertFalse(tick._legacy_miner_current({}))
        with mock.patch.object(
            tick.os, "lstat", side_effect=FileNotFoundError(errno.ENOENT, "absent")
        ):
            self.assertTrue(tick._legacy_miner_current({}))


class Cycle17MinerUpgradeAndRunningTests(_CallsiteBase):
    def _restore_imports(self) -> None:
        orig_meta_path = list(sys.meta_path)
        orig_tools_modules = {
            k: v for k, v in sys.modules.items() if k == "tools" or k.startswith("tools.")
        }

        def _restore() -> None:
            sys.meta_path[:] = orig_meta_path
            for k in list(sys.modules):
                if k == "tools" or k.startswith("tools."):
                    del sys.modules[k]
            sys.modules.update(orig_tools_modules)

        self.addCleanup(_restore)

    def test_cycle17_fake_proc_old_miner_holds_new_miner_proceeds_unreadable_holds(self) -> None:
        import fcntl

        tick = _load_managed_tick_module()
        staged = self._stage_generation()
        cfg = {
            "expected_digest": staged.package_digest,
            "generation_dir": str(staged.generation_dir),
            "enrollment_path": str(self.enrollment_path),
        }
        legacy_bin = self.home / ".local/bin"
        legacy_bin.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(
            REPO_ROOT / "tools/swarmharness/composer-tick.py",
            legacy_bin / "composer-tick.py",
        )
        self._restore_imports()

        fake_proc = self.home / "fake_proc"
        pid_dir = fake_proc / "4242"
        (pid_dir / "fd").mkdir(parents=True)
        (pid_dir / "cmdline").write_bytes(
            b"/usr/bin/python3\x00/home/user/.local/bin/composer-tick.py\x00"
        )

        # 1. Old miner running (no generation flock) -> named hold.
        with mock.patch.object(tick, "_PROC_ROOT", str(fake_proc)):
            with self.assertRaises(tick.Refusal) as caught:
                tick.run_managed_tick(cfg)
            self.assertEqual(caught.exception.diagnostic, "managed-tick-held:legacy-miner-running")
            self.assertEqual(caught.exception.code, tick.EXIT_LEGACY_ACTIVE)

        # 2. New miner running (holds shared generation flock stamped with protocol 1) -> proceed.
        state_dir = self.home / ".yggterm/swarm/composer"
        state_dir.mkdir(parents=True, exist_ok=True)
        gen_lock = state_dir / "miner-generation.lock"
        lock_fd = os.open(gen_lock, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        self.addCleanup(lambda: os.close(lock_fd))
        fcntl.flock(lock_fd, fcntl.LOCK_SH)
        os.pwrite(lock_fd, b"1\n", 0)
        (pid_dir / "fd" / "3").symlink_to(gen_lock)

        with mock.patch.object(tick, "_PROC_ROOT", str(fake_proc)):
            rc = tick.run_managed_tick(cfg)
            self.assertEqual(rc, 2)

        # 3. Unreadable /proc/<pid>/cmdline entry -> fail-closed hold.
        bad_pid = fake_proc / "9999"
        bad_pid.mkdir()
        bad_cmd = bad_pid / "cmdline"
        bad_cmd.write_bytes(b"")
        bad_cmd.chmod(0o000)
        self.addCleanup(lambda: bad_cmd.chmod(0o600) if bad_cmd.exists() else None)
        with mock.patch.object(tick, "_PROC_ROOT", str(fake_proc)):
            with self.assertRaises(tick.Refusal) as caught:
                tick.run_managed_tick(cfg)
            self.assertEqual(caught.exception.diagnostic, "managed-tick-held:legacy-miner-running")
            self.assertEqual(caught.exception.code, tick.EXIT_LEGACY_ACTIVE)

    def test_cycle17_staged_pinned_new_miner_upgrade_accepted(self) -> None:
        from tools.swarmharness import stage_managed_composer as smc

        tick = _load_managed_tick_module()
        self.assertIn("Miner-upgrade sequence", tick.__doc__ or "")
        self.assertIn("OUTBOX_LOCK_PROTOCOL", tick.__doc__ or "")

        staged_v1 = self._stage_generation()
        cfg_v1 = {
            "expected_digest": staged_v1.package_digest,
            "generation_dir": str(staged_v1.generation_dir),
            "enrollment_path": str(self.enrollment_path),
        }
        upgraded_miner = (
            REPO_ROOT / "tools/swarmharness/composer-tick.py"
        ).read_bytes() + b"\n# upgraded lock-aware miner v2\n"
        legacy_bin = self.home / ".local/bin"
        legacy_bin.mkdir(parents=True, exist_ok=True)
        (legacy_bin / "composer-tick.py").write_bytes(upgraded_miner)

        # Old generation refuses the upgraded miner until a matching generation is staged.
        with self.assertRaises(tick.Refusal) as caught:
            tick.run_managed_tick(cfg_v1)
        self.assertEqual(caught.exception.diagnostic, "managed-tick-refused:legacy-miner-stale")

        # Stage and pin the new generation with the upgraded miner, then startup accepts it.
        self._restore_imports()
        with mock.patch.object(smc, "_read_miner_source_once", return_value=upgraded_miner):
            manifest_v2 = smc.build_manifest(REPO_ROOT / "tools/swarmharness")
            staged_v2 = smc.stage_managed_composer(
                REPO_ROOT / "tools/swarmharness",
                self.home / "staging-v2",
                manifest_v2,
                generation_id="gen-c17-v2",
            )
        cfg_v2 = {
            "expected_digest": staged_v2.package_digest,
            "generation_dir": str(staged_v2.generation_dir),
            "enrollment_path": str(self.enrollment_path),
        }
        with mock.patch.object(tick, "_PROC_ROOT", str(self.home / "empty_proc")):
            (self.home / "empty_proc").mkdir(exist_ok=True)
            rc = tick.run_managed_tick(cfg_v2)
            self.assertEqual(rc, 2)

    def test_cycle17_miner_holds_shared_generation_flock_during_run(self) -> None:
        import fcntl

        fake_home = self.home / "miner_home"
        kernel_dir = fake_home / ".yggterm/swarm/composer/kernel"
        cfg_dir = fake_home / ".yggterm/config/swarm"
        state_dir = fake_home / ".yggterm/swarm/composer"
        kernel_dir.mkdir(parents=True)
        cfg_dir.mkdir(parents=True)
        (cfg_dir / "composer-sources.json").write_text("{}", encoding="utf-8")
        (kernel_dir / "composer_discovery.py").write_text(
            "def expand_enrollments(sources, state_dir=None, bounds=None):\n"
            "    return {}, {'files_known_total': 0, 'files_enrolled_total': 0,\n"
            "                'newly_discovered_total': 0, 'coverage': 1.0, 'roots': []}\n",
            encoding="utf-8",
        )
        (kernel_dir / "composer.py").write_text(
            "import fcntl, os\n"
            "from pathlib import Path\n"
            "def tick(*args, state_dir=None, **kwargs):\n"
            "    lock_path = Path(state_dir) / 'miner-generation.lock'\n"
            "    assert lock_path.read_text(encoding='utf-8').strip() == '1'\n"
            "    fd = os.open(lock_path, os.O_RDONLY)\n"
            "    try:\n"
            "        try:\n"
            "            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)\n"
            "        except BlockingIOError:\n"
            "            return {'notes': []}\n"
            "        raise AssertionError('miner-generation.lock was not held during run')\n"
            "    finally:\n"
            "        os.close(fd)\n",
            encoding="utf-8",
        )
        (kernel_dir / "composer_review.py").write_text(
            "def main():\n    return 0\n", encoding="utf-8"
        )
        proc = subprocess.run(
            [sys.executable, "-B", str(REPO_ROOT / "tools/swarmharness/composer-tick.py")],
            env={"HOME": str(fake_home), "PATH": os.environ.get("PATH", "")},
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        fd = os.open(state_dir / "miner-generation.lock", os.O_RDONLY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


class Cycle18MinerFenceTests(_ManagedRunBase):
    def _restore_imports(self) -> None:
        orig_meta_path = list(sys.meta_path)
        orig_tools_modules = {
            k: v for k, v in sys.modules.items() if k == "tools" or k.startswith("tools.")
        }

        def _restore() -> None:
            sys.meta_path[:] = orig_meta_path
            for k in list(sys.modules):
                if k == "tools" or k.startswith("tools."):
                    del sys.modules[k]
            sys.modules.update(orig_tools_modules)

        self.addCleanup(_restore)

    def _setup_tick_and_cfg(self):
        tick = _load_managed_tick_module()
        staged = self._stage_generation()
        cfg = {
            "expected_digest": staged.package_digest,
            "generation_dir": str(staged.generation_dir),
            "enrollment_path": str(self.enrollment_path),
        }
        legacy_bin = self.home / ".local/bin"
        legacy_bin.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(
            REPO_ROOT / "tools/swarmharness/composer-tick.py",
            legacy_bin / "composer-tick.py",
        )
        self._restore_imports()
        return tick, cfg, legacy_bin / "composer-tick.py"

    def test_cycle18_installed_miner_swapped_between_a_and_c_holds(self) -> None:
        tick, cfg, miner_path = self._setup_tick_and_cfg()

        def swap_during_scan(*_a, **_kw) -> bool:
            tmp = miner_path.with_suffix(".tmp")
            tmp.write_text("#!/usr/bin/env python3\n# swapped old miner\n", encoding="utf-8")
            os.replace(tmp, miner_path)
            return False

        with mock.patch.object(tick, "_legacy_miner_running", side_effect=swap_during_scan):
            with self.assertRaises(tick.Refusal) as caught:
                tick.run_managed_tick(cfg)
        self.assertEqual(caught.exception.diagnostic, "managed-tick-held:legacy-miner-changed")
        self.assertEqual(caught.exception.code, tick.EXIT_LEGACY_ACTIVE)

    def _run_with_commit_hook(self, tick, cfg, *, spawn_old_miner_during_review: bool):
        fake_proc = self.home / "fake_proc"
        fake_proc.mkdir(parents=True, exist_ok=True)
        state = self.home / "state"
        state.mkdir(parents=True, exist_ok=True)
        fields = {
            "STATE": state, "OUTBOX": state / "outbox.jsonl", "MARKER": state / "dispatch.json",
            "REVIEWS": state / "reviews", "LOCK": state / "lock", "ATTEMPTS": state / "attempts.json",
            "HOLDS": state / "holds.jsonl", "LEDGER": state / "route.json",
            "OBSERVATIONS": state / "observations.jsonl", "NEEDS": state / "needs.json",
            "CURSORS": state / "cursors.json",
        }
        (state / "outbox.jsonl").write_bytes(json.dumps(self.proposal).encode("utf-8") + b"\n")
        inner_runner = self._stub_runner()

        def hooked_runner(request):
            if spawn_old_miner_during_review:
                pid_dir = fake_proc / "4242"
                (pid_dir / "fd").mkdir(parents=True, exist_ok=True)
                (pid_dir / "cmdline").write_bytes(
                    b"/usr/bin/python3\x00/home/user/.local/bin/composer-tick.py\x00"
                )
            return inner_runner(request)

        pinned = dispatch_tests._PinnedFixtureRunner(hooked_runner)
        authority = dispatch_tests._FixtureAuthority(pinned)
        fake_entry = mock.Mock()
        fake_entry.build_managed_dispatch.return_value = mock.Mock(
            runner=pinned,
            receipt_authority=authority,
            quota_source_factory=None,
        )
        real_import = tick.importlib.import_module
        emitted = []
        with dispatch_tests.fixture_publication_barrier(), \
             mock.patch.object(tick, "_PROC_ROOT", str(fake_proc)), \
             mock.patch.object(tick, "install_verified_finder", return_value=None), \
             mock.patch.object(tick.importlib, "import_module", side_effect=lambda n: (
                 cr if n.endswith("composer_review") else
                 fake_entry if n.endswith("composer_managed_entry") else real_import(n))), \
             mock.patch.multiple(cr, **fields), \
             mock.patch.object(cr, "host_id", return_value="example-host"), \
             mock.patch.object(cr, "select_route", return_value=(self.selection, {}, 1)), \
             mock.patch.object(cr, "post_board", return_value="fixture"), \
             mock.patch.object(cr, "_emit", side_effect=emitted.append), \
             mock.patch.object(cr, "_managed_presence_check", return_value=False), \
             mock.patch.object(cr, "resolve_transport", side_effect=AssertionError("direct")):
            rc = tick.run_managed_tick(cfg)
        return rc, emitted, state

    def test_cycle18_old_miner_between_scan_and_commit_holds(self) -> None:
        tick, cfg, _ = self._setup_tick_and_cfg()
        rc, emitted, state = self._run_with_commit_hook(
            tick, cfg, spawn_old_miner_during_review=True
        )
        self.assertNotEqual(rc, 0)
        self.assertEqual(emitted[-1]["status"], "hold:legacy-miner-running")
        self.assertFalse((state / "dispatch.json").exists())

    def test_cycle18_clean_miner_fence_proceeds(self) -> None:
        # Control: clean path with pinned lock-aware miner and no old miner proceeds.
        tick, cfg, _ = self._setup_tick_and_cfg()
        rc, emitted, state = self._run_with_commit_hook(
            tick, cfg, spawn_old_miner_during_review=False
        )
        self.assertEqual(rc, 0)
        self.assertEqual(emitted[-1]["review"], "advisory-ok")
        self.assertTrue((state / "dispatch.json").exists())


def setUpModule():
    from tools.swarmharness.test_scheduler_fixture import SchedulerFixture
    global _scheduler_fixture
    _scheduler_fixture = SchedulerFixture()


def tearDownModule():
    _scheduler_fixture.close()


if __name__ == "__main__":
    unittest.main()
