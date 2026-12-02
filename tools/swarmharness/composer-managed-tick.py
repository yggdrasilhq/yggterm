#!/usr/bin/env -S python3 -I -B
"""composer-managed-tick — fail-closed bootstrap for the managed composer review.

Run it isolated: ``python3 -I -B composer-managed-tick.py`` (no user site, no
``PYTHON*`` environment, no working directory or script directory on
``sys.path``, no bytecode). This file is the only code trusted before the
pinned generation is verified, so it is deliberately small, stdlib-only and
self-contained. It never imports ``tools`` from the filesystem:

1. The pin is read from a separately trusted config file (a schema distinct
   from the generation's ``MANIFEST.json``): uid-owned, private, every ancestor
   directory up to ``$HOME`` uid-owned and not writable by others, opened with
   ``O_NOFOLLOW`` and read from that same descriptor. Duplicate and unknown
   keys are rejected.
2. Every module's bytes are read ONCE into memory through directory-fd relative
   ``O_NOFOLLOW`` opens and verified against the manifest and the external pin,
   and the module set must equal the closed set EMBEDDED HERE, with the
   canonical initializer bytes EMBEDDED HERE.
3. A first-in-line ``meta_path`` finder then serves ONLY those verified bytes
   for ``tools`` and ``tools.swarmharness.*``, refuses everything else in that
   namespace (and every flat import of a closed-set module name), and never
   touches the filesystem again for package code.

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
"""
from __future__ import annotations

import sys

if __name__ == "__main__" and not sys.flags.isolated:
    sys.stderr.write("managed-tick-refused:not-isolated\n")
    raise SystemExit(4)

import hashlib
import importlib
import importlib.abc
import importlib.machinery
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
REMOVED_CONFIG_ENV = "COMPOSER_MANAGED_CONFIG"
LEGACY_REVIEW_INSTALL = ".local/bin/composer_review.py"

CONFIG_SCHEMA = "composer-managed-callsite-config-v1"
_CONFIG_KEYS = frozenset({"config_schema", "generation_dir", "expected_digest", "enrollment_path"})

# Embedded copy of the stager's CLOSED_MODULE_SET (24 modules). A drift test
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
    "native_auth_observation.py",
    "native_claude_producer.py",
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
# Trusted file reading (item 3)
# --------------------------------------------------------------------------

def _home_dir() -> str:
    home = os.environ.get("HOME")
    if not home or not os.path.isabs(home):
        home = pwd.getpwuid(os.geteuid()).pw_dir
    return home


def _trusted_dir(st: os.stat_result) -> bool:
    return (stat.S_ISDIR(st.st_mode) and st.st_uid == os.geteuid()
            and (st.st_mode & 0o022) == 0)


def read_trusted_file(path, *, max_bytes: int = _MAX_CONFIG_BYTES) -> bytes:
    """Read ``path`` only if it is a private uid-owned file under ``$HOME``.

    Every directory from ``$HOME`` down to the leaf's parent must be uid-owned
    and not writable by group or others; each step is opened with
    ``O_NOFOLLOW`` relative to the previous descriptor, and the leaf is read
    from the very descriptor that was validated. Raises ``OSError``/``ValueError``.
    """
    if type(path) is not str or not path.startswith("/"):
        raise ValueError("path")
    raw_home = _home_dir()
    real_home = os.path.realpath(raw_home)
    rel = None
    for base in (raw_home.rstrip("/"), real_home.rstrip("/")):
        if base and path.startswith(base + "/"):
            rel = path[len(base) + 1:]
            break
    if not rel:
        raise ValueError("outside home")
    parts = rel.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise ValueError("path components")
    fd = os.open(real_home, os.O_RDONLY | os.O_DIRECTORY | _O_FLAGS)
    try:
        if not _trusted_dir(os.fstat(fd)):
            raise ValueError("home untrusted")
        for part in parts[:-1]:
            nxt = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | _O_FLAGS, dir_fd=fd)
            os.close(fd)
            fd = nxt
            if not _trusted_dir(os.fstat(fd)):
                raise ValueError("ancestor untrusted")
        # O_NONBLOCK: a FIFO at the leaf must not hang the open; the type is
        # checked on the descriptor below before anything is read.
        leaf = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | _O_FLAGS,
                       dir_fd=fd)
    finally:
        os.close(fd)
    try:
        st = os.fstat(leaf)
        if (not stat.S_ISREG(st.st_mode) or st.st_uid != os.geteuid()
                or (st.st_mode & 0o077) != 0 or st.st_size > max_bytes):
            raise ValueError("file untrusted")
        chunks = []
        remaining = max_bytes + 1
        while remaining > 0:
            chunk = os.read(leaf, min(65536, remaining))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        data = b"".join(chunks)
        if len(data) > max_bytes:
            raise ValueError("file too large")
        return data
    finally:
        os.close(leaf)


def _chain_dir_trusted(st: os.stat_result, *, leaf_parent: bool) -> bool:
    if not stat.S_ISDIR(st.st_mode) or st.st_uid not in (0, os.geteuid()):
        return False
    if (st.st_mode & 0o022) == 0:
        return True
    # a sticky world-writable directory (``/tmp``) is acceptable ONLY as an
    # ancestor owned by root: entries beneath it cannot be replaced by others.
    return (not leaf_parent and st.st_uid == 0 and bool(st.st_mode & stat.S_ISVTX))


def script_path_trusted(script) -> bool:
    """The bootstrap lives at a trusted absolute path (see the module docstring)."""
    if type(script) is not str or not script.startswith("/"):
        return False
    try:
        real = os.path.realpath(script)
        st = os.lstat(real)
        if (not stat.S_ISREG(st.st_mode) or st.st_uid != os.geteuid()
                or (st.st_mode & 0o022) != 0):
            return False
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


def default_config_path() -> str:
    return os.path.join(_home_dir(), ".yggterm/config/swarm/composer-managed.json")


def load_config(config_path) -> dict:
    """Read and strictly validate the pin config; raises ``Refusal``."""
    try:
        raw = _strict_json(read_trusted_file(config_path))
    except (OSError, ValueError, UnicodeError):
        raise Refusal(DIAG_CONFIG_INVALID) from None
    if (type(raw) is not dict or raw.get("config_schema") != CONFIG_SCHEMA
            or not set(raw) <= _CONFIG_KEYS):
        raise Refusal(DIAG_CONFIG_INVALID)
    return raw


# --------------------------------------------------------------------------
# Verify-before-load (items 1, 2, 4)
# --------------------------------------------------------------------------

def _compute_package_digest(layout, modules, tick_sha256) -> str:
    # the digest the external pin covers binds this bootstrap's own source hash
    payload = {"schema_version": 1, "layout": layout, "modules": modules,
               "tick_sha256": tick_sha256}
    return _sha256_hex(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8"))


def _read_regular_at(dirfd: int, name: str, limit: int) -> bytes:
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | _O_FLAGS, dir_fd=dirfd)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > limit:
            raise ValueError("not a bounded regular file")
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
    return os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | _O_FLAGS, dir_fd=dirfd)


def verify_generation(generation_dir, expected_digest: str) -> dict:
    """Return ``{module_fullname: (source_bytes, is_package)}`` verified in memory.

    Raises ``Refusal`` unless the generation is byte-identical to the pinned,
    canonical, closed 22-module layout. Nothing is read twice, so nothing that
    is executed can differ from what was verified.
    """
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
        if not _is_sha256(tick_pin):
            # a manifest that does not pin this bootstrap inside its digest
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
        recomputed = _compute_package_digest(layout, modules, tick_pin)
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
        return verified
    finally:
        for fd in open_fds:
            try:
                os.close(fd)
            except OSError:
                pass


class _VerifiedLoader(importlib.abc.Loader):
    def __init__(self, sources: dict) -> None:
        self._sources = sources

    def create_module(self, spec):
        return None

    def exec_module(self, module) -> None:
        source, _is_pkg = self._sources[module.__spec__.name]
        code = compile(source, "<verified:" + module.__spec__.name + ">", "exec",
                       dont_inherit=True)
        exec(code, module.__dict__)  # noqa: S102 - bytes were verified in memory


class VerifiedFinder(importlib.abc.MetaPathFinder):
    """Serve only the verified in-memory bytes for ``tools`` / ``tools.swarmharness.*``."""

    def __init__(self, sources: dict) -> None:
        self._sources = dict(sources)
        self._loader = _VerifiedLoader(self._sources)

    def find_spec(self, fullname, path=None, target=None):
        if fullname == "tools" or fullname.startswith("tools."):
            entry = self._sources.get(fullname)
            if entry is None:
                raise ModuleNotFoundError("refused")
            spec = importlib.machinery.ModuleSpec(
                fullname, self._loader, origin="<verified:" + fullname + ">", is_package=entry[1])
            spec.has_location = False
            return spec
        if fullname in _CLOSED_STEMS:
            # a flat import of a closed-set module name is the fallback this
            # loader exists to forbid
            raise ModuleNotFoundError("refused")
        return None


def install_verified_finder(sources: dict) -> VerifiedFinder:
    for name in list(sys.modules):
        if name == "tools" or name.startswith("tools.") or name in _CLOSED_STEMS:
            del sys.modules[name]
    finder = VerifiedFinder(sources)
    sys.meta_path.insert(0, finder)
    importlib.invalidate_caches()
    return finder


def _legacy_wrapper_current(sources: dict) -> bool:
    """The installed legacy review copy (``~/.local/bin/composer_review.py``), if
    any, must be byte-identical to the verified generation's composer_review: a
    stale copy lacks the enrollment guard and would let the legacy timer run the
    direct review beside the managed one. No installed copy means nothing to guard."""
    home = _home_dir()
    path = os.path.join(home, LEGACY_REVIEW_INSTALL)
    if not os.path.lexists(path):
        return True
    try:
        dirfd = os.open(os.path.dirname(path), os.O_RDONLY | os.O_DIRECTORY | _O_FLAGS)
        try:
            data = _read_regular_at(dirfd, os.path.basename(path), _MAX_MODULE_BYTES)
        finally:
            os.close(dirfd)
    except (OSError, ValueError):
        return False
    return data == sources["tools.swarmharness.composer_review"][0]


def run_managed_tick(config: dict) -> int:
    expected_digest = config.get("expected_digest")
    if expected_digest is None or expected_digest == "":
        raise Refusal(DIAG_PIN_MISSING)
    if not _is_sha256(expected_digest):
        raise Refusal(DIAG_PIN_MISMATCH)
    sources = verify_generation(config.get("generation_dir"), expected_digest)
    if not _legacy_wrapper_current(sources):
        raise Refusal(DIAG_LEGACY_WRAPPER_STALE, EXIT_LEGACY_ACTIVE)
    install_verified_finder(sources)
    try:
        cr = importlib.import_module("tools.swarmharness.composer_review")
        cme = importlib.import_module("tools.swarmharness.composer_managed_entry")
    except ImportError:
        raise Refusal(DIAG_GENERATION_UNVERIFIED) from None
    if cr.legacy_review_active():
        raise Refusal(DIAG_LEGACY_ACTIVE, EXIT_LEGACY_ACTIVE)
    dispatch = cme.build_managed_dispatch({"enrollment_path": config.get("enrollment_path")})
    if isinstance(dispatch, cme.ManagedDispatch):
        # the receipt authority is pinned here, from the validated enrollment, and
        # passed NEXT TO the runner, never through it
        return int(cr.main(managed_review=dispatch.runner,
                           receipt_authority=dispatch.receipt_authority,
                           quota_source_factory=dispatch.quota_source_factory))
    # a typed hold: it cannot dispatch, so it needs no receipt authority
    return int(cr.main(managed_review=dispatch))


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
    if args:
        if len(args) == 2 and args[0] == "--config":
            config_path = args[1]
        else:
            return _emit_refusal(DIAG_CONFIG_INVALID)
    exit_code = None
    try:
        config = load_config(config_path if config_path is not None else default_config_path())
        return run_managed_tick(config)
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
