import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import shlex
import signal
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

SKILL = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SKILL))
import ygg_fleet_exec as fleet
import ygg_command_tree as tree

_INSPECT_SPEC = importlib.util.spec_from_file_location('ygg_inspect_under_test', SKILL / 'ygg-inspect.py')
ygg_inspect = importlib.util.module_from_spec(_INSPECT_SPEC)
_INSPECT_SPEC.loader.exec_module(ygg_inspect)


def _scratch_dir():
    base = Path(os.environ.get('YGG_TEST_SCRATCH') or (Path.home() / '.yggterm' / 'scratchpad' / 'fleet-exec-tests'))
    base.mkdir(parents=True, exist_ok=True)
    return str(base)


class FleetSentence(unittest.TestCase):
    def invoke(self, args, *, local_names=None, enrolled=None, aliases=None):
        out, err = io.StringIO(), io.StringIO()
        enrolled_map = enrolled if enrolled is not None else {}
        alias_set = aliases if aliases is not None else {'buildbox'}
        local_set = local_names if local_names is not None else {'localhost-test'}
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), \
             mock.patch.object(fleet, 'hosts', return_value=(Path('/unused'), enrolled_map)), \
             mock.patch.object(fleet, 'ssh_aliases', return_value=alias_set), \
             mock.patch.object(fleet, 'local_host_names', return_value=local_set):
            rc = fleet.main(args)
        return rc, out.getvalue(), err.getvalue()

    def test_refusal_and_grammar(self):
        for args in ([], ['buildbox'], ['pressure', 'claude'], ['buildbox', 'rm'], ['--bad', 'buildbox', 'claude']):
            self.assertEqual(self.invoke(args)[0], 2, args)
        rc, _, err = self.invoke(['buildbox', 'rm'])
        self.assertEqual(rc, 2)
        self.assertIn('ygg verbs:', err)
        self.assertIn('harnesses:', err)
        rc, _, err = self.invoke(['pressure', 'claude'])
        self.assertEqual(rc, 2)
        self.assertIn('collides', err)
        rc, _, err = self.invoke(['unknown-host', 'claude'], enrolled={'laptop': {}})
        self.assertEqual(rc, 2)
        self.assertIn('enrolled hosts: laptop', err)

    def test_inspect_routes_colliding_host_to_refusal_and_keeps_pressure(self):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), \
             mock.patch.object(fleet, 'hosts', return_value=(Path('/unused'), {})), \
             mock.patch.object(fleet, 'ssh_aliases', return_value={'buildbox'}):
            rc = ygg_inspect.main(['fleet', 'pressure', 'claude'])
        self.assertEqual(rc, 2)
        self.assertIn('collides', err.getvalue())

    def test_hostile_round_trip_through_remote_shell(self):
        with tempfile.TemporaryDirectory(dir=_scratch_dir()) as tmp:
            binpath = Path(tmp) / 'codex'
            binpath.write_text('#!/usr/bin/env python3\nimport json,sys\nprint(json.dumps(sys.argv[1:]))\n')
            binpath.chmod(0o755)
            args = ['a b', "a'b", '$(printf exploit)', 'x\ny', '--dash', '', '"q"']
            command = fleet.remote_command(tmp, [str(binpath), *args], False)
            result = subprocess.run(['/bin/sh', '-c', command], text=True, capture_output=True, timeout=10)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(json.loads(result.stdout), args)
            self.assertIn(tmp, result.stderr)
            missing = fleet.remote_command(tmp + '/absent', [str(binpath)], False)
            result = subprocess.run(['/bin/sh', '-c', missing], text=True, capture_output=True, timeout=10)
            self.assertIn('requested directory unavailable', result.stderr)

    def test_cwd_override_and_dry_run_json(self):
        with tempfile.TemporaryDirectory(dir=_scratch_dir()) as tmp:
            rc, out, _ = self.invoke(['--cwd', tmp, '--json', '--dry-run', 'buildbox', 'claude', '-p', 'a b'])
            self.assertEqual(rc, 0)
            argv = json.loads(out)
            self.assertEqual(argv[0], 'ssh')
            self.assertEqual(argv[-2], 'buildbox')
            inner = shlex.split(argv[-1])
            self.assertEqual(inner[4], tmp)
            self.assertEqual(inner[-3:], ['claude', '-p', 'a b'])

    def test_dry_run_and_fake_ssh_exit(self):
        rc, out, _ = self.invoke(['--dry-run', 'buildbox', 'claude', '-p', 'a b'])
        self.assertEqual(rc, 0)
        argv = shlex.split(out)
        self.assertEqual(argv[0], 'ssh')
        self.assertEqual(argv[-2], 'buildbox')
        self.assertEqual(shlex.split(argv[-1])[-2:], ['-p', 'a b'])
        with mock.patch.object(fleet.subprocess, 'call', return_value=42) as run:
            self.assertEqual(self.invoke(['buildbox', 'claude', '--help'])[0], 42)
            self.assertEqual(shlex.split(run.call_args.args[0][-1])[-1], '--help')

    def test_real_fake_ssh_on_path(self):
        with tempfile.TemporaryDirectory(dir=_scratch_dir()) as tmp:
            ssh = Path(tmp) / 'ssh'
            ssh.write_text('#!/bin/sh\nexit 37\n')
            ssh.chmod(0o755)
            with mock.patch.dict(os.environ, {'PATH': tmp + os.pathsep + os.environ['PATH']}):
                rc, _, _ = self.invoke(['buildbox', 'claude', '-p', 'hi'])
            self.assertEqual(rc, 37)

    def test_local_host_runs_without_ssh(self):
        rc, out, _ = self.invoke(['--dry-run', 'laptop', 'claude', '-p', 'a b'], local_names={'laptop'}, aliases=set())
        self.assertEqual(rc, 0)
        argv = shlex.split(out)
        self.assertEqual(argv[0], 'sh')
        self.assertNotIn('ssh', argv)
        with mock.patch.object(fleet.subprocess, 'call', return_value=0) as call_mock:
            rc, _, _ = self.invoke(['laptop', 'claude', '--version'], local_names={'laptop'}, aliases=set())
        self.assertEqual(rc, 0)
        self.assertEqual(call_mock.call_args.args[0][0], 'sh')

    def test_ygg_verb_recursion_guard_and_bootstrap(self):
        with mock.patch.dict(os.environ, {'YGG_REMOTE_HOP': '1'}):
            rc, _, err = self.invoke(['buildbox', 'dream', 'ls'])
        self.assertEqual(rc, 3)
        self.assertIn('nested remote invocation blocked', err)
        probe_miss = subprocess.CompletedProcess([], 127)
        install_ok = subprocess.CompletedProcess([], 0)
        with mock.patch.object(fleet.subprocess, 'run', side_effect=[probe_miss, install_ok]) as run_mock, \
             mock.patch.object(fleet.subprocess, 'call', return_value=0):
            rc, _, _ = self.invoke(['buildbox', 'dream', 'ls'])
        self.assertEqual(rc, 0)
        self.assertEqual(run_mock.call_count, 2)
        self.assertIn('ygg-disperse.py', run_mock.call_args_list[1].args[0][2])

    def test_tty(self):
        with mock.patch.object(fleet.sys.stdin, 'isatty', return_value=True), \
             mock.patch.object(fleet.sys.stdout, 'isatty', return_value=True):
            self.assertIn('-t', fleet.ssh_argv('buildbox', 'x', None, True))
        self.assertNotIn('-t', fleet.ssh_argv('buildbox', 'x', None, False))

    def test_help_and_completion(self):
        self.assertIn('ygg fleet buildbox dream ls', tree.help_text(()))
        self.assertIn('ygg fleet laptop claude', tree.help_text(('fleet',)))
        with mock.patch.object(fleet, 'hosts', return_value=(Path('/unused'), {'buildbox': {}})), \
             mock.patch.object(fleet, 'ssh_aliases', return_value=set()), \
             mock.patch.object(fleet, 'local_host_names', return_value={'laptop'}):
            self.assertIn('buildbox', tree.complete(['fleet', 'b']))
            self.assertIn('laptop', tree.complete(['fleet', 'l']))
            self.assertIn('claude', tree.complete(['fleet', 'buildbox', 'c']))
            self.assertIn('dream', tree.complete(['fleet', '--dry-run', 'buildbox', 'd']))

    def test_registry_and_alias_precede_local_and_no_synthetic_local_host(self):
        # SSH alias sharing local name must still route over SSH.
        rc, out, _ = self.invoke(['--dry-run', 'laptop', 'claude', '--version'],
                                 local_names={'laptop'}, aliases={'laptop'})
        self.assertEqual(rc, 0)
        self.assertEqual(shlex.split(out)[0], 'ssh')

        # Enrolled host sharing local name must still route over pinned SSH.
        fake_enr = mock.Mock(root=Path('/tmp/ygg'), alias='laptop', host='192.0.2.5',
                             login='operator', transport='ssh', pin={'algorithm': 'ssh-ed25519'})
        with mock.patch.object(fleet.v1, 'Enrollment', return_value=fake_enr), \
             mock.patch.object(fleet.v1, 'verify_ssh_config', return_value=Path('/tmp/ssh_cfg')), \
             mock.patch.object(fleet.v1, 'fleet_paths', return_value={'known_hosts': Path('/tmp/kh')}), \
             mock.patch.object(fleet.v1, 'build_pinned_ssh_argv',
                               return_value=['ssh', '-o', 'BatchMode=yes', 'operator@192.0.2.5', 'cmd']):
            rc, out, err = self.invoke(['--dry-run', 'laptop', 'claude', '--version'],
                                       local_names={'laptop'}, enrolled={'laptop': {}}, aliases=set())
        self.assertEqual(rc, 0, err)
        self.assertEqual(shlex.split(out)[0], 'ssh')

        # Invalid hostname must not synthesize 'local-host', and short-name split is not added.
        with mock.patch.object(fleet.socket, 'gethostname', return_value='bad_host!'), \
             mock.patch.object(fleet, 'hosts', return_value=(Path('/unused'), {})):
            names = fleet.local_host_names()
        self.assertNotIn('local-host', names)
        with mock.patch.object(fleet.socket, 'gethostname', return_value='laptop.example.com'), \
             mock.patch.object(fleet, 'hosts', return_value=(Path('/unused'), {})):
            names = fleet.local_host_names()
        self.assertIn('laptop.example.com', names)
        self.assertNotIn('laptop', names)

    def test_cwd_preserved_and_resolved_on_target(self):
        for raw_cwd in ('~/project', '/opt/link/../sub'):
            rc, out, _ = self.invoke(['--cwd', raw_cwd, '--json', '--dry-run', 'buildbox', 'claude'])
            self.assertEqual(rc, 0)
            inner = shlex.split(json.loads(out)[-1])
            self.assertEqual(inner[4], raw_cwd)

        with tempfile.TemporaryDirectory(dir=_scratch_dir()) as tmp:
            sub = Path(tmp) / 'sub dir'
            sub.mkdir()
            binpath = Path(tmp) / 'codex'
            binpath.write_text('#!/bin/sh\npwd\n')
            binpath.chmod(0o755)
            command = fleet.remote_command('~/sub dir', [str(binpath)], False)
            env = dict(os.environ, HOME=tmp)
            result = subprocess.run(['/bin/sh', '-c', command], text=True, capture_output=True, env=env, timeout=10)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout.strip(), str(sub))

            hostile = fleet.remote_command('~/$(printf exploit)', [str(binpath)], False)
            result = subprocess.run(['/bin/sh', '-c', hostile], text=True, capture_output=True, env=env, timeout=10)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn('requested directory unavailable', result.stderr)

            empty = fleet.remote_command('', [str(binpath)], False)
            result = subprocess.run(['/bin/sh', '-c', empty], text=True, capture_output=True,
                                    env=env, cwd=str(sub), timeout=10)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout.strip(), str(Path(tmp)))
            self.assertIn('requested directory unavailable', result.stderr)

            literal_user = Path(tmp) / '~root' / 'x'
            literal_user.mkdir(parents=True)
            tilde_user = fleet.remote_command('~root/x', [str(binpath)], False)
            result = subprocess.run(['/bin/sh', '-c', tilde_user], text=True, capture_output=True,
                                    env=env, cwd=tmp, timeout=10)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout.strip(), str(literal_user.resolve()))
            self.assertNotIn('requested directory unavailable', result.stderr)

    def test_ssh_alias_bootstrap_matching_local_hostname_uses_remote_ssh(self):
        import socket
        local_alias = socket.gethostname().split('.')[0].lower() or 'buildbox'
        with tempfile.TemporaryDirectory(dir=_scratch_dir()) as tmp:
            tmp_path = Path(tmp)
            home = tmp_path / 'home'
            home.mkdir()
            xdg_config = tmp_path / 'xdg_config'
            xdg_data = tmp_path / 'xdg_data'
            xdg_state = tmp_path / 'xdg_state'
            xdg_cache = tmp_path / 'xdg_cache'
            ygg_root = tmp_path / 'ygg_root'
            disperse_yggterm = tmp_path / 'disperse_yggterm'
            disperse_bin = tmp_path / 'disperse_bin'
            disperse_manifest = tmp_path / 'disperse_manifest' / 'manifest.json'
            disperse_localbin = tmp_path / 'disperse_localbin'

            log = tmp_path / 'ssh.log'
            ssh = tmp_path / 'ssh'
            ssh.write_text(
                '#!/usr/bin/env python3\n'
                'import json, os, sys\n'
                'args = sys.argv[1:]\n'
                'with open(os.environ["FAKE_SSH_LOG"], "a") as f:\n'
                '    f.write(json.dumps(args) + "\\n")\n'
                'joined = " ".join(args)\n'
                'if "command -v ygg" in joined:\n'
                '    sys.exit(127)\n'
                'if "finalize" in joined:\n'
                '    print("{}")\n'
                'sys.exit(0)\n'
            )
            ssh.chmod(0o755)
            scp = tmp_path / 'scp'
            scp.write_text(
                '#!/usr/bin/env python3\n'
                'import json, os, sys\n'
                'with open(os.environ["FAKE_SSH_LOG"], "a") as f:\n'
                '    f.write(json.dumps(["scp"] + sys.argv[1:]) + "\\n")\n'
                'sys.exit(0)\n'
            )
            scp.chmod(0o755)
            env = {
                'PATH': tmp + os.pathsep + os.environ['PATH'],
                'FAKE_SSH_LOG': str(log),
                'HOME': str(home),
                'XDG_CONFIG_HOME': str(xdg_config),
                'XDG_DATA_HOME': str(xdg_data),
                'XDG_STATE_HOME': str(xdg_state),
                'XDG_CACHE_HOME': str(xdg_cache),
                'YGG_ROOT': str(ygg_root),
                'YGG_DISPERSE': str(SKILL / 'ygg-disperse.py'),
                'YGG_DISPERSE_YGGTERM': str(disperse_yggterm),
                'YGG_DISPERSE_BIN': str(disperse_bin),
                'YGG_DISPERSE_MANIFEST': str(disperse_manifest),
                'YGG_DISPERSE_LOCALBIN': str(disperse_localbin),
            }
            with mock.patch.dict(os.environ, env):
                os.environ.pop('YGG_RELEASE_BUNDLE', None)
                rc, _, err = self.invoke([local_alias, 'dream', 'ls'],
                                         local_names={local_alias}, aliases={local_alias})
            self.assertEqual(rc, 0, err)
            calls = [json.loads(line) for line in log.read_text().splitlines()]
            # Expected SSH calls: 1) ygg probe, 2) tar upload, 3) finalize, 4) ygg dream ls.
            self.assertGreaterEqual(len(calls), 4, f'expected remote bootstrap over ssh, got: {calls}')
            self.assertTrue(any('tar' in ' '.join(c) for c in calls), calls)
            self.assertTrue(any('finalize' in ' '.join(c) for c in calls), calls)
            # Remote route must not install anything locally.
            self.assertEqual(list(home.iterdir()), [])
            for local_path in (disperse_yggterm, disperse_bin, disperse_manifest,
                               disperse_localbin, xdg_config, xdg_data, xdg_state,
                               xdg_cache, ygg_root):
                self.assertFalse(local_path.exists(), f'unexpected local install artifact: {local_path}')

    def test_signal_exit_mapped_to_128_plus_signal_local_and_ssh(self):
        with tempfile.TemporaryDirectory(dir=_scratch_dir()) as tmp:
            # Fake sh first on PATH so `sh -lc ... claude` never resets PATH or launches real claude.
            sh = Path(tmp) / 'sh'
            sh.write_text('#!/bin/sh\nkill -TERM $$\n')
            sh.chmod(0o755)
            ssh = Path(tmp) / 'ssh'
            ssh.write_text('#!/bin/sh\nkill -TERM $$\n')
            ssh.chmod(0o755)
            with mock.patch.dict(os.environ, {'PATH': tmp + os.pathsep + os.environ['PATH']}):
                rc_local, _, _ = self.invoke(['laptop', 'claude'], local_names={'laptop'}, aliases=set())
                rc_ssh, _, _ = self.invoke(['buildbox', 'claude'], local_names=set(), aliases={'buildbox'})
            self.assertEqual(rc_local, 128 + signal.SIGTERM)
            self.assertEqual(rc_ssh, 128 + signal.SIGTERM)


if __name__ == '__main__':
    unittest.main()
