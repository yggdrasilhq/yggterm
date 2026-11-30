#!/usr/bin/env python3
"""Per-review tip intake for session_review (PUB-R5-01).

The intake is an append-only ledger, <review_id>.tips.jsonl, kept beside the review
store root (see session_review._intake_path), written under the same per-review flock as every genuine chain append. A verifier that needs the review
tip must read it through review_tip_from_intake and must never derive the tip from the
review file it is verifying (that is a self-anchor and passes on a truncated prefix).

Hermetic: invented reviews, an invented HMAC key, and a store under HOME. Run:
    python3 -B tools/swarmharness/test_session_review_intake.py
    python3 -B -m unittest tools.swarmharness.test_session_review_intake
"""
import json
import multiprocessing
import os
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
import sys  # noqa: E402

sys.path.insert(0, str(HERE))
import session_review as sr  # noqa: E402

KEY = b'invented-intake-test-key'
CRITERIA = ['criterion alpha']
BINDING = {'identity': 'fixture-editor', 'role': 'editor'}


def _store():
    scratch = Path.home() / '.yggterm' / 'scratchpad'
    scratch.mkdir(parents=True, exist_ok=True)
    return tempfile.TemporaryDirectory(dir=scratch)


def _suspend_in_child(base, tips_root, review_id, count):
    review = sr.SessionReview(review_id, base, tips_root=tips_root)
    for _ in range(count):
        review.suspend('fixture concurrent suspend')


class TipIntakeTests(unittest.TestCase):
    def setUp(self):
        self.temp = _store()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name).resolve() / 'reviews'
        self.file = Path(self.temp.name).resolve() / 'subject.txt'
        self.file.write_text('invented subject content')
        self.key_path = Path(self.temp.name).resolve() / 'fixture.key'
        self.key_path.write_bytes(KEY)
        self.tips = Path(self.temp.name).resolve() / 'tips'
        self.intake_path = sr._intake_path('intake-review', self.base, self.tips)

    def _create(self, review_id='intake-review'):
        return sr.SessionReview.create(
            worker={'harness': 'fixture', 'native_uuid': '00000000-0000-4000-8000-0000000000aa'},
            acceptance_criteria=list(CRITERIA), editor_binding=BINDING,
            base=self.base, review_id=review_id,
            provenance_verifier=sr.hmac_provenance_verifier(self.key_path),
            debt_verifier=sr.hmac_debt_verifier(self.key_path), tips_root=self.tips)

    def _tip(self, review_id='intake-review'):
        return sr.review_tip_from_intake(review_id, base=self.base, tips_root=self.tips)

    def _assert_tracks_chain(self, review, label):
        rows = review.rows
        tip = self._tip(review.review_id)
        self.assertEqual(tip['record_hash'], rows[-1]['record_hash'], label)
        self.assertEqual(tip['chain_seq'], rows[-1]['seq'], label)

    def _verdict(self, review, *, overall='accept', findings=None, dispositions=None):
        snap = review.snapshots()[-1]
        evidence = [{'status': 'pass', 'snapshot_digest': snap['subject_digest'],
                     'receipt_ref': 'fixture-check'}]
        payload = sr.verdict_payload(overall, findings or [], dispositions,
                                     list(CRITERIA), evidence)
        editor = {'identity': 'fixture-editor', 'invocation_ref': '00000000-0000-4000-8000-0000000000bb'}
        editor['invocation_receipt'] = sr.editor_receipt(
            review.review_id, review.rows[0], snap, editor, payload, key=KEY,
            review_head=review.rows[-1]['record_hash'])
        return review.ingest_verdict(snapshot_digest=snap['subject_digest'],
                                     editor=editor, **payload)

    # ------------------------------------------------------------ genuine appends
    def test_intake_follows_every_genuine_append(self):
        r = self._create()
        self._assert_tracks_chain(r, 'review_opened')
        r.stage_snapshot(subject=[self.file], completion_claim='worker accepts')
        self._assert_tracks_chain(r, 'snapshot_staged')
        finding = {'id': 'F1', 'criterion': CRITERIA[0], 'blocking': True,
                   'evidence': 'fixture evidence', 'expected': 'fixture expected',
                   'observed': 'fixture observed', 'probe': 'fixture probe'}
        self.assertTrue(self._verdict(r, overall='revise', findings=[finding])['ok'])
        self._assert_tracks_chain(r, 'editor_verdict (ingest_verdict)')
        self.assertTrue(r.disposition('F1', 'repair')['ok'])
        self._assert_tracks_chain(r, 'worker_disposition')
        history = [f for row in r.rows if row['kind'] == 'editor_verdict'
                   for f in row.get('findings', []) if f['id'] == 'F1']
        debt = {'finding_id': 'F1', 'owner': 'fixture-owner', 'tracking_ref': 'fixture-ticket',
                'revisit': 'fixture-revisit', 'authority': 'criterion-owner',
                'waives_criterion': False}
        receipt = sr.debt_receipt('intake-review', r.rows[0], history, debt, key=KEY,
                                  review_head=r.rows[-1]['record_hash'])
        self.assertTrue(r.defer_accepted('F1', owner=debt['owner'], tracking_ref=debt['tracking_ref'],
                                         revisit=debt['revisit'], authority=debt['authority'],
                                         waives_criterion=False, authority_receipt=receipt)
                        .get('authority_verified'))
        self._assert_tracks_chain(r, 'debt_accepted (defer_accepted)')
        r.suspend('fixture quota')
        self._assert_tracks_chain(r, 'resolution SUSPENDED')
        r.resolve()
        self._assert_tracks_chain(r, 'resolution (resolve)')

    def test_stop_owner_updates_intake(self):
        r = self._create('owner-stop-review')
        r.stop_owner('fixture owner stop')
        self._assert_tracks_chain(r, 'resolution OWNER_STOPPED')
        tip = self._tip('owner-stop-review')
        self.assertEqual(tip['record_kind'], 'resolution')

    def test_intake_is_outside_the_review_store(self):
        # review_stage allow-lists the exact entries of its storage root and of its review
        # directory, so the intake must never be placed inside either.
        r = self._create()
        self.assertEqual(sorted(p.name for p in self.base.iterdir()),
                         ['intake-review.jsonl', 'intake-review.jsonl.lock'])
        self.assertNotIn(self.base, self.intake_path.parents)
        self.assertEqual([p.name for p in self.intake_path.parent.iterdir()],
                         ['intake-review.tips.jsonl'])
        self.assertNotEqual(r.path.parent, self.intake_path.parent)
        default = sr._intake_path('intake-review', self.base)
        self.assertNotIn(self.base.parent, default.parents)
        self.assertNotIn(self.base, default.parents)

    def test_intake_is_keyed_by_store_path(self):
        self._create()
        other = self.base.parent / 'other-store'
        self.assertNotEqual(sr._intake_path('intake-review', other, self.tips),
                            self.intake_path)

    def test_intake_records_record_hash_seq_and_timestamp(self):
        self._create()
        tip = self._tip()
        self.assertEqual(tip['chain_seq'], 0)
        self.assertEqual(tip['record_kind'], 'review_opened')
        self.assertRegex(tip['record_hash'], r'^[0-9a-f]{64}$')
        self.assertRegex(tip['at'], r'^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$')

    def test_concurrent_appends_keep_intake_in_step(self):
        r = self._create()
        ctx = multiprocessing.get_context('fork')
        procs = [ctx.Process(target=_suspend_in_child,
                             args=(self.base, self.tips, 'intake-review', 5))
                 for _ in range(4)]
        for p in procs:
            p.start()
        for p in procs:
            p.join(120)
            self.assertEqual(p.exitcode, 0)
        self._assert_tracks_chain(r, 'after 20 concurrent suspends')
        entries = sr._read_intake_file('intake-review', self.intake_path)
        self.assertEqual(len(entries), len(r.rows))

    # ------------------------------------------------------------ fail-closed reads
    def test_missing_intake_is_typed_absent(self):
        self._create()
        self.intake_path.unlink()
        with self.assertRaises(sr.ReviewTipIntakeError) as ctx:
            self._tip()
        self.assertEqual(ctx.exception.reason, 'absent')

    def test_unknown_review_is_typed_absent(self):
        with self.assertRaises(sr.ReviewTipIntakeError) as ctx:
            sr.review_tip_from_intake('never-existed', base=self.base)
        self.assertEqual(ctx.exception.reason, 'absent')

    def test_truncated_review_file_is_inconsistent_with_intake(self):
        r = self._create()
        r.stage_snapshot(subject=[self.file], completion_claim='worker accepts')
        self.assertTrue(self._verdict(r)['ok'])
        accepted_prefix = r.path.read_text().splitlines()
        r.suspend('fixture later stop')
        self._assert_tracks_chain(r, 'before truncation')
        # A file truncated back to the accepted prefix: the intake already moved on.
        r.path.write_text('\n'.join(accepted_prefix) + '\n')
        with self.assertRaises(sr.ReviewTipIntakeError) as ctx:
            self._tip()
        self.assertEqual(ctx.exception.reason, 'inconsistent')

    def test_chain_written_without_intake_is_inconsistent(self):
        r = self._create()
        row = r._prepare_row({'kind': 'resolution', 'outcome': 'SUSPENDED',
                              'reason': 'legacy writer', 'at': sr._now()})
        with open(r.path, 'a') as f:  # a writer that bypasses the intake
            f.write(json.dumps(row, sort_keys=True) + '\n')
        with self.assertRaises(sr.ReviewTipIntakeError) as ctx:
            self._tip()
        self.assertEqual(ctx.exception.reason, 'inconsistent')

    def test_tampered_intake_entry_is_corrupt(self):
        self._create()
        path = self.intake_path
        entry = json.loads(path.read_text().splitlines()[0])
        entry['record_hash'] = '1' * 64
        path.write_text(json.dumps(entry, sort_keys=True) + '\n')
        with self.assertRaises(sr.ReviewTipIntakeError) as ctx:
            self._tip()
        self.assertEqual(ctx.exception.reason, 'corrupt')

    def test_torn_intake_line_is_corrupt(self):
        self._create()
        path = self.intake_path
        path.write_text(path.read_text()[:-20])
        with self.assertRaises(sr.ReviewTipIntakeError) as ctx:
            self._tip()
        self.assertEqual(ctx.exception.reason, 'corrupt')

    # ------------------------------------------------------------ crash between the writes
    def test_crash_after_intake_write_before_chain_write_fails_closed(self):
        r = self._create()
        before = r.rows[-1]['record_hash']
        prepared = r._prepare_row({'kind': 'resolution', 'outcome': 'SUSPENDED',
                                   'reason': 'crash window', 'at': sr._now()})
        r._write_intake(prepared)  # the process dies here, before the chain line is written
        self.assertEqual(r.rows[-1]['record_hash'], before)
        with self.assertRaises(sr.ReviewTipIntakeError) as ctx:
            self._tip()
        self.assertEqual(ctx.exception.reason, 'inconsistent')

    def test_crash_window_cannot_pass_after_truncation(self):
        r = self._create()
        accepted_prefix = r.path.read_text().splitlines()
        prepared = r._prepare_row({'kind': 'resolution', 'outcome': 'SUSPENDED',
                                   'reason': 'crash window', 'at': sr._now()})
        r._write_intake(prepared)
        r.path.write_text('\n'.join(accepted_prefix) + '\n')
        with self.assertRaises(sr.ReviewTipIntakeError):
            self._tip()

    def test_next_genuine_append_replays_the_orphaned_intake_entry(self):
        """PUB-R6-01 WAL redo: the next serialized operation replays the in-flight
        record into the chain (roll forward); the orphan is never discarded."""
        r = self._create()
        prepared = r._prepare_row({'kind': 'resolution', 'outcome': 'SUSPENDED',
                                   'reason': 'crash window', 'at': sr._now()})
        r._write_intake(prepared)
        r.suspend('fixture resume after crash')
        self._assert_tracks_chain(r, 'after recovery append')
        self.assertEqual(r.rows[1], prepared)  # replayed byte-identically
        entries = sr._read_intake_file('intake-review', self.intake_path)
        self.assertEqual([e['chain_seq'] for e in entries], [0, 1, 2])
        self.assertNotEqual(entries[1]['record_hash'], entries[2]['record_hash'])

    def test_positive_control_intake_matches_accepted_review(self):
        r = self._create()
        r.stage_snapshot(subject=[self.file], completion_claim='worker accepts')
        self.assertTrue(self._verdict(r)['ok'])
        tip = self._tip()
        self.assertEqual(tip['record_hash'], r.rows[-1]['record_hash'])
        self.assertEqual(tip['record_kind'], 'editor_verdict')

    # ------------------------------------------------------------ WAL redo (PUB-R6-01)
    def test_one_record_rollback_replays_owner_stop_on_resolve(self):
        """A rollback that removes the OWNER_STOPPED record looks exactly like a crash
        orphan: the next routine resolve() replays it, and the outcome stays
        OWNER_STOPPED — never COMPLETE."""
        r = self._create('rollback1')
        r.stage_snapshot(subject=[self.file], completion_claim='worker accepts')
        self.assertTrue(self._verdict(r)['ok'])
        r.stop_owner('fixture owner stop')
        genuine = r.rows[-1]
        lines = r.path.read_text().splitlines()
        r.path.write_text('\n'.join(lines[:-1]) + '\n')  # rollback by one record
        with self.assertRaises(sr.ReviewTipIntakeError):
            self._tip('rollback1')  # the verifier holds until a writer runs
        self.assertEqual(r.resolve()['outcome'], 'OWNER_STOPPED')
        self.assertEqual(r.rows[-1], genuine)  # replayed byte-identically
        self._assert_tracks_chain(r, 'owner stop replayed after rollback')

    def test_crash_in_stop_owner_then_resolve_stays_owner_stopped(self):
        r = self._create('crashstop')
        orig = sr.SessionReview._write_chain

        def _crash(self_, row):
            raise KeyboardInterrupt()

        sr.SessionReview._write_chain = _crash
        try:
            r.stop_owner('owner stop interrupted by a crash')
        except KeyboardInterrupt:
            pass
        finally:
            sr.SessionReview._write_chain = orig
        with self.assertRaises(sr.ReviewTipIntakeError):
            self._tip('crashstop')
        self.assertEqual(r.resolve()['outcome'], 'OWNER_STOPPED')
        self._assert_tracks_chain(r, 'crashed stop replayed')

    def test_three_record_rollback_refuses_every_writer_and_holds(self):
        r = self._create('rollback3')
        r.stage_snapshot(subject=[self.file], completion_claim='worker accepts')
        self.assertTrue(self._verdict(r)['ok'])
        keep = len(r.rows)
        finding = {'id': 'F1', 'criterion': CRITERIA[0], 'blocking': True,
                   'evidence': 'e', 'expected': 'x', 'observed': 'y', 'probe': 'p'}
        r.stage_snapshot(subject=[self.file], completion_claim='drift re-stage')
        self.assertTrue(self._verdict(r, overall='revise', findings=[finding])['ok'])
        r.resolve()
        r.path.write_text('\n'.join(r.path.read_text().splitlines()[:keep]) + '\n')
        entries = sr._read_intake_file('rollback3', r.intake_path)
        self.assertEqual([e['chain_seq'] for e in entries], [0, 1, 2, 3, 4, 5])
        with self.assertRaises(sr.ReviewTipIntakeError) as ctx:
            self._tip('rollback3')
        self.assertEqual(ctx.exception.reason, 'inconsistent')
        for verb in (lambda: r.resolve(),
                     lambda: r.suspend('x'),
                     lambda: r.stop_owner('x'),
                     lambda: r.disposition('F1', 'repair'),
                     lambda: r.stage_snapshot(subject=[self.file], completion_claim='again')):
            with self.assertRaises(sr.ReviewTipIntakeError) as ctx:
                verb()
            self.assertEqual(ctx.exception.reason, 'inconsistent')

    def test_chain_appended_without_intake_refuses_writers(self):
        r = self._create('no-intake-append')
        row = r._prepare_row({'kind': 'resolution', 'outcome': 'SUSPENDED',
                              'reason': 'writer bypass', 'at': sr._now()})
        with open(r.path, 'a') as f:  # a writer that bypasses the intake
            f.write(json.dumps(row, sort_keys=True) + '\n')
        with self.assertRaises(sr.ReviewTipIntakeError) as ctx:
            self._tip('no-intake-append')
        self.assertEqual(ctx.exception.reason, 'inconsistent')
        with self.assertRaises(sr.ReviewTipIntakeError):
            r.suspend('writer on an intake behind the chain')

    def test_tampered_stored_row_refuses_recovery(self):
        """The stored full row in an orphan entry must re-hash to its record_hash
        before recovery replays it; a forged copy refuses every writer."""
        r = self._create('tamper-row')
        prepared = r._prepare_row({'kind': 'resolution', 'outcome': 'SUSPENDED',
                                   'reason': 'crash window', 'at': sr._now()})
        r._write_intake(prepared)
        entries = sr._read_intake_file('tamper-row', r.intake_path)
        entries[-1]['row']['reason'] = 'tampered stored row'
        entries[-1]['intake_hash'] = sr._sha(sr._canonical(
            {k: v for k, v in entries[-1].items() if k != 'intake_hash'}))
        r.intake_path.write_text(
            '\n'.join(json.dumps(e, sort_keys=True) for e in entries) + '\n')
        with self.assertRaises(sr.ReviewTipIntakeError) as ctx:
            r.suspend('writer on a forged stored row')
        self.assertEqual(ctx.exception.reason, 'inconsistent')

    def _reseal_tip_entry(self, review_id, row, record_kind=None):
        """A self-consistent single-entry intake carrying `row` (PUB-R7-04:
        intake write power is the conceded adversary boundary; a resealed entry
        still must never replay a row the chain reader would reject)."""
        entry = {'intake_seq': 0, 'review_id': review_id, 'chain_seq': row['seq'],
                 'record_kind': record_kind or row['kind'],
                 'record_hash': row['record_hash'],
                 'prev_intake_hash': sr._GENESIS, 'at': sr._now(), 'row': row}
        entry['intake_hash'] = sr._sha(sr._canonical(entry))
        path = sr._intake_path(review_id, self.base, self.tips)
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        path.write_text(json.dumps(entry, sort_keys=True) + '\n')

    def _forge_orphan_entry(self, review, row, record_kind=None):
        """Append a self-consistent forged orphan intake entry after the
        genuine history (the crash-orphan position: the intake sits one entry
        ahead of the chain, PUB-R7-04)."""
        entries = sr._read_intake_file(review.review_id, review.intake_path)
        entry = {'intake_seq': len(entries), 'review_id': review.review_id,
                 'chain_seq': row['seq'],
                 'record_kind': record_kind or row['kind'],
                 'record_hash': row['record_hash'],
                 'prev_intake_hash': entries[-1]['intake_hash'] if entries else sr._GENESIS,
                 'at': sr._now(), 'row': row}
        entry['intake_hash'] = sr._sha(sr._canonical(entry))
        with open(review.intake_path, 'a') as f:
            f.write(json.dumps(entry, sort_keys=True) + '\n')

    def test_recovery_refuses_a_mislabelled_record_kind(self):
        r = self._create('mislabel')
        forged = r._prepare_row({'kind': 'resolution', 'outcome': 'SUSPENDED',
                                 'reason': 'mislabelled entry', 'at': sr._now()})
        self._forge_orphan_entry(r, forged, record_kind='snapshot_staged')
        with self.assertRaises(sr.ReviewTipIntakeError) as ctx:
            r.suspend('writer on a mislabelled intake entry')
        self.assertEqual(ctx.exception.reason, 'inconsistent')
        self.assertEqual(len(r.rows), 1)  # the forged row never entered the chain

    def test_recovery_refuses_a_resealed_opening_at_later_seq(self):
        """A resealed review_opened at seq>0 must never be replayed: afterwards
        every chain reader would raise, so recovery refuses up front."""
        r = self._create('reopened')
        forged = dict(r.rows[-1], kind='review_opened', seq=1,
                      prev_hash=r.rows[-1]['record_hash'], at=sr._now())
        forged.pop('record_hash')
        forged['record_hash'] = sr._sha(sr._canonical(forged))
        self._forge_orphan_entry(r, forged)
        with self.assertRaises(sr.ReviewTipIntakeError) as ctx:
            r.suspend('writer on a forged second opening')
        self.assertEqual(ctx.exception.reason, 'inconsistent')
        self.assertEqual(len(r.rows), 1)

    def test_recovery_refuses_an_opening_for_another_review_id(self):
        r = self._create('identity')
        original = r.rows[0]
        r.path.unlink()  # only the intake survives
        forged = dict(original, review_id='other-review', at=sr._now())
        forged.pop('record_hash')
        forged['record_hash'] = sr._sha(sr._canonical(forged))
        self._reseal_tip_entry('identity', forged)
        with self.assertRaises(sr.ReviewTipIntakeError) as ctx:
            r.suspend('writer on a forged foreign opening')
        self.assertEqual(ctx.exception.reason, 'inconsistent')
        self.assertFalse(r.path.exists())  # a foreign opening is never replayed

    def test_recovery_refuses_a_non_opening_row_at_seq_zero(self):
        forged = {'kind': 'resolution', 'outcome': 'SUSPENDED', 'reason': 'f',
                  'seq': 0, 'prev_hash': sr._GENESIS, 'at': sr._now()}
        forged['record_hash'] = sr._sha(sr._canonical(forged))
        self._reseal_tip_entry('seqzero', forged)
        r = sr.SessionReview('seqzero', self.base, tips_root=self.tips)
        with self.assertRaises(sr.ReviewTipIntakeError) as ctx:
            r.suspend('writer on a forged headless resolution')
        self.assertEqual(ctx.exception.reason, 'inconsistent')
        self.assertFalse(r.path.exists())

    def test_create_refuses_a_review_id_with_an_existing_intake(self):
        r = self._create('id-reuse')
        r.path.unlink()  # delete the review; the intake survives (PUB-R6-02)
        with self.assertRaises(sr.ReviewTipIntakeError) as ctx:
            self._create('id-reuse')
        self.assertIn('tip intake already exists', str(ctx.exception))
        fresh = self._create('id-reuse-2')  # a different id still works
        self.assertEqual(len(fresh.rows), 1)

    def test_positive_control_full_sequence_tips_match(self):
        r = self._create('posfull')
        r.stage_snapshot(subject=[self.file], completion_claim='worker accepts')
        self.assertTrue(self._verdict(r)['ok'])
        r.suspend('quota')
        self._assert_tracks_chain(r, 'suspend')
        r.stop_owner('owner stops the work')
        self._assert_tracks_chain(r, 'stop_owner')
        self.assertEqual(r.resolve()['outcome'], 'OWNER_STOPPED')
        self._assert_tracks_chain(r, 'resolve')
        entries = sr._read_intake_file('posfull', r.intake_path)
        self.assertEqual([e['chain_seq'] for e in entries],
                         [row['seq'] for row in r.rows])


if __name__ == '__main__':
    unittest.main()
