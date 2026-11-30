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
- **Plain producer-code configuration (`composer_managed_runner.py`, N3):** `qualified_producers={"codex": "codex_ro"}` binds the producer code only, with no instance id, so a substitute producer with the same code is not refused. Instance-bound `QualifiedProducerRegistration` (live producer, log and verifier objects, refused as strings) is the only qualified form. Production stays disabled until the production route uses instance binding.
- **In-process terminal verification (`composer_managed_runner.py`, N3):** `verify_terminal_receipt` re-derives only receipts the same runner issued in this process, against the journal and lease pinned at issue. A receipt carried to another process cannot be re-verified there and must not be accepted by an entry that lacks its issuing runner.
