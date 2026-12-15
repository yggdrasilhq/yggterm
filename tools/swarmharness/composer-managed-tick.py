#!/usr/bin/env -S python3 -I -B
"""composer-managed-tick — fail-closed bootstrap for the managed composer review.

Run it isolated: ``python3 -I -B composer-managed-tick.py`` (no user site, no
``PYTHON*`` environment, no working directory or script directory on
``sys.path``, no bytecode). This file is the only code trusted before the
pinned generation is verified, so it is deliberately small, stdlib-only and
self-contained. It never imports ``tools`` from anywhere but the verified
generation:

1. The pin is read from a separately trusted config file (a schema distinct
   from the generation's ``MANIFEST.json``): a private file owned by this user,
   under directories that only root or this user may change, opened with
   ``O_NOFOLLOW``. Duplicate and unknown keys are rejected.
2. The install-time manifest (``MANIFEST.json``: path and sha256 of every
   installed file) is verified against the files on disk and the external pin:
   the module set must equal the closed set EMBEDDED HERE, with the canonical
   initializer bytes EMBEDDED HERE, in a generation whose directories and
   files only root or this user may change. A mixed generation (an install or
   upgrade interrupted halfway) fails the manifest check.
3. Only then is the generation put first on ``sys.path`` and imported by
   absolute path.

Scope: an actor that is the same OS user as the tick can rewrite the verified
files in place after the check. That is the documented same-UID trust boundary;
installs are expected to replace files atomically, and this bootstrap does not
defend against in-place replacement by its own user.

Refusals print a fixed reason code only: never exception text, a path or a
name derived from input. The direct review path is never a fallback.

Startup trust (nothing here can be checked by code that has already run, so it is
checked FIRST, before any import beyond ``sys``): when executed as a script the
interpreter must be isolated (``-I``), else the bootstrap refuses ``not-isolated``
before importing anything an ambient ``PYTHONPATH`` could shadow; and the script
must live at a trusted absolute path (a regular uid-owned file, not group/world
writable, every ancestor owned by root or this uid and not group/world writable
unless sticky), else it refuses ``bootstrap-untrusted``. The operator installs it
there with ``stage_managed_composer.py install-bootstrap`` and runs it from an
absolute ``ExecStart`` (see the spec).

``COMPOSER_MANAGED_CONFIG`` is REMOVED: if it is set, the tick refuses
``config-env-removed`` rather than silently falling back to the default pin file;
pass the config with ``--config``.

``--config <cfg> --reconcile <batch> [--retry]`` is the operator's reconciliation of
one batch recovery preserved (``composer_review.reconcile_kept_batch``): it releases
the attempt's lease and leaves the batch held; ``--retry`` also makes it eligible.

Miner-upgrade sequence:
1. Stage a new generation with ``stage_managed_composer.py``, which verifies that
   ``composer-tick.py`` declares ``OUTBOX_LOCK_PROTOCOL = 1`` and pins its
   ``miner_sha256`` inside ``MANIFEST.json`` and the ``package_digest``.
2. Atomically replace ``~/.local/bin/composer-tick.py`` with the new miner and
   update the trusted config's ``generation_dir`` and ``expected_digest`` to the
   newly staged generation. Managed startup holds
   (``managed-tick-refused:legacy-miner-stale``) while the installed miner is not
   the staged one.

Outbox fence (why an old unlocked miner cannot race acceptance unnoticed):
A managed run reads the kernel's ``outbox.jsonl`` once, under the outbox writer
lock, and reviews those bytes from memory (no copy is written outside the
private review tree). Acceptance re-checks the REAL ``outbox.jsonl`` after the
review (taking the writer lock, held until the dispatch ends) and again right
before the marker is written; a change, a legacy unlocked append included, is
``stale-basis``. A lock-aware miner waits on the lock until the acceptance has
committed. The managed install stops and disables the old miner timer first. A
person deliberately running an old copy of the miner by hand is an operator
action outside the threat model, accepted as a documented limit.
"""
from __future__ import annotations

import sys

if __name__ == "__main__" and not sys.flags.isolated:
    sys.stderr.write("managed-tick-refused:not-isolated\n")
    raise SystemExit(4)

import hashlib
import importlib
import json
import os
import pwd
import re
import stat

EXIT_PIN_ERROR = 4
EXIT_LEGACY_ACTIVE = 5
EXIT_INTERNAL = 6

DIAG_CONFIG_INVALID = "managed-tick-refused:config-invalid"
DIAG_PIN_MISSING = "managed-tick-refused:pin-missing"
DIAG_PIN_MISMATCH = "managed-tick-refused:pin-mismatch"
DIAG_GENERATION_UNVERIFIED = "managed-tick-refused:generation-unverified"
DIAG_LEGACY_ACTIVE = "managed-tick-refused:legacy-review-active"
DIAG_INTERNAL = "managed-tick-refused:internal-error"
DIAG_NOT_ISOLATED = "managed-tick-refused:not-isolated"
DIAG_BOOTSTRAP_UNTRUSTED = "managed-tick-refused:bootstrap-untrusted"
DIAG_CONFIG_ENV_REMOVED = "managed-tick-refused:config-env-removed"
DIAG_LEGACY_WRAPPER_STALE = "managed-tick-refused:legacy-wrapper-stale"
DIAG_LEGACY_MINER_STALE = "managed-tick-refused:legacy-miner-stale"
REMOVED_CONFIG_ENV = "COMPOSER_MANAGED_CONFIG"
LEGACY_REVIEW_INSTALL = ".local/bin/composer_review.py"
LEGACY_MINER_INSTALL = ".local/bin/composer-tick.py"

CONFIG_SCHEMA = "composer-managed-callsite-config-v1"
_CONFIG_KEYS = frozenset({"config_schema", "generation_dir", "expected_digest", "enrollment_path"})

# Embedded copy of the stager's CLOSED_MODULE_SET (26 modules). A drift test
# compares this against stage_managed_composer.CLOSED_MODULE_SET.
CLOSED_MODULE_SET = frozenset({
    "auth_lease_authority.py",
    "auth_pool.py",
    "auth_pool_antigravity.py",
    "auth_pool_codex.py",
    "auth_run_admission.py",
    "auth_run_lease.py",
    "brain_observations.py",
    "brain_route.py",
    "broker_worker_adapter.py",
    "composer_managed_assembly.py",
    "composer_managed_entry.py",
    "composer_managed_runner.py",
    "composer_review.py",
    "durable_fs.py",
    "native_auth_observation.py",
    "native_claude_producer.py",
    "native_codex_producer.py",
    "review_completion.py",
    "review_invocation.py",
    "review_jobs.py",
    "review_policy.py",
    "review_snapshot.py",
    "review_stage.py",
    "session_review.py",
    "swarmconfig.py",
    "worker_entry.py",
})
_TOOLS_INIT_BYTES = b'"""Managed tools namespace package."""\n'
_SWARMHARNESS_INIT_BYTES = b'"""Managed tools.swarmharness runtime package."""\n'
_LAYOUT_BYTES = {
    "tools/__init__.py": _TOOLS_INIT_BYTES,
    "tools/swarmharness/__init__.py": _SWARMHARNESS_INIT_BYTES,
}
_CLOSED_STEMS = frozenset(name[:-3] for name in CLOSED_MODULE_SET)

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_MAX_CONFIG_BYTES = 64 * 1024
_MAX_MODULE_BYTES = 8 * 1024 * 1024
_O_FLAGS = getattr(os, "O_CLOEXEC", 0)


class Refusal(Exception):
    """A fail-closed refusal carrying only a fixed diagnostic and exit code."""

    def __init__(self, diagnostic: str, code: int = EXIT_PIN_ERROR) -> None:
        super().__init__(diagnostic)
        self.diagnostic = diagnostic
        self.code = code


def _emit_refusal(diagnostic: str, code: int = EXIT_PIN_ERROR) -> int:
    sys.stderr.write(diagnostic + "\n")
    sys.stderr.flush()
    return code


def _sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _is_sha256(value) -> bool:
    return type(value) is str and bool(_SHA256_RE.fullmatch(value))


def _is_pos_int(value) -> bool:
    return type(value) is int and value > 0


def _strict_json(data: bytes):
    def no_duplicates(pairs):
        keys = [key for key, _ in pairs]
        if len(set(keys)) != len(keys):
            raise ValueError("duplicate key")
        return dict(pairs)

    def no_constants(_name):
        raise ValueError("non-finite constant")

    return json.loads(data.decode("utf-8"), object_pairs_hook=no_duplicates,
                      parse_constant=no_constants)


# --------------------------------------------------------------------------
# Trusted file reading
# --------------------------------------------------------------------------

def _home_dir() -> str:
    home = os.environ.get("HOME")
    if not home or not os.path.isabs(home):
        home = pwd.getpwuid(os.geteuid()).pw_dir
    return home


def _chain_dir_trusted(st: os.stat_result, *, leaf_parent: bool) -> bool:
    """A directory only root or this user may change. A sticky world-writable
    directory (``/tmp``) is acceptable ONLY as an ancestor owned by root: entries
    beneath it cannot be replaced by others."""
    if not stat.S_ISDIR(st.st_mode) or st.st_uid not in (0, os.geteuid()):
        return False
    if (st.st_mode & 0o022) == 0:
        return True
    return (not leaf_parent and st.st_uid == 0 and bool(st.st_mode & stat.S_ISVTX))


def _ancestors_trusted(real: str) -> bool:
    """Every directory from the root down to the parent of ``real`` is trusted."""
    try:
        parent = os.path.dirname(real)
        first = True
        while True:
            if not _chain_dir_trusted(os.lstat(parent), leaf_parent=first):
                return False
            first = False
            up = os.path.dirname(parent)
            if up == parent:
                return True
            parent = up
    except OSError:
        return False


def _file_trusted(st: os.stat_result, *, private: bool) -> bool:
    """A regular file owned by root or this user that no one else may write
    (``private``: owned by this user and closed to group and others)."""
    if not stat.S_ISREG(st.st_mode):
        return False
    if private:
        return st.st_uid == os.geteuid() and (st.st_mode & 0o077) == 0
    return st.st_uid in (0, os.geteuid()) and (st.st_mode & 0o022) == 0


def read_private_file(path, *, max_bytes: int = _MAX_CONFIG_BYTES) -> bytes:
    """Read ``path`` only if it is a private file owned by this user whose
    directories only root or this user may change. The leaf is opened with
    ``O_NOFOLLOW`` and read from the descriptor that was checked. Raises
    ``OSError``/``ValueError``."""
    if type(path) is not str or not path.startswith("/"):
        raise ValueError("path")
    target = os.path.join(os.path.realpath(os.path.dirname(path)), os.path.basename(path))
    if not _ancestors_trusted(target):
        raise ValueError("ancestor untrusted")
    # O_NONBLOCK: a FIFO at the leaf must not hang the open; the type is
    # checked on the descriptor below before anything is read.
    leaf = os.open(target, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | _O_FLAGS)
    try:
        st = os.fstat(leaf)
        if not _file_trusted(st, private=True) or st.st_size > max_bytes:
            raise ValueError("file untrusted")
        data = os.read(leaf, max_bytes + 1)
        if len(data) > max_bytes:
            raise ValueError("file too large")
        return data
    finally:
        os.close(leaf)


def script_path_trusted(script) -> bool:
    """The bootstrap lives at a trusted absolute path (see the module docstring)."""
    if type(script) is not str or not script.startswith("/"):
        return False
    try:
        real = os.path.realpath(script)
        st = os.lstat(real)
    except OSError:
        return False
    return (_file_trusted(st, private=False) and st.st_uid == os.geteuid()
            and _ancestors_trusted(real))


def default_config_path() -> str:
    return os.path.join(_home_dir(), ".yggterm/config/swarm/composer-managed.json")


def load_config(config_path) -> dict:
    """Read and strictly validate the pin config; raises ``Refusal``."""
    try:
        raw = _strict_json(read_private_file(config_path))
    except (OSError, ValueError, UnicodeError):
        raise Refusal(DIAG_CONFIG_INVALID) from None
    if (type(raw) is not dict or raw.get("config_schema") != CONFIG_SCHEMA
            or not set(raw) <= _CONFIG_KEYS):
        raise Refusal(DIAG_CONFIG_INVALID)
    return raw


# --------------------------------------------------------------------------
# Verify-before-load
# --------------------------------------------------------------------------

def _compute_package_digest(layout, modules, tick_sha256, miner_sha256=None) -> str:
    # the digest the external pin covers binds this bootstrap's own source hash
    # and the lock-aware miner wrapper hash
    payload = {"schema_version": 1, "layout": layout, "modules": modules,
               "tick_sha256": tick_sha256}
    if miner_sha256 is not None:
        payload["miner_sha256"] = miner_sha256
    return _sha256_hex(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8"))


_VERIFIED_MINER_SHA256: str | None = None


def _read_regular_at(dirfd: int, name: str, limit: int) -> bytes:
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | _O_FLAGS, dir_fd=dirfd)
    try:
        st = os.fstat(fd)
        if not _file_trusted(st, private=False) or st.st_size > limit:
            raise ValueError("not a bounded trusted regular file")
        chunks = []
        remaining = limit + 1
        while remaining > 0:
            chunk = os.read(fd, min(1 << 20, remaining))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        data = b"".join(chunks)
        if len(data) > limit:
            raise ValueError("file too large")
        return data
    finally:
        os.close(fd)


def _open_subdir(dirfd: int, name: str) -> int:
    fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | _O_FLAGS, dir_fd=dirfd)
    if not _chain_dir_trusted(os.fstat(fd), leaf_parent=True):
        os.close(fd)
        raise ValueError("directory untrusted")
    return fd


def verify_generation(generation_dir, expected_digest: str) -> dict:
    """Return ``{module_fullname: (source_bytes, is_package)}`` verified in memory.

    Raises ``Refusal`` unless the generation is byte-identical to the pinned,
    canonical, closed module layout, in directories only root or this user may
    change. A generation that is not exactly one complete install (a mixed or
    half-installed one) fails here.
    """
    global _VERIFIED_MINER_SHA256
    _VERIFIED_MINER_SHA256 = None
    if type(generation_dir) is not str or not generation_dir.startswith("/"):
        raise Refusal(DIAG_CONFIG_INVALID)
    try:
        return _verify_generation(generation_dir, expected_digest)
    except Refusal:
        raise
    except (OSError, ValueError, UnicodeError):
        raise Refusal(DIAG_GENERATION_UNVERIFIED) from None


def _verify_generation(generation_dir: str, expected_digest: str) -> dict:
    root = os.open(generation_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | _O_FLAGS)
    open_fds = [root]
    try:
        if (not _chain_dir_trusted(os.fstat(root), leaf_parent=True)
                or not _ancestors_trusted(os.path.realpath(generation_dir))):
            raise Refusal(DIAG_GENERATION_UNVERIFIED)
        if set(os.listdir(root)) != {"MANIFEST.json", "tools"}:
            raise Refusal(DIAG_GENERATION_UNVERIFIED)
        manifest = _strict_json(_read_regular_at(root, "MANIFEST.json", _MAX_CONFIG_BYTES))
        if (type(manifest) is not dict or manifest.get("schema_version") != 1
                or type(manifest.get("schema_version")) is not int
                or manifest.get("package") != "tools.swarmharness"):
            raise Refusal(DIAG_GENERATION_UNVERIFIED)
        layout = manifest.get("layout")
        modules = manifest.get("modules")
        if type(layout) is not dict or set(layout) != set(_LAYOUT_BYTES):
            raise Refusal(DIAG_GENERATION_UNVERIFIED)
        if type(modules) is not dict or set(modules) != CLOSED_MODULE_SET:
            raise Refusal(DIAG_GENERATION_UNVERIFIED)
        for meta in list(layout.values()) + list(modules.values()):
            if (type(meta) is not dict or not _is_sha256(meta.get("sha256"))
                    or not _is_pos_int(meta.get("size"))):
                raise Refusal(DIAG_GENERATION_UNVERIFIED)
        for relpath, canonical in _LAYOUT_BYTES.items():
            meta = layout[relpath]
            if meta["sha256"] != _sha256_hex(canonical) or meta["size"] != len(canonical):
                raise Refusal(DIAG_PIN_MISMATCH)
        provenance = manifest.get("provenance")
        tick_pin = provenance.get("tick_sha256") if type(provenance) is dict else None
        miner_pin = provenance.get("miner_sha256") if type(provenance) is dict else None
        if not _is_sha256(tick_pin) or not _is_sha256(miner_pin):
            # a manifest that does not pin this bootstrap and miner inside its digest
            raise Refusal(DIAG_GENERATION_UNVERIFIED)
        own_file = globals().get("__file__")
        if type(own_file) is str and own_file.startswith("/"):
            own_dir = os.open(os.path.dirname(own_file), os.O_RDONLY | os.O_DIRECTORY | _O_FLAGS)
            try:
                own = _read_regular_at(own_dir, os.path.basename(own_file), _MAX_MODULE_BYTES)
            finally:
                os.close(own_dir)
            if _sha256_hex(own) != tick_pin:
                raise Refusal(DIAG_PIN_MISMATCH)
        recomputed = _compute_package_digest(layout, modules, tick_pin, miner_pin)
        if manifest.get("package_digest") != recomputed or recomputed != expected_digest:
            raise Refusal(DIAG_PIN_MISMATCH)

        tools_fd = _open_subdir(root, "tools")
        open_fds.append(tools_fd)
        if set(os.listdir(tools_fd)) != {"__init__.py", "swarmharness"}:
            raise Refusal(DIAG_GENERATION_UNVERIFIED)
        pkg_fd = _open_subdir(tools_fd, "swarmharness")
        open_fds.append(pkg_fd)
        if set(os.listdir(pkg_fd)) != set(modules) | {"__init__.py"}:
            raise Refusal(DIAG_GENERATION_UNVERIFIED)

        verified = {}
        for fullname, dirfd, relpath in (
            ("tools", tools_fd, "tools/__init__.py"),
            ("tools.swarmharness", pkg_fd, "tools/swarmharness/__init__.py"),
        ):
            data = _read_regular_at(dirfd, "__init__.py", _MAX_MODULE_BYTES)
            if data != _LAYOUT_BYTES[relpath]:
                raise Refusal(DIAG_PIN_MISMATCH)
            verified[fullname] = (data, True)
        for name, meta in modules.items():
            data = _read_regular_at(pkg_fd, name, _MAX_MODULE_BYTES)
            if len(data) != meta["size"] or _sha256_hex(data) != meta["sha256"]:
                raise Refusal(DIAG_PIN_MISMATCH)
            verified["tools.swarmharness." + name[:-3]] = (data, False)
        global _VERIFIED_MINER_SHA256
        _VERIFIED_MINER_SHA256 = miner_pin
        return verified
    finally:
        for fd in open_fds:
            try:
                os.close(fd)
            except OSError:
                pass


def activate_generation(generation_dir: str) -> None:
    """Import ``tools`` and ``tools.swarmharness.*`` from the verified generation.
    Called only after ``verify_generation`` accepted it; earlier ``tools`` imports
    are dropped so nothing from another copy is reused."""
    for name in list(sys.modules):
        if name == "tools" or name.startswith("tools.") or name in _CLOSED_STEMS:
            del sys.modules[name]
    sys.path.insert(0, generation_dir)
    importlib.invalidate_caches()


def _read_installed_legacy(relpath: str) -> tuple[bool, bytes | None]:
    """Read an installed legacy script under ``$HOME``: ``(True, None)`` only on
    ``ENOENT`` (absent), ``(True, bytes)`` for a regular non-symlink file, and
    ``(False, None)`` on any other outcome."""
    try:
        fd = os.open(os.path.join(_home_dir(), relpath), os.O_RDONLY | os.O_NOFOLLOW | _O_FLAGS)
    except FileNotFoundError:
        return True, None
    except (OSError, ValueError):
        return False, None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > _MAX_MODULE_BYTES:
            return False, None
        data = os.read(fd, _MAX_MODULE_BYTES + 1)
        return (True, data) if len(data) <= _MAX_MODULE_BYTES else (False, None)
    except OSError:
        return False, None
    finally:
        os.close(fd)


def _legacy_miner_current(sources: dict, expected_sha256: str | None = None) -> bool:
    """The installed miner/outbox writer (``~/.local/bin/composer-tick.py``), if
    any, must match the lock-aware writer digest pinned by the verified
    generation. An older unlocked miner would append to the outbox without
    taking ``outbox.lock``. Only ``ENOENT`` means absent."""
    ok, data = _read_installed_legacy(LEGACY_MINER_INSTALL)
    if not ok:
        return False
    if data is None:
        return True
    pin = expected_sha256 if expected_sha256 is not None else _VERIFIED_MINER_SHA256
    return _is_sha256(pin) and _sha256_hex(data) == pin


def _legacy_wrapper_current(sources: dict) -> bool:
    """The installed legacy review copy (``~/.local/bin/composer_review.py``), if
    any, must be byte-identical to the verified generation's composer_review,
    and any installed miner (``~/.local/bin/composer-tick.py``) must match the
    verified lock-aware writer digest."""
    ok, data = _read_installed_legacy(LEGACY_REVIEW_INSTALL)
    if not ok:
        return False
    if data is not None and data != sources["tools.swarmharness.composer_review"][0]:
        return False
    if not _legacy_miner_current(sources):
        raise Refusal(DIAG_LEGACY_MINER_STALE, EXIT_LEGACY_ACTIVE)
    return True


def run_managed_tick(config: dict, reconcile=None) -> int:
    expected_digest = config.get("expected_digest")
    if expected_digest is None or expected_digest == "":
        raise Refusal(DIAG_PIN_MISSING)
    if not _is_sha256(expected_digest):
        raise Refusal(DIAG_PIN_MISMATCH)
    sources = verify_generation(config.get("generation_dir"), expected_digest)
    if not _legacy_wrapper_current(sources):
        raise Refusal(DIAG_LEGACY_WRAPPER_STALE, EXIT_LEGACY_ACTIVE)
    activate_generation(config["generation_dir"])
    try:
        cr = importlib.import_module("tools.swarmharness.composer_review")
        cme = importlib.import_module("tools.swarmharness.composer_managed_entry")
    except ImportError:
        raise Refusal(DIAG_GENERATION_UNVERIFIED) from None
    # the ONE serialized presence check (managed ticks probe one at a time), so an
    # overlapping managed tick reads as busy, never as a legacy reviewer
    presence = cr._managed_presence_check()
    if presence is cr.PRESENCE_BUSY:
        return int(cr._busy_exit())       # probe contention past the bound: busy
    if presence:
        raise Refusal(DIAG_LEGACY_ACTIVE, EXIT_LEGACY_ACTIVE)
    return int(cr.main(
        dispatch_factory=lambda: cme.build_managed_dispatch(
            {"enrollment_path": config.get("enrollment_path")}
        ),
        reconcile=reconcile,
    ))


def _bounded_exit_code(escaped) -> int:
    """A propagated exit code constrained to 1..255. A callback that escaped the
    tick never completed it, so 0 (and any non-integer, bool or out-of-range
    value) cannot read as success: it maps to the internal-error code."""
    if isinstance(escaped, SystemExit):
        code = escaped.code
        if type(code) is int and 1 <= code <= 255:
            return code
        return EXIT_INTERNAL
    if isinstance(escaped, KeyboardInterrupt):
        return 130
    return EXIT_INTERNAL


def main(argv=None) -> int:
    sys.dont_write_bytecode = True
    if not sys.flags.isolated:
        return _emit_refusal(DIAG_NOT_ISOLATED)
    if os.environ.get(REMOVED_CONFIG_ENV) is not None:
        return _emit_refusal(DIAG_CONFIG_ENV_REMOVED)
    if __name__ == "__main__" and not script_path_trusted(globals().get("__file__")):
        return _emit_refusal(DIAG_BOOTSTRAP_UNTRUSTED)
    args = list(sys.argv[1:] if argv is None else argv)
    config_path = None
    reconcile = None
    if len(args) in (4, 5) and args[2] == "--reconcile" and args[4:] in ([], ["--retry"]):
        # the operator's reconciliation of ONE preserved batch: --retry, naming the
        # batch, is the only way a preserved batch becomes eligible again
        reconcile, args = (args[3], len(args) == 5), args[:2]
    if args:
        if len(args) == 2 and args[0] == "--config":
            config_path = args[1]
        else:
            return _emit_refusal(DIAG_CONFIG_INVALID)
    exit_code = None
    try:
        config = load_config(config_path if config_path is not None else default_config_path())
        return run_managed_tick(config, reconcile=reconcile)
    except Refusal as refusal:
        return _emit_refusal(refusal.diagnostic, refusal.code)
    except Exception:  # noqa: BLE001 - never leak exception text or paths
        return _emit_refusal(DIAG_INTERNAL, EXIT_INTERNAL)
    except BaseException as escaped:  # noqa: BLE001 - SystemExit and friends
        # A native decoder or readback callback may raise SystemExit (or another
        # BaseException) carrying private payload. Only a bounded integer code is
        # taken from it, here; the exception object is dropped, and the fixed
        # refusal is emitted OUTSIDE the handler so no exception context or
        # payload can reach stderr through a traceback chain.
        exit_code = _bounded_exit_code(escaped)
    return _emit_refusal(DIAG_INTERNAL, exit_code)


if __name__ == "__main__":
    raise SystemExit(main())
