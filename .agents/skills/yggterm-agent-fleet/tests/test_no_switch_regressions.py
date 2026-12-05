import importlib.util
import json
import os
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

class Scratch(unittest.TestCase):
    def setUp(self):
        scratch = Path.home() / '.yggterm/scratchpad/no-switch-tests'
        scratch.mkdir(parents=True, exist_ok=True)
        self.tmp = tempfile.TemporaryDirectory(dir=scratch)
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)


class RegressionTests(Scratch):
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
        m._dream_record_attempt(self.root, ns, 'a1', pending)
        m._dream_auto_backoff(self.root, 'quota', ns, 'a1')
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
        m._dream_record_attempt(self.root, ns, 'a1', pending)
        m._dream_auto_backoff(self.root, 'quota', ns, 'a1')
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
        now = time.time()
        with patch.object(m.subprocess, 'run', return_value=subprocess.CompletedProcess([], 1, '', 'failed')) as run:
            with patch.object(m.time, 'time', return_value=now + 4000):
                m._dream_auto(self.root, '-legacy', types.SimpleNamespace())
            with patch.object(m.time, 'time', return_value=now + 8100):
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
        with patch.object(m.time, 'time', return_value=time.time() + 4000), \
             patch.object(m.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0, 'ok', '')) as run:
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
            m._dream_record_attempt(self.root, ns, ns, self.pending(ns, ns))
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


class PreDispatchRecordTests(Scratch):
    """The parent stages and records the pending set before launching the child."""
    NS = '-pre'

    def setUp(self):
        super().setUp()
        self.m = load('ygg-memory')
        (self.root / 'journal.jsonl').write_text(json.dumps({'seq': 1, 'ts': time.time()-5000, 'ns': self.NS, 'file': 'door.md', 'origin': 'fixture'}) + '\n')
        (self.root / 'dream' / self.NS).mkdir(parents=True)
        self.pending = self.root / 'dream' / self.NS / 'pending'
        def stage(root, ns, phase, extras, budget, pending_dir=None, attempt_id=None):
            pending_dir.mkdir(parents=True)
            (pending_dir / 'BRIEF.md').write_text('brief for ' + ns)
            (pending_dir / 'MANIFEST.json').write_text(json.dumps({'ns': ns, 'attempt_id': attempt_id}))
            return pending_dir / 'BRIEF.md', {}
        self.stage = stage

    def expire(self):
        for stamp in (self.root / 'dream/auto-backoff.json', self.root / 'dream' / self.NS / 'auto-backoff.json'):
            data = json.loads(stamp.read_text()); data['ts'] -= 4000; stamp.write_text(json.dumps(data))

    def two_ticks(self, during_run):
        calls = []
        def child(argv, **kwargs):
            calls.append((list(argv), dict(kwargs['env'])))
            if len(calls) == 1:
                during_run()
            return subprocess.CompletedProcess(argv, 1, '', 'usage limit reached')
        with patch.object(self.m, 'prepare_dream', side_effect=self.stage), \
             patch.object(self.m.subprocess, 'run', side_effect=child):
            self.m._dream_auto(self.root, self.NS, types.SimpleNamespace())
            early = self.m._dream_auto(self.root, self.NS, types.SimpleNamespace())
            self.expire()
            result = self.m._dream_auto(self.root, self.NS, types.SimpleNamespace())
        return calls, early, result

    def test_a_brief_edited_during_run_is_held_and_kept(self):
        def edit():
            self.pending.mkdir(parents=True, exist_ok=True)
            (self.pending / 'BRIEF.md').write_text('edited by hand')
        calls, _, result = self.two_ticks(edit)
        self.assertEqual(len(calls), 1)
        self.assertIn('pending_changed_since_dispatch', result)
        self.assertEqual((self.pending / 'BRIEF.md').read_text(), 'edited by hand')

    def test_b_manual_brief_created_during_run_is_held_and_kept(self):
        def create():
            self.pending.mkdir(parents=True, exist_ok=True)
            (self.pending / 'manual-brief.md').write_text('a brief written by hand')
        calls, _, result = self.two_ticks(create)
        self.assertEqual(len(calls), 1)
        self.assertIn('pending_changed_since_dispatch', result)
        self.assertEqual((self.pending / 'manual-brief.md').read_text(), 'a brief written by hand')

    def test_c_unchanged_failed_attempt_retries_once_after_backoff(self):
        calls, early, _ = self.two_ticks(lambda: None)
        self.assertIn('backing off', early)
        self.assertEqual(len(calls), 2)
        self.assertIn('--retry-pending', calls[1][0])
        self.assertEqual(calls[0][1]['YGG_DREAM_ATTEMPT_ID'], calls[1][1]['YGG_DREAM_ATTEMPT_ID'])
        self.assertEqual((self.pending / 'BRIEF.md').read_text(), 'brief for ' + self.NS)

    def test_d_child_staging_during_run_does_not_hold(self):
        def child_writes():
            manifest = self.pending / 'MANIFEST.json'
            data = json.loads(manifest.read_text())
            data.update(budget_reservation='r1', composer_model='example-model', composer_transport='example')
            manifest.write_text(json.dumps(data))
            (self.pending / 'RESPONSE.md').write_text('partial response')
            (self.pending / 'CRITIC.md').write_text('partial critic')
        calls, _, _ = self.two_ticks(child_writes)
        self.assertEqual(len(calls), 2)
        self.assertIn('--retry-pending', calls[1][0])

    def test_pending_without_manifest_is_never_staged_over(self):
        self.pending.mkdir(parents=True)
        (self.pending / 'notes.md').write_text('kept')
        with patch.object(self.m, 'prepare_dream', side_effect=self.stage) as prep, \
             patch.object(self.m.subprocess, 'run') as run:
            result = self.m._dream_auto(self.root, self.NS, types.SimpleNamespace())
        self.assertIn('pending_occupied', result)
        prep.assert_not_called(); run.assert_not_called()
        self.assertEqual((self.pending / 'notes.md').read_text(), 'kept')


class NativeAuthReplacementTests(Scratch):
    """Live auth replacement versus a native CLI that writes without a lock."""

    def setUp(self):
        super().setUp()
        self.m = load('ygg-auth')
        self.home = self.root / 'codex-home'
        self.home.mkdir()
        self.live = self.home / 'auth.json'
        self.m.STORE_ROOT = str(self.root / 'vault')
        self.m.HARNESSES = {k: dict(v, auth_file=lambda h: str(self.live)) for k, v in self.m.HARNESSES.items()}
        self.a = {'tokens': {'account_id': 'a', 'n': 1}}
        self.m.atomic_write_json(str(self.live), self.a)

    def stub_cli(self):
        bindir = self.root / 'bin'; bindir.mkdir()
        exe = bindir / 'codex'
        exe.write_bytes(Path('/bin/sleep').read_bytes()); exe.chmod(0o755)
        proc = subprocess.Popen([str(exe), '30'], env={'CODEX_HOME': str(self.home), 'HOME': str(self.root)})
        self.addCleanup(proc.wait); self.addCleanup(proc.kill)
        time.sleep(0.2)
        return proc

    def test_detector_finds_stub_cli_for_its_home_only(self):
        proc = self.stub_cli()
        self.assertIn(proc.pid, self.m.native_cli_pids('codex', str(self.home)))
        self.assertNotIn(proc.pid, self.m.native_cli_pids('codex', str(self.root / 'other-home')))

    def test_running_cli_holds_and_nothing_is_written(self):
        self.stub_cli()
        before = self.live.read_bytes()
        identity = lambda rec, h: {'slug': 'same', 'account_id': rec['tokens']['account_id']}
        with patch.object(self.m, 'identity_of', side_effect=identity), \
             patch.object(self.m, 'refresh_profile') as refresh, patch.object(self.m, 'atomic_write_json') as write, \
             patch.object(self.m, 'access_expiry', return_value=0), patch.object(self.m, 'profile_health', return_value={}), \
             patch.object(self.m, '_refresh_gate', return_value=None), patch.object(self.m, 'fleet_evidence', return_value=[]), \
             patch.object(self.m, '_self_bytes', return_value=b''), patch.object(self.m, 'fleet_lock'):
            with self.assertRaises(self.m.AuthError) as exc:
                self.m._writer_access('codex', 'same')
        self.assertEqual(exc.exception.details['reason'], 'native_cli_running')
        refresh.assert_not_called(); write.assert_not_called()
        with self.assertRaises(self.m.AuthError):
            self.m._replace_native_auth('codex', {'tokens': {'account_id': 'a', 'n': 2}}, self.m._live_snapshot(str(self.live)))
        self.assertEqual(self.live.read_bytes(), before)
        self.assertEqual([p.name for p in self.home.iterdir()], ['auth.json'])

    def test_change_between_validation_and_rename_is_refused(self):
        snapshot = self.m._live_snapshot(str(self.live))
        native = b'{"tokens": {"account_id": "a", "n": 9}}'
        real_replace = os.replace
        def native_write_then_replace(src, dst):
            if dst == str(self.live) and not getattr(native_write_then_replace, 'done', False):
                native_write_then_replace.done = True
                raise AssertionError('rename reached without a final compare')
            return real_replace(src, dst)
        real_snapshot = self.m._live_snapshot
        calls = []
        def snap(path):
            calls.append(path)
            if len(calls) == 1:
                self.live.write_bytes(native)   # the native CLI refreshes right here
            return real_snapshot(path)
        with patch.object(self.m, '_live_snapshot', side_effect=snap), patch.object(self.m.os, 'replace', side_effect=native_write_then_replace):
            with self.assertRaises(self.m.AuthError) as exc:
                self.m._replace_native_auth('codex', {'tokens': {'account_id': 'a', 'n': 2}}, snapshot)
        self.assertEqual(exc.exception.details['reason'], 'live_changed')
        self.assertEqual(self.live.read_bytes(), native)

if __name__ == '__main__': unittest.main()
