#!/usr/bin/env python3
"""Account failures must stop without changing the active account."""
import importlib.util
import os
from pathlib import Path
import subprocess
import tempfile
import types
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, ROOT / path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class NoAutomaticSwitch(unittest.TestCase):
    def test_composer_failure_never_runs_auth_or_retries(self):
        memory = load('memory_no_switch', 'ygg-memory.py')
        for error in ('usage limit reached', 'authentication failed'):
            with self.subTest(error=error), patch.dict(os.environ, {'YGG_DREAM_AUTH_ROTATE': '1', 'YGG_AUTH_RUNNER': '/example/fake-auth'}), \
                    patch.object(memory.subprocess, 'run', return_value=subprocess.CompletedProcess([], 1, '', error)) as run, \
                    patch.object(memory.os.path, 'exists', return_value=True):
                with self.assertRaisesRegex(SystemExit, error):
                    memory._codex_exec('codex', 'model', 'low', 'prompt')
                self.assertEqual(run.call_count, 1)

    def test_composer_records_limit_before_stopping(self):
        memory = load('memory_record_failure', 'ygg-memory.py')
        with patch.object(memory, '_composer_chain', return_value=[('codex', None)]), \
             patch.object(memory, '_composer_unhealthy', return_value=False), \
             patch.object(memory, '_codex_exec', side_effect=SystemExit('usage limit reached')), \
             patch.object(memory, '_composer_record_failure') as record:
            with self.assertRaisesRegex(SystemExit, 'usage limit reached'):
                memory._composer_exec('prompt', 'low', 'codex', 'model', root=Path('/example'))
            record.assert_called_once()

    def test_exec_reports_failure_without_fallback_or_spawn(self):
        auth = load('auth_no_switch', 'ygg-auth.py')
        args = types.SimpleNamespace(harness='codex', native_argv=['native'], preflight_only=False,
                                     typed_failure='rate_limited', event_id='event',
                                     observed_active_hash='digest', measure=False, json=False)
        with patch.object(auth, 'cmd_fallback', side_effect=AssertionError('switched')), \
             patch.object(auth, '_exec_spawn', side_effect=AssertionError('spawned')):
            with self.assertRaises(auth.AuthError) as error:
                auth.cmd_exec(args)
        self.assertEqual(error.exception.details['reason'], 'rate_limited')
        self.assertEqual(error.exception.details['event_id'], 'event')

    def test_obsolete_dropins_removed_even_without_unit_files(self):
        script = (ROOT / 'bootstrap.sh').read_text()
        start = script.index('    units_refreshed=0')
        end = script.index('    for unit in ', start)
        scratch = Path.home() / '.yggterm/scratchpad/no-switch-tests'
        scratch.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=scratch) as directory:
            home = Path(directory)
            unit_dir = home / '.config/systemd/user'
            for unit in ('yggterm-claude-autoswitch.service', 'yggterm-claude-autoswitch.timer'):
                dropin = unit_dir / (unit + '.d')
                dropin.mkdir(parents=True)
                (dropin / 'override.conf').write_text('[Service]\n')
            snippet = 'systemctl() { return 1; }\n' + script[start:end] + '\nprintf "%s" "$units_refreshed"'
            for expected in ('1', '0'):
                result = subprocess.run(['bash', '-c', snippet], env={**os.environ, 'HOME': str(home)},
                                        text=True, capture_output=True, check=True)
                self.assertEqual(result.stdout, expected)
            self.assertFalse(list(unit_dir.iterdir()))

    def test_skill_routes_limit_to_manual_placement(self):
        skill = (ROOT / 'SKILL.md').read_text()
        introduction = skill[skill.index('## 3f. ygg-auth'):skill.index('**Any host, any account.**')]
        self.assertIn('Account placement', introduction)
        self.assertNotIn('rotate to another account', introduction)


if __name__ == '__main__':
    unittest.main()
