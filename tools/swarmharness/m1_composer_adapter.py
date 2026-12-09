"""Joined Composer review pilot: focused caller adapter (offline, source-only).

One trusted-controller join that carries an already-reviewed composer batch
through the accepted durable review planes, without adding authority:

  reviewed batch -> review_jobs.Store admit/claim -> review_stage.Bridge
  staging (SessionReview chain opened) -> the accepted broker Dispatcher
  (exactly-once launch, worker_entry memory gate, native-worker-exit
  supervision) -> native-worker-exit handoff record.

This module owns no policy, quota, budget, privacy, denial or editor
authority, and it SIGNS NOTHING. Editor acceptance is a separate signer:
no importable production path in this module can produce an editor verdict.
The pilot's fixture acceptance lives only in the test module, behind a
guard that refuses the default control key and the default review base.

Observations are read, never inherited. completion_decision reads the job
store at call time (state, stop flag, generation, sealed envelope) and
compares the caller's admission with that sealed envelope. Nothing it
decides rests on the admission alone.

The caller supplies every isolated root and the harness command. Worker
JSON never supplies command, environment, gate, policy or authorization.
All writes go to caller-supplied isolated roots. No model, network,
credential or queue operation exists here.

REVIEW TRANSPORT SEAM (run_reviewed_transport)
----------------------------------------------
composer_review._dispatch ends in one direct `subprocess.run(cmd, cwd=...)`
of its review transport. run_reviewed_transport is the shape that call
would be replaced with once the joined subject is approved. The prompt
travels as the broker's immutable stdin artifact (0400, outside the
transport cwd, sha256 recorded by the broker in intent.json), never as a
mutable ./brief.md. The transport environment is frozen: PATH, HOME, and a
UTF-8 locale. It contains no secret values.

Mapping onto composer_review's failure kinds (the seam does this; this
module never touches the retry ledger):

  TransportResult                         seam action                     _hold_exit status
  --------------------------------------  ------------------------------  ------------------------------------------
  hold_code == 'transport_absent'         record_failure('transport-absent')  review-unavailable:transport-absent
  hold_code (any other typed Hold)        record_failure('dispatch-hold:<code>')  hold:dispatch-<code>  (no retry: see below)
  timed_out                               record_failure('timeout')       review-failed:timeout
  returncode != 0                         record_failure('transport-exit-N') review-failed:transport-exit
  returncode == 0                         parse stdout (utf-8 replace)    unchanged parse_verdict path

A typed Hold is no_retry_authorized. Identities are deterministic per batch
(batch_ids), so a retry re-enters the same admitted job and holds at stage
(claim_mismatch) before dispatch. No second launch is possible through this
seam. A retry is therefore not a liveness path today: a batch whose first
attempt did not complete stays held until a reconciliation verb exists. That
verb is a named prerequisite and is not built here. The attempt number that
run_reviewed_transport accepts is reserved and currently inert (see its
docstring). A finished attempt's journal is the record, and dispatch_worker
replays it with the recorded arguments.

The result's stdout is raw bytes. The seam must decode it through
stdout_text(), which applies utf-8/replace and then universal-newline
translation, exactly as composer_review's text-mode subprocess does. A test
pins stdout_text against a real text-mode child. Execution identity is
unattested under the default readback. That is recorded in `detail` as
evidence and is not a gate.
"""

try:
    from . import durable_fs
except ImportError:
    import durable_fs
from dataclasses import asdict, dataclass
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import stat
import subprocess
from typing import NamedTuple
import uuid

from . import review_invocation as invocation
from . import review_jobs as jobs
from . import review_snapshot as capture
from . import review_stage
from . import worker_entry as entry
from .broker_worker_adapter import (Dispatcher, Journal, READBACK_CAP,
                                    authoritative_child_exit,
                                    WAIT_LIMIT, Hold as DispatchHold)
from .review_completion import (Admission, Decision, Fault, Job, Observation,
                                Status, _parse, assess)

NAMESPACE = uuid.uuid5(uuid.NAMESPACE_URL, 'urn:yggterm:composer-review-pilot:v1')
ROOT_NAMES = ('job', 'bridge', 'snapshots', 'invocation', 'evidence',
              'workspace', 'stdin')
CLAUDE_EFFORTS = ('low', 'medium', 'high', 'xhigh', 'max')
PARENT_REF = 'composer-reviewed-batch'
TRANSPORT_PATH = '/usr/bin:/bin'
# Store state -> kernel observation state. invocation-started records that the
# child was authorized and started. Completion additionally requires its
# attempt's recorded reap and a matching outcome inspected by the editor.
_KERNEL_STATE = {'invocation-started': 'review_pending'}
# Subject git runs under this fixed environment and config (see seal_subject_repo).
SUBJECT_GIT_DATE = '1970-01-01T00:00:00Z'
SUBJECT_GIT_FLAGS = ('-c', 'core.hooksPath=/dev/null',
                     '-c', 'init.defaultObjectFormat=sha1',
                     '-c', 'init.templateDir=',
                     '-c', 'user.name=pilot',
                     '-c', 'user.email=pilot@example.invalid',
                     '-c', 'commit.gpgsign=false')


class Hold(Exception):
    """Pilot-level typed refusal; retained, never a permission."""
    def __init__(self, code, **detail):
        self.code = code
        self.detail = detail
        self.no_retry_authorized = True
        super().__init__(code)


class TransportResult(NamedTuple):
    """Outcome of one seam transport run. Field order is part of the contract."""
    returncode: object      # int (negative = signal) or None when unobserved
    stdout_bytes: bytes     # raw child stdout, bounded; decoded by the seam
    stderr_tail: str        # last bytes of child stderr, utf-8 replace
    timed_out: bool         # supervision bound reached (outcome reason)
    hold_code: object       # str typed Hold code, or None
    detail: str             # bounded evidence line; never a secret


@dataclass(frozen=True)
class PilotReceipt:
    """JSON-serializable run receipt for the retained artifact bundle."""
    batch: dict
    job: dict
    staging: dict
    dispatch: dict
    handoff: dict
    acceptance: dict
    holds: list

    def to_json(self):
        return json.dumps(asdict(self), indent=1, sort_keys=True)


def _sha(data):
    return hashlib.sha256(data).hexdigest()


def _read(path):
    return Path(path).read_text(encoding='utf-8')


def _code(error):
    code = getattr(error, 'code', None)
    if code:
        return str(code)
    return str(error.args[0]) if error.args else type(error).__name__


def load_reviewed_batch(composer_state, receipt_authority=None):
    """Validate and freeze a composer reviewed batch from its state dir.

    Reads dispatch.json (marker advisory-ok), verdict.json and
    outbox-snapshot.jsonl; re-derives the content-bound batch identity with
    composer_review's own pure functions and checks every recorded digest.
    Any mismatch is a typed hold: a reviewed batch is trusted only through
    its own recorded bytes.

    The outbox the verdict covers is the ACCEPTED BASIS returned with the
    verified verdict (``read_accepted_verdict``: the digest the acceptance
    recorded), never a live outbox file. The miners' outbox may grow
    after acceptance; that never invalidates an accepted batch.
    """
    from . import composer_review as cr
    state = Path(composer_state)
    try:
        marker = json.loads(_read(state / 'dispatch.json'))
    except (OSError, ValueError) as e:
        raise Hold('marker_unreadable', detail=str(e)[:120]) from None
    if marker.get('protocol') != cr.REVIEW_PROTOCOL or marker.get('status') != 'advisory-ok':
        raise Hold('batch_not_reviewed', status=str(marker.get('status'))[:60])
    try:
        batch_id = marker.get('batch')
        if (type(batch_id) is not str or len(batch_id) != 16
                or any(c not in '0123456789abcdef' for c in batch_id)):
            raise ValueError('marker_invalid_batch')
        batch_dir = state / 'reviews' / ('batch-' + batch_id)
        snapshot_path = (batch_dir / cr.SNAPSHOT_NAME).resolve()
        if not snapshot_path.is_relative_to(state.resolve()):
            raise ValueError('marker_snapshot_outside_state')
        # Only an ACCEPTED attempt yields a verdict: the marker's managed acceptance
        # is verified in full against the controller's pinned receipt authority.
        verdict_text, accepted_outbox = cr.read_accepted_verdict(
            marker=marker, state_root=state, receipt_authority=receipt_authority)
        verdict = json.loads(verdict_text)
        snapshot_bytes = snapshot_path.read_bytes()
    except (OSError, ValueError) as e:
        raise Hold('batch_artifacts_unreadable', detail=str(e)[:120]) from None
    rows, faults = cr.load_outbox_bytes(snapshot_bytes)
    if faults or not rows:
        raise Hold('snapshot_not_canonical', faults=len(faults))
    ids = sorted({cr.proposal_identity(r) for r in rows})
    batch = cr.batch_identity(ids)
    if (verdict.get('batch') != batch or marker.get('batch') != batch
            or verdict.get('proposal_ids') != ids
            or verdict.get('snapshot_sha256') != _sha(snapshot_bytes)
            or verdict.get('outbox_sha256') != accepted_outbox
            or verdict.get('protocol') != cr.REVIEW_PROTOCOL):
        raise Hold('batch_identity_mismatch', batch=batch)
    return dict(batch=batch, proposal_ids=ids, counts=verdict.get('counts'),
                snapshot_sha256=verdict['snapshot_sha256'],
                outbox_sha256=verdict['outbox_sha256'],
                snapshot_bytes=snapshot_bytes, verdict=verdict,
                state=str(state))


def batch_ids(batch):
    """Deterministic admission identities for one reviewed batch.

    The same batch always yields the same ids, so a lost-ack admit or claim
    replays byte-stable instead of contradicting its first attempt."""
    base = str(batch['batch'])
    return {name: str(uuid.uuid5(NAMESPACE, base + ':' + name))
            for name in ('task', 'dispatch', 'worker', 'claim')}


def operation_id(batch_id, phase, attempt=0):
    """Deterministic operation id: batch id, phase, and attempt number."""
    if type(attempt) is not int or attempt < 0:
        raise Hold('invalid_attempt')
    return str(uuid.uuid5(NAMESPACE, '%s:%s:%d' % (batch_id, phase, attempt)))


def _reviewed_snapshot(batch):
    data = batch.get('snapshot_bytes') if isinstance(batch, dict) else None
    if type(data) is not bytes or _sha(data) != batch.get('snapshot_sha256'):
        raise Hold('batch_identity_mismatch')
    return data


def admit_job(store, *, batch, artifact_id, source_scope, selection, criteria,
              task_id, prompt_bytes, dispatch_uuid, worker_native_uuid,
              claim_operation_id, worker_harness='pilot-worker',
              owner_stop_generation=0):
    """Admit one reviewed-batch job and claim it (revision 1).

    Original request bytes are derived from the frozen batch, never supplied
    by the caller. prompt_bytes are the exact brief bytes the reviewer reads;
    their digest seals the admission. Every identity is an explicit argument
    (no random defaults). With the identical envelope and claim operation, a
    retry after a lost ack replays the admission and the claim.
    """
    original = _reviewed_snapshot(batch)
    binding = selection.editor_binding
    admission = Admission(1, task_id, dispatch_uuid, _sha(prompt_bytes),
                          tuple(criteria), worker_harness, worker_native_uuid,
                          selection.editor_identity, selection.editor_binding_digest,
                          selection.config_digest, owner_stop_generation)
    envelope = dict(schema=1,
                    original_request_sha256=_sha(original),
                    parent_ref=PARENT_REF,
                    admission=asdict(admission), admission_digest=admission.digest,
                    artifact_sha256=artifact_id,
                    source_scope=list(source_scope),
                    review_policy_sha256=selection.policy_digest,
                    protocol=review_stage.PROTOCOL)
    receipt = store.admit(envelope)
    attempt_id = store.claimed_attempt_for_operation(claim_operation_id)
    if attempt_id is None:
        attempt_id = jobs.LocalAttemptMinter().mint_attempt()
    claim = store.change('claim', operation_id=claim_operation_id,
                         expected_revision=0, generation=owner_stop_generation,
                         attempt_id=attempt_id,
                         data=dict(lease_seconds=3600))
    return dict(store=store, admission=admission, envelope=envelope,
                binding=binding, claim=claim,
                claim_operation_id=claim_operation_id,
                admission_reconciled=receipt.reconciled)


def stage_job(bridge, store, *, expected_revision, token, generation,
              operation_id, repo, request, selection, tier, completion_claim):
    """Stage through the accepted Bridge; opens the SessionReview chain."""
    return bridge.stage(store, expected_revision=expected_revision, token=token,
                        generation=generation, operation_id=operation_id,
                        repo=str(repo), request=dict(request),
                        editor_binding=selection.editor_binding,
                        config_digest=selection.config_digest, tier=tier,
                        completion_claim=completion_claim)


def dispatch_worker(dispatcher, store, *, operation_id, expected_revision,
                    token, generation, command, environment, cwd, stdin_path,
                    requested, authorize=None, wait_timeout=120):
    """One durable dispatch through the accepted Dispatcher."""
    return dispatcher.dispatch(store, operation_id=operation_id,
                               expected_revision=expected_revision, token=token,
                               generation=generation, command=list(command),
                               environment=dict(environment), cwd=str(cwd),
                               stdin_path=str(stdin_path), requested=dict(requested),
                               authorize=authorize, wait_timeout=wait_timeout)


def handoff_record(outcome, staging, job_state):
    """The native-worker-exit handoff: binds the reaped-exit dispatch
    evidence to the staged job subject. This record carries evidence, never
    acceptance; task_acceptance stays PENDING for the independent editor."""
    return dict(kind='native_worker_exit_handoff',
                job_id=job_state['job_id'], review_id=job_state['review_id'],
                operation_id=outcome.operation_id,
                subject_digest=staging.mapping['local_job']['subject_digest'],
                exit=outcome.exit, result_status=outcome.result_status,
                reasons=list(outcome.reasons), review_ready=outcome.review_ready,
                task_acceptance=outcome.task_acceptance,
                journal_digest=outcome.journal_digest,
                evidence_directory=outcome.evidence_directory)


def _reaped_exit(state, handoff, dispatch_operation_id, journal):
    """Verify an exit against the receipt anchored by the actual parent waiter."""
    attempt = state['attempt']
    receipt = attempt.get('reaped_exit')
    if not receipt or type(handoff) is not dict or journal is None:
        return False
    if (handoff.get('kind') != 'native_worker_exit_handoff'
            or handoff.get('job_id') != state['job_id']
            or handoff.get('review_id') != state['review_id']
            or handoff.get('subject_digest') != attempt['local_subject_digest']
            or receipt['dispatch_operation_id'] != dispatch_operation_id
            or handoff.get('operation_id') != dispatch_operation_id
            or type(handoff.get('exit')) is not int
            or handoff['exit'] != receipt['exit_code']
            or receipt['exit_code'] != 0
            or handoff.get('review_ready') is not True
            or handoff.get('result_status') != 'ok'
            or handoff.get('task_acceptance') != 'PENDING'
            or handoff.get('reasons') != []):
        return False
    try:
        rows = Journal(journal).read()
        started = [row for row in rows if row.get('event') == 'child_started']
        exit_rows = authoritative_child_exit(rows)
        outcomes = [row for row in rows if row.get('event') == 'outcome']
        if len(started) != 1 or exit_rows is None or len(outcomes) != 1:
            return False
        # the sealed (last) row is the one the receipt binds and every check reads;
        # a pending row before it only has to follow the start
        started, exited, outcome = started[0], exit_rows[-1], outcomes[0]
        child = started['child']
        result = outcome['outcome']
        return (rows.index(started) < rows.index(exit_rows[0])
                <= rows.index(exited) < rows.index(outcome)
                and started['invocation_digest'] == receipt['invocation_sha256']
                and child['operation_id'] == dispatch_operation_id
                and child == exited['child'] == result['child']
                and jobs.digest(exited) == receipt['child_exit_sha256']
                and type(exited['exit']) is int
                and type(result['exit']) is int
                and exited['exit'] == result['exit'] == receipt['exit_code']
                and exited['timed_out'] is False
                and exited['reasons'] == []
                and result['review_ready'] is True
                and result['result_status'] == handoff['result_status']
                and result['task_acceptance'] == handoff['task_acceptance']
                and result['reasons'] == handoff['reasons']
                and jobs.digest(outcome) == handoff.get('journal_digest'))
    except (OSError, ValueError, KeyError, TypeError, AttributeError, DispatchHold):
        return False


def completion_decision(store, admission, subject_digest, review, *,
                        handoff=None, dispatch_operation_id=None, journal=None):
    """Read-only completion eligibility through the accepted kernel.

    Every observation comes from the job store read at call time: the
    sealed envelope admission, the stop flag, the generation, the state and
    the attempt's staged subject. The caller's admission must equal the
    sealed one. Owner stop after dispatch or after acceptance is a typed HOLD
    at the completion plane (Fault.OBSERVATION).

    A successful reap needs the current attempt's fenced receipt, matching
    journal events and a handoff naming the same job, review and staged subject.
    The independent editor's signed checks must name that exact outcome.
    """
    try:
        state = store.get().state
    except jobs.Hold:
        return Decision(Status.HOLD, Fault.OBSERVATION)
    try:
        sealed = _parse(Admission, state['envelope']['admission'])
    except (KeyError, TypeError, ValueError):
        return Decision(Status.HOLD, Fault.MALFORMED)
    attempt = state.get('attempt') or {}
    kernel_state = _KERNEL_STATE.get(state['state'])
    if (sealed.digest != admission.digest
            or state['stopped'] or state['unresolved']
            or kernel_state is None
            or state['generation'] != sealed.owner_stop_generation
            or attempt.get('local_subject_digest') != subject_digest):
        return Decision(Status.HOLD, Fault.OBSERVATION)
    if not _reaped_exit(state, handoff, dispatch_operation_id, journal):
        return Decision(Status.HOLD, Fault.OBSERVATION)
    observation = Observation(1, sealed.task_id, sealed.dispatch_uuid,
                              sealed.prompt_sha256, sealed.digest,
                              state['generation'], kernel_state,
                              sealed.editor_identity, sealed.editor_binding_digest,
                              sealed.config_digest)
    job = Job(1, sealed.digest, subject_digest, state['review_id'])
    decision = assess(sealed, job, observation, review,
                      required_receipt_ref='dispatch:' + handoff['journal_digest'])
    if decision.status is Status.ELIGIBLE:
        try:
            if store.get().state != state:
                return Decision(Status.HOLD, Fault.OBSERVATION)
        except jobs.Hold:
            return Decision(Status.HOLD, Fault.OBSERVATION)
    return decision


def _subject_git_env():
    """The only environment subject git sees. Built from scratch, never from
    os.environ: no GIT_DIR, GIT_WORK_TREE, GIT_INDEX_FILE or any other GIT_*
    variable of the caller, no HOME, no system or global git config."""
    return {'PATH': TRANSPORT_PATH, 'LC_ALL': 'C',
            'GIT_CONFIG_NOSYSTEM': '1', 'GIT_CONFIG_GLOBAL': os.devnull,
            'GIT_AUTHOR_DATE': SUBJECT_GIT_DATE,
            'GIT_COMMITTER_DATE': SUBJECT_GIT_DATE}


def seal_subject_repo(repo_dir, files):
    """Seal named artifact bytes as a one-commit git subject.

    The commit is deterministic: fixed identity and fixed dates, so an
    identical retry rebuilds the same request and commit. Git runs under
    _subject_git_env() with hooks disabled, no templates, and no signing. The
    new repository is verified to be repo/.git before anything is committed.
    Returns (repo, request). The directory must not exist yet.
    """
    repo = Path(repo_dir)
    if repo.exists():
        raise Hold('subject_repo_exists')
    names = sorted(files)
    for name in names:
        p = PurePosixPath(name)
        if p.is_absolute() or any(part in ('', '.', '..') for part in p.parts):
            raise Hold('invalid_subject_path')
    durable_fs.mkdir_entry_durable(repo, mode=0o700)
    for name in names:
        durable_fs.publish_atomic(repo / name, files[name])
    env = _subject_git_env()
    git = ['git', '-C', str(repo), *SUBJECT_GIT_FLAGS]

    def run(args):
        return subprocess.run(git + args, check=True, env=env,
                              capture_output=True, encoding='utf-8').stdout.strip()

    run(['init', '-q', '--template='])
    gitdir = run(['rev-parse', '--absolute-git-dir'])
    if os.path.realpath(gitdir) != os.path.realpath(repo / '.git'):
        raise Hold('subject_repo_not_isolated')
    run(['add', '--', *names])
    run(['commit', '-q', '--no-verify', '-m', 'pilot reviewed subject'])
    head = run(['rev-parse', 'HEAD'])
    request = dict(schema=1, commit=head, scope=PARENT_REF, paths=names)
    return repo, request


def stdout_text(stdout_bytes):
    """The text composer_review's text-mode subprocess.run(encoding='utf-8',
    errors='replace') yields: utf-8 with replacement, then universal newlines
    (\\r\\n and lone \\r become \\n). The seam must use this, not a bare decode."""
    if type(stdout_bytes) is not bytes:
        raise Hold('stdout_not_bytes')
    text = stdout_bytes.decode('utf-8', 'replace')
    return text.replace('\r\n', '\n').replace('\r', '\n')


def transport_command_environment(home):
    """The frozen environment a transport child runs under.

    PATH, HOME (so the CLI can find its own config and login state) and a
    UTF-8 locale. No secret values. The digest of this mapping is part of
    the broker plan."""
    if type(home) is not str or not os.path.isabs(home) or '\0' in home:
        raise Hold('invalid_transport_home')
    return dict(PATH=TRANSPORT_PATH, HOME=home, LANG='C.UTF-8', LC_ALL='C.UTF-8')


def _absolute_binary(binary):
    if type(binary) is not str or not os.path.isabs(binary) or '\0' in binary:
        raise Hold('transport_binary_not_absolute')
    return binary


def _model(model):
    if type(model) is not str or not model.strip() or '\n' in model or '\0' in model:
        raise Hold('invalid_model')
    return model


def claude_stdin_command(binary, *, model, effort):
    """argv for the native Claude CLI with its prompt on stdin.

    Flags verified against `claude --help` text only: -p/--print ("useful
    for pipes"), --model, --effort (low|medium|high|xhigh|max) and
    --no-session-persistence (documented as only working with --print). No
    prompt argument is given; the broker's stdin artifact is the prompt.
    Live stdin reading is not exercised here: no provider call is made.
    """
    if effort not in CLAUDE_EFFORTS:
        raise Hold('invalid_effort')
    return [_absolute_binary(binary), '-p', '--no-session-persistence',
            '--model', _model(model), '--effort', effort]


def codex_stdin_command(binary, *, model, effort):
    """argv for `codex exec` with the prompt on stdin.

    `codex exec --help` states: "If not provided as an argument (or if `-` is
    used), instructions are read from stdin." The flags mirror the review
    transport composer_review already runs, so only prompt delivery changes.
    """
    if type(effort) is not str or effort not in ('low', 'medium', 'high', 'xhigh'):
        raise Hold('invalid_effort')
    return [_absolute_binary(binary), 'exec', '--skip-git-repo-check',
            '--dangerously-bypass-approvals-and-sandbox',
            '-m', _model(model), '-c', 'model_reasoning_effort="%s"' % effort, '-']


def write_brief_stdin(directory, brief_bytes, *, forbidden=()):
    """Write the broker's immutable stdin artifact.

    Mode 0400, owned by this user, one link, outside every forbidden tree
    (the transport cwd and the worker workspace). The name carries the
    content digest: a retry with the same bytes reuses the file, and a
    different payload under the same name holds. Returns (path, sha256)."""
    if type(brief_bytes) is not bytes:
        raise Hold('brief_not_bytes')
    base = Path(directory).resolve(strict=True)
    info = base.stat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise Hold('unsafe_stdin_directory')
    for tree in forbidden:
        tree = Path(tree).resolve(strict=True)
        if base == tree or tree in base.parents:
            raise Hold('stdin_inside_forbidden_tree')
    digest = _sha(brief_bytes)
    path = base / ('brief-%s.txt' % digest)
    if path.exists():
        existing = path.lstat()
        if (not stat.S_ISREG(existing.st_mode) or existing.st_mode & 0o777 != 0o400
                or existing.st_nlink != 1 or path.read_bytes() != brief_bytes):
            raise Hold('stdin_artifact_conflict')
        return path, digest
    fd = durable_fs.open_fd_durable(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o400)
    try:
        view = memoryview(brief_bytes)
        while view:
            view = view[durable_fs.write_fragment(fd, view):]
        os.fsync(fd)
    finally:
        os.close(fd)
    return path, digest


def batch_roots(base, batch_id):
    """Deterministic private roots for one batch under `base`.

    Every directory except `job` is created 0700 here. The job store creates
    `job` itself, and a re-run finds the existing admitted store."""
    root = Path(base) / ('batch-' + batch_id)
    roots = {}
    for name in ROOT_NAMES:
        path = root / name
        if name != 'job':
            durable_fs.mkdir_entry_durable(path, mode=0o700, parents=True, exist_ok=True)
        roots[name] = path
    return roots


def _checked_roots(roots, cwd):
    if not isinstance(roots, dict) or set(roots) != set(ROOT_NAMES):
        raise Hold('invalid_roots')
    resolved_cwd = Path(cwd).resolve(strict=True)
    resolved = {}
    for name in ROOT_NAMES:
        path = Path(roots[name]).resolve()
        if path == resolved_cwd or resolved_cwd in path.parents:
            raise Hold('root_inside_transport_cwd')
        resolved[name] = path
    if len(set(resolved.values())) != len(ROOT_NAMES):
        raise Hold('roots_not_distinct')
    return resolved


def _default_wait_timeout():
    from . import composer_review as cr
    return min(float(cr.TIMEOUT_S), float(WAIT_LIMIT))


def _read_streams(directory):
    base = Path(directory)
    with open(base / 'stdout', 'rb') as source:
        stdout = source.read(READBACK_CAP + 1)
    if len(stdout) > READBACK_CAP:
        raise Hold('stdout_over_cap')
    with open(base / 'stderr', 'rb') as source:
        stderr = source.read(READBACK_CAP + 1)
    return stdout, stderr[-2048:].decode('utf-8', 'replace')


def _held(code, detail):
    return TransportResult(None, b'', '', False, str(code), str(detail)[:400])


def run_reviewed_transport(*, batch, batch_id, command, brief_bytes, cwd,
                           repo, request, roots, gate, policy_refs, selection,
                           criteria, task_id, requested, environment, attempt,
                           wait_timeout=None, readback=None,
                           worker_harness='pilot-worker', owner_stop_generation=0,
                           receipt_authority=None):
    """Run one reviewed transport through the joined planes.

    ``receipt_authority`` is the controller's pinned authority: the reviewed batch
    is re-verified through it (an accepted attempt only) before anything launches.

    Order: sealed artifact -> admit (deterministic ids, replay-safe) -> claim
    -> stage -> one durable Dispatcher launch. `command` must read its
    prompt from stdin, and the broker's stdin artifact is `brief_bytes`. The
    caller seals `repo`/`request` with seal_subject_repo. Every plane Hold
    becomes a typed hold_code in the returned TransportResult, so no
    exception reaches the seam. This function never calls acceptance or
    completion_decision.

    `attempt` is RESERVED. It feeds only the dispatch operation id. Re-entry
    for a batch whose job already exists holds at stage (claim_mismatch)
    before dispatch, whatever the attempt number, so no retry can relaunch
    until a reconciliation verb exists (not built here).
    """
    try:
        resolved = _checked_roots(roots, cwd)
        if not isinstance(batch, dict) or not isinstance(batch_id, str):
            raise Hold('batch_identity_mismatch')
        snapshot = _reviewed_snapshot(batch)
        verified = load_reviewed_batch(batch.get('state'), receipt_authority)
        if (batch_id != verified['batch'] or batch.get('batch') != verified['batch']
                or snapshot != verified['snapshot_bytes']):
            raise Hold('batch_identity_mismatch')
        workspace = resolved['workspace']
        stdin_path, stdin_sha = write_brief_stdin(
            resolved['stdin'], brief_bytes, forbidden=(cwd, workspace))
        if wait_timeout is None:
            wait_timeout = _default_wait_timeout()
        ids = batch_ids(batch)
        artifact_id = capture.Store(resolved['snapshots'],
                                    qualified_local=True).stage(repo, request).artifact_id
        store = jobs.Store(resolved['job'])
        joined = admit_job(store, batch=batch, artifact_id=artifact_id,
                           source_scope=request['paths'], selection=selection,
                           criteria=criteria, task_id=task_id,
                           prompt_bytes=brief_bytes,
                           dispatch_uuid=ids['dispatch'],
                           worker_native_uuid=ids['worker'],
                           claim_operation_id=ids['claim'],
                           worker_harness=worker_harness,
                           owner_stop_generation=owner_stop_generation)
        token = joined['claim'].state['attempt']['token']
        bridge = review_stage.Bridge(
            resolved['bridge'],
            capture.Store(resolved['snapshots'], qualified_local=True),
            worker_workspace=workspace, qualified_local=True)
        staging = stage_job(bridge, store,
                            expected_revision=joined['claim'].state['revision'],
                            token=token, generation=owner_stop_generation,
                            operation_id=operation_id(batch_id, 'stage'),
                            repo=repo, request=request, selection=selection,
                            tier='full',
                            completion_claim='composer batch staged for joined review')
        broker = invocation.Broker(resolved['invocation'],
                                   worker_workspace=workspace, qualified_local=True)
        dispatcher = Dispatcher(resolved['evidence'], broker=broker,
                                policy_refs=policy_refs, gate=gate,
                                readback=readback)
        outcome = dispatch_worker(
            dispatcher, store,
            operation_id=operation_id(batch_id, 'dispatch', attempt),
            expected_revision=staging.job_state['revision'], token=token,
            generation=owner_stop_generation, command=command,
            environment=environment, cwd=cwd, stdin_path=stdin_path,
            requested=requested, wait_timeout=wait_timeout)
        detail = ('operation=%s journal=%s stdin_sha256=%s reasons=%s' % (
            outcome.operation_id, outcome.journal_digest, stdin_sha,
            ','.join(outcome.reasons)))
        if outcome.exit is None:
            return _held('exit_unobserved', detail)
        stdout, stderr_tail = _read_streams(outcome.evidence_directory)
        return TransportResult(outcome.exit, stdout, stderr_tail,
                               'supervision_timeout' in outcome.reasons,
                               None, detail[:400])
    except (Hold, jobs.Hold, review_stage.Hold, capture.Hold, DispatchHold,
            invocation.Hold, entry.Held) as error:
        return _held(_code(error), type(error).__name__)
    except (OSError, ValueError, TypeError, KeyError, AttributeError,
            RuntimeError, subprocess.CalledProcessError) as error:
        return _held('seam_unresolved', type(error).__name__)
