# Observer fixtures

Documents the observers in `ygg-auth.py` consume, staged so the parsers are exercised against the shapes
the upstream consumers actually accept. Every value is invented; only the structure is real.

## `observer_catalogue.json` — the public model catalogue

The proxy that consumes this provider asks for one thing: an unauthenticated `GET <free base>/models`,
and treats a reply as a catalogue when the status is 200 and the body is a JSON object whose `data`
list holds objects with a non-empty `id`:

    if r.status_code == 200:
        catalogue = [m.get("id") for m in r.json().get("data", []) if m.get("id")]

The fixture carries extra fields on the entries and one entry without an `id`; both must be tolerated.
No usage, balance or quota endpoint appears anywhere in that client, so the observer reports reachability
only. Open assumption: the provider documents no quota API; if one appears, the observer's honest
`usage.measured=false` becomes a lie of omission and must be revisited.

## `observer_jev_view_*.json` — the cached usage-ledger feed

`JEV-USAGE-VIEW/1` is the whitelisted output of the router's reader (every free-text field an enum or a
format; `balance` always `unknown`). The router's own validator requires none of the counts: a producer
with no store behind it legitimately emits the document in `observer_jev_view_store_absent.json` (every
count `null`, reason `store_absent`). Timestamps are placeholders (`@NOW-<seconds>@`) the test replaces.

Open assumptions, stricter here than the router: (1) the observer refuses a feed whose `calls`,
`successes` or `failures` is `null` (`feed_totals_incomplete`) rather than rendering a measured row of
nulls; (2) it checks calendar dates for real, rejects falsy non-objects and non-string enum elements,
where the router's validator coerces them with `or {}`. A producer emitting those shapes would be shown
as refused here and accepted there.

## Assumptions with no staged excerpt

Two contract facts the observers rely on could not be staged as sanitized excerpts of a consumer's own parser,
so they are stated here and in the skill text as open assumptions rather than implied to be verified:

- **`opencode` base URLs.** The free-tier catalogue lives at `https://opencode.ai/zen/v1/models` and the paid
  tier's base is `https://opencode.ai/zen/go/v1`. Both come from the consuming router's configuration; the
  provider publishes neither as a stable API. The observer only ever requests the free base's public
  catalogue, with no credential, and a different path would show up as a failed probe, not a wrong reading.
- **`jev` validation rules.** The closed enums (`JEV_PARTIAL_REASONS`, `JEV_WINDOW_SCOPES`,
  `JEV_LATENCY_SCOPES`, the status classes) restate the producer's whitelist as of this build. A producer that
  adds a value is shown as refused (`feed_text_invalid`), which is the safe direction.
