"""Brain-route observation producer (brain-routing R3).

Builds the typed observations that brain_route.resolve_brain_route consumes,
from LOCAL evidence only. It never reads an auth, credential or token file,
never calls a model and never touches the network. Unknown is never asserted
as valid: an unknown auth state is reported as "unknown", and a lane with no
quota observation is OMITTED, which makes the resolver HOLD the whole route
(observation_missing). Nothing here removes a lane from the weighting.

Evidence used:

- Claude session transcripts (<projects_dir>/*/*.jsonl). An `api-request`
  record on the profile's model and effort, written within the last 24 hours,
  shows the native login was in use for that brain: auth_state "valid". Its
  absence is "unknown", never "expired" or "valid".
- Quota: supplied by the caller's quota_source. Production passes none. The
  local quota calendars (config/dream/floors.json quota_calendars) carry
  schedule gates, not remaining quota, and the remaining-quota plane lives in
  the auth store, which this producer is forbidden to read. So in production
  no quota observation exists and every route HOLDs until a quota producer is
  wired. That is the intended fail-closed state, not a bug.

Codex lanes get auth_state "unknown": there is no proven local evidence of a
codex login, and the resolver excludes codex until its attestation is proven.
"""
import json
import os
from pathlib import Path

try:  # package import (tools.swarmharness.*)
    from . import brain_route as br
except ImportError:  # script/flat import
    import brain_route as br


MAX_TRANSCRIPTS = 50          # newest transcripts examined per lookup
TAIL_BYTES = 256 * 1024       # only the tail of each transcript is read
FUTURE_SKEW_S = br.FUTURE_SKEW_S
# A login does not change minute to minute, but a quiet host may not run the
# native CLI for hours. Auth evidence therefore has its own, longer window; a
# quota observation is still judged per dispatch by the resolver.
AUTH_EVIDENCE_MAX_AGE_S = 24 * 3600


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



def _tail_has_request(path, model, effort):
    """True when the transcript tail holds an api-request on (model, effort).
    The first line of a byte-tail is usually partial and is skipped."""
    try:
        size = path.stat().st_size
        with path.open("rb") as fh:
            if size > TAIL_BYTES:
                fh.seek(size - TAIL_BYTES)
            data = fh.read()
    except OSError:
        return False
    lines = data.decode("utf-8", errors="replace").splitlines()
    if size > TAIL_BYTES and lines:
        lines = lines[1:]
    for line in lines:
        if not line.strip():
            continue
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if not isinstance(rec, dict) or rec.get("type") != "api-request":
            continue
        params = rec.get("params")
        if not isinstance(params, dict) or params.get("model") != model:
            continue
        out = params.get("output_config")
        if isinstance(out, dict) and out.get("effort") == effort:
            return True
    return False


def claude_evidence(projects_dir, model, effort, now_epoch,
                    max_age_s=AUTH_EVIDENCE_MAX_AGE_S):
    """Integer epoch of the newest transcript that recorded an api-request on
    (model, effort) inside the freshness window, or None when there is none."""
    root = Path(projects_dir)
    if not _strict_is_dir(root):
        return None
    files = []
    for d in root.iterdir():
        if _strict_is_dir(d):
            # strict listing: glob would read an unreadable directory as empty
            files.extend(p for p in (d / n for n in sorted(os.listdir(d))
                                     if n.endswith(".jsonl")) if _strict_is_file(p))
    try:
        files.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    except OSError:
        return None
    for path in files[:MAX_TRANSCRIPTS]:
        try:
            mtime = int(path.stat().st_mtime)
        except OSError:
            continue
        if now_epoch - mtime > max_age_s:
            break  # sorted newest-first: everything after is older still
        if mtime > now_epoch + FUTURE_SKEW_S:
            continue
        if _tail_has_request(path, model, effort):
            return mtime
    return None


def collect(cfg, *, role, now_epoch, host_id, projects_dir, quota_source=None):
    """Typed observations for every admitted lane of roles.<role>.routing.

    quota_source(profile_ref) -> None, or a mapping with quota_remaining,
    quota_reset_epoch_s, rate_limited and optionally observed_at_epoch_s.
    A lane whose quota is None is omitted; the resolver then HOLDs.
    """
    if not isinstance(cfg, dict):
        return []
    roles = cfg.get("roles") or {}
    entry = roles.get(role) if isinstance(roles, dict) else None
    routing = entry.get("routing") if isinstance(entry, dict) else None
    if not isinstance(routing, dict):
        return []
    catalog = cfg.get("catalog") or {}
    out = []
    for profile_ref, _weight in br._route_lanes(routing):
        try:
            prof = br._admitted_brain_profile(catalog, profile_ref)
        except br.BrainHold:
            continue  # the resolver reports the admission HOLD by name
        if prof["adapter_ref"] == "consult-claude-v1":
            try:
                seen = claude_evidence(projects_dir, prof["model"], prof["reasoning"], now_epoch)
            except OSError:
                # unreadable evidence is auth "unknown" (never "valid"); nothing is cleared
                seen = None
            auth_state = "valid" if seen is not None else "unknown"
            evidence_at = seen if seen is not None else now_epoch
        else:
            auth_state, evidence_at = "unknown", now_epoch
        quota = quota_source(profile_ref) if quota_source else None
        if not isinstance(quota, dict):
            continue
        needed = ("quota_remaining", "quota_reset_epoch_s", "rate_limited")
        if not all(k in quota for k in needed):
            continue
        # A quota source that observed the account through a verified native
        # acquisition (the managed entry's producer) states the auth it saw; the
        # transcript heuristic above is only the fallback when it states none.
        stated = quota.get("auth_state")
        if stated in br._AUTH_STATES:
            auth_state = stated
        out.append(dict(
            profile_ref=profile_ref, host_id=host_id, account_id=prof["account_id"],
            auth_state=auth_state,
            quota_remaining=quota["quota_remaining"],
            quota_reset_epoch_s=quota["quota_reset_epoch_s"],
            rate_limited=quota["rate_limited"],
            observed_at_epoch_s=quota.get("observed_at_epoch_s", evidence_at)))
    return out
