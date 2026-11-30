# Antigravity native quota observations

Antigravity is the next adapter for managed Ygg account routing. The
controller admits an exact Antigravity account, execution host and
funding pool. It also admits the subscription windows for that model
group. Models or display labels can share quota, so the registry names
the pool and windows explicitly. [Google Antigravity model quotas](https://antigravity.google/docs/cli/commands/usage)

The CLI's documented status line receives the native quota dictionary.
A local observer can use that surface without forwarding the native
payload. The controller must bind the observation to the actual native
account and original acquisition time. Delivery time of a status line
callback does not establish that its source data was refreshed. The
observer must prove refresh provenance before the scheduler can use the
reading. [Google Antigravity status line fields](https://antigravity.google/docs/cli/statusline/)

An installed CLI 1.5.20 probe emitted the `gemini-5h`, `gemini-weekly`,
`3p-5h` and `3p-weekly` buckets. The Gemini reset fields stayed fixed
across successive callbacks. Both third-party reset fields advanced in
some callbacks while their fractions stayed full. This read proves the
payload shape. The probe stopped at the workspace trust prompt, so it
captured display data without proving an explicit provider refresh.

Antigravity also exposes a machine-readable quota view through
`agy --sandbox --print /usage --output-format json`. The installed CLI
1.5.20 returned the native usage command result, zero model turns and
tokens, and an empty conversation identifier in a headless probe. Ygg's
status projection keeps only the recognized quota buckets and preserves
their units. The command result carries no acquisition time or account
binding, so its output is marked `unverified` for freshness.
[Antigravity CLI changelog](https://antigravity.google/docs/changelog)

The adapter consumes fraction values and absolute UTC deadlines for the
admitted subscription windows. Every required window must be current.
The capacity expires at the first window boundary or observation TTL.
If several required windows are exhausted, the next probe waits until
the last exhausted window's reset. Fractional deadlines round expiry
down and the next probe up. Paid credits and unqualified amount units
stay outside subscription eligibility.

The controller stores and exports only the admitted binding references,
observation time, capacity judgment and deadlines. Auth state is an
independent observed fact. Account email, session content, paths and raw
status output stay on the execution host.

The source adapter and shared chooser can exercise prelaunch
decisions in fixtures. Production admission additionally requires a
qualified acquisition bridge and a fenced execution lease. Antigravity
continues using its native login owner, with activation on a qualified
standby or isolated execution slot.
