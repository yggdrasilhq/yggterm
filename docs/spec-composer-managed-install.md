# Managed Composer Staging Specification (`tools.swarmharness`)

## Scope and Problem Statement

The legacy `composer_deploy.sh` installer copies a flat list of kernel files (`MODULES`) into `~/.yggterm/swarm/composer/kernel`. That flat layout cannot satisfy package-relative imports (`from . import ...`) used by `composer_review`, the supervised dispatcher, admission controller, lease store, review jobs, and review policy.

`stage_managed_composer.py` provides a bounded, hash-pinned, atomic staging pipeline that materializes an importable `tools.swarmharness` package inside an operator-supplied isolated staging root without touching live host state, systemd timers, auth stores, existing final generations, or the legacy loader.

## Runtime Roots and Closed Module Set

The staged package is strictly bounded to the transitive closure of the eight runtime roots (`CLOSED_MODULE_SET`, 24 modules):

- **Runtime roots:** `composer_review.py`, `composer_managed_runner.py`, `composer_managed_entry.py`, `broker_worker_adapter.py`, `auth_run_admission.py`, `auth_run_lease.py`, `review_jobs.py`, `review_policy.py`
- **Transitive dependencies:** `auth_lease_authority.py`, `auth_pool.py`, `auth_pool_antigravity.py`, `auth_pool_codex.py`, `brain_observations.py`, `brain_route.py`, `composer_managed_assembly.py`, `native_auth_observation.py`, `native_claude_producer.py`, `review_completion.py`, `review_invocation.py`, `review_snapshot.py`, `review_stage.py`, `session_review.py`, `swarmconfig.py`, `worker_entry.py`

No broad recursive directory copying is permitted. Only explicit files in `CLOSED_MODULE_SET` plus canonical `tools/__init__.py` and `tools/swarmharness/__init__.py` markers are staged.

### AST Closure Verification and Known Boundaries

`derive_transitive_deps` extracts internal edges from module ASTs across relative imports, `tools.swarmharness.*` / `swarmharness.*` imports, flat sibling fallbacks, and literal `importlib.import_module` calls, so `TRANSITIVE_DEPS` can be verified directly against real repository sources.

Known runtime boundaries outside static module staging:
- **Non-`.py` assets:** `scan_asset_references` flags `__file__`, `importlib.resources`, and `open` in manifest provenance, as data files are not staged.
- **Child processes:** Consumers launching `worker_entry` (or any `-m` subprocess) must propagate `generations/<id>` on `PYTHONPATH` and preserve `-B` / `PYTHONDONTWRITEBYTECODE=1`.
- **Interpreter parity:** Smoke checks run under `python3 -B -I` using the staging interpreter; runtime consumers must use a matching Python version/ABI.

## Manifest, Hash Pinning, and Trust Model

1. Every staged generation is governed by `MANIFEST.json` (`schema_version = 1`, `package = "tools.swarmharness"`, `runtime_roots == RUNTIME_ROOTS`, `provenance.source_revision`, and `layout`).
2. `package_digest` binds `schema_version`, `layout` (`tools/__init__.py` and `tools/swarmharness/__init__.py`), and all 24 `modules` entries (lowercase-hex `sha256` and positive non-bool `size`).
3. `verify_staged_generation` and CLI `verify` require an external pin (`--manifest` or `--expected-digest`)—self-referential verification against an unpinned `MANIFEST.json` is rejected.
4. `lstat` verification rejects symlinks at the generation root, `tools/`, `tools/swarmharness/`, `MANIFEST.json`, initializers, and all modules.
5. **Verify-before-load & bytecode rejection:** Integrity comes from verifying against an external pin before importing and running consumers with `-B` / `PYTHONDONTWRITEBYTECODE=1`, not from filesystem permissions alone. `__pycache__` directories and `.pyc`/`.pyo` files are explicitly rejected.

## Atomic & Immutable Staging Lifecycle

1. Validate `generation_id` against `^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$`.
2. Stage into a temporary sibling directory `<staging_root>/generations/.stage-<gen_id>-<pid>-<rand>`.
3. Write `tools/__init__.py`, `tools/swarmharness/__init__.py`, all 24 modules, and `MANIFEST.json` with `0o444` permissions and `fsync`, then `fsync` directories and `chmod` them to `0o555`.
4. Run `verify_staged_generation` (layout, symlink, bytecode, initializer, module hash, and `python3 -B -I` import smoke) and `verify_legacy_loader_intact` **before** promotion.
5. Atomically promote via `renameat2(RENAME_NOREPLACE)` (with `flock` + `os.rename` fallback) so existing files or empty directories are never overwritten (`GenerationExistsError`), then `fsync` `generations/`.
6. On any `BaseException`, restore permissions and remove `.stage-*` without exposing a partial generation.

## Legacy Loader Coexistence and Non-Goals

- When `--legacy-loader` is supplied, `stage_managed_composer.py` rejects paths overlapping `staging_root`, recursively snapshots files, directories, and symlinks via `lstat`, and verifies the baseline remains intact before promotion.
- Out of scope: live systemd timer activation, credential/auth installation, and live `$HOME` activation.
