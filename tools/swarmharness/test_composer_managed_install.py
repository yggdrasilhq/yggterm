# test_composer_managed_install.py
"""Tests for bounded, hash-pinned, atomic staging of tools.swarmharness."""

from __future__ import annotations

import copy
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tools.swarmharness import stage_managed_composer as smc
from .dispatch_testkit import make_tree_writable as _make_tree_writable

FAKE_MODULE_SOURCES: dict[str, str] = {
    "durable_fs.py": "def sync_dir(path):\n    pass\n",
    "swarmconfig.py": "from . import durable_fs\nCONFIG_VERSION = 1\ndef get_config():\n    return {'version': CONFIG_VERSION}\n",
    "session_review.py": (
        "from . import durable_fs\n"
        "class SessionReview:\n    pass\n"
        "def _canonical(x):\n    return x\n"
        "def _sha(x):\n    return 'sha'\n"
        "def _live_digest(x):\n    return 'live'\n"
        "def _subject_identity(x):\n    return 'subj'\n"
        "def _now():\n    return 0\n"
    ),
    "brain_route.py": (
        "from . import durable_fs\n"
        "from . import swarmconfig as _sc\n"
        "def route():\n    return _sc.get_config()\n"
    ),
    "brain_observations.py": (
        "from . import brain_route as br\n"
        "def observe():\n    return br.route()\n"
    ),
    "composer_review.py": (
        "from . import auth_lease_authority as ala\n"
        "from . import brain_observations as bo\n"
        "from . import brain_route as br\n"
        "from . import broker_worker_adapter as bwa\n"
        "from . import durable_fs\n"
        "from . import review_jobs as jobs\n"
        "from . import swarmconfig as sc\n"
        "def startup_check():\n    return (bo.observe(), br.route(), sc.CONFIG_VERSION)\n"
    ),
    "composer_managed_runner.py": (
        "from . import broker_worker_adapter as bwa\n"
        "from . import composer_review as cr\n"
        "from . import durable_fs\n"
        "from . import review_jobs as jobs\n"
        "from .auth_run_lease import LeaseState, ReleaseReceipt\n"
        "from .native_auth_observation import PRODUCER_CONTRACTS\n"
        "class ManagedComposerRunner:\n    pass\n"
        "class ManagedRunnerHold(Exception):\n    pass\n"
        "class QualifiedProducerRegistration:\n    pass\n"
    ),
    "auth_lease_authority.py": (
        "from . import composer_managed_entry as entry\n"
        "from .auth_run_lease import LeaseStore\n"
        "class RemoteLeaseStore:\n    pass\n"
    ),
    "composer_managed_entry.py": (
        "from . import auth_lease_authority as ala\n"
        "from . import composer_review as cr\n"
        "from .auth_run_lease import LeaseStore\n"
        "from .composer_managed_runner import ManagedComposerRunner, QualifiedProducerRegistration\n"
        "from .native_auth_observation import PRODUCER_CONTRACTS\n"
        "from .native_claude_producer import CLAUDE_PRODUCER_CODE, NativeClaudeProducer\n"
        "from .native_codex_producer import CODEX_PRODUCER_CODE, NativeCodexProducer\n"
        "from . import composer_managed_assembly as cma\n"
        "from . import worker_entry as _entry\n"
        "def build_managed_runner(config):\n    return ManagedComposerRunner()\n"
    ),
    "composer_managed_assembly.py": (
        "from . import brain_route as br\n"
        "from . import broker_worker_adapter as bwa\n"
        "from . import composer_review as cr\n"
        "from . import durable_fs\n"
        "from . import review_invocation as invocation\n"
        "from . import review_jobs as jobs\n"
        "from . import review_policy as policy_module\n"
        "from . import review_stage\n"
        "from . import worker_entry as entry\n"
        "from . import auth_lease_authority as ala\n"
        "from .auth_run_admission import AdmissionController\n"
        "from .composer_managed_runner import ManagedComposerRunner\n"
        "from . import native_auth_observation as nao\n"
        "from .native_claude_producer import NativeClaudeProducer\n"
        "from .native_codex_producer import NativeCodexProducer\n"
        "from .review_completion import Admission\n"
    ),
    "native_claude_producer.py": (
        "from .native_auth_observation import PRODUCER_CONTRACTS\n"
        "CLAUDE_PRODUCER_CODE = 'claude_native'\n"
        "class NativeClaudeProducer:\n    pass\n"
    ),
    "native_codex_producer.py": (
        "from .native_auth_observation import PRODUCER_CONTRACTS\n"
        "CODEX_PRODUCER_CODE = 'codex_native'\n"
        "class NativeCodexProducer:\n    pass\n"
    ),
    "auth_pool.py": (
        "class PrelaunchDecision:\n    pass\n"
        "def decide_prelaunch():\n    return PrelaunchDecision()\n"
    ),
    "auth_pool_antigravity.py": (
        "def antigravity_observation(*args, **kwargs):\n    return {}\n"
    ),
    "auth_pool_codex.py": (
        "def codex_observation(*args, **kwargs):\n    return {}\n"
    ),
    "native_auth_observation.py": (
        "from . import durable_fs\n"
        "from .auth_pool_antigravity import antigravity_observation\n"
        "from .auth_pool_codex import codex_observation\n"
        "PRODUCER_CONTRACTS = {}\n"
        "def require_activation_evidence(*args, **kwargs):\n    return {}\n"
        "def executable_refusal(path):\n    return None\n"
    ),
    "auth_run_lease.py": (
        "class StartRefused(Exception):\n    pass\n"
        "class BeginReceipt:\n    pass\n"
        "class LeaseRecord:\n    pass\n"
        "class LeaseState:\n    pass\n"
        "class LeaseStore:\n    pass\n"
        "class ReserveReceipt:\n    pass\n"
        "class ReleaseReceipt:\n    pass\n"
    ),
    "auth_run_admission.py": (
        "from .auth_pool import PrelaunchDecision, decide_prelaunch\n"
        "from .auth_run_lease import (\n"
        "    BeginReceipt, LeaseRecord, LeaseState, LeaseStore, ReserveReceipt,\n"
        ")\n"
        "from .native_auth_observation import require_activation_evidence\n"
        "class AdmissionController:\n    pass\n"
    ),
    "review_completion.py": (
        "from .session_review import SessionReview, _canonical, _sha, _live_digest\n"
        "class Admission:\n    pass\n"
        "class Job:\n    pass\n"
        "def _parse(x):\n    return x\n"
        "def binding_digest(x):\n    return _sha(x)\n"
    ),
    "review_jobs.py": (
        "from .review_completion import Admission, _parse\n"
        "def job_ready():\n    return True\n"
    ),
    "review_snapshot.py": "from . import durable_fs\nSNAPSHOT_OK = True\n",
    "review_stage.py": (
        "from . import durable_fs\n"
        "from . import review_jobs as jobs\n"
        "from . import review_snapshot as capture\n"
        "from .review_completion import Admission, Job, _parse, binding_digest\n"
        "from .session_review import SessionReview, _subject_identity, _now\n"
        "PROTOCOL = 'v1'\n"
    ),
    "review_invocation.py": (
        "from . import review_jobs as jobs\n"
        "from . import review_snapshot as storage\n"
        "from .auth_run_admission import AdmissionController\n"
        "from .auth_run_lease import StartRefused\n"
        "from .review_stage import PROTOCOL\n"
    ),
    "review_policy.py": (
        "from . import swarmconfig as sc\n"
        "from .review_completion import Admission, _parse, binding_digest\n"
        "POLICY_VERSION = sc.CONFIG_VERSION\n"
    ),
    "worker_entry.py": "from . import durable_fs\nWORKER_READY = True\n",
    "broker_worker_adapter.py": (
        "from . import durable_fs\n"
        "from . import review_invocation as broker_module\n"
        "from . import review_jobs as jobs\n"
        "from . import review_policy as policy_module\n"
        "from . import review_snapshot as storage\n"
        "from . import worker_entry as entry\n"
        "from .auth_run_admission import AdmissionController\n"
        "from .native_auth_observation import executable_refusal\n"
    ),
}


def _populate_fake_source(root: Path) -> Path:
    pkg_src = root / "tools" / "swarmharness"
    pkg_src.mkdir(parents=True, exist_ok=True)
    for name, content in FAKE_MODULE_SOURCES.items():
        (pkg_src / name).write_text(content, encoding="utf-8")
    (pkg_src / "unlisted_extra.py").write_text("UNLISTED = True\n", encoding="utf-8")
    (pkg_src / "subdir").mkdir()
    (pkg_src / "subdir" / "nested.py").write_text("NESTED = True\n", encoding="utf-8")
    return pkg_src



class ManagedComposerInstallTests(unittest.TestCase):
    def _tempdir(self) -> Path:
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        root = Path(td.name)
        self.addCleanup(_make_tree_writable, root)
        return root

    def test_closed_module_set_matches_transitive_closure(self) -> None:
        closure = smc.compute_transitive_closure()
        self.assertEqual(closure, smc.CLOSED_MODULE_SET)
        self.assertEqual(len(closure), 26)
        self.assertEqual(set(FAKE_MODULE_SOURCES.keys()), closure)

    def test_ast_closure_derivation_and_import_forms(self) -> None:
        tmp_path = self._tempdir()
        src_root = tmp_path / "src"
        _populate_fake_source(src_root)
        derived = smc.derive_transitive_deps(src_root)
        declared = {k: tuple(sorted(v)) for k, v in smc.TRANSITIVE_DEPS.items()}
        self.assertEqual(derived, declared)

        sample = (
            "import importlib\n"
            "import tools.swarmharness.auth_pool\n"
            "from swarmharness import auth_run_lease\n"
            "def f():\n"
            "    try:\n"
            "        from . import swarmconfig\n"
            "    except ImportError:\n"
            "        import swarmconfig\n"
            "    importlib.import_module('tools.swarmharness.worker_entry')\n"
            "    open('data.json')\n"
            "    return __file__\n"
        )
        self.assertEqual(
            smc.extract_internal_deps("composer_review.py", sample),
            {"auth_pool.py", "auth_run_lease.py", "swarmconfig.py", "worker_entry.py"},
        )
        self.assertEqual(
            smc.scan_asset_references("composer_review.py", sample),
            ["composer_review.py:__file__", "composer_review.py:open"],
        )

    def test_repo_sources_match_declared_transitive_deps(self) -> None:
        repo_pkg_dir = Path(__file__).resolve().parent
        if not all((repo_pkg_dir / m).is_file() for m in smc.CLOSED_MODULE_SET):
            self.skipTest("Full repo package sources not present alongside test")
        derived = smc.derive_transitive_deps(repo_pkg_dir)
        declared = {k: tuple(sorted(v)) for k, v in smc.TRANSITIVE_DEPS.items()}
        self.assertEqual(derived, declared)

    def test_stage_and_import_smoke_in_isolated_root(self) -> None:
        tmp_path = self._tempdir()
        src_root = tmp_path / "src"
        _populate_fake_source(src_root)
        staging_root = tmp_path / "staging"

        manifest = smc.build_manifest(src_root, source_revision="rev-test-1")
        result = smc.stage_managed_composer(
            src_root, staging_root, manifest, generation_id="gen-001"
        )

        self.assertEqual(result.generation_id, "gen-001")
        self.assertEqual(result.module_count, 26)
        pkg_dir = result.generation_dir / "tools" / "swarmharness"
        self.assertFalse((pkg_dir / "unlisted_extra.py").exists())
        self.assertFalse((pkg_dir / "subdir").exists())
        self.assertFalse((pkg_dir / "__pycache__").exists())
        self.assertEqual(stat.S_IMODE(os.lstat(result.generation_dir).st_mode), 0o555)
        self.assertEqual(stat.S_IMODE(os.lstat(pkg_dir).st_mode), 0o555)
        self.assertEqual(stat.S_IMODE(os.lstat(pkg_dir / "swarmconfig.py").st_mode), 0o444)

        smc.verify_staged_generation(result.generation_dir, manifest, run_smoke=True)

    def test_stage_and_verify_work_from_any_working_directory(self) -> None:
        tmp_path = self._tempdir()
        src_root = tmp_path / "src"
        _populate_fake_source(src_root)
        manifest = smc.build_manifest(src_root, source_revision="rev-test-rel")
        previous = os.getcwd()
        self.addCleanup(os.chdir, previous)
        os.chdir(tmp_path)
        result = smc.stage_managed_composer(
            Path("src"), Path("staging"), manifest, generation_id="gen-rel"
        )
        self.assertEqual(result.generation_id, "gen-rel")
        self.assertFalse(result.generation_dir.is_absolute())
        verified = smc.verify_staged_generation(
            result.generation_dir, manifest, run_smoke=True
        )
        self.assertEqual(verified["package_digest"], manifest["package_digest"])

    def test_missing_source_input_fails_closed(self) -> None:
        tmp_path = self._tempdir()
        src_root = tmp_path / "src"
        pkg_src = _populate_fake_source(src_root)
        manifest = smc.build_manifest(src_root)

        (pkg_src / "auth_run_lease.py").unlink()
        staging_root = tmp_path / "staging"
        with self.assertRaises(smc.MissingInputError):
            smc.stage_managed_composer(src_root, staging_root, manifest, generation_id="gen-miss")
        self.assertFalse((staging_root / "generations" / "gen-miss").exists())

    def test_byte_mismatch_detected_on_source_and_fake_staged_root(self) -> None:
        tmp_path = self._tempdir()
        src_root = tmp_path / "src"
        pkg_src = _populate_fake_source(src_root)
        manifest = smc.build_manifest(src_root)

        (pkg_src / "review_policy.py").write_text(
            FAKE_MODULE_SOURCES["review_policy.py"] + " ", encoding="utf-8"
        )
        staging_root = tmp_path / "staging"
        with self.assertRaises(smc.ByteMismatchError):
            smc.stage_managed_composer(src_root, staging_root, manifest, generation_id="gen-bad")

        (pkg_src / "review_policy.py").write_text(
            FAKE_MODULE_SOURCES["review_policy.py"], encoding="utf-8"
        )
        result = smc.stage_managed_composer(
            src_root, staging_root, manifest, generation_id="gen-good"
        )
        tampered_file = result.generation_dir / "tools" / "swarmharness" / "review_policy.py"
        os.chmod(tampered_file.parent, 0o755)
        os.chmod(tampered_file, 0o644)
        tampered_file.write_text("# tampered\n", encoding="utf-8")

        with self.assertRaises(smc.ByteMismatchError):
            smc.verify_staged_generation(result.generation_dir, manifest, run_smoke=False)

    def test_initializer_tamper_detected_and_bound_in_digest(self) -> None:
        tmp_path = self._tempdir()
        src_root = tmp_path / "src"
        _populate_fake_source(src_root)
        manifest = smc.build_manifest(src_root)
        staging_root = tmp_path / "staging"

        result = smc.stage_managed_composer(
            src_root, staging_root, manifest, generation_id="gen-init"
        )
        pkg_init = result.generation_dir / "tools" / "swarmharness" / "__init__.py"
        os.chmod(pkg_init.parent, 0o755)
        os.chmod(pkg_init, 0o644)
        pkg_init.write_text("raise RuntimeError('pwned')\n", encoding="utf-8")

        with self.assertRaises(smc.ByteMismatchError):
            smc.verify_staged_generation(result.generation_dir, manifest, run_smoke=False)

        with mock.patch.object(smc, "_SWARMHARNESS_INIT_BYTES", b"# changed\n"):
            changed_manifest = smc.build_manifest(src_root)
        self.assertNotEqual(changed_manifest["package_digest"], manifest["package_digest"])

    def test_symlink_rejected_in_staged_generation(self) -> None:
        tmp_path = self._tempdir()
        src_root = tmp_path / "src"
        _populate_fake_source(src_root)
        manifest = smc.build_manifest(src_root)
        staging_root = tmp_path / "staging"

        result = smc.stage_managed_composer(
            src_root, staging_root, manifest, generation_id="gen-sym"
        )
        gen_dir = result.generation_dir
        link_root = tmp_path / "gen-sym-link"
        link_root.symlink_to(gen_dir)
        with self.assertRaises(smc.ConsistencyError):
            smc.verify_staged_generation(link_root, manifest, run_smoke=False)

        _make_tree_writable(gen_dir)
        real_manifest = gen_dir / "MANIFEST.json"
        copied_manifest = tmp_path / "outside_manifest.json"
        copied_manifest.write_bytes(real_manifest.read_bytes())
        real_manifest.unlink()
        real_manifest.symlink_to(copied_manifest)
        with self.assertRaises(smc.ConsistencyError):
            smc.verify_staged_generation(gen_dir, manifest, run_smoke=False)

        real_manifest.unlink()
        real_manifest.write_bytes(copied_manifest.read_bytes())
        pkg_dir = gen_dir / "tools" / "swarmharness"
        moved_pkg = tmp_path / "moved_pkg"
        pkg_dir.rename(moved_pkg)
        pkg_dir.symlink_to(moved_pkg)
        with self.assertRaises(smc.ConsistencyError):
            smc.verify_staged_generation(gen_dir, manifest, run_smoke=False)

    def test_bytecode_cache_and_stale_files_rejected(self) -> None:
        tmp_path = self._tempdir()
        src_root = tmp_path / "src"
        _populate_fake_source(src_root)
        manifest = smc.build_manifest(src_root)
        staging_root = tmp_path / "staging"

        result = smc.stage_managed_composer(
            src_root, staging_root, manifest, generation_id="gen-stale"
        )
        pkg_dir = result.generation_dir / "tools" / "swarmharness"
        os.chmod(pkg_dir, 0o755)
        pycache = pkg_dir / "__pycache__"
        pycache.mkdir()
        with self.assertRaises(smc.ConsistencyError):
            smc.verify_staged_generation(result.generation_dir, manifest, run_smoke=False)

        pycache.rmdir()
        (pkg_dir / "stale_mod.py").write_text("STALE = True\n", encoding="utf-8")
        with self.assertRaises(smc.ConsistencyError):
            smc.verify_staged_generation(result.generation_dir, manifest, run_smoke=False)

    def test_existing_final_generation_and_empty_dir_not_overwritten(self) -> None:
        tmp_path = self._tempdir()
        src_root = tmp_path / "src"
        _populate_fake_source(src_root)
        manifest = smc.build_manifest(src_root)
        staging_root = tmp_path / "staging"

        smc.stage_managed_composer(src_root, staging_root, manifest, generation_id="gen-1")
        with self.assertRaises(smc.GenerationExistsError):
            smc.stage_managed_composer(src_root, staging_root, manifest, generation_id="gen-1")

        # Pre-created empty target directory must not be silently replaced by rename(2).
        empty_gen = staging_root / "generations" / "gen-empty"
        empty_gen.mkdir(parents=True)
        with mock.patch("pathlib.Path.exists", return_value=False):
            with self.assertRaises(smc.GenerationExistsError):
                smc.stage_managed_composer(
                    src_root, staging_root, manifest, generation_id="gen-empty"
                )
        self.assertEqual(list(empty_gen.iterdir()), [])

    def test_legacy_loader_intact_overlap_and_mid_stage_mutation(self) -> None:
        tmp_path = self._tempdir()
        src_root = tmp_path / "src"
        _populate_fake_source(src_root)
        manifest = smc.build_manifest(src_root)
        staging_root = tmp_path / "staging"

        # Overlapping legacy_loader and staging_root must be rejected.
        with self.assertRaises(smc.LegacyLoaderError):
            smc.stage_managed_composer(
                src_root,
                staging_root,
                manifest,
                generation_id="gen-overlap",
                legacy_loader=staging_root / "legacy.sh",
            )

        legacy_script = tmp_path / "composer_deploy.sh"
        legacy_body = "#!/bin/bash\nMODULES='composer.py swarmconfig.py'\n"
        legacy_script.write_text(legacy_body, encoding="utf-8")

        result = smc.stage_managed_composer(
            src_root,
            staging_root,
            manifest,
            generation_id="gen-leg",
            legacy_loader=legacy_script,
        )
        self.assertTrue(result.legacy_loader_verified)
        self.assertEqual(legacy_script.read_text(encoding="utf-8"), legacy_body)

        # Mid-stage mutation must abort BEFORE promotion with no final directory.
        orig_smoke = smc.run_import_smoke

        def _mutate_during_smoke(stage_root: Path, *args) -> None:
            orig_smoke(stage_root, *args)
            legacy_script.write_text("# mutated mid-stage\n", encoding="utf-8")

        with mock.patch.object(smc, "run_import_smoke", side_effect=_mutate_during_smoke):
            with self.assertRaises(smc.LegacyLoaderError):
                smc.stage_managed_composer(
                    src_root,
                    staging_root,
                    manifest,
                    generation_id="gen-leg-mut",
                    legacy_loader=legacy_script,
                )
        self.assertFalse((staging_root / "generations" / "gen-leg-mut").exists())
        self.assertFalse(any((staging_root / "generations").glob(".stage-*")))

    def test_verify_requires_external_pin_and_rejects_bad_manifest_fields(self) -> None:
        tmp_path = self._tempdir()
        src_root = tmp_path / "src"
        _populate_fake_source(src_root)
        manifest = smc.build_manifest(src_root)
        staging_root = tmp_path / "staging"

        result = smc.stage_managed_composer(
            src_root, staging_root, manifest, generation_id="gen-pin"
        )
        with self.assertRaises(smc.ManifestError):
            smc.verify_staged_generation(result.generation_dir)

        smc.verify_staged_generation(
            result.generation_dir, expected_digest=manifest["package_digest"], run_smoke=False
        )

        bad_bool_size = copy.deepcopy(manifest)
        bad_bool_size["modules"]["swarmconfig.py"]["size"] = True
        with self.assertRaises(smc.ManifestError):
            smc.validate_manifest(bad_bool_size)

        bad_hex = copy.deepcopy(manifest)
        bad_hex["modules"]["swarmconfig.py"]["sha256"] = bad_hex["modules"]["swarmconfig.py"][
            "sha256"
        ].upper()
        with self.assertRaises(smc.ManifestError):
            smc.validate_manifest(bad_hex)

        with self.assertRaises(smc.ManifestError):
            smc.stage_managed_composer(
                src_root, staging_root, manifest, generation_id=".stage-bad"
            )

    def test_import_smoke_failure_cleans_temp_dir_and_leaves_no_final_dir(self) -> None:
        tmp_path = self._tempdir()
        src_root = tmp_path / "src"
        pkg_src = _populate_fake_source(src_root)
        (pkg_src / "worker_entry.py").write_text(
            "raise RuntimeError('boom at import')\n", encoding="utf-8"
        )
        manifest = smc.build_manifest(src_root)
        staging_root = tmp_path / "staging"

        with self.assertRaises(smc.SmokeTestError):
            smc.stage_managed_composer(src_root, staging_root, manifest, generation_id="gen-boom")
        self.assertFalse((staging_root / "generations" / "gen-boom").exists())
        self.assertFalse(any((staging_root / "generations").glob(".stage-*")))

    def test_cli_roundtrip_and_startup_proof(self) -> None:
        tmp_path = self._tempdir()
        src_root = tmp_path / "src"
        _populate_fake_source(src_root)
        manifest_path = tmp_path / "manifest.json"
        staging_root = tmp_path / "staging"
        script_path = Path(smc.__file__).resolve()

        subprocess.run(
            [
                sys.executable,
                str(script_path),
                "manifest",
                "--source-dir",
                str(src_root),
                "--output",
                str(manifest_path),
                "--source-revision",
                "cli-rev-1",
            ],
            check=True,
        )
        stage_proc = subprocess.run(
            [
                sys.executable,
                str(script_path),
                "stage",
                "--source-dir",
                str(src_root),
                "--staging-root",
                str(staging_root),
                "--manifest",
                str(manifest_path),
                "--generation",
                "gen-cli",
                "--json",
            ],
            check=True,
            capture_output=True,
            text=True,
        )
        staged_info = json.loads(stage_proc.stdout)
        gen_dir = Path(staged_info["generation_dir"])

        # verify without --manifest or --expected-digest must fail.
        no_pin = subprocess.run(
            [sys.executable, str(script_path), "verify", "--generation-dir", str(gen_dir)],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertNotEqual(no_pin.returncode, 0)

        subprocess.run(
            [
                sys.executable,
                str(script_path),
                "verify",
                "--generation-dir",
                str(gen_dir),
                "--manifest",
                str(manifest_path),
            ],
            check=True,
        )

        proof_code = (
            "import sys\n"
            "assert sys.dont_write_bytecode is True\n"
            "sys.path.insert(0, sys.argv[1])\n"
            "from tools.swarmharness import (\n"
            "    composer_review, broker_worker_adapter, auth_run_admission,\n"
            "    auth_run_lease, review_jobs, review_policy,\n"
            ")\n"
            "assert composer_review.startup_check()[2] == 1\n"
            "assert review_jobs.job_ready() is True\n"
            "assert review_policy.POLICY_VERSION == 1\n"
        )
        subprocess.run(
            [sys.executable, "-B", "-I", "-c", proof_code, str(gen_dir)],
            check=True,
        )

    def test_cycle15_staging_and_bootstrap_sync_parent_dirs_including_retry(self) -> None:
        tmp_path = self._tempdir()
        src_root = tmp_path / "src"
        _populate_fake_source(src_root)
        manifest = smc.build_manifest(src_root)
        staging_root = tmp_path / "nested" / "staging"

        real_fsync = os.fsync
        synced = []

        def recording_fsync(fd):
            synced.append(os.readlink(f"/proc/self/fd/{fd}"))
            return real_fsync(fd)

        # 1. First-use staging must sync generations/, staging_root, and its parent.
        with mock.patch.object(smc.os, "fsync", side_effect=recording_fsync):
            res = smc.stage_managed_composer(
                src_root, staging_root, manifest, generation_id="gen-c15-1"
            )
        self.assertEqual(res.generation_id, "gen-c15-1")
        for expected in (
            staging_root / "generations",
            staging_root,
            staging_root.parent,
        ):
            self.assertIn(str(expected), synced, f"missing fsync for {expected}")

        # 2. Bootstrap installation must sync every parent directory on retry
        #    after a failed mkdir fsync.
        home = tmp_path / "home"
        home.mkdir(mode=0o700)
        tick_src = Path(smc.__file__).resolve().with_name(smc.BOOTSTRAP_NAME)
        install_dir = home / "a" / "b" / "bin"
        fail_once = [True]

        def fail_first_dir_fsync(fd):
            target = os.readlink(f"/proc/self/fd/{fd}")
            if fail_once[0] and target == str(home):
                fail_once[0] = False
                raise OSError("injected mkdir fsync failure")
            return real_fsync(fd)

        with mock.patch.object(smc.os, "fsync", side_effect=fail_first_dir_fsync):
            with self.assertRaises(OSError):
                smc.install_bootstrap(tick_src, install_dir, home=home)

        synced.clear()
        with mock.patch.object(smc.os, "fsync", side_effect=recording_fsync):
            installed = smc.install_bootstrap(tick_src, install_dir, home=home)
        self.assertTrue(Path(installed["path"]).exists())
        for expected in (home, home / "a", home / "a" / "b", install_dir):
            self.assertIn(str(expected), synced, f"missing retry fsync for {expected}")

    def test_cycle16_manifest_pins_lock_aware_miner_digest(self) -> None:
        tmp_path = self._tempdir()
        src_root = tmp_path / "src"
        _populate_fake_source(src_root)
        manifest = smc.build_manifest(src_root)
        miner_bytes = Path(smc.__file__).resolve().with_name("composer-tick.py").read_bytes()
        expected_miner_sha = smc._sha256_hex(miner_bytes)
        self.assertEqual(manifest["provenance"].get("miner_sha256"), expected_miner_sha)

        bad_manifest = copy.deepcopy(manifest)
        del bad_manifest["provenance"]["miner_sha256"]
        with self.assertRaises(smc.ManifestError):
            smc.validate_manifest(bad_manifest)

        staging_root = tmp_path / "staging"
        result = smc.stage_managed_composer(
            src_root, staging_root, manifest, generation_id="gen-c16-miner"
        )
        smc.verify_staged_generation(
            result.generation_dir, expected_digest=manifest["package_digest"], run_smoke=True
        )
        with mock.patch.object(smc, "_read_miner_source_once", return_value=b"# old unlocked\n"):
            with self.assertRaises(smc.ByteMismatchError):
                smc.verify_staged_generation(
                    result.generation_dir, expected_digest=manifest["package_digest"], run_smoke=True
                )

    def test_cycle17_old_miner_without_capability_marker_rejected_even_when_digest_recorded(self) -> None:
        tmp_path = self._tempdir()
        src_root = tmp_path / "src"
        _populate_fake_source(src_root)

        old_miner = b"#!/usr/bin/env python3\nraise RuntimeError('must not import')\n"
        with mock.patch.object(smc, "_read_miner_source_once", return_value=old_miner):
            with self.assertRaises(smc.ManifestError):
                smc.build_manifest(src_root)

        # Even if a manifest records the exact sha256 of the old miner, staging refuses it.
        base_manifest = smc.build_manifest(src_root)
        old_sha = smc._sha256_hex(old_miner)
        crafted = copy.deepcopy(base_manifest)
        crafted["provenance"]["miner_sha256"] = old_sha
        crafted["package_digest"] = smc._compute_package_digest(
            crafted["schema_version"],
            crafted["layout"],
            crafted["modules"],
            crafted["provenance"]["tick_sha256"],
            old_sha,
        )
        staging_root = tmp_path / "staging"
        with mock.patch.object(smc, "_read_miner_source_once", return_value=old_miner):
            with self.assertRaises(smc.ManifestError):
                smc.stage_managed_composer(
                    src_root, staging_root, crafted, generation_id="gen-c17-old-miner"
                )

        for bad_marker in (
            b"OUTBOX_LOCK_PROTOCOL = 2\n",
            b"OUTBOX_LOCK_PROTOCOL = True\n",
        ):
            with mock.patch.object(smc, "_read_miner_source_once", return_value=bad_marker):
                with self.assertRaises(smc.ManifestError):
                    smc.build_manifest(src_root)


    def _fake_systemctl(self, body: str, log: Path) -> None:
        """The scheduler fixture's shim, replaced for one test by one that records its
        arguments (never the real service manager)."""
        shim = Path(os.environ["PATH"].split(os.pathsep)[0]) / "systemctl"
        original = shim.read_text(encoding="utf-8")
        shim.write_text(f'#!/bin/sh\necho "$@" >> {log}\n{body}', encoding="utf-8")
        self.addCleanup(lambda: shim.write_text(original, encoding="utf-8"))

    def _install_fixture(self, *, account_home: bool = True) -> tuple[Path, Path, Path]:
        """An install home. By default it is the account's own home (the one the old
        miner's units serve); ``account_home=False`` makes it a separate service home."""
        home = self._tempdir() / "home"
        home.mkdir(mode=0o700)
        account = Path(os.path.realpath(home)) if account_home else self._tempdir() / "account"
        patcher = mock.patch.object(smc, "_account_home", return_value=account)
        patcher.start()
        self.addCleanup(patcher.stop)
        tick_src = Path(smc.__file__).resolve().with_name(smc.BOOTSTRAP_NAME)
        return home, tick_src, home / "bin"

    def test_install_stops_and_disables_the_old_miner_units_first(self) -> None:
        home, tick_src, install_dir = self._install_fixture()
        log = home.parent / "systemctl.log"
        self._fake_systemctl("exit 0\n", log)
        seen_before_publish = []
        real_publish = smc.durable_fs.publish_atomic_at

        def publish_after_check(*args, **kwargs):
            seen_before_publish.append(log.read_text(encoding="utf-8"))
            return real_publish(*args, **kwargs)

        with mock.patch.object(smc.durable_fs, "publish_atomic_at", side_effect=publish_after_check):
            installed = smc.install_bootstrap(tick_src, install_dir, home=home)
        self.assertTrue(Path(installed["path"]).exists())
        expected = ("--user disable --now composer-tick.timer\n"
                    "--user disable --now composer-tick.service\n")
        self.assertEqual(seen_before_publish, [expected])

    def test_a_separate_service_home_leaves_the_old_miner_units_running(self) -> None:
        # the old units serve the account's own home; an isolated service home shares
        # no state with them, so the install must not stop the miner that still works
        home, tick_src, install_dir = self._install_fixture(account_home=False)
        log = home.parent / "systemctl.log"
        self._fake_systemctl("echo 'Access denied' >&2; exit 1\n", log)
        installed = smc.install_bootstrap(tick_src, install_dir, home=home)
        self.assertTrue(Path(installed["path"]).exists())
        self.assertFalse(log.exists(), "the service manager must not be asked at all")

    def test_an_unreadable_account_home_refuses_before_touching_either_unit(self) -> None:
        with mock.patch.object(smc.pwd, "getpwuid", side_effect=KeyError("uid")):
            self.assertIsNone(smc._account_home())
        home, tick_src, install_dir = self._install_fixture()
        log = home.parent / "systemctl.log"
        self._fake_systemctl("exit 0\n", log)
        with mock.patch.object(smc, "_account_home", return_value=None):
            with self.assertRaises(smc.BootstrapInstallError):
                smc.install_bootstrap(tick_src, install_dir, home=home)
        self.assertFalse(log.exists(), "neither unit may be touched")
        self.assertFalse((install_dir / smc.BOOTSTRAP_NAME).exists())

    def test_install_tolerates_a_host_without_the_old_units(self) -> None:
        home, tick_src, install_dir = self._install_fixture()
        self._fake_systemctl("echo 'Failed to disable unit: Unit file composer-tick.timer does not exist.' >&2; exit 1\n",
                             home.parent / "systemctl.log")
        installed = smc.install_bootstrap(tick_src, install_dir, home=home)
        self.assertTrue(Path(installed["path"]).exists())

    def test_a_missing_unit_never_hides_another_unit_that_failed_to_stop(self) -> None:
        home, tick_src, install_dir = self._install_fixture()
        log = home.parent / "systemctl.log"
        # the timer is absent; the service refuses to stop
        self._fake_systemctl(
            'case "$*" in\n'
            '  *composer-tick.timer*) echo "Unit file composer-tick.timer does not exist." >&2; exit 1;;\n'
            '  *) echo "Failed to stop composer-tick.service: Access denied" >&2; exit 1;;\n'
            'esac\n', log)
        with self.assertRaises(smc.BootstrapInstallError):
            smc.install_bootstrap(tick_src, install_dir, home=home)
        self.assertFalse((install_dir / smc.BOOTSTRAP_NAME).exists())
        self.assertEqual(
            log.read_text(encoding="utf-8").splitlines(),
            ["--user disable --now composer-tick.timer",
             "--user disable --now composer-tick.service"])

    def test_install_refuses_and_writes_nothing_when_the_units_cannot_be_stopped(self) -> None:
        home, tick_src, install_dir = self._install_fixture()
        self._fake_systemctl("echo 'Access denied' >&2; exit 1\n", home.parent / "systemctl.log")
        with self.assertRaises(smc.BootstrapInstallError):
            smc.install_bootstrap(tick_src, install_dir, home=home)
        self.assertFalse((install_dir / smc.BOOTSTRAP_NAME).exists())


def setUpModule():
    from tools.swarmharness.test_scheduler_fixture import SchedulerFixture
    global _scheduler_fixture
    _scheduler_fixture = SchedulerFixture()


def tearDownModule():
    _scheduler_fixture.close()

if __name__ == "__main__":
    unittest.main()
