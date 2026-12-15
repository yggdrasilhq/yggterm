# Managed Composer Callsite Specification

## Scope

`composer-managed-tick.py` (the bootstrap) and `composer_managed_entry.py`
wire an explicit, fail-closed managed review callsite. The direct review path
keeps working only until a managed enrollment exists for the same state.

## Trust model

Everything the bootstrap trusts before verification is in the bootstrap file
itself: the closed 26-module set (the lane's managed review modules, `composer_managed_entry.py`, `composer_managed_assembly.py`, `native_claude_producer.py` and `native_codex_producer.py`), the canonical initializer bytes and the
trusted-file rules. It runs as `python3 -I -B composer-managed-tick.py`
(isolated: no user site, no `PYTHON*` environment, no working or script
directory on `sys.path`, no bytecode). A unit that launches it without `-I -B`
is misconfigured; the shebang is `python3 -I -B`.

**Startup trust.** Nothing after startup can defend against code that already
ran, so the bootstrap checks itself FIRST, before importing anything beyond
`sys`:
- not isolated (`sys.flags.isolated` unset): refuse `not-isolated` (exit 4)
  before any import an ambient `PYTHONPATH` could shadow;
- the script must live at a **trusted absolute path**: a regular uid-owned file
  that is not group/world writable, every ancestor owned by root or this uid
  and not group/world writable (a root-owned sticky directory such as `/tmp` is
  accepted only as an ancestor); otherwise refuse `bootstrap-untrusted` (exit 4).
  `stage_managed_composer.py install-bootstrap` installs it there (`0500`, in a
  `0700` directory under `$HOME`, atomic rename) and prints the exact unit
  `ExecStart` line, always with an absolute interpreter and script path.
- `COMPOSER_MANAGED_CONFIG` is **removed**. If it is set the tick refuses
  `config-env-removed` (exit 4) instead of silently using the default pin file.
  Migration: delete the variable from the unit and pass `--config <path>`.
- if `~/.local/bin/composer_review.py` (the installed legacy copy) exists it
  must be byte-identical to the verified generation's `composer_review.py`;
  otherwise refuse `legacy-wrapper-stale` (exit 5): a stale copy lacks the
  enrollment guard. No installed copy means nothing to guard.
- if `~/.local/bin/composer-tick.py` (the installed miner) exists it must be the
  lock-aware miner whose sha256 the verified manifest pins; otherwise refuse
  `legacy-miner-stale` (exit 5): an older miner appends to the outbox without taking
  `outbox.lock`. An unreadable or non-regular installed file refuses too; only an
  absent file means nothing to guard.

**Reading untrusted paths** (config, enrollment, lease authority, every module
under the generation): each leaf is opened `O_NOFOLLOW|O_NONBLOCK` and its type
is checked on the descriptor (`S_ISREG`) before anything is read, so a FIFO
planted at a read path refuses (`config-invalid`, `generation-unverified`,
`enrollment_not_regular_file`, `lease_authority_not_regular_file`) and can never
hang the tick.

**Trusted file rule, callsite config** (`read_private_file`): a regular file owned
by this user with `mode & 0o077 == 0`, whose resolved parent directory and every
ancestor above it only root or this user may change (a root-owned sticky directory
such as `/tmp` is accepted only above the parent); the leaf
is opened `O_NOFOLLOW` and read from the validated descriptor. The config need not
sit under `$HOME`. JSON duplicate keys, unknown keys and non-finite numbers are
rejected.

**Trusted file rule, enrollment** (`_open_trusted_file`): uid-owned, `mode &
0o077 == 0`, under `$HOME`, every directory from `$HOME` to the parent
uid-owned and not group/world-writable, each step opened with `O_NOFOLLOW`
relative to the previous descriptor, and the leaf read from the validated
descriptor. The same JSON strictness applies.

**Callsite config** (`~/.yggterm/config/swarm/composer-managed.json` or
`--config`) has its own schema, distinct from the generation `MANIFEST.json`;
only these keys are allowed:
- `config_schema`: `"composer-managed-callsite-config-v1"` (required).
- `generation_dir` (str, absolute): staged generation root.
- `expected_digest` (str): external 64-hex `package_digest` pin. Absent: refuse
  `pin-missing`.
- `enrollment_path` (str): the operator enrollment file.

A manifest (or any other file) used as the config is refused `config-invalid`.

## Verify-before-load

1. The bootstrap opens the generation with `O_NOFOLLOW` and verifies the install
   manifest (`MANIFEST.json`: the path, size and sha256 of every installed file)
   against the files on disk and the external pin (`verify_generation`): the
   generation root, `tools` and the package directory, and every ancestor, may be
   changed only by root or this user, and every file is owned by root or this user
   and not group/world writable; exact root/`tools`/package listings; manifest
   recomputation; `package_digest == expected_digest`; the manifest's module set
   equals the EMBEDDED closed set (an extra, missing or renamed module refuses);
   both initializers equal the EMBEDDED canonical bytes; every module's size and
   sha256 match the manifest; and the bootstrap's own bytes match the
   `tick_sha256` the manifest pins inside its digest. A mixed or half-installed
   generation (an install or upgrade interrupted halfway) fails this check.
2. The installed legacy copies are compared (`legacy-wrapper-stale`,
   `legacy-miner-stale`, above).
3. Only then does `activate_generation` drop any `tools` modules already loaded,
   put the verified generation first on `sys.path` and let the tick import
   `composer_review` and `composer_managed_entry` from it by absolute path. The
   tick takes the serialized legacy-presence check before it dispatches.

**Same-user limit.** These are checks by path at the time they run. Another user
cannot change a file or directory that passes them, and installs are expected to
replace files atomically. The import system reads the verified files from disk again after
verification, so a process running as the same OS user can rewrite a verified file
in place between the check and the import and change what executes; that is the
documented same-user trust boundary and is not defended. The same holds for the
executables the managed run launches: `native_auth_observation._check_executable`
(and the interpreter chain `executable_refusal` walks, a shebang or `env` hop
resolved on the fixed search path) refuses a file or any directory above it that
another user or the group may change, and the probe then runs the checked path.

Refusals print one fixed code on stderr and nothing else (no exception text,
path or input-derived name): `managed-tick-refused:` + `config-invalid` |
`pin-missing` | `pin-mismatch` | `generation-unverified` |
`legacy-review-active` | `legacy-wrapper-stale` | `legacy-miner-stale` |
`not-isolated` | `bootstrap-untrusted` | `config-env-removed` | `internal-error`.
Exit `4`, except `legacy-review-active`, `legacy-wrapper-stale` and
`legacy-miner-stale` (`5`) and `internal-error` (`6`).

## Enrollment (default-deny, strict schema)

The enrollment file follows the trusted file rule. Allowed keys only:
`schema_version` (`1`), `enabled` (`true`), `route_harness`, `producer_code`,
`qualified_producers`, `lease_authority_path` or `lease_authority_remote` (exactly one; see `docs/spec-fleet-lease-authority.md`; the local form is refused, below), `dispatch_root`, `authorizer_policy`, `dispatch_assembly`.

- `qualified_producers`: the explicit trusted qualification decision,
  `{route_harness: producer_code}`. Absent, or not naming the enrolled pair,
  or contradicting the producer contract: hold `activation_route_unqualified`.
- `lease_authority_remote` is the ONE audited lease authority (`docs/spec-fleet-lease-authority.md`).
- `lease_authority_path` (the local lease file form) is accepted by the schema but
  **refused on the installed path**: hold `managed_not_enrolled` /
  `lease_authority_local_refused`, no marker. Only the explicit test seam
  `ManagedDependencies.allow_local_lease_authority` admits it; the tick never passes
  it. Behind the seam the form keeps its checks: absolute, under `$HOME`, regular
  uid-owned `0600` file in a `0700`-class private parent, on a LOCAL filesystem
  (statfs allowlist: ext2/3/4, XFS, Btrfs, ZFS, F2FS, tmpfs, overlayfs, JFS,
  ReiserFS; any other or unknowable type refuses
  `lease_authority_not_local_filesystem` / `..._filesystem_unverified`). Its
  `(dev, inode)` is bound into the runner and the receipt authority's lease store;
  dispatch and release are accepted only through a store carrying that identity
  (`LeaseStore.bind_identity`) whose `release` is bound to the same store, else
  `lease_authority_mismatch`; the store verifies the descriptor SQLite opened on
  every transaction (`LeaseIdentityError`, Linux only).
- `dispatch_root`: absolute path of the private (`0700`-class, uid-owned, no
  symlink component) directory under `$HOME` that the dispatcher is built on
  (its `evidence_root`). The dispatcher writes per-operation evidence (journal,
  sealed capture and `terminal-evidence.json`) under `<dispatch_root>/ops/<op>`,
  and the receipt authority re-derives every terminal receipt from that same
  layout. The runner refuses (`pre_effect_refused` / `dispatch_root_mismatch`)
  a dispatcher whose root is not exactly `<dispatch_root>/ops`.
  Missing: `managed_not_enrolled` / `enrollment_missing_dispatch_root`.
- `authorizer_policy`: `mode: "strict"`, `require_plan_binding: true`, REQUIRED
  `allowed_executables` (absolute paths, 1-16; argv[0] must resolve by realpath, device and inode to one). The dispatch authorizer is
  CONSTRUCTED from this policy; a caller-supplied authorizer is refused.
- Production mode takes no injected callbacks: extra callsite keys (`prepare`,
  `native_decoder`, `authorize`, ...) hold `managed_not_enrolled`.
- **Construction from the enrollment** (`build_managed_dispatch`): the
  instance-bound `QualifiedProducerRegistration` is built from the enrolled
  (`route_harness`, `producer_code`) pair and the registered producer, log and
  provenance-verifier objects (a label is never a registration; the Claude route
  requires a `NativeClaudeProducer`, the Codex route a `NativeCodexProducer`); an unbindable registration holds
  `activation_route_unqualified` / `producer_registration_unbound`. The
  `ManagedReceiptAuthority` is built from the enrolled `dispatch_root` and a
  `LeaseStore` pinned to the enrolled `(dev, inode)`; the same authority is
  pinned INTO the runner, which asks it (`verify_for_release`) to re-derive the
  terminal record and compare the native session and attestation BEFORE the
  lease is released. The tick passes it to
  `composer_review.main(managed_review=runner, receipt_authority=...)` NEXT TO
  the runner, never through it. `build_managed_runner` returns only the runner
  (or the typed hold) for callers that do not dispatch.
- **Production dispatch assembly (`composer_managed_assembly.py`).** The
  tick passes no dependencies; every piece the runner needs is built from the
  enrollment's `dispatch_assembly` object (strict schema): `claude_executable`
  (absolute, also in `allowed_executables`), `claude_config_dir` (private directory,
  pinned as `CLAUDE_CONFIG_DIR`), `account_fingerprints` (`{account_id: sha256}`),
  `state_root` (private directory INSIDE `dispatch_root`, its own subtree: acquisition log, stdin artifacts, job and broker stores; outside it or under `ops`/`reviews` holds `dispatch_assembly_state_outside_evidence`), `policy` (`state_dir`, `live_yaml`,
  `host_ref` of the activated swarm config) and `gate` (`harness`, `namespace`,
  `source`, `source_sha256`). The config directory and `state_root` are distinct and not nested.
  A `codex_native` enrollment names `codex_executable` and `codex_home` in place of the
  Claude pair and is built into `CodexPreparation`, the same preparation with the
  Codex producer, launch argv and rollout attestation
  (`spec-codex-activation-producer.md`); everything below applies to both routes. There is no `workspace` key: the reviewers' working area is the evidence root's own `reviews` subtree.
  One construction path serves production and tests: a piece the test seam
  (`ManagedDependencies`) supplies replaces the production piece, every other piece
  is built here. Built:
  - the REGISTERED producer (`NativeClaudeProducer` over a bounded subprocess runner
    with a fixed environment, its trusted acquisition log under `state_root`) and the
    REGISTERED provenance verifier (admits a report only when its fingerprint equals
    the enrolled fingerprint of the binding's account, and for activation the sealed
    acquisition record names the same binding and fingerprint); the
    `QualifiedProducerRegistration` is constructed from them;
  - `ClaudePreparation`, the runner's `prepare`. Per request it: checks the route is
    the enrolled one (harness, host, `claude_output_config`, enrolled account), admits,
    claims and stages the job from the activated policy (editor identity and digests),
    reads the authority fence, takes a planning quota observation, reserves the lease
    bound to the producer instance, takes the lease-bound activation evidence, builds
    the dispatcher (shared broker, enrolled evidence root, the gate, a readback that
    reads model and effort from the CLI's own session transcript) and the launch
    command (`claude -p --model M --effort E --session-id <fresh uuid> --tools Read`,
    brief on the broker's 0400 stdin artifact, environment = fixed base plus exactly
    the producer's credential context), and returns the context
    `ManagedComposerRunner.run` consumes. The brief given to the reviewer on stdin embeds
    the full `outbox-snapshot.jsonl` bytes inline between delimiters bound to the
    snapshot's SHA-256 and byte length; verification checks the length and digest,
    and `request.digest` binds that full
    brief; `ClaudePreparation._prepare` (`dispatch_assembly_snapshot_not_in_brief`) and
    `_decoder` (`snapshot_missing_from_brief`) refuse any request or receipt whose brief lacks
    the exact snapshot. The reviewer's working directory is a fresh
    private `review-<random>` directory in `<dispatch_root>/reviews` (0700, inside the
    enrolled private evidence root, not under `ops`) holding the EXACT staged
    snapshot as `outbox-snapshot.jsonl` (0400, read back and digest-checked before
    launch), where the brief says it is; that directory is the broker's worker
    workspace and the reviewer's cwd. Once the terminal record is durable and the
    lease released the runner calls the preparation's cleanup and the copy is removed
    (best effort; a leftover is an operator cleanup item). Every holder of proposal text is inside
    the enrolled evidence root (snapshot copy, stdin artifact, job and broker stores,
    transcripts) except the composer's own batch `private-evidence` tree; The authority is the enrolled remote one;
    the lease store, the admission controller and the release are all that one store;
  - the production quota source of route selection (`ClaudePreparation.
    quota_source_factory`, handed by the tick to `composer_review.main` next to the
    runner): for an admitted Claude lane of an enrolled account on this enrolled host
    it runs the same registered producer's planning observation and reports
    `auth_state=valid` (it states the auth it verified; `brain_observations.collect`
    otherwise falls back to transcript heuristics), capacity as 1/0, and the
    observation's own times; its expiry is judged at USE time with a clock sample taken after the acquisition (an expired or future-dated observation is dropped), and route selection itself re-samples its clock after the observations are collected. Any other lane, host or account, or no fresh verified
    observation, yields no observation and the route HOLDs `observation_missing`;
    when the typed-hold runner is all there is, the enrollment's own named hold is
    reported before route selection;
  - the per-dispatch native decoder: the session is the controller-generated UUID, the
    attestation (source, model, effort) is read from the transcript the CLI wrote
    (`brain_route.claude_attestation_for_session`; only that minimal attestation is
    taken from it), the record key is `(operation_id, pid from the journal's
    child_started row)`. Before it returns anything it requires the staged snapshot
    to be STILL the same file (inode, 0400, one link) with the digest the request is
    bound to; a missing or substituted snapshot is `native_binding_mismatch` /
    `snapshot_binding_mismatch`, so no receipt, no release and no `advisory-ok`.
  Every missing or invalid piece is one typed hold with a fixed reason from
  `composer_review._FIXED_HOLD_REASONS`: `lease_authority_local_refused`;
  `dispatch_assembly_unavailable` (no `dispatch_assembly` object and not every piece
  injected); `dispatch_assembly_schema`; `assembly_{state_root,
  claude_config_dir}_*` (trusted-directory checks); `dispatch_assembly_roots_overlap`;
  `dispatch_assembly_{config,state}_outside_evidence`;
  `dispatch_assembly_executable_{unresolved,unallowed}`;
  `dispatch_assembly_requires_remote_authority`;
  `dispatch_assembly_producer_unsupported` (only `claude_native` and `codex_native` are assemblable);
  `dispatch_assembly_{log,producer,policy,gate,reviews,broker,dispatcher}_unavailable`. A
  prepare-time defect raises a typed `managed_dispatch_unavailable` hold with
  `dispatch_assembly_{route_mismatch,account_unenrolled,batch_invalid,
  job_unavailable,planning_held,reservation_held,activation_held,
  snapshot_not_in_brief,authority_unavailable,storage_failed,prepare_failed}`. No fixture or stand-in lives
  in production code, and the marker is never published before the whole assembly is
  built and its readiness proven (policy loads, gate hash matches, broker and
  dispatcher construct). `composer-managed-tick.py` acquires the review lock via
  `composer_review.main(dispatch_factory=...)` before calling `build_managed_dispatch` /
  `ClaudePreparation._verify_ready()`, and `_verify_ready()` uses race-safe `mkdir`
  (`FileExistsError` tolerated before `lstat` private-directory verification), so
  concurrent first-use ticks yield one dispatch and one `busy` (rc 3), never an assembly hold.
  **Remaining limitations (recorded):**
  - *Native identity of account and host is controller-bound, not child-attested.*
    The Claude CLI transcript attests model and effort; it carries no account or host.
    The decoder reports the enrolled route's account and host, and the binding rests
    on the activation bracket (fingerprint bound to `account_id`), the pinned
    credential context, and the executable inode checked at the grant.
  - *Capacity is categorical.* The native observation reports capacity as
    available or exhausted, not a remaining quantity, so the route's `quota_remaining`
    is 1 or 0 and a multi-lane tie-break by remaining quota is not meaningful. A route
    with any lane that is not an enrolled Claude lane holds `observation_missing`.
  - *Automatic restart and recovery.* The batch -> operation
    binding (`operation_id, job_id, attempt_id, lease_binding_id, store_root,
    dispatch_root, broker_root`) lives in `<dispatch_root>/recovery/binding-<batch>.json`
    INSIDE the enrolled private evidence root (`recovery` is a reserved subtree like
    `ops` and `reviews`, as are the decision ledger `ledger.jsonl` and the preserved-decision
    markers `refused-<batch>.json` / `unresolved-<batch>.json`). It is written by the
    preparation BEFORE the lease is reserved, so a crash after the reservation leaves a
    record that names it, and again, identically, by the runner before launch. Every binding
    attempt syncs the evidence root FIRST (not only when `recovery` is created), then the
    file, then the `recovery` directory; if any sync or write fails the runner refuses to
    launch (`binding_unwritten`). The intent file records whether its runner promises the
    binding (`"binding": true`; only `ManagedComposerRunner` does).
    At the start of every managed tick, before selecting new work, orphan records (a
    binding or marker whose batch has no intent: an interrupted cleanup) are swept and each
    stale `managed-review-intent.json` is settled from its binding alone:
    an intent WITHOUT a binding from a binding-promising runner, or a binding whose lease
    was never reserved or is still only RESERVED with no journal (a crash before any
    launch), is cleared as no-effect and the reservation cancelled (a reserve whose reply is lost is
    NOT a typed refusal: the intent and binding stay, a non-typed hold, and recovery asks the
    authority for that attempt and releases it); a prepare-time typed
    hold clears its own intent. A bound intent runs `Dispatcher.recover(operation_id,
    store=...)`: an unreachable authority or a pending settlement or live child holds the
    tick (`hold:managed-recovery-pending`, retried next tick); a verified terminal record
    finishes the lease release, and clears the intent ONLY if the controller durably
    accepted that result: the advisory marker records the `lease_binding_id`, `attempt_id`
    and `request_sha256` of THIS dispatch (`acceptance`), is written with fsync of the file
    and its directory BEFORE the intent may be cleared, and recovery treats the batch as
    accepted only when a marker matches the CURRENT binding in all three fields and is
    re-synced at that moment; any other marker (an older attempt, another request, missing
    fields, one that cannot be proven durable) is ignored for acceptance and a refusal
    marker always outranks it -- otherwise the intent stays;
    a crashed or non-successful attempt is settled in the journal, recorded ONCE as a
    failure for the retry policy, and PRESERVED (`unresolved-<batch>` marker, intent and
    binding kept, lease left STARTING). Everything else recovery cannot prove (an intent
    from a runner that never binds, an invalid binding, failed verification) stays a named
    hold. The only things that clear an intent are a durably accepted result and a
    provably-no-effect state. A result the controller REFUSES after the runner returned
    it (wrong request, receipt for another binding, bad session, unreleased lease,
    verdict-schema rejection, ...) writes `refused-<batch>.json` (file, rename and
    directory fsynced) BEFORE the refusal is reported; if that cannot be made durable the
    tick holds `hold:managed-refusal-unpersisted` and the intent is kept. Preserved
    decisions are reported when their own batch comes up again
    (`hold:managed-reconciliation`) and never block other batches; recovery does not
    stand in for the tick's work (once the stale intents are settled the tick reviews the
    outbox as a NEW job and attempt). ONE cleanup serves the normal path and the orphan sweep, with every sync
    mandatory: unlink the intent, fsync the batch directory, unlink the binding and
    markers, fsync the recovery directory (the sweep syncs the batch directory FIRST, so
    the intent's absence is durable before any record it protected is removed); an
    interruption leaves (intent + binding) or (no intent), never an intent without its
    binding. An operator reconciles a preserved batch (an unresolved or refused
    decision, or an ok outcome whose terminal record was never written) with the
    installed tick's `--config <cfg> --reconcile <batch>`, under the review lock. It writes a
    deterministic reconciliation record into the recovery directory, releases the
    attempt's STARTING lease with that record's digest as the terminal reference, and
    reads the authority back. The batch STAYS HELD: its result is unknown, so freeing
    the slot never makes it eligible again. Only `--reconcile <batch> --retry` clears
    the intent and its records so the next tick reviews it as a new attempt. The verb is
    idempotent: a re-run reuses the record (one that disagrees refuses) and takes an
    already-released lease as it stands, so a cut ssh call or a crash mid-run is resumed
    by running it again. Removing the intent by hand instead makes the next tick launch
    the same review again.
  - Each dispatch creates one private `run-<random>` directory under `state_root`
    (job store, stdin artifact); nothing sweeps them (an operator cleanup item).
  - A dispatch costs three quota brackets (route selection, planning, activation) and one transcript per session stays in the config directory.
  The typed-hold runner (`composer_review.ManagedHoldRunner`, exact class only) can
  only refuse: it needs no receipt authority and records no start intent, so it
  leaves nothing that would later hold a tick as `managed-reconciliation`.

The **managed enrollment marker** (`<state>/managed-review-enrolled.json`),
which switches the legacy review off for the state, is published only once
dispatch readiness is proven (the whole assembly built, the registration bound). A
valid noop or any hold never publishes it, so legacy review keeps running until
managed dispatch can actually run. Once it exists the direct (legacy) reviewer
refuses (`hold:managed-enrolled-legacy-refused`) and runs no subprocess; that is
pinned by `test_composer_managed_assembly`. The direct path itself stays in
`composer_review.py` for current production and is OUT of the audited surface.

## Legacy / managed coexistence

The shared review lock only serializes callers. For one review state:
- the managed tick (bootstrap and `composer_review.main(managed_review=...)`)
  refuses with the fixed code `legacy-review-active` / `hold:legacy-review-active`
  while a direct run holds `<state>/review-legacy.lock`, while
  `<state>/legacy-review-timer.active` exists, or (default state only) while the
  legacy `composer-tick.timer` is enabled
  (`~/.config/systemd/user/timers.target.wants/composer-tick.timer`);
- the legacy (direct) review refuses with `hold:managed-enrolled-legacy-refused`
  once the managed enrollment marker exists.

## Operator Activation Steps

1. **Stage:** `stage_managed_composer.py manifest` then `stage` into an isolated
   staging root (verify with `stage_managed_composer.py verify`).
2. **Quiesce legacy review for this state FIRST:** wait for any running
   `composer-tick.service` to finish and make sure no
   `<state>/legacy-review-timer.active` marker remains. The managed tick refuses
   while a direct run, that marker or (default state) the enabled timer link is
   present (see Legacy / managed coexistence). The old timer itself is stopped for you by the
   install step (step 4); an operator who wants it quiet earlier runs
   `systemctl --user disable --now composer-tick.timer`.
3. **Update the installed legacy wrapper:** the legacy timer runs the INSTALLED
   copy (`~/.local/bin/composer-tick.py` importing
   `~/.local/bin/composer_review.py`), not the repository. Re-run
   `composer_deploy.sh` (without `--arm-timer`) from the same checkout the
   generation was staged from, so the installed copy carries the
   managed-enrollment guard (`hold:managed-enrolled-legacy-refused`). The
   managed tick verifies this byte-for-byte (`legacy-wrapper-stale`).
4. **Install the bootstrap** at a trusted absolute path:
   `stage_managed_composer.py install-bootstrap` (default directory
   `~/.yggterm/swarm/composer/managed/bin`). Before it writes anything it stops and
   disables the old miner's systemd user units, one `systemctl --user disable --now
   <unit>` call each for `composer-tick.timer` and `composer-tick.service`
   (`stop_legacy_miner_units`). Those units run against the account's own home (the
   passwd entry, systemd's `%h`), so the install stops them only when `$HOME` is that
   home: a bootstrap installed for a separate service home (its own `HOME`, state,
   policy and enrollment) shares no outbox with the old miner and leaves it running.
   An account home that cannot be read refuses the install before either unit is touched.
   A host without `systemctl` has nothing to stop, and a
   unit the service manager reports as absent needs no stopping; any other failure
   of either unit refuses the install and writes nothing, and one unit's absence
   never hides the other's failure. Cron lines are not edited: a cron-launched
   installed miner is held by the digest pin (`legacy-miner-stale`). The install then
   prints the exact `ExecStart`.
5. **Pin:** write the callsite config (private `0600`, under `$HOME`) with the
   schema above, `generation_dir` and the manifest's `package_digest`.
6. **Enroll:** write the enrollment JSON with `qualified_producers`,
   `enabled: true`, `lease_authority_remote` (routing file and the exact
   pool/host/slot), `dispatch_root`, a strict `authorizer_policy` and the
   `dispatch_assembly` object.
7. **Enable managed timer:** a systemd user timer whose service runs the line
   printed in step 4, i.e. `ExecStart=/usr/bin/python3 -I -B
   %h/.yggterm/swarm/composer/managed/bin/composer-managed-tick.py --config
   %h/.yggterm/config/swarm/composer-managed.json` (absolute interpreter and
   script; no `COMPOSER_MANAGED_CONFIG`). A tick whose enrollment lacks the
   `dispatch_assembly` object holds `managed_dispatch_unavailable` and the legacy
   review stays authoritative.

## Durability and evidence storage

The batch directory is created durably (each new entry fsynced through its
parent: state, `reviews/`, batch directory), the snapshot and brief are written
durably, and then the verdict artifacts (in a managed run, in `private-evidence/`)
and the dispatch marker are each written to a temp file, fsynced, renamed, and
the directory fsynced, in that order; `advisory-ok` is reported only afterwards.
Any fsync/rename failure is a hold that enters retry accounting. A failure
BEFORE the marker rename is a `hold:storage-failure` that leaves the previous
marker untouched. Once the rename over the marker has been ISSUED, the publishing
path never rolls back or retracts that marker, for ANY reason: a directory fsync
that reports an error, an interruption (KeyboardInterrupt, SystemExit, any other
exception) and every later failure all keep the marker AND the intent. An fsync
error does not prove the rename was not durable, and the marker may be the only
durable acceptance. A managed run holds retryably (`hold:managed-recovery-pending`)
and the next tick's recovery re-verifies the exact marker against the pinned
authority. There is no rollback licence: the marker is retracted only through the
verified-mismatch gate, which requires a confirmed `Mismatch` from the acceptance
verifier and refuses at runtime any other input.

**A replacement never discards the prior acceptance.** Before a managed marker
replaces the current one, the current ACCEPTED marker's exact bytes are kept in the
new batch's `private-evidence/prior-marker.json`. A retraction acts only when the
marker on disk is the retracted batch's own (a lost rename leaves the prior
generation in place, and it is left untouched), and it RESTORES the preserved prior
acceptance; only when there was none is the candidate replaced by a
`storage-uncommitted` marker (or, failing that, removed). If the marker or the
prior record cannot be read, nothing is touched. Recovery decides which generation
committed by reading the marker: the marker naming THIS attempt and failing the
full verifier is a confirmed mismatch (retracted, prior restored, settled as never
accepted); any other marker means the candidate never committed, and its
publication is RESUMED (below).

**Recovery resumes a released attempt's publication.** Before any post-release
check can hold, the forward path records, in the batch's private evidence, what the
released attempt returned (`released-<request>.json`: the exact output bytes, the
native session and attestation, the route record and the basis digests). When a
later tick's recovery finds that attempt RELEASED and no committed marker for it,
it re-derives the publication from durable evidence: the record is believed only
where the VERIFIED terminal evidence agrees (output digest, session), the verdict
is parsed again from the snapshot's ids, the binding is compared in full, the same
outbox fence runs on the real outbox under the writer lock, and the shared
publication builder, `write_marker` and the full acceptance verifier publish and
verify it, after which the intent is cleared (`published_on_recovery`). Only a
confirmed non-acceptance (a changed outbox, an output the evidence does not
confirm, a schema rejection, a verifier mismatch) records `released_unaccepted`;
an unreadable record, marker, snapshot or binding holds pending. An attempt whose
runner never returned (a crash before the release) has no record and is settled as
before.

**The persisted binding is compared in full.** The shared acceptance check (the
same function behind live acceptance, replay, recovery and every reader) compares
the batch's persisted binding, when present, with the terminal attempt it
verified: request, operation, job, LEASE job, attempt and lease binding. The
pre-publication acceptance record makes the same comparison through the same
function. Cleanup (`_clear_verified`) refuses unless the verification carries that
comparison's proof for the batch and the binding on disk is still exactly the bytes
compared.

**Recovery storage errors never become a successful noop.** A transient storage
error while building the recovery dispatcher, and an unavailable transcript or
capture during settlement (`Hold("evidence_unavailable")`), hold
`hold:managed-recovery-pending` (nonzero) before the outbox is examined; recovery
reads the transcript itself and re-raises a read error that does not settle what
the transcript is, so it is never folded into a decoder failure. And a tick never
reports `noop` (outbox absent, empty, or already reviewed) while recovery left a
batch on hold: that hold is reported instead. The same holds for every publisher that uses the shared
atomic publish helpers: `PublishSyncFailed` reports an unconfirmed publication,
never a confirmed undurable one.

Every lookup failure while acceptance evidence is read (marker path resolution,
the artifact directory, legacy provenance, the lease and job-store reads, the
binding and terminal-evidence reads before publication, the first post-release
check) is a retryable hold that preserves marker and intent; it is never a
mismatch, a retraction or a persisted refusal. One classifier decides, and a
mismatch cannot be constructed while a lookup error is being handled. A refusal is
persisted only after a second, independent verification returns the same mismatch.

First use of any state, enrollment or evidence directory makes the new entry
durable through an ESTABLISHED ancestor (one this user does not own, a mount root,
or `/`) on every attempt, retries included, so a directory an earlier failed attempt
created is never taken as already durable.

A torn tail of the recovery ledger is repaired (recorded in the repairs log, then
cut) under the ledger's writer lock before the next row is appended; a
newline-terminated row is never cut. The acceptance verifier likewise repairs a torn
dispatch journal tail under the operation lock before judging the journal; a complete
corrupt row is never cut.

**Journal format.** A managed operation journal records its `native_attested` row
with the current `artifacts_format`. No format migration, legacy acceptance or
reconcile verb exists: at the start of recovery on every managed tick, an
`ops/*/journal.jsonl` whose `native_attested` row carries any other format holds the
tick with the fixed status `hold:managed-journal-format-unsupported`
(`_unversioned_journals`). Only newline-terminated rows are read, so a torn tail
never triggers it and is never cut; a read error holds recovery pending. The hold
repeats on every tick, and the journal is neither converted nor rewritten.
`python3 -m tools.swarmharness.composer_managed_entry` has no command
line: any invocation, the retired `reconcile` verb included, exits with the fixed
status `2` (`RETIRED_INVOCATION_EXIT`) and does nothing.

Crash recovery of a Claude attempt reads the session transcript from the ENROLLED
`claude_config_dir/projects`, pinned on the controller's receipt authority, never
from the home default. A Codex attempt is recovered from the rollout under the
enrolled `codex_home/sessions`, located by the `workspace` and `bound_at_ns` the
binding records (`spec-codex-activation-producer.md` §4).

## Outbox fence (the miners' real outbox)

Every miner, lock-aware or legacy, writes the kernel's `outbox.jsonl`. A managed run
reads it ONCE, under the outbox writer lock, at its start; those bytes are parsed and
digested in memory and the only durable copy of the proposals is the batch snapshot
written under the verified private review ancestry (no copy beside the outbox: a
managed-generation mirror, `managed-outbox.jsonl`, is not kept, and one left behind
is removed under the writer lock). Every later basis check re-reads the REAL `outbox.jsonl`:
the post-review check (which takes the writer lock and holds it until the dispatch
ends) and the final fence immediately before the marker is written hold
`stale-basis` when it differs from the snapshot (absence included). A lock-aware
miner cannot write between the final check and the acceptance commit (it waits on
the lock); a legacy, unlocked append before the final fence is DETECTED by that
recheck; one after the commit belongs to the next batch. No process or service
manager is probed for a running miner. What keeps an unlocked miner away is the
installed-miner pin (`legacy-miner-stale`, above) and the install step, which stops
and disables the old miner's systemd user timer and service (see Operator Activation
Steps). An old copy run by hand, or launched by a cron line that is not edited, is an
operator action outside the threat model; the unlocked append it can make is still
caught by the final re-read of the real outbox.

**Downstream consumers bind to the accepted basis.** Once a batch is accepted,
the miners' `outbox.jsonl` no longer describes it: it may grow (a late legacy
append after the commit is permitted). Every consumer of an accepted batch (the M1 reviewed-batch loader included)
obtains the verified `verdict.json` and its basis from one door,
`read_accepted_verdict`, which returns the outbox digest the acceptance recorded
(equal to the marker's, and bound to the terminal request), and compares the
verdict against that digest. No consumer reads or hashes a live outbox file; a
plain name search over the non-producer modules enforces it.

Every write goes through one routine: the temp file has a RANDOM name with a
recognizable prefix (`.ygg-atomic.<name>.<16 hex>.tmp`), is created
`O_CREAT|O_EXCL|O_NOFOLLOW` mode `0600` relative to an `O_NOFOLLOW` directory
descriptor (so a planted link or pre-existing temp is never followed or reused),
is written, fsynced and renamed over its target, the directory is fsynced, and the
temp is unlinked on any failure the process survives. A process death between
creation and rename leaves the temp behind. Nothing sweeps it: leftover temp files
after repeated crashes are an operator cleanup item, harmless to correctness (a
target is only ever replaced by a complete, synced file). A temp that is crash
evidence (the broker's unresolved-marker temp) uses the `.ygg-atomic-evidence.`
prefix; its reader settles and removes it, and the broker still recognizes the older
`.<name>.<16 hex>.tmp` form as crash evidence.
In a managed run the batch directory is a verified private directory (uid-owned,
`0700`; tightened if looser, refused if not uid-owned) holding the brief and the
snapshot, and ALL reviewer payload (`verdict.md`, `verdict.json`,
`verdict-rejected.txt`, `verdict-stale.txt`) lives only in its private
`private-evidence/` subdirectory (`0700`, files `0600`), written through the same
routine; the batch directory itself carries no verdict text.

## Fixed diagnostics (managed runs)

A managed run emits, logs (hold log, retry ledger) and posts only fixed codes:
free-form hold detail (exceptions, route facts, reviewer text) is replaced by
`managed-detail-redacted`; a typed runner hold carries only `reason=<code>`; the
retry ledger keeps only the reason prefix; the board post carries counts and no
reviewer text or path. The legacy (direct) review output is unchanged.

## Production Gate and Rollback

- **What stays gated:** Production activation requires zero open blocking
  findings and a live isolated proof; unqualified harnesses (including Claude
  until qualified) remain held.
- **Rollback:** stop and disable the managed timer, wait for the service to
  finish, let one final managed tick (or automatic recovery on the next tick)
  settle any pending `managed-review-intent.json` (binding-less intents of the
  binding runner and prepare-time holds clear automatically; a refused result or an
  unprovable intent stays a named hold until an operator removes the intent, the
  `<dispatch_root>/recovery/*-<batch>.json` records; durable terminal records finish lease
  release; crashed post-grant attempts settle to `unresolved` and leave the
  `STARTING` lease for operator/authority reconciliation; `settlement_pending` or
  unreachable-authority holds retry on the next tick), remove
  `<state>/managed-review-enrolled.json`, then re-enable `composer-tick.timer`.
  `composer_deploy.sh` is untouched.
