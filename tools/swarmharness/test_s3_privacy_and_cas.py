"""Regression coverage for secret exception arguments and concurrent accepts."""
import copy
import json
import multiprocessing
import tempfile
import unittest
from pathlib import Path

from . import brain_route as br, brain_route_fixture as fx, swarmconfig as sc
from . import composer_review as cr, native_claude_producer as claude


def _accept_worker(state, cfg, expected, entered, release, queue):
    original = sc._active_head_strict
    def observed_head(state_dir):
        entered.set()
        if release is not None and not release.wait(10):
            raise RuntimeError("test:lock_wait_timeout")
        return original(state_dir)
    sc._active_head_strict = observed_head
    queue.put(sc.accept(cfg, proposed_by='owner', parent_expected=expected,
                        state_dir=state)['decision'])


class ExceptionPrivacy(unittest.TestCase):
    def test_duplicate_and_normalization_keys_are_not_in_exception(self):
        secret = 'secret-proposal-key'
        calls = [lambda: cr._no_duplicate_keys([(secret, 1), (secret, 2)]),
                 lambda: claude._no_duplicate_keys_pairs_hook([(secret, 1), (secret, 2)]),
                 lambda: cr._nfc({'é' + secret: 1, 'e\u0301' + secret: 2})]
        for call in calls:
            with self.assertRaises(ValueError) as caught:
                call()
            self.assertNotIn(secret, repr(caught.exception.args))

    def test_native_conflict_and_binding_do_not_disclose_values(self):
        secret = 'secret-model-xyz'
        records = [{'type': 'api-request', 'params': {'model': m, 'output_config': {'effort': e}}}
                   for m, e in [(secret, 'secret-effort'), ('other', 'high')]]
        with self.assertRaises(br.BrainHold) as caught:
            br.claude_attestation_from_jsonl('\n'.join(map(json.dumps, records)))
        self.assertNotIn(secret, repr(caught.exception.args))
        att = br.Attestation('claude_output_config', secret, 'secret-effort')
        selection = {'native_source': 'claude_output_config', 'model': 'other', 'native_effort': 'high'}
        with self.assertRaises(br.BrainHold) as caught:
            br.verify_native_binding(att, selection)
        self.assertNotIn(secret, repr(caught.exception.args))


class ConcurrentAccept(unittest.TestCase):
    def test_two_writers_with_same_parent_have_one_winner(self):
        with tempfile.TemporaryDirectory() as state:
            base = fx.fixture_config()
            result = sc.accept(base, proposed_by='owner', state_dir=state)
            self.assertEqual('accepted', result['decision'])
            parent = result['content_hash']
            candidates = []
            for value in ('candidate-one', 'candidate-two'):
                cfg = copy.deepcopy(base)
                cfg['identity'].update(parent_hash=parent, revision=2, reason=value)
                candidates.append(cfg)
            context = multiprocessing.get_context('fork')
            first_entered, second_entered = context.Event(), context.Event()
            release = context.Event()
            queue = context.Queue()
            workers = [context.Process(target=_accept_worker,
                args=(state, candidates[0], parent, first_entered, release, queue)),
                context.Process(target=_accept_worker,
                args=(state, candidates[1], parent, second_entered, None, queue))]
            workers[0].start()
            self.assertTrue(first_entered.wait(10))
            workers[1].start()
            try:
                self.assertFalse(second_entered.wait(0.5), "second writer entered while first held lock")
            finally:
                release.set()
            results = [queue.get(timeout=15) for _ in workers]
            for worker in workers:
                worker.join(15)
                self.assertEqual(0, worker.exitcode)
            self.assertEqual(['accepted', 'rejected_stale'], sorted(results))
            self.assertIn(sc.active_head(state)['content_hash'],
                          [sc.content_hash(candidate) for candidate in candidates])



def setUpModule():
    from tools.swarmharness.test_scheduler_fixture import SchedulerFixture
    global _scheduler_fixture
    _scheduler_fixture = SchedulerFixture()


def tearDownModule():
    _scheduler_fixture.close()

if __name__ == '__main__':
    unittest.main()
