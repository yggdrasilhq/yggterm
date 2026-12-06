import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import shlex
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
            result = subprocess.run(['/bin/sh', '-c', command], text=True, capture_output=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(json.loads(result.stdout), args)
            self.assertIn(tmp, result.stderr)
            missing = fleet.remote_command(tmp + '/absent', [str(binpath)], False)
            result = subprocess.run(['/bin/sh', '-c', missing], text=True, capture_output=True)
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


if __name__ == '__main__':
    unittest.main()
