# tools/swarmharness/native_codex_producer.py
"""Qualified native auth/quota acquisition producer for the Codex CLI.

The Codex counterpart of ``native_claude_producer``. It observes the sign-in held
in ONE controller-pinned ``CODEX_HOME`` through the CLI's own ``codex app-server``
(stdio JSON-RPC), in one bracket:

    account/read (no token refresh) -> account/rateLimits/read -> account/read

sent one request at a time by the injected runner, with the ``lstat`` metadata of
the credential file taken before the server starts and after it exits. Identity
must be the same ChatGPT sign-in on both sides of the quota read; a changed
credential file, a different identity or an unreadable reply holds. The producer
never reads a credential file, never refreshes a token and never contacts a
provider itself: every byte it judges came from the CLI.

The emitted envelope uses the existing ``codex_native`` contract of
``native_auth_observation`` (source ``codex_native_status``), so the observation
layer, the lease authority and the runner treat it exactly as they treat the
Claude producer's evidence.
"""
from __future__ import annotations

from collections.abc import Callable, Mapping
import hashlib
import hmac
import json
import os
import stat
import time
from typing import Any

try:
    from .native_auth_observation import (
        TrustedAcquisitionLog,
        _is_nonempty_str,
        _is_pos_num,
        register_instance,
        resolve_executable_identity,
    )
except ImportError:  # pragma: no cover - direct module import fallback
    from native_auth_observation import (
        TrustedAcquisitionLog,
        _is_nonempty_str,
        _is_pos_num,
        register_instance,
        resolve_executable_identity,
    )

CODEX_PRODUCER_CODE = "codex_native"
CODEX_SOURCE = "codex_native_status"
CODEX_GROUP = "codex-default"
CODEX_PLAN = "subscription"
CODEX_PROVIDER = "openai"
# The file-store credential of a Codex sign-in. A keyring-backed sign-in has none
# here; the identity bracket still holds for it.
CODEX_CREDENTIAL_FILENAMES: frozenset[str] = frozenset({"auth.json"})
CODEX_CREDENTIAL_PREFIXES = ("CODEX_", "OPENAI_")

_APP_SERVER_ARGS = ("app-server",)
_ACCOUNT_BEFORE, _RATE_LIMITS, _ACCOUNT_AFTER = 2, 3, 4
_REQUESTS: tuple[dict[str, Any], ...] = (
    {"id": 1, "method": "initialize",
     "params": {"clientInfo": {"name": "ygg-managed", "version": "1"}}},
    {"method": "initialized"},
    {"id": _ACCOUNT_BEFORE, "method": "account/read", "params": {"refreshToken": False}},
    {"id": _RATE_LIMITS, "method": "account/rateLimits/read"},
    {"id": _ACCOUNT_AFTER, "method": "account/read", "params": {"refreshToken": False}},
)
_WINDOWS = ("primary", "secondary")


class CodexProducerHold(RuntimeError):
    """Raised when native Codex acquisition cannot establish a valid identity/report."""


def _snapshot_credential_metadata(
    codex_home: str,
) -> tuple[tuple[int, int, int], dict[str, tuple[int, int, int, int, int, int]]]:
    """The identity of the pinned home (type, device, inode) and the full ``lstat``
    metadata of every credential file in it. Contents are never read. The home's
    own timestamps are NOT compared: the CLI writes its state and logs beside the
    credential on every run, so they move in every healthy bracket."""
    try:
        home_st = os.lstat(codex_home)
    except OSError:
        raise CodexProducerHold("credential_config_dir_unavailable") from None
    if stat.S_ISLNK(home_st.st_mode):
        raise CodexProducerHold("credential_symlink_not_allowed")
    if not stat.S_ISDIR(home_st.st_mode):
        raise CodexProducerHold("credential_config_dir_not_dir")
    files: dict[str, tuple[int, int, int, int, int, int]] = {}
    for name in sorted(CODEX_CREDENTIAL_FILENAMES):
        try:
            st = os.lstat(os.path.join(codex_home, name))
        except FileNotFoundError:
            continue
        except OSError:
            raise CodexProducerHold("credential_lstat_failed") from None
        if stat.S_ISLNK(st.st_mode):
            raise CodexProducerHold("credential_symlink_not_allowed")
        if not stat.S_ISREG(st.st_mode):
            raise CodexProducerHold("credential_non_regular_file")
        files[name] = (stat.S_IFMT(st.st_mode), st.st_dev, st.st_ino, st.st_size,
                       st.st_mtime_ns, st.st_ctime_ns)
    return (stat.S_IFMT(home_st.st_mode), home_st.st_dev, home_st.st_ino), files


def codex_account_fingerprint(email: str) -> str:
    """Domain-separated SHA-256 hex digest of the ChatGPT sign-in's email, the
    identity ``account/read`` reports. The enrolled ``account_fingerprints`` hold it."""
    if not _is_nonempty_str(email):
        raise ValueError("email must be a non-empty unpadded string")
    canonical = json.dumps({"domain": "codex-account-v1", "email": email},
                           sort_keys=True, separators=(",", ":"), allow_nan=False,
                           ensure_ascii=True).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def _no_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj: dict[str, Any] = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError("codex:duplicate_key")
        obj[key] = value
    return obj


def parse_app_server_replies(stdout_bytes: bytes) -> dict[int, dict[str, Any]] | None:
    """``{id: reply}`` for every response line (an object with an integer ``id`` and
    no ``method``). Notifications and server requests are skipped; a line that is
    not JSON, a duplicate key or a second reply to one id makes the whole read
    unusable (None)."""
    if not isinstance(stdout_bytes, (bytes, bytearray)):
        return None
    try:
        lines = bytes(stdout_bytes).decode("utf-8").splitlines()
    except UnicodeDecodeError:
        return None
    replies: dict[int, dict[str, Any]] = {}
    for line in lines:
        if not line.strip():
            continue
        try:
            msg = json.loads(line, object_pairs_hook=_no_duplicate_keys)
        except ValueError:
            return None
        if not isinstance(msg, dict) or "method" in msg:
            continue
        rid = msg.get("id")
        if type(rid) is not int:
            continue
        if rid in replies:
            return None
        replies[rid] = msg
    return replies


def _parse_account(reply: Any) -> tuple[str, dict[str, str] | None]:
    """``("valid", identity)`` for a ChatGPT sign-in, ``("unavailable", None)`` when
    the home holds no sign-in, ``("unknown", None)`` for anything else (an error,
    an API key or another provider: nothing a subscription quota describes)."""
    result = reply.get("result") if isinstance(reply, dict) else None
    if not isinstance(result, dict):
        return "unknown", None
    account = result.get("account")
    if account is None:
        return ("unavailable", None) if result.get("requiresOpenaiAuth") is True else ("unknown", None)
    if not isinstance(account, dict) or account.get("type") != "chatgpt":
        return "unknown", None
    email, plan = account.get("email"), account.get("planType")
    if not (_is_nonempty_str(email) and _is_nonempty_str(plan)):
        return "unknown", None
    return "valid", {"email": email, "planType": plan}


def _parse_window(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    used, resets = raw.get("usedPercent"), raw.get("resetsAt")
    if type(used) is not int or not 0 <= used <= 100:
        return None
    if type(resets) is not int or resets <= 0:
        return None
    return {"used_percent": used, "reset_at": resets}


def parse_codex_rate_limits(reply: Any) -> dict[str, Any] | None:
    """The quota part of the payload from an ``account/rateLimits/read`` reply:
    both windows (``primary`` and ``secondary``, each with a percentage and an epoch
    reset) and the backend's own verdicts when it states them. None when the reply
    is an error or a window is missing or malformed: an unbounded window is no
    observation."""
    result = reply.get("result") if isinstance(reply, dict) else None
    limits = result.get("rateLimits") if isinstance(result, dict) else None
    if not isinstance(limits, dict):
        return None
    windows = {}
    for name in _WINDOWS:
        parsed = _parse_window(limits.get(name))
        if parsed is None:
            return None
        windows[name] = parsed
    out: dict[str, Any] = {"windows": windows}
    allowed = result.get("ordinaryUsageAllowed")
    reached = limits.get("rateLimitReachedType")
    if reached is not None and not _is_nonempty_str(reached):
        return None
    # The observation layer reads the two verdicts as a pair: both stated, or both
    # left to the percentages. A reached limit is always stated.
    if type(allowed) is bool:
        out["allowed"] = allowed
        out["limit_reached"] = reached is not None
    elif reached is not None:
        out["limit_reached"] = True
    return out


class NativeCodexProducer:
    """Bracketed native Codex producer backed by an injected app-server runner and log.

    ``runner(argv, env, requests) -> stdout bytes`` starts ``argv``, writes each
    request as one JSON line, waits for the reply to every request that carries an
    ``id`` before writing the next, and returns the stdout it read; it raises on a
    timeout, an early exit or an oversized reply."""

    def __init__(
        self,
        *,
        runner: Callable[[list[str], dict[str, str], list[dict[str, Any]]], bytes],
        codex_home: str,
        acquisition_log: TrustedAcquisitionLog,
        clock: Callable[[], float | int] = time.time,
        expected_fingerprints: Mapping[str, str] | None = None,
        base_env: Mapping[str, str] | None = None,
        executable: str | None = None,
    ) -> None:
        if not callable(runner):
            raise ValueError("runner must be callable")
        if not _is_nonempty_str(codex_home) or not os.path.isabs(codex_home):
            raise ValueError("codex_home must be an absolute path")
        if not isinstance(acquisition_log, TrustedAcquisitionLog):
            raise ValueError("acquisition_log must be a TrustedAcquisitionLog")
        if not callable(clock):
            raise ValueError("clock must be callable")
        if executable is not None and not (_is_nonempty_str(executable) and os.path.isabs(executable)):
            raise ValueError("executable must be an absolute path")
        self._runner = runner
        self._codex_home = codex_home
        self.acquisition_log = acquisition_log
        self.instance_id = register_instance(self)
        self._clock = clock
        self._expected_fingerprints = (
            dict(expected_fingerprints) if expected_fingerprints is not None else None)
        self._base_env = dict(base_env) if base_env is not None else {}
        self._executable = executable

    @property
    def codex_home(self) -> str:
        return self._codex_home

    def executable_identity(self) -> dict[str, Any] | None:
        """The declared CLI as ``{path, dev, inode}``; a launch must run this file."""
        return resolve_executable_identity(self._executable)

    def credential_context(self) -> dict[str, str]:
        """The credential-bearing environment this producer observes with: the pinned
        ``CODEX_HOME`` and every ``CODEX_*``/``OPENAI_*`` key it passes. A launch must
        carry exactly this context to use the observed sign-in."""
        return {k: v for k, v in self._build_env().items()
                if k.startswith(CODEX_CREDENTIAL_PREFIXES)}

    def _build_env(self) -> dict[str, str]:
        env = dict(self._base_env)
        env["CODEX_HOME"] = self._codex_home
        return env

    def _exchange(self, env: dict[str, str]) -> bytes:
        argv = [self._executable, *_APP_SERVER_ARGS]
        exit_code: int | None = None
        interrupted = failed = False
        result: Any = None
        try:
            result = self._runner(list(argv), dict(env), [dict(r) for r in _REQUESTS])
        except SystemExit as exc:
            exit_code = exc.code if type(exc.code) is int and 0 <= exc.code <= 255 else 1
        except KeyboardInterrupt:
            interrupted = True
        except BaseException:
            failed = True
        if interrupted:
            raise KeyboardInterrupt() from None
        if exit_code is not None:
            raise SystemExit(exit_code) from None
        if failed:
            raise CodexProducerHold("runner_failed:app_server")
        if not isinstance(result, (bytes, bytearray)):
            raise CodexProducerHold("runner_invalid_result:app_server")
        return bytes(result)

    def _build_envelope(self, binding, *, account_fp, acquired_at, payload, activation,
                        log, executable) -> dict[str, Any]:
        prov: dict[str, Any] = {
            "producer_code": CODEX_PRODUCER_CODE,
            "source": CODEX_SOURCE,
            "observed_at": acquired_at,
            "scope": "account",
            "status_only": False,
            "billing_tier": CODEX_PLAN,
            "group": CODEX_GROUP,
            "account_id": binding["account_id"],
            "host_id": binding["host_id"],
            "pool_id": binding["pool_id"],
            "account_fingerprint": account_fp,
        }
        if activation is not None:
            rec = log.append(
                nonce=activation["challenge"], payload=payload, acquired_at=acquired_at,
                observed_at=acquired_at, binding_id=binding["binding_id"],
                account_fingerprint=account_fp, executable=executable)
            prov.update(lease_id=activation["lease_id"],
                        lease_expires_at=activation["expires_at"],
                        challenge=activation["challenge"], acquired_at=acquired_at,
                        acquisition_id=rec["acquisition_id"])
        return {"identity": dict(binding), "provenance": prov, "payload": payload}

    def acquire(
        self,
        binding: Mapping[str, Any],
        *,
        activation: Mapping[str, Any] | None = None,
        acquisition_log: TrustedAcquisitionLog | None = None,
    ) -> dict[str, Any]:
        """Run the bracket and return the envelope (or raise ``CodexProducerHold``)."""
        if binding.get("harness") != "codex" or binding.get("provider") != CODEX_PROVIDER:
            raise ValueError("codex producer requires harness='codex' and provider='openai'")
        log = self.acquisition_log if acquisition_log is None else acquisition_log
        if not isinstance(log, TrustedAcquisitionLog):
            raise ValueError("acquisition_log must be a TrustedAcquisitionLog")
        if self._executable is None:
            raise CodexProducerHold("executable_undeclared")
        exe_id = self.executable_identity()
        if exe_id is None:
            raise CodexProducerHold("executable_unresolved")
        env = self._build_env()
        pre_snap = _snapshot_credential_metadata(self._codex_home)
        out = self._exchange(env)
        acquired_at = self._clock()
        if not _is_pos_num(acquired_at):
            raise CodexProducerHold("invalid clock sample")
        if _snapshot_credential_metadata(self._codex_home) != pre_snap:
            raise CodexProducerHold("credential_changed_during_bracket")
        if self.executable_identity() != exe_id:
            raise CodexProducerHold("executable_changed_during_bracket")
        replies = parse_app_server_replies(out)
        if replies is None:
            raise CodexProducerHold("app_server_reply_unreadable")
        pre_state, pre_id = _parse_account(replies.get(_ACCOUNT_BEFORE))
        post_state, post_id = _parse_account(replies.get(_ACCOUNT_AFTER))
        if pre_state != "valid" or post_state != "valid" or pre_id is None:
            raise CodexProducerHold(f"account hold: {pre_state}/{post_state}")
        if post_id != pre_id:
            raise CodexProducerHold("bracket identity mismatch")
        account_fp = codex_account_fingerprint(pre_id["email"])
        if self._expected_fingerprints is not None:
            expected = self._expected_fingerprints.get(binding["account_id"])
            if expected is None or not hmac.compare_digest(expected, account_fp):
                raise CodexProducerHold("account_fingerprint mismatch")
        quota = parse_codex_rate_limits(replies.get(_RATE_LIMITS))
        payload: dict[str, Any] = {"ok": quota is not None,
                                   "auth": "valid" if quota is not None else "unknown",
                                   "group": CODEX_GROUP, "billing_tier": CODEX_PLAN}
        if quota is not None:
            payload.update(quota)
        return self._build_envelope(binding, account_fp=account_fp, acquired_at=acquired_at,
                                    payload=payload, activation=activation, log=log,
                                    executable=exe_id)


__all__ = [
    "CODEX_CREDENTIAL_FILENAMES", "CODEX_GROUP", "CODEX_PLAN", "CODEX_PRODUCER_CODE",
    "CODEX_PROVIDER", "CODEX_SOURCE", "CodexProducerHold", "NativeCodexProducer",
    "codex_account_fingerprint", "parse_app_server_replies", "parse_codex_rate_limits",
]
