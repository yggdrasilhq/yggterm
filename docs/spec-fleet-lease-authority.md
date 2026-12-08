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
`release` may carry `terminal_evidence`, which is exactly
`{attempt_id, job_id, binding_id, terminal_digest}`: the authority accepts a terminal
reference only if the identifiers are the lease's own and `terminal_digest` equals
the reference. The controller's private terminal record (it holds the native
session) never crosses the wire and so never reaches the operation ledger. Routing: `RoutingTable.load(path)` (private config, trusted read):
`controller_id`, `authorities` and `routes`; resolution is by exact tuple;
`authority_config()` generates each server's config from the table.

## Managed enrollment
`lease_authority_remote` (`routing_path`, `pool_id`, `host_id`, `slot_id`) replaces
`lease_authority_path` (exactly one). The factory builds one `RemoteLeaseStore` from the
enrollment (authority, controller and identity from the routing file) and the
production dispatch assembly (`composer_managed_assembly`), the admission
controller, the runner and the receipt authority all use it; build probes the
authority and holds if it is down. Nothing is opened until the enrollment's
`dispatch_assembly` object (or every injected piece) is present.

## Operator setup
1. Authority host: `chmod 700` the store directory; `chmod 600` the store and config.
2. `authorized_keys`, one key per controller (its config fixes `controller_id`):
   `command="cd /srv/ygg && exec python3 -B -m tools.swarmharness.auth_lease_authority serve-one --config /home/user/.ygg/lease-authority.json",restrict ssh-ed25519 AAAA… fleet`
3. Clients run `ssh -o BatchMode=yes <host> <forced-command>`.

## Out of scope, known limits (non-blocking, recorded)
- No consensus or failover: one authority by design; an unreachable one holds.
- **The local enrollment form is refused (O5).** Only `lease_authority_remote` is
  audited. `lease_authority_path` holds `lease_authority_local_refused` on the
  installed path; only the test seam `ManagedDependencies.allow_local_lease_authority`
  admits it.
- **The authority accepts a caller-supplied terminal digest (N1, ruling R7).** A
  release carries `terminal_digest` and the authority checks that it equals the
  `terminal_ref` and that the attempt, job and binding identifiers are the lease's
  own; it does not bind the digest to a terminal record it can read. A caller who can
  reach the forced command (an ssh key holder in the fleet trust domain) can supply
  any SHA-256 as both and release a STARTING lease. This is classified N1, not B4,
  because the check it replaced was equally caller-supplied: the caller sent the
  record AND its digest, so a forger could always send a self-consistent pair naming
  the lease's identifiers; it never protected against that caller. It protected
  against nothing the identifier match does not, while it put the controller's
  private record (the native session) into the authority's ledger (HM-1, B5). Real
  protection needs the fleet signing key of R7 (the authority verifying a
  controller-signed receipt), which is deferred with the independent native signing
  item. The controller itself still re-derives the terminal record from its own
  journal and lease row before it ever asks for the release.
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
- **Cancelled attempt tombstones (G2-A item 11):** cancelling a reservation (`release` with `terminal_ref=None`) or confirming absence of an attempt (`NOT_FOUND` on `release` with `terminal_ref=None`) records a durable `cancelled` tombstone for `attempt_id` in the authority ledger; any later `reserve` for a tombstoned `attempt_id` is refused (`attempt_cancelled`).

## Gate 9: incarnation inside the transaction, boot-clock lifetimes, derived references

- **Incarnation (item 5).** The database incarnation (bound inode and header token)
  is verified inside every SQLite transaction the store opens: the store runs the
  authority's gate first in the one transaction helper, and the gate compares the
  header token of the very database that transaction reads with the ledger's
  binding. A restore in place between the entry and a read or a mutation is
  therefore refused by the transaction that would have answered from it
  (`ledger_mismatch`). The ledger side is read once per request; the store side is
  never read in a separate transaction.
- **Lifetime (item 6).** Wall-clock time decides no expiry. A lease deadline, a
  minted attempt's deadline and an activation deadline are stored on the authority's
  suspend-inclusive (boot-time) clock in `attempt_clock` (schema version 5) together
  with the kernel boot id. A deadline is live only under the same boot id and below
  the clock; a reboot invalidates every deadline at once. The wall clock is read only
  to convert the caller's epoch deadline into a lifetime, once at `reserve` and once
  at `begin`. A reply's `remaining_ms` comes from the boot clock; the envelope states
  `lifetime_clock_is_boot`, and the barrier (`review_invocation`) refuses an authority
  that does not. Ledger retention (7 days, `op_expired`) is a record-keeping window,
  not a lease lifetime, and still uses the wall clock; a reserve needs a live mint
  (300 s), so a retention-expired tombstone can never admit a late reserve.
- **References (item 9).** A released lease stores and returns
  `lease_terminal_reference(terminal_digest, attempt, job, binding)`, never the
  caller's digest; a controller compares its own digest by recomputing the
  reference (`TerminalReference`). The schema-5 migration projects every older row's
  evidence digest, challenge instance part and terminal reference in the migrating
  transaction, so a version-5 database holds no raw caller value and no read serves
  one. Older rows carry no boot deadline: reserved ones expire at the next sweep and
  starting ones never pass the start guard until released. A pending release written
  before the upgrade names no derived reference and stays held as `unknown`.
