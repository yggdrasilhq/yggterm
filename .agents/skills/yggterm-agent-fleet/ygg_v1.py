#!/usr/bin/env python3
"""ygg v1 fleet verbs: wire contract, fleet registry, pinned SSH, join, status.

Layout of this module, top to bottom:

  1. closed catalogue and the single wire validator (section 0 of the spec)
  2. filesystem helpers (atomic, durable writes)
  3. fleet registry: writer lock, journal, locked reader
  4. SSH trust pinning and the one remote-execution path
  5. release installer (verify -> stage -> activate, crash safe)
  6. verbs: whoami, remote, join, join remove, release install, status

Every value that leaves this process, and every value that arrives from a
peer, passes `validate_envelope`. Peer text (stdout or stderr) is never
echoed: a peer reply is parsed, validated, and re-serialized locally, and
failures are reported only as codes from the closed catalogue.
"""
from __future__ import annotations

import base64
import binascii
import concurrent.futures
import datetime as dt
import fcntl
import hashlib
import io
import ipaddress
import json
import os
from pathlib import Path, PurePosixPath
import platform
import pwd
import re
import shlex
import shutil
import socket
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import uuid

MAX_READER_RECOVERY_RETRIES = 5
MAX_CHILD_TTL_SECONDS = 60
CLOCK_SKEW_TOLERANCE_SECONDS = 30
SSH_TIMEOUT_SECONDS = 8
MAX_PEER_REPLY_BYTES = 1 << 20
MAX_RELEASE_STREAM_BYTES = 256 << 20
SNAPSHOT_TTL_SECONDS = 30
SNAPSHOT_RETENTION_SECONDS = 86400
YGG_VERSION = "1.0.0"
UNKNOWN_VERSION = "0.0.0"

COVERAGE_QUALITIES = frozenset({
    "live", "cached_fresh", "stale", "unreachable", "unknown", "cached_historical",
})

COVERAGE_REASONS = frozenset({
    "ok", "cached_fresh", "cached_historical", "ttl_expired",
    "future_clock_skew", "nonce_mismatch", "invalid_ttl", "identity_drift",
    "tailscale_identity_drift", "tailscale_policy_denied",
    "ssh_host_key_untrusted", "ssh_config_tampered", "ssh_auth_failed",
    "host_unreachable", "ledger_unavailable", "fleet_view_busy",
    "fleet_journal_pending", "remote_python", "remote_path_missing",
    "fs_root_uninitialized", "contract_hash_mismatch", "clock_skew",
    "remote_recursion_blocked", "store_unreadable", "unknown",
})

CHECKS_ENUM = frozenset({
    "ssh_host_key_untrusted", "ssh_config_tampered", "ssh_auth_failed",
    "tailscale_policy_denied", "tailscale_identity_drift", "remote_python",
    "remote_path_missing", "fs_root_uninitialized", "contract_hash_mismatch",
    "clock_skew",
})

# The spec table, plus `host_unreachable`: the spec's coverage.reason catalogue
# names it for a target that cannot be reached at all (refused, timed out, no
# route), which is not an authentication failure and has no other code.
ERROR_CATALOG = {
    "identity_drift": "Remote identity changed for target; inspect and re-run 'ygg join --re-enroll' if intentional.",
    "ssh_host_key_untrusted": "Host key untrusted. Verify fingerprint and pin to ~/.ygg/config/fleet/known_hosts/<alias>.pub, or use Tailscale SSH.",
    "ssh_config_tampered": "Generated ~/.ygg/config/fleet/ssh_config failed digest check. Regenerate via 'ygg init' or 'ygg join --repair-ssh-config'.",
    "ssh_auth_failed": "Cannot reach target non-interactively. Run ssh-copy-id or configure Tailscale SSH.",
    "host_unreachable": "Target host did not answer; check the network path, the SSH service and Tailscale status.",
    "tailscale_policy_denied": "Tailscale peer denied or unreachable. Check tailscale status and Tailscale ACLs.",
    "tailscale_identity_drift": "Tailscale peer NodeID or login does not match enrolled host record. Inspect and re-enroll if intentional.",
    "remote_python": "Python >= 3.10 required on target; install python3 via system package manager.",
    "remote_path_missing": "ygg not found on non-interactive PATH on target. Add ~/.ygg/bin to ~/.zshenv, top of ~/.bashrc, or /usr/local/bin, or re-run with --install.",
    "fs_root_uninitialized": "Run 'ygg init' on target to initialize ~/.ygg/root.json.",
    "contract_hash_mismatch": "ygg contract hash mismatch between local and remote. Upgrade ygg on the older host.",
    "clock_skew": "Clock skew exceeds 30s lease tolerance. Enable NTP / systemd-timesyncd on target.",
    "future_clock_skew": "Remote timestamp is more than 30s in the future. Check NTP / systemd-timesyncd on target.",
    "nonce_mismatch": "Remote status sample nonce mismatch. Retry 'ygg status --refresh'.",
    "invalid_ttl": "Remote status TTL invalid. Retry 'ygg status --refresh' or upgrade remote ygg.",
    "remote_recursion_blocked": "Nested ygg remote invocation blocked by YGG_REMOTE_HOP guard.",
    "fleet_journal_pending": "Fleet view journal recovery pending; retry after active writer completes.",
    "fleet_view_busy": "Fleet view busy after bounded recovery retries; retry once concurrent writers settle.",
    "incomplete_coverage_cannot_prove_uniqueness": "Target host unreachable; restore connectivity or pass --host <alias> before retrying.",
    "ambiguous_reference": "Multiple matching sessions or attempts found; pass a more specific reference or handle.",
    "not_found": "No matching session, work, or attempt found.",
    "binding_conflict": "Work is already bound to another attempt. Run 'ygg session unbind' or 'ygg session rebind' first.",
    "bound_attempt_drift": "Bound attempt metadata drifted from recorded binding. Inspect and rebind explicitly.",
    "bound_attempt_missing": "Bound attempt no longer exists on target host. Run 'ygg session unbind' or 'ygg session rebind'.",
    "os_user_mismatch": "Current OS user does not match session handle owner.",
    "native_home_mismatch": "Resolved HOME or native store path does not match verified session handle.",
    "host_id_mismatch": "Local host_id does not match expected target host_id.",
    "resume_locked": "Session is already locked by another active resume process.",
    "session_open_failed": "Resumed CLI exited before opening the selected session.",
    "session_open_mismatch": "Resumed CLI process cwd or binary did not match verified session.",
    "resume_unverified": "Post-exec proof failed to verify the selected session opened; child terminated.",
    "unsupported_binary": "Official unmodified harness binary not found on PATH.",
    "install_lock_held": "Another release installer holds install.lock; retry after it completes.",
    "release_signature_invalid": "Release manifest signature verification failed against pinned trust key.",
    "release_rollback_rejected": "Release sequence or digest violates rollback floor in release-state.json.",
    "unsafe_archive_entry": "Release archive contains unsafe path or non-regular entry; staging aborted.",
    "no_admitted_native_observation": "No admitted native quota observation available.",
    "identity_fingerprint_changed": "Cached quota invalidated because identity_fingerprint changed.",
    "ledger_unavailable": "Authoritative dispatch ledger missing or unreadable on target.",
    "session_already_live": "The session already has a running process on its host; use that terminal or end it first.",
    "session_liveness_unresolved": "Could not read every running agent process on the host, so the session may already be open; retry shortly.",
    "session_cwd_missing": "The directory the session was recorded in no longer exists on its host.",
    "store_unreadable": "The native session store on this host cannot be read; check its permissions.",
}

# The remediation a peer-side error may carry when it is passed through.
PASSTHROUGH_PEER_CODES = frozenset({
    "fs_root_uninitialized", "release_signature_invalid", "release_rollback_rejected",
    "unsafe_archive_entry", "install_lock_held", "contract_hash_mismatch", "store_unreadable",
})

RE_ALIAS = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
RE_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
RE_LOGIN = re.compile(r"^[a-z_][a-z0-9_-]{0,31}\$?$")
RE_ISO_UTC = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(\.[0-9]{1,6})?Z$")
RE_HEX64 = re.compile(r"^[0-9a-f]{64}$")
RE_SEMVER = re.compile(r"^[0-9]+\.[0-9]+\.[0-9]+([+-][A-Za-z0-9._-]+)?$")
RE_HOSTPART = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.-]{0,252}$")
RE_DNS_LABEL_SAFE = re.compile(r"[^a-z0-9._-]")

SESSION_STATES = ("running", "waiting_for_input", "needs_attention", "idle", "exited", "unknown")
SERVICE_STATES = ("live", "down", "unknown")
# `dispatch` also says how far from live it is. A peer on an older release only
# ever sends `unknown`.
DISPATCH_STATES = SERVICE_STATES + ("off", "installed")
REACHABILITY = ("reachable", "unreachable", "unknown")
TRANSPORTS = ("tailscale_ssh", "ssh")

JOIN_DATA_KEYS = frozenset({
    "alias", "host_id", "root_id", "ssh_login", "transport",
    "admitted_dispatch", "tx_id", "checks",
})
STATUS_DATA_KEYS = frozenset({"snapshot_id", "config_hash", "totals", "hosts"})
WHOAMI_DATA_KEYS = frozenset({"host_id", "root_id", "ssh_login"})
AUTH_HARNESSES = ("claude-code", "codex")
AUTH_HEALTH = ("ok", "expired", "reauthorization_required", "unknown")
AUTH_HEALTH_REASONS = ("ok", "login_expired", "not_signed_in", "provider_rejected", "unsupported_binary",
                       "probe_failed", "unverified")
QUOTA_STATES = ("measured", "stale", "unknown")
QUOTA_REASONS = ("ok", "no_admitted_native_observation", "identity_fingerprint_changed", "observation_stale",
                 "probe_failed")
QUOTA_WINDOWS = ("5h", "weekly")
AUTH_ROW_KEYS = frozenset({"host", "harness", "account", "plan", "auth_health", "health_reason", "as_of", "quota"})
RE_ACCOUNT = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
HOST_ROW_KEYS = frozenset({
    "name", "host_id", "root_id", "ssh_login", "reachability", "as_of",
    "ttl_seconds", "effective_ttl_seconds", "sample_nonce", "latency_ms",
    "ygg_version", "services", "sessions_summary", "leases_active", "error_code",
})
TOTALS_KEYS = frozenset({"live_hosts", "non_live_hosts", "scope", "sessions_summary", "leases_active"})
SECRET_ENV_SUBSTRINGS = ("TOKEN", "KEY", "SECRET")
SECRET_ENV_PREFIXES = ("ANTHROPIC_", "OPENAI_", "CLAUDE_", "CODEX_")

# Every option the generated ssh_config carries; nothing else may appear in it.
EXPECTED_SSH_CONFIG_BYTES = (
    "Host *\n"
    "    GlobalKnownHostsFile /dev/null\n"
    "    StrictHostKeyChecking yes\n"
    "    UpdateHostKeys no\n"
    "    VerifyHostKeyDNS no\n"
    "    CheckHostIP no\n"
    "    KnownHostsCommand none\n"
    "    BatchMode yes\n"
    "    ConnectTimeout 8\n"
    "    ForwardAgent no\n"
    "    ForwardX11 no\n"
    "    ClearAllForwardings yes\n"
    "    PermitLocalCommand no\n"
).encode("utf-8")
EXPECTED_SSH_CONFIG_SHA256 = hashlib.sha256(EXPECTED_SSH_CONFIG_BYTES).hexdigest()


class V1Error(RuntimeError):
    """Fail-closed error carrying a code from the closed catalogue."""

    def __init__(self, error_code: str, source: str = "local", exit_code: int = 3):
        if error_code not in ERROR_CATALOG:
            raise ValueError("unknown error_code")
        self.error_code = error_code
        self.source = source
        self.exit_code = exit_code
        super().__init__(error_code)


class UsageError(RuntimeError):
    """A caller mistake (exit 2); the message is static text chosen here."""


# ---------------------------------------------------------------------------
# 1. Time, tokens, and the one wire validator
# ---------------------------------------------------------------------------

def utc_now_iso(ts: float | None = None) -> str:
    t = time.time() if ts is None else ts
    return dt.datetime.fromtimestamp(t, tz=dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso_utc(value) -> float:
    if type(value) is not str or len(value) > 32 or not RE_ISO_UTC.fullmatch(value):
        raise ValueError("invalid ISO-8601 UTC timestamp")
    fmt = "%Y-%m-%dT%H:%M:%S.%fZ" if "." in value else "%Y-%m-%dT%H:%M:%SZ"
    return dt.datetime.strptime(value, fmt).replace(tzinfo=dt.timezone.utc).timestamp()


def _command_tokens() -> frozenset:
    """Closed enum of verb path tokens: every word of a declared command."""
    from ygg_command_tree import TREE
    return frozenset(tok for path in TREE for tok in path)


def sanitize_source(name) -> str:
    s = RE_DNS_LABEL_SAFE.sub("-", str(name or "local").lower())[:64]
    if not s or not s[0].isalnum():
        s = ("h-" + s)[:64]
    return s


def _bad(msg: str):
    raise ValueError(msg)


def _need(cond, msg: str):
    if not cond:
        raise ValueError(msg)


# Counts are exact; this bound only rejects a corrupt or hostile document.
MAX_COUNT = 10**9


def _is_int(v, lo: int, hi: int) -> bool:
    return type(v) is int and lo <= v <= hi


def _is_re(v, pattern, max_len: int) -> bool:
    return type(v) is str and len(v) <= max_len and pattern.fullmatch(v) is not None


def validate_iso(v, what: str) -> None:
    try:
        parse_iso_utc(v)
    except (ValueError, TypeError, OverflowError):
        _bad("invalid " + what)


def validate_sessions_summary(s) -> None:
    if type(s) is str and s == "unknown":  # nobody counted; never written as zeros
        return
    _need(type(s) is dict and set(s) == set(SESSION_STATES), "invalid sessions_summary keys")
    for k in SESSION_STATES:
        _need(_is_int(s[k], 0, MAX_COUNT), "invalid sessions_summary count")


def validate_leases(v) -> None:
    _need(v == "unknown" and type(v) is str or _is_int(v, 0, MAX_COUNT), "invalid leases_active")


def validate_error_item(err) -> None:
    _need(type(err) is dict and set(err) == {"source", "error_code", "remediation"}, "invalid error keys")
    _need(_is_re(err["source"], RE_ALIAS, 64), "invalid error source")
    code = err["error_code"]
    _need(type(code) is str and code in ERROR_CATALOG, "invalid error_code")
    _need(err["remediation"] == ERROR_CATALOG[code], "remediation is not the catalogued text")


def validate_coverage_item(cov) -> None:
    _need(type(cov) is dict and set(cov) == {"source", "quality", "reason", "as_of", "ttl_seconds"},
          "invalid coverage keys")
    _need(_is_re(cov["source"], RE_ALIAS, 64), "invalid coverage source")
    _need(type(cov["quality"]) is str and cov["quality"] in COVERAGE_QUALITIES, "invalid coverage quality")
    _need(type(cov["reason"]) is str and cov["reason"] in COVERAGE_REASONS, "invalid coverage reason")
    validate_iso(cov["as_of"], "coverage as_of")
    _need(_is_int(cov["ttl_seconds"], 0, 86400), "invalid coverage ttl_seconds")


def validate_check_item(c) -> None:
    _need(type(c) is dict and set(c) == {"check", "status", "error_code", "remediation"}, "invalid check keys")
    _need(type(c["check"]) is str and c["check"] in CHECKS_ENUM, "invalid check name")
    _need(type(c["status"]) is str and c["status"] in ("pass", "fail", "skip"), "invalid check status")
    ec, rem = c["error_code"], c["remediation"]
    if ec is None:
        _need(rem is None, "remediation without error_code")
    else:
        _need(type(ec) is str and ec in ERROR_CATALOG and rem == ERROR_CATALOG[ec], "invalid check error")


def validate_host_row(h) -> None:
    _need(type(h) is dict and set(h) == HOST_ROW_KEYS, "invalid host keys")
    _need(_is_re(h["name"], RE_ALIAS, 64), "invalid host name")
    _need(_is_re(h["host_id"], RE_ID, 64), "invalid host_id")
    _need(_is_re(h["root_id"], RE_ID, 64), "invalid root_id")
    _need(_is_re(h["ssh_login"], RE_LOGIN, 32), "invalid ssh_login")
    _need(type(h["reachability"]) is str and h["reachability"] in REACHABILITY, "invalid reachability")
    validate_iso(h["as_of"], "host as_of")
    _need(_is_int(h["ttl_seconds"], 0, 86400), "invalid host ttl_seconds")
    _need(_is_int(h["effective_ttl_seconds"], 0, 86400), "invalid effective_ttl_seconds")
    _need(_is_re(h["sample_nonce"], RE_ID, 64), "invalid sample_nonce")
    _need(_is_int(h["latency_ms"], 0, 60000), "invalid latency_ms")
    _need(_is_re(h["ygg_version"], RE_SEMVER, 32), "invalid ygg_version")
    svc = h["services"]
    _need(type(svc) is dict and set(svc) == {"daemon", "dispatch"}, "invalid services keys")
    for name, allowed in (("daemon", SERVICE_STATES), ("dispatch", DISPATCH_STATES)):
        _need(type(svc[name]) is str and svc[name] in allowed, "invalid service state")
    validate_sessions_summary(h["sessions_summary"])
    validate_leases(h["leases_active"])
    ec = h["error_code"]
    _need(ec is None or (type(ec) is str and ec in ERROR_CATALOG), "invalid host error_code")


def validate_totals(t) -> None:
    _need(type(t) is dict and set(t) == TOTALS_KEYS, "invalid totals keys")
    _need(_is_int(t["live_hosts"], 0, 256) and _is_int(t["non_live_hosts"], 0, 256), "invalid host counts")
    _need(t["scope"] == "live_only", "totals.scope must be live_only")
    validate_sessions_summary(t["sessions_summary"])
    validate_leases(t["leases_active"])


def validate_auth_row(row) -> None:
    _need(type(row) is dict and set(row) == AUTH_ROW_KEYS, "invalid account keys")
    _need(_is_re(row["host"], RE_ALIAS, 64), "invalid account host")
    _need(row["harness"] in AUTH_HARNESSES, "invalid harness")
    _need(row["account"] is None or _is_re(row["account"], RE_ACCOUNT, 64), "invalid account label")
    _need(row["plan"] is None or _is_re(row["plan"], RE_ACCOUNT, 32), "invalid plan")
    _need(row["auth_health"] in AUTH_HEALTH, "invalid auth_health")
    _need(row["health_reason"] in AUTH_HEALTH_REASONS, "invalid health_reason")
    validate_iso(row["as_of"], "account as_of")
    quota = row["quota"]
    _need(type(quota) is dict and set(quota) == {"state", "reason", "as_of", "windows"}, "invalid quota keys")
    _need(quota["state"] in QUOTA_STATES and quota["reason"] in QUOTA_REASONS, "invalid quota state")
    if quota["as_of"] is not None:
        validate_iso(quota["as_of"], "quota as_of")
    _need(type(quota["windows"]) is list and len(quota["windows"]) <= 4, "invalid quota windows")
    for w in quota["windows"]:
        _need(type(w) is dict and set(w) == {"window", "used_pct", "resets_at"}, "invalid window keys")
        _need(w["window"] in QUOTA_WINDOWS and _is_int(w["used_pct"], 0, 100), "invalid window")
        if w["resets_at"] is not None:
            validate_iso(w["resets_at"], "window resets_at")


def validate_data(verb: str | None, data) -> None:
    _need(type(data) is dict, "data must be an object")
    if verb is None:
        _need(not data, "unexpected data fields")
        return
    if verb == "whoami":
        _need(not data or set(data) == WHOAMI_DATA_KEYS, "invalid whoami data keys")
        if data:
            _need(_is_re(data["host_id"], RE_ID, 64) and _is_re(data["root_id"], RE_ID, 64), "invalid identifiers")
            _need(_is_re(data["ssh_login"], RE_LOGIN, 32), "invalid ssh_login")
        return
    if verb == "join":
        _need(set(data) <= JOIN_DATA_KEYS, "disallowed join data fields")
        for key in ("alias",):
            _need(key not in data or _is_re(data[key], RE_ALIAS, 64), "invalid alias")
        for key in ("host_id", "root_id", "tx_id"):
            _need(key not in data or _is_re(data[key], RE_ID, 64), "invalid " + key)
        _need("ssh_login" not in data or _is_re(data["ssh_login"], RE_LOGIN, 32), "invalid ssh_login")
        _need("transport" not in data or data["transport"] in TRANSPORTS, "invalid transport")
        _need("admitted_dispatch" not in data or type(data["admitted_dispatch"]) is bool, "invalid admitted_dispatch")
        if "checks" in data:
            checks = data["checks"]
            _need(type(checks) is list and len(checks) <= 32, "invalid checks")
            for c in checks:
                validate_check_item(c)
        return
    if verb == "status":
        if not data:
            return
        _need(set(data) == STATUS_DATA_KEYS, "invalid status data keys")
        _need(_is_re(data["snapshot_id"], RE_ID, 64), "invalid snapshot_id")
        _need(_is_re(data["config_hash"], RE_HEX64, 64), "invalid config_hash")
        validate_totals(data["totals"])
        _need(type(data["hosts"]) is list and len(data["hosts"]) <= 256, "invalid hosts list")
        for h in data["hosts"]:
            validate_host_row(h)
        return
    if verb == "auth_status":
        if not data:
            return
        _need(set(data) == {"accounts"}, "invalid auth data keys")
        _need(type(data["accounts"]) is list and len(data["accounts"]) <= 512, "invalid accounts list")
        for row in data["accounts"]:
            validate_auth_row(row)
        return
    if verb == "agent":
        import ygg_agent
        ygg_agent.validate_data(data)
        return
    _bad("unknown verb")


def validate_envelope(env, verb: str | None) -> None:
    """The one validator: our output, a peer reply and a stored snapshot all pass here."""
    _need(type(env) is dict and set(env) == {"schema_version", "ok", "command", "as_of", "coverage", "data", "errors"},
          "invalid envelope keys")
    _need(type(env["schema_version"]) is int and env["schema_version"] == 1, "invalid schema_version")
    _need(type(env["ok"]) is bool, "invalid ok")
    cmd = env["command"]
    _need(type(cmd) is list and len(cmd) <= 8, "invalid command")
    tokens = _command_tokens()
    for tok in cmd:
        _need(type(tok) is str and tok in tokens, "command token outside the catalogue")
    validate_iso(env["as_of"], "envelope as_of")
    cov = env["coverage"]
    _need(type(cov) is list and len(cov) <= 256, "invalid coverage list")
    for item in cov:
        validate_coverage_item(item)
    errs = env["errors"]
    _need(type(errs) is list and len(errs) <= 256, "invalid errors list")
    for item in errs:
        validate_error_item(item)
    validate_data(verb, env["data"])


def make_envelope(command, ok: bool, data: dict, coverage: list, errors: list,
                  verb: str | None, as_of: str | None = None) -> dict:
    env = {
        "schema_version": 1, "ok": ok, "command": list(command),
        "as_of": as_of or utc_now_iso(), "coverage": coverage, "data": data, "errors": errors,
    }
    validate_envelope(env, verb)
    return env


def make_error_record(source, error_code: str) -> dict:
    return {"source": sanitize_source(source), "error_code": error_code,
            "remediation": ERROR_CATALOG[error_code]}


def make_coverage(source, quality: str, reason: str, as_of: str | None = None, ttl: int = 0) -> dict:
    return {"source": sanitize_source(source), "quality": quality, "reason": reason,
            "as_of": as_of or utc_now_iso(), "ttl_seconds": ttl}


def _reason_for(code: str) -> str:
    return code if code in COVERAGE_REASONS else "unknown"


def _no_dup_keys(pairs):
    out = {}
    for k, v in pairs:
        if k in out:
            raise ValueError("duplicate key")
        out[k] = v
    return out


def _reject_constant(_name):
    raise ValueError("non-finite number")


def parse_peer_json(raw: bytes):
    """Strict parse of untrusted bytes: bounded, UTF-8, no duplicate keys, no NaN."""
    if len(raw) > MAX_PEER_REPLY_BYTES:
        raise ValueError("reply too large")
    try:
        return json.loads(raw.decode("utf-8"), object_pairs_hook=_no_dup_keys,
                          parse_constant=_reject_constant)
    except (UnicodeDecodeError, RecursionError) as exc:
        raise ValueError("unparseable reply") from exc


def emit(env: dict, verb: str | None) -> None:
    validate_envelope(env, verb)
    sys.stdout.write(json.dumps(env, indent=2) + "\n")
    sys.stdout.flush()


def fail_envelope(command, source, error_code: str | None, data: dict | None = None,
                  verb: str | None = None, coverage_quality: str = "unknown") -> dict:
    errors = [make_error_record(source, error_code)] if error_code else []
    reason = _reason_for(error_code) if error_code else "unknown"
    return make_envelope(command, False, data or {},
                         [make_coverage(source, coverage_quality, reason)] if source else [],
                         errors, verb if data else None)


def usage_envelope(command) -> dict:
    """A parse failure still answers --json with one valid object (no errors:
    a usage mistake is not a catalogued fault)."""
    tokens = _command_tokens()
    return make_envelope([t for t in command if t in tokens][:8], False, {}, [], [], None)


# ---------------------------------------------------------------------------
# 2. Filesystem
# ---------------------------------------------------------------------------

def resolve_ygg_root(explicit: str | None = None) -> Path:
    if explicit:
        return Path(explicit).expanduser().absolute()
    env_root = os.environ.get("YGG_ROOT")
    if env_root:
        return Path(env_root).expanduser().absolute()
    xdg = os.environ.get("XDG_CONFIG_HOME")
    cfg_dir = (Path(xdg).expanduser().absolute() if xdg else Path.home() / ".config") / "ygg"
    loc_file = cfg_dir / "root-location.json"
    try:
        doc = json.loads(loc_file.read_text(encoding="utf-8"))
        p = doc.get("path")
        if isinstance(p, str) and p.startswith("/"):
            return Path(p)
    except (OSError, ValueError, AttributeError):
        pass
    return Path.home() / ".ygg"


def _fsync_dir(dir_path) -> None:
    fd = os.open(str(dir_path), os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def ensure_dir(path: Path, mode: int = 0o700) -> Path:
    """Create `path` and missing parents; each new entry is made durable in its parent."""
    path = Path(path)
    missing = []
    cur = path
    while not cur.exists():
        missing.append(cur)
        if cur.parent == cur:
            break
        cur = cur.parent
    for d in reversed(missing):
        try:
            os.mkdir(d, mode)
        except FileExistsError:
            continue
        try:
            os.chmod(d, mode)
        except OSError:
            pass
        _fsync_dir(d.parent)
    return path


def atomic_write_bytes(path: Path, data: bytes, mode: int = 0o644) -> None:
    path = Path(path)
    ensure_dir(path.parent, 0o700)
    tmp_path = path.parent / f".{path.name}.tmp.{os.getpid()}.{uuid.uuid4().hex}"
    fd = os.open(str(tmp_path), os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, mode)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp_path, mode)
        os.replace(str(tmp_path), str(path))
        _fsync_dir(path.parent)
    finally:
        try:
            os.unlink(str(tmp_path))
        except FileNotFoundError:
            pass


def atomic_write_json(path: Path, doc: dict, mode: int = 0o644) -> None:
    payload = dict(doc)
    payload.setdefault("schema_version", 1)
    atomic_write_bytes(path, (json.dumps(payload, indent=2, sort_keys=True) + "\n").encode("utf-8"), mode=mode)


def read_bytes_or_none(path: Path) -> bytes | None:
    """ENOENT is absence (None); every other failure propagates, so callers fail closed."""
    try:
        with open(path, "rb") as fh:
            return fh.read()
    except FileNotFoundError:
        return None


def read_root_json(ygg_root: Path) -> dict | None:
    try:
        raw = read_bytes_or_none(Path(ygg_root) / "root.json")
        doc = json.loads(raw.decode("utf-8")) if raw is not None else None
    except (OSError, ValueError):
        return None
    if type(doc) is not dict or doc.get("schema_version", doc.get("schema")) != 1:
        return None
    if not _is_re(doc.get("host_id"), RE_ID, 64) or not _is_re(doc.get("root_id"), RE_ID, 64):
        return None
    return doc


def local_login() -> str:
    return pwd.getpwuid(os.getuid()).pw_name


def contract_hash() -> str:
    from ygg_command_tree import CONTRACT_HASH
    return CONTRACT_HASH


def local_arch() -> str:
    m = platform.machine().lower()
    return {"amd64": "x86_64", "arm64": "aarch64"}.get(m, m)


def empty_sessions_summary() -> dict:
    return {k: 0 for k in SESSION_STATES}


# ---------------------------------------------------------------------------
# 3. Fleet registry: .fleet.lock, journal.json, the locked reader
# ---------------------------------------------------------------------------

def fleet_paths(ygg_root: Path) -> dict:
    fleet_dir = Path(ygg_root) / "config" / "fleet"
    swarm_dir = Path(ygg_root) / "kernel" / "swarm"
    return {
        "fleet_dir": fleet_dir,
        "swarm_dir": swarm_dir,
        "hosts": fleet_dir / "hosts.json",
        "peers": swarm_dir / "peers.json",
        "journal": fleet_dir / "journal.json",
        "lock": fleet_dir / ".fleet.lock",
        "ssh_config": fleet_dir / "ssh_config",
        "ssh_config_sha": fleet_dir / "ssh_config.sha256",
        "known_hosts": fleet_dir / "known_hosts",
    }


def default_self_name() -> str:
    short = socket.gethostname().split(".")[0].lower()
    return short if RE_ALIAS.fullmatch(short) else "local-host"


def self_name(hosts_doc: dict) -> str:
    name = (hosts_doc.get("self") or {}).get("name") if type(hosts_doc.get("self")) is dict else None
    return name if _is_re(name, RE_ALIAS, 64) else default_self_name()


def _default_hosts_doc(ygg_root: Path) -> dict:
    root_doc = read_root_json(ygg_root) or {}
    return {
        "schema_version": 1, "last_tx_id": "",
        "self": {"name": default_self_name(), "host_id": root_doc.get("host_id", ""),
                 "root_id": root_doc.get("root_id", ""), "contract_hash": contract_hash()},
        "hosts": {},
    }


def _default_peers_doc() -> dict:
    return {"schema_version": 1, "last_tx_id": "", "peers": {}}


def _load_doc(raw: bytes | None, default) -> dict:
    if raw is None:
        return default
    doc = json.loads(raw.decode("utf-8"))
    if type(doc) is not dict:
        raise ValueError("registry document is not an object")
    return doc


def _recover_journal_locked(paths: dict) -> None:
    """Crash recovery (spec 1.2 step 8) under LOCK_EX.

    Absence of a file (ENOENT) is a fact; any other read or parse failure is
    not, so it fails closed and the journal is kept for the next attempt."""
    try:
        raw = read_bytes_or_none(paths["journal"])
        if raw is None:
            return
        journal = json.loads(raw.decode("utf-8"))
        tx_id = journal["tx_id"]
        if type(journal) is not dict or type(tx_id) is not str:
            raise ValueError("malformed journal")
        hosts_raw = read_bytes_or_none(paths["hosts"])
        hosts_tx = None
        if hosts_raw is not None:
            hosts_doc = json.loads(hosts_raw.decode("utf-8"))
            hosts_tx = hosts_doc.get("last_tx_id") if type(hosts_doc) is dict else None
            if type(hosts_doc) is not dict:
                raise ValueError("malformed hosts.json")
        committed = hosts_raw is not None and hosts_tx == tx_id
        if "pin" in journal:
            pin = journal["pin"]
            alias = journal["alias"]
            if not _is_re(alias, RE_ALIAS, 64) or type(pin) is not dict or set(pin) != {"before", "after"}:
                raise ValueError("malformed journal pin")
            encoded = pin["after"] if committed else pin["before"]
            target = paths["known_hosts"] / f"{alias}.pub"
            if encoded is None:
                target.unlink(missing_ok=True)
                _fsync_dir(target.parent)
            else:
                content = base64.b64decode(encoded, validate=True)
                parse_pinned_key(content.decode("utf-8"))
                atomic_write_bytes(target, content, mode=0o644)
        if committed:
            peers_next = journal["peers_next"]
            if type(peers_next) is not dict:
                raise ValueError("malformed journal peers")
            atomic_write_json(paths["peers"], peers_next, mode=0o644)
        try:
            os.unlink(str(paths["journal"]))
        except FileNotFoundError:
            pass
        _fsync_dir(paths["fleet_dir"])
    except (OSError, ValueError, KeyError, TypeError, UnicodeDecodeError) as exc:
        raise V1Error("fleet_journal_pending") from exc


def _open_lock(paths: dict, create: bool) -> int | None:
    flags = (os.O_RDWR | os.O_CREAT) if create else os.O_RDONLY
    try:
        if create:
            ensure_dir(paths["fleet_dir"], 0o700)
        return os.open(str(paths["lock"]), flags | os.O_NOFOLLOW, 0o600)
    except FileNotFoundError:
        return None


def read_fleet_views(ygg_root: Path, non_blocking: bool = False, read_only: bool = False,
                     fault_hook=None) -> tuple[dict, dict, str]:
    """Single locked reader (spec 1.2). Returns (hosts_doc, peers_doc, config_hash).

    `read_only` never creates the lock file and never recovers a journal: a
    pending journal is refused (`fleet_journal_pending`) instead."""
    paths = fleet_paths(ygg_root)
    lock_fd = _open_lock(paths, create=not read_only)
    try:
        retries = 0
        while True:
            if lock_fd is not None:
                fcntl.flock(lock_fd, fcntl.LOCK_SH)
            try:
                if not paths["journal"].exists():
                    hosts_raw = read_bytes_or_none(paths["hosts"])
                    peers_raw = read_bytes_or_none(paths["peers"])
                    try:
                        hosts_doc = _load_doc(hosts_raw, _default_hosts_doc(ygg_root))
                        peers_doc = _load_doc(peers_raw, _default_peers_doc())
                    except (ValueError, UnicodeDecodeError) as exc:
                        raise V1Error("fleet_journal_pending") from exc
                    return hosts_doc, peers_doc, hashlib.sha256(hosts_raw or b"").hexdigest()
            finally:
                if lock_fd is not None:
                    fcntl.flock(lock_fd, fcntl.LOCK_UN)
            if non_blocking or read_only:
                raise V1Error("fleet_journal_pending")
            if retries >= MAX_READER_RECOVERY_RETRIES:
                raise V1Error("fleet_view_busy")
            fcntl.flock(lock_fd, fcntl.LOCK_EX)
            try:
                _recover_journal_locked(paths)
            finally:
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
            if fault_hook is not None:
                fault_hook("after_recovery_lock_ex_release")
            retries += 1
    finally:
        if lock_fd is not None:
            os.close(lock_fd)


def commit_fleet_views(ygg_root: Path, op: str, alias: str, transform_fn, fault_hook=None, pin_next=None) -> str:
    """Serialized two-view commit (spec 1.2) under LOCK_EX. `transform_fn` runs
    UNDER the lock against the freshly read documents, so every drift check it
    performs sees the state it is about to replace. Returns the tx_id."""
    paths = fleet_paths(ygg_root)
    ensure_dir(paths["fleet_dir"], 0o700)
    ensure_dir(paths["swarm_dir"], 0o700)
    lock_fd = _open_lock(paths, create=True)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        try:
            _recover_journal_locked(paths)
            try:
                hosts_cur = _load_doc(read_bytes_or_none(paths["hosts"]), _default_hosts_doc(ygg_root))
                peers_cur = _load_doc(read_bytes_or_none(paths["peers"]), _default_peers_doc())
            except (ValueError, UnicodeDecodeError) as exc:
                raise V1Error("fleet_journal_pending") from exc
            tx_id = "tx-" + uuid.uuid4().hex
            hosts_next, peers_next = transform_fn(hosts_cur, peers_cur, tx_id)
            hosts_next["schema_version"] = 1
            hosts_next["last_tx_id"] = tx_id
            peers_next["schema_version"] = 1
            peers_next["last_tx_id"] = tx_id
            journal_doc = {
                "schema_version": 1, "tx_id": tx_id, "op": op, "alias": alias,
                "hosts_next": hosts_next, "peers_next": peers_next,
                "state": "prepared", "created_at": utc_now_iso(),
            }
            if pin_next is not None:
                if not _is_re(alias, RE_ALIAS, 64):
                    raise ValueError("invalid pin alias")
                parse_pinned_key(pin_next.decode("utf-8"))
                pin_path = paths["known_hosts"] / f"{alias}.pub"
                pin_before = read_bytes_or_none(pin_path)
                journal_doc["pin"] = {
                    "before": base64.b64encode(pin_before).decode("ascii") if pin_before is not None else None,
                    "after": base64.b64encode(pin_next).decode("ascii"),
                }
            atomic_write_json(paths["journal"], journal_doc, mode=0o600)
            if fault_hook is not None:
                fault_hook("after_journal_write")
            if pin_next is not None:
                atomic_write_bytes(pin_path, pin_next, mode=0o644)
                if fault_hook is not None:
                    fault_hook("after_pin_write")
            atomic_write_json(paths["hosts"], hosts_next, mode=0o644)
            if fault_hook is not None:
                fault_hook("after_hosts_rename")
            atomic_write_json(paths["peers"], peers_next, mode=0o644)
            if fault_hook is not None:
                fault_hook("after_peers_rename")
            try:
                os.unlink(str(paths["journal"]))
            except FileNotFoundError:
                pass
            _fsync_dir(paths["fleet_dir"])
            return tx_id
        finally:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
    finally:
        os.close(lock_fd)


# ---------------------------------------------------------------------------
# 3b. Managed dispatch on this host, for `status`
# ---------------------------------------------------------------------------

# What installing managed dispatch leaves in the user's home
# (docs/spec-composer-managed-callsite.md). The unit names are the operator's
# choice, so a unit is recognised by the bootstrap its ExecStart runs.
DISPATCH_BOOTSTRAP = "composer-managed-tick.py"
DISPATCH_FILES = (
    ".yggterm/config/swarm/composer-managed.json",
    ".yggterm/swarm/composer/managed/bin/" + DISPATCH_BOOTSTRAP,
)
DISPATCH_STATE_DIR = ".yggterm/swarm/composer"
DISPATCH_MARKER = "managed-review-enrolled.json"
SYSTEMCTL_TIMEOUT_SECONDS = 3
SYSTEMD_RUNNING = ("active", "reloading", "refreshing")
# A name `systemctl show` accepts: a template (`x@.service`) fails the whole call.
RE_UNIT_NAME = re.compile(r"[\w:.\\-]+(?:@[\w:.\\-]+)?\.(?:service|timer)")


def systemctl_show(properties: tuple, units: list) -> list | None:
    """The effective values the user manager holds (drop-ins applied): one dict
    per unit, a repeated property joined. None when it could not be asked."""
    env = dict(os.environ)
    env.setdefault("XDG_RUNTIME_DIR", "/run/user/%d" % os.getuid())  # absent in some ssh sessions
    argv = ["systemctl", "--user", "show", *("--property=" + p for p in properties), "--", *units]
    try:
        proc = subprocess.run(argv, env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                              timeout=SYSTEMCTL_TIMEOUT_SECONDS)
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:  # whatever it printed on the way out is not an answer
        return None
    blocks = []
    for chunk in proc.stdout.split("\n\n"):
        block: dict = {}
        for key, sep, value in (line.partition("=") for line in chunk.splitlines()):
            if sep:
                block[key] = block[key] + " " + value if key in block else value
        if block:
            blocks.append(block)
    return blocks


def _present(path: Path) -> bool:
    """False only on proof of absence; any other stat failure propagates."""
    try:
        path.lstat()
    except (FileNotFoundError, NotADirectoryError):
        return False
    return True


def _user_unit_names() -> list:
    """Unit files in the user's own directory, so one the manager has not
    loaded is asked about too. Only the names are used."""
    xdg = os.environ.get("XDG_CONFIG_HOME")
    unit_dir = (Path(xdg) if xdg else Path.home() / ".config") / "systemd" / "user"
    try:
        names = sorted(os.listdir(unit_dir))
    except FileNotFoundError:
        return []
    return [n for n in names if RE_UNIT_NAME.fullmatch(n)]


def dispatch_state() -> str:
    """Managed dispatch here: `off` (nothing installed), `installed` (present,
    no timer of it active), `live` (an active timer triggers a service that runs
    the bootstrap) or `unknown` (something is there and cannot be read or asked
    about). Read-only; never raises."""
    try:
        state_dir = Path(os.environ.get("COMPOSER_STATE") or Path.home() / DISPATCH_STATE_DIR)
        files = any(_present(Path.home() / rel) for rel in DISPATCH_FILES) or _present(state_dir / DISPATCH_MARKER)
        names = _user_unit_names()
        timers = systemctl_show(("Id", "ActiveState", "Triggers"),
                                ["*.timer", *(n for n in names if n.endswith(".timer"))])
        services = None
        if timers is not None:
            wanted = {n for n in names if n.endswith(".service")}
            wanted.update(u for t in timers for u in t.get("Triggers", "").split() if u.endswith(".service"))
            services = systemctl_show(("Id", "ExecStart"), sorted(wanted)) if wanted else []
        if services is None:
            return "unknown"  # cannot ask systemd: an install in custom paths would read as off
        managed = {u.get("Id") for u in services if DISPATCH_BOOTSTRAP in u.get("ExecStart", "")}
        if any(t.get("ActiveState") in SYSTEMD_RUNNING and managed & set(t.get("Triggers", "").split())
               for t in timers):
            return "live"
        return "installed" if files or managed else "off"
    except Exception:  # noqa: BLE001 - a status read never fails the verb
        return "unknown"


# ---------------------------------------------------------------------------
# 4. SSH trust pinning and the single remote-execution path
# ---------------------------------------------------------------------------

def ensure_ssh_config(ygg_root: Path) -> Path:
    paths = fleet_paths(ygg_root)
    ensure_dir(paths["fleet_dir"], 0o700)
    atomic_write_bytes(paths["ssh_config"], EXPECTED_SSH_CONFIG_BYTES, mode=0o644)
    atomic_write_bytes(paths["ssh_config_sha"], (EXPECTED_SSH_CONFIG_SHA256 + "\n").encode("utf-8"), mode=0o644)
    return paths["ssh_config"]


def ssh_config_ok(ygg_root: Path) -> bool:
    try:
        raw = read_bytes_or_none(fleet_paths(ygg_root)["ssh_config"])
    except OSError:
        return False
    return raw is not None and hashlib.sha256(raw).hexdigest() == EXPECTED_SSH_CONFIG_SHA256


def verify_ssh_config(ygg_root: Path) -> Path:
    """A missing or altered generated config is refused; it is never replaced
    by /dev/null or by the user's own SSH config."""
    if not ssh_config_ok(ygg_root):
        raise V1Error("ssh_config_tampered")
    return fleet_paths(ygg_root)["ssh_config"]


def sanitized_ssh_env() -> dict:
    env = {}
    for k, v in os.environ.items():
        ku = k.upper()
        if any(sub in ku for sub in SECRET_ENV_SUBSTRINGS) or any(ku.startswith(p) for p in SECRET_ENV_PREFIXES):
            continue
        env[k] = v
    env["LC_ALL"] = "C"
    return env


PLAIN_KEY_ALGORITHMS = frozenset({
    "ssh-ed25519", "ecdsa-sha2-nistp256", "ecdsa-sha2-nistp384", "ecdsa-sha2-nistp521",
    "ssh-rsa", "sk-ssh-ed25519@openssh.com", "sk-ecdsa-sha2-nistp256@openssh.com",
})


def parse_pinned_key(text: str) -> dict:
    """A pin file holds exactly one plain host key: no CA marker, no
    certificate, no wildcard pattern, no second entry."""
    entries = [ln.strip() for ln in text.splitlines() if ln.strip() and not ln.strip().startswith("#")]
    if len(entries) != 1:
        raise V1Error("ssh_host_key_untrusted")
    parts = entries[0].split()
    if len(parts) != 3 or parts[0].startswith("@") or any(c in parts[0] for c in ",*?!|[]"):
        raise V1Error("ssh_host_key_untrusted")
    host, algo, b64 = parts
    if algo not in PLAIN_KEY_ALGORITHMS:
        raise V1Error("ssh_host_key_untrusted")
    try:
        blob = base64.b64decode(b64.encode("ascii"), validate=True)
    except (binascii.Error, UnicodeEncodeError) as exc:
        raise V1Error("ssh_host_key_untrusted") from exc
    if len(blob) < 8:
        raise V1Error("ssh_host_key_untrusted")
    tlen = int.from_bytes(blob[:4], "big")
    if blob[4:4 + tlen].decode("ascii", "replace") != algo:
        raise V1Error("ssh_host_key_untrusted")
    fingerprint = "SHA256:" + base64.b64encode(hashlib.sha256(blob).digest()).decode("ascii").rstrip("=")
    return {"host": host, "algorithm": algo, "key": b64, "fingerprint": fingerprint}


def read_pin_file(ygg_root: Path, alias: str) -> dict:
    try:
        raw = read_bytes_or_none(fleet_paths(ygg_root)["known_hosts"] / f"{alias}.pub")
        if raw is None:
            raise V1Error("ssh_host_key_untrusted", source=alias)
        return parse_pinned_key(raw.decode("utf-8"))
    except (OSError, UnicodeDecodeError) as exc:
        raise V1Error("ssh_host_key_untrusted", source=alias) from exc


def write_pin_file(ygg_root: Path, alias: str, host_part: str, pin: dict) -> None:
    """Canonical single-entry pin, written atomically only when it differs."""
    target = fleet_paths(ygg_root)["known_hosts"] / f"{alias}.pub"
    line = f"{host_part} {pin['algorithm']} {pin['key']}\n".encode("utf-8")
    if read_bytes_or_none(target) != line:
        atomic_write_bytes(target, line, mode=0o644)


def host_key_algorithms_for(algorithm: str) -> str:
    return "rsa-sha2-512,rsa-sha2-256" if algorithm == "ssh-rsa" else algorithm


def split_target(ssh_target: str) -> tuple[str, str]:
    login, sep, host = ssh_target.partition("@")
    if not sep or not RE_LOGIN.fullmatch(login) or not RE_HOSTPART.fullmatch(host):
        raise ValueError("invalid ssh target")
    return login, host


class Enrollment:
    """A verified registry entry plus its pin: the only thing SSH is built from."""

    def __init__(self, root: Path, alias: str, entry: dict):
        self.root, self.alias, self.entry = Path(root), alias, entry
        try:
            _need(_is_re(alias, RE_ALIAS, 64), "alias")
            self.login, self.host = split_target(entry["ssh_target"])
            _need(self.login == entry["ssh_login"], "login")
            _need(_is_re(entry["host_id"], RE_ID, 64) and _is_re(entry["root_id"], RE_ID, 64), "ids")
            _need(entry["transport"] in TRANSPORTS, "transport")
        except (ValueError, KeyError, TypeError) as exc:
            raise V1Error("identity_drift", source=alias) from exc
        self.transport = entry["transport"]
        self.pin = read_pin_file(self.root, alias)
        if entry.get("host_key_fingerprint") != self.pin["fingerprint"] \
                or entry.get("host_key_algorithm") != self.pin["algorithm"]:
            raise V1Error("ssh_host_key_untrusted", source=alias)


def run_bounded(argv: list, stdin_bytes: bytes | None, timeout: float, cap: int = MAX_PEER_REPLY_BYTES):
    """Run `argv`; never read more than `cap` bytes of output. -> (rc, stdout, stderr)."""
    proc = subprocess.Popen(
        argv, env=sanitized_ssh_env(), stdin=subprocess.PIPE if stdin_bytes is not None else subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    out, err, overflow = bytearray(), bytearray(), threading.Event()

    def pump(stream, sink):
        while True:
            chunk = stream.read(65536)
            if not chunk:
                return
            if len(sink) < cap + 1:
                sink.extend(chunk[:cap + 1 - len(sink)])
            if len(sink) > cap:
                overflow.set()
                proc.kill()
                return

    threads = [threading.Thread(target=pump, args=(proc.stdout, out), daemon=True),
               threading.Thread(target=pump, args=(proc.stderr, err), daemon=True)]
    for t in threads:
        t.start()
    if stdin_bytes is not None:
        def feed():
            try:
                proc.stdin.write(stdin_bytes)
                proc.stdin.close()
            except (OSError, ValueError):
                pass
        threading.Thread(target=feed, daemon=True).start()
    try:
        rc = proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()
        raise
    for t in threads:
        t.join(timeout=2)
    if overflow.is_set():
        raise ValueError("reply too large")
    return rc, bytes(out), bytes(err)


def classify_ssh_failure(stderr: bytes) -> str:
    low = stderr.decode("utf-8", "replace").lower()
    if any(s in low for s in ("host key verification failed", "remote host identification has changed",
                              "no matching host key type", "offending")):
        return "ssh_host_key_untrusted"
    if "permission denied" in low or "authentication" in low:
        return "ssh_auth_failed"
    return "host_unreachable"


def build_pinned_ssh_argv(ssh_config_path, login: str, known_hosts_path, key_algorithm: str,
                          host: str, command: str) -> list:
    if host.startswith("-") or not RE_HOSTPART.fullmatch(host):
        raise ValueError("invalid ssh host")
    return [
        "ssh",
        "-F", str(ssh_config_path),
        "-l", login,
        "-o", "GlobalKnownHostsFile=/dev/null",
        "-o", f"UserKnownHostsFile={known_hosts_path}",
        "-o", f"HostKeyAlgorithms={host_key_algorithms_for(key_algorithm)}",
        "-o", "StrictHostKeyChecking=yes",
        "-o", "UpdateHostKeys=no",
        "-o", "VerifyHostKeyDNS=no",
        "-o", "CheckHostIP=no",
        "-o", "KnownHostsCommand=none",
        "-o", "BatchMode=yes",
        "-o", f"ConnectTimeout={SSH_TIMEOUT_SECONDS}",
        "-o", "ForwardAgent=no",
        "-o", "ForwardX11=no",
        "-o", "ClearAllForwardings=yes",
        "-o", "PermitLocalCommand=no",
        "--", host, command,
    ]


# The whole remote surface. Each entry is one fixed argv; the only variable
# parts are values this module validated against a closed pattern. A shell on
# the peer receives exactly `shlex.join(argv)` and nothing a peer or a user
# typed can change its shape.
REMOTE_HOP_ENV = ["env", "YGG_REMOTE_HOP=1"]
PYTHON_PROBE = ["python3", "-c", "import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)"]


# Run by the peer's python3 under the PATH every remote `ygg` call gets. The
# version probe cannot settle this: an older installer updates the activation
# record, and the copy it leaves on PATH reports that record as its own.
PEER_ENTRY_PROBE = """
import json, os, shutil, sys
root = os.environ.get("YGG_ROOT")
if not root:
    config = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
    try:
        root = json.load(open(os.path.join(config, "ygg", "root-location.json")))["path"]
    except (OSError, ValueError, KeyError, TypeError):
        root = os.path.expanduser("~/.ygg")
found = shutil.which("ygg")
sys.exit(0 if found and os.path.realpath(found) == os.path.realpath(os.path.join(root, "bin", "ygg")) else 1)
"""


def remote_argv(kind: str, nonce: str | None = None, trust_sha: str | None = None,
                contract_sha: str | None = None, harness: str = "all", refresh: bool = False,
                match: str | None = None, ref: str | None = None, host_id: str | None = None,
                after: str = "start") -> list:
    if kind == "python_probe":
        return list(PYTHON_PROBE)
    if kind == "entry_point":
        return ["python3", "-c", PEER_ENTRY_PROBE]
    if kind == "whoami":
        return [*REMOTE_HOP_ENV, "ygg", "whoami", "--json"]
    if kind == "version":
        return [*REMOTE_HOP_ENV, "ygg", "version", "--json"]
    if kind == "status_local":
        if not _is_re(nonce, RE_ID, 64):
            raise ValueError("invalid nonce")
        return [*REMOTE_HOP_ENV, "ygg", "status", "--local", "--nonce", nonce, "--json"]
    if kind == "auth_status_local":
        if harness not in (*AUTH_HARNESSES, "all"):
            raise ValueError("invalid harness")
        return [*REMOTE_HOP_ENV, "ygg", "auth", "status", "--local", "--harness", harness,
                *(["--refresh"] if refresh else []), "--json"]
    if kind == "release_install":
        argv = [*REMOTE_HOP_ENV, "ygg", "release", "install", "--stdin"]
        if contract_sha is not None:
            if not _is_re(contract_sha, RE_HEX64, 64):
                raise ValueError("invalid contract hash")
            argv += ["--contract-sha256", contract_sha]
        if trust_sha is not None:
            if not _is_re(trust_sha, RE_HEX64, 64):
                raise ValueError("invalid trust key hash")
            argv += ["--trust-key-sha256", trust_sha]
        return argv + ["--json"]
    if kind == "agent_ls":
        import ygg_agent
        if harness not in ("all",) + ygg_agent.HARNESSES:
            raise ValueError("invalid harness")
        argv = [*REMOTE_HOP_ENV, "ygg", "agent", "ls", "--local", "--harness", harness]
        if match is not None:
            if not (ygg_agent.RE_HANDLE.fullmatch(match) or ygg_agent.RE_PREFIX.fullmatch(match)):
                raise ValueError("invalid session match")
            argv += ["--match", match]
        if after != "start" and not (after.startswith("session:") and ygg_agent.parse_ref(after)):
            raise ValueError("invalid cursor")
        return argv + ["--after", after, "--json"]
    if kind == "agent_resume":
        import ygg_agent
        selected, session_id = ygg_agent.parse_ref(ref)
        if selected == "all" or not ref.startswith("session:") or not _is_re(host_id, RE_ID, 64):
            raise ValueError("invalid resume target")
        return [*REMOTE_HOP_ENV, "ygg", "agent", "resume", "session:%s:%s" % (selected, session_id),
                "--local", "--expect-host-id", host_id]
    raise ValueError("uncatalogued remote command")


def _ssh_argv(enrollment: Enrollment, kind: str, argv_kwargs: dict) -> list:
    cfg = verify_ssh_config(enrollment.root)
    remote = remote_argv(kind, **argv_kwargs)
    if kind != "python_probe":
        remote = ["sh", "-c", 'PATH="$PATH:$HOME/.local/bin"; export PATH; exec "$@"', "sh", *remote]
    return build_pinned_ssh_argv(
        cfg, enrollment.login, fleet_paths(enrollment.root)["known_hosts"] / f"{enrollment.alias}.pub",
        enrollment.pin["algorithm"], enrollment.host, shlex.join(remote))


def exec_interactive(enrollment: Enrollment, kind: str, **argv_kwargs):
    """Become `ssh -t` to the peer: the user's terminal is the session's."""
    argv = _ssh_argv(enrollment, kind, argv_kwargs)
    env = sanitized_ssh_env()
    del env["LC_ALL"]  # the batch calls pin C; a terminal keeps its own
    if "LC_ALL" in os.environ:
        env["LC_ALL"] = os.environ["LC_ALL"]
    os.execvpe(argv[0], [argv[0], "-t", *argv[1:]], env)


def ssh_call(enrollment: Enrollment, kind: str, *, stdin_bytes: bytes | None = None,
             timeout: float = SSH_TIMEOUT_SECONDS, **argv_kwargs) -> tuple[int, bytes]:
    """The single place ssh is spawned. -> (remote rc, remote stdout). Raises
    V1Error for transport faults; peer stderr is classified and discarded."""
    argv = _ssh_argv(enrollment, kind, argv_kwargs)
    try:
        rc, out, err = run_bounded(argv, stdin_bytes, timeout)
    except (subprocess.TimeoutExpired, OSError, ValueError) as exc:
        raise V1Error("host_unreachable", source=enrollment.alias) from exc
    if rc == 255:
        raise V1Error(classify_ssh_failure(err), source=enrollment.alias)
    return rc, out


def _peer_envelope(rc: int, out: bytes, verb: str | None, command: list, alias: str) -> dict:
    """Parse + validate a peer reply. A peer that errored with a catalogued
    code is reported by that code; anything malformed is a contract mismatch."""
    try:
        env = parse_peer_json(out)
        validate_envelope(env, verb)
        _need(env["command"] == command, "unexpected command echo")
    except ValueError as exc:
        raise V1Error("contract_hash_mismatch", source=alias) from exc
    if not env["ok"] or rc != 0:
        code = env["errors"][0]["error_code"] if env["errors"] else "contract_hash_mismatch"
        if code not in PASSTHROUGH_PEER_CODES:
            code = "contract_hash_mismatch"
        raise V1Error(code, source=alias)
    return env


def remote_whoami(enrollment: Enrollment) -> tuple[dict, float, float, float]:
    """-> (validated data, remote clock, local time before the call, local time after)."""
    t0 = time.time()
    rc, out = ssh_call(enrollment, "whoami")
    t1 = time.time()
    if rc == 127 and not out.strip():
        raise V1Error("remote_path_missing", source=enrollment.alias)
    env = _peer_envelope(rc, out, "whoami", ["whoami"], enrollment.alias)
    if set(env["data"]) != WHOAMI_DATA_KEYS:
        raise V1Error("contract_hash_mismatch", source=enrollment.alias)
    return dict(env["data"]), parse_iso_utc(env["as_of"]), t0, t1


def remote_version(enrollment: Enrollment) -> dict:
    rc, out = ssh_call(enrollment, "version")
    if rc == 127 and not out.strip():
        raise V1Error("remote_path_missing", source=enrollment.alias)
    try:
        doc = parse_peer_json(out)
        _need(rc == 0 and type(doc) is dict and set(doc) == {"schema_version", "frontend", "command_contract"}, "shape")
        _need(type(doc["schema_version"]) is int and doc["schema_version"] == 1, "schema")
        fe, cc = doc["frontend"], doc["command_contract"]
        _need(type(fe) is dict and set(fe) == {"name", "version", "os"}, "frontend")
        _need(fe["version"] is None or _is_re(fe["version"], RE_SEMVER, 32), "version")
        _need(type(cc) is dict and set(cc) == {"name", "schema_version", "sha256"}, "contract")
        _need(_is_re(cc["sha256"], RE_HEX64, 64), "contract hash")
    except (ValueError, KeyError, TypeError) as exc:
        raise V1Error("contract_hash_mismatch", source=enrollment.alias) from exc
    return {"version": fe["version"], "contract_sha256": cc["sha256"]}


def remote_python_ok(enrollment: Enrollment) -> None:
    rc, _ = ssh_call(enrollment, "python_probe")
    if rc != 0:
        raise V1Error("remote_python", source=enrollment.alias)


# ---- Tailscale ------------------------------------------------------------

def tailscale_peer(destination_host: str, source: str) -> dict:
    """Resolve the peer a destination names, from `tailscale status --json`.

    Matching is by destination (DNS name, host name or tailnet address), never
    by alias. A NodeID is required; the owning login is read so drift in
    either is detectable."""
    ts_bin = shutil.which("tailscale")
    if not ts_bin:
        raise V1Error("tailscale_policy_denied", source=source)
    try:
        res = subprocess.run([ts_bin, "status", "--json"], capture_output=True, timeout=5,
                             env=sanitized_ssh_env(), stdin=subprocess.DEVNULL)
        if res.returncode != 0:
            raise V1Error("tailscale_policy_denied", source=source)
        doc = json.loads(res.stdout.decode("utf-8"))
        peers = list((doc.get("Peer") or {}).values())
    except (subprocess.TimeoutExpired, OSError, ValueError, AttributeError, UnicodeDecodeError) as exc:
        raise V1Error("tailscale_policy_denied", source=source) from exc
    want = destination_host.lower().rstrip(".")
    matches = []
    for p in peers:
        if type(p) is not dict:
            continue
        names = {str(p.get("DNSName", "")).lower().rstrip("."), str(p.get("HostName", "")).lower()}
        names |= {str(ip).lower() for ip in (p.get("TailscaleIPs") or [])}
        if want in names:
            matches.append(p)
    if len(matches) != 1:
        raise V1Error("tailscale_policy_denied", source=source)
    p = matches[0]
    if p.get("Online") is False or p.get("Allowed") is False:
        raise V1Error("tailscale_policy_denied", source=source)
    node_id = p.get("ID") or p.get("NodeID")
    if not _is_re(node_id, RE_ID, 64):
        raise V1Error("tailscale_policy_denied", source=source)
    users = doc.get("User") or {}
    user = users.get(str(p.get("UserID"))) if type(users) is dict else None
    login = user.get("LoginName") if type(user) is dict else None
    if type(login) is not str or not login or len(login) > 128:
        raise V1Error("tailscale_policy_denied", source=source)
    # The local node's own tailnet owner: one tailnet account owns the fleet,
    # so a peer is only admitted when it belongs to the same account. A node
    # that cannot name its own owner proves nothing and is refused.
    me = doc.get("Self")
    me_user = users.get(str(me.get("UserID"))) if type(me) is dict and type(users) is dict else None
    self_login = me_user.get("LoginName") if type(me_user) is dict else None
    if type(self_login) is not str or not self_login or len(self_login) > 128:
        raise V1Error("tailscale_policy_denied", source=source)
    return {"node_id": node_id, "login": login, "self_login": self_login,
            "host_name": str(p.get("HostName", "")).lower()}


def login_domain(login: str) -> str:
    """Only the domain half of a tailnet login is ever shown to a reader."""
    domain = login.rpartition("@")[2] if "@" in login else ""
    return domain if _is_re(domain, RE_HOSTPART, 128) else "(no domain)"


def verify_tailscale_enrollment(enrollment: Enrollment) -> dict:
    peer = tailscale_peer(enrollment.host, enrollment.alias)
    if peer["node_id"] != enrollment.entry.get("tailscale_node_id") \
            or peer["login"] != enrollment.entry.get("tailscale_login"):
        raise V1Error("tailscale_identity_drift", source=enrollment.alias)
    return peer


# ---------------------------------------------------------------------------
# 5. Release installer: verify -> stage -> activate, crash safe
# ---------------------------------------------------------------------------

RELEASE_MEMBERS = ("manifest.json", "manifest.json.sig", "release.tar.gz", "release-signing.pub")
RE_ARCH = re.compile(r"^[a-z0-9_]{1,16}$")
MAX_ARCHIVE_MEMBERS = 10000
MAX_ARCHIVE_BYTES = 1 << 30


def trust_paths(ygg_root: Path) -> dict:
    trust_dir = Path(ygg_root) / "config" / "trust"
    return {
        "trust_dir": trust_dir, "lock": trust_dir / "install.lock",
        "state": trust_dir / "release-state.json", "pub": trust_dir / "release-signing.pub",
        "bin_dir": Path(ygg_root) / "bin", "bin_link": Path(ygg_root) / "bin" / "ygg",
        "staging": Path(ygg_root) / "staging",
    }


def _default_release_state() -> dict:
    return {"schema_version": 1, "min_release_seq": 0, "last_installed_version": "0.0.0",
            "last_installed_sha256": "", "pending": None, "updated_at": utc_now_iso()}


def load_release_state(path: Path) -> dict:
    """Absent -> default. Unreadable or malformed -> the floor cannot be
    proven, so the installer refuses rather than assuming zero."""
    try:
        raw = read_bytes_or_none(path)
        if raw is None:
            return _default_release_state()
        st = json.loads(raw.decode("utf-8"))
        _need(type(st) is dict and st.get("schema_version") == 1, "schema")
        _need(_is_int(st.get("min_release_seq"), 0, 1 << 40), "floor")
        _need(_is_re(st.get("last_installed_version"), RE_SEMVER, 32), "version")
        sha = st.get("last_installed_sha256")
        _need(sha == "" or _is_re(sha, RE_HEX64, 64), "sha")
        pending = st.get("pending")
        if pending is not None:
            _need(type(pending) is dict and _is_int(pending.get("release_seq"), 0, 1 << 40)
                  and _is_re(pending.get("version"), RE_SEMVER, 32)
                  and _is_re(pending.get("sha256"), RE_HEX64, 64)
                  and _is_int(pending.get("prev_min_release_seq"), 0, 1 << 40)
                  and type(pending.get("target_bin_path")) is str, "pending")
        return st
    except (OSError, ValueError, UnicodeDecodeError) as exc:
        raise V1Error("release_rollback_rejected") from exc


def bundle_version() -> str | None:
    """The release these files were packaged as, or None outside a bundle. A
    staged release must name itself before it is activated."""
    try:
        v = json.loads(Path(__file__).resolve().with_name("bundle.json").read_bytes()).get("version")
    except (OSError, ValueError, AttributeError):
        return None
    return v if _is_re(v, RE_SEMVER, 32) else None


def _reconcile_locked(tpaths: dict) -> dict:
    state = load_release_state(tpaths["state"])
    pending = state.get("pending")
    if pending is not None:
        present = False
        try:
            present = os.path.realpath(tpaths["bin_link"]) == os.path.realpath(pending["target_bin_path"]) \
                and os.path.exists(tpaths["bin_link"])
        except OSError:
            present = False
        if present:
            state["min_release_seq"] = pending["release_seq"]
            state["last_installed_version"] = pending["version"]
            state["last_installed_sha256"] = pending["sha256"]
        else:
            state["min_release_seq"] = pending["prev_min_release_seq"]
        state["pending"] = None
        state["updated_at"] = utc_now_iso()
        atomic_write_json(tpaths["state"], state, mode=0o644)
    return state


class _InstallLock:
    def __init__(self, ygg_root: Path, non_blocking: bool):
        self.tpaths = trust_paths(ygg_root)
        self.non_blocking = non_blocking
        self.fd = None

    def __enter__(self):
        ensure_dir(self.tpaths["trust_dir"], 0o700)
        self.fd = os.open(str(self.tpaths["lock"]), os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        try:
            fcntl.flock(self.fd, fcntl.LOCK_EX | (fcntl.LOCK_NB if self.non_blocking else 0))
        except BlockingIOError as exc:
            os.close(self.fd)
            raise V1Error("install_lock_held") from exc
        return self.tpaths

    def __exit__(self, *exc):
        fcntl.flock(self.fd, fcntl.LOCK_UN)
        os.close(self.fd)


def reconcile_release_state(ygg_root: Path, non_blocking: bool = False) -> dict:
    """Startup reconciliation as its own operation, under install.lock."""
    with _InstallLock(ygg_root, non_blocking) as tpaths:
        return _reconcile_locked(tpaths)


def _verify_signature(manifest: bytes, sig: bytes, pub: bytes) -> None:
    with tempfile.TemporaryDirectory(prefix="ygg-verify-") as td:
        os.chmod(td, 0o700)
        files = {}
        for name, data in (("m", manifest), ("s", sig), ("k", pub)):
            files[name] = os.path.join(td, name)
            with open(files[name], "wb") as fh:
                fh.write(data)
        for cmd in (
            ["openssl", "pkeyutl", "-verify", "-pubin", "-inkey", files["k"], "-rawin", "-in", files["m"], "-sigfile", files["s"]],
            ["openssl", "dgst", "-sha256", "-verify", files["k"], "-signature", files["s"], files["m"]],
        ):
            try:
                res = subprocess.run(cmd, capture_output=True, timeout=10, env=sanitized_ssh_env())
            except (OSError, subprocess.TimeoutExpired):
                continue
            if res.returncode == 0:
                return
    raise V1Error("release_signature_invalid")


def _parse_manifest(raw: bytes) -> dict:
    try:
        m = json.loads(raw.decode("utf-8"), object_pairs_hook=_no_dup_keys, parse_constant=_reject_constant)
        _need(type(m) is dict and set(m) == {"schema_version", "version", "arch", "release_seq", "sha256"}, "keys")
        _need(type(m["schema_version"]) is int and m["schema_version"] == 1, "schema")
        _need(_is_re(m["version"], RE_SEMVER, 32), "version")
        _need(_is_re(m["arch"], RE_ARCH, 16) and m["arch"] == local_arch(), "arch")
        _need(_is_int(m["release_seq"], 0, 1 << 40), "seq")
        _need(_is_re(m["sha256"], RE_HEX64, 64), "sha256")
        return m
    except (ValueError, UnicodeDecodeError) as exc:
        raise V1Error("release_signature_invalid") from exc


def _safe_extract(archive: bytes, staging_dir: Path) -> None:
    ensure_dir(staging_dir, 0o700)
    staging_real = os.path.realpath(staging_dir)
    try:
        with tarfile.open(fileobj=io.BytesIO(archive), mode="r:gz") as tf:
            members = tf.getmembers()
            if len(members) > MAX_ARCHIVE_MEMBERS or sum(max(m.size, 0) for m in members) > MAX_ARCHIVE_BYTES:
                raise V1Error("unsafe_archive_entry")
            for m in members:
                name = m.name
                if not name or name.startswith("/") or "\x00" in name or "\\" in name:
                    raise V1Error("unsafe_archive_entry")
                if ".." in PurePosixPath(name).parts or m.issym() or m.islnk() or not (m.isreg() or m.isdir()):
                    raise V1Error("unsafe_archive_entry")
                dest_real = os.path.realpath(os.path.join(staging_real, name))
                if dest_real != staging_real and not dest_real.startswith(staging_real + os.sep):
                    raise V1Error("unsafe_archive_entry")
            for m in members:
                dest = Path(staging_real) / m.name
                if m.isdir():
                    ensure_dir(dest, 0o755)
                    continue
                ensure_dir(dest.parent, 0o755)
                src = tf.extractfile(m)
                if src is None:
                    raise V1Error("unsafe_archive_entry")
                atomic_write_bytes(dest, src.read(), mode=0o755 if (m.mode & 0o111) else 0o644)
    except V1Error:
        shutil.rmtree(staging_dir, ignore_errors=True)
        raise
    except (tarfile.TarError, OSError, EOFError) as exc:
        shutil.rmtree(staging_dir, ignore_errors=True)
        raise V1Error("unsafe_archive_entry") from exc


def install_release(ygg_root: Path, manifest: bytes, sig: bytes, archive: bytes, *,
                    pinned_pub: bytes | None = None, shipped_pub: bytes | None = None,
                    trust_key_sha256: str | None = None, expected_contract: str | None = None,
                    non_blocking: bool = False, fault_hook=None) -> dict:
    """Install from bytes already in memory: the bytes verified are the bytes used."""
    expected_contract = expected_contract or contract_hash()
    with _InstallLock(ygg_root, non_blocking) as tpaths:
        ensure_dir(tpaths["bin_dir"], 0o700)
        ensure_dir(tpaths["staging"], 0o700)
        _reconcile_locked(tpaths)
        pub, persist_pub = pinned_pub, False
        if pub is None:
            try:
                pub = read_bytes_or_none(tpaths["pub"])
            except OSError as exc:
                raise V1Error("release_signature_invalid") from exc
        if pub is None and shipped_pub is not None and trust_key_sha256 \
                and hashlib.sha256(shipped_pub).hexdigest() == trust_key_sha256.lower():
            pub, persist_pub = shipped_pub, True
        if pub is None:
            raise V1Error("release_signature_invalid")
        if trust_key_sha256 is not None and hashlib.sha256(pub).hexdigest() != trust_key_sha256.lower():
            raise V1Error("release_signature_invalid")
        _verify_signature(manifest, sig, pub)
        if persist_pub:
            atomic_write_bytes(tpaths["pub"], pub, mode=0o644)
        m = _parse_manifest(manifest)
        state = load_release_state(tpaths["state"])
        floor = state["min_release_seq"]
        if m["release_seq"] < floor:
            raise V1Error("release_rollback_rejected")
        if m["release_seq"] == floor and not (
                m["version"] == state["last_installed_version"] and m["sha256"] == state["last_installed_sha256"]):
            raise V1Error("release_rollback_rejected")
        if hashlib.sha256(archive).hexdigest() != m["sha256"]:
            raise V1Error("release_signature_invalid")

        staging_dir = tpaths["staging"] / f"{m['version']}-{os.getpid()}"
        shutil.rmtree(staging_dir, ignore_errors=True)
        _safe_extract(archive, staging_dir)
        try:
            staged_bin = staging_dir / "ygg"
            if not staged_bin.is_file():
                raise V1Error("unsafe_archive_entry")
            try:
                res = subprocess.run([str(staged_bin), "version", "--json"], capture_output=True, timeout=10,
                                     stdin=subprocess.DEVNULL, cwd=str(staging_dir), env=sanitized_ssh_env())
                doc = json.loads(res.stdout.decode("utf-8"))
                ok = (res.returncode == 0 and doc["command_contract"]["sha256"] == expected_contract
                      and doc["frontend"]["version"] == m["version"])
            except (OSError, subprocess.TimeoutExpired, ValueError, KeyError, TypeError):
                ok = False
            if not ok:
                raise V1Error("contract_hash_mismatch")
        except V1Error:
            shutil.rmtree(staging_dir, ignore_errors=True)
            raise

        # The new entry must be durable in its parent BEFORE anything points at
        # it: otherwise power loss can leave a committed floor and a dangling
        # active link that forbids restoring the previous release.
        _fsync_dir(staging_dir)
        _fsync_dir(tpaths["staging"])
        state["pending"] = {"version": m["version"], "release_seq": m["release_seq"], "sha256": m["sha256"],
                            "prev_min_release_seq": floor, "target_bin_path": str(staged_bin)}
        state["updated_at"] = utc_now_iso()
        atomic_write_json(tpaths["state"], state, mode=0o644)
        if fault_hook is not None:
            fault_hook("after_pending")
        tmp_link = tpaths["bin_dir"] / f"ygg.new.{os.getpid()}"
        try:
            os.unlink(str(tmp_link))
        except FileNotFoundError:
            pass
        os.symlink(str(staged_bin), str(tmp_link))
        os.replace(str(tmp_link), str(tpaths["bin_link"]))
        _fsync_dir(tpaths["bin_dir"])
        if fault_hook is not None:
            fault_hook("after_symlink")
        state.update({"min_release_seq": m["release_seq"], "last_installed_version": m["version"],
                      "last_installed_sha256": m["sha256"], "pending": None, "updated_at": utc_now_iso()})
        atomic_write_json(tpaths["state"], state, mode=0o644)
        claim_entry_point(tpaths["bin_link"])
        return state


def claim_entry_point(active: Path) -> bool:
    """`~/.local/bin/ygg` is what a peer's non-interactive shell runs. Point it
    at the active release when it is missing or is the dispersal's own link, so
    activation changes what runs; anything else is someone's and is left."""
    link = Path.home() / ".local" / "bin" / "ygg"
    replica = Path(os.environ.get("YGG_DISPERSE_BIN") or Path.home() / ".yggterm/bin/ygg") / "ygg"
    try:
        if os.path.lexists(link) and not (link.is_symlink() and os.path.realpath(link)
                                          in (os.path.realpath(replica), os.path.realpath(active))):
            return False
        ensure_dir(link.parent, 0o755)
        tmp = link.with_name(f"ygg.new.{os.getpid()}")
        tmp.unlink(missing_ok=True)
        tmp.symlink_to(active)
        os.replace(tmp, link)
    except OSError:
        return False  # the release is active; a joining host's version check still sees the old one
    return True


def read_bundle_dir(bundle_dir: Path) -> tuple[bytes, bytes, bytes]:
    """Read manifest, signature and archive exactly once each."""
    bundle_dir = Path(bundle_dir)
    try:
        manifest = (bundle_dir / "manifest.json").read_bytes()
        sig = (bundle_dir / "manifest.json.sig").read_bytes()
        # The unverified manifest only names the archive; the core re-parses the
        # same bytes after the signature check.
        doc = json.loads(manifest.decode("utf-8"))
        name = f"ygg-{doc['version']}-{doc['arch']}.tar.gz"
        _need(_is_re(doc["version"], RE_SEMVER, 32) and _is_re(doc["arch"], RE_ARCH, 16), "name")
        archive = (bundle_dir / name).read_bytes()
    except (OSError, ValueError, KeyError, TypeError, UnicodeDecodeError) as exc:
        raise V1Error("release_signature_invalid") from exc
    return manifest, sig, archive


def install_release_bundle(ygg_root: Path, bundle_dir: Path, trust_key_path: Path | None = None,
                           trust_key_sha256: str | None = None, non_blocking: bool = False,
                           fault_hook=None, expected_contract: str | None = None) -> dict:
    manifest, sig, archive = read_bundle_dir(bundle_dir)
    pinned = None
    if trust_key_path is not None:
        try:
            pinned = Path(trust_key_path).read_bytes()
        except OSError as exc:
            raise V1Error("release_signature_invalid") from exc
    return install_release(ygg_root, manifest, sig, archive, pinned_pub=pinned,
                           trust_key_sha256=trust_key_sha256, expected_contract=expected_contract,
                           non_blocking=non_blocking, fault_hook=fault_hook)


def pack_release_stream(manifest: bytes, sig: bytes, archive: bytes, pub: bytes | None) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tf:
        for name, data in zip(RELEASE_MEMBERS, (manifest, sig, archive, pub)):
            if data is None:
                continue
            info = tarfile.TarInfo(name)
            info.size = len(data)
            info.mode = 0o600
            tf.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def unpack_release_stream(raw: bytes) -> dict:
    parts: dict = {}
    try:
        with tarfile.open(fileobj=io.BytesIO(raw), mode="r:") as tf:
            for m in tf.getmembers():
                if m.name not in RELEASE_MEMBERS or not m.isreg() or m.name in parts or m.size > MAX_RELEASE_STREAM_BYTES:
                    raise V1Error("unsafe_archive_entry")
                parts[m.name] = tf.extractfile(m).read()
    except (tarfile.TarError, OSError, EOFError) as exc:
        raise V1Error("unsafe_archive_entry") from exc
    for need in RELEASE_MEMBERS[:3]:
        if need not in parts:
            raise V1Error("release_signature_invalid")
    return parts


def stage_release_for_peer(bundle_dir: Path, local_root: Path, trust_key_sha256: str | None) -> tuple[bytes, dict]:
    """Verify a bundle on the calling host against its own pinned key, then
    pack the exact verified bytes for the peer. -> (stream, manifest)."""
    manifest, sig, archive = read_bundle_dir(bundle_dir)
    pub = read_bytes_or_none(trust_paths(local_root)["pub"])
    if pub is None:
        raise V1Error("release_signature_invalid")
    if trust_key_sha256 is not None and hashlib.sha256(pub).hexdigest() != trust_key_sha256.lower():
        raise V1Error("release_signature_invalid")
    _verify_signature(manifest, sig, pub)
    m = _parse_manifest(manifest)
    if hashlib.sha256(archive).hexdigest() != m["sha256"]:
        raise V1Error("release_signature_invalid")
    return pack_release_stream(manifest, sig, archive, pub), m


# ---------------------------------------------------------------------------
# 6. Verbs
# ---------------------------------------------------------------------------

V1_PATHS = frozenset({("join",), ("join", "remove"), ("status",), ("whoami",), ("remote",), ("release", "install"),
                      ("agent", "ls"), ("agent", "inspect"), ("agent", "resume")})


def _report_failure(command: list, as_json: bool, source: str, code: str | None, *,
                    data: dict | None = None, verb: str | None = None, text: str | None = None) -> int:
    """Failure output: one envelope under --json, one static line otherwise."""
    if as_json:
        emit(fail_envelope(command, source, code, data=data, verb=verb), verb if data else None)
    else:
        sys.stderr.write("ygg " + " ".join(command) + ": " + (ERROR_CATALOG[code] if code else (text or "failed")) + "\n")
    return 3


def run_verb(command: list, args: dict, fn) -> int:
    as_json = bool(args.get("json"))
    try:
        return fn(args)
    except UsageError as exc:
        sys.stderr.write("ygg " + " ".join(command) + ": " + str(exc) + "\n")
        if as_json:
            emit(usage_envelope(command), None)
        return 2
    except V1Error as exc:
        return _report_failure(command, as_json, exc.source, exc.error_code)
    except Exception:  # noqa: BLE001 - never leak a traceback or peer text
        sys.stderr.write("ygg " + " ".join(command) + ": internal error\n")
        if as_json:
            emit(usage_envelope(command), None)
        return 3


def dispatch(path: tuple, args: dict, rest: list) -> int:
    if path == ("remote",):
        return cmd_remote(rest)
    if path == ("auth", "status"):
        import ygg_auth_status
        return run_verb(list(path), args, ygg_auth_status.cmd_auth_status)
    if path[0] == "agent":
        import ygg_agent
        return ygg_agent.dispatch(path, args)
    table = {("join",): cmd_join, ("join", "remove"): cmd_join_remove, ("status",): cmd_status,
             ("whoami",): cmd_whoami, ("release", "install"): cmd_release_install}
    return run_verb(list(path), args, table[path])


def parse_failure(path: tuple, argv: list) -> int:
    """argparse already wrote its static usage text; --json still gets an object."""
    if "--json" in (argv[:argv.index("--")] if "--" in argv else argv):
        emit(usage_envelope(list(path)), None)
    return 2


# ---- whoami ----------------------------------------------------------------

def cmd_whoami(args: dict) -> int:
    as_json = bool(args.get("json"))
    root = resolve_ygg_root(args.get("root"))
    doc = read_root_json(root)
    if doc is None:
        return _report_failure(["whoami"], as_json, "local", "fs_root_uninitialized")
    data = {"host_id": doc["host_id"], "root_id": doc["root_id"], "ssh_login": local_login()}
    if as_json:
        emit(make_envelope(["whoami"], True, data, [make_coverage("local", "live", "ok", ttl=30)], [], "whoami"), "whoami")
    else:
        print("host_id=%s root_id=%s ssh_login=%s" % (data["host_id"], data["root_id"], data["ssh_login"]))
    return 0


# ---- remote ----------------------------------------------------------------

def cmd_remote(rest: list) -> int:
    as_json = "--json" in rest
    if "--" not in rest:
        return _remote_usage(as_json)
    idx = rest.index("--")
    pre = [t for t in rest[:idx] if t != "--json"]
    sub = rest[idx + 1:]
    if len(pre) != 1 or not sub:
        return _remote_usage(as_json)
    # Help and completion are answered here, before any network or hop check.
    from ygg_command_tree import complete, context, help_text
    if sub[0] == "complete":
        words = sub[1:]
        print("\n".join(complete(words[1:] if words[:1] == ["--"] else words)))
        return 0
    if sub[0] == "help" or any(t in ("-h", "--help") for t in sub):
        topic = [t for t in (sub[1:] if sub[0] == "help" else sub) if not t.startswith("-")]
        print(help_text(context(topic)))
        return 0
    if os.environ.get("YGG_REMOTE_HOP"):
        return _report_failure(["remote"], as_json, "local", "remote_recursion_blocked")
    json_in_sub = "--json" in sub
    core = [t for t in sub if t != "--json"]
    alias = pre[0]
    if core == ["whoami"]:
        fn = lambda a: _remote_whoami_verb(alias, json_in_sub or as_json)  # noqa: E731
        return run_verb(["remote"], {"json": json_in_sub or as_json}, fn)
    if core[:2] == ["status", "--local"] and len(core) in (2, 4) and (len(core) == 2 or core[2] == "--nonce"):
        args = {"json": json_in_sub or as_json, "host": alias, "refresh": True,
                "nonce": core[3] if len(core) == 4 else None}
        return run_verb(["status"], args, cmd_status)
    return _remote_usage(as_json, "that remote command is not in the catalogue (whoami, status --local)")


def _remote_usage(as_json: bool, message: str = "usage: ygg remote <host> -- <whoami|status --local> [--json]") -> int:
    sys.stderr.write("ygg remote: " + message + "\n")
    if as_json:
        emit(usage_envelope(["remote"]), None)
    return 2


def _enrollment_for(root: Path, alias: str) -> Enrollment:
    if not _is_re(alias, RE_ALIAS, 64):
        raise UsageError("invalid host alias")
    hosts_doc, _, _ = read_fleet_views(root)
    entry = (hosts_doc.get("hosts") or {}).get(alias)
    if type(entry) is not dict:
        raise V1Error("not_found", source=alias)
    enr = Enrollment(root, alias, entry)
    if enr.transport == "tailscale_ssh":
        verify_tailscale_enrollment(enr)
    return enr


def _remote_whoami_verb(alias: str, as_json: bool) -> int:
    root = resolve_ygg_root()
    enr = _enrollment_for(root, alias)
    data, _, _, _ = remote_whoami(enr)
    entry = enr.entry
    if (data["host_id"], data["root_id"], data["ssh_login"]) != (entry["host_id"], entry["root_id"], entry["ssh_login"]):
        raise V1Error("identity_drift", source=alias)
    if as_json:
        emit(make_envelope(["whoami"], True, data, [make_coverage(alias, "live", "ok", ttl=30)], [], "whoami"), "whoami")
    else:
        print("host_id=%s root_id=%s ssh_login=%s" % (data["host_id"], data["root_id"], data["ssh_login"]))
    return 0


# ---- join ------------------------------------------------------------------

CHECK_ORDER = ("ssh_config_tampered", "tailscale_policy_denied", "tailscale_identity_drift",
               "ssh_host_key_untrusted", "ssh_auth_failed", "remote_python", "remote_path_missing",
               "fs_root_uninitialized", "contract_hash_mismatch", "clock_skew")


class Checks:
    def __init__(self, tailscale: bool):
        self.results: dict = {}
        self.tailscale = tailscale

    def ok(self, *names):
        for n in names:
            self.results[n] = ("pass", None)

    def fail(self, name: str, code: str):
        self.results[name] = ("fail", code)

    def rows(self) -> list:
        out = []
        for name in CHECK_ORDER:
            if name in self.results:
                status, code = self.results[name]
            elif name.startswith("tailscale") and not self.tailscale:
                continue
            else:
                status, code = "skip", None
            out.append({"check": name, "status": status, "error_code": code,
                        "remediation": ERROR_CATALOG[code] if code else None})
        return out


def _parse_target(target: str) -> tuple[str, str]:
    login, sep, host = target.rpartition("@")
    if not sep:
        login = local_login()
    if not RE_LOGIN.fullmatch(login):
        raise UsageError("invalid login in target")
    if not RE_HOSTPART.fullmatch(host):
        raise UsageError("invalid host in target")
    return login, host.lower()


def _is_ip(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        return False


def _check_for_code(code: str) -> str:
    if code in CHECKS_ENUM:
        return code
    return "ssh_auth_failed"


def cmd_join(args: dict) -> int:
    as_json = bool(args.get("json"))
    root = resolve_ygg_root(args.get("root"))
    check_only, install = bool(args.get("check_only")), bool(args.get("install"))
    re_enroll, repair = bool(args.get("re_enroll")), bool(args.get("repair_ssh_config"))
    target, name, via = args.get("target"), args.get("name"), args.get("via")
    trust_sha = args.get("trust_key_sha256")
    if trust_sha is not None and not _is_re(trust_sha.lower(), RE_HEX64, 64):
        raise UsageError("--trust-key-sha256 must be 64 hex characters")
    if repair:
        if target:
            raise UsageError("--repair-ssh-config takes no target")
        return _repair_ssh_config(root, check_only, as_json)
    if not target:
        raise UsageError("usage: ygg join <target> [--check-only] [--install] [--json]")
    login, host_part = _parse_target(target)
    transport = "tailscale_ssh" if (via == "tailscale" or (via != "ssh" and host_part.endswith(".ts.net"))) else "ssh"
    if name is not None and not _is_re(name, RE_ALIAS, 64):
        raise UsageError("--name is not a valid alias")
    checks = Checks(transport == "tailscale_ssh")
    prelim = name or sanitize_source(host_part.split(".")[0])

    def fail(source: str, code: str, check: str | None = None, data: dict | None = None) -> int:
        if check:
            checks.fail(check, code)
        payload = dict(data or {})
        payload["checks"] = checks.rows()
        return _report_failure(["join"], as_json, source, code, data=payload, verb="join")

    local_root = read_root_json(root)
    if local_root is None:
        return fail("local", "fs_root_uninitialized", "fs_root_uninitialized")
    if not ssh_config_ok(root):
        return fail("local", "ssh_config_tampered", "ssh_config_tampered")
    checks.ok("ssh_config_tampered")

    hosts_doc, _, _ = read_fleet_views(root, read_only=check_only)
    self_n = self_name(hosts_doc)
    ts_peer = None
    if transport == "tailscale_ssh":
        try:
            ts_peer = tailscale_peer(host_part, prelim)
        except V1Error as exc:
            return fail(prelim, exc.error_code, "tailscale_policy_denied")
        if ts_peer["login"] != ts_peer["self_login"]:
            if not as_json:
                sys.stderr.write("ygg join: the peer belongs to tailnet account @%s but this host belongs to @%s; "
                                 "one tailnet account must own the fleet.\n"
                                 % (login_domain(ts_peer["login"]), login_domain(ts_peer["self_login"])))
            return fail(prelim, "tailscale_policy_denied", "tailscale_policy_denied")
        checks.ok("tailscale_policy_denied")
    if name:
        alias = name
    elif ts_peer and RE_ALIAS.fullmatch(ts_peer["host_name"] or ""):
        alias = ts_peer["host_name"]
    elif _is_ip(host_part):
        raise UsageError("--name is required when the target is an address")
    else:
        alias = sanitize_source(host_part.split(".")[0])
    if alias == self_n:
        raise UsageError("the peer alias equals this host's own name; choose another with --name")
    existing = (hosts_doc.get("hosts") or {}).get(alias)
    if type(existing) is not dict:
        existing = None
    if ts_peer and existing and existing.get("transport") == "tailscale_ssh" and not re_enroll \
            and (existing.get("tailscale_node_id") != ts_peer["node_id"]
                 or existing.get("tailscale_login") != ts_peer["login"]):
        return fail(alias, "tailscale_identity_drift", "tailscale_identity_drift")
    if transport == "tailscale_ssh":
        checks.ok("tailscale_identity_drift")

    try:
        pin = read_pin_file(root, alias)
    except V1Error as exc:
        return fail(alias, exc.error_code, "ssh_host_key_untrusted")
    if existing and not re_enroll and existing.get("host_key_fingerprint") != pin["fingerprint"]:
        return fail(alias, "ssh_host_key_untrusted", "ssh_host_key_untrusted")
    enr = Enrollment(root, alias, {
        "ssh_target": f"{login}@{host_part}", "ssh_login": login, "host_id": "pending", "root_id": "pending",
        "transport": transport, "host_key_fingerprint": pin["fingerprint"], "host_key_algorithm": pin["algorithm"]})

    # ---- pre-effect verification: nothing on either host changes before it ----
    try:
        remote_python_ok(enr)
        checks.ok("ssh_host_key_untrusted", "ssh_auth_failed", "remote_python")
        try:
            who, remote_ts, t0, t1 = remote_whoami(enr)
        except V1Error as exc:
            if exc.error_code != "remote_path_missing" or not install or check_only:
                raise
            # --install: the peer has no ygg yet. Hand it to the one existing
            # dispersal installer, then ask again; a peer that still has no
            # ygg is refused with the same code.
            bootstrap_remote_ygg(enr)
            who, remote_ts, t0, t1 = remote_whoami(enr)
        checks.ok("remote_path_missing", "fs_root_uninitialized")
        ver = remote_version(enr)
    except V1Error as exc:
        return fail(alias, exc.error_code, _check_for_code(exc.error_code))
    if who["ssh_login"] != login or who["host_id"] == local_root["host_id"]:
        return fail(alias, "identity_drift")
    if existing and not re_enroll and (existing.get("host_id"), existing.get("root_id"), existing.get("ssh_login")) \
            != (who["host_id"], who["root_id"], who["ssh_login"]):
        return fail(alias, "identity_drift")
    if not (t0 - CLOCK_SKEW_TOLERANCE_SECONDS - 1 <= remote_ts <= t1 + CLOCK_SKEW_TOLERANCE_SECONDS + 1):
        return fail(alias, "clock_skew", "clock_skew")
    checks.ok("clock_skew")
    if ver["contract_sha256"] != contract_hash():
        return fail(alias, "contract_hash_mismatch", "contract_hash_mismatch")
    checks.ok("contract_hash_mismatch")

    if check_only:
        data = {"alias": alias, "host_id": who["host_id"], "root_id": who["root_id"],
                "ssh_login": who["ssh_login"], "transport": transport, "admitted_dispatch": False,
                "checks": checks.rows()}
        if as_json:
            emit(make_envelope(["join"], True, data, [make_coverage(alias, "live", "ok")], [], "join"), "join")
        else:
            print("ygg join --check-only: %s passed %d checks" % (alias, sum(1 for c in data["checks"] if c["status"] == "pass")))
        return 0

    if install and os.environ.get("YGG_RELEASE_BUNDLE"):
        # Bootstrapping a peer that had no ygg already happened above, through
        # the dispersal installer. A staged bundle additionally moves the peer
        # to that release; without one there is nothing further to transfer.
        try:
            _install_on_peer(root, enr, who, trust_sha)
        except V1Error as exc:
            return fail(alias, exc.error_code, _check_for_code(exc.error_code) if exc.error_code in CHECKS_ENUM else None)

    now_iso = utc_now_iso()
    record = {
        "host_id": who["host_id"], "root_id": who["root_id"], "ssh_target": f"{login}@{host_part}",
        "ssh_login": who["ssh_login"],
        "tailscale_node_id": ts_peer["node_id"] if ts_peer else None,
        "tailscale_login": ts_peer["login"] if ts_peer else None,
        "host_key_fingerprint": pin["fingerprint"], "host_key_algorithm": pin["algorithm"],
        "known_hosts_file": f"~/.ygg/config/fleet/known_hosts/{alias}.pub",
        "transport": transport, "enrolled_at": now_iso, "last_verified_at": now_iso,
        "contract_hash": ver["contract_sha256"],
        # Only what this join verified: capabilities of the agent harnesses are
        # unknown here (null), not false.
        "capabilities": {"ygg": True, "claude": None, "codex": None, "systemd_user": None},
    }
    admitted = {"value": False}

    def tx(hosts_cur: dict, peers_cur: dict, tx_id: str):
        hosts_map = dict(hosts_cur.get("hosts") or {})
        cur = hosts_map.get(alias)
        identity = (who["host_id"], who["root_id"], who["ssh_login"])
        changed = False
        if type(cur) is dict:
            changed = (cur.get("host_id"), cur.get("root_id"), cur.get("ssh_login")) != identity
            if not re_enroll:
                if changed:
                    raise V1Error("identity_drift", source=alias)
                if cur.get("host_key_fingerprint") != pin["fingerprint"]:
                    raise V1Error("ssh_host_key_untrusted", source=alias)
                if ts_peer and cur.get("transport") == "tailscale_ssh" and (
                        cur.get("tailscale_node_id") != ts_peer["node_id"] or cur.get("tailscale_login") != ts_peer["login"]):
                    raise V1Error("tailscale_identity_drift", source=alias)
            record["enrolled_at"] = cur.get("enrolled_at", now_iso) if not changed else now_iso
        for other, entry in hosts_map.items():
            if other != alias and type(entry) is dict and entry.get("host_id") == who["host_id"]:
                raise V1Error("identity_drift", source=alias)
        if self_name(hosts_cur) == alias:
            raise UsageError("the peer alias equals this host's own name; choose another with --name")
        peers_map = dict(peers_cur.get("peers") or {})
        if type(cur) is dict and (changed or re_enroll):
            old_id = cur.get("host_id")
            peers_map = {k: v for k, v in peers_map.items()
                         if k != alias and not (type(v) is dict and v.get("host_id") == old_id)}
        hosts_map[alias] = dict(record)
        admitted["value"] = alias in peers_map
        return dict(hosts_cur, hosts=hosts_map), dict(peers_cur, peers=peers_map)

    pin_next = f"{host_part} {pin['algorithm']} {pin['key']}\n".encode("utf-8")
    tx_id = commit_fleet_views(root, "join", alias, tx, pin_next=pin_next)
    data = {"alias": alias, "host_id": who["host_id"], "root_id": who["root_id"], "ssh_login": who["ssh_login"],
            "transport": transport, "admitted_dispatch": admitted["value"], "tx_id": tx_id, "checks": checks.rows()}
    if as_json:
        emit(make_envelope(["join"], True, data, [make_coverage(alias, "live", "ok")], [], "join"), "join")
    else:
        print("ygg join: enrolled %s (tx %s)" % (alias, tx_id))
    return 0


DISPERSE_TIMEOUT_SECONDS = 300


def dispersal_installer() -> str:
    """The one installer. YGG_DISPERSE names an alternative script (tests,
    non-standard layouts); the default is the sibling that ships with this file."""
    return os.environ.get("YGG_DISPERSE") or str(Path(__file__).resolve().with_name("ygg-disperse.py"))


def bootstrap_remote_ygg(enr: Enrollment) -> None:
    """Install ygg on a peer that has none, using `ygg-disperse.py install
    --hosts <target>` from the joining side. The installer's output is never
    relayed (it may carry peer text); only its exit status counts."""
    argv = [sys.executable, "-B", dispersal_installer(), "install", "--hosts", f"{enr.login}@{enr.host}", "--json",
            "--ssh-config", str(verify_ssh_config(enr.root)),
            "--ssh-known-hosts", str(fleet_paths(enr.root)["known_hosts"] / f"{enr.alias}.pub"),
            "--ssh-host-key-algorithm", enr.pin["algorithm"]]
    try:
        res = subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True, timeout=DISPERSE_TIMEOUT_SECONDS,
                             env=sanitized_ssh_env())
    except (subprocess.TimeoutExpired, OSError) as exc:
        raise V1Error("remote_path_missing", source=enr.alias) from exc
    if res.returncode != 0:
        raise V1Error("remote_path_missing", source=enr.alias)


def _install_on_peer(root: Path, enr: Enrollment, who: dict, trust_sha: str | None) -> None:
    """Transfer the verified release to the PEER and activate it there. The
    caller's own binary is never touched. The bundle is always sent: a version
    string cannot tell a reissue from what the peer runs, the receiver can."""
    bundle = os.environ.get("YGG_RELEASE_BUNDLE")
    if not bundle:
        return
    stream, manifest = stage_release_for_peer(Path(bundle), root, trust_sha)
    rc, out = ssh_call(enr, "release_install", stdin_bytes=stream, timeout=120,
                       trust_sha=trust_sha.lower() if trust_sha else None, contract_sha=contract_hash())
    _peer_envelope(rc, out, None, ["release", "install"], enr.alias)
    if ssh_call(enr, "entry_point")[0] != 0:
        raise V1Error("contract_hash_mismatch", source=enr.alias)
    after = remote_version(enr)
    again, _, _, _ = remote_whoami(enr)
    if after["version"] != manifest["version"] or after["contract_sha256"] != contract_hash() \
            or (again["host_id"], again["root_id"]) != (who["host_id"], who["root_id"]):
        raise V1Error("contract_hash_mismatch", source=enr.alias)


def _repair_ssh_config(root: Path, check_only: bool, as_json: bool) -> int:
    ok = ssh_config_ok(root)
    if not ok and not check_only:
        ensure_ssh_config(root)
        ok = True
    checks = Checks(False)
    if ok:
        checks.ok("ssh_config_tampered")
    else:
        checks.fail("ssh_config_tampered", "ssh_config_tampered")
    data = {"checks": checks.rows()}
    if not ok:
        return _report_failure(["join"], as_json, "local", "ssh_config_tampered", data=data, verb="join")
    if as_json:
        emit(make_envelope(["join"], True, data, [make_coverage("local", "live", "ok")], [], "join"), "join")
    else:
        print("ygg join: ssh_config is current")
    return 0


def cmd_join_remove(args: dict) -> int:
    as_json = bool(args.get("json"))
    root = resolve_ygg_root(args.get("root"))
    name = str(args.get("name") or "")
    if not RE_ALIAS.fullmatch(name):
        raise UsageError("invalid alias")

    def tx(hosts_cur: dict, peers_cur: dict, tx_id: str):
        hosts_map = dict(hosts_cur.get("hosts") or {})
        removed = hosts_map.pop(name, None)
        if removed is None:
            raise V1Error("not_found", source=name)
        hid = removed.get("host_id") if type(removed) is dict else None
        peers_map = {k: v for k, v in (peers_cur.get("peers") or {}).items()
                     if k != name and not (hid and type(v) is dict and v.get("host_id") == hid)}
        return dict(hosts_cur, hosts=hosts_map), dict(peers_cur, peers=peers_map)

    tx_id = commit_fleet_views(root, "remove", name, tx)
    if as_json:
        emit(make_envelope(["join", "remove"], True, {"alias": name, "tx_id": tx_id},
                           [make_coverage(name, "live", "ok")], [], "join"), "join")
    else:
        print("ygg join remove: unenrolled %s (tx %s)" % (name, tx_id))
    return 0


# ---- release install (peer side of `join --install`) -----------------------

def cmd_release_install(args: dict) -> int:
    as_json = bool(args.get("json"))
    root = resolve_ygg_root(args.get("root"))
    if not args.get("stdin"):
        raise UsageError("release install reads its bundle from stdin (--stdin)")
    for key in ("trust_key_sha256", "contract_sha256"):
        if args.get(key) is not None and not _is_re(str(args[key]).lower(), RE_HEX64, 64):
            raise UsageError("hash options must be 64 hex characters")
    raw = sys.stdin.buffer.read(MAX_RELEASE_STREAM_BYTES + 1)
    if len(raw) > MAX_RELEASE_STREAM_BYTES:
        raise V1Error("unsafe_archive_entry")
    parts = unpack_release_stream(raw)
    install_release(
        root, parts["manifest.json"], parts["manifest.json.sig"], parts["release.tar.gz"],
        shipped_pub=parts.get("release-signing.pub"),
        trust_key_sha256=(args.get("trust_key_sha256") or None),
        expected_contract=(args.get("contract_sha256") or None))
    if as_json:
        emit(make_envelope(["release", "install"], True, {}, [make_coverage("local", "live", "ok")], [], None), None)
    else:
        print("ygg release install: activated")
    return 0


# ---- status ----------------------------------------------------------------

def _row(name: str, host_id: str, root_id: str, login: str, reach: str, as_of: str, ttl: int, eff: int,
         nonce: str, latency: int, version: str, services: dict, sessions: dict, leases, error) -> dict:
    return {"name": name, "host_id": host_id, "root_id": root_id, "ssh_login": login, "reachability": reach,
            "as_of": as_of, "ttl_seconds": ttl, "effective_ttl_seconds": eff, "sample_nonce": nonce,
            "latency_ms": min(60000, max(0, latency)), "ygg_version": version, "services": services,
            "sessions_summary": sessions, "leases_active": leases, "error_code": error}


def _local_row(root: Path, name: str, nonce: str, now: float) -> tuple[dict, dict, list]:
    """The row is `live` when this host's own session scan (`ygg agent ls`)
    succeeded. Only its counts by attention go on the row. Nothing counts
    leases, so those stay unknown."""
    import ygg_agent
    iso = utc_now_iso(now)
    doc = read_root_json(root)
    sessions, code = "unknown", "fs_root_uninitialized"
    if doc is not None:
        try:
            found, _, blind = ygg_agent.scan_host(root, name, doc["host_id"], ygg_agent.HARNESSES)
            if blind:  # its sessions' liveness was not observed, so neither are the counts
                code = "session_liveness_unresolved"
            else:
                sessions = {s: sum(r["attention"] == s for r in found) for s in SESSION_STATES}
                code = None
        except V1Error as exc:
            code = exc.error_code
        except OSError:
            code = "store_unreadable"
    row = _row(name, doc["host_id"] if doc else "unknown", doc["root_id"] if doc else "unknown", local_login(),
               "reachable" if doc else "unknown", iso, SNAPSHOT_TTL_SECONDS, SNAPSHOT_TTL_SECONDS, nonce, 0,
               bundle_version() or YGG_VERSION, {"daemon": "unknown", "dispatch": dispatch_state()}, sessions,
               "unknown", code)
    quality, errors = ("live", []) if code is None else ("unknown", [make_error_record(name, code)])
    return row, make_coverage(name, quality, _reason_for(code or "ok"), iso, SNAPSHOT_TTL_SECONDS), errors


def _unreachable_quality(code: str) -> tuple[str, str]:
    if code in ("host_unreachable", "ssh_auth_failed", "tailscale_policy_denied"):
        return "unreachable", "unreachable"
    if code in ("remote_path_missing", "fs_root_uninitialized", "contract_hash_mismatch"):
        return "unknown", "reachable"
    return "unknown", "unknown"


def _peer_problem(alias: str, entry: dict, nonce: str, t0: float, code: str, *, quality: str | None = None,
                  reach: str | None = None, reason: str | None = None, as_of: str | None = None,
                  ttl: int = 0, eff: int = 0, error: bool = True, shown: dict | None = None) -> tuple[dict, dict, list]:
    q, r = _unreachable_quality(code)
    quality, reach = quality or q, reach or r
    iso = as_of or utc_now_iso()

    def safe(key, pattern, fallback):
        v = entry.get(key) if type(entry) is dict else None
        return v if _is_re(v, pattern, 64) else fallback

    shown = shown or {}
    row = _row(alias, safe("host_id", RE_ID, "unknown"), safe("root_id", RE_ID, "unknown"),
               safe("ssh_login", RE_LOGIN, "unknown"), reach, iso, ttl, eff, nonce,
               int((time.monotonic() - t0) * 1000), shown.get("version", UNKNOWN_VERSION),
               shown.get("services", {"daemon": "unknown", "dispatch": "unknown"}),
               shown.get("sessions", "unknown"), shown.get("leases", "unknown"),
               code if error else None)
    cov = make_coverage(alias, quality, reason or _reason_for(code), iso, eff)
    return row, cov, ([make_error_record(alias, code)] if error else [])


def _probe_peer(root: Path, alias: str, entry: dict, nonce: str, local_host_id: str, self_n: str) -> tuple[dict, dict, list]:
    t0 = time.monotonic()
    now = time.time()
    try:
        if alias == self_n or (type(entry) is dict and entry.get("host_id") == local_host_id):
            return _peer_problem(alias, entry, nonce, t0, "identity_drift")
        enr = Enrollment(root, alias, entry)
        if enr.transport == "tailscale_ssh":
            verify_tailscale_enrollment(enr)
        import ygg_agent  # the peer scans its sessions to answer, as for `agent ls`
        rc, out = ssh_call(enr, "status_local", nonce=nonce, timeout=ygg_agent.AGENT_SSH_TIMEOUT_SECONDS)
    except V1Error as exc:
        return _peer_problem(alias, entry, nonce, t0, exc.error_code)
    except Exception:  # noqa: BLE001 - one host's fault never aborts the fan-out
        return _peer_problem(alias, entry, nonce, t0, "contract_hash_mismatch")
    if rc == 127 and not out.strip():
        return _peer_problem(alias, entry, nonce, t0, "remote_path_missing")
    if rc not in (0, 3):  # 3 is `status` answering `ok: false`
        return _peer_problem(alias, entry, nonce, t0, "contract_hash_mismatch")
    try:
        env = parse_peer_json(out)
        validate_envelope(env, "status")
        _need(env["command"] == ["status"] and env["data"] and len(env["data"]["hosts"]) == 1, "shape")
        _need(rc == 0 or not env["ok"], "exit status")
        child_hash = env["data"]["config_hash"]
        _need(RE_HEX64.fullmatch(child_hash) is not None, "config hash")
    except (ValueError, KeyError, TypeError):
        return _peer_problem(alias, entry, nonce, t0, "contract_hash_mismatch")
    ch = env["data"]["hosts"][0]
    if ch["error_code"] == "fs_root_uninitialized":  # no root, so no identity to compare
        return _peer_problem(alias, entry, nonce, t0, "fs_root_uninitialized")
    # 1. identity
    if (ch["host_id"], ch["root_id"], ch["ssh_login"]) != (entry["host_id"], entry["root_id"], entry["ssh_login"]):
        return _peer_problem(alias, entry, nonce, t0, "identity_drift")
    # 2. replay
    if ch["sample_nonce"] != nonce:
        return _peer_problem(alias, entry, nonce, t0, "nonce_mismatch", quality="stale", reach="reachable")
    child_as_of = parse_iso_utc(ch["as_of"])
    # 3. future clock
    if child_as_of - now > CLOCK_SKEW_TOLERANCE_SECONDS:
        return _peer_problem(alias, entry, nonce, t0, "future_clock_skew", quality="stale", reach="reachable")
    # 4. TTL cap
    raw_ttl = ch["ttl_seconds"]
    if raw_ttl <= 0:
        return _peer_problem(alias, entry, nonce, t0, "invalid_ttl", quality="stale", reach="reachable")
    eff = min(raw_ttl, MAX_CHILD_TTL_SECONDS)
    shown = {"version": ch["ygg_version"], "services": ch["services"], "sessions": ch["sessions_summary"],
             "leases": ch["leases_active"]}
    latency = int((time.monotonic() - t0) * 1000)
    if now - child_as_of >= eff:
        return _stale_row(alias, entry, nonce, latency, ch, raw_ttl, eff)
    # 5. the child's own envelope must also say live
    code = None
    # A peer that could not observe its dispatch answers not-ok for that alone:
    # its counts still stand, and the unknown dispatch fails this command too.
    if env["errors"] or ch["error_code"] is not None or not (env["ok"] or ch["services"]["dispatch"] == "unknown"):
        code = ch["error_code"] or (env["errors"][0]["error_code"] if env["errors"] else "ledger_unavailable")
    elif len(env["coverage"]) != 1 or env["coverage"][0]["quality"] != "live" or ch["sessions_summary"] == "unknown":
        code = "ledger_unavailable"
    if code is not None:
        # The counts are not trusted; the peer's own dispatch observation is.
        shown = {"version": ch["ygg_version"], "services": ch["services"],
                 "sessions": "unknown", "leases": "unknown"}
        return _peer_problem(alias, entry, nonce, t0, code, quality="unknown", reach="reachable",
                             as_of=ch["as_of"], ttl=raw_ttl, eff=eff, shown=shown)
    row = _row(alias, ch["host_id"], ch["root_id"], ch["ssh_login"], "reachable", ch["as_of"], raw_ttl, eff, nonce,
               latency, ch["ygg_version"], ch["services"], ch["sessions_summary"], ch["leases_active"], None)
    return row, make_coverage(alias, "live", "ok", ch["as_of"], eff), []


def _stale_row(alias, entry, nonce, latency, ch, raw_ttl, eff):
    row = _row(alias, ch["host_id"], ch["root_id"], ch["ssh_login"], "reachable", ch["as_of"], raw_ttl, eff, nonce,
               latency, ch["ygg_version"], ch["services"], ch["sessions_summary"], ch["leases_active"], None)
    return row, make_coverage(alias, "stale", "ttl_expired", ch["as_of"], eff), []


def compute_totals(pairs: list) -> dict:
    live = non_live = 0
    sessions = empty_sessions_summary()
    leases: int | str = 0
    for row, cov in pairs:
        if cov["quality"] == "live":
            live += 1
            for k in SESSION_STATES:
                sessions[k] += row["sessions_summary"][k]
            la = row["leases_active"]
            leases = "unknown" if (la == "unknown" or leases == "unknown") else leases + la
        else:
            non_live += 1
    if non_live > 0 or live == 0:
        leases = "unknown"
    return {"live_hosts": live, "non_live_hosts": non_live, "scope": "live_only",
            "sessions_summary": sessions if live else "unknown", "leases_active": leases}


def snapshot_dir(root: Path) -> Path:
    return Path(root) / "run" / "status" / "snapshots"


def validate_snapshot_doc(doc) -> None:
    _need(type(doc) is dict and set(doc) == {"schema_version", "snapshot_id", "as_of", "ttl_seconds", "config_hash",
                                             "host_filter", "totals", "hosts", "coverage"}, "snapshot keys")
    _need(doc["schema_version"] == 1 and _is_re(doc["snapshot_id"], RE_ID, 64), "snapshot id")
    validate_iso(doc["as_of"], "snapshot as_of")
    _need(_is_int(doc["ttl_seconds"], 0, 86400) and _is_re(doc["config_hash"], RE_HEX64, 64), "snapshot ttl/hash")
    _need(doc["host_filter"] == "all" or _is_re(doc["host_filter"], RE_ALIAS, 64), "snapshot filter")
    validate_totals(doc["totals"])
    _need(type(doc["hosts"]) is list and type(doc["coverage"]) is list and len(doc["hosts"]) == len(doc["coverage"])
          and len(doc["hosts"]) <= 256, "snapshot lists")
    for h, c in zip(doc["hosts"], doc["coverage"]):
        validate_host_row(h)
        validate_coverage_item(c)
        _need(c["source"] == sanitize_source(h["name"]), "snapshot alignment")


def persist_snapshot(root: Path, doc: dict, now: float) -> None:
    validate_snapshot_doc(doc)
    sdir = snapshot_dir(root)
    atomic_write_json(sdir / f"{doc['snapshot_id']}.json", doc, mode=0o644)
    try:
        for f in sdir.glob("snap-*.json"):
            if now - f.stat().st_mtime > SNAPSHOT_RETENTION_SECONDS:
                f.unlink()
    except OSError:
        pass


def load_snapshot(root: Path, snapshot_id: str) -> dict | None:
    try:
        raw = read_bytes_or_none(snapshot_dir(root) / f"{snapshot_id}.json")
        if raw is None:
            return None
        doc = parse_peer_json(raw)
        validate_snapshot_doc(doc)
        return doc if doc["snapshot_id"] == snapshot_id else None
    except (OSError, ValueError):
        return None


def _cached_pairs(doc: dict, now: float) -> list:
    pairs = []
    for row, cov in zip(doc["hosts"], doc["coverage"]):
        cov = dict(cov)
        if cov["quality"] == "live":
            try:
                age = now - parse_iso_utc(row["as_of"])
            except ValueError:
                age = float("inf")
            if 0 <= age + CLOCK_SKEW_TOLERANCE_SECONDS and age < row["effective_ttl_seconds"]:
                cov.update(quality="cached_fresh", reason="cached_fresh")
            else:
                cov.update(quality="stale", reason="ttl_expired")
        pairs.append((row, cov))
    return pairs


def _fresh_snapshot(root: Path, config_hash: str, host_filter: str, now: float) -> dict | None:
    sdir = snapshot_dir(root)
    try:
        files = sorted(sdir.glob("snap-*.json"), key=lambda p: p.stat().st_mtime, reverse=True)[:8]
    except OSError:
        return None
    for f in files:
        doc = load_snapshot(root, f.stem)
        if doc is None or doc["config_hash"] != config_hash or doc["host_filter"] != host_filter:
            continue
        try:
            age = now - parse_iso_utc(doc["as_of"])
        except ValueError:
            continue
        if 0 <= age < doc["ttl_seconds"]:
            return doc
    return None


def _emit_status(pairs: list, snapshot_id: str, config_hash: str, errors: list, now_iso: str, as_json: bool,
                 ok_allowed: bool = True) -> int:
    pairs = sorted(pairs, key=lambda p: p[0]["name"])
    totals = compute_totals(pairs)
    # Uncounted leases do not fail the command; a dispatch nobody could observe does.
    ok = (ok_allowed and totals["non_live_hosts"] == 0 and totals["live_hosts"] > 0 and not errors
          and all(row["services"]["dispatch"] != "unknown" for row, _ in pairs))
    data = {"snapshot_id": snapshot_id, "config_hash": config_hash, "totals": totals, "hosts": [p[0] for p in pairs]}
    if as_json:
        emit(make_envelope(["status"], ok, data, [p[1] for p in pairs], errors, "status", as_of=now_iso), "status")
    else:
        def counted(s):
            return s if s == "unknown" else ",".join("%s:%d" % (k, s[k]) for k in SESSION_STATES if s[k]) or "none"

        print("ygg status: live=%d non_live=%d sessions=%s leases=%s" % (
            totals["live_hosts"], totals["non_live_hosts"], counted(totals["sessions_summary"]),
            totals["leases_active"]))
        for row, cov in pairs:
            print("  %s: %s (%s) dispatch=%s sessions=%s" % (
                row["name"], row["reachability"], cov["quality"], row["services"]["dispatch"],
                counted(row["sessions_summary"])))
    return 0 if ok else 3


def cmd_status(args: dict) -> int:
    as_json = bool(args.get("json"))
    local_only, refresh = bool(args.get("local")), bool(args.get("refresh"))
    host_filter = args.get("host") or "all"
    snapshot_req = args.get("snapshot")
    nonce = args.get("nonce") or uuid.uuid4().hex
    if not _is_re(nonce, RE_ID, 64):
        raise UsageError("--nonce must match [A-Za-z0-9_-]{1,64}")
    if host_filter != "all" and not _is_re(host_filter, RE_ALIAS, 64):
        raise UsageError("--host must be an enrolled alias or 'all'")
    if snapshot_req is not None and not _is_re(snapshot_req, RE_ID, 64):
        raise UsageError("--snapshot takes a snapshot id")
    if local_only and (args.get("host") or snapshot_req):
        raise UsageError("--local cannot be combined with --host or --snapshot")
    root = resolve_ygg_root(args.get("root"))
    now = time.time()
    now_iso = utc_now_iso(now)

    if snapshot_req:
        doc = load_snapshot(root, snapshot_req)
        if doc is None:
            raise V1Error("not_found")
        pairs = [(r, dict(c, quality="cached_historical", reason="cached_historical"))
                 for r, c in zip(doc["hosts"], doc["coverage"])]
        return _emit_status(pairs, doc["snapshot_id"], doc["config_hash"], [], now_iso, as_json, ok_allowed=False)

    hosts_doc, _, config_hash = read_fleet_views(root)
    self_n = self_name(hosts_doc)
    snap_id = "snap-" + uuid.uuid4().hex[:16]

    def retain(pairs, filt):
        persist_snapshot(root, {
            "schema_version": 1, "snapshot_id": snap_id, "as_of": now_iso, "ttl_seconds": SNAPSHOT_TTL_SECONDS,
            "config_hash": config_hash, "host_filter": filt, "totals": compute_totals(pairs),
            "hosts": [p[0] for p in pairs], "coverage": [p[1] for p in pairs]}, now)

    if local_only:
        row, cov, errs = _local_row(root, self_n, nonce, now)
        retain([(row, cov)], "local")
        return _emit_status([(row, cov)], snap_id, config_hash, errs, now_iso, as_json)

    enrolled = hosts_doc.get("hosts") if type(hosts_doc.get("hosts")) is dict else {}
    if host_filter not in ("all", self_n) and host_filter not in enrolled:
        raise V1Error("not_found", source=host_filter)

    if not refresh:
        cached = _fresh_snapshot(root, config_hash, host_filter, now)
        # A healthy answer is always asked again: a cached one cannot claim
        # `live`, so replaying it would fail a healthy fleet. The same goes for
        # a peer's live dispatch, whose timer may have been stopped since.
        if (cached is not None and any(c["quality"] != "live" for c in cached["coverage"])
                and not any(h["name"] != self_n and h["services"]["dispatch"] == "live" for h in cached["hosts"])):
            pairs = _cached_pairs(cached, now)
            for row, _ in pairs:
                if row["name"] == self_n:  # cheap enough to observe every time
                    row["services"] = dict(row["services"], dispatch=dispatch_state())
            return _emit_status(pairs, cached["snapshot_id"], config_hash, [], now_iso, as_json, ok_allowed=False)

    pairs: list = []
    errors: list = []
    local_doc = read_root_json(root) or {}
    if host_filter in ("all", self_n):
        row, cov, errs = _local_row(root, self_n, nonce, now)
        pairs.append((row, cov))
        errors.extend(errs)
    targets = []
    for a, e in enrolled.items():
        if host_filter not in ("all", a) or not _is_re(a, RE_ALIAS, 64):
            continue
        if a == self_n or (type(e) is dict and e.get("host_id") == local_doc.get("host_id")):
            # An entry that claims to be this very host is never probed, never
            # given a row of its own, and cannot lend its quality to anyone.
            errors.append(make_error_record(a, "identity_drift"))
            continue
        targets.append((a, e))
    if targets:
        with concurrent.futures.ThreadPoolExecutor(max_workers=min(8, len(targets))) as pool:
            futs = {pool.submit(_probe_peer, root, a, e, uuid.uuid4().hex, local_doc.get("host_id"), self_n): (a, e)
                    for a, e in targets}
            for fut in concurrent.futures.as_completed(futs):
                alias, entry = futs[fut]
                try:
                    r, c, errs = fut.result()
                except Exception:  # noqa: BLE001
                    r, c, errs = _peer_problem(alias, entry if type(entry) is dict else {}, nonce, time.monotonic(),
                                               "contract_hash_mismatch")
                pairs.append((r, c))
                errors.extend(errs)
    pairs.sort(key=lambda p: p[0]["name"])
    retain(pairs, host_filter)
    return _emit_status(pairs, snap_id, config_hash, errors, now_iso, as_json)
