# stage_managed_composer.py
"""Bounded, hash-pinned, atomic staging for the managed ``tools.swarmharness`` package."""

from __future__ import annotations

import argparse
import ast
import base64
import ctypes
import errno
import fcntl
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

SCHEMA_VERSION = 1
PACKAGE_NAME = "tools.swarmharness"
MANIFEST_FILENAME = "MANIFEST.json"

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_GEN_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")

RUNTIME_ROOTS: tuple[str, ...] = (
    "composer_review.py",
    "composer_managed_runner.py",
    "composer_managed_entry.py",
    "broker_worker_adapter.py",
    "auth_run_admission.py",
    "auth_run_lease.py",
    "review_jobs.py",
    "review_policy.py",
)

TRANSITIVE_DEPS: dict[str, tuple[str, ...]] = {
    "composer_review.py": (
        "auth_lease_authority.py",
        "brain_observations.py",
        "brain_route.py",
        "broker_worker_adapter.py",
        "review_jobs.py",
        "swarmconfig.py",
    ),
    "composer_managed_runner.py": (
        "broker_worker_adapter.py",
        "composer_review.py",
        "review_jobs.py",
        "auth_run_lease.py",
        "native_auth_observation.py",
    ),
    "composer_managed_entry.py": (
        "auth_lease_authority.py",
        "auth_run_lease.py",
        "composer_managed_assembly.py",
        "composer_managed_runner.py",
        "composer_review.py",
        "native_auth_observation.py",
        "native_claude_producer.py",
        "worker_entry.py",
    ),
    "composer_managed_assembly.py": (
        "auth_lease_authority.py",
        "auth_run_admission.py",
        "brain_route.py",
        "broker_worker_adapter.py",
        "composer_managed_runner.py",
        "composer_review.py",
        "native_auth_observation.py",
        "native_claude_producer.py",
        "review_completion.py",
        "review_invocation.py",
        "review_jobs.py",
        "review_policy.py",
        "review_stage.py",
        "worker_entry.py",
    ),
    "native_claude_producer.py": ("native_auth_observation.py",),
    "broker_worker_adapter.py": (
        "review_invocation.py",
        "review_jobs.py",
        "review_policy.py",
        "review_snapshot.py",
        "worker_entry.py",
        "auth_run_admission.py",
    ),
    "review_jobs.py": ("review_completion.py",),
    "review_invocation.py": (
        "review_jobs.py",
        "review_snapshot.py",
        "auth_run_admission.py",
        "auth_run_lease.py",
        "review_stage.py",
    ),
    "review_stage.py": (
        "review_jobs.py",
        "review_snapshot.py",
        "review_completion.py",
        "session_review.py",
    ),
    "review_completion.py": ("session_review.py",),
    "auth_run_admission.py": ("auth_pool.py", "auth_run_lease.py", "native_auth_observation.py"),
    "auth_run_lease.py": (),
    "auth_lease_authority.py": ("auth_run_lease.py", "composer_managed_entry.py"),
    "auth_pool.py": (),
    "native_auth_observation.py": ("auth_pool_antigravity.py", "auth_pool_codex.py"),
    "auth_pool_antigravity.py": (),
    "auth_pool_codex.py": (),
    "review_snapshot.py": (),
    "review_policy.py": ("swarmconfig.py", "review_completion.py"),
    "session_review.py": (),
    "worker_entry.py": (),
    "swarmconfig.py": (),
    "brain_route.py": ("swarmconfig.py",),
    "brain_observations.py": ("brain_route.py",),
}

CLOSED_MODULE_SET: frozenset[str] = frozenset(TRANSITIVE_DEPS.keys())

_TOOLS_INIT_BYTES = b'"""Managed tools namespace package."""\n'
_SWARMHARNESS_INIT_BYTES = b'"""Managed tools.swarmharness runtime package."""\n'
_LAYOUT_RELPATHS: tuple[str, str] = (
    "tools/__init__.py",
    "tools/swarmharness/__init__.py",
)

_AT_FDCWD = -100
_RENAME_NOREPLACE = 1


class StagingError(Exception):
    """Base error for managed composer staging and verification."""


class MissingInputError(StagingError):
    """Raised when a required source module or manifest input is missing or empty."""


class ManifestError(StagingError):
    """Raised when a manifest is malformed, incomplete, or contains unlisted modules."""


class ManifestTickUnpinnedError(ManifestError):
    """A manifest that does not pin the managed tick finder source inside its
    authenticated package digest (a pre-pin manifest) is refused, typed."""

    code = "manifest_tick_unpinned"

    def __init__(self, detail: str = "") -> None:
        super().__init__(f"{self.code}: {detail}" if detail else self.code)


class ByteMismatchError(StagingError):
    """Raised when a file's SHA-256 digest or byte size does not match its pinned manifest."""


class ConsistencyError(StagingError):
    """Raised when staged package data is stale, noncanonical, or fails static checks."""


class GenerationExistsError(StagingError):
    """Raised when attempting to overwrite an existing immutable generation."""


class SmokeTestError(StagingError):
    """Raised when fresh-subprocess import smoke verification fails."""


class LegacyLoaderError(StagingError):
    """Raised when the legacy loader check fails or detects unexpected modification."""


@dataclass(frozen=True)
class StagedResult:
    """Summary of a verified, atomically promoted staged generation."""

    generation_id: str
    generation_dir: Path
    package_digest: str
    module_count: int
    legacy_loader_verified: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "generation_id": self.generation_id,
            "generation_dir": str(self.generation_dir),
            "package_digest": self.package_digest,
            "module_count": self.module_count,
            "legacy_loader_verified": self.legacy_loader_verified,
        }


def _sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _is_valid_sha256(value: Any) -> bool:
    return isinstance(value, str) and bool(_SHA256_RE.fullmatch(value))


def _is_positive_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _lstat_mode(path: Path) -> int:
    try:
        return os.lstat(path).st_mode
    except FileNotFoundError as exc:
        raise MissingInputError(f"Missing required path: {path}") from exc


def _require_real_dir(path: Path) -> None:
    mode = _lstat_mode(path)
    if stat.S_ISLNK(mode):
        raise ConsistencyError(f"Symlink directory is forbidden: {path}")
    if not stat.S_ISDIR(mode):
        raise MissingInputError(f"Expected directory: {path}")


def _require_real_file(path: Path) -> None:
    mode = _lstat_mode(path)
    if stat.S_ISLNK(mode):
        raise ConsistencyError(f"Symlink file is forbidden: {path}")
    if not stat.S_ISREG(mode):
        raise ConsistencyError(f"Expected regular file: {path}")


def _fsync_dir(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _write_readonly_fsync(path: Path, data: bytes) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
    except BaseException:
        if path.exists():
            path.unlink(missing_ok=True)
        raise
    os.chmod(path, 0o444)


def _rmtree_force(path: Path) -> None:
    if not path.exists() and not path.is_symlink():
        return
    if path.is_symlink():
        path.unlink(missing_ok=True)
        return
    for root, dirs, _files in os.walk(path, topdown=True, followlinks=False):
        root_path = Path(root)
        try:
            os.chmod(root_path, 0o700)
        except OSError:
            pass
        for d in dirs:
            dp = root_path / d
            if not dp.is_symlink():
                try:
                    os.chmod(dp, 0o700)
                except OSError:
                    pass
    shutil.rmtree(path, ignore_errors=True)


def compute_transitive_closure(
    roots: tuple[str, ...] = RUNTIME_ROOTS,
    deps: dict[str, tuple[str, ...]] = TRANSITIVE_DEPS,
) -> frozenset[str]:
    """Compute the closed set of modules reachable from ``roots``."""
    visited: set[str] = set()
    stack = list(roots)
    while stack:
        mod = stack.pop()
        if mod in visited:
            continue
        if mod not in deps:
            raise ConsistencyError(f"Unknown module in dependency graph: {mod}")
        visited.add(mod)
        stack.extend(deps[mod])
    return frozenset(visited)


def resolve_package_source_dir(source_dir: Path) -> Path:
    """Resolve either a repo root or a direct ``tools/swarmharness`` directory."""
    candidate = source_dir / "tools" / "swarmharness"
    if candidate.is_dir():
        return candidate
    if source_dir.is_dir():
        return source_dir
    raise MissingInputError(f"Source directory does not exist: {source_dir}")


def _validate_module_filename(name: str) -> None:
    if not name or "/" in name or "\\" in name or name in {".", ".."}:
        raise ManifestError(f"Invalid module filename: {name!r}")
    if name not in CLOSED_MODULE_SET:
        raise ManifestError(f"Module {name!r} is outside CLOSED_MODULE_SET")


def _read_regular_source_bytes(pkg_src: Path, filename: str) -> bytes:
    _validate_module_filename(filename)
    path = pkg_src / filename
    _require_real_file(path)
    data = path.read_bytes()
    if not data:
        raise MissingInputError(f"Refusing empty source module: {path}")
    return data


def _resolve_in_package_target(
    filename: str,
    raw_name: str,
    known_modules: frozenset[str],
    *,
    strict_package_prefix: bool,
) -> str | None:
    top = raw_name.split(".")[0]
    candidate = f"{top}.py"
    if candidate in known_modules:
        return candidate
    if strict_package_prefix:
        raise ConsistencyError(
            f"Module {filename} imports {candidate!r} outside CLOSED_MODULE_SET"
        )
    return None


def extract_internal_deps(
    filename: str,
    source_text: str,
    known_modules: frozenset[str] = CLOSED_MODULE_SET,
) -> set[str]:
    """Compile-check ``source_text`` and extract all internal package dependencies via AST."""
    try:
        compile(source_text, filename, "exec")
    except SyntaxError as exc:
        raise ConsistencyError(f"Module {filename} failed compile check: {exc}") from exc

    tree = ast.parse(source_text, filename=filename)
    deps: set[str] = set()

    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            if node.level > 0:
                if node.level != 1:
                    raise ConsistencyError(
                        f"Module {filename} uses unsupported relative import level {node.level}"
                    )
                if node.module:
                    target = _resolve_in_package_target(
                        filename, node.module, known_modules, strict_package_prefix=True
                    )
                    if target:
                        deps.add(target)
                else:
                    for alias in node.names:
                        target = _resolve_in_package_target(
                            filename, alias.name, known_modules, strict_package_prefix=True
                        )
                        if target:
                            deps.add(target)
            elif node.module:
                mod = node.module
                if mod in {"tools.swarmharness", "swarmharness"}:
                    for alias in node.names:
                        target = _resolve_in_package_target(
                            filename, alias.name, known_modules, strict_package_prefix=True
                        )
                        if target:
                            deps.add(target)
                elif mod.startswith("tools.swarmharness."):
                    sub = mod[len("tools.swarmharness.") :]
                    target = _resolve_in_package_target(
                        filename, sub, known_modules, strict_package_prefix=True
                    )
                    if target:
                        deps.add(target)
                elif mod.startswith("swarmharness."):
                    sub = mod[len("swarmharness.") :]
                    target = _resolve_in_package_target(
                        filename, sub, known_modules, strict_package_prefix=True
                    )
                    if target:
                        deps.add(target)
                else:
                    target = _resolve_in_package_target(
                        filename, mod, known_modules, strict_package_prefix=False
                    )
                    if target:
                        deps.add(target)

        elif isinstance(node, ast.Import):
            for alias in node.names:
                name = alias.name
                if name.startswith("tools.swarmharness."):
                    sub = name[len("tools.swarmharness.") :]
                    target = _resolve_in_package_target(
                        filename, sub, known_modules, strict_package_prefix=True
                    )
                    if target:
                        deps.add(target)
                elif name.startswith("swarmharness."):
                    sub = name[len("swarmharness.") :]
                    target = _resolve_in_package_target(
                        filename, sub, known_modules, strict_package_prefix=True
                    )
                    if target:
                        deps.add(target)
                else:
                    target = _resolve_in_package_target(
                        filename, name, known_modules, strict_package_prefix=False
                    )
                    if target:
                        deps.add(target)

        elif isinstance(node, ast.Call):
            is_import_module = (
                isinstance(node.func, ast.Attribute) and node.func.attr == "import_module"
            ) or (isinstance(node.func, ast.Name) and node.func.id == "import_module")
            if is_import_module and node.args and isinstance(node.args[0], ast.Constant):
                val = node.args[0].value
                if isinstance(val, str):
                    if val.startswith("tools.swarmharness."):
                        target = _resolve_in_package_target(
                            filename,
                            val[len("tools.swarmharness.") :],
                            known_modules,
                            strict_package_prefix=True,
                        )
                        if target:
                            deps.add(target)
                    elif val.startswith("swarmharness."):
                        target = _resolve_in_package_target(
                            filename,
                            val[len("swarmharness.") :],
                            known_modules,
                            strict_package_prefix=True,
                        )
                        if target:
                            deps.add(target)
                    elif val.startswith(".") and len(val) > 1:
                        target = _resolve_in_package_target(
                            filename,
                            val.lstrip("."),
                            known_modules,
                            strict_package_prefix=True,
                        )
                        if target:
                            deps.add(target)
                    else:
                        target = _resolve_in_package_target(
                            filename, val, known_modules, strict_package_prefix=False
                        )
                        if target:
                            deps.add(target)

    deps.discard(filename)
    return deps


def scan_asset_references(filename: str, source_text: str) -> list[str]:
    """Flag runtime asset/path patterns (``__file__``, ``importlib.resources``, ``open``)."""
    tree = ast.parse(source_text, filename=filename)
    flags: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and node.id == "__file__":
            flags.add(f"{filename}:__file__")
        elif isinstance(node, ast.Name) and node.id == "open":
            flags.add(f"{filename}:open")
        elif isinstance(node, ast.Attribute) and node.attr == "resources":
            if isinstance(node.value, ast.Name) and node.value.id == "importlib":
                flags.add(f"{filename}:importlib.resources")
        elif isinstance(node, ast.ImportFrom) and node.module == "importlib.resources":
            flags.add(f"{filename}:importlib.resources")
    return sorted(flags)


def derive_transitive_deps(
    source_dir: Path,
    known_modules: frozenset[str] = CLOSED_MODULE_SET,
) -> dict[str, tuple[str, ...]]:
    """Derive the AST-verified internal dependency graph from real module sources."""
    pkg_src = resolve_package_source_dir(source_dir)
    derived: dict[str, tuple[str, ...]] = {}
    for filename in sorted(known_modules):
        data = _read_regular_source_bytes(pkg_src, filename)
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ConsistencyError(f"Module {filename} is not valid UTF-8: {exc}") from exc
        derived[filename] = tuple(sorted(extract_internal_deps(filename, text, known_modules)))
    return derived


def _check_compile_and_imports(filename: str, data: bytes) -> list[str]:
    try:
        source_text = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ConsistencyError(f"Module {filename} is not valid UTF-8: {exc}") from exc
    extract_internal_deps(filename, source_text, CLOSED_MODULE_SET)
    return scan_asset_references(filename, source_text)


def _layout_manifest_entries() -> dict[str, dict[str, Any]]:
    return {
        "tools/__init__.py": {
            "sha256": _sha256_hex(_TOOLS_INIT_BYTES),
            "size": len(_TOOLS_INIT_BYTES),
        },
        "tools/swarmharness/__init__.py": {
            "sha256": _sha256_hex(_SWARMHARNESS_INIT_BYTES),
            "size": len(_SWARMHARNESS_INIT_BYTES),
        },
    }


def _compute_package_digest(
    schema_version: int,
    layout: dict[str, dict[str, Any]],
    modules: dict[str, dict[str, Any]],
    tick_sha256: str,
    miner_sha256: str | None = None,
) -> str:
    """The canonical digest the external pin covers. It binds the managed tick
    finder source hash and the lock-aware miner wrapper hash."""
    payload: dict[str, Any] = {
        "schema_version": schema_version,
        "layout": layout,
        "modules": modules,
        "tick_sha256": tick_sha256,
    }
    if miner_sha256 is not None:
        payload["miner_sha256"] = miner_sha256
    return _sha256_hex(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    )


def _detect_source_revision(pkg_src: Path) -> str:
    try:
        proc = subprocess.run(
            ["git", "-C", str(pkg_src), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            return proc.stdout.strip()
    except OSError:
        pass
    return "untracked"


def build_manifest(
    source_dir: Path,
    *,
    source_revision: str | None = None,
) -> dict[str, Any]:
    """Build a bounded, hash-pinned manifest from ``source_dir``."""
    pkg_src = resolve_package_source_dir(source_dir)
    closure = compute_transitive_closure()
    if closure != CLOSED_MODULE_SET:
        raise ConsistencyError("Transitive closure does not match CLOSED_MODULE_SET")

    modules_entry: dict[str, dict[str, Any]] = {}
    asset_warnings: list[str] = []
    for filename in sorted(CLOSED_MODULE_SET):
        data = _read_regular_source_bytes(pkg_src, filename)
        asset_warnings.extend(_check_compile_and_imports(filename, data))
        modules_entry[filename] = {
            "sha256": _sha256_hex(data),
            "size": len(data),
        }

    layout_entry = _layout_manifest_entries()
    tick_sha256 = _sha256_hex(_read_tick_source_once())
    miner_source = _read_miner_source_once()
    _verify_miner_capability(miner_source)
    miner_sha256 = _sha256_hex(miner_source)
    package_digest = _compute_package_digest(
        SCHEMA_VERSION, layout_entry, modules_entry, tick_sha256, miner_sha256
    )
    rev = source_revision.strip() if source_revision else _detect_source_revision(pkg_src)
    if not rev:
        raise ManifestError("source_revision must be non-empty")

    return {
        "schema_version": SCHEMA_VERSION,
        "package": PACKAGE_NAME,
        "runtime_roots": list(RUNTIME_ROOTS),
        "provenance": {
            "source_revision": rev,
            "asset_warnings": sorted(set(asset_warnings)),
            "tick_sha256": tick_sha256,
            "miner_sha256": miner_sha256,
        },
        "layout": layout_entry,
        "package_digest": package_digest,
        "modules": modules_entry,
    }


def validate_manifest(manifest: Any) -> dict[str, Any]:
    """Validate manifest schema and enforce exact equality with CLOSED_MODULE_SET."""
    if not isinstance(manifest, dict):
        raise ManifestError("Manifest must be a JSON object")
    if manifest.get("schema_version") != SCHEMA_VERSION:
        raise ManifestError(
            f"Unsupported manifest schema_version: {manifest.get('schema_version')!r}"
        )
    if manifest.get("package") != PACKAGE_NAME:
        raise ManifestError(f"Unexpected manifest package: {manifest.get('package')!r}")
    if manifest.get("runtime_roots") != list(RUNTIME_ROOTS):
        raise ManifestError("Manifest runtime_roots does not match canonical RUNTIME_ROOTS")

    provenance = manifest.get("provenance")
    if not isinstance(provenance, dict):
        raise ManifestError("Manifest 'provenance' must be an object")
    rev = provenance.get("source_revision")
    if not isinstance(rev, str) or not rev.strip():
        raise ManifestError("Manifest provenance.source_revision must be a non-empty string")
    if "tick_sha256" not in provenance:
        raise ManifestTickUnpinnedError("manifest does not pin the managed tick finder source")
    if not _is_valid_sha256(provenance["tick_sha256"]):
        raise ManifestError("Manifest provenance.tick_sha256 must be a lowercase-hex sha256")
    if "miner_sha256" not in provenance or not _is_valid_sha256(provenance["miner_sha256"]):
        raise ManifestError("Manifest provenance.miner_sha256 must be a lowercase-hex sha256")

    layout = manifest.get("layout")
    if not isinstance(layout, dict) or set(layout.keys()) != set(_LAYOUT_RELPATHS):
        raise ManifestError("Manifest 'layout' must pin canonical package initializers")
    for relpath, meta in layout.items():
        if not isinstance(meta, dict):
            raise ManifestError(f"Manifest layout entry for {relpath} must be an object")
        if not _is_valid_sha256(meta.get("sha256")):
            raise ManifestError(f"Invalid lowercase-hex sha256 in layout for {relpath}")
        if not _is_positive_int(meta.get("size")):
            raise ManifestError(f"Invalid byte size in layout for {relpath}")

    modules = manifest.get("modules")
    if not isinstance(modules, dict):
        raise ManifestError("Manifest 'modules' must be an object")

    manifest_keys = set(modules.keys())
    missing = sorted(CLOSED_MODULE_SET - manifest_keys)
    extra = sorted(manifest_keys - CLOSED_MODULE_SET)
    if missing:
        raise MissingInputError(f"Manifest missing required modules: {', '.join(missing)}")
    if extra:
        raise ManifestError(f"Manifest contains unlisted noncanonical modules: {', '.join(extra)}")

    for filename, meta in modules.items():
        _validate_module_filename(filename)
        if not isinstance(meta, dict):
            raise ManifestError(f"Manifest entry for {filename} must be an object")
        if not _is_valid_sha256(meta.get("sha256")):
            raise ManifestError(f"Invalid lowercase-hex sha256 in manifest for {filename}")
        if not _is_positive_int(meta.get("size")):
            raise ManifestError(f"Invalid byte size in manifest for {filename}")

    expected_pkg_digest = _compute_package_digest(
        SCHEMA_VERSION, layout, modules, provenance["tick_sha256"], provenance["miner_sha256"])
    if manifest.get("package_digest") != expected_pkg_digest:
        raise ManifestError("Manifest package_digest does not match layout and module entries")
    return manifest


def load_manifest(manifest_path: Path) -> dict[str, Any]:
    """Load and validate a pinned manifest JSON file."""
    _require_real_file(manifest_path)
    try:
        raw = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ManifestError(f"Failed to parse manifest {manifest_path}: {exc}") from exc
    return validate_manifest(raw)


def _check_legacy_no_overlap(legacy_loader: Path, staging_root: Path) -> None:
    resolved_legacy = legacy_loader.resolve()
    resolved_staging = staging_root.resolve()
    if resolved_legacy.is_relative_to(resolved_staging) or resolved_staging.is_relative_to(
        resolved_legacy
    ):
        raise LegacyLoaderError(
            f"Legacy loader path {resolved_legacy} overlaps staging_root {resolved_staging}"
        )


def _snapshot_legacy_loader(legacy_loader: Path) -> dict[Path, tuple[str, str]]:
    """Recursively snapshot a legacy loader file or directory using lstat."""
    try:
        st = os.lstat(legacy_loader)
    except FileNotFoundError as exc:
        raise LegacyLoaderError(f"Legacy loader path does not exist: {legacy_loader}") from exc

    records: dict[Path, tuple[str, str]] = {}
    if stat.S_ISLNK(st.st_mode):
        records[legacy_loader] = ("symlink", os.readlink(legacy_loader))
        return records
    if stat.S_ISREG(st.st_mode):
        records[legacy_loader] = ("file", _sha256_hex(legacy_loader.read_bytes()))
        return records
    if stat.S_ISDIR(st.st_mode):
        for root, dirs, files in os.walk(legacy_loader, topdown=True, followlinks=False):
            root_path = Path(root)
            for name in sorted(dirs):
                entry = root_path / name
                est = os.lstat(entry)
                if stat.S_ISLNK(est.st_mode):
                    records[entry] = ("symlink", os.readlink(entry))
                else:
                    records[entry] = ("dir", "")
            for name in sorted(files):
                entry = root_path / name
                est = os.lstat(entry)
                if stat.S_ISLNK(est.st_mode):
                    records[entry] = ("symlink", os.readlink(entry))
                elif stat.S_ISREG(est.st_mode):
                    records[entry] = ("file", _sha256_hex(entry.read_bytes()))
                else:
                    raise LegacyLoaderError(f"Unsupported legacy loader entry type: {entry}")
        if not records:
            raise LegacyLoaderError(f"Legacy loader directory is empty: {legacy_loader}")
        return records
    raise LegacyLoaderError(f"Unsupported legacy loader path type: {legacy_loader}")


def verify_legacy_loader_intact(
    legacy_loader: Path, baseline: dict[Path, tuple[str, str]]
) -> None:
    """Verify that the legacy loader remains present and byte-identical."""
    current = _snapshot_legacy_loader(legacy_loader)
    if current != baseline:
        raise LegacyLoaderError(
            f"Legacy loader state changed during managed staging: {legacy_loader}"
        )


_TICK_FILENAME = "composer-managed-tick.py"
_MINER_FILENAME = "composer-tick.py"
EXPECTED_MINER_LOCK_PROTOCOL = 1


def _verify_miner_capability(miner_source: bytes) -> None:
    """Parse the miner wrapper source without importing it and require a
    top-level ``OUTBOX_LOCK_PROTOCOL = 1`` capability marker."""
    try:
        text = miner_source.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ManifestError("Miner wrapper source is not valid UTF-8") from exc
    try:
        tree = ast.parse(text, filename=_MINER_FILENAME)
    except SyntaxError as exc:
        raise ManifestError("Miner wrapper source failed syntax parse") from exc
    found: list[int] = []
    for node in tree.body:
        if isinstance(node, ast.Assign):
            if (
                len(node.targets) == 1
                and isinstance(node.targets[0], ast.Name)
                and node.targets[0].id == "OUTBOX_LOCK_PROTOCOL"
                and isinstance(node.value, ast.Constant)
                and type(node.value.value) is int
            ):
                found.append(node.value.value)
        elif isinstance(node, ast.AnnAssign):
            if (
                isinstance(node.target, ast.Name)
                and node.target.id == "OUTBOX_LOCK_PROTOCOL"
                and node.value is not None
                and isinstance(node.value, ast.Constant)
                and type(node.value.value) is int
            ):
                found.append(node.value.value)
    if len(found) != 1 or found[0] != EXPECTED_MINER_LOCK_PROTOCOL:
        raise ManifestError(
            f"Miner wrapper source must declare OUTBOX_LOCK_PROTOCOL = {EXPECTED_MINER_LOCK_PROTOCOL}"
        )


def _read_tick_source_once() -> bytes:
    """The managed tick finder source, read exactly once from the sibling file."""
    tick_path = Path(__file__).resolve().with_name(_TICK_FILENAME)
    try:
        return tick_path.read_bytes()
    except OSError as exc:
        raise SmokeTestError("Managed tick finder source unavailable for import smoke") from exc


def _read_miner_source_once() -> bytes:
    """The lock-aware miner wrapper source, read exactly once from the sibling file."""
    miner_path = Path(__file__).resolve().with_name(_MINER_FILENAME)
    try:
        return miner_path.read_bytes()
    except OSError as exc:
        raise MissingInputError("Lock-aware miner wrapper source unavailable") from exc


_SMOKE_CHILD = (
    "import base64, importlib, json, sys, types\n"
    "assert sys.dont_write_bytecode is True\n"
    "payload = json.loads(sys.stdin.read())\n"
    "tick = types.ModuleType('verified_tick')\n"
    "exec(compile(payload['tick'], '<managed-tick>', 'exec'), tick.__dict__)\n"
    "sources = {name: (base64.b64decode(data), bool(pkg))\n"
    "           for name, (data, pkg) in payload['modules'].items()}\n"
    "tick.install_verified_finder(sources)\n"
    "importlib.import_module('tools.swarmharness')\n"
    "for name in payload['names']:\n"
    "    mod = importlib.import_module('tools.swarmharness.' + name)\n"
    "    if not str(mod.__spec__.origin).startswith('<verified:'):\n"
    "        raise RuntimeError('Module ' + name + ' imported outside verified bytes')\n"
)


def _read_stage_bytes_once(stage_root: Path) -> dict[str, tuple[bytes, bool]]:
    """Every staged module's bytes, read once (used only when the caller has no
    manifest-verified bytes of its own)."""
    pkg_dir = stage_root / "tools" / "swarmharness"
    files: dict[str, tuple[bytes, bool]] = {
        "tools": ((stage_root / "tools" / "__init__.py").read_bytes(), True),
        "tools.swarmharness": ((pkg_dir / "__init__.py").read_bytes(), True),
    }
    for name in sorted(CLOSED_MODULE_SET):
        files["tools.swarmharness." + name[:-3]] = ((pkg_dir / name).read_bytes(), False)
    return files


def run_import_smoke(
    stage_root: Path,
    verified: dict[str, tuple[bytes, bool]] | None = None,
    tick_source: bytes | None = None,
) -> None:
    """Import ``tools.swarmharness`` and every closed-set module in an isolated ``-B -I``
    subprocess, from IN-MEMORY bytes only.

    ``verified`` maps each dotted module name to the (bytes, is_package) the caller
    hashed against the manifest, and ``tick_source`` is the managed tick finder source
    the caller hashed against the manifest pin. The child serves exactly those bytes
    through that finder, so replacing a staged file, a directory or the sibling tick
    file after verification cannot make the smoke test execute unverified bytes.
    Without them the tree and the sibling are read once here and those bytes are used."""
    if verified is None:
        verified = _read_stage_bytes_once(stage_root)
    if tick_source is None:
        tick_source = _read_tick_source_once()
    try:
        tick_text = bytes(tick_source).decode("utf-8")
    except UnicodeError as exc:
        raise SmokeTestError("Managed tick finder source is not valid UTF-8") from exc
    names = sorted(m[:-3] for m in CLOSED_MODULE_SET)
    request = json.dumps({
        "tick": tick_text,
        "names": names,
        "modules": {
            name: [base64.b64encode(data).decode("ascii"), is_pkg]
            for name, (data, is_pkg) in verified.items()
        },
    })
    proc = subprocess.run(
        [sys.executable, "-B", "-I", "-c", _SMOKE_CHILD],
        env={"PATH": os.environ.get("PATH", "")},
        cwd="/",
        input=request,
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise SmokeTestError(
            f"Import smoke failed (rc={proc.returncode}): {proc.stderr.strip() or proc.stdout.strip()}"
        )


def _reject_bytecode_entries(entries: set[str], directory: Path) -> None:
    bad = sorted(e for e in entries if e == "__pycache__" or e.endswith((".pyc", ".pyo")))
    if bad:
        raise ConsistencyError(
            f"Bytecode cache artifacts are forbidden in {directory}: {', '.join(bad)}"
        )


def verify_staged_generation(
    generation_dir: Path,
    expected_manifest: dict[str, Any] | None = None,
    *,
    expected_digest: str | None = None,
    run_smoke: bool = True,
) -> dict[str, Any]:
    """Verify completeness, canonical layout, pinned hashes, and import smoke of a staged root."""
    if expected_manifest is None and expected_digest is None:
        raise ManifestError(
            "verify_staged_generation requires expected_manifest or expected_digest"
        )

    _require_real_dir(generation_dir)
    manifest_path = generation_dir / MANIFEST_FILENAME
    manifest = load_manifest(manifest_path)

    if expected_manifest is not None:
        validate_manifest(expected_manifest)
        if manifest["package_digest"] != expected_manifest["package_digest"]:
            raise ByteMismatchError(
                "Staged MANIFEST.json package_digest does not match expected manifest"
            )
    if expected_digest is not None:
        if not _is_valid_sha256(expected_digest):
            raise ManifestError(f"Invalid expected_digest: {expected_digest!r}")
        if manifest["package_digest"] != expected_digest:
            raise ByteMismatchError(
                "Staged MANIFEST.json package_digest does not match expected_digest"
            )

    tools_dir = generation_dir / "tools"
    pkg_dir = tools_dir / "swarmharness"
    _require_real_dir(tools_dir)
    _require_real_dir(pkg_dir)

    allowed_root = {MANIFEST_FILENAME, "tools"}
    actual_root = {p.name for p in generation_dir.iterdir()}
    if actual_root != allowed_root:
        raise ConsistencyError(
            f"Noncanonical entries in staged root {generation_dir}: {sorted(actual_root ^ allowed_root)}"
        )

    allowed_tools = {"__init__.py", "swarmharness"}
    actual_tools = {p.name for p in tools_dir.iterdir()}
    _reject_bytecode_entries(actual_tools, tools_dir)
    if actual_tools != allowed_tools:
        raise ConsistencyError(
            f"Noncanonical entries in {tools_dir}: {sorted(actual_tools ^ allowed_tools)}"
        )

    allowed_pkg = set(CLOSED_MODULE_SET) | {"__init__.py"}
    actual_pkg = {p.name for p in pkg_dir.iterdir()}
    _reject_bytecode_entries(actual_pkg, pkg_dir)
    missing_pkg = sorted(allowed_pkg - actual_pkg)
    extra_pkg = sorted(actual_pkg - allowed_pkg)
    if missing_pkg:
        raise MissingInputError(f"Missing staged package files: {', '.join(missing_pkg)}")
    if extra_pkg:
        raise ConsistencyError(f"Stale or noncanonical package files: {', '.join(extra_pkg)}")

    expected_inits = {
        "tools/__init__.py": (tools_dir / "__init__.py", _TOOLS_INIT_BYTES),
        "tools/swarmharness/__init__.py": (pkg_dir / "__init__.py", _SWARMHARNESS_INIT_BYTES),
    }
    verified_sources: dict[str, tuple[bytes, bool]] = {}
    for relpath, (init_path, canonical_bytes) in expected_inits.items():
        _require_real_file(init_path)
        data = init_path.read_bytes()
        meta = manifest["layout"][relpath]
        if (
            data != canonical_bytes
            or len(data) != meta["size"]
            or _sha256_hex(data) != meta["sha256"]
        ):
            raise ByteMismatchError(f"Byte/hash mismatch for staged initializer {relpath}")
        verified_sources[relpath[: -len("/__init__.py")].replace("/", ".")] = (data, True)

    for filename, meta in manifest["modules"].items():
        staged_file = pkg_dir / filename
        _require_real_file(staged_file)
        data = staged_file.read_bytes()
        if len(data) != meta["size"] or _sha256_hex(data) != meta["sha256"]:
            raise ByteMismatchError(f"Byte/hash mismatch for staged module {filename}")
        verified_sources["tools.swarmharness." + filename[:-3]] = (data, False)

    if run_smoke:
        # The smoke runs ONLY the bytes hashed above, never the filesystem again:
        # the tick finder source is read once and hash-checked against the pin the
        # manifest carries INSIDE its package digest. That digest equals the
        # caller's expected one (checked above), so replacing the staged pin and the
        # sibling tick together cannot pass.
        tick_pin = manifest["provenance"]["tick_sha256"]
        tick_source = _read_tick_source_once()
        if _sha256_hex(tick_source) != tick_pin:
            raise ByteMismatchError("Managed tick finder source does not match its manifest pin")
        miner_pin = manifest["provenance"]["miner_sha256"]
        miner_source = _read_miner_source_once()
        if _sha256_hex(miner_source) != miner_pin:
            raise ByteMismatchError("Lock-aware miner wrapper source does not match its manifest pin")
        _verify_miner_capability(miner_source)
        run_import_smoke(generation_dir, verified_sources, tick_source)

    return manifest


def _atomic_promote_noreplace(src: Path, dst: Path, generations_dir: Path) -> None:
    """Promote ``src`` to ``dst`` without overwriting an existing file or empty directory."""
    try:
        libc = ctypes.CDLL(None, use_errno=True)
        renameat2 = getattr(libc, "renameat2", None)
    except OSError:
        renameat2 = None

    if renameat2 is not None:
        renameat2.argtypes = [
            ctypes.c_int,
            ctypes.c_char_p,
            ctypes.c_int,
            ctypes.c_char_p,
            ctypes.c_uint,
        ]
        renameat2.restype = ctypes.c_int
        ctypes.set_errno(0)
        rc = renameat2(
            _AT_FDCWD, os.fsencode(src), _AT_FDCWD, os.fsencode(dst), _RENAME_NOREPLACE
        )
        if rc == 0:
            return
        err = ctypes.get_errno()
        if err in (errno.EEXIST, errno.ENOTEMPTY):
            raise GenerationExistsError(
                f"Final generation already exists and is immutable: {dst}"
            )
        if err not in (errno.ENOSYS, errno.EINVAL):
            raise OSError(err, os.strerror(err), str(src), None, str(dst))

    lock_path = generations_dir / ".lock"
    with open(lock_path, "a+", encoding="utf-8") as lock_file:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        try:
            if dst.exists() or dst.is_symlink():
                raise GenerationExistsError(
                    f"Final generation already exists and is immutable: {dst}"
                )
            try:
                os.rename(src, dst)
            except OSError as exc:
                if exc.errno in (errno.EEXIST, errno.ENOTEMPTY):
                    raise GenerationExistsError(
                        f"Final generation already exists and is immutable: {dst}"
                    ) from exc
                raise
        finally:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def stage_managed_composer(
    source_dir: Path,
    staging_root: Path,
    manifest: dict[str, Any],
    *,
    generation_id: str | None = None,
    legacy_loader: Path | None = None,
) -> StagedResult:
    """Atomically stage, verify, and smoke-test ``tools.swarmharness`` into ``staging_root``."""
    validated_manifest = validate_manifest(manifest)
    if validated_manifest["layout"] != _layout_manifest_entries():
        raise ByteMismatchError("Manifest layout initializers do not match canonical bytes")

    pkg_src = resolve_package_source_dir(source_dir)

    legacy_baseline: dict[Path, tuple[str, str]] | None = None
    if legacy_loader is not None:
        _check_legacy_no_overlap(legacy_loader, staging_root)
        legacy_baseline = _snapshot_legacy_loader(legacy_loader)

    verified_bytes: dict[str, bytes] = {}
    for filename in sorted(CLOSED_MODULE_SET):
        data = _read_regular_source_bytes(pkg_src, filename)
        expected = validated_manifest["modules"][filename]
        if len(data) != expected["size"] or _sha256_hex(data) != expected["sha256"]:
            raise ByteMismatchError(
                f"Source module {filename} does not match pinned manifest hash/size"
            )
        _check_compile_and_imports(filename, data)
        verified_bytes[filename] = data

    gen_id = generation_id if generation_id is not None else f"gen-{validated_manifest['package_digest'][:12]}"
    if not _GEN_ID_RE.fullmatch(gen_id):
        raise ManifestError(f"Invalid generation_id: {gen_id!r}")

    generations_dir = staging_root / "generations"
    generations_dir.mkdir(parents=True, exist_ok=True)
    final_gen_dir = generations_dir / gen_id
    if final_gen_dir.exists() or final_gen_dir.is_symlink():
        raise GenerationExistsError(
            f"Final generation already exists and is immutable: {final_gen_dir}"
        )

    temp_stage_dir = generations_dir / f".stage-{gen_id}-{os.getpid()}-{uuid.uuid4().hex[:8]}"
    try:
        tools_dir = temp_stage_dir / "tools"
        pkg_dir = tools_dir / "swarmharness"
        pkg_dir.mkdir(parents=True, exist_ok=False)

        _write_readonly_fsync(tools_dir / "__init__.py", _TOOLS_INIT_BYTES)
        _write_readonly_fsync(pkg_dir / "__init__.py", _SWARMHARNESS_INIT_BYTES)

        for filename, data in verified_bytes.items():
            _write_readonly_fsync(pkg_dir / filename, data)

        manifest_bytes = (
            json.dumps(validated_manifest, indent=2, sort_keys=True) + "\n"
        ).encode("utf-8")
        _write_readonly_fsync(temp_stage_dir / MANIFEST_FILENAME, manifest_bytes)

        _fsync_dir(pkg_dir)
        _fsync_dir(tools_dir)
        _fsync_dir(temp_stage_dir)

        os.chmod(pkg_dir, 0o555)
        os.chmod(tools_dir, 0o555)
        os.chmod(temp_stage_dir, 0o555)

        verify_staged_generation(temp_stage_dir, validated_manifest, run_smoke=True)

        if legacy_loader is not None and legacy_baseline is not None:
            verify_legacy_loader_intact(legacy_loader, legacy_baseline)

        _atomic_promote_noreplace(temp_stage_dir, final_gen_dir, generations_dir)
        abs_generations = Path(os.path.abspath(generations_dir))
        _fsync_dir(abs_generations)
        _fsync_dir(abs_generations.parent)
        _fsync_dir(abs_generations.parent.parent)
        for ancestor in abs_generations.parent.parent.parents:
            try:
                _fsync_dir(ancestor)
            except OSError as exc:
                if exc.errno in (errno.EACCES, errno.EPERM, errno.EINVAL):
                    break
                raise
    except BaseException:
        _rmtree_force(temp_stage_dir)
        raise

    return StagedResult(
        generation_id=gen_id,
        generation_dir=final_gen_dir,
        package_digest=validated_manifest["package_digest"],
        module_count=len(verified_bytes),
        legacy_loader_verified=legacy_loader is not None,
    )


BOOTSTRAP_NAME = "composer-managed-tick.py"
BOOTSTRAP_SHEBANG = b"#!/usr/bin/env -S python3 -I -B\n"
_MAX_BOOTSTRAP_BYTES = 256 * 1024


class BootstrapInstallError(StagingError):
    """The bootstrap cannot be installed at a trusted absolute path."""


def _bootstrap_home(home: Path | None) -> Path:
    raw = home if home is not None else Path(os.environ.get("HOME") or Path.home())
    return Path(os.path.realpath(raw))


def install_bootstrap(
    source: Path,
    install_dir: Path,
    *,
    home: Path | None = None,
    python: str = "/usr/bin/python3",
    config: Path | None = None,
) -> dict[str, str]:
    """Install the managed tick bootstrap at a trusted absolute path.

    ``install_dir`` must be absolute and under ``$HOME``; every directory from
    ``$HOME`` down is created ``0700`` or must already be uid-owned and not
    group/world writable (the install directory itself must be private), with no
    symlink component. The bootstrap bytes are written to a random
    ``O_EXCL`` temp file (``0500``), fsynced, renamed into place and the directory
    fsynced. Returns the absolute ``path``, its ``sha256`` and the exact absolute
    ``exec_start`` line for the managed systemd unit.
    """
    home_dir = _bootstrap_home(home)
    install_dir = Path(install_dir)
    if not install_dir.is_absolute() or not str(python).startswith("/"):
        raise BootstrapInstallError("install dir and interpreter must be absolute")
    try:
        rel = install_dir.relative_to(home_dir)
    except ValueError:
        raise BootstrapInstallError("install dir must be under $HOME") from None
    if not rel.parts or any(part in ("", ".", "..") for part in rel.parts):
        raise BootstrapInstallError("install dir path components")

    sfd = os.open(source, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        sst = os.fstat(sfd)
        if not stat.S_ISREG(sst.st_mode) or sst.st_size > _MAX_BOOTSTRAP_BYTES:
            raise BootstrapInstallError("bootstrap source must be a bounded regular file")
        data = os.read(sfd, _MAX_BOOTSTRAP_BYTES + 1)
    finally:
        os.close(sfd)
    if not data.startswith(BOOTSTRAP_SHEBANG) or len(data) > _MAX_BOOTSTRAP_BYTES:
        raise BootstrapInstallError("bootstrap must carry the isolated shebang")
    compile(data, BOOTSTRAP_NAME, "exec")

    fd = os.open(home_dir, os.O_RDONLY | os.O_DIRECTORY)
    try:
        for index, part in enumerate(rel.parts):
            last = index == len(rel.parts) - 1
            try:
                os.mkdir(part, 0o700, dir_fd=fd)
            except FileExistsError:
                pass
            os.fsync(fd)
            nxt = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = nxt
            st = os.fstat(fd)
            # existing ancestors: uid-owned and not group/world writable; the
            # install directory itself: private
            if st.st_uid != os.geteuid() or (st.st_mode & (0o077 if last else 0o022)) != 0:
                raise BootstrapInstallError("install path must be uid-owned and private")
        tmp = f".{BOOTSTRAP_NAME}.{uuid.uuid4().hex}.tmp"
        out = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o500, dir_fd=fd)
        try:
            try:
                view = memoryview(data)
                while view:
                    view = view[os.write(out, view):]
                os.fchmod(out, 0o500)
                os.fsync(out)
            finally:
                os.close(out)
            os.rename(tmp, BOOTSTRAP_NAME, src_dir_fd=fd, dst_dir_fd=fd)
        except BaseException:
            try:
                os.unlink(tmp, dir_fd=fd)
            except OSError:
                pass
            raise
        os.fsync(fd)
    finally:
        os.close(fd)
    final = home_dir.joinpath(*rel.parts) / BOOTSTRAP_NAME
    config_path = config if config is not None else (
        home_dir / ".yggterm/config/swarm/composer-managed.json")
    return {
        "path": str(final),
        "sha256": _sha256_hex(data),
        "exec_start": f"{python} -I -B {final} --config {config_path}",
    }


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Stage and verify the managed tools.swarmharness package."
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_manifest = sub.add_parser("manifest", help="Generate a pinned manifest from source.")
    p_manifest.add_argument("--source-dir", type=Path, required=True)
    p_manifest.add_argument("--output", type=Path, required=True)
    p_manifest.add_argument("--source-revision", default=None)

    p_stage = sub.add_parser("stage", help="Atomically stage and smoke-test a generation.")
    p_stage.add_argument("--source-dir", type=Path, required=True)
    p_stage.add_argument("--staging-root", type=Path, required=True)
    p_stage.add_argument("--manifest", type=Path, required=True)
    p_stage.add_argument("--generation", default=None)
    p_stage.add_argument("--legacy-loader", type=Path, default=None)
    p_stage.add_argument("--json", action="store_true", dest="as_json")

    p_verify = sub.add_parser("verify", help="Verify an existing staged generation.")
    p_verify.add_argument("--generation-dir", type=Path, required=True)
    p_verify.add_argument("--manifest", type=Path, default=None)
    p_verify.add_argument("--expected-digest", default=None)
    p_verify.add_argument("--json", action="store_true", dest="as_json")

    p_boot = sub.add_parser(
        "install-bootstrap", help="Install the managed tick bootstrap at a trusted absolute path.")
    p_boot.add_argument("--source", type=Path, default=Path(__file__).resolve().parent / BOOTSTRAP_NAME)
    p_boot.add_argument("--install-dir", type=Path, default=None)
    p_boot.add_argument("--python", default="/usr/bin/python3")
    p_boot.add_argument("--config", type=Path, default=None)
    p_boot.add_argument("--json", action="store_true", dest="as_json")

    args = parser.parse_args(argv)
    if args.command == "verify" and args.manifest is None and args.expected_digest is None:
        parser.error("verify requires --manifest or --expected-digest")
    return args


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    if args.command == "manifest":
        manifest = build_manifest(args.source_dir, source_revision=args.source_revision)
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(
            json.dumps(manifest, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        return 0

    if args.command == "stage":
        manifest = load_manifest(args.manifest)
        result = stage_managed_composer(
            args.source_dir,
            args.staging_root,
            manifest,
            generation_id=args.generation,
            legacy_loader=args.legacy_loader,
        )
        if args.as_json:
            print(json.dumps(result.to_dict(), sort_keys=True))
        else:
            print(f"staged {result.generation_id} -> {result.generation_dir}")
        return 0

    if args.command == "install-bootstrap":
        install_dir = args.install_dir or (
            _bootstrap_home(None) / ".yggterm/swarm/composer/managed/bin")
        result = install_bootstrap(args.source, install_dir, python=args.python, config=args.config)
        if args.as_json:
            print(json.dumps(result, sort_keys=True))
        else:
            print(f"installed {result['path']}\nExecStart={result['exec_start']}")
        return 0

    if args.command == "verify":
        expected = load_manifest(args.manifest) if args.manifest else None
        manifest = verify_staged_generation(
            args.generation_dir,
            expected,
            expected_digest=args.expected_digest,
            run_smoke=True,
        )
        if args.as_json:
            print(json.dumps({"verified": True, "package_digest": manifest["package_digest"]}))
        else:
            print(f"verified {args.generation_dir} ({manifest['package_digest']})")
        return 0

    return 2


if __name__ == "__main__":
    raise SystemExit(main())
