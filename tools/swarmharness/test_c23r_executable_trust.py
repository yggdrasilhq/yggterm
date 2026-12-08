"""Executable trust: identity by device and inode alone is not trust.

The checks run through ``open_trusted_executable`` (owner, write bits, ancestry) and
the credential probe runs the verified descriptor. Fixtures are invented temp dirs."""
import inspect
import os
from pathlib import Path
import stat
import subprocess
import tempfile
import unittest
from unittest import mock

from . import composer_managed_assembly as cma
from . import composer_managed_entry as entry
from . import native_auth_observation as nao

SCRIPT = '#!/bin/sh\nprintf %s "{}"\n'


class _Base(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix='c23r-exe-'))
        self.addCleanup(self.cleanup)
        self.root.chmod(0o700)

    def cleanup(self):
        for path in sorted(self.root.rglob('*'), reverse=True):
            try:
                path.chmod(0o700)
            except OSError:
                pass
        subprocess.run(['rm', '-rf', str(self.root)], check=False)

    def exe(self, name='tool', mode=0o755, body='A', parent=None):
        directory = parent or self.root
        path = directory / name
        path.write_text(SCRIPT.format(body))
        path.chmod(mode)
        return str(path)


def refusal(path):
    return nao.executable_refusal(path)


class Refusals(_Base):
    def test_trusted_file_is_accepted(self):
        path = self.exe()
        self.assertIsNone(refusal(path))
        self.assertIsNotNone(nao.resolve_executable_identity(path))

    def test_group_writable_file_refused(self):
        self.assertEqual(refusal(self.exe(mode=0o775)), 'executable_writable')

    def test_world_writable_file_refused(self):
        self.assertEqual(refusal(self.exe(mode=0o757)), 'executable_writable')

    def test_group_writable_ancestor_refused(self):
        sub = self.root / 'bin'
        sub.mkdir()
        path = self.exe(parent=sub)
        sub.chmod(0o775)
        self.assertEqual(refusal(path), 'executable_ancestor_writable')

    def test_world_writable_distant_ancestor_refused(self):
        outer = self.root / 'outer'
        inner = outer / 'inner'
        inner.mkdir(parents=True)
        path = self.exe(parent=inner)
        outer.chmod(0o757)
        self.assertEqual(refusal(path), 'executable_ancestor_writable')

    def test_sticky_world_writable_ancestor_is_not_by_itself_refused(self):
        sub = self.root / 'shared'
        sub.mkdir()
        path = self.exe(parent=sub)
        sub.chmod(0o1777)
        self.assertIsNone(refusal(path))

    def test_untrusted_owner_refused(self):
        path = self.exe()
        real = os.geteuid()
        with mock.patch.object(nao.os, 'geteuid', return_value=real + 4242):
            self.assertIn(refusal(path), ('executable_owner_untrusted',
                                          'executable_ancestor_untrusted'))

    def test_not_executable_regular_absolute_symlink_refused(self):
        self.assertEqual(refusal(self.exe(mode=0o644)), 'executable_not_executable')
        self.assertEqual(refusal('tool'), 'executable_not_absolute')
        self.assertEqual(refusal(str(self.root / 'missing')), 'executable_unresolved')
        self.assertEqual(refusal(str(self.root)), 'executable_not_regular')

    def test_symlink_to_writable_target_refused(self):
        target = self.exe(name='real', mode=0o775)
        link = self.root / 'link'
        link.symlink_to(target)
        self.assertEqual(refusal(str(link)), 'executable_writable')


class EntryAndProducerUseTheSameCheck(_Base):
    def test_enrollment_identity_refuses_writable_file(self):
        good = self.exe(name='good')
        bad = self.exe(name='bad', mode=0o775)
        self.assertIsNotNone(entry._executable_identity(good))
        self.assertIsNone(entry._executable_identity(bad))

    def test_authorizer_refuses_writable_allowlisted_executable(self):
        bad = self.exe(name='bad', mode=0o775)
        policy = dict(allowed_executables=[bad])
        authorize = entry.build_policy_authorizer(policy, 'example')
        plan = dict(route=dict(harness='example'), argv=(bad,), env={}, cwd='/x',
                    job_id='j', attempt_id='a')
        self.assertFalse(authorize(plan, {}))
        os.chmod(bad, 0o755)
        self.assertTrue(authorize(plan, {}))

    def test_authorizer_refuses_writable_plan_executable(self):
        path = self.exe()
        st = os.stat(path)
        plan = dict(route=dict(harness='example'), argv=(path,), env={}, cwd='/x',
                    job_id='j', attempt_id='a', executable=[path, st.st_dev, st.st_ino])
        authorize = entry.build_policy_authorizer(dict(allowed_executables=[path]), 'example')
        self.assertTrue(authorize(plan, {}))
        os.chmod(path, 0o757)       # same device and inode, now others may write it
        self.assertFalse(authorize(plan, {}))

    def test_producer_identity_vanishes_when_file_becomes_writable(self):
        path = self.exe()
        self.assertIsNotNone(nao.resolve_executable_identity(path))
        os.chmod(path, 0o775)
        self.assertIsNone(nao.resolve_executable_identity(path))

    def test_identity_has_no_path_based_stat_fallback(self):
        # structural: the entry identity and the shared resolver stat nothing themselves
        for func in (entry._executable_identity, nao.resolve_executable_identity):
            source = inspect.getsource(func)
            self.assertNotIn('os.stat(', source)
            self.assertNotIn('os.path.isfile', source)


class ProbeRunsTheVerifiedDescriptor(_Base):
    def run_probe(self, path):
        return cma._cli_runner([path], {'PATH': '/usr/bin:/bin'})

    def test_probe_runs_trusted_executable(self):
        code, out = self.run_probe(self.exe(body='probe-a'))
        self.assertEqual((code, out), (0, b'probe-a'))

    def test_probe_refuses_writable_executable_and_never_runs_it(self):
        marker = self.root / 'ran'
        path = self.root / 'bad'
        path.write_text('#!/bin/sh\n: > %s\n' % marker)
        path.chmod(0o775)
        with self.assertRaises(OSError):
            self.run_probe(str(path))
        self.assertFalse(marker.exists())

    def test_swap_after_check_runs_the_checked_bytes(self):
        path = self.exe(body='checked')
        other = self.exe(name='other', body='swapped')
        real_run = subprocess.run
        swaps = []

        def swap_then_run(*args, **kwargs):
            # the path is replaced AFTER the trust check, BEFORE the exec
            os.replace(other, path)
            swaps.append(1)
            return real_run(*args, **kwargs)
        with mock.patch.object(cma.subprocess, 'run', swap_then_run):
            code, out = self.run_probe(path)
        self.assertEqual(swaps, [1])
        self.assertEqual(out, b'checked')

    def test_only_one_probe_launch_site_and_it_uses_the_descriptor(self):
        source = inspect.getsource(cma)
        self.assertEqual(source.count('subprocess.run('), 1)
        self.assertIn('executable=f"/proc/self/fd/{launch.exec_fd}"', source)


def setUpModule():
    from .test_scheduler_fixture import SchedulerFixture
    global _scheduler_fixture
    _scheduler_fixture = SchedulerFixture()


def tearDownModule():
    _scheduler_fixture.close()


if __name__ == '__main__':
    unittest.main()
