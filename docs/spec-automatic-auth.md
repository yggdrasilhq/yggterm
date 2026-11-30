# Automatic account routing for managed runs

A managed run uses a binding that names one harness, provider, account,
execution host, and funding pool. The registry declares which bindings a
role may use and in what order. Credential owners remain responsible for
native login and grant lineage. The scheduler receives only usage and
authentication observations. Private proxy delivery is optional.

```mermaid
flowchart LR
    A[Native adapters] --> E[Account and window observations]
    P[Dispatch policy] --> C[Account choice for a new job]
    E --> C
    C --> L[Acquire run lease and verify native identity]
    L --> W[Launch once on the leased binding]
    W --> D[Dispatch ledger with result and reason]
```

## Evidence and account choice

Each native adapter knows how to read its credential owner and its
provider's usage. It reports authorization health separately from
capacity. A capacity judgment carries an observation time, the boundary
beyond which it is invalid, and a reset for an exhausted pool. Codex
reports percent utilization in provider windows. Request counts, credits
and percentages have their own units. Eligibility uses each provider's declared units.

The scheduler keeps a current binding with valid auth and available
capacity. Automatic account changes stay within the same harness and
provider. The dispatch policy may separately authorize another provider
through a new admission. Explicitly exhausted capacity or unavailable auth allows it to
consider alternate bindings with verified auth and capacity. It keeps the
configured order among qualified alternates. A second alias of the same
account or funding pool supplies no extra capacity. The controller assigns canonical pool references scoped
by provider and supplies admitted witnesses, including enrolled aliases
outside the role's candidate list. Disagreeing measured reports for the
same pool require reconciliation. When the latest observation for a
binding or its measured pool expires, dispatch waits for a fresh
observation. Earlier overlapping readings cannot restore eligibility.
Unknown views stay unknown. Ordinary
HTTP throttling waits for the adapter's applicable backoff. An authoritative
account quota reset determines when to measure again.

The chooser returns a planning result. At apply time, the controller
re-evaluates evidence freshness and the choice under the lease admission
guard, against the current policy revision and owner stop generation.
Both a decision to keep a binding and a decision to use an alternate
require a durable lease before spawning. The lease ties the job and
attempt to the execution binding and funding pool. A running
attempt keeps the binding it started with. When a harness has a shared
login, apply needs an enrolled standby slot or proof that the shared
runtime is idle, along with an exclusive activation fence. Managed
read-only planning never rotates a credential or interrupts a session.

## Adapter qualification

An adapter may qualify usage without qualifying activation. The capability
record identifies the source of health and meter observations, validated
windows and units, login ownership, and whether a run can be isolated from
the interactive runtime. The controller verifies that the observation
came from that adapter for the admitted account, host, provider and pool.
The native acquisition envelope carries that binding and the time of
acquisition together with the snapshot. Reusing a cached observation
preserves its original acquisition identity and time.

- Codex admits the percent windows carried by the native usage API. Both
  required windows must be observed and current. An exhausted required
  window can hold dispatch even when another window has headroom. Activation
  still needs a qualified execution slot and native readback.
- Antigravity is the next adapter for automatic routing. Its native CLI
  emits fraction windows for model groups. Admission must bind those
  windows to the exact account, host and confirmed acquisition time.
  [Antigravity quota observations](spec-antigravity-quota-observation.md)
- Claude has its own credential owner and subscription meter. When the
  installed adapter cannot attest a required fact, the managed launcher
  reports the missing capability.
- ZCode and AutoClaw qualification is deferred. A future managed-plan
  adapter needs evidence for its funding scope and cooldowns, with
  host-local keyrings retained by their native owners.
- Other harnesses can register an adapter with the same evidence and lease
  contracts. Activation requires separate adapter qualification.

## Reconciliation and visibility

A typed native refusal before submission can trigger a new admission on a
qualified binding. An ambiguous submission or a refusal after submission
stays in the ledger for reconciliation. A resolver never replays that job
from an exit code or provider message. A stop generation, changed binding
or lost lease prevents apply.

The CLI should expose both the routing decision and the eventual native
result. The ledger keeps the reason, affected pool, next check time, and
attempt status. An exhausted pool and an unavailable credential are distinct
outcomes. Sign-in is the last recovery step under the grant lineage policy.

## Implementation status

The portable chooser, the Codex and Antigravity adapters, and the
local execution lease cover source planning and arbitration.
[Execution lease spec](spec-auth-run-lease.md) Managed dispatch still needs a qualified producer, the fleet
lease and activation fence, source-proven policy enrollment, and native
identity readback. A meter that is qualified for status-only reporting
can still require separate activation qualification.

## Qualification cases

Exercise a healthy current binding, an exhausted primary with a healthy
alternate, a still-active old session, a stale or contradicted observation,
a shared funding pool advertised by two aliases, an observation invalidated
at reset, concurrent lease attempts, and lost acknowledgement after launch.
The recovery must keep one authoritative result and never launch a second
attempt on uncertain submission. Verify the installed adapters and
activation separately from source-only planning tests.
