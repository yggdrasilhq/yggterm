# Execution leases for automatic auth routing

A managed scheduler reserves the chosen execution slot and provider
funding pool before starting a job. Each pool and host slot is assigned
to one lease authority. Requests from every fleet host for those
resources must reach that same authority. The source lease store uses a
private local SQLite database at the authority. A synchronized copy
serves inspection only. An unavailable authority holds admission.

The trusted controller verifies the policy, stop generation, admitted
binding, native quota evidence and its deadline. A reservation binds those
facts to the job and attempt. The store enforces exclusivity for the job,
provider and funding pool, and host and slot. A candidate carrying stale
or contradictory evidence waits before it can acquire a lease.

```mermaid
flowchart LR
    P[Fresh evidence and policy] --> R[Reserved]
    R -->|Deadline or cancel before launch| C[Released]
    R -->|Commit start permission once| S[Starting]
    S -->|Verified terminal process evidence| C
    S -->|Lost acknowledgement or unknown effect| H[Hold pending reconciliation]
    H -->|Verified terminal process evidence| C
```

The controller records starting before it issues a native launch.
A replay can inspect the retained attempt. Launch permission belongs
to the first successful start transition. A starting attempt keeps
its slot and pool through deadlines, controller restart and stop
changes. Reconciliation releases it after a trusted verifier confirms the exact
attempt and terminal evidence digest. PID labels and bare success
claims provide no release authority. The verifier owns its time bound
and runs outside the SQLite write transaction. An expired reservation can be reclaimed before starting.
Released and expired attempts remain as distinct records for replay
resolution. Replay reports current durable state. A lost fence response
can be inspected through the recorded revision and stop generation.

## Attempt provenance and request binding

The lease authority mints every attempt id it will reserve (`mint_attempt`,
lease schema v4): a fresh uuid4, recorded as minted and unreserved, that
expires unreserved after `MINT_TTL_S` (300 s). The controller mints first,
journals the id with the review job's claim, writes it into the durable
batch binding, and only then reserves. `reserve` accepts only an id that this
authority minted, that is still unreserved and unexpired, and marks it
reserved in the same transaction that writes the lease row. Any other id is
refused with a fixed reason and no effect: `attempt_id_unknown` (never minted
here, or an expired orphan already swept), `attempt_id_expired`, or
`attempt_id_replay` (the mint was consumed; a second reserve of one attempt is
never an idempotent success). A crash between mint and claim leaves an orphan
mint that expires. A binding whose attempt was minted but never reserved
recovers exactly as before: no lease row, so recovery cancels and clears it as
no effect. A v3 store upgrades in place (`LeaseStore.upgrade`, run by the
authority before it serves and by the local entry); its existing leases have no
mint, so none of their attempt ids can be reserved again. `upgrade` never
creates a store.

The lease job id is the hash of every declared reserve argument
(`_JOB_ID_FIELDS`), including `review_job_id`, the review job store's digest of
the envelope. The authority recomputes it and refuses a mismatch, so a lease is
bound to the exact review request. The admission controller reserves only for
the durable binding it is given: the binding must already name this attempt,
this lease job id and this review job id, or the reservation holds as
`review_job_binding_mismatch` before the authority is asked. Review jobs
claimed outside managed dispatch take their attempt id from an explicit
`LocalAttemptMinter`; the claim never generates one itself.

The store's SQL and the authority's replies cross one typed boundary. Each
table has one sink (`_sink_leases`, `_sink_minted`, `_sink_meta`,
`_sink_schema`, `_sink_header`) and one reader; each reply has one
`_reply_*` builder. A sink accepts only frozen value types whose constructors
run every field's qualifier unconditionally, and asserts the type at run time
before it touches the connection; `_envelope` sends only a `_Reply`, whose
constructor re-checks the payload shape (fixed hold details, a decodable
lease). An operation stamp (`op_id`) is an opaque caller id bounded to a
charset; the authority stamps only its digest key.

## Broker release

The managed broker consumes start permission using the job and attempt
from its canonical invocation plan. To record local authorization,
it acquires the review job fence and then the lease fence. It
compares the authorized job state, exact starting reservation, policy
revision, stop generation and deadline. A stop or expired lease observed
under the fences prevents authorization.

The broker records the authorization byte while holding both fences.
The managed child requires both that byte and a release byte followed
by end of file. The broker sends the release byte after successful
fence teardown. Closing the pipe during interrupted teardown leaves
the child blocked from native execution. A stop after authorization
applies to supervision and completion under the current stop policy.
An uncertain release or lost acknowledgement retains the starting
attempt for reconciliation.

The local tests use a trusted epoch clock and a real child shim. The
managed broker entry point needs a packet from the qualified controller.
Fleet routing to the lease authority, production observations, native
account activation, the supervised production launch and lost-reply
reconciliation still require qualification.
