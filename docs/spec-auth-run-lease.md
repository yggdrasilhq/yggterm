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

## Schema and lifetimes

The store holds exactly one schema (version 5). It includes `attempt_clock` (boot id
and boot-clock deadlines); expiry, `guard_start` and every acknowledgement's
`remaining_ms` use it and never the wall clock (`LeaseStore(boot_clock=, boot_id=)`;
the default is the suspend-inclusive clock and the kernel boot id).

A database written by any other version, or with any other schema, is refused with
`LeaseSchemaError` and left untouched: `initialize`, `verify_open` and every store
operation refuse it, and nothing migrates it. A store of an older version is
replaced by a new one, not upgraded. `verify_open` opens a read transaction on an
existing store, creates nothing, and refuses a store with a non-current schema (a
file with no schema at all is uninitialized and is refused by the operations
instead). The lease authority calls it before it settles its ledger or replays a
recorded reply, so a non-current store neither records a new operation nor serves an
old answer.

`terminal_ref` holds the authority-derived reference; see
`spec-fleet-lease-authority.md` (Incarnation, lifetimes and derived references).
