import importlib.util
import json
import subprocess
import tempfile
import time
import types
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]

def load(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / (name + '.py'))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module

class RegressionTests(unittest.TestCase):
    def setUp(self):
        scratch = Path.home() / '.yggterm/scratchpad/no-switch-tests'
        scratch.mkdir(parents=True, exist_ok=True)
        self.tmp = tempfile.TemporaryDirectory(dir=scratch)
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def test_failure_classes_count(self):
        m = load('ygg-memory')
        for msg, expected in [('authentication failed', 'auth'), ('token expired', 'auth'), ('ratelimit', 'limit')]:
            with self.subTest(msg=msg):
                entry = m._composer_record_failure(self.root, 'codex', msg, msg)
                self.assertEqual(entry['last_error_class'], expected)
                self.assertEqual(entry['consecutive'], 1)

    def test_tick_retries_its_failed_pending_after_backoff(self):
        m = load('ygg-memory')
        ns = '-fixture'
        pending = self.root / 'dream' / ns / 'pending'
        pending.mkdir(parents=True)
        (pending / 'MANIFEST.json').write_text('{}')
        (self.root / 'journal.jsonl').write_text(json.dumps({'seq': 1, 'ts': time.time()-5000, 'ns': ns, 'file': 'door.md', 'origin': 'fixture'}) + '\n')
        m._dream_auto_backoff(self.root, 'quota', ns)
        stamp = self.root / 'dream/auto-backoff.json'
        data = json.loads(stamp.read_text()); data['ts'] -= 3700; stamp.write_text(json.dumps(data)); (self.root / 'dream' / ns / 'auto-backoff.json').write_text(json.dumps(data))
        with patch.object(m.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0, 'ok', '')) as run:
            m._dream_auto(self.root, '', types.SimpleNamespace())
        self.assertEqual(run.call_count, 1)
        self.assertTrue((pending / 'MANIFEST.json').is_file())
        self.assertIn('--retry-pending', run.call_args.args[0])

    def test_changed_pending_is_never_replaced(self):
        m = load('ygg-memory')
        ns = '-fixture'
        pending = self.root / 'dream' / ns / 'pending'
        pending.mkdir(parents=True)
        manifest = pending / 'MANIFEST.json'
        manifest.write_text('{}')
        (self.root / 'journal.jsonl').write_text(json.dumps({'seq': 1, 'ts': time.time()-5000, 'ns': ns, 'file': 'door.md', 'origin': 'fixture'}) + '\n')
        m._dream_auto_backoff(self.root, 'quota', ns)
        stamp = self.root / 'dream/auto-backoff.json'
        data = json.loads(stamp.read_text()); data['ts'] -= 3700; stamp.write_text(json.dumps(data)); (self.root / 'dream' / ns / 'auto-backoff.json').write_text(json.dumps(data))
        manifest.write_text('{"changed": true}')
        with patch.object(m.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0, 'ok', '')) as run:
            m._dream_auto(self.root, '', types.SimpleNamespace())
        self.assertEqual(run.call_count, 0)
        self.assertEqual(manifest.read_text(), '{"changed": true}')

    def test_timer_sync_reports_colliding_live_and_stored_ids(self):
        m = load('ygg-auth')
        m.STORE_ROOT = str(self.root / 'vault')
        m.HARNESSES = {k: dict(v, auth_file=lambda h: str(self.root / (h + '.json'))) for k, v in m.HARNESSES.items()}
        live = {'tokens': {'account_id': 'id-a'}}
        stored = {'tokens': {'account_id': 'id-b'}}
        m.atomic_write_json(m.HARNESSES['codex']['auth_file']('codex'), live)
        m.atomic_write_json(m._store_path('codex', 'same'), stored)
        def identity(rec, harness): return {'slug': 'same', 'account_id': rec['tokens']['account_id']}
        args = types.SimpleNamespace(harness='codex', now=False, slug=None, discover_only=False)
        with patch.object(m, 'identity_of', side_effect=identity), patch.object(m, '_self_bytes', return_value=b''), \
             patch.object(m, 'discover_accounts', return_value=[]), patch.object(m, 'atomic_write_json') as write:
            result = m.cmd_sync(args)
        self.assertEqual(result['lineages'][0]['reason'], 'identity_collision')
        self.assertEqual(m.live_record('codex'), live)
        write.assert_not_called()

    def test_collision_refused_before_any_write(self):
        m = load('ygg-auth')
        live = {'tokens': {'account_id': 'id-a'}}
        incoming = {'tokens': {'account_id': 'id-b'}}
        bundle = {'access_token': 'x', 'id_token': 'x', 'account_id': 'id-b', 'last_refresh': '2026-01-01T00:00:00Z'}
        def identity(rec, harness): return {'slug': 'same', 'account_id': rec['tokens']['account_id']}
        with patch.object(m, 'reader_record', return_value=incoming), patch.object(m, 'identity_of', side_effect=identity), \
             patch.object(m, 'live_record', return_value=live), patch.object(m, 'local_lineage', return_value=('live', live)), \
             patch.object(m, 'atomic_write_json') as write:
            with self.assertRaises(m.AuthError) as exc:
                m.apply_reader_bundle('codex', 'same', bundle, 'fixture', lock_held=True)
        self.assertEqual(exc.exception.details['reason'], 'identity_collision')
        write.assert_not_called()


class ReviewRegressionTests(RegressionTests):
    def pending(self, ns, attempt=None):
        p = self.root / 'dream' / ns / 'pending'
        p.mkdir(parents=True)
        (p / 'MANIFEST.json').write_text(json.dumps({'attempt_id': attempt} if attempt else {}))
        (p / 'BRIEF.md').write_text('original input')
        with (self.root / 'journal.jsonl').open('a') as f:
            f.write(json.dumps({'seq': len((self.root / 'journal.jsonl').read_text().splitlines()) + 1, 'ts': time.time()-5000, 'ns': ns, 'file': 'door.md', 'origin': 'fixture'}) + '\n')
        return p

    def expire(self, ns):
        for stamp in (self.root / 'dream/auto-backoff.json', self.root / 'dream' / ns / 'auto-backoff.json'):
            data = json.loads(stamp.read_text()); data['ts'] -= 4000; stamp.write_text(json.dumps(data))

    def test_unbound_legacy_stamp_does_not_claim_manual_brief(self):
        m = load('ygg-memory')
        self.pending('-manual')
        (self.root / 'dream/auto-backoff.json').write_text(json.dumps({'ts': time.time()-4000, 'reason': 'quota'}))
        with patch.object(m.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0, 'ok', '')) as run:
            m._dream_auto(self.root, '', types.SimpleNamespace())
        self.assertEqual(run.call_count, 0)

    def test_attempt_binding_holds_edited_brief_and_other_files(self):
        for filename in ('BRIEF.md', 'extra.txt'):
            with self.subTest(filename=filename):
                m = load('ygg-memory')
                ns = '-edit-' + filename.split('.')[0].lower()
                p = self.pending(ns, 'attempt')
                (p / 'extra.txt').write_text('original')
                m._dream_auto_backoff(self.root, 'quota', ns, 'attempt')
                self.expire(ns)
                (p / filename).write_text('edited')
                with patch.object(m.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0, 'ok', '')) as run:
                    m._dream_auto(self.root, ns, types.SimpleNamespace())
                self.assertEqual(run.call_count, 0)

    def test_legacy_early_failure_retries_next_tick(self):
        m = load('ygg-memory')
        self.pending('-legacy')
        m._dream_auto_backoff(self.root, 'quota', '-legacy')
        self.expire('-legacy')
        with patch.object(m.subprocess, 'run', return_value=subprocess.CompletedProcess([], 1, '', 'failed')) as run:
            m._dream_auto(self.root, '-legacy', types.SimpleNamespace())
            self.expire('-legacy')
            m._dream_auto(self.root, '-legacy', types.SimpleNamespace())
        self.assertEqual(run.call_count, 2)

    def test_writer_rechecks_live_before_overwrite(self):
        m = load('ygg-auth')
        a = {'tokens': {'account_id': 'a'}}
        b = {'tokens': {'account_id': 'b'}}
        m.STORE_ROOT = str(self.root / 'vault')
        livepath = self.root / 'live.json'
        m.HARNESSES = {k: dict(v, auth_file=lambda h: str(livepath)) for k, v in m.HARNESSES.items()}
        m.atomic_write_json(str(livepath), a)
        def identity(rec, harness): return {'slug': 'same', 'account_id': rec['tokens']['account_id']}
        def stamp(*args, **kwargs): m.atomic_write_json(str(livepath), b)
        with patch.object(m, 'identity_of', side_effect=identity), patch.object(m, 'stamp_provenance', side_effect=stamp), patch.object(m, '_restart_codex_for'):
            with self.assertRaises(m.AuthError):
                m._persist_writer('codex', 'same', a, refreshed=True)
        self.assertEqual(json.loads(livepath.read_text()), b)

    def test_legacy_expired_stamp_retries_pending(self):
        m = load('ygg-memory')
        self.pending('-legacy')
        m._dream_auto_backoff(self.root, 'quota', '-legacy')
        self.expire('-legacy')
        with patch.object(m.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0, 'ok', '')) as run:
            m._dream_auto(self.root, '', types.SimpleNamespace())
        self.assertEqual(run.call_count, 1)
        self.assertIn('--retry-pending', run.call_args.args[0])

    def test_actual_legacy_stamp_unchanged_retries(self):
        m = load('ygg-memory')
        ns = '-legacy-old'
        self.pending(ns)
        stamp = {'ns': ns, 'ts': time.time() + 1, 'reason': 'quota'}
        for path in (self.root / 'dream/auto-backoff.json', self.root / 'dream' / ns / 'auto-backoff.json'):
            path.write_text(json.dumps(stamp))
        with patch.object(m.time, 'time', return_value=stamp['ts'] + 4000), patch.object(m.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0, 'ok', '')) as run:
            m._dream_auto(self.root, ns, types.SimpleNamespace())
        self.assertEqual(run.call_count, 1)

    def test_actual_legacy_stamp_changed_reports_hold(self):
        m = load('ygg-memory')
        ns = '-legacy-edited'
        p = self.pending(ns)
        stamp = {'ns': ns, 'ts': time.time() - 4000, 'reason': 'quota'}
        for path in (self.root / 'dream/auto-backoff.json', self.root / 'dream' / ns / 'auto-backoff.json'):
            path.write_text(json.dumps(stamp))
        (p / 'BRIEF.md').write_text('human edit')
        with patch.object(m.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0, 'ok', '')) as run:
            result = m._dream_auto(self.root, ns, types.SimpleNamespace())
        self.assertIn('legacy_pending_unverified', result)
        self.assertEqual(run.call_count, 0)
        self.assertEqual((p / 'BRIEF.md').read_text(), 'human edit')

    def test_namespace_attempts_remain_independent(self):
        m = load('ygg-memory')
        for ns in ('-alpha', '-beta'):
            self.pending(ns, ns)
            m._dream_auto_backoff(self.root, 'quota', ns, ns)
        for ns in ('-alpha', '-beta'):
            p = self.root / 'dream' / ns / 'auto-backoff.json'
            data = json.loads(p.read_text()); data['ts'] -= 4000; p.write_text(json.dumps(data))
        p = self.root / 'dream/auto-backoff.json'
        data = json.loads(p.read_text()); data['ts'] -= 4000; p.write_text(json.dumps(data))
        with patch.object(m.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0, 'ok', '')) as run:
            for ns in ('-alpha', '-beta'):
                m._dream_auto(self.root, ns, types.SimpleNamespace())
        self.assertEqual(run.call_count, 2)

    def test_manual_brief_not_claimed_by_failed_attempt(self):
        m = load('ygg-memory')
        p = self.pending('-manual', 'manual')
        m._dream_auto_backoff(self.root, 'quota', '-manual', 'other')
        for stamp in (self.root / 'dream/auto-backoff.json', self.root / 'dream/-manual/auto-backoff.json'):
            data = json.loads(stamp.read_text()); data['ts'] -= 4000; stamp.write_text(json.dumps(data))
        with patch.object(m.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0, 'ok', '')) as run:
            m._dream_auto(self.root, '', types.SimpleNamespace())
        self.assertEqual(run.call_count, 0)
        self.assertEqual((p / 'BRIEF.md').read_text(), 'original input')

    def test_opencode_bare_ratelimit_holds(self):
        m = load('ygg-memory')
        with patch.object(m, '_composer_chain', return_value=[('opencode', 'example'), ('codex', '')]), patch.object(m, '_opencode_exec', side_effect=SystemExit('RateLimit')), patch.object(m, '_codex_exec') as codex:
            with self.assertRaises(SystemExit):
                m._composer_exec('input', 'low', 'codex', 'example', root=self.root)
        codex.assert_not_called()

    def test_writer_second_read_collision_precedes_store_write(self):
        m = load('ygg-auth')
        a = {'tokens': {'account_id': 'a'}}
        b = {'tokens': {'account_id': 'b'}}
        m.STORE_ROOT = str(self.root / 'vault')
        store = Path(m._store_path('codex', 'same'))
        store.parent.mkdir(parents=True)
        store.write_bytes(b'original store bytes')
        def identity(rec, harness): return {'slug': 'same', 'account_id': rec['tokens']['account_id']}
        with patch.object(m, 'identity_of', side_effect=identity), patch.object(m, 'live_record', side_effect=[a, b]), patch.object(m, 'atomic_write_json') as write, patch.object(m, 'stamp_provenance') as stamp, patch.object(m, '_restart_codex_for'):
            with self.assertRaises(m.AuthError):
                m._persist_writer('codex', 'same', a, refreshed=True)
        write.assert_not_called()
        stamp.assert_not_called()
        self.assertEqual(store.read_bytes(), b'original store bytes')

if __name__ == '__main__': unittest.main()
