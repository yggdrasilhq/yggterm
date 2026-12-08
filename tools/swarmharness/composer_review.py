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
- Legacy writer fence (D20): managed startup and the final pre-commit check
  refuse while any legacy miner launcher (``composer-tick.timer`` /
  ``composer-tick.service`` systemd user units or a ``crontab`` line invoking
  ``composer-tick.py``) is active or cannot be verified. A person deliberately
  running an old copy by hand is an operator action outside the threat model,
  recorded as an N-class limit under D20.
  A model failure retains review debt.

All paths $HOME-relative: runs on any host with a composer install.

The outbox writer lock covers the final basis check and the acceptance or replay
decision. While holding it, scan for legacy miners before rereading the digest:
a legacy writer that exited before the scan is caught by that reread, and the
startup ordering fence prevents a later legacy start from running old bytes.
"""
from collections.abc import Iterable, Mapping
from dataclasses import asdict, dataclass, replace
import base64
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
    from . import durable_fs
    from . import swarmconfig as sc
except ImportError:  # script/flat import (composer-tick.py, composer_deploy.sh)
    import brain_observations as bo
    import brain_route as br
    import durable_fs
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


@dataclass(frozen=True)
class Verified:
    """Confirmed verification match."""
    info: Any = None

    def __bool__(self) -> bool:
        return True


class _LookupMismatchForbidden(Exception):
    """A ``Mismatch`` was constructed while a lookup error (an ``OSError`` or an
    authority/transport error) was being handled: a lookup failure is never a content
    fact. The acceptance-evidence classifier turns this into ``Retryable``."""


@dataclass(frozen=True)
class Mismatch:
    """Confirmed negative / mismatch — the ONLY result that may retract or settle.

    RUNTIME-ENFORCED (cycle 23, gate-8 items 2 and 12): a ``Mismatch`` cannot be
    constructed while a lookup error is being handled anywhere up the stack (the
    ``except OSError: return Mismatch(...)`` shape). Confirmed absence (ENOENT,
    ENOTDIR) and a record over its cap are content facts and stay allowed."""
    reason: str
    info: Any = None

    def __post_init__(self):
        handling = sys.exception()
        if handling is not None and _is_lookup_error(handling) and not _is_content_oserror(handling):
            raise _LookupMismatchForbidden("mismatch_from_lookup_error")

    def __bool__(self) -> bool:
        return False


@dataclass(frozen=True)
class Retryable:
    """Transient read, sync, authority, or job-store error — preserves marker & intent."""
    reason: str
    info: Any = None

    def __bool__(self) -> bool:
        return False


VerificationResult = Verified | Mismatch | Retryable


def _lookup_error_types() -> tuple:
    """Exception types that mean "the evidence could not be READ right now": storage
    (``OSError``, which includes ``_EvidenceUnreadable`` and ``_CutoverIncomplete``),
    the local lease database (``sqlite3.Error``), and the lease authority, its
    transport and the broker/job-store readers. Imported lazily (no import cycle)."""
    import sqlite3
    found = [OSError, sqlite3.Error]
    for module, names in (("auth_lease_authority", ("LeaseAuthorityUnavailable", "TransportError")),
                          ("broker_worker_adapter", ("Hold",)),
                          ("review_jobs", ("Hold",))):
        mod = sys.modules.get(f"{__package__}.{module}" if __package__ else module)
        if mod is None:
            mod = sys.modules.get(module)
        for name in names:
            kind = getattr(mod, name, None) if mod is not None else None
            if isinstance(kind, type) and issubclass(kind, BaseException):
                found.append(kind)
    return tuple(found)


def _is_lookup_error(exc: BaseException) -> bool:
    return isinstance(exc, _lookup_error_types())


def _is_content_oserror(exc: BaseException) -> bool:
    """The two ``OSError`` shapes that ARE content facts: confirmed absence of the
    exact path, and a record over its cap."""
    return isinstance(exc, _RecordOversize) or (
        type(exc) in (FileNotFoundError, NotADirectoryError)
        or (type(exc) is OSError and getattr(exc, "errno", None) in _ABSENT_ERRNOS))


def _acceptance_evidence_error(exc: BaseException,
                               reason: str = "evidence_unreadable") -> VerificationResult:
    """THE classifier for an exception raised while acceptance evidence is read
    (cycle 23, gate-8 items 2 and 12). Every lookup failure (storage, lease database,
    authority, transport, broker or job-store reader) is ``Retryable``: it preserves
    the marker and the intent and is never ``Mismatch``, never a retraction and never
    a persisted refusal. A forbidden lookup-born ``Mismatch`` is ``Retryable`` too.
    Only a deterministic content error (``ValueError``/``TypeError`` from a qualifier
    over persisted bytes) is ``Mismatch``. Anything else is unclassified: never a
    verdict either way, it holds as ``Retryable``."""
    if _is_lookup_error(exc) or isinstance(exc, _LookupMismatchForbidden):
        return Retryable(reason)
    if isinstance(exc, (ValueError, TypeError)):
        return Mismatch("malformed_persisted_id")
    return Retryable("unclassified_verifier_error")


def _confirmed_result(check) -> VerificationResult:
    """Run an acceptance-evidence check and, before a ``Mismatch`` may be acted on
    durably (a persisted refusal), RETRY it: the result is ``Mismatch`` only when two
    independent runs return the same reason. A different second answer is
    ``Retryable`` (unstable evidence is never a confirmed refusal); an exception from
    either run goes through THE classifier."""
    def once():
        try:
            return check()
        except Exception as exc:  # noqa: BLE001
            return _acceptance_evidence_error(exc, "evidence_unreadable")
    first = once()
    if not isinstance(first, Mismatch):
        return first
    second = once()
    if isinstance(second, Mismatch) and second.reason == first.reason:
        return second
    if isinstance(second, Retryable):
        return second
    return Retryable("unconfirmed_mismatch")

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
                raise ValueError("outbox:key_normalization_collision")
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
            raise ValueError("duplicate JSON key")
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
    # Records are delimited by "\n" ONLY (str.splitlines would also split on U+2028,
    # U+2029, U+0085 and others, which canonical JSON writes literally inside a row).
    for ln, line in enumerate(text.split("\n"), 1):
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
        durable_fs.mkdir_entry_durable(HOLDS.parent, parents=True, exist_ok=True)
        with durable_fs.open_nondurable(HOLDS, "a", encoding="utf-8") as f:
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
        # durable (temp, fsync, rename, directory fsync): a failure count lost to a
        # power cut would silently shorten the cooldown in front of paid calls
        durable_write_text(ATTEMPTS, json.dumps(a, indent=1))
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
        if _present(ATTEMPTS):
            with durable_fs.open_nondurable(ATTEMPTS, "a", encoding="utf-8"):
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
        durable_fs.unlink_path_durable(ATTEMPTS)
    except OSError:
        pass  # absent, or not removable: the retry history is kept (fail closed)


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
    """The marker as a dict; {} when absent, unreadable or corrupt. Display/test use
    only: a DECISION reads ``_read_marker_strict`` (an error is never "no marker")."""
    try:
        return _read_marker_strict()
    except OSError:
        return {}


def _read_marker_strict():
    """The marker as a dict; {} for CONFIRMED absence or corrupt content. Any lookup
    or read error raises OSError."""
    try:
        raw = _read_exact(MARKER, _MANAGED_SERIALIZED_CAP)
    except _RecordOversize:
        return {}
    if raw is None:
        return {}
    try:
        value = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeError):
        return {}
    return value if isinstance(value, dict) else {}


def snapshot_digest(batch_dir):
    """Digest of the staged snapshot; None ONLY when it is confirmed absent (a lookup
    or read error raises, and the caller holds)."""
    raw = _read_exact(batch_dir / SNAPSHOT_NAME, 1 << 30)
    if raw is None:
        return None
    return hashlib.sha256(raw).hexdigest()


_HELD_REVIEW_DIRS: list = []     # validated batch directories held by this dispatch


def _open_dir(path, flags):
    """``os.open`` of a DIRECTORY, aware of a held review directory: a path under
    ``/proc/self/fd/<held>`` is opened by descriptor from the held directory, one
    O_NOFOLLOW component at a time (the held directory itself is never re-resolved;
    O_NOFOLLOW on the magic link would refuse it). Any other path opens as given."""
    text = str(path)
    for held in _HELD_REVIEW_DIRS:
        prefix = f"/proc/self/fd/{held}"
        if text == prefix or text.startswith(prefix + "/"):
            fd = os.dup(held)
            try:
                for name in [p for p in text[len(prefix):].split("/") if p]:
                    child = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
                                    | _O_CLOEXEC, dir_fd=fd)
                    os.close(fd)
                    fd = child
            except BaseException:
                os.close(fd)
                raise
            return fd
    return os.open(path, flags)


def _sync_dir_path(path):
    if _HELD_REVIEW_DIRS and str(path).startswith("/proc/self/fd/"):
        directory = _open_dir(path, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
        return
    durable_fs.sync_dir(path)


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


def _route_evidence_name(request_sha256: str) -> str:
    """The batch's private record of the route of request ``request_sha256``."""
    return f"route-{request_sha256}.json"


def _canonical_verdict_json(batch, snapshot_sha256, outbox_sha256, ids, verdicts, counts,
                            route) -> str:
    """THE managed verdict.json: a pure function of verified inputs (the snapshot's
    batch and ids, the verified verdict.md's verdicts and counts, the verified
    request's route), canonical bytes (sorted keys, no timestamp). A reader
    re-derives it and compares byte for byte; any changed or added field differs."""
    return json.dumps(
        {"protocol": REVIEW_PROTOCOL, "batch": batch, "snapshot_sha256": snapshot_sha256,
         "outbox_sha256": outbox_sha256, "proposal_ids": list(ids),
         "verdicts": {pid: verdicts[pid] for pid in ids}, "counts": counts,
         "route": route, "advisory": True},
        sort_keys=True, indent=1, ensure_ascii=True) + "\n"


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
    durable_fs.write_exclusive_durable(target, data)
    return target, hashlib.sha256(data).hexdigest()


def _marker_durable_at(marker_path: Path) -> bool:
    """fsync the marker file (O_NOFOLLOW) and its parent directory NOW: a marker
    published by another run is believed only once its bytes and directory entry
    are confirmed durable."""
    try:
        fd = os.open(marker_path, os.O_RDONLY | os.O_NOFOLLOW | _O_CLOEXEC)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
        _sync_dir_path(marker_path.parent)
    except OSError:
        return False
    return True


# Verifier reasons that are storage conditions (OSError for the artifact reader);
# every other refusal is a content refusal (ValueError). Both are fixed codes.
_ARTIFACT_OSERROR_REASONS = frozenset({
    "marker_not_durable", "marker_unreadable", "artifact_missing_or_oversize",
    "evidence_unreadable",
    "lease_read_failed", "missing_or_unreadable_journal", "job_store_lookup_error",
})


def read_managed_artifact(filename: str, *, marker: dict | None = None,
                          state_root: Path | str | None = None,
                          receipt_authority: "ManagedReceiptAuthority | None" = None) -> str:
    """Resolve and verify an artifact against the state's dispatch marker under
    the review lock, confirming marker durability before returning bytes.

    The ONE evidence barrier (``_verify_attempt_evidence_detail``) does all of it:
    the exact marker is fsynced (file and directory) and read through the same
    descriptor, an explicitly supplied marker must equal it, and the artifact is
    read durably and digest-checked against it. There is no fallback: a marker
    that cannot be confirmed durable, or that differs from the one supplied,
    raises; the artifact returned is the very bytes the barrier verified.

    A verdict is returned only for an ACCEPTED attempt (``accepted_attempt``): the
    marker's managed acceptance must name the attempt whose artifacts are read, and
    that terminal attempt must verify in full against ``receipt_authority`` (the
    controller's pinned authority). Without one nothing is returned.
    """
    if filename not in _ARTIFACT_KEY_BY_NAME:
        raise ValueError("unknown_artifact_name")
    root = Path(STATE if state_root is None else state_root).resolve()
    lock_path = root / "review.lock"
    lockf = durable_fs.open_lock(lock_path, "a+")
    try:
        fcntl.flock(lockf, fcntl.LOCK_SH | fcntl.LOCK_NB)
        try:
            if state_root is None:
                marker_path, in_state = MARKER, False
            else:
                marker_path, in_state = root / "dispatch.json", True
            res = _verify_attempt_evidence(
                root,
                {
                    "marker_path": marker_path,
                    "expected_marker": marker,
                    "artifact_filename": filename,
                    "check_marker_in_state": in_state,
                    "receipt_authority": receipt_authority,
                },
                require=("accepted_attempt", "artifact"),
            )
            if isinstance(res, Retryable):
                reason = res.reason or "evidence_unreadable"
                raise OSError(reason)
            if isinstance(res, Mismatch):
                reason = res.reason or "artifact_unverified"
                raise ValueError(reason)
            info = res.info
            if not isinstance(info, dict) or not isinstance(info.get("artifact_bytes"), bytes):
                reason = "artifact_unverified"
                raise ValueError(reason)
            return info["artifact_bytes"].decode("utf-8")
        finally:
            try:
                fcntl.flock(lockf, fcntl.LOCK_UN)
            except OSError:
                pass
    finally:
        lockf.close()


def read_accepted_verdict(*, marker: dict, state_root: Path | str,
                          receipt_authority: "ManagedReceiptAuthority | None") -> tuple[str, str]:
    """THE downstream door to an accepted batch (cycle 24 item 17): the verified
    ``verdict.json`` text AND the ACCEPTED BASIS it covers, as one result.

    The accepted basis is the outbox digest the acceptance recorded and the terminal
    request bound (``acceptance.outbox_sha256``, equal to the marker's), never a live
    outbox file: the miners' ``outbox.jsonl`` legitimately grows after acceptance. A
    consumer that hashed it would refuse a valid accepted batch. ``read_managed_artifact`` verifies the
    marker, its acceptance and the attempt in full first; anything unverified raises."""
    text = read_managed_artifact("verdict.json", marker=marker, state_root=state_root,
                                 receipt_authority=receipt_authority)
    acceptance = marker.get("acceptance") if isinstance(marker, dict) else None
    basis = acceptance.get("outbox_sha256") if isinstance(acceptance, dict) else None
    if not _is_sha256_hex(basis) or basis != marker.get("outbox_sha256"):
        raise ValueError("accepted_basis_unbound")
    return text, basis


def stage_snapshot(batch_dir, entries, *, held=False):
    """Write once; an existing snapshot for this batch dir must match byte
    for byte — batch records are immutable. Returns the digest or None on
    conflict."""
    payload = "".join(_canonical(e["row"]) + "\n" for e in entries)
    digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()
    existing = snapshot_digest(batch_dir)
    if existing is not None:
        return digest if existing == digest else None
    if not held:      # a held directory was created durably by its validated walk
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
        raise br.BrainHold("owner_deny_or_unknown", 'composer_review:detail_redacted')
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
                           'composer_review:detail_redacted') from None
    latches = raw.get("latches") if isinstance(raw, dict) else None
    if not isinstance(latches, dict):
        raise br.BrainHold("owner_deny_or_unknown", "deny store malformed")
    if latches:
        raise br.BrainHold("owner_deny_or_unknown",
                           'composer_review:detail_redacted')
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
            raise br.BrainHold("config_not_admitted", 'composer_review:detail_redacted')
        if source not in ("release", "checkpoint"):
            raise br.BrainHold("config_not_admitted", 'composer_review:detail_redacted')
    elif mode == "last_good":
        # A recovered config chain exists but fails the admission invariants
        # (faults present, source not a verified release/checkpoint):
        # review R1 BR-1. Containment-only keeps its established code below.
        raise br.BrainHold("config_not_admitted",
                           'composer_review:detail_redacted')
    else:
        raise br.BrainHold("config_not_active", 'composer_review:detail_redacted')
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
                       'composer_review:detail_redacted')


def resolve_transport(adapter_ref=None):
    """The reviewer transport binary for the selected adapter. Never silently
    downgrades: a missing transport is a typed unavailability, not a cheaper
    model. COMPOSER_REVIEW_BIN locates the binary only; it selects no brain."""
    env_bin = os.environ.get("COMPOSER_REVIEW_BIN")
    def regular(path):
        info = _lookup(path, follow=True)
        return info is not None and stat.S_ISREG(info.st_mode)

    try:
        if env_bin:
            p = Path(env_bin)
            return str(p) if regular(p) else None
        name = "claude" if adapter_ref == "consult-claude-v1" else "codex"
        ynpm = Path.home() / f".yggterm/ynpm/bin/{name}"
        if regular(ynpm):
            return str(ynpm)
    except OSError:
        return None   # an unreadable transport is unavailable (the review holds)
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
    raw = [l.strip() for l in (stdout or "").split("\n") if l.strip()]   # "\n" framing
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
        if _lookup(p, follow=True) is None:
            return "board-absent"
        post = {"ts": _now(), "board": BOARD,
                "from": {"row_uuid": f"composer-review-{host}",
                         "harness": "composer-review", "seat": None},
                "kind": "note", "body": body[:3500]}
        with durable_fs.open_nondurable(p, "a", encoding="utf-8") as f:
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
    fd = _open_dir(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | _O_CLOEXEC)
    try:
        st = os.fstat(fd)
        if require_private and (st.st_uid != os.geteuid() or (st.st_mode & 0o077) != 0):
            raise OSError(errno.EACCES, "evidence directory is not private")
    except BaseException:
        os.close(fd)
        raise
    return fd


def _ancestor_safe(st) -> bool:
    """An ancestor ABOVE the state root may not be replaceable by another user: owned
    by root or this user, and not group/other-writable (a root-owned sticky directory
    such as /tmp is allowed: nobody else can rename our entry in it)."""
    if st.st_uid not in (0, os.geteuid()) or not stat.S_ISDIR(st.st_mode):
        return False
    if st.st_mode & 0o022 == 0:
        return True
    return bool(st.st_mode & stat.S_ISVTX) and st.st_uid == 0


def _open_private_review_dir(batch_dir) -> int:
    """Walk from ``/`` to ``batch_dir`` BY DESCRIPTOR (each component opened relative
    to its validated parent, O_DIRECTORY|O_NOFOLLOW): every ancestor above STATE must be
    non-replaceable by another user; STATE, ``reviews`` and the batch directory are
    created if absent and must be uid-owned and 0700 (tightened). Returns the held
    batch-directory descriptor (cycle 16, gate-6 item 12). Raises OSError."""
    batch_dir = Path(batch_dir)
    if batch_dir.parent != Path(REVIEWS) or Path(REVIEWS).parent != Path(STATE):
        raise OSError(errno.EINVAL, "review directory outside the state root")
    state = Path(os.path.realpath(STATE))
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | _O_CLOEXEC
    fd = os.open("/", flags)
    try:
        ancestors = state.parts[1:-1]
        for index, name in enumerate(state.parts[1:]):
            child = os.open(name, flags, dir_fd=fd)
            os.close(fd)
            fd = child
            if index < len(ancestors) and not _ancestor_safe(os.fstat(fd)):
                # exempt BY POSITION: only STATE itself (validated below) skips the
                # ancestor rule, never an earlier component sharing its name
                raise OSError(errno.EACCES, "review ancestry replaceable")
        for name in (None, Path(REVIEWS).name, batch_dir.name):
            if name is not None:
                try:
                    durable_fs.mkdir_durable_at(fd, name, exist_ok=True)
                except FileExistsError:
                    pass
                child = os.open(name, flags, dir_fd=fd)
                os.close(fd)
                fd = child
            st = os.fstat(fd)
            if st.st_uid != os.geteuid() or not stat.S_ISDIR(st.st_mode):
                raise OSError(errno.EACCES, "review directory not owned by this user")
            if st.st_mode & 0o077:
                os.fchmod(fd, 0o700)
    except BaseException:
        os.close(fd)
        raise
    return fd


def _ensure_private_review_ancestry(batch_dir) -> Path:
    """Open and HOLD the validated batch directory (``_open_private_review_dir``) for
    the rest of the dispatch, and return the path every managed artifact is written
    through: ``/proc/self/fd/<held>``, which resolves through the held descriptor, never
    through a re-resolved ancestor (Linux procfs, as the spec states)."""
    fd = _open_private_review_dir(batch_dir)
    _HELD_REVIEW_DIRS.append(fd)
    return Path(f"/proc/self/fd/{fd}")


def _held_review_dir(batch_dir):
    """The held, validated batch directory (as its /proc/self/fd path) when this
    dispatch holds one, else ``batch_dir`` itself (cycle 16 class sweep)."""
    if _HELD_REVIEW_DIRS:
        return Path(f"/proc/self/fd/{_HELD_REVIEW_DIRS[-1]}")
    return Path(batch_dir)


def _release_review_dirs() -> None:
    while _HELD_REVIEW_DIRS:
        os.close(_HELD_REVIEW_DIRS.pop())


def ensure_private_dir(directory):
    """Create (or tighten) ``directory`` as a private 0700 evidence directory."""
    directory = Path(directory)
    if not (_HELD_REVIEW_DIRS and str(directory).startswith("/proc/self/fd/")):
        durable_fs.make_dirs_durable(directory, stop_at=directory.parent, mode=0o700)
    fd = _open_dir(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | _O_CLOEXEC)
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
    fsynced on EVERY call, whether or not this call created it."""
    directory = Path(directory)
    if _HELD_REVIEW_DIRS and str(directory).startswith("/proc/self/fd/"):
        floor_path = Path(floor) if floor is not None else directory.parent
        chain = []
        cur = directory
        while cur != floor_path and cur.parent != cur:
            chain.append(cur)
            cur = cur.parent
        for path in reversed(chain):
            try:
                parent_fd = _open_dir(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | _O_CLOEXEC)
                try:
                    durable_fs.mkdir_durable_at(parent_fd, path.name, exist_ok=True)
                finally:
                    os.close(parent_fd)
            except FileExistsError:
                pass
            _fsync_directory(path.parent)
        return
    durable_fs.make_dirs_durable(directory, stop_at=floor, mode=0o700,
                                 sync_dir_fn=_fsync_directory)


def durable_write_text(path, text, *, private=False):
    """Crash-durable replace: write a RANDOM-named sibling temp file created
    ``O_CREAT|O_EXCL|O_NOFOLLOW`` mode 0600 (never following a planted link),
    fsync it, rename it over the target, then fsync the directory. Success is
    claimed only after the directory entry is durable; any failure removes the
    temp file and leaves the old content. ``private=True`` also requires the
    directory itself to be a private uid-owned directory."""
    path = Path(path)
    if not (_HELD_REVIEW_DIRS and str(path).startswith("/proc/self/fd/")):
        durable_fs.publish_atomic(path, text, mode=0o600, private_dir=private)
        return
    dir_fd = _private_dir_fd(path.parent, require_private=private)
    try:
        durable_fs.publish_atomic_at(dir_fd, path.name, text)
    finally:
        os.close(dir_fd)


def _retract_marker(batch, *, verification):
    """Retract a published candidate marker of ``batch``. RUNTIME-ENFORCED: the ONLY
    input that licenses this is a confirmed ``Mismatch`` from the acceptance verifier,
    reached through ``_mismatch_gate``. Anything else raises before the marker is read
    or touched.

    There is deliberately no byte-match or sync-failure licence (cycle 24 item 1):
    once ``write_marker`` has issued the rename, a directory fsync ERROR does not
    prove the rename undurable, so the publishing path keeps marker and intent and
    holds; only a verified mismatch may retract.

    Cycle 25 item 1: a retraction never discards ANOTHER generation. It acts only when
    the marker on disk is this batch's (a lost rename leaves the prior generation in
    place, which is left untouched), and it RESTORES the prior accepted marker the
    publication preserved (``_preserve_prior_marker``) instead of writing an
    uncommitted one. If the marker or that record cannot be read, nothing is touched
    (the candidate fails every reader's verification; the next recovery retries)."""
    if not isinstance(verification, Mismatch):
        raise ValueError("marker retraction requires a confirmed mismatch")
    try:
        on_disk = _read_exact(MARKER, _MANAGED_SERIALIZED_CAP)
    except _RecordOversize:
        on_disk = b""
    except OSError:
        return
    if on_disk is None:
        return
    try:
        current = json.loads(on_disk.decode("utf-8"))
    except (ValueError, UnicodeError):
        current = None
    if not isinstance(current, dict) or current.get("batch") != batch:
        return
    try:
        record = _read_exact(Path(REVIEWS) / f"batch-{batch}" / "private-evidence"
                             / _PRIOR_MARKER_NAME, _MANAGED_SERIALIZED_CAP * 2)
    except OSError:
        return
    prior = None
    if record is not None:
        try:
            parsed = json.loads(record.decode("utf-8"))
            text = parsed.get("prior") if isinstance(parsed, dict) else None
            prior_doc = json.loads(text) if type(text) is str else None
        except (ValueError, UnicodeError):
            return
        if (isinstance(prior_doc, dict) and prior_doc.get("status") == "advisory-ok"
                and prior_doc.get("batch") != batch):
            prior = text
    if prior is not None:
        try:
            durable_write_text(MARKER, prior)
        except (OSError, UnicodeError):
            pass                 # the candidate stays; it fails verification
        return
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
            durable_fs.replace_best_effort_at(dir_fd, MARKER.name, payload.encode("utf-8"))
        finally:
            os.close(dir_fd)
        return
    except OSError:
        pass
    try:
        durable_fs.unlink_durable(MARKER)
    except OSError:
        pass


def _mismatch_gate(verification, action, *, batch, **kwargs):
    """A non-acceptance action is impossible without a confirmed mismatch."""
    if not isinstance(verification, Mismatch):
        raise ValueError("confirmed mismatch required")
    if action == "retract":
        return _retract_marker(batch, verification=verification)
    if action == "settle":
        _record_recovery_decision(kwargs["root"], batch, kwargs["intent_sha256"],
                                  kwargs["binding"], kwargs["outcome"] + "_unaccepted_kept",
                                  state=kwargs["state"])
        _emit({"review": "recovered", "outcome": "released_unaccepted",
               "batch": batch, "operation_id": kwargs["operation_id"]})
        return _RecoveryHold("hold:managed-reconciliation",
                             "a completed managed result was never accepted; reconcile it", batch)
    raise ValueError("unknown mismatch action")


class _MarkerWriteFailed(OSError):
    """``write_marker`` failed. ``renamed`` is True once the rename over the marker
    was ISSUED (whether or not the directory fsync then completed, failed or was never
    reached): from that point the published marker may be durable, and may be the only
    durable acceptance, so no caller may undo it. ``renamed`` False means the previous
    marker was never replaced (the temp is removed)."""

    def __init__(self, renamed):
        super().__init__(errno.EIO, "marker write failed")
        self.renamed = bool(renamed)


def _replace_marker(data: bytes) -> None:
    """Temp file (exclusive, 0600, fsynced) -> rename over the marker -> directory
    fsync. Raises ``_MarkerWriteFailed`` carrying whether the rename was issued. A
    directory fsync ERROR is reported as ``renamed=True`` like any other post-rename
    failure: an error does not prove the rename was not durable. A non-``Exception``
    (KeyboardInterrupt, SystemExit) propagates unchanged."""
    dir_fd = _private_dir_fd(MARKER.parent, require_private=False)
    renamed = False
    def mark_renamed():
        nonlocal renamed
        renamed = True
    try:
        try:
            durable_fs.publish_atomic_at(dir_fd, MARKER.name, data, on_rename=mark_renamed)
        except Exception:
            raise _MarkerWriteFailed(renamed) from None
    finally:
        os.close(dir_fd)


def write_marker(payload):
    """Atomic marker write; a corrupt previous marker is preserved as
    evidence instead of being silently destroyed.

    The publishing path NEVER rolls back or retracts the marker once the rename has
    been issued, for ANY reason: a directory fsync error, an interrupt
    (KeyboardInterrupt, SystemExit, any BaseException) or any other failure after the
    rename leaves marker and intent in place and the error propagates (the caller
    holds retryably). A directory fsync error does not prove the rename undurable,
    and the marker may be the only durable acceptance; recovery verifies the exact
    marker and retracts it only on a confirmed ``Mismatch``. A failure before the
    rename never touches the previous durable marker. Reading the previous marker
    fails closed: any error other than confirmed absence aborts the write and
    preserves it."""
    try:
        prev = _read_exact(MARKER, _MANAGED_SERIALIZED_CAP)
    except _RecordOversize:
        prev = b""                     # an oversize marker is corrupt evidence: preserved
    if prev is not None:
        try:
            json.loads(prev.decode("utf-8"))
        except (ValueError, UnicodeError):
            try:
                durable_fs.rename_durable(MARKER, MARKER.with_name(
                    f"dispatch.corrupt-{int(time.time())}.json"))
            except OSError:
                pass
    _replace_marker((json.dumps(payload, indent=1) + "\n").encode("utf-8"))


def _marker_durable():
    """fsync the marker file and its directory NOW: a marker another run published
    is believed only once its bytes and its directory entry are confirmed durable."""
    return _marker_durable_at(MARKER)


def _marker_published(payload):
    """True when the marker on disk is EXACTLY the one just written (byte for byte):
    batch and status alone cannot tell a same-batch replacement from its predecessor."""
    try:
        on_disk = _read_exact(MARKER, _MANAGED_SERIALIZED_CAP)
    except OSError:
        return False
    return on_disk == (json.dumps(payload, indent=1) + "\n").encode("utf-8")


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
_MANAGED_SERIALIZED_CAP = _MANAGED_OUTPUT_CAP * 4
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
     "binding_unwritten", "binding_invalid",
     # the authority's own startup codes, kept by the entry and the assembly
     "authority_unenrolled", "authority_uninitialized"}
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
    lease_job_id: str | None = None


def _binding_lease_job_id(binding) -> str:
    """Return the lease authority job_id for a managed binding or terminal receipt."""
    if isinstance(binding, Mapping):
        if "lease_job_id" in binding and binding["lease_job_id"] is not None:
            val = binding["lease_job_id"]
            if type(val) is not str or not val:
                raise ValueError("malformed_lease_job_id")
            return val
        job_id = binding.get("job_id")
        if type(job_id) is not str or not job_id:
            raise ValueError("malformed_job_id")
        return job_id
    lease_job_id = getattr(binding, "lease_job_id", None)
    if lease_job_id is not None:
        if type(lease_job_id) is not str or not lease_job_id:
            raise ValueError("malformed_lease_job_id")
        return lease_job_id
    job_id = getattr(binding, "job_id", None)
    if type(job_id) is not str or not job_id:
        raise ValueError("malformed_job_id")
    return job_id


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
        code = (self.hold_code if type(self.hold_code) is str and self.hold_code in _TYPED_RUNNER_HOLDS
                else "composer_review:managed_hold")
        reason = (self.reason if type(self.reason) is str and self.reason in _FIXED_HOLD_REASONS
                  else "composer_review:detail_redacted")
        raise ManagedHold(code, reason=reason)


_JOURNAL_ZERO = "0" * 64
# Written by the managed runner into its operation directory before the lease release;
# its canonical digest is the lease terminal reference.
_TERMINAL_EVIDENCE = "terminal-evidence.json"


# --- Absence versus error ---------------------------------------------------------
# A lookup proves ABSENCE only when the exact path answers ENOENT or ENOTDIR. Any other
# OSError (EIO, EACCES, ELOOP, ESTALE, EMFILE, ...) is an ERROR: it is never read as
# "not there", every record is preserved and the caller holds. ``os.path.exists``,
# ``lexists``, ``isdir``, ``isfile`` and pathlib's ``exists``/``is_dir``/``is_file``
# swallow EVERY OSError (Python 3.14), so the closed module set never uses them for a
# decision; ``test_absence_vs_error`` enforces that structurally.
_ABSENT_ERRNOS = frozenset({errno.ENOENT, errno.ENOTDIR})


class _RecordOversize(OSError):
    """A record larger than its cap: an error, never absence."""


def _lookup(path, *, follow=False):
    """``lstat`` (or ``stat`` when ``follow``) of the EXACT path: the stat result, or
    None ONLY for ENOENT/ENOTDIR. Every other OSError propagates."""
    try:
        return os.stat(path) if follow else os.lstat(path)
    except OSError as exc:
        if exc.errno in _ABSENT_ERRNOS:
            return None
        raise


def _present(path) -> bool:
    """True/False for present/absent; raises on any lookup ERROR (never False)."""
    return _lookup(path) is not None


def _is_dir_strict(path, *, follow=True) -> bool:
    """True for a directory, False for confirmed absence or another file type; raises
    on any lookup error."""
    info = _lookup(path, follow=follow)
    return info is not None and stat.S_ISDIR(info.st_mode)


def _read_exact(path, cap, *, durable=False):
    """Bytes of the regular file at the exact path (no symlink), at most ``cap``.

    Returns None ONLY when the path is absent (ENOENT/ENOTDIR). Any other open or read
    error raises OSError, a non-regular file raises OSError, and a file over ``cap``
    raises ``_RecordOversize``. ``durable=True`` fsyncs the SAME descriptor the bytes
    are read from and then the parent directory, so what is returned is durable: a
    record another process wrote but never synced is made durable before it is
    believed (one open, so the synced bytes are the bytes returned)."""
    try:
        fd = os.open(str(path), os.O_RDONLY | os.O_NOFOLLOW | _O_CLOEXEC)
    except OSError as exc:
        if exc.errno in _ABSENT_ERRNOS:
            return None
        raise
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError(errno.EINVAL, "not a regular file")
        if durable:
            os.fsync(fd)
        chunks, total = [], 0
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            total += len(chunk)
            if total > cap:
                raise _RecordOversize(errno.EFBIG, "record over cap")
            chunks.append(chunk)
    finally:
        os.close(fd)
    if durable:
        _sync_dir_path(Path(path).parent)
    return b"".join(chunks)


class _EvidenceUnreadable(OSError):
    """A verifier could not READ (or fsync) evidence: never content, never absence
    (cycle 16, gate-6 item 2). The barrier answers ``evidence_unreadable``, which
    every caller treats as retryable (``ACCEPTANCE_UNVERIFIABLE`` family)."""


def _read_verified_result(path, cap, *, durable=False) -> VerificationResult:
    """For VERIFIERS: ``Verified(bytes)``, ``Mismatch`` on confirmed absence or
    oversize, or ``Retryable`` on any read or fsync error."""
    try:
        raw = _read_exact(path, cap, durable=durable)
    except _RecordOversize:
        return Mismatch("oversize")
    except OSError:
        return Retryable("evidence_unreadable")
    if raw is None:
        return Mismatch("absent")
    return Verified(raw)


def _read_verified(path, cap, *, durable=False):
    """For VERIFIERS: the bytes, or None for CONFIRMED absence or CONFIRMED oversize
    (both content facts); any other read or fsync error raises ``_EvidenceUnreadable``."""
    res = _read_verified_result(path, cap, durable=durable)
    if isinstance(res, Retryable):
        raise _EvidenceUnreadable(errno.EIO, "evidence unreadable") from None
    if isinstance(res, Mismatch):
        return None
    return res.info


def _read_capped(path, cap, *, durable=False):
    """Bytes of a regular file no larger than `cap`, or None on absence AND on any
    error. Only for VERIFIERS, where None refuses (holds); never for an absence
    decision (use ``_read_exact``)."""
    try:
        return _read_exact(path, cap, durable=durable)
    except OSError:
        return None


def _journal_canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=True, allow_nan=False).encode()


_JOURNAL_CAP = 64 * 1024 * 1024


def _journal_load_result(path, *, durable=False, repair_torn=False) -> VerificationResult:
    """``Verified(rows)`` on valid journal, ``Mismatch('absent' | 'malformed')`` on
    confirmed absence or broken history, ``Retryable('journal_unreadable')`` on OSError."""
    try:
        status, rows = _journal_load(path, durable=durable)
        if repair_torn and status == "malformed" and _journal_tail_unterminated(path):
            # cycle 23 item 3: for the ACCEPTANCE barrier a torn tail is a crashed
            # WRITER, not content: it is repaired under the operation lock BEFORE the
            # journal is judged; only a journal still malformed after that is a
            # content mismatch. (Recovery derivation keeps JOURNAL_MALFORMED: the
            # dispatcher repairs it under its own fence while settling.)
            _repair_dispatch_journal_tail(path)
            status, rows = _journal_load(path, durable=durable)
    except OSError:
        return Retryable("journal_unreadable")
    if status != "ok":
        return Mismatch(status)
    return Verified(rows)


def _journal_tail_unterminated(path) -> bool:
    """True when the journal's last byte is not a newline (raises on lookup error)."""
    raw = _read_exact(path, _JOURNAL_CAP)
    return bool(raw) and not raw.endswith(b"\n")


def _journal_load(path, *, durable=False):
    """``(status, rows)`` of a hash-chained dispatch journal: ``("absent", None)`` only
    for ENOENT/ENOTDIR, ``("malformed", None)`` for any broken history (a torn tail
    included), ``("ok", rows)`` otherwise. Any other lookup or read error RAISES."""
    raw = _read_exact(path, _JOURNAL_CAP, durable=durable)
    if raw is None:
        return "absent", None
    rows = _journal_parse(raw)
    return ("malformed", None) if rows is None else ("ok", rows)


def _journal_rows_result(path, *, durable=False) -> VerificationResult:
    """Typed journal reader for the evidence BARRIER: ``Verified(rows)``, ``Mismatch``
    on absent/malformed (after a torn tail is repaired), ``Retryable`` on unreadable
    or on a torn tail whose operation is busy."""
    return _journal_load_result(path, durable=durable, repair_torn=True)


def _journal_rows(path, *, durable=False):
    """Rows of a hash-chained dispatch journal, or None on any malformed, absent or
    unreadable history. Only for verifiers (None refuses)."""
    res = _journal_rows_result(path, durable=durable)
    return res.info if isinstance(res, Verified) else None


def _journal_parse(raw):
    rows, previous = [], _JOURNAL_ZERO
    try:
        lines = raw.split(b"\n") if isinstance(raw, bytes) else raw.split("\n")
        if lines and not lines[-1]:
            lines.pop()                       # the terminating newline, not a record
        for index, line in enumerate(lines):
            record = json.loads(line)
            if (record["seq"] != index or record["prev"] != previous
                    or record["record_hash"] != hashlib.sha256(_journal_canonical(record["row"])).hexdigest()):
                return None
            rows.append(record["row"])
            previous = record["record_hash"]
    except (ValueError, KeyError, TypeError):
        return None
    return rows


_DEFAULT_EVIDENCE_REQUIRE = frozenset({
    "exit",
    "captures",
    "outcome",
    "native_attested",
    "terminal_digest",
    "terminal_file",
})


def _verify_attempt_evidence_core(state_root, binding, *,
                                  require: Iterable[str] = _DEFAULT_EVIDENCE_REQUIRE) -> VerificationResult:
    """THE evidence barrier returning ``VerificationResult`` (``Verified(info)``,
    ``Mismatch(reason)``, or ``Retryable(reason)``)."""
    try:
        return _verify_attempt_evidence_detail_inner(state_root, binding, require=require)
    except Exception as exc:  # noqa: BLE001 - THE classifier decides, never a local catch
        return _acceptance_evidence_error(exc, "evidence_unreadable")


def _verify_attempt_evidence(state_root, binding, *,
                             require: Iterable[str] = _DEFAULT_EVIDENCE_REQUIRE) -> VerificationResult:
    """Typed evidence barrier; honours test mocks on ``_verify_attempt_evidence_detail``."""
    if _verify_attempt_evidence_detail is not _ORIG_VERIFY_ATTEMPT_EVIDENCE_DETAIL:
        try:
            ok, reason, info = _verify_attempt_evidence_detail(state_root, binding, require=require)
        except Exception as exc:  # noqa: BLE001
            res = _acceptance_evidence_error(exc, "evidence_unreadable")
            return res if isinstance(res, Retryable) else Retryable("evidence_unreadable")
        if ok:
            return Verified(info)
        reason = reason or "evidence_unverified"
        if reason in _VERIFICATION_ERROR_REASONS:
            return Retryable(reason)
        return Mismatch(reason)
    return _verify_attempt_evidence_core(state_root, binding, require=require)


def _verify_attempt_evidence_detail(state_root, binding, *,
                                    require: Iterable[str] = _DEFAULT_EVIDENCE_REQUIRE):
    """Boundary adapter returning ``(ok, reason, info)``."""
    res = _verify_attempt_evidence_core(state_root, binding, require=require)
    if isinstance(res, Verified):
        return True, "", res.info
    return False, res.reason, None


_ORIG_VERIFY_ATTEMPT_EVIDENCE_DETAIL = _verify_attempt_evidence_detail


def _verify_attempt_evidence_detail_inner(
    state_root: Path | str | None,
    binding: Mapping[str, Any] | None,
    *,
    require: Iterable[str] = _DEFAULT_EVIDENCE_REQUIRE,
) -> VerificationResult:
    """Re-read and verify all durable evidence for a managed attempt from disk/stores.

    Returns ``VerificationResult`` (``Verified(info)``, ``Mismatch(reason)``, or
    ``Retryable(reason)``). Never trusts a digest recomputed from the visible terminal
    file without matching the journalled ``terminal_digest``.
    """
    from . import review_jobs as jobs

    if not isinstance(binding, Mapping):
        return Mismatch("invalid_binding")
    req_set = frozenset(require)
    if "accepted_attempt" in req_set:
        return _verify_accepted_attempt(state_root, binding, req_set)
    info: dict[str, Any] = {}

    journal_reqs = {
        "exit", "captures", "outcome", "native_attested",
        "terminal_digest", "terminal_file", "lease_unreleased", "lease_released",
    }
    if req_set & journal_reqs:
        operation_id = binding.get("operation_id")
        job_id = binding.get("job_id")
        attempt_id = binding.get("attempt_id")
        request_digest = binding.get("intent_sha256") or binding.get("request_digest")
        lease_binding_id = binding.get("lease_binding_id") or binding.get("binding_id")
        if (type(operation_id) is not str or not operation_id
                or any(sep in operation_id for sep in ("/", "\\", "\0"))
                or operation_id in (".", "..")):
            return Mismatch("invalid_operation_id")
        if type(job_id) is not str or not job_id or type(attempt_id) is not str or not attempt_id:
            return Mismatch("invalid_job_or_attempt_id")
        if not _is_sha256_hex(request_digest):
            return Mismatch("invalid_request_digest")

        ops_root_raw = binding.get("ops_root")
        if ops_root_raw is not None:
            ops_root = Path(ops_root_raw)
        else:
            disp_raw = binding.get("dispatch_root") or state_root
            if disp_raw is None:
                return Mismatch("missing_dispatch_root")
            ops_root = Path(disp_raw) / "ops"
        op_dir = ops_root / operation_id
        # Every record this barrier believes is read through ONE descriptor that is
        # fsynced (file and directory) before it is parsed: visible-but-unsynced state
        # left by a crashed writer is made durable first, or refused.
        j_res = _journal_rows_result(op_dir / "journal.jsonl", durable=True)
        if isinstance(j_res, Retryable):
            return Retryable("missing_or_unreadable_journal")
        if isinstance(j_res, Mismatch):
            return Mismatch("missing_or_unreadable_journal")
        rows = j_res.info

        def _last(ev: str):
            for row in reversed(rows):
                if isinstance(row, dict) and row.get("event") == ev:
                    return row
            return None

        started = _last("child_started")
        exited = _last("child_exited")
        outcome = _last("outcome")
        native_attested = _last("native_attested")
        if not all(isinstance(r, dict) for r in (started, exited, outcome, native_attested)):
            return Mismatch("missing_journal_records")

        returncode = binding.get("returncode", 0)
        if type(returncode) is not int or returncode != 0:
            return Mismatch("invalid_returncode")

        if "outcome" in req_set:
            outcome_body = outcome.get("outcome") if isinstance(outcome.get("outcome"), dict) else outcome
            if outcome_body.get("result_status") != "ok" or outcome_body.get("exit") != returncode:
                return Mismatch("non_ok_outcome")
            expected_jdigest = binding.get("journal_digest")
            if expected_jdigest is not None:
                if hashlib.sha256(_journal_canonical(outcome)).hexdigest() != expected_jdigest:
                    return Mismatch("journal_digest_mismatch")

        if "native_attested" in req_set or "terminal_digest" in req_set:
            if (not native_session_valid(native_attested.get("session"))
                    or type(native_attested.get("account_id")) is not str
                    or not native_attested.get("account_id")
                    or type(native_attested.get("host_id")) is not str
                    or not native_attested.get("host_id")
                    or not _is_sha256_hex(native_attested.get("attestation_sha256"))):
                return Mismatch("invalid_native_attested")
            for k in ("session", "account_id", "host_id", "attestation_sha256"):
                expected_val = binding.get(k)
                if expected_val is not None and native_attested.get(k) != expected_val:
                    return Mismatch(f"native_{k}_mismatch")
            native_obj = binding.get("native")
            if native_obj is not None:
                if (type(native_obj) is not ManagedNativeReceipt
                        or type(native_obj.attestation) is not br.Attestation
                        or not native_session_valid(native_obj.session)
                        or native_attested.get("session") != native_obj.session
                        or native_attested.get("account_id") != native_obj.account_id
                        or native_attested.get("host_id") != native_obj.host_id
                        or native_attested.get("attestation_sha256") != hashlib.sha256(json.dumps(
                            asdict(native_obj.attestation), sort_keys=True,
                            separators=(",", ":")).encode()).hexdigest()):
                    return Mismatch("native_receipt_mismatch")

        journalled_term_digest = native_attested.get("terminal_digest")
        if "terminal_digest" in req_set:
            if not _is_sha256_hex(journalled_term_digest):
                return Mismatch("missing_journalled_terminal_digest")
            expected_tdigest = binding.get("terminal_digest")
            if expected_tdigest is not None and journalled_term_digest != expected_tdigest:
                return Mismatch("terminal_digest_mismatch")
            info["terminal_digest"] = journalled_term_digest

        verified_info = None
        if "exit" in req_set or "captures" in req_set:
            store_root_raw = binding.get("store_root") or native_attested.get("store_root")
            if not isinstance(store_root_raw, (str, os.PathLike)) or not str(store_root_raw):
                return Mismatch("missing_store_root")
            journalled_store = native_attested.get("store_root")
            if (journalled_store is not None and binding.get("store_root") is not None
                    and str(journalled_store) != str(binding.get("store_root"))):
                # the job store is bound to THIS attempt by its own journal row
                return Mismatch("store_root_mismatch")
            store_path = Path(store_root_raw)
            try:
                store_is_dir = _is_dir_strict(store_path)
            except OSError:
                return Retryable("job_store_lookup_error")
            if not store_is_dir:
                return Mismatch("missing_job_store")
            job_store = jobs.Store(store_path)
            v_res = _verify_job_exit_and_captures_typed(
                job_store,
                operation_id=operation_id,
                job_id=job_id,
                attempt_id=attempt_id,
                request_digest=request_digest,
                snapshot_sha256=binding.get("snapshot_sha256"),
                expected_revision=binding.get("expected_revision"),
                expected_exit=returncode,
                outcome_status="ok",
                outcome_journal_digest=binding.get("journal_digest"),
                journal_dir=op_dir,
                evidence_dir=binding.get("evidence_dir"),
                max_output_bytes=_MANAGED_SERIALIZED_CAP,
                require_capture_seals=("captures" in req_set),
            )
            if isinstance(v_res, Retryable):
                return Retryable(v_res.reason or "job_exit_or_captures_unverified")
            if isinstance(v_res, Mismatch):
                return Mismatch(v_res.reason or "job_exit_or_captures_unverified")
            verified_info = v_res.info
            if verified_info is None:
                return Mismatch("job_exit_or_captures_unverified")
            stdout_bytes = binding.get("stdout")
            if stdout_bytes is not None:
                if type(stdout_bytes) is not bytes or not verified_info["raw_stdout"].endswith(stdout_bytes):
                    return Mismatch("stdout_mismatch")
            for k in ("child_exit_sha256", "invocation_sha256", "start_receipt_sha256"):
                expected_v = binding.get(k)
                if expected_v is not None and verified_info.get(k) != expected_v:
                    return Mismatch(f"{k}_mismatch")
            info["verified_info"] = verified_info

        payload = None
        if "terminal_file" in req_set:
            t_res = _read_verified_result(op_dir / _TERMINAL_EVIDENCE, 1 << 20, durable=True)
            if isinstance(t_res, Retryable):
                return t_res
            if isinstance(t_res, Mismatch):
                return Mismatch("missing_terminal_evidence")
            raw_term = t_res.info
            try:
                payload = json.loads(raw_term)
            except (ValueError, UnicodeError):
                return Mismatch("corrupt_terminal_evidence")
            if not isinstance(payload, dict):
                return Mismatch("corrupt_terminal_evidence")
            try:
                file_digest = hashlib.sha256(json.dumps(
                    payload, sort_keys=True, separators=(",", ":"),
                    allow_nan=False).encode("utf-8")).hexdigest()
            except (TypeError, ValueError):
                return Mismatch("corrupt_terminal_evidence")
            if _is_sha256_hex(journalled_term_digest) and file_digest != journalled_term_digest:
                return Mismatch("terminal_file_digest_mismatch")
            if (payload.get("request_sha256") != request_digest
                    or payload.get("exit_code") != returncode
                    or payload.get("operation_id") != operation_id
                    or payload.get("attempt_id") != attempt_id
                    or payload.get("job_id") != job_id
                    or payload.get("session") != native_attested.get("session")
                    or payload.get("account_id") != native_attested.get("account_id")
                    or payload.get("host_id") != native_attested.get("host_id")
                    or payload.get("attestation_sha256") != native_attested.get("attestation_sha256")):
                return Mismatch("terminal_payload_mismatch")
            if lease_binding_id is not None and payload.get("binding_id") != lease_binding_id:
                return Mismatch("terminal_binding_id_mismatch")
            if verified_info is not None:
                stdout_sha = hashlib.sha256(verified_info["raw_stdout"]).hexdigest()
                if (payload.get("stdout_sha256") != stdout_sha
                        or payload.get("start_receipt_sha256") != verified_info["start_receipt_sha256"]
                        or payload.get("invocation_sha256") != verified_info["invocation_sha256"]
                        or payload.get("child_exit_sha256") != verified_info["child_exit_sha256"]
                        or payload.get("journal_digest") != verified_info["journal_digest"]):
                    return Mismatch("terminal_journal_join_mismatch")
            stdout_bytes = binding.get("stdout")
            if stdout_bytes is not None:
                if payload.get("native_stdout_sha256") != hashlib.sha256(stdout_bytes).hexdigest():
                    return Mismatch("terminal_native_stdout_mismatch")
            info["payload"] = payload
            info["native_attested"] = native_attested

        if "lease_unreleased" in req_set or "lease_released" in req_set:
            try:
                expected_lease_job_id = _binding_lease_job_id(binding)
            except ValueError:
                return Mismatch("malformed_persisted_id")
            lease_store = binding.get("lease_store")
            if lease_store is None:
                return Retryable("missing_lease_store")
            try:
                row = lease_store.get_lease(attempt_id)
            except Exception as exc:  # noqa: BLE001 - an authority read is never content
                res = _acceptance_evidence_error(exc, "lease_read_failed")
                return res if isinstance(res, Retryable) else Retryable("lease_read_failed")
            expected_bid = lease_binding_id or (payload.get("binding_id") if isinstance(payload, dict) else None)
            if (row is None or row.attempt_id != attempt_id or row.job_id != expected_lease_job_id
                    or (expected_bid is not None and getattr(row, "binding_id", None) != expected_bid)
                    or getattr(row, "host_id", None) != native_attested.get("host_id")):
                return Mismatch("lease_row_mismatch")
            l_state = getattr(getattr(row, "state", None), "value", None)
            if "lease_released" in req_set:
                if l_state != "released" or row.terminal_ref != journalled_term_digest:
                    return Mismatch("lease_not_released")
            if "lease_unreleased" in req_set:
                if l_state == "released" or getattr(row, "terminal_ref", None):
                    return Mismatch("lease_already_released")

    marker_reqs = {"marker", "acceptance", "artifact", "artifacts"}
    if req_set & marker_reqs:
        if state_root is None:
            return Mismatch("missing_state_root")
        # every lookup below RAISES on error: the barrier's classifier makes it
        # Retryable (a resolution error is never "outside the state")
        root = Path(state_root).resolve()
        marker_path = Path(binding.get("marker_path") or (root / "dispatch.json"))
        if binding.get("check_marker_in_state", True):
            resolved_marker = marker_path.resolve()
            if not resolved_marker.is_relative_to(root):
                return Mismatch("marker_outside_state")
        if not _marker_durable_at(marker_path):
            return Retryable("marker_not_durable")
        # The bytes parsed are the bytes fsynced (one descriptor, then the directory).
        m_res = _read_verified_result(marker_path, _MANAGED_SERIALIZED_CAP, durable=True)
        if isinstance(m_res, Retryable):
            return Retryable("marker_unreadable")
        if isinstance(m_res, Mismatch):
            return Mismatch("marker_absent" if m_res.reason == "absent" else "marker_corrupt")
        raw_marker = m_res.info
        try:
            m = json.loads(raw_marker.decode("utf-8"))
        except (ValueError, UnicodeError):
            return Mismatch("marker_corrupt")
        if binding.get("expected_marker") is not None and m != binding["expected_marker"]:
            return Mismatch("marker_changed")
        if (not isinstance(m, dict)
                or m.get("protocol") != REVIEW_PROTOCOL
                or m.get("status") != "advisory-ok"):
            return Mismatch("marker_not_advisory_ok")
        if binding.get("batch") is not None and m.get("batch") != binding["batch"]:
            return Mismatch("marker_batch_mismatch")
        if binding.get("outbox_sha256") is not None and m.get("outbox_sha256") != binding["outbox_sha256"]:
            return Mismatch("marker_outbox_mismatch")
        info["marker"] = m

        if "acceptance" in req_set:
            acceptance = m.get("acceptance")
            if (not isinstance(acceptance, dict)
                    or set(acceptance) != _ACCEPTANCE_KEYS
                    or not all(type(v) is str and bool(v) for v in acceptance.values())):
                return Mismatch("marker_missing_acceptance")
            if binding.get("lease_binding_id") and acceptance["lease_binding_id"] != binding["lease_binding_id"]:
                return Mismatch("acceptance_binding_mismatch")
            if binding.get("attempt_id") and acceptance["attempt_id"] != binding["attempt_id"]:
                return Mismatch("acceptance_attempt_mismatch")
            req_d = binding.get("intent_sha256") or binding.get("request_digest")
            if req_d and acceptance["request_sha256"] != req_d:
                return Mismatch("acceptance_request_mismatch")
            for key in ("operation_id", "job_id", "terminal_digest"):
                if binding.get(key) and acceptance[key] != binding[key]:
                    return Mismatch(f"acceptance_{key}_mismatch")
            # One attempt, named the same way everywhere the marker names it: the
            # acceptance, the marker's attempt id, its artifacts, its batch directory
            # and the outbox it covers. A marker that accepts one attempt can never
            # point the reader at another attempt's artifacts.
            artifacts_named = m.get("artifacts")
            review_dir = m.get("review_dir")
            if (m.get("attempt_id") != acceptance["attempt_id"]
                    or not isinstance(artifacts_named, dict)
                    or artifacts_named.get("attempt_id") != acceptance["attempt_id"]):
                return Mismatch("acceptance_artifact_attempt_mismatch")
            if (acceptance["batch_dir"] != review_dir or type(m.get("batch")) is not str
                    or Path(review_dir).name != "batch-" + m["batch"]):
                return Mismatch("acceptance_batch_dir_mismatch")
            if acceptance["outbox_sha256"] != m.get("outbox_sha256"):
                return Mismatch("acceptance_outbox_mismatch")

        if "artifact" in req_set or "artifacts" in req_set:
            artifacts = m.get("artifacts")
            if not isinstance(artifacts, dict):
                return Mismatch("marker_missing_artifacts")
            art_attempt_id = artifacts.get("attempt_id")
            if type(art_attempt_id) is not str or _ATTEMPT_ID_RE.fullmatch(art_attempt_id) is None:
                return Mismatch("marker_invalid_attempt_id")
            review_dir = m.get("review_dir")
            if type(review_dir) is not str or not review_dir:
                return Mismatch("marker_missing_review_dir")
            directory = Path(review_dir)
            if not directory.is_absolute():
                directory = root / directory
            resolved_dir = directory.resolve()      # an error RAISES: classified Retryable
            if not resolved_dir.is_relative_to(root):
                return Mismatch("marker_review_dir_outside_state")
            if "artifact" in req_set:
                fname = binding.get("artifact_filename")
                if fname not in _ARTIFACT_KEY_BY_NAME:
                    return Mismatch("unknown_artifact_name")
                expected_sha = artifacts.get(_ARTIFACT_KEY_BY_NAME[fname])
                if not _is_sha256_hex(expected_sha):
                    return Mismatch("marker_missing_artifact_digest")
                apath = (directory / "private-evidence" / "attempts" / art_attempt_id / fname).resolve()
                if not apath.is_relative_to(root):
                    return Mismatch("marker_review_dir_outside_state")
                a_res = _read_verified_result(apath, _MANAGED_SERIALIZED_CAP, durable=True)
                if isinstance(a_res, Retryable):
                    return a_res
                if isinstance(a_res, Mismatch):
                    return Mismatch("artifact_missing_or_oversize")
                raw_art = a_res.info
                if hashlib.sha256(raw_art).hexdigest() != expected_sha:
                    return Mismatch("artifact_digest_mismatch")
                info["artifact_bytes"] = raw_art
            if "artifacts" in req_set:
                if (not _is_sha256_hex(artifacts.get("verdict_md_sha256"))
                        or not _is_sha256_hex(artifacts.get("verdict_json_sha256"))):
                    return Mismatch("marker_missing_artifact_digest")
                for fname, key in _ARTIFACT_KEY_BY_NAME.items():
                    expected_sha = artifacts.get(key)
                    if expected_sha is None and fname == "native-session.json":
                        continue
                    if not _is_sha256_hex(expected_sha):
                        return Mismatch("marker_missing_artifact_digest")
                    apath = (directory / "private-evidence" / "attempts" / art_attempt_id / fname).resolve()
                    if not apath.is_relative_to(root):
                        return Mismatch("marker_review_dir_outside_state")
                    a_res = _read_verified_result(apath, _MANAGED_SERIALIZED_CAP, durable=True)
                    if isinstance(a_res, Retryable):
                        return a_res
                    if isinstance(a_res, Mismatch):
                        return Mismatch("artifact_missing_or_oversize")
                    raw_art = a_res.info
                    if hashlib.sha256(raw_art).hexdigest() != expected_sha:
                        return Mismatch("artifact_digest_mismatch")

    return Verified(info)


# The full evidence an ACCEPTED attempt must still carry whenever an acceptance is
# believed (replay, the artifact reader, recovery clearing): the job-store exit
# receipt, both capture seals, the ok outcome, the native attestation, the journalled
# terminal digest and its file, and the RELEASED row of the pinned lease authority.
_ACCEPTED_TERMINAL_REQUIRE = frozenset({
    "exit", "captures", "outcome", "native_attested", "terminal_digest",
    "terminal_file", "lease_released",
})


@dataclass(frozen=True)
class _BindingProof:
    """What the shared acceptance check verified about the PERSISTED binding of a
    batch: the digest of the exact bytes compared field by field with the accepted
    attempt, or None when the binding was confirmed absent. Only
    ``_verify_persisted_binding`` makes one; ``_clear_verified`` refuses without it
    and re-reads the binding, so a binding that changed is never removed."""
    batch: str
    sha256: str | None


_BINDING_IDENTITY_KEYS = ("intent_sha256", "operation_id", "job_id", "lease_job_id",
                          "attempt_id", "lease_binding_id")


def _accepted_identity(acceptance, lease_job_id) -> dict:
    """The terminal attempt an acceptance names, in binding terms. ``lease_job_id``
    is the one the full verifier bound to the RELEASED lease row (the marker's, else
    the caller's, else the job id)."""
    return {"intent_sha256": acceptance.get("request_sha256"),
            "operation_id": acceptance.get("operation_id"),
            "job_id": acceptance.get("job_id"),
            "lease_job_id": lease_job_id,
            "attempt_id": acceptance.get("attempt_id"),
            "lease_binding_id": acceptance.get("lease_binding_id")}


def _binding_identity_disagrees(binding, expected: dict) -> bool:
    """True unless EVERY identity field of the persisted binding equals ``expected``
    (the lease job id through ``_binding_lease_job_id``, so an explicit one that
    differs from the job id is compared, never defaulted away)."""
    try:
        lease_job_id = _binding_lease_job_id(binding)
    except ValueError:
        return True
    for key in _BINDING_IDENTITY_KEYS:
        want = expected.get(key)
        if type(want) is not str or not want:
            return True
        have = lease_job_id if key == "lease_job_id" else binding.get(key)
        if have != want:
            return True
    return False


def _verify_persisted_binding(root, batch, expected: dict) -> VerificationResult:
    """THE comparison of a batch's persisted binding with the terminal attempt being
    accepted (cycle 25 item 3), shared by the pre-publication acceptance record and
    the full acceptance check. ``Verified(_BindingProof)`` when the binding is
    confirmed absent or agrees on every identity field; ``Mismatch`` when it is
    present and disagrees (or is malformed); ``Retryable`` when it cannot be read."""
    try:
        path = _batch_file(root, "binding", batch)
    except OSError:
        return Mismatch("binding_batch_invalid")
    try:
        raw = _read_exact(path, 65536)
    except _RecordOversize:
        return Mismatch("binding_malformed")
    except OSError:
        return Retryable("binding_unreadable")
    if raw is None:
        return Verified(_BindingProof(batch, None))
    try:
        binding = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeError):
        return Mismatch("binding_malformed")
    if (not isinstance(binding, dict) or binding.get("schema") != 1
            or binding.get("batch") != batch):
        return Mismatch("binding_malformed")
    if _binding_identity_disagrees(binding, expected):
        return Mismatch("binding_disagrees_with_attempt")
    return Verified(_BindingProof(batch, hashlib.sha256(raw).hexdigest()))


class _AcceptedFormat(str):
    """An acceptance format name (``current``/``legacy-v1``) that also carries the
    ``_BindingProof`` of the check that produced it."""

    def __new__(cls, value, binding_proof):
        self = super().__new__(cls, value)
        self.binding_proof = binding_proof
        return self


def _binding_proof_of(verification):
    info = getattr(verification, "info", None)
    proof = (info.get("binding_proof") if isinstance(info, dict)
             else getattr(info, "binding_proof", None))
    return proof if isinstance(proof, _BindingProof) else None


def _verify_accepted_attempt(state_root, binding, req_set) -> VerificationResult:
    """``require=("accepted_attempt", ...)``: believe an acceptance marker only after
    THE FULL verifier, against the controller's pinned authority, re-derives the
    terminal attempt the acceptance names.

    Phase 1 reads the durable marker and its acceptance (every identifier present
    and agreeing with the marker, its artifacts, and any identifier the caller
    already holds). Phase 2 binds the journal, job store, captures, terminal file
    and RELEASED lease row to the acceptance's operation, attempt, job, request,
    lease binding and terminal reference, re-reading the marker, which must be the
    very marker phase 1 read. ``binding["receipt_authority"]`` must be the pinned
    ``ManagedReceiptAuthority``; nothing else supplies the ops root or lease store."""
    authority = binding.get("receipt_authority")
    if not isinstance(authority, ManagedReceiptAuthority):
        return Mismatch("authority_unpinned")
    # The barrier reads NO artifact here: each one is read exactly once, below, and
    # the buffer checked is the buffer returned (cycle 5d).
    marker_side = (req_set - {"accepted_attempt"} - _ACCEPTED_TERMINAL_REQUIRE
                   - {"lease_unreleased", "artifact", "artifacts"}) | {"marker", "acceptance"}
    m_res = _verify_attempt_evidence(state_root, binding, require=marker_side)
    if not isinstance(m_res, Verified):
        return m_res
    info = m_res.info
    if not isinstance(info, dict):
        return Mismatch("acceptance_unverified")
    marker = info["marker"]
    acceptance = marker["acceptance"]
    full = dict(binding)
    for key in ("receipt_authority", "ops_root", "dispatch_root", "store_root",
                "evidence_dir", "journal_digest", "returncode", "stdout", "native"):
        full.pop(key, None)
    full.update({
        "operation_id": acceptance["operation_id"],
        "job_id": acceptance["job_id"],
        **({"lease_job_id": marker["lease_job_id"]}
           if "lease_job_id" in marker and marker["lease_job_id"] is not None else {}),
        "attempt_id": acceptance["attempt_id"],
        "intent_sha256": acceptance["request_sha256"],
        "lease_binding_id": acceptance["lease_binding_id"],
        "terminal_digest": acceptance["terminal_digest"],
        "snapshot_sha256": marker.get("snapshot_sha256"),
        "ops_root": str(authority.ops_root),
        "dispatch_root": str(authority.dispatch_root),
        "lease_store": authority.lease_store,
        "expected_marker": marker,
    })
    full.pop("request_digest", None)
    full.pop("binding_id", None)
    f_res = _verify_attempt_evidence(
        state_root, full, require=marker_side | _ACCEPTED_TERMINAL_REQUIRE)
    if not isinstance(f_res, Verified):
        return f_res
    info = f_res.info
    if not isinstance(info, dict):
        return Mismatch("acceptance_unverified")
    verified = "terminal_file" in _ACCEPTED_TERMINAL_REQUIRE
    if verified:
        # The batch directory and outbox digest are RE-DERIVED from the request the
        # terminal verifier bound, never taken from the marker: the verified terminal
        # record carries that request's digest and its input digests, so the request
        # digest is recomputed from (batch, outbox, batch dir) and must equal it.
        cov_res = _request_covers_result(state_root, marker, acceptance, info.get("payload"))
        if not isinstance(cov_res, Verified):
            return cov_res
    # Every artifact is read ONCE; that buffer is checked against the marker AND (in
    # production) the VERIFIED terminal evidence, and that buffer is what is served.
    art_res = _read_attempt_artifacts_result(
        state_root, marker, info.get("payload"), info.get("native_attested"),
        verified=verified,
        legacy_eligible=verified and _legacy_operation(
            authority, acceptance["operation_id"], info.get("native_attested")))
    if not isinstance(art_res, Verified):
        return art_res
    buffers = art_res.info
    info["artifact_buffers"] = buffers
    if verified:
        info["acceptance_format"] = ("current" if "native-session.json" in buffers
                                     else LEGACY_ACCEPTANCE_FORMAT)
    # Cycle 25 item 3: the PERSISTED binding (when one is still on disk) must name
    # exactly the attempt this acceptance verified, lease job id included, BEFORE any
    # caller may clear it. The proof is what ``_clear_verified`` demands.
    root = _evidence_root_of(authority)
    if root is None:
        return Mismatch("authority_unpinned")
    try:
        bound_lease_job_id = _binding_lease_job_id(full)
    except ValueError:
        return Mismatch("malformed_persisted_id")
    b_res = _verify_persisted_binding(root, marker.get("batch"), _accepted_identity(
        acceptance, bound_lease_job_id))
    if not isinstance(b_res, Verified):
        return b_res
    info["binding_proof"] = b_res.info
    if "artifact" in req_set:
        name = binding.get("artifact_filename")
        if name not in buffers:
            return Mismatch("artifact_missing_or_oversize")
        info["artifact_bytes"] = buffers[name]
    return Verified(info)


# Marker artifact formats (cycle 7 item 14). Version 2 (written since cycle 7) always
# names the native session. A marker WITHOUT a version and WITHOUT a native-session
# digest is the explicit legacy format 1 (accepted before native sessions were
# recorded as artifacts): it is accepted only through the full terminal verifier (the
# journal attests the session), only when no native-session artifact exists for the
# attempt (a stripped version-2 marker is refused), and it is reported by name.
ARTIFACTS_VERSION = 2
LEGACY_ACCEPTANCE_FORMAT = "legacy-v1"


def _read_attempt_artifacts_result(state_root, marker, payload, native_attested, *, verified,
                                   legacy_eligible=False) -> VerificationResult:
    """``Verified({name: bytes})``, ``Mismatch(reason)``, or ``Retryable(reason)``.
    Each attempt artifact the marker names is read exactly ONCE; that buffer must
    match the marker's digest and, when ``verified``, what the verified terminal
    evidence implies:

    - ``verdict.md``: sha256 == the record's ``native_stdout_sha256`` (attested output);
    - ``native-session.json``: exactly the journal-attested session, re-serialised;
    - ``verdict.json``: byte-for-byte the canonical re-derivation from the
      digest-verified snapshot, the verified ``verdict.md`` and the verified route.

    The buffers returned are the very buffers checked: no second read by path."""
    artifacts = marker.get("artifacts")
    attempt = artifacts.get("attempt_id") if isinstance(artifacts, dict) else None
    if type(attempt) is not str or _ATTEMPT_ID_RE.fullmatch(attempt) is None:
        return Mismatch("marker_invalid_attempt_id")
    review_dir = marker.get("review_dir")
    if type(review_dir) is not str or not review_dir:
        return Mismatch("marker_missing_review_dir")
    root = Path(state_root).resolve()
    directory = Path(review_dir)
    if not directory.is_absolute():
        directory = root / directory
    if not directory.resolve().is_relative_to(root):  # an error RAISES: classified Retryable
        return Mismatch("marker_review_dir_outside_state")
    names = ["verdict.md", "verdict.json"]
    version = artifacts.get("version")
    legacy = (version is None and artifacts.get("native_session_sha256") is None
              and verified)
    if version is not None and (type(version) is not int or version != ARTIFACTS_VERSION):
        return Mismatch("marker_unknown_artifacts_version")
    if legacy and not legacy_eligible:
        # no positive legacy provenance: a current attempt's marker stripped of its
        # version and session digest (and its session file deleted) is refused
        return Mismatch("legacy_provenance_unverified")
    if legacy:
        session_path = (directory / "private-evidence" / "attempts" / attempt
                        / "native-session.json")
        if _lookup(session_path) is not None:      # an error RAISES: classified Retryable
            # a session artifact exists: this attempt was recorded in format 2
            return Mismatch("legacy_marker_with_session_artifact")
    elif verified or artifacts.get("native_session_sha256") is not None:
        # a managed acceptance ALWAYS names and carries its native session (cycle 6):
        # no digest, a missing or a corrupt file is no acceptance
        names.append("native-session.json")
    buffers = {}
    for name in names:
        expected = artifacts.get(_ARTIFACT_KEY_BY_NAME[name])
        if not _is_sha256_hex(expected):
            return Mismatch("marker_missing_artifact_digest")
        path = (directory / "private-evidence" / "attempts" / attempt / name).resolve()
        if not path.is_relative_to(root):
            return Mismatch("marker_review_dir_outside_state")
        raw_res = _read_verified_result(path, _MANAGED_SERIALIZED_CAP, durable=True)    # the ONE read
        if isinstance(raw_res, Retryable):
            return raw_res
        if isinstance(raw_res, Mismatch):
            return Mismatch("artifact_missing_or_oversize")
        raw = raw_res.info
        if hashlib.sha256(raw).hexdigest() != expected:
            return Mismatch("artifact_digest_mismatch")
        buffers[name] = raw
    if not verified:
        return Verified(buffers)
    if not isinstance(payload, dict) or not isinstance(native_attested, dict):
        return Mismatch("artifact_evidence_unverified")
    md = buffers["verdict.md"]
    if hashlib.sha256(md).hexdigest() != payload.get("native_stdout_sha256"):
        return Mismatch("artifact_not_the_verified_output")
    request_sha = payload.get("request_sha256")
    if not _is_sha256_hex(request_sha):
        return Mismatch("artifact_not_the_verified_route")
    route_res = _read_verified_result(
        directory / "private-evidence" / _route_evidence_name(request_sha),
        _MANAGED_SERIALIZED_CAP, durable=True)
    if isinstance(route_res, Retryable):
        return route_res
    if isinstance(route_res, Mismatch):
        return Mismatch("artifact_not_the_verified_route")
    route_raw = route_res.info
    if hashlib.sha256(route_raw).hexdigest() != payload.get("route_sha256"):
        return Mismatch("artifact_not_the_verified_route")
    if not legacy and buffers.get("native-session.json") != (
            json.dumps({"session": native_attested.get("session")}) + "\n").encode("utf-8"):
        return Mismatch("artifact_not_the_verified_session")
    if legacy and not native_session_valid(native_attested.get("session")):
        return Mismatch("artifact_not_the_verified_session")
    snap_res = _read_verified_result(directory / SNAPSHOT_NAME, _MANAGED_SERIALIZED_CAP, durable=True)
    if isinstance(snap_res, Retryable):
        return snap_res
    if isinstance(snap_res, Mismatch):
        return Mismatch("artifact_not_the_verified_verdict")
    snapshot = snap_res.info
    if hashlib.sha256(snapshot).hexdigest() != payload.get("snapshot_sha256"):
        return Mismatch("artifact_not_the_verified_verdict")
    try:
        rows, faults = load_outbox_bytes(snapshot)
        batch, entries = build_batch(rows)
        ids = [e["id"] for e in entries]
        verdicts, counts = parse_verdict(md.decode("utf-8"), set(ids), batch)
        route = json.loads(route_raw.decode("utf-8"))
        canonical = _canonical_verdict_json(
            batch, payload.get("snapshot_sha256"), payload.get("outbox_sha256"), ids,
            verdicts, counts, route).encode("utf-8")
    except (ValueError, UnicodeError, KeyError, TypeError):
        return Mismatch("artifact_not_the_verified_verdict")
    if faults or batch != marker.get("batch") or buffers["verdict.json"] != canonical:
        return Mismatch("artifact_not_the_verified_verdict")
    return Verified(buffers)


def _read_attempt_artifacts(state_root, marker, payload, native_attested, *, verified,
                            legacy_eligible=False):
    """Boundary adapter returning ``(None, {name: bytes})`` or ``(reason, None)``."""
    res = _read_attempt_artifacts_result(
        state_root, marker, payload, native_attested,
        verified=verified, legacy_eligible=legacy_eligible)
    if isinstance(res, Verified):
        return None, res.info
    if isinstance(res, Retryable):
        raise _EvidenceUnreadable(errno.EIO, "evidence unreadable")
    return res.reason, None


def _request_covers_result(state_root, marker, acceptance, payload) -> VerificationResult:
    """``Verified(True)`` when the VERIFIED terminal record's request is exactly the
    request for this marker's batch, batch directory and outbox; else ``Mismatch``."""
    if not isinstance(payload, dict):
        return Mismatch("acceptance_request_inputs_mismatch")
    outbox = payload.get("outbox_sha256")
    if (not _is_sha256_hex(outbox) or outbox != acceptance.get("outbox_sha256")
            or outbox != marker.get("outbox_sha256")
            or payload.get("snapshot_sha256") != marker.get("snapshot_sha256")
            or payload.get("request_sha256") != acceptance.get("request_sha256")):
        return Mismatch("acceptance_request_inputs_mismatch")
    batch, batch_dir = marker.get("batch"), acceptance.get("batch_dir")
    if type(batch) is not str or type(batch_dir) is not str or not batch_dir:
        return Mismatch("acceptance_request_inputs_mismatch")
    rel = Path(batch_dir)
    roots = {os.fspath(state_root)}
    # a resolution error RAISES (classified Retryable): dropping the resolved root
    # could turn an unreadable path into a confirmed request mismatch
    roots.add(os.fspath(Path(state_root).resolve()))
    candidates = {str(rel)} if rel.is_absolute() else {str(Path(r) / rel) for r in roots}
    for directory in candidates:
        values = ["composer-managed-review-v1", batch, outbox, directory,
                  payload.get("snapshot_sha256"), payload.get("snapshot_sha256"),
                  payload.get("brief_sha256"), payload.get("route_sha256")]
        derived = hashlib.sha256(json.dumps(values, separators=(",", ":")).encode()).hexdigest()
        if derived == payload.get("request_sha256"):
            return Verified(True)
    return Mismatch("acceptance_request_inputs_mismatch")


def _request_covers(state_root, marker, acceptance, payload) -> bool:
    """Boundary adapter returning ``bool``."""
    return isinstance(_request_covers_result(state_root, marker, acceptance, payload), Verified)


def verify_attempt_evidence(
    state_root: Path | str | None,
    binding: Mapping[str, Any] | None,
    *,
    require: Iterable[str] = _DEFAULT_EVIDENCE_REQUIRE,
) -> bool:
    """Re-read and verify durable attempt evidence at any barrier (boolean adapter)."""
    try:
        return isinstance(_verify_attempt_evidence(state_root, binding, require=require), Verified)
    except Exception:
        return False


_ORIG_VERIFY_ATTEMPT_EVIDENCE = verify_attempt_evidence


def _path_within(path: Path, root: Path) -> bool:
    """Lexical containment of two absolute paths (no lookup: never an error)."""
    path, root = Path(os.path.normpath(path)), Path(os.path.normpath(root))
    return path != root and path.is_relative_to(root)


def enrolled_claude_projects_dir(assembly, dispatch_root):
    """The Claude transcript directory an enrollment's ``dispatch_assembly`` binds:
    ``<claude_config_dir>/projects`` when the enrolled config directory is an absolute
    path inside the enrolled evidence root (the enrollment validator requires that),
    else None. Pure: the managed entry passes it to ``ManagedReceiptAuthority``."""
    if not isinstance(assembly, dict) or not isinstance(dispatch_root, (str, os.PathLike)):
        return None
    config_dir = assembly.get("claude_config_dir")
    if type(config_dir) is not str or not os.path.isabs(config_dir):
        return None
    root = Path(os.fspath(dispatch_root))
    if not root.is_absolute() or not _path_within(Path(config_dir), root):
        return None
    return Path(os.path.normpath(config_dir)) / "projects"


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
    # The ENROLLED Claude transcript directory (``<claude_config_dir>/projects``,
    # inside the enrolled evidence root). Crash recovery of a Claude attempt reads the
    # native attestation from it, never from the home default (cycle 23 item 13).
    claude_projects_dir: Any = None

    def __post_init__(self):
        root = self.dispatch_root
        if not isinstance(root, (str, os.PathLike)) or not str(os.fspath(root)):
            raise ValueError("dispatch_root must be a path")
        object.__setattr__(self, "dispatch_root", Path(os.fspath(root)))
        projects = self.claude_projects_dir
        if projects is not None:
            if not isinstance(projects, (str, os.PathLike)):
                raise ValueError("claude_projects_dir must be a path")
            projects = Path(os.fspath(projects))
            if not projects.is_absolute() or not _path_within(projects, self.dispatch_root):
                raise ValueError("claude_projects_dir must be inside the evidence root")
            object.__setattr__(self, "claude_projects_dir", projects)
        if (not callable(getattr(self.lease_store, "get_lease", None))
                or getattr(self.lease_store, "authority_path", None) is None):
            raise ValueError("lease_store must be a pinned lease authority")

    @property
    def ops_root(self):
        """Where the dispatcher keeps its operation directories: ``dispatch_root``
        is the enrolled evidence root the dispatcher is built on, and it writes
        under ``<root>/ops/<operation>``."""
        return self.dispatch_root / "ops"

    def _derive_result(self, term, request_digest, stdout, returncode, native) -> VerificationResult:
        """Typed terminal evidence derivation returning ``VerificationResult``."""
        if (not _is_sha256_hex(request_digest) or type(stdout) is not bytes
                or type(returncode) is not int or isinstance(returncode, bool)):
            return Mismatch("invalid_derive_input")
        if type(term) is not ManagedTerminalReceipt:
            return Mismatch("invalid_terminal_receipt")
        if (type(term.operation_id) is not str
                or not term.operation_id
                or any(sep in term.operation_id for sep in ("/", "\\", "\0"))
                or term.operation_id in (".", "..")):
            return Mismatch("invalid_operation_id")
        binding = {
            "operation_id": term.operation_id,
            "job_id": term.job_id,
            "attempt_id": term.attempt_id,
            "request_digest": request_digest,
            "returncode": returncode,
            "stdout": stdout,
            "native": native,
            "terminal_digest": term.terminal_digest,
            "journal_digest": term.journal_digest,
            "child_exit_sha256": term.child_exit_sha256,
            "invocation_sha256": term.invocation_sha256,
            "start_receipt_sha256": term.start_receipt_sha256,
            "dispatch_root": str(self.dispatch_root),
            "ops_root": str(self.ops_root),
        }
        res = _verify_attempt_evidence(
            self.dispatch_root,
            binding,
            require=("exit", "captures", "outcome", "native_attested",
                     "terminal_digest", "terminal_file"),
        )
        if not isinstance(res, Verified):
            return res
        info = res.info
        payload = info.get("payload") if isinstance(info, dict) else None
        if not isinstance(payload, dict):
            return Mismatch("missing_terminal_payload")
        return Verified(payload)

    def _derive(self, term, request_digest, stdout, returncode, native):
        """Legacy adapter returning payload or None (raising ``_EvidenceUnreadable`` on Retryable)."""
        res = self._derive_result(term, request_digest, stdout, returncode, native)
        if isinstance(res, Retryable):
            raise _EvidenceUnreadable(errno.EIO, "evidence unreadable")
        if isinstance(res, Mismatch):
            return None
        return res.info

    def _row(self, term, payload):
        try:
            expected_lease_job_id = _binding_lease_job_id(term)
        except ValueError:
            return None
        row = self.lease_store.get_lease(term.attempt_id)
        if (row is None or row.attempt_id != term.attempt_id or row.job_id != expected_lease_job_id
                or getattr(row, "binding_id", None) != payload.get("binding_id")
                or getattr(row, "host_id", None) != payload.get("host_id")):
            return None
        return row

    def verify_result(self, term, *, request_digest=None, stdout=None, returncode=None,
                      native=None) -> VerificationResult:
        """Typed verification against journal, RELEASED lease row, request, output, exit."""
        d_res = self._derive_result(term, request_digest, stdout, returncode, native)
        if not isinstance(d_res, Verified):
            return d_res
        payload = d_res.info
        try:
            row = self._row(term, payload)
        except Exception:
            return Retryable("lease_read_failed")
        if row is None:
            return Mismatch("lease_row_mismatch")
        state = getattr(getattr(row, "state", None), "value", None)
        if state != "released" or row.terminal_ref != term.terminal_digest:
            return Mismatch("lease_not_released")
        return Verified(True)

    def verify_typed(self, term, *, request_digest=None, stdout=None, returncode=None,
                     native=None) -> VerificationResult:
        """``verify_result`` through THE classifier (an exception is never a verdict
        of its own); a subclass that overrides only the boolean ``verify`` (fixture
        authorities) is honoured as Verified/Mismatch."""
        try:
            if type(self).verify is not ManagedReceiptAuthority.verify:
                ok = self.verify(term, request_digest=request_digest, stdout=stdout,
                                 returncode=returncode, native=native)
                return Verified(True) if ok is True else Mismatch("terminal_unverified")
            return self.verify_result(term, request_digest=request_digest, stdout=stdout,
                                      returncode=returncode, native=native)
        except Exception as exc:  # noqa: BLE001
            return _acceptance_evidence_error(exc, "evidence_unreadable")

    def verify(self, term, *, request_digest=None, stdout=None, returncode=None,
               native=None) -> bool:
        """Boolean adapter for ``verify_result``."""
        try:
            return isinstance(self.verify_result(
                term, request_digest=request_digest, stdout=stdout,
                returncode=returncode, native=native), Verified)
        except Exception:
            return False

    def verify_for_release_result(self, term, *, request_digest=None, stdout=None,
                                  returncode=None, native=None) -> VerificationResult:
        """Typed verification BEFORE lease release."""
        if native is None:
            return Mismatch("missing_native_receipt")
        d_res = self._derive_result(term, request_digest, stdout, returncode, native)
        if not isinstance(d_res, Verified):
            return d_res
        payload = d_res.info
        try:
            row = self._row(term, payload)
        except Exception:
            return Retryable("lease_read_failed")
        if row is None:
            return Mismatch("lease_row_mismatch")
        state = getattr(getattr(row, "state", None), "value", None)
        if state == "released" or getattr(row, "terminal_ref", None):
            return Mismatch("lease_already_released")
        return Verified(True)

    def verify_for_release(self, term, *, request_digest=None, stdout=None,
                           returncode=None, native=None) -> bool:
        """Boolean adapter for ``verify_for_release_result``."""
        try:
            return isinstance(self.verify_for_release_result(
                term, request_digest=request_digest, stdout=stdout,
                returncode=returncode, native=native), Verified)
        except Exception:
            return False

    def verify_for_recovery_result(self, term, *, request_digest=None, stdout=None,
                                   returncode=None, session=None, account_id=None,
                                   host_id=None, attestation_sha256=None,
                                   allow_released=False) -> VerificationResult:
        """Typed verification during crash recovery."""
        d_res = self._derive_result(term, request_digest, stdout, returncode, None)
        if not isinstance(d_res, Verified):
            return d_res
        payload = d_res.info
        if (not native_session_valid(session)
                or payload.get("session") != session
                or payload.get("account_id") != account_id
                or payload.get("host_id") != host_id
                or not _is_sha256_hex(attestation_sha256)
                or payload.get("attestation_sha256") != attestation_sha256):
            return Mismatch("recovery_native_mismatch")
        try:
            row = self._row(term, payload)
        except Exception:
            return Retryable("lease_read_failed")
        if row is None:
            return Mismatch("lease_row_mismatch")
        state = getattr(getattr(row, "state", None), "value", None)
        if state == "released":
            if allow_released and row.terminal_ref == term.terminal_digest:
                return Verified(True)
            return Mismatch("lease_already_released")
        if getattr(row, "terminal_ref", None):
            return Mismatch("lease_terminal_ref_unexpected")
        return Verified(True)

    def verify_for_recovery(self, term, *, request_digest=None, stdout=None,
                            returncode=None, session=None, account_id=None,
                            host_id=None, attestation_sha256=None,
                            allow_released=False) -> bool:
        """Legacy adapter returning ``True``, ``False``, or ``ACCEPTANCE_UNVERIFIABLE``."""
        try:
            res = self.verify_for_recovery_result(
                term, request_digest=request_digest, stdout=stdout,
                returncode=returncode, session=session, account_id=account_id,
                host_id=host_id, attestation_sha256=attestation_sha256,
                allow_released=allow_released)
        except Exception:
            return ACCEPTANCE_UNVERIFIABLE
        if isinstance(res, Retryable):
            return ACCEPTANCE_UNVERIFIABLE
        return isinstance(res, Verified)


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
    durable_fs.make_dirs_durable(path, stop_at=root, mode=0o700, sync_dir_fn=_sync_dir_path)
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
    _write_recovery_bytes(evidence_root, name, json.dumps(
        payload, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8") + b"\n")


def _write_recovery_bytes(evidence_root, name: str, raw: bytes) -> None:
    """``_write_recovery_file`` for exact bytes (a restored original)."""
    directory = _recovery_dir(evidence_root)
    durable_fs.publish_atomic(
        directory / name,
        raw,
        mode=0o600,
        private_dir=True,
        sync_dir_fn=_sync_dir_path,
    )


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


def _persist_kept(evidence_root, kind: str, batch: str, intent_sha256, *,
                  intent_id=None, attempt_id=None) -> None:
    """Durably record a preserved decision (file fsync, rename, directory fsync, and the
    evidence root synced), BOUND to the intent and attempt it decides. Raises OSError
    when it cannot be made durable."""
    _write_recovery_file(evidence_root, _batch_file(evidence_root, kind, batch).name,
                         {"schema": 1, "batch": batch, "intent_sha256": intent_sha256,
                          "intent_id": intent_id, "attempt_id": attempt_id})


def _kept_marker(evidence_root, batch: str, intent_sha256=None, intent_id=None) -> str | None:
    """The preserved decision for the CURRENT intent of ``batch`` (``refused``/
    ``unresolved``), or None. Only a marker BOUND to this intent id and attempt id
    decides (cycle 8: no file timestamp is ever consulted). Markers written before
    markers were bound were bound once, by ``_format_cutover``, to the attempt that
    was current at the upgrade; any marker that is still unbound, or unparseable,
    carries no attempt identity and is ignored: the attempt's own journal decides.
    A lookup error raises: never "no decision"."""
    for kind in _KEPT_KINDS:
        path = _batch_file(evidence_root, kind, batch)
        if not _present(path):              # strict: a lookup error raises
            continue
        raw = _read_exact(path, 65536)
        if raw is None:
            continue
        try:
            record = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeError):
            continue
        if not isinstance(record, dict) or type(record.get("intent_id")) is not str:
            continue
        if record.get("intent_id") != intent_id or record.get("intent_sha256") != intent_sha256:
            continue
        binding = _read_exact(_batch_file(evidence_root, "binding", batch), 65536)
        try:
            attempt = json.loads(binding.decode("utf-8")).get("attempt_id") if binding else None
        except (ValueError, UnicodeError, AttributeError):
            attempt = None
        if record.get("attempt_id") == attempt:
            return _UNIDENTIFIED_PREFIX + kind if record.get("unidentified") is True else kind
    return None


# ---- the one-time format cutover (cycle 8) ------------------------------------------
# Written ONCE per evidence root, before the first tick of this version recovers or
# dispatches anything. It records facts POSITIVELY so nothing later is inferred from a
# timestamp or from a missing field:
#   - every kept marker written before markers were bound is bound to the attempt that
#     was current for its batch at the upgrade (same request digest), or explicitly
#     to no attempt; from then on only bound markers decide;
#   - ``legacy_operations``: the operations whose journal attestation predates the
#     artifact format (no ``artifacts_format``). Only those may ever take the legacy
#     acceptance path; every later attempt journals ``artifacts_format`` itself.
_FORMAT_CUTOVER_NAME = "format-cutover.json"
_UNBOUND_AT_CUTOVER = "unbound-at-cutover"
JOURNAL_ARTIFACTS_FORMAT = 2


def _format_cutover_record(evidence_root):
    """The cutover record (dict), or None when it is confirmed absent. A lookup or
    parse error raises OSError (never "no cutover")."""
    raw = _read_exact(Path(evidence_root) / _RECOVERY_DIR / _FORMAT_CUTOVER_NAME, 1 << 20)
    if raw is None:
        return None
    try:
        record = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeError):
        raise OSError(errno.EINVAL, "format cutover record unreadable") from None
    if (not isinstance(record, dict) or record.get("schema") != 1
            or record.get("artifacts_format") != JOURNAL_ARTIFACTS_FORMAT
            or not isinstance(record.get("legacy_operations"), list)):
        raise OSError(errno.EINVAL, "format cutover record invalid")
    return record


_FORMAT_CUTOVER_PENDING_NAME = "format-cutover.pending.json"
_UNIDENTIFIED_PREFIX = "unidentified-"
RECONCILE_COMMAND = ("python3 -m tools.swarmharness.composer_managed_entry reconcile --enrollment <path> "
                     "--batch {batch} --settle keep|release --reason <text>")


class _CutoverIncomplete(OSError):
    """The cutover could not read every record it must decide from: it is NOT
    finalized, recovery holds by name (naming the file, relative to the evidence
    root, and the error class) and the next tick retries it."""

    where = "?"          # the file, relative to the evidence root (set by _incomplete)
    error = "error"      # the error class


def _error_class(exc) -> str:
    """``OSError:EIO``-style class of an error (no message text)."""
    return type(exc).__name__ + (
        f":{errno.errorcode.get(exc.errno, exc.errno)}" if getattr(exc, "errno", None) else "")


def _incomplete(where, error) -> "_CutoverIncomplete":
    """A ``_CutoverIncomplete`` whose ONLY variable parts are the relative file name
    and the error class (attributes, never exception text)."""
    exc = _CutoverIncomplete(errno.EIO, "format cutover incomplete")
    exc.where, exc.error = where, error
    return exc


class _CutoverReader:
    """Every read the cutover plan depends on goes through here, so the plan can
    carry a digest of exactly the inputs it was computed from."""

    def __init__(self, root):
        self.root, self.inputs = Path(root), {}

    def _rel(self, path):
        path = Path(path)
        for base, prefix in ((self.root, ""), (STATE, "state/")):
            try:
                return prefix + str(path.relative_to(base))
            except ValueError:
                continue
        return path.name

    def read(self, path, cap):
        rel = self._rel(path)
        try:
            raw = _read_exact(path, cap)
        except OSError as exc:
            raise _incomplete(rel, _error_class(exc)) from None
        self.inputs[rel] = hashlib.sha256(raw).hexdigest() if raw is not None else None
        return raw

    def read_ledger(self):
        """The recovery ledger, read ONCE per plan through THE ledger reader (tail
        repaired under the writer flock first) and recorded as a plan input."""
        if not hasattr(self, "_ledger"):
            path = self.root / _RECOVERY_DIR / _RECOVERY_LEDGER_NAME
            rel = self._rel(path)
            try:
                raw = _read_recovery_ledger(self.root)
            except OSError as exc:
                raise _incomplete(rel, _error_class(exc)) from None
            self.inputs[rel] = hashlib.sha256(raw).hexdigest() if raw is not None else None
            self._ledger = raw
        return self._ledger

    def malformed(self, path):
        return _incomplete(self._rel(path), "malformed")

    def digest(self, substitute=None):
        inputs = dict(self.inputs, **(substitute or {}))
        return hashlib.sha256(json.dumps(sorted(inputs.items())).encode()).hexdigest()


def _kept_attempts_in_ledger(reader, batch, digest) -> set:
    """Attempts of THIS batch and request digest that recovery recorded as KEPT
    (a bound ledger row whose outcome is a kept decision)."""
    attempts = set()
    path = reader.root / _RECOVERY_DIR / _RECOVERY_LEDGER_NAME
    # cycle 23 item 3: a torn tail was repaired under the writer flock BEFORE this
    # read (``reader.read_ledger``); a newline-terminated corrupt row is preserved and
    # holds the cutover by name for operator reconciliation
    for line in (reader.read_ledger() or b"").split(b"\n"):
        if not line:
            continue
        try:
            row = json.loads(line.decode("utf-8"))
        except (ValueError, UnicodeError):
            raise reader.malformed(path) from None
        binding = row.get("binding") if isinstance(row, dict) else None
        if (isinstance(binding, dict) and row.get("batch") == batch
                and row.get("intent_sha256") == digest
                and str(row.get("outcome", "")).endswith("_kept")
                and binding.get("attempt_id")):
            attempts.add(binding["attempt_id"])
    return attempts


def _attempt_accepted(reader, attempt) -> bool:
    """This attempt's own acceptance: the dispatch marker is ``advisory-ok`` and its
    acceptance names THIS attempt. An accepted attempt was not refused, so no legacy
    marker and no earlier ``*_kept`` ledger row (a transient verification failure)
    can hold it (cycle 14). Recovery still clears it only through the FULL acceptance
    verifier (``_accepted_durably``); this only decides that the marker is not its
    decision."""
    if attempt is None:
        return False
    raw_marker = reader.read(MARKER, 1 << 20)
    try:
        marker = json.loads(raw_marker.decode("utf-8")) if raw_marker else None
    except (ValueError, UnicodeError):
        marker = None
    acceptance = marker.get("acceptance") if isinstance(marker, dict) else None
    return (isinstance(acceptance, dict) and marker.get("status") == "advisory-ok"
            and acceptance.get("attempt_id") == attempt)


def _repair_torn_journal_tail(reader, path) -> None:
    """Under the OPERATION lock, cut a TORN trailing partial row (no final newline)
    whose preceding rows form a valid chain, before the cutover classifies the journal
    (cycle 15, gate-6 item 1). A complete corrupt row is never cut: it stays for
    reconciliation (the cutover then holds by name). Raises ``_CutoverIncomplete``."""
    path = Path(path)
    rel = reader._rel(path)
    try:
        _repair_dispatch_journal_tail(path)
    except _OperationBusy:
        raise _incomplete(rel, "operation_busy") from None
    except OSError as exc:
        raise _incomplete(rel, _error_class(exc)) from None


class _OperationBusy(OSError):
    """The operation lock is held by a live writer: a journal tail cannot be judged."""


def _repair_dispatch_journal_tail(path) -> bool:
    """THE dispatch-journal tail repair for every composer reader (cycle 23 item 3):
    under the OPERATION lock (non-blocking: ``_OperationBusy`` when a writer holds it),
    cut a torn trailing fragment whose preceding rows form a valid chain, through the
    broker's single K6 rule. A complete corrupt row is never cut. True when a cut was
    made; False for an absent, empty or untorn journal. Errors raise ``OSError``."""
    path = Path(path)
    if _lookup(path) is None:
        return False
    lock = durable_fs.open_fd_lock(path.parent / ".lock",
                                   os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | _O_CLOEXEC, 0o600)
    try:
        _fsync_directory(path.parent)
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise _OperationBusy(errno.EWOULDBLOCK, "operation busy") from None
        raw = _read_exact(path, _JOURNAL_CAP)
        if not raw:
            return False
        try:
            from . import broker_worker_adapter as bwa
        except ImportError:
            import broker_worker_adapter as bwa
        return bwa.repair_unterminated_journal_tail(path, raw=raw) is True
    finally:
        os.close(lock)


def _classify_recovery_or_verify_error(
    exc: BaseException,
    *,
    retryable_reason: str = "authority_unreachable",
) -> VerificationResult:
    """Classify an exception caught on a recovery or verification path: THE
    acceptance-evidence classifier (``_acceptance_evidence_error``)."""
    return _acceptance_evidence_error(exc, retryable_reason)


def _attempt_reached_a_decision(reader, ops_root, binding, lease_store, *,
                                refusal=False) -> bool:
    """True when a kept decision about the CURRENT attempt may exist and nothing has
    settled it: the attempt's own journal has an outcome (a refusal is made only about
    a returned result, an unresolved decision only after settlement) AND the attempt
    has neither a terminal record nor a RELEASED lease (cycle 12). A same-digest
    legacy marker beside such an attempt may be its refusal or unresolved decision and
    becomes the named dependent hold. An attempt with terminal evidence or a released
    lease settles through its own records as always (an unaccepted terminal result is
    still kept by that path, never cleared)."""
    operation = binding.get("operation_id") if isinstance(binding, dict) else None
    attempt = binding.get("attempt_id") if isinstance(binding, dict) else None
    if type(operation) is not str or not operation or "/" in operation or operation in (".", ".."):
        return False
    path = Path(ops_root) / operation / "journal.jsonl"
    _repair_torn_journal_tail(reader, path)
    raw = reader.read(path, _JOURNAL_CAP)
    if raw is None:
        return False
    rows = _journal_parse(raw)
    if rows is None:
        raise reader.malformed(path)
    if not any(isinstance(r, dict) and r.get("event") == "outcome" for r in rows):
        return False
    if refusal:
        # cycle 13: terminal evidence and the lease release come BEFORE the verdict is
        # judged, so they never settle a REFUSAL; only this attempt's own acceptance
        # (checked by the caller, ``_attempt_accepted``) shows it was not refused
        return True
    if reader.read(Path(ops_root) / operation / _TERMINAL_EVIDENCE, 1 << 20) is not None:
        return False                                   # settled by terminal evidence
    try:
        row = lease_store.get_lease(attempt)
    except Exception as exc:  # noqa: BLE001 - an outage is never "not released"
        if isinstance(_classify_recovery_or_verify_error(exc, retryable_reason="authority_unreachable"), Mismatch):
            return False
        raise _incomplete("lease authority", "unreachable") from None
    state = getattr(getattr(row, "state", None), "value", None)
    reader.inputs[f"lease:{attempt}"] = state          # part of the plan's inputs
    return state != "released"


def _plan_format_cutover(receipt_authority, root) -> dict:
    """The complete cutover, computed from reads only, with the digest of its inputs.

    A pre-binding marker carries no attempt identity, so it can never be PROVEN to
    belong to any attempt: it binds to NO attempt and the attempt's own records
    decide. The one exception is a current attempt whose settlement already DEPENDS
    on such a decision: recovery recorded that very attempt as kept (a bound ledger
    row of this batch and digest), or the marker names no request at all. That marker
    becomes the named unidentified-decision hold: never cleared or settled
    automatically, resolved only by the operator command."""
    reader = _CutoverReader(root)
    directory = _recovery_dir(root)
    ops_root = Path(receipt_authority.ops_root)
    # cycle 23 item 3: repair the recovery ledger's torn tail under its writer lock
    # BEFORE any kept decision is read or classified (else a torn tail left by an
    # interrupted append aborts every cutover before the append path could repair it)
    reader.read_ledger()
    markers, originals = {}, {}
    for name in sorted(os.listdir(directory)):
        kind, _, rest = name.partition("-")
        if kind not in _KEPT_KINDS or not rest.endswith(".json"):
            continue
        batch = rest[:-len(".json")]
        raw = reader.read(directory / name, 65536)
        try:
            record = json.loads(raw.decode("utf-8")) if raw is not None else None
        except (ValueError, UnicodeError):
            record = None
        if isinstance(record, dict) and type(record.get("intent_id")) is str:
            continue                                   # already bound
        intent_raw = (reader.read(REVIEWS / f"batch-{batch}" / _MANAGED_INTENT, 16384)
                      if _is_dir_strict(REVIEWS) else None)
        try:
            intent = json.loads(intent_raw.decode("utf-8")) if intent_raw else None
        except (ValueError, UnicodeError):
            intent = None
        binding_raw = reader.read(_batch_file(root, "binding", batch), 65536)
        try:
            binding = json.loads(binding_raw.decode("utf-8")) if binding_raw else None
        except (ValueError, UnicodeError):
            binding = None
        intent_id = (intent.get("intent_id") if isinstance(intent, dict)
                     and type(intent.get("intent_id")) is str and intent["intent_id"] else None)
        attempt = binding.get("attempt_id") if isinstance(binding, dict) else None
        sha = record.get("intent_sha256") if isinstance(record, dict) else None
        bound = {"schema": 1, "batch": batch, "intent_sha256": sha,
                 "intent_id": _UNBOUND_AT_CUTOVER, "attempt_id": None,
                 "bound_at_cutover": True}
        dependent = intent_id is not None and (
            not _is_sha256_hex(sha)
            or (intent.get("request_sha256") == sha and attempt is not None
                and not _attempt_accepted(reader, attempt)        # cycle 14: first
                and (attempt in _kept_attempts_in_ledger(reader, batch, sha)
                     or _attempt_reached_a_decision(reader, ops_root, binding,
                                                    receipt_authority.lease_store,
                                                    refusal=(kind == "refused")))))
        if dependent:
            bound.update(intent_id=intent_id, attempt_id=attempt,
                         intent_sha256=intent.get("request_sha256"), unidentified=True)
        markers[name] = bound
        originals[name] = base64.b64encode(raw).decode("ascii") if raw is not None else None
    legacy = []
    if _is_dir_strict(ops_root):
        for op in sorted(os.listdir(ops_root)):
            path = ops_root / op / "journal.jsonl"
            _repair_torn_journal_tail(reader, path)
            raw = reader.read(path, _JOURNAL_CAP)
            if raw is None:
                continue
            rows = _journal_parse(raw)
            if rows is None:
                raise reader.malformed(path)
            attested = [r for r in rows if isinstance(r, dict)
                        and r.get("event") == "native_attested"]
            if attested and "artifacts_format" not in attested[-1]:
                legacy.append(op)
    return {"schema": 1, "artifacts_format": JOURNAL_ARTIFACTS_FORMAT,
            "legacy_operations": legacy, "markers": markers, "originals": originals,
            "inputs_sha256": reader.digest()}


def _format_cutover(receipt_authority) -> None:
    """Perform the one-time cutover if it has not happened. Raises
    ``_CutoverIncomplete`` (naming the file and error class) on any failure.

    RESUMABLE and REVALIDATED: the plan (with the digest of its inputs and the
    original bytes of every marker it rewrites) is written FIRST, the marker
    rewrites follow, the final record is written LAST. A re-run first recomputes the
    plan from the CURRENT records, counting a marker already rewritten exactly as
    planned as its original. Unchanged inputs: the saved plan is applied. Changed
    inputs: the saved plan's rewrites are undone (original bytes restored) and the
    recomputed plan is written and applied instead.

    Documented limits (D20, N-class): (1) artifacts written by the undeployed
    cycle-7 build carry version 2 in the marker but no journal format, so the cutover
    would list them as legacy; no deployed version wrote that state. (2) A process
    with write access to this evidence root that deletes or rewrites the cutover
    record, or rewrites and re-hashes a journal (the chain has no independently
    anchored head), can enrol an operation as legacy; that is same-UID tampering."""
    try:
        _format_cutover_steps(receipt_authority)
    except _CutoverIncomplete:
        raise
    except OSError as exc:      # any other read or write failure: not finalized, retried
        raise _incomplete(_RECOVERY_DIR, type(exc).__name__) from None


def _load_cutover_plan(root):
    path = Path(root) / _RECOVERY_DIR / _FORMAT_CUTOVER_PENDING_NAME
    raw = _read_exact(path, 1 << 22)
    if raw is None:
        return None
    try:
        plan = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeError):
        plan = None
    if not (isinstance(plan, dict) and isinstance(plan.get("markers"), dict)
            and isinstance(plan.get("originals"), dict)
            and isinstance(plan.get("legacy_operations"), list)
            and _is_sha256_hex(plan.get("inputs_sha256"))):
        raise _incomplete(f"{_RECOVERY_DIR}/{_FORMAT_CUTOVER_PENDING_NAME}", "malformed")
    return plan


def _marker_bytes(payload):
    return json.dumps(payload, sort_keys=True, separators=(",", ":"),
                      allow_nan=False).encode("utf-8") + b"\n"


def _format_cutover_steps(receipt_authority) -> None:
    root = _evidence_root_of(receipt_authority)
    if root is None or _format_cutover_record(root) is not None:
        return
    pending_path = Path(root) / _RECOVERY_DIR / _FORMAT_CUTOVER_PENDING_NAME
    saved = _load_cutover_plan(root)
    if saved is not None:
        # which markers did the interrupted run already rewrite exactly as planned?
        rewritten = {}
        for name, bound in saved["markers"].items():
            current = _read_exact(Path(root) / _RECOVERY_DIR / name, 65536)
            if current is not None and current == _marker_bytes(bound):
                rewritten[name] = saved["originals"].get(name)
        if rewritten:
            # re-plan as if those rewrites had not happened (originals in place)
            for name, original in rewritten.items():
                if original is not None:
                    _write_recovery_bytes(root, name, base64.b64decode(original))
        fresh = _plan_format_cutover(receipt_authority, root)
        plan = saved if fresh["inputs_sha256"] == saved["inputs_sha256"] else fresh
        if plan is fresh:
            _write_recovery_file(root, _FORMAT_CUTOVER_PENDING_NAME, plan)   # replaces
    else:
        plan = _plan_format_cutover(receipt_authority, root)
        _write_recovery_file(root, _FORMAT_CUTOVER_PENDING_NAME, plan)     # FIRST
    for name, bound in sorted(plan["markers"].items()):
        _write_recovery_file(root, name, bound)
    _write_recovery_file(root, _FORMAT_CUTOVER_NAME,                       # LAST
                         {"schema": 1, "artifacts_format": JOURNAL_ARTIFACTS_FORMAT,
                          "legacy_operations": plan["legacy_operations"]})
    durable_fs.unlink_path_durable(pending_path)
    _fsync_directory(pending_path.parent)


def _legacy_operation(receipt_authority, operation_id, native_attested) -> bool:
    """True only for an operation the cutover recorded as pre-format AND whose
    journal attestation carries no format: legacy provenance comes from the journal
    and the cutover record, never from the marker or a missing session file."""
    if not isinstance(native_attested, dict) or "artifacts_format" in native_attested:
        return False
    root = _evidence_root_of(receipt_authority)
    if root is None:
        return False
    # a read error RAISES (the acceptance barrier classifies it Retryable): an
    # unreadable cutover record is never "no legacy provenance"
    record = _format_cutover_record(root)
    return record is not None and operation_id in record["legacy_operations"]


def _clear_managed_intent(batch_dir: Path, evidence_root=None) -> None:
    """THE cleanup, for the normal path and for the orphan sweep alike, in one fixed
    order with every sync mandatory:

        unlink the intent  ->  fsync the BATCH directory  ->
        unlink the binding and the preserved-decision markers  ->  fsync the RECOVERY directory

    The batch directory is synced even when the intent is already gone, so its absence
    is durable BEFORE any record it protected is removed: a crash or power loss can
    leave (intent + binding) or (no intent), never an intent whose binding is gone.

    Every existence check is strict: a lookup error (anything but ENOENT/ENOTDIR on the
    exact path) raises BEFORE the next record is touched, so an unreadable intent is
    never taken for an absent one and the binding behind it is never removed."""
    intent = batch_dir / _MANAGED_INTENT
    if _present(intent):
        try:
            durable_fs.unlink_path_durable(intent)
        except FileNotFoundError:
            pass
    if _is_dir_strict(batch_dir):
        _sync_dir_path(batch_dir)
    if evidence_root is None:
        return
    batch = batch_dir.name[len("batch-"):]
    for kind in ("binding",) + _KEPT_KINDS:
        try:
            target = _batch_file(evidence_root, kind, batch)
        except OSError:
            continue
        if _present(target):
            try:
                durable_fs.unlink_path_durable(target)
            except FileNotFoundError:
                pass
    recovery = Path(evidence_root) / _RECOVERY_DIR
    if _is_dir_strict(recovery):
        _sync_dir_path(recovery)


def _clear_confirmed_absent(batch_dir, root):
    if _present(Path(batch_dir) / _MANAGED_INTENT):
        raise ValueError("intent is not absent")
    return _clear_managed_intent(batch_dir, root)


def _clear_confirmed_no_effect(batch_dir, root):
    return _clear_managed_intent(batch_dir, root)


def _clear_pre_effect(batch_dir, root):
    return _clear_managed_intent(batch_dir, root)


class _BindingChanged(OSError):
    """The persisted binding is not the one the acceptance check compared: nothing
    is cleared (the caller holds and the next tick verifies again)."""


def _clear_verified(batch_dir, root, verification):
    """Clear an ACCEPTED attempt's records. RUNTIME-ENFORCED (cycle 25 item 3): the
    verification must carry the ``_BindingProof`` the shared acceptance check made for
    THIS batch, and the persisted binding must still be exactly the bytes it compared
    (or still absent); otherwise nothing is removed."""
    if not isinstance(verification, Verified):
        raise ValueError("verified acceptance required")
    batch = Path(batch_dir).name[len("batch-"):]
    proof = _binding_proof_of(verification)
    if proof is None or proof.batch != batch:
        raise ValueError("verified binding comparison required")
    if root is not None:
        try:
            raw = _read_exact(_batch_file(root, "binding", batch), 65536)
        except _RecordOversize:
            raw = b""
        now = None if raw is None else hashlib.sha256(raw).hexdigest()
        if now != proof.sha256:
            raise _BindingChanged(errno.EAGAIN, "binding changed since acceptance check")
    return _clear_managed_intent(batch_dir, root)


def _sweep_orphan_records(evidence_root) -> None:
    """A binding or preserved-decision marker whose batch has no intent is a cleanup
    that was interrupted after the intent went: finish it with the SAME cleanup (which
    first syncs the batch directory, so the intent's absence is durable before the
    binding is removed). Only CONFIRMED absence of the intent makes a record an orphan:
    a lookup error raises and nothing is removed."""
    directory = Path(evidence_root) / _RECOVERY_DIR
    if not _is_dir_strict(directory):
        return
    orphans = set()
    for name in sorted(os.listdir(directory)):
        kind, _, rest = name.partition("-")
        if kind not in ("binding",) + _KEPT_KINDS or not rest.endswith(".json"):
            continue
        batch = rest[:-len(".json")]
        if not _present(REVIEWS / f"batch-{batch}" / _MANAGED_INTENT):
            orphans.add(batch)
    for batch in sorted(orphans):
        _clear_confirmed_absent(REVIEWS / f"batch-{batch}", evidence_root)


def _record_recovery_decision(evidence_root, batch: str, intent_sha256: str | None,
                              binding: dict | None, outcome: str,
                              detail: str | None = None, state: str | None = None) -> None:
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
    if state is not None:
        entry["state"] = state
    line = json.dumps(entry, sort_keys=True, separators=(",", ":"),
                      allow_nan=False).encode("utf-8") + b"\n"
    # Every caller holds the review lock; the ledger's own exclusive flock also
    # serializes the tail repair and the append against any other writer.
    fd = durable_fs.open_append_durable(directory / _RECOVERY_LEDGER_NAME, flags=os.O_RDWR)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        os.fchmod(fd, 0o600)
        _repair_recovery_ledger_tail(fd, directory)
        durable_fs.append_durable(fd, line)
    finally:
        os.close(fd)
    _sync_dir_path(directory)


_RECOVERY_REPAIRS_NAME = "ledger.repairs.jsonl"
_RECOVERY_TAIL_SCAN = 1 << 20


def _classify_tail(fd: int):
    """``None`` when the file is empty or ends in a newline; ``("complete", ...)`` when
    the text after the last newline parses as a complete row (only its newline was
    lost); else ``("torn", keep, tail)``: a CONFIRMED torn tail to cut at ``keep``.
    Delegates to ``durable_fs.classify_unterminated_jsonl_tail`` (single K6 rule)."""
    return durable_fs.classify_unterminated_jsonl_tail(fd, max_scan=_RECOVERY_TAIL_SCAN)


def _tail_event(keep, tail, **extra):
    """One cut's audit row. ``cut_id`` is STABLE for the cut (the log, the offset it
    was cut at, the digest of the bytes cut), so re-recording it after a crash is
    recognised and never appended twice."""
    tail_sha = hashlib.sha256(tail).hexdigest()
    cut_id = hashlib.sha256(json.dumps([extra.get("log", "ledger"), keep, tail_sha])
                            .encode("utf-8")).hexdigest()
    return json.dumps({"schema": 1, "at": _now(), "kept_bytes": keep, "cut_id": cut_id,
                       "truncated_bytes": len(tail),
                       "truncated_sha256": tail_sha, **extra},
                      sort_keys=True, separators=(",", ":")).encode("utf-8") + b"\n"


def _logged_cut_ids(fd: int) -> set:
    """The ``cut_id`` of every complete row already in the repair log."""
    size = os.fstat(fd).st_size
    ids = set()
    for line in os.pread(fd, size, 0).splitlines():
        try:
            row = json.loads(line.decode("utf-8"))
        except (ValueError, UnicodeError):
            continue
        if isinstance(row, dict) and isinstance(row.get("cut_id"), str):
            ids.add(row["cut_id"])
    return ids


def _cut_id_of(line: bytes) -> str | None:
    return json.loads(line.decode("utf-8")).get("cut_id")


def _write_all(fd: int, data: bytes) -> None:
    durable_fs.write_all(fd, data)


def _repair_recovery_ledger_tail(fd: int, directory: Path) -> None:
    """Before an append (under the ledger flock): a ledger that does not end in a
    newline was cut mid-append. A tail that parses as a complete row only lost its
    newline and is finished. A CONFIRMED torn tail is first recorded durably (its
    length and digest, in ``ledger.repairs.jsonl``), then truncated to the last
    complete row. The repair log's OWN appends get the same treatment: its torn tail
    (a crash mid-record) is cut, and that cut is itself recorded, before the new
    record is appended. A crash anywhere leaves a torn tail that the next append
    repairs again: never a joined row, in either log."""
    state = _classify_tail(fd)
    if state is None:
        return
    kind, keep, tail = state
    if kind == "complete":
        durable_fs.append_durable(fd, b"\n")
        return
    event = _tail_event(keep, tail)
    rfd = durable_fs.open_append_durable(directory / _RECOVERY_REPAIRS_NAME, flags=os.O_RDWR)
    try:
        # The repair log's OWN cut is write-ahead: its record (offset, length,
        # digest) is synced in an intent file BEFORE the truncation, and flushed into
        # the log (then the intent removed) after it. A crash between the cut and the
        # record keeps the audit: the next repair finds the intent and appends it.
        pending = _read_repairs_intent(directory)
        own = _classify_tail(rfd)
        if own is not None and own[0] == "complete":
            durable_fs.write_all(rfd, b"\n")
        elif own is not None:
            pending.append(_tail_event(own[1], own[2], log="repairs").decode("utf-8"))
            _write_recovery_file(directory.parent, _RECOVERY_REPAIRS_INTENT,
                                 {"schema": 1, "events": pending})
            durable_fs.truncate_torn_jsonl_tail(rfd, own, max_scan=_RECOVERY_TAIL_SCAN)
        logged = _logged_cut_ids(rfd)
        if pending:
            for line in pending:
                if _cut_id_of(line.encode("utf-8")) not in logged:
                    _write_all(rfd, line.encode("utf-8"))
                    logged.add(_cut_id_of(line.encode("utf-8")))
            os.fsync(rfd)
            _recovery_repair_checkpoint("before_intent_unlink")
            durable_fs.unlink_durable(directory / _RECOVERY_REPAIRS_INTENT)
        if _cut_id_of(event) not in logged:
            half = len(event) // 2
            _write_all(rfd, event[:half])
            _recovery_repair_checkpoint("mid_repair_record")
            _write_all(rfd, event[half:])
        # ALWAYS synced before the main ledger is cut, even when the cut id is already
        # present: a prior attempt may have written the entry and then failed its sync
        os.fsync(rfd)
    finally:
        os.close(rfd)
    _sync_dir_path(directory)
    _recovery_repair_checkpoint("after_repair_record")
    durable_fs.truncate_torn_jsonl_tail(fd, state, max_scan=_RECOVERY_TAIL_SCAN)


_RECOVERY_REPAIRS_INTENT = "ledger.repairs.cut.json"
_RECOVERY_LEDGER_CAP = 1 << 26


def _read_recovery_ledger(root) -> bytes | None:
    """THE recovery-ledger reader (cycle 23 item 3). Under the ledger's writer flock
    (the one ``_record_recovery_decision`` takes), a torn tail is repaired by the K6
    rule (recorded in the repairs log, then cut) BEFORE the bytes are read, so no
    reader ever classifies a half-written row and no reader aborts on what the next
    append would repair. A newline-terminated corrupt row is never cut: it is
    preserved for operator reconciliation. None ONLY for a confirmed-absent ledger
    (never created here); every other lookup or read error raises."""
    directory = Path(root) / _RECOVERY_DIR
    try:
        # read-write WITHOUT O_CREAT (never creates the ledger): the flock and the K6
        # tail repair need a writable descriptor
        fd = durable_fs.open_fd_durable(directory / _RECOVERY_LEDGER_NAME,
                                        os.O_RDWR | os.O_NOFOLLOW | _O_CLOEXEC)
    except OSError as exc:
        if exc.errno in _ABSENT_ERRNOS:
            return None
        raise
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError(errno.EINVAL, "not a regular file")
        fcntl.flock(fd, fcntl.LOCK_EX)
        _repair_recovery_ledger_tail(fd, directory)
        size = os.fstat(fd).st_size
        if size > _RECOVERY_LEDGER_CAP:
            raise _RecordOversize(errno.EFBIG, "record over cap")
        chunks, offset = [], 0
        while offset < size:
            chunk = os.pread(fd, size - offset, offset)
            if not chunk:
                break
            chunks.append(chunk)
            offset += len(chunk)
    finally:
        os.close(fd)
    return b"".join(chunks)


def _read_repairs_intent(directory: Path) -> list:
    """The pending (written-ahead, not yet appended) repair-log cut records; [] when
    the intent is confirmed absent. A lookup error or a corrupt intent raises."""
    raw = _read_exact(directory / _RECOVERY_REPAIRS_INTENT, 1 << 20, durable=True)
    if raw is None:
        return []
    try:
        intent = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeError):
        raise OSError(errno.EIO, "repair-log intent corrupt") from None
    events = intent.get("events") if isinstance(intent, dict) else None
    if (not isinstance(events, list)
            or not all(type(e) is str and e.endswith("\n") for e in events)):
        raise OSError(errno.EIO, "repair-log intent corrupt")
    return list(events)


def _recovery_repair_checkpoint(phase: str) -> None:
    """Fault-injection seam for the tail repair; production does nothing."""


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
    """Persisted binding does not match the verified terminal receipt (a content fact)."""


class _BindingUnreadable(Exception):
    """The persisted binding or terminal evidence could not be READ: a lookup failure,
    classified ``Retryable`` (cycle 23 item 2): the tick holds pending, the intent is
    kept, no failure is counted and nothing is refused."""


def _read_json_strict(path: Path, cap: int):
    """The JSON object at ``path``; None for confirmed absence or content that is not a
    JSON object; RAISES ``_BindingUnreadable`` for every lookup or read error."""
    try:
        raw = _read_exact(path, cap)
    except _RecordOversize:
        return None
    except OSError:
        raise _BindingUnreadable() from None
    if raw is None:
        return None
    try:
        obj = json.loads(raw)
    except (ValueError, UnicodeError):
        return None
    return obj if isinstance(obj, dict) else None


def _verify_job_exit_and_captures_result(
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
    require_capture_seals: bool = True,
) -> VerificationResult:
    """Typed verification of durable job-store exit receipt, hash-chained journal,
    intent.json, and BOTH capture seals. Returns ``VerificationResult``."""
    from . import review_jobs as jobs

    if not allow_unattested and (outcome_status != "ok" or type(expected_exit) is not int or expected_exit != 0):
        return Mismatch("non_ok_outcome", info={"hold_code": "child_failed"})
    if allow_unattested and (type(expected_exit) is not int or expected_exit != 0):
        return Mismatch("non_ok_outcome", info={"hold_code": "child_failed"})
    if job_store is None:
        return Retryable("missing_job_store", info={"hold_code": "waiter_receipt_unverified"})
    try:
        job_state = job_store.get().state
    except Exception as exc:
        classified = _classify_recovery_or_verify_error(exc, retryable_reason="job_store_lookup_error")
        if isinstance(classified, Mismatch):
            return Mismatch("malformed_persisted_id", info={"hold_code": "waiter_receipt_mismatch"})
        return Retryable("job_store_lookup_error", info={"hold_code": "waiter_receipt_unverified"})
    if not isinstance(job_state, dict):
        return Mismatch("missing_job_state", info={"hold_code": "waiter_receipt_unverified"})
    if job_state.get("job_id") != job_id:
        return Mismatch("job_id_mismatch", info={"hold_code": "waiter_receipt_mismatch"})
    if expected_revision is not None:
        store_revision = job_state.get("revision")
        if not isinstance(store_revision, int) or store_revision < expected_revision + 2:
            return Mismatch("missing_exit_revision", info={"hold_code": "waiter_receipt_unverified"})
    attempt = job_state.get("attempt") or {}
    start_receipt_sha256 = attempt.get("receipt_sha256")
    if attempt.get("attempt_id") != attempt_id or not _is_sha256_hex(start_receipt_sha256):
        return Mismatch("attempt_receipt_mismatch", info={"hold_code": "waiter_receipt_mismatch"})
    reaped_exit = attempt.get("reaped_exit")
    if not isinstance(reaped_exit, dict):
        return Mismatch("missing_reaped_exit", info={"hold_code": "waiter_receipt_unverified"})
    if journal_dir is None:
        return Mismatch("missing_or_unreadable_journal", info={"hold_code": "waiter_receipt_unverified"})
    j_res = _journal_rows_result(Path(journal_dir) / "journal.jsonl", durable=True)
    if isinstance(j_res, Retryable):
        return Retryable("evidence_unreadable", info={"hold_code": "waiter_receipt_unverified"})
    if isinstance(j_res, Mismatch):
        return Mismatch("missing_or_unreadable_journal", info={"hold_code": "waiter_receipt_unverified"})
    rows = j_res.info

    def _last_row(ev: str):
        for r in reversed(rows):
            if isinstance(r, dict) and r.get("event") == ev:
                return r
        return None

    started_row = _last_row("child_started")
    if not isinstance(started_row, dict):
        return Mismatch("missing_journal_child_started", info={"hold_code": "waiter_receipt_unverified"})
    journal_invocation_sha256 = started_row.get("invocation_digest")
    if (not _is_sha256_hex(journal_invocation_sha256)
            or (started_row.get("child") or {}).get("operation_id") != operation_id):
        return Mismatch("journal_child_started_mismatch", info={"hold_code": "waiter_receipt_mismatch"})
    child_pid = (started_row.get("child") or {}).get("pid")
    if type(child_pid) is not int or child_pid <= 0:
        return Mismatch("journal_child_pid_invalid", info={"hold_code": "waiter_receipt_mismatch"})
    exited_row = _last_row("child_exited")
    if not isinstance(exited_row, dict):
        return Mismatch("missing_journal_child_exited", info={"hold_code": "waiter_receipt_unverified"})
    journal_exit_sha256 = hashlib.sha256(jobs._bytes(exited_row)).hexdigest()
    if ((exited_row.get("child") or {}).get("operation_id") != operation_id
            or exited_row.get("exit") != expected_exit
            or exited_row.get("timed_out") is True):
        return Mismatch("journal_child_exited_mismatch", info={"hold_code": "waiter_receipt_mismatch"})
    outcome_row = _last_row("outcome")
    if not isinstance(outcome_row, dict):
        return Mismatch("journal_outcome_mismatch", info={"hold_code": "waiter_receipt_mismatch"})
    computed_outcome_digest = hashlib.sha256(jobs._bytes(outcome_row)).hexdigest()
    if outcome_journal_digest is not None and computed_outcome_digest != outcome_journal_digest:
        return Mismatch("journal_outcome_mismatch", info={"hold_code": "waiter_receipt_mismatch"})
    outcome_body = outcome_row.get("outcome") if isinstance(outcome_row.get("outcome"), dict) else outcome_row
    if (not allow_unattested and outcome_body.get("result_status") != "ok") or outcome_body.get("exit") != expected_exit:
        return Mismatch("journal_outcome_mismatch", info={"hold_code": "waiter_receipt_mismatch"})

    invocation_sha256 = reaped_exit.get("invocation_sha256")
    child_exit_sha256 = reaped_exit.get("child_exit_sha256")
    if (reaped_exit.get("dispatch_operation_id") != operation_id
            or reaped_exit.get("start_receipt_sha256") != start_receipt_sha256
            or reaped_exit.get("exit_code") != expected_exit
            or invocation_sha256 != journal_invocation_sha256
            or child_exit_sha256 != journal_exit_sha256):
        return Mismatch("reaped_exit_mismatch", info={"hold_code": "waiter_receipt_mismatch"})
    env = job_state.get("envelope") or {}
    if env.get("original_request_sha256") != request_digest:
        return Mismatch("envelope_mismatch", info={"hold_code": "waiter_receipt_mismatch"})
    if snapshot_sha256 is not None and env.get("artifact_sha256") != snapshot_sha256:
        return Mismatch("envelope_mismatch", info={"hold_code": "waiter_receipt_mismatch"})

    ev_path_raw = evidence_dir if evidence_dir is not None else started_row.get("broker_evidence")
    if not isinstance(ev_path_raw, (str, os.PathLike)) or not str(ev_path_raw):
        return Mismatch("missing_evidence_dir", info={"hold_code": "waiter_receipt_unverified"})
    ev_path = Path(ev_path_raw)
    i_res = _read_verified_result(ev_path / "intent.json", 65536, durable=True)
    if isinstance(i_res, Retryable):
        return Retryable("evidence_unreadable", info={"hold_code": "waiter_receipt_unverified"})
    if isinstance(i_res, Mismatch):
        return Mismatch("missing_or_unreadable_intent", info={"hold_code": "waiter_receipt_unverified"})
    intent_raw = i_res.info
    try:
        intent_plan = json.loads(intent_raw)
    except (ValueError, UnicodeError):
        return Mismatch("missing_or_unreadable_intent", info={"hold_code": "waiter_receipt_unverified"})
    if (not isinstance(intent_plan, dict)
            or intent_plan.get("job_id") != job_id
            or intent_plan.get("attempt_id") != attempt_id
            or jobs.digest(intent_plan) != invocation_sha256):
        return Mismatch("intent_lease_mismatch", info={"hold_code": "waiter_receipt_mismatch"})

    streams: dict[str, bytes] = {}
    cap_seals = exited_row.get("capture_seal")
    for name in ("stdout", "stderr"):
        try:
            raw_stream = _read_exact(ev_path / name, max_output_bytes, durable=True)
        except _RecordOversize:
            return Mismatch(f"{name}_output_cap", info={"hold_code": "unknown_native_identity"})
        except OSError:
            # a read or fsync error is retryable, never "missing" (cycle 17, item 2)
            return Retryable("evidence_unreadable", info={"hold_code": "waiter_receipt_unverified"})
        if raw_stream is None:
            return Mismatch(f"missing_evidence_{name}", info={"hold_code": "unknown_native_identity"})
        size = reaped_exit.get(f"{name}_bytes")
        digest = reaped_exit.get(f"{name}_sha256")
        if type(size) is not int or not _is_sha256_hex(digest):
            return Mismatch("missing_stream_digests", info={"hold_code": "waiter_receipt_unverified"})
        stream_sha = hashlib.sha256(raw_stream).hexdigest()
        if size != len(raw_stream) or digest != stream_sha:
            return Mismatch("capture_mismatch", info={"hold_code": "waiter_receipt_mismatch"})
        if require_capture_seals and not isinstance(cap_seals, dict):
            return Mismatch("capture_seal_missing", info={"hold_code": "waiter_receipt_mismatch"})
        if isinstance(cap_seals, dict):
            seal = cap_seals.get(name)
            if (not isinstance(seal, dict)
                    or type(seal.get("bytes")) is not int
                    or not _is_sha256_hex(seal.get("sha256"))
                    or seal["bytes"] != len(raw_stream)
                    or seal["sha256"] != stream_sha):
                return Mismatch("capture_seal_mismatch", info={"hold_code": "waiter_receipt_mismatch"})
        streams[name] = raw_stream

    return Verified({
        "raw_stdout": streams["stdout"],
        "raw_stderr": streams["stderr"],
        "start_receipt_sha256": start_receipt_sha256,
        "invocation_sha256": invocation_sha256,
        "child_exit_sha256": child_exit_sha256,
        "journal_digest": computed_outcome_digest,
        "child_pid": child_pid,
    })


def _verify_job_exit_and_captures_typed(job_store, **kwargs) -> VerificationResult:
    """Typed job-store verifier; honours test mocks on ``verify_job_exit_and_captures``."""
    if verify_job_exit_and_captures is not _ORIG_VERIFY_JOB_EXIT_AND_CAPTURES:
        ok, hold_code, reason, info = verify_job_exit_and_captures(job_store, **kwargs)
        if ok:
            return Verified(info)
        reason = reason or "job_exit_or_captures_unverified"
        if reason in _VERIFICATION_ERROR_REASONS:
            return Retryable(reason, info={"hold_code": hold_code})
        return Mismatch(reason, info={"hold_code": hold_code})
    return _verify_job_exit_and_captures_result(job_store, **kwargs)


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
    require_capture_seals: bool = True,
) -> tuple[bool, str, str, dict | None]:
    """Boundary adapter returning ``(ok, hold_code, reason, info_dict)``."""
    res = _verify_job_exit_and_captures_result(
        job_store,
        operation_id=operation_id,
        job_id=job_id,
        attempt_id=attempt_id,
        request_digest=request_digest,
        snapshot_sha256=snapshot_sha256,
        expected_revision=expected_revision,
        expected_exit=expected_exit,
        outcome_status=outcome_status,
        outcome_journal_digest=outcome_journal_digest,
        journal_dir=journal_dir,
        evidence_dir=evidence_dir,
        max_output_bytes=max_output_bytes,
        allow_unattested=allow_unattested,
        require_capture_seals=require_capture_seals,
    )
    if isinstance(res, Verified):
        return True, "", "", res.info
    hold_code = res.info.get("hold_code", "waiter_receipt_unverified") if isinstance(res.info, dict) else "waiter_receipt_unverified"
    return False, hold_code, res.reason, None


_ORIG_VERIFY_JOB_EXIT_AND_CAPTURES = verify_job_exit_and_captures


# An acceptance names the WHOLE terminal attempt it accepts: operation, job, attempt,
# lease binding, request, the terminal reference the lease was released with, the
# batch directory holding its artifacts and the outbox bytes it covers.
_ACCEPTANCE_KEYS = frozenset({
    "lease_binding_id", "attempt_id", "request_sha256", "operation_id", "job_id",
    "terminal_digest", "batch_dir", "outbox_sha256",
})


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
    # a lookup error is _BindingUnreadable (Retryable), never _BindingInvalid
    binding = _read_json_strict(_batch_file(root, "binding", batch), 65536)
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
        # cycle 25 item 3: the SAME full comparison the acceptance check makes, lease
        # job id included, before any marker is published
        try:
            receipt_lease_job_id = _binding_lease_job_id(terminal_receipt)
        except ValueError:
            raise _BindingInvalid() from None
        b_res = _verify_persisted_binding(root, batch, {
            "intent_sha256": request_sha256, "operation_id": terminal_receipt.operation_id,
            "job_id": terminal_receipt.job_id, "lease_job_id": receipt_lease_job_id,
            "attempt_id": terminal_receipt.attempt_id,
            "lease_binding_id": binding.get("lease_binding_id")})
        if isinstance(b_res, Retryable):
            raise _BindingUnreadable()
        if not isinstance(b_res, Verified) or b_res.info.sha256 is None:
            raise _BindingInvalid()
        evidence = _read_json_strict(
            receipt_authority.ops_root / terminal_receipt.operation_id / _TERMINAL_EVIDENCE,
            1 << 20,
        )
        try:
            evidence_digest = hashlib.sha256(json.dumps(
                evidence, sort_keys=True, separators=(",", ":"),
                allow_nan=False).encode()).hexdigest()
        except (TypeError, ValueError):
            raise _BindingInvalid() from None
        if (not isinstance(evidence, dict)
                or evidence_digest != terminal_receipt.terminal_digest
                or evidence.get("binding_id") != binding["lease_binding_id"]):
            raise _BindingInvalid()
    return {"lease_binding_id": binding.get("lease_binding_id"),
            "attempt_id": binding.get("attempt_id"), "request_sha256": request_sha256,
            "operation_id": binding.get("operation_id"), "job_id": binding.get("job_id")}


def _published_lease_binding_id(pub_binding):
    """The lease binding id of a terminal attempt whose runner keeps no binding
    file: read from the VERIFIED terminal evidence record (the same barrier), never
    from the runner. None when it does not verify; RAISES ``_BindingUnreadable`` when
    the barrier could not read it (Retryable, cycle 23 item 2)."""
    res = _verify_attempt_evidence(
        STATE, pub_binding, require=("terminal_digest", "terminal_file"))
    if isinstance(res, Retryable):
        raise _BindingUnreadable()
    if not isinstance(res, Verified) or not isinstance(res.info, dict):
        return None
    return res.info["payload"].get("binding_id")


def _accepted_durably_result(batch: str, binding, receipt_authority=None,
                             terminal_digest=None, *,
                             require: Iterable[str] = ("accepted_attempt",)) -> VerificationResult:
    """Typed acceptance check returning ``VerificationResult``."""
    if not isinstance(binding, dict) or not _is_sha256_hex(terminal_digest):
        return Mismatch("invalid_binding_or_digest")
    try:
        res = _verify_attempt_evidence(
            STATE,
            {
                "marker_path": MARKER,
                "batch": batch,
                "operation_id": binding.get("operation_id"),
                "job_id": binding.get("job_id"),
                **({"lease_job_id": binding["lease_job_id"]}
                   if "lease_job_id" in binding and binding["lease_job_id"] is not None else {}),
                "lease_binding_id": binding.get("lease_binding_id"),
                "attempt_id": binding.get("attempt_id"),
                "intent_sha256": binding.get("intent_sha256"),
                "terminal_digest": terminal_digest,
                "receipt_authority": receipt_authority,
            },
            require=require,
        )
    except Exception as exc:  # noqa: BLE001 - a verifier error is never an acceptance
        return _classify_recovery_or_verify_error(exc, retryable_reason="evidence_unreadable")
    if isinstance(res, Retryable):
        if res.reason in ("marker_not_durable", "marker_unreadable"):
            try:
                if _lookup(MARKER) is None:
                    return Mismatch("marker_absent")
            except OSError:
                pass
        return res
    if isinstance(res, Mismatch):
        return res
    info = res.info if isinstance(res.info, dict) else {}
    return Verified(_AcceptedFormat(info.get("acceptance_format") or "current",
                                    _binding_proof_of(res)))


def _accepted_durably_typed(batch: str, binding, receipt_authority=None,
                            terminal_digest=None) -> VerificationResult:
    """Typed acceptance check; honours test mocks on ``_accepted_durably``."""
    if _accepted_durably is not _ORIG_ACCEPTED_DURABLY:
        val = _accepted_durably(batch, binding, receipt_authority, terminal_digest)
        if val is ACCEPTANCE_UNVERIFIABLE:
            return Retryable("evidence_unreadable")
        if val:
            root = _evidence_root_of(receipt_authority)
            if root is None or not isinstance(binding, dict):
                return Mismatch("not_accepted")
            try:
                expected = {k: binding.get(k) for k in _BINDING_IDENTITY_KEYS}
                expected["lease_job_id"] = _binding_lease_job_id(binding)
            except ValueError:
                return Mismatch("malformed_persisted_id")
            b_res = _verify_persisted_binding(root, batch, expected)
            if not isinstance(b_res, Verified):
                return b_res
            return Verified(_AcceptedFormat(val if isinstance(val, str) else "current", b_res.info))
        return Mismatch("not_accepted")
    return _accepted_durably_result(batch, binding, receipt_authority, terminal_digest)


def _accepted_durably(batch: str, binding, receipt_authority=None,
                      terminal_digest=None) -> bool:
    """Boundary adapter returning ``True``/``'legacy-v1'``, ``False``, or ``ACCEPTANCE_UNVERIFIABLE``."""
    res = _accepted_durably_result(
        batch, binding, receipt_authority, terminal_digest,
        require=("accepted_attempt",))
    if isinstance(res, Retryable):
        return ACCEPTANCE_UNVERIFIABLE
    if isinstance(res, Verified):
        return res.info
    return False


_ORIG_ACCEPTED_DURABLY = _accepted_durably


class _Unverifiable:
    """Falsy (never an acceptance), but distinct from a CONFIRMED non-acceptance: the
    verifier could not read or reach its evidence (cycle 15, gate-6 item 2)."""

    def __bool__(self):
        return False

    def __repr__(self):
        return "ACCEPTANCE_UNVERIFIABLE"


ACCEPTANCE_UNVERIFIABLE = _Unverifiable()
# barrier reasons that mean "could not verify", never "verified as not accepted"
_VERIFICATION_ERROR_REASONS = frozenset({
    "marker_unreadable", "marker_not_durable", "lease_read_failed", "missing_lease_store",
    "replay_verification_error", "job_store_lookup_error", "missing_or_unreadable_journal",
    "evidence_unreadable",
})


def _finish_terminal(batch_dir, root, batch, intent_sha256, binding, operation_id, outcome,
                     state=None, *, receipt_authority=None, terminal_digest=None,
                     resume=None):
    """A verified terminal record whose lease is released. Only a result the controller
    ACCEPTED durably (its marker, naming THIS verified terminal attempt) clears the
    intent. A completed result that was never accepted (a refusal not yet recorded, a
    crash between the release and the marker) is preserved: recovery cannot tell
    which, so it never re-dispatches silently."""
    acc_res = _accepted_durably_typed(batch, binding, receipt_authority, terminal_digest)
    if isinstance(acc_res, Retryable):
        # a transient read or authority error is NOT a confirmed non-acceptance: nothing
        # is recorded as released_unaccepted, every record is kept, and the tick ends
        # (pending) so no later batch can replace this attempt's acceptance marker
        _record_recovery_decision(root, batch, intent_sha256, binding,
                                  "acceptance_verification_error", state=state)
        return _RecoveryHold("hold:managed-recovery-pending",
                             "managed acceptance could not be verified; retried", batch)
    if isinstance(acc_res, Verified):
        _record_recovery_decision(
            root, batch, intent_sha256, binding, outcome, state=state,
            detail=("legacy_v1_acceptance" if acc_res.info == LEGACY_ACCEPTANCE_FORMAT else None))
        _clear_verified(batch_dir, root, acc_res)
        _emit({"review": "recovered", "outcome": "released",
               "batch": batch, "operation_id": operation_id})
        return None
    if resume is not None:
        # cycle 25 items 1 and 10: WHICH generation is on disk decides. The marker
        # naming THIS attempt and failing verification is a confirmed mismatch of the
        # committed candidate (retracted, the prior acceptance restored). Any other
        # marker (absent, the prior generation after a lost rename, uncommitted)
        # means this attempt's publication never committed: it is RESUMED from the
        # released record before anything is recorded as never accepted.
        generation = _marker_generation(batch, binding)
        if isinstance(generation, Retryable):
            _record_recovery_decision(root, batch, intent_sha256, binding,
                                      "acceptance_verification_error", state=state)
            return _RecoveryHold("hold:managed-recovery-pending",
                                 "managed acceptance could not be verified; retried", batch)
        if generation == "this_attempt":
            _mismatch_gate(acc_res, "retract", batch=batch)
        else:
            resumed = resume()
            if resumed is not _NO_RESUME:
                return resumed
    return _mismatch_gate(acc_res, "settle", batch=batch, root=root,
                          intent_sha256=intent_sha256, binding=binding,
                          outcome=outcome, state=state, operation_id=operation_id)



_NO_RESUME = object()


def _marker_generation(batch, binding):
    """``"this_attempt"`` when the marker on disk is this batch's acceptance of the
    binding's attempt, ``"other"`` for any other marker (or none), ``Retryable`` when
    it cannot be read."""
    try:
        raw = _read_exact(MARKER, _MANAGED_SERIALIZED_CAP)
    except _RecordOversize:
        return "other"
    except OSError:
        return Retryable("marker_unreadable")
    if raw is None:
        return "other"
    try:
        marker = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeError):
        return "other"
    acceptance = marker.get("acceptance") if isinstance(marker, dict) else None
    if (isinstance(acceptance, dict) and marker.get("batch") == batch
            and isinstance(binding, dict)
            and acceptance.get("attempt_id") == binding.get("attempt_id")):
        return "this_attempt"
    return "other"


class _RecoveryWriterStub:
    """Recovery resumes only attempts whose runner wrote a durable binding (the
    attempt state is derived from it), so the acceptance record requires one."""
    writes_managed_binding = True


def _resume_publication(f, term):
    """Cycle 25 item 10: finish verification and publication of a RELEASED attempt
    whose forward path held retryably before its marker committed. Everything is
    re-derived from durable evidence: the released record (the runner's exact output,
    session and attestation, route record and basis digests) is believed only where
    the VERIFIED terminal evidence agrees; the verdict is parsed again; the outbox
    fence, the shared publication builder, ``write_marker`` and the full acceptance
    verifier are the forward path's own. Returns None (published, verified, cleared),
    a ``_RecoveryHold``, or ``_NO_RESUME`` (no released record: settled as before)."""
    batch, batch_dir, root = f["batch"], f["batch_dir"], f["root"]
    binding, authority, intent_sha = f["binding"], f["authority"], f["intent_sha256"]
    det = f.get("verified_det") or {}
    state = ST_TERMINAL_RELEASED

    def pending(detail, why):
        return _decide(f, why, "hold:managed-recovery-pending", detail, state,
                       record_detail=why)

    def refuse(reason):
        # a CONFIRMED non-acceptance (content facts only): settled exactly as before
        return _mismatch_gate(Mismatch(reason), "settle", batch=batch, root=root,
                              intent_sha256=intent_sha, binding=binding,
                              outcome=("terminal_released" if f.get("released_now")
                                       else "terminal_already_released"),
                              state=state, operation_id=binding["operation_id"])

    if not _is_sha256_hex(intent_sha):
        return _NO_RESUME
    rec_res = _read_verified_result(
        Path(batch_dir) / "private-evidence" / _released_record_name(intent_sha),
        _RELEASED_RECORD_CAP, durable=True)
    if isinstance(rec_res, Retryable):
        return pending("released result unreadable during recovery", "released_record_unreadable")
    if not isinstance(rec_res, Verified):
        return _NO_RESUME
    try:
        rec = json.loads(rec_res.info.decode("utf-8"))
        stdout_bytes = base64.b64decode(rec["stdout_b64"], validate=True)
        stdout = stdout_bytes.decode("utf-8")
        route_record = dict(rec["route_record"])
        att = rec["attestation"]
        outbox_sha = rec["outbox_sha256"]
        snapshot_sha = rec["snapshot_sha256"]
    except (ValueError, UnicodeError, KeyError, TypeError):
        return refuse("released_record_malformed")
    payload = det.get("payload") if isinstance(det.get("payload"), dict) else {}
    native_attested = det.get("native_attested") if isinstance(det.get("native_attested"), dict) else {}
    if (rec.get("schema") != 1 or rec.get("request_sha256") != intent_sha
            or rec.get("batch") != batch
            or hashlib.sha256(stdout_bytes).hexdigest() != payload.get("native_stdout_sha256")
            or rec.get("session") != native_attested.get("session")
            or not isinstance(att, dict)
            or not all(_is_sha256_hex(v) for v in (outbox_sha, snapshot_sha))):
        return refuse("released_record_unverified")
    # the snapshot the request covers (its digest is bound into the request)
    snap_res = _read_verified_result(Path(batch_dir) / SNAPSHOT_NAME, _MANAGED_SERIALIZED_CAP,
                                     durable=True)
    if isinstance(snap_res, Retryable):
        return pending("managed snapshot unreadable during recovery", "snapshot_unreadable")
    if not isinstance(snap_res, Verified) or hashlib.sha256(snap_res.info).hexdigest() != snapshot_sha:
        return refuse("snapshot_unverified")
    rows, faults = load_outbox_bytes(snap_res.info)
    if faults or not rows:
        return refuse("snapshot_unverified")
    snap_batch, entries = build_batch(rows)
    if snap_batch != batch:
        return refuse("snapshot_unverified")
    ids = [e["id"] for e in entries]
    try:
        verdicts, counts = parse_verdict(stdout, set(ids), batch)
    except ValueError:
        return refuse("verdict_schema")
    route_res = _read_verified_result(
        Path(batch_dir) / "private-evidence" / _route_evidence_name(intent_sha),
        _MANAGED_SERIALIZED_CAP, durable=True)
    if isinstance(route_res, Retryable):
        return pending("managed route unreadable during recovery", "route_unreadable")
    if not isinstance(route_res, Verified):
        return refuse("route_unverified")
    session = native_attested.get("session")
    route_record["native"] = {"source": att.get("source"), "model": att.get("model"),
                              "effort": att.get("effort"),
                              "session_sha256": hashlib.sha256(
                                  str(session).encode("utf-8")).hexdigest()}
    try:
        acceptance = _acceptance_record(_RecoveryWriterStub(), authority, batch, intent_sha,
                                        terminal_receipt=term, intent_id=f.get("intent_id"))
    except _BindingUnreadable:
        return pending("managed binding read pending", "binding_unreadable")
    except _BindingInvalid:
        return refuse("binding_invalid")
    acceptance = {
        "operation_id": term.operation_id, "job_id": term.job_id,
        "attempt_id": term.attempt_id, "lease_binding_id": acceptance["lease_binding_id"],
        "request_sha256": intent_sha, "terminal_digest": term.terminal_digest,
        "batch_dir": str(Path(batch_dir).relative_to(STATE)), "outbox_sha256": outbox_sha,
    }
    marker_payload, files = _build_managed_publication(
        batch=batch, digest=snapshot_sha, outbox_sha256=outbox_sha, ids=ids,
        verdicts=verdicts, counts=counts, route_record=route_record,
        route_text=route_res.info.decode("utf-8"), acceptance=acceptance,
        verified_term=term, raw_native_session=session, stdout=stdout,
        attempt_id=term.attempt_id, review_dir=str(Path(batch_dir).relative_to(STATE)))
    if _publication_oversize(marker_payload, files):
        return refuse("serialized_output_cap")
    # THE same final fence as the forward path, on the REAL outbox under its writer lock
    fenced = _fence_check(outbox_sha, managed=True)
    if fenced is not None:
        if fenced[0] == "stale-basis":
            return refuse("stale_basis")
        return pending("managed publication fence pending", "fence_pending")
    try:
        fd = _open_private_review_dir(batch_dir)
    except OSError:
        return pending("review directory ancestry unverified", "review_dir_unverified")
    conflict = written = False
    try:
        wdir = Path(f"/proc/self/fd/{fd}")
        try:
            _write_publication_artifacts(wdir, term.attempt_id, files)
        except _ArtifactConflict:
            conflict = True
        if not conflict:
            _preserve_prior_marker(wdir)
            try:
                write_marker(marker_payload)
                written = True
            except _MarkerWriteFailed:
                pass
    finally:
        os.close(fd)
    if conflict:
        return refuse("artifact_conflict")       # outside the handler: a content fact
    if not written:
        return pending("marker published; durability unconfirmed", "marker_write_failed")
    try:
        live_res = _verify_attempt_evidence(
            STATE, {"batch": batch, "outbox_sha256": outbox_sha, "marker_path": MARKER,
                    "receipt_authority": authority},
            require=("accepted_attempt",))
    except Exception as exc:  # noqa: BLE001 - a verifier error is never an acceptance
        live_res = _classify_recovery_or_verify_error(exc, retryable_reason="evidence_unreadable")
    if isinstance(live_res, Retryable):
        return pending("published acceptance verification pending", "acceptance_unverified")
    if isinstance(live_res, Mismatch):
        _mismatch_gate(live_res, "retract", batch=batch)
        return refuse("published_acceptance_mismatch")
    _clear_verified(batch_dir, root, live_res)
    _record_recovery_decision(root, batch, intent_sha, binding, "published_on_recovery",
                              state=state)
    _emit({"review": "recovered", "outcome": "published",
           "batch": batch, "operation_id": binding["operation_id"]})
    return None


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


# ======================================================================================
# THE MANAGED ATTEMPT STATE MACHINE (docs/spec-composer-managed-review.md, "Managed
# attempt lifecycle"). Recovery is a FUNCTION of durable records:
#
#   _derive_attempt_state(batch_dir, authority) -> (state, facts)   READS ONLY
#   _RECOVERY_ACTIONS[state](facts)            -> None | _RecoveryHold | _REDERIVE
#
# Derivation never writes and never creates a directory. Every lookup is strict: an
# error that is not ENOENT/ENOTDIR on the exact path is the LOOKUP_ERROR state (every
# record preserved, the tick holds), never absence. Each state has exactly ONE action.
# An action that ADVANCES the durable records (settling the journal, releasing the
# lease) returns _REDERIVE and the state is derived again, at most
# _MAX_RECOVERY_STEPS times; every other action ends recovery for the batch.
# ======================================================================================

ST_LOOKUP_ERROR = "LOOKUP_ERROR"                   # a lookup failed with a real error
ST_NO_EVIDENCE_ROOT = "NO_EVIDENCE_ROOT"           # no enrolled evidence root
ST_SETTLED_ABSENT = "INTENT_ABSENT"                # the intent is (now) confirmed absent
ST_KEPT = "KEPT"                                   # a refused/unresolved decision is kept
ST_INTENT_UNREADABLE = "INTENT_UNREADABLE"         # intent unparseable, no binding
ST_INTENT_NO_PROMISE = "INTENT_NO_BINDING_PROMISE" # runner never promised a binding
ST_INTENT_UNBOUND = "INTENT_UNBOUND"               # intent, binding confirmed absent
ST_BINDING_INVALID = "BINDING_INVALID"             # binding unreadable or mismatched
ST_AUTHORITY_UNREACHABLE = "AUTHORITY_UNREACHABLE" # lease read failed
ST_UNOPENED_CANCELLABLE = "UNOPENED_CANCELLABLE"   # no journal; lease absent/RESERVED
ST_UNOPENED_SETTLED = "UNOPENED_SETTLED"           # no journal; lease cancelled/EXPIRED
ST_UNOPENED_CONFLICT = "UNOPENED_CONFLICT"         # no journal; STARTING/terminal/mismatch
ST_JOURNAL_MALFORMED = "JOURNAL_MALFORMED"         # broken history (a torn tail included)
ST_OPENED_PRE_GRANT = "OPENED_PRE_GRANT"           # opened, no start; lease never granted
ST_OPENED_GRANTED = "OPENED_GRANTED"               # opened, no start; lease STARTING/EXPIRED
ST_OPENED_CONFLICT = "OPENED_CONFLICT"             # opened, no start; terminal/mismatch
ST_STARTED = "STARTED"                             # child started/exited, no outcome
ST_SETTLED_NOT_OK = "SETTLED_NOT_OK"               # outcome other than ok/exit 0
ST_SETTLED_OK_NO_TERMINAL = "SETTLED_OK_NO_TERMINAL"  # ok outcome, no terminal evidence
ST_TERMINAL_UNRELEASED = "TERMINAL_UNRELEASED"     # ok + terminal evidence; lease STARTING
ST_TERMINAL_RELEASED = "TERMINAL_RELEASED"         # ok + terminal evidence; lease RELEASED(ref)
ST_TERMINAL_CONFLICT = "TERMINAL_CONFLICT"         # ok + terminal evidence; any other lease

ATTEMPT_STATES = (
    ST_LOOKUP_ERROR, ST_NO_EVIDENCE_ROOT, ST_SETTLED_ABSENT, ST_KEPT, ST_INTENT_UNREADABLE,
    ST_INTENT_NO_PROMISE, ST_INTENT_UNBOUND, ST_BINDING_INVALID, ST_AUTHORITY_UNREACHABLE,
    ST_UNOPENED_CANCELLABLE, ST_UNOPENED_SETTLED, ST_UNOPENED_CONFLICT, ST_JOURNAL_MALFORMED,
    ST_OPENED_PRE_GRANT, ST_OPENED_GRANTED, ST_OPENED_CONFLICT, ST_STARTED, ST_SETTLED_NOT_OK,
    ST_SETTLED_OK_NO_TERMINAL, ST_TERMINAL_UNRELEASED, ST_TERMINAL_RELEASED,
    ST_TERMINAL_CONFLICT,
)

_REDERIVE = object()
_MAX_RECOVERY_STEPS = 4
_BINDING_REQUIRED_STRS = ("batch", "intent_sha256", "intent_id", "operation_id", "job_id",
                          "attempt_id", "lease_binding_id", "store_root", "dispatch_root")


def _lease_class(row, binding) -> str:
    """The authority's state for THIS attempt, by exact tuple: ``absent``, ``mismatch``
    (attempt, job or binding id differs), ``reserved``, ``starting``, ``expired``,
    ``cancelled`` (RELEASED without a terminal reference) or ``terminal`` (RELEASED
    with one)."""
    if row is None:
        return "absent"
    if (getattr(row, "attempt_id", None) != binding["attempt_id"]
            or getattr(row, "job_id", None) != _binding_lease_job_id(binding)
            or getattr(row, "binding_id", None) != binding["lease_binding_id"]):
        return "mismatch"
    value = getattr(getattr(row, "state", None), "value", None)
    if value == "released":
        return "terminal" if getattr(row, "terminal_ref", None) else "cancelled"
    if value in ("reserved", "starting", "expired"):
        return value
    return "mismatch"


def _derive_attempt_state(batch_dir: Path, receipt_authority):
    """Classify ONE batch's managed attempt from its durable records. Reads only."""
    batch = batch_dir.name[len("batch-"):]
    facts: dict = {"batch": batch, "batch_dir": batch_dir, "authority": receipt_authority,
                   "root": None, "intent_sha256": None, "binding": None}
    root = _evidence_root_of(receipt_authority)
    if root is None:
        return ST_NO_EVIDENCE_ROOT, facts
    facts["root"] = root
    try:
        binding_path = _batch_file(root, "binding", batch)
    except OSError:
        return ST_BINDING_INVALID, facts            # not a batch name: nothing can bind
    try:
        try:
            intent_raw = _read_exact(batch_dir / _MANAGED_INTENT, 16384)
        except _RecordOversize:
            intent_raw = b""                        # content, not an error: unparseable
        if intent_raw is None:
            return ST_SETTLED_ABSENT, facts
        intent = None
        try:
            intent = json.loads(intent_raw.decode("utf-8"))
        except (ValueError, UnicodeError):
            pass
        if isinstance(intent, dict):
            if _is_sha256_hex(intent.get("request_sha256")):
                facts["intent_sha256"] = intent["request_sha256"]
            if type(intent.get("intent_id")) is str and intent["intent_id"]:
                facts["intent_id"] = intent["intent_id"]
            facts["promises_binding"] = intent.get("binding") is True
        kept = _kept_marker(root, batch, facts.get("intent_sha256"), facts.get("intent_id"))
        if kept is not None:
            facts["kept"] = kept
            return ST_KEPT, facts
        try:
            binding_raw = _read_exact(binding_path, 65536)
        except _RecordOversize:
            binding_raw = b""
        if binding_raw is None:
            if facts.get("intent_id") is None:
                return ST_INTENT_UNREADABLE, facts
            if not facts.get("promises_binding"):
                return ST_INTENT_NO_PROMISE, facts
            return ST_INTENT_UNBOUND, facts
        binding = None
        try:
            binding = json.loads(binding_raw.decode("utf-8"))
        except (ValueError, UnicodeError):
            pass
        facts["binding"] = binding if isinstance(binding, dict) else None
        if not (isinstance(binding, dict)
                and binding.get("schema") == 1
                and binding.get("batch") == batch
                and all(type(binding.get(k)) is str and bool(binding.get(k))
                        for k in _BINDING_REQUIRED_STRS)
                and _is_sha256_hex(binding.get("intent_sha256"))
                and facts["intent_sha256"] is not None
                and binding["intent_sha256"] == facts["intent_sha256"]
                and facts.get("intent_id") is not None
                and binding["intent_id"] == facts["intent_id"]):
            return ST_BINDING_INVALID, facts
        bound_root = _lookup(binding["dispatch_root"])
        pinned_root = _lookup(receipt_authority.dispatch_root)
        if bound_root is None or pinned_root is None or not os.path.samestat(bound_root, pinned_root):
            return ST_BINDING_INVALID, facts
        op_dir = receipt_authority.ops_root / binding["operation_id"]
        facts["op_dir"] = op_dir
        # cycle 15 (gate-6 item 4): the journal recovery decides from is made DURABLE
        # (file and directory fsynced) before it is believed
        j_res = _journal_load_result(op_dir / "journal.jsonl", durable=True)
        if isinstance(j_res, Retryable):
            return ST_LOOKUP_ERROR, facts
        journal_status = "ok" if isinstance(j_res, Verified) else j_res.reason
        rows = j_res.info if isinstance(j_res, Verified) else None
        unresolved_marker = _present(op_dir / "journal.unresolved.json")
        terminal_present = _present(op_dir / _TERMINAL_EVIDENCE)
    except OSError:
        return ST_LOOKUP_ERROR, facts
    try:
        row = receipt_authority.lease_store.get_lease(binding["attempt_id"])
    except Exception as exc:  # noqa: BLE001 - an outage is never "no such lease"
        classified = _classify_recovery_or_verify_error(exc, retryable_reason="authority_unreachable")
        if isinstance(classified, Mismatch):
            return ST_BINDING_INVALID, facts
        return ST_AUTHORITY_UNREACHABLE, facts
    lease = _lease_class(row, binding)
    facts["lease"], facts["lease_row"] = lease, row
    if lease == "mismatch":
        # cycle 15 (gate-6 item 10): another tuple owns this attempt id. Nothing about
        # this attempt may be settled or repaired (no journal mutation): hold
        return (ST_UNOPENED_CONFLICT if "opened" not in
                [r.get("event") for r in (rows or []) if isinstance(r, dict)]
                else ST_OPENED_CONFLICT), facts
    if journal_status == "malformed":
        return ST_JOURNAL_MALFORMED, facts
    rows = rows if journal_status == "ok" else []
    events = [r.get("event") for r in rows if isinstance(r, dict)]
    if "opened" not in events:
        # The dispatcher journals ``opened`` (fsynced) BEFORE any broker launch: no
        # opened row proves nothing was launched for this operation.
        if lease in ("absent", "reserved"):
            return ST_UNOPENED_CANCELLABLE, facts
        if lease in ("cancelled", "expired"):
            return ST_UNOPENED_SETTLED, facts
        return ST_UNOPENED_CONFLICT, facts
    outcome_row = next((r for r in reversed(rows)
                        if isinstance(r, dict) and r.get("event") == "outcome"), None)
    if outcome_row is None:
        if "child_started" in events or "child_exited" in events or unresolved_marker:
            return ST_STARTED, facts
        if lease in ("absent", "reserved", "cancelled"):
            return ST_OPENED_PRE_GRANT, facts
        if lease in ("starting", "expired"):
            return ST_OPENED_GRANTED, facts
        return ST_OPENED_CONFLICT, facts
    body = outcome_row.get("outcome") if isinstance(outcome_row.get("outcome"), dict) else {}
    facts["outcome_row"], facts["outcome_body"] = outcome_row, body
    if body.get("result_status") != "ok" or body.get("exit") != 0:
        return ST_SETTLED_NOT_OK, facts
    if not terminal_present:
        return ST_SETTLED_OK_NO_TERMINAL, facts
    if lease == "starting":
        return ST_TERMINAL_UNRELEASED, facts
    if lease == "terminal":
        return ST_TERMINAL_RELEASED, facts
    return ST_TERMINAL_CONFLICT, facts


# ---- the actions (one per state) ------------------------------------------------------

def _decide(f, outcome, status, detail, state, *, binding=True, record_detail=None):
    _record_recovery_decision(f["root"], f["batch"], f["intent_sha256"],
                              f["binding"] if binding else None, outcome,
                              detail=record_detail, state=state)
    return _RecoveryHold(status, detail, f["batch"])


def _act_hold_pending(state, outcome, detail):
    def act(f):
        if f["root"] is not None:
            try:
                return _decide(f, outcome, "hold:managed-recovery-pending", detail, state)
            except OSError:
                pass
        return _RecoveryHold("hold:managed-recovery-pending", detail, f["batch"])
    return act


def _act_hold_reconcile(state, outcome, detail, *, status="hold:managed-reconciliation",
                        binding=True, record_detail=None):
    def act(f):
        if f["root"] is None:
            return _RecoveryHold(status, detail, f["batch"])
        return _decide(f, outcome, status, detail, state, binding=binding,
                       record_detail=record_detail)
    return act


def _act_none(f):
    return None


def _act_kept(f):
    if f["kept"].startswith(_UNIDENTIFIED_PREFIX):
        # a pre-binding decision for this attempt that names no request: never
        # cleared or settled automatically, and never mistaken for any other hold
        return _decide(f, f"{f['kept']}_kept", "hold:managed-legacy-decision-unidentified",
                       _Fixed("a legacy managed decision cannot be tied to this attempt; "
                              "run: " + RECONCILE_COMMAND.format(batch=f["batch"])),
                       ST_KEPT, binding=False)
    return _decide(f, f"{f['kept']}_kept", "hold:managed-reconciliation",
                   f"a {f['kept']} managed result requires reconciliation", ST_KEPT,
                   binding=False)


def _act_clear(state, outcome):
    """No effect ran (or none can still run): clear intent, binding and markers."""
    def act(f):
        _record_recovery_decision(f["root"], f["batch"], f["intent_sha256"],
                                  f["binding"], outcome, state=state)
        _clear_confirmed_no_effect(f["batch_dir"], f["root"])
        emitted = {"review": "recovered", "outcome": outcome, "batch": f["batch"]}
        if isinstance(f["binding"], dict):
            emitted["operation_id"] = f["binding"]["operation_id"]
        _emit(emitted)
        return None
    return act


def _act_cancel_and_clear(state):
    """A confirmed pre-effect cut whose reservation may still exist (or still ARRIVE):
    cancel it at the authority, and clear ONLY when the cancellation is confirmed
    durable: the readback shows this exact tuple RELEASED without a terminal reference
    (the row itself refuses any later reserve), or the lease is absent and the authority
    ACKNOWLEDGED a committed cancellation tombstone (``ReleaseReceipt.cancelled``), or
    the store commits reservations in-process (no reserve can still be in flight once
    the reserving controller is gone). Anything else keeps every record and holds."""
    def act(f):
        binding, store = f["binding"], f["authority"].lease_store
        try:
            receipt = _cancel_exact_tuple(store, binding)
            if receipt is None:
                # a store that cannot condition the cancel on this exact tuple inside
                # its own transaction is never asked to cancel by attempt id alone
                return _decide(f, "conditional_cancel_unsupported",
                               "hold:managed-recovery-pending",
                               "lease authority cannot cancel this exact tuple", state)
            after = store.get_lease(binding["attempt_id"])
        except Exception as exc:  # noqa: BLE001 - an outage never confirms a cancellation
            classified = _classify_recovery_or_verify_error(exc, retryable_reason="authority_unreachable")
            if isinstance(classified, Mismatch):
                return _decide(f, "malformed_persisted_id", "hold:managed-reconciliation",
                               "malformed persisted id during recovery; reconcile it", state)
            return _decide(f, "authority_unreachable", "hold:managed-recovery-pending",
                           "lease authority unreachable during recovery", state)
        if after is None:
            confirmed = (getattr(receipt, "cancelled", False) is True
                         or getattr(store, "reservations_in_process", False) is True)
        else:
            confirmed = _lease_class(after, binding) == "cancelled"
        if not confirmed:
            return _decide(f, "release_failed", "hold:managed-recovery-pending",
                           "lease release pending during recovery", state)
        return _act_clear(state, "no_effect_cleared")(f)
    return act


def _cancel_exact_tuple(store, binding):
    """Cancel ONLY this attempt's exact (attempt, job, lease binding) tuple, checked
    inside the store's own mutation transaction (cycle 15, gate-6 item 9). Returns the
    store's receipt, or None when the store offers no conditional cancellation (then
    nothing is cancelled)."""
    condition = _tuple_condition(store, binding)
    if not condition:
        return None
    return store.release(binding["attempt_id"], **condition)


def _tuple_condition(store, binding) -> dict:
    """The exact-tuple condition for ``store.release``, when the store checks it
    inside its own mutation transaction; ``{}`` when it cannot."""
    import inspect
    try:
        params = inspect.signature(store.release).parameters
    except (TypeError, ValueError):
        return {}
    if not {"expect_job_id", "expect_binding_id"} <= set(params):
        return {}
    return {"expect_job_id": _binding_lease_job_id(binding),
            "expect_binding_id": binding["lease_binding_id"]}


def _is_claude_recovery(f) -> bool:
    """True when the operation being recovered is a Claude plaintext-verdict invocation."""
    binding = f.get("binding") or {}
    if binding.get("provider") == "anthropic":
        return True
    batch_dir = f.get("batch_dir")
    intent_sha = f.get("intent_sha256")
    if isinstance(batch_dir, Path) and _is_sha256_hex(intent_sha):
        r_res = _read_verified_result(
            batch_dir / "private-evidence" / _route_evidence_name(intent_sha),
            _MANAGED_SERIALIZED_CAP)
        if isinstance(r_res, Verified) and r_res.info is not None:
            try:
                route = json.loads(r_res.info.decode("utf-8"))
                if isinstance(route, dict) and (
                        route.get("adapter_ref") == "consult-claude-v1"
                        or route.get("provider") == "anthropic"):
                    return True
            except (ValueError, UnicodeError):
                pass
    op_dir = f.get("op_dir")
    if isinstance(op_dir, Path):
        j_res = _journal_load_result(op_dir / "journal.jsonl", durable=True)
        if isinstance(j_res, Verified) and j_res.info:
            opened = j_res.info[0]
            if isinstance(opened, dict):
                req = opened.get("requested")
                if isinstance(req, dict) and req.get("provider") == "anthropic":
                    return True
    return False


def _recovery_projects_dir(authority, binding):
    """Where crash recovery reads a Claude session transcript (cycle 23 item 13): the
    controller-pinned ENROLLED directory on the receipt authority; else a directory
    the binding names, only when it lies inside the enrolled evidence root. Never the
    home default: a managed Claude CLI writes its transcripts under the enrolled
    config directory, so the default could only ever miss (or find a foreign file).
    None when neither is bound: the readback is then unreconstructible (fail closed)."""
    pinned = getattr(authority, "claude_projects_dir", None)
    if pinned is not None:
        return Path(pinned)
    named = binding.get("claude_projects_dir") if isinstance(binding, dict) else None
    root = getattr(authority, "dispatch_root", None)
    if (type(named) is str and os.path.isabs(named) and root is not None
            and _path_within(Path(named), Path(root))):
        return Path(named)
    return None


def _transcript_unavailable(exc) -> bool:
    """A transcript read error that does not settle what the transcript IS (EIO,
    EACCES, EMFILE, ESTALE, ...): the evidence is UNAVAILABLE and is retried. Only
    confirmed absence (ENOENT/ENOTDIR on the exact path) is a content fact."""
    return (isinstance(exc, OSError) and not isinstance(exc, _RecordOversize)
            and exc.errno is not None and exc.errno not in _ABSENT_ERRNOS)


def _read_recovery_transcript(session_id, projects_dir) -> str:
    """The single ``<session_id>.jsonl`` under the enrolled projects directory, read
    for crash recovery (cycle 25 item 11). Unlike the forward-path reader, an
    UNAVAILABLE read is not folded into an invalid-transcript hold: it re-raises the
    ``OSError`` (errno kept), which the broker turns into
    ``Hold("evidence_unavailable")`` and appends nothing terminal. Absence, a second
    candidate, an untrusted session id or undecodable bytes raise ``br.BrainHold``
    (invalid: the decoder failure the broker settles)."""
    if type(session_id) is not str or not br._UUID_RE.match(session_id):
        raise br.BrainHold("untrusted_native_attestation", "session id must be a lowercase UUID")
    root = Path(projects_dir)
    hits = []
    try:
        if br._strict_is_dir(root):
            for d in sorted(root.iterdir()):
                cand = d / f"{session_id}.jsonl"
                if br._strict_is_dir(d) and br._strict_is_file(cand):
                    hits.append(cand)
    except OSError as exc:
        if _transcript_unavailable(exc):
            raise
        raise br.BrainHold("untrusted_native_attestation", "transcript lookup failed") from None
    if len(hits) != 1:
        raise br.BrainHold("native_attestation_missing", "brain_route:detail_redacted")
    try:
        return hits[0].read_bytes().decode("utf-8")
    except UnicodeError:
        raise br.BrainHold("untrusted_native_attestation", "brain_route:detail_redacted") from None
    except OSError as exc:
        if _transcript_unavailable(exc):
            raise
        raise br.BrainHold("native_attestation_missing", "brain_route:detail_redacted") from None


def _recovery_dispatcher(f):
    from . import broker_worker_adapter as bwa
    binding = f["binding"]
    readback = None
    if _is_claude_recovery(f):
        session_id = binding.get("session_id") or binding.get("session")
        projects_dir = _recovery_projects_dir(f["authority"], binding)

        def _claude_readback(_data: bytes) -> dict[str, str]:
            if type(session_id) is not str or not session_id or projects_dir is None:
                raise ValueError("claude_session_unreconstructible")
            try:
                text = _read_recovery_transcript(session_id, projects_dir)
            except OSError as exc:
                if _transcript_unavailable(exc):
                    raise                  # UNAVAILABLE: retried, never settled
                raise ValueError("claude_attestation_unreconstructible") from None
            except (br.BrainHold, ValueError, TypeError):
                raise ValueError("claude_attestation_unreconstructible") from None
            try:
                att = br.parse_native_attestation(br.claude_attestation_from_jsonl(text))
            except (br.BrainHold, ValueError, TypeError):
                raise ValueError("claude_attestation_unreconstructible") from None
            return {"model": att.model, "provider": "anthropic", "effort": att.effort}

        readback = _claude_readback
    return bwa.Dispatcher.for_recovery(f["authority"].dispatch_root,
                                       broker_root=binding.get("broker_root") or None,
                                       readback=readback)


# Dispatcher construction refusals that are a STORAGE condition of the evidence root
# (it could not be looked up, or its ops directory could not be made durable), not a
# configuration fact: they are retried as pending recovery.
_DISPATCHER_STORAGE_HOLDS = frozenset({"missing_evidence_root", "evidence_root_unsynced"})


def _dispatcher_storage_error(exc) -> bool:
    if isinstance(exc, OSError):
        return True
    return getattr(exc, "code", None) in _DISPATCHER_STORAGE_HOLDS


def _act_settle(state):
    """Converge the operation's journal to an outcome through the dispatcher (never
    spawning, never signalling), passing the authority's state for this attempt so a
    cut between the grant and ``child_started`` is classified (live child, ambiguous
    launch, or a confirmed pre-grant cut). Then derive again."""
    def act(f):
        from . import broker_worker_adapter as bwa
        from . import review_jobs as jobs
        binding = f["binding"]
        try:
            store_path = Path(binding["store_root"])
            job_store = jobs.Store(store_path) if _is_dir_strict(store_path) else None
        except OSError:
            return _decide(f, "lookup_error", "hold:managed-recovery-pending",
                           "managed recovery lookup failed", state, record_detail="job_store")
        except jobs.Hold:
            # an unsafe job store is a configuration fact: held for reconciliation,
            # never an exception that ends the tick without a decision (item 4 sweep)
            return _decide(f, "job_store_unsafe", "hold:managed-reconciliation",
                           "managed job store refused during recovery", state,
                           record_detail="job_store")
        try:
            dispatcher = _recovery_dispatcher(f)
        except (bwa.Hold, OSError) as exc:
            if _dispatcher_storage_error(exc):
                # cycle 25 item 4: a transient storage error building the dispatcher
                # is PENDING recovery (nonzero, the tick ends before any outbox
                # check), never a deferred reconciliation a noop could mask
                return _decide(f, "dispatcher_storage_error", "hold:managed-recovery-pending",
                               "recovery dispatcher storage unavailable", state)
            return _decide(f, "dispatcher_unavailable", "hold:managed-reconciliation",
                           "recovery dispatcher unavailable", state)
        authority_state = {"absent": "absent", "reserved": "reserved",
                           "cancelled": "cancelled", "starting": "starting",
                           "expired": "expired"}.get(f.get("lease"))
        if authority_state is None:
            # never let the dispatcher take its unmanaged path: without an explicit
            # managed authority state for THIS tuple nothing is settled (item 10)
            return _decide(f, "reconciliation_required", "hold:managed-reconciliation",
                           "managed lease identity unconfirmed during recovery", state,
                           record_detail="lease_identity_unconfirmed")
        try:
            dispatcher.recover(binding["operation_id"], wait_timeout=1, store=job_store,
                               authority_state=authority_state)
        except bwa.Hold as held:
            if held.code == "pre_grant_cut":
                return _act_cancel_and_clear(state)(f)
            if held.code == "evidence_unavailable":
                # cycle 25 item 11: unavailable evidence (a transcript or capture that
                # could not be read) is retried; nothing terminal was appended
                return _decide(f, "evidence_unavailable", "hold:managed-recovery-pending",
                               "managed recovery evidence unavailable", state,
                               record_detail="evidence_unavailable")
            if held.code in ("launch_effect_unresolved", "unknown_operation"):
                return _decide(f, "reconciliation_required", "hold:managed-reconciliation",
                               "managed launch requires reconciliation", state,
                               record_detail=held.code)
            return _decide(f, "settlement_pending", "hold:managed-recovery-pending",
                           "managed recovery settlement pending", state,
                           record_detail=held.code)
        return _REDERIVE
    return act


_SETTLED_STATUSES = frozenset({"not_accepted", "unresolved", "failed", "crashed"})


def _settled_code(body) -> str:
    """A FIXED code for a settled journal outcome: the journal's own text never
    reaches output or the ledger. A schema-invalid outcome (unknown status, a
    non-integer exit, an "ok" with a failing exit) is ``invalid_outcome``."""
    if not isinstance(body, dict):
        return "invalid_outcome"
    status, code = body.get("result_status"), body.get("exit")
    if code is not None and (type(code) is not int or isinstance(code, bool)):
        return "invalid_outcome"
    if status in _SETTLED_STATUSES:
        return status
    if status == "ok":
        return "ok_failed_exit"
    return "invalid_outcome"


def _act_settled_not_ok(f):
    """A crashed or non-successful attempt: settled in the journal, its failure counted
    ONCE for the retry policy, and PRESERVED (decision marker + intent + binding) until
    an operator reconciles it with its lease. Never cleared as "recovered"."""
    status = _settled_code(f["outcome_body"])
    # the EXACT outcome that classified this state is re-read durably and must still
    # be the journal's last outcome before anything settled is persisted or reported
    j_res = _journal_load_result(f["op_dir"] / "journal.jsonl", durable=True)
    if isinstance(j_res, Retryable):
        return _act_hold_pending(ST_SETTLED_NOT_OK, "lookup_error",
                                 "managed journal could not be synced")(f)
    if isinstance(j_res, Mismatch):
        return _REDERIVE
    rows_now = j_res.info
    last = next((r for r in reversed(rows_now or [])
                 if isinstance(r, dict) and r.get("event") == "outcome"), None)
    if last != f["outcome_row"]:
        return _REDERIVE
    try:
        _persist_kept(f["root"], "unresolved", f["batch"], f["intent_sha256"],
                      intent_id=f.get("intent_id"), attempt_id=f["binding"].get("attempt_id"))
    except OSError:
        return _decide(f, "unresolved_unpersisted", "hold:managed-reconciliation",
                       "managed attempt unresolved; decision not persisted", ST_SETTLED_NOT_OK)
    record_failure("managed-crash-unresolved", f["batch"])
    _record_recovery_decision(f["root"], f["batch"], f["intent_sha256"], f["binding"],
                              f"settled_{status}_kept", state=ST_SETTLED_NOT_OK)
    _emit({"review": "recovered", "outcome": f"settled_{status}",
           "batch": f["batch"], "operation_id": f["binding"]["operation_id"]})
    return _RecoveryHold("hold:managed-reconciliation",
                         "an unresolved managed attempt requires reconciliation", f["batch"])


def _verified_terminal(f, state):
    """Re-derive the terminal record from durable evidence through THE evidence barrier
    and the pinned receipt authority. ``(term, None)`` or ``(None, hold)``."""
    from . import review_jobs as jobs
    binding, authority = f["binding"], f["authority"]
    body, outcome_row = f["outcome_body"], f["outcome_row"]
    recovery_binding = {
        **binding,
        "returncode": body.get("exit"),
        "evidence_dir": body.get("evidence_directory"),
        "journal_digest": jobs.digest(outcome_row),
        "ops_root": str(authority.ops_root),
        "dispatch_root": str(authority.dispatch_root),
    }
    det_res = _verify_attempt_evidence(
        STATE, recovery_binding,
        require=("exit", "captures", "outcome", "native_attested",
                 "terminal_digest", "terminal_file"))
    if isinstance(det_res, Retryable):
        return None, _act_hold_pending(
            state, "evidence_unreadable",
            "managed terminal evidence unreadable during recovery")(f)
    if isinstance(det_res, Mismatch) or not isinstance(det_res.info, dict):
        return None, _decide(f, "terminal_evidence_mismatch", "hold:managed-reconciliation",
                             "managed terminal verification failed during recovery", state)
    det = det_res.info
    f["verified_det"] = det
    payload, native_attested = det["payload"], det["native_attested"]
    terminal_digest = det["terminal_digest"]
    term = ManagedTerminalReceipt(
        terminal_digest=terminal_digest,
        journal_digest=payload.get("journal_digest", ""),
        invocation_sha256=payload.get("invocation_sha256", ""),
        child_exit_sha256=payload.get("child_exit_sha256", ""),
        start_receipt_sha256=payload.get("start_receipt_sha256", ""),
        job_id=binding["job_id"], attempt_id=binding["attempt_id"],
        operation_id=binding["operation_id"],
        lease_state="pending", lease_terminal_ref=terminal_digest,
        lease_job_id=_binding_lease_job_id(binding),
    )
    ver_res = authority.verify_for_recovery_result(
        term, request_digest=binding["intent_sha256"],
        stdout=det["verified_info"]["raw_stdout"], returncode=payload.get("exit_code"),
        session=native_attested.get("session"), account_id=native_attested.get("account_id"),
        host_id=native_attested.get("host_id"),
        attestation_sha256=native_attested.get("attestation_sha256"),
        allow_released=True)
    if isinstance(ver_res, Retryable):
        return None, _act_hold_pending(
            state, "evidence_unreadable",
            "managed terminal evidence unreadable during recovery")(f)
    if isinstance(ver_res, Mismatch):
        return None, _decide(f, "terminal_unverified", "hold:managed-terminal-unverified",
                             "terminal evidence failed recovery verification", state)
    return term, None


def _act_release_terminal(f):
    """TERMINAL_UNRELEASED: verify, then release the lease with the journalled terminal
    reference and read the authority row back; derive again (-> TERMINAL_RELEASED)."""
    from . import broker_worker_adapter as bwa
    from .auth_lease_authority import LeaseAuthorityUnavailable
    term, held = _verified_terminal(f, ST_TERMINAL_UNRELEASED)
    if held is not None:
        return held
    binding, store = f["binding"], f["authority"].lease_store
    try:
        _recovery_dispatcher(f).confirm_durable(binding["operation_id"])
        extra = ({"terminal_evidence": {
            "attempt_id": binding["attempt_id"], "job_id": _binding_lease_job_id(binding),
            "binding_id": binding["lease_binding_id"],
            "terminal_digest": term.terminal_digest}}
            if getattr(store, "accepts_terminal_evidence", False) else {})
        extra.update(_tuple_condition(store, binding))     # cycle 15 class sweep (item 9)
        rel = store.release(binding["attempt_id"], terminal_ref=term.terminal_digest, **extra)
        durable = store.get_lease(binding["attempt_id"])
    except (LeaseAuthorityUnavailable, OSError, bwa.Hold):
        return _decide(f, "authority_unreachable", "hold:managed-recovery-pending",
                       "lease authority unreachable during release", ST_TERMINAL_UNRELEASED)
    if (not getattr(rel, "ok", False) or _lease_class(durable, binding) != "terminal"
            or durable.terminal_ref != term.terminal_digest):
        return _decide(f, "release_failed", "hold:managed-lease-unreleased",
                       "recovery lease release failed", ST_TERMINAL_UNRELEASED)
    f["released_now"] = True
    return _REDERIVE


def _act_finish_terminal(f):
    """TERMINAL_RELEASED: verify (the lease's terminal reference must be the journalled
    digest), then clear only for a durable, verified, binding-exact acceptance."""
    term, held = _verified_terminal(f, ST_TERMINAL_RELEASED)
    if held is not None:
        return held
    if f["lease_row"].terminal_ref != term.terminal_digest:
        return _decide(f, "terminal_unverified", "hold:managed-terminal-unverified",
                       "terminal evidence failed recovery verification", ST_TERMINAL_RELEASED)
    outcome = "terminal_released" if f.get("released_now") else "terminal_already_released"
    return _finish_terminal(f["batch_dir"], f["root"], f["batch"], f["intent_sha256"],
                            f["binding"], f["binding"]["operation_id"], outcome,
                            state=ST_TERMINAL_RELEASED, receipt_authority=f["authority"],
                            terminal_digest=term.terminal_digest,
                            resume=lambda: _resume_publication(f, term))


_RECOVERY_ACTIONS = {
    ST_LOOKUP_ERROR: _act_hold_pending(ST_LOOKUP_ERROR, "lookup_error",
                                       "managed recovery lookup failed"),
    ST_NO_EVIDENCE_ROOT: _act_hold_reconcile(
        ST_NO_EVIDENCE_ROOT, "reconciliation_required",
        "existing managed intent requires reconciliation"),
    ST_SETTLED_ABSENT: _act_none,
    ST_KEPT: _act_kept,
    ST_INTENT_UNREADABLE: _act_hold_reconcile(
        ST_INTENT_UNREADABLE, "binding_invalid", "managed recovery binding invalid",
        status="hold:binding_invalid", binding=False),
    ST_INTENT_NO_PROMISE: _act_hold_reconcile(
        ST_INTENT_NO_PROMISE, "reconciliation_required",
        "existing managed intent requires reconciliation", binding=False,
        record_detail="runner_writes_no_binding"),
    # The runner writes the binding durably BEFORE any launch: an intent whose
    # binding is confirmed absent proves that no effect ran.
    ST_INTENT_UNBOUND: _act_clear(ST_INTENT_UNBOUND, "intent_without_binding_cleared"),
    ST_BINDING_INVALID: _act_hold_reconcile(
        ST_BINDING_INVALID, "binding_invalid", "managed recovery binding invalid"),
    ST_AUTHORITY_UNREACHABLE: _act_hold_pending(
        ST_AUTHORITY_UNREACHABLE, "authority_unreachable",
        "lease authority unreachable during recovery"),
    ST_UNOPENED_CANCELLABLE: _act_cancel_and_clear(ST_UNOPENED_CANCELLABLE),
    # A RELEASED-without-reference or EXPIRED row is itself a tombstone (no reserve
    # recreates it), and no journal proves no launch: nothing can still run.
    ST_UNOPENED_SETTLED: _act_clear(ST_UNOPENED_SETTLED, "no_effect_cleared"),
    ST_UNOPENED_CONFLICT: lambda f: _decide(
        f, "lease_tuple_mismatch" if f["lease"] == "mismatch" else "reconciliation_required",
        "hold:managed-reconciliation",
        "lease tuple mismatch during recovery" if f["lease"] == "mismatch"
        else "managed lease state requires reconciliation",
        ST_UNOPENED_CONFLICT,
        record_detail=None if f["lease"] == "mismatch" else {
            "starting": "starting_without_journal",
            "terminal": "terminal_release_without_journal",
        }.get(f["lease"], f["lease"])),
    ST_JOURNAL_MALFORMED: _act_settle(ST_JOURNAL_MALFORMED),
    # The barrier executes only after the grant byte, which is written only after the
    # authority committed STARTING; a lease that never left RESERVED proves no grant.
    ST_OPENED_PRE_GRANT: _act_cancel_and_clear(ST_OPENED_PRE_GRANT),
    ST_OPENED_GRANTED: _act_settle(ST_OPENED_GRANTED),
    ST_OPENED_CONFLICT: _act_hold_reconcile(
        ST_OPENED_CONFLICT, "reconciliation_required",
        "managed lease state requires reconciliation", record_detail="opened_lease_conflict"),
    ST_STARTED: _act_settle(ST_STARTED),
    ST_SETTLED_NOT_OK: _act_settled_not_ok,
    ST_SETTLED_OK_NO_TERMINAL: _act_hold_reconcile(
        ST_SETTLED_OK_NO_TERMINAL, "reconciliation_required",
        "missing terminal evidence requires reconciliation",
        record_detail="missing_terminal_evidence"),
    ST_TERMINAL_UNRELEASED: _act_release_terminal,
    ST_TERMINAL_RELEASED: _act_finish_terminal,
    ST_TERMINAL_CONFLICT: _act_hold_reconcile(
        ST_TERMINAL_CONFLICT, "terminal_unverified",
        "terminal evidence failed recovery verification",
        status="hold:managed-terminal-unverified", record_detail="terminal_lease_conflict"),
}
assert set(_RECOVERY_ACTIONS) == set(ATTEMPT_STATES)


def _recover_one_managed_intent(batch_dir: Path, receipt_authority: ManagedReceiptAuthority):
    """Settle ONE stale intent: derive its state from durable records, run that
    state's ONE action, and derive again only after an action that advanced the
    records. ``None``: settled and cleared, the tick goes on; a ``_RecoveryHold``
    otherwise. A storage error inside an action keeps every record and holds."""
    carried: dict = {}
    for _ in range(_MAX_RECOVERY_STEPS):
        state, facts = _derive_attempt_state(batch_dir, receipt_authority)
        facts.update(carried)
        try:
            result = _RECOVERY_ACTIONS[state](facts)
        except OSError:
            return _act_hold_pending(state, "action_storage_error",
                                     "managed recovery storage failure")(facts)
        if result is not _REDERIVE:
            return result
        carried = {k: facts[k] for k in ("released_now",) if k in facts}
    return _RecoveryHold("hold:managed-recovery-pending",
                         "managed recovery did not converge", batch_dir.name[len("batch-"):])


def _pending_managed_intents_present() -> bool:
    """True when any batch holds a managed intent (strict: a lookup error raises)."""
    if not _is_dir_strict(REVIEWS):
        return False
    for name in sorted(os.listdir(REVIEWS)):
        entry = REVIEWS / name
        if (name.startswith("batch-") and _is_dir_strict(entry)
                and _present(entry / _MANAGED_INTENT)):
            return True
    return False


def _recover_pending_managed_intents(receipt_authority: ManagedReceiptAuthority):
    """Settle every stale managed intent from its binding, before any new work.
    Returns ``(rc, deferred)``: ``rc`` is an exit code when the tick must end on a
    pending recovery, else None; ``deferred`` maps a batch to the reconciliation hold
    its own next dispatch must report. Recovery never stands in for the review the
    tick was asked to do: a settled intent is cleared and the tick goes on.

    Every lookup is strict: an error while sweeping orphans or listing batches is not
    "nothing to recover" — every record is preserved and the tick holds."""
    deferred = {}
    root = _evidence_root_of(receipt_authority)
    try:
        if root is not None:
            _sweep_orphan_records(root)       # finish any cleanup a crash interrupted
            _finish_pending_reconciles(root)     # an interrupted operator reconcile
            try:
                _format_cutover(receipt_authority)   # once: bind legacy facts positively
            except _CutoverIncomplete as incomplete:
                # names the file (relative to the evidence root) and the error class,
                # so an operator can repair it; nothing else of the error is emitted
                return _hold_exit("hold:managed-format-cutover-pending", _Fixed(
                    f"format cutover incomplete: {incomplete.where} ({incomplete.error});"
                    " repair: restore that file from the evidence snapshot, or move it"
                    f" aside to {incomplete.where}.corrupt (a moved-aside journal is not"
                    " legacy, a moved-aside marker is no decision); retried next tick")), deferred
        if not _is_dir_strict(REVIEWS):
            return None, deferred
        batches = []
        for name in sorted(os.listdir(REVIEWS)):
            entry = REVIEWS / name
            if (name.startswith("batch-") and _is_dir_strict(entry)
                    and _present(entry / _MANAGED_INTENT)):
                batches.append(entry)
    except OSError:
        return _hold_exit("hold:managed-recovery-pending",
                          _Fixed("managed recovery lookup failed")), deferred
    for entry in batches:
        held = _recover_one_managed_intent(entry, receipt_authority)
        if held is None:
            continue
        if held.pending:
            return _hold_exit(*held), deferred
        deferred[held[2]] = held
    return None, deferred


def _persist_refusal(runner, receipt_authority, batch, intent_sha256, intent_id=None) -> bool:
    """Make a refusal durable BEFORE it is reported: True when it is recorded (or the
    runner makes no binding, so recovery would hold its intent anyway), False when
    it could not be made durable."""
    if type(runner) is ManagedHoldRunner or getattr(runner, "writes_managed_binding", False) is not True:
        return True
    root = _evidence_root_of(receipt_authority)
    if root is None:
        return False
    try:
        binding = _read_exact(_batch_file(root, "binding", batch), 65536)
        attempt = None
        if binding is not None:
            try:
                attempt = json.loads(binding.decode("utf-8")).get("attempt_id")
            except (ValueError, UnicodeError, AttributeError):
                attempt = None
        if intent_id is None:
            # the refusal binds to the intent ON DISK for this batch (the caller may
            # hold a request object that predates the intent id)
            raw_intent = _read_exact(REVIEWS / f"batch-{batch}" / _MANAGED_INTENT, 65536)
            try:
                intent_id = (json.loads(raw_intent.decode("utf-8")).get("intent_id")
                             if raw_intent is not None else None)
            except (ValueError, UnicodeError, AttributeError):
                intent_id = None
        _persist_kept(root, "refused", batch, intent_sha256, intent_id=intent_id,
                      attempt_id=attempt)
    except OSError:
        return False
    return True


def _refusal_unpersisted(batch):
    """The named hold when a refusal could not be recorded durably: the intent is
    kept, never cleared."""
    return _hold_exit("hold:managed-refusal-unpersisted",
                      "a refused managed result could not be recorded", batch)


def _publish_intent(batch_dir: Path, payload: bytes) -> None:
    """Publish the batch's managed intent ATOMICALLY and without replacing one.

    The complete bytes are written by an exclusive create of a file that already
    carries the intent's name, inside a private (0700) staging directory of the batch
    directory, and fsynced; the staged file is then hard-linked to the intent name
    (``link`` never replaces: an existing intent raises ``FileExistsError``), the
    staging entry is removed and the batch directory and its parent are fsynced. A
    crash or short write at any point leaves either NO intent (only an ignorable
    staging entry, swept by the next publish) or the complete one, never an empty or
    torn intent; a failure of the write itself is a failure of the intent write."""
    dfd = os.open(batch_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | _O_CLOEXEC)
    try:
        for stale in os.listdir(dfd):                  # staging a crash left behind
            if stale.startswith(f".{_MANAGED_INTENT}.") and stale.endswith(".tmp"):
                _remove_intent_staging(dfd, stale)
        stage = f".{_MANAGED_INTENT}.{secrets.token_hex(8)}.tmp"
        try:
            durable_fs.mkdir_durable_at(dfd, stage)
            stage_fd = os.open(stage, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | _O_CLOEXEC, dir_fd=dfd)
            try:
                durable_fs.write_exclusive_durable_at(stage_fd, _MANAGED_INTENT, payload)
            finally:
                os.close(stage_fd)
            durable_fs.link_noreplace_at(dfd, f"{stage}/{_MANAGED_INTENT}", _MANAGED_INTENT)
        finally:
            _remove_intent_staging(dfd, stage)
        os.fsync(dfd)
    finally:
        os.close(dfd)
    _sync_dir_path(batch_dir)
    _sync_dir_path(batch_dir.parent)


def _remove_intent_staging(dfd: int, name: str) -> None:
    """Remove one intent staging entry (a staging directory holding at most the staged
    intent, or a legacy temp file). Only confirmed absence is ignored."""
    durable_fs.remove_staging_at(dfd, name)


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
            _publish_intent(request.batch_dir, payload)
            # the request's route, durable BEFORE any effect: verdict.json's route is
            # re-derived from these bytes (checked against the verified record's
            # route_sha256), never taken from a served file
            _write_private_evidence(_held_review_dir(request.batch_dir),
                                    _route_evidence_name(request.digest),
                                    request.route.decode("utf-8"))
        except (OSError, UnicodeError):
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
                    _clear_pre_effect(request.batch_dir, root)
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
    try:
        # verdict.md must be EXACTLY the attested output bytes (its digest is checked
        # against the verified terminal record), so no lossy decoding is allowed
        result.stdout.decode("utf-8")
    except UnicodeDecodeError:
        return refuse("hold:managed-output-unverified",
                      "managed output is not UTF-8", request.batch)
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
    if not isinstance(receipt_authority, ManagedReceiptAuthority) or receipt_authority is runner:
        return refuse("hold:managed-terminal-unverified",
                      "terminal receipt not bound to the pinned journal and lease", request.batch)
    # cycle 25 item 10: what the released attempt returned is durable (private) BEFORE
    # any post-release check can hold retryably, so recovery resumes verification and
    # publication of THIS attempt instead of settling it as never accepted
    if getattr(runner, "writes_managed_binding", False) is True:
        try:
            _write_released_record(request, selection, result, intent_id)
        except (OSError, UnicodeError, ValueError, TypeError, KeyError):
            # best effort: without it a later retryable hold settles as before
            # (released, never accepted, kept for reconciliation); the forward path
            # itself does not depend on it
            pass
    # cycle 23 item 12: a transient read or authority error is Retryable (hold pending,
    # intent and binding kept, NOTHING refused); a refusal is persisted only after the
    # same Mismatch is confirmed by a second, independent verification.
    pin_res = _confirmed_result(lambda: receipt_authority.verify_typed(
        term, request_digest=request.digest, stdout=result.stdout,
        returncode=result.returncode, native=receipt))
    if isinstance(pin_res, Retryable):
        return None, None, _hold_exit("hold:managed-recovery-pending",
                                      "terminal receipt verification pending", request.batch)
    if not isinstance(pin_res, Verified):
        return refuse("hold:managed-terminal-unverified",
                                     "terminal receipt not bound to the pinned journal and lease", request.batch)
    # The verified session is carried into the batch's route record, binding the
    # batch to the native session the runner matched to this launched invocation.
    native = {"session": receipt.session, "source": att.source, "model": att.model, "effort": att.effort,
              "_terminal_receipt": term, "_intent_id": intent_id or None}
    return result.stdout.decode("utf-8", errors="replace"), native, None


def _route_record(selection, revision, native):
    """The marker's route record: the selected route's public fields and the
    attested native facts (no session text, only its digest)."""
    return {"profile_ref": selection["profile_ref"],
            "harness": selection["harness"],
            "adapter_ref": selection["adapter_ref"],
            "model": selection["model"],
            "effort": selection["native_effort"],
            "host_id": selection["host_id"],
            "skipped": selection["skipped"],
            "digest": selection["digest"],
            "revision": revision,
            "native": native}


def _released_record_name(request_sha256: str) -> str:
    """The batch's private record of the RESULT a runner returned for request
    ``request_sha256`` (cycle 25 item 10)."""
    return f"released-{request_sha256}.json"


_RELEASED_RECORD_CAP = _MANAGED_OUTPUT_CAP * 2 + 65536


def _write_released_record(request, selection, result, intent_id) -> None:
    """Durably record, in the batch's private evidence, what a released attempt
    RETURNED (exact output bytes, native session and attestation, the route record
    and the request's basis digests) BEFORE any post-release check can hold. A
    retryable hold after this point is resumed by recovery from this record, which
    believes it only where the VERIFIED terminal evidence agrees (the output digest
    and the session), and publishes through the same builder and verifier as the
    forward path. Raises OSError/ValueError when it cannot be written."""
    route = json.loads(request.route.decode("utf-8"))
    payload = {
        "schema": 1, "request_sha256": request.digest, "intent_id": intent_id or None,
        "batch": request.batch, "outbox_sha256": request.outbox_sha256,
        "snapshot_sha256": request.snapshot_sha256,
        "stdout_b64": base64.b64encode(result.stdout).decode("ascii"),
        "session": result.native.session,
        "attestation": {"source": result.native.attestation.source,
                        "model": result.native.attestation.model,
                        "effort": result.native.attestation.effort},
        "route_record": _route_record(selection, route.get("revision"), None),
    }
    _write_private_evidence(_held_review_dir(request.batch_dir),
                            _released_record_name(request.digest),
                            json.dumps(payload, sort_keys=True) + "\n")


def _build_managed_publication(*, batch, digest, outbox_sha256, ids, verdicts, counts,
                               route_record, route_text, acceptance, verified_term,
                               raw_native_session, stdout, attempt_id, review_dir):
    """THE managed publication (forward path and recovery resume alike): the
    canonical verdict.json, the attempt artifacts and the marker payload naming them.
    Returns ``(marker_payload, [(artifact name, text), ...])`` in write order."""
    verdict_json = _canonical_verdict_json(
        batch, digest, outbox_sha256, ids, verdicts, counts, json.loads(route_text))
    artifacts = {"attempt_id": attempt_id, "version": ARTIFACTS_VERSION}
    files = []
    if raw_native_session is not None:
        native_sess_text = json.dumps({"session": raw_native_session}) + "\n"
        artifacts["native_session_sha256"] = hashlib.sha256(
            native_sess_text.encode("utf-8")).hexdigest()
        files.append(("native-session.json", native_sess_text))
    artifacts["verdict_md_sha256"] = hashlib.sha256(stdout.encode("utf-8")).hexdigest()
    artifacts["verdict_json_sha256"] = hashlib.sha256(verdict_json.encode("utf-8")).hexdigest()
    files.append(("verdict.md", stdout))
    files.append(("verdict.json", verdict_json))
    marker_payload = {
        "protocol": REVIEW_PROTOCOL, "batch": batch,
        "snapshot_sha256": digest, "outbox_sha256": outbox_sha256,
        "proposal_ids": ids, "counts": counts, "route": route_record,
        "status": "advisory-ok",
        **({"acceptance": acceptance} if acceptance is not None else {}),
        **({"lease_job_id": verified_term.lease_job_id}
           if verified_term is not None and getattr(verified_term, "lease_job_id", None) is not None else {}),
        "attempt_id": attempt_id, "artifacts": artifacts,
        "advisory_note": "brain-pair triage only — NOT independent "
                         "worker-completion acceptance, NOT a "
                         "completion receipt, no repairs executed",
        "dispatched_at": _now(), "review_dir": review_dir,
    }
    return marker_payload, files


def _publication_oversize(marker_payload, files) -> bool:
    items = [text.encode("utf-8") for _name, text in files]
    items.append((json.dumps(marker_payload, indent=1) + "\n").encode("utf-8"))
    return any(len(item) > _MANAGED_SERIALIZED_CAP for item in items)


_PRIOR_MARKER_NAME = "prior-marker.json"


def _preserve_prior_marker(wdir) -> None:
    """Cycle 25 item 1: BEFORE a managed marker replaces the current one, keep the
    current ACCEPTED marker's exact bytes in this batch's private evidence, so a
    retraction of the candidate restores the prior acceptance instead of discarding
    it. Raises OSError when the current marker cannot be read or the record written
    (the caller holds before any rename)."""
    prev = _read_exact(MARKER, _MANAGED_SERIALIZED_CAP)
    prior = None
    if prev is not None:
        try:
            parsed = json.loads(prev.decode("utf-8"))
        except (ValueError, UnicodeError):
            parsed = None
        if isinstance(parsed, dict) and parsed.get("status") == "advisory-ok":
            prior = prev.decode("utf-8")
    _write_private_evidence(wdir, _PRIOR_MARKER_NAME,
                            json.dumps({"schema": 1, "prior": prior}) + "\n")


def _write_publication_artifacts(wdir, attempt_id, files) -> None:
    """Write the attempt artifacts. An artifact that already exists (a resumed
    publication after a crash) is accepted only when it is byte-identical."""
    for name, text in files:
        try:
            _write_private_attempt_artifact(wdir, attempt_id, name, text)
        except FileExistsError:
            existing = _read_exact(Path(wdir) / "private-evidence" / "attempts" / attempt_id / name,
                                   _MANAGED_SERIALIZED_CAP, durable=True)
            if existing != text.encode("utf-8"):
                raise _ArtifactConflict(errno.EEXIST, "attempt artifact differs") from None


class _ArtifactConflict(OSError):
    """An attempt artifact already exists with different bytes: a content fact."""


def _write_evidence(path, text, managed):
    """Raw reviewer output: private durable evidence in a managed run (inside the
    batch's private-evidence directory), a plain write otherwise."""
    if managed:
        _write_private_evidence(path.parent, path.name, text)
    else:
        durable_fs.publish_atomic(path, text)


OUTBOX_LOCK_NAME = "outbox.lock"        # shared with composer.py's outbox writer
_OUTBOX_WAIT_S = 10.0
_HELD_OUTBOX_LOCKS: list = []

# Cycle 25 items 2 and 8 — THE MANAGED BASIS IS A SNAPSHOT OF THE MINERS' OUTBOX,
# HELD IN MEMORY, AND ACCEPTANCE RE-CHECKS THE MINERS' OUTBOX ITSELF.
# The cycle-23 managed-generation mirror (``managed-outbox.jsonl`` beside the outbox)
# is retired: it wrote a second full copy of private proposals outside verified
# private evidence storage, and fencing only that copy let the miner update its real
# outbox during review unnoticed (frozen scenario E4). Now:
#   * at its start a managed run reads ``outbox.jsonl`` ONCE under the outbox writer
#     lock; those bytes (never a file copy) are parsed and digested, and the only
#     durable copy of the proposals is the batch snapshot written under the verified
#     private review ancestry;
#   * every later basis check (the post-review check, which takes the writer lock and
#     holds it until the dispatch ends, and the final fence right before the marker
#     is written) re-reads the REAL ``outbox.jsonl`` and holds ``stale-basis`` when it
#     differs from the snapshot. A lock-aware miner cannot write between the final
#     check and the acceptance commit (it waits on the lock); a legacy, unlocked
#     append before the final fence is DETECTED by it; one after the commit belongs to
#     the next batch, and downstream consumers bind the accepted basis (cycle 24).
#   * a mirror an earlier build left behind is removed under the writer lock.
# The launcher probe, installed-bytes pin and /proc scan remain defence in depth.
MANAGED_OUTBOX_NAME = "managed-outbox.jsonl"      # the RETIRED mirror (removed if found)


def _retired_mirror_path() -> Path:
    return OUTBOX.parent / MANAGED_OUTBOX_NAME


def _snapshot_managed_basis():
    """Under the outbox writer lock, read the miners' outbox ONCE (strictly: a lookup
    error is never "absent") and remove a retired mirror copy, then release the lock.
    Returns ``(bytes | None, None)`` or ``(None, (hold status, fixed reason))``."""
    try:
        if not _HELD_OUTBOX_LOCKS and not _lock_outbox_writers(storage_errors=True):
            return None, ("hold:outbox-busy", "outbox writer lock unavailable")
    except OSError:
        return None, ("hold:storage-failure", "outbox writer lock not durable")
    try:
        try:
            source = (None if _lookup(OUTBOX, follow=True) is None
                      else _read_exact(OUTBOX, 1 << 30))
        except OSError:
            return None, ("hold:outbox-unreadable", "outbox lookup failed")
        try:
            if _lookup(_retired_mirror_path()) is not None:
                durable_fs.unlink_durable(_retired_mirror_path())
        except OSError:
            return None, ("hold:storage-failure", "retired outbox mirror not removed")
    finally:
        _release_outbox_writers()
    return source, None


def _outbox_differs(expected: str) -> bool:
    """True when the miners' REAL outbox no longer has the snapshot's digest (absent
    included). A read error raises: the caller holds it as a storage failure."""
    current = _read_exact(OUTBOX, 1 << 30)
    return current is None or hashlib.sha256(current).hexdigest() != expected


def _lock_outbox_writers(*, storage_errors=False) -> bool:
    """Take the outbox-writer lock (bounded wait); held until ``_dispatch`` ends.
    ``storage_errors=True`` raises an open or sync error instead of reporting it as
    a busy lock (the caller names it a storage failure)."""
    try:
        fd = durable_fs.open_fd_lock(STATE / OUTBOX_LOCK_NAME,
                     os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | _O_CLOEXEC, 0o600)
    except OSError:
        if storage_errors:
            raise
        return False
    try:
        _fsync_directory(STATE)
    except BaseException:
        # cycle 25 item 15: the descriptor is ours until it is appended to the held
        # list; every failure before that closes it
        os.close(fd)
        if storage_errors:
            raise
        return False
    deadline = time.monotonic() + _OUTBOX_WAIT_S
    try:
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    os.close(fd)
                    return False
                time.sleep(0.02)
                continue
            except OSError:
                os.close(fd)
                return False
            _HELD_OUTBOX_LOCKS.append(fd)
            return True
    except BaseException:
        # an interrupt while waiting: the descriptor never reached the held list
        if fd not in _HELD_OUTBOX_LOCKS:
            try:
                os.close(fd)
            except OSError:
                pass
        raise


def _release_outbox_writers() -> None:
    while _HELD_OUTBOX_LOCKS:
        os.close(_HELD_OUTBOX_LOCKS.pop())


def _systemd_user_unit_linked() -> bool:
    """Fallback when no user D-Bus session is present: check user systemd wants links."""
    home = Path(os.environ.get("HOME") or Path.home())
    user_dir = home / ".config" / "systemd" / "user"
    for wants in ("timers.target.wants", "default.target.wants", "multi-user.target.wants"):
        for unit in (LEGACY_TIMER_UNIT, "composer-tick.service"):
            try:
                if _present(user_dir / wants / unit):
                    return True
            except OSError:
                return True
    return False


_SYSTEMCTL_NOT_FOUND_ERR_RE = re.compile(
    r"(?:unit [^\n]+ could not be found\.|failed to get unit file state for [^\n]+: no such file or directory)"
)
_SYSTEMCTL_NO_BUS_ERR_RE = re.compile(
    r"failed to connect to (?:user scope )?bus:.*dbus_session_bus_address.*xdg_runtime_dir.*"
)
_CRONTAB_NONE_ERR_RE = re.compile(r"no crontab for [^\s:;]+")


def _systemctl_probe_safe(verb: str, proc: subprocess.CompletedProcess[str], no_bus: bool) -> bool:
    """Return True ONLY when systemctl's (returncode, stdout, stderr) match a
    known-safe combination for ``verb``; every conflicting or unexpected shape
    fails closed (returns False)."""
    state = proc.stdout.strip().lower()
    err = proc.stderr.strip().lower()
    rc = proc.returncode
    if verb == "is-enabled":
        if rc == 0:
            return state in {"static", "indirect"} and err == ""
        if rc == 1 and state in {"disabled", "masked", "masked-runtime"} and err == "":
            return True
        if rc in (1, 4) and state in {"", "not-found"}:
            if state == "not-found" and err == "":
                return True
            if _SYSTEMCTL_NOT_FOUND_ERR_RE.fullmatch(err):
                return True
            return False
    elif verb == "is-active":
        if rc == 0:
            return False
        if rc == 3 and state in {"inactive", "dead", "failed"} and err == "":
            return True
        if rc in (3, 4) and state in {"", "not-found"}:
            if state == "not-found" and err == "":
                return True
            if _SYSTEMCTL_NOT_FOUND_ERR_RE.fullmatch(err):
                return True
            return False
    else:
        return False
    if rc != 0 and state == "" and no_bus and _SYSTEMCTL_NO_BUS_ERR_RE.fullmatch(err):
        return not _systemd_user_unit_linked()
    return False


def legacy_miner_launcher_active() -> bool:
    """True (fail closed) when a legacy miner launcher (systemd user timer/service
    or crontab entry for ``composer-tick.py``) is enabled/active or cannot be
    probed safely.

    Shared by both ``composer_review`` and ``composer-managed-tick``.
    """
    no_bus = (
        not os.environ.get("DBUS_SESSION_BUS_ADDRESS")
        and not os.environ.get("XDG_RUNTIME_DIR")
    )
    for unit in (LEGACY_TIMER_UNIT, "composer-tick.service"):
        for verb in ("is-enabled", "is-active"):
            try:
                proc = subprocess.run(
                    ["systemctl", "--user", verb, unit],
                    capture_output=True,
                    text=True,
                    timeout=5,
                )
            except FileNotFoundError:
                continue
            except (OSError, subprocess.SubprocessError):
                return True
            if not _systemctl_probe_safe(verb, proc, no_bus):
                return True
    try:
        cron = subprocess.run(
            ["crontab", "-l"],
            capture_output=True,
            text=True,
            timeout=5,
        )
    except FileNotFoundError:
        return False
    except (OSError, subprocess.SubprocessError):
        return True
    if cron.returncode == 1:
        if cron.stdout.strip() == "" and _CRONTAB_NONE_ERR_RE.fullmatch(cron.stderr.strip().lower()):
            return False
        return True
    if cron.returncode != 0:
        return True
    if cron.stderr.strip() != "":
        return True
    for raw_line in cron.stdout.splitlines():
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if "composer-tick.py" in raw_line:
            return True
    return False


_legacy_miner_launcher_active = legacy_miner_launcher_active


def _fence_check(expected, *, managed):
    """THE final basis fence, shared by the forward path and the recovery resume:
    take (and keep, until the dispatch ends) the outbox writer lock, run the legacy
    launcher and miner probes, and re-read the miners' REAL outbox. None when it
    still has the snapshot's digest, else ``(status, fixed reason)``."""
    if not _HELD_OUTBOX_LOCKS and not _lock_outbox_writers():
        return "hold:outbox-busy", "outbox writer lock unavailable"
    if managed and _legacy_miner_launcher_active():
        return ("hold:legacy-miner-launcher-active",
                "legacy miner launcher active before acceptance commit")
    if managed and _LEGACY_MINER_CHECK is not None and _LEGACY_MINER_CHECK():
        return "hold:legacy-miner-running", "legacy miner running before acceptance commit"
    try:
        changed = _outbox_differs(expected)
    except OSError:
        return "hold:storage-failure", "outbox basis re-read failed"
    if changed:
        return "stale-basis", "outbox changed during review"
    return None


def _fence_outbox_basis(expected, batch, *, managed):
    """Serialize the scan, final read and the caller's ensuing decision."""
    held = _fence_check(expected, managed=managed)
    if held is not None:
        return _hold_exit(held[0], _Fixed(held[1]), batch)
    return None


def _dispatch(host, *, managed_review=_DIRECT_REVIEW, receipt_authority=None):
    global _MANAGED_REDACT
    previous = _MANAGED_REDACT
    _MANAGED_REDACT = managed_review is not _DIRECT_REVIEW
    try:
        return _dispatch_run(host, managed_review=managed_review,
                             receipt_authority=receipt_authority)
    finally:
        _MANAGED_REDACT = previous
        _release_outbox_writers()
        _release_review_dirs()


def _typed_runner_hold(managed_review) -> bool:
    return (type(managed_review) is ManagedHoldRunner
            and managed_review.hold_code in _TYPED_RUNNER_HOLDS)


def _runner_hold_exit(managed_review, batch):
    """The typed runner's own named hold (fixed reason text only), nonzero."""
    reason = managed_review.reason
    if type(reason) is not str or reason not in _FIXED_HOLD_REASONS:
        reason = "refused_before_dispatch"
    return _hold_exit(f"hold:{managed_review.hold_code}", _Fixed("reason=" + reason), batch)


def _deferred_hold_exit(deferred):
    """Cycle 25 item 4: a managed tick never reports a successful noop while recovery
    left a batch on hold. The earliest such batch's own hold is reported (nonzero);
    a tick that does real work for another batch is not blocked by it."""
    return _hold_exit(*deferred[sorted(deferred)[0]])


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
        else:
            # No usable receipt authority: pending managed intents cannot be settled.
            # Work that cannot be checked is a recovery HOLD, never a successful noop
            # (an absent outbox below would otherwise report success).
            try:
                pending = _pending_managed_intents_present()
            except OSError:
                pending = True
            if pending:
                return _hold_exit("hold:managed-recovery-pending",
                                  _Fixed("pending managed work cannot be checked"))
    managed = managed_review is not _DIRECT_REVIEW
    snapshot_bytes = None
    if managed:
        snapshot_bytes, snapshot_failed = _snapshot_managed_basis()
        if snapshot_failed is not None:
            return _hold_exit(snapshot_failed[0], _Fixed(snapshot_failed[1]))
        outbox_absent = snapshot_bytes is None
    else:
        try:
            outbox_absent = _lookup(OUTBOX, follow=True) is None
        except OSError:
            return _hold_exit("hold:outbox-unreadable", _Fixed("outbox lookup failed"))
    if outbox_absent:
        if _typed_runner_hold(managed_review):
            # an unavailable-authority or enrollment hold is never masked as a
            # successful noop when there is nothing to review (cycle 7 item 15)
            return _runner_hold_exit(managed_review, None)
        if deferred:
            return _deferred_hold_exit(deferred)
        _emit({"review": "noop", "why": "outbox-absent"})
        return 0
    # ONE raw read binds parse and basis: rows, faults and outbox_bytes_digest
    # all derive from the same bytes, so a proposal appended between the parse
    # and the digest can never be silently stamped over (no parse/digest split).
    if managed:
        data = snapshot_bytes
    else:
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
        if _typed_runner_hold(managed_review):
            return _runner_hold_exit(managed_review, None)
        if deferred:
            return _deferred_hold_exit(deferred)
        _emit({"review": "noop", "why": "outbox-empty"})
        return 0
    batch, entries = build_batch(rows)
    ids = [e["id"] for e in entries]

    batch_dir = REVIEWS / f"batch-{batch}"
    try:
        intent_present = _present(batch_dir / _MANAGED_INTENT)
        marker = _read_marker_strict()
    except OSError:
        # an unreadable intent or marker is never "none": hold, preserve everything
        return _hold_exit("hold:storage-failure", _Fixed("managed state lookup failed"), batch)
    if intent_present:
        if batch in deferred:
            return _hold_exit(*deferred[batch])      # recovery's own, more specific hold
        return _hold_exit("hold:managed-reconciliation",
                          "existing managed intent requires reconciliation", batch)
    if managed_review is not _DIRECT_REVIEW:
        # cycle 15 (gate-6 item 2): the dispatch marker is the ONLY copy of an
        # attempt's acceptance. While another batch's intent still awaits its own
        # recovery, its acceptance marker is never replaced by this batch's.
        other = marker.get("batch")
        if (isinstance(marker.get("acceptance"), dict) and type(other) is str
                and other != batch):
            try:
                pending_other = _present(REVIEWS / f"batch-{other}" / _MANAGED_INTENT)
            except OSError:
                pending_other = True
            if pending_other:
                return _hold_exit("hold:managed-acceptance-recovery-pending",
                                  _Fixed("another batch's acceptance awaits its recovery"),
                                  batch)

    if (marker.get("protocol") == REVIEW_PROTOCOL
            and marker.get("batch") == batch
            and marker.get("status") == "advisory-ok"):
        if managed_review is _DIRECT_REVIEW:
            held = _fence_outbox_basis(outbox_bytes_digest, batch, managed=False)
            if held is not None:
                return held
            _emit({"review": "noop", "why": "already-reviewed", "batch": batch})
            return 0
        # A managed replay trusts the marker only when it covers THIS outbox (the
        # full digest, not just the batch id), carries a managed acceptance naming the
        # whole terminal attempt, is durable now, its attempt-specific artifacts verify
        # against it, AND that terminal attempt still verifies in full against the
        # pinned authority (exit receipt, both capture seals, terminal file, RELEASED
        # lease). A genuine legacy marker without managed fields never yields success
        # on the managed path, and nothing short of that verification does either.
        if (marker.get("outbox_sha256") == outbox_bytes_digest
                and (isinstance(marker.get("artifacts"), dict)
                     or isinstance(marker.get("acceptance"), dict))
                and isinstance(receipt_authority, ManagedReceiptAuthority)
                and receipt_authority is not managed_review):
            try:
                replay_res = _verify_attempt_evidence(
                    STATE,
                    {
                        "batch": batch,
                        "outbox_sha256": outbox_bytes_digest,
                        "marker_path": MARKER,
                        "receipt_authority": receipt_authority,
                    },
                    require=("accepted_attempt",),
                )
            except Exception:
                replay_res = Retryable("replay_verification_error")
            if isinstance(replay_res, Retryable):
                if replay_res.reason in ("marker_not_durable", "marker_unreadable",
                                         "evidence_unreadable"):
                    return _hold_exit("hold:storage-failure",
                                      "review marker durability unconfirmed", batch)
                return _hold_exit("hold:managed-recovery-pending",
                                  "lease authority unreachable during replay", batch)
            if isinstance(replay_res, Mismatch):
                return _hold_exit("hold:managed-reconciliation",
                                  "managed marker or artifact verification failed", batch)
            _replay = replay_res.info
            held = _fence_outbox_basis(outbox_bytes_digest, batch, managed=True)
            if held is not None:
                return held
            if deferred:
                return _deferred_hold_exit(deferred)
            replayed = {"review": "noop", "why": "already-reviewed", "batch": batch}
            if (_replay or {}).get("acceptance_format") == LEGACY_ACCEPTANCE_FORMAT:
                replayed["acceptance_format"] = LEGACY_ACCEPTANCE_FORMAT
            _emit(replayed)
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

    if _typed_runner_hold(managed_review):
        # A runner that can only refuse has nothing to route: its named hold (the
        # enrollment's own diagnosis) is reported as it is, never masked by a route
        # hold that comes from selecting a brain it will never dispatch to.
        return _runner_hold_exit(managed_review, batch)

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
        # a FIXED code and detail: neither host name enters the exception's args
        return _route_hold(br.BrainHold(
            "route_host_not_local", "selection host is not the local host"), batch)

    if managed_review is not _DIRECT_REVIEW:
        # cycle 15 (gate-6 item 12): the snapshot, brief and verdict carry raw job
        # evidence; every directory from the state root down to the batch is a real,
        # uid-owned, 0700 directory BEFORE the first of them is written
        try:
            wdir = _ensure_private_review_ancestry(batch_dir)
        except OSError:
            return _hold_exit("hold:managed-review-root-not-private",
                              _Fixed("review state directories are not private"), batch)
    else:
        wdir = batch_dir
    try:
        digest = stage_snapshot(wdir, entries, held=wdir is not batch_dir)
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
            ensure_private_dir(wdir)
        brief_text = stage_brief(wdir, batch, entries)
        if managed:
            snapshot = (wdir / SNAPSHOT_NAME).read_bytes()
            if hashlib.sha256(snapshot).hexdigest() != digest:
                return _hold_exit("hold:snapshot-conflict", "managed snapshot changed", batch)
            brief_bytes = embed_snapshot_in_brief(brief_text.encode("utf-8"), snapshot)
            durable_write_text(wdir / "brief.md", brief_bytes.decode("utf-8", errors="replace"), private=True)
        else:
            brief_bytes = brief_text.encode("utf-8")
            durable_fs.publish_atomic(batch_dir / "brief.md", brief_text)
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
    route_record = _route_record(selection, revision, native)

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
                _write_private_evidence(wdir, "verdict-rejected.txt", stdout)
            except (OSError, UnicodeError):
                pass
            return _hold_exit("review-rejected:verdict-schema",
                              "managed verdict schema rejected", batch)
        record_failure(f"verdict-schema: {e}", batch)
        try:
            _write_evidence(wdir / "verdict-rejected.txt", stdout, managed)
        except (OSError, UnicodeError):
            pass
        return _hold_exit("review-rejected:verdict-schema", str(e), batch)

    # cycle 15 (gate-6 item 3): outbox writers (the miner) are excluded from the final
    # basis check until the acceptance is committed (released when the dispatch ends)
    if not _lock_outbox_writers():
        return _hold_exit("hold:outbox-busy", _Fixed("outbox writer lock unavailable"), batch)
    try:
        changed = _outbox_differs(outbox_bytes_digest)
    except OSError as e:
        # post-invocation storage fault: typed hold AND retry accounting,
        # so a persistent write fault cannot trigger repeated paid calls
        detail = "basis re-read failed after managed review" if managed else f"basis re-read failed after review: {e}"
        record_failure(f"basis-re-read: {e}" if not managed else "basis-re-read: storage-failure", batch)
        return _hold_exit("hold:storage-failure", detail, batch)
    if changed:
        try:
            _write_evidence(wdir / "verdict-stale.txt", stdout, managed)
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
        except _BindingUnreadable:
            return _hold_exit("hold:managed-recovery-pending",
                              "managed binding read pending", batch)
        except _BindingInvalid:
            record_failure("binding_invalid", batch)
            return _hold_exit("hold:binding_invalid", _Fixed("reason=binding_invalid"), batch)
        if managed and type(managed_review) is not ManagedHoldRunner and (
                verified_term is None
                or not isinstance(receipt_authority, ManagedReceiptAuthority)):
            # acceptance is never published without THE evidence barrier below
            record_failure("managed-terminal-unverified", batch)
            return _hold_exit("hold:managed-terminal-unverified",
                              "terminal evidence verification failed before acceptance", batch)
        pub_binding = None
        if (managed and verified_term is not None
                and isinstance(receipt_authority, ManagedReceiptAuthority)):
            if _evidence_root_of(receipt_authority) is None:
                # THE barrier needs the pinned evidence root; an authority without one
                # cannot have the acceptance verified, so it is never published
                record_failure("managed-terminal-unverified", batch)
                return _hold_exit("hold:managed-terminal-unverified",
                                  "terminal evidence verification failed before acceptance",
                                  batch)
            pub_binding = {
                "operation_id": verified_term.operation_id,
                "job_id": verified_term.job_id,
                "lease_job_id": verified_term.lease_job_id,
                "attempt_id": verified_term.attempt_id,
                "lease_binding_id": acceptance.get("lease_binding_id") if isinstance(acceptance, dict) else None,
                "intent_sha256": request.digest,
                "snapshot_sha256": digest,
                "dispatch_root": str(receipt_authority.dispatch_root),
                "ops_root": str(receipt_authority.ops_root),
                "terminal_digest": verified_term.terminal_digest,
                "journal_digest": verified_term.journal_digest,
                "child_exit_sha256": verified_term.child_exit_sha256,
                "invocation_sha256": verified_term.invocation_sha256,
                "start_receipt_sha256": verified_term.start_receipt_sha256,
                "lease_store": receipt_authority.lease_store,
            }
            if verify_attempt_evidence is not _ORIG_VERIFY_ATTEMPT_EVIDENCE:
                runner_res = (Verified(True) if verify_attempt_evidence(
                    STATE,
                    pub_binding,
                    require=("exit", "captures", "outcome", "native_attested",
                             "terminal_digest", "terminal_file", "lease_released"),
                ) else Mismatch("terminal_unverified"))
            else:
                runner_res = _verify_attempt_evidence(
                    STATE,
                    pub_binding,
                    require=("exit", "captures", "outcome", "native_attested",
                             "terminal_digest", "terminal_file", "lease_released"),
                )
            if isinstance(runner_res, Retryable):
                return _hold_exit("hold:managed-recovery-pending",
                                  "terminal evidence verification pending", batch)
            if isinstance(runner_res, Mismatch):
                record_failure("managed-terminal-unverified", batch)
                return _hold_exit("hold:managed-terminal-unverified",
                                  "terminal evidence verification failed before acceptance", batch)
        if managed:
            # The acceptance names the WHOLE verified terminal attempt (operation, job,
            # attempt, lease binding, request, terminal reference, batch directory,
            # outbox digest), so every later reader can re-derive exactly that attempt
            # against the pinned authority. No managed success is published without it.
            lease_binding_id = (acceptance.get("lease_binding_id")
                                if isinstance(acceptance, dict) else None)
            if pub_binding is not None and not lease_binding_id:
                try:
                    lease_binding_id = _published_lease_binding_id(pub_binding)
                except _BindingUnreadable:
                    return _hold_exit("hold:managed-recovery-pending",
                                      "terminal evidence verification pending", batch)
            if (pub_binding is None or type(lease_binding_id) is not str
                    or not lease_binding_id):
                record_failure("managed-terminal-unverified", batch)
                return _hold_exit("hold:managed-terminal-unverified",
                                  "terminal evidence verification failed before acceptance", batch)
            acceptance = {
                "operation_id": verified_term.operation_id,
                "job_id": verified_term.job_id,
                "attempt_id": verified_term.attempt_id,
                "lease_binding_id": lease_binding_id,
                "request_sha256": request.digest,
                "terminal_digest": verified_term.terminal_digest,
                "batch_dir": str(batch_dir.relative_to(STATE)),
                "outbox_sha256": outbox_bytes_digest,
            }
        if managed:
            # the managed publication is built by THE shared builder (the recovery
            # resume of a released attempt uses the same one, cycle 25 item 10)
            attempt_id = (
                acceptance["attempt_id"]
                if isinstance(acceptance, dict) and acceptance.get("attempt_id")
                else (getattr(verified_term, "attempt_id", None)
                      or verified_intent_id
                      or uuid.uuid4().hex)
            )
            marker_payload, publication_files = _build_managed_publication(
                batch=batch, digest=digest, outbox_sha256=outbox_bytes_digest, ids=ids,
                verdicts=verdicts, counts=counts, route_record=route_record,
                route_text=request.route.decode("utf-8"), acceptance=acceptance,
                verified_term=verified_term, raw_native_session=raw_native_session,
                stdout=stdout, attempt_id=attempt_id,
                review_dir=str(batch_dir.relative_to(STATE)))
            if _publication_oversize(marker_payload, publication_files):
                record_failure("verdict-size-cap: managed serialized output exceeds limit", batch)
                return _hold_exit("hold:managed-output-cap", _Fixed("reason=serialized_output_cap"), batch)
            _write_publication_artifacts(wdir, attempt_id, publication_files)
        else:
            verdict_json = json.dumps(
                {"protocol": REVIEW_PROTOCOL, "batch": batch,
                 "snapshot_sha256": digest,
                 "outbox_sha256": outbox_bytes_digest,
                 "proposal_ids": ids,
                 "verdicts": {pid: verdicts[pid] for pid in ids},
                 "counts": counts, "route": route_record,
                 "advisory": True, "at": _now()}, indent=1) + "\n"
            marker_payload = {
                "protocol": REVIEW_PROTOCOL, "batch": batch,
                "snapshot_sha256": digest, "outbox_sha256": outbox_bytes_digest,
                "proposal_ids": ids, "counts": counts, "route": route_record,
                "status": "advisory-ok",
                **({"acceptance": acceptance} if acceptance is not None else {}),
                "advisory_note": "brain-pair triage only — NOT independent "
                                 "worker-completion acceptance, NOT a "
                                 "completion receipt, no repairs executed",
                "dispatched_at": _now(), "review_dir": str(batch_dir),
            }
            durable_write_text(batch_dir / "verdict.md", stdout)
            durable_write_text(batch_dir / "verdict.json", verdict_json)
        held = _fence_outbox_basis(outbox_bytes_digest, batch, managed=managed)
        if held is not None:
            return held
        if managed:
            _preserve_prior_marker(wdir)       # cycle 25 item 1: before any rename
        write_marker(marker_payload)
    except _MarkerWriteFailed as failed:
        record_failure("storage-write: managed storage failure" if managed
                       else f"storage-write: {failed}", batch)
        if failed.renamed:
            # the rename was issued: the published marker is KEPT (with the intent);
            # its durability is unconfirmed, so this is a retryable hold that the next
            # tick's recovery settles by verifying the exact marker
            return _hold_exit("hold:managed-recovery-pending" if managed else "hold:storage-failure",
                              _Fixed("marker published; durability unconfirmed"), batch)
        return _hold_exit("hold:storage-failure", "verdict/marker write failed", batch)
    except (OSError, UnicodeError) as e:
        # post-invocation storage fault: the paid transport call already
        # happened, so this failure MUST enter the retry accounting — a
        # persistent write fault otherwise re-invokes the reviewer every
        # tick with no cooldown (editor finding F-3, round-3 review).
        record_failure("storage-write: managed storage failure" if managed else f"storage-write: {e}", batch)
        return _hold_exit("hold:storage-failure",
                          "verdict/marker write failed" if managed else f"verdict/marker write failed: {e}", batch)
    if managed and type(managed_review) is not ManagedHoldRunner:
        # THE SAME full acceptance verifier that replay, the artifact reader and
        # recovery run, over what was actually written, BEFORE acceptance is recorded,
        # counted, the intent cleared or advisory-ok reported. A failure retracts the
        # marker and keeps the intent (recovery reconciles it).
        try:
            live_res = _verify_attempt_evidence(
                STATE, {"batch": batch, "outbox_sha256": outbox_bytes_digest,
                        "marker_path": MARKER, "receipt_authority": receipt_authority},
                require=("accepted_attempt",))
        except Exception as exc:
            live_res = _classify_recovery_or_verify_error(exc, retryable_reason="evidence_unreadable")
        if isinstance(live_res, Retryable):
            return _hold_exit("hold:managed-recovery-pending",
                              "published acceptance verification pending", batch)
        if isinstance(live_res, Mismatch):
            _mismatch_gate(live_res, "retract", batch=batch)
            record_failure("managed-terminal-unverified", batch)
            return _hold_exit("hold:managed-terminal-unverified",
                              "published acceptance failed the full verifier", batch)
    if managed:
        if type(managed_review) is ManagedHoldRunner or not isinstance(live_res, Verified):
            return _hold_exit("hold:managed-recovery-pending", "acceptance verification missing", batch)
        try:
            _clear_verified(batch_dir, _evidence_root_of(receipt_authority), live_res)
            _record_recovery_decision(_evidence_root_of(receipt_authority), batch,
                                      request.digest, pub_binding, "accepted_marker_cleared")
        except OSError:
            record_failure("storage-write: managed cleanup failure", batch)
            return _hold_exit("hold:managed-recovery-pending", "managed cleanup not durable", batch)
    record_success()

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
    """True when the enrollment marker exists. A lookup ERROR reads as enrolled
    (fail closed: the legacy direct reviewer then refuses), never as absent."""
    try:
        return _present(managed_enrolled_marker_path())
    except OSError:
        return True


def _state_floor(state_path: Path) -> Path:
    home = Path(os.environ.get("HOME") or Path.home())
    if home in state_path.parents:
        return home
    return state_path.parent


def record_managed_enrollment(identity):
    """Durably write the enrollment marker (idempotent). `identity` is a small
    JSON-able dict of non-secret enrollment facts."""
    path = managed_enrolled_marker_path()
    floor = _state_floor(STATE)
    durable_fs.make_dirs_durable(STATE, stop_at=floor)
    durable_fs.publish_atomic(
        path,
        json.dumps({"schema": 1, "managed": True, "identity": identity}, sort_keys=True) + "\n",
        stop_at=floor,
    )


def _legacy_lock_held():
    """True when a direct review run holds the legacy-presence lock. Any
    inability to probe counts as held (fail closed)."""
    try:
        fd = durable_fs.open_fd_lock(STATE / LEGACY_LOCK_NAME, os.O_RDWR | os.O_CREAT, 0o600)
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
    """A lookup ERROR on either marker reads as marked (fail closed), never absent."""
    home = Path(os.environ.get("HOME") or Path.home())
    try:
        if _present(STATE / LEGACY_TIMER_MARKER_NAME):
            return True
        default_state = os.path.realpath(home / ".yggterm/swarm/composer")
        if os.path.realpath(STATE) != default_state:
            return False
        return _present(
            home / ".config/systemd/user/timers.target.wants" / LEGACY_TIMER_UNIT)
    except OSError:
        return True


def legacy_review_active():
    """A legacy review lock-holder or timer marker is active for this state."""
    return _legacy_timer_marked() or _legacy_lock_held()


MANAGED_PROBE_LOCK_NAME = "review-presence-probe.lock"
_PROBE_WAIT_S = 5.0
# Truthy (so a caller that only tests truth still refuses to proceed), but distinct
# from True: another managed tick held the probe lock past the bound (cycle 7 item 10).
PRESENCE_BUSY = "busy"


def _busy_exit(why: str = "another managed tick holds the presence probe") -> int:
    """The busy outcome (rc 3): contention is serialization working, never debt and
    never a legacy reviewer."""
    _emit({"review": "busy", "why": why})
    return 3


def _managed_presence_check():
    """``legacy_review_active()`` for a MANAGED tick, serialized across managed
    ticks. The legacy probe briefly takes the legacy-presence lock itself, so two
    managed ticks probing at once would each read the other's probe as a legacy
    reviewer (``legacy-review-active`` where the truth is ``busy``). Managed ticks
    therefore probe one at a time under their own probe lock; legacy runs never
    take it. Returns ``PRESENCE_BUSY`` when another managed tick holds the probe lock
    past the bound (contention is busy, never legacy-active: cycle 7 item 10), True
    for an active legacy reviewer or any probe error (fail closed), else False."""
    try:
        fd = durable_fs.open_fd_lock(STATE / MANAGED_PROBE_LOCK_NAME,
                     os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | _O_CLOEXEC, 0o600)
    except FileNotFoundError:
        return legacy_review_active()     # no state directory: nobody to race
    except OSError:
        return True
    try:
        deadline = time.monotonic() + _PROBE_WAIT_S
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    return PRESENCE_BUSY
                time.sleep(0.01)
            except OSError:
                return True
        try:
            return legacy_review_active()
        finally:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
    finally:
        os.close(fd)


_RECONCILE_SETTLEMENTS = ("keep", "release")


def _reconcile_pending_name(batch: str) -> str:
    return _batch_file(Path("."), "reconcile", batch).name      # validates the batch


def _ledger_has(root, reconcile_id: str, outcome: str) -> bool:
    raw = _read_recovery_ledger(root)        # torn tail repaired under the flock first
    for line in (raw or b"").split(b"\n"):
        try:
            row = json.loads(line.decode("utf-8")) if line else None
        except (ValueError, UnicodeError):
            continue                       # a complete corrupt row: preserved, not ours
        if (isinstance(row, dict) and row.get("outcome") == outcome
                and row.get("state") == f"OPERATOR:{reconcile_id}"):
            return True
    return False


def _finish_reconcile(root, pending: dict) -> str:
    """Roll a recorded reconcile FORWARD, idempotently: intent row, marker effect,
    completion row, then the pending record removed. Every step is skipped when it is
    already durable, so a crash anywhere is finished by the next run."""
    batch, settle, rid = pending["batch"], pending["settle"], pending["reconcile_id"]
    path = Path(root) / _RECOVERY_DIR / pending["marker"]
    binding = pending.get("binding")
    if not _ledger_has(root, rid, "operator_reconcile_intent"):
        _record_recovery_decision(root, batch, pending.get("intent_sha256"), binding,
                                  "operator_reconcile_intent", detail=pending["reason"],
                                  state=f"OPERATOR:{rid}")
    _sync_recovery_ledger(root)        # a row found present may never have been synced
    _write_recovery_file(root, path.name, pending["settled"])             # the effect
    outcome = f"operator_reconciled_{settle}"
    if not _ledger_has(root, rid, outcome):
        _record_recovery_decision(root, batch, pending.get("intent_sha256"), binding,
                                  outcome, detail=pending["reason"], state=f"OPERATOR:{rid}")
    # cycle 12: ALWAYS make the completion durable before the request is removed,
    # whether it was appended now or found present after a failed fsync
    _sync_recovery_ledger(root)
    pending_path = Path(root) / _RECOVERY_DIR / _reconcile_pending_name(batch)
    durable_fs.unlink_path_durable(pending_path)
    _fsync_directory(pending_path.parent)
    return outcome


def _sync_recovery_ledger(root) -> None:
    """fsync the recovery ledger file and its directory (raises OSError)."""
    directory = Path(root) / _RECOVERY_DIR
    fd = os.open(directory / _RECOVERY_LEDGER_NAME, os.O_RDONLY | os.O_NOFOLLOW | _O_CLOEXEC)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
    _fsync_directory(directory)


def _finish_pending_reconciles(root) -> None:
    """Every reconcile a crash interrupted is finished before recovery decides."""
    directory = Path(root) / _RECOVERY_DIR
    if not _is_dir_strict(directory):
        return
    for name in sorted(os.listdir(directory)):
        if not (name.startswith("reconcile-") and name.endswith(".json")):
            continue
        raw = _read_exact(directory / name, 65536)
        try:
            pending = json.loads(raw.decode("utf-8")) if raw is not None else None
        except (ValueError, UnicodeError):
            pending = None
        if not (isinstance(pending, dict) and pending.get("settle") in _RECONCILE_SETTLEMENTS
                and isinstance(pending.get("settled"), dict)
                and type(pending.get("reconcile_id")) is str):
            raise OSError(errno.EINVAL, "reconcile record unreadable")
        _finish_reconcile(root, pending)


def reconcile_legacy_decision(receipt_authority, batch: str, settle: str, reason: str) -> str:
    """The operator's resolution of a ``hold:managed-legacy-decision-unidentified``.
    ``keep``: the decision is confirmed as THIS attempt's (an ordinary bound kept
    decision: still a reconciliation hold, never cleared). ``release``: it is ruled
    not to bind this attempt (bound to no attempt; the journal decides next tick).

    Crash-safe (cycle 11): the complete request is recorded FIRST
    (``reconcile-<batch>.json``), then the ledger intent row, then the marker effect,
    then the ``operator_reconciled_*`` completion row; the request is removed last. A
    completion is therefore journaled only after its effect is durable, and an
    interrupted reconcile is rolled forward by the next run or tick
    (``_finish_pending_reconciles``). Returns the completion outcome; ValueError for an
    invalid request, OSError on a storage failure; the caller holds the review lock."""
    if settle not in _RECONCILE_SETTLEMENTS:
        raise ValueError("settle must be keep or release")
    if type(reason) is not str or not reason.strip():
        raise ValueError("a reason is required")
    root = _evidence_root_of(receipt_authority)
    if root is None:
        raise ValueError("no enrolled evidence root")
    _finish_pending_reconciles(root)
    for kind in _KEPT_KINDS:
        path = _batch_file(root, kind, batch)
        raw = _read_exact(path, 65536)
        if raw is None:
            continue
        try:
            record = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeError):
            continue
        if not (isinstance(record, dict) and record.get("unidentified") is True):
            continue
        settled = {k: v for k, v in record.items() if k != "unidentified"}
        if settle == "release":
            settled.update(intent_id=_UNBOUND_AT_CUTOVER, attempt_id=None)
        settled["reconciled"] = settle
        binding_raw = _read_exact(_batch_file(root, "binding", batch), 65536)
        try:
            binding = json.loads(binding_raw.decode("utf-8")) if binding_raw else None
        except (ValueError, UnicodeError):
            binding = None
        pending = {"schema": 1, "batch": batch, "settle": settle,
                   "reconcile_id": secrets.token_hex(8), "marker": path.name,
                   "reason": reason.strip()[:200], "settled": settled,
                   "intent_sha256": record.get("intent_sha256"),
                   "binding": ({k: binding.get(k) for k in ("operation_id", "job_id",
                                                             "attempt_id", "lease_binding_id")}
                               if isinstance(binding, dict) else None)}
        _write_recovery_file(root, _reconcile_pending_name(batch), pending)    # FIRST
        return _finish_reconcile(root, pending)
    raise ValueError("no unidentified legacy decision for this batch")


_LEGACY_MINER_CHECK = None


def main(*, managed_review=_DIRECT_REVIEW, receipt_authority=None, quota_source_factory=None,
         dispatch_factory=None, legacy_miner_check=None):
    global _MANAGED_REDACT, _QUOTA_SOURCE_FACTORY, _LEGACY_MINER_CHECK
    previous = _MANAGED_REDACT
    previous_factory = _QUOTA_SOURCE_FACTORY
    previous_miner_check = _LEGACY_MINER_CHECK
    is_managed = (managed_review is not _DIRECT_REVIEW) or (dispatch_factory is not None)
    _MANAGED_REDACT = is_managed
    # only a managed run may carry a quota source; the direct path never does
    _QUOTA_SOURCE_FACTORY = quota_source_factory if _MANAGED_REDACT else None
    _LEGACY_MINER_CHECK = legacy_miner_check if _MANAGED_REDACT else None
    try:
        return _main(managed_review=managed_review, receipt_authority=receipt_authority,
                     dispatch_factory=dispatch_factory)
    finally:
        _MANAGED_REDACT = previous
        _QUOTA_SOURCE_FACTORY = previous_factory
        _LEGACY_MINER_CHECK = previous_miner_check


def _main(*, managed_review=_DIRECT_REVIEW, receipt_authority=None, dispatch_factory=None):
    global _QUOTA_SOURCE_FACTORY
    host = host_id()
    is_managed = (managed_review is not _DIRECT_REVIEW) or (dispatch_factory is not None)
    if not is_managed:
        if managed_enrolled():
            return _hold_exit("hold:managed-enrolled-legacy-refused",
                              "managed review owns this state")
    else:
        presence = _managed_presence_check()
        if presence is PRESENCE_BUSY:
            return _busy_exit()
        if presence:
            return _hold_exit("hold:legacy-review-active",
                              "legacy review is active for this state")
    try:
        durable_fs.make_dirs_durable(STATE, stop_at=_state_floor(STATE))
        lockf = durable_fs.open_lock(LOCK, "a+")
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
                legacyf = durable_fs.open_lock(STATE / LEGACY_LOCK_NAME, "a+")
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
