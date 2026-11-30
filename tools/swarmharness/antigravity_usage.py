"""Projection of native ``agy --sandbox --print /usage --output-format json``.

Freshness constraint: the native command response does not expose the
original acquisition time or account identity, and third-party unused reset
timestamps have been observed to shift between reads. The projected result
therefore carries ``freshness="unverified"``, never stamps ``observed_at``,
and is for status display only (never for scheduling).
"""

from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal, DecimalException
import json
import re
from typing import Any

MAX_PAYLOAD_BYTES = 64 * 1024
SOURCE = "antigravity_headless_usage"
FRESHNESS = "unverified"
KNOWN_BUCKET_IDS = frozenset({"gemini-5h", "gemini-weekly", "3p-5h", "3p-weekly"})
USAGE_KEYS = frozenset(
    {
        "input_tokens",
        "output_tokens",
        "thinking_tokens",
        "cache_read_tokens",
        "total_tokens",
    }
)
_UTC_ISO_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|\+00:00)$"
)


def _no_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj: dict[str, Any] = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError("duplicate JSON key")
        obj[key] = value
    return obj


def _reject_constant(value: str) -> Any:
    raise ValueError("invalid JSON constant")


def _is_strict_zero(value: Any) -> bool:
    return type(value) is int and value == 0


def _native_fraction(value: Any) -> Decimal | None:
    if type(value) not in (int, Decimal) or not 0 <= value <= 1:
        return None
    return Decimal(value)


def _is_valid_utc_reset(value: Any) -> bool:
    if not isinstance(value, str) or not _UTC_ISO_RE.fullmatch(value):
        return False
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return False
    return dt.utcoffset() == timedelta(0)


def parse_headless_usage(raw: bytes) -> dict[str, Any]:
    """Parse native headless ``/usage`` JSON bytes into a closed status dict."""
    if not isinstance(raw, bytes):
        raise TypeError("raw must be bytes")
    if len(raw) > MAX_PAYLOAD_BYTES:
        raise ValueError("payload exceeds 64 KiB bound")

    try:
        root = json.loads(
            raw.decode("utf-8"),
            object_pairs_hook=_no_duplicate_keys,
            parse_constant=_reject_constant,
            parse_float=Decimal,
        )
    except (ValueError, RecursionError, DecimalException):
        raise ValueError("invalid native usage JSON") from None
    if not isinstance(root, dict):
        raise ValueError("root must be a JSON object")
    if root.get("status") != "SUCCESS":
        raise ValueError("status must be SUCCESS")
    if "conversation_id" not in root or root["conversation_id"] not in ("", None):
        raise ValueError("conversation_id must be empty or null")
    if not _is_strict_zero(root.get("num_turns")):
        raise ValueError("num_turns must be integer 0")

    usage = root.get("usage")
    if (
        not isinstance(usage, dict)
        or set(usage.keys()) != USAGE_KEYS
        or not all(_is_strict_zero(v) for v in usage.values())
    ):
        raise ValueError("usage must contain exact zero integer token counts")

    command = root.get("command")
    if not isinstance(command, dict) or command.get("name") != "usage":
        raise ValueError("command.name must be 'usage'")
    data = command.get("data")
    if not isinstance(data, dict) or not isinstance(data.get("groups"), list):
        raise ValueError("command.data.groups must be a list")

    response = root.get("response")
    if not isinstance(response, str):
        raise ValueError("native usage response must be text")
    rows = iter(response.splitlines())
    buckets_out: dict[str, dict[str, Any]] = {}
    seen_known: set[str] = set()
    for group in data["groups"]:
        if not isinstance(group, dict) or not isinstance(group.get("buckets"), list):
            raise ValueError("each group must be an object with a buckets list")
        for bucket in group["buckets"]:
            if not isinstance(bucket, dict):
                raise ValueError("each bucket must be an object")
            frac = _native_fraction(bucket.get("remaining_fraction"))
            if response:
                cells = next(rows, "").split("\t")
                if (
                    len(cells) != 4
                    or cells[0] != group.get("name")
                    or cells[1] != bucket.get("name")
                    or re.fullmatch(r"(?:[0-9]{1,2}|100)%", cells[2]) is None
                    or cells[3] != bucket.get("reset_time")
                ):
                    raise ValueError("response does not match native usage table")
                if frac is not None and abs(Decimal(cells[2][:-1]) / 100 - frac) > Decimal("0.01"):
                    raise ValueError("response contradicts the native quota fraction")
            bid = bucket.get("id")
            if not isinstance(bid, str) or not bid:
                raise ValueError("bucket id must be a non-empty string")
            if bid not in KNOWN_BUCKET_IDS:
                continue
            if bid in seen_known:
                raise ValueError(f"duplicate bucket id: {bid!r}")
            seen_known.add(bid)

            disabled = bucket.get("disabled", False)
            if not isinstance(disabled, bool) or disabled or "remaining_amount" in bucket:
                continue
            reset = bucket.get("reset_time")
            if frac is None or not _is_valid_utc_reset(reset):
                continue
            shown = float(frac)
            if frac not in (0, 1) and shown in (0, 1):
                continue
            buckets_out[bid] = {
                "remaining_fraction": shown,
                "reset_time": reset,
            }

    if next(rows, None) is not None:
        raise ValueError("response does not match native usage table")

    return {
        "source": SOURCE,
        "freshness": FRESHNESS,
        "buckets": buckets_out,
    }
