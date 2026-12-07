"""session_review — the AgentWorker completion contract (sol turn-17; turn-18 hardening).

Institutionalizes the handhold loop the owner observed in the turns 9-16
polish: no AgentWorker session (any harness, dreamers included) claims
completion of substantive work without independent editor acceptance, and the
session stops only when BOTH parties accept the same evidenced result.

Deterministic kernel only — staging, record validation, finding history,
dispositions, and the stop resolver. The editor INVOCATION (a model call)
stays with the seat per the consulting system; this module consumes the
verdict the editor adapter produced.

Hardening (sol turn-18 conformance pass, F01-F10):
  - storage is a hash-linked append-only chain (seq/prev_hash/record_hash);
    corrupt, rewritten or reordered history raises instead of approving;
  - every mutating verb + the resolver run under a per-review flock with a
    fresh validated read — no cached history, no lost finalization; completion
    is durable (a resolution record) and idempotent; terminal reviews
    (COMPLETE/OWNER_STOPPED) refuse further writes — open a delta review;
  - subjects are typed manifests (payload text, or file paths hashed by
    content); the live bytes are rehashed at verdict time and resolution —
    drift after staging is refused, never approved;
  - editor provenance, debt authority and none-tier exemptions are verified
    through INJECTED trusted verifiers (HMAC receipts over the exact payload,
    keyed on the swarm control key). No verifier wired -> the path is HELD,
    never assumed. Worker-authored verdict JSON is never editor approval;
  - findings are strictly typed, criteria-bound, and ID-stable; a renewed
    editor objection REOPENS its finding; `closed: "false"` is a fault;
  - approval must cover every acceptance criterion; checks evidence must be
    passing receipts bound to the reviewed snapshot; the resolver can never
    substitute unreviewed evidence; a nonempty worker completion claim is
    required at staging.

Record kinds (append-only chain per review, in ~/.yggterm/swarm/reviews/):
  review_opened      ids, worker identity, acceptance criteria, tier,
                     config digest, editor binding, exemption receipt
  snapshot_staged    round, subject digest + manifest, evidence manifest,
                     worker completion claim
  editor_verdict     snapshot digest, editor provenance + invocation receipt,
                     finding dispositions, new findings, overall, scope,
                     checks receipts
  worker_disposition per-finding repair|rebuttal|defer_proposed (never closes)
  debt_accepted      finding, owner, tracking ref, revisit, verified authority
  resolution         outcome COMPLETE|REVISE|SUSPENDED|OWNER_STOPPED + result

Review tip intake (PUB-R5-01, WAL redo PUB-R6-01): every genuine chain append also
writes an append-only ledger outside the review store (see _intake_path): one entry
per chain record, hash-linked within itself, each entry carrying the FULL prepared
chain row (chain_seq, record_hash, record_kind, row). The intake is written AHEAD of
the chain line under the same per-review flock (write-ahead), so it is never behind
a chain a verifier could accept. At the start of every serialized operation
(_recover_intake) the intake tip is reconciled with the chain: in step -> nothing;
exactly one ahead with a row that re-hashes and chains -> that record is REPLAYED
into the chain (roll forward, never dropped); any other divergence — the intake
behind the chain, more than one ahead, a stored row that does not hash to its
entry, a non-contiguous intake seq chain — raises ReviewTipIntakeError('inconsistent')
so every writer refuses and every verifier holds. create() refuses a review id that
already has an intake. Verifiers obtain the tip ONLY through
review_tip_from_intake(review_id); they never repair. Callers must never compute the
tip from SessionReview(rid).rows: that reads the file being verified, so a file
truncated back to an accepted prefix would anchor itself and pass.

Legacy adoption (PUB-R7-01 disposition, candidate): a chain written before the tip intake
existed has no intake, so every writer refuses it (chain exists without a tip intake). The
owner may adopt ONE such chain state through SessionReview.adopt_legacy: a single locked pass
writes intake entries 0..n-1 that mirror the existing chain, each marked `adopted` and carrying
the owner authority receipt. The authority is an injected verifier over (review id, opening
record, record count, head at authorization); no verifier means the pass is HELD. Adoption
refuses a non-adopted intake, a second authority, a writer holding the lock, a chain that
moved past its authorization and an intake that diverges from the chain. A partial pass is
resumable only with the same receipt, and until it completes every writer and verifier holds.
Publication eligibility is a kernel reading, SessionReview.adoption_state(): a review is
'native' only when its intake exists, is contiguous and has NO adopted entry anywhere in its
history. Trust boundary: the intake is hash-linked but unsigned, so the adopted marker is only
as strong as write access to the tip-intake root (the same boundary the R7 intake already has).
"""

try:
    from . import durable_fs
except ImportError:
    import durable_fs
import fcntl
import hashlib
import hmac
import json
import os
import re
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from functools import wraps
from pathlib import Path
import stat

DEFAULT_REVIEWS = Path("~/.yggterm/swarm/reviews")
CONTROL_KEY = Path("~/.yggterm/swarm/control/owner.key")

TIERS = ("full", "lightweight", "none")
OVERALLS = ("accept", "revise", "undetermined")
DISPOSITIONS = ("repair", "rebuttal", "defer_proposed")
OUTCOMES = ("COMPLETE", "REVISE", "SUSPENDED", "OWNER_STOPPED")
FINDING_STATES = ("open", "closed_by_editor", "deferred_accepted")
RECORD_KINDS = ("review_opened", "snapshot_staged", "editor_verdict",
                "worker_disposition", "debt_accepted", "resolution")
TERMINAL_OUTCOMES = ("COMPLETE", "OWNER_STOPPED")
TIP_INTAKE_SUFFIX = ".tips.jsonl"
TIP_INTAKE_ROOT = Path("~/.yggterm/swarm/review-tips")
ADOPTION_KIND = "legacy-adoption"
_ID_CHARS = frozenset(
    "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_")
_GENESIS = "0" * 64
_HASH_RE = re.compile(r"[0-9a-f]{64}")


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



class ReviewTipIntakeError(ValueError):
    """Typed refusal from review_tip_from_intake.

    reason: 'absent'       no tip intake (or no entries), or an invalid review id
            'corrupt'      the intake cannot be parsed or fails its own hash chain
            'inconsistent' the review chain is invalid, missing, or its tip is not
                           the intake tip; or the intake seq chain is not contiguous,
                           or a stored record fails its hash (a rollback below any
                           intake tip, a rewrite, a crash between the two writes, or
                           a writer that bypassed the intake)
    """

    def __init__(self, reason, review_id, detail=""):
        self.reason = reason
        self.review_id = review_id
        suffix = f" ({detail})" if detail else ""
        super().__init__(f"review tip intake {reason}: {review_id}{suffix}")


class LegacyAdoptionHold(ValueError):
    """Typed hold from adopt_legacy / adoption_state. Nothing is written on a hold.

    reason: 'no_legacy_chain'        no chain, or an unreadable store, to adopt
            'legacy_chain_invalid'   the chain fails its own hash chain
            'writer_in_flight'       another writer holds the review lock
            'existing_intake'        an intake exists that is not this adoption's
            'intake_corrupt'         the intake fails its own validation
            'intake_diverged'        the adopted prefix does not match the chain
            'authority_unverified'   no verifier, or the receipt does not bind this state
            'adoption_incomplete'    the post-write check failed (retained, held)
    """

    def __init__(self, reason, review_id, detail=""):
        self.reason = reason
        self.review_id = review_id
        suffix = f" ({detail})" if detail else ""
        super().__init__(f"legacy adoption held {reason}: {review_id}{suffix}")


def _require_contiguous_intake(review_id, entries):
    """Every intake entry must sit at its own chain position: entry i records chain
    record i. A history like [0,1,2,3,4,5,3] — a rollback below the intake tip made
    visible by an append — fails here instead of passing on its last entry alone."""
    for i, entry in enumerate(entries):
        if entry["chain_seq"] != i:
            raise ReviewTipIntakeError('inconsistent', 'session_review:redacted')


def _now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _sha(data):
    if isinstance(data, str):
        data = data.encode()
    return hashlib.sha256(data).hexdigest()


def _canonical(obj):
    return json.dumps(obj, sort_keys=True, separators=(",", ":"))


def _subject_identity(subject):
    """Typed subject manifest -> (digest, manifest). File sets are bound by
    content hash per path; a bare string is a payload. Items may be paths or
    (path, bytes) pairs so callers with already-pinned bytes use the same
    canonical manifest implementation. Rejects missing or duplicated artifacts
    so a pathname can never masquerade as content."""
    if isinstance(subject, Path):
        subject = [subject]
    if isinstance(subject, (list, tuple)):
        if not subject:
            raise ValueError("empty artifact set")
        files = []
        for item in subject:
            if isinstance(item, tuple) and len(item) == 2 and isinstance(item[0], (str, Path)) and isinstance(item[1], (bytes, bytearray)):
                p = Path(item[0]).absolute()
                raw = bytes(item[1])
            elif isinstance(item, (str, Path)):
                p = Path(item).absolute()
                if not _strict_is_file(p):
                    raise ValueError('session_review:missing_artifact')
                raw = p.read_bytes()
            else:
                raise ValueError("artifact items must be paths or (path, bytes) pairs")
            files.append({"path": str(p), "sha256": _sha(raw)})
        files.sort(key=lambda f: f["path"])
        if len({f["path"] for f in files}) != len(files):
            raise ValueError("duplicate artifact paths")
        manifest = {"kind": "files", "files": files}
    elif isinstance(subject, str):
        manifest = {"kind": "payload", "sha256": _sha(subject)}
    else:
        raise ValueError("subject must be payload text, Path, or artifact list")
    return _sha(_canonical(manifest)), manifest


def _live_digest(snapshot, *, file_bytes=None):
    """Rehash the staged file set NOW (from paths or supplied bytes), or None
    for payload subjects (whose callers must attest the current digest
    explicitly at resolution)."""
    m = (snapshot or {}).get("subject_manifest") or {}
    if m.get("kind") != "files":
        return None
    if file_bytes is not None:
        return _subject_identity(
            [(f["path"], file_bytes[f["path"]]) for f in m["files"]])[0]
    return _subject_identity([f["path"] for f in m["files"]])[0]


# ------------------------------------------------------- receipt adapters
# The trust boundary: receipts are HMACs under the swarm control key. The
# EDITOR-side process holds the key and signs; worker-side handles verify.
# No verifier wired (or key absent) means the path is HELD — fail closed.

def _receipt_material(review_id, opened, snapshot, editor, payload, *,
                      review_head):
    return {"kind": "editor-invocation", "review_id": review_id,
            "opened": opened, "review_head": review_head,
            "snapshot": {k: (snapshot or {}).get(k) for k in (
                "round", "subject_digest", "subject_manifest", "base_revision",
                "evidence_manifest", "completion_claim")},
            "editor": {k: v for k, v in (editor or {}).items()
                       if k != "invocation_receipt"}, "payload": payload}


def editor_receipt(review_id, opened, snapshot, editor, payload, *, key,
                   review_head):
    """Receipt binds the verdict to the review's chain head AT SIGNING —
    a receipt cannot be replayed against a different (longer) history."""
    if isinstance(key, str):
        key = key.encode()
    return hmac.new(key, _canonical(_receipt_material(
        review_id, opened, snapshot, editor, payload,
        review_head=review_head)).encode(), hashlib.sha256).hexdigest()


def verdict_payload(overall, findings, prior_dispositions=None,
                    approval_scope=None, checks_evidence=None):
    """The exact verdict payload covered by an invocation receipt — build the
    receipt from THIS object and pass the same args to ingest_verdict."""
    return {"overall": overall, "findings": findings,
            "prior_dispositions": list(prior_dispositions or []),
            "approval_scope": approval_scope, "checks_evidence": checks_evidence}


def debt_receipt(review_id, opened, history, debt, *, key, review_head):
    if isinstance(key, str):
        key = key.encode()
    material = {"kind": "debt-authority", "review_id": review_id,
                "opened": opened, "finding_history": history,
                "review_head": review_head,
                "debt": {k: v for k, v in debt.items()
                         if k != "authority_receipt"}}
    return hmac.new(key, _canonical(material).encode(),
                    hashlib.sha256).hexdigest()


def exemption_receipt(review_id, acceptance_criteria, snapshot_digest,
                      current_subject_digest, *, key, opened_context,
                      snapshot_round):
    if isinstance(key, str):
        key = key.encode()
    material = {"kind": "review-exemption", "review_id": review_id,
                "acceptance_criteria": list(acceptance_criteria),
                "snapshot_digest": snapshot_digest,
                "current_digest": current_subject_digest,
                "opened_context": opened_context,
                "snapshot_round": snapshot_round}
    return hmac.new(key, _canonical(material).encode(),
                    hashlib.sha256).hexdigest()


def _load_key(key_path=None):
    p = Path(key_path).expanduser() if key_path else CONTROL_KEY.expanduser()
    if not _strict_is_file(p):
        raise ValueError('session_review:control_key_not_found')
    key = p.read_bytes().strip()
    if not key:
        raise ValueError("empty control key")
    return key


def hmac_provenance_verifier(key_path=None):
    key = _load_key(key_path)

    def verify(review_id, opened, snapshot, editor, payload, review_head):
        rcpt = (editor or {}).get("invocation_receipt")
        if not isinstance(rcpt, str) or not rcpt:
            return False
        return hmac.compare_digest(rcpt, editor_receipt(
            review_id, opened, snapshot, editor, payload, key=key,
            review_head=review_head))
    return verify


def hmac_debt_verifier(key_path=None):
    key = _load_key(key_path)

    def verify(review_id, opened, history, debt, review_head):
        rcpt = (debt or {}).get("authority_receipt")
        if not isinstance(rcpt, str) or not rcpt:
            return False
        return hmac.compare_digest(rcpt, debt_receipt(
            review_id, opened, history, debt, key=key,
            review_head=review_head))
    return verify


def hmac_exemption_verifier(key_path=None):
    key = _load_key(key_path)

    def verify(review_id, opened, snapshot, receipt, current_subject_digest):
        if not isinstance(receipt, str) or not receipt:
            return False
        return hmac.compare_digest(receipt, exemption_receipt(
            review_id, opened.get("acceptance_criteria") or [],
            (snapshot or {}).get("subject_digest"), current_subject_digest,
            key=key,
            opened_context={k: opened.get(k) for k in (
                "worker", "tier", "config_digest", "editor_binding")},
            snapshot_round=(snapshot or {}).get("round")))
    return verify


def adoption_receipt(review_id, opened, chain_length, chain_head, *, key):
    """Owner authority for adopting ONE legacy chain state. Bound to the review id, the
    opening record, the exact record count and the head at authorization, so a receipt
    cannot be replayed against a longer history or against another review."""
    if isinstance(key, str):
        key = key.encode()
    material = {"kind": ADOPTION_KIND, "review_id": review_id, "opened": opened,
                "chain_length": chain_length, "chain_head": chain_head}
    return hmac.new(key, _canonical(material).encode(), hashlib.sha256).hexdigest()


def hmac_adoption_verifier(key_path=None):
    key = _load_key(key_path)

    def verify(review_id, opened, chain_length, chain_head, receipt):
        if not isinstance(receipt, str) or not receipt:
            return False
        return hmac.compare_digest(receipt, adoption_receipt(
            review_id, opened, chain_length, chain_head, key=key))
    return verify


def _intake_path(review_id, base=DEFAULT_REVIEWS, tips_root=None):
    """The tip-intake ledger for <base>/<review_id>.jsonl.

    <tips_root or TIP_INTAKE_ROOT>/<sha256 of the store's resolved path>/<review_id>.tips.jsonl

    It is outside the review store and outside its root. review_stage allow-lists the
    entries of its storage root and of its review directory, so an intake beside either
    would hold every review staged there. Keyed by the store path, so two stores that
    reuse a review id never share a ledger.
    """
    store = str(Path(base).expanduser().resolve())
    key = hashlib.sha256(store.encode()).hexdigest()[:32]
    root = Path(tips_root).expanduser() if tips_root is not None else TIP_INTAKE_ROOT.expanduser()
    return root / key / (review_id + TIP_INTAKE_SUFFIX)


def _sync_dir(directory):
    fd = os.open(str(directory), os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _mkdir_durable(directory, mode=0o777):
    """mkdir -p whose every NEW entry is synced into its parent."""
    directory = Path(directory)
    missing = []
    cur = directory
    while cur != cur.parent:
        try:
            os.lstat(cur)
            break
        except FileNotFoundError:
            missing.append(cur)
            cur = cur.parent
    for target in reversed(missing):
        try:
            durable_fs.mkdir_entry_durable(target, mode)
        except FileExistsError:
            pass
        _sync_dir(target.parent)


def _append_line(path, obj):
    with durable_fs.open_stream_durable(path, "a") as f:
        f.write(json.dumps(obj, sort_keys=True) + "\n")
        f.flush()
        os.fsync(f.fileno())
    # the first append CREATES the chain/intake file: its entry must be durable
    # before the row is relied on (synced on every append, so a retry re-syncs)
    _sync_dir(Path(path).parent)


def _read_intake_file(review_id, path):
    """Validated tip-intake entries for one review ([] when the file is absent).

    Each entry is hash-linked to the previous one (intake_seq, prev_intake_hash,
    intake_hash). Any torn, reordered, rewritten or mistyped entry raises
    ReviewTipIntakeError('corrupt'). Caller holds the review lock, or the shared lock."""
    path = Path(path)
    if not _strict_exists(path):
        return []
    try:
        lines = path.read_text().splitlines()
    except (OSError, UnicodeDecodeError) as error:
        raise ReviewTipIntakeError('corrupt', 'session_review:redacted') from None
    entries, prev = [], _GENESIS
    for seq, line in enumerate(lines):
        try:
            entry = json.loads(line)
            if not isinstance(entry, dict):
                raise ValueError("entry must be a mapping")
            body = {k: v for k, v in entry.items() if k != "intake_hash"}
            if (type(entry.get("intake_seq")) is not int or entry["intake_seq"] != seq
                    or entry.get("prev_intake_hash") != prev
                    or entry.get("review_id") != review_id
                    or entry.get("intake_hash") != _sha(_canonical(body))
                    or type(entry.get("chain_seq")) is not int or entry["chain_seq"] < 0
                    or not isinstance(entry.get("record_hash"), str)
                    or not _HASH_RE.fullmatch(entry["record_hash"])
                    or not isinstance(entry.get("record_kind"), str)
                    or not isinstance(entry.get("at"), str)):
                raise ValueError("invalid intake entry")
        except (ValueError, TypeError) as error:
            raise ReviewTipIntakeError('corrupt', 'session_review:redacted') from None
        entries.append(entry)
        prev = entry["intake_hash"]
    return entries


def review_tip_from_intake(review_id, base=DEFAULT_REVIEWS, tips_root=None):
    """The review tip as recorded by the canonical tip intake (PUB-R5-01).

    Equivalent to SessionReview(review_id, base, tips_root=tips_root).tip_from_intake().
    Returns {review_id, intake_seq, chain_seq, record_kind, record_hash, at}.
    Raises ReviewTipIntakeError: 'absent', 'corrupt' or 'inconsistent' (see tip_from_intake).

    CALLERS MUST OBTAIN REVIEW TIPS ONLY FROM THIS INTAKE. Never compute a tip as
    SessionReview(review_id).rows[-1]["record_hash"] and use it as the anchor for that
    same file: a file truncated back to an accepted prefix anchors itself and passes.
    """
    if (not isinstance(review_id, str) or not review_id
            or any(c not in _ID_CHARS for c in review_id)):
        raise ReviewTipIntakeError('absent', 'session_review:redacted')
    return SessionReview(review_id, base, tips_root=tips_root).tip_from_intake()


@contextmanager
def review_lock(review, *, hold_cls, busy_code='review_busy', io_code='unsafe_review_lock'):
    """Acquire nonblocking exclusive per-review lock and sync parent directory."""
    if busy_code not in {"review_busy", "staging_unresolved"} or io_code not in {"unsafe_review_lock", "staging_unresolved"}:
        raise ValueError("session_review:invalid_lock_code")
    parent = review.path.parent
    try:
        pinfo = os.lstat(parent)
        if (pinfo.st_uid != os.getuid() or not stat.S_ISDIR(pinfo.st_mode)
                or pinfo.st_mode & 0o022):
            raise hold_cls(io_code)
        fd = durable_fs.open_fd_lock(str(review.path) + '.lock',
                     os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    except hold_cls:
        raise
    except OSError:
        raise hold_cls(io_code) from None
    failed = False
    try:
        try:
            info = os.fstat(fd)
        except OSError:
            raise hold_cls(io_code) from None
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or info.st_nlink != 1 or info.st_mode & 0o022
                or info.st_size != 0):
            raise hold_cls('unsafe_review_lock')
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise hold_cls(busy_code) from None
        except OSError:
            raise hold_cls(io_code) from None
        try:
            dir_fd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            dir_failed = False
            try:
                os.fsync(dir_fd)
            except BaseException:
                dir_failed = True
                raise
            finally:
                try:
                    os.close(dir_fd)
                except OSError:
                    if not dir_failed:
                        raise
        except OSError:
            raise hold_cls(io_code) from None
        yield
    except BaseException:
        failed = True
        raise
    finally:
        try:
            os.close(fd)
        except OSError:
            if not failed:
                raise hold_cls(io_code) from None


def _serialized(method):
    """One interprocess lock per review around read/check/append, with a
    fresh validated history every time — no stale-cache completion."""
    @wraps(method)
    def transaction(self, *args, **kwargs):
        _mkdir_durable(self.path.parent)
        with durable_fs.open_lock(f"{self.path}.lock", "a+") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                self._recover_intake()
                rows = self._read_rows()
                if not rows:
                    raise ValueError("review_opened required")
                first = rows[0]
                if (first.get("kind") != "review_opened"
                        or first.get("review_id") != self.review_id):
                    raise ValueError("review identity mismatch")
                terminal = any(r.get("kind") == "resolution"
                               and r.get("outcome") in TERMINAL_OUTCOMES
                               for r in rows)
                if terminal and method.__name__ != "resolve":
                    raise ValueError("terminal review; open a new delta review")
                return method(self, *args, **kwargs)
            finally:
                fcntl.flock(lock, fcntl.LOCK_UN)
    return transaction


class SessionReview:
    def __init__(self, review_id, base=DEFAULT_REVIEWS, *,
                 provenance_verifier=None, debt_verifier=None,
                 exemption_verifier=None, tips_root=None):
        if (not isinstance(review_id, str) or not review_id
                or any(c not in _ID_CHARS for c in review_id)):
            raise ValueError("invalid review id")
        self.review_id = review_id
        self.path = Path(base).expanduser() / f"{review_id}.jsonl"
        self.intake_path = _intake_path(review_id, base, tips_root)
        self._provenance_verifier = provenance_verifier
        self._debt_verifier = debt_verifier
        self._exemption_verifier = exemption_verifier

    @classmethod
    def create(cls, *, worker, acceptance_criteria, tier="full",
               config_digest=None, editor_binding=None, base=DEFAULT_REVIEWS,
               review_id=None, exemption_receipt=None,
               provenance_verifier=None, debt_verifier=None,
               exemption_verifier=None, tips_root=None):
        if tier not in TIERS:
            raise ValueError(f"tier must be one of {TIERS}")
        if (not isinstance(acceptance_criteria, list) or not acceptance_criteria
                or any(not isinstance(c, str) or not c.strip()
                       for c in acceptance_criteria)):
            raise ValueError("acceptance_criteria must be a nonempty "
                             "list of nonempty strings")
        rid = review_id or f"rev-{uuid.uuid4().hex[:12]}"
        r = cls(rid, base, provenance_verifier=provenance_verifier,
                debt_verifier=debt_verifier, exemption_verifier=exemption_verifier,
                tips_root=tips_root)
        _mkdir_durable(r.path.parent)
        with durable_fs.open_lock(f"{r.path}.lock", "a+") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                if _strict_exists(r.path):
                    raise ValueError('session_review:review_exists')
                if _read_intake_file(rid, r.intake_path):
                    raise ReviewTipIntakeError('inconsistent', 'session_review:redacted', 'tip intake already exists')
                r._chain_append({"kind": "review_opened", "review_id": rid,
                                 "worker": worker,
                                 "acceptance_criteria": list(acceptance_criteria),
                                 "tier": tier,
                                 "exemption_receipt": exemption_receipt,
                                 "config_digest": config_digest,
                                 "editor_binding": editor_binding,
                                 "at": _now()})
            finally:
                fcntl.flock(lock, fcntl.LOCK_UN)
        return r

    # ------------------------------------------------------------ tip intake
    def tip_from_intake(self):
        """Read-only. The review tip as recorded by the tip intake, read under the shared
        lock together with this review's chain. Callers verifying THIS review must use this
        method, never SessionReview(rid).rows[-1]: the chain is the thing being verified.

        The WHOLE intake history is checked to be a contiguous seq chain (entry i is
        chain record i), not only the last entry — a rollback below the tip shows up
        as a diverged history even when a later append re-aligned the tip. This
        method never repairs anything: recovery belongs to writers (_recover_intake);
        a verifier only holds.

        Raises ReviewTipIntakeError: 'absent' (no intake or no entries), 'corrupt' (the
        intake fails its own validation), or 'inconsistent' (the review store or chain is
        missing or invalid, the intake seq chain is not contiguous, or its tip is not the
        intake tip: truncation, rewrite, a crash between the writes, or a writer that
        bypassed the intake).
        """
        if not _strict_exists(self.intake_path):
            raise ReviewTipIntakeError('absent', 'session_review:redacted')
        if not _strict_is_dir(self.path.parent):
            raise ReviewTipIntakeError('inconsistent', 'session_review:redacted')
        with durable_fs.open_lock(f"{self.path}.lock", "a+") as lock:
            fcntl.flock(lock, fcntl.LOCK_SH)
            try:
                entries = _read_intake_file(self.review_id, self.intake_path)
                if not entries:
                    raise ReviewTipIntakeError('absent', 'session_review:redacted')
                _require_contiguous_intake(self.review_id, entries)
                tip = entries[-1]
                try:
                    rows = self._read_rows()
                except ValueError as error:
                    raise ReviewTipIntakeError('inconsistent', 'session_review:redacted') from None
                if (not rows or rows[-1]["record_hash"] != tip["record_hash"]
                        or rows[-1]["seq"] != tip["chain_seq"]):
                    raise ReviewTipIntakeError('inconsistent', 'session_review:redacted')
                return {"review_id": self.review_id, "intake_seq": tip["intake_seq"],
                        "chain_seq": tip["chain_seq"], "record_kind": tip["record_kind"],
                        "record_hash": tip["record_hash"], "at": tip["at"]}
            finally:
                fcntl.flock(lock, fcntl.LOCK_UN)

    # ------------------------------------------------------------ legacy adoption
    def adoption_state(self):
        """Read-only publication-side reading of the tip intake, under the shared lock.

        'adopted' when ANY entry of the whole intake history carries the adopted marker
        (adoption is a property of the history, so later writes never clear it). 'native'
        when the intake is present, contiguous and has no adopted entry. Raises
        ReviewTipIntakeError('absent'|'corrupt'|'inconsistent') otherwise; a chain with no
        tip intake is a legacy chain and is never 'native'."""
        if not _strict_exists(self.intake_path):
            raise ReviewTipIntakeError('absent', 'session_review:redacted')
        if not _strict_is_dir(self.path.parent):
            raise ReviewTipIntakeError('inconsistent', 'session_review:redacted')
        with durable_fs.open_lock(f"{self.path}.lock", "a+") as lock:
            fcntl.flock(lock, fcntl.LOCK_SH)
            try:
                entries = _read_intake_file(self.review_id, self.intake_path)
                if not entries:
                    raise ReviewTipIntakeError('absent', 'session_review:redacted')
                _require_contiguous_intake(self.review_id, entries)
                if any("adopted" in e for e in entries):
                    return "adopted"
                return "native"
            finally:
                fcntl.flock(lock, fcntl.LOCK_UN)

    def adopt_legacy(self, review_id, *, authority_receipt, adoption_verifier=None):
        """Owner-authorized adoption of ONE legacy chain into the tip intake.

        One locked pass (LOCK_EX|LOCK_NB: a writer in flight is a hold, never a wait). It
        writes intake entries 0..n-1 mirroring the existing chain, each with adopted=True and
        the receipt, so writers and verifiers hold until the pass completes. Refused without a
        verifier (fail closed, the same rule as every other authority in this module). Resumes
        a partial pass only when every existing entry carries THIS receipt and matches the
        chain prefix; a completed pass is a no-op. Returns a report dict; raises
        LegacyAdoptionHold with a stable reason otherwise."""
        if review_id != self.review_id:
            raise LegacyAdoptionHold('authority_unverified', 'session_review:redacted')
        if adoption_verifier is None:
            raise LegacyAdoptionHold('authority_unverified', 'session_review:redacted')
        if not _strict_is_dir(self.path.parent):
            raise LegacyAdoptionHold('no_legacy_chain', 'session_review:redacted')
        with durable_fs.open_lock(f"{self.path}.lock", "a+") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as error:
                raise LegacyAdoptionHold('writer_in_flight', 'session_review:redacted') from None
            try:
                return self._adopt_locked(authority_receipt, adoption_verifier)
            finally:
                fcntl.flock(lock, fcntl.LOCK_UN)

    def _adoption_checkpoint(self, index):
        """Local fault-injection seam only (tests raise here to simulate a crash between
        adoption entries). Production does nothing."""

    def _adopt_locked(self, authority_receipt, adoption_verifier):
        """Caller holds the review lock exclusively. Never calls tip_from_intake (that takes
        the same lock again on a fresh descriptor and would self-deadlock)."""
        try:
            rows = self._read_rows()
        except ValueError as error:
            raise LegacyAdoptionHold('legacy_chain_invalid', 'session_review:redacted') from None
        if not rows:
            raise LegacyAdoptionHold('no_legacy_chain', 'session_review:redacted')
        try:
            entries = _read_intake_file(self.review_id, self.intake_path)
            _require_contiguous_intake(self.review_id, entries)
        except ReviewTipIntakeError as error:
            raise LegacyAdoptionHold('intake_corrupt', 'session_review:redacted') from None
        if any(e.get("adopted") is not True or e.get("adoption_receipt") != authority_receipt
               for e in entries):
            raise LegacyAdoptionHold('existing_intake', 'session_review:redacted')
        length, head = len(rows), rows[-1]["record_hash"]
        try:
            verified = adoption_verifier(self.review_id, rows[0], length, head,
                                         authority_receipt) is True
        except Exception:
            verified = False
        if not verified:
            raise LegacyAdoptionHold('authority_unverified', 'session_review:redacted')
        done = len(entries)
        if done > length or any(entries[i]["chain_seq"] != rows[i]["seq"]
                                or entries[i]["record_hash"] != rows[i]["record_hash"]
                                for i in range(done)):
            raise LegacyAdoptionHold('intake_diverged', 'session_review:redacted')
        prev = entries[-1]["intake_hash"] if entries else _GENESIS
        _mkdir_durable(self.intake_path.parent, 0o700)
        for i in range(done, length):
            self._adoption_checkpoint(i)
            row = rows[i]
            body = {"intake_seq": i, "review_id": self.review_id,
                    "chain_seq": row["seq"], "record_kind": row["kind"],
                    "record_hash": row["record_hash"], "prev_intake_hash": prev,
                    "at": _now(), "row": row, "adopted": True,
                    "adoption_receipt": authority_receipt}
            body["intake_hash"] = _sha(_canonical(body))
            _append_line(self.intake_path, body)
            prev = body["intake_hash"]
        final = _read_intake_file(self.review_id, self.intake_path)
        if (len(final) != length or final[-1]["record_hash"] != head
                or any("adopted" not in e for e in final)
                or len(self._read_rows()) != length):
            raise LegacyAdoptionHold('adoption_incomplete', 'session_review:redacted')
        return {"review_id": self.review_id, "chain_length": length, "chain_head": head,
                "adopted_entries": length, "resumed_from": done,
                "written": length - done}

    # ------------------------------------------------------------ storage
    def _chain_append(self, row):
        """Caller holds the review lock. Extends the hash chain AND the tip intake.

        Write-ahead order: the intake entry for the new tip is fsynced BEFORE the
        chain line. So the intake is never behind a chain that a verifier could
        accept. A crash between the two writes leaves the intake one entry ahead
        carrying the full prepared record; _recover_intake replays that record into
        the chain at the start of the next serialized operation (roll FORWARD — the
        in-flight record is genuine and is never discarded). Any deeper divergence
        (intake behind the chain, more than one ahead, a stored row that fails its
        hash, a non-contiguous intake) refuses every writer and holds every verifier.
        """
        prepared = self._prepare_row(row)
        self._write_intake(prepared)
        self._write_chain(prepared)

    def _prepare_row(self, row):
        """Caller holds the review lock. Chain position and hash for a new record."""
        if row.get("kind") not in RECORD_KINDS:
            raise ValueError("unknown record kind")
        rows = self._read_rows()
        if rows and row["kind"] == "review_opened":
            raise ValueError("duplicate opening event")
        row = dict(row, seq=len(rows),
                   prev_hash=rows[-1]["record_hash"] if rows else _GENESIS)
        row["record_hash"] = _sha(_canonical(row))
        return row

    def _recover_intake(self):
        """WAL redo (PUB-R6-01). Caller holds the review lock. Runs at the START of
        every serialized operation, before rows are read for any decision. The
        intake is written ahead of the chain, so exactly one class of divergence is
        recoverable: the intake one entry ahead with the full prepared record. That
        record is replayed into the chain verbatim (roll forward). Everything else
        — a rollback below the tip, the intake behind the chain, more than one
        ahead, a stored row that does not hash to its entry, a non-contiguous
        intake seq chain, a corrupt chain — raises ReviewTipIntakeError, so the
        next writer refuses instead of laundering history. Verifiers never call
        this; they hold through tip_from_intake.

        The replayed record must also satisfy _read_rows' own admission rules
        (PUB-R7-04): its kind equals the entry's record_kind, seq 0 iff the kind
        is review_opened, and at seq 0 it opens THIS review id. Recovery never
        writes a row the chain reader would reject afterwards."""
        entries = _read_intake_file(self.review_id, self.intake_path)
        if not entries:
            return
        _require_contiguous_intake(self.review_id, entries)
        try:
            rows = self._read_rows()
        except ValueError as error:
            raise ReviewTipIntakeError('inconsistent', 'session_review:redacted') from None
        tip = entries[-1]
        if (rows and tip["chain_seq"] == rows[-1]["seq"]
                and tip["record_hash"] == rows[-1]["record_hash"]):
            return
        row = tip.get("row")
        prev = rows[-1]["record_hash"] if rows else _GENESIS
        if (tip["chain_seq"] == len(rows) and isinstance(row, dict)
                and row.get("seq") == len(rows)
                and row.get("prev_hash") == prev
                and row.get("kind") in RECORD_KINDS
                and row.get("kind") == tip.get("record_kind")
                and (row.get("seq") == 0) == (row.get("kind") == "review_opened")
                and (row.get("seq") != 0 or row.get("review_id") == self.review_id)
                and row.get("record_hash") == tip["record_hash"]
                and _sha(_canonical({k: v for k, v in row.items()
                                     if k != "record_hash"})) == tip["record_hash"]):
            _append_line(self.path, row)  # roll forward the in-flight record
            return
        raise ReviewTipIntakeError('inconsistent', 'session_review:redacted')

    def _write_intake(self, row):
        """Caller holds the review lock. Appends the tip entry for a prepared record.
        Refuses to extend an intake that is itself corrupt (fail closed for writers)
        or not exactly in step: the tip must be this record's predecessor, so a
        rollback below the tip can never be papered over by a routine append, and an
        existing chain without an intake can never be adopted. The entry carries the
        full prepared row so recovery can replay it byte-identically."""
        entries = _read_intake_file(self.review_id, self.intake_path)
        _require_contiguous_intake(self.review_id, entries)
        if entries:
            if (entries[-1]["chain_seq"] != row["seq"] - 1
                    or entries[-1]["record_hash"] != row["prev_hash"]):
                raise ReviewTipIntakeError('inconsistent', 'session_review:redacted')
        elif row["seq"] != 0:
            raise ReviewTipIntakeError('inconsistent', 'session_review:redacted')
        _mkdir_durable(self.intake_path.parent, 0o700)
        body = {"intake_seq": len(entries), "review_id": self.review_id,
                "chain_seq": row["seq"], "record_kind": row["kind"],
                "record_hash": row["record_hash"],
                "prev_intake_hash": entries[-1]["intake_hash"] if entries else _GENESIS,
                "at": _now(), "row": row}
        body["intake_hash"] = _sha(_canonical(body))
        _append_line(self.intake_path, body)

    def _write_chain(self, row):
        """Caller holds the review lock. The chain line for a prepared record."""
        _append_line(self.path, row)

    @property
    def rows(self):
        """Fresh validated history on EVERY read — corrupt, rewritten or
        reordered records raise instead of silently approving."""
        return self._read_rows()

    def _read_rows(self):
        rows = []
        if not _strict_exists(self.path):
            return rows
        prev = _GENESIS
        for seq, line in enumerate(self.path.read_text().splitlines()):
            try:
                row = json.loads(line)
                if not isinstance(row, dict):
                    raise ValueError("record must be a mapping")
                body = {k: v for k, v in row.items() if k != "record_hash"}
                digest = _sha(_canonical(body))
                if (type(row.get("seq")) is not int or row.get("seq") != seq
                        or row.get("prev_hash") != prev
                        or row.get("record_hash") != digest
                        or row.get("kind") not in RECORD_KINDS
                        or (seq == 0) != (row.get("kind") == "review_opened")):
                    raise ValueError("invalid record chain")
            except (ValueError, TypeError):
                # never chained: the parse error may quote record bytes
                raise ValueError(f"corrupt review at record {seq}") from None
            rows.append(row)
            prev = digest
        if rows and rows[0].get("review_id") != self.review_id:
            raise ValueError("review identity mismatch")
        return rows

    def _last(self, kind):
        for row in reversed(self._read_rows()):
            if row["kind"] == kind:
                return row
        return None

    # ------------------------------------------------------------ staging
    @_serialized
    def stage_snapshot(self, *, subject, base_revision=None,
                       evidence_manifest=None, completion_claim):
        """subject: the exact work artifact(s) — file paths (bound by content)
        or a payload string. A nonempty completion claim is the worker's own
        acceptance of this snapshot."""
        if not isinstance(completion_claim, str) or not completion_claim.strip():
            raise ValueError("explicit worker acceptance claim required")
        digest, manifest = _subject_identity(subject)
        row = {"kind": "snapshot_staged", "round": len(self.snapshots()) + 1,
               "subject_digest": digest, "subject_manifest": manifest,
               "base_revision": base_revision,
               "evidence_manifest": evidence_manifest or [],
               "completion_claim": completion_claim[:500], "at": _now()}
        self._chain_append(row)
        return row

    def snapshots(self):
        return [r for r in self.rows if r["kind"] == "snapshot_staged"]

    # ------------------------------------------------------------ verdict
    @_serialized
    def ingest_verdict(self, *, snapshot_digest, editor, findings,
                       overall, approval_scope=None, prior_dispositions=None,
                       checks_evidence=None):
        """editor: {identity, invocation_ref, invocation_receipt} — the
        receipt must verify under the injected provenance verifier, which
        signs the EXACT payload (verdict_payload). findings:
        [{id, criterion, blocking, evidence, expected, observed, probe}];
        prior_dispositions: [{id, closed: bool}] — editor closure decisions.
        The live file set is rehashed: drift since staging is refused."""
        if overall not in OVERALLS:
            return {"ok": False, "faults": [f"overall must be in {OVERALLS}"]}
        opened = self._last("review_opened")
        if not isinstance(editor, dict) or any(
                not isinstance(editor.get(k), str) or not editor[k].strip()
                for k in ("identity", "invocation_ref")):
            return {"ok": False,
                    "faults": ["verdict lacks editor provenance (identity + "
                               "invocation_ref) — worker-authored JSON is not "
                               "editor approval"]}
        snaps = self.snapshots()
        if not snaps or snaps[-1]["subject_digest"] != snapshot_digest:
            return {"ok": False,
                    "faults": ["verdict digest does not match the latest staged "
                               "snapshot (stale-snapshot approval refused)"]}
        try:
            live = _live_digest(snaps[-1])
        except (ValueError, OSError):
            return {"ok": False, "faults": ["subject unavailable since staging"]}
        if live is not None and live != snapshot_digest:
            return {"ok": False,
                    "faults": ["subject changed since staging"]}
        prior_dispositions = [] if prior_dispositions is None else prior_dispositions
        if not isinstance(findings, list) or not isinstance(prior_dispositions, list):
            return {"ok": False,
                    "faults": ["findings and dispositions must be lists"]}
        criteria = opened["acceptance_criteria"]
        history = {f["id"]: f for r in self.rows
                   if r["kind"] == "editor_verdict"
                   for f in r.get("findings", [])}
        ids = set()
        for f in findings:
            if (not isinstance(f, dict)
                    or any(not isinstance(f.get(k), str) or not f[k].strip()
                           for k in ("id", "criterion", "evidence",
                                     "expected", "observed"))
                    or type(f.get("blocking")) is not bool
                    or not f.get("probe")):
                return {"ok": False,
                        "faults": ["incomplete or ill-typed finding: "
                                   f"{f!r}"[:160]]}
            if f["id"] in ids or f["criterion"] not in criteria:
                return {"ok": False,
                        "faults": ["duplicate finding id or unknown criterion"]}
            if f["id"] in history and history[f["id"]]["criterion"] != f["criterion"]:
                return {"ok": False,
                        "faults": ["finding id rebound to another criterion"]}
            ids.add(f["id"])
        seen = set()
        for d in prior_dispositions:
            if (not isinstance(d, dict) or not isinstance(d.get("id"), str)
                    or d["id"] not in history
                    or type(d.get("closed")) is not bool
                    or d["id"] in seen or d["id"] in ids):
                return {"ok": False,
                        "faults": ["invalid or conflicting prior disposition"]}
            seen.add(d["id"])
        if (approval_scope is not None
                and (not isinstance(approval_scope, list)
                     or any(not isinstance(c, str) for c in approval_scope)
                     or set(approval_scope) - set(criteria))):
            return {"ok": False,
                    "faults": ["approval scope must list acceptance criteria"]}
        if checks_evidence is not None:
            if (not isinstance(checks_evidence, list) or not checks_evidence
                    or any(not isinstance(e, dict)
                           or e.get("status") != "pass"
                           or e.get("snapshot_digest") != snapshot_digest
                           or not isinstance(e.get("receipt_ref"), str)
                           or not e["receipt_ref"].strip()
                           for e in checks_evidence)):
                return {"ok": False,
                        "faults": ["checks evidence must be passing receipts "
                                   "bound to the reviewed snapshot"]}
        payload = verdict_payload(overall, findings, prior_dispositions,
                                  approval_scope, checks_evidence)
        head = self.rows[-1]["record_hash"]
        try:
            verified = (self._provenance_verifier is not None
                        and self._provenance_verifier(
                            self.review_id, opened, snaps[-1], editor,
                            payload, head) is True)
        except Exception:
            verified = False
        if not verified:
            return {"ok": False,
                    "faults": ["editor invocation not authenticated"]}
        norm = [{"id": f["id"], "criterion": f["criterion"],
                 "blocking": f["blocking"],
                 "evidence": f["evidence"][:300],
                 "expected": f["expected"][:200],
                 "observed": f["observed"][:200],
                 "probe": f["probe"]}
                for f in findings]
        row = {"kind": "editor_verdict", "snapshot_digest": snapshot_digest,
               "editor": editor, "overall": overall,
               "signed_payload": payload, "verification_head": head,
               "approval_scope": approval_scope,
               "checks_evidence": checks_evidence,
               "findings": norm,
               "prior_dispositions": prior_dispositions,
               "at": _now()}
        self._chain_append(row)
        return {"ok": True, "findings": norm}

    @_serialized
    def disposition(self, finding_id, action, evidence_refs=None):
        if not isinstance(finding_id, str) or finding_id not in self.finding_state():
            return {"ok": False, "faults": ["unknown finding id"]}
        if action not in DISPOSITIONS:
            return {"ok": False, "faults": [f"action must be in {DISPOSITIONS}"]}
        self._chain_append({"kind": "worker_disposition",
                            "finding_id": finding_id, "action": action,
                            "evidence_refs": evidence_refs or [], "at": _now()})
        return {"ok": True}

    @_serialized
    def defer_accepted(self, finding_id, *, owner, tracking_ref, revisit,
                       authority=None, waives_criterion=False,
                       authority_receipt=None):
        """A deferral is only accepted when the injected debt verifier
        authenticates criterion-owner authority (the worker's waiver flag is
        never authority by itself). waives_criterion=True means the deferral
        gives up an acceptance criterion — a scope change only the criterion's
        owner can authorize."""
        if (not isinstance(finding_id, str)
                or finding_id not in self.finding_state()
                or type(waives_criterion) is not bool
                or any(not isinstance(v, str) or not v.strip()
                       for v in (owner, tracking_ref, revisit))):
            return {"ok": False, "faults": ["invalid debt fields or unknown finding"]}
        history = [f for r in self.rows if r["kind"] == "editor_verdict"
                   for f in r.get("findings", []) if f["id"] == finding_id]
        debt = {"finding_id": finding_id, "owner": owner,
                "tracking_ref": tracking_ref, "revisit": revisit,
                "authority": authority,
                "waives_criterion": bool(waives_criterion),
                "authority_receipt": authority_receipt}
        try:
            verified = (self._debt_verifier is not None and self._debt_verifier(
                self.review_id, self._last("review_opened"), history,
                debt, self.rows[-1]["record_hash"]) is True)
        except Exception:
            verified = False
        if not verified:
            return {"ok": False, "faults": ["debt authority not authenticated"]}
        row = {"kind": "debt_accepted", "authority_verified": True,
               "authority_receipt": authority_receipt,
               "verification_head": self.rows[-1]["record_hash"],
               "finding_id": finding_id, "owner": owner,
               "tracking_ref": tracking_ref, "revisit": revisit,
               "authority": authority,
               "waives_criterion": bool(waives_criterion), "at": _now()}
        self._chain_append(row)
        return row

    @_serialized
    def suspend(self, reason):
        self._chain_append({"kind": "resolution", "outcome": "SUSPENDED",
                            "reason": str(reason)[:300], "at": _now()})

    @_serialized
    def stop_owner(self, reason):
        self._chain_append({"kind": "resolution", "outcome": "OWNER_STOPPED",
                            "reason": str(reason)[:300], "at": _now()})

    # ------------------------------------------------------------ resolver
    def finding_state(self):
        """-> {finding_id: state}. A new editor objection reopens its ID;
        worker 'repair' NEVER closes; only verified debts defer."""
        state = {}
        for r in self.rows:
            if r["kind"] == "editor_verdict":
                for f in r.get("findings", []):
                    state[f["id"]] = "open"
                for d in r.get("prior_dispositions", []):
                    state[d["id"]] = "closed_by_editor" if d.get("closed") else "open"
            elif r["kind"] == "worker_disposition":
                state.setdefault(r["finding_id"], "open")  # never closes
            elif r["kind"] == "debt_accepted" and r.get("authority_verified") is True:
                state[r["finding_id"]] = "deferred_accepted"
        return state

    @_serialized
    def resolve(self, *, current_subject_digest=None, checks_evidence=None):
        """The stop resolver (sol turn-17). Durable + idempotent: the first
        terminal outcome is recorded and returned verbatim forever; a
        non-terminal outcome equal to the last recorded one is not
        re-recorded (concurrent resolvers converge on one row)."""
        rows = self.rows
        for r in reversed(rows):
            if r["kind"] == "resolution" and r.get("outcome") in TERMINAL_OUTCOMES:
                recorded = r.get("result") or {
                    "outcome": r["outcome"], "reasons": [], "unresolved": []}
                return dict(recorded)
        result = self._evaluate(current_subject_digest=current_subject_digest,
                                checks_evidence=checks_evidence)
        for r in reversed(rows):
            if r["kind"] == "resolution":
                if (r.get("outcome") == result["outcome"]
                        and r.get("result") == result):
                    return result
                break
        self._chain_append({"kind": "resolution",
                            "outcome": result["outcome"],
                            "result": result, "at": _now()})
        return result

    def _evaluate(self, *, current_subject_digest=None, checks_evidence=None,
                  file_bytes=None):
        rows = self.rows
        if any(r["kind"] == "resolution" and r["outcome"] == "OWNER_STOPPED"
               for r in rows):
            return {"outcome": "OWNER_STOPPED", "reasons": ["owner stopped the work"],
                    "unresolved": [k for k, v in self.finding_state().items()
                                   if v != "closed_by_editor"]}
        opened = self._last("review_opened")
        res_idx = [i for i, r in enumerate(rows) if r["kind"] == "resolution"]
        if res_idx:
            last_i = res_idx[-1]
            if (rows[last_i].get("outcome") == "SUSPENDED"
                    and not any(r["kind"] in ("snapshot_staged", "editor_verdict",
                                              "worker_disposition", "debt_accepted")
                                for r in rows[last_i + 1:])):
                return {"outcome": "SUSPENDED",
                        "reasons": ["review suspended (quota/transport/storage) "
                                    "— retention, never acceptance"],
                        "unresolved": [k for k, v in self.finding_state().items()
                                       if v != "closed_by_editor"]}
        if opened and opened.get("tier") == "none":
            return self._evaluate_none(opened, current_subject_digest, file_bytes=file_bytes)
        verdicts = [r for r in rows if r["kind"] == "editor_verdict"]
        snaps = [r for r in rows if r["kind"] == "snapshot_staged"]
        if not verdicts:
            return {"outcome": "REVISE", "reasons": ["no editor verdict yet"],
                    "unresolved": []}
        last = verdicts[-1]
        reasons = []
        if (not snaps
                or snaps[-1]["subject_digest"] != last["snapshot_digest"]
                or snaps[-1]["seq"] > last["seq"]):
            reasons.append("latest snapshot has not been reviewed")
        try:
            live = _live_digest(snaps[-1], file_bytes=file_bytes) if snaps else None
        except (ValueError, OSError):
            live = None
            reasons.append("current artifacts unavailable")
        cur = live if live is not None else current_subject_digest
        if (current_subject_digest is not None and live is not None
                and current_subject_digest != live):
            reasons.append("caller digest disagrees with current artifacts")
        if cur != last["snapshot_digest"]:
            reasons.append("current subject differs from the reviewed snapshot "
                           "(delta requires review)")
        if last["overall"] != "accept":
            reasons.append(f"editor overall is {last['overall']}")
        criteria = opened["acceptance_criteria"] if opened else []
        scope = last.get("approval_scope")
        if (not isinstance(scope, list) or any(not isinstance(c, str) for c in scope)
                or not criteria or set(scope) != set(criteria)):
            reasons.append("editor approval does not cover acceptance criteria")
        if not snaps or not (snaps[-1].get("completion_claim") or "").strip():
            reasons.append("worker has not accepted this snapshot")
        evidence = last.get("checks_evidence")
        if checks_evidence is not None and checks_evidence != evidence:
            reasons.append("resolver cannot substitute unreviewed checks evidence")
        if (not isinstance(evidence, list) or not evidence
                or any(not isinstance(e, dict) or e.get("status") != "pass"
                       or e.get("snapshot_digest") != last["snapshot_digest"]
                       or not isinstance(e.get("receipt_ref"), str)
                       or not e["receipt_ref"].strip() for e in evidence)):
            reasons.append("passing checks evidence not bound to reviewed snapshot")
        state = self.finding_state()
        unresolved = sorted(k for k, v in state.items()
                            if v not in ("closed_by_editor", "deferred_accepted"))
        if unresolved:
            reasons.append(f"findings not editor-closed: {unresolved}")
        debts = [r for r in rows if r["kind"] == "debt_accepted"]
        if any(d.get("authority_verified") is not True for d in debts):
            reasons.append("debt authority unverified; re-authorize retained debt")
        if reasons:
            return {"outcome": "REVISE", "reasons": reasons,
                    "unresolved": unresolved}
        return {"outcome": "COMPLETE", "reasons": [], "unresolved": [],
                "accepted_debts": sorted(d["finding_id"] for d in debts)}

    def _evaluate_none(self, opened, current_subject_digest, *, file_bytes=None):
        """Tier none: no editor call, but the exemption receipt must verify —
        it proves no substantive work (or an already-approved same subject).
        The CURRENT subject identity is established here (live rehash for
        file sets); a stale attestation can never qualify."""
        snaps = self.snapshots()
        try:
            live = _live_digest(snaps[-1], file_bytes=file_bytes) if snaps else None
        except (ValueError, OSError):
            live = None
            snaps = []  # unavailable artifacts cannot qualify
        cur = live if live is not None else current_subject_digest
        if (not snaps or not isinstance(cur, str)
                or cur != snaps[-1]["subject_digest"]
                or (live is not None and current_subject_digest is not None
                    and live != current_subject_digest)):
            return {"outcome": "REVISE", "reasons": ["exemption subject not current"],
                    "unresolved": sorted(self.finding_state())}
        receipt = opened.get("exemption_receipt")
        try:
            verified = (not self.finding_state()
                        and self._exemption_verifier is not None
                        and self._exemption_verifier(
                            self.review_id, opened, snaps[-1], receipt,
                            cur) is True)
        except Exception:
            verified = False
        if verified:
            return {"outcome": "COMPLETE", "reasons": [], "unresolved": []}
        return {"outcome": "REVISE", "reasons": ["no verified exemption evidence"],
                "unresolved": sorted(self.finding_state())}


# ------------------------------------------------------------------- CLI

def main():
    import argparse
    import sys
    ap = argparse.ArgumentParser(prog="session-review")
    ap.add_argument("verb", choices=["resolve", "findings", "tail"])
    ap.add_argument("--review", required=True)
    ap.add_argument("--base", default=str(DEFAULT_REVIEWS))
    ap.add_argument("--current-digest", default=None)
    ap.add_argument("--checks-evidence", default=None)
    a = ap.parse_args()
    try:
        r = SessionReview(a.review, a.base)
        rows = r.rows
    except ValueError as e:
        print(json.dumps({"faults": [str(e)]}))
        return 2
    if not rows:
        print(json.dumps({"faults": [f"unknown review {a.review}"]}))
        return 2
    try:
        if a.verb == "resolve":
            print(json.dumps(r.resolve(current_subject_digest=a.current_digest,
                                       checks_evidence=a.checks_evidence), indent=2))
            return 0
        if a.verb == "findings":
            print(json.dumps(r.finding_state(), indent=2))
            return 0
        for row in rows[-5:]:
            print(json.dumps(row, sort_keys=True)[:220])
        return 0
    except ValueError as e:
        print(json.dumps({"faults": [str(e)]}))
        return 2


if __name__ == "__main__":
    import sys
    sys.exit(main())
