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
`Dispatcher.recover()` to reconcile the journal to a durable terminal
disposition (`unresolved`) without retrying or releasing the lease.

The source tests exercise Composer's entry, the actual supervised
dispatcher and a local child under an invented native identity. A
production runner still needs verified account activation and quota
provenance, fleet lease authority, and a caller deployed in the
installed Composer generation.

## Known limitations

- **Pre-effect unqualified-route status across ticks (`composer_review.py`, N1):** `_run_managed_review` writes the durable `.managed-intent` file before invoking the runner. When a route is unqualified, the first tick holds before preparation with `hold:activation_route_unqualified`, while subsequent ticks see the existing intent and report `hold:managed-reconciliation` instead of preserving the pre-effect refusal status.
- **Acquisition clock-tick boundary (`native_auth_observation.py`, N1):** `observe_native_auth` samples `now` before calling the producer; an acquisition that crosses a clock boundary can be rejected as future-dated (`acquired_at > now`).
- **Off-main-thread signal masking (`review_invocation.py`, N1/R2):** `pthread_sigmask` around critical settlement and cleanup sections is a no-op when invoked off the main thread.
- **Fixture-level native join (`test_composer_managed_runner.py`, N3):** The end-to-end native record join is verified with fixture-level producers and decoders; the production native producer and invocation-bound decoder remain unqualified and must be qualified before enabling the production route.
- **Instance-bound registrations only (`composer_managed_runner.py`, `auth_run_admission.py`, B4):** The managed path accepts only `QualifiedProducerRegistration` (live producer, log and verifier objects, refused as strings). A plain producer-code entry is refused at construction. The runner also requires the reservation's challenge to carry the registration's instance digest (`code:digest:random`) and the admission controller to require instance binding. Binding is the DEFAULT of `AdmissionController`: it has no public switch and refuses a reservation without producer code and digest and a begin whose challenge or evidence is not instance-bound. A distinct but registered producer, log or verifier issues evidence for a different digest and is refused by both the runner and admission. The only ways to admit a code-only entry are the module constant `composer_managed_runner._CODE_ONLY_REGISTRATIONS_ALLOWED` and the factory `auth_run_admission._test_only_unbound_admission`; production never references either (a test greps the production modules to prove it).
- **Receipt authority (`composer_review.py`, B3):** `main(managed_review=..., receipt_authority=...)` requires a `ManagedReceiptAuthority` the controller pins from its validated enrollment or configuration (the dispatch evidence root and a pinned lease store). The entry holds `hold:managed-receipt-authority-unpinned` before any effect when it is missing, and re-derives each terminal receipt from the on-disk journal chain (start, exit and outcome rows) and the RELEASED lease row with that authority. The runner's own `verify_terminal_receipt` is not consulted: a runner that fabricates a receipt and answers True from its own verifier holds with `hold:managed-terminal-unverified`. The runner's method remains an in-process check of what it issued. The authority also binds each receipt to the CURRENT request digest, the exact returned output and the claimed exit status: the runner writes a durable `terminal-evidence.json` into its operation directory before the lease release, whose canonical digest is the lease terminal reference; the authority re-reads the sealed stdout capture and the `child_exited` row from the journal and requires the evidence record's request digest, sealed-capture sha256, returned-output sha256 and exit code to match the arguments of this dispatch (`verify(term, request_digest=, stdout=, returncode=)`; the returned output must be the sealed capture or the body it ends with). A valid receipt replayed for another request, output or exit holds.

- **Recovery of an incomplete marker write (`broker_worker_adapter.py`, B2):** a leftover `.journal.unresolved.json.*.tmp` beside a journal with a `child_started` row and no `child_exited` row (a crash between marker creation and rename) settles as a durable `unresolved` outcome with the lease left STARTING. The outcome carries the child identity journaled at start (pid, starttime, boot), so a live process that later reuses the pid is never taken for the recorded child, and no signal is sent.
- **Same-UID pathname swap of the lease database (`auth_run_lease.py`, N1; ruling R6, out of scope):** the descriptor scan cannot prove that SQLite's own descriptor is the pathname-checked file, so a same-UID process that swaps the pathname after verification can defeat the binding; the spec claims no protection against a same-UID adversary.
