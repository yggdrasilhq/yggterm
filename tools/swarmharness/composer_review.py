#!/usr/bin/env python3
"""composer_review — advisory brain-pair proposal review (truthful gate).

Runs after each composer tick. When the outbox gains NEW proposal content
since the last dispatch marker, it stages an immutable snapshot of the exact
canonical proposal bytes under a content-bound batch identity, writes a
criterion-bound checkpoint brief, runs the configured reviewer headlessly,
and accepts the batch ONLY when the reviewer output validates in full.

Truth laws (owner ygg4 repair unit, 2026-10-29):

- Identity is content-bound. Every proposal id is the hash of its canonical
  JSON bytes (every field covered — no '?' fallback), and the batch id
  additionally covers the review protocol version. A same-count outbox with
  changed content is a NEW batch; an unchanged replay is idempotent. A row
  with duplicate JSON keys (any nesting depth) or keys that collide after
  Unicode normalization has no unambiguous field set and is a typed
  non-canonical hold, never an identity that silently drops a field.
- The reviewer output must bind to the exact batch: one typed verdict line
  per proposal id (accept|rebut|defer + a reason) and a footer echoing THIS
  batch id with counts matching the real proposal distribution. VERDICT-
  shaped lines are validated across the WHOLE response, and BATCH is a
  reserved line-leading token: any BATCH-shaped line that is not the one
  valid footer — malformed, duplicate, or wrong-id with bogus counts —
  rejects the whole response. Trailing commentary that is not verdict- or
  BATCH-shaped stays tolerated. A bare "BATCH" substring, a fabricated or
  wrong batch id, wrong/duplicate/missing ids or counts, a partial or
  malformed response, a nonzero exit, a timeout, an absent transport, or a
  storage failure NEVER advance the success marker. Review debt is retained
  and retried under a bounded cooldown instead of being hidden; storage
  faults AFTER the reviewer ran enter the same retry accounting, and the
  retry ledger itself must be readable AND writable before any paid call —
  a broken ledger blocks dispatch (fail-closed) rather than letting cooldown
  be silently defeated.
- A malformed/partial outbox is a typed observable hold: the last marker is
  never clobbered, prior verdict records are preserved, and the hold is
  appended to review-holds.jsonl. Concurrent dispatches serialize on a
  state lock; a stale outbox basis (changed while the review ran) is
  rejected without applying its verdict.
- The checkpoint brief carries the proposals' evidence inline (bounded)
  and points at the staged snapshot (outbox-snapshot.jsonl) as the
  authoritative bytes, so the reviewer can always read the full record.
- The verdicts are ADVISORY brain-pair triage only — proposed to the owning
  campaign boards. The marker is NOT independent worker-completion
  acceptance, NOT a canonical completion receipt, and executes no repairs.
  A model failure retains review debt.

All paths $HOME-relative: runs on any host with a composer install.
"""
from dataclasses import asdict, dataclass, replace
import errno
import fcntl
import hashlib
import json
import math
import os
import re
import secrets
import stat
import subprocess
import sys
import tempfile
import time
import unicodedata
import uuid
from pathlib import Path
from typing import Any

try:  # package import (tools.swarmharness.*)
    from . import brain_observations as bo
    from . import brain_route as br
    from . import swarmconfig as sc
except ImportError:  # script/flat import (composer-tick.py, composer_deploy.sh)
    import brain_observations as bo
    import brain_route as br
    import swarmconfig as sc

REVIEW_PROTOCOL = "composer-review-v2"

STATE = Path(os.environ.get(
    "COMPOSER_STATE", str(Path.home() / ".yggterm/swarm/composer")))
OUTBOX = STATE / "outbox.jsonl"
MARKER = STATE / "dispatch.json"
REVIEWS = STATE / "reviews"
LOCK = STATE / "review.lock"
ATTEMPTS = STATE / "review-attempts.json"
HOLDS = STATE / "review-holds.jsonl"
OBSERVATIONS = STATE / "observations.jsonl"
NEEDS = STATE / "needs.json"
CURSORS = STATE / "cursors.json"

BOARD = "infra/meta"
# Brain route authority: the schema-3 swarm config (swarmconfig.load) through
# brain_route.resolve_brain_route. There is no model or effort constant here.
# COMPOSER_REVIEW_MODEL / COMPOSER_REVIEW_EFFORT may only narrow that route.
LEDGER = STATE / "brain-route-ledger.json"
TIMEOUT_S = float(os.environ.get("COMPOSER_REVIEW_TIMEOUT_S", "540"))
COOLDOWN_S = float(os.environ.get("COMPOSER_REVIEW_COOLDOWN_S", "900"))
MAX_CONSECUTIVE_FAILURES = int(
    os.environ.get("COMPOSER_REVIEW_MAX_FAILURES", "3"))
SILENT = os.environ.get("COMPOSER_REVIEW_SILENT") == "1"

SNAPSHOT_NAME = "outbox-snapshot.jsonl"
MIN_REASON_CHARS = 10
# Case/plural tolerant on STRUCTURE; every binding property (batch id, id
# set, counts vs real dispositions, dedupe, reason length) stays strict.
VERDICT_RE = re.compile(
    r"^VERDICT\s+([0-9a-f]{16})\s+(accept|rebut|defer)\s+(?:—|--|-)\s+(.+)$",
    re.IGNORECASE)
FOOTER_RE = re.compile(
    r"^BATCH\s+([0-9a-f]{16})\s+reviewed=(\d+)\s+accepts?=(\d+)\s+"
    r"rebuts?=(\d+)\s+defers?=(\d+)\s*$", re.IGNORECASE)


def _now():
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _nfc(v):
    """Unicode-normalize recursively so two encodings of the SAME string
    (NFC vs NFD) carry one identity, not two. A dict whose keys collide
    after normalization raises ValueError: silently dropping a field would
    change the row's content while identity claimed to cover every field."""
    if isinstance(v, str):
        return unicodedata.normalize("NFC", v)
    if isinstance(v, list):
        return [_nfc(x) for x in v]
    if isinstance(v, dict):
        out = {}
        for k, x in v.items():
            nk = _nfc(k)
            if nk in out:
                raise ValueError(
                    f"key-normalization collision: two keys normalize to "
                    f"{nk!r} — the row has no unambiguous field set")
            out[nk] = _nfc(x)
        return out
    return v


def _canonical(row):
    """Deterministic serialization — the bytes identity is bound to. NFC-
    normalized, true UTF-8 (no \\u escaping of non-ASCII, RFC 8785 style);
    NaN/Infinity are refused (ValueError): they have no canonical form; a
    key-normalization collision is refused for the same reason (F-1). The
    encode/decode round-trip is lossless AND makes lone Unicode surrogates
    raise (UnicodeEncodeError, a ValueError) HERE — at the canonical check
    the loader types them non-canonical — instead of crashing identity
    computation later: identity bytes must be UTF-8-encodable by
    construction."""
    text = json.dumps(_nfc(row), sort_keys=True, separators=(",", ":"),
                      allow_nan=False, ensure_ascii=False)
    return text.encode("utf-8").decode("utf-8")


def proposal_identity(row):
    """Content-bound proposal id over the canonical bytes: any field change
    (including unknown fields) yields a different id."""
    return hashlib.sha256(_canonical(row).encode()).hexdigest()[:16]


def batch_identity(ids):
    """Batch id covers the review protocol version plus the exact set of
    proposal ids; row count alone can never collide."""
    return hashlib.sha256(
        (REVIEW_PROTOCOL + "\n" + "\n".join(sorted(ids))).encode()
    ).hexdigest()[:16]


def build_batch(rows):
    """-> (batch_id, entries). Identical duplicate rows collapse to one
    proposal (same content, same id)."""
    by_id = {}
    for r in rows:
        by_id.setdefault(proposal_identity(r), r)
    ids = sorted(by_id)
    return batch_identity(ids), [{"id": i, "row": by_id[i]} for i in ids]


def _no_duplicate_keys(pairs):
    """json object_pairs_hook that refuses duplicate keys at ANY nesting
    depth: json.loads otherwise silently keeps the last value and the
    first key's evidence is discarded before the NFC collision check can
    ever see it (editor finding F-5, round-4 review)."""
    seen = set()
    for k, _ in pairs:
        if k in seen:
            raise ValueError(f"duplicate JSON key {k!r} in one object")
        seen.add(k)
    return dict(pairs)


def load_outbox_bytes(data):
    """-> (rows, faults) over ONE raw byte read (the same bytes the basis
    digest covers, so parse and basis can never disagree). Partial/
    malformed lines are typed, never raised."""
    faults, rows = [], []
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as e:
        return [], [{"line": 0, "fault": "undecodable-outbox",
                     "detail": str(e)[:120]}]
    for ln, line in enumerate(text.splitlines(), 1):
        if not line.strip():
            continue
        try:
            row = json.loads(line, object_pairs_hook=_no_duplicate_keys)
        except json.JSONDecodeError as e:
            faults.append({"line": ln, "fault": "malformed-json",
                           "detail": str(e)[:120]})
            continue
        except ValueError as e:
            faults.append({"line": ln, "fault": "duplicate-key",
                           "detail": str(e)[:120]})
            continue
        if not isinstance(row, dict):
            faults.append({"line": ln, "fault": "not-an-object"})
            continue
        try:
            _canonical(row)
        except ValueError as e:
            faults.append({"line": ln, "fault": "non-canonical-row",
                           "detail": str(e)[:120] or
                           "row has no canonical JSON form"})
            continue
        rows.append(row)
    return rows, faults


def load_outbox(path=None):
    """Wrapper for callers that just want the current file parsed."""
    try:
        return load_outbox_bytes(Path(path or OUTBOX).read_bytes())
    except OSError as e:
        return [], [{"line": 0, "fault": "unreadable-outbox",
                     "detail": str(e)[:120]}]


def observation_count():
    try:
        with OBSERVATIONS.open(encoding="utf-8") as f:
            return sum(1 for _ in f)
    except (OSError, UnicodeError):
        return 0


def needs_state():
    try:
        d = json.loads(NEEDS.read_text(encoding="utf-8"))
        return {"available": bool(d.get("available")),
                "reason": str(d.get("reason", ""))[:120]}
    except (OSError, ValueError):
        return {"available": False, "reason": "needs snapshot absent"}


def resource_bound():
    """Native read bound actually reached by the miner (cursor bytes), when
    the state carries it; absence is stated, never invented."""
    try:
        cur = json.loads(CURSORS.read_text(encoding="utf-8"))
        total = sum(int(c.get("offset", 0)) for c in cur.values()
                    if isinstance(c, dict))
        return {"sources_tracked": len(cur), "bytes_cursor_total": total}
    except (OSError, ValueError, TypeError):
        return {"sources_tracked": 0, "bytes_cursor_total": 0,
                "note": "cursor state absent"}


def _redact(detail):
    if _MANAGED_REDACT and not isinstance(detail, _Fixed):
        return _REDACTED_DETAIL
    return detail


def record_hold(status, detail, batch=None):
    """Append-only typed hold log — prior records are never rewritten."""
    row = {"at": _now(), "status": status, "detail": str(_redact(detail))[:400]}
    if batch:
        row["batch"] = batch
    try:
        HOLDS.parent.mkdir(parents=True, exist_ok=True)
        with HOLDS.open("a", encoding="utf-8") as f:
            f.write(json.dumps(row) + "\n")
    except (OSError, UnicodeError):
        pass  # the typed stdout record remains the observable
    return row


def load_attempts():
    try:
        raw = ATTEMPTS.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError("retry ledger must be an object")
    count = data.get("consecutive_failures", 0)
    if type(count) is not int or count < 0:
        raise ValueError("retry failure count must be a nonnegative integer")
    epoch = data.get("last_failure_epoch")
    if epoch is not None or count:
        try:
            valid_epoch = (type(epoch) in (int, float)
                           and math.isfinite(epoch) and epoch >= 0)
        except OverflowError:
            valid_epoch = False
        if not valid_epoch:
            raise ValueError("retry failure epoch must be finite and nonnegative")
    for key in ("last_failure_at", "last_failure_reason", "last_batch"):
        if key in data and not isinstance(data[key], str):
            raise ValueError(f"retry {key} must be text")
    return data


def _failure_reason(reason):
    """In a managed run only the fixed reason prefix is persisted: the text after
    the first colon is exception or reviewer-derived detail."""
    reason = str(reason)
    if _MANAGED_REDACT:
        return reason.split(":", 1)[0].strip()[:64]
    return reason[:200]


def record_failure(reason, batch=None):
    """Persist one failure into the retry ledger. A write failure here is
    tolerated ONLY because the admission gate below refuses any paid
    transport call while the ledger is unusable: at most one invocation
    can run unaccounted per ledger-breakage event (the gate blocks every
    subsequent dispatch until the ledger is repaired), so cooldown can
    never be silently defeated (editor finding F-7, round-4 review)."""
    try:
        a = load_attempts()
    except (OSError, UnicodeError, ValueError):
        # Preserve corrupt or unavailable history. The next admission holds;
        # never erase a broken retry bound by treating it as zero failures.
        return None
    a["consecutive_failures"] = int(a.get("consecutive_failures", 0)) + 1
    a["last_failure_at"] = _now()
    a["last_failure_epoch"] = time.time()
    a["last_failure_reason"] = _failure_reason(reason)
    if batch:
        a["last_batch"] = batch
    try:
        ATTEMPTS.write_text(json.dumps(a, indent=1), encoding="utf-8")
    except (OSError, UnicodeError):
        pass
    return a


def attempts_ledger_usable():
    """Fail-closed admission gate, checked BEFORE any paid transport
    invocation. The ledger must be readable AND writable, or bounded
    retry accounting is unprovable: load_attempts would report an empty
    history and cooldown would never engage. Returns None when usable,
    else the typed fault string."""
    try:
        load_attempts()
    except (OSError, UnicodeError, ValueError) as e:
        return f"retry ledger invalid or unreadable: {str(e)[:120]}"
    try:
        if ATTEMPTS.exists():
            with ATTEMPTS.open("a", encoding="utf-8"):
                pass
        else:
            # An absent ledger means no failures. Probe writability in a
            # separate file: stale-basis and staging holds must not leave an
            # empty, invalid JSON ledger that prevents the next healthy retry.
            with tempfile.NamedTemporaryFile(
                    dir=ATTEMPTS.parent, prefix=".retry-probe-") as probe:
                probe.write(b"{}\n")
                probe.flush()
                os.fsync(probe.fileno())
    except (OSError, UnicodeError) as e:
        return f"retry ledger unwritable: {str(e)[:120]}"
    return None


def record_success():
    try:
        if ATTEMPTS.exists():
            ATTEMPTS.unlink()
    except OSError:
        pass


def cooldown_active():
    a = load_attempts()
    if int(a.get("consecutive_failures", 0)) < MAX_CONSECUTIVE_FAILURES:
        return None
    epoch = a.get("last_failure_epoch")
    if not isinstance(epoch, (int, float)):
        return None
    elapsed = time.time() - epoch
    if elapsed < COOLDOWN_S:
        return {"retry_in_s": int(COOLDOWN_S - elapsed),
                "consecutive_failures": a.get("consecutive_failures"),
                "last_failure_reason": a.get("last_failure_reason")}
    return None


def read_marker():
    try:
        return json.loads(MARKER.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def snapshot_digest(batch_dir):
    p = batch_dir / SNAPSHOT_NAME
    if not p.exists():
        return None
    return hashlib.sha256(p.read_bytes()).hexdigest()


def _sync_dir_path(path):
    directory = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def _write_private_evidence(batch_dir, filename, text):
    """Managed reviewer payload: written ONLY into the batch's private 0700
    ``private-evidence`` directory (uid-owned, no symlink), as a random
    ``O_EXCL`` 0600 temp file that is fsynced, renamed over the target and
    followed by a directory fsync. Success means the entry is durable."""
    evidence_dir = Path(batch_dir) / "private-evidence"
    mkdir_durable(evidence_dir, floor=Path(batch_dir))
    ensure_private_dir(evidence_dir)
    durable_write_text(evidence_dir / filename, text, private=True)
    return evidence_dir / filename


_ATTEMPT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_ARTIFACT_KEY_BY_NAME = {
    "verdict.md": "verdict_md_sha256",
    "verdict.json": "verdict_json_sha256",
    "native-session.json": "native_session_sha256",
}


def _write_private_attempt_artifact(batch_dir, attempt_id: str, filename: str, text: str) -> tuple[Path, str]:
    """Write an immutable attempt-specific managed artifact under
    ``<batch_dir>/private-evidence/attempts/<attempt_id>/<filename>`` using
    ``O_CREAT|O_EXCL`` (never overwrites), fsyncing file and directory."""
    if type(attempt_id) is not str or _ATTEMPT_ID_RE.fullmatch(attempt_id) is None:
        raise OSError("invalid attempt id")
    if filename not in _ARTIFACT_KEY_BY_NAME:
        raise OSError("invalid artifact name")
    evidence_dir = Path(batch_dir) / "private-evidence"
    mkdir_durable(evidence_dir, floor=Path(batch_dir))
    ensure_private_dir(evidence_dir)
    attempts_dir = evidence_dir / "attempts"
    mkdir_durable(attempts_dir, floor=evidence_dir)
    ensure_private_dir(attempts_dir)
    attempt_dir = attempts_dir / attempt_id
    mkdir_durable(attempt_dir, floor=attempts_dir)
    ensure_private_dir(attempt_dir)
    target = attempt_dir / filename
    data = text.encode("utf-8")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(target, flags, 0o600)
    try:
        view = memoryview(data)
        sent = 0
        while sent < len(data):
            written = os.write(fd, view[sent:])
            if written <= 0:
                raise OSError("short write")
            sent += written
        os.fsync(fd)
    except BaseException:
        os.close(fd)
        raise
    os.close(fd)
    _sync_dir_path(attempt_dir)
    return target, hashlib.sha256(data).hexdigest()


def read_managed_artifact(filename: str, *, marker: dict | None = None,
                          state_root: Path | str | None = None) -> str:
    """Resolve and verify an artifact against the state's dispatch marker.

    An explicitly supplied marker must match the state-local marker, so callers
    cannot combine a previously read marker with a different dispatch.
    """
    if filename not in _ARTIFACT_KEY_BY_NAME:
        raise ValueError("unknown_artifact_name")
    root = Path(STATE if state_root is None else state_root).resolve()
    if state_root is None:
        m = read_marker() if marker is None else marker
    else:
        marker_path = (root / "dispatch.json").resolve()
        if not marker_path.is_relative_to(root):
            raise ValueError("marker_outside_state")
        m = json.loads(marker_path.read_text(encoding="utf-8"))
        if marker is not None and marker != m:
            raise ValueError("marker_changed")
    if (not isinstance(m, dict)
            or m.get("protocol") != REVIEW_PROTOCOL
            or m.get("status") != "advisory-ok"):
        raise ValueError("marker_not_advisory_ok")
    artifacts = m.get("artifacts")
    if not isinstance(artifacts, dict):
        raise ValueError("marker_missing_artifacts")
    attempt_id = artifacts.get("attempt_id") or m.get("attempt_id")
    if type(attempt_id) is not str or _ATTEMPT_ID_RE.fullmatch(attempt_id) is None:
        raise ValueError("marker_invalid_attempt_id")
    expected_sha = artifacts.get(_ARTIFACT_KEY_BY_NAME[filename])
    if not _is_sha256_hex(expected_sha):
        raise ValueError("marker_missing_artifact_digest")
    review_dir = m.get("review_dir")
    if type(review_dir) is not str or not review_dir:
        raise ValueError("marker_missing_review_dir")
    directory = Path(review_dir)
    if not directory.is_absolute():
        directory = root / directory
    path = (directory / "private-evidence" / "attempts" / attempt_id / filename).resolve()
    if not path.is_relative_to(root) or not directory.resolve().is_relative_to(root):
        raise ValueError("marker_review_dir_outside_state")
    raw = _read_capped(path, _MANAGED_OUTPUT_CAP * 4)
    if raw is None:
        raise FileNotFoundError(str(path))
    if hashlib.sha256(raw).hexdigest() != expected_sha:
        raise ValueError("artifact_digest_mismatch")
    return raw.decode("utf-8")


def stage_snapshot(batch_dir, entries):
    """Write once; an existing snapshot for this batch dir must match byte
    for byte — batch records are immutable. Returns the digest or None on
    conflict."""
    payload = "".join(_canonical(e["row"]) + "\n" for e in entries)
    digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()
    existing = snapshot_digest(batch_dir)
    if existing is not None:
        return digest if existing == digest else None
    mkdir_durable(batch_dir, floor=STATE.parent)
    durable_write_text(batch_dir / SNAPSHOT_NAME, payload)
    return digest


def _evidence_lines(ev):
    """Bounded inline evidence for one proposal: the first rows verbatim,
    the rest pointed at the staged snapshot. A non-list evidence field is
    still shown, never silently counted away."""
    if not isinstance(ev, list):
        ev = [ev]
    out = []
    for i, row in enumerate(ev[:3]):
        try:
            text = json.dumps(row, sort_keys=True, ensure_ascii=False)
        except (TypeError, ValueError):
            text = repr(row)
        out.append(f"    [{i}] {text[:400]}")
    if len(ev) > 3:
        out.append(f"    ... {len(ev) - 3} more evidence row(s) — read the "
                   f"full bytes from {SNAPSHOT_NAME}")
    return out


def _snapshot_delimiters(snapshot_bytes: bytes) -> tuple[bytes, bytes]:
    digest = hashlib.sha256(snapshot_bytes).hexdigest()
    return (f"<<<SNAPSHOT sha256={digest} len={len(snapshot_bytes)}>>>\n".encode(),
            f"<<<END SNAPSHOT sha256={digest}>>>\n".encode())


def embed_snapshot_in_brief(brief_bytes: bytes, snapshot_bytes: bytes) -> bytes:
    """Return ``brief_bytes`` with ``snapshot_bytes`` embedded inline between
    digest-bound delimiters so the admitted brief carries the exact snapshot bytes."""
    begin, end = _snapshot_delimiters(snapshot_bytes)
    tail = b"" if snapshot_bytes.endswith(b"\n") else b"\n"
    return (
        brief_bytes
        + b"\n"
        + begin
        + snapshot_bytes
        + tail
        + end
    )


def brief_contains_snapshot(brief_bytes: bytes, snapshot_bytes: bytes) -> bool:
    """True iff ``brief_bytes`` contains ``snapshot_bytes`` verbatim between the
    digest-bound snapshot delimiters at the end of the brief."""
    if type(brief_bytes) is not bytes or type(snapshot_bytes) is not bytes:
        return False
    begin, end = _snapshot_delimiters(snapshot_bytes)
    tail = b"" if snapshot_bytes.endswith(b"\n") else b"\n"
    frame_len = len(begin) + len(snapshot_bytes) + len(tail) + len(end)
    if len(brief_bytes) < frame_len:
        return False
    frame = brief_bytes[-frame_len:]
    embedded = frame[len(begin):len(begin) + len(snapshot_bytes)]
    return (frame.startswith(begin) and frame.endswith(tail + end)
            and len(embedded) == len(snapshot_bytes)
            and hashlib.sha256(embedded).digest() == hashlib.sha256(snapshot_bytes).digest()
            and embedded == snapshot_bytes)


def stage_brief(batch_dir, batch, entries):
    """Criterion-bound checkpoint brief: baseline, evidence, falsifier,
    missingness and the native read bound — then the exact output contract.
    The evidence is shown inline (bounded) and the staged snapshot is
    explicitly pointed at: the reviewer can always reach the complete
    canonical proposal bytes, so the count-only summary can never be the
    whole story. Returns the brief text (written by the caller, so write
    errors stay typed at the dispatch site)."""
    blocks = []
    for e in entries:
        r = e["row"]
        ev = r.get("evidence")
        if isinstance(ev, list):
            ev_rows = ev
        elif ev is None:
            ev_rows = []
        else:
            # a non-list evidence field is still evidence: shown as one
            # row, never counted away and never a crash (editor finding
            # F-8, round-4 review)
            ev_rows = [ev]
        blocks.append(
            f"- {e['id']} pattern={r.get('pattern_id', '(none)')} "
            f"detector={r.get('detector_id', '(none)')}:"
            f"{r.get('detector_version', '(none)')} "
            f"lane={r.get('lane', '(none)')}\n"
            f"  assertion: {str(r.get('assertion', '(missing)'))[:300]}\n"
            f"  falsifier: {str(r.get('disproof', '(missing)'))[:300]}\n"
            f"  evidence rows: {len(ev_rows)}"
            + ("" if ev_rows else "  [MISSINGNESS: no machine-checkable "
                                   "evidence rows attached — treat as defer "
                                   "candidate]")
            + ("\n" + "\n".join(_evidence_lines(ev_rows)) if ev_rows else ""))
    bound = resource_bound()
    needs = needs_state()
    needs_line = (f"needs snapshot: available"
                  if needs.get("available") else
                  f"needs snapshot: UNAVAILABLE ({needs.get('reason')})")
    n = len(entries)
    return f"""# Composer outbox review — batch {batch} (advisory, automatic)

You are the brain-pair reviewer for the fleet lesson miner. This is an
ADVISORY triage of CANDIDATE fault patterns (unverified symptoms by kernel
law). You are NOT executing repairs; your verdicts are proposals for the
owning campaign boards.

## Checkpoint baseline
- protocol: {REVIEW_PROTOCOL}; batch: {batch}; proposals: {n}
- miner observations on record: {observation_count()}
- {needs_line}
- miner read bound reached: {bound["bytes_cursor_total"]} cursor bytes over
  {bound["sources_tracked"]} tracked source(s)

## Proposal snapshot (authoritative bytes)
The complete canonical proposal bytes for THIS batch — every field,
including the full evidence rows summarized above — are staged in THIS
directory as {SNAPSHOT_NAME}. Read it before deciding: the summaries below
are bounded, the snapshot is the record.

## Proposals (evidence + falsifier + missingness)
{chr(10).join(blocks)}

## Rules
- accept = "worth a repair work-item on the owning campaign"; rebut must
  name the disconfirming evidence class; defer names the missing
  measurement. Patterns need >=2 recurrences to be eligible —
  single-observation proposals should usually be defer.
- Your output binds to THIS batch. Return EXACTLY one verdict line per
  proposal id above, then the footer as the final line:

VERDICT <proposal-id> accept|rebut|defer — <one-paragraph basis>
...
BATCH {batch} reviewed={n} accepts=<a> rebut=<r> defers=<d>

- The counts must match your own verdict lines exactly. Any other batch id,
  id set, or count makes the whole review invalid. EVERY VERDICT-shaped
  line anywhere in your output is validated against these rules — place
  all verdict lines before the footer, never repeat one, and keep any
  trailing commentary free of verdict-shaped text.
"""


def host_id():
    """This machine's fleet identity: the host claim a route observation makes."""
    return os.uname().nodename.split(".")[0].lower()


def claude_projects_dir():
    return Path.home() / ".claude" / "projects"


# The production quota source, supplied by the managed entry (never by a runner): a
# factory ``(cfg, host, now_epoch) -> (profile_ref -> quota mapping | None)`` built
# over the registered native producer. Set by ``main`` for the duration of one run.
_QUOTA_SOURCE_FACTORY = None


def observation_source(cfg, now_epoch, host):
    """Local evidence -> typed route observations (brain_observations.collect).
    Without a quota source (the legacy direct path) every route HOLDs
    (``observation_missing``); the managed tick supplies one built from the native
    observation path, which holds the same way when no fresh observation exists."""
    factory = _QUOTA_SOURCE_FACTORY
    quota_source = factory(cfg, host, now_epoch) if factory is not None else None
    return bo.collect(cfg, role="reviewer", now_epoch=now_epoch, host_id=host,
                      projects_dir=claude_projects_dir(), quota_source=quota_source)


def select_route(host, now_epoch):
    """The reviewer brain for this dispatch, read from the activated schema-3
    config. Returns (selection, next_ledger, revision). Raises br.BrainHold."""
    loaded = sc.load()
    # Owner deny latches intersect EVERY mode (sc.load contract): an unreadable
    # owner stop must contain, never reopen. Mirrors review_policy._controls,
    # which holds on any non-empty denials — including the __denies_corrupt__
    # sentinel a corrupt deny store produces.
    denials = loaded.get("denials")
    if not isinstance(denials, dict) or denials:
        keys = sorted(denials) if isinstance(denials, dict) else ["<not-a-dict>"]
        raise br.BrainHold("owner_deny_or_unknown", f"denials={keys}")
    # Raw-latch parity with review_policy._controls (repair R3-5): the parsed
    # denials view drops EXPIRED latches, but an expired owner stop must not
    # reopen coordination any more than it reopens editorial observation —
    # any raw latch holds, whatever its expiry, and an unreadable raw store
    # fails closed.
    try:
        raw = json.loads(sc._read_storage_text(sc._deny_path(sc.DEFAULT_STATE)))
    except FileNotFoundError:
        raw = {"latches": {}}  # no store yet: nothing to hold on
    except (OSError, ValueError, UnicodeError) as e:
        raise br.BrainHold("owner_deny_or_unknown",
                           f"deny store unreadable: {e!r}"[:200]) from None
    latches = raw.get("latches") if isinstance(raw, dict) else None
    if not isinstance(latches, dict):
        raise br.BrainHold("owner_deny_or_unknown", "deny store malformed")
    if latches:
        raise br.BrainHold("owner_deny_or_unknown",
                           f"raw latches={sorted(latches)} "
                           f"(expired included: parity with review_policy)")
    mode = loaded.get("mode")
    faults = loaded.get("faults") or []
    source = loaded.get("source")
    codes = sorted({str(f.get("code")) for f in faults})
    if mode == "active":
        if not isinstance(loaded.get("config"), dict):
            raise br.BrainHold("config_not_active", "active without a config mapping")
        # Parity with review_policy's admitted-config gate: an active route
        # runs only on a fault-free load from a verified release/checkpoint.
        if faults:
            raise br.BrainHold("config_not_admitted", f"faults={codes}")
        if source not in ("release", "checkpoint"):
            raise br.BrainHold("config_not_admitted", f"source={source!r}")
    elif mode == "last_good":
        # A recovered config chain exists but fails the admission invariants
        # (faults present, source not a verified release/checkpoint):
        # review R1 BR-1. Containment-only keeps its established code below.
        raise br.BrainHold("config_not_admitted",
                           f"mode={mode} faults={codes} source={source!r}")
    else:
        raise br.BrainHold("config_not_active", f"mode={mode} faults={codes}")
    cfg = loaded["config"]
    observations = observation_source(cfg, now_epoch, host)
    if _QUOTA_SOURCE_FACTORY is not None:
        # a native quota acquisition takes real time: freshness is judged at the
        # moment the observations are USED, never at a sample taken before them
        now_epoch = max(now_epoch, int(time.time()))
    ledger = br.load_ledger(LEDGER)
    pins = {}
    for key, env_name in (("model", "COMPOSER_REVIEW_MODEL"),
                          ("effort", "COMPOSER_REVIEW_EFFORT")):
        value = os.environ.get(env_name)
        if value:
            pins[key] = value
    selection, next_ledger = br.resolve_brain_route(
        cfg, "reviewer", observations, now_epoch=now_epoch, ledger=ledger,
        pins=pins or None)
    return selection, next_ledger, loaded.get("revision")


def transport_argv(selection, transport, prompt, session_id):
    """argv built ONLY from the selection. Codex is refused until its native
    attestation is proven (brain_route docstring); it never dispatches."""
    adapter = selection["adapter_ref"]
    if adapter == "consult-codex-v1":
        raise br.BrainHold("attestation-unproven",
                           "codex rollout turn_context is unproven; verdict not admitted")
    if adapter == "consult-claude-v1":
        # the prompt stays positional and directly after -p: --tools is variadic
        return [transport, "-p", prompt,
                "--model", selection["model"],
                "--effort", selection["native_effort"],
                "--session-id", session_id,
                "--tools", "Read"]
    raise br.BrainHold("harness-route-unsupported",
                       f"no dispatch route for adapter {adapter!r}")


def resolve_transport(adapter_ref=None):
    """The reviewer transport binary for the selected adapter. Never silently
    downgrades: a missing transport is a typed unavailability, not a cheaper
    model. COMPOSER_REVIEW_BIN locates the binary only; it selects no brain."""
    env_bin = os.environ.get("COMPOSER_REVIEW_BIN")
    if env_bin:
        p = Path(env_bin)
        return str(p) if p.is_file() else None
    name = "claude" if adapter_ref == "consult-claude-v1" else "codex"
    ynpm = Path.home() / f".yggterm/ynpm/bin/{name}"
    if ynpm.is_file():
        return str(ynpm)
    return name  # PATH fallback


_VERDICT_SCHEMA_CODES = frozenset({
    "empty_stdout",
    "missing_batch_footer",
    "multiple_batch_footers",
    "batch_mismatch",
    "malformed_batch_line",
    "malformed_verdict_line",
    "unknown_proposal_id",
    "duplicate_proposal_id",
    "reason_too_short",
    "missing_verdicts",
    "footer_reviewed_mismatch",
    "footer_count_mismatch",
    "footer_count_out_of_range",
})
_MAX_FOOTER_COUNT_DIGITS = 20


def _verdict_schema_error(code: str) -> ValueError:
    if code not in _VERDICT_SCHEMA_CODES:
        code = "malformed_verdict_line"
    return ValueError(f"verdict_schema:{code}")


def parse_verdict(stdout, expected_ids, expected_batch):
    """Strict typed validation of the reviewer output. Returns
    (verdicts, counts); raises ValueError('verdict_schema:<code>') with a
    closed-set fixed code (no raw reviewer text in exception message or args).
    Prose, markdown fences and structural case/plural variants are
    tolerated; every binding property (batch id, id set, counts, dedupe,
    reason length) is not. VERDICT-shaped lines are validated across the
    WHOLE response, not only above the footer: permitted trailing
    commentary must never conceal an unknown, duplicate, contradictory or
    malformed verdict line."""
    raw = [l.strip() for l in (stdout or "").splitlines() if l.strip()]
    # markdown fence lines (``` or ```lang) are wrapping, never content
    lines = [l for l in raw if not l.startswith("```")]
    if not lines:
        raise _verdict_schema_error("empty_stdout")
    footers = [(i, FOOTER_RE.match(l)) for i, l in enumerate(lines)
               if FOOTER_RE.match(l)]
    if not footers:
        raise _verdict_schema_error("missing_batch_footer")
    if len(footers) > 1:
        raise _verdict_schema_error("multiple_batch_footers")
    _, footer = footers[0]
    footer_line = footer.group(0)
    if footer.group(1).lower() != expected_batch:
        raise _verdict_schema_error("batch_mismatch")
    # BATCH is a reserved line-leading token: any BATCH-shaped line that is
    # not the ONE valid footer — a malformed footer, a second footer, a
    # wrong-id footer with bogus counts — rejects the whole response.
    # Ordinary commentary that merely mentions BATCH mid-line stays
    # tolerated (editor finding F-6, round-4 review).
    for l in lines:
        if l.upper().startswith("BATCH") and l != footer_line:
            raise _verdict_schema_error("malformed_batch_line")
    verdicts = {}
    for l in lines:
        if not l.upper().startswith("VERDICT"):
            continue
        m = VERDICT_RE.match(l)
        if not m:
            raise _verdict_schema_error("malformed_verdict_line")
        pid = m.group(1).lower()
        disp = m.group(2).lower()
        reason = m.group(3).strip()
        if pid not in expected_ids:
            raise _verdict_schema_error("unknown_proposal_id")
        if pid in verdicts:
            raise _verdict_schema_error("duplicate_proposal_id")
        if len(reason) < MIN_REASON_CHARS:
            raise _verdict_schema_error("reason_too_short")
        verdicts[pid] = {"disposition": disp, "reason": reason}
    missing = [i for i in expected_ids if i not in verdicts]
    if missing:
        raise _verdict_schema_error("missing_verdicts")
    dist = {
        "accepts": sum(1 for v in verdicts.values()
                       if v["disposition"] == "accept"),
        "rebut": sum(1 for v in verdicts.values()
                     if v["disposition"] == "rebut"),
        "defers": sum(1 for v in verdicts.values()
                      if v["disposition"] == "defer")}
    if any(len(footer.group(idx)) > _MAX_FOOTER_COUNT_DIGITS for idx in range(2, 6)):
        raise _verdict_schema_error("footer_count_out_of_range")
    try:
        footer_counts = tuple(int(footer.group(idx)) for idx in range(2, 6))
    except ValueError:
        raise _verdict_schema_error("footer_count_out_of_range") from None
    if footer_counts[0] != len(expected_ids):
        raise _verdict_schema_error("footer_reviewed_mismatch")
    for key, idx in (("accepts", 3), ("rebut", 4), ("defers", 5)):
        if footer_counts[idx - 2] != dist[key]:
            raise _verdict_schema_error("footer_count_mismatch")
    return verdicts, {"reviewed": len(expected_ids), **dist}


def post_board(body, host):
    """One advisory note post per completed review cycle; board append via
    the shared dataset file (msgboard may be absent on this host)."""
    if SILENT:
        return "silent(test)"
    try:
        p = Path.home() / "data/msggraph/boards/infra/meta/board.jsonl"
        if not p.exists():
            return "board-absent"
        post = {"ts": _now(), "board": BOARD,
                "from": {"row_uuid": f"composer-review-{host}",
                         "harness": "composer-review", "seat": None},
                "kind": "note", "body": body[:3500]}
        with p.open("a", encoding="utf-8") as f:
            f.write(json.dumps(post) + "\n")
        return "posted"
    except (OSError, UnicodeError) as e:
        return "board-error" if _MANAGED_REDACT else f"board-error: {e}"


def _fsync_directory(directory):
    # one directory-sync primitive for every durable path
    _sync_dir_path(directory)


_O_CLOEXEC = getattr(os, "O_CLOEXEC", 0)


def _private_dir_fd(directory, *, require_private):
    """Open ``directory`` (no symlink) and, when ``require_private``, insist it is
    a uid-owned directory that is not accessible to group or others."""
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | _O_CLOEXEC)
    try:
        st = os.fstat(fd)
        if require_private and (st.st_uid != os.geteuid() or (st.st_mode & 0o077) != 0):
            raise OSError(errno.EACCES, "evidence directory is not private")
    except BaseException:
        os.close(fd)
        raise
    return fd


def ensure_private_dir(directory):
    """Create (or tighten) ``directory`` as a private 0700 evidence directory."""
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | _O_CLOEXEC)
    try:
        st = os.fstat(fd)
        if st.st_uid != os.geteuid():
            raise OSError(errno.EACCES, "evidence directory not owned by this user")
        if (st.st_mode & 0o077) != 0:
            os.fchmod(fd, 0o700)
    finally:
        os.close(fd)


def mkdir_durable(directory, floor=None):
    """``mkdir -p`` that makes the whole path durable: every directory from
    ``directory`` up to (and including the child of) ``floor`` has its PARENT
    fsynced on EVERY call, whether or not this call created it, so a retry
    after a failed parent fsync re-establishes durability instead of seeing the
    directory already present and skipping the fsync. ``floor`` defaults to
    ``directory.parent``; ``floor`` itself is only ensured to exist."""
    directory = Path(directory)
    floor = Path(floor) if floor is not None else directory.parent
    floor.mkdir(parents=True, exist_ok=True)  # infrastructure above the path
    chain = []
    cur = directory
    while cur != floor and cur.parent != cur:
        chain.append(cur)
        cur = cur.parent
    for path in reversed(chain):
        try:
            path.mkdir()
        except FileExistsError:
            pass
        _fsync_directory(path.parent)


def durable_write_text(path, text, *, private=False):
    """Crash-durable replace: write a RANDOM-named sibling temp file created
    ``O_CREAT|O_EXCL|O_NOFOLLOW`` mode 0600 (never following a planted link),
    fsync it, rename it over the target, then fsync the directory. Success is
    claimed only after the directory entry is durable; any failure removes the
    temp file and leaves the old content. ``private=True`` also requires the
    directory itself to be a private uid-owned directory."""
    path = Path(path)
    dir_fd = _private_dir_fd(path.parent, require_private=private)
    tmp_name = f".{path.name}.{secrets.token_hex(8)}.tmp"
    try:
        fd = os.open(tmp_name,
                     os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | _O_CLOEXEC,
                     0o600, dir_fd=dir_fd)
        try:
            try:
                data = text.encode("utf-8")
                view = memoryview(data)
                while view:
                    view = view[os.write(fd, view):]
                os.fsync(fd)
            finally:
                os.close(fd)
            os.rename(tmp_name, path.name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
        except BaseException:
            try:
                os.unlink(tmp_name, dir_fd=dir_fd)
            except OSError:
                pass
            raise
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)


def _retract_marker(batch):
    """A marker rename that may not be durable must not read as success: replace
    it with an explicitly uncommitted marker (fsync errors ignored), else remove it."""
    payload = json.dumps({"protocol": REVIEW_PROTOCOL, "batch": batch,
                          "status": "storage-uncommitted"}, indent=1) + "\n"
    try:
        durable_write_text(MARKER, payload)
        return
    except (OSError, UnicodeError):
        pass
    try:
        dir_fd = _private_dir_fd(MARKER.parent, require_private=False)
        try:
            tmp_name = f".{MARKER.name}.{secrets.token_hex(8)}.tmp"
            fd = os.open(tmp_name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
                         | _O_CLOEXEC, 0o600, dir_fd=dir_fd)
            try:
                os.write(fd, payload.encode("utf-8"))
            finally:
                os.close(fd)
            os.rename(tmp_name, MARKER.name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
        finally:
            os.close(dir_fd)
        return
    except OSError:
        pass
    try:
        MARKER.unlink()
    except OSError:
        pass


def write_marker(payload):
    """Atomic marker write; a corrupt previous marker is preserved as
    evidence instead of being silently destroyed. If the new marker was
    published but cannot be proven durable, it is retracted before the error
    propagates, so an uncommitted ``advisory-ok`` is never left to be trusted."""
    prev_raw = None
    try:
        prev_raw = MARKER.read_text(encoding="utf-8")
    except OSError:
        prev_raw = None
    except UnicodeError:
        prev_raw = ""  # undecodable bytes == corrupt
    if prev_raw is not None:
        try:
            json.loads(prev_raw)
        except ValueError:
            try:
                MARKER.rename(MARKER.with_name(
                    f"dispatch.corrupt-{int(time.time())}.json"))
            except OSError:
                pass
    try:
        durable_write_text(MARKER, json.dumps(payload, indent=1) + "\n")
    except BaseException:
        if payload.get("status") == "advisory-ok" and _marker_published(payload):
            _retract_marker(payload.get("batch"))
        raise


def _marker_durable():
    """fsync the marker file and its directory NOW: a marker another run published
    is believed only once its bytes and its directory entry are confirmed durable."""
    try:
        fd = os.open(MARKER, os.O_RDONLY | os.O_NOFOLLOW | _O_CLOEXEC)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
        _sync_dir_path(MARKER.parent)
    except OSError:
        return False
    return True


def _marker_published(payload):
    """True when the marker on disk is the one just written (rename happened)."""
    try:
        on_disk = json.loads(MARKER.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeError):
        return False
    return on_disk.get("status") == payload.get("status") and on_disk.get("batch") == payload.get("batch")


def _emit(payload):
    print(json.dumps(payload))


# Managed runs emit and log FIXED codes only: free-form detail is exception text,
# route facts or reviewer output, none of which may reach stdout or the hold log.
_MANAGED_REDACT = False
_REDACTED_DETAIL = "managed-detail-redacted"


class _Fixed(str):
    """A detail that is a fixed code, safe to emit and log in a managed run."""


def _hold_exit(status, detail, batch=None, rc=2):
    detail = _redact(detail)
    record_hold(status, detail, batch)
    if status.startswith("hold:"):
        kind = "hold"
    elif status.startswith("review-unavailable"):
        kind = "review-unavailable"
    elif status.startswith("review-rejected"):
        kind = "review-rejected"
    else:
        kind = "review-failed"
    _emit({"review": kind, "status": status, "batch": batch,
           "debt": "retained", "detail": str(detail)[:200]})
    return rc


def _route_hold(h, batch=None):
    """A typed route HOLD: the status is the BrainHold code, verbatim. It
    never touches the retry ledger, so it never starts a cooldown."""
    detail = str(h.detail or "")
    if h.reasons:
        detail = (detail + " reasons=" + ",".join(h.reasons))[:300]
    return _hold_exit(f"hold:{h.code}", detail, batch)


_MANAGED_INTENT = "managed-review-intent.json"
# Recovery state lives INSIDE the enrolled private evidence root (a ``recovery``
# subtree beside ``ops``), like the rest of the managed state: one binding file per
# batch, one refusal marker per refused result, and the decision ledger.
_RECOVERY_DIR = "recovery"
_RECOVERY_LEDGER_NAME = "ledger.jsonl"
_MANAGED_OUTPUT_CAP = 1024 * 1024
_DIRECT_REVIEW = object()


@dataclass(frozen=True)
class ManagedReviewRequest:
    batch: str
    batch_dir: Path
    outbox_sha256: str
    snapshot_sha256: str
    snapshot: bytes
    brief: bytes
    route: bytes
    intent_id: str = ""

    @property
    def digest(self):
        # No session expectation: the child generates its own native session, and
        # the runner's verified receipt is the only session this batch can bind to.
        values = [
            "composer-managed-review-v1", self.batch, self.outbox_sha256,
            str(self.batch_dir), self.snapshot_sha256, hashlib.sha256(self.snapshot).hexdigest(),
            hashlib.sha256(self.brief).hexdigest(), hashlib.sha256(self.route).hexdigest(),
        ]
        return hashlib.sha256(json.dumps(values, separators=(",", ":")).encode()).hexdigest()


def native_session_valid(session) -> bool:
    """The one native-session validator, shared by the managed runner (before lease
    release) and the verdict path: a bounded run of printable non-space ASCII.
    Empty, padded, whitespace, control and non-ASCII values are refused."""
    return (type(session) is str and 0 < len(session) <= 256
            and all(33 <= ord(char) <= 126 for char in session))


# Typed pre-effect holds the managed runner raises that keep their own status.
_TYPED_RUNNER_HOLDS = frozenset({
    "activation_route_unqualified", "managed_not_enrolled", "managed_dispatch_unavailable"})
_REASON_RE = re.compile(r"^[a-z0-9_]{1,64}$")
# The CLOSED set of reasons a typed hold may carry to stdout and the hold log. A
# pattern match is not enough: any lowercase token can smuggle private payload, so
# only these fixed diagnostics (the enrollment factory's own reasons) are emitted.
_FIXED_HOLD_REASONS = frozenset(
    {"refused_before_dispatch", "invalid_config", "injected_dependency_refused",
     "invalid_dependencies", "enrollment_path_missing", "enrollment_unreadable",
     "enrollment_malformed", "enrollment_not_object", "enrollment_unknown_keys",
     "unsupported_enrollment_schema", "enrollment_disabled",
     "enrollment_malformed_enabled", "enrollment_missing_route_or_producer",
     "enrollment_missing_lease_authority", "enrollment_missing_dispatch_root",
     "enrollment_invalid_authorizer_policy", "enrollment_too_large",
     "lease_authority_unreadable", "lease_authority_filesystem_unverified",
     "lease_authority_not_local_filesystem", "lease_authority_remote_schema",
     "lease_authority_route_unresolved", "lease_authority_unavailable",
     "dispatch_root_unreadable",
     "qualification_decision_absent", "unqualified_harness_or_producer",
     "dispatch_assembly_unavailable", "producer_registration_unbound",
     "receipt_authority_unavailable", "enrollment_marker_unwritable",
     # O5: the local lease authority form is refused on the installed path
     "lease_authority_local_refused",
     # production dispatch assembly (composer_managed_assembly): build-time holds
     "dispatch_assembly_schema", "dispatch_assembly_roots_overlap",
     "dispatch_assembly_config_outside_evidence", "dispatch_assembly_state_outside_evidence",
     "dispatch_assembly_requires_remote_authority",
     "dispatch_assembly_producer_unsupported", "dispatch_assembly_executable_unallowed",
     "dispatch_assembly_executable_unresolved", "dispatch_assembly_producer_unavailable",
     "dispatch_assembly_log_unavailable", "dispatch_assembly_policy_unavailable",
     "dispatch_assembly_gate_unavailable", "dispatch_assembly_broker_unavailable",
     "dispatch_assembly_reviews_unavailable",
     "dispatch_assembly_dispatcher_unavailable",
     # ... and prepare-time holds (a typed pre-effect refusal of one dispatch)
     "dispatch_assembly_authority_unavailable", "dispatch_assembly_storage_failed",
     "dispatch_assembly_prepare_failed", "dispatch_assembly_route_mismatch",
     "dispatch_assembly_account_unenrolled", "dispatch_assembly_batch_invalid",
     "dispatch_assembly_job_unavailable", "dispatch_assembly_planning_held",
     "dispatch_assembly_reservation_held", "dispatch_assembly_activation_held",
     "dispatch_assembly_snapshot_not_in_brief",
     "binding_unwritten", "binding_invalid"}
    | {f"{prefix}_{suffix}"
       for prefix in ("enrollment", "lease_authority", "dispatch_root",
                      "assembly_state_root", "assembly_claude_config_dir")
       for suffix in ("not_absolute", "outside_home", "path_components",
                      "home_unavailable", "ancestor_untrusted",
                      "ancestor_unavailable", "parent_not_private", "absent",
                      "unreadable", "not_directory", "not_regular_file",
                      "not_private")})


def _is_sha256_hex(value):
    return (type(value) is str and len(value) == 64
            and all(ch in "0123456789abcdef" for ch in value))


@dataclass(frozen=True)
class ManagedNativeReceipt:
    session: str
    account_id: str
    host_id: str
    attestation: br.Attestation


@dataclass(frozen=True)
class ManagedTerminalReceipt:
    terminal_digest: str
    journal_digest: str
    invocation_sha256: str
    child_exit_sha256: str
    start_receipt_sha256: str
    job_id: str
    attempt_id: str
    operation_id: str
    lease_state: str
    lease_terminal_ref: str


class ManagedHold(Exception):
    """Typed pre-effect refusal raised by a runner stand-in that cannot dispatch."""

    def __init__(self, code, **detail):
        self.code = code
        self.detail = detail
        self.no_retry_authorized = True
        super().__init__(code)


class ManagedHoldRunner:
    """A managed "runner" that can only refuse. It holds a typed code before any
    dispatch, so it needs no receipt authority and records no start intent: nothing
    it does can have an effect. Only this exact class is exempt (never a subclass)."""

    __slots__ = ("hold_code", "reason", "detail", "receipt_authority")

    def __init__(self, hold_code, *, reason, detail=None, receipt_authority=None):
        self.hold_code = hold_code
        self.reason = reason
        self.detail = dict(detail or {})
        self.receipt_authority = receipt_authority

    def __call__(self, request):
        raise ManagedHold(self.hold_code, reason=self.reason, **self.detail)


_JOURNAL_ZERO = "0" * 64
# Written by the managed runner into its operation directory before the lease release;
# its canonical digest is the lease terminal reference.
_TERMINAL_EVIDENCE = "terminal-evidence.json"


def _read_capped(path, cap):
    """Bytes of a regular file no larger than `cap`, or None."""
    try:
        fd = os.open(str(path), os.O_RDONLY | os.O_NOFOLLOW)
    except OSError:
        return None
    try:
        chunks, total = [], 0
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                return b"".join(chunks)
            total += len(chunk)
            if total > cap:
                return None
            chunks.append(chunk)
    except OSError:
        return None
    finally:
        os.close(fd)


def _journal_canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=True, allow_nan=False).encode()


def _journal_rows(path):
    """Rows of a hash-chained dispatch journal, or None on any malformed history."""
    try:
        fd = os.open(str(path), os.O_RDONLY | os.O_NOFOLLOW)
    except OSError:
        return None
    try:
        chunks = []
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            chunks.append(chunk)
    except OSError:
        return None
    finally:
        os.close(fd)
    rows, previous = [], _JOURNAL_ZERO
    try:
        for index, line in enumerate(b"".join(chunks).splitlines()):
            record = json.loads(line)
            if (record["seq"] != index or record["prev"] != previous
                    or record["record_hash"] != hashlib.sha256(_journal_canonical(record["row"])).hexdigest()):
                return None
            rows.append(record["row"])
            previous = record["record_hash"]
    except (ValueError, KeyError, TypeError):
        return None
    return rows


@dataclass(frozen=True)
class ManagedReceiptAuthority:
    """Journal and lease authorities for managed terminal receipts.

    The controller builds this from its validated enrollment or configuration and
    hands it to ``main`` next to, never through, the runner. The runner object is
    never consulted: a receipt it issues, and any verifier it carries, are claims
    until they are re-derived here from the controller's own dispatch evidence root
    and its pinned lease authority."""

    dispatch_root: Path
    lease_store: Any

    def __post_init__(self):
        root = self.dispatch_root
        if not isinstance(root, (str, os.PathLike)) or not str(os.fspath(root)):
            raise ValueError("dispatch_root must be a path")
        object.__setattr__(self, "dispatch_root", Path(os.fspath(root)))
        if (not callable(getattr(self.lease_store, "get_lease", None))
                or getattr(self.lease_store, "authority_path", None) is None):
            raise ValueError("lease_store must be a pinned lease authority")

    @property
    def ops_root(self):
        """Where the dispatcher keeps its operation directories: ``dispatch_root``
        is the enrolled evidence root the dispatcher is built on, and it writes
        under ``<root>/ops/<operation>``."""
        return self.dispatch_root / "ops"

    def _derive(self, term, request_digest, stdout, returncode, native):
        """The terminal evidence payload when the receipt, the hash-chained journal,
        the sealed capture and the evidence record on disk all agree with the CURRENT
        request, the exact returned output, the claimed exit and (when given) the
        native session and attestation; else None. Lease state is not examined."""
        if (not _is_sha256_hex(request_digest) or type(stdout) is not bytes
                or type(returncode) is not int or isinstance(returncode, bool)):
            return None
        if type(term) is not ManagedTerminalReceipt:
            return None
        if (type(term.operation_id) is not str
                or not term.operation_id
                or any(sep in term.operation_id for sep in ("/", "\\", "\0"))
                or term.operation_id in (".", "..")):
            return None
        op_dir = self.ops_root / term.operation_id
        rows = _journal_rows(op_dir / "journal.jsonl")
        if rows is None:
            return None

        def last(event):
            for row in reversed(rows):
                if isinstance(row, dict) and row.get("event") == event:
                    return row
            return None

        started, exited, outcome = last("child_started"), last("child_exited"), last("outcome")
        native_attested = last("native_attested")
        if not all(isinstance(row, dict) for row in (started, exited, outcome, native_attested)):
            return None
        if (hashlib.sha256(_journal_canonical(exited)).hexdigest() != term.child_exit_sha256
                or hashlib.sha256(_journal_canonical(outcome)).hexdigest() != term.journal_digest
                or started.get("invocation_digest") != term.invocation_sha256
                or (exited.get("child") or {}).get("operation_id") != term.operation_id):
            return None
        # The claimed exit status is the one the journal recorded for the child.
        if (returncode != 0 or exited.get("exit") != returncode
                or exited.get("timed_out") is True):
            return None
        seal = (exited.get("capture_seal") or {}).get("stdout")
        if (not isinstance(seal, dict) or not _is_sha256_hex(seal.get("sha256"))
                or type(seal.get("bytes")) is not int):
            return None
        # The sealed capture on disk is the one the journal sealed, and the returned
        # output is that capture or the body it carries.
        evidence_dir = started.get("broker_evidence")
        if type(evidence_dir) is not str or not evidence_dir:
            return None
        sealed = _read_capped(Path(evidence_dir) / "stdout", _MANAGED_OUTPUT_CAP * 4)
        if (sealed is None or len(sealed) != seal["bytes"]
                or hashlib.sha256(sealed).hexdigest() != seal["sha256"]
                or not sealed.endswith(stdout)):
            return None
        # The evidence record is bound to the lease terminal reference by its digest.
        raw = _read_capped(op_dir / _TERMINAL_EVIDENCE, 1 << 20)
        if raw is None:
            return None
        payload = json.loads(raw)
        if (not isinstance(payload, dict)
                or hashlib.sha256(json.dumps(
                    payload, sort_keys=True, separators=(",", ":"),
                    allow_nan=False).encode()).hexdigest() != term.terminal_digest):
            return None
        if (payload.get("request_sha256") != request_digest
                or payload.get("stdout_sha256") != seal["sha256"]
                or payload.get("native_stdout_sha256") != hashlib.sha256(stdout).hexdigest()
                or payload.get("exit_code") != returncode
                or payload.get("operation_id") != term.operation_id
                or payload.get("attempt_id") != term.attempt_id
                or payload.get("job_id") != term.job_id
                or payload.get("child_exit_sha256") != term.child_exit_sha256
                or payload.get("invocation_sha256") != term.invocation_sha256
                or payload.get("start_receipt_sha256") != term.start_receipt_sha256
                or payload.get("journal_digest") != term.journal_digest):
            return None
        if (not native_session_valid(native_attested.get("session"))
                or not _is_sha256_hex(native_attested.get("attestation_sha256"))
                or payload.get("session") != native_attested.get("session")
                or payload.get("account_id") != native_attested.get("account_id")
                or payload.get("host_id") != native_attested.get("host_id")
                or payload.get("attestation_sha256") != native_attested.get("attestation_sha256")):
            return None
        if native is not None:
            # The returned native session and attestation must be the ones the
            # terminal record was written for: a different valid-looking session
            # on a genuine receipt is refused here.
            if (type(native) is not ManagedNativeReceipt
                    or type(native.attestation) is not br.Attestation
                    or not native_session_valid(native.session)
                    or payload.get("session") != native.session
                    or payload.get("account_id") != native.account_id
                    or payload.get("host_id") != native.host_id
                    or payload.get("attestation_sha256") != hashlib.sha256(json.dumps(
                        asdict(native.attestation), sort_keys=True,
                        separators=(",", ":")).encode()).hexdigest()):
                return None
        return payload

    def _row(self, term, payload):
        row = self.lease_store.get_lease(term.attempt_id)
        if (row is None or row.attempt_id != term.attempt_id or row.job_id != term.job_id
                or getattr(row, "binding_id", None) != payload.get("binding_id")
                or getattr(row, "host_id", None) != payload.get("host_id")):
            return None
        return row

    def verify(self, term, *, request_digest=None, stdout=None, returncode=None,
               native=None) -> bool:
        """True only when the receipt matches the journal on disk, the RELEASED lease row,
        the CURRENT request, the exact returned output, the claimed exit status and (when
        ``native`` is given) the native session and attestation of the terminal record.

        The request digest, the output bytes and the exit status come from the caller's
        current dispatch (never from the receipt). The sealed capture and the exit are
        re-read from the hash-chained journal; the evidence record those join through is
        the one whose digest the pinned lease row holds as its terminal reference."""
        try:
            payload = self._derive(term, request_digest, stdout, returncode, native)
            if payload is None:
                return False
            row = self._row(term, payload)
        except Exception:
            return False
        state = getattr(getattr(row, "state", None), "value", None)
        return (row is not None and state == "released"
                and row.terminal_ref == term.terminal_digest)

    def verify_for_release(self, term, *, request_digest=None, stdout=None,
                           returncode=None, native=None) -> bool:
        """The same evidence derivation as ``verify`` BEFORE the lease changes state:
        the lease row must exist for this attempt and job and must NOT yet be
        released. The release is permitted only when this is True."""
        try:
            payload = self._derive(term, request_digest, stdout, returncode, native)
            if payload is None or native is None:
                return False
            row = self._row(term, payload)
        except Exception:
            return False
        state = getattr(getattr(row, "state", None), "value", None)
        return (row is not None and state != "released"
                and not getattr(row, "terminal_ref", None))

    def verify_for_recovery(self, term, *, request_digest=None, stdout=None,
                            returncode=None, session=None, account_id=None,
                            host_id=None, attestation_sha256=None,
                            allow_released=False) -> bool:
        """Re-derive terminal evidence from the journal, sealed capture and
        terminal-evidence.json during crash recovery, without needing the
        in-process decoder."""
        try:
            payload = self._derive(term, request_digest, stdout, returncode, None)
            if payload is None:
                return False
            if (not native_session_valid(session)
                    or payload.get("session") != session
                    or payload.get("account_id") != account_id
                    or payload.get("host_id") != host_id
                    or not _is_sha256_hex(attestation_sha256)
                    or payload.get("attestation_sha256") != attestation_sha256):
                return False
            row = self._row(term, payload)
        except Exception:
            return False
        if row is None:
            return False
        state = getattr(getattr(row, "state", None), "value", None)
        if state == "released":
            return allow_released and row.terminal_ref == term.terminal_digest
        return not getattr(row, "terminal_ref", None)


@dataclass(frozen=True)
class ManagedReviewResult:
    request_sha256: str
    returncode: int | None
    stdout: bytes = b""
    native: ManagedNativeReceipt | None = None
    terminal_receipt: ManagedTerminalReceipt | None = None


def _recovery_dir(evidence_root) -> Path:
    """``<evidence root>/recovery``: a private (0700, uid-owned, never a link)
    directory, created on first use. Anything else raises OSError."""
    root = Path(evidence_root)
    path = root / _RECOVERY_DIR
    if not os.path.lexists(path):
        os.mkdir(path, 0o700)
    # The parent is synced on EVERY call, not only when the directory was created: a
    # retry after a failed sync must not find the directory and skip it, or a binding
    # (and the launch behind it) could rest on a directory entry that is not durable.
    _sync_dir_path(root)
    info = os.lstat(path)
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid()
            or info.st_mode & 0o077):
        raise OSError("recovery directory is not private")
    return path


def _batch_file(evidence_root, kind: str, batch: str) -> Path:
    if type(batch) is not str or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", batch) is None:
        raise OSError("invalid batch name")
    return Path(evidence_root) / _RECOVERY_DIR / f"{kind}-{batch}.json"


def _write_recovery_file(evidence_root, name: str, payload: dict) -> None:
    """Durably write one small JSON record into the recovery directory (exclusive
    temp, fsync, atomic rename, directory fsync)."""
    directory = _recovery_dir(evidence_root)
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"),
                     allow_nan=False).encode("utf-8") + b"\n"
    dfd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        tmp = f".{name}.{uuid.uuid4().hex}.tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=dfd)
        try:
            try:
                view = memoryview(raw)
                while view:
                    view = view[os.write(fd, view):]
                os.fchmod(fd, 0o600)
                os.fsync(fd)
            finally:
                os.close(fd)
            os.rename(tmp, name, src_dir_fd=dfd, dst_dir_fd=dfd)
        except BaseException:
            try:
                os.unlink(tmp, dir_fd=dfd)
            except OSError:
                pass
            raise
        os.fsync(dfd)
    finally:
        os.close(dfd)


def write_managed_binding(evidence_root, batch: str, payload: dict) -> None:
    """Durably write the batch -> (operation, job, attempt, lease_binding) record
    BEFORE launch, inside the enrolled private evidence root."""
    _write_recovery_file(evidence_root, _batch_file(evidence_root, "binding", batch).name,
                         payload)


def _evidence_root_of(receipt_authority):
    root = getattr(receipt_authority, "dispatch_root", None)
    return Path(root) if isinstance(root, (str, os.PathLike)) else None


# Decisions recovery must PRESERVE until an operator reconciles: a result the
# controller refused, and an attempt that crashed or ended without success.
_KEPT_KINDS = ("refused", "unresolved")


def _persist_kept(evidence_root, kind: str, batch: str, intent_sha256) -> None:
    """Durably record a preserved decision (file fsync, rename, directory fsync, and the
    evidence root synced). Raises OSError when it cannot be made durable."""
    _write_recovery_file(evidence_root, _batch_file(evidence_root, kind, batch).name,
                         {"schema": 1, "batch": batch, "intent_sha256": intent_sha256})


def _kept_marker(evidence_root, batch: str) -> str | None:
    for kind in _KEPT_KINDS:
        if os.path.lexists(_batch_file(evidence_root, kind, batch)):
            return kind
    return None


def _clear_managed_intent(batch_dir: Path, evidence_root=None) -> None:
    """THE cleanup, for the normal path and for the orphan sweep alike, in one fixed
    order with every sync mandatory:

        unlink the intent  ->  fsync the BATCH directory  ->
        unlink the binding and the preserved-decision markers  ->  fsync the RECOVERY directory

    The batch directory is synced even when the intent is already gone, so its absence
    is durable BEFORE any record it protected is removed: a crash or power loss can
    leave (intent + binding) or (no intent), never an intent whose binding is gone."""
    intent = batch_dir / _MANAGED_INTENT
    if os.path.lexists(intent):
        try:
            intent.unlink()
        except FileNotFoundError:
            pass
    if batch_dir.is_dir():
        _sync_dir_path(batch_dir)
    if evidence_root is None:
        return
    batch = batch_dir.name[len("batch-"):]
    for kind in ("binding",) + _KEPT_KINDS:
        try:
            target = _batch_file(evidence_root, kind, batch)
        except OSError:
            continue
        if os.path.lexists(target):
            try:
                target.unlink()
            except FileNotFoundError:
                pass
    recovery = Path(evidence_root) / _RECOVERY_DIR
    if recovery.is_dir():
        _sync_dir_path(recovery)


def _sweep_orphan_records(evidence_root) -> None:
    """A binding or preserved-decision marker whose batch has no intent is a cleanup
    that was interrupted after the intent went: finish it with the SAME cleanup (which
    first syncs the batch directory, so the intent's absence is durable before the
    binding is removed)."""
    directory = Path(evidence_root) / _RECOVERY_DIR
    if not directory.is_dir():
        return
    orphans = set()
    for entry in sorted(directory.iterdir(), key=lambda p: p.name):
        kind, _, rest = entry.name.partition("-")
        if kind not in ("binding",) + _KEPT_KINDS or not rest.endswith(".json"):
            continue
        batch = rest[:-len(".json")]
        if not os.path.lexists(REVIEWS / f"batch-{batch}" / _MANAGED_INTENT):
            orphans.add(batch)
    for batch in sorted(orphans):
        _clear_managed_intent(REVIEWS / f"batch-{batch}", evidence_root)


def _record_recovery_decision(evidence_root, batch: str, intent_sha256: str | None,
                              binding: dict | None, outcome: str,
                              detail: str | None = None) -> None:
    """Append one durable recovery-ledger entry (inside the evidence root) for gate
    readback. Without an evidence root there is nowhere private to write: nothing."""
    if evidence_root is None:
        return
    directory = _recovery_dir(evidence_root)
    entry: dict = {
        "schema": 1,
        "at": _now(),
        "batch": batch,
        "intent_sha256": intent_sha256,
        "binding": (
            {
                "operation_id": binding.get("operation_id"),
                "job_id": binding.get("job_id"),
                "attempt_id": binding.get("attempt_id"),
                "lease_binding_id": binding.get("lease_binding_id"),
            }
            if isinstance(binding, dict) else None
        ),
        "outcome": outcome,
    }
    if detail is not None:
        entry["detail"] = detail
    line = json.dumps(entry, sort_keys=True, separators=(",", ":"),
                      allow_nan=False).encode("utf-8") + b"\n"
    fd = os.open(directory / _RECOVERY_LEDGER_NAME,
                 os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600)
    try:
        os.fchmod(fd, 0o600)
        view = memoryview(line)
        while view:
            view = view[os.write(fd, view):]
        os.fsync(fd)
    finally:
        os.close(fd)
    _sync_dir_path(directory)


def _parse_json_file(path: Path, max_bytes: int) -> dict | None:
    raw = _read_capped(path, max_bytes)
    if raw is None:
        return None
    try:
        obj = json.loads(raw)
    except (ValueError, UnicodeError):
        return None
    return obj if isinstance(obj, dict) else None


class _BindingInvalid(Exception):
    """Persisted binding is unreadable or does not match the verified terminal receipt."""


def verify_job_exit_and_captures(
    job_store,
    *,
    operation_id: str,
    job_id: str,
    attempt_id: str,
    request_digest: str,
    snapshot_sha256: str | None = None,
    expected_revision: int | None = None,
    expected_exit: int | None = 0,
    outcome_status: str = "ok",
    outcome_journal_digest: str | None = None,
    journal_dir: Path | str | None = None,
    evidence_dir: Path | str | None = None,
    max_output_bytes: int = _MANAGED_OUTPUT_CAP,
    allow_unattested: bool = False,
) -> tuple[bool, str, str, dict | None]:
    """Shared verification of the durable job-store exit receipt, hash-chained
    journal, intent.json, and BOTH capture seals (stdout and stderr). Used by both
    normal runner release and start-of-tick recovery. Returns
    ``(ok, hold_code, reason, info_dict)``."""
    from . import review_jobs as jobs

    if not allow_unattested and (outcome_status != "ok" or type(expected_exit) is not int or expected_exit != 0):
        return False, "child_failed", "non_ok_outcome", None
    if allow_unattested and (type(expected_exit) is not int or expected_exit != 0):
        return False, "child_failed", "non_ok_outcome", None
    if job_store is None:
        return False, "waiter_receipt_unverified", "missing_job_store", None
    try:
        job_state = job_store.get().state
    except Exception:
        return False, "waiter_receipt_unverified", "missing_job_state", None
    if not isinstance(job_state, dict):
        return False, "waiter_receipt_unverified", "missing_job_state", None
    if job_state.get("job_id") != job_id:
        return False, "waiter_receipt_mismatch", "job_id_mismatch", None
    if expected_revision is not None:
        store_revision = job_state.get("revision")
        if not isinstance(store_revision, int) or store_revision < expected_revision + 2:
            return False, "waiter_receipt_unverified", "missing_exit_revision", None
    attempt = job_state.get("attempt") or {}
    start_receipt_sha256 = attempt.get("receipt_sha256")
    if attempt.get("attempt_id") != attempt_id or not _is_sha256_hex(start_receipt_sha256):
        return False, "waiter_receipt_mismatch", "attempt_receipt_mismatch", None
    reaped_exit = attempt.get("reaped_exit")
    if not isinstance(reaped_exit, dict):
        return False, "waiter_receipt_unverified", "missing_reaped_exit", None
    if journal_dir is None:
        return False, "waiter_receipt_unverified", "missing_or_unreadable_journal", None
    rows = _journal_rows(Path(journal_dir) / "journal.jsonl")
    if rows is None:
        return False, "waiter_receipt_unverified", "missing_or_unreadable_journal", None

    def _last_row(ev: str):
        for r in reversed(rows):
            if isinstance(r, dict) and r.get("event") == ev:
                return r
        return None

    started_row = _last_row("child_started")
    if not isinstance(started_row, dict):
        return False, "waiter_receipt_unverified", "missing_journal_child_started", None
    journal_invocation_sha256 = started_row.get("invocation_digest")
    if (not _is_sha256_hex(journal_invocation_sha256)
            or (started_row.get("child") or {}).get("operation_id") != operation_id):
        return False, "waiter_receipt_mismatch", "journal_child_started_mismatch", None
    child_pid = (started_row.get("child") or {}).get("pid")
    if type(child_pid) is not int or child_pid <= 0:
        return False, "waiter_receipt_mismatch", "journal_child_pid_invalid", None
    exited_row = _last_row("child_exited")
    if not isinstance(exited_row, dict):
        return False, "waiter_receipt_unverified", "missing_journal_child_exited", None
    journal_exit_sha256 = hashlib.sha256(jobs._bytes(exited_row)).hexdigest()
    if ((exited_row.get("child") or {}).get("operation_id") != operation_id
            or exited_row.get("exit") != expected_exit
            or exited_row.get("timed_out") is True):
        return False, "waiter_receipt_mismatch", "journal_child_exited_mismatch", None
    outcome_row = _last_row("outcome")
    if not isinstance(outcome_row, dict):
        return False, "waiter_receipt_mismatch", "journal_outcome_mismatch", None
    computed_outcome_digest = hashlib.sha256(jobs._bytes(outcome_row)).hexdigest()
    if outcome_journal_digest is not None and computed_outcome_digest != outcome_journal_digest:
        return False, "waiter_receipt_mismatch", "journal_outcome_mismatch", None
    outcome_body = outcome_row.get("outcome") if isinstance(outcome_row.get("outcome"), dict) else outcome_row
    if (not allow_unattested and outcome_body.get("result_status") != "ok") or outcome_body.get("exit") != expected_exit:
        return False, "waiter_receipt_mismatch", "journal_outcome_mismatch", None

    invocation_sha256 = reaped_exit.get("invocation_sha256")
    child_exit_sha256 = reaped_exit.get("child_exit_sha256")
    if (reaped_exit.get("dispatch_operation_id") != operation_id
            or reaped_exit.get("start_receipt_sha256") != start_receipt_sha256
            or reaped_exit.get("exit_code") != expected_exit
            or invocation_sha256 != journal_invocation_sha256
            or child_exit_sha256 != journal_exit_sha256):
        return False, "waiter_receipt_mismatch", "reaped_exit_mismatch", None
    env = job_state.get("envelope") or {}
    if env.get("original_request_sha256") != request_digest:
        return False, "waiter_receipt_mismatch", "envelope_mismatch", None
    if snapshot_sha256 is not None and env.get("artifact_sha256") != snapshot_sha256:
        return False, "waiter_receipt_mismatch", "envelope_mismatch", None

    ev_path_raw = evidence_dir if evidence_dir is not None else started_row.get("broker_evidence")
    if not isinstance(ev_path_raw, (str, os.PathLike)) or not str(ev_path_raw):
        return False, "waiter_receipt_unverified", "missing_evidence_dir", None
    ev_path = Path(ev_path_raw)
    intent_raw = _read_capped(ev_path / "intent.json", 65536)
    if intent_raw is None:
        return False, "waiter_receipt_unverified", "missing_or_unreadable_intent", None
    try:
        intent_plan = json.loads(intent_raw)
    except (ValueError, UnicodeError):
        return False, "waiter_receipt_unverified", "missing_or_unreadable_intent", None
    if (not isinstance(intent_plan, dict)
            or intent_plan.get("job_id") != job_id
            or intent_plan.get("attempt_id") != attempt_id
            or jobs.digest(intent_plan) != invocation_sha256):
        return False, "waiter_receipt_mismatch", "intent_lease_mismatch", None

    streams: dict[str, bytes] = {}
    cap_seals = exited_row.get("capture_seal")
    for name in ("stdout", "stderr"):
        try:
            with (ev_path / name).open("rb") as source:
                raw_stream = source.read(max_output_bytes + 1)
        except OSError:
            return False, "unknown_native_identity", f"missing_evidence_{name}", None
        if len(raw_stream) > max_output_bytes:
            return False, "unknown_native_identity", f"{name}_output_cap", None
        size = reaped_exit.get(f"{name}_bytes")
        digest = reaped_exit.get(f"{name}_sha256")
        if type(size) is not int or not _is_sha256_hex(digest):
            return False, "waiter_receipt_unverified", "missing_stream_digests", None
        stream_sha = hashlib.sha256(raw_stream).hexdigest()
        if size != len(raw_stream) or digest != stream_sha:
            return False, "waiter_receipt_mismatch", "capture_mismatch", None
        if isinstance(cap_seals, dict):
            seal = cap_seals.get(name)
            if (not isinstance(seal, dict)
                    or type(seal.get("bytes")) is not int
                    or not _is_sha256_hex(seal.get("sha256"))
                    or seal["bytes"] != len(raw_stream)
                    or seal["sha256"] != stream_sha):
                return False, "waiter_receipt_mismatch", "capture_seal_mismatch", None
        streams[name] = raw_stream

    return True, "", "", {
        "raw_stdout": streams["stdout"],
        "raw_stderr": streams["stderr"],
        "start_receipt_sha256": start_receipt_sha256,
        "invocation_sha256": invocation_sha256,
        "child_exit_sha256": child_exit_sha256,
        "journal_digest": computed_outcome_digest,
        "child_pid": child_pid,
    }


_ACCEPTANCE_KEYS = frozenset({"lease_binding_id", "attempt_id", "request_sha256"})


def _acceptance_record(runner, receipt_authority, batch, request_sha256,
                       *, terminal_receipt=None, intent_id=None):
    """What the advisory marker carries to say WHICH dispatch it accepts: the lease
    binding id, attempt id and request digest of THIS dispatch, from its durable
    binding. None when the runner makes no binding (nothing could match it anyway).
    Raises ``_BindingInvalid`` when a binding is required but unreadable or does not
    match the verified terminal receipt."""
    if type(runner) is ManagedHoldRunner or getattr(runner, "writes_managed_binding", False) is not True:
        return None
    root = _evidence_root_of(receipt_authority)
    if root is None:
        raise _BindingInvalid()
    try:
        binding = _parse_json_file(_batch_file(root, "binding", batch), 65536)
    except OSError as exc:
        raise _BindingInvalid() from exc
    if (not isinstance(binding, dict)
            or binding.get("schema") != 1
            or binding.get("batch") != batch
            or binding.get("intent_sha256") != request_sha256
            or not all(type(binding.get(k)) is str and bool(binding.get(k))
                       for k in ("lease_binding_id", "attempt_id", "job_id", "operation_id"))):
        raise _BindingInvalid()
    if intent_id is not None and binding.get("intent_id") != intent_id:
        raise _BindingInvalid()
    if terminal_receipt is not None:
        if (binding.get("attempt_id") != terminal_receipt.attempt_id
                or binding.get("job_id") != terminal_receipt.job_id
                or binding.get("operation_id") != terminal_receipt.operation_id):
            raise _BindingInvalid()
        try:
            evidence = _parse_json_file(
                receipt_authority.ops_root / terminal_receipt.operation_id / _TERMINAL_EVIDENCE,
                1 << 20,
            )
            evidence_digest = hashlib.sha256(json.dumps(
                evidence, sort_keys=True, separators=(",", ":"),
                allow_nan=False).encode()).hexdigest()
        except (OSError, TypeError, ValueError):
            raise _BindingInvalid() from None
        if (not isinstance(evidence, dict)
                or evidence_digest != terminal_receipt.terminal_digest
                or evidence.get("binding_id") != binding["lease_binding_id"]):
            raise _BindingInvalid()
    return {"lease_binding_id": binding.get("lease_binding_id"),
            "attempt_id": binding.get("attempt_id"), "request_sha256": request_sha256}


def _accepted_durably(batch: str, binding) -> bool:
    """True ONLY for a durable acceptance marker that matches the CURRENT binding in
    all three fields (lease binding id, attempt id, request digest). Any other marker
    (an older attempt, another request, missing fields) is ignored for acceptance, and
    the marker is believed only once its bytes and directory entry are re-synced NOW."""
    if not isinstance(binding, dict):
        return False
    marker = read_marker()
    acceptance = marker.get("acceptance")
    if (marker.get("protocol") != REVIEW_PROTOCOL or marker.get("batch") != batch
            or marker.get("status") != "advisory-ok"
            or not isinstance(acceptance, dict) or set(acceptance) != _ACCEPTANCE_KEYS):
        return False
    if (acceptance["lease_binding_id"] != binding.get("lease_binding_id")
            or acceptance["attempt_id"] != binding.get("attempt_id")
            or acceptance["request_sha256"] != binding.get("intent_sha256")
            or not all(type(v) is str and v for v in acceptance.values())):
        return False
    return _marker_durable()


def _finish_terminal(batch_dir, root, batch, intent_sha256, binding, operation_id, outcome):
    """A verified terminal record whose lease is released. Only a result the controller
    ACCEPTED durably (its marker) clears the intent. A completed result that was never
    accepted (a refusal not yet recorded, a crash between the release and the marker)
    is preserved: recovery cannot tell which, so it never re-dispatches silently."""
    if _accepted_durably(batch, binding):
        _record_recovery_decision(root, batch, intent_sha256, binding, outcome)
        _clear_managed_intent(batch_dir, root)
        _emit({"review": "recovered", "outcome": "released",
               "batch": batch, "operation_id": operation_id})
        return None
    _record_recovery_decision(root, batch, intent_sha256, binding, outcome + "_unaccepted_kept")
    _emit({"review": "recovered", "outcome": "released_unaccepted",
           "batch": batch, "operation_id": operation_id})
    return _RecoveryHold("hold:managed-reconciliation",
                         "a completed managed result was never accepted; reconcile it", batch)


class _RecoveryHold(tuple):
    """A recovery outcome that is a hold, not yet emitted: ``(status, detail, batch)``.
    ``hold:managed-recovery-pending`` is operational (the authority or a settlement is
    not ready) and ends the tick; every other one needs an operator to reconcile THAT
    batch and is raised only when that batch comes up again, so a stuck batch never
    blocks unrelated work (as before recovery existed)."""

    def __new__(cls, status, detail, batch):
        return super().__new__(cls, (status, detail, batch))

    @property
    def pending(self):
        return self[0] == "hold:managed-recovery-pending"


def _recover_one_managed_intent(batch_dir: Path, receipt_authority: ManagedReceiptAuthority) -> int | None:
    """Settle ONE stale intent from its durable binding. ``None``: it is settled and
    cleared, the tick goes on to its own work. An int: a hold the tick ends with."""
    from . import broker_worker_adapter as bwa
    from . import review_jobs as jobs
    from .auth_lease_authority import LeaseAuthorityUnavailable

    batch = batch_dir.name[len("batch-"):]
    root = _evidence_root_of(receipt_authority)
    if root is None:
        # no enrolled evidence root to read a binding from: nothing can be proven
        return _RecoveryHold("hold:managed-reconciliation",
                          "existing managed intent requires reconciliation", batch)
    intent = _parse_json_file(batch_dir / _MANAGED_INTENT, 16384)
    intent_sha256 = (
        intent.get("request_sha256")
        if isinstance(intent, dict) and _is_sha256_hex(intent.get("request_sha256"))
        else None
    )
    intent_id = (
        intent.get("intent_id")
        if isinstance(intent, dict) and type(intent.get("intent_id")) is str and bool(intent.get("intent_id"))
        else None
    )
    # A decision recovery must preserve: a result the controller REFUSED, or an attempt
    # that crashed or ended without success. Neither is ever cleared as "recovered";
    # it stays a named hold for THIS batch until an operator reconciles it.
    kept = _kept_marker(root, batch)
    if kept is not None:
        _record_recovery_decision(root, batch, intent_sha256, None, f"{kept}_kept")
        return _RecoveryHold("hold:managed-reconciliation",
                             f"a {kept} managed result requires reconciliation", batch)
    binding_path = _batch_file(root, "binding", batch)
    if not os.path.lexists(binding_path):
        if intent_id is None:
            _record_recovery_decision(root, batch, intent_sha256, None, "binding_invalid")
            return _RecoveryHold("hold:binding_invalid", "managed recovery binding invalid", batch)
        if not (isinstance(intent, dict) and intent.get("binding") is True):
            # The runner that wrote this intent never promised a binding before its
            # effect, so "no binding" proves nothing: it cannot be cleared as no-effect.
            _record_recovery_decision(root, batch, intent_sha256, None, "reconciliation_required",
                                      detail="runner_writes_no_binding")
            return _RecoveryHold("hold:managed-reconciliation",
                              "existing managed intent requires reconciliation", batch)
        # Crash before the binding write (before launch): provably no effect ran.
        _record_recovery_decision(root, batch, intent_sha256, None, "intent_without_binding_cleared")
        _clear_managed_intent(batch_dir, root)
        _emit({"review": "recovered", "outcome": "intent_without_binding_cleared", "batch": batch})
        return None

    binding = _parse_json_file(binding_path, 65536)
    req_strs = ("batch", "intent_sha256", "intent_id", "operation_id", "job_id", "attempt_id",
                "lease_binding_id", "store_root", "dispatch_root")
    valid_binding = (
        isinstance(binding, dict)
        and binding.get("schema") == 1
        and binding.get("batch") == batch
        and all(type(binding.get(k)) is str and bool(binding.get(k)) for k in req_strs)
        and _is_sha256_hex(binding.get("intent_sha256"))
        and intent_sha256 is not None
        and binding["intent_sha256"] == intent_sha256
        and intent_id is not None
        and binding["intent_id"] == intent_id
    )
    if valid_binding:
        try:
            valid_binding = os.path.samestat(
                os.lstat(binding["dispatch_root"]),
                os.lstat(receipt_authority.dispatch_root),
            )
        except OSError:
            valid_binding = False
    if not valid_binding:
        _record_recovery_decision(
            root, batch, intent_sha256, binding if isinstance(binding, dict) else None, "binding_invalid")
        return _RecoveryHold("hold:managed-reconciliation", "managed recovery binding invalid", batch)

    assert binding is not None
    operation_id = binding["operation_id"]
    job_id = binding["job_id"]
    attempt_id = binding["attempt_id"]
    lease_binding_id = binding["lease_binding_id"]
    request_digest = binding["intent_sha256"]
    lease_store = receipt_authority.lease_store

    try:
        lease_row = lease_store.get_lease(attempt_id)
    except (LeaseAuthorityUnavailable, OSError):
        _record_recovery_decision(root, batch, intent_sha256, binding, "authority_unreachable")
        return _RecoveryHold("hold:managed-recovery-pending",
                          "lease authority unreachable during recovery", batch)

    store_path = Path(binding["store_root"])
    job_store = jobs.Store(store_path) if store_path.is_dir() else None
    try:
        dispatcher = bwa.Dispatcher.for_recovery(
            receipt_authority.dispatch_root,
            broker_root=binding.get("broker_root") or None,
        )
    except (bwa.Hold, OSError):
        _record_recovery_decision(root, batch, intent_sha256, binding, "dispatcher_unavailable")
        return _RecoveryHold("hold:managed-reconciliation",
                          "recovery dispatcher unavailable", batch)

    op_dir = receipt_authority.ops_root / operation_id
    evidence_path = op_dir / _TERMINAL_EVIDENCE
    if os.path.lexists(evidence_path):
        payload = _parse_json_file(evidence_path, 1 << 20)
        if not isinstance(payload, dict):
            _record_recovery_decision(root, batch, intent_sha256, binding, "terminal_evidence_invalid")
            return _RecoveryHold("hold:managed-reconciliation",
                              "terminal evidence unreadable during recovery", batch)
        terminal_digest = hashlib.sha256(
            json.dumps(payload, sort_keys=True, separators=(",", ":"),
                       allow_nan=False).encode("utf-8")
        ).hexdigest()
        try:
            outcome = dispatcher.recover(operation_id, wait_timeout=1, store=job_store)
        except bwa.Hold as held:
            _record_recovery_decision(root, batch, intent_sha256, binding, "settlement_pending",
                                      detail=held.code)
            return _RecoveryHold("hold:managed-recovery-pending",
                              "managed recovery settlement pending", batch)
        ok_verified, _v_hold, v_reason, verified_info = verify_job_exit_and_captures(
            job_store,
            operation_id=operation_id,
            job_id=job_id,
            attempt_id=attempt_id,
            request_digest=request_digest,
            expected_exit=outcome.exit,
            outcome_status=outcome.result_status,
            outcome_journal_digest=outcome.journal_digest,
            journal_dir=op_dir,
            evidence_dir=outcome.evidence_directory,
            max_output_bytes=_MANAGED_OUTPUT_CAP * 4,
        )
        if not ok_verified or verified_info is None:
            _record_recovery_decision(root, batch, intent_sha256, binding, "reconciliation_required",
                                      detail=v_reason)
            return _RecoveryHold("hold:managed-reconciliation",
                              "managed terminal verification failed during recovery", batch)
        sealed_stdout = verified_info["raw_stdout"]
        j_rows = _journal_rows(op_dir / "journal.jsonl") or []
        native_attested = next(
            (r for r in reversed(j_rows) if isinstance(r, dict) and r.get("event") == "native_attested"),
            None,
        )
        if (not isinstance(native_attested, dict)
                or payload.get("session") != native_attested.get("session")
                or payload.get("account_id") != native_attested.get("account_id")
                or payload.get("host_id") != native_attested.get("host_id")
                or payload.get("attestation_sha256") != native_attested.get("attestation_sha256")
                or payload.get("operation_id") != operation_id
                or payload.get("job_id") != job_id
                or payload.get("attempt_id") != attempt_id
                or payload.get("binding_id") != lease_binding_id
                or payload.get("request_sha256") != request_digest
                or payload.get("start_receipt_sha256") != verified_info["start_receipt_sha256"]
                or payload.get("invocation_sha256") != verified_info["invocation_sha256"]
                or payload.get("child_exit_sha256") != verified_info["child_exit_sha256"]
                or payload.get("journal_digest") != verified_info["journal_digest"]):
            _record_recovery_decision(root, batch, intent_sha256, binding, "terminal_evidence_mismatch")
            return _RecoveryHold("hold:managed-reconciliation",
                              "terminal evidence mismatch during recovery", batch)
        term = ManagedTerminalReceipt(
            terminal_digest=terminal_digest,
            journal_digest=payload.get("journal_digest", ""),
            invocation_sha256=payload.get("invocation_sha256", ""),
            child_exit_sha256=payload.get("child_exit_sha256", ""),
            start_receipt_sha256=payload.get("start_receipt_sha256", ""),
            job_id=job_id,
            attempt_id=attempt_id,
            operation_id=operation_id,
            lease_state="pending",
            lease_terminal_ref=terminal_digest,
        )
        verified = receipt_authority.verify_for_recovery(
            term,
            request_digest=request_digest,
            stdout=sealed_stdout,
            returncode=payload.get("exit_code"),
            session=native_attested.get("session"),
            account_id=native_attested.get("account_id"),
            host_id=native_attested.get("host_id"),
            attestation_sha256=native_attested.get("attestation_sha256"),
            allow_released=True,
        )
        if not verified:
            _record_recovery_decision(root, batch, intent_sha256, binding, "terminal_unverified")
            return _RecoveryHold("hold:managed-terminal-unverified",
                              "terminal evidence failed recovery verification", batch)
        lease_state = getattr(getattr(lease_row, "state", None), "value", None)
        if lease_state == "released":
            return _finish_terminal(batch_dir, root, batch, intent_sha256, binding,
                                    operation_id, "terminal_already_released")
        try:
            dispatcher.confirm_durable(operation_id)
            extra = (
                {"terminal_evidence": {
                    "attempt_id": attempt_id, "job_id": job_id,
                    "binding_id": lease_binding_id,
                    "terminal_digest": terminal_digest}}
                if getattr(lease_store, "accepts_terminal_evidence", False) else {}
            )
            rel = lease_store.release(attempt_id, terminal_ref=terminal_digest, **extra)
            durable = lease_store.get_lease(attempt_id)
        except (LeaseAuthorityUnavailable, OSError, bwa.Hold):
            _record_recovery_decision(root, batch, intent_sha256, binding, "authority_unreachable")
            return _RecoveryHold("hold:managed-recovery-pending",
                              "lease authority unreachable during release", batch)
        d_state = getattr(getattr(durable, "state", None), "value", None)
        if not getattr(rel, "ok", False) or d_state != "released" or durable.terminal_ref != terminal_digest:
            _record_recovery_decision(root, batch, intent_sha256, binding, "release_failed")
            return _RecoveryHold("hold:managed-lease-unreleased",
                              "recovery lease release failed", batch)
        return _finish_terminal(batch_dir, root, batch, intent_sha256, binding,
                                operation_id, "terminal_released")

    try:
        outcome = dispatcher.recover(operation_id, wait_timeout=1, store=job_store)
    except bwa.Hold as held:
        if held.code == "unknown_operation":
            lease_state = getattr(getattr(lease_row, "state", None), "value", None)
            if lease_state == "starting":
                _record_recovery_decision(root, batch, intent_sha256, binding, "reconciliation_required",
                                          detail="starting_without_journal")
                return _RecoveryHold("hold:managed-reconciliation",
                                  "started lease without journal requires reconciliation", batch)
            if lease_state == "reserved":
                if (getattr(lease_row, "job_id", None) != job_id
                        or getattr(lease_row, "binding_id", None) != lease_binding_id):
                    _record_recovery_decision(root, batch, intent_sha256, binding, "lease_tuple_mismatch")
                    return _RecoveryHold("hold:managed-reconciliation",
                                      "lease tuple mismatch during recovery", batch)
            if lease_state == "reserved" or lease_row is None:
                try:
                    rel = lease_store.release(attempt_id)
                    rel_ok = bool(getattr(rel, "ok", False))
                    rel_lease_state = getattr(getattr(getattr(rel, "lease", None), "state", None), "value", None)
                    released = rel_ok and (
                        bool(getattr(rel, "released", False)) or rel_lease_state == "released"
                    )
                    if not released:
                        durable = lease_store.get_lease(attempt_id)
                        d_state = getattr(getattr(durable, "state", None), "value", None)
                        released = durable is None or d_state == "released"
                except (LeaseAuthorityUnavailable, OSError):
                    _record_recovery_decision(root, batch, intent_sha256, binding, "authority_unreachable")
                    return _RecoveryHold("hold:managed-recovery-pending",
                                      "lease authority unreachable during recovery", batch)
                if not released:
                    _record_recovery_decision(root, batch, intent_sha256, binding, "release_failed")
                    return _RecoveryHold("hold:managed-recovery-pending",
                                      "lease release pending during recovery", batch)
            _record_recovery_decision(root, batch, intent_sha256, binding, "no_effect_cleared")
            _clear_managed_intent(batch_dir, root)
            _emit({"review": "recovered", "outcome": "no_effect_cleared",
                   "batch": batch, "operation_id": operation_id})
            return None
        _record_recovery_decision(root, batch, intent_sha256, binding, "settlement_pending",
                                  detail=held.code)
        return _RecoveryHold("hold:managed-recovery-pending",
                          "managed recovery settlement pending", batch)

    if outcome.result_status != "ok" or outcome.exit != 0:
        # A crashed or non-successful attempt: settled in the journal, failure recorded
        # ONCE for the retry policy, and PRESERVED (marker + intent + binding) until an
        # operator reconciles it with its lease. Never cleared as "recovered".
        try:
            _persist_kept(root, "unresolved", batch, intent_sha256)
        except OSError:
            _record_recovery_decision(root, batch, intent_sha256, binding, "unresolved_unpersisted")
            return _RecoveryHold("hold:managed-reconciliation",
                                 "managed attempt unresolved; decision not persisted", batch)
        record_failure("managed-crash-unresolved", batch)
        _record_recovery_decision(root, batch, intent_sha256, binding,
                                  f"settled_{outcome.result_status}_kept")
        _emit({"review": "recovered", "outcome": f"settled_{outcome.result_status}",
               "batch": batch, "operation_id": operation_id})
        return _RecoveryHold("hold:managed-reconciliation",
                             "an unresolved managed attempt requires reconciliation", batch)

    _record_recovery_decision(root, batch, intent_sha256, binding, "reconciliation_required",
                              detail="missing_terminal_evidence")
    return _RecoveryHold("hold:managed-reconciliation",
                      "missing terminal evidence requires reconciliation", batch)


def _recover_pending_managed_intents(receipt_authority: ManagedReceiptAuthority):
    """Settle every stale managed intent from its binding, before any new work.
    Returns ``(rc, deferred)``: ``rc`` is an exit code when the tick must end on a
    pending recovery, else None; ``deferred`` maps a batch to the reconciliation hold
    its own next dispatch must report. Recovery never stands in for the review the
    tick was asked to do: a settled intent is cleared and the tick goes on."""
    deferred = {}
    root = _evidence_root_of(receipt_authority)
    if root is not None:
        try:
            _sweep_orphan_records(root)       # finish any cleanup a crash interrupted
        except OSError:
            pass
    if not REVIEWS.is_dir():
        return None, deferred
    for entry in sorted(REVIEWS.iterdir(), key=lambda p: p.name):
        if (entry.is_dir() and entry.name.startswith("batch-")
                and os.path.lexists(entry / _MANAGED_INTENT)):
            held = _recover_one_managed_intent(entry, receipt_authority)
            if held is None:
                continue
            if held.pending:
                return _hold_exit(*held), deferred
            deferred[held[2]] = held
    return None, deferred


def _persist_refusal(runner, receipt_authority, batch, intent_sha256) -> bool:
    """Make a refusal durable BEFORE it is reported: True when it is recorded (or the
    runner makes no binding, so recovery would hold its intent anyway), False when
    it could not be made durable."""
    if type(runner) is ManagedHoldRunner or getattr(runner, "writes_managed_binding", False) is not True:
        return True
    root = _evidence_root_of(receipt_authority)
    if root is None:
        return False
    try:
        _persist_kept(root, "refused", batch, intent_sha256)
    except OSError:
        return False
    return True


def _refusal_unpersisted(batch):
    """The named hold when a refusal could not be recorded durably: the intent is
    kept, never cleared."""
    return _hold_exit("hold:managed-refusal-unpersisted",
                      "a refused managed result could not be recorded", batch)


def _run_managed_review(runner, request, selection, receipt_authority=None):
    """Only a qualified local supervisor can return a native attestation.

    A result the runner RETURNED but this controller refuses is recorded durably as
    refused in the evidence root BEFORE the refusal is reported, so a later recovery
    can never clear the intent and turn that refusal into a fresh dispatch; if the
    record cannot be made durable the tick holds by name and the intent stays."""
    return _run_managed_review_core(runner, request, selection, receipt_authority)


def _run_managed_review_core(runner, request, selection, receipt_authority):
    returned = []

    def refuse(status, detail, batch):
        # persist the decision first; only then report it
        if returned and not _persist_refusal(runner, receipt_authority, batch, request.digest):
            return None, None, _refusal_unpersisted(batch)
        return None, None, _hold_exit(status, detail, batch)

    intent_id = getattr(request, "intent_id", "") or ""
    if type(runner) is not ManagedHoldRunner:
        # A refusal-only runner cannot have an effect, so it records no start intent
        # (a stale intent would hold every later tick as "reconciliation"). The intent
        # says whether this runner promises a durable binding BEFORE its effect: only
        # then does "intent without binding" prove that nothing ran.
        intent_id = intent_id or os.urandom(16).hex()
        request = replace(request, intent_id=intent_id)
        try:
            payload = json.dumps({
                "schema": 1, "request_sha256": request.digest,
                "intent_id": intent_id,
                "binding": getattr(runner, "writes_managed_binding", False) is True,
            }).encode() + b"\n"
            with (request.batch_dir / _MANAGED_INTENT).open("xb") as out:
                out.write(payload)
                out.flush()
                os.fsync(out.fileno())
            _sync_dir_path(request.batch_dir)
            _sync_dir_path(request.batch_dir.parent)
        except OSError:
            return None, None, _hold_exit("hold:managed-intent-unavailable",
                                         "managed start not recorded", request.batch)

    try:
        result = runner(request)
    except Exception as exc:
        code = getattr(exc, "code", None)
        if code in _TYPED_RUNNER_HOLDS:
            detail_map = getattr(exc, "detail", None)
            reason = detail_map.get("reason") if isinstance(detail_map, dict) else None
            if type(reason) is not str or reason not in _FIXED_HOLD_REASONS:
                reason = "refused_before_dispatch"
            root = _evidence_root_of(receipt_authority)
            if (type(runner) is not ManagedHoldRunner and root is not None
                    and getattr(runner, "writes_managed_binding", False) is True):
                # A typed pre-effect refusal comes from the preparation or the runner's
                # first checks: nothing was launched, and a reservation the preparation
                # made has been released (else it raised a non-typed hold, which keeps
                # the intent and binding for recovery). The intent and any early binding
                # are cleared.
                try:
                    _record_recovery_decision(
                        root, request.batch, request.digest, None,
                        "prepare_hold_cleared", detail=reason)
                except OSError:
                    pass
                try:
                    _clear_managed_intent(request.batch_dir, root)
                except OSError:
                    pass
            return None, None, _hold_exit(f"hold:{code}", _Fixed("reason=" + reason),
                                         request.batch)
        return None, None, _hold_exit("hold:managed-effect-unknown",
                                     "managed runner did not return a receipt", request.batch)
    returned.append(True)
    if type(result) is not ManagedReviewResult or result.request_sha256 != request.digest:
        return refuse("hold:managed-receipt-unverified",
                                     "receipt does not cover this request", request.batch)
    if result.returncode is None:
        return refuse("hold:managed-reconciliation",
                                     "managed reviewer exit unavailable", request.batch)
    if type(result.returncode) is not int or result.returncode != 0:
        return refuse("review-failed:managed-exit",
                                     "no successful managed reviewer exit", request.batch)
    if type(result.stdout) is not bytes or len(result.stdout) > _MANAGED_OUTPUT_CAP:
        return refuse("hold:managed-output-unverified",
                                     "managed output outside protocol bounds", request.batch)
    receipt = result.native
    if type(receipt) is not ManagedNativeReceipt or type(receipt.attestation) is not br.Attestation:
        return refuse("hold:managed-attestation-unverified",
                                     "invocation-bound native attestation required", request.batch)
    if (
        not native_session_valid(receipt.session)
        or (receipt.account_id, receipt.host_id) != (selection["account_id"], selection["host_id"])
    ):
        return refuse("hold:managed-native-binding-mismatch",
                                     "native session, account or host differs", request.batch)
    att = receipt.attestation
    try:
        br.verify_native_binding(att, selection)
    except br.BrainHold as held:
        return refuse(f"hold:{held.code}",
                                     "native attestation mismatch", request.batch)
    term = result.terminal_receipt
    if (
        type(term) is not ManagedTerminalReceipt
        or not all(_is_sha256_hex(v) for v in (
            term.terminal_digest, term.journal_digest, term.invocation_sha256,
            term.child_exit_sha256, term.start_receipt_sha256, term.lease_terminal_ref,
        ))
        or not all(type(v) is str and bool(v) for v in (term.job_id, term.attempt_id, term.operation_id))
    ):
        return refuse("hold:managed-terminal-unverified",
                                     "journal-joined terminal receipt required", request.batch)
    if term.lease_state != "released" or term.lease_terminal_ref != term.terminal_digest:
        return refuse("hold:managed-lease-unreleased",
                                     "confirmed durable lease release required", request.batch)
    # Fields alone are never enough, and the runner's own verifier is not authority:
    # the receipt is re-derived from the journal and lease authorities the controller
    # pinned independently of the runner object.
    try:
        pinned = (isinstance(receipt_authority, ManagedReceiptAuthority)
                  and receipt_authority is not runner
                  and receipt_authority.verify(
                      term, request_digest=request.digest, stdout=result.stdout,
                      returncode=result.returncode, native=receipt) is True)
    except Exception:
        pinned = False
    if not pinned:
        return refuse("hold:managed-terminal-unverified",
                                     "terminal receipt not bound to the pinned journal and lease", request.batch)
    # The verified session is carried into the batch's route record, binding the
    # batch to the native session the runner matched to this launched invocation.
    native = {"session": receipt.session, "source": att.source, "model": att.model, "effort": att.effort,
              "_terminal_receipt": term, "_intent_id": intent_id or None}
    return result.stdout.decode("utf-8", errors="replace"), native, None


def _write_evidence(path, text, managed):
    """Raw reviewer output: private durable evidence in a managed run (inside the
    batch's private-evidence directory), a plain write otherwise."""
    if managed:
        _write_private_evidence(path.parent, path.name, text)
    else:
        path.write_text(text, encoding="utf-8")


def _dispatch(host, *, managed_review=_DIRECT_REVIEW, receipt_authority=None):
    global _MANAGED_REDACT
    previous = _MANAGED_REDACT
    _MANAGED_REDACT = managed_review is not _DIRECT_REVIEW
    try:
        return _dispatch_run(host, managed_review=managed_review,
                             receipt_authority=receipt_authority)
    finally:
        _MANAGED_REDACT = previous


def _dispatch_run(host, *, managed_review=_DIRECT_REVIEW, receipt_authority=None):
    deferred = {}
    if managed_review is not _DIRECT_REVIEW:
        if type(managed_review) is not ManagedHoldRunner:
            if not callable(managed_review):
                return _hold_exit("hold:managed-runner-unqualified", "invalid managed runner")
            if (not isinstance(receipt_authority, ManagedReceiptAuthority)
                    or receipt_authority is managed_review):
                return _hold_exit("hold:managed-receipt-authority-unpinned",
                                  "journal and lease authorities must be pinned independently of the runner")
        if (isinstance(receipt_authority, ManagedReceiptAuthority)
                and receipt_authority is not managed_review):
            rec_rc, deferred = _recover_pending_managed_intents(receipt_authority)
            if rec_rc is not None:
                return rec_rc
    if not OUTBOX.exists():
        _emit({"review": "noop", "why": "outbox-absent"})
        return 0
    # ONE raw read binds parse and basis: rows, faults and outbox_bytes_digest
    # all derive from the same bytes, so a proposal appended between the parse
    # and the digest can never be silently stamped over (no parse/digest split).
    try:
        data = OUTBOX.read_bytes()
    except OSError as e:
        return _hold_exit("hold:outbox-unreadable", str(e)[:200])
    rows, faults = load_outbox_bytes(data)
    outbox_bytes_digest = hashlib.sha256(data).hexdigest()
    if faults:
        return _hold_exit("hold:outbox-malformed",
                          f"{len(faults)} malformed/partial outbox line(s): "
                          + json.dumps(faults[:3]))
    if not rows:
        _emit({"review": "noop", "why": "outbox-empty"})
        return 0
    batch, entries = build_batch(rows)
    ids = [e["id"] for e in entries]

    batch_dir = REVIEWS / f"batch-{batch}"
    if os.path.lexists(batch_dir / _MANAGED_INTENT):
        if batch in deferred:
            return _hold_exit(*deferred[batch])      # recovery's own, more specific hold
        return _hold_exit("hold:managed-reconciliation",
                          "existing managed intent requires reconciliation", batch)

    marker = read_marker()
    if (marker.get("protocol") == REVIEW_PROTOCOL
            and marker.get("batch") == batch
            and marker.get("status") == "advisory-ok"):
        if managed_review is _DIRECT_REVIEW:
            _emit({"review": "noop", "why": "already-reviewed", "batch": batch})
            return 0
        # A managed replay trusts the marker only when it covers THIS outbox (the
        # full digest, not just the batch id) and is durable now: a crash between
        # the marker rename and the directory sync leaves a visible but
        # unconfirmed marker, which is re-synced here before it is believed.
        if marker.get("outbox_sha256") == outbox_bytes_digest:
            if not _marker_durable():
                return _hold_exit("hold:storage-failure",
                                  "review marker durability unconfirmed", batch)
            _emit({"review": "noop", "why": "already-reviewed", "batch": batch})
            return 0
    if managed_review is not _DIRECT_REVIEW and not callable(managed_review):
        return _hold_exit("hold:managed-runner-unqualified", "invalid managed runner", batch)
    if managed_review is not _DIRECT_REVIEW and type(managed_review) is not ManagedHoldRunner and (
            not isinstance(receipt_authority, ManagedReceiptAuthority)
            or receipt_authority is managed_review):
        # Receipt authorities are pinned by the controller before any effect runs; a
        # runner cannot supply its own.
        return _hold_exit("hold:managed-receipt-authority-unpinned",
                          "journal and lease authorities must be pinned independently of the runner", batch)

    if type(managed_review) is ManagedHoldRunner and managed_review.hold_code in _TYPED_RUNNER_HOLDS:
        # A runner that can only refuse has nothing to route: its named hold (the
        # enrollment's own diagnosis) is reported as it is, never masked by a route
        # hold that comes from selecting a brain it will never dispatch to.
        reason = managed_review.reason
        if type(reason) is not str or reason not in _FIXED_HOLD_REASONS:
            reason = "refused_before_dispatch"
        return _hold_exit(f"hold:{managed_review.hold_code}", _Fixed("reason=" + reason), batch)

    ledger_fault = attempts_ledger_usable()
    if ledger_fault:
        return _hold_exit("hold:retry-ledger-unavailable", ledger_fault,
                          batch)
    try:
        cd = cooldown_active()
    except (OSError, UnicodeError, ValueError) as e:
        return _hold_exit("hold:retry-ledger-unavailable", str(e)[:200], batch)
    if cd:
        return _hold_exit("hold:cooldown-backoff",
                          f"consecutive review failures {cd['consecutive_failures']};"
                          f" retry in ~{cd['retry_in_s']}s"
                          f" (last: {cd['last_failure_reason']})", batch)

    # Route decision BEFORE any paid work. A policy HOLD is not a reviewer
    # failure: no record_failure, no cooldown (_route_hold never counts).
    try:
        selection, next_ledger, revision = select_route(host, int(time.time()))
    except br.BrainHold as h:
        return _route_hold(h, batch)
    # The resolver binds observations to fleet/permitted hosts, but nothing in
    # it proves where THIS dispatch runs: a route observation naming another
    # host must never fund a paid call from this machine. Fail closed as a
    # typed route HOLD (review R1 BR-5), never a failure.
    if selection.get("host_id") != host:
        return _route_hold(br.BrainHold(
            "route_host_not_local",
            f"selection observed on {selection.get('host_id')!r}, "
            f"local host {host!r}"), batch)

    try:
        digest = stage_snapshot(batch_dir, entries)
    except OSError as e:
        return _hold_exit("hold:storage-failure",
                          f"snapshot write failed: {e}", batch)
    if digest is None:
        return _hold_exit("hold:snapshot-conflict",
                          "existing snapshot for this batch differs — "
                          "immutable record never overwritten", batch)
    managed = managed_review is not _DIRECT_REVIEW
    try:
        if managed:
            # reviewer payloads live ONLY in a verified private evidence directory
            ensure_private_dir(batch_dir)
        brief_text = stage_brief(batch_dir, batch, entries)
        if managed:
            snapshot = (batch_dir / SNAPSHOT_NAME).read_bytes()
            if hashlib.sha256(snapshot).hexdigest() != digest:
                return _hold_exit("hold:snapshot-conflict", "managed snapshot changed", batch)
            brief_bytes = embed_snapshot_in_brief(brief_text.encode("utf-8"), snapshot)
            durable_write_text(batch_dir / "brief.md", brief_bytes.decode("utf-8", errors="replace"), private=True)
        else:
            brief_bytes = brief_text.encode("utf-8")
            (batch_dir / "brief.md").write_text(brief_text, encoding="utf-8")
    except (OSError, UnicodeError) as e:
        return _hold_exit("hold:storage-failure",
                          f"brief write failed: {e}", batch)

    session = str(uuid.uuid4())
    if managed:
        try:
            route = {key: selection[key] for key in (
                "role", "profile_ref", "binding_ref", "harness", "adapter_ref",
                "model", "reasoning", "native_effort", "account_id", "host_id",
                "digest", "native_source",
            )}
            route["revision"] = revision
            request = ManagedReviewRequest(
                batch, batch_dir, outbox_bytes_digest, digest, snapshot,
                brief_bytes, json.dumps(route, sort_keys=True).encode(),
            )
            br.save_ledger(LEDGER, next_ledger)
        except (OSError, UnicodeError, KeyError, TypeError, ValueError):
            return _hold_exit("hold:managed-preparation", "managed request unavailable", batch)
        stdout, native, refusal = _run_managed_review(
            managed_review, request, selection, receipt_authority)
        if refusal is not None:
            return refusal
    else:
        transport = resolve_transport(selection["adapter_ref"])
        if transport is None:
            record_failure("transport-absent", batch)
            return _hold_exit("review-unavailable:transport-absent",
                              f"no reviewer transport for {selection['harness']}", batch)
        # ASCII pointer prompt — the full brief is staged as ./brief.md in the
        # transport cwd. The brief text itself is NEVER passed as argv: argv is
        # locale/ARG_MAX fragile (a C-locale host cannot even encode an
        # em-dash there) and the file is the authoritative bytes anyway.
        prompt = ("You are the composer brain-pair reviewer. Read ./brief.md in "
                  "this directory IN FULL (it carries the checkpoint brief, the "
                  "proposal snapshot pointer and the exact output contract), "
                  "then follow it exactly.")
        try:
            cmd = transport_argv(selection, transport, prompt, session)
        except br.BrainHold as h:
            return _route_hold(h, batch)
        try:
            # the dispatch is committed from here: count it before any paid call
            br.save_ledger(LEDGER, next_ledger)
        except (OSError, UnicodeError) as e:
            return _hold_exit("hold:storage-failure",
                              f"route ledger write failed: {e}", batch)
        try:
            # Deterministic decode of transport output: model CLIs emit UTF-8;
            # locale-locked hosts must not crash on it (errors=replace keeps
            # weird bytes visible without breaking validation).
            r = subprocess.run(cmd, cwd=batch_dir, capture_output=True,
                               encoding="utf-8", errors="replace",
                               timeout=TIMEOUT_S)
            stdout = r.stdout or ""
        except subprocess.TimeoutExpired as e:
            record_failure("timeout", batch)
            return _hold_exit("review-failed:timeout", str(e)[:200], batch)
        except FileNotFoundError as e:
            record_failure("transport-absent", batch)
            return _hold_exit("review-unavailable:transport-absent",
                              str(e)[:120], batch)
        if r.returncode != 0:
            record_failure(f"transport-exit-{r.returncode}", batch)
            return _hold_exit("review-failed:transport-exit",
                              f"rc={r.returncode} stderr tail: "
                              f"{(r.stderr or '')[-200:]}", batch)
        # Native attestation BEFORE the verdict is parsed or admitted: the output
        # is admitted only when the session transcript reads back the selected
        # model and effort. A self-report or argv never attests.
        native = None
        if selection["adapter_ref"] == "consult-claude-v1":
            try:
                att = br.claude_attestation_for_session(session, claude_projects_dir())
                br.verify_native_binding(att, selection)
            except br.BrainHold as h:
                # a paid call already happened: unadmitted output enters retry
                # accounting, so an unreadable transcript cannot loop paid calls
                record_failure(f"attestation: {h.code}", batch)
                return _hold_exit(f"hold:{h.code}",
                                  "native attestation not admitted: "
                                  f"{str(h.detail or '')[:160]}", batch)
            native = {"source": att.source, "model": att.model, "effort": att.effort}
    raw_native_session = None
    verified_term = None
    verified_intent_id = None
    if managed and native is not None:
        # The raw native session is decoder-supplied: it stays in private evidence
        # (written with the verdict artifacts below), and the marker carries only
        # its digest.
        raw_native_session = native.get("session")
        verified_term = native.get("_terminal_receipt")
        verified_intent_id = native.get("_intent_id")
        native = {key: value for key, value in native.items()
                  if key not in ("session", "_terminal_receipt", "_intent_id")}
        if raw_native_session is not None:
            native["session_sha256"] = hashlib.sha256(
                str(raw_native_session).encode("utf-8")).hexdigest()
    route_record = {"profile_ref": selection["profile_ref"],
                    "harness": selection["harness"],
                    "adapter_ref": selection["adapter_ref"],
                    "model": selection["model"],
                    "effort": selection["native_effort"],
                    "host_id": selection["host_id"],
                    "skipped": selection["skipped"],
                    "digest": selection["digest"],
                    "revision": revision,
                    "native": native}

    try:
        verdicts, counts = parse_verdict(stdout, set(ids), batch)
    except ValueError as e:
        if managed:
            # a refused result: durable BEFORE it is reported (recovery must never clear
            # the intent and review this batch again as if nothing had been refused)
            if not _persist_refusal(managed_review, receipt_authority, batch, request.digest):
                return _refusal_unpersisted(batch)
            record_failure("verdict-schema: managed verdict schema rejected", batch)
            try:
                _write_private_evidence(batch_dir, "verdict-rejected.txt", stdout)
            except (OSError, UnicodeError):
                pass
            return _hold_exit("review-rejected:verdict-schema",
                              "managed verdict schema rejected", batch)
        record_failure(f"verdict-schema: {e}", batch)
        try:
            _write_evidence(batch_dir / "verdict-rejected.txt", stdout, managed)
        except (OSError, UnicodeError):
            pass
        return _hold_exit("review-rejected:verdict-schema", str(e), batch)

    try:
        changed = (hashlib.sha256(OUTBOX.read_bytes()).hexdigest()
                   != outbox_bytes_digest)
    except OSError as e:
        # post-invocation storage fault: typed hold AND retry accounting,
        # so a persistent write fault cannot trigger repeated paid calls
        detail = "basis re-read failed after managed review" if managed else f"basis re-read failed after review: {e}"
        record_failure(f"basis-re-read: {e}" if not managed else "basis-re-read: storage-failure", batch)
        return _hold_exit("hold:storage-failure", detail, batch)
    if changed:
        try:
            _write_evidence(batch_dir / "verdict-stale.txt", stdout, managed)
        except (OSError, UnicodeError):
            pass
        return _hold_exit("stale-basis",
                          "outbox changed while the review ran — verdict "
                          "not applied; next tick reviews the new batch",
                          batch)

    try:
        # Verdict artifacts are durable BEFORE the marker, and the marker is
        # durable BEFORE advisory-ok is reported (fsync file, rename, fsync dir).
        # Managed runs keep the reviewer payload ONLY in the private evidence
        # directory; the batch directory carries no verdict text.
        try:
            acceptance = (_acceptance_record(managed_review, receipt_authority, batch, request.digest,
                                             terminal_receipt=verified_term, intent_id=verified_intent_id)
                          if managed else None)
        except _BindingInvalid:
            record_failure("binding_invalid", batch)
            return _hold_exit("hold:binding_invalid", _Fixed("reason=binding_invalid"), batch)
        verdict_json = json.dumps(
            {"protocol": REVIEW_PROTOCOL, "batch": batch,
             "snapshot_sha256": digest,
             "outbox_sha256": outbox_bytes_digest,
             "proposal_ids": ids,
             "verdicts": {pid: verdicts[pid] for pid in ids},
             "counts": counts, "route": route_record,
             "advisory": True, "at": _now()}, indent=1) + "\n"
        attempt_id = None
        artifacts = None
        if managed:
            attempt_id = (
                acceptance["attempt_id"]
                if isinstance(acceptance, dict) and acceptance.get("attempt_id")
                else (getattr(verified_term, "attempt_id", None)
                      or verified_intent_id
                      or uuid.uuid4().hex)
            )
            artifacts = {"attempt_id": attempt_id}
            if raw_native_session is not None:
                _, sess_sha = _write_private_attempt_artifact(
                    batch_dir, attempt_id, "native-session.json",
                    json.dumps({"session": raw_native_session}) + "\n")
                artifacts["native_session_sha256"] = sess_sha
            _, md_sha = _write_private_attempt_artifact(
                batch_dir, attempt_id, "verdict.md", stdout)
            _, json_sha = _write_private_attempt_artifact(
                batch_dir, attempt_id, "verdict.json", verdict_json)
            artifacts["verdict_md_sha256"] = md_sha
            artifacts["verdict_json_sha256"] = json_sha
        else:
            durable_write_text(batch_dir / "verdict.md", stdout)
            durable_write_text(batch_dir / "verdict.json", verdict_json)
        write_marker({
            "protocol": REVIEW_PROTOCOL, "batch": batch,
            "snapshot_sha256": digest, "outbox_sha256": outbox_bytes_digest,
            "proposal_ids": ids, "counts": counts, "route": route_record,
            "status": "advisory-ok",
            **({"acceptance": acceptance} if acceptance is not None else {}),
            **({"attempt_id": attempt_id, "artifacts": artifacts} if artifacts is not None else {}),
            "advisory_note": "brain-pair triage only — NOT independent "
                             "worker-completion acceptance, NOT a "
                             "completion receipt, no repairs executed",
            "dispatched_at": _now(), "review_dir": (str(batch_dir.relative_to(STATE))
                                                        if managed else str(batch_dir))})
    except (OSError, UnicodeError) as e:
        # post-invocation storage fault: the paid transport call already
        # happened, so this failure MUST enter the retry accounting — a
        # persistent write fault otherwise re-invokes the reviewer every
        # tick with no cooldown (editor finding F-3, round-3 review).
        record_failure("storage-write: managed storage failure" if managed else f"storage-write: {e}", batch)
        return _hold_exit("hold:storage-failure",
                          "verdict/marker write failed" if managed else f"verdict/marker write failed: {e}", batch)
    record_success()
    if managed:
        try:
            _clear_managed_intent(batch_dir, _evidence_root_of(receipt_authority))
        except OSError:
            # Every sync of the cleanup is mandatory. If one fails the accepted state is
            # not provably durable and clean, so the marker is retracted like any other
            # uncommitted write: advisory-ok is never reported over it, and recovery (which
            # accepts only a durable matching marker) keeps the intent.
            _retract_marker(batch)
            record_failure("storage-write: managed cleanup failure", batch)
            return _hold_exit("hold:storage-failure", "managed cleanup not durable", batch)

    if managed:
        # no reviewer text or path leaves private evidence storage
        board_body = (
            f"composer-review {host}: batch {batch} reviewed advisorially"
            f" ({len(entries)} proposals, {observation_count()} "
            f"observations, counts={json.dumps(counts, sort_keys=True)},"
            f" snapshot={digest[:12]}). The verdict is held in private "
            f"evidence storage. Repairs are PROPOSED, not "
            f"executed — owning campaigns pick them up. This is triage, "
            f"not completion acceptance."
        )
    else:
        tail = "\n".join(stdout.strip().splitlines()[-6:])[:1500]
        board_body = (
            f"composer-review {host}: batch {batch} reviewed advisorially"
            f" ({len(entries)} proposals, {observation_count()} "
            f"observations). Verdict tail:\n{tail}\n"
            f"Full: {batch_dir}/verdict.md. Repairs are PROPOSED, not "
            f"executed — owning campaigns pick them up. This is triage, "
            f"not completion acceptance."
        )
    _emit({"review": "advisory-ok", "batch": batch, "counts": counts,
           "snapshot_sha256": digest, "advisory": True,
           "board": post_board(board_body, host)})
    return 0


# Legacy/managed coexistence (one review state, two callers). The shared review
# lock only serializes callers; it cannot say WHICH caller holds it. So:
#  - a direct (legacy) run also holds a separate legacy-presence lock for its
#    whole run, which a managed run probes before it starts;
#  - the legacy timer is a marker (operator file, or the installed legacy
#    systemd timer's enablement link for the default state);
#  - a managed enrollment writes an enrollment marker, after which every
#    direct run for that state refuses.
LEGACY_LOCK_NAME = "review-legacy.lock"
LEGACY_TIMER_MARKER_NAME = "legacy-review-timer.active"
MANAGED_ENROLLED_MARKER_NAME = "managed-review-enrolled.json"
LEGACY_TIMER_UNIT = "composer-tick.timer"


def managed_enrolled_marker_path():
    return STATE / MANAGED_ENROLLED_MARKER_NAME


def managed_enrolled():
    return os.path.lexists(managed_enrolled_marker_path())


def record_managed_enrollment(identity):
    """Durably write the enrollment marker (idempotent). `identity` is a small
    JSON-able dict of non-secret enrollment facts."""
    path = managed_enrolled_marker_path()
    STATE.mkdir(parents=True, exist_ok=True)
    durable_write_text(path, json.dumps(
        {"schema": 1, "managed": True, "identity": identity}, sort_keys=True) + "\n")


def _legacy_lock_held():
    """True when a direct review run holds the legacy-presence lock. Any
    inability to probe counts as held (fail closed)."""
    try:
        fd = os.open(STATE / LEGACY_LOCK_NAME, os.O_RDWR | os.O_CREAT, 0o600)
    except FileNotFoundError:
        return False
    except OSError:
        return True
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        except OSError:
            return True
        fcntl.flock(fd, fcntl.LOCK_UN)
        return False
    finally:
        os.close(fd)


def _legacy_timer_marked():
    if os.path.lexists(STATE / LEGACY_TIMER_MARKER_NAME):
        return True
    home = Path(os.environ.get("HOME") or Path.home())
    try:
        default_state = os.path.realpath(home / ".yggterm/swarm/composer")
        if os.path.realpath(STATE) != default_state:
            return False
    except OSError:
        return True
    return os.path.lexists(
        home / ".config/systemd/user/timers.target.wants" / LEGACY_TIMER_UNIT)


def legacy_review_active():
    """A legacy review lock-holder or timer marker is active for this state."""
    return _legacy_timer_marked() or _legacy_lock_held()


def main(*, managed_review=_DIRECT_REVIEW, receipt_authority=None, quota_source_factory=None,
         dispatch_factory=None):
    global _MANAGED_REDACT, _QUOTA_SOURCE_FACTORY
    previous = _MANAGED_REDACT
    previous_factory = _QUOTA_SOURCE_FACTORY
    is_managed = (managed_review is not _DIRECT_REVIEW) or (dispatch_factory is not None)
    _MANAGED_REDACT = is_managed
    # only a managed run may carry a quota source; the direct path never does
    _QUOTA_SOURCE_FACTORY = quota_source_factory if _MANAGED_REDACT else None
    try:
        return _main(managed_review=managed_review, receipt_authority=receipt_authority,
                     dispatch_factory=dispatch_factory)
    finally:
        _MANAGED_REDACT = previous
        _QUOTA_SOURCE_FACTORY = previous_factory


def _main(*, managed_review=_DIRECT_REVIEW, receipt_authority=None, dispatch_factory=None):
    global _QUOTA_SOURCE_FACTORY
    host = host_id()
    is_managed = (managed_review is not _DIRECT_REVIEW) or (dispatch_factory is not None)
    if not is_managed:
        if managed_enrolled():
            return _hold_exit("hold:managed-enrolled-legacy-refused",
                              "managed review owns this state")
    elif legacy_review_active():
        return _hold_exit("hold:legacy-review-active",
                          "legacy review is active for this state")
    try:
        STATE.mkdir(parents=True, exist_ok=True)
        lockf = open(LOCK, "a+")
    except OSError as e:
        record_hold("hold:storage-failure", f"state/lock open failed: {e}")
        _emit({"review": "review-failed", "status": "hold:storage-failure",
               "debt": "retained", "detail": str(_redact(str(e)))[:200]})
        return 2
    legacyf = None
    try:
        try:
            fcntl.flock(lockf, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            # Contention is serialization working, not debt: distinct rc=3
            # observable so no caller can mistake busy for success OR debt.
            _emit({"review": "busy",
                   "why": "another dispatch holds the review lock"})
            return 3
        if dispatch_factory is not None:
            dispatch = dispatch_factory()
            if (hasattr(dispatch, "runner") and hasattr(dispatch, "receipt_authority")
                    and hasattr(dispatch, "quota_source_factory")):
                managed_review = dispatch.runner
                receipt_authority = dispatch.receipt_authority
                _QUOTA_SOURCE_FACTORY = dispatch.quota_source_factory
            else:
                managed_review = dispatch
                receipt_authority = getattr(dispatch, "receipt_authority", None)
                _QUOTA_SOURCE_FACTORY = None
        if not is_managed:
            try:
                legacyf = open(STATE / LEGACY_LOCK_NAME, "a+")
                fcntl.flock(legacyf, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                return _hold_exit("hold:storage-failure",
                                  "legacy presence lock unavailable")
            # re-check under the lock: enrollment may have landed meanwhile
            if managed_enrolled():
                return _hold_exit("hold:managed-enrolled-legacy-refused",
                                  "managed review owns this state")
        return _dispatch(host, managed_review=managed_review, receipt_authority=receipt_authority)
    finally:
        for handle in (legacyf, lockf):
            if handle is None:
                continue
            try:
                fcntl.flock(handle, fcntl.LOCK_UN)
            except OSError:
                pass
            handle.close()


if __name__ == "__main__":
    sys.exit(main())
