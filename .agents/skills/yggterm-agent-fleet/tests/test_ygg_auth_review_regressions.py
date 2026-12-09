#!/usr/bin/env python3
import importlib.util
import io
import json
import os
import types
import unittest
import contextlib
from unittest.mock import mock_open, patch

spec = importlib.util.spec_from_file_location('auth', os.path.join(os.path.dirname(__file__), '..', 'ygg-auth.py'))
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)


class ReviewRegressions(unittest.TestCase):
    def test_reset_at_only_countdown_reaches_human_output(self):
        now = 1735689600
        payload = {'rate_limit': {'primary_window': {'used_percent': 25, 'reset_at': now + 1020}}}
        from unittest.mock import MagicMock
        response = MagicMock()
        response.__enter__.return_value.read.return_value = json.dumps(payload).encode()
        with patch.object(m.urllib.request, 'urlopen', return_value=response), patch.object(m.time, 'time', return_value=now):
            snapshot = m.usage_snapshot({'access_token': 'example'})
        usage = m.usage_view(snapshot, with_banked=True)
        out = {'accounts': [{'slug': 'account-a', 'live': False, 'usage': usage}]}
        stream = io.StringIO()
        with patch.object(m, 'cmd_usage', return_value=out), patch.object(m.os, 'umask'), contextlib.redirect_stdout(stream):
            self.assertEqual(m.main(['usage', '--harness', 'codex']), 0)
        self.assertIn('resets in 17m', stream.getvalue())

    def test_unstamped_policy_does_not_read_bad_roster(self):
        with patch('builtins.open', mock_open(read_data='bad host')):
            with self.assertRaises(m.AuthError):
                m.load_fleet_hosts()
            self.assertEqual(m._router_policy_parse(m._router_policy_default()), m._router_policy_default())
            with self.assertRaises(m.AuthError):
                m._router_policy_parse({**m._router_policy_default(), 'updated_by': 'node-a'})

    def test_compact_iso_reset_dates(self):
        for value in ('20250101', '20250101T000000', '20250101T053000+0530'):
            self.assertEqual(m._parse_reset_epoch(value), 1735689600.0)
        self.assertEqual(m._parse_reset_epoch('1735689600.0'), 1735689600.0)

    def test_cached_derived_zero_without_raw_credits_is_unknown(self):
        view = m.usage_view({'ok': True, 'banked_reset_credits': 0}, with_banked=True)
        self.assertIsNone(view['banked_resets'])
        self.assertIsNone(view['banked_reset_credits'])

    def test_policy_peer_user_host_preserves_pin_and_disabled(self):
        doc = {'mode': 'pinned', 'pinned': 'account-a', 'disabled': ['account-b'],
               'updated_at': 1, 'updated_by': 'node-b'}
        with patch.object(m, 'HOSTNAME', 'node-a'), patch.object(m, 'load_fleet_hosts', return_value=['user@node-b']), \
             patch.object(m, 'read_json', return_value=doc):
            policy, invalid = m.load_router_policy()
        self.assertFalse(invalid)
        self.assertEqual(policy['pinned'], 'account-a')
        self.assertEqual(policy['disabled'], ['account-b'])

    def test_limit_and_countdown_survive_usage_and_human_output(self):
        snap = {'ok': True, 'limit_reached': True, 'primary': {'used_percent': 25, 'reset_in_minutes': 17}}
        usage = m.usage_view(snap, with_banked=True)
        self.assertIs(usage['limit_reached'], True)
        self.assertEqual(usage['five_hour']['reset_in_minutes'], 17)
        out = {'accounts': [{'slug': 'account-a', 'live': False, 'usage': usage}]}
        stream = io.StringIO()
        with patch.object(m, 'cmd_usage', return_value=out), patch.object(m.os, 'umask'), contextlib.redirect_stdout(stream):
            self.assertEqual(m.main(['usage', '--harness', 'codex']), 0)
        self.assertIn('LIMIT', stream.getvalue())
        self.assertIn('17m', stream.getvalue())
        self.assertNotIn('ok', stream.getvalue())

    def test_reset_normalization(self):
        epoch = 1735689600.0
        for value in (epoch, str(int(epoch)), epoch * 1000, str(int(epoch * 1000)),
                      '2025-01-01T00:00:00Z', '2025-01-01T05:30:00+05:30', '2025-01-01T00:00:00'):
            self.assertEqual(m._parse_reset_epoch(value), epoch)
        year_10000 = 2534023008 * 100
        for value in (True, 946684799, 4102444801, year_10000, str(year_10000), '9999-12-31T23:59:59Z'):
            self.assertIsNone(m._parse_reset_epoch(value))
        self.assertEqual(m._parse_reset_epoch(946684800), 946684800)
        self.assertEqual(m._parse_reset_epoch(4102444800), 4102444800)
    def test_legacy_window_spelling(self):
        epoch = 1735689600.0
        usage = m._normalize_usage_windows({'five_hour': {'reset_at': str(int(epoch))},
                                            'windows': [{'reset_at': epoch * 1000}]})
        for window in (usage['five_hour'], usage['windows'][0]):
            self.assertEqual(window['resets_at'], epoch)
            self.assertNotIn('reset_at', window)
    def test_board_rejects_year_10000(self):
        epoch = 1735689600.0
        row = {'harness': 'codex', 'slug': 'account-a', 'role': 'native', 'live': True,
               'usage': {'measured': True, 'observed_at': epoch,
                         'five_hour': {'used_percent': 25, 'resets_at': 2534023008 * 100}}}
        board = m.build_board_doc({'schema': m.ACCOUNTS_SCHEMA, 'accounts': [row]}, ('codex',), now=epoch)
        m.render_board(board, width=100, color=False, now=epoch)
        self.assertIsNone(board['harnesses'][0]['accounts'][0]['windows'][0]['resets_at'])

    def test_policy_author_is_roster_value(self):
        doc = {**m._router_policy_default(), 'updated_by': 'untrusted'}
        with patch.object(m, 'HOSTNAME', 'node-a'), patch.object(m, 'load_fleet_hosts', return_value=['node-b']):
            self.assertIsNone(m._router_policy_parse(doc))
            doc['updated_by'] = 'node-b'
            self.assertEqual(m._router_policy_parse(doc)['updated_by'], 'node-b')
            with patch.object(m, 'HOSTNAME', 'bad host'), patch.object(m, 'fleet_lock') as lock:
                with self.assertRaises(m.AuthError):
                    m.set_router_policy(mode='rotate')

    def test_blocking_login_never_posts_code(self):
        with patch.object(m, '_device_request', return_value={'device_auth_id': 'id', 'user_code': 'CODE-123', 'interval': 1}), \
             patch.object(m, '_device_poll_once', return_value={}), patch.object(m, '_device_exchange', return_value={}), \
             patch.object(m, 'identity_of', return_value={'slug': 'test'}), patch.object(m, '_device_store', return_value={}), \
             patch.object(m.subprocess, 'run') as run, patch('sys.stdout', new_callable=io.StringIO), patch('sys.stderr', new_callable=io.StringIO):
            m.device_login('codex', force=True)
            run.assert_not_called()

    def test_unknown_credit_and_plan(self):
        for raw in (None, {}, {'available_count': -1}, {'available_count': '2'}, {'available_count': True}):
            self.assertIsNone(m._credit_count(raw))
            v = m.usage_view({'ok': True, 'reset_credits': raw}, with_banked=True)
            self.assertIsNone(v['banked_resets'])
            self.assertIsNone(v['banked_reset_credits'])
        self.assertEqual(m._credit_count({'available_count': 0}), 0)
        self.assertIsNone(m.usage_view(None, with_banked=True)['banked_resets'])
        self.assertFalse(m._banked_view({'plan_type': 'unknown', 'reset_credits': {'available_count': 2}})['redeemable'])
        self.assertTrue(m._banked_view({'plan_type': 'plus', 'reset_credits': {'available_count': 2}})['redeemable'])

    def test_usage_projection_and_reset_validation(self):
        snap = {'ok': True, 'email': 'secret@example.test', 'plan_type': 'provider secret', 'reset_credits': {'note': 'secret'},
                'primary': {'used_percent': 5, 'reset_at': {'secret': 'bad'}}}
        args = types.SimpleNamespace(harness='codex', slug=None)
        with patch.object(m, 'stored_profiles', return_value=[{'slug': 'test', 'path': 'unused', 'expired': False}]), \
             patch.object(m, 'read_json', return_value={}), patch.object(m, 'usage_snapshot', return_value=snap), \
             patch.object(m.os.path, 'exists', return_value=False):
            result = m.cmd_usage(args)['accounts'][0]['usage']
        self.assertNotIn('secret', json.dumps(result))
        self.assertNotIn('plan_type', result)
        self.assertNotIn('reset_credits', result)
        self.assertIsNone(result['five_hour']['resets_at'])
        self.assertEqual(m._window_view({'used_percent': 1, 'reset_at': '2025-01-01T00:00:00Z'})['resets_at'], 1735689600.0)
        self.assertEqual(m._window_view({'used_percent': 1, 'reset_at': 1735689600})['resets_at'], 1735689600.0)
        for invalid in (True, float('inf'), 10**400, 'invalid', {'x': 1}):
            self.assertIsNone(m._window_view({'used_percent': 1, 'reset_at': invalid})['resets_at'])

    def test_observer_and_fleet_windows_are_epoch(self):
        with patch.object(m, 'observer_http', return_value=(200, {'groups': [{'buckets': [{'window': '5h', 'remainingFraction': .5, 'resetTime': '2025-01-01T00:00:00Z'}]}]})):
            usage = m._agy_fetch('test')
        self.assertEqual(usage['windows'][0]['resets_at'], 1735689600.0)
        row = {'harness': 'agy', 'slug': 'test', 'role': 'native', 'live': True, 'usage': {'measured': True, 'observed_at': 1, 'windows': [{'resets_at': '2025-01-01T00:00:00Z'}]}}
        with patch.object(m, '_self_bytes', return_value=b''), patch.object(m, 'local_accounts', return_value={'accounts': [row]}), patch.object(m, 'load_fleet_hosts', return_value=[]):
            out = m.fleet_accounts(('agy',), persist=False)
        self.assertEqual(out['accounts'][0]['usage']['windows'][0]['resets_at'], 1735689600.0)


if __name__ == '__main__':
    unittest.main()
