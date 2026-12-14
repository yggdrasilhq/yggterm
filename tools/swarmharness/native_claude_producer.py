# tools/swarmharness/native_claude_producer.py
"""Qualified native auth/quota acquisition producer for Claude Code CLI."""
from __future__ import annotations

from collections.abc import Callable, Mapping
from datetime import datetime
import hashlib
import hmac
import json
import math
import os
import re
import stat
import time
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

try:
    from .native_auth_observation import (
        TrustedAcquisitionLog,
        _is_nonempty_str,
        _is_pos_num,
        _parse_utc_rfc3339_epoch,
        register_instance,
        resolve_executable_identity,
    )
except ImportError:  # pragma: no cover - direct module import fallback
    from native_auth_observation import (
        TrustedAcquisitionLog,
        _is_nonempty_str,
        _is_pos_num,
        _parse_utc_rfc3339_epoch,
        register_instance,
        resolve_executable_identity,
    )

CLAUDE_PRODUCER_CODE = "claude_native"
CLAUDE_SOURCE = "claude_native_usage"
CLAUDE_GROUP = "claude-default"
CLAUDE_PLAN = "subscription"
CLAUDE_CREDENTIAL_FILENAMES: frozenset[str] = frozenset({
    ".credentials.json",
    "credentials.json",
})

# argv[1:] of the three bracket calls; argv[0] is always the DECLARED absolute
# executable, never ``claude`` resolved through PATH.
_AUTH_STATUS_ARGS = ("auth", "status")
_USAGE_ARGS = ("-p", "/usage", "--output-format", "json")
_MAX_RESET_HORIZON_S = 8 * 86400

_MONTHS: dict[str, int] = {
    "Jan": 1, "Feb": 2, "Mar": 3, "Apr": 4, "May": 5, "Jun": 6,
    "Jul": 7, "Aug": 8, "Sep": 9, "Oct": 10, "Nov": 11, "Dec": 12,
}

# Later CLI releases print a progress note between the percentage and the reset
# ("2h 5m of 5h", "day 2 of 7") and drop the minutes of an on-the-hour reset ("9am").
# The note is informational and never feeds a number; it is bounded and cannot hold
# another separator, so it cannot carry a second percentage or reset.
_PROGRESS = r"(?: \u00b7 [0-9a-z ]{1,24} of [0-9a-z]{1,8})?"
_RESET = r" \u00b7 resets ([A-Z][a-z]{2}) (\d{1,2}), (\d{1,2})(?::(\d{2}))?(am|pm) \(([^()\s]+)\)$"
_SESSION_LINE_RE = re.compile(r"^Current session: (\d{1,3})% used" + _PROGRESS + _RESET)
_WEEKLY_LINE_RE = re.compile(r"^Current week \(all models\): (\d{1,3})% used" + _PROGRESS + _RESET)
_CURRENT_LINE_RE = re.compile(r"^Current\b")
# A window that has not been opened yet prints no reset at all, and only at exactly
# 0%. It cannot reset later than one window length after first use, so that bound is
# its reset; any other figure without a reset still rejects.
_UNOPENED_WINDOWS = {"Current session: 0% used": ("five_hour", 5 * 3600),
                     "Current week (all models): 0% used": ("weekly", 7 * 86400)}


class ClaudeProducerHold(RuntimeError):
    """Raised when native Claude acquisition cannot establish a valid identity/report."""


def _snapshot_credential_metadata(
    config_dir: str,
) -> tuple[tuple[int, int, int], dict[str, tuple[int, int, int, int, int, int]]]:
    """Capture the config dir's identity and the credential files' lstat metadata
    without reading contents. The directory's own timestamps are NOT compared: the
    CLI rewrites its state file in that directory on every run, so they move on every
    real bracket. A credential file added and removed inside one bracket is therefore
    invisible; that needs the controller's own UID and is out of scope (C12)."""
    try:
        dir_st = os.lstat(config_dir)
    except OSError:
        raise ClaudeProducerHold("credential_config_dir_unavailable") from None
    if stat.S_ISLNK(dir_st.st_mode):
        raise ClaudeProducerHold("credential_symlink_not_allowed")
    if not stat.S_ISDIR(dir_st.st_mode):
        raise ClaudeProducerHold("credential_config_dir_not_dir")
    dir_meta = (stat.S_IFMT(dir_st.st_mode), dir_st.st_dev, dir_st.st_ino)
    files: dict[str, tuple[int, int, int, int, int, int]] = {}
    for name in sorted(CLAUDE_CREDENTIAL_FILENAMES):
        path = os.path.join(config_dir, name)
        try:
            st = os.lstat(path)
        except FileNotFoundError:
            continue
        except OSError:
            raise ClaudeProducerHold("credential_lstat_failed") from None
        if stat.S_ISLNK(st.st_mode):
            raise ClaudeProducerHold("credential_symlink_not_allowed")
        if not stat.S_ISREG(st.st_mode):
            raise ClaudeProducerHold("credential_non_regular_file")
        files[name] = (
            stat.S_IFMT(st.st_mode),
            st.st_dev,
            st.st_ino,
            st.st_size,
            st.st_mtime_ns,
            st.st_ctime_ns,
        )
    return dir_meta, files


def claude_account_fingerprint(org_id: str, email: str) -> str:
    """Return a domain-separated SHA-256 hex digest over canonical (orgId, email)."""
    if not _is_nonempty_str(org_id) or not _is_nonempty_str(email):
        raise ValueError("org_id and email must be non-empty unpadded strings")
    canonical = json.dumps(
        {"domain": "claude-account-v1", "orgId": org_id, "email": email},
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
        ensure_ascii=True,
    ).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def _no_duplicate_keys_pairs_hook(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj: dict[str, Any] = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError("claude:duplicate_key")
        obj[key] = value
    return obj


def _parse_json_stdout(rc: int, stdout_bytes: bytes) -> dict[str, Any] | None:
    if type(rc) is not int or rc != 0 or not isinstance(stdout_bytes, (bytes, bytearray)):
        return None
    try:
        decoded = bytes(stdout_bytes).decode("utf-8")
        obj = json.loads(decoded, object_pairs_hook=_no_duplicate_keys_pairs_hook)
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
        return None
    return obj if isinstance(obj, dict) else None


def _parse_auth_status(
    rc: int,
    stdout_bytes: bytes,
    now: float | int,
    *,
    expected_config_dir: str,
) -> tuple[str, dict[str, Any] | None]:
    data = _parse_json_stdout(rc, stdout_bytes)
    if data is None:
        return "unknown", None
    logged_in = data.get("loggedIn")
    if logged_in is False:
        return "unavailable", None
    if logged_in is not True:
        return "unknown", None
    if data.get("apiProvider") != "firstParty" or data.get("authMethod") != "claude.ai":
        return "unknown", None
    config_dir = data.get("configDirectory")
    if not _is_nonempty_str(config_dir) or config_dir != expected_config_dir:
        return "unknown", None
    org_id = data.get("orgId")
    email = data.get("email")
    plan_tier = data.get("planTier")
    if not (_is_nonempty_str(org_id) and _is_nonempty_str(email) and _is_nonempty_str(plan_tier)):
        return "unknown", None
    login_expires_raw = data.get("loginExpiresAt")
    expires_epoch = _parse_utc_rfc3339_epoch(login_expires_raw)
    if expires_epoch is None:
        return "unknown", None
    identity: dict[str, Any] = {
        "orgId": org_id,
        "email": email,
        "planTier": plan_tier,
        "configDirectory": config_dir,
        "loginExpiresAt": login_expires_raw,
        "login_expires_at": expires_epoch,
    }
    if expires_epoch <= now:
        return "unavailable", identity
    return "valid", identity


def _resolve_reset_epoch(
    mon_str: str,
    day_str: str,
    hour_str: str,
    min_str: str,
    ampm: str,
    tz_name: str,
    acquired_at: float | int,
) -> int | None:
    month = _MONTHS.get(mon_str)
    if month is None:
        return None
    day = int(day_str)
    hour12 = int(hour_str)
    minute = int(min_str)
    if not (1 <= hour12 <= 12) or not (0 <= minute <= 59):
        return None
    hour24 = (hour12 % 12) + (12 if ampm == "pm" else 0)
    try:
        tz = ZoneInfo(tz_name)
    except (ZoneInfoNotFoundError, ValueError, KeyError):
        return None
    acq_dt = datetime.fromtimestamp(acquired_at, tz=tz)
    candidates: list[int] = []
    for year in (acq_dt.year, acq_dt.year + 1):
        for fold in (0, 1):
            try:
                dt = datetime(year, month, day, hour24, minute, fold=fold, tzinfo=tz)
            except ValueError:
                continue
            epoch = int(dt.timestamp())
            rt = datetime.fromtimestamp(epoch, tz=tz)
            if (rt.year, rt.month, rt.day, rt.hour, rt.minute) != (
                year,
                month,
                day,
                hour24,
                minute,
            ):
                continue
            if epoch > acquired_at:
                candidates.append(epoch)
    if not candidates:
        return None
    chosen = min(candidates)
    if chosen - acquired_at > _MAX_RESET_HORIZON_S:
        return None
    return chosen


def _parse_window_match(match: re.Match[str], acquired_at: float | int) -> dict[str, Any] | None:
    pct_str, mon_str, day_str, hour_str, min_str, ampm, tz_name = match.groups()
    min_str = "00" if min_str is None else min_str
    pct = int(pct_str)
    if not 0 <= pct <= 100:
        return None
    reset_epoch = _resolve_reset_epoch(
        mon_str, day_str, hour_str, min_str, ampm, tz_name, acquired_at
    )
    if reset_epoch is None:
        return None
    return {
        "used_percent": pct,
        "remaining_fraction": (100 - pct) / 100.0,
        "reset_at": reset_epoch,
    }


def parse_claude_usage_windows(
    result_text: str, acquired_at: float | int
) -> dict[str, dict[str, Any]] | None:
    """Strictly parse the two Claude /usage lines into five_hour and weekly windows."""
    if not isinstance(result_text, str) or not result_text or not _is_pos_num(acquired_at):
        return None
    windows: dict[str, dict[str, Any]] = {}
    for line in result_text.splitlines():
        if not (_CURRENT_LINE_RE.match(line.lstrip()) or "% used" in line or "\u00b7 resets " in line):
            continue
        if line in _UNOPENED_WINDOWS:
            name, length_s = _UNOPENED_WINDOWS[line]
            if name in windows:
                return None
            windows[name] = {"used_percent": 0, "remaining_fraction": 1.0,
                             "reset_at": int(acquired_at) + length_s}
            continue
        session_m = _SESSION_LINE_RE.fullmatch(line)
        if session_m is not None:
            if "five_hour" in windows:
                return None
            parsed = _parse_window_match(session_m, acquired_at)
            if parsed is None:
                return None
            windows["five_hour"] = parsed
            continue
        weekly_m = _WEEKLY_LINE_RE.fullmatch(line)
        if weekly_m is not None:
            if "weekly" in windows:
                return None
            parsed = _parse_window_match(weekly_m, acquired_at)
            if parsed is None:
                return None
            windows["weekly"] = parsed
            continue
        return None
    if "five_hour" not in windows or "weekly" not in windows:
        return None
    return windows


def _parse_usage_response(
    rc: int, stdout_bytes: bytes, acquired_at: float | int
) -> dict[str, dict[str, Any]] | None:
    data = _parse_json_stdout(rc, stdout_bytes)
    if data is None:
        return None
    if data.get("type") != "result" or data.get("is_error") is not False:
        return None
    num_turns = data.get("num_turns")
    if type(num_turns) is not int or num_turns != 0:
        return None
    cost = data.get("total_cost_usd")
    if type(cost) not in (int, float) or isinstance(cost, bool) or not math.isfinite(cost) or cost != 0:
        return None
    if "cost" in data and data["cost"] != 0:
        return None
    result_text = data.get("result")
    if not isinstance(result_text, str):
        return None
    return parse_claude_usage_windows(result_text, acquired_at)


class NativeClaudeProducer:
    """Bracketed native Claude producer backed by an injected CLI runner and log."""

    def __init__(
        self,
        *,
        runner: Callable[[list[str], dict[str, str]], tuple[int, bytes]],
        config_dir: str,
        acquisition_log: TrustedAcquisitionLog,
        clock: Callable[[], float | int] = time.time,
        expected_fingerprints: Mapping[str, str] | None = None,
        base_env: Mapping[str, str] | None = None,
        executable: str | None = None,
    ) -> None:
        if not callable(runner):
            raise ValueError("runner must be callable")
        if not _is_nonempty_str(config_dir):
            raise ValueError("config_dir must be a non-empty unpadded string")
        if not isinstance(acquisition_log, TrustedAcquisitionLog):
            raise ValueError("acquisition_log must be a TrustedAcquisitionLog")
        if not callable(clock):
            raise ValueError("clock must be callable")
        self._runner = runner
        self._config_dir = config_dir
        self.acquisition_log = acquisition_log
        self.instance_id = register_instance(self)
        self._clock = clock
        self._expected_fingerprints = (
            dict(expected_fingerprints) if expected_fingerprints is not None else None
        )
        self._base_env = dict(base_env) if base_env is not None else {}
        if executable is not None and not (_is_nonempty_str(executable) and os.path.isabs(executable)):
            raise ValueError("executable must be an absolute path")
        self._executable = executable

    def executable_identity(self) -> dict[str, Any] | None:
        """The declared native CLI this producer observes with, as ``{path, dev,
        inode}`` after realpath resolution; ``None`` when none is declared or it
        cannot be resolved. Every bracket call runs this file, and a launch must
        run the same file (device and inode) to use the observed credentials."""
        return resolve_executable_identity(self._executable)

    def _require_same_executable(self, sealed: Mapping[str, Any]) -> None:
        """The declared file must still be the one the bracket started with."""
        if self.executable_identity() != dict(sealed):
            raise ClaudeProducerHold("executable_changed_during_bracket")

    def _argv(self, args: tuple[str, ...]) -> list[str]:
        assert self._executable is not None
        return [self._executable, *args]

    def credential_context(self) -> dict[str, str]:
        """The credential-bearing environment this producer observes with: its
        pinned config directory and every CLAUDE_*/ANTHROPIC_* key it passes. A
        launch must carry exactly this context to use the observed credentials."""
        return {k: v for k, v in self._build_env().items()
                if k.startswith(("CLAUDE_", "ANTHROPIC_"))}

    def _build_env(self) -> dict[str, str]:
        env = dict(self._base_env)
        env["CLAUDE_CONFIG_DIR"] = self._config_dir
        return env

    def _call_runner(
        self, argv: list[str], env: dict[str, str], *, stage: str
    ) -> tuple[int, bytes]:
        exit_code: int | None = None
        interrupted = False
        failed = False
        result: Any = None
        try:
            result = self._runner(list(argv), dict(env))
        except SystemExit as exc:
            code = exc.code
            if type(code) is int and 0 <= code <= 255:
                exit_code = code
            else:
                exit_code = 1
        except KeyboardInterrupt:
            interrupted = True
        except BaseException:
            failed = True
        if interrupted:
            raise KeyboardInterrupt() from None
        if exit_code is not None:
            raise SystemExit(exit_code) from None
        if failed:
            raise ClaudeProducerHold(f"runner_failed:{stage}") from None
        if not isinstance(result, tuple) or len(result) != 2:
            raise ClaudeProducerHold(f"runner_invalid_result:{stage}")
        return result

    def _build_envelope(
        self,
        binding: Mapping[str, Any],
        *,
        account_fp: str,
        observed_at: float | int,
        acquired_at: float | int,
        payload: dict[str, Any],
        activation: Mapping[str, Any] | None,
        log: TrustedAcquisitionLog,
        login_expires_at: int | None = None,
        executable: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        prov: dict[str, Any] = {
            "producer_code": CLAUDE_PRODUCER_CODE,
            "source": CLAUDE_SOURCE,
            "observed_at": observed_at,
            "scope": "account",
            "status_only": False,
            "billing_tier": CLAUDE_PLAN,
            "group": CLAUDE_GROUP,
            "account_id": binding["account_id"],
            "host_id": binding["host_id"],
            "pool_id": binding["pool_id"],
            "account_fingerprint": account_fp,
        }
        if login_expires_at is not None:
            prov["login_expires_at"] = login_expires_at
        if activation is not None:
            rec = log.append(
                nonce=activation["challenge"],
                payload=payload,
                acquired_at=acquired_at,
                observed_at=observed_at,
                binding_id=binding["binding_id"],
                account_fingerprint=account_fp,
                executable=executable,
            )
            prov["lease_id"] = activation["lease_id"]
            prov["lease_expires_at"] = activation["expires_at"]
            prov["challenge"] = activation["challenge"]
            prov["acquired_at"] = acquired_at
            prov["acquisition_id"] = rec["acquisition_id"]
        return {
            "identity": dict(binding),
            "provenance": prov,
            "payload": payload,
        }

    def acquire(
        self,
        binding: Mapping[str, Any],
        *,
        activation: Mapping[str, Any] | None = None,
        acquisition_log: TrustedAcquisitionLog | None = None,
    ) -> dict[str, Any]:
        """Execute auth_status() -> usage() -> auth_status() bracket and return envelope."""
        if binding.get("harness") != "claude" or binding.get("provider") != "anthropic":
            raise ValueError("claude producer requires harness='claude' and provider='anthropic'")
        log = self.acquisition_log if acquisition_log is None else acquisition_log
        if not isinstance(log, TrustedAcquisitionLog):
            raise ValueError("acquisition_log must be a TrustedAcquisitionLog")

        if self._executable is None:
            raise ClaudeProducerHold("executable_undeclared")
        exe_id = self.executable_identity()
        if exe_id is None:
            raise ClaudeProducerHold("executable_unresolved")
        env = self._build_env()
        pre_cred_snap = _snapshot_credential_metadata(self._config_dir)
        pre_rc, pre_out = self._call_runner(self._argv(_AUTH_STATUS_ARGS), env, stage="pre_status")
        pre_now = self._clock()
        if not _is_pos_num(pre_now):
            raise ClaudeProducerHold("invalid clock sample")
        pre_state, pre_id = _parse_auth_status(
            pre_rc, pre_out, pre_now, expected_config_dir=self._config_dir
        )
        if pre_state != "valid" or pre_id is None:
            if pre_state == "unavailable" and pre_id is not None:
                post_cred_snap = _snapshot_credential_metadata(self._config_dir)
                if post_cred_snap != pre_cred_snap:
                    raise ClaudeProducerHold("credential_changed_during_bracket")
                self._require_same_executable(exe_id)
                account_fp = claude_account_fingerprint(pre_id["orgId"], pre_id["email"])
                payload = {
                    "ok": False,
                    "auth": "unavailable",
                    "group": CLAUDE_GROUP,
                    "billing_tier": CLAUDE_PLAN,
                }
                return self._build_envelope(
                    binding,
                    account_fp=account_fp,
                    observed_at=pre_now,
                    acquired_at=pre_now,
                    payload=payload,
                    activation=activation,
                    log=log,
                    login_expires_at=pre_id["login_expires_at"],
                    executable=exe_id,
                )
            raise ClaudeProducerHold(f"pre-status hold: {pre_state}")

        usage_rc, usage_out = self._call_runner(self._argv(_USAGE_ARGS), env, stage="usage")
        acquired_at = self._clock()
        if not _is_pos_num(acquired_at):
            raise ClaudeProducerHold("invalid clock sample after usage")
        observed_at = acquired_at

        post_rc, post_out = self._call_runner(self._argv(_AUTH_STATUS_ARGS), env, stage="post_status")
        post_cred_snap = _snapshot_credential_metadata(self._config_dir)
        if post_cred_snap != pre_cred_snap:
            raise ClaudeProducerHold("credential_changed_during_bracket")
        self._require_same_executable(exe_id)
        post_now = self._clock()
        if not _is_pos_num(post_now):
            raise ClaudeProducerHold("invalid clock sample after post-status")
        post_state, post_id = _parse_auth_status(
            post_rc, post_out, post_now, expected_config_dir=self._config_dir
        )
        if post_id is None or post_id != pre_id:
            raise ClaudeProducerHold("bracket identity mismatch or post-status unreadable")

        account_fp = claude_account_fingerprint(pre_id["orgId"], pre_id["email"])
        if self._expected_fingerprints is not None:
            expected_fp = self._expected_fingerprints.get(binding["account_id"])
            if expected_fp is None or not hmac.compare_digest(expected_fp, account_fp):
                raise ClaudeProducerHold("account_fingerprint mismatch")

        if post_state != "valid":
            payload = {
                "ok": False,
                "auth": post_state,
                "group": CLAUDE_GROUP,
                "billing_tier": CLAUDE_PLAN,
            }
            return self._build_envelope(
                binding,
                account_fp=account_fp,
                observed_at=observed_at,
                acquired_at=acquired_at,
                payload=payload,
                activation=activation,
                log=log,
                login_expires_at=pre_id["login_expires_at"],
                executable=exe_id,
            )

        windows = _parse_usage_response(usage_rc, usage_out, acquired_at)
        if windows is None:
            payload = {
                "ok": False,
                "auth": "unknown",
                "group": CLAUDE_GROUP,
                "billing_tier": CLAUDE_PLAN,
            }
            return self._build_envelope(
                binding,
                account_fp=account_fp,
                observed_at=observed_at,
                acquired_at=acquired_at,
                payload=payload,
                activation=activation,
                log=log,
                login_expires_at=pre_id["login_expires_at"],
                executable=exe_id,
            )

        payload = {
            "ok": True,
            "auth": "valid",
            "group": CLAUDE_GROUP,
            "billing_tier": CLAUDE_PLAN,
            "windows": windows,
        }
        return self._build_envelope(
            binding,
            account_fp=account_fp,
            observed_at=observed_at,
            acquired_at=acquired_at,
            payload=payload,
            activation=activation,
            log=log,
            login_expires_at=pre_id["login_expires_at"],
            executable=exe_id,
        )
