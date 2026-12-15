# Composer managed advisory review

Composer's source entry accepts a trusted local managed runner for an
unreviewed advisory batch. The request carries the canonical snapshot,
the brief, the full outbox basis digest, the selected route and an
invocation identity. The runner receives immutable bytes. It must bind
those bytes and the route to the admitted job, native account and
supervised launch.

Before calling the runner, Composer retains the request digest in a
durable managed intent for the batch. If the result is missing or
ambiguous, either entry path holds that batch for reconciliation.
A caller change cannot turn a managed retry into a direct subprocess
invocation. A caller explicitly supplying an unavailable runner also
holds before invoking a transport. An accepted advisory marker can satisfy a replay of the same
batch.

A result needs successful exit, the exact request digest, bounded
verdict bytes, qualified native attestation covering the exact
session, account, host, model and effort, a journal-joined terminal
receipt, and a confirmed durable lease release (`released` with the exact
terminal reference). Managed reviewer output is stored in private
evidence storage (`0o600` files in a `0o700` directory); board, stdout,
and hold sinks receive only allowlisted metadata and fixed diagnostics.
The existing verdict and outbox checks apply after managed execution.
The marker remains advisory triage.

For `settlement_pending` or post-grant crash outcomes, the controller runs
`Dispatcher.recover()` automatically at the start of the next managed tick
(using the binding written durably before launch into `<dispatch_root>/recovery/`, inside the private evidence root) to
reconcile the journal to a durable terminal disposition (`unresolved`) without
retrying or releasing the lease, or to finish lease release if
`terminal-evidence.json` is already durable; unbound intents and prepare-time
holds are cleared durably, and every decision is recorded in
`<dispatch_root>/recovery/ledger.jsonl`. A result the controller refused is
never forgiven by recovery: it stays a named hold for that batch.

The source tests exercise Composer's entry, the actual supervised
dispatcher and a local child under an invented native identity. Since round D1
the installed tick assembles its own production dispatch for the Claude route
(`composer_managed_assembly`, see `docs/spec-composer-managed-callsite.md`): the
registered producer and verifier, the job store, the dispatcher, the admission
reservation and the native decoder, all from the enrollment. The legacy direct
reviewer stays in `composer_review.py` for current production and is out of the
audited surface; once the managed enrollment marker exists it refuses and runs no
subprocess.

## Managed attempt lifecycle (the durable state machine)

Recovery is a function of durable records and nothing else:
`_derive_attempt_state(batch_dir, authority)` reads (never writes, never creates
a directory) and returns ONE state; `_RECOVERY_ACTIONS[state]` is that state's
ONE action. An action that advances the records (settling the journal,
releasing the lease) re-derives, at most four times; every other action ends
recovery for that batch. `test_managed_attempt_states.py` drives all 22 states.

**Records.** I = batch intent `reviews/batch-X/managed-review-intent.json`;
B = binding `<root>/recovery/binding-X.json`; K = kept decision
`recovery/{refused,unresolved}-X.json`; J = hash-chained op journal
`<root>/ops/<op>/journal.jsonl` (`opened`, `child_started`, `child_exited`,
`outcome`, `native_attested`); U = `journal.unresolved.json`; T =
`terminal-evidence.json`; L = the authority's lease row for the exact
(attempt, job, binding) tuple: `absent`, `reserved`, `starting`, `expired`,
`cancelled` (RELEASED, no terminal ref), `terminal` (RELEASED with ref),
`mismatch` (any other tuple or state); M = `dispatch.json`.

**Forward write order** (each write durable, file then directory, before the
next): I (exclusive create of `managed-review-intent.json` inside a private
0700 staging directory of the batch, fsync, `link` to the batch, never
replacing; staging removed; then batch and reviews dirs; a crash leaves only an
ignorable staging entry, swept by the next publish)
→ B → L `reserved` → J `opened` → `broker.json` (pid, start time, process group, boot id: the launch identity, fixed BEFORE the grant) → store authorize → L
`starting` → grant byte → J `child_started` → J `child_exited`, `outcome`,
`native_attested` → T → L `terminal` (release with the journalled digest,
read back) → M (exact bytes carrying the 8-field acceptance: operation, job, attempt, lease binding, request, terminal reference, batch directory, outbox digest; temp then rename; the previous marker is never
retracted before the new one is renamed, and only the exact attempted bytes
are ever retracted) → recovery-ledger row `accepted_marker_cleared` (the
forward path's acceptance decision, durable before it is accounted) →
`record_success` → clear (unlink I, fsync batch dir, unlink B and K, fsync
recovery dir). A kill after M therefore leaves either I (recovery settles it and
appends its own decision) or that row; if the clear fails the marker is
retracted and the kept intent's recovery appends the superseding row, so the
LAST ledger row for a batch is always the truth. The barrier executes only after the grant byte and EOF, and
the grant byte is written only after L committed `starting`.

| state | durable records (derivation order) | the one recovery action |
|---|---|---|
| LOOKUP_ERROR | any lookup failed with an error other than ENOENT/ENOTDIR | preserve all; `hold:managed-recovery-pending` |
| NO_EVIDENCE_ROOT | no enrolled evidence root | preserve; reconcile |
| INTENT_ABSENT | I confirmed absent | none |
| KEPT | I, K | preserve; reconcile (`refused_kept`/`unresolved_kept`) |
| INTENT_UNREADABLE | I unparseable, B absent | preserve; `hold:binding_invalid` |
| INTENT_NO_BINDING_PROMISE | I (runner writes no binding), B absent | preserve; reconcile |
| INTENT_UNBOUND | I promising B, B confirmed absent | clear (`intent_without_binding_cleared`): B precedes every effect |
| BINDING_INVALID | B unparseable or not bound to I / the pinned root | preserve; reconcile |
| AUTHORITY_UNREACHABLE | I, B; L read failed | preserve; pending |
| UNOPENED_CANCELLABLE | I, B, no `opened`; L absent/reserved | cancel, confirm, clear (`no_effect_cleared`); else pending |
| UNOPENED_SETTLED | I, B, no `opened`; L cancelled/expired | clear: the row is itself a tombstone |
| UNOPENED_CONFLICT | I, B, no `opened`; L starting/terminal/mismatch | preserve; reconcile (`starting_without_journal`, `terminal_release_without_journal`, `lease_tuple_mismatch`) |
| JOURNAL_MALFORMED | J broken (a torn tail included) | settle through `Dispatcher.recover` |
| OPENED_PRE_GRANT | J `opened` only; L absent/reserved/cancelled | cancel, confirm, clear: no grant was possible |
| OPENED_GRANTED | J `opened` only; L starting/expired | settle with `authority_state`: live child holds, ambiguous launch settles unresolved |
| OPENED_CONFLICT | J `opened` only; L terminal/mismatch | preserve; reconcile |
| STARTED | J `child_started`/`child_exited` or U, no `outcome` | settle, re-derive |
| SETTLED_NOT_OK | J `outcome` not ok/exit 0 | persist K `unresolved`, count the failure once; reconcile |
| SETTLED_OK_NO_TERMINAL | J `outcome` ok, T absent | preserve; reconcile (`missing_terminal_evidence`) |
| TERMINAL_UNRELEASED | ok + T; L starting | verify through the evidence barrier, release with the digest, read back, re-derive |
| TERMINAL_RELEASED | ok + T; L terminal | verify (ref = digest); clear only when M's acceptance names THIS binding and the verified terminal reference AND re-verifies in full (`accepted_attempt`), else keep (`_unaccepted_kept`) |
| TERMINAL_CONFLICT | ok + T; any other L | preserve; `hold:managed-terminal-unverified` |

**Confirmed cancellation.** A cancel clears only when the cancellation is
durable at the authority: the read-back row is this tuple `cancelled`, or the
row is absent AND either the authority ACKNOWLEDGED its committed cancellation
tombstone (`ReleaseReceipt.cancelled`, the remote authority's `"cancelled"`
response key) or the store commits reservations in-process
(`LeaseStore.reservations_in_process`). Anything else is `release_failed` and
keeps every record.

**Grant-to-`child_started` cut** (`Dispatcher.recover(authority_state=...)`):
a lease that never left RESERVED (`absent`, `reserved`, `cancelled`) is a
confirmed pre-grant cut (`Hold('pre_grant_cut')`, nothing written); a
`broker.json` identity whose ORIGINAL process group still has a running member
is `Hold('launch_child_live')`. A process is (boot, process group, pid, start
time): a zombie leader or a reaped one is not running, a changed boot or a new
group leader on the recorded pid proves the group gone, and unknown visibility
holds (`child_identity_unverifiable`), never settles. Once the original group
is gone the attempt settles; anything else is an ambiguous launch, which
settles to a durable `unresolved` outcome or holds. A missing `broker.json`
beside a STARTING lease is ambiguous, never a pre-grant proof. After
`child_started`, a managed recovery that finds the process group gone with no
observed exit (FROZEN-GATE §6.2 P8) records `unresolved`
(`child_exited_unresolved`), never `not_accepted`: the child's effect is
unknown, so the lease stays STARTING and the batch is kept for reconciliation.
The unmanaged dispatcher keeps its `not_accepted` reading of a vanished group.

**Acceptance is believed only through `accepted_attempt`.** Replay
(`already-reviewed`), `read_managed_artifact` and recovery clearing all call the
evidence barrier with `require=("accepted_attempt", ...)`: phase 1 reads the
durable marker and requires its acceptance to name every identifier the caller
holds and to agree with the marker's own attempt id, artifact attempt id,
batch directory and outbox digest; phase 2 runs the FULL terminal verification
(journal, job-store exit receipt, both capture seals, terminal file, RELEASED
lease row of the pinned authority) bound to the acceptance's identifiers and
re-reads the very same marker. No pinned authority, a lease authority
unavailable, an unreadable exit receipt or a missing capture is never success.

**Recovery ledger.** Appends take the ledger's own exclusive `flock` (every
caller also holds the review lock). Before appending, a tail without a newline
is repaired: a complete row only gets its newline; a confirmed torn tail is
recorded (length and digest) in `recovery/ledger.repairs.jsonl`, durably, and
only then truncated to the last complete row. A crash inside the repair leaves
the torn tail for the next append to repair again.

**Cycle 5b.** The accepted-attempt barrier also RE-DERIVES the batch directory and
outbox digest: `ManagedReviewRequest.digest` is recomputed from the marker's batch,
the acceptance's batch directory and outbox digest and the verified terminal
record's input digests, and must equal the verified request digest (consistent
copies in the marker prove nothing). After `child_started`, a reused pid settles
only once the original group has no live member; a missing or corrupt pre-start
identity holds (`launch_identity_unverifiable`). The broker binds the working
directory by descriptor (O_DIRECTORY|O_NOFOLLOW after resolution), the child
enters it through `/proc/self/fd/N`, and `/proc/<pid>/cwd` must match the
recorded (dev, ino) before any grant. The lease authority accepts only closed
value formats (ids, sha256 digests, challenges, every reservation field) and
answers a begin or release that does not match the STORED lease without any
ledger write. The recovery repair log's own torn tail is repaired like the ledger's.

## Absence versus error

Across the stager's whole closed module set, only ENOENT/ENOTDIR on the exact
path means absent. Every other lookup error raises, or is a hold, a verifier
refusal, or a fail-closed reading; it is never absence, and no record is
removed on it. `Path.exists`/`is_dir`/`is_file` and the `os.path` predicates
swallow every OSError and are not used. `test_absence_vs_error.py` enforces this
structurally (an AST scan with a counted, categorised allowlist of the handlers
that do not raise) and behaviourally (EIO injected into recovery, the orphan
sweep, the cleanup, the dispatch entry, the dispatcher and the configuration
loader, where an unreadable activation pointer is neither genesis nor
"no checkpoint").

**The evidence barrier (S1, re-checked).** Every release, accept and replay
point calls `_verify_attempt_evidence_detail` (directly, or through
`verify_attempt_evidence`): the runner's release, the authority's `_derive`,
`_dispatch_run` before publication and on replay, `read_managed_artifact`, and
recovery (`_verified_terminal` for both TERMINAL actions; `_accepted_durably`,
which now requires the attempt's artifacts, for the clear). It reads only
durable, attempt-bound state: the journal, `terminal-evidence.json`, the
marker and every artifact are read through one descriptor that is fsynced
(then its directory) before the bytes are believed; the job store must be the
one journalled in `native_attested.store_root`; the artifact reader returns
the very bytes it verified (no fallback re-read). An authority without an
evidence root cannot run the barrier and holds
`hold:managed-terminal-unverified` before acceptance (it was skipped before).
`test_managed_hardening_a_managed` checks the barrier calls on the AST call
graph.

## Known limitations

- **Cycle 5c.** Served artifacts are checked against the verified terminal evidence:
  `verdict.md` must be the attested output (managed output must be UTF-8),
  `native-session.json` the journal session, and `verdict.json` is re-derived from
  the digest-verified snapshot and `verdict.md`; its `route` and `at` fields are
  display metadata, not verified (N3) — superseded in cycle 5d: the managed
  `verdict.json` is canonical (sorted keys, no timestamp, the request's route from the
  batch's private `route-<request>.json`, written before launch) and must equal its
  re-derivation byte for byte; each artifact is read once and the checked buffer is
  the one served. The lease authority binds an op id to its raw request digest
  before any schema validation. The lease authority's ledger keeps a request
  value only once it is verified equal to the stored lease, everything else as a
  sha256 (unsalted: low-entropy ids can be guessed from it; N3), and binds every
  operation id, including a no-effect refusal, to its request digest.

- **Working-directory binding is Linux-only and requires procfs (cycle 5c).** The
  broker opens the reviewer's working directory with `O_PATH|O_DIRECTORY|O_NOFOLLOW`
  (an execute-only directory works), enters it through `/proc/self/fd/N`, verifies
  `/proc/<pid>/cwd`, and the barrier closes every inherited descriptor above 2
  before exec (the executable's own descriptor is kept only for `#!` scripts). A
  host without a mounted, usable procfs is unsupported.

- **Executables are replaced atomically (R10, N1).** The descriptor binding
  covers atomic pathname replacement of an installed executable (a new inode).
  Modifying an installed executable IN PLACE by the same OS user changes what a
  bound descriptor runs; that is same-UID tampering under R6/C12 and out of
  scope. Executables must be installed by atomic replacement.
- **Cycle 5 (N1/N3, recorded):** two managed ticks probe legacy presence one at
  a time (`review-presence-probe.lock`); failing to obtain that lock within 5 s
  reads as `legacy-review-active` (a misreport, fail closed). An agent-class
  configuration change needs a verified predecessor release; only the owner may
  found or repair the chain, and a corrupt activation pointer holds every accept
  until reconciled. Legacy markers with the earlier three-field acceptance hold
  `hold:managed-reconciliation` on replay and recovery.

- **Pre-effect holds and automatic recovery (rounds D2, D2b):** `_run_managed_review` writes `managed-review-intent.json` before invoking the runner, and `ManagedComposerRunner.run` writes the binding durably into the evidence root's `recovery` subtree before `Dispatcher.dispatch`. A prepare-time typed hold clears its own intent immediately. At the start of every managed tick, any leftover intent without a binding is cleared durably (provably no effect ran), and any bound intent is recovered via `Dispatcher.recover(operation_id, store=...)` and `ManagedReceiptAuthority.verify_for_recovery`, recording each outcome in the evidence root's recovery ledger; the tick then goes on to its own work. Remaining limits: (1) a crashed post-grant attempt that settles to `unresolved` leaves its lease `STARTING` until operator/authority reconciliation; (2) a crash after `child_exited` (`ok`) but before `terminal-evidence.json` is written holds `hold:managed-reconciliation` because the native session/attestation is not yet published; (3) after a crash that left a verified terminal record the controller never accepted, recovery finishes the release but preserves the intent (`hold:managed-reconciliation`): the verdict is not applied and the batch is not reviewed again until an operator reconciles it (N1); however, a marker that is visible after a crash, matches the current binding exactly (`lease_binding_id`, `attempt_id`, `request_sha256`), and is fsynced (file and directory) by recovery before acceptance IS accepted (it is then durable and true), while any non-matching marker is ignored and refusal/unresolved markers take precedence; (4) a crashed or unsuccessful attempt, and every refused result, is preserved the same way (round D2c).
- **Acquisition clock-tick boundary (`native_auth_observation.py`, N1, fixed in hardening round A):** `observe_native_auth` takes an optional `clock`; when given, it is sampled again AFTER the producer returns and that sample, never the pre-acquisition one, judges future-dating, freshness and lease expiry (the sample may not run backwards, and an unreadable clock holds). A caller that passes no `clock` keeps the single pre-acquisition sample, and an acquisition that crosses a clock boundary is still rejected there.
- **Off-main-thread signal masking (`review_invocation.py`, N1/R2):** `pthread_sigmask` around critical settlement and cleanup sections is a no-op when invoked off the main thread.
- **Native join (`test_composer_managed_runner.py`, N3):** the runner-level join tests use fixture producers and decoders. The production Claude decoder (session transcript attestation, journal-keyed record key) is exercised end to end by `test_composer_managed_assembly`; account and host identity are controller-bound (N1, see the callsite spec).
- **Instance-bound registrations only (`composer_managed_runner.py`, `auth_run_admission.py`, B4):** The managed path accepts only `QualifiedProducerRegistration` (live producer, log and verifier objects, refused as strings). A plain producer-code entry is refused at construction. The runner also requires the reservation's challenge to carry the registration's instance digest (`code:digest:random`) and the admission controller to require instance binding. Binding is the DEFAULT of `AdmissionController`: it has no public switch and refuses a reservation without producer code and digest and a begin whose challenge or evidence is not instance-bound. A distinct but registered producer, log or verifier issues evidence for a different digest and is refused by both the runner and admission. The only ways to admit a code-only entry are the module constant `composer_managed_runner._CODE_ONLY_REGISTRATIONS_ALLOWED` and the factory `auth_run_admission._test_only_unbound_admission`; production never references either (a test greps the production modules to prove it).
- **Receipt authority (`composer_review.py`, B3):** `main(managed_review=..., receipt_authority=...)` requires a `ManagedReceiptAuthority` the controller pins from its validated enrollment or configuration (the dispatch evidence root and a pinned lease store). The entry holds `hold:managed-receipt-authority-unpinned` before any effect when it is missing, and re-derives each terminal receipt from the on-disk journal chain (start, exit and outcome rows) and the RELEASED lease row with that authority. The runner's own `verify_terminal_receipt` is not consulted: a runner that fabricates a receipt and answers True from its own verifier holds with `hold:managed-terminal-unverified`. The runner's method remains an in-process check of what it issued. The authority also binds each receipt to the CURRENT request digest, the exact returned output and the claimed exit status: the runner writes a durable `terminal-evidence.json` into its operation directory before the lease release, whose canonical digest is the lease terminal reference; the authority re-reads the sealed stdout capture and the `child_exited` row from the journal and requires the evidence record's request digest, sealed-capture sha256, returned-output sha256 and exit code to match the arguments of this dispatch (`verify(term, request_digest=, stdout=, returncode=)`; the returned output must be the sealed capture or the body it ends with). A valid receipt replayed for another request, output or exit holds.

- **Recovery of an incomplete marker write (`broker_worker_adapter.py`, B2):** a leftover `.journal.unresolved.json.*.tmp` beside a journal with a `child_started` row and no `child_exited` row (a crash between marker creation and rename) settles as a durable `unresolved` outcome with the lease left STARTING. The outcome carries the child identity journaled at start (pid, starttime, boot), so a live process that later reuses the pid is never taken for the recorded child, and no signal is sent.
- **Same-UID pathname swap of the lease database (`auth_run_lease.py`, N1; ruling R6, out of scope):** the descriptor scan cannot prove that SQLite's own descriptor is the pathname-checked file, so a same-UID process that swaps the pathname after verification can defeat the binding; the spec claims no protection against a same-UID adversary.

## Hardening round A (managed-path gate findings 1-16)

- **Durability on every run (B2/B3):** the dispatcher's directory creation syncs the PARENT on every call, created or not, so a retry after a failed sync re-establishes durability. The review marker is trusted by a managed replay only when it covers the full outbox digest (`outbox_sha256`, not just the batch id) and its file and directory are fsynced again at that moment.
- **Decoder failures settle (B2):** the default readback bounds size and bracket depth; any decoder exception (including `SystemExit` and `RecursionError`) settles as a durable `unresolved` outcome with the fixed reason `readback_decoder_failed`, journaled as `readback_failed` with the sealed stdout digest so recovery never re-invokes a decoder on the same sealed bytes. The memory gate runs with a fixed minimal environment (`-I`, `PATH`, `LANG`, `LC_ALL`, `HOME` only), never the native command's.
- **Recovery needs the receipt (B3):** a recovered exit journals `ok` only when `recover(op, store=...)` finds the matching durable job-store exit receipt AND both sealed streams verify; otherwise it persists `unresolved` (`exit_receipt_unverifiable|missing|mismatch`, `capture_seal_*`).
- **Release authority (B3/B4):** the enrollment factory hands the same `ManagedReceiptAuthority` to the runner. The runner requires its dispatcher root to be exactly `<enrolled dispatch_root>/ops` (`dispatch_root` is the evidence root the dispatcher was built on) before any effect, and calls `verify_for_release` BEFORE the lease changes state; the authority compares the native session, account, host, attestation digest and start receipt to the terminal record. Terminal evidence is published once (private temp, fsync, no-replace link, directory fsync); a replay compares and never rewrites.
- **Credential context (B4):** the Claude producer exposes `credential_context()` (its pinned `CLAUDE_CONFIG_DIR` and every `CLAUDE_*`/`ANTHROPIC_*` key it passes; the Codex producer likewise `CODEX_HOME` and every `CODEX_*`/`OPENAI_*` key); the runner refuses a launch environment whose credential-bearing keys (all four prefixes) differ, before dispatch and again at the grant. The executable is bound in round A2 (below).
- **Private data (B5):** typed holds emit only reasons from the closed set `composer_review._FIXED_HOLD_REASONS`; the raw native session is written to the batch's private evidence (`native-session.json`) and the marker carries `session_sha256`; a callback `SystemExit`/`BaseException` is sanitized at the tick boundary to an exit code in 1-255 (0 and non-integers map to 6) with the fixed refusal only, emitted outside the handler.
- **Stager (B4):** `verify` imports only the in-memory bytes it hashed, through the managed tick's verified finder, in an isolated child.
- **Round A2:** (9) `allowed_executables` is REQUIRED in the enrollment policy; the authorizer resolves `argv[0]` by realpath and (device, inode) against the allowlist, and the runner requires it to be the very file the registered producer observed (`executable_identity()`), before dispatch and again at the grant; a producer that names no executable refuses. (14) `observe_native_auth` always samples the producer log's trusted clock after acquisition (`TrustedAcquisitionLog.now()`), floored at the pre-acquisition sample; there is no optional clock parameter and no trusted log holds. (17) `verify` reads the sibling tick source once, checks it against `provenance.tick_sha256` of the trusted manifest (the caller's when given), and hands those bytes to the smoke child. The tick pin sits in `provenance`, outside `package_digest`; with the digest-only form the staged manifest carries the pin, so only the caller-supplied manifest authenticates it.
- **Round D2 (O4, GATE-1 item 15):** `ManagedComposerRunner.run` durably writes the binding (fsync file and directory, inside the evidence root) before launch, binding the batch intent to `(operation_id, job_id, attempt_id, lease_binding_id, store_root, dispatch_root)`. At the start of every managed tick, before selecting new work, `composer_review` recovers any existing `managed-review-intent.json` using only that binding and records every decision in the evidence-root ledger. Remaining limits: a `STARTING` lease settled `unresolved` stays `STARTING` until operator reconciliation; a crash after `child_exited` (`ok`) before `terminal-evidence.json` holds `hold:managed-reconciliation`.
- **Gate 2-A hardening (items 1, 2, 3, 6, 9):** `ClaudePreparation._prepare` fsyncs `run_root.parent` (and any newly created ancestor up to `dispatch_root`) before lease reservation, and `ManagedComposerRunner` reads back the job intent and broker records (`intent.json`, `broker.json`) before granting launch (`dispatch_assembly_storage_failed` on failure). Start-of-tick recovery runs under the review lock before checking whether the outbox exists. Recovery re-verifies replayed `ok` outcomes using the shared `verify_job_exit_and_captures` check (job-store exit receipt, both stdout/stderr capture seals, and `ok` outcome) before release or acceptance. `_acceptance_record` requires a readable binding matching the verified terminal receipt (holding `hold:binding_invalid` with intent kept on failure). Each intent carries a fresh `intent_id` (`os.urandom(16).hex()`) stored in both intent and binding; recovery requires `intent_id` equality (`binding_invalid` otherwise) and validates `(job_id, lease_binding_id)` against the authoritative lease before no-journal cancellation.
- **Gate 2-B hardening (items 4, 5, 8, 10):** `_dispatch_run` resolves any existing batch intent (`managed-review-intent.json`) FIRST before consulting `dispatch.json`; an older marker replay is honoured only when no intent exists, and with an intent present only a binding-exact acceptance marker clears the intent and yields success. Managed verdict and session artifacts (`verdict.md`, `verdict.json`, `native-session.json`) are written under `<batch_dir>/private-evidence/attempts/<attempt_id>/` via `O_CREAT|O_EXCL` (never overwriting) with file and attempt-directory `fsync`; `dispatch.json` records `attempt_id` and `artifacts` (`verdict_md_sha256`, `verdict_json_sha256`, `native_session_sha256`), and `read_managed_artifact` resolves artifacts through the marker and verifies their digests. `ManagedComposerRunner` appends `native_attested` (`session`, `account_id`, `host_id`, `attestation_sha256`) to the operation journal (fsynced) before writing `terminal-evidence.json`, and `ManagedReceiptAuthority` / recovery verify `terminal-evidence.json` native fields against the journal's `native_attested` row (`hold:managed-reconciliation` on mismatch). `parse_verdict` raises only fixed-code `ValueError("verdict_schema:<code>")` errors from the closed set `_VERDICT_SCHEMA_CODES` (`empty_stdout`, `missing_batch_footer`, `multiple_batch_footers`, `batch_mismatch`, `malformed_batch_line`, `malformed_verdict_line`, `unknown_proposal_id`, `duplicate_proposal_id`, `reason_too_short`, `missing_verdicts`, `footer_reviewed_mismatch`, `footer_count_mismatch`, `footer_count_out_of_range`); footer counts are limited to 20 digits before conversion, keeping rejected text solely in `private-evidence/verdict-rejected.txt`.
