# Shared fleet lease authority

`docs/spec-auth-run-lease.md` assigns each pool and host slot to one lease
authority. `tools/swarmharness/auth_lease_authority.py` is how every fleet
host reaches it: server entry, client store and routing table.

## Server: `serve-one`

`python3 -B -m tools.swarmharness.auth_lease_authority serve-one --config PATH`
reads one JSON line from stdin, runs it against the local lease store and
writes one JSON line. It takes no other argument, so an ssh forced command
fixes the store path. Config (strict, trusted read): `authority_id`,
`controller_id`, `store_path`, `routing_path`, `routes` (the exact
`pool_id`/`host_id`/`slot_id` tuples this authority owns).

- Closed allowlist: `reserve`, `begin`, `release`, `expire_if_due`, `get_lease`,
  `get_metadata`, `identity`. Fence advance stays local. There is no long-lived
  or held operation: every exchange is one request and one reply.
- Strict schema: exact keys; duplicate keys, unknown keys, NaN and bool
  versions are rejected; requests are capped at 64 KiB.
- Fixed error codes only (`ala.ERROR_CODES`); no exception text crosses the wire.
- **Enrollment before dispatch.** Every request carries `authority_id`,
  `db_identity` (`[dev, inode]`) and `controller_id`; the server refuses a
  mismatch before the ledger or the store is touched. Responses echo them too.
- **Ownership.** A `reserve` outside the configured routes is `route_not_owned`
  (recorded in the ledger like any other refusal).
- **Startup exclusivity (N1).** Before it serves, the server loads the routing
  file named in its config and refuses (`authority_misconfigured`) if its
  authority is not listed there, or if any configured pool, or any (host, slot),
  is also served by another authority listed in that file. Two servers whose
  configs were authored apart can therefore not both grant one slot. The check
  covers authorities listed in the same routing file only; a server run from a
  config that names a different file, or no file, is an operator error.

## Launch authorization: commit first, hold nothing
`begin` verifies, then commits STARTING at the authority, bound to the attempt,
the activation challenge and the deadline, and only then returns. The caller may
write the launch byte only after that reply. A STARTING lease is never revoked by a
later fence or stop change; a verified terminal release (or reconciliation by an
operator through the same release) settles it. `RemoteLeaseStore.guard_start` is
local: it checks only that THIS client was granted that exact STARTING lease
(`launch_not_granted` otherwise); the caller's own job state is its other fence.

The grant carries a fresh single-use `launch_token` (the ledger keeps only its
digest). The first successful begin consumes it. A replay of the same operation id
(a lost reply) returns the original lease with `launch_granted=False` and
`already_started=True`: it never re-grants, so a begin whose reply was lost holds
the slot until reconciliation. A different operation id is refused by the store.

**Activation evidence.** `begin` must carry the sealed activation evidence
(`activation_wire`: lease id, deadline, challenge, producer code and instance,
report seal, acquisition and observation times, binding, and their digest). The
server verifies the digest and binds it to the challenge recorded at reserve, the
producer instance inside it, the binding, freshness (300 s) and the deadlines;
without it `begin` is `bad_args`, with bad evidence it is a recorded refusal
(`evidence_mismatch`) and nothing commits. The producer's own attestation key
lives on the controller, so the authority binds the evidence; it cannot re-derive it.

## Idempotent mutations, settled crashes
`reserve`, `begin`, `release` and `expire_if_due` carry a caller `op_id`. The
ledger (`<store>.ops.sqlite3`) records the REQUEST (arguments and lease pre-image)
before any effect and the OUTCOME separately. A replay returns the recorded
outcome; a changed request is `op_conflict`. Refusals are recorded before they
are returned, so a replay cannot execute what was refused.
**Operation stamp.** Every mutation writes its `op_id` on the lease row it changes
(`leases.op_id`, lease schema v3; a v1 or v2 store migrates on `initialize`, its
rows unstamped). A direct store call, a lazy expiry or a migrated row carries no
stamp, and the next writer replaces the previous one.
After a crash the next mutation settles each pending row. An outcome is attributed
to a pending operation ONLY if the lease row carries that operation's id AND shows
exactly its effect (same request, pre-image to post-image: reserve, begin, release,
expire). A matching row with no stamp, or another operation's, is not attributed:
an out-of-band write can produce an identical row. A reserve is re-checked against
its RESERVED deadline; a lapsed one settles as `expired`, never as success.
Anything else is `unknown`: the id answers `op_outcome_unknown` for
good and is never deleted or executed again (the caller starts a new attempt).
**Replay revalidation.** A reserve success, cached or recovered, is a claim about a
deadline. Every replay re-reads the lease row and the clock: at or after
`valid_until` the row is expired and the replay returns `ok=False`, no grant and
`hold = expired/deadline_reached`; a released lease replays as
`invalid_state/already_released`. A success is never returned past its deadline.
Past 7 days a completed row compacts to a tombstone and answers `op_expired`.
**Incarnation.** The ledger is bound to the store's `(dev, inode)` and a random
token in the database header; a replaced, restored or ledger-less store answers
`ledger_mismatch` (operator: reset both together).

## Client: `RemoteLeaseStore(transport, authority_id, expected_identity=, controller_id=)`
Same interface as `LeaseStore` over an injected transport (`ProcessTransport`:
an ssh argv, or a local subprocess in tests). Identities are enrolled, never
learned on first use. A lost reply is retried with the same `op_id`; every
decoded receipt is checked against the request it answers. Timeout, spawn
failure, non-zero exit, malformed or oversized output hold with
`lease_authority_unavailable`; record reads raise it. No local fallback.
`release` may carry `terminal_evidence`: the authority accepts a terminal
reference only if it is the canonical digest of a record naming that attempt, job
and binding. Routing: `RoutingTable.load(path)` (private config, trusted read):
`controller_id`, `authorities` and `routes`; resolution is by exact tuple;
`authority_config()` generates each server's config from the table.

## Managed enrollment
`lease_authority_remote` (`routing_path`, `pool_id`, `host_id`, `slot_id`) replaces
`lease_authority_path` (exactly one). When dependencies are present the factory
builds one `RemoteLeaseStore` from the enrollment (authority, controller and
identity from the routing file) and admission, the runner and the receipt
authority all use it; build probes the authority and holds if it is down.

## Operator setup
1. Authority host: `chmod 700` the store directory; `chmod 600` the store and config.
2. `authorized_keys`, one key per controller (its config fixes `controller_id`):
   `command="cd /srv/ygg && exec python3 -B -m tools.swarmharness.auth_lease_authority serve-one --config /home/user/.ygg/lease-authority.json",restrict ssh-ed25519 AAAA… fleet`
3. Clients run `ssh -o BatchMode=yes <host> <forced-command>`.

## Out of scope, known limits (non-blocking, recorded)
- No consensus or failover: one authority by design; an unreachable one holds.
- **Production dispatch assembly is not wired (N1).** The production tick passes no
  dependencies, so enrollment holds `dispatch_assembly_unavailable` before it opens
  the authority. The enrolled authority is the store admission uses once assembly
  exists; the factory path is tested with injected dependencies.
- **Evidence authentication is not the authority's job (N1, ruling R7).** Authenticating
  producer activation evidence across hosts needs a fleet signing key, which is the open
  independent-native-signing item. Until it exists, the controller's AdmissionController
  verifies the evidence in-process, and the authority binds the evidence digest to the
  challenge it issued at reserve time (producer instance, binding, freshness, deadlines).
  Any caller who can reach the authority's forced command, meaning an ssh key holder in
  the fleet trust domain and not only the same UID, could forge the evidence fields and
  have them accepted. This is deferred to the fleet signing work.
- The authority binds evidence, it does not re-derive it: the producer attestation
  is verified at the controller, and terminal evidence is attempt-bound but its
  journal is not re-read. `controller_id` scopes by key and config, not by secret.
- A begin whose reply is lost, or a crash after its commit, leaves STARTING with no
  delivered token; only a verified terminal release (operator reconciliation)
  frees the slot. There is no automatic expiry of STARTING.
- Local out-of-band edits of the store bypass the ledger (same-UID trust, R6).
- Tombstones and `unknown` rows grow without bound (ids and digests; N2).
