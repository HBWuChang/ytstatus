import base64
import importlib.util
import json
import time
import unittest
from pathlib import Path
from unittest.mock import patch

spec = importlib.util.spec_from_file_location('tracker', Path(__file__).resolve().parents[1] / 'plugins/youtrack-count.1m.py')
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)

RT_CONFIG = {
    'provider': 'plane',
    'base_url': 'https://rt.utui.cc',
    'workspace': 'mason',
    'state_names': ['Todo'],
    'project_ids': [],
    'expiration_field': 'Expiration time',
    'timezone': 'Asia/Shanghai',
    'auth_file': '/tmp/rt-auth.json',
    'meta_file': '/tmp/rt-meta-test.json',
}
META = {'session_id': 'sid', 'user_id': 'me', 'state_id_list': ['todo'],
        'identifiers': {'p': 'DE4'}, 'session_expires_at': time.time() + 3600}


def _varint(number):
    out = b''
    while True:
        chunk = number & 0x7F
        number >>= 7
        out += bytes([chunk | (0x80 if number else 0)])
        if not number:
            return out


def _migration_link(secret, algorithm=1, digits=1):
    entry = (b'\x0a' + _varint(len(secret)) + secret.encode()     # 1: secret
             + b'\x20' + _varint(algorithm)                       # 4: algorithm
             + b'\x28' + _varint(digits)                          # 5: digits
             + b'\x30' + _varint(2))                              # 6: type = totp
    payload = b'\x0a' + _varint(len(entry)) + entry
    return 'otpauth-migration://offline?data=' + base64.urlsafe_b64encode(payload).decode()


class TrackerTests(unittest.TestCase):
    def test_otp_code_rfc6238_vector(self):
        secret = 'GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ'
        self.assertEqual(m.otp_code(secret, now=59), '287082')

    def test_otp_parameters_formats(self):
        secret, algorithm, digits, period = m.otp_parameters('otpauth://totp/RT?secret=JBSWY3DPEHPK3PXP&digits=8&period=60')
        self.assertEqual((algorithm, digits, period), ('sha1', 8, 60))
        self.assertEqual(m.otp_parameters(_migration_link('JBSWY3DPEHPK3PXP'))[2:], (6, 30))
        with self.assertRaises(ValueError):
            m.otp_parameters('otpauth://totp/RT?secret=JBSWY3DPEHPK3PXP&digits=7')

    def test_form_parser_collects_hidden_fields(self):
        html = ('<form id="kc-form-login" action="/realms/ms/login-actions/authenticate?x=1">'
                '<input name="execution" value="abc"><input name="username" value="">'
                '<input type="checkbox" name="remember" value="1">'
                '<input type="checkbox" name="checked" value="1" checked>'
                '<input type="submit" name="login" value="Sign In"></form>')
        form = m.RtFormParser(html).forms['kc-form-login']
        self.assertEqual(form['action'], '/realms/ms/login-actions/authenticate?x=1')
        self.assertEqual(form['fields'], {'execution': 'abc', 'username': '', 'checked': '1'})

    def test_filters_cover_user_states_and_projects(self):
        config = dict(RT_CONFIG, project_ids=['p1', 'p2'])
        self.assertEqual(json.loads(m.rt_filters(config, META)), {'and': [
            {'assignee_id__in': 'me'}, {'state_id__in': 'todo'}, {'project_id__in': 'p1,p2'}]})

    def test_issue_rows_paginate_and_skip_noise(self):
        pages = [
            {'results': [{'id': '1'}, {'id': '2', 'is_draft': True}, {'id': '3', 'archived_at': 'x'}],
             'next_page_results': True, 'next_cursor': '100:1:0'},
            {'results': [{'id': '1'}, {'id': '4'}], 'next_page_results': False},
        ]
        seen = []

        def fake(config, meta, path, parameters=None):
            seen.append(dict(parameters))
            return pages.pop(0)

        with patch.object(m, 'rt_request', side_effect=fake):
            rows = m.rt_issue_rows(RT_CONFIG, META)
        self.assertEqual([row['id'] for row in rows], ['1', '4'])
        self.assertEqual(seen[0]['per_page'], 100)
        self.assertEqual(seen[1]['cursor'], '100:1:0')

    def test_project_rows_merge_and_reset_cursor(self):
        pages = [
            {'results': [{'id': 'a', 'due_at': None}],
             'next_page_results': True, 'next_cursor': '100:1:0'},
            {'results': [{'id': 'b', 'due_at': None}]},
            {'results': [{'id': 'c', 'due_at': None}]},
        ]
        seen = []

        def fake(config, meta, path, parameters):
            seen.append((path, dict(parameters)))
            return pages.pop(0)

        with patch.object(m, 'rt_request', side_effect=fake):
            rows = m.rt_project_issue_rows(RT_CONFIG, META)
        self.assertEqual([row['id'] for row in rows], ['a', 'b', 'c'])
        self.assertEqual([row['project_id'] for row in rows],
                         [m.RT_DUE_PROJECT_IDS[0]] * 2 + [m.RT_DUE_PROJECT_IDS[1]])
        self.assertEqual([params['cursor'] for _, params in seen],
                         ['100:0:0', '100:1:0', '100:0:0'])
        self.assertTrue(seen[2][0].endswith(f'/projects/{m.RT_DUE_PROJECT_IDS[1]}/issues/'))

    def test_repeated_cursor_fails(self):
        page = {'results': [{'id': '1'}], 'next_page_results': True, 'next_cursor': 'same'}
        with patch.object(m, 'rt_request', return_value=page):
            with self.assertRaises(ValueError):
                m.rt_issue_rows(RT_CONFIG, META)

    def test_meta_cache_honours_seven_day_ttl(self):
        meta = {'version': m.RT_META_VERSION, 'workspace': 'mason', 'state_names': ['Todo'],
                'session_id': 'sid', 'at': time.time()}
        with patch.object(m, 'rt_meta_path', return_value=Path('/tmp/rt-meta-test.json')):
            Path('/tmp/rt-meta-test.json').write_text(json.dumps(meta))
            self.assertEqual(m.read_rt_meta(RT_CONFIG)['session_id'], 'sid')
            Path('/tmp/rt-meta-test.json').write_text(json.dumps(dict(meta, at=time.time() - 8 * 86400)))
            self.assertIsNone(m.read_rt_meta(RT_CONFIG))

    def test_rebuild_meta_uses_login_and_known_states(self):
        def fake(config, meta, path, parameters=None):
            if path.endswith('/users/me/'):
                return {'id': 'me'}
            if path.endswith('/projects/'):
                return [{'id': 'p', 'identifier': 'DE4'}]
            return [{'id': 'todo', 'name': 'Todo'}, {'id': 'done', 'name': 'Done'}]

        with patch.object(m, 'rt_login', return_value={'session_id': 'sid', 'session_expires_at': 0}), \
                patch.object(m, 'load_rt_auth', return_value={'username': 'u', 'password': 'p', 'totp': 'JBSWY3DPEHPK3PXP'}), \
                patch.object(m, 'rt_request', side_effect=fake), \
                patch.object(m, 'save_rt_meta') as save:
            meta = m.rebuild_rt_meta(RT_CONFIG)
        self.assertEqual(meta['state_id_list'], ['todo'])
        self.assertEqual(meta['identifiers'], {'p': 'DE4'})
        save.assert_called_once()
        with patch.object(m, 'rt_login', return_value={'session_id': 's', 'session_expires_at': 0}), \
                patch.object(m, 'load_rt_auth', return_value={'username': 'u', 'password': 'p', 'totp': 'x'}), \
                patch.object(m, 'rt_request', side_effect=fake), \
                patch.object(m, 'save_rt_meta'):
            with self.assertRaises(ValueError):
                m.rebuild_rt_meta(dict(RT_CONFIG, state_names=['Missing']))

    def test_snapshot_reads_due_date_and_sorts(self):
        rows = [
            {'id': 'a', 'name': 'no exp', 'project_id': 'p', 'sequence_id': 2, 'due_at': None,
             'customproperty_eae923a5-714e-56a6-bcd9-e079260ff689': '2026-11-01T10:00:00Z'},
            {'id': 'b', 'name': 'later', 'project_id': 'p', 'sequence_id': 3,
             'due_at': '2026-11-20T10:00:00Z'},
            {'id': 'c', 'name': 'sooner', 'project_id': 'p', 'sequence_id': 1,
             'due_at': '2026-11-12T09:00:00Z'},
        ]
        config = dict(RT_CONFIG)
        with patch.object(m, 'rt_meta', return_value=META), patch.object(m, 'rt_project_issue_rows', return_value=rows):
            snapshot = m.fetch_plane_snapshot(config)
        self.assertEqual([issue['idReadable'] for issue in snapshot['issues']], ['DE4-1', 'DE4-3', 'DE4-2'])
        self.assertEqual(m.format_issue_expiration(config, snapshot['issues'][0]), '2026-11-12 17:00')
        self.assertEqual(m.format_issue_expiration(config, snapshot['issues'][-1]), '未设置截止日期')

    def test_expired_session_rebuilds_once(self):
        calls = []

        def fake_meta(config, force=False):
            calls.append(force)
            if not force:
                return dict(META, identifiers={})
            return META

        def fake_rows(config, meta):
            if not meta['identifiers']:
                raise m.RtSessionExpired('expired')
            return []

        with patch.object(m, 'rt_meta', side_effect=fake_meta), patch.object(m, 'rt_project_issue_rows', side_effect=fake_rows):
            m.fetch_plane_snapshot(dict(RT_CONFIG))
        self.assertEqual(calls, [False, True])

    def test_bad_due_date_value(self):
        for value in ('2026-11-20T10:00:00', '2026-02-30', 123):
            with self.subTest(value=value), self.assertRaises(ValueError):
                m.rt_due_at_ms(value)

    def test_youtrack_expiration_unchanged(self):
        self.assertEqual(m.issue_expiration({'expiration_field': 'Expiration time'},
            {'customFields': [{'name': 'Expiration time', 'value': 123}]}), 123)


if __name__ == '__main__':
    unittest.main()
