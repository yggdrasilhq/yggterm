"""Brain-role route resolution for reviewer/composer (brain-routing R3).

The swarm-config schema-3 catalog is the ONLY authority for which brain a
reviewer or composer may run on: execution_profiles -> bindings -> accounts,
with roles.<role>.routing choosing among profiles. This module reads that
parsed config plus caller-supplied typed observations and returns either one
selection or a typed BrainHold. It owns no registry, no model table, no
environment authority and no clock: `now_epoch` is supplied by the caller.

Laws enforced here (each one is a code path, not prose):

- Only admitted bindings whose harness adapter is a brain adapter can be
  selected. There is NO non-brain fallback: a route that resolves to any
  other harness HOLDs.
- A brain is selectable only when its native attestation can be read back
  (PROVEN_NATIVE_SOURCES). An eligible brain whose attestation is unproven is
  excluded and named in `skipped`; when no attestable brain remains the route
  HOLDs `attestation-unproven`. A dispatch is never attested on a self-report
  or on argv.
- Caller env pins may only NARROW: they filter the attestable candidates. A
  pin that matches no eligible brain HOLDs `env_pin_mismatch`; a pin never
  selects a brain the YAML did not select.
- Observations are typed, closed-schema and freshness-checked. Missing,
  stale, future-dated, non-integer, unauthenticated, rate-limited or
  exhausted observations are ineligible with a typed reason.
- A candidate on a host that is not in both the fleet and the account's
  permitted_hosts is a forbidden host and HOLDs the whole route (fail
  closed). A candidate whose account differs from its binding's account is
  an identity conflict and HOLDs.
- The account is the pool key. Two distinct brain profiles eligible on the
  SAME account HOLD by name (shared_account_conflict); they are never
  silently dropped in favour of one of them.
- Weighted-fair choice is deterministic: the lane with the smallest
  (dispatch_count / weight) wins, ties broken by lane order. The counts live
  in a caller-persisted ledger file.
- Policy holds are BrainHold; callers MUST NOT count them as reviewer
  failures or start cooldown on them.

Native attestation is a closed three-field record (source, model, effort)
that must match the selection exactly. Claude attestation is read from the
session transcript's `api-request` records, structured fields
params.model and params.output_config.effort, never by grep. Codex has a
structured reader for the LOCAL rollout surface (codex_rollout_for_session /
codex_turn_context_from_rollout / codex_attestation_for_turn): a rollout
carries `turn_context` records whose payload names model, effort and
turn_id — observed on a live app-server rollout (gpt-6.2-sol/high,
2026-11-18) even though the app-server RPC JSON schema does not describe
the field (absent in 0.169.0 and re-checked absent in 0.170.0; the two
surfaces differ). The direct (unmanaged) path never uses it:
codex_turn_context stays out of PROVEN_NATIVE_SOURCES and composer
transport_argv keeps refusing the adapter. The managed Codex adapter is the
qualified HEADLESS reader (codex_attestation_for_exec): it binds the
rollout to the dispatch's own fresh working directory, its session_meta id
and its single turn, and the managed path admits codex_turn_context only
for an enrollment whose adapter reads it back (resolve_brain_route
proven_sources).
"""
from dataclasses import dataclass
from fractions import Fraction
import hashlib
import json
import os
import re
from pathlib import Path

try:  # package import (tools.swarmharness.*)
    from . import durable_fs as _durable_fs
    from . import swarmconfig as _sc
except ImportError:  # script/flat import
    import durable_fs as _durable_fs
    import swarmconfig as _sc


BRAIN_ROLES = ("reviewer", "composer")
# adapter_ref -> native attestation source a brain route must be verified on
BRAIN_ADAPTER_NATIVE_SOURCE = {
    "consult-codex-v1": "codex_turn_context",
    "consult-claude-v1": "claude_output_config",
}
# Sources whose read-back is implemented and proven. codex_turn_context has
# a structured local-rollout reader (see the module docstring) but stays
# deliberately absent: no qualified headless readback exists yet, so the
# installed generation is unproven and production never selects it. Tests
# may widen this set to exercise weighting; production code never does.
PROVEN_NATIVE_SOURCES = frozenset({"claude_output_config"})
MAX_OBSERVATION_AGE_S = 900
FUTURE_SKEW_S = 60
_AUTH_STATES = frozenset({"valid", "expired", "unverified", "revoked", "unknown"})
_OBS_KEYS = frozenset({"profile_ref", "host_id", "account_id", "auth_state",
                       "quota_remaining", "quota_reset_epoch_s", "rate_limited",
                       "observed_at_epoch_s"})
_NATIVE_KEYS = frozenset({"source", "model", "effort"})
_PIN_KEYS = frozenset({"model", "effort"})
_UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")


# Absence versus error (closed-set rule; see composer_review "Absence versus error"):
# a lookup proves absence ONLY for ENOENT/ENOTDIR on the exact path. Any other
# OSError propagates and is never read as "not there".
def _strict_stat(path, *, follow=True):
    import errno as _errno
    import os as _os
    try:
        return _os.stat(path) if follow else _os.lstat(path)
    except OSError as exc:
        if exc.errno in (_errno.ENOENT, _errno.ENOTDIR):
            return None
        raise


def _strict_is_dir(path, *, follow=True):
    import stat as _stat
    info = _strict_stat(path, follow=follow)
    return info is not None and _stat.S_ISDIR(info.st_mode)


def _strict_is_file(path, *, follow=True):
    import stat as _stat
    info = _strict_stat(path, follow=follow)
    return info is not None and _stat.S_ISREG(info.st_mode)


def _strict_lexists(path):
    return _strict_stat(path, follow=False) is not None


def _strict_exists(path):
    return _strict_stat(path, follow=True) is not None



class BrainHold(Exception):
    """Typed policy HOLD. Never a reviewer failure; never a cooldown trigger."""

    def __init__(self, code, detail=None, reasons=None, next_reset_epoch_s=None):
        self.code = code
        self.detail = detail
        self.reasons = sorted(set(reasons or []))
        self.next_reset_epoch_s = next_reset_epoch_s
        super().__init__(code if detail is None else f"{code}: {detail}")


# ------------------------------------------------------------ route resolution

def _is_str(v):
    return type(v) is str and bool(v.strip())


def _admitted_brain_profile(catalog, profile_ref):
    """Resolve one profile to a fully admitted brain route, or HOLD by name."""
    profiles = catalog.get("execution_profiles") or {}
    bindings = catalog.get("bindings") or {}
    harnesses = catalog.get("harnesses") or {}
    accounts = catalog.get("accounts") or {}
    prof = profiles.get(profile_ref) if isinstance(profiles, dict) else None
    if not isinstance(prof, dict):
        raise BrainHold("brain_route_unadmitted", 'brain_route:detail_redacted')
    bref = prof.get("binding_ref")
    binding = bindings.get(bref) if isinstance(bindings, dict) else None
    if not isinstance(binding, dict):
        raise BrainHold("brain_route_unadmitted", 'brain_route:detail_redacted')
    if binding.get("status") != "admitted":
        raise BrainHold("brain_route_unadmitted", 'brain_route:detail_redacted')
    harness = binding.get("harness")
    adapter = (harnesses.get(harness) or {}).get("adapter_ref") \
        if isinstance(harnesses, dict) and isinstance(harness, str) else None
    native_source = BRAIN_ADAPTER_NATIVE_SOURCE.get(adapter)
    if native_source is None:
        # Non-brain harness (glm/zcode, agy, opencode, autoclaw): never a brain.
        raise BrainHold("brain_route_unadmitted",
                        'brain_route:detail_redacted')
    reasoning = prof.get("reasoning_override", binding.get("reasoning"))
    if not _is_str(reasoning) or reasoning not in _sc._ADAPTER_REASONING_SUPPORT.get(adapter, ()):
        raise BrainHold("harness-route-unsupported",
                        'brain_route:detail_redacted')
    account_id = binding.get("account")
    account = accounts.get(account_id) if isinstance(accounts, dict) else None
    permitted = account.get("permitted_hosts") if isinstance(account, dict) else None
    if not isinstance(permitted, list) or not all(_is_str(h) for h in permitted):
        raise BrainHold("pool_identity_unknown", 'brain_route:detail_redacted')
    if not _is_str(binding.get("model")):
        raise BrainHold("brain_route_unadmitted", 'brain_route:detail_redacted')
    return dict(profile_ref=profile_ref, binding_ref=bref, harness=harness,
                adapter_ref=adapter, model=binding["model"], reasoning=reasoning,
                native_source=native_source, native_effort=reasoning,
                account_id=account_id, permitted_hosts=frozenset(permitted))


def _route_lanes(routing):
    """Ordered (profile_ref, weight) lanes from roles.<role>.routing."""
    par = routing.get("parallel") or {}
    if not isinstance(par, dict):
        raise BrainHold("route_malformed", "parallel must be a mapping")
    if par.get("strategy") == "weighted_fair":
        lanes = par.get("lanes")
        if not isinstance(lanes, list) or not lanes:
            raise BrainHold("route_malformed", "weighted_fair without lanes")
        out = []
        for lane in lanes:
            if (not isinstance(lane, dict) or not _is_str(lane.get("profile_ref"))
                    or type(lane.get("weight")) is not int or lane["weight"] < 1):
                raise BrainHold("route_malformed", "lane needs profile_ref and int weight>=1")
            out.append((lane["profile_ref"], lane["weight"]))
        return out
    fallbacks = routing.get("fallback_profile_refs") or []
    if not isinstance(fallbacks, list):
        raise BrainHold("route_malformed", "fallback_profile_refs must be a list")
    refs = [routing.get("preferred_profile_ref")] + fallbacks
    if not all(_is_str(r) for r in refs):
        raise BrainHold("route_malformed", "preferred/fallback profile refs must be text")
    return [(r, 1) for r in refs]


def _closed_observation(raw):
    if type(raw) is not dict or set(raw) != _OBS_KEYS:
        raise BrainHold("malformed_observation", "closed schema required")
    for field in ("profile_ref", "host_id", "account_id"):
        if not _is_str(raw[field]):
            raise BrainHold("malformed_observation", 'brain_route:detail_redacted')
    if raw["auth_state"] not in _AUTH_STATES or type(raw["rate_limited"]) is not bool:
        raise BrainHold("malformed_observation", "auth_state / rate_limited")
    for field in ("quota_remaining", "quota_reset_epoch_s", "observed_at_epoch_s"):
        if type(raw[field]) is not int:  # bool, float and NaN never pass
            raise BrainHold("malformed_observation", 'brain_route:detail_redacted')
    return raw


def _candidate_reasons(obs, now_epoch):
    reasons = []
    if obs["auth_state"] != "valid":
        reasons.append(f"auth_{obs['auth_state']}")
    if obs["observed_at_epoch_s"] > now_epoch + FUTURE_SKEW_S:
        reasons.append("observation_future")
    elif now_epoch - obs["observed_at_epoch_s"] > MAX_OBSERVATION_AGE_S:
        reasons.append("observation_stale")
    if obs["quota_reset_epoch_s"] <= max(now_epoch, obs["observed_at_epoch_s"]):
        reasons.append("observation_quota_window_ended")
    if obs["rate_limited"]:
        reasons.append("rate_limited")
    if obs["quota_remaining"] <= 0:
        reasons.append("quota_exhausted")
    return reasons


def _public_reasons(reasons):
    """Retain only known reason codes; profile and host identifiers stay private."""
    allowed = {f"auth_{state}" for state in _AUTH_STATES} | {
        "observation_future", "observation_stale", "observation_quota_window_ended",
        "rate_limited", "quota_exhausted", "attestation_unproven",
    }
    return tuple(sorted({part for reason in reasons
                         for part in reason.rsplit(":", 1)[-1].split("+")
                         if part in allowed}))


def load_ledger(path):
    """Persisted weighted-fair dispatch counts. Missing file = empty ledger;
    an unreadable or malformed ledger HOLDs (never silently reset)."""
    try:
        absent = path is None or not _strict_exists(path)
    except OSError:
        # an unreadable ledger is never an empty one (that would reset the counts)
        raise BrainHold("ledger_unreadable", "ledger lookup failed") from None
    if absent:
        return {"counts": {}}
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError) as e:
        raise BrainHold("ledger_unreadable", 'brain_route:detail_redacted') from None
    counts = data.get("counts") if isinstance(data, dict) else None
    if not isinstance(counts, dict) or not all(
            _is_str(k) and type(v) is int and v >= 0 for k, v in counts.items()):
        raise BrainHold("ledger_unreadable", "counts must map profile -> non-negative int")
    return {"counts": dict(counts)}


def _strict_tree_files(root):
    """Every regular file under ``root`` (symlinks never followed). Unlike rglob,
    a directory that cannot be listed RAISES instead of reading as empty."""
    import stat as _stat
    found, stack = [], [Path(root)]
    while stack:
        directory = stack.pop()
        for name in sorted(os.listdir(directory)):
            path = directory / name
            info = os.lstat(path)
            if _stat.S_ISDIR(info.st_mode):
                stack.append(path)
            elif _stat.S_ISREG(info.st_mode):
                found.append(path)
    return found


def save_ledger(path, ledger):
    """Durable atomic persist: the route ledger counts a dispatch BEFORE its paid
    call, so the count must survive power loss: write and fsync a sibling temp file,
    replace, then fsync the directory (and the parent of a directory just created)."""
    p = Path(path)
    _durable_fs.publish_atomic(
        p,
        json.dumps(ledger, sort_keys=True, indent=1) + "\n",
        stop_at=p.parent.parent,
        make_parents=True,
        mode=0o600,
        sync_dir_fn=_durable_fs.sync_dir,
    )


def _pins_match(member, pins):
    want = {"model": member["model"], "effort": member["reasoning"]}
    return all(want[k] == v for k, v in pins.items())


def resolve_brain_route(cfg, role, observations, *, now_epoch, ledger=None, pins=None,
                        proven_sources=None):
    """Select one admitted, attestable brain route for `role`.

    Returns (selection, next_ledger). `ledger` is the dict from load_ledger;
    the caller persists next_ledger with save_ledger only after a dispatch
    decision is committed. `pins` is an optional {'model': .., 'effort': ..}
    from the environment: it narrows the attestable candidates and HOLDs
    when nothing eligible matches. `proven_sources` replaces
    PROVEN_NATIVE_SOURCES for one call: the managed path passes the source its
    enrolled adapter reads back (it may only name a known brain source).
    """
    proven = PROVEN_NATIVE_SOURCES if proven_sources is None else frozenset(proven_sources)
    if not proven <= frozenset(BRAIN_ADAPTER_NATIVE_SOURCE.values()):
        raise BrainHold("untrusted_native_attestation", "native source unknown")
    if role not in BRAIN_ROLES:
        raise BrainHold("brain_role_required", 'brain_route:detail_redacted')
    if not isinstance(cfg, dict) or cfg.get("schema_version") != 3:
        raise BrainHold("config_not_schema_v3", "accepted schema-3 config required")
    if type(now_epoch) is not int:
        raise BrainHold("clock_unobserved", "caller must supply an integer now_epoch")
    pins = dict(pins or {})
    if set(pins) - _PIN_KEYS:
        raise BrainHold("env_pin_unknown", 'brain_route:detail_redacted')
    roles = cfg.get("roles") or {}
    entry = roles.get(role) if isinstance(roles, dict) else None
    routing = entry.get("routing") if isinstance(entry, dict) else None
    if not isinstance(routing, dict):
        raise BrainHold("no_route_for_role", 'brain_route:detail_redacted')
    catalog = cfg.get("catalog") or {}
    fleet_hosts = set((cfg.get("fleet") or {}).get("hosts") or [])
    lanes = _route_lanes(routing)
    strategy = (routing.get("parallel") or {}).get("strategy", "single")

    members = []
    for index, (pref, weight) in enumerate(lanes):
        route = _admitted_brain_profile(catalog, pref)
        route.update(lane_index=index, weight=weight)
        members.append(route)
    by_ref = {m["profile_ref"]: m for m in members}

    obs = [_closed_observation(o) for o in (observations or [])]
    reasons, resets = [], []
    eligible = {}
    for member in members:
        pref = member["profile_ref"]
        mine = [o for o in obs if o["profile_ref"] == pref]
        # missing observation = HOLD for the whole route: a lane must never
        # drop out of the weighting silently
        if not mine:
            raise BrainHold("observation_missing", 'brain_route:detail_redacted')
        best, stale = None, []
        has_fresh_observation = False
        for o in mine:
            if o["host_id"] not in fleet_hosts or o["host_id"] not in member["permitted_hosts"]:
                raise BrainHold("forbidden_host", 'brain_route:detail_redacted')
            if o["account_id"] != member["account_id"]:
                raise BrainHold("account_mismatch",
                                'brain_route:detail_redacted')
            why = _candidate_reasons(o, now_epoch)
            if any(w.startswith("observation_") for w in why):
                stale.append(f"{pref}@{o['host_id']}:" + "+".join(why))
                continue
            has_fresh_observation = True
            if why:
                reasons.append(f"{pref}@{o['host_id']}:" + "+".join(why))
                if "quota_exhausted" in why or "rate_limited" in why:
                    resets.append(o["quota_reset_epoch_s"])
                continue
            # one account = one pool: keep the strongest fresh observation,
            # ties broken by host id so the choice is deterministic
            if best is None or (o["quota_remaining"], o["host_id"]) > (best["quota_remaining"], best["host_id"]):
                best = o
        if not has_fresh_observation and stale:
            raise BrainHold("observation_stale", 'brain_route:detail_redacted',
                            reasons=_public_reasons(stale))
        if best is not None:
            eligible[pref] = best

    # shared account: two distinct brains eligible on one account are a conflict
    by_account = {}
    for pref, o in eligible.items():
        by_account.setdefault(by_ref[pref]["account_id"], []).append(pref)
    for account_id, prefs in by_account.items():
        if len(prefs) > 1:
            raise BrainHold("shared_account_conflict",
                            'brain_route:detail_redacted',
                            reasons=_public_reasons(reasons))

    # an unattestable brain is named whether or not it has capacity: a route
    # must never look as if codex were simply absent
    for m in members:
        if m["native_source"] not in proven:
            reasons.append(f"{m['profile_ref']}:attestation_unproven")
    eligible_members = [m for m in members if m["profile_ref"] in eligible]
    attestable = [m for m in eligible_members if m["native_source"] in proven]
    unproven = [m["profile_ref"] for m in eligible_members
                if m["native_source"] not in proven]
    if not attestable:
        if unproven:
            raise BrainHold("attestation-unproven",
                            'brain_route:detail_redacted',
                            reasons=_public_reasons(reasons))
        raise BrainHold("no_eligible_capacity", "no fresh admitted brain observation",
                        reasons=_public_reasons(reasons),
                        next_reset_epoch_s=min(resets) if resets else None)

    candidates = attestable
    if pins:
        matched = [m for m in candidates if _pins_match(m, pins)]
        if not matched:
            pinned_unproven = [m for m in members
                               if m["native_source"] not in proven
                               and _pins_match(m, pins)]
            if pinned_unproven:
                raise BrainHold("attestation-unproven",
                                'brain_route:detail_redacted',
                                reasons=_public_reasons(reasons))
            raise BrainHold("env_pin_mismatch",
                            'brain_route:detail_redacted',
                            reasons=_public_reasons(reasons))
        candidates = matched

    counts = dict((ledger or {"counts": {}})["counts"])
    if strategy == "weighted_fair":
        chosen = min(candidates, key=lambda m: (
            Fraction(counts.get(m["profile_ref"], 0), m["weight"]), m["lane_index"]))
    else:
        chosen = candidates[0]

    obs_used = eligible[chosen["profile_ref"]]
    selection = dict(role=role, profile_ref=chosen["profile_ref"],
                     binding_ref=chosen["binding_ref"], harness=chosen["harness"],
                     adapter_ref=chosen["adapter_ref"], model=chosen["model"],
                     reasoning=chosen["reasoning"], native_source=chosen["native_source"],
                     native_effort=chosen["native_effort"], account_id=chosen["account_id"],
                     host_id=obs_used["host_id"], skipped=sorted(set(reasons)))
    selection["digest"] = hashlib.sha256(json.dumps(
        selection, sort_keys=True, separators=(",", ":")).encode()).hexdigest()

    next_counts = dict(counts)
    next_counts[chosen["profile_ref"]] = next_counts.get(chosen["profile_ref"], 0) + 1
    return selection, {"counts": next_counts}


# ---------------------------------------------------------- native attestation

@dataclass(frozen=True)
class Attestation:
    source: str
    model: str
    effort: str


def parse_native_attestation(record):
    """Closed-schema native evidence: exactly source, model, effort."""
    if type(record) is not dict or set(record) != _NATIVE_KEYS:
        raise BrainHold("untrusted_native_attestation", "closed schema required")
    if not all(_is_str(record[k]) for k in _NATIVE_KEYS):
        raise BrainHold("untrusted_native_attestation", "text fields required")
    if record["source"] not in BRAIN_ADAPTER_NATIVE_SOURCE.values():
        raise BrainHold("untrusted_native_attestation", "native source unknown")
    return Attestation(record["source"], record["model"], record["effort"])


def verify_native_binding(attestation, selection):
    """Actual native evidence must equal the selection exactly. A matching
    model with the wrong effort is a mismatch; nothing matches by substring."""
    if attestation.source != selection["native_source"]:
        raise BrainHold("native_source_mismatch")
    if attestation.model != selection["model"]:
        raise BrainHold("native_model_mismatch",
                        "native model mismatch")
    if attestation.effort != selection["native_effort"]:
        raise BrainHold("native_effort_mismatch",
                        "native effort mismatch")
    return selection


def claude_attestation_from_jsonl(text):
    """Structured read of a Claude session transcript. Only `api-request`
    records carry the request parameters; each one's params.model and
    params.output_config.effort must agree. An unparseable line, no record,
    or conflicting values HOLD. Words in prose never count."""
    seen = set()
    for lineno, line in enumerate(text.splitlines(), 1):
        if not line.strip():
            continue
        try:
            rec = json.loads(line)
        except ValueError:
            raise BrainHold("untrusted_native_attestation", 'brain_route:detail_redacted') from None
        if not isinstance(rec, dict) or rec.get("type") != "api-request":
            continue
        params = rec.get("params")
        if not isinstance(params, dict):
            continue
        out = params.get("output_config")
        if isinstance(out, dict) and "effort" in out and "model" in params:
            seen.add((params["model"], out["effort"]))
    if not seen:
        raise BrainHold("native_attestation_missing", "no api-request params.model/output_config.effort")
    if len(seen) > 1:
        raise BrainHold("native_attestation_conflict", "native attestation conflict")
    model, effort = next(iter(seen))
    return {"source": "claude_output_config", "model": model, "effort": effort}


def claude_session_transcript(session_id, projects_dir):
    """The single transcript named exactly <session_id>.jsonl under a Claude
    projects directory. The session id must be a UUID we generated; no globs."""
    if type(session_id) is not str or not _UUID_RE.match(session_id):
        raise BrainHold("untrusted_native_attestation", "session id must be a lowercase UUID")
    root = Path(projects_dir)
    hits = []
    try:
        if _strict_is_dir(root):
            for d in sorted(root.iterdir()):
                cand = d / f"{session_id}.jsonl"
                if _strict_is_dir(d) and _strict_is_file(cand):
                    hits.append(cand)
    except OSError:
        raise BrainHold("untrusted_native_attestation", "transcript lookup failed") from None
    if len(hits) != 1:
        raise BrainHold("native_attestation_missing", 'brain_route:detail_redacted')
    try:
        return hits[0].read_text(encoding="utf-8")
    except (OSError, UnicodeError) as e:
        raise BrainHold("untrusted_native_attestation", 'brain_route:detail_redacted') from None


def claude_attestation_for_session(session_id, projects_dir):
    """Attestation record for one dispatched Claude session, read back from
    its transcript. Raises BrainHold on any absence, conflict or unreadable."""
    return parse_native_attestation(
        claude_attestation_from_jsonl(claude_session_transcript(session_id, projects_dir)))


# ------------------------------------------------------------ codex rollouts
# The rollout JSONL is the local surface the parent observed (record type
# turn_context, payload model/effort/turn_id; session_meta first). Reading is
# structural and minimal: only session_meta id/cwd and turn_context
# model/effort/turn_id leave the file — record bodies, account data and prose
# never do. Every binding is caller-supplied and exact: the launched session
# UUID, the turn id and the intended workspace the rollout must name as its
# cwd. workspace is REQUIRED — an attestation binds session+turn+workspace
# unconditionally, and a missing/empty workspace is an untrusted binding,
# never a check to skip. The reader does NOT widen PROVEN_NATIVE_SOURCES and
# never launches or contacts codex.

def codex_rollout_for_session(session_id, sessions_dir, *, workspace,
                              rollout_path=None):
    """The exact rollout of one launched codex session, proven from its own
    session_meta record — a filename never binds. With rollout_path, exactly
    that file is read (the coordinator's recorded launch path); without it,
    the single rollout whose name carries the session UUID under
    sessions_dir is read — zero or two candidates HOLD. workspace is a
    required binding: None/empty is refused as untrusted, and it must equal
    the rollout's session_meta cwd exactly (the intended source/workspace).
    EVERY session_meta record on the file must name this same session and
    cwd — a later one that differs is a fork/resume surface and HOLDs, so
    two identities never merge into one attestation."""
    if type(session_id) is not str or not _UUID_RE.match(session_id):
        raise BrainHold("untrusted_native_attestation",
                        "session id must be a lowercase UUID")
    if not _is_str(workspace):
        raise BrainHold("untrusted_native_attestation",
                        "workspace binding required (session+turn+workspace "
                        "must all be proven)")
    if rollout_path is not None:
        hits = [Path(rollout_path)]
    else:
        root = Path(sessions_dir)
        try:
            if not _strict_is_dir(root):
                raise BrainHold("native_attestation_missing", "sessions dir absent")
            hits = [p for p in _strict_tree_files(root) if p.name.endswith(f"{session_id}.jsonl")]
        except OSError:
            raise BrainHold("untrusted_native_attestation", "rollout lookup failed") from None
    if len(hits) != 1:
        raise BrainHold("native_attestation_missing", 'brain_route:detail_redacted')
    try:
        text = hits[0].read_text(encoding="utf-8")
    except (OSError, UnicodeError) as e:
        raise BrainHold("untrusted_native_attestation",
                        'brain_route:detail_redacted') from None
    return codex_rollout_text_bound(text, session_id, workspace)


def codex_rollout_text_bound(text, session_id, workspace):
    """``text`` when the rollout's first record is session_meta naming exactly
    ``session_id`` and ``workspace`` and every later session_meta names the same;
    a BrainHold otherwise (the checks ``codex_rollout_for_session`` applies)."""
    head = next((l for l in text.splitlines() if l.strip()), None)
    if head is None:
        raise BrainHold("native_attestation_missing", "empty rollout")
    try:
        rec = json.loads(head)
    except ValueError:
        raise BrainHold("untrusted_native_attestation", "session_meta unparseable") from None
    payload = rec.get("payload") if isinstance(rec, dict) else None
    if (not isinstance(rec, dict) or rec.get("type") != "session_meta"
            or not isinstance(payload, dict)):
        raise BrainHold("untrusted_native_attestation",
                        "first record is not session_meta")
    if payload.get("id") != session_id:
        raise BrainHold("native_session_mismatch",
                        'brain_route:detail_redacted')
    if payload.get("cwd") != workspace:
        raise BrainHold("native_workspace_mismatch",
                        'brain_route:detail_redacted')
    for lineno, line in enumerate(text.splitlines(), 1):
        if not line.strip():
            continue
        try:
            rec = json.loads(line)
        except ValueError:
            continue  # unparseable body lines are the turn reader's hold
        if not (isinstance(rec, dict) and rec.get("type") == "session_meta"):
            continue
        later = rec.get("payload")
        if (not isinstance(later, dict) or later.get("id") != session_id
                or later.get("cwd") != workspace):
            raise BrainHold("native_session_mismatch",
                            'brain_route:detail_redacted')
    return text


def codex_turn_context_from_rollout(text, turn_id):
    """Structured read of the turn_context records in one rollout. Only
    records whose payload.turn_id equals `turn_id` exactly attest — evidence
    from any other turn, or from no turn, never matches a dispatch. Every
    turn_context record on the file must carry model, effort and turn_id as
    text: the observed surface always carries all three, so a partial record
    is a different surface generation and HOLDs the whole read (as does an
    unparseable line). Repeated identical records for the turn are one
    attestation; conflicting ones HOLD. Body content never leaves this
    function."""
    if not _is_str(turn_id):
        raise BrainHold("untrusted_native_attestation", "turn id required")
    seen = set()
    for lineno, line in enumerate(text.splitlines(), 1):
        if not line.strip():
            continue
        try:
            rec = json.loads(line)
        except ValueError:
            raise BrainHold("untrusted_native_attestation",
                            'brain_route:detail_redacted') from None
        if not isinstance(rec, dict) or rec.get("type") != "turn_context":
            continue
        payload = rec.get("payload")
        if (not isinstance(payload, dict)
                or not all(_is_str(payload.get(k))
                           for k in ("model", "effort", "turn_id"))):
            raise BrainHold("untrusted_native_attestation",
                            'brain_route:detail_redacted') from None
        if payload["turn_id"] != turn_id:
            continue
        seen.add((payload["model"], payload["effort"]))
    if not seen:
        raise BrainHold("native_attestation_missing",
                        'brain_route:detail_redacted')
    if len(seen) > 1:
        raise BrainHold("native_attestation_conflict", "native attestation conflict")
    model, effort = next(iter(seen))
    return {"source": "codex_turn_context", "model": model, "effort": effort}


def codex_attestation_for_turn(session_id, turn_id, sessions_dir, *,
                               workspace, rollout_path=None):
    """Attestation for one dispatched codex turn, read back from the exact
    launched session's rollout. All bindings must hold: session (session_meta
    id), turn (payload turn_id) and the required workspace (session_meta
    cwd) — an attestation binds session+turn+workspace unconditionally;
    workspace=None/empty is refused as untrusted, never bound on
    session+turn alone. Raises BrainHold on any absence, mismatch, conflict
    or unreadable rollout; on success returns the closed Attestation."""
    return parse_native_attestation(codex_turn_context_from_rollout(
        codex_rollout_for_session(session_id, sessions_dir, workspace=workspace,
                                  rollout_path=rollout_path), turn_id))


# Upper bound on the first line (session_meta) read while locating a rollout: the
# record carries the CLI's base instructions, tens of KiB, never megabytes.
_ROLLOUT_HEAD_CAP = 4 * 1024 * 1024


def _rollout_head(path):
    """The first line of one rollout, decoded, or None when it is not a bounded
    JSON object. A read error RAISES (never "not ours")."""
    with open(path, "rb") as handle:
        head = handle.readline(_ROLLOUT_HEAD_CAP + 1)
    if len(head) > _ROLLOUT_HEAD_CAP or not head.endswith(b"\n"):
        return None
    try:
        rec = json.loads(head.decode("utf-8"))
    except (UnicodeError, ValueError):
        return None
    return rec if isinstance(rec, dict) else None


def codex_exec_rollout(sessions_dir, workspace, *, not_before_ns=0):
    """``(session_id, path)`` of the ONE rollout a headless ``codex exec`` wrote for a
    dispatch, found by its exact working directory. The caller gives every dispatch a
    fresh private directory, so the session_meta ``cwd`` is the binding; the session
    id is read from the same record, never chosen by the caller (``codex exec`` takes
    none). Only rollouts modified at or after ``not_before_ns`` are opened: a rollout
    is written while its session runs, so an older one cannot be this dispatch's and
    the lookup stays cheap on a long-lived sessions directory.

    Zero or two matches hold ``native_attestation_missing``. A lookup or read error
    that is not absence RAISES ``OSError`` (errno kept): the caller decides whether
    the evidence is unavailable (retry) or untrusted."""
    import stat as _stat
    if not _is_str(workspace) or not os.path.isabs(workspace):
        raise BrainHold("untrusted_native_attestation",
                        "workspace binding required (absolute path)")
    if type(not_before_ns) is not int or not_before_ns < 0:
        raise BrainHold("untrusted_native_attestation", "not_before_ns must be an int")
    root = Path(sessions_dir)
    if not _strict_is_dir(root):
        raise BrainHold("native_attestation_missing", "sessions dir absent")
    hits, stack = [], [root]
    while stack:
        directory = stack.pop()
        for name in sorted(os.listdir(directory)):
            path = directory / name
            info = os.lstat(path)
            if _stat.S_ISDIR(info.st_mode):
                stack.append(path)
                continue
            if (not _stat.S_ISREG(info.st_mode) or not name.startswith("rollout-")
                    or not name.endswith(".jsonl") or info.st_mtime_ns < not_before_ns):
                continue
            rec = _rollout_head(path)
            payload = rec.get("payload") if rec is not None else None
            if (rec is not None and rec.get("type") == "session_meta"
                    and isinstance(payload, dict) and payload.get("cwd") == workspace):
                hits.append((payload.get("id"), path))
    if len(hits) != 1:
        raise BrainHold("native_attestation_missing", 'brain_route:detail_redacted')
    session_id, path = hits[0]
    if type(session_id) is not str or not _UUID_RE.match(session_id):
        raise BrainHold("untrusted_native_attestation",
                        "session id must be a lowercase UUID")
    return session_id, path


def codex_single_turn_id(text):
    """The one turn id a headless ``codex exec`` rollout records. An exec runs ONE
    turn; a rollout naming none, or two, is not the surface this reader attests."""
    turns = set()
    for line in text.splitlines():
        if not line.strip():
            continue
        try:
            rec = json.loads(line)
        except ValueError:
            raise BrainHold("untrusted_native_attestation",
                            'brain_route:detail_redacted') from None
        if isinstance(rec, dict) and rec.get("type") == "turn_context":
            payload = rec.get("payload")
            turn = payload.get("turn_id") if isinstance(payload, dict) else None
            if not _is_str(turn):
                raise BrainHold("untrusted_native_attestation",
                                'brain_route:detail_redacted')
            turns.add(turn)
    if len(turns) != 1:
        raise BrainHold("native_attestation_missing" if not turns
                        else "native_attestation_conflict",
                        'brain_route:detail_redacted')
    return next(iter(turns))


def codex_exec_attestation_from_text(text):
    """Attestation from the text of one bound exec rollout: the model and effort of
    its single turn."""
    return parse_native_attestation(
        codex_turn_context_from_rollout(text, codex_single_turn_id(text)))


def codex_attestation_for_exec(sessions_dir, workspace, *, not_before_ns=0):
    """``(session_id, Attestation)`` for one headless ``codex exec`` dispatch, read
    back from the rollout the CLI itself wrote: located by the dispatch's own fresh
    working directory, proven by EVERY session_meta naming the same id and cwd, and
    attested by the turn_context of its single turn. Every failure is a BrainHold;
    a lookup error is ``untrusted_native_attestation`` (the forward path never
    retries; crash recovery uses ``codex_exec_rollout`` directly)."""
    try:
        session_id, path = codex_exec_rollout(sessions_dir, workspace,
                                              not_before_ns=not_before_ns)
    except OSError:
        raise BrainHold("untrusted_native_attestation", "rollout lookup failed") from None
    text = codex_rollout_for_session(session_id, sessions_dir, workspace=workspace,
                                     rollout_path=path)
    return session_id, codex_exec_attestation_from_text(text)
