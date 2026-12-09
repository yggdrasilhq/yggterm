"""Normalize percent windows from a trusted native Codex acquisition."""
from collections.abc import Mapping
import math

_BINDING_KEYS = ("binding_id", "harness", "provider", "account_id", "host_id", "pool_id")
_NATIVE_READ_KEYS = frozenset(("identity", "observed_at", "snapshot"))
_WINDOW_NAMES = ("primary", "secondary")


def _is_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


def _is_num(value):
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return False
    return math.isfinite(value) if isinstance(value, float) else True


_ALLOWED_HARNESS_PROVIDERS = frozenset((("codex", "openai"), ("claude", "anthropic")))


def _validate_args(
    binding,
    native_read,
    ttl_s,
    required_windows,
    *,
    allowed_pairs=_ALLOWED_HARNESS_PROVIDERS,
):
    if not isinstance(binding, Mapping) or set(binding) != set(_BINDING_KEYS):
        raise ValueError("binding must be a mapping with exact required fields")
    for key in _BINDING_KEYS:
        value = binding[key]
        if not isinstance(value, str) or not value or value != value.strip():
            raise ValueError(
                "binding identifiers must be non-empty strings without leading or trailing whitespace"
            )
    if (binding["harness"], binding["provider"]) not in allowed_pairs:
        if allowed_pairs == frozenset((("codex", "openai"),)):
            raise ValueError("binding must have harness='codex' and provider='openai'")
        raise ValueError("binding harness/provider pair is not supported")

    if not isinstance(native_read, Mapping) or set(native_read) != _NATIVE_READ_KEYS:
        raise ValueError(
            "native_read must be a closed mapping with identity, observed_at, and snapshot"
        )

    identity = native_read["identity"]
    if (
        not isinstance(identity, Mapping)
        or set(identity) != set(_BINDING_KEYS)
        or any(not isinstance(identity[k], str) or identity[k] != binding[k] for k in _BINDING_KEYS)
    ):
        raise ValueError("native_read identity must exactly match binding")

    observed_at = native_read["observed_at"]
    if not _is_int(observed_at) or observed_at <= 0:
        raise ValueError("native_read observed_at must be a positive int")

    if not _is_int(ttl_s) or ttl_s <= 0:
        raise ValueError("ttl_s must be a positive int")
    if (
        not isinstance(required_windows, (tuple, list))
        or not required_windows
        or any(not isinstance(w, str) or w not in _WINDOW_NAMES for w in required_windows)
        or len(set(required_windows)) != len(required_windows)
    ):
        raise ValueError("required_windows must be a non-empty unique sequence of valid window names")

    return observed_at, native_read["snapshot"]


def _parse_window(raw, observed_at):
    if not isinstance(raw, dict):
        return None
    used = raw.get("used_percent")
    reset_at = raw.get("reset_at")
    if not _is_num(used) or not (0 <= used <= 100):
        return None
    if not _is_int(reset_at) or reset_at <= 0 or reset_at <= observed_at:
        return None
    return {"used_percent": float(used), "reset_at": reset_at}


def _result(binding, auth, capacity, observed_at, valid_until, reset_at=None):
    out = {k: binding[k] for k in _BINDING_KEYS}
    out.update(
        auth=auth,
        capacity=capacity,
        observed_at=observed_at,
        valid_until=valid_until,
        reset_at=reset_at,
    )
    return out


def _normalize_percent_observation(
    binding,
    native_read,
    *,
    ttl_s=300,
    required_windows=("primary", "secondary"),
    allowed_pairs=_ALLOWED_HARNESS_PROVIDERS,
):
    observed_at, snapshot = _validate_args(
        binding, native_read, ttl_s, required_windows, allowed_pairs=allowed_pairs
    )
    fallback_until = observed_at + ttl_s
    if not isinstance(snapshot, dict) or not isinstance(snapshot.get("ok"), bool):
        return _result(binding, "unknown", "unknown", observed_at, fallback_until)
    if not snapshot["ok"]:
        status = snapshot.get("http_status")
        auth = "unavailable" if _is_int(status) and status in (401, 403) else "unknown"
        return _result(binding, auth, "unknown", observed_at, fallback_until)

    status = snapshot.get("http_status")
    if "http_status" in snapshot and (not _is_int(status) or not 200 <= status < 300):
        return _result(binding, "unknown", "unknown", observed_at, fallback_until)

    allowed, limit_reached = snapshot.get("allowed"), snapshot.get("limit_reached")
    if not (allowed is None or isinstance(allowed, bool)) or not (
        limit_reached is None or isinstance(limit_reached, bool)
    ):
        return _result(binding, "valid", "unknown", observed_at, fallback_until)
    if (allowed is True and limit_reached is True) or (allowed is False and limit_reached is False):
        return _result(binding, "valid", "unknown", observed_at, fallback_until)

    parsed = {}
    for name in _WINDOW_NAMES:
        raw = snapshot.get(name)
        if raw is not None:
            win = _parse_window(raw, observed_at)
            if win is None:
                return _result(binding, "valid", "unknown", observed_at, fallback_until)
            parsed[name] = win
        elif name in required_windows:
            return _result(binding, "valid", "unknown", observed_at, fallback_until)

    all_windows = list(parsed.values())
    any_full = any(w["used_percent"] >= 100 for w in all_windows)
    if any_full and (allowed is True or limit_reached is False):
        return _result(binding, "valid", "unknown", observed_at, fallback_until)

    blockers = [w for w in all_windows if w["used_percent"] >= 100]
    valid_until = min([fallback_until] + [w["reset_at"] for w in all_windows])

    if blockers:
        return _result(
            binding, "valid", "exhausted", observed_at, valid_until, max(w["reset_at"] for w in blockers)
        )

    if allowed is False or limit_reached is True:
        return _result(binding, "valid", "unknown", observed_at, fallback_until)
    if (allowed is True and limit_reached is False) or (allowed is None and limit_reached is None):
        return _result(binding, "valid", "available", observed_at, valid_until)
    return _result(binding, "valid", "unknown", observed_at, fallback_until)


def percent_window_observation(
    binding,
    native_read,
    *,
    ttl_s=300,
    required_windows=("primary", "secondary"),
):
    """Normalize percent-window quota capacity for Codex or Claude native reads."""
    return _normalize_percent_observation(
        binding,
        native_read,
        ttl_s=ttl_s,
        required_windows=required_windows,
        allowed_pairs=_ALLOWED_HARNESS_PROVIDERS,
    )


def codex_observation(
    binding,
    native_read,
    *,
    ttl_s=300,
    required_windows=("primary", "secondary"),
):
    """Validate a trusted owner native_read payload and normalize Codex capacity state.

    The caller must obtain ``identity`` (the exact six binding fields from the
    controller's qualified native observation context) and ``observed_at`` (the
    original acquisition epoch) at the native read; cached or unknown data must
    never be restamped. ``required_windows`` may be reduced only by qualified
    provider or plan policy.
    """
    return _normalize_percent_observation(
        binding,
        native_read,
        ttl_s=ttl_s,
        required_windows=required_windows,
        allowed_pairs=frozenset((("codex", "openai"),)),
    )
