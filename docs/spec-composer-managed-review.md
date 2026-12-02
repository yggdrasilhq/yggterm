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

## Known limitations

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
- **Credential context (B4):** the Claude producer exposes `credential_context()` (its pinned `CLAUDE_CONFIG_DIR` and every `CLAUDE_*`/`ANTHROPIC_*` key it passes); the runner refuses a launch environment whose credential-bearing keys differ, before dispatch and again at the grant. The executable is bound in round A2 (below).
- **Private data (B5):** typed holds emit only reasons from the closed set `composer_review._FIXED_HOLD_REASONS`; the raw native session is written to the batch's private evidence (`native-session.json`) and the marker carries `session_sha256`; a callback `SystemExit`/`BaseException` is sanitized at the tick boundary to an exit code in 1-255 (0 and non-integers map to 6) with the fixed refusal only, emitted outside the handler.
- **Stager (B4):** `verify` imports only the in-memory bytes it hashed, through the managed tick's verified finder, in an isolated child.
- **Round A2:** (9) `allowed_executables` is REQUIRED in the enrollment policy; the authorizer resolves `argv[0]` by realpath and (device, inode) against the allowlist, and the runner requires it to be the very file the registered producer observed (`executable_identity()`), before dispatch and again at the grant; a producer that names no executable refuses. (14) `observe_native_auth` always samples the producer log's trusted clock after acquisition (`TrustedAcquisitionLog.now()`), floored at the pre-acquisition sample; there is no optional clock parameter and no trusted log holds. (17) `verify` reads the sibling tick source once, checks it against `provenance.tick_sha256` of the trusted manifest (the caller's when given), and hands those bytes to the smoke child. The tick pin sits in `provenance`, outside `package_digest`; with the digest-only form the staged manifest carries the pin, so only the caller-supplied manifest authenticates it.
- **Round D2 (O4, GATE-1 item 15):** `ManagedComposerRunner.run` durably writes the binding (fsync file and directory, inside the evidence root) before launch, binding the batch intent to `(operation_id, job_id, attempt_id, lease_binding_id, store_root, dispatch_root)`. At the start of every managed tick, before selecting new work, `composer_review` recovers any existing `managed-review-intent.json` using only that binding and records every decision in the evidence-root ledger. Remaining limits: a `STARTING` lease settled `unresolved` stays `STARTING` until operator reconciliation; a crash after `child_exited` (`ok`) before `terminal-evidence.json` holds `hold:managed-reconciliation`.
