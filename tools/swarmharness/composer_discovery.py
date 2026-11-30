"""composer_discovery — bounded DIRECTORY DISCOVERY ADAPTER for the
composer-tick operational wrapper (hardened repair, 2026-11-06; NOT
activated — worker has no activation GO).

WHY (observed coverage gap): the owner-approved enrollment manifest names `zcode_rollout` and `codex_session` corpus ROOT
DIRECTORIES, but kernel.census is a STRICT regular-file census and types
every directory as a `not-a-regular-file` gap — so the two session
corpora have never entered the census. This adapter lives at the
OPERATIONAL WRAPPER BOUNDARY: it turns each manifest-named directory
root into per-FILE {path} entries in bounded fair cohorts, so
kernel.census sees only regular files. The kernel is untouched: its
strict file census, its plain-path closed-source historical API, its
detectors and every mathematical invariant stay exactly as accepted.

Contract of this adapter (all bounds typed, all failures typed):

* Authority stays with the manifest: roots are ONLY the paths the owner
  enrolled; the adapter invents no roots, and the durable cache is
  KNOWLEDGE, never authority — a cached path is only ever handed to the
  kernel after revalidation against the manifest-authorized root. A root
  that stats as a directory is fulfilled as the owner's existing
  directory-enrollment intention; file entries pass through unchanged;
  explicit {"path","closed"} dict entries pass through untouched.
* Metadata ONLY. Discovery is os.scandir + entry.stat(follow_symlinks=
  False) — the adapter never opens or reads corpus bytes. The kernel's
  bounded reader stays the first and only content reader. Bounded state
  stores paths and (dev, ino, size, mtime_ns) tuples — never session
  content, tokens, or prompts.
* HARDENED STATE PARSER (parent probes 2026-11-06): discovery.json is
  opened O_NOFOLLOW|O_NONBLOCK, must be a REGULAR file, is size-capped
  BEFORE any read (fstat; the read loop itself can never exceed the cap
  even if size raced), and parsed strictly — non-finite JSON constants
  (NaN/Infinity) and duplicate object keys are malformed. Version,
  top-level shape, per-root shape, foreign fields, ring offset bounds,
  walk-frame components and cache-row path components are all strictly
  validated: no absolute paths, no "..", no "." or dot components in
  cached rows/frames, no foreign fields with unsafe values, no rows
  whose identity is not four finite bounded ints. Any violation is a
  TYPED purge/reset with a tally — corrupt state can never point the
  walk or the census outside an enrolled root, and a malformed/discovery
  reset never touches kernel-owned state files (cursors, observations).
  Saves are size-checked against state_max_bytes BEFORE any file is
  created: an over-cap save raises a typed StateOversize hold, the
  previous good state stays, and the adapter can never write the
  oversize file whose next load would be a reset.
* HARDENED WALK: cached walk frames are re-validated before use, and every
  frame directory is opened descriptor-anchored from the root with
  O_NOFOLLOW per component (never a cached path string handed to scandir),
  so a corrupted cursor, or a directory replaced by a link between ticks,
  cannot send the walk outside the root or follow links. A replaced
  component is a typed walk-dir-replaced hold. The root itself is opened
  ONCE per tick as an anchor, and its identity is proven against the tick's
  root_id before any entry is read; the walk never resolves the root name
  again. A root whose identity changed is a typed root-replaced hold: the
  sweep is never complete over it, and nothing under it is trusted.
  os.scandir reads at most max_names_per_dir+1 entries and then STOPS —
  an over-width directory is never materialized; it is a typed width
  HOLD: subtree unsupported, contents UNKNOWN backlog, sweep never
  marked complete until a hold-free sweep finishes. (No getdents
  framework: directories beyond the supported width are explicitly
  held; real dated session directories fit the 20000 default.)
* PERSISTENT HOLD DEBT (multi-tick, B-01/B-02): every hold — width,
  unscannable subtree, depth-exceeded, oversized, and a subtree that
  vanished mid-walk — is persisted on the root state THE MOMENT it is
  detected, so a budget stop can never lose it. Debt is carried for the
  rest of its sweep; a sweep that ends with debt restarts from the top,
  and that from-top sweep re-tests each held subtree (hold again ->
  recorded again; clean -> swept). A root with outstanding debt is never
  walk_complete, so coverage can never read complete over a subtree that
  was never enumerated. Partial coverage names the holds found in its
  own tick; a hold carried from an earlier tick is not repeated in later
  ticks' notes.
* SELECTION-TIME REVALIDATION: EVERY cache row selected for the kernel
  cohort is re-checked first: root identity (dev:ino) still matches the
  manifest-named root, every parent component is a real non-symlink
  directory, the leaf is a regular non-symlink file with st_nlink == 1
  and the .jsonl extension, within the size bound, and its relative path
  re-validates as contained under the root. Vanished/replaced/invalid
  rows are PURGED (typed tally) — never chosen.
* SAFETY: directory and file symlinks are never followed. A root whose
  name is a link is followed ONLY when the owner declares it
  (bounds.discovery.aliases names the root true) on THAT tick — a
  persisted alias record is never authority, never inferred per tick and
  never inferred from the
  absence of state: after ANY typed reset (oversize, foreign version,
  corrupt, dropped record) a link standing at a root is a durable
  root-replaced hold anchored to the link's own lstat identity, on a
  reset tick and on a genuine first enrollment alike, and its target is
  never statted, opened or scanned. Nothing inside any root is created,
  moved, or renamed. Only REGULAR files (st_nlink == 1) with the explicit
  `.jsonl` extension are enrolled, under max_depth. Overlarge,
  dot-named, foreign-extension and non-regular entries are typed,
  counted skips.
* FAIRNESS WITHOUT FULL SCANS: a resumable depth-first walk cursor
  (per-level last-processed name) advances monotonically each tick
  under explicit dir-visit / file-stat / depth / width / state-size
  budgets. A serving ring (persisted round-robin offset, kernel CSR-02
  analogue) hands at most min(cohort_cap, max_pages) revalidated files
  to the kernel per tick — no latest-only starvation, no old-subtree
  starvation, and the hidden remainder of a held directory is never
  masked by a "first N served" claim.
* HONEST COVERAGE: any cap, hold, purge, inaccessible root, or
  depth/width/budget stop means coverage `partial` (declared policy
  exclusions — dot, link, foreign-extension, hardlink, non-regular — are
  counted skips that do not block a finished metadata sweep; "complete"
  means that sweep finished, not that every byte was read) with the discovered
  count named as a FLOOR and the backlog explicitly UNKNOWN — never a
  zero denominator, never "complete" for a visited subset, never
  "complete 2-of-8". Lock contention beyond the timeout is a typed HOLD
  tick: directory roots are withheld from the kernel (never re-creating
  a not-a-regular-file gap), nothing is enrolled, and coverage stays
  partial. A state WRITE failure is the same typed HOLD shape — cohorts
  already revalidated still serve, but the failure is named, coverage
  is partial, and persistence is NOT confirmed.
* PRIVATE STATE FENCES: the state directory is created 0700 and the
  final state-dir component must be a real directory, never a symlink;
  the lock file is opened O_NOFOLLOW, required regular, fchmod 0600;
  state saves go through an O_EXCL|O_NOFOLLOW 0600 random-named tmp and
  an atomic replace; flock waits are bounded by lock_timeout (typed
  HOLD on timeout — never an unbounded wait).
* mtime/order is a discovery hint only: it is stored for replacement
  detection, never used to infer closedness or integrity. Every file is
  enrolled `closed: False` via the wrapper (operational live-append
  contract, CSR-06) — closure is never inferred here.
* RESIDUAL (stated, not hidden): between selection-time revalidation
  and the kernel's own open there remains a stat->read window that a
  non-cooperating same-UID writer can win; curing that needs a kernel
  API (open-with-identity), so it is explicitly scoped OUT here. There
  is no cryptographic isolation claim anywhere in this adapter — only
  POSIX identity/containment checks with the kernel's read-time lineage
  checks as the content authority.
* Zero daemons: the adapter runs inside the existing timer tick, once,
  bounded.
"""

import bisect
import errno
import fcntl
import json
import math
import os
import stat as statmod
import time
from datetime import datetime, timezone
from pathlib import Path

STATE_FILE = "discovery.json"
LOCK_FILE = "discovery.lock"
STATE_VERSION = 1

# Bounded budgets (metadata-only work per tick). cohort_cap is capped by
# the kernel's max_pages so every enrolled file keeps its kernel page
# chance within one cohort (kernel CSR-02 invariant preserved).
DEFAULT_BOUNDS = {
    "cohort_cap": 8,          # files handed to the kernel per tick
    "max_dir_visits": 64,     # os.scandir calls per root per tick
    "max_file_stats": 512,    # candidate entry.stat calls per root per tick
    "max_depth": 8,           # directory depth; root = depth 0
    "max_file_bytes": 256 * 1024 * 1024,   # over this: typed skip
    "max_files_per_root": 60000,           # state-size guard (metadata rows)
    "state_max_bytes": 8 * 1024 * 1024,    # discovery.json cap
    "max_names_per_dir": 20000,            # per-dir width; over: typed HOLD
    "max_notes": 8,           # typed notes per tick (finite-bounds law)
    "lock_timeout": 10,       # seconds; over: typed HOLD tick
}

_SKIP_REASONS = ("dot-entry", "symlink", "extension", "hardlink",
                 "oversized", "nonregular", "depth-exceeded",
                 "dir-width-hold", "walk-dir-vanished", "walk-dir-replaced",
                 "root-replaced", "link-undeclared", "record-cap",
                 "subtree-unscannable", "state-shape", "state-oversize",
                 "cache-row-invalid", "cache-purged-vanished",
                 "cache-purged-symlink", "cache-purged-nonregular",
                 "cache-purged-extension", "cache-purged-oversized",
                 "cache-purged-root-drift")

_STATE_TOP_KEYS = {"version", "rr", "roots", "updated_at"}
_ROOT_KEYS = {"root_id", "complete", "walk", "files", "width_debt",
              "holds", "alias"}

# Persistent hold debts: a hold names content this root never enumerated
# under the effective bounds. Debt is persisted THE MOMENT the hold is
# detected (a budget stop can never lose it) and is cleared ONLY by the
# next fresh from-top sweep actually re-testing the subtree — never by a
# mid-sweep resume and never by an external reset.
_HOLD_REASONS = ("dir-width-hold", "subtree-unscannable",
                 "depth-exceeded", "oversized", "walk-dir-vanished",
                 "walk-dir-replaced", "root-replaced", "record-cap")
_HOLD_MAX = 10 ** 6


def _hold(rstate, reason):
    """Record one typed hold debt on the root state, immediately."""
    holds = rstate.get("holds")
    if not isinstance(holds, dict):
        holds = {}
    holds[reason] = min(holds.get(reason, 0) + 1, _HOLD_MAX)
    rstate["holds"] = holds


def _holds_outstanding(rstate):
    """True while any persistent hold debt stands on this root."""
    return bool(isinstance(rstate.get("holds"), dict)
                and any(v > 0 for v in rstate["holds"].values()))


def _now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _canonical(obj):
    return json.dumps(obj, sort_keys=True, separators=(",", ":"))


def _reject_nonfinite(token):
    raise ValueError(f"non-finite JSON constant {token}")


def _no_dup_keys(pairs):
    out = {}
    for k, v in pairs:
        if k in out:
            raise ValueError(f"duplicate state key {k!r}")
        out[k] = v
    return out


def _safe_component(name):
    """One path component that cannot escape, traverse, or hide."""
    return (isinstance(name, str) and name not in ("", ".", "..")
            and os.sep not in name and "\x00" not in name
            and (os.altsep is None or os.altsep not in name))


def _safe_rel_parts(rel):
    """Split a cached RELATIVE path into validated components; None if it
    is absolute, escapes (".."), contains dot/traversal components, or is
    otherwise not manifest-shaped. This is the containment gate for every
    cached row and walk frame — nothing outside the root can be named."""
    if not isinstance(rel, str) or not rel or "\x00" in rel:
        return None
    if rel.startswith(os.sep) or (os.altsep and rel.startswith(os.altsep)):
        return None
    parts = rel.split(os.sep)
    for p in parts:
        if not _safe_component(p) or p.startswith("."):
            return None
    return parts


def _valid_root_id(v):
    if not isinstance(v, str) or ":" not in v:
        return False
    dev, _, ino = v.partition(":")
    return dev.isdigit() and ino.isdigit() and len(v) <= 64


def _valid_ident(ident, eff):
    """A cache identity is exactly four finite bounded ints."""
    if not isinstance(ident, list) or len(ident) != 4:
        return False
    for v in ident:
        if isinstance(v, bool) or not isinstance(v, int):
            return False
    dev, ino, size, mtime = ident
    return (dev >= 0 and ino >= 0
            and 0 <= size <= eff["max_file_bytes"]
            and abs(mtime) <= 2 ** 63)


class _Report:
    """JSON-safe discovery report with bounded notes and counted skips."""

    def __init__(self, bounds):
        self.bounds = bounds
        self.roots = []
        self.skips = {}
        self.notes = []
        self.newly = 0
        # R4-F1: a typed state reset is visible to the tick gate — a reset
        # is not owner alias enrollment, and the roots it dropped are the
        # ones that must not be re-adopted through a link.
        self.state_reset = False
        self.dropped_roots = set()

    def skip(self, reason):
        if reason not in _SKIP_REASONS:
            reason = "nonregular"
        self.skips[reason] = self.skips.get(reason, 0) + 1

    def note(self, text):
        if len(self.notes) < self.bounds["max_notes"]:
            self.notes.append(text)
        elif len(self.notes) == self.bounds["max_notes"]:
            self.notes.append("(further discovery notes suppressed — cap)")

    def to_dict(self, files_known, enrolled, coverage, coverage_note):
        return {"files_known_total": files_known,
                "files_enrolled_total": enrolled,
                "newly_discovered_total": self.newly,
                "roots": self.roots,
                "skipped": self.skips,
                "coverage": coverage,
                "coverage_note": coverage_note,
                "notes": self.notes,
                "state_reset": self.state_reset,
                "dropped_roots": sorted(self.dropped_roots)[:8],
                "dropped_root_count": len(self.dropped_roots),
                "bounds": self.bounds}


def _bound(name, value, report):
    """Typed bound validation: a malformed bound falls back to the
    default EXPLICITLY — the contract is never guessed."""
    default = DEFAULT_BOUNDS[name]
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        report.note(f"bound {name}={value!r} invalid — default "
                    f"{default} used (typed reset)")
        return default
    return value


def resolve_bounds(bounds):
    """Effective adapter bounds from the manifest bounds mapping. Adapter
    bounds may be nested under `bounds.discovery` (manifest layout) or
    passed flat; max_pages is flat and caps cohort_cap."""
    report = _Report(dict(DEFAULT_BOUNDS))
    if isinstance(bounds, dict):
        sub = bounds.get("discovery")
        if not isinstance(sub, dict):
            sub = bounds  # flat adapter bounds accepted
        max_pages = bounds.get("max_pages")
    else:
        sub, max_pages = {}, None
    out = {k: _bound(k, sub.get(k), report)
           for k in DEFAULT_BOUNDS if k != "lock_timeout"}
    # float-aware lock timeout: finite, positive, sane ceiling
    lt = sub.get("lock_timeout")
    if lt is None:
        out["lock_timeout"] = float(DEFAULT_BOUNDS["lock_timeout"])
    elif (isinstance(lt, bool) or not isinstance(lt, (int, float))
            or not math.isfinite(lt) or lt <= 0 or lt > 3600):
        report.note(f"bound lock_timeout={lt!r} invalid — default "
                    f"{DEFAULT_BOUNDS['lock_timeout']} used (typed reset)")
        out["lock_timeout"] = float(DEFAULT_BOUNDS["lock_timeout"])
    else:
        out["lock_timeout"] = float(lt)
    # keep every enrolled file inside the kernel's per-tick page budget
    # so the kernel's fair-cohort invariant (one page chance per cohort
    # member within len(cohort) passes) survives unchanged.
    if isinstance(max_pages, int) and not isinstance(max_pages, bool) \
            and max_pages > 0:
        out["cohort_cap"] = min(out["cohort_cap"], max_pages)
    # R4-F1/R5-F3: the owner's per-root alias DECLARATION. Following a link
    # requires this declaration on the current tick — it is never
    # inferred per tick and never inferred from the absence of state.
    # Nested form is bounds.discovery.aliases; the flat bounds form is
    # accepted like every other discovery bound. Only a literal `true`
    # declares; anything else is a named, ignored entry.
    aliases_raw = sub.get("aliases")
    if aliases_raw is None and sub is not bounds and isinstance(bounds, dict):
        aliases_raw = bounds.get("aliases")
    aliases = {}
    if aliases_raw is None:
        pass
    elif not isinstance(aliases_raw, dict):
        report.note(f"bounds aliases declaration mistyped "
                    f"({type(aliases_raw).__name__}) — no root is "
                    "alias-declared")
    else:
        for rk, rv in aliases_raw.items():
            if not isinstance(rk, str) or not rk or "\x00" in rk:
                report.note("bounds aliases declaration has an invalid "
                            "root key — entry ignored")
            elif rv is True:
                aliases[rk] = True
            elif rv is not False:
                _k = rk if len(rk) <= 64 else rk[:64] + "…(truncated)"
                report.note(f"bounds aliases value for {_k!r} is not a "
                            "boolean — entry ignored")
    out["aliases"] = aliases
    report.bounds = {k: out[k] for k in sorted(out)}
    return out, report


# ------------------------------------------------------------ typed state

def _fresh_state(report=None):
    """A typed reset: every root is a first enrollment again. The report
    is marked (a reset is NOT owner alias enrollment), so the tick gate
    never adopts a link that appears with no record on a reset tick."""
    if report is not None:
        report.state_reset = True
    return {"version": STATE_VERSION, "rr": 0, "roots": {},
            "updated_at": _now()}


def _clean_frames(walk, eff):
    """Validate cached walk frames: relative, contained, non-dot, within
    depth — a corrupted cursor can never point the walk outside the root
    or at a link. Returns cleaned frames or None (cursor rebuilt)."""
    if not isinstance(walk, list) or len(walk) > eff["max_depth"]:
        return None
    if not walk:
        return []  # a finished sweep persists an empty cursor: valid
    out = []
    for fr in walk:
        if not isinstance(fr, dict) or set(fr) - {"dir", "after"}:
            return None
        d = fr.get("dir", "")
        a = fr.get("after", "")
        if d:
            parts = _safe_rel_parts(d)
            if parts is None or len(parts) > eff["max_depth"] - 1:
                return None
        if a != "" and not _safe_component(a):
            return None
        out.append({"dir": d, "after": a})
    return out


def _clean_root_state(rstate, eff, report):
    """Strict per-root shape: known fields only, valid root identity,
    valid frames, valid contained .jsonl rows with four-int identities.
    Anything unsafe is purged with a typed tally — cache is knowledge,
    never authority."""
    foreign = set(rstate) - _ROOT_KEYS
    if foreign:
        report.skip("state-shape")
    rid = rstate.get("root_id")
    complete = rstate.get("complete")
    files = rstate.get("files")
    if (not _valid_root_id(rid)
            or complete not in (True, False)
            or not isinstance(files, dict)):
        report.skip("state-shape")
        return None  # whole-root typed reset; the walk rebuilds it
    frames = _clean_frames(rstate.get("walk"), eff)
    if frames is None:
        report.skip("state-shape")
        frames = [{"dir": "", "after": ""}]
    cleaned = {}
    for rel, ident in files.items():
        if _safe_rel_parts(rel) is None or not rel.endswith(".jsonl") \
                or not _valid_ident(ident, eff):
            report.skip("cache-row-invalid")
            continue
        if len(cleaned) >= eff["max_files_per_root"]:
            report.skip("cache-row-invalid")
            continue
        cleaned[rel] = ident
    out = {"root_id": rid, "complete": complete, "walk": frames,
           "files": cleaned}
    # alias: recorded at first enrollment, or when a legacy record is migrated
    # (see _tick_start_alias). A value that is not a boolean is dropped with a
    # tally; the root is then treated as a legacy record, never adopted
    # through a link.
    if rstate.get("alias") in (True, False):
        out["alias"] = rstate["alias"]
    elif "alias" in rstate:
        report.skip("state-shape")
    # hold debts: strict shape; the pre-holds `width_debt` boolean
    # migrates to its named reason. Anything mistyped is dropped with a
    # tally — the fresh from-top sweep re-tests honestly regardless.
    holds = rstate.get("holds")
    if holds is None and rstate.get("width_debt") is True:
        holds = {"dir-width-hold": 1}
    elif not isinstance(holds, dict):
        if holds is not None:
            report.skip("state-shape")
        holds = None
    if isinstance(holds, dict):
        cleaned_holds = {}
        for reason, count in holds.items():
            if reason in _HOLD_REASONS and isinstance(count, int) \
                    and not isinstance(count, bool) and 0 < count <= _HOLD_MAX:
                cleaned_holds[reason] = count
            else:
                report.skip("state-shape")
        if cleaned_holds:
            out["holds"] = cleaned_holds
    return out


def _load_state(state_dir, eff, report):
    """Bounded, nofollow, strict typed load.

    The state file is opened O_NOFOLLOW|O_NONBLOCK (a symlink or FIFO is
    a typed reset, never read), required to be a REGULAR file, size-capped
    via fstat BEFORE reading, and the read loop itself can never exceed
    the cap even if the size raced. Parsing rejects non-finite constants
    and duplicate keys; every field is strictly shape-validated. Missing/
    oversized/unreadable/truncated/malformed/mistyped state resets
    EXPLICITLY (the walk rebuilds it; kernel dedupe protects mining) and
    never touches kernel-owned state files. Only the exact state file is
    read — leftover tmp files are ignored."""
    path = state_dir / STATE_FILE
    try:
        fd = os.open(str(path),
                     os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
                     | os.O_CLOEXEC)
    except FileNotFoundError:
        return _fresh_state()
    except OSError as exc:
        report.note(f"discovery state unopenable ({type(exc).__name__}) — "
                    "typed reset, walk rebuilds")
        return _fresh_state(report)
    try:
        st = os.fstat(fd)
        if not statmod.S_ISREG(st.st_mode):
            report.note("discovery state is not a regular file — typed "
                        "reset, walk rebuilds")
            return _fresh_state(report)
        if st.st_size > eff["state_max_bytes"]:
            report.note(f"discovery state oversize ({st.st_size} > "
                        f"{eff['state_max_bytes']} bytes) — typed reset, "
                        "walk rebuilds; coverage partial during rebuild")
            return _fresh_state(report)
        chunks = []
        left = eff["state_max_bytes"] + 1  # hard stop even if size raced
        got = 0
        while True:
            chunk = os.read(fd, min(65536, left))
            if not chunk:
                break
            chunks.append(chunk)
            got += len(chunk)
            left -= len(chunk)
            if got > eff["state_max_bytes"]:
                break
    except OSError as exc:
        report.note(f"discovery state unreadable ({exc}) — typed reset, "
                    "walk rebuilds")
        return _fresh_state(report)
    finally:
        os.close(fd)
    raw = b"".join(chunks)
    if len(raw) > eff["state_max_bytes"]:
        report.note(f"discovery state oversize (> {eff['state_max_bytes']} "
                    "bytes while reading) — typed reset, walk rebuilds")
        return _fresh_state(report)
    try:
        state = json.loads(raw.decode("utf-8"),
                           parse_constant=_reject_nonfinite,
                           object_pairs_hook=_no_dup_keys)
    except Exception:
        report.note("discovery state truncated/malformed — typed reset, "
                    "walk rebuilds; coverage partial during rebuild")
        return _fresh_state(report)
    if not isinstance(state, dict) or state.get("version") != STATE_VERSION:
        report.note("discovery state foreign/missing version — typed "
                    "reset, walk rebuilds")
        return _fresh_state(report)
    foreign = set(state) - _STATE_TOP_KEYS
    if foreign:
        report.note("foreign state fields stripped: "
                    f"{sorted(str(f) for f in foreign)[:4]}")
        report.skip("state-shape")
    state = {k: state[k] for k in _STATE_TOP_KEYS if k in state}
    rr = state.get("rr")
    state["rr"] = rr if isinstance(rr, int) and not isinstance(rr, bool) \
        and 0 <= rr < 2 ** 63 else 0
    roots = state.get("roots")
    if not isinstance(roots, dict):
        # parent probe: a version-1 state without "roots" must be a typed
        # reset — never an AttributeError
        report.note("discovery state roots missing/mistyped — typed "
                    "reset, walk rebuilds")
        return _fresh_state(report)
    kept = {}
    for key, rstate in roots.items():
        if not isinstance(key, str) or not key or "\x00" in key \
                or not isinstance(rstate, dict):
            report.skip("state-shape")
            if isinstance(key, str):
                report.dropped_roots.add(key)
            continue
        cleaned = _clean_root_state(rstate, eff, report)
        if cleaned is not None:
            kept[key] = cleaned
        else:
            # R4-F1: the record was dropped by the strict shape gate. The
            # tick gate must never treat that drop as a re-enrollment
            # channel for a link standing at the root.
            report.dropped_roots.add(key)
    state["roots"] = kept
    return state


class StateOversize(Exception):
    """A state save whose payload would exceed state_max_bytes. The write
    is refused BEFORE any file is created: the previous good state stays
    on disk, so a save can never manufacture the oversize state file
    whose next load would be a typed reset (R4-F1)."""


def _save_state(state_dir, state, cap=None):
    """Atomic fsynced write through a PRIVATE fence: random-named tmp
    created O_EXCL|O_NOFOLLOW 0600 (a pre-planted symlink or tmp file can
    never be followed or clobbered), fchmod 0600, atomic replace, dir
    fsync. A crashed write leaves the previous state; a concurrent
    writer's rename swaps whole files — readers never see a partial.
    The serialized payload is size-checked against `cap` (default
    state_max_bytes) before anything is written: an over-cap save raises
    StateOversize instead of creating the oversize file."""
    payload = _canonical(state)
    limit = DEFAULT_BOUNDS["state_max_bytes"] if cap is None else cap
    if len(payload.encode("utf-8")) > limit:
        raise StateOversize(
            f"discovery state save would exceed state_max_bytes "
            f"({len(payload.encode('utf-8'))} > {limit} bytes)")
    d = str(state_dir)
    tmp = os.path.join(d, f"{STATE_FILE}.tmp{os.getpid()}."
                          f"{os.urandom(6).hex()}")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL
                 | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w") as f:
            fd = None  # fdopen owns it now
            f.write(payload)
            f.flush()
            os.fsync(f.fileno())
        try:
            os.replace(tmp, os.path.join(d, STATE_FILE))
        except OSError:
            try:
                os.unlink(tmp)  # a failed replace leaves no tmp litter
            except OSError:
                pass
            raise
    finally:
        if fd is not None:
            os.close(fd)
    dfd = os.open(d, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        os.fsync(dfd)
    finally:
        os.close(dfd)


def _acquire_lock(state_dir, eff, report):
    """Open the lock O_NOFOLLOW (a planted symlink is a typed hold, not a
    follow), require a REGULAR file, tighten it 0600, and take flock with
    a BOUNDED wait — timeout is a typed HOLD tick, never an unbounded
    block. Returns the fd or None (held)."""
    path = state_dir / LOCK_FILE
    try:
        fd = os.open(str(path), os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW
                     | os.O_CLOEXEC, 0o600)
    except OSError as exc:
        report.note(f"discovery lock unopenable ({type(exc).__name__}) — "
                    "tick held, nothing enrolled")
        return None
    try:
        os.fchmod(fd, 0o600)
        if not statmod.S_ISREG(os.fstat(fd).st_mode):
            report.note("discovery lock is not a regular file — tick "
                        "held, nothing enrolled")
            os.close(fd)
            return None
        deadline = time.monotonic() + eff["lock_timeout"]
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return fd
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    report.note(f"discovery lock busy for "
                                f"{eff['lock_timeout']:g}s — typed HOLD, "
                                "nothing enrolled this tick")
                    os.close(fd)
                    return None
                time.sleep(0.02)
    except OSError as exc:
        report.note(f"discovery lock failed ({type(exc).__name__}) — "
                    "tick held, nothing enrolled")
        os.close(fd)
        return None


# ------------------------------------------------------------ the walk

_DIR_OPEN_FLAGS = (os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
                   | getattr(os, "O_NONBLOCK", 0)
                   | getattr(os, "O_CLOEXEC", 0))
_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
# Platform capability, decided once at import: descriptor-anchored walking
# needs dir_fd-aware open and fd-aware scandir on this platform.
_DESCRIPTOR_WALK = bool(_DIR_OPEN_FLAGS and _NOFOLLOW
                        and os.open in os.supports_dir_fd
                        and os.scandir in os.supports_fd)
# Selection-time revalidation is descriptor-relative (R4-F3) where dir_fd
# open + lstat exist; elsewhere the string-path fallback keeps its
# documented residual window.
_SELECTION_DIRFD = (os.open in os.supports_dir_fd
                    and os.lstat in os.supports_dir_fd)


def _open_root_anchor(root, alias):
    """Open the manifest root ONCE for this tick and return its descriptor.

    A root that was a real directory when the tick captured its identity is
    opened O_NOFOLLOW, so a root replaced by a link is refused, not followed.
    A declared alias (a symlink at capture time) is opened as named — the
    manifest alias semantics. Every frame of the tick is opened relative to
    this descriptor (see _open_confined_dir), so the root name is never
    resolved again inside the walk. Raises ENOTSUP where descriptor-anchored
    no-follow opens are unavailable: a named error, never an unconfined scan.
    The caller owns and must close the returned descriptor."""
    if not _DESCRIPTOR_WALK:
        raise OSError(errno.ENOTSUP,
                      "descriptor-anchored no-follow walk unavailable")
    flags = _DIR_OPEN_FLAGS if alias else (_DIR_OPEN_FLAGS | _NOFOLLOW)
    return os.open(root, flags)


def _fd_identity(fd):
    """st_dev:st_ino of the directory an open descriptor holds."""
    st = os.fstat(fd)
    return f"{st.st_dev}:{st.st_ino}"


def _name_identity(root, alias):
    """st_dev:st_ino the root NAME resolves to, read once after a sweep.
    A root that is not a declared alias is examined without following a
    link, so a link that replaced it reads as a link and the target's
    metadata is never read. Returns None when the name cannot be statted."""
    try:
        st = os.stat(root, follow_symlinks=bool(alias))
    except OSError:
        return None
    return f"{st.st_dev}:{st.st_ino}"


def _open_confined_dir(anchor, parts):
    """Open anchor/<parts> as a directory descriptor WITHOUT following any
    link below the root. The walk starts from a duplicate of the tick's root
    anchor (see _open_root_anchor) and opens every component O_NOFOLLOW
    relative to its parent's descriptor, so a component replaced by a link
    since the cursor was parked is refused here and never traversed. A
    replaced component reports ENOTDIR under O_DIRECTORY, so it is asked
    about (no-follow, parent-relative) before being classified: a link
    becomes ELOOP (a named replacement hold), anything else keeps its own
    errno. A platform without descriptor-anchored no-follow opens raises
    ENOTSUP, which the walk turns into a named hold — never an unconfined
    scan. The caller owns and must close the returned descriptor."""
    if not _DESCRIPTOR_WALK:
        raise OSError(errno.ENOTSUP,
                      "descriptor-anchored no-follow walk unavailable")
    cur = os.dup(anchor)
    try:
        for comp in parts:
            try:
                nxt = os.open(comp, _DIR_OPEN_FLAGS | _NOFOLLOW, dir_fd=cur)
            except NotADirectoryError:
                st = os.stat(comp, dir_fd=cur, follow_symlinks=False)
                if statmod.S_ISLNK(st.st_mode):
                    raise OSError(errno.ELOOP,
                                  "component replaced by a link") from None
                raise
            os.close(cur)
            cur = nxt
    except BaseException:
        os.close(cur)
        raise
    return cur


def _read_dir_entries(dfd, width_cap):
    """Read at most width_cap+1 entries from an OPEN directory descriptor
    then STOP iteration — an over-width directory is never materialized
    (the caller turns the +1 into a typed width HOLD). The entries' stat
    calls resolve through this descriptor, so the caller keeps it open
    until the entries are consumed."""
    out = []
    with os.scandir(dfd) as it:
        for ent in it:
            out.append(ent)
            if len(out) > width_cap:
                break
    return out


def _root_replaced(root, rstate, rep, why):
    """The root's identity cannot be proven for this sweep: a persisted,
    typed hold. Nothing under the root is trusted this tick, and the sweep
    is never complete over it. The hold is cleared only by a from-top sweep
    that re-tests the root."""
    rstate["complete"] = False
    _hold(rstate, "root-replaced")
    rep.skip("root-replaced")
    rep.note(f"root {root} {why} — typed debt, coverage partial")


def _walk_root(root, rstate, rep, bounds, stats, alias=False):
    """One bounded, resumable, no-follow DFS sweep of one manifest root.

    The root is opened once for the tick (the anchor) and its identity is
    proven against rstate["root_id"] before any entry is read; every frame
    is then opened relative to the anchor. After the sweep the root NAME is
    examined once more: a name that no longer resolves to the swept identity
    makes this sweep's rows unattributable, so it is a root-replaced hold.
    Returns the visit count (see _walk_frames). Every descriptor opened here
    is closed on every exit path, including budget stops and typed holds."""
    dir_fds = []
    anchor = None
    try:
        try:
            anchor = _open_root_anchor(root, alias)
        except OSError as exc:
            if exc.errno in (errno.ENOTDIR, errno.ELOOP):
                # the directory captured at tick start is now a link or a
                # non-directory: its identity changed, nothing is opened
                _root_replaced(root, rstate, rep,
                               "is no longer the directory captured at "
                               "tick start; nothing scanned")
            elif exc.errno == errno.ENOENT:
                # the root itself is unscannable: the sweep did NOT run —
                # typed error, never presented as a completed sweep
                rstate["sweep_error"] = "root vanished mid-sweep"
            else:
                rstate["sweep_error"] = f"{type(exc).__name__}: {exc}"[:80]
            return 0
        if _fd_identity(anchor) != rstate.get("root_id"):
            _root_replaced(root, rstate, rep,
                           "is not the identity captured at tick start; "
                           "nothing scanned")
            return 0
        visits = _walk_frames(root, rstate, rep, bounds, stats, dir_fds,
                              anchor)
        if _name_identity(root, alias) != rstate.get("root_id"):
            _root_replaced(root, rstate, rep,
                           "no longer resolves to the swept identity; this "
                           "sweep's rows are not attributable to the root")
        return visits
    finally:
        while dir_fds:
            os.close(dir_fds.pop())
        if anchor is not None:
            os.close(anchor)


def _walk_frames(root, rstate, rep, bounds, stats, dir_fds, anchor):
    """The sweep body. Each frame's directory is opened relative to the
    tick's root anchor, component by component, with O_NOFOLLOW (see
    _open_confined_dir), so the cursor's cached path is never trusted as a
    string to scandir and the root name is never resolved here.
    The frame's descriptor stays open while its entries are consumed and
    is released at the start of the next frame.

    The cursor is a stack of {dir, after} frames (last processed name per
    level), persisted between ticks; cached frames are re-validated here
    so a corrupted cursor can never scan outside the root. Progress is
    monotonic, so no subtree is starved by a restart-from-top and no tick
    ever rglobs the whole tree. A directory wider than max_names_per_dir
    is a typed width HOLD (subtree unsupported, backlog UNKNOWN) and the
    sweep is never marked complete while a hold stands. A cached directory
    that has been replaced by a link since the cursor was parked is a
    typed walk-dir-replaced HOLD, never followed. Returns the visit
    count — mutates rstate["walk"]/["files"], rep tallies, stats counter.
    """
    visits = 0
    if rstate.get("complete") or not rstate.get("walk"):
        # steady state, OR a finished cursor still carrying hold debt:
        # begin the next full re-sweep from the root. This reset is the
        # ONLY place persistent hold debt is cleared — a from-top sweep
        # must re-test every held subtree (hold again -> debt re-set,
        # clean -> swept) so debt clears after an actual hold-free
        # rescan, never by resuming a mid-sweep cursor and never by an
        # external reset.
        rstate["complete"] = False
        rstate["walk"] = [{"dir": "", "after": ""}]
        rstate.pop("holds", None)
        rstate.pop("width_debt", None)
    frames = rstate.get("walk")
    if _clean_frames(frames, bounds) is None or not frames:
        if frames:
            rep.skip("state-shape")  # cursor rebuilt: cached frames unsafe
        rstate["walk"] = frames = [{"dir": "", "after": ""}]
    files = rstate.setdefault("files", {})
    while frames:
        if visits >= bounds["max_dir_visits"] \
                or stats["used"] >= bounds["max_file_stats"]:
            return visits  # bounded stop: position persisted, partial
        # the previous frame's entries are fully consumed by now
        while dir_fds:
            os.close(dir_fds.pop())
        frame = frames[-1]
        parts = _safe_rel_parts(frame["dir"]) if frame["dir"] else []
        if parts is None:
            rep.skip("state-shape")
            rstate["walk"] = frames = [{"dir": "", "after": ""}]
            continue
        # every open ATTEMPT consumes the dir-visit budget — a failed
        # scan (EACCES hold) is real IO work and must trip the budget
        # check at the next loop-top, so a hold can end a tick early
        # with the debt already persisted
        visits += 1
        try:
            dfd = _open_confined_dir(anchor, parts)
            dir_fds.append(dfd)
            entries = _read_dir_entries(dfd, bounds["max_names_per_dir"])
        except FileNotFoundError:
            if len(frames) == 1 and not frame["dir"]:
                rstate["sweep_error"] = "root vanished mid-sweep"
                return visits
            frames.pop()  # stale cursor: dir vanished — typed, continue
            # fail closed for this sweep (a rename/mid-walk rename means
            # content moved out from under the cursor). The debt is
            # PERSISTED at detection (B-01 class: a per-tick flag was lost
            # when the budget stopped before the sweep ended, and a later
            # tick then read complete over a renamed subtree sorted behind
            # the cursor). The NEXT fresh from-top sweep re-tests it.
            _hold(rstate, "walk-dir-vanished")
            rep.skip("walk-dir-vanished")
            continue
        except NotADirectoryError:
            if len(frames) == 1 and not frame["dir"]:
                rstate["sweep_error"] = "root is not a directory"
                return visits
            frames.pop()
            _hold(rstate, "walk-dir-vanished")
            rep.skip("walk-dir-vanished")
            continue
        except OSError as exc:
            if len(frames) == 1 and not frame["dir"]:
                # the root itself is unscannable: the sweep did NOT run —
                # typed debt, never presented as a completed sweep
                rstate["sweep_error"] = f"{type(exc).__name__}: {exc}"[:80]
                return visits
            frames.pop()
            if exc.errno == errno.ELOOP:
                # a cached directory was replaced by a link since the
                # cursor was parked: the link is never followed, the
                # replacement is a named hold, and the sweep cannot complete
                _hold(rstate, "walk-dir-replaced")
                rep.skip("walk-dir-replaced")
                rep.note(f"root {root}: directory {frame['dir'] or '.'} was "
                         "replaced by a link since the cursor was parked — "
                         "typed debt, link not followed, contents UNKNOWN, "
                         "coverage partial")
                continue
            # a skipped subtree is a HOLD like a width hold: the sweep is
            # not complete, so coverage can never read "complete" over it
            rep.skip("subtree-unscannable")
            _hold(rstate, "subtree-unscannable")
            rep.note(f"root {root}: directory {frame['dir'] or '.'} "
                     f"unscannable ({type(exc).__name__}) — typed debt, "
                     "subtree skipped this sweep, contents UNKNOWN, "
                     "coverage partial")
            continue
        if len(entries) > bounds["max_names_per_dir"]:
            # width overflow detected at cap+1: HOLD, never materialize,
            # never serve a "first N" subset as if it were the content
            rep.skip("dir-width-hold")
            _hold(rstate, "dir-width-hold")
            rep.note(f"root {root}: directory {frame['dir'] or '.'} "
                     f"exceeds max_names_per_dir="
                     f"{bounds['max_names_per_dir']} — width HOLD, "
                     "subtree unsupported this sweep, contents UNKNOWN "
                     "backlog (raise the bound to sweep it)")
            frames.pop()
            continue
        entries.sort(key=lambda e: e.name)
        names = [e.name for e in entries]
        last = frame.get("after", "")
        i = bisect.bisect_right(names, last)
        descend = False
        while i < len(names):
            name = names[i]
            ent = entries[i]
            if name.startswith("."):
                rep.skip("dot-entry")
            elif ent.is_symlink():
                # never follow — file or directory symlink alike
                rep.skip("symlink")
            elif ent.is_dir(follow_symlinks=False):
                if len(frames) >= bounds["max_depth"]:
                    # content below max_depth is never enumerated: typed
                    # debt so the sweep can never claim complete over it
                    # (B-02: a counted skip alone let coverage read
                    # complete over the unvisited depth)
                    rep.skip("depth-exceeded")
                    _hold(rstate, "depth-exceeded")
                    rep.note(f"root {root}: depth cap "
                             f"{bounds['max_depth']} reached at "
                             f"{frame['dir'] or '.'}/{name} — subtree "
                             "beyond max_depth UNSWEPT, contents UNKNOWN")
                else:
                    # descend: the parent resumes after this child when
                    # the child's subtree is exhausted (popped)
                    child = os.path.join(frame["dir"], name)
                    frame["after"] = name
                    frames.append({"dir": child, "after": ""})
                    descend = True
                    break
            elif ent.is_file(follow_symlinks=False):
                if stats["used"] >= bounds["max_file_stats"]:
                    break  # budget stop: frame["after"] holds the exact
                           # last-processed name; the next tick resumes here
                stats["used"] += 1
                try:
                    st = ent.stat(follow_symlinks=False)
                except OSError:
                    st = None
                    rep.skip("nonregular")
                if st is None:
                    pass
                elif not name.endswith(".jsonl"):
                    rep.skip("extension")
                elif st.st_nlink > 1:
                    rep.skip("hardlink")  # no hardlink escape under roots
                elif st.st_size > bounds["max_file_bytes"]:
                    # an oversized file is never read or enrolled: typed
                    # debt so coverage stays partial over it (B-02)
                    rep.skip("oversized")
                    _hold(rstate, "oversized")
                    rep.note(f"oversized jsonl skipped under {root}: "
                             f"{os.path.join(frame['dir'], name)} "
                             f"({st.st_size} bytes) — typed debt, never "
                             "enrolled")
                else:
                    rel = os.path.join(frame["dir"], name)
                    ident = [st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns]
                    prev = files.get(rel)
                    if prev is None:
                        # the record cap gates only ROWS THAT WOULD BE NEW:
                        # a known file at exactly the cap must still advance
                        # the cursor and refresh its identity (B-06)
                        if len(files) >= bounds["max_files_per_root"]:
                            # a typed, per-root cause: the sweep parks here
                            # and must say why in roots[].holds
                            rep.skip("record-cap")
                            _hold(rstate, "record-cap")
                            rep.note(f"file-record cap "
                                     f"{bounds['max_files_per_root']} reached "
                                     f"under {root} — new files not recorded "
                                     "this tick; backlog grows, coverage "
                                     "partial")
                            break
                        files[rel] = ident
                        rep.newly += 1
                    elif prev != ident:
                        # replaced/truncated/grown since last visit — typed
                        # tally; read-time integrity stays kernel authority
                        files[rel] = ident
                        rep.skips["identity-changed"] = \
                            rep.skips.get("identity-changed", 0) + 1
            else:
                rep.skip("nonregular")
            i += 1
            frame["after"] = name
        if descend:
            continue
        if i >= len(names):
            # level exhausted -> pop; parent resumes after this child
            frames.pop()
            continue
        return visits  # bounded stop mid-level: position persisted
    if _holds_outstanding(rstate):
        # persistent debt stands: a hold was detected in this sweep or in
        # an earlier tick segment of it. The sweep is NOT complete (every
        # hold is persisted at detection, so budget stops cannot lose
        # it). The cursor restarts at the root and the debt is dropped
        # here, so the NEXT from-top sweep re-tests each held subtree and
        # re-records the hold on sight; a clean re-test completes. Debt is
        # never dropped while a sweep is still mid-cursor, and no external
        # reset clears it. The debt standing at this point is kept for THIS
        # tick's root report (B-07), since the reset below erases it.
        stats["retained_holds"] = dict(rstate.get("holds") or {})
        rstate["complete"] = False
        rstate["walk"] = [{"dir": "", "after": ""}]
        rstate.pop("holds", None)
        rstate.pop("width_debt", None)
    else:
        rstate["complete"] = True
    return visits


# ------------------------------------------------------------ enrollment

def _has_root_replaced(rstate):
    """True while a persisted root-replaced hold stands on this root."""
    holds = rstate.get("holds")
    return bool(isinstance(holds, dict) and holds.get("root-replaced", 0) > 0)


def _tick_start_alias(link_now, rstate, declared=False):
    """(alias, held) for one root, decided at tick start from an lstat of the
    root NAME (link_now), the persisted record, and the owner's manifest
    declaration on THIS tick (the only alias channel). Link-following is never re-inferred per tick and
    never inferred from the absence of state (R4-F1):

    - declared (bounds.discovery.aliases names this root true) and the name
      is a link now: a declared alias, followed as named.
    - no record (a typed reset dropped the state, a record was dropped by
      the shape gate, or a genuine first enrollment): a link is HELD — a
      reset is not owner alias enrollment.
    - alias True (persisted): a RECORD of a past declaration, never
      authority (R5-F3). A link is followed only when declared on this
      tick; undeclared, the link is HELD. A real directory is walked as
      a directory.
    - alias False: enrolled as a real directory; a link now is HELD and its
      target is never followed.
    - no alias record (legacy state, or one that does not parse): migrated,
      never adopted. A link now is held; a real directory is recorded as
      alias False by the caller."""
    if declared and link_now:
        return True, False
    if not isinstance(rstate, dict):
        # no record: a link standing at the root is a root-replaced hold,
        # never an adoption (reset ticks and first enrollments alike)
        return False, bool(link_now)
    if rstate.get("alias") is True:
        # R5-F3: a persisted alias is a RECORD of a past owner declaration,
        # never an authority. The manifest declaration is the only alias
        # channel, and it must stand on THIS tick: with the declaration
        # removed a link is held (root-replaced) and never followed; a
        # real directory at the path is walked as a directory.
        return False, bool(link_now)
    return False, bool(link_now)


def _held_root_entry(kind, p, rstate, rep, why, undeclared=False):
    """A durable root-replaced hold for a root that is NOT walked this tick:
    the hold is persisted on the root, its rows are not served, and the
    target of a link is never statted, opened or scanned. It stands until the
    path is a real directory with the enrolled identity again, or the owner
    declares the alias (R5-F1), or the owner re-enrolls the root. When the
    held name is an undeclared link with no enrolled record (a symlinked
    manifest FILE source, a first enrollment, or a post-reset link) the
    tick's finding is named `link-undeclared` (R5-F2) — an undeclared link,
    not a replaced directory — while the durable debt stays the same
    root-replaced hold."""
    rstate["complete"] = False
    _hold(rstate, "root-replaced")
    rep.skip("link-undeclared" if undeclared else "root-replaced")
    rep.note(f"root {p} {why} — durable hold, target not followed; coverage "
             "partial")
    return {"kind": kind, "root": p, "status": "root-replaced",
            "alias": False, "files_known": len(rstate["files"]),
            "files_enrolled": 0, "newly_discovered": 0,
            "walk_complete": False,
            "holds": dict(rstate.get("holds") or {}),
            "visits": 0, "file_stats": 0}


def _revalidate_selected(root, rel, rstate, eff, report, alias=False,
                         drifted=None):
    """Structural revalidation of ONE selected cache row against the real
    filesystem BEFORE the kernel ever sees the path: root identity still
    matches, every parent component is a real non-symlink directory, the
    leaf is a regular non-symlink st_nlink==1 .jsonl within the size
    bound, and the relative path re-validates as contained. False means
    the row is purged/held — never chosen.

    The root is opened ONCE, O_NOFOLLOW unless it is a declared alias, and
    every parent and the leaf are lstat'd RELATIVE TO THAT DESCRIPTOR
    (R4-F3): the per-component checks never resolve through the root name,
    so a swap landing after the sweep cannot route them to a target
    outside the root. When `drifted` is a set, a root whose identity could
    not be proven is recorded in it (R4-F4: the root must not read status
    ok for this tick). On a platform without dir_fd lstat the checks fall
    back to the string-path form (residual window documented)."""
    if _safe_rel_parts(rel) is None:
        report.skip("cache-row-invalid")
        return False
    if not rel.endswith(".jsonl"):
        report.skip("cache-purged-extension")
        return False
    if not _SELECTION_DIRFD:
        return _revalidate_selected_by_path(root, rel, rstate, eff, report,
                                            bool(alias), drifted)
    rfd = None
    cur = None  # the deepest proven parent descriptor (rfd at depth 0)
    try:
        try:
            flags = _DIR_OPEN_FLAGS if alias else (_DIR_OPEN_FLAGS | _NOFOLLOW)
            rfd = os.open(root, flags)
        except FileNotFoundError:
            report.skip("cache-purged-vanished")
            return False
        except OSError:
            # ELOOP (a link stands at a non-alias root name) or ENOTDIR
            # (a non-directory): the enrolled identity cannot be proven,
            # and no metadata beyond the root name itself was read
            rstate["complete"] = False
            report.skip("cache-purged-root-drift")
            if drifted is not None:
                drifted.add(root)
            return False
        st = os.fstat(rfd)
        if f"{st.st_dev}:{st.st_ino}" != rstate.get("root_id"):
            rstate["complete"] = False
            report.skip("cache-purged-root-drift")
            if drifted is not None:
                drifted.add(root)
            return False
        parts = _safe_rel_parts(rel)
        # walk the parents DESCRIPTOR-CHAINED: each component is lstat'd
        # and opened O_NOFOLLOW relative to its proven parent, so no
        # intermediate component is ever resolved by a path string (and
        # the kernel cannot follow a swapped intermediate to a target)
        cur = rfd
        for comp in parts[:-1]:
            pst = os.lstat(comp, dir_fd=cur)
            if statmod.S_ISLNK(pst.st_mode):
                report.skip("cache-purged-symlink")
                return False
            if not statmod.S_ISDIR(pst.st_mode):
                report.skip("cache-purged-nonregular")
                return False
            nxt = os.open(comp, _DIR_OPEN_FLAGS | _NOFOLLOW, dir_fd=cur)
            if cur is not rfd:
                os.close(cur)
            cur = nxt
        lst = os.lstat(parts[-1], dir_fd=cur)
        if statmod.S_ISLNK(lst.st_mode):
            report.skip("cache-purged-symlink")
            return False
        if not statmod.S_ISREG(lst.st_mode) or lst.st_nlink != 1:
            report.skip("cache-purged-nonregular")
            return False
        if lst.st_size > eff["max_file_bytes"]:
            report.skip("cache-purged-oversized")
            return False
    except FileNotFoundError:
        report.skip("cache-purged-vanished")
        return False
    except OSError:
        report.skip("cache-purged-nonregular")
        return False
    finally:
        if cur is not None and cur is not rfd:
            os.close(cur)
        if rfd is not None:
            os.close(rfd)
    return True


def _revalidate_selected_by_path(root, rel, rstate, eff, report, alias,
                                 drifted):
    """The no-dir_fd fallback: the same checks resolved through path
    strings (the R4-F3 window is open on such platforms and the doc names
    it). Kept for platform honesty only; Linux never takes this path."""
    try:
        # a root that is not a declared alias is examined WITHOUT following a
        # link: a root that has become one reads as the link's own identity,
        # so no target metadata is read before its rows are purged (R3-F2)
        st = os.stat(root, follow_symlinks=alias)
        if f"{st.st_dev}:{st.st_ino}" != rstate.get("root_id"):
            rstate["complete"] = False
            report.skip("cache-purged-root-drift")
            if drifted is not None:
                drifted.add(root)
            return False
        cur = root
        for comp in _safe_rel_parts(rel)[:-1]:
            cur = os.path.join(cur, comp)
            pst = os.lstat(cur)
            if statmod.S_ISLNK(pst.st_mode):
                report.skip("cache-purged-symlink")
                return False
            if not statmod.S_ISDIR(pst.st_mode):
                report.skip("cache-purged-nonregular")
                return False
        lst = os.lstat(os.path.join(root, rel))
        if statmod.S_ISLNK(lst.st_mode):
            report.skip("cache-purged-symlink")
            return False
        if not statmod.S_ISREG(lst.st_mode) or lst.st_nlink != 1:
            report.skip("cache-purged-nonregular")
            return False
        if lst.st_size > eff["max_file_bytes"]:
            report.skip("cache-purged-oversized")
            return False
    except FileNotFoundError:
        report.skip("cache-purged-vanished")
        return False
    except OSError:
        report.skip("cache-purged-nonregular")
        return False
    return True


def _held_result(sources, rep):
    """A held tick: plain files and explicit dict entries pass through
    (the kernel types them itself), but MANIFEST DIRECTORY roots are
    WITHHELD — a held tick never hands a raw directory to the kernel to
    re-create a not-a-regular-file gap. Nothing is enrolled, coverage
    stays partial — never zero-healthy, never complete."""
    withheld = 0
    expanded = {}
    for kind, entries in (sources or {}).items():
        out = []
        for item in (entries or []):
            if isinstance(item, (str, Path)):
                try:
                    # R4-F2: lstat, never isdir — a replaced root must not
                    # have its link target statted on a held tick either.
                    # Directories AND links are withheld (a held tick
                    # enrolls nothing anyway).
                    lm = os.lstat(str(item)).st_mode
                    if statmod.S_ISDIR(lm) or statmod.S_ISLNK(lm):
                        withheld += 1
                        continue
                except OSError:
                    pass  # unstatable: the kernel keeps typing it itself
            out.append(item)
        expanded[kind] = out
    if withheld:
        rep.note(f"{withheld} directory root(s) withheld from the kernel "
                 "this held tick — not-a-regular-file gaps not recreated; "
                 "corpus not enrolled, backlog UNKNOWN")
    return expanded, rep.to_dict(
        0, 0, "partial",
        "discovery HELD this tick (lock/state unusable) — nothing "
        "enrolled; files_known_total is an empty FLOOR, backlog UNKNOWN")


def expand_enrollments(sources, state_dir, bounds=None):
    """Fulfill the owner's directory-enrollment intention at the wrapper
    boundary: manifest-named directory roots become bounded fair cohorts
    of REVALIDATED regular .jsonl file paths; everything else passes
    through untouched. Returns (expanded_sources, discovery_report).

    NEVER reads corpus content, NEVER adds roots the manifest does not
    name, NEVER writes inside a root, NEVER marks anything closed, NEVER
    hands the kernel a cached path that did not pass selection-time
    revalidation against the authorized root."""
    eff, rep = resolve_bounds(bounds)
    state_dir = Path(state_dir).expanduser()
    try:
        state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        if state_dir.is_symlink() or not state_dir.is_dir():
            raise NotADirectoryError(str(state_dir))
    except OSError as exc:
        rep.note(f"state dir unusable ({type(exc).__name__}) — discovery "
                 "held, nothing enrolled")
        return _held_result(sources, rep)
    lock_fd = _acquire_lock(state_dir, eff, rep)
    if lock_fd is None:
        return _held_result(sources, rep)
    try:
        state = _load_state(state_dir, eff, rep)
        expanded = {}
        # directory identities already enrolled: per kind (a repeat within
        # one kind is one enrollment), and across kinds (named, not refused)
        seen_roots = set()
        seen_rids = set()
        # the serving ring: (kind, root_key, rel) in manifest order
        ring = []
        rrefs = {}
        # roots whose identity failed at selection time (R4-F4: such a
        # root must not read status ok for this tick)
        drifted = set()

        for kind, entries in (sources or {}).items():
            out_entries = []
            for item in (entries or []):
                if not isinstance(item, (str, Path)):
                    out_entries.append(item)  # explicit dict contract passes
                    continue
                p = str(item)
                # ---- tick-start link gate (before ANY follow-stat) ----
                # One lstat of the root name decides whether it is a link.
                # A root's link-following is the owner declaration on this
                # tick (R5-F3), never re-inferred: a root enrolled as a real directory that
                # is a link now is held, and its target is not statted,
                # opened or scanned.
                prev = state["roots"].get(p)
                st = None
                alias = False
                held = False
                try:
                    lst = None
                    try:
                        lst = os.lstat(p)
                    except (FileNotFoundError, NotADirectoryError):
                        lst = None
                    link_now = lst is not None and statmod.S_ISLNK(lst.st_mode)
                    # R4-F1/R5-F3: following a link requires the explicit
                    # owner declaration (bounds.discovery.aliases) this tick
                    # — never inferred per tick, never inferred from the
                    # absence of state.
                    declared = eff["aliases"].get(p) is True
                    alias, held = _tick_start_alias(link_now, prev, declared)
                    if not held:
                        if alias:
                            if os.path.isdir(p):
                                # declared alias: followed as named
                                st = os.stat(p)
                        elif lst is not None and statmod.S_ISDIR(lst.st_mode):
                            # real directory: its identity is the lstat's own
                            st = lst
                except OSError as exc:
                    rep.note(f"root {p} unstatable ({type(exc).__name__}) "
                             "— typed gap, corpus not enrolled this tick, "
                             "contents UNKNOWN, coverage NOT zero-healthy")
                    out_entries.append(item)
                    rep.roots.append({"kind": kind, "root": p,
                                      "status": f"error: {exc}"[:80],
                                      "alias": alias,
                                      "files_known": 0, "files_enrolled": 0,
                                      "newly_discovered": 0,
                                      "walk_complete": False})
                    continue
                if held:
                    # held is only ever set together with link_now, so the
                    # link's own lstat exists here (held implies lst is a
                    # link stat)
                    if not isinstance(prev, dict) \
                            or not isinstance(prev.get("files"), dict):
                        # R4-F1: a link with no usable record — after a
                        # typed reset, after a record drop, or on a genuine
                        # first enrollment — is NEVER adopted as an alias.
                        # The durable hold persists the LINK's own lstat
                        # identity; the target is never statted, opened or
                        # scanned. Only an owner declaration
                        # (bounds.discovery.aliases) or the owner restoring
                        # an identity-provable record releases it.
                        prev = {"root_id": f"{lst.st_dev}:{lst.st_ino}",
                                "complete": False,
                                "walk": [{"dir": "", "after": ""}],
                                "files": {}, "alias": False}
                        state["roots"][p] = prev
                        held_why = ("is an undeclared link with no enrolled "
                                    "record (symlinked file source, typed "
                                    "reset, dropped record, or first "
                                    "enrollment without an owner alias "
                                    "declaration)")
                        undeclared = True
                    elif prev.get("alias") is True:
                        # R5-F3: a persisted alias is a record of a past
                        # declaration; with no declaration on this tick the
                        # link is never followed.
                        held_why = ("is a link and its owner alias "
                                    "declaration is absent this tick — "
                                    "a persisted alias is a record of a "
                                    "past declaration, never authority")
                        undeclared = False
                    else:
                        held_why = ("was enrolled as a real directory and "
                                    "is now a link")
                        undeclared = False
                    rep.roots.append(_held_root_entry(kind, p, prev, rep,
                                                      held_why,
                                                      undeclared=undeclared))
                    rrefs[p] = prev
                    continue
                if st is None:
                    if not os.path.lexists(p):
                        # a named source that has vanished: typed gap —
                        # the corpus is NOT enrolled and coverage is NOT
                        # zero-healthy; the kernel keeps its own gap too
                        rep.note(f"root {p} missing — corpus not enrolled "
                                 "this tick, contents UNKNOWN, coverage "
                                 "NOT zero-healthy")
                        out_entries.append(item)
                        rep.roots.append({"kind": kind, "root": p,
                                          "status": "missing", "alias": False,
                                          "files_known": 0,
                                          "files_enrolled": 0,
                                          "newly_discovered": 0,
                                          "walk_complete": False,
                                          "visits": 0, "file_stats": 0})
                        continue
                    out_entries.append(item)  # plain file passes through
                    continue
                # ---- directory root (the owner-enrolled intention) ----
                root_key = p
                rid = f"{st.st_dev}:{st.st_ino}"
                if (kind, rid) in seen_roots:
                    # the same directory spelled again in one kind (trailing
                    # slash, '..', or a symlink alias): enrolled once per kind
                    rep.note(f"root {p} is the same directory as an earlier "
                             f"root of kind {kind} — enrolled once per kind; "
                             "this spelling is not walked again")
                    continue
                if rid in seen_rids:
                    rep.note(f"root {p} enrolled under multiple kinds — "
                             "honored as manifest authority, but each kind "
                             "mines the same bytes as its own stratum")
                seen_roots.add((kind, rid))
                seen_rids.add(rid)
                rstate = state["roots"].get(root_key)
                if not isinstance(rstate, dict) \
                        or not isinstance(rstate.get("files"), dict):
                    rstate = {"root_id": None, "complete": False,
                              "walk": [{"dir": "", "after": ""}],
                              "files": {}}
                status = "ok"
                if rstate.get("root_id") not in (None, rid):
                    if not alias and not declared \
                            and _has_root_replaced(rstate):
                        # a durable hold stands and the path is not the
                        # enrolled identity: it stays held. A root_id change
                        # never clears it, and a different directory is not
                        # adopted under a held root. R5-F1: an OWNER
                        # DECLARATION (bounds.discovery.aliases) releases
                        # the hold — the policy names the declaration as a
                        # release channel, so a real directory restored
                        # under a held name re-sweeps from the top under
                        # the declaration and re-reads ok once the carried
                        # debt clears.
                        rep.roots.append(_held_root_entry(
                            kind, p, rstate, rep,
                            "is not the enrolled directory while its "
                            "root-replaced hold stands"))
                        rrefs[root_key] = rstate
                        continue
                    # replaced root under the same path: typed reset; the
                    # kernel's per-file
                    # lineage checks stay the read-time authority for any
                    # cursor this invalidates
                    rep.note(f"root replaced under {p} (identity "
                             f"{rstate.get('root_id')} -> {rid}) — discovery "
                             "reset; kernel lineage checks remain read-time "
                             "authority")
                    carried = {}
                    if _has_root_replaced(rstate):
                        carried = {"root-replaced":
                                   rstate["holds"]["root-replaced"]}
                    rstate = {"root_id": rid, "complete": False,
                              "walk": [{"dir": "", "after": ""}],
                              "files": {}, "alias": alias}
                    if carried:
                        # the debt survives the reset until a from-top
                        # sweep re-tests the root (it is not dropped here)
                        rstate["holds"] = carried
                    status = "root-replaced"
                rstate["root_id"] = rid
                rstate["alias"] = alias
                before_known = len(rstate["files"])
                # per-root stat budget: no root can starve another's
                # discovery by consuming a shared bound
                rstats = {"used": 0}
                replaced_before = rep.skips.get("root-replaced", 0)
                visits = _walk_root(p, rstate, rep, eff, rstats, alias)
                if rep.skips.get("root-replaced", 0) > replaced_before:
                    # a root-replaced hold raised in this tick: never `ok`
                    status = "root-replaced"
                sweep_error = rstate.pop("sweep_error", None)
                if sweep_error:
                    status = f"error: {sweep_error}"[:80]
                state["roots"][root_key] = rstate
                rrefs[root_key] = rstate
                ring.extend((kind, root_key, rel)
                            for rel in sorted(rstate["files"]))
                rep.roots.append({"kind": kind, "root": p, "status": status,
                                  "alias": alias,
                                  "files_known": len(rstate["files"]),
                                  "files_enrolled": 0,  # filled below
                                  "newly_discovered":
                                      len(rstate["files"]) - before_known,
                                  "walk_complete":
                                      bool(rstate["complete"]),
                                  # retained hold debt carried across ticks
                                  # (B-07): a later report still names the
                                  # cause of an incomplete root. Bounded:
                                  # at most one count per typed hold reason.
                                  "holds": {
                                      **(rstats.get("retained_holds") or {}),
                                      **(rstate.get("holds") or {})},
                                  "visits": visits,
                                  "file_stats": rstats["used"]})
            expanded[kind] = out_entries

        # ---- fair serving ring (kernel CSR-02 analogue at the discovery
        # boundary): at most cohort_cap REVALIDATED discovered files per
        # tick, taken from a persisted round-robin offset over the FULL
        # discovered list. Every selected row is re-checked against the
        # real filesystem first; vanished/replaced/invalid rows are
        # PURGED (typed tally) and never chosen. Every surviving file is
        # re-enrolled within one ring cycle, newly discovered files join
        # the same ring — no latest-only starvation, no old-subtree
        # starvation.
        enrolled_by_root = {}
        purged_any = False
        total = len(ring)
        consumed = 0
        if total:
            rr = state["rr"] % total
            served = 0
            while served < eff["cohort_cap"] and consumed < total:
                kind, root_key, rel = ring[(rr + consumed) % total]
                consumed += 1
                rstate = rrefs[root_key]
                if _revalidate_selected(root_key, rel, rstate, eff, rep,
                                        bool(rstate.get("alias")), drifted):
                    expanded.setdefault(kind, [])
                    expanded[kind].append(os.path.join(root_key, rel))
                    enrolled_by_root[(kind, root_key)] = \
                        enrolled_by_root.get((kind, root_key), 0) + 1
                    served += 1
                else:
                    rstate["files"].pop(rel, None)  # purge, never choose
                    purged_any = True
            state["rr"] = (rr + consumed) % total
        for r in rep.roots:
            r["files_enrolled"] = enrolled_by_root.get(
                (r["kind"], r["root"]), 0)
            rs = rrefs.get(r["root"])
            if rs is not None:
                r["files_known"] = len(rs["files"])
                # selection can clear completeness (a root that became a
                # link after its sweep); the report must say so
                r["walk_complete"] = bool(rs["complete"]) \
                    and r["walk_complete"]
                # R4-F4: a root that drifted at selection never reads
                # status ok for the tick its rows were purged in
                if r["status"] == "ok" and r["root"] in drifted:
                    r["status"] = "root-replaced"

        state["updated_at"] = _now()
        save_failed = None
        try:
            _save_state(state_dir, state, eff["state_max_bytes"])
        except StateOversize as exc:
            # R4-F1: the save refuses to create an oversize state file.
            # The previous good state stays on disk, so the next load is
            # never an oversize reset caused by this adapter's own write.
            save_failed = "state-oversize"
            rep.skip("state-oversize")
            rep.note(f"{exc} — typed hold, previous good state kept, "
                     "persistence NOT confirmed, backlog UNKNOWN")
        except OSError as exc:
            # B-03: a state write failure is a typed HOLD like lock
            # contention — never an uncaught exception that crashes the
            # timer. This tick's cohorts still serve (every row was
            # revalidated), but persistence is NOT confirmed: coverage
            # partial with the named reason, and the next tick re-derives
            # the walk from the last confirmed state.
            save_failed = type(exc).__name__
            rep.note(f"discovery state save failed ({save_failed}) — "
                     "persistence NOT confirmed, next tick re-derives from "
                     "the last confirmed state; coverage partial, backlog "
                     "UNKNOWN")

        files_known = sum(r["files_known"] for r in rep.roots)
        enrolled = sum(r["files_enrolled"] for r in rep.roots)
        bad_roots = [r for r in rep.roots if r["status"] != "ok"]
        all_complete = rep.roots and all(r["walk_complete"] for r in rep.roots)
        if any(r["status"].startswith("error") for r in rep.roots):
            coverage = "error"
            coverage_note = ("a root could not be enumerated — discovered "
                             "counts are floors, unseen backlog UNKNOWN")
        elif save_failed:
            coverage = "partial"
            coverage_note = (f"discovery state save failed "
                             f"({save_failed}) — cohorts served this tick "
                             "but persistence NOT confirmed; coverage "
                             "partial, backlog UNKNOWN")
        elif bad_roots or not rep.roots or not all_complete or purged_any:
            coverage = "partial"
            coverage_note = ("bounded sweep incomplete, held, or cache "
                             "rows purged — files_known_total is a "
                             "discovered FLOOR; unvisited regions are "
                             "UNKNOWN backlog, never a zero denominator "
                             "or a complete subset")
            # B-02: name every hold detected THIS tick, so partial coverage
            # carries its reason and not only a counter. A hold carried
            # from an earlier tick is not repeated here (the sweep restarts
            # and re-detects it); the root stays walk_complete=False.
            named = [f"{k}={rep.skips[k]}"
                     for k in _HOLD_REASONS + ("link-undeclared",)
                     if rep.skips.get(k)]
            if named:
                coverage_note += ("; holds named this tick: "
                                  + ", ".join(named))
            if purged_any:
                rep.note("stale cache rows purged at selection time — "
                         "coverage partial for this tick")
        else:
            coverage = "complete"
            coverage_note = ("full hold-free sweep finished this tick; "
                             "files known are floors as of visit time — "
                             "files created after a root's sweep are "
                             "found next cycle, and partial-record "
                             "closure stays kernel authority (never "
                             "inferred from mtime)")
        return expanded, rep.to_dict(files_known, enrolled, coverage,
                                     coverage_note)
    finally:
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
        finally:
            os.close(lock_fd)
