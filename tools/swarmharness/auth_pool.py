"""Plan an account binding using admitted, sanitized quota observations."""

from dataclasses import dataclass
from typing import Literal, Sequence

Action = Literal["keep", "reserve_alternate", "hold"]

_ID_KEYS = ("binding_id", "harness", "provider", "account_id", "host_id", "pool_id")
_CANDIDATE_KEYS = frozenset(_ID_KEYS)
_OBS_KEYS = frozenset((*_ID_KEYS, "auth", "capacity", "observed_at", "valid_until", "reset_at"))
_AUTH_STATES = frozenset(("valid", "unavailable", "unknown"))
_CAP_STATES = frozenset(("available", "exhausted", "unknown"))


@dataclass(frozen=True, slots=True)
class PrelaunchDecision:
    action: Action
    binding_id: str | None
    reason: str
    retry_at: int | None = None


def _nonempty_str(value: object, field: str) -> str:
    if not isinstance(value, str) or not value or value != value.strip():
        raise ValueError(f"{field} must be a nonempty string without leading or trailing whitespace")
    return value


def _strict_int(value: object, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{field} must be an int, not bool")
    return value


def decide_prelaunch(
    current: str,
    candidates: Sequence[dict[str, str]],
    observations: Sequence[dict[str, object]],
    *,
    pool_witnesses: Sequence[dict[str, str]] = (),
    now_epoch: int,
    max_age_s: int = 300,
) -> PrelaunchDecision:
    current = _nonempty_str(current, "current")
    now_epoch = _strict_int(now_epoch, "now_epoch")
    if now_epoch <= 0:
        raise ValueError("now_epoch must be positive")
    max_age_s = _strict_int(max_age_s, "max_age_s")
    if max_age_s < 0:
        raise ValueError("max_age_s must be non-negative")

    cand_map: dict[str, dict[str, str]] = {}
    ordered_cands: list[dict[str, str]] = []
    for idx, raw in enumerate(candidates):
        if not isinstance(raw, dict) or frozenset(raw.keys()) != _CANDIDATE_KEYS:
            raise ValueError(f"candidate[{idx}] must have exact candidate keys")
        cand = {k: _nonempty_str(raw[k], f"candidate[{idx}].{k}") for k in _ID_KEYS}
        bid = cand["binding_id"]
        if bid in cand_map:
            raise ValueError("duplicate candidate binding_id")
        cand_map[bid] = cand
        ordered_cands.append(cand)

    witness_map: dict[str, dict[str, str]] = {}
    for idx, raw in enumerate(pool_witnesses):
        if not isinstance(raw, dict) or frozenset(raw.keys()) != _CANDIDATE_KEYS:
            raise ValueError(f"pool_witness[{idx}] must have exact witness keys")
        witness = {k: _nonempty_str(raw[k], f"pool_witness[{idx}].{k}") for k in _ID_KEYS}
        bid = witness["binding_id"]
        if bid in witness_map:
            raise ValueError("duplicate pool_witness binding_id")
        existing = cand_map.get(bid)
        if existing is not None and any(witness[k] != existing[k] for k in _ID_KEYS):
            raise ValueError("conflicting binding_id between candidate and pool_witness")
        witness_map[bid] = witness

    fresh_by_binding: dict[str, list[tuple[str, str, int | None]]] = {}
    pool_states: dict[tuple[str, str], set[tuple[str, int | None]]] = {}
    conflicted_bindings: set[str] = set()
    stale_or_expired_current = False
    fresh_bindings, expired_bindings = {}, {}
    fresh_pools, expired_pools = {}, {}

    def remember(times, key, observed):
        times[key] = max(times.get(key, 0), observed)

    def needs_refresh(key, fresh, expired):
        return key in expired and expired[key] >= fresh.get(key, 0)

    for idx, raw in enumerate(observations):
        if not isinstance(raw, dict) or frozenset(raw.keys()) != _OBS_KEYS:
            raise ValueError(f"observation[{idx}] must have exact observation keys")
        obs_ids = {k: _nonempty_str(raw[k], f"observation[{idx}].{k}") for k in _ID_KEYS}
        auth = raw["auth"]
        cap = raw["capacity"]
        if not isinstance(auth, str) or auth not in _AUTH_STATES:
            raise ValueError(f"observation[{idx}].auth invalid")
        if not isinstance(cap, str) or cap not in _CAP_STATES:
            raise ValueError(f"observation[{idx}].capacity invalid")
        observed_at = _strict_int(raw["observed_at"], f"observation[{idx}].observed_at")
        valid_until = _strict_int(raw["valid_until"], f"observation[{idx}].valid_until")
        reset_raw = raw["reset_at"]
        reset_at = None if reset_raw is None else _strict_int(reset_raw, f"observation[{idx}].reset_at")
        if cap == "exhausted" and reset_at is None:
            raise ValueError(f"observation[{idx}].reset_at required when capacity is exhausted")

        bid = obs_ids["binding_id"]
        reg = cand_map.get(bid)
        if reg is None:
            reg = witness_map.get(bid)
        if reg is None:
            continue
        if any(obs_ids[k] != reg[k] for k in _ID_KEYS):
            conflicted_bindings.add(bid)
            continue
        if observed_at <= 0 or observed_at > now_epoch:
            if bid == current:
                stale_or_expired_current = True
            continue

        expired = (now_epoch - observed_at > max_age_s or valid_until <= now_epoch
                   or (cap == "exhausted" and (reset_at <= now_epoch or valid_until > reset_at)))
        pool_key = (reg["provider"], reg["pool_id"])
        remember(expired_bindings if expired else fresh_bindings, bid, observed_at)
        if cap != "unknown":
            remember(expired_pools if expired else fresh_pools, pool_key, observed_at)
        if expired:
            continue

        fresh_by_binding.setdefault(bid, []).append((auth, cap, reset_at))
        if cap != "unknown":
            pool_states.setdefault(pool_key, set()).add(
                (cap, reset_at if cap == "exhausted" else None)
            )

    conflicted_pools = {pool_key for pool_key, states in pool_states.items() if len(states) > 1}
    binding_state: dict[str, tuple[str, str, int | None]] = {}
    for bid, items in fresh_by_binding.items():
        sigs = set(items)
        if len(sigs) > 1:
            conflicted_bindings.add(bid)
            continue
        binding_state[bid] = next(iter(sigs))

    if current not in cand_map:
        return PrelaunchDecision("hold", None, "unknown_current_binding", None)
    cur_cand = cand_map[current]
    cur_pool_key = (cur_cand["provider"], cur_cand["pool_id"])
    if current in conflicted_bindings or cur_pool_key in conflicted_pools:
        return PrelaunchDecision("hold", None, "contradictory_evidence", None)
    if needs_refresh(current, fresh_bindings, expired_bindings):
        return PrelaunchDecision("hold", None, "stale_or_expired_current")
    if needs_refresh(cur_pool_key, fresh_pools, expired_pools):
        return PrelaunchDecision("hold", None, "pool_needs_refresh")
    cur_state = binding_state.get(current)
    if cur_state is None:
        reason = "stale_or_expired_current" if stale_or_expired_current else "missing_current_evidence"
        return PrelaunchDecision("hold", None, reason, None)

    cur_auth, cur_cap, cur_reset = cur_state
    if cur_auth == "valid" and cur_cap == "available":
        return PrelaunchDecision("keep", current, "current_usable", None)
    if cur_auth != "unavailable" and not (cur_auth == "valid" and cur_cap == "exhausted"):
        return PrelaunchDecision("hold", None, "current_unknown", None)

    probe_times: list[int] = []
    if cur_auth == "valid" and cur_cap == "exhausted" and cur_reset is not None and cur_reset > now_epoch:
        probe_times.append(cur_reset)

    for cand in ordered_cands:
        bid = cand["binding_id"]
        if (
            bid == current
            or cand["harness"] != cur_cand["harness"]
            or cand["provider"] != cur_cand["provider"]
            or cand["account_id"] == cur_cand["account_id"]
            or cand["pool_id"] == cur_cand["pool_id"]
        ):
            continue
        pool_key = (cand["provider"], cand["pool_id"])
        if (bid in conflicted_bindings or pool_key in conflicted_pools
                or needs_refresh(bid, fresh_bindings, expired_bindings)
                or needs_refresh(pool_key, fresh_pools, expired_pools)):
            continue
        state = binding_state.get(bid)
        if state is None:
            continue
        auth, cap, reset_at = state
        if auth == "valid" and cap == "available":
            return PrelaunchDecision("reserve_alternate", bid, "alternate_available", None)
        if auth == "valid" and cap == "exhausted" and reset_at is not None and reset_at > now_epoch:
            probe_times.append(reset_at)

    retry_at = min(probe_times) if probe_times else None
    return PrelaunchDecision("hold", None, "no_healthy_alternate", retry_at)
