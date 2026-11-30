# Completion Apply Fence (`review_apply`)

`review_apply.apply(...)` bridges `review_completion.assess(...)` (`Decision.ELIGIBLE`)
to a durably recorded completion in `review_jobs.Store`.

## State Transitions

```mermaid
stateDiagram-v2
    invocation_started --> apply_intent : apply_intent (reaped_exit==0, !unresolved)
    apply_intent --> applied : record_applied (terminal)
    apply_intent --> suspended : suspend / stop (unresolved=true)
```

## Fence & CAS Contract

1. **Durable-log-first reconciliation:** Before resolving `subject_root` or acquiring
   the review lock, `apply(...)` pins the protected snapshot parent (`store.root / 'snapshots'`,
   `0o700`, owned, pinned by `(st_dev, st_ino)`) and checks the job store's operation log.
   Replaying with the exact `(apply_intent, record_applied)` UUID pair reconciles to
   durable state without re-running `effect` (even if `subject_root` was later removed),
   and cleans the recorded snapshot directory if `state == 'applied'`. Any
   `record_applied` UUID already used or reserved holds (`operation_identity_reuse`).
2. **Private CAS & injected verifier (`Store._apply_intent` / `Store._record_applied`):**
   Generic `Store.change` refuses `apply_intent` and `record_applied`. `Store._apply_intent`
   requires a `verify(state)` predicate returning literal `True` under the job lock, persists
   and reserves `apply_operation_id`, `record_operation_id`, and the invocation's unique
   `snapshot_dir` (`<apply_operation_id>.<random>`), and enforces
   `subject_digest == attempt.local_subject_digest` and `data.apply_operation_id == request.operation_id`.
   `Store._record_applied` binds to the reserved `record_operation_id` and `apply_operation_id`.
3. **Review-then-job lock ordering & Bridge validation:** On a fresh apply, `apply(...)` pins
   `subject_root` (`O_NOFOLLOW`, private directory) and acquires `review_lock(review)` before
   `store._locked()`. Under both locks it runs the injected `verifier(review, decision, state)`
   (or `verifier(review, decision, state, tip=...)` when the callable accepts `tip`, receiving
   the validated intake tip dict without reacquiring `review_lock`; the verifier MUST NOT
   reacquire `review_lock`, e.g., by calling `review.tip_from_intake()`, and must return literal
   `True`), checks preconditions, validates the canonical tip intake together with `review.rows`,
   validates the persisted Bridge plan (`intent.json`), durable Bridge identity (`bridge_root`,
   `plan_digest` in `stage`), artifact manifest (`manifest.json`), and provenance receipt
   (`provenance-*.json`) against the sealed job, attempt, scope, and reviewed bytes, and reads
   pinned immutable files via directory-relative `O_NOFOLLOW` opens (`st_nlink == 1`, non-writable
   mode).
4. **Snapshot lifecycle & final live read:** Under the fence, `apply(...)` materializes a unique
   snapshot directory (`<apply_operation_id>.<random>`) inside the pinned snapshot parent via
   directory-relative `O_NOFOLLOW` operations (`0o400` files in `0o500` directories), rehashes
   the snapshot, re-reads live subject files via directory-relative `O_NOFOLLOW` opens checking
   enrolled root, file safety, and `(st_dev, st_ino)` identity, rehashes the snapshot, and
   commits `apply_intent` only when the intent AND one terminal event fit the store's history and
   byte bounds (otherwise `storage_reserve_unavailable` holds before any effect). Cleanup is
   governed by durable state: no recorded intent for this directory -> delete only this
   invocation's directory (an exact retry also removes stray entries of the same apply operation,
   under the review fence); intent durable and not applied -> confirmed suspension with the
   snapshot retained as evidence; `applied` -> delete the recorded directory.
5. **Effect & Receipt:** `apply` keeps its verified snapshot directory descriptor open from
   verification until after the post-effect rehash. After releasing both locks, `effect(intent)`
   runs once synchronously and read-only under C12, receiving:
   - `job_id`, `review_id`, `attempt_id`, `apply_operation_id`, `decision_sha256`, `review_head`,
     and `subject_digest`;
   - `snapshot_dir_fd`: an `os.dup(...)` of the verified snapshot directory descriptor allocated
     before committing `apply_intent` and owned by the callback upon handoff (the callback MUST
     close it on every exit; `apply` closes it on any exit before handoff and never after handoff);
   - `snapshot_manifest`: sorted list of relative POSIX file names in the snapshot.
   No absolute snapshot pathname, live descriptors, or live subject path is passed. The callback
   must open manifest files via `dir_fd`-relative `O_NOFOLLOW` opens. Post-effect rehash uses
   `apply`'s own open snapshot descriptor. Snapshot permissions (`0o400`/`0o500`) make the
   snapshot immutable to the extent POSIX permissions allow for the duration of `effect` (no
   stronger kernel/ACL claim against same-UID writers). Bracketing snapshot hashes before and
   after `effect` detect persistent changes only; any post-intent snapshot verification or I/O
   failure routes through confirmed suspension (`_suspend_unresolved`), and `Store._record_applied`
   records `digest(effect_receipt)`.

## Post-Intent Stop & Failure Semantics

- **Stop or suspend after `apply-intent`:** `stop` from `apply-intent` sets `stopped=True`,
  advances `generation` and `revision`, transitions to `suspended`, and sets `unresolved=True`.
  `suspend` from `apply-intent` advances `revision` only and sets `unresolved=True`.
- **Any failure after an `apply_intent` attempt is settled from durable state** (exact operation
  UUIDs, re-read under the job fence). Intent committed -> confirmed suspension (`unresolved=true`):
  a lost suspension acknowledgement or a concurrent stop is accepted on readback; the callback is
  never re-run. Intent not committed (verification refused, lock acquisition busy before the
  transaction opened, or the log shows no intent) -> the own snapshot is removed. A `store_busy`
  that was not raised before the transaction (for example one raised by the `after_commit` seam)
  is not proof of no commit: the outcome is read back from the log under the fence and settled as
  committed (suspension, snapshot kept) or absent (snapshot removed) (R16 item 5). Intent ownership
  (the flag that routes to settlement) is set before any checkpoint that follows the intent CAS, so
  an ordinary checkpoint error still settles the attempt (R16 item 4). Unknown (store unreadable) -> a CAS-guarded
  suspension is attempted (it only applies at the post-intent revision); if it cannot be confirmed
  the call holds `unresolved_unconfirmed` and keeps the snapshot. That hold is never a success, and
  a store that stays unwritable cannot be settled by this process: `recover()` does it later.
- **Callback failure** (an exception becomes `effect_failed`) -> confirmed suspension, once the
  job fence is free. No automatic retry of `effect` ever occurs.
- **Callback and receipt-serialization interrupts (R2 mapping, R15 item 7).** A `BaseException` that
  is not an `Exception`, raised by the callback or by serializing its receipt, is settled first and
  then re-raised as a payload-free builtin. Classification is by exact type (`type(exc) is X`):
  never `isinstance`, never `exc.__class__`, so a class that reports itself as a builtin, or any
  subclass, is not trusted. Trusted: `KeyboardInterrupt()`, `SystemExit(code)` (the code only when
  it is an `int`, else `None`), `GeneratorExit()`. Anything else maps to `Hold('callback_interrupted')`.
  An ordinary `Exception` from the callback maps to `Hold('effect_failed')`; the same exact-type rule
  decides it. The callback's own class is never called again, because its `__init__` or `__str__`
  may carry data.
- **Replacements are raised after their handler exits (R15 item 8).** On the callback, receipt
  serialization, record and suspension-error paths, the replacement is decided inside the `except`
  block and raised after it. A settlement step returns its `Hold` code to the caller (`_settle_outcome`),
  so no context chains from the failing step. Those replacements therefore have `__context__` and
  `__cause__` both `None`, and their formatted traceback carries no callback or receipt payload.
  Pre-callback holds are fresh bounded `Hold`s raised after their handler exits (R16 item 7). A
  captured exception is never re-raised, and `from None` inside a handler is not enough, because it
  hides only the display of `__context__`. A malformed private Bridge plan (invalid JSON) therefore
  escapes with `__context__` and `__cause__` both `None`, and its traceback carries no plan bytes.
- **Raw receipt is dropped before a raise (R16 item 8).** `apply` clears its local reference to the
  callback result after the digest is taken, and before an `invalid_effect_receipt` raise, so no
  frame local keeps the raw receipt in a traceback formatted with locals.
- **Settlement is one bounded fence acquisition (R1 + item 1).** After callback return (or raise),
  `apply` acquires the job fence ONCE, waiting with a non-blocking `flock` and a short sleep until a
  monotonic deadline of `settle_timeout` seconds (default 60). Readback, classification, record or
  suspension all run under that same acquisition; the fence is never released between them, so a
  competing holder cannot slip in between a probe and its write. A competing holder that releases
  within the timeout is settled by `apply` itself. A holder still present at the deadline is
  crash-class under R1: nothing is written, the liveness marker is released, and `settlement_pending`
  is held (never success).
- **`settlement_pending` is N1 (R3), and the controller recovers it.** The attempt stays recoverable,
  and the controller runs `recover()` for every `settlement_pending` outcome. It cannot cause B1 or B3:
  the effect has run at most once, no success is claimed, and `recover()` decides from durable state.
  It is the same outcome when durability fails past the deadline, because the settlement cannot confirm
  a terminal state in time. `recover()` then confirms, or holds `durability_unconfirmed` while the sync
  fault persists.
- **`settle_timeout` is validated before any intent.** It must be an `int` or `float`, not `bool`,
  finite, and `>= 0`. Anything else holds `invalid_settle_timeout` with no intent and no callback.
- **Suspension retries until confirmed or the original deadline (R15 items 1 and 3).** Each round
  reads back with a sync first, and a failed read is never taken as absence. Only an intent-only
  state (committed intent, not unresolved, carrying the token) earns the exact suspension CAS, which
  reuses one operation UUID so a lost acknowledgement replays. Such a state always gets at least one
  CAS attempt, even past the deadline or with `settle_timeout=0`: the deadline bounds retries only
  (R16 item 2). A positive budget spent before the first write still makes that one attempt. The
  rounds repeat with no fixed count until a suspended, unresolved state carrying the token is
  confirmed, or the ORIGINAL settle deadline passes. A one-shot fault costs a round, and storage that recovers within the remaining
  budget ends suspended. On expiry the settlement holds `settlement_pending` (R3). A state that is
  neither intent-only nor the confirmed suspension holds `unresolved_unconfirmed`. `recover()`, which
  has no settle budget, holds `durability_unconfirmed` or `unresolved_unconfirmed` by its last failure.
- **`record_applied` failure (R15 items 1 and 3).** Under the held fence, the exact durable record
  decides, through a synced read. If the record committed (`applied`, with this receipt, binding and
  snapshot), `apply` returns a reconciled receipt and cleans the snapshot. If the record did not commit,
  the exact suspension is confirmed by the same settlement loop, then the error is raised. A failed
  post-commit `fsync` is never a success: the settlement keeps reading back and retrying until the
  original deadline, then holds `settlement_pending`, and the snapshot is kept for `recover()`.
- **Durability before a reconciled result.** Every reconciled terminal result, and every snapshot
  removal made on the strength of durable state, is preceded by a DB-file and directory `fsync`
  under the job fence. This covers exact replay (including the store's reconciled `record_applied`
  branch, and `Store.change` and `Store.admit` exact or idempotent replays that report an
  apply-terminal state), `recover()`, suspension readback, and `Store.get()` (R15 item 6). `get()`
  returns an `applied` or apply-related `suspended` state only after its durability is confirmed under
  the job fence; a failed sync holds `durability_unconfirmed`. Every path keeps the snapshot.
- **Exact retry** with the same `operation_ids` reconciles to durable state (both in preflight and
  in the reconciled-CAS branch if another caller committed intent after preflight):
  - `applied` -> returns the reconciled receipt with `apply_receipt_sha256` and cleans the recorded
    snapshot directory (after the durable sync above).
  - `suspended` -> returns the reconciled suspended receipt (`in_progress=False`).
  - `apply-intent` -> probes the `flock`-backed liveness marker: if held (`live`), returns
    `Receipt(job_state=..., reconciled=True, in_progress=True)` without suspending or re-running
    `effect`; if not held (`crashed`), performs confirmed suspension (`unresolved=True`,
    `in_progress=False`) and retains the snapshot as evidence.
- **`recover(store, operation_ids, *, review)`** classifies one attempt from durable state and
  liveness under the review -> job fence:
  - `abandoned`: no `apply_intent` exists for the operation; stray snapshots of that operation are
    removed.
  - `live`: `apply_intent` committed, `record_applied` did not, and the `flock`-backed liveness
    marker is still held by an applying process; recovery touches nothing (`apply-intent` remains
    active) and never runs `effect`.
  - `suspended` (crashed -> suspended): `apply_intent` committed, `record_applied` did not, and the
    liveness lock is not held (crashed or missing, or already suspended); recovery confirms
    suspension (`unresolved=True`) and retains the snapshot as evidence. `effect` is never re-run.
  - `applied`: `record_applied` committed; the recorded snapshot directory is removed (after the
    durable sync above).
  - Interrupted terminal transactions: if `store._locked()` finds a rollback journal
    (`unfinished_storage_transaction`), `recover()` invokes `Store._recover_interrupted_transaction()`
    under the job `flock`. A journal carrying the SQLite rollback magic is rolled back by opening the
    database. A journal whose first byte is zero is SQLite's not-hot state (the journal was never
    synced, so no database page was overwritten) and is removed. Any other journal, including a hot
    journal SQLite leaves in place, holds `store_corrupt`. The full hash chain and genesis are
    re-verified before settling.
- **Asynchronous interruption is a crash, and signals are deferred (R2, R15 items 4 and 5).** A
  `KeyboardInterrupt` or signal-raised exception at any point after `apply_intent` is attempted is
  treated as process death: it may leave `apply-intent` with `unresolved=false` and an unlocked
  liveness marker, and `recover()` settles that exact state (confirmed suspension, or `applied` if
  `record_applied` committed). Exact replay's liveness probe, its crash suspension and the fence
  cleanup run inside the same mask (R16 item 6). An ordinary checkpoint error after the intent CAS
  settles in-process; the `after_settled` seam runs only once a failed-record settlement is complete
  (R16 item 4). On top of that, `_masked_signals()` (SIGINT, SIGTERM, SIGHUP, SIGQUIT
  blocked with `pthread_sigmask`, previous mask restored in `finally`) covers the intent commit
  through the call to `effect()`, the confirmed settlement, the outermost liveness and
  snapshot-descriptor cleanup, and `Store`'s terminal-write cleanup, including the job fence release.
  The mask is lifted only around the `effect()` call itself (`_unmasked_signals()`). Before that call,
  `apply` checks for a pending masked signal. If one is pending, the callback is NOT entered: the
  attempt settles suspended under the mask (zero callbacks), and the signal is delivered when the mask
  is released after settlement. A signal delivered inside the callback is settled under the mask as
  above. `recover()` masks the review-lock acquisition, its release, and the journal helper, taking the
  mask before the lock and releasing it after the lock is closed. The mask is a documented no-op off
  the main thread.
- **Liveness and fence release are not reordered by a signal.** An interrupt inside the masked
  sections cannot leave the attempt classified `live` after the frame exits, because the outermost
  guard closes the liveness marker first and the close is deferred, not skipped.
- **Provenance:** every scoped path's blob, mode, size and digest in the artifact manifest and the
  provenance receipt are re-derived from the verified commit tree with the capture code's bounded
  traversal; a receipt whose bytes match while the tree names another blob or mode holds
  `missing_staging_binding`.
- Assumes same-UID POSIX storage (C12) and caller-supplied synchronous, read-only, idempotent `effect`.
- Fresh apply requires the source repository's commit object to be retained through apply.

## Known Limitations

1. **Exact-replay liveness probe vs. concurrent completion (N1):** Exact replay releases the job
   fence before probing the liveness marker. If a concurrent winner commits `record_applied` and
   releases its liveness `flock` in that window, the replay attempts CAS-guarded suspension at the
   stale `apply-intent` revision and holds `unresolved_unconfirmed` for an already-applied job
   (fail-closed; re-reading or re-running `recover()` settles to `applied`).
2. **Inherited `flock` across `fork` (N1):** Liveness uses a `flock` on the per-attempt marker
   file. Close-on-exec closes the descriptor at `exec`, and the `flock` is released only when every
   descriptor of that open file description is closed. A child that only `fork`s (no `exec`)
   inherits the open descriptor and keeps the `flock`, which can keep an abandoned attempt
   classified as `live` until that child exits or closes the descriptor. Hardening binds liveness
   to the applying process.
3. **Unreclaimed liveness marker files on crash windows (N2):** `recover()` sweeps snapshot
   directories on `abandoned` and `applied`, and unlinks the liveness marker only when probing a
   crashed `apply-intent` attempt. Markers can survive three crash windows: before `apply_intent`
   commits (the marker is created during verification), after a committed suspension (`recover()`
   returns on `suspended` without probing), and after `record_applied` commits. Each is unlocked and
   bounded to one per (attempt, apply operation UUID). None is probed as live for another attempt.
   Hardening sweeps unlocked markers under the job fence.
4. **Pre-upgrade Bridge stage exact retry (N1):** An exact retry of a pre-upgrade Bridge stage
   submits extra fields and holds on `contradictory_operation` (deferred to hardening; fresh apply
   Bridge binding remains enforced).
5. **Descriptor slot clear vs. `effect` call interrupt window (N2):** An asynchronous interrupt
   between clearing `snap_holder[3]` and invoking `effect(intent_arg)` can leak the duplicate
   snapshot directory descriptor in that process (bounded fd leak; deferred to hardening).
6. **`SQLITE_FULL` savepoint rollback masking (N3):** When `SQLITE_FULL` rolls back the outer
   transaction, savepoint cleanup in `_apply_intent`'s capacity guard can mask
   `storage_reserve_unavailable` with an operational error (verification still stays gated fail-closed;
   deferred to hardening).
7. **Hot rollback journal has no crash test (N3):** The journal tests cover a pre-commit orphan
   (zero first byte) and corrupt bytes. No crash test makes SQLite leave a valid hot rollback
   journal, which SQLite rolls back when the database is opened. Hardening adds that test.
8. **Journal recovery marked used before the fence (N1):** `recover()` marks its one automatic
   journal recovery as used before `Store._recover_interrupted_transaction()` takes the job fence.
   A contender holding the fence in that gap makes the helper return `store_busy`, and the attempt
   holds `reconciliation_required` until an explicit second `recover()` call. Hardening marks
   journal recovery complete only after the helper succeeds.
9. **Liveness acquisition-to-assignment window (N1):** `_acquire_liveness` returns a descriptor
   that is assigned to the holder only afterwards. A synthetic exception injected at bytecode level
   between those two steps, which the R2 signal mask does not cover, can leave an open descriptor
   that holds the `flock` with no holder to close it. The attempt then reads as `live` until the
   process exits, and a pre-intent interrupt in that window leaves the same UUID blocked (hold
   `settlement_pending` or `reconciliation_required`). Hardening passes the descriptor across the
   callback boundary and closes it from one owner.
10. **Signal mask scope (N1):** `_masked_signals()` masks only the calling thread, and only on the
    main thread. A process-directed signal that another thread accepts runs the Python handler at the
    next bytecode boundary of the main thread, so it is not deferred. Hardening adds a
    process-level signal policy for multi-threaded hosts.
11. **Callback runs unmasked; default-action signals kill the process (N1, R4a):** The callback runs
    with SIGINT, SIGTERM, SIGHUP and SIGQUIT delivered, by design (R2), so a user can interrupt their
    own callback. A masked signal that arrives after the pending check and before `_unmasked_signals()`
    unblocks is delivered at the unmask, before the call, and the callback does not run. A
    default-action signal (SIGTERM, SIGHUP, SIGQUIT) that arrives in that instant, or while the
    callback runs, terminates the process. That is process death: crash-class under R1, settled by
    `recover()` (confirmed suspension, or `applied` if `record_applied` committed). A catchable SIGINT
    settles on the interrupt path before it propagates. No code path yields success from this.
12. **`settlement_pending` retention (N1, R3, R4b):** An attempt that ends `settlement_pending` depends on
    the controller calling `recover()`. A controller that never does leaves the attempt recoverable but
    unsettled. This is the R3 ruling, not a B-class defect. R4b extends it to persistent storage failure
    under an acquired fence: a failed `record_applied`, or a suspension that cannot be synced or written
    before the deadline, ends `settlement_pending` with the snapshot kept for `recover()`. A storage
    failure never yields success, and the exact suspension CAS is still attempted at least once
    whenever readback confirms an intent (R16 item 2).
13. **Traceback frame-locals exposure in `capture_locals` / debugger (N3, R5):** Three bounded
    frame-locals windows remain reachable only via `traceback` with `capture_locals=True` or a
    debugger (never emitted to logs, stdout/stderr, exception messages, or default tracebacks):
    (a) post-callback `effect_receipt` during `after_effect` / snapshot rehash (cleared in
    `finally`), (b) `verify_hold` (stores only `exc.code`), and (c) parsed Bridge `plan` inside
    `_verify_staged_review_binding` during `recover()` (cleared in `finally`, `recover()`
    re-raises a fresh `Hold(code)`).
