# Spec — broker/worker-entry dispatch adapter

`tools/swarmharness/broker_worker_adapter.py` is a **thin production-caller
adapter**: it joins three already-accepted planes into ONE durable worker
dispatch and adds no authority of its own.

- `review_invocation.Broker` — exactly-once durable launch (intent /
  authorize / start CAS, pipe barrier, native-effect evidence).
- `worker_entry.Gate` — the memory-gate execution path shared with the
  entry module's detached-spawn half.
- `review_policy` — read-only default-editor observation compared against
  the sealed job admission, before intent and again inside the broker's
  authorize verifier.

The caller stays a trusted controller: it admits, claims and stages the job
through the accepted store APIs and supplies the harness command. Worker
output never supplies command, environment, gate, policy or authorization.

## The one durable flow

`Dispatcher.dispatch(store, ...)` under a per-operation flock:

1. **Plan fingerprint** over operation id, requested identity
   (model/provider/effort), command, environment, cwd, stdin, gate and
   policy refs. A retry with a different fingerprint is refused.
2. **Journal open** — append-only, hash-chained `journal.jsonl` per
   operation. Malformed history is held, never rewritten.
3. **Fresh policy observation** vs sealed admission (`precondition_policy_held`
   on drift), before any intent is written.
4. **Broker launch** with an authorize verifier that re-checks the admitted
   editor and re-runs the real `worker_entry` gate (`entry._gate`, staged
   per attempt) before authorization commits. Any gate/verifier refusal
   holds before release — no child exists.
5. **Supervision** — the adapter is the exclusive bounded waiter. Review
   evidence becomes ready only after the actual child exit is reaped
   (`review_ready=True` only past `child_exited` in the journal), never
   from a hook, ticket or timer. The process group is signalled only by
   the controller that spawned the child, while it still holds the child's
   Popen object and has not called `wait()`. In that state the child's pid,
   and with it the group number, stays reserved while the child is alive or
   an unreaped zombie. Dispatch refuses while SIGCHLD is `SIG_IGN`
   (`sigchld_ignored`), before anything is journaled or launched.
   Unreadable procfs for the supervised child is unknown state and holds,
   unreaped. Only state `Z` is an exit; `X` is not. Before the drain the
   controller confirms with a non-consuming `waitid` that it still waits for
   the child (`wait_ownership_lost` otherwise), so no group signal is sent to
   a child it does not wait for. On exit or timeout the group is drained
   BEFORE the child is reaped; `child_exited` and the outcome are journaled
   only once the group is observed empty. The exit code comes only from a
   `waitid` reap this controller performs, never from `Popen.wait()`, which
   reports 0 on ChildProcessError. A reaped leader is not descendant
   convergence. After reaping, the group is never signalled.
6. **Evaluation** — child stdout (bounded) is decoded by the readback
   callable (default: one JSON object; replaceable by native CLI adapters).
   Attested values start `UNKNOWN`; only readback data can overwrite them.
   Readback bytes come only from `_sealed_stdout`: they must match the size
   and sha256 of the capture seal recorded in the exit's `child_exited` row.
   Live capture and recovery (`_converge`, replay of a broker-reaped exit)
   take the same path. An exit without a seal yields no readback, so its
   attested values stay `UNKNOWN` and the outcome is not accepted.
7. **Unresolved marker** — a controller that cannot journal a reaped exit
   writes `journal.unresolved.json` via temp file, fsync, rename and directory
   fsync. Recovery treats a partial or corrupt marker as present-but-incomplete
   and settles it as `unresolved` (`native_effect` `UNKNOWN`), so the lease
   stays `STARTING`. Creating `ops`, an operation directory or a gate stage
   syncs its parent. The managed runner's release barrier re-syncs the evidence
   root, `ops` and the operation directory before the lease may release.

## Managed admission

A qualified controller can supply its admission controller and packet
to the supervised dispatcher. The managed lease store pins its local
path when opened. The dispatcher freezes the packet before
opening the operation journal. It binds the packet digest and local
lease authority to the operation fingerprint and forwards the snapshot
to the broker. Dropping managed admission, changing the packet or
substituting the authority requires a new admission. The journal
records the fingerprint without carrying the packet or lease database
path. Recovery replays a retained result and never starts a new process.

The controller supplies the native command for the admitted account and
host. The lease remains held until the designated terminal proof
verifier confirms the attempt. This entry point covers supervised
managed dispatch. Production Composer still needs a qualified producer,
native account activation and a verified callsite.
[Managed launch protocol](spec-auth-run-lease.md)

## Completion evidence

The controller that consumes the child's wait status appends the exit event
before recording its digest in the admitted attempt. The store mutation
uses the start revision, attempt token and owner stop generation. It also
matches the broker intent and start receipt digests. A busy store gets a
bounded retry of the identical mutation by the original waiter. A stop or
revision conflict holds immediately. The normalized exit is
zero on success, positive for a normal error exit and negative for a
signal. A zero is considered only after an explicit waiter receipt exists.

If the controller loses the exit receipt before the store commit, journal
recovery can report the observed exit for inspection. Only a receipt
anchored in the store supports completion. Recovery never manufactures that
receipt. If the store commit succeeded and the outcome write was
interrupted, recovery can replay the outcome against the stored exit.

The completion reader checks the attempt, child identity, journal outcome,
and the independent editor's signed checks reference. An owner stop,
nonzero exit, timeout, contradictory evidence, or missing receipt holds
eligibility. Legacy attempts remain readable and cannot acquire completion
evidence through replay alone. The storage contract assumes a trusted
controller and local store. A deployment with untrusted worker code must
keep the store and broker evidence outside that worker's write authority.

## Result semantics

`Outcome.result_status` is `ok` only when every reason is absent: identity
attested and matching, exit reaped, code 0, no supervision timeout, no
stop/race residue. An unattested requested dimension is a reason, never a
warning-only ok: effort that stays `UNKNOWN` after readback records
`requested_effort_unattested` in `reasons`, so `result_status` alone never
reads ok over an unverified requested identity. `task_acceptance` is
always `PENDING` — this adapter never consumes a verdict; the independent
reviewer does. `review_ready` is True only when a real exit is recorded
(a reaped exit code, or a journaled `child_exited` row reproduced on
replay); controller-loss convergence with an unobserved exit records
`review_ready=False` — it is NOT acceptance, NOT a review verdict.

Reasons recorded on `not_accepted` include:
`attested_<key>_mismatch`, `execution_identity_unattested`,
`requested_effort_unattested`, `exit_unobserved`,
`child_exit_<n>`, `child_signal_<NAME>`, `supervision_timeout`,
`submission_authorization_unresolved:<broker_code>`,
`controller_lost_exit_unobserved`, `boot_changed`.

## Hold (refusal) codes

`Hold` means retained unresolved state — never permission to spawn again.

| code | meaning |
|---|---|
| `invalid_dispatch_input` | caller input failed shape/bound validation |
| `sigchld_ignored` | SIGCHLD is `SIG_IGN` in the controller: the kernel reaps children itself, so no exit is observable. Refused before any plan, journal or launch; no record is written |
| `wait_ownership_lost` | `waitid` reports ChildProcessError for the supervised child: reaped by another waiter, or never this process's child. No group signal is sent and no exit code is derived |
| `dispatch_in_progress` | another live controller holds the op flock |
| `conflicting_operation` | journal fingerprint differs from this retry |
| `precondition_policy_held` | default-editor observation disagrees with admission |
| `entry_gate_held` | the worker-entry memory gate refused |
| `controller_verifier_refused` | caller authorize callable returned non-True |
| `launch_reconciliation_required` | broker hold with no released child; broker evidence must reconcile |
| `launch_effect_unresolved` | journal says opened but no child record while broker storage is in use — ambiguous crash window; hold for authoritative reconciliation |
| `child_identity_unverifiable` | child identity unreadable at spawn (no cause), or boot id unreadable at converge (cause `boot_id`) |
| `recorded_child_pid_reused` | live PID's start time differs from the recorded child |
| `recorded_child_group_mismatch` | live PID's process group differs from the recorded child |
| `recorded_child_boot_mismatch_pid_present` | recorded child predates this boot while a same-PID process exists |
| `child_identity_unverifiable` causes `proc_unreadable`, `leader_not_exited` | supervised child's procfs unreadable, or not a zombie before reap |
| `child_identity_unverifiable` cause `group_unreadable` | group visibility unknown (`None`): any `/proc` read failure other than the pid vanishing, PermissionError included. Unknown is never empty, and no outcome is journaled |
| `recovery_hold` reason `nonchild_group_lifetime_unprovable` | recovery of a child this controller did not spawn (or lost) found live group members that did not empty within the bound. Nothing is signalled, no outcome is journaled, and a `held` row is appended as the durable record. Not `review_ready`, not success |
| `child_identity_unverifiable` cause `unkillable` | own unreaped child: members survive SIGTERM and SIGKILL within the bound |
| `job_store_held` / `recover_unresolved` / `dispatch_unresolved` | wrapped upstream or unexpected failures |
| `unsafe_evidence_root` / `unsafe_operation_lock` | unsafe filesystem state |
| `unknown_operation` | recover on an op with no durable opened record |

## Replay and recovery

- A finished operation replays its recorded outcome (byte-stable
  `journal_digest`) without touching the child.
- A crash between the `child_exited` and `outcome` journal rows does not
  discard the recorded exit: converge uses the journaled `child_exited`
  row (exit code and reasons) so the replay reproduces the outcome the
  uncrashed controller would have recorded. Only an exit that was never
  observed converges with `exit_unobserved`-class reasons.
- `recover(operation_id)` re-enters after controller death for a started
  dispatch and never spawns. It verifies the recorded identity (boot id,
  start time, process group) and observes the recorded group without
  signalling. An empty group converges with the exit unobserved
  (`controller_lost_exit_unobserved`, not review-ready). A group that still
  has members when the bound expires holds durably as `recovery_hold`
  (`nonchild_group_lifetime_unprovable`) and records no outcome. Unknown
  group visibility holds.
- Recovery issues no signal of any kind, to a numeric group or to a pid.
  Two facts make this the only safe rule for a non-child. First, the
  controller that spawned the child is gone, so nothing structural reserves
  the child's pid or group number. Second, an open pidfd is not a
  reservation of a non-child's numeric pid or group: once the real parent
  reaps the leader and the group empties, the same numbers can name a
  different group, and a numeric `killpg` does not inherit the descriptor's
  identity check. A pidfd check made once, or a start-time and group read
  made once, is not an atomic lifetime guarantee either.
- Group kills happen only in supervision of the child this controller
  spawned and has not reaped. Never after that child is reaped, and never
  on a numeric group that this controller cannot tie to its own child.
- A journaled `child_exited` row from a child the broker reaped before
  release (no `child_started`) replays without a launch, keeping its
  recorded rejection reasons. It is review evidence, never acceptance.
- Ambiguous launch windows (opened, no child record, broker storage in
  use) hold `launch_effect_unresolved` — both `dispatch` and `recover`.

## Explicit extension points

Native CLI readback adapters stay external: the caller supplies the
harness command and may replace `json_readback`. Exactly one durable
launch flow exists, driven by the real `review_invocation` APIs.

## What is NOT proven

- The fake-gate/fake-child tests prove guard and journal mechanics under
  real multiprocess, real filesystems and real procfs reads. They do not
  exercise any real agent CLI, model, queue or network transport.
- Native readback adapters (model/provider/effort extraction from real
  CLIs) are extension points only — unproven here.
- The gate is re-run inside the authorize verifier from the accepted
  `worker_entry` code path; its detached-spawn half and queue transport
  are out of scope.
- Numeric pid or pgid reuse is not forced anywhere. The reuse cases are
  mocked, and the no-signal rule for non-children is established by the
  code path (no `killpg`/`kill` call is reachable from recovery), not by a
  kernel race experiment. The kernel semantics relied on are taken from the
  `pidfd_send_signal(2)` man page and the Linux PID-allocation source; the
  numeric-reuse step itself was not forced on the host.
- SA_NOCLDWAIT is not detected directly: Python's signal module does not
  expose the SIGCHLD flags. Auto-reaping under it is covered by the
  `waitid` ownership check (`wait_ownership_lost`), which no probe here
  exercises on a real kernel.
- `review_ready=True` means exit evidence exists; it is NOT acceptance,
  NOT a review verdict, and NOT production activation of the join.
- No claim that the production broker/worker join is active: qualification
  requires independent review and later activation by the owner.


## Recovery without a marker (round 3)

`recover()` identifies the child by the identity recorded in the `child_started` row (pid, process start time from `/proc/<pid>/stat` field 22, boot id), never by pid alone. When no `journal.unresolved.json` and no leftover temp marker exist (a crash before the temp file's creation, or loss of its unsynced directory entry) and a live process holds the recorded pid with a different start time on the same boot, that process is not the original: the operation settles as a durable `unresolved` outcome with reason `recorded_child_pid_reused`, nothing is signalled, and the lease stays STARTING. A recorded child that is simply gone converges through `_converge` as before. A pidfd is not recorded at start today, so none is consulted. `_write_marker_atomic` now syncs the directory after the temp file is created and written, and again after the rename.
