"""Normalize an admitted Antigravity subscription meter snapshot."""
from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
import re
from typing import Any

_BINDING_KEYS = frozenset({
    "binding_id",
    "harness",
    "provider",
    "account_id",
    "host_id",
    "pool_id",
})
_NATIVE_READ_KEYS = frozenset({"identity", "observed_at", "auth", "quota"})
_AUTH_STATES = frozenset({"valid", "unavailable", "unknown"})
_RFC3339_UTC_RE = re.compile(
    r"^(\d{4}-\d{2}-\d{2})[Tt](\d{2}:\d{2}:\d{2})(?:\.(\d+))?(?:[Zz]|\+00:00)$", re.ASCII
)


def _validate_binding(value: object, *, label: str) -> dict[str, str]:
    if not isinstance(value, dict) or set(value.keys()) != _BINDING_KEYS:
        raise ValueError(f"{label} must be an exact binding dictionary")
    out: dict[str, str] = {}
    for key in _BINDING_KEYS:
        item = value[key]
        if not isinstance(item, str) or not item or item != item.strip():
            raise ValueError(f"{label}.{key} must be a nonempty unpadded string")
        out[key] = item
    if out["harness"] != "antigravity":
        raise ValueError(f"{label}.harness must be 'antigravity'")
    if out["provider"] != "google":
        raise ValueError(f"{label}.provider must be 'google'")
    return out


def _validate_pos_int(value: object, *, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{label} must be a positive int")
    return value


def _validate_required_buckets(required_buckets: object) -> tuple[str, ...]:
    if not isinstance(required_buckets, (tuple, list)) or not required_buckets:
        raise ValueError("required_buckets must be a nonempty tuple or list")
    seen: set[str] = set()
    out: list[str] = []
    for item in required_buckets:
        if not isinstance(item, str) or not item or item != item.strip():
            raise ValueError("required_buckets entries must be nonempty unpadded strings")
        if item in seen:
            raise ValueError("required_buckets entries must be unique")
        seen.add(item)
        out.append(item)
    return tuple(out)


def _parse_utc_rfc3339(value: object) -> tuple[int, int] | None:
    if not isinstance(value, str):
        return None
    match = _RFC3339_UTC_RE.fullmatch(value)
    if match is None:
        return None
    date_part, time_part, fraction = match.groups()
    try:
        dt = datetime.fromisoformat(f"{date_part}T{time_part}+00:00")
    except ValueError:
        return None
    second = int(dt.timestamp())
    # Expiry is conservative and the next probe waits for a fractional reset.
    return second, second + bool(fraction and fraction.strip("0"))


def _parse_bucket_record(rec: object, observed_at: int) -> tuple[float, int, int] | None:
    if not isinstance(rec, Mapping):
        return None
    if "disabled" in rec:
        disabled = rec["disabled"]
        if not isinstance(disabled, bool) or disabled:
            return None
    if "remaining_amount" in rec or "remaining_fraction" not in rec:
        return None
    rf = rec["remaining_fraction"]
    if type(rf) not in (int, float) or not 0 <= rf <= 1:
        return None
    reset = _parse_utc_rfc3339(rec.get("reset_time"))
    if reset is None or reset[0] <= observed_at:
        return None
    return rf, *reset


def antigravity_observation(
    binding: dict[str, str],
    native_read: dict[str, Any],
    *,
    required_buckets: tuple[str, ...] | list[str],
    ttl_s: int = 300,
) -> dict[str, Any]:
    validated_binding = _validate_binding(binding, label="binding")
    buckets = _validate_required_buckets(required_buckets)
    ttl = _validate_pos_int(ttl_s, label="ttl_s")

    if not isinstance(native_read, dict) or set(native_read.keys()) != _NATIVE_READ_KEYS:
        raise ValueError("native_read must be an exact envelope dictionary")

    identity = _validate_binding(native_read["identity"], label="native_read.identity")
    if identity != validated_binding:
        raise ValueError("native_read.identity does not match binding")

    observed_at = _validate_pos_int(native_read["observed_at"], label="native_read.observed_at")

    auth = native_read["auth"]
    if not isinstance(auth, str) or auth not in _AUTH_STATES:
        raise ValueError("native_read.auth must be 'valid', 'unavailable', or 'unknown'")

    quota = native_read["quota"]
    if not isinstance(quota, Mapping):
        raise ValueError("native_read.quota must be a mapping")

    out = {
        **validated_binding,
        "auth": auth,
        "capacity": "unknown",
        "observed_at": observed_at,
        "valid_until": observed_at + ttl,
        "reset_at": None,
    }
    if auth != "valid":
        return out

    parsed = []
    for bucket in buckets:
        item = _parse_bucket_record(quota.get(bucket), observed_at)
        if item is None:
            return out
        parsed.append(item)

    exhausted_resets = [retry for remaining, _, retry in parsed if remaining == 0]
    out["valid_until"] = min(out["valid_until"], *(expiry for _, expiry, _ in parsed))
    out["capacity"] = "exhausted" if exhausted_resets else "available"
    out["reset_at"] = max(exhausted_resets) if exhausted_resets else None
    return out
