# Managed work through quota walls

The scheduler tries the current binding and then the admitted accounts
for its harness and provider. A measured quota wall records the exhausted
window and earliest useful probe. A reset is a time to measure again.
Unknown quota, transport failure and expired evidence each have their own
ledger reason.

When the role policy already admits another harness, the scheduler can
select its first healthy, qualified binding with a distinct funding pool.
That selection starts a new admission from the work checkpoint. It
carries the brief digest, source revision, test receipts and last effect
state. The existing run keeps its binding and lease until the controller
observes terminal state. If submission is ambiguous, the next attempt
waits for reconciliation. A provider error does not attest whether work
already ran.

Hydrogen is the current preferred author. An admitted agentic fallback
such as Haiku can continue authoring under the same evidence and lease
rules where configured. Independent review and Composer retain their
brain-model policy. The author cannot sign off on their own revision.
A review receipt binds the exact revision it covers. Author output can
wait in review without stalling
other permitted author work.

| Test case | Expected result |
| --- | --- |
| Codex short window exhausted for five hours, eligible distinct pool | Schedule a new attempt on the alternate and retain the origin's measured reset. |
| Both Codex pools exhausted, enrolled Hydrogen binding has capacity | Admit a new author attempt from the durable checkpoint. |
| Emergency author available only via an unenrolled or unqualified harness | Record the policy or capability hold. |
| Short window has headroom, weekly window exhausted | Hold that funding pool and honor the weekly blocker. |
| Two bindable accounts backed by one subscription | Treat them as one pool. |
| Lost acknowledgement, active child, or uncertain external effect | Preserve the current attempt and reconcile before retry. |
| Author attempts self-sign-off or supplies a review receipt for another revision | Refuse sign-off. |
| An enrolled fallback has capacity while the prior attempt is still ambiguous | Hold the fallback until effect reconciliation. |
| Author can continue while brain review capacity is exhausted | Keep independent review pending with its reason. |
| Candidate would spend paid credits outside active policy | Exclude the candidate. |

The source admission join gives the existing controller a local lease
before start. Cross-harness selection and checkpoint handoff require the
production role dispatcher and native broker handoff.
