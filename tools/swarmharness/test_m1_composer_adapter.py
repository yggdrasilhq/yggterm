"""Joined Composer review pilot: offline integration tests.

Hits the accepted planes end to end with synthetic local identity, isolated
roots and a BENIGN FAKE CHILD (a plain local executable; never a model,
network, credential or installed service):

  composer_review subprocess (real code, fake transport) -> reviewed batch
  -> review_jobs.Store admit/claim (lost-ack replay) -> review_stage.Bridge
  staging -> accepted Dispatcher (worker_entry gate, exactly-once launch,
  reaped exit) -> native-worker-exit handoff -> FIXTURE acceptance (this
  file only) -> review_completion ELIGIBLE -> owner stop -> typed HOLD.

Scratch goes under M1_PILOT_ARTIFACT_DIR when set, else the system temp dir.
Retained receipts go under M1_PILOT_RECEIPT_DIR when set, one run per
directory.
"""
from dataclasses import asdict, replace as dataclass_replace
import hashlib
import inspect
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from unittest import mock
import unittest
import uuid

from . import composer_review as cr
from . import test_composer_managed_dispatch as dispatch_tests
from . import review_jobs as jobs
from . import review_invocation as invocation
from . import review_policy as rp
from . import review_snapshot as capture
from . import review_stage
from . import session_review as sreview
from . import swarmconfig as sc
from . import worker_entry as entry
from . import m1_composer_adapter as pilot
from .broker_worker_adapter import Dispatcher, Journal, Hold as DispatchHold
from .review_completion import Status, Fault
from .test_review_policy import fixture as policy_fixture

HERE = Path(__file__).resolve().parent
# Pinned bytes of the accepted broker subject (the adapter imports it).
ACCEPTED_DIGESTS = {
    'tools/swarmharness/broker_worker_adapter.py':
        '29f3daa28a07f0ba8a58397373d3518618cb3e0bb8166330f4167eea2c8f0d55',
    'tools/swarmharness/test_broker_worker_adapter.py':
        '3f1ec81993cc0de1fbef8d2ad2ee4790c1a40165e803b178870dfbf9066e2600',
    'docs/spec-broker-worker-adapter.md':
        'dfaaef79cb5b5e4dad1c20b679806a651dbf34c543b89e1c9aa33116f2835e02',
}
ARTIFACT_DIR = Path(os.environ.get('M1_PILOT_ARTIFACT_DIR')
                    or tempfile.gettempdir()) / 'composer-pilot'

CRITERIA = ('reviewed batch identity is content-bound and digests match',
            'durable dispatch recorded a reaped native-worker exit',
            'editor approval covers every acceptance criterion')
REQUESTED = dict(model='fixture-model', provider='fixture-provider',
                 effort='fixture-high')
READBACK = json.dumps(REQUESTED, sort_keys=True)
GATE_NAMESPACE = '-pilot'

# Child: carries its stdin to a file, then emits the readback object.
CHILD = ('import sys\n'
         'from pathlib import Path\n'
         'Path(sys.argv[1]).write_bytes(sys.stdin.buffer.read())\n'
         'sys.stdout.write(sys.argv[2])\n')
# Child: exits 0 only when the frozen transport environment reached it.
ENV_CHILD = ('import os, sys\n'
             'ok = (os.environ.get("HOME") == sys.argv[1]\n'
             '      and os.environ.get("LANG") == "C.UTF-8"\n'
             '      and os.environ.get("LC_ALL") == "C.UTF-8")\n'
             'sys.stdout.write(sys.argv[2])\n'
             'sys.exit(0 if ok else 7)\n')
SEAM_OK = ('import sys\n'
           'data = sys.stdin.buffer.read()\n'
           "sys.stdout.buffer.write(b'SEAM-OK ' + str(len(data)).encode())\n")
SEAM_EXIT = ('import sys\n'
             'sys.stdin.buffer.read()\n'
             "sys.stderr.write('seam-boom')\n"
             'sys.exit(3)\n')
SEAM_SLEEP = ('import sys, time\n'
              'sys.stdin.buffer.read()\n'
              'time.sleep(120)\n')

GATE_OK = ('import sys\n'
           'sys.stdout.write(\'{"status":"ok","harness":"pilot",'
           '"namespace":"%s","conflicts":0,"missing_objects":0}\')\n' % GATE_NAMESPACE)
GATE_FAIL = 'import sys\nsys.exit(3)\n'


def sha(data):
    return hashlib.sha256(data).hexdigest()


def proposal(pattern_id):
    return {"kind": "claim_proposal", "pattern_id": pattern_id,
            "detector_id": "pilot-detector", "detector_version": "det-v1",
            "assertion": f"invented pilot assertion for {pattern_id}",
            "disproof": "invented pilot disproof for {pattern_id}".format(
                pattern_id=pattern_id),
            "strata": ["board"], "lane": "demand",
            "evidence": [{"row": "invented evidence row"}],
            "created_at": "2026-11-19T00:00:00Z", "status": "proposed"}


def _verified_checks_status(receipt):
    """'pass' only for a checks receipt that the dispatch journal verifies.

    The receipt names the journal and the outcome digest. The outcome row is
    re-read and re-hashed, and pass requires a clean, reviewable, exit-0 run.
    Anything else (a bare string, a wrong digest, a dirty outcome) refuses."""
    if not isinstance(receipt, dict):
        raise pilot.Hold('checks_receipt_unverified')
    try:
        rows = Journal(receipt['journal']).read()
    except Exception:
        raise pilot.Hold('checks_receipt_unverified') from None
    outcomes = [row for row in rows if row.get('event') == 'outcome']
    if not outcomes:
        raise pilot.Hold('checks_receipt_unverified')
    row = outcomes[-1]
    if (jobs.digest(row) != receipt.get('journal_digest')
            or receipt.get('receipt_ref') != 'dispatch:' + receipt['journal_digest']):
        raise pilot.Hold('checks_receipt_unverified')
    out = row['outcome']
    clean = (out.get('result_status') == 'ok' and out.get('exit') == 0
             and not out.get('reasons') and out.get('review_ready') is True)
    return 'pass' if clean else 'fail'


def accept_outcome(review, *, fixture, fixture_key_path, editor_identity,
                   editor_invocation_ref, criteria, subject_digest,
                   checks_receipt):
    """FIXTURE-ONLY editor acceptance. Test code, never production.

    Signs with a test control key and records the terminal resolution in
    the SessionReview chain. Every refusal runs before any key or chain
    read: fixture is not True; the key is the real control key; the review
    base is the default review base. checks_evidence comes only from a
    checks receipt the journal verifies."""
    if fixture is not True:
        raise pilot.Hold('live_editor_signing_not_implemented',
                         reason='real editor signing over real native evidence is '
                                'a production prerequisite, not implemented in the pilot')
    if Path(fixture_key_path).expanduser().resolve() == \
            sreview.CONTROL_KEY.expanduser().resolve():
        raise pilot.Hold('control_key_refused')
    if review.path.parent.resolve() == sreview.DEFAULT_REVIEWS.expanduser().resolve():
        raise pilot.Hold('default_review_base_refused')
    status = _verified_checks_status(checks_receipt)
    opened = review.rows[0]
    snapshot = review.snapshots()[-1]
    if snapshot['subject_digest'] != subject_digest:
        raise pilot.Hold('subject_mismatch')
    checks_evidence = [dict(status=status, snapshot_digest=subject_digest,
                            receipt_ref=checks_receipt['receipt_ref'])]
    payload = sreview.verdict_payload('accept', [], [], list(criteria),
                                      checks_evidence)
    editor = dict(identity=editor_identity, invocation_ref=editor_invocation_ref)
    head = review.rows[-1]['record_hash']
    editor['invocation_receipt'] = sreview.editor_receipt(
        review.review_id, opened, snapshot, editor, payload,
        key=Path(fixture_key_path).read_bytes().strip(), review_head=head)
    ingested = review.ingest_verdict(snapshot_digest=subject_digest,
                                     editor=editor, findings=[], overall='accept',
                                     approval_scope=list(criteria),
                                     checks_evidence=checks_evidence)
    if ingested.get('ok') is not True:
        raise pilot.Hold('verdict_refused', faults=ingested.get('faults'))
    result = review.resolve()
    return dict(resolve=result, chain_head=review.rows[-1]['record_hash'],
                verdict_receipt=editor['invocation_receipt'],
                verdict_rows=len(review.rows))


class M1JoinedPilot(unittest.TestCase):
    def setUp(self):
        root = ARTIFACT_DIR / 'test-scratch'
        root.mkdir(parents=True, exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(dir=root)
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        # fixture digests: the accepted attempt's terminal half is stubbed, visibly;
        # every reviewed-batch read passes the pinned (fixture) authority
        self.enterContext(dispatch_tests.fixture_terminal_attempt())
        self.authority = dispatch_tests.fixture_read_authority()
        self.home = self.base / 'home'
        self.home.mkdir(mode=0o700)
        if hasattr(sreview, 'TIP_INTAKE_ROOT'):
            tips = mock.patch.object(sreview, 'TIP_INTAKE_ROOT', self.base / 'review-tips')
            tips.start()
            self.addCleanup(tips.stop)
        self.receipt_dir = Path(os.environ.get('M1_PILOT_RECEIPT_DIR',
                                               self.base / 'receipts'))
        self.selection = self.activate_policy()
        self.policy_refs = dict(state_dir=str(self.policy_state),
                                live_yaml=str(self.live_yaml),
                                host_ref='example-host')
        self.receipts = {}

    # ------------------------------------------------------- fixtures
    def activate_policy(self):
        self.policy_state = self.base / 'policy-state'
        self.live_yaml = self.base / 'unused.yaml'
        cfg = policy_fixture()
        receipt = sc.accept(cfg, proposed_by='owner',
                            state_dir=self.policy_state,
                            change_id=cfg['identity']['change_id'])
        assert receipt['decision'] == 'accepted', receipt
        return rp.observe_default_editor(self.policy_state, self.live_yaml,
                                         'example-host')

    def composer_reviewed_batch(self):
        """The actual composer_review._dispatch code with a fake transport;
        returns (state dir, frozen reviewed batch)."""
        from .test_composer_review import Sandbox
        sandbox = Sandbox()
        self.addCleanup(sandbox.cleanup)
        state = sandbox.state
        sandbox.outbox_write([proposal('pattern-%d' % i) for i in range(2)])
        run = sandbox.run_review(COMPOSER_REVIEW_BIN=sandbox.install_fake(),
                                 COMPOSER_FAKE_MODE='valid',
                                 COMPOSER_REVIEW_MODEL='', COMPOSER_REVIEW_EFFORT='')
        self.assertEqual(run.returncode, 0, (run.stdout + run.stderr)[-750:])
        emitted = json.loads(run.stdout.strip().splitlines()[-1])
        self.assertEqual(emitted['review'], 'advisory-ok')
        # The legacy fake transport produces a fixed-path verdict. Model the
        # managed marker and immutable attempt for this adapter's fixtures.
        marker_path = state / 'dispatch.json'
        marker = json.loads(marker_path.read_text())
        bdir = state / 'reviews' / ('batch-' + marker['batch'])
        verdict = (bdir / 'verdict.json').read_bytes()
        attempt = bdir / 'private-evidence' / 'attempts' / 'fixture-attempt'
        attempt.mkdir(parents=True)
        (attempt / 'verdict.json').write_bytes(verdict)
        marker.update(review_dir=str(bdir), attempt_id='fixture-attempt',
                      artifacts={'verdict_json_sha256': sha(verdict)})
        marker_path.write_text(json.dumps(marker))
        dispatch_tests.fixture_accept_marker(state)
        batch = pilot.load_reviewed_batch(state, self.authority)
        self.assertEqual(batch['batch'], emitted['batch'])
        self.assertEqual(len(batch['proposal_ids']), 2)
        return state, batch

    def batch_dir(self, state, batch):
        return Path(state) / 'reviews' / ('batch-' + batch['batch'])

    def sealed_subject(self, name, state, batch):
        """The reviewed batch artifacts sealed as a deterministic git subject."""
        bdir = self.batch_dir(state, batch)
        marker = json.loads((Path(state) / 'dispatch.json').read_text())
        files = {n: (bdir / n).read_bytes() for n in ('outbox-snapshot.jsonl', 'brief.md')}
        files['verdict.json'] = cr.read_managed_artifact('verdict.json', marker=marker, state_root=state,
                                                           receipt_authority=self.authority).encode()
        repo, request = pilot.seal_subject_repo(self.base / ('repo-' + name), files)
        snapshots_root = self.base / ('snapshots-' + name)
        snapshots_root.mkdir(mode=0o700)
        snapshots = capture.Store(snapshots_root, qualified_local=True)
        artifact = snapshots.stage(repo, request).artifact_id
        return repo, request, snapshots, artifact

    def admit_kwargs(self, batch, artifact, request, repo):
        ids = pilot.batch_ids(batch)
        return dict(batch=batch, artifact_id=artifact,
                    source_scope=request['paths'], selection=self.selection,
                    criteria=CRITERIA, task_id='composer-pilot-' + batch['batch'],
                    prompt_bytes=(Path(repo) / 'brief.md').read_bytes(),
                    dispatch_uuid=ids['dispatch'], worker_native_uuid=ids['worker'],
                    claim_operation_id=ids['claim'])

    def joined_job(self, name, state, batch):
        repo, request, snapshots, artifact = self.sealed_subject(name, state, batch)
        store = jobs.Store(self.base / ('job-' + name))
        admit = self.admit_kwargs(batch, artifact, request, repo)
        joined = pilot.admit_job(store, **admit)
        bridge_root = self.base / ('bridge-' + name)
        bridge_root.mkdir(mode=0o700)
        bridge = review_stage.Bridge(bridge_root, snapshots,
                                     worker_workspace=repo, qualified_local=True)
        return dict(joined=joined, store=store, bridge=bridge,
                    bridge_root=bridge_root, request=request, repo=repo,
                    batch=batch, admit=admit,
                    prompt=admit['prompt_bytes'])

    def stage(self, unit, operation):
        token = unit['joined']['claim'].state['attempt']['token']
        return pilot.stage_job(
            unit['bridge'], unit['store'],
            expected_revision=unit['joined']['claim'].state['revision'],
            token=token, generation=0, operation_id=operation,
            repo=unit['repo'], request=unit['request'], selection=self.selection,
            tier='full',
            completion_claim='pilot: reviewed batch staged for joined dispatch')

    def make_gate(self, name, gate_text):
        gate_path = self.base / ('gate-' + name)
        gate_path.write_text(gate_text, encoding='utf-8')
        gate_path.chmod(0o600)
        return entry.Gate('pilot', GATE_NAMESPACE, str(gate_path),
                          sha(gate_path.read_bytes()))

    def make_dispatcher(self, name, gate_text):
        gate = self.make_gate(name, gate_text)
        invocation_root = self.base / ('invocation-' + name)
        invocation_root.mkdir(mode=0o700)
        workspace = self.base / ('worker-cwd-' + name)
        workspace.mkdir(mode=0o700)
        evidence = self.base / ('evidence-' + name)
        evidence.mkdir(mode=0o700)
        broker = invocation.Broker(invocation_root, worker_workspace=workspace,
                                   qualified_local=True)
        return Dispatcher(evidence, broker=broker, policy_refs=self.policy_refs,
                          gate=gate), invocation_root, workspace, evidence

    def dispatch(self, unit, name, gate_text=GATE_OK, command=None):
        dispatcher, invocation_root, workspace, evidence = self.make_dispatcher(
            name, gate_text)
        # A decoy brief in the transport cwd: the child must NOT read it.
        (workspace / 'brief.md').write_bytes(b'decoy: not the brief\n')
        stdin_dir = self.base / ('stdin-' + name)
        stdin_dir.mkdir(mode=0o700)
        stdin_path, stdin_sha = pilot.write_brief_stdin(
            stdin_dir, unit['prompt'], forbidden=(workspace,))
        token = unit['joined']['claim'].state['attempt']['token']
        carry = workspace / 'carried-brief.txt'
        if command is None:
            command = [sys.executable, '-I', '-c', CHILD, str(carry), READBACK]
        return dispatcher, dict(
            operation_id=str(uuid.uuid4()), expected_revision=2, token=token,
            generation=0, command=command,
            environment=pilot.transport_command_environment(str(self.home)),
            cwd=workspace, stdin_path=stdin_path, requested=dict(REQUESTED)), \
            invocation_root, workspace, evidence, carry, stdin_sha

    def review(self, unit):
        rid = unit['store'].get().state['review_id']
        return sreview.SessionReview(
            rid, unit['bridge_root'] / 'reviews',
            provenance_verifier=sreview.hmac_provenance_verifier(
                key_path=self.fixture_key))

    def checks_receipt(self, journal_path, outcome):
        return dict(journal=str(journal_path), journal_digest=outcome.journal_digest,
                    receipt_ref='dispatch:' + outcome.journal_digest)

    def retain(self, name, payload):
        self.receipts[name] = payload

    def new_fixture_key(self, name):
        key = self.base / ('fixture-key-' + name)
        key.write_text(uuid.uuid4().hex + '\n', encoding='utf-8')
        key.chmod(0o600)
        return key

    # ------------------------------------------------------------ tests
    def test_accepted_subject_bytes_are_exact(self):
        for rel, expected in ACCEPTED_DIGESTS.items():
            data = (HERE.parent.parent / rel).read_bytes()
            self.assertEqual(sha(data), expected, rel)

    def test_joined_composer_run_through(self):
        state, batch = self.composer_reviewed_batch()
        self.retain('batch', {k: v for k, v in batch.items()
                              if k not in ('snapshot_bytes', 'verdict', 'state')})
        unit = self.joined_job('accept', state, batch)
        joined = unit['joined']
        self.fixture_key = self.new_fixture_key('accept')

        # -- admit/claim + lost-ack replay of BOTH admission and claim
        state0 = joined['store'].get().state
        self.assertEqual((state0['state'], state0['revision']), ('claimed', 1))
        again = pilot.admit_job(unit['store'], **unit['admit'])
        self.assertTrue(again['admission_reconciled'])
        self.assertTrue(again['claim'].reconciled)
        self.assertEqual(unit['store'].get().state, state0)
        # A contradictory admission still refuses: replay is not permissive.
        contradictory = dict(unit['admit'], prompt_bytes=b'different brief')
        with self.assertRaises(jobs.Hold) as held:
            pilot.admit_job(unit['store'], **contradictory)
        self.assertEqual(held.exception.args[0], 'contradictory_admission')
        self.retain('claim_lost_ack', dict(
            admission_reconciled=again['admission_reconciled'],
            claim_reconciled=again['claim'].reconciled,
            revision=again['claim'].state['revision']))

        # -- staging opens the SessionReview chain; exact retry reconciles
        stage_op = pilot.operation_id(batch['batch'], 'stage')
        staging = self.stage(unit, stage_op)
        self.assertFalse(staging.reconciled)
        self.assertEqual(staging.job_state['state'], 'staged')
        review = self.review(unit)
        rows = review.rows
        self.assertEqual([r['kind'] for r in rows],
                         ['review_opened', 'snapshot_staged'])
        staging2 = self.stage(unit, stage_op)
        self.assertTrue(staging2.reconciled)
        self.assertEqual(review.rows, rows)
        subject_digest = staging.mapping['local_job']['subject_digest']
        self.retain('staging', dict(job_id=staging.job_state['job_id'],
                                    review_id=staging.job_state['review_id'],
                                    subject_digest=subject_digest,
                                    artifact_id=staging.mapping['artifact_id'],
                                    retry_reconciled=staging2.reconciled))

        # -- the accepted Dispatcher: exactly-once launch, real child exit
        dispatcher, args, invocation_root, workspace, evidence, carry, stdin_sha = \
            self.dispatch(unit, 'accept')
        outcome = pilot.dispatch_worker(dispatcher, unit['store'], **args)
        self.assertEqual(outcome.result_status, 'ok')
        self.assertEqual(outcome.exit, 0)
        self.assertTrue(outcome.review_ready)
        self.assertEqual(outcome.attested, REQUESTED)
        self.assertEqual(outcome.task_acceptance, 'PENDING')
        self.assertEqual(outcome.reasons, ())
        # The child read the broker's stdin artifact: the brief, not the
        # decoy brief.md in its cwd and not the outbox snapshot.
        self.assertEqual(carry.read_bytes(), unit['prompt'])
        self.assertNotEqual(carry.read_bytes(), (workspace / 'brief.md').read_bytes())
        # The broker bound that artifact's sha256 into its durable plan.
        plan = json.loads((invocation_root / 'intent.json').read_bytes())
        self.assertEqual(plan['stdin_digest'], stdin_sha)
        self.assertEqual(stdin_sha, sha(unit['prompt']))
        journal = Journal(evidence / 'ops' / args['operation_id'] / 'journal.jsonl')
        events = [row['event'] for row in journal.read()]
        self.assertEqual(events, ['opened', 'gate', 'gate', 'child_started',
                                  'child_exited', 'outcome'])
        gate_runs = [row['run'] for row in journal.read() if row['event'] == 'gate']
        self.assertEqual(len(gate_runs), 2)  # before intent + before authorize

        # -- lost-ack replay: the finished operation replays byte-stable
        outcome2 = pilot.dispatch_worker(dispatcher, unit['store'], **args)
        self.assertEqual(outcome2.journal_digest, outcome.journal_digest)
        self.assertEqual(asdict(outcome2), asdict(outcome))
        events2 = [row['event'] for row in journal.read()]
        self.assertEqual(events2, events + ['replay'])
        self.retain('dispatch', dict(
            operation_id=outcome.operation_id, exit=outcome.exit,
            result_status=outcome.result_status, attested=outcome.attested,
            review_ready=outcome.review_ready,
            task_acceptance=outcome.task_acceptance,
            journal_digest=outcome.journal_digest,
            replay_digest=outcome2.journal_digest,
            evidence_directory=outcome.evidence_directory))

        # -- native-worker-exit handoff record
        handoff = pilot.handoff_record(outcome, staging, staging.job_state)
        self.assertEqual(handoff['subject_digest'], subject_digest)
        self.assertEqual(handoff['review_id'], staging.job_state['review_id'])
        self.assertTrue(handoff['review_ready'])
        self.retain('handoff', handoff)

        checks = self.checks_receipt(journal.path, outcome)
        # -- fixture acceptance refuses without fixture=True, on a FRESH review,
        #    and leaves the chain byte-identical
        before_rows = self.review(unit).rows
        with self.assertRaises(pilot.Hold) as held:
            accept_outcome(self.review(unit), fixture=False,
                           fixture_key_path=self.fixture_key,
                           editor_identity=self.selection.editor_identity,
                           editor_invocation_ref=str(uuid.uuid4()),
                           criteria=CRITERIA, subject_digest=subject_digest,
                           checks_receipt=checks)
        self.assertEqual(held.exception.args[0], 'live_editor_signing_not_implemented')
        self.assertEqual(self.review(unit).rows, before_rows)
        self.assertEqual(self.review(unit).rows[-1]['kind'], 'snapshot_staged')

        # -- fixture acceptance (test-only) and kernel eligibility
        acceptance = accept_outcome(
            self.review(unit), fixture=True, fixture_key_path=self.fixture_key,
            editor_identity=self.selection.editor_identity,
            editor_invocation_ref=str(uuid.uuid4()), criteria=CRITERIA,
            subject_digest=subject_digest, checks_receipt=checks)
        self.assertEqual(acceptance['resolve']['outcome'], 'COMPLETE')
        # Terminal resolution is durable and idempotent.
        self.assertEqual(self.review(unit).resolve(), acceptance['resolve'])
        dispatch_op = args['operation_id']

        def refused(admission=joined['admission'], subject=subject_digest, **bound):
            """completion_decision with every input valid except what is overridden."""
            kwargs = dict(handoff=handoff, dispatch_operation_id=dispatch_op,
                          journal=journal.path)
            kwargs.update(bound)
            return pilot.completion_decision(unit['store'], admission, subject,
                                             self.review(unit), **kwargs)

        decision = refused()
        self.assertEqual(decision.status, Status.ELIGIBLE)
        self.assertEqual(decision.preconditions.subject_digest, subject_digest)
        # Each completion guard refuses on its own, with every other input valid.
        # Subject guard: the attempt's staged subject is checked against the caller's.
        wrong = refused(subject='0' * 64)
        self.assertEqual((wrong.status, wrong.fault), (Status.HOLD, Fault.OBSERVATION))
        # Admission guard: a different admission with a valid sealed digest.
        other_admission = dataclass_replace(joined['admission'], task_id='other-task')
        wrong = refused(admission=other_admission)
        self.assertEqual((wrong.status, wrong.fault), (Status.HOLD, Fault.OBSERVATION))
        # Reaped-exit guard: each binding field refuses alone.
        for bound in (dict(handoff=None), dict(handoff=dict(handoff, exit=None)),
                      dict(handoff=dict(handoff, job_id='0' * 64)),
                      dict(handoff=dict(handoff, review_id='review-' + '0' * 64)),
                      dict(handoff=dict(handoff, subject_digest='0' * 64)),
                      dict(handoff=dict(handoff, review_ready=False)),
                      dict(handoff=dict(handoff, result_status='not_accepted')),
                      dict(handoff=dict(handoff, task_acceptance='COMPLETE')),
                      dict(handoff=dict(handoff, reasons=['unexpected-review-hold'])),
                      dict(handoff=dict(handoff, journal_digest='0' * 64)),
                      dict(dispatch_operation_id=str(uuid.uuid4())),
                      dict(dispatch_operation_id=None),
                      dict(journal=self.base / 'absent-journal.jsonl')):
            held_exit = refused(**bound)
            self.assertEqual((held_exit.status, held_exit.fault),
                             (Status.HOLD, Fault.OBSERVATION), bound.keys())
        # Preserve the real reap receipt and alter only the terminal outcome.
        records = journal.path.read_bytes().splitlines(keepends=True)
        outcome_index = events.index('outcome')
        report = journal.last('outcome')['outcome']
        for field, value in (('task_acceptance', 'COMPLETE'), ('reasons', None),
                             ('review_ready', False), ('result_status', 'not_accepted'),
                             ('exit', False)):
            with self.subTest(field=field):
                contradicted = Journal(self.base / ('contradiction-' + field + '.jsonl'))
                contradicted.path.write_bytes(b''.join(records[:outcome_index]))
                digest = contradicted.append('outcome', outcome=dict(report, **{field: value}))
                held_exit = refused(handoff=dict(handoff, journal_digest=digest),
                                    journal=contradicted.path)
                self.assertEqual((held_exit.status, held_exit.fault),
                                 (Status.HOLD, Fault.OBSERVATION))
        self.retain('acceptance', dict(
            outcome=acceptance['resolve'], chain_head=acceptance['chain_head'],
            verdict_receipt=acceptance['verdict_receipt'],
            assess=decision.status.value,
            preconditions_subject=decision.preconditions.subject_digest))

        # -- owner stop AFTER COMPLETE: the completion plane holds
        stop_state = unit['store'].get().state
        unit['store'].change('stop', operation_id=str(uuid.uuid4()),
                             expected_revision=stop_state['revision'],
                             generation=stop_state['generation'], data={})
        late = pilot.completion_decision(
            unit['store'], joined['admission'], subject_digest, self.review(unit),
            handoff=handoff, dispatch_operation_id=dispatch_op, journal=journal.path)
        self.assertEqual(late.status, Status.HOLD)
        self.assertEqual(late.fault, Fault.OBSERVATION)
        self.assertEqual(self.review(unit).resolve()['outcome'], 'COMPLETE')
        self.retain('owner_stop_after_complete', dict(
            assess=late.status.value, fault=late.fault.value))

        # The retained bundle is JSON-safe through the adapter receipt type.
        bundle = pilot.PilotReceipt(
            batch=self.receipts['batch'], job=staging.job_state,
            staging=dict(staging.mapping), dispatch=self.receipts['dispatch'],
            handoff=handoff, acceptance=self.receipts['acceptance'], holds=[])
        self.assertEqual(json.loads(bundle.to_json())['handoff'],
                         pilot.handoff_record(outcome, staging, staging.job_state))
        self.write_receipts('accept')

    def test_typed_blocked_dispatch_holds_without_native_effect(self):
        state, batch = self.composer_reviewed_batch()
        unit = self.joined_job('blocked', state, batch)
        self.fixture_key = self.new_fixture_key('blocked')
        staging = self.stage(unit, str(uuid.uuid4()))
        self.assertEqual(staging.job_state['state'], 'staged')

        dispatcher, args, invocation_root, workspace, evidence, carry, _ = \
            self.dispatch(unit, 'blocked-gate', gate_text=GATE_FAIL)
        # The Dispatcher's own typed Hold is the accepted contract; the
        # adapter deliberately does not re-wrap it.
        with self.assertRaises(DispatchHold) as held:
            pilot.dispatch_worker(dispatcher, unit['store'], **args)
        self.assertEqual(held.exception.code, 'launch_reconciliation_required')
        self.assertEqual(held.exception.detail.get('broker_code'),
                         'invocation_unresolved')
        # No broker storage was touched and no child exists: no native effect.
        self.assertEqual([p.name for p in invocation_root.iterdir()], [])
        self.assertFalse(carry.exists())
        journal = Journal(evidence / 'ops' / args['operation_id'] / 'journal.jsonl')
        held_rows = [row for row in journal.read() if row['event'] == 'held']
        self.assertTrue(any(row['code'] == 'entry_gate_held' for row in held_rows),
                        held_rows)
        events = [row['event'] for row in journal.read()]
        self.assertNotIn('child_started', events)
        self.assertNotIn('outcome', events)
        # The job stays staged at the same revision; the hold retained it.
        s = unit['store'].get().state
        self.assertEqual((s['state'], s['revision']), ('staged', 2))
        self.retain('blocked', dict(code=held.exception.code,
                                    broker_code=held.exception.detail.get('broker_code'),
                                    journal_held=[row['code'] for row in held_rows],
                                    broker_storage_empty=True,
                                    journal_events=events))
        self.write_receipts('blocked')

    def test_owner_stop_is_nonaccepted_everywhere(self):
        state, batch = self.composer_reviewed_batch()
        unit = self.joined_job('stopped', state, batch)
        self.fixture_key = self.new_fixture_key('stopped')
        staging = self.stage(unit, str(uuid.uuid4()))
        store = unit['store']

        # Owner stop through the job store: generation bumps, job suspends.
        store.change('stop', operation_id=str(uuid.uuid4()),
                     expected_revision=2, generation=0, data={})
        s = store.get().state
        self.assertEqual((s['stopped'], s['state'], s['generation'], s['revision']),
                         (True, 'suspended', 1, 3))
        # A stopped job refuses new claims: nonacceptance at the store.
        with self.assertRaises(jobs.Hold) as held:
            store.change('claim', operation_id=str(uuid.uuid4()),
                         expected_revision=3, generation=1,
                         attempt_id=jobs.LocalAttemptMinter().mint_attempt(),
                         data=dict(lease_seconds=60))
        self.assertEqual(held.exception.args[0], 'owner_stopped')

        # Dispatch refuses: the broker sees the stopped job before any intent.
        dispatcher, args, invocation_root, workspace, evidence, carry, _ = \
            self.dispatch(unit, 'stopped')
        with self.assertRaises(DispatchHold) as held:
            pilot.dispatch_worker(dispatcher, store, **args)
        self.assertEqual(held.exception.code, 'launch_reconciliation_required')
        self.assertEqual(held.exception.detail.get('broker_code'),
                         'claim_or_stop_mismatch')
        self.assertEqual([p.name for p in invocation_root.iterdir()], [])

        # The completion kernel refuses eligibility at the observation plane
        # (store stopped), before any review is consulted.
        subject_digest = staging.mapping['local_job']['subject_digest']
        # A genuine journaled exit for this attempt is supplied, so the owner
        # stop is the only guard that refuses.
        stop_journal, stop_handoff = self.synthetic_reaped_exit(
            'stopped', args['operation_id'])
        decision = pilot.completion_decision(
            store, unit['joined']['admission'], subject_digest, self.review(unit),
            handoff=stop_handoff, dispatch_operation_id=args['operation_id'],
            journal=stop_journal)
        self.assertEqual(decision.status, Status.HOLD)
        self.assertEqual(decision.fault, Fault.OBSERVATION)

        # The staged review chain records OWNER_STOPPED as well.
        review = self.review(unit)
        review.stop_owner('stop requested for the pilot dispatch')
        result = review.resolve()
        self.assertEqual(result['outcome'], 'OWNER_STOPPED')
        self.retain('owner_stop', dict(
            store_stop=dict(stopped=s['stopped'], generation=s['generation']),
            claim_hold='owner_stopped',
            dispatch_hold=held.exception.detail.get('broker_code'),
            resolve=result, assess='HOLD'))
        self.write_receipts('owner_stop')

    def test_transport_environment_reaches_the_child(self):
        state, batch = self.composer_reviewed_batch()
        unit = self.joined_job('env', state, batch)
        self.fixture_key = self.new_fixture_key('env')
        self.stage(unit, str(uuid.uuid4()))
        command = [sys.executable, '-I', '-c', ENV_CHILD, str(self.home), READBACK]
        dispatcher, args, *_ = self.dispatch(unit, 'env', command=command)
        outcome = pilot.dispatch_worker(dispatcher, unit['store'], **args)
        self.assertEqual(outcome.exit, 0, 'child saw no HOME or no UTF-8 locale')
        self.assertTrue(outcome.review_ready)

    def test_transport_environment_is_frozen_and_secret_free(self):
        env = pilot.transport_command_environment(str(self.home))
        self.assertEqual(set(env), {'PATH', 'HOME', 'LANG', 'LC_ALL'})
        self.assertEqual(env['HOME'], str(self.home))
        self.assertEqual((env['LANG'], env['LC_ALL']), ('C.UTF-8', 'C.UTF-8'))
        for bad in ('relative/home', '', '/x\0y'):
            with self.assertRaises(pilot.Hold):
                pilot.transport_command_environment(bad)

    def test_brief_stdin_artifact_is_immutable_and_outside_the_cwd(self):
        cwd = self.base / 'cwd-check'
        cwd.mkdir(mode=0o700)
        inside = cwd / 'stdin'
        inside.mkdir(mode=0o700)
        with self.assertRaises(pilot.Hold) as held:
            pilot.write_brief_stdin(inside, b'brief', forbidden=(cwd,))
        self.assertEqual(held.exception.code, 'stdin_inside_forbidden_tree')
        outside = self.base / 'stdin-check'
        outside.mkdir(mode=0o700)
        path, digest = pilot.write_brief_stdin(outside, b'brief', forbidden=(cwd,))
        self.assertEqual(digest, sha(b'brief'))
        self.assertEqual(path.stat().st_mode & 0o777, 0o400)
        # Same bytes reuse the artifact; a tampered artifact under its name holds.
        self.assertEqual(pilot.write_brief_stdin(outside, b'brief')[0], path)
        path.chmod(0o600)
        with self.assertRaises(pilot.Hold) as held:
            pilot.write_brief_stdin(outside, b'brief')
        self.assertEqual(held.exception.code, 'stdin_artifact_conflict')

    def test_claude_and_codex_stdin_commands(self):
        claude = pilot.claude_stdin_command('/opt/bin/claude', model='m', effort='high')
        self.assertEqual(claude[0], '/opt/bin/claude')
        self.assertIn('-p', claude)
        self.assertNotIn('brief', ' '.join(claude))  # no prompt argument
        codex = pilot.codex_stdin_command('/opt/bin/codex', model='m', effort='medium')
        self.assertEqual(codex[-1], '-')  # `codex exec` reads stdin for `-`
        self.assertIn('exec', codex)
        for build in (pilot.claude_stdin_command, pilot.codex_stdin_command):
            with self.assertRaises(pilot.Hold):
                build('relative-bin', model='m', effort='medium')
            with self.assertRaises(pilot.Hold):
                build('/opt/bin/x', model='m', effort='nonsense')

    def test_seam_maps_exit_timeout_and_success(self):
        state, batch = self.composer_reviewed_batch()
        bdir = self.batch_dir(state, batch)
        brief = (bdir / 'brief.md').read_bytes()
        self._sealed = {}

        def seam(name, code, wait_timeout=None, attempt=1, cwd=None, roots=None):
            cwd = cwd or self._seam_cwd(name)
            if name not in self._sealed:  # a retry re-enters the SAME subject
                self._sealed[name] = pilot.seal_subject_repo(
                    self.base / ('seam-repo-' + name),
                    {**{n: (bdir / n).read_bytes()
                        for n in ('outbox-snapshot.jsonl', 'brief.md')},
                     'verdict.json': cr.read_managed_artifact(
                         'verdict.json', marker=json.loads((state / 'dispatch.json').read_text()),
                         state_root=state, receipt_authority=self.authority).encode()})
            repo, request = self._sealed[name]
            roots = roots or pilot.batch_roots(self.base / ('seam-' + name), batch['batch'])
            return pilot.run_reviewed_transport(receipt_authority=self.authority,
                batch=batch, batch_id=batch['batch'],
                command=[sys.executable, '-I', '-c', code], brief_bytes=brief,
                cwd=cwd, repo=repo, request=request, roots=roots,
                gate=self.make_gate('seam-' + name, GATE_OK),
                policy_refs=self.policy_refs, selection=self.selection,
                criteria=CRITERIA, task_id='composer-pilot-' + batch['batch'],
                requested=dict(REQUESTED),
                environment=pilot.transport_command_environment(str(self.home)),
                attempt=attempt, wait_timeout=wait_timeout,
                owner_stop_generation=0), roots, cwd

        ok, roots_ok, cwd_ok = seam('ok', SEAM_OK)
        self.assertEqual(ok.hold_code, None, ok.detail)
        self.assertEqual(ok.returncode, 0)
        self.assertFalse(ok.timed_out)
        self.assertEqual(ok.stdout_bytes, b'SEAM-OK ' + str(len(brief)).encode())
        self.assertIn('stdin_sha256=' + sha(brief), ok.detail)

        # A retry with the same attempt reuses the admitted job; it must hold
        # (claim/stage mismatch) and must not launch a second child.
        before = sorted(p.name for p in roots_ok['invocation'].iterdir())
        again, _, _ = seam('ok', SEAM_OK, roots=roots_ok, cwd=cwd_ok)
        self.assertEqual(again.hold_code, 'claim_mismatch')
        self.assertEqual(sorted(p.name for p in roots_ok['invocation'].iterdir()), before)
        # A cooldown retry that mints a NEW attempt cannot relaunch either: the
        # attempt number is reserved (see run_reviewed_transport), so the retry
        # holds at stage before dispatch. A reconciliation verb is required.
        fresh, _, _ = seam('ok', SEAM_OK, roots=roots_ok, cwd=cwd_ok, attempt=2)
        self.assertEqual(fresh.hold_code, 'claim_mismatch')

        bad, _, _ = seam('exit', SEAM_EXIT)
        self.assertEqual(bad.hold_code, None)
        self.assertEqual(bad.returncode, 3)
        self.assertIn('seam-boom', bad.stderr_tail)

        slow, _, _ = seam('slow', SEAM_SLEEP, wait_timeout=1.0)
        self.assertIsNone(slow.hold_code, slow.detail)
        self.assertTrue(slow.timed_out)

        # Default bound is composer's TIMEOUT_S, capped at the broker limit.
        self.assertEqual(pilot._default_wait_timeout(),
                         min(float(cr.TIMEOUT_S), 3600.0))

    def _seam_cwd(self, name):
        cwd = self.base / ('seam-cwd-' + name)
        cwd.mkdir(mode=0o700, exist_ok=True)
        (cwd / 'brief.md').write_bytes(b'decoy transport cwd brief\n')
        return cwd

    def test_seam_refuses_roots_inside_the_transport_cwd(self):
        cwd = self.base / 'nest'
        cwd.mkdir(mode=0o700)
        roots = pilot.batch_roots(cwd / 'roots', 'a' * 16)
        result = pilot.run_reviewed_transport(receipt_authority=self.authority,
            batch=None, batch_id='a' * 16, command=['/bin/true'], brief_bytes=b'x',
            cwd=cwd, repo=cwd, request={}, roots=roots,
            gate=self.make_gate('nest', GATE_OK), policy_refs=self.policy_refs,
            selection=self.selection, criteria=CRITERIA, task_id='t',
            requested=dict(REQUESTED), environment={}, attempt=1)
        self.assertEqual(result.hold_code, 'root_inside_transport_cwd')
        self.assertIsNone(result.returncode)

    def test_no_production_module_can_sign_an_acceptance(self):
        self.assertFalse(hasattr(pilot, 'accept_outcome'))
        source = inspect.getsource(pilot)
        for forbidden in ('editor_receipt', 'ingest_verdict', 'verdict_payload',
                          'session_review', 'sreview'):
            self.assertNotIn(forbidden, source, forbidden)

    def test_fixture_signing_refuses_the_real_control_key_and_default_base(self):
        # Refusals run before any key or chain read, so nothing real is touched.
        real = sreview.SessionReview('rid-control', base=sreview.DEFAULT_REVIEWS)
        with self.assertRaises(pilot.Hold) as held:
            accept_outcome(real, fixture=True,
                           fixture_key_path=sreview.CONTROL_KEY,
                           editor_identity='e', editor_invocation_ref=str(uuid.uuid4()),
                           criteria=CRITERIA, subject_digest='0' * 64,
                           checks_receipt=None)
        self.assertEqual(held.exception.args[0], 'control_key_refused')
        fixture = self.new_fixture_key('guard')
        with self.assertRaises(pilot.Hold) as held:
            accept_outcome(real, fixture=True, fixture_key_path=fixture,
                           editor_identity='e', editor_invocation_ref=str(uuid.uuid4()),
                           criteria=CRITERIA, subject_digest='0' * 64,
                           checks_receipt=None)
        self.assertEqual(held.exception.args[0], 'default_review_base_refused')

    def test_checks_evidence_comes_only_from_a_verified_receipt(self):
        review = sreview.SessionReview('rid-checks', base=self.base / 'reviews')
        for bogus in ('anything-at-all', None, {'journal': str(self.base / 'missing'),
                                                'journal_digest': '0' * 64,
                                                'receipt_ref': 'dispatch:' + '0' * 64}):
            with self.assertRaises(pilot.Hold) as held:
                accept_outcome(review, fixture=True, fixture_key_path=self.base / 'k',
                               editor_identity='e', editor_invocation_ref=str(uuid.uuid4()),
                               criteria=CRITERIA, subject_digest='0' * 64,
                               checks_receipt=bogus)
            self.assertEqual(held.exception.args[0], 'checks_receipt_unverified')
        # A real journal whose digest does not match the receipt is refused too.
        journal = self.base / 'journal-check.jsonl'
        digest = Journal(journal).append('outcome', outcome=dict(
            result_status='ok', exit=0, reasons=[], review_ready=True))
        with self.assertRaises(pilot.Hold) as held:
            accept_outcome(review, fixture=True, fixture_key_path=self.base / 'k',
                           editor_identity='e', editor_invocation_ref=str(uuid.uuid4()),
                           criteria=CRITERIA, subject_digest='0' * 64,
                           checks_receipt=dict(journal=str(journal),
                                               journal_digest='1' * 64,
                                               receipt_ref='dispatch:' + '1' * 64))
        self.assertEqual(held.exception.args[0], 'checks_receipt_unverified')
        self.assertEqual(_verified_checks_status(dict(
            journal=str(journal), journal_digest=digest,
            receipt_ref='dispatch:' + digest)), 'pass')

    def test_tampered_batch_digests_hold_batch_identity(self):
        """One tamper per recorded digest: each must hold batch_identity_mismatch."""
        state, batch = self.composer_reviewed_batch()
        cases = {
            # snapshot bytes change proposal identity, so the batch id moves
            'snapshot-bytes': lambda s: self._rewrite_snapshot(s, batch),
            'verdict-batch-id': lambda s: self._edit_verdict(s, batch, 'batch', '0' * 16),
            'verdict-snapshot-digest': lambda s: self._edit_verdict(
                s, batch, 'snapshot_sha256', '0' * 64),
            'verdict-outbox-digest': lambda s: self._edit_verdict(
                s, batch, 'outbox_sha256', '0' * 64),
        }
        for name, tamper in cases.items():
            copy = self.base / ('tampered-' + name)
            shutil.copytree(state, copy)
            marker_path = copy / 'dispatch.json'
            marker = json.loads(marker_path.read_text())
            marker['review_dir'] = marker['acceptance']['batch_dir'] = str(self.batch_dir(copy, batch))
            marker_path.write_text(json.dumps(marker))
            tamper(copy)
            with self.subTest(digest=name):
                with self.assertRaises(pilot.Hold) as held:
                    pilot.load_reviewed_batch(copy, self.authority)
                self.assertEqual(held.exception.code, 'batch_identity_mismatch')
        # NOT a tamper (cycle 24 item 17): the miners' outbox may grow after
        # acceptance; the loader binds to the accepted basis, never the live file
        copy = self.base / 'late-legacy-append'
        shutil.copytree(state, copy)
        marker_path = copy / 'dispatch.json'
        marker = json.loads(marker_path.read_text())
        marker['review_dir'] = marker['acceptance']['batch_dir'] = str(self.batch_dir(copy, batch))
        marker_path.write_text(json.dumps(marker))
        (copy / 'outbox.jsonl').write_bytes((copy / 'outbox.jsonl').read_bytes() + b'\n')
        loaded = pilot.load_reviewed_batch(copy, self.authority)
        self.assertEqual(loaded['outbox_sha256'], marker['acceptance']['outbox_sha256'])

    def test_copied_state_cannot_read_original_artifact(self):
        state, batch = self.composer_reviewed_batch()
        copy = self.base / 'copied-state'
        shutil.copytree(state, copy)
        marker_path = copy / 'dispatch.json'
        marker = json.loads(marker_path.read_text())
        original = self.batch_dir(state, batch) / 'private-evidence' / 'attempts' / marker['attempt_id'] / 'verdict.json'
        local = self.batch_dir(copy, batch) / 'private-evidence' / 'attempts' / marker['attempt_id'] / 'verdict.json'
        self.assertTrue(original.is_file())
        with self.assertRaises(pilot.Hold):
            pilot.load_reviewed_batch(copy, self.authority)  # absolute path points at the original
        marker['review_dir'] = marker['acceptance']['batch_dir'] = str(self.batch_dir(copy, batch).relative_to(copy))
        marker_path.write_text(json.dumps(marker))
        self.assertEqual(pilot.load_reviewed_batch(copy, self.authority)['batch'], batch['batch'])
        local_snapshot = self.batch_dir(copy, batch) / cr.SNAPSHOT_NAME
        local_snapshot.unlink()
        local_snapshot.symlink_to(self.batch_dir(state, batch) / cr.SNAPSHOT_NAME)
        with self.assertRaises(pilot.Hold):
            pilot.load_reviewed_batch(copy, self.authority)
        local_snapshot.unlink()
        shutil.copyfile(self.batch_dir(state, batch) / cr.SNAPSHOT_NAME, local_snapshot)
        local.unlink()
        local.symlink_to(original)
        with self.assertRaises(pilot.Hold):
            pilot.load_reviewed_batch(copy, self.authority)
        local.unlink()
        with self.assertRaises(pilot.Hold):
            pilot.load_reviewed_batch(copy, self.authority)
        self.assertTrue(original.is_file())
        with self.assertRaises((OSError, ValueError)):
            cr.read_managed_artifact('verdict.json', marker=marker, state_root=copy,
                                     receipt_authority=self.authority)
        marker['review_dir'] = marker['acceptance']['batch_dir'] = '../' + state.name
        marker_path.write_text(json.dumps(marker))
        with self.assertRaises(ValueError):
            cr.read_managed_artifact('verdict.json', marker=marker, state_root=copy,
                                     receipt_authority=self.authority)
        (copy / 'escape').symlink_to(self.batch_dir(state, batch), target_is_directory=True)
        marker['review_dir'] = marker['acceptance']['batch_dir'] = 'escape'
        marker_path.write_text(json.dumps(marker))
        with self.assertRaises(ValueError):
            cr.read_managed_artifact('verdict.json', marker=marker, state_root=copy,
                                     receipt_authority=self.authority)

    def test_subject_seal_ignores_the_callers_git_state(self):
        """N1: the seal is isolated from GIT_* exports, a global hooksPath and
        a global signing requirement, and it is deterministic. Each caller
        pollution is its own case, so a failure names the leak it found."""
        files = {'a.txt': b'pilot bytes\n'}
        _, clean = pilot.seal_subject_repo(self.base / 'seal-clean-a', files)
        _, again = pilot.seal_subject_repo(self.base / 'seal-clean-b', files)
        self.assertEqual(clean['commit'], again['commit'])  # deterministic

        # A decoy repository the caller's environment points at.
        decoy = self.base / 'decoy'
        decoy.mkdir(mode=0o700)
        git = ['git', '-C', str(decoy), '-c', 'user.name=x',
               '-c', 'user.email=x@example.invalid', '-c', 'commit.gpgsign=false']
        subprocess.run(git + ['init', '-q'], check=True, capture_output=True)
        (decoy / 'keep').write_text('keep\n', encoding='utf-8')
        subprocess.run(git + ['add', 'keep'], check=True, capture_output=True)
        subprocess.run(git + ['commit', '-q', '-m', 'decoy base'], check=True,
                       capture_output=True)
        head = ['rev-parse', 'HEAD']

        def decoy_head():
            return subprocess.run(git + head, check=True, capture_output=True,
                                  encoding='utf-8').stdout.strip()

        decoy_before = decoy_head()

        def seal_under(name, env):
            """Seal with the caller's environment exported. A raised git failure
            is reported as the leak it is, not as a harness error."""
            with mock.patch.dict(os.environ, env):
                try:
                    return pilot.seal_subject_repo(self.base / name, files)
                except subprocess.CalledProcessError as error:
                    self.fail('caller git environment broke the seal: %s; stderr %r'
                              % (' '.join(error.cmd[3:6]), (error.stderr or b'')[-200:]))

        # (a1) GIT_DIR alone, as scripts/probe_seal.py first case: the commit
        #      must not land in the decoy.
        with self.subTest(case='GIT_DIR exported to a decoy'):
            seal_under('seal-gitdir', {'GIT_DIR': str(decoy / '.git')})
            self.assertEqual(decoy_head(), decoy_before, 'decoy HEAD moved')

        # (a2) GIT_DIR, GIT_WORK_TREE and GIT_INDEX_FILE, plus a global hooksPath
        #      whose pre-commit hook leaves a marker and a global gpgsign requirement.
        hooks = self.base / 'hooks'
        hooks.mkdir(mode=0o700)
        marker = self.base / 'HOOK-RAN'
        hook = hooks / 'pre-commit'
        hook.write_text('#!/bin/sh\necho ran > %s\n' % marker, encoding='utf-8')
        hook.chmod(0o700)
        global_home = self.base / 'global-home'
        global_home.mkdir(mode=0o700)
        (global_home / '.gitconfig').write_text(
            '[core]\n\thooksPath = %s\n[commit]\n\tgpgsign = true\n' % hooks,
            encoding='utf-8')
        repo, seal = seal_under('seal-polluted', {
            'GIT_DIR': str(decoy / '.git'), 'GIT_WORK_TREE': str(decoy),
            'GIT_INDEX_FILE': str(decoy / '.git' / 'index'),
            'HOME': str(global_home)})
        # (a) the decoy HEAD is unchanged, no hook ran, and the commit equals the
        #     clean-environment commit.
        self.assertEqual(decoy_head(), decoy_before, 'decoy HEAD moved')
        self.assertFalse(marker.exists(), 'a global hook ran during the seal')
        self.assertEqual(seal['commit'], clean['commit'])
        # (b) the signing requirement is overridden: the commit is the subject
        #     repo's own, and it is unsigned.
        own = subprocess.run(['git', '-C', str(repo), 'rev-parse', '--absolute-git-dir'],
                             check=True, capture_output=True, encoding='utf-8').stdout.strip()
        self.assertEqual(os.path.realpath(own), os.path.realpath(repo / '.git'))
        raw = subprocess.run(['git', '-C', str(repo), 'cat-file', 'commit', seal['commit']],
                             check=True, capture_output=True, encoding='utf-8').stdout
        self.assertNotIn('gpgsig', raw)

    def test_stdout_text_matches_composer_text_mode(self):
        """N6: the seam's decode is composer_review's text-mode decode."""
        code = ("import sys\n"
                "sys.stdout.buffer.write(b'VERDICT a\\r\\nBATCH x\\rend\\n\\xff\\r\\n')\n")
        raw = subprocess.run([sys.executable, '-I', '-c', code], check=True,
                             capture_output=True).stdout
        text_mode = subprocess.run([sys.executable, '-I', '-c', code], check=True,
                                   capture_output=True, encoding='utf-8',
                                   errors='replace').stdout
        self.assertEqual(pilot.stdout_text(raw), text_mode)
        self.assertNotIn('\r', pilot.stdout_text(raw))
        self.assertEqual(pilot.stdout_text(b'a\r\nb\rc'), 'a\nb\nc')
        with self.assertRaises(pilot.Hold):
            pilot.stdout_text('already text')

    def test_completion_needs_a_reaped_exit_not_just_invocation_started(self):
        """N2: the store reaches invocation-started at child START, with no exit.
        A fixture acceptance and an intact but unanchored exit journal do
        not establish that the trusted controller recorded a reap."""
        state, batch = self.composer_reviewed_batch()
        unit = self.joined_job('no-child', state, batch)
        self.fixture_key = self.new_fixture_key('no-child')
        staging = self.stage(unit, str(uuid.uuid4()))
        self.drive_to_invocation_started(unit)
        subject_digest = staging.mapping['local_job']['subject_digest']
        op = str(uuid.uuid4())
        journal_path, handoff = self.synthetic_reaped_exit('no-child', op)
        self.accept_with(unit, subject_digest, journal_path, handoff)
        store, admission = unit['store'], unit['joined']['admission']
        no_child = pilot.completion_decision(store, admission, subject_digest,
                                             self.review(unit))
        self.assertEqual((no_child.status, no_child.fault),
                         (Status.HOLD, Fault.OBSERVATION))
        bound = pilot.completion_decision(store, admission, subject_digest,
                                          self.review(unit), handoff=handoff,
                                          dispatch_operation_id=op, journal=journal_path)
        self.assertEqual((bound.status, bound.fault), (Status.HOLD, Fault.OBSERVATION))

    def test_failure_before_exit_receipt_cannot_promote_from_journal_replay(self):
        state, batch = self.composer_reviewed_batch()
        unit = self.joined_job('no-exit-cas', state, batch)
        self.fixture_key = self.new_fixture_key('no-exit-cas')
        staging = self.stage(unit, str(uuid.uuid4()))
        dispatcher, args, _, _, evidence, _, _ = self.dispatch(unit, 'no-exit-cas')
        store = unit['store']
        change = store.change

        def hold_exit(action, **kwargs):
            if action == 'record_exit':
                raise jobs.Hold('fixture_no_exit_commit')
            return change(action, **kwargs)

        with mock.patch.object(store, 'change', side_effect=hold_exit):
            with self.assertRaises(DispatchHold) as held:
                pilot.dispatch_worker(dispatcher, store, **args)
        self.assertEqual(held.exception.code, 'exit_receipt_unrecorded')
        # Hardening round A (item 6): a recovered exit is journaled ok only with
        # the matching durable job-store exit receipt; with none it settles
        # unresolved, so a replayed journal can never promote the attempt.
        bare = dispatcher.recover(args['operation_id'])
        self.assertFalse(bare.review_ready)
        outcome = dispatcher.recover(args['operation_id'], store=store)
        self.assertFalse(outcome.review_ready)
        self.assertEqual(outcome.result_status, 'unresolved')
        self.assertNotIn('reaped_exit', store.get().state['attempt'])
        journal = evidence / 'ops' / args['operation_id'] / 'journal.jsonl'
        subject = staging.mapping['local_job']['subject_digest']
        handoff = pilot.handoff_record(outcome, staging, staging.job_state)
        # An unresolved recovery is never review-ready, so no acceptance can be
        # staged for it; the completion decision still holds on the journal.
        decision = pilot.completion_decision(
            store, unit['joined']['admission'], subject, self.review(unit),
            handoff=handoff, dispatch_operation_id=args['operation_id'],
            journal=journal)
        self.assertEqual((decision.status, decision.fault), (Status.HOLD, Fault.OBSERVATION))

    def test_editor_signature_must_cover_this_dispatch_outcome(self):
        state, batch = self.composer_reviewed_batch()
        unit = self.joined_job('wrong-editor-checks', state, batch)
        self.fixture_key = self.new_fixture_key('wrong-editor-checks')
        staging = self.stage(unit, str(uuid.uuid4()))
        dispatcher, args, _, _, evidence, _, _ = self.dispatch(unit, 'wrong-editor-checks')
        outcome = pilot.dispatch_worker(dispatcher, unit['store'], **args)
        journal = evidence / 'ops' / args['operation_id'] / 'journal.jsonl'
        subject = staging.mapping['local_job']['subject_digest']
        other_journal, other_handoff = self.synthetic_reaped_exit(
            'unrelated-checks', str(uuid.uuid4()))
        self.accept_with(unit, subject, other_journal, other_handoff)
        self.assertEqual(self.review(unit).resolve()['outcome'], 'COMPLETE')
        decision = pilot.completion_decision(
            unit['store'], unit['joined']['admission'], subject, self.review(unit),
            handoff=pilot.handoff_record(outcome, staging, staging.job_state),
            dispatch_operation_id=args['operation_id'], journal=journal)
        self.assertEqual((decision.status, decision.fault), (Status.HOLD, Fault.REVIEW))

    def test_completion_refuses_a_staged_job_when_only_its_state_is_wrong(self):
        """N3: only invocation-started is mapped to review_pending. A job still at
        staged holds even with an accepted review and a matching journaled exit,
        so the state guard is the only one that refuses."""
        state, batch = self.composer_reviewed_batch()
        unit = self.joined_job('staged', state, batch)
        self.fixture_key = self.new_fixture_key('staged')
        staging = self.stage(unit, str(uuid.uuid4()))
        self.assertEqual(unit['store'].get().state['state'], 'staged')
        subject_digest = staging.mapping['local_job']['subject_digest']
        op = str(uuid.uuid4())
        journal_path, handoff = self.synthetic_reaped_exit('staged', op)
        self.accept_with(unit, subject_digest, journal_path, handoff)
        staged = pilot.completion_decision(unit['store'], unit['joined']['admission'],
                                           subject_digest, self.review(unit),
                                           handoff=handoff, dispatch_operation_id=op,
                                           journal=journal_path)
        self.assertEqual((staged.status, staged.fault), (Status.HOLD, Fault.OBSERVATION))

    def drive_to_invocation_started(self, unit):
        """Drive the store to invocation-started as the broker does at child start,
        with no child launched."""
        store = unit['store']
        token = unit['joined']['claim'].state['attempt']['token']
        receipt = sha(b'x')
        for action, data in (('intent', dict(intent_sha256=receipt)),
                             ('authorize', {}),
                             ('record_start', dict(receipt_sha256=receipt))):
            s = store.get().state
            store.change(action, operation_id=str(uuid.uuid4()),
                         expected_revision=s['revision'], generation=s['generation'],
                         token=token, data=data)
        self.assertEqual(store.get().state['state'], 'invocation-started')

    def synthetic_reaped_exit(self, name, operation_id, exit_code=0):
        """TEST-ONLY stand-in for a finished child: one genuine journal outcome
        row and the handoff that names it. Nothing is launched."""
        path = self.base / ('synthetic-journal-%s.jsonl' % name)
        digest = Journal(path).append('outcome', outcome=dict(
            result_status='ok' if exit_code == 0 else 'not_accepted',
            exit=exit_code, reasons=[], review_ready=True,
            child=dict(operation_id=operation_id)))
        handoff = dict(kind='native_worker_exit_handoff', operation_id=operation_id,
                       exit=exit_code, journal_digest=digest)
        return path, handoff

    def accept_with(self, unit, subject_digest, journal_path, handoff):
        """Fixture acceptance (test-only) over the synthetic checks receipt."""
        accept_outcome(
            self.review(unit), fixture=True, fixture_key_path=self.fixture_key,
            editor_identity=self.selection.editor_identity,
            editor_invocation_ref=str(uuid.uuid4()), criteria=CRITERIA,
            subject_digest=subject_digest,
            checks_receipt=dict(journal=str(journal_path),
                                journal_digest=handoff['journal_digest'],
                                receipt_ref='dispatch:' + handoff['journal_digest']))

    def _rewrite_snapshot(self, state, batch):
        path = self.batch_dir(state, batch) / cr.SNAPSHOT_NAME
        path.write_bytes(path.read_bytes().replace(b'pattern-0', b'pattern-9'))

    def _edit_verdict(self, state, batch, key, value):
        marker_path = state / 'dispatch.json'
        marker = json.loads(marker_path.read_text())
        path = self.batch_dir(state, batch) / 'private-evidence' / 'attempts' / marker['attempt_id'] / 'verdict.json'
        verdict = json.loads(path.read_text(encoding='utf-8'))
        verdict[key] = value
        path.write_text(json.dumps(verdict, indent=1) + '\n', encoding='utf-8')
        marker['artifacts']['verdict_json_sha256'] = sha(path.read_bytes())
        marker_path.write_text(json.dumps(marker))

    # ------------------------------------------------------- receipts
    def write_receipts(self, run):
        """Retain the receipt bundle plus this run's journals and review
        chains under M1_PILOT_RECEIPT_DIR when set. Each run directory is
        cleared first, so a directory holds exactly one run."""
        self.receipt_dir.mkdir(parents=True, exist_ok=True)
        (self.receipt_dir / ('receipt-%s.json' % run)).write_text(
            json.dumps(self.receipts, indent=1, sort_keys=True) + '\n',
            encoding='utf-8')
        run_dir = self.receipt_dir / run
        shutil.rmtree(run_dir, ignore_errors=True)
        run_dir.mkdir()
        for journal in sorted(self.base.glob('evidence-*/ops/*/journal.jsonl')):
            shutil.copy2(journal, run_dir / ('journal-%s-%s.jsonl' % (
                journal.parent.parent.name, journal.parent.name[:8])))
        for chain in sorted(self.base.glob('bridge-*/reviews/*.jsonl')):
            shutil.copy2(chain, run_dir / ('review-%s.jsonl' % chain.stem[:20]))



def setUpModule():
    from tools.swarmharness.test_scheduler_fixture import SchedulerFixture
    global _scheduler_fixture
    _scheduler_fixture = SchedulerFixture()


def tearDownModule():
    _scheduler_fixture.close()

if __name__ == '__main__':
    unittest.main()
