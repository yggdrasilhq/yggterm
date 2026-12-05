import contextlib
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
        # Only account and auth records matter here; the sync-state stamp that
        # router-policy convergence writes is bookkeeping, not an account write.
        account_writes = [c for c in write.call_args_list if not str(c.args[0]).endswith('.sync-state.json')]
        self.assertEqual(account_writes, [])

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


class DreamFixture(Scratch):
    """A namespace with one journal delta and a stub stager."""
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



class PreDispatchRecordTests(DreamFixture):
    """The parent stages and records the pending set before launching the child."""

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


class NativeAuthFixture(Scratch):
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



class NativeAuthReplacementTests(NativeAuthFixture):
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


class LockOutlivesParentTests(DreamFixture):
    """The child inherits the attempt lock; a dead parent's child keeps ticks out."""

    def tick(self, child):
        with patch.object(self.m, 'prepare_dream', side_effect=self.stage), \
             patch.object(self.m.subprocess, 'run', side_effect=child):
            return self.m._dream_auto(self.root, self.NS, types.SimpleNamespace())

    def test_killed_parent_running_child_blocks_next_tick(self):
        calls = []
        def fail(argv, **kw):
            calls.append(argv); return subprocess.CompletedProcess(argv, 1, '', 'usage limit reached')
        self.tick(fail)
        self.expire()
        orphans = []
        def parent_killed(argv, **kw):
            calls.append(argv)
            orphans.append(subprocess.Popen(['sleep', '30'], pass_fds=kw.get('pass_fds', ())))
            raise KeyboardInterrupt   # the parent dies; its own descriptors close
        with self.assertRaises(KeyboardInterrupt):
            self.tick(parent_killed)
        self.addCleanup(lambda: [o.kill() or o.wait() for o in orphans])
        result = self.tick(fail)
        self.assertIn('attempt_in_flight', result)
        self.assertEqual(len(calls), 2)
        orphans[0].kill(); orphans[0].wait()
        self.tick(fail)
        self.assertEqual(len(calls), 3)

    def test_orphaned_fresh_attempt_retries_after_backoff(self):
        calls = []
        def parent_killed(argv, **kw):
            calls.append(kw['env']['YGG_DREAM_ATTEMPT_ID']); raise KeyboardInterrupt
        with self.assertRaises(KeyboardInterrupt):
            self.tick(parent_killed)
        def fail(argv, **kw):
            calls.append(kw['env']['YGG_DREAM_ATTEMPT_ID']); return subprocess.CompletedProcess(argv, 1, '', 'x')
        self.assertIn('attempt_unresolved', self.tick(fail))
        with patch.object(self.m.time, 'time', return_value=time.time() + 4000):
            self.tick(fail)
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0], calls[1])


class ApplyFixture(Scratch):
    """A staged dream with a response and critic, ready to apply."""
    FILES = ['BRIEF.md', 'CRITIC.md', 'MANIFEST.json', 'RESPONSE.md']

    def setUp(self):
        super().setUp()
        self.m = load('ygg-memory')
        spec = importlib.util.spec_from_file_location('dream_verb_fixture', ROOT / 'tests' / 'test_memory_dream_verb.py')
        self.fx = importlib.util.module_from_spec(spec); spec.loader.exec_module(self.fx)
        self.ns = '-t-dream'
        self.store = self.fx.build_store(self.m, self.root)
        self.dream = self.store / 'dream' / self.ns
        self.m.prepare_dream(self.store, self.ns, 'synthesis', [], 10 ** 9)
        self.fx.write_pending(self.m, self.store, self.ns)
        (self.dream / 'pending' / 'notes.md').write_text('kept by hand')
        self.original = {n: (self.dream / 'pending' / n).read_bytes() for n in self.FILES}
        ns_dir = self.store / 'namespaces' / self.ns
        self.published = [ns_dir / 'NOW.md', ns_dir / 'MEMORY.md', self.dream / 'claims.json', self.dream / 'watermark.json']
        self.pre = {p: (p.read_bytes() if p.exists() else None) for p in self.published}
        self.pre_floor = self.m.load_dream_watermark(self.store, self.ns)['last_seq']

    def crash_apply(self, *patches):
        for p in patches:
            p.start(); self.addCleanup(p.stop)
        with self.assertRaises(Exception):
            self.m.cmd_dream(self.fx.Args(apply=True, ns=self.ns, root=str(self.store)))
        for p in patches:
            p.stop()
        self.assertTrue((self.dream / 'apply-journal.json').is_file())
        with patch.object(self.m.subprocess, 'run'):
            return self.m._dream_auto(self.store, self.ns, types.SimpleNamespace())

    def assert_publications_restored(self):
        for path, before in self.pre.items():
            with self.subTest(path=path.name):
                self.assertEqual(path.read_bytes() if path.exists() else None, before)
        self.assertEqual(self.m.load_dream_watermark(self.store, self.ns)['last_seq'], self.pre_floor)
        retry = json.loads((self.dream / 'apply-retry.json').read_text())
        self.assertEqual(retry['response_sha256'], self.m.file_sha256(self.dream / 'pending' / 'RESPONSE.md'))

    def assert_rolled_back(self, result):
        self.assert_publications_restored()
        self.assertNotIn('pending_occupied', result)
        self.assertFalse((self.dream / 'apply-journal.json').exists())
        pending = self.dream / 'pending'
        self.assertEqual(sorted(p.name for p in pending.iterdir()), self.FILES + ['notes.md'])
        for n in self.FILES:
            self.assertEqual((pending / n).read_bytes(), self.original[n] if n != 'MANIFEST.json' else (pending / n).read_bytes())
        self.assertEqual(list((self.dream / 'done').rglob('*.md')) if (self.dream / 'done').exists() else [], [])



class ApplyJournalTests(ApplyFixture):
    """Apply is journal-first; only the commit marker proves a commit."""

    def test_crash_before_publish_rolls_back(self):
        result = self.crash_apply(patch.object(self.m, '_dream_publish_door', side_effect=RuntimeError('crash')))
        self.assert_rolled_back(result)

    def test_crash_after_now_published_rolls_back(self):
        result = self.crash_apply(patch.object(self.m, '_upsert_ns_index_line', side_effect=RuntimeError('crash')))
        self.assert_rolled_back(result)

    def test_crash_between_moves_rolls_back(self):
        real_link, seen = os.link, []
        def link(src, dst, **kw):
            if Path(src).parent.name == 'pending' and Path(src).name in self.FILES:
                seen.append(src)
                if len(seen) == 2:
                    raise OSError('crash between moves')
            return real_link(src, dst, **kw)
        self.assert_rolled_back(self.crash_apply(patch.object(self.m.os, 'link', side_effect=link)))

    def test_crash_after_moves_before_marker_rolls_back(self):
        real = self.m._dream_durable_json
        def durable(path, data):
            if data.get('committed') is True:
                raise OSError('crash before the commit marker')
            return real(path, data)
        self.assert_rolled_back(self.crash_apply(patch.object(self.m, '_dream_durable_json', side_effect=durable)))

    def test_crash_after_marker_completes(self):
        real, calls = self.m._dream_apply_cleanup, []
        def cleanup(*a):
            calls.append(a)
            if len(calls) == 1:
                raise OSError('crash after the commit marker')
            return real(*a)
        result = self.crash_apply(patch.object(self.m, '_dream_apply_cleanup', side_effect=cleanup))
        self.assertNotIn('pending_occupied', result)
        self.assertFalse((self.dream / 'pending').exists())
        done = next((self.dream / 'done').iterdir())
        self.assertEqual(sorted(p.name for p in done.iterdir()), sorted(self.FILES + ['OPLOG.md']))
        self.assertEqual(next((self.dream / 'kept').iterdir()).joinpath('notes.md').read_text(), 'kept by hand')
        self.assertFalse((self.dream / 'apply-journal.json').exists())

    def test_uncommitted_apply_journal_rolls_back(self):
        before = sorted(p.name for p in (self.dream / 'pending').iterdir())
        (self.dream / 'apply-journal.json').write_text(json.dumps(
            {'ns': self.ns, 'captured_seq': 1, 'done': 'done/x', 'files': self.FILES}))
        with patch.object(self.m.subprocess, 'run'):
            self.m._dream_auto(self.store, self.ns, types.SimpleNamespace())
        self.assertFalse((self.dream / 'apply-journal.json').exists())
        self.assertEqual(sorted(p.name for p in (self.dream / 'pending').iterdir()), before)

    def test_kept_move_never_replaces_a_dangling_symlink(self):
        keep = self.dream / 'kept' / 'x'
        keep.mkdir(parents=True)
        os.symlink(self.root / 'nowhere', keep / 'notes.md')
        for n in self.FILES:
            (self.dream / 'pending' / n).unlink()
        self.m._dream_apply_cleanup(self.store, self.ns, {'done': 'done/x', 'files': [], 'attempt_id': None})
        self.assertTrue((keep / 'notes.md').is_symlink())
        self.assertEqual(os.readlink(keep / 'notes.md'), str(self.root / 'nowhere'))
        moved = [p for p in keep.iterdir() if p.name.startswith('notes.md.')]
        self.assertEqual([p.read_text() for p in moved], ['kept by hand'])


class ApplyAtomicityTests(ApplyFixture):
    def test_retry_after_rollback_reapplies_saved_response_without_composer(self):
        m, fx = self.m, self.fx
        pending = self.dream / 'pending'
        (pending / 'notes.md').unlink()
        m._dream_record_attempt(self.store, self.ns, 'a1', pending)
        real_link, seen = os.link, []
        def link(src, dst, **kw):
            if Path(src).parent.name == 'pending':
                seen.append(src)
                if len(seen) == 2:
                    raise OSError('crash between moves')
            return real_link(src, dst, **kw)
        with patch.object(m.os, 'link', side_effect=link):
            with self.assertRaises(OSError):
                m.cmd_dream(fx.Args(apply=True, ns=self.ns, root=str(self.store)))
        m._dream_auto_backoff(self.store, 'crash', self.ns, 'a1')
        for stamp in (self.store / 'dream/auto-backoff.json', self.dream / 'auto-backoff.json'):
            data = json.loads(stamp.read_text()); data['ts'] -= 4000; stamp.write_text(json.dumps(data))
        response = self.original['RESPONSE.md']
        dispatched = []
        def child(argv, **kw):
            dispatched.append(argv)
            self.assertIn('--apply', argv)
            self.assertNotIn('--retry-pending', argv)
            with patch.dict(os.environ, {k: v for k, v in kw['env'].items() if k.startswith('YGG_DREAM_')}):
                m.cmd_dream(fx.Args(apply=True, ns=self.ns, root=str(self.store)))
            return subprocess.CompletedProcess(argv, 0, 'dream: applied', '')
        with patch.object(m, 'dream_quiescence_violation', return_value=''), \
             patch.object(m, '_composer_exec', side_effect=AssertionError('composer ran again')) as composer, \
             patch.object(m.subprocess, 'run', side_effect=child):
            m._dream_auto(self.store, self.ns, types.SimpleNamespace())
        self.assertEqual(len(dispatched), 1)
        composer.assert_not_called()
        done = next((self.dream / 'done').iterdir())
        self.assertEqual((done / 'RESPONSE.md').read_bytes(), response)
        self.assertFalse(pending.exists())
        self.assertGreaterEqual(m.load_dream_watermark(self.store, self.ns)['last_seq'], json.loads(self.original['MANIFEST.json'])['captured_seq'])

    def test_changed_saved_response_is_held_not_applied(self):
        m = self.m
        pending = self.dream / 'pending'
        (pending / 'notes.md').unlink()
        m._dream_record_attempt(self.store, self.ns, 'a1', pending)
        m._dream_durable_json(self.dream / 'apply-retry.json', {'attempt_id': 'a1', 'response_sha256': m.file_sha256(pending / 'RESPONSE.md')})
        (pending / 'RESPONSE.md').write_text('edited by hand')
        m._dream_auto_backoff(self.store, 'crash', self.ns, 'a1')
        for stamp in (self.store / 'dream/auto-backoff.json', self.dream / 'auto-backoff.json'):
            data = json.loads(stamp.read_text()); data['ts'] -= 4000; stamp.write_text(json.dumps(data))
        with patch.object(m, 'dream_quiescence_violation', return_value=''), patch.object(m.subprocess, 'run') as run:
            result = m._dream_auto(self.store, self.ns, types.SimpleNamespace())
        run.assert_not_called()
        self.assertIn('saved_response_changed', result)

    def test_commit_marker_follows_fsync_of_moves_and_publications(self):
        m, fx = self.m, self.fx
        log = []
        real_fsync, real_durable = os.fsync, m._dream_durable_json
        def fsync(fd):
            with contextlib.suppress(OSError):
                log.append(os.readlink(f'/proc/self/fd/{fd}'))
            return real_fsync(fd)
        def durable(path, data):
            if data.get('committed') is True:
                log.append('COMMIT')
            return real_durable(path, data)
        with patch.object(m.os, 'fsync', side_effect=fsync), patch.object(m, '_dream_durable_json', side_effect=durable):
            m.cmd_dream(fx.Args(apply=True, ns=self.ns, root=str(self.store)))
        commit = log.index('COMMIT')
        before = set(log[:commit])
        done = next((self.dream / 'done').iterdir())
        ns_dir = self.store / 'namespaces' / self.ns
        required = [done / n for n in self.FILES] + [done, done.parent, self.dream,
                    ns_dir / 'NOW.md', ns_dir, self.dream / 'watermark.json', self.store / 'journal.jsonl']
        for path in required:
            with self.subTest(path=str(path.relative_to(self.store))):
                self.assertIn(str(path.resolve()), before)


class AppendAndMoveTests(Scratch):
    def test_multiline_entry_reapplied_is_not_duplicated(self):
        m = load('ygg-memory')
        door = self.root / 'door.md'
        door.write_text('# door\n\n## §NOTES\n\n- first\n\n## §OTHER\n\n- other\n')
        entry = '- a multiline entry\n  continued on a second line\n  and a third'
        m._dream_append_section(door, '§NOTES', entry)
        m._dream_append_section(door, '§NOTES', entry)
        self.assertEqual(door.read_text().count('continued on a second line'), 1)

    def test_interrupted_symlink_move_is_finished_not_copied(self):
        m = load('ygg-memory')
        src_dir, dst_dir = self.root / 'pending', self.root / 'kept'
        src_dir.mkdir(); dst_dir.mkdir()
        os.symlink('target-elsewhere', src_dir / 'link')
        os.link(src_dir / 'link', dst_dir / 'link', follow_symlinks=False)   # crash after link, before unlink
        result = m._dream_move_noclobber(src_dir / 'link', dst_dir, 'link')
        self.assertEqual(result, dst_dir / 'link')
        self.assertEqual(sorted(p.name for p in dst_dir.iterdir()), ['link'])
        self.assertFalse(os.path.lexists(src_dir / 'link'))
        self.assertEqual(os.readlink(dst_dir / 'link'), 'target-elsewhere')


class RegressionRoundTests(ApplyFixture):
    """Rollback never overwrites later work, never recomposes, and its
    compensating records count in any delivery order."""

    def crash_between_moves(self):
        real_link, seen = os.link, []
        def link(src, dst, **kw):
            if Path(src).parent.name == 'pending' and Path(src).name in self.FILES:
                seen.append(src)
                if len(seen) == 2:
                    raise OSError('crash between moves')
            return real_link(src, dst, **kw)
        with patch.object(self.m.os, 'link', side_effect=link):
            with self.assertRaises(OSError):
                self.m.cmd_dream(self.fx.Args(apply=True, ns=self.ns, root=str(self.store)))

    def recover(self):
        with patch.object(self.m.subprocess, 'run'):
            return self.m._dream_auto(self.store, self.ns, types.SimpleNamespace())

    def test_rollback_leaves_a_file_edited_after_the_apply(self):
        self.crash_between_moves()
        now = self.store / 'namespaces' / self.ns / 'NOW.md'
        now.write_text('edited by hand after the crash')
        result = self.recover()
        self.assertEqual(now.read_text(), 'edited by hand after the crash')
        self.assertIn('rollback_not_restored', result)
        wm = self.dream / 'watermark.json'
        self.assertEqual(wm.read_bytes() if wm.exists() else None, self.pre[wm])   # our own write is still undone

    def test_rollback_leaves_a_file_whose_post_digest_was_never_recorded(self):
        real_post = self.m._dream_apply_post
        def post(root, ns, path):
            if path.name == 'NOW.md':
                raise OSError('crash after writing NOW.md, before recording it')
            return real_post(root, ns, path)
        with patch.object(self.m, '_dream_apply_post', side_effect=post):
            with self.assertRaises(OSError):
                self.m.cmd_dream(self.fx.Args(apply=True, ns=self.ns, root=str(self.store)))
        now = self.store / 'namespaces' / self.ns / 'NOW.md'
        written = now.read_bytes()
        self.assertNotEqual(written, self.pre[now])
        result = self.recover()
        self.assertEqual(now.read_bytes(), written)
        self.assertIn('rollback_not_restored', result)

    def test_changed_saved_response_after_rollback_holds_and_never_recomposes(self):
        pending = self.dream / 'pending'
        (pending / 'notes.md').unlink()
        self.m._dream_record_attempt(self.store, self.ns, 'a1', pending)
        self.crash_between_moves()
        (pending / 'RESPONSE.md').write_text('a different response')   # changed before recovery
        self.recover()
        self.m._dream_auto_backoff(self.store, 'crash', self.ns, 'a1')
        for stamp in (self.store / 'dream/auto-backoff.json', self.dream / 'auto-backoff.json'):
            data = json.loads(stamp.read_text()); data['ts'] -= 4000; stamp.write_text(json.dumps(data))
        with patch.object(self.m, 'dream_quiescence_violation', return_value=''), \
             patch.object(self.m.subprocess, 'run') as run:
            result = self.m._dream_auto(self.store, self.ns, types.SimpleNamespace())
        run.assert_not_called()
        self.assertIn('saved_response_changed', result)
        self.assertEqual((pending / 'RESPONSE.md').read_text(), 'a different response')


class FloorOrderTests(Scratch):
    def test_rollback_received_before_its_consumed_record_still_cancels(self):
        m = load('ygg-memory')
        ns = '-order'
        rows = [
            {'seq': 2, 'ts': 2, 'ns': ns, 'file': 'NOW.md', 'origin': m.DREAM_ORIGIN, 'summary': 'dream rollback: restore NOW.md [rolled back seq 7]'},
            {'seq': 1, 'ts': 1, 'ns': ns, 'file': 'NOW.md', 'origin': m.DREAM_ORIGIN, 'summary': 'dream rollup [consumed seq 7]'},
        ]
        (self.root / 'journal.jsonl').write_text(''.join(json.dumps(r) + '\n' for r in rows))
        self.assertEqual(m.load_dream_watermark(self.root, ns)['last_seq'], 0)
        self.assertEqual(m._DreamJournalView(self.root).floors.get(ns, 0), 0)


class ComposerLockTests(DreamFixture):
    def test_composer_keeps_lock_after_dream_parent_dies(self):
        for name in ('codex', 'opencode'):
            with self.subTest(composer=name):
                lock = self.m._dream_attempt_lock(self.root, self.NS)
                self.assertIsNotNone(lock)
                composers = []
                def spawn(cmd, **kw):
                    composers.append(subprocess.Popen(['sleep', '30'], pass_fds=kw.get('pass_fds', ())))
                    raise KeyboardInterrupt   # the dream parent and child die here
                with patch.dict(os.environ, {'YGG_DREAM_LOCK_FD': str(lock.fileno())}), \
                     patch.object(self.m.subprocess, 'run', side_effect=spawn), \
                     patch.object(self.m, '_opencode_bin', return_value='opencode'):
                    with self.assertRaises(KeyboardInterrupt):
                        if name == 'codex':
                            self.m._codex_exec('codex', 'example-model', 'low', 'prompt')
                        else:
                            self.m._opencode_exec('example-model', 'prompt')
                lock.close()   # the dead processes' descriptors close
                self.assertIsNone(self.m._dream_attempt_lock(self.root, self.NS))
                composers[0].kill(); composers[0].wait()
                again = self.m._dream_attempt_lock(self.root, self.NS)
                self.assertIsNotNone(again)
                again.close()

    def test_dead_child_lock_does_not_block_next_tick(self):
        calls = []
        def child(argv, **kw):
            calls.append(argv)
            dead = subprocess.Popen(['sleep', '30'], pass_fds=kw.get('pass_fds', ()))
            dead.kill(); dead.wait()
            return subprocess.CompletedProcess(argv, 1, '', 'usage limit reached')
        with patch.object(self.m, 'prepare_dream', side_effect=self.stage), \
             patch.object(self.m.subprocess, 'run', side_effect=child):
            self.m._dream_auto(self.root, self.NS, types.SimpleNamespace())
            self.expire()
            result = self.m._dream_auto(self.root, self.NS, types.SimpleNamespace())
        self.assertNotIn('attempt_in_flight', result)
        self.assertEqual(len(calls), 2)


class NativeAuthRoundTwoTests(NativeAuthFixture):
    def test_unreadable_process_table_holds_and_writes_nothing(self):
        before = self.live.read_bytes()
        with patch.object(self.m, 'PROC_ROOT', str(self.root / 'no-proc')):
            with self.assertRaises(self.m.AuthError) as exc:
                self.m._replace_native_auth('codex', {'tokens': {'account_id': 'a', 'n': 2}}, self.m._live_snapshot(str(self.live)))
        self.assertEqual(exc.exception.details['reason'], 'native_cli_unverifiable')
        self.assertEqual(self.live.read_bytes(), before)
        self.assertEqual([p.name for p in self.home.iterdir()], ['auth.json'])

    def test_unrelated_process_named_codex_does_not_hold(self):
        proc = subprocess.Popen(['codex', '30'], executable='/bin/sleep', env={'CODEX_HOME': str(self.home)})
        self.addCleanup(proc.wait); self.addCleanup(proc.kill)
        time.sleep(0.2)
        self.assertNotIn(proc.pid, self.m.native_cli_pids('codex', str(self.home)))

    def test_launcher_that_execs_codex_is_seen(self):
        stub = self.stub_cli(); stub.kill(); stub.wait()
        launcher = self.root / 'bin' / 'launcher'
        launcher.write_text('#!/bin/bash\nexec -a my-launcher "$(dirname "$0")/codex" 30\n'); launcher.chmod(0o755)
        proc = subprocess.Popen([str(launcher)], env={'CODEX_HOME': str(self.home), 'HOME': str(self.root)})
        self.addCleanup(proc.wait); self.addCleanup(proc.kill)
        time.sleep(0.3)
        self.assertIn(proc.pid, self.m.native_cli_pids('codex', str(self.home)))

    def exec_gate(self, **extra):
        m = self.m
        rec = {'tokens': {'account_id': 'a', 'refresh_token': 'rt-old', 'n': 1}}
        m.atomic_write_json(str(self.live), rec)
        fresh = {'tokens': {'account_id': 'a', 'refresh_token': 'rt-new', 'n': 2}}
        patches = [patch.object(m, 'usable_record', return_value=True),
                   patch.object(m, 'bound_slug_by_digest', return_value='same'),
                   patch.object(m, 'identity_of', return_value={'slug': 'same', 'expired': True}),
                   patch.object(m, 'profile_health', return_value={'state': 'ok'}),
                   patch.object(m, 'capabilities', return_value={'oauth_refresh': True, 'quota_measurement': False}),
                   patch.object(m, 'get_writer', return_value=None),
                   patch.object(m, 'stamp_provenance')]
        for p in patches: p.start(); self.addCleanup(p.stop)
        refresh = patch.object(m, 'refresh_profile', return_value=fresh).start(); self.addCleanup(patch.stopall)
        return rec, fresh, refresh

    def test_running_codex_blocks_exec_preflight_refresh(self):
        self.stub_cli()
        before = self.live.read_bytes()
        _, _, refresh = self.exec_gate()
        before = self.live.read_bytes()
        with self.assertRaises(self.m.AuthError) as exc:
            self.m._exec_gate('codex', True)
        self.assertEqual(exc.exception.details['reason'], 'native_cli_running')
        refresh.assert_not_called()
        self.assertEqual(self.live.read_bytes(), before)

    def test_exec_preflight_hold_after_refresh_keeps_token_in_store(self):
        _, fresh, refresh = self.exec_gate()
        before = self.live.read_bytes()
        held = self.m.AuthError(5, 'native cli appeared', {'reason': 'native_cli_running'})
        with patch.object(self.m, 'native_writer_hold', side_effect=[None, held]) as hold:
            with self.assertRaises(self.m.AuthError) as exc:
                self.m._exec_gate('codex', True)
        self.assertEqual(hold.call_count, 2)
        self.assertEqual(exc.exception.details['reason'], 'native_cli_running')
        refresh.assert_called_once()
        self.assertEqual(self.live.read_bytes(), before)
        self.assertEqual(json.loads(Path(self.m._store_path('codex', 'same')).read_text()), fresh)

    def guarded(self, pid, unreadable, uid=None):
        """Patch the /proc readers so `unreadable` entries of `pid` raise."""
        m = self.m
        real_link, real_read, real_uid = m._proc_readlink, m._proc_read, m._proc_uid
        def deny(path, real):
            if Path(path).parent.name == str(pid) and Path(path).name in unreadable:
                raise PermissionError(path)
            return real(path)
        ps = [patch.object(m, '_proc_readlink', side_effect=lambda p: deny(p, real_link)),
              patch.object(m, '_proc_read', side_effect=lambda p: deny(p, real_read))]
        if uid is not None:
            ps.append(patch.object(m, '_proc_uid', side_effect=lambda b: uid if Path(b).name == str(pid) else real_uid(b)))
        for p in ps: p.start(); self.addCleanup(p.stop)

    def assert_unverifiable(self):
        before = self.live.read_bytes()
        with self.assertRaises(self.m.AuthError) as exc:
            self.m._replace_native_auth('codex', {'tokens': {'account_id': 'a', 'n': 2}}, self.m._live_snapshot(str(self.live)))
        self.assertEqual(exc.exception.details['reason'], 'native_cli_unverifiable')
        self.assertEqual(self.live.read_bytes(), before)

    def test_unreadable_same_uid_entry_holds(self):
        proc = subprocess.Popen(['sleep', '30']); self.addCleanup(proc.wait); self.addCleanup(proc.kill)
        time.sleep(0.2)
        self.guarded(proc.pid, {'exe', 'cmdline', 'comm', 'environ'})
        self.assert_unverifiable()

    def test_non_dumpable_codex_like_entry_holds(self):
        proc = subprocess.Popen(['codex', '30'], executable='/bin/sleep'); self.addCleanup(proc.wait); self.addCleanup(proc.kill)
        time.sleep(0.2)
        self.guarded(proc.pid, {'exe', 'environ'})
        self.assert_unverifiable()

    def test_non_dumpable_unrelated_entry_is_skipped(self):
        proc = subprocess.Popen(['example-agent', '30'], executable='/bin/sleep'); self.addCleanup(proc.wait); self.addCleanup(proc.kill)
        time.sleep(0.2)
        self.guarded(proc.pid, {'exe', 'environ'})
        self.assertNotIn(proc.pid, self.m.native_cli_pids('codex', str(self.home)))

    def test_other_uid_entry_is_ignored(self):
        proc = self.stub_cli()
        self.guarded(proc.pid, {'exe', 'cmdline', 'comm', 'environ'}, uid=os.getuid() + 1)
        self.assertEqual(self.m.native_cli_pids('codex', str(self.home)), [])

    def test_codex_with_unreadable_environ_in_project_dir_holds(self):
        bindir = self.root / 'bin'; bindir.mkdir()
        exe = bindir / 'codex'
        exe.write_bytes(Path('/bin/sleep').read_bytes()); exe.chmod(0o755)
        project = self.root / 'some-project'; project.mkdir()
        proc = subprocess.Popen([str(exe), '30'], cwd=project, env={'CODEX_HOME': str(self.home)})
        self.addCleanup(proc.wait); self.addCleanup(proc.kill)
        time.sleep(0.2)
        self.guarded(proc.pid, {'environ'})
        self.assert_unverifiable()

    def test_exec_preflight_holds_on_unreadable_same_uid_entry(self):
        _, _, refresh = self.exec_gate()
        proc = subprocess.Popen(['sleep', '30']); self.addCleanup(proc.wait); self.addCleanup(proc.kill)
        time.sleep(0.2)
        self.guarded(proc.pid, {'exe', 'cmdline', 'comm', 'environ'})
        before = self.live.read_bytes()
        with self.assertRaises(self.m.AuthError) as exc:
            self.m._exec_gate('codex', True)
        self.assertEqual(exc.exception.details['reason'], 'native_cli_unverifiable')
        refresh.assert_not_called()
        self.assertEqual(self.live.read_bytes(), before)

if __name__ == '__main__': unittest.main()
