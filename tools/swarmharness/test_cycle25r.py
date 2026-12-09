"""Cycle 25 part R: executable chain checking, pending capture seals, retained
reservation bindings and preserved authority startup codes.

Every case failed on the pre-fix tree (the failing line is recorded in the report).
Fixtures are invented temp directories and invented stores."""
import json
import multiprocessing
import os
from pathlib import Path
import shutil
import stat
import sys
import tempfile
import unittest
from unittest import mock

from . import broker_worker_adapter as adapter
from . import composer_managed_assembly as cma
from . import composer_managed_entry as entry
from . import composer_review as cr
from . import native_auth_observation as nao
from . import test_broker_worker_adapter as tbw
from .auth_lease_authority import LeaseAuthorityUnavailable
from .auth_run_lease import LeaseState
from .dispatch_testkit import eio as _eio
from .dispatch_testkit import TempRootCase, silence_inherited_tests

SHELL = shutil.which('sh') and os.path.realpath(shutil.which('sh'))


class _Base(TempRootCase):
    root_prefix = 'c25r-'

    def program(self, name, text=None, mode=0o755):
        """A native interpreter (a copy of the shell) or a script."""
        path = self.root / name
        if text is None:
            shutil.copy(SHELL, path)
        else:
            path.write_text(text)
        path.chmod(mode)
        return str(path)


# --------------------------------------------------------------------------- item 7

class InterpreterChainIsChecked(_Base):
    def test_untrusted_interpreter_refused(self):
        interpreter = self.program('interp', mode=0o775)
        script = self.program('tool', f'#!{interpreter}\n:\n')
        self.assertEqual(nao.executable_refusal(script), 'executable_writable')
        self.assertIsNone(nao.resolve_executable_identity(script))

    def test_interpreter_in_a_writable_directory_refused(self):
        sub = self.root / 'bin'
        sub.mkdir(mode=0o775)
        sub.chmod(0o775)
        interpreter = sub / 'interp'
        shutil.copy(SHELL, interpreter)
        interpreter.chmod(0o755)
        script = self.program('tool', f'#!{interpreter}\n:\n')
        self.assertEqual(nao.executable_refusal(script), 'executable_ancestor_writable')

    def test_relative_interpreter_refused(self):
        script = self.program('tool', '#!sh\n:\n')
        self.assertEqual(nao.executable_refusal(script), 'shebang_unbindable')

    def test_missing_interpreter_refused(self):
        script = self.program('tool', f'#!{self.root}/absent\n:\n')
        self.assertEqual(nao.executable_refusal(script), 'executable_unresolved')

    def test_env_style_with_unresolvable_lookup_refused(self):
        script = self.program('tool', '#!/usr/bin/env c25r-no-such-program\n:\n')
        self.assertEqual(nao.executable_refusal(script), 'shebang_env_unresolved')

    def test_env_lookup_error_is_refused_not_raised(self):
        script = self.program('tool', '#!/usr/bin/env sh\n:\n')
        with mock.patch.object(nao, '_strict_lexists', side_effect=_eio()):
            self.assertEqual(nao.executable_refusal(script), 'shebang_env_unresolved')

    def test_env_style_options_refused(self):
        script = self.program('tool', '#!/usr/bin/env -S sh -e\n:\n')
        self.assertEqual(nao.executable_refusal(script), 'shebang_env_unresolved')

    def test_env_style_is_resolved_and_the_program_is_verified(self):
        script = self.program('tool', '#!/usr/bin/env sh\nprintf resolved\n')
        self.assertIsNone(nao.executable_refusal(script))
        self.assertEqual(nao.resolve_executable_identity(script)['path'], os.path.realpath(script))
        self.assertEqual(cma._cli_runner([script], {'PATH': '/usr/bin:/bin'}), (0, b'resolved'))

    def test_depth_is_bounded(self):
        interpreter = self.program('interp')
        previous = interpreter
        for index in range(nao._SHEBANG_MAX_DEPTH + 2):
            previous = self.program(f'hop{index}', f'#!{previous}\n:\n')
        self.assertEqual(nao.executable_refusal(previous), 'shebang_depth')

    def test_overlong_shebang_refused(self):
        script = self.program('tool', '#!/' + 'a' * 400 + '\n:\n')
        self.assertEqual(nao.executable_refusal(script), 'shebang_unbindable')

class CredentialProbeChecksTheChain(_Base):
    def test_probe_refuses_an_unbindable_chain(self):
        script = self.program('tool', '#!/usr/bin/env c25r-no-such-program\n:\n')
        with self.assertRaises(OSError) as refused:
            cma._cli_runner([script], {'PATH': '/usr/bin:/bin'})
        self.assertEqual(str(refused.exception), 'shebang_env_unresolved')

    def test_probe_passes_arguments_to_the_script(self):
        script = self.program('tool', '#!/bin/sh\nprintf "%s" "$1"\n')
        self.assertEqual(cma._cli_runner([script, 'x1'], {'PATH': '/usr/bin:/bin'}), (0, b'x1'))


class BrokerRefusesAnUnbindableChain(tbw.DispatchTests):
    """The review launch: the dispatch plan refuses a command whose interpreter chain
    cannot be bound, before anything is journaled."""

    def test_unbindable_chain_is_a_pre_effect_refusal(self):
        root = Path(tempfile.mkdtemp(prefix='c25r-bw-'))
        self.addCleanup(shutil.rmtree, root, True)
        root.chmod(0o700)
        script = root / 'tool'
        script.write_text('#!/usr/bin/env c25r-no-such-program\n:\n')
        script.chmod(0o755)
        with self.assertRaises(adapter.Hold) as held:
            self.dispatch(command=[str(script)])
        self.assertEqual(held.exception.code, 'invalid_dispatch_input')
        self.assertEqual(held.exception.detail.get('field'), 'command')
        self.assertFalse((self.controller / 'ops' / self.options['operation_id']).exists())

    def test_untrusted_interpreter_is_a_pre_effect_refusal(self):
        root = Path(tempfile.mkdtemp(prefix='c25r-bw-'))
        self.addCleanup(shutil.rmtree, root, True)
        root.chmod(0o700)
        interpreter = root / 'interp'
        shutil.copy(SHELL, interpreter)
        interpreter.chmod(0o777)
        script = root / 'tool'
        script.write_text(f'#!{interpreter}\n:\n')
        script.chmod(0o755)
        with self.assertRaises(adapter.Hold) as held:
            self.dispatch(command=[str(script)])
        self.assertEqual(held.exception.code, 'invalid_dispatch_input')


silence_inherited_tests(BrokerRefusesAnUnbindableChain)


# ------------------------------------------------------------------ items 11 / 12


class _Fixture(tbw.DispatchTests):
    pass

silence_inherited_tests(_Fixture)


class PendingSealIsFinishedByRecovery(_Fixture):
    def journal(self):
        return adapter.Journal(self.controller / 'ops' / self.options['operation_id']
                               / 'journal.jsonl')

    def unavailable_live_seal(self):
        """Dispatch with every live seal read failing, then the files become readable."""
        real = adapter._stream_record
        state = {'calls': 0}

        def flaky(path, *a, **k):
            state['calls'] += 1
            if state['calls'] <= adapter._SEAL_READ_ATTEMPTS:
                raise _eio()
            return real(path, *a, **k)
        with mock.patch.object(adapter, '_stream_record', flaky), \
                mock.patch.object(adapter.time, 'sleep', lambda _s: None):
            with self.assertRaises(adapter.Hold) as held:
                self.dispatch()
        return held.exception

    def test_unreadable_capture_is_journaled_pending_not_settled(self):
        held = self.unavailable_live_seal()
        self.assertEqual(held.code, 'evidence_unavailable')
        exited = self.journal().last('child_exited')
        self.assertIsNone(exited['capture_seal'])
        self.assertEqual(set(exited['capture_pending']), {'stdout', 'stderr'})
        self.assertIsNone(self.journal().last('outcome'))
        self.assertNotIn('reaped_exit', self.store.get().state['attempt'])

    def test_recovery_finishes_sealing_the_same_exit(self):
        self.unavailable_live_seal()
        pending = self.journal().last('child_exited')
        outcome = self.dispatcher.recover(self.options['operation_id'], store=self.store)
        self.assertEqual(outcome.result_status, 'ok')
        sealed = self.journal().last('child_exited')
        self.assertEqual(sealed['capture_seal'], pending['capture_pending'])
        self.assertEqual((sealed['exit'], sealed['child']), (pending['exit'], pending['child']))
        receipt = self.store.get().state['attempt']['reaped_exit']
        self.assertEqual(receipt['child_exit_sha256'], adapter._sha(adapter.jobs._bytes(sealed)))
        self.assertEqual(receipt['stdout_sha256'], sealed['capture_seal']['stdout']['sha256'])

    def test_recovery_with_the_files_still_unreadable_appends_nothing(self):
        self.unavailable_live_seal()
        before = len(self.journal().read())
        with mock.patch.object(adapter, '_stream_record', side_effect=_eio()):
            with self.assertRaises(adapter.Hold) as held:
                self.dispatcher.recover(self.options['operation_id'], store=self.store)
        self.assertEqual(held.exception.code, 'evidence_unavailable')
        self.assertEqual(len(self.journal().read()), before)
        self.assertIsNone(self.journal().last('outcome'))
        # and a later tick still finishes it
        self.assertEqual(self.dispatcher.recover(self.options['operation_id'],
                                                 store=self.store).result_status, 'ok')

    def test_replaced_capture_is_a_confirmed_mismatch(self):
        self.unavailable_live_seal()
        started = self.journal().last('child_started')
        (Path(started['broker_evidence']) / 'stdout').write_bytes(b'replaced after the exit')
        outcome = self.dispatcher.recover(self.options['operation_id'], store=self.store)
        self.assertNotEqual(outcome.result_status, 'ok')
        self.assertIn('capture_seal_mismatch', outcome.reasons)
        self.assertNotIn('reaped_exit', self.store.get().state['attempt'])

    def test_crash_between_the_seal_and_the_receipt_is_finished(self):
        self.unavailable_live_seal()
        # the seal row is journaled but the store receipt write is lost
        with mock.patch.object(adapter.Dispatcher, '_store_record_exit',
                               side_effect=adapter.Hold('exit_receipt_unrecorded')):
            with self.assertRaises(adapter.Hold):
                self.dispatcher.recover(self.options['operation_id'], store=self.store)
        self.assertIsNotNone(self.journal().last('child_exited')['capture_seal'])
        self.assertIsNone(self.journal().last('outcome'))
        outcome = self.dispatcher.recover(self.options['operation_id'], store=self.store)
        self.assertEqual(outcome.result_status, 'ok')
        self.assertIn('reaped_exit', self.store.get().state['attempt'])

    def test_a_tampered_read_is_still_capture_unreadable(self):
        real = adapter._stream_record

        def tamper(path, *a, **k):
            if path.name == 'stdout':
                path.write_bytes(b'replaced-bytes\n')
            return real(path, *a, **k)
        with mock.patch.object(adapter, '_stream_record', tamper):
            with self.assertRaises(adapter.Hold) as held:
                self.dispatch(command=[sys.executable, '-c', 'print("original")'])
        self.assertEqual(held.exception.code, 'capture_unreadable')
        self.assertNotIn('capture_pending', self.journal().last('child_exited'))


# ------------------------------------------------------------------------ item 13

class _Receipt:
    def __init__(self, ok=False, cancelled=False):
        self.ok, self.cancelled = ok, cancelled


class _Lease:
    def __init__(self, attempt_id, state):
        self.attempt_id, self.state = attempt_id, state


class _Store:
    def __init__(self, release=None, lease=None, release_raises=False, get_raises=False):
        self._release, self._lease = release, lease
        self._release_raises, self._get_raises = release_raises, get_raises
        self.released = []

    def release(self, attempt_id):
        self.released.append(attempt_id)
        if self._release_raises:
            raise LeaseAuthorityUnavailable('timeout')
        return self._release

    def get_lease(self, attempt_id):
        if self._get_raises:
            raise LeaseAuthorityUnavailable('timeout')
        return self._lease


class RetainedBindingUntilSettled(unittest.TestCase):
    """``_reservation_settled`` is the only gate between a committed-but-refused
    reservation and the typed hold that clears its binding."""

    def owner(self, store):
        owner_class = next(value for value in vars(cma).values()
                           if isinstance(value, type) and '_reservation_settled' in vars(value))
        owner = object.__new__(owner_class)
        owner._lease_store = store
        return owner

    def test_accepted_release_settles(self):
        self.assertTrue(self.owner(_Store(_Receipt(ok=True)))._reservation_settled('x'))

    def test_acknowledged_cancellation_settles(self):
        self.assertTrue(self.owner(_Store(_Receipt(cancelled=True)))._reservation_settled('x'))

    def test_a_refused_release_with_a_live_lease_does_not_settle(self):
        store = _Store(_Receipt(), _Lease('x', LeaseState.RESERVED))
        self.assertFalse(self.owner(store)._reservation_settled('x'))

    def test_a_refused_release_with_an_expired_lease_settles(self):
        store = _Store(_Receipt(), _Lease('x', LeaseState.EXPIRED))
        self.assertTrue(self.owner(store)._reservation_settled('x'))

    def test_an_outage_does_not_settle(self):
        store = _Store(release_raises=True, get_raises=True)
        self.assertFalse(self.owner(store)._reservation_settled('x'))

    def test_a_lease_of_another_attempt_does_not_settle(self):
        store = _Store(_Receipt(), _Lease('y', LeaseState.EXPIRED))
        self.assertFalse(self.owner(store)._reservation_settled('x'))


# ------------------------------------------------------------------------ item 14

class StartupCodesArePreserved(unittest.TestCase):
    def test_allowlisted_startup_code_is_kept(self):
        for code in ('authority_unenrolled', 'authority_uninitialized'):
            self.assertEqual(cma.authority_hold_reason(LeaseAuthorityUnavailable(code)), code)

    def test_every_other_answer_stays_generic(self):
        for detail in ('transport', 'timeout', 'authority_busy', 'ledger_mismatch', '', 'x' * 500,
                       'authority_unenrolled\nextra text'):
            self.assertEqual(cma.authority_hold_reason(LeaseAuthorityUnavailable(detail)),
                             'lease_authority_unavailable')
        self.assertEqual(cma.authority_hold_reason(RuntimeError('authority_unenrolled')),
                         'lease_authority_unavailable')

    def test_open_remote_authority_carries_the_code(self):
        class Dead:
            authority_path = 'x'

            def __init__(self, *a, **k):
                pass

            def verify_authority(self):
                raise LeaseAuthorityUnavailable('authority_unenrolled')
        endpoint = mock.Mock(authority_id='a', db_identity=(1, 2))
        with mock.patch.object(entry, 'RemoteLeaseStore', Dead):
            with self.assertRaises(entry._Untrusted) as refused:
                entry._open_remote_authority(mock.Mock(controller_id='c'), endpoint, lambda _e: object())
        self.assertEqual(refused.exception.reason, 'authority_unenrolled')

    def test_scheduler_hold_output_carries_the_code(self):
        # the scheduler prints reasons that are members of its fixed allowlist
        self.assertLessEqual(cma.AUTHORITY_STARTUP_CODES, cr._FIXED_HOLD_REASONS)
        for code in sorted(cma.AUTHORITY_STARTUP_CODES):
            runner = entry._hold('managed_not_enrolled', code)
            with self.assertRaises(cr.ManagedHold) as hold:
                runner(object())
            self.assertEqual(hold.exception.detail['reason'], code)

    def test_prepare_time_authority_failure_keeps_the_code(self):
        class Sink:
            def mint_attempt(self):
                raise LeaseAuthorityUnavailable('authority_uninitialized')
        holder = object.__new__(next(value for value in vars(cma).values()
                                     if isinstance(value, type) and '_prepare' in vars(value)))
        holder._lease_store = Sink()
        with mock.patch.object(type(holder), '_prepare', lambda self, request: (_ for _ in ()).throw(
                LeaseAuthorityUnavailable('authority_unenrolled'))):
            with self.assertRaises(cr.ManagedHold) as hold:
                holder(object())
        self.assertEqual(hold.exception.detail['reason'], 'authority_unenrolled')


def setUpModule():
    from .test_scheduler_fixture import SchedulerFixture
    global _scheduler_fixture
    _scheduler_fixture = SchedulerFixture()


def tearDownModule():
    _scheduler_fixture.close()


if __name__ == '__main__':
    unittest.main()
