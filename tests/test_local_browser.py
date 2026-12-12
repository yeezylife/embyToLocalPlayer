import io
import json
import os
import sys
import tempfile
import time
import unittest
import urllib.error
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from utils import local_browser as lb  # noqa: E402
from utils import players as players_module  # noqa: E402


def http_error(code):
    return urllib.error.HTTPError('http://x', code, 'err', {}, io.BytesIO(b''))


class FakeResponse:
    def __init__(self, payload=b'\xff\xd8img', content_type='image/jpeg'):
        self._payload = payload
        self.headers = {'Content-Type': content_type}

    def read(self, size=-1):
        return self._payload if size < 0 else self._payload[:size]

    def close(self):
        pass


class FakeTransport:
    """Records every call; routes by URL substring."""

    def __init__(self):
        self.calls = []
        self.token = 'token-1'
        self.expired_tokens = set()
        self.password = 'secret-pw'
        self.image_payload = b'\xff\xd8poster'

    def __call__(self, url, params=None, _json=None, headers=None,
                 get_json=False, res_only=False, timeout=15, retry=2,
                 method=None):
        self.calls.append({'url': url, 'params': params, 'json': _json,
                           'headers': headers or {}, 'method': method,
                           'get_json': get_json})
        if 'System/Info/Public' in url:
            return {'Id': 'srv1', 'ServerName': 'MyEmby', 'Version': '4.8'}
        if 'AuthenticateByName' in url:
            if (_json or {}).get('Pw') != self.password:
                raise http_error(401)
            return {'AccessToken': self.token,
                    'User': {'Id': 'user1', 'Name': 'Alice'}}
        token = (headers or {}).get('X-Emby-Token')
        if token in self.expired_tokens:
            raise http_error(401)
        if 'PlayedItems' in url:
            return {'Played': method == 'POST'}
        if '/Images/' in url:
            return FakeResponse(self.image_payload)
        if 'PlaybackInfo' in url:
            return {'MediaSources': [{'Id': 'ms1', 'Path': '/m/ep1.mkv'}],
                    'PlaySessionId': 'ps1'}
        if '/Episodes' in url:
            return {'Items': [{'Id': 'ep1'}, {'Id': 'ep2'}]}
        if (params or {}).get('SearchTerm'):
            if 'bad.example' in url:
                raise http_error(500)
            host = url.split('/')[2]
            return {'Items': [{'Id': f'item-{host}', 'Name': 'Found',
                               'Type': 'Movie'}],
                    'TotalRecordCount': 1}
        if '/Views' in url:
            return {'Items': [{'Id': 'lib1', 'Name': 'Movies'}]}
        if '/Items/' in url:
            return {'Id': 'ep1', 'SeriesId': 'show1', 'SeasonId': 'season1',
                    'UserData': {'PlaybackPositionTicks': 600000000}}
        return {'Items': []}

    def urls(self, needle):
        return [c for c in self.calls if needle in c['url']]


class LocalBrowserTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = lb.SessionStore(
            path=os.path.join(self.tmp.name, 'session.json'))
        self.transport = FakeTransport()
        self.client = lb.EmbyClient(
            self.store, transport=self.transport,
            cache_root=os.path.join(self.tmp.name, 'cache'),
            image_cache_days=30, api_cache_days=180)

    def login(self, server='https://emby.example.com:8096'):
        return self.client.login(server, 'alice', 'secret-pw')


class NormalizeUrlTest(unittest.TestCase):
    def test_variants(self):
        cases = {
            'emby.example.com': 'https://emby.example.com',
            'emby.example.com:8096': 'http://emby.example.com:8096',
            '192.168.1.10:8096': 'http://192.168.1.10:8096',
            'https://h.example.com/web/index.html#!/home':
                'https://h.example.com',
            'https://h.example.com/emby/': 'https://h.example.com',
            'https://h.example.com/base/emby': 'https://h.example.com/base',
            'http://localhost:8096': 'http://localhost:8096',
        }
        for text, expected in cases.items():
            self.assertEqual(lb.normalize_server_url(text), expected, text)

    def test_rejects_credentials_and_spaces(self):
        for text in ('https://user:pw@h.example.com', 'h example.com', '',
                     'ftp://h.example.com'):
            with self.assertRaises(ValueError, msg=text):
                lb.normalize_server_url(text)


class LoginTest(LocalBrowserTestBase):
    def test_login_persists_password_and_token_but_never_exposes_them(self):
        state = self.login()
        entry = self.store.entry('https://emby.example.com:8096')
        self.assertEqual(entry['password'], 'secret-pw')
        self.assertEqual(entry['token'], 'token-1')
        blob = json.dumps(state)
        self.assertNotIn('secret-pw', blob)
        self.assertNotIn('token-1', blob)
        self.assertTrue(state['logged_in'])
        self.assertEqual(state['name'], 'MyEmby')
        self.assertNotIn('Alice', blob)

    def test_own_identity_headers(self):
        self.login()
        self.client.views()
        headers = self.transport.urls('/Views')[0]['headers']
        self.assertEqual(headers['User-Agent'],
                         'Tsukimi/26.11.1 - linux')
        auth = headers['X-Emby-authorization']
        self.assertTrue(auth.startswith('Emby Client=Tsukimi,Device='))
        self.assertIn(',Version=26.11.1,UserId=user1', auth)
        from utils.configs import wire_device_id
        self.assertIn(f'DeviceId={wire_device_id(self.store.device_id)}',
                      auth)
        self.assertNotIn('Authorization', headers)
        self.assertEqual(headers['X-Emby-Token'], 'token-1')

    def test_multi_server_switch_and_remove(self):
        self.login()
        self.login('https://other.example.com')
        state = self.store.public_state()
        self.assertEqual(len(state['servers']), 2)
        self.assertEqual(state['server'], 'https://other.example.com')
        self.client.store.switch('https://emby.example.com:8096')
        self.assertEqual(self.store.public_state()['server'],
                         'https://emby.example.com:8096')
        self.store.remove('https://emby.example.com:8096')
        self.assertEqual(self.store.public_state()['server'],
                         'https://other.example.com')
        with self.assertRaises(lb.LocalBrowserError):
            self.store.switch('https://missing.example.com')

    def test_expired_token_relogs_in_with_saved_password(self):
        self.login()
        self.transport.expired_tokens = {'token-1'}
        self.transport.token = 'token-2'
        result = self.client.views()
        self.assertEqual(result['items'][0]['Name'], 'Movies')
        auth_calls = self.transport.urls('AuthenticateByName')
        self.assertEqual(len(auth_calls), 2)  # initial + re-login
        self.assertEqual(auth_calls[-1]['json'],
                         {'Username': 'alice', 'Pw': 'secret-pw'})
        entry = self.store.entry('https://emby.example.com:8096')
        self.assertEqual(entry['token'], 'token-2')
        self.assertEqual(entry['password'], 'secret-pw')
        self.assertEqual(entry['server_name'], 'MyEmby')

    def test_changed_password_surfaces_login_error(self):
        self.login()
        self.transport.expired_tokens = {'token-1'}
        self.transport.password = 'new-pw'
        with self.assertRaises(lb.LocalBrowserError) as ctx:
            self.client.views()
        self.assertEqual(ctx.exception.status, 401)
        self.assertIn('用户名或密码不对', str(ctx.exception))


class ImageCacheTest(LocalBrowserTestBase):
    def test_second_fetch_served_from_disk(self):
        self.login()
        first, ctype = self.client.image('ep1', 'Primary', 'tag1')
        self.assertEqual((first, ctype), (b'\xff\xd8poster', 'image/jpeg'))
        self.transport.image_payload = b'changed'
        second, _ = self.client.image('ep1', 'Primary', 'tag1')
        self.assertEqual(second, b'\xff\xd8poster')
        self.assertEqual(len(self.transport.urls('/Images/')), 1)

    def test_expired_cache_refetched(self):
        self.login()
        self.client.image('ep1', 'Primary', 'tag1')
        for name in os.listdir(self.client.cache_dir):
            path = os.path.join(self.client.cache_dir, name)
            old = time.time() - 31 * 86400
            os.utime(path, (old, old))
        self.transport.image_payload = b'\xff\xd8new'
        payload, _ = self.client.image('ep1', 'Primary', 'tag1')
        self.assertEqual(payload, b'\xff\xd8new')
        self.assertEqual(len(self.transport.urls('/Images/')), 2)

    def test_cache_disabled_at_zero_days(self):
        self.login()
        self.client.image_cache_days = 0
        self.client.cache_days = 0
        self.client.image('ep1', 'Primary', 'tag1')
        self.client.image('ep1', 'Primary', 'tag1')
        self.assertEqual(len(self.transport.urls('/Images/')), 2)

    def test_cache_key_separates_servers(self):
        self.login()
        self.client.image('ep1', 'Primary', 'tag1')
        self.login('https://other.example.com')
        self.transport.image_payload = b'\xff\xd8other'
        payload, _ = self.client.image('ep1', 'Primary', 'tag1')
        self.assertEqual(payload, b'\xff\xd8other')


class PlayPayloadTest(LocalBrowserTestBase):
    def test_payload_uses_own_device_and_user_agent(self):
        self.login()
        payload = self.client.build_play_payload('ep1')
        from utils.configs import wire_device_id
        self.assertIn(
            f"X-Emby-Device-Id={wire_device_id(self.store.device_id)}",
            payload['playbackUrl'])
        self.assertIn('X-Emby-Token=token-1', payload['playbackUrl'])
        self.assertEqual(payload['extraData']['userAgent'],
                         'Tsukimi/26.11.1 - linux')
        self.assertEqual(len(payload['extraData']['episodesInfo']), 2)
        # Resume position from the item is carried through.
        self.assertIn('StartTimeTicks=600000000', payload['playbackUrl'])


class LocalRequestGuardTest(unittest.TestCase):
    def test_loopback_ok(self):
        self.assertTrue(lb.is_local_request('127.0.0.1', '127.0.0.1:58000'))
        self.assertTrue(lb.is_local_request(
            '::1', '[::1]:58000', 'http://127.0.0.1:58000',
            'http://localhost:58000/local', 'same-origin'))

    def test_rejects_remote_and_rebinding_and_cross_site(self):
        self.assertFalse(lb.is_local_request('192.168.1.5', '127.0.0.1:58000'))
        self.assertFalse(lb.is_local_request('127.0.0.1', 'evil.example.com'))
        self.assertFalse(lb.is_local_request(
            '127.0.0.1', '127.0.0.1:58000', 'https://evil.example.com'))
        self.assertFalse(lb.is_local_request(
            '127.0.0.1', '127.0.0.1:58000', None,
            'https://evil.example.com/page'))
        self.assertFalse(lb.is_local_request(
            '127.0.0.1', '127.0.0.1:58000', None, None, 'cross-site'))


class FakeHandler:
    def __init__(self, path, headers=None, body=b'',
                 client_ip='127.0.0.1'):
        self.path = path
        self.headers = {'Host': '127.0.0.1:58000'}
        self.headers.update(headers or {})
        self.client_address = (client_ip, 12345)
        self.rfile = io.BytesIO(body)
        self.wfile = io.BytesIO()
        self.status = None
        self.sent_headers = {}

    def send_response(self, status):
        self.status = status

    def send_header(self, name, value):
        self.sent_headers[name] = value

    def end_headers(self):
        pass


class HandleRequestTest(LocalBrowserTestBase):
    def handle(self, handler, method='GET'):
        played = []
        handled = lb.handle_local_request(
            handler, method, played.append, client=self.client)
        return handled, played

    def test_page_served(self):
        handler = FakeHandler('/local')
        handled, _ = self.handle(handler)
        self.assertTrue(handled)
        self.assertEqual(handler.status, 200)
        page = handler.wfile.getvalue().decode()
        self.assertIn('<title>embyToLocalPlayer</title>', page)
        self.assertNotIn('本地选片', page)

    def test_api_requires_custom_header(self):
        handler = FakeHandler('/local/api/state')
        self.handle(handler)
        self.assertEqual(handler.status, 403)

    def test_state_and_play(self):
        self.login()
        handler = FakeHandler('/local/api/state',
                              {'X-Etlp-Local': '1'})
        self.handle(handler)
        self.assertEqual(handler.status, 200)
        body = json.dumps({'item_id': 'ep1'}).encode()
        handler = FakeHandler('/local/api/play',
                              {'X-Etlp-Local': '1',
                               'Content-Length': str(len(body))}, body)
        handled, played = self.handle(handler, 'POST')
        self.assertTrue(handled)
        self.assertEqual(handler.status, 200)
        self.assertEqual(len(played), 1)
        self.assertIn('playbackData', played[0])

    def test_cross_site_origin_blocked(self):
        handler = FakeHandler('/local/api/state',
                              {'X-Etlp-Local': '1',
                               'Origin': 'https://evil.example.com'})
        self.handle(handler)
        self.assertEqual(handler.status, 403)

    def test_other_paths_not_ours(self):
        handler = FakeHandler('/embyToLocalPlayer')
        handled, _ = self.handle(handler, 'POST')
        self.assertFalse(handled)


class MpvUserAgentTest(unittest.TestCase):
    def test_mpv_launched_with_own_user_agent(self):
        captured = {}

        def fake_popen(cmd, env=None):
            captured['cmd'] = cmd
            return mock.Mock(pid=123)

        fake_mpv = mock.Mock()
        fake_mpv.on_event = lambda _name: (lambda func: func)
        with mock.patch.object(players_module.subprocess, 'Popen',
                               fake_popen), \
                mock.patch.object(players_module, 'activate_window_by_pid'), \
                mock.patch.object(players_module, 'init_player_instance',
                                  lambda *a, **k: fake_mpv), \
                mock.patch.object(players_module.configs.raw, 'get',
                                  return_value=''), \
                mock.patch.object(players_module.configs, 'fullscreen',
                                  False), \
                mock.patch.object(players_module.configs, 'disable_audio',
                                  False):
            players_module.mpv_player_start(
                ['mpv', 'http://host/ep1'], start_sec=0, sub_file=None,
                media_title='Ep1',
                data={'intro_start': None, 'intro_end': None,
                      'main_ep_info': None})
        ua = [a for a in captured['cmd'] if a.startswith('--user-agent=')]
        self.assertEqual(len(ua), 1)
        self.assertEqual(ua[0], '--user-agent=Tsukimi/26.11.1 - linux')


if __name__ == '__main__':
    unittest.main()


class ApiCacheTest(LocalBrowserTestBase):
    def test_browsing_cached_long_term(self):
        self.login()
        self.client.views()
        self.client.views()
        self.client.items(parent_id='lib1')
        self.client.items(parent_id='lib1')
        self.client.item('ep1')
        self.client.item('ep1')
        self.assertEqual(len(self.transport.urls('/Views')), 1)
        self.assertEqual(len(self.transport.urls('/Items?')), 0)
        item_calls = [c for c in self.transport.calls
                      if c['url'].endswith('/Items')]
        self.assertEqual(len(item_calls), 1)
        detail_calls = [c for c in self.transport.calls
                        if c['url'].endswith('/Items/ep1')]
        self.assertEqual(len(detail_calls), 1)
        # Cache lives under cache/api and cache/images.
        self.assertTrue(os.listdir(self.client.api_cache_dir))

    def test_expired_api_cache_refetched_and_stale_served_offline(self):
        self.login()
        self.client.views()
        for name in os.listdir(self.client.api_cache_dir):
            path = os.path.join(self.client.api_cache_dir, name)
            record = json.load(open(path))
            record['fetched_at'] -= 181 * 86400
            json.dump(record, open(path, 'w'))
        self.client.views()
        self.assertEqual(len(self.transport.urls('/Views')), 2)
        # Expire again, then make the server unreachable: stale wins.
        for name in os.listdir(self.client.api_cache_dir):
            path = os.path.join(self.client.api_cache_dir, name)
            record = json.load(open(path))
            record['fetched_at'] -= 181 * 86400
            json.dump(record, open(path, 'w'))

        def boom(*a, **k):
            raise ConnectionError('down')
        self.client.transport = boom
        result = self.client.views()
        self.assertEqual(result['items'][0]['Name'], 'Movies')

    def test_play_invalidates_resume_but_not_metadata(self):
        self.login()
        self.client.resume()
        self.client.views()
        self.client.invalidate_after_play()
        self.client.resume()
        self.client.views()
        self.assertEqual(len(self.transport.urls('/Items/Resume')), 2)
        self.assertEqual(len(self.transport.urls('/Views')), 1)

    def test_clear_cache_scopes_and_stats(self):
        self.login()
        self.client.views()
        self.client.image('ep1', 'Primary', 'tag1')
        stats = self.client.cache_stats()
        self.assertEqual(stats['files'], 2)
        self.assertGreater(stats['bytes'], 0)
        removed = self.client.clear_cache('api')['removed']
        self.assertEqual(removed, 1)
        self.assertEqual(self.client.cache_stats()['files'], 1)
        removed = self.client.clear_cache('all')['removed']
        self.assertEqual(removed, 1)
        self.assertEqual(self.client.cache_stats()['files'], 0)

    def test_api_cache_disabled_at_zero_days(self):
        self.login()
        self.client.api_cache_days = 0
        self.client.views()
        self.client.views()
        self.assertEqual(len(self.transport.urls('/Views')), 2)

    def test_default_ttls(self):
        self.assertEqual(lb.DEFAULT_IMAGE_CACHE_DAYS, 30)
        self.assertEqual(lb.DEFAULT_API_CACHE_DAYS, 180)


class ReviewFixTest(LocalBrowserTestBase):
    def test_8920_bare_host_is_https(self):
        self.assertEqual(lb.normalize_server_url('emby.example.com:8920'),
                         'https://emby.example.com:8920')
        self.assertEqual(lb.normalize_server_url('emby.example.com:8096'),
                         'http://emby.example.com:8096')

    def test_lone_surrogate_in_server_data(self):
        self.login()
        self.transport.calls.clear()
        original = self.transport.__call__

        def surrogated(url, **kwargs):
            if '/Views' in url:
                return {'Items': [{'Id': '1', 'Name': 'bad\ud800name'}]}
            return original(url, **kwargs)
        self.client.transport = surrogated
        result = self.client.views()  # cache write must not crash
        self.assertIn('bad', result['items'][0]['Name'])
        handler = FakeHandler('/local/api/views', {'X-Etlp-Local': '1'})
        lb.handle_local_request(handler, 'GET', lambda p: None,
                                client=self.client)
        self.assertEqual(handler.status, 200)  # _send_json must not crash

    def test_missing_token_relogs_in_with_saved_password(self):
        self.login()
        entry = self.store.entry('https://emby.example.com:8096')
        entry.pop('token')
        self.store.put('https://emby.example.com:8096', entry)
        self.assertTrue(self.store.public_state()['logged_in'])
        result = self.client.views()
        self.assertEqual(result['items'][0]['Name'], 'Movies')
        self.assertEqual(
            self.store.entry('https://emby.example.com:8096')['token'],
            'token-1')

    def test_relogin_network_failure_does_not_cool_down(self):
        self.login()
        self.transport.expired_tokens = {'token-1'}
        self.transport.token = 'token-2'
        original = self.transport.__call__
        state = {'down': True}

        def flaky(url, **kwargs):
            if 'AuthenticateByName' in url and state['down']:
                raise ConnectionError('down')
            return original(url, **kwargs)
        self.client.transport = flaky
        self.client.api_cache_days = 0
        with self.assertRaises(lb.LocalBrowserError):
            self.client.views()
        state['down'] = False
        # Immediate retry works: no cooldown from the network failure.
        self.assertEqual(self.client.views()['items'][0]['Name'], 'Movies')

    def test_corrupt_session_entry_degrades(self):
        path = os.path.join(self.tmp.name, 'corrupt.json')
        with open(path, 'w') as f:
            json.dump({'device_id': 'a' * 32, 'active': 'https://x',
                       'servers': {'https://x': 'oops',
                                   'https://y': {'token': 't'}}}, f)
        store = lb.SessionStore(path=path)
        # Corrupt entry dropped; active falls to the intact server.
        self.assertEqual(store.active(), ('https://y', {'token': 't'}))
        self.assertEqual(len(store.public_state()['servers']), 1)

    def test_future_dated_cache_not_served_as_fresh(self):
        self.login()
        self.client.views()
        for name in os.listdir(self.client.api_cache_dir):
            path = os.path.join(self.client.api_cache_dir, name)
            with open(path) as f:
                record = json.load(f)
            record['fetched_at'] += 365 * 86400
            with open(path, 'w') as f:
                json.dump(record, f)
        self.client.views()
        self.assertEqual(len(self.transport.urls('/Views')), 2)

    def test_cache_filenames_carry_version(self):
        self.login()
        self.client.views()
        self.client.image('ep1', 'Primary', 'tag1')
        api_names = os.listdir(self.client.api_cache_dir)
        img_names = os.listdir(self.client.image_cache_dir)
        self.assertTrue(all(f'_v{lb._CACHE_VERSION}_' in n
                            for n in api_names + img_names))

    def test_svg_rejected(self):
        self.login()

        class SvgResponse(FakeResponse):
            def __init__(self):
                super().__init__(b'<svg onload=alert(1)>', 'image/svg+xml')
        original = self.transport.__call__

        def svg(url, **kwargs):
            if '/Images/' in url:
                return SvgResponse()
            return original(url, **kwargs)
        self.client.transport = svg
        with self.assertRaises(lb.LocalBrowserError):
            self.client.image('ep1', 'Primary', 'tag1')

    def test_logout_clears_that_servers_cache(self):
        self.login()
        self.client.views()
        self.client.image('ep1', 'Primary', 'tag1')
        self.assertEqual(self.client.cache_stats()['files'], 2)
        body = json.dumps(
            {'server': 'https://emby.example.com:8096'}).encode()
        handler = FakeHandler('/local/api/logout',
                              {'X-Etlp-Local': '1',
                               'Content-Length': str(len(body))}, body)
        lb.handle_local_request(handler, 'POST', lambda p: None,
                                client=self.client)
        self.assertEqual(handler.status, 200)
        remaining = sum(len(files) for _, _, files in
                        os.walk(self.client.cache_root))
        self.assertEqual(remaining, 0)
        # State after logout still carries cache stats.
        self.assertIn('cache', json.loads(handler.wfile.getvalue()))

    def test_switch_state_carries_cache_stats(self):
        self.login()
        self.login('https://other.example.com')
        body = json.dumps(
            {'server': 'https://emby.example.com:8096'}).encode()
        handler = FakeHandler('/local/api/switch',
                              {'X-Etlp-Local': '1',
                               'Content-Length': str(len(body))}, body)
        lb.handle_local_request(handler, 'POST', lambda p: None,
                                client=self.client)
        self.assertIn('cache', json.loads(handler.wfile.getvalue()))

    def test_image_repeat_shares_one_fetch(self):
        self.login()
        self.client.image('ep1', 'Primary', 'tag1')
        self.client.image('ep1', 'Primary', 'tag1')
        self.assertEqual(len(self.transport.urls('/Images/')), 1)

    def test_cache_size_cap_prunes_oldest(self):
        self.login()
        for i in range(5):
            self.client.image(f'ep{i}', 'Primary', 'tag1')
        # Each fake poster is 8 bytes; cap at a fraction of 1 MB via
        # direct byte cap override through config property stub.
        with mock.patch.object(
                lb.EmbyClient, 'cache_max_bytes',
                new_callable=mock.PropertyMock, return_value=20):
            self.client._prune_cache()
        self.assertLessEqual(self.client.cache_stats()['bytes'], 20)

    def test_session_file_permissions(self):
        if os.name != 'posix':
            self.skipTest('posix only')
        self.login()
        mode = os.stat(self.store.path).st_mode & 0o777
        self.assertEqual(mode, 0o600)


class HttpServerReviewFixTest(unittest.TestCase):
    def _handler(self, path):
        from utils.http_server import UserScriptRequestHandler
        handler = UserScriptRequestHandler.__new__(
            UserScriptRequestHandler)
        handler.path = path
        handler.headers = {'Origin': 'https://evil.example.com',
                           'Access-Control-Request-Headers': 'x-etlp-local'}
        handler.sent = {}
        handler.send_response = lambda status: handler.sent.update(
            status=status)
        handler.send_header = lambda k, v: handler.sent.update({k: v})
        handler.end_headers = lambda: None
        return handler

    def test_options_no_cors_for_local(self):
        handler = self._handler('/local/api/play')
        handler.do_OPTIONS()
        self.assertNotIn('Access-Control-Allow-Origin', handler.sent)

    def test_options_cors_kept_for_userscript(self):
        handler = self._handler('/embyToLocalPlayer')
        handler.do_OPTIONS()
        self.assertEqual(handler.sent['Access-Control-Allow-Origin'], '*')

    def test_local_play_reports_player_running(self):
        from utils import http_server
        with mock.patch.object(http_server, 'player_is_running', True):
            with self.assertRaises(lb.LocalBrowserError) as ctx:
                http_server._local_play({})
        self.assertEqual(ctx.exception.status, 409)


class DetailPageTest(LocalBrowserTestBase):
    def test_server_custom_name_wins_and_survives_relogin(self):
        state = self.login()
        # No username suffix, server-reported name until renamed.
        self.assertEqual(state['servers'][0]['name'], 'MyEmby')
        self.store.rename(state['server'], '我的服务器')
        state = self.store.public_state()
        self.assertEqual(state['name'], '我的服务器')
        self.assertEqual(state['servers'][0]['name'], '我的服务器')
        state = self.login()  # relogin keeps the custom name
        self.assertEqual(state['name'], '我的服务器')
        self.store.rename(state['server'], '')
        self.assertEqual(self.store.public_state()['name'], 'MyEmby')

    def test_playback_defaults_follow_version_prefer_and_subtitle_rules(self):
        item = {'Id': 'm1', 'MediaSources': [
            {'Id': 'a', 'Name': 'Other', 'Path': '/m/Movie.Other.mkv',
             'MediaStreams': [
                 {'Type': 'Audio', 'Index': 1, 'IsDefault': True},
                 {'Type': 'Subtitle', 'Index': 2, 'Title': 'English'}]},
            {'Id': 'b', 'Name': 'GoodVersion',
             'Path': '/m/Movie.GoodVersion.mkv',
             'MediaStreams': [
                 {'Type': 'Video', 'Index': 0},
                 {'Type': 'Audio', 'Index': 1},
                 {'Type': 'Audio', 'Index': 2, 'IsDefault': True},
                 {'Type': 'Subtitle', 'Index': 3, 'Title': 'English'},
                 {'Type': 'Subtitle', 'Index': 4,
                  'Title': '简体中文', 'IsExternal': True}]},
        ]}
        defaults = lb._playback_defaults(item)
        # Shipped version_prefer lists GoodVersion.
        self.assertEqual(defaults['preferred_source_id'], 'b')
        self.assertEqual(defaults['source_defaults']['b'],
                         {'audio': 2, 'subtitle': 4})
        self.assertEqual(defaults['source_defaults']['a']['audio'], 1)

    def test_play_payload_carries_audio_and_subtitle_choice(self):
        self.login()
        payload = self.client.build_play_payload(
            'ep1', media_source_id='ms1', audio_stream_index=2,
            subtitle_stream_index=-2)
        self.assertIn('AudioStreamIndex=2', payload['playbackUrl'])
        self.assertIn('SubtitleStreamIndex=-2', payload['playbackUrl'])
        self.assertEqual(payload['mountDiskEnable'], 'false')
        params = self.transport.urls('PlaybackInfo')[0]['params']
        self.assertEqual(params['AudioStreamIndex'], 2)
        # The -2 sentinel never reaches the server: Emby sees -1.
        self.assertEqual(params['SubtitleStreamIndex'], -1)

    def test_page_has_no_mount_disk_or_title(self):
        self.assertNotIn('mountDisk', lb.PAGE_HTML)
        self.assertNotIn('本地选片', lb.PAGE_HTML)
        self.assertIn('editServerBtn', lb.PAGE_HTML)
        self.assertIn('versionSelect', lb.PAGE_HTML)
        self.assertIn('audioSelect', lb.PAGE_HTML)
        self.assertIn('subtitleSelect', lb.PAGE_HTML)
        # Hover play button on posters: direct play vs detail page.
        self.assertIn('play-overlay', lb.PAGE_HTML)
        self.assertIn('playCard', lb.PAGE_HTML)
        self.assertIn('stopPropagation', lb.PAGE_HTML)
        # Header: server + settings gear left, search centred, all
        # other options inside the settings menu, no cache readout.
        self.assertIn('settingsBtn', lb.PAGE_HTML)
        self.assertIn('settingsMenu', lb.PAGE_HTML)
        self.assertIn('header-search', lb.PAGE_HTML)
        self.assertNotIn('cacheInfo', lb.PAGE_HTML)


class ReviewFix2Test(LocalBrowserTestBase):
    def test_forced_subtitle_preselected_and_audio_auto(self):
        item = {'MediaSources': [{'Id': 'a', 'Path': '/m/x.mkv',
                'MediaStreams': [
                    {'Type': 'Audio', 'Index': 1},
                    {'Type': 'Subtitle', 'Index': 2,
                     'Title': 'English Forced', 'IsForced': True},
                    {'Type': 'Subtitle', 'Index': 3,
                     'Title': 'English'}]}]}
        defaults = lb._playback_defaults(item)['source_defaults']['a']
        self.assertEqual(defaults['subtitle'], 2)
        # No marked default audio -> automatic, not forced first track.
        self.assertEqual(defaults['audio'], -1)

    def test_string_false_is_not_default(self):
        item = {'MediaSources': [{'Id': 'a', 'Path': '/m/x.mkv',
                'MediaStreams': [
                    {'Type': 'Audio', 'Index': 1},
                    {'Type': 'Audio', 'Index': 2, 'IsDefault': 'false'},
                    {'Type': 'Subtitle', 'Index': 3, 'Title': 'x',
                     'IsForced': 'false'}]}]}
        defaults = lb._playback_defaults(item)['source_defaults']['a']
        self.assertEqual(defaults, {'audio': -1, 'subtitle': -1})

    def test_rename_rejects_non_string_and_bool_index(self):
        self.login()
        with self.assertRaises(lb.LocalBrowserError):
            self.store.rename('https://emby.example.com:8096',
                              {'evil': 1})
        self.assertEqual(lb._clamp_int(True, -1, 999, -1), -1)


class EditServerTest(LocalBrowserTestBase):
    def test_login_with_name_at_top(self):
        state = self.client.login(
            'https://emby.example.com:8096', 'alice', 'secret-pw',
            name='我的服务器')
        self.assertEqual(state['name'], '我的服务器')
        self.assertEqual(state['username'], 'alice')

    def test_edit_name_only_makes_no_server_request(self):
        self.login()
        calls = len(self.transport.calls)
        state = self.client.edit_server(
            'https://emby.example.com:8096', '新名字',
            'https://emby.example.com:8096', 'alice', '')
        self.assertEqual(state['name'], '新名字')
        self.assertEqual(len(self.transport.calls), calls)

    def test_edit_address_and_credentials_reauthenticates(self):
        self.login()
        state = self.client.edit_server(
            'https://emby.example.com:8096', '搬家了',
            'https://new.example.com:8096', 'alice', 'secret-pw')
        self.assertEqual(state['server'],
                         'https://new.example.com:8096')
        self.assertEqual(state['name'], '搬家了')
        self.assertIsNone(
            self.store.entry('https://emby.example.com:8096'))
        entry = self.store.entry('https://new.example.com:8096')
        self.assertEqual(entry['password'], 'secret-pw')

    def test_edit_wrong_password_keeps_old_entry(self):
        self.login()
        with self.assertRaises(lb.LocalBrowserError):
            self.client.edit_server(
                'https://emby.example.com:8096', 'x',
                'https://emby.example.com:8096', 'alice', 'wrong')
        entry = self.store.entry('https://emby.example.com:8096')
        self.assertEqual(entry['password'], 'secret-pw')
        self.assertNotIn('custom_name', entry)

    def test_edit_to_existing_address_rejected(self):
        self.login()
        self.client.login('https://other.example.com:8096',
                          'alice', 'secret-pw')
        with self.assertRaises(lb.LocalBrowserError):
            self.client.edit_server(
                'https://other.example.com:8096', 'x',
                'https://emby.example.com:8096', 'alice', '')

    def test_page_history_and_edit_panel(self):
        self.assertIn('loginName', lb.PAGE_HTML)
        self.assertIn('editPanel', lb.PAGE_HTML)
        self.assertIn('编辑当前服务器', lb.PAGE_HTML)
        self.assertIn('popstate', lb.PAGE_HTML)
        self.assertIn('pushState', lb.PAGE_HTML)
        self.assertIn('history.back()', lb.PAGE_HTML)
        # Emby hover states: gray shade + gray button on poster
        # hover, green button on button hover.
        self.assertIn('.card .poster:hover::after', lb.PAGE_HTML)
        self.assertIn('.card .play-overlay:hover', lb.PAGE_HTML)
        self.assertIn('background:var(--accent)', lb.PAGE_HTML)
        # History states are tagged with their server, and the
        # edit/add panels are history states themselves.
        self.assertIn('navState.server', lb.PAGE_HTML)
        self.assertIn('nav.server !== state.server', lb.PAGE_HTML)
        self.assertIn('pushPanelHistory("edit")', lb.PAGE_HTML)
        self.assertIn('pushPanelHistory("add")', lb.PAGE_HTML)
        self.assertIn('$("editName").value = state.custom_name || ""',
                      lb.PAGE_HTML)

    def test_login_bad_name_rejected_before_any_request(self):
        with self.assertRaises(lb.LocalBrowserError):
            self.client.login('https://emby.example.com:8096',
                              'alice', 'secret-pw', name=123)
        self.assertEqual(self.transport.calls, [])


class ResumeRefreshTest(LocalBrowserTestBase):
    def test_refresh_resume_one_request_and_cache_updated(self):
        self.login()
        self.client.resume()
        calls = len(self.transport.calls)
        self.client.resume()  # cached: no request
        self.assertEqual(len(self.transport.calls), calls)
        self.assertTrue(self.client.refresh_resume())
        self.assertEqual(len(self.transport.calls), calls + 1)
        self.assertIn('/Items/Resume', self.transport.calls[-1]['url'])
        self.assertEqual(self.client._resume_version, 1)
        self.client.resume()  # fresh cache again: no request
        self.assertEqual(len(self.transport.calls), calls + 1)

    def test_scheduled_refresh_fires_and_coalesces(self):
        import time as _time
        self.login()
        self.client.schedule_resume_refresh(delay=0.05)
        self.client.schedule_resume_refresh(delay=0.05)
        _time.sleep(0.3)
        self.assertEqual(self.client._resume_version, 1)

    def test_scheduled_refresh_skipped_after_switch(self):
        import time as _time
        self.login()
        self.client.login('https://other.example.com:8096',
                          'alice', 'secret-pw')
        self.store.switch('https://emby.example.com:8096')
        self.client.schedule_resume_refresh(delay=0.05)
        self.store.switch('https://other.example.com:8096')
        _time.sleep(0.3)
        self.assertEqual(self.client._resume_version, 0)

    def test_page_polls_resume_version(self):
        self.assertIn('resume_version', lb.PAGE_HTML)
        self.assertIn('notify_playback_finished',
                      open('utils/player_manager.py').read())


class ResumeRefreshReviewTest(LocalBrowserTestBase):
    def test_refresh_with_cache_disabled_makes_no_request(self):
        self.login()
        self.client.api_cache_days = 0
        calls = len(self.transport.calls)
        self.assertTrue(self.client.refresh_resume())
        self.assertEqual(len(self.transport.calls), calls)
        self.assertEqual(self.client._resume_version, 1)

    def test_page_polls_light_version_endpoint(self):
        self.assertIn('api("version")', lb.PAGE_HTML)
        self.assertIn('window.scrollTo(0, y)', lb.PAGE_HTML)
        src = open('utils/local_browser.py').read()
        self.assertIn("'version': lambda", src)
        self.assertIn('threading.Thread(target=client.refresh_resume',
                      src)

    def test_notify_only_when_progress_reported(self):
        src = open('utils/player_manager.py').read()
        self.assertIn('if progress_reported:', src)
        self.assertEqual(src.count('progress_reported = True'), 2)


class ServerOrderTest(LocalBrowserTestBase):
    def _three_servers(self):
        self.login()
        self.client.login('https://b.example.com:8096',
                          'alice', 'secret-pw', name='B')
        self.client.login('https://c.example.com:8096',
                          'alice', 'secret-pw', name='C')

    def test_reorder_persists_in_state(self):
        self._three_servers()
        order = ['https://c.example.com:8096',
                 'https://emby.example.com:8096',
                 'https://b.example.com:8096']
        self.store.reorder(order)
        state = self.store.public_state()
        self.assertEqual([s['server'] for s in state['servers']], order)
        reloaded = lb.SessionStore(path=self.store.path)
        self.assertEqual(
            [s['server'] for s in reloaded.public_state()['servers']],
            order)

    def test_reorder_rejects_non_permutation(self):
        self._three_servers()
        for bad in (['https://b.example.com:8096'],
                    ['https://b.example.com:8096'] * 3,
                    'not-a-list', [1, 2, 3], None):
            with self.assertRaises(lb.LocalBrowserError):
                self.store.reorder(bad)

    def test_edit_address_keeps_position(self):
        self._three_servers()
        self.client.edit_server(
            'https://b.example.com:8096', 'B',
            'https://b2.example.com:8096', 'alice', 'secret-pw')
        servers = [s['server']
                   for s in self.store.public_state()['servers']]
        self.assertEqual(servers[1], 'https://b2.example.com:8096')

    def test_sort_panel_in_page(self):
        self.assertIn('服务器排序', lb.PAGE_HTML)
        self.assertIn('sortPanel', lb.PAGE_HTML)
        self.assertIn('pushPanelHistory("sort")', lb.PAGE_HTML)
        # Menu order: edit, then sort.
        self.assertLess(lb.PAGE_HTML.index('编辑当前服务器'),
                        lb.PAGE_HTML.index('服务器排序'))


class ServerOrderReviewTest(LocalBrowserTestBase):
    def test_sort_panel_drag_address_and_stale_handling(self):
        self.assertIn('draggable="true"', lb.PAGE_HTML)
        self.assertIn('服务器列表已变化，请重新排序', lb.PAGE_HTML)
        self.assertIn('$("sortServersBtn").disabled', lb.PAGE_HTML)


class MarkPlayedTest(LocalBrowserTestBase):
    def test_mark_played_posts_and_unplayed_deletes(self):
        self.login()
        result = self.client.mark_played('ep1', True)
        self.assertEqual(result, {'ok': True, 'played': True})
        call = self.transport.urls('PlayedItems')[0]
        self.assertEqual(call['method'], 'POST')
        self.assertIn('/emby/Users/user1/PlayedItems/ep1', call['url'])
        # 204/empty replies must not become JSON parse failures.
        self.assertFalse(call['get_json'])
        self.client.mark_played('ep1', False)
        call = self.transport.urls('PlayedItems')[1]
        self.assertEqual(call['method'], 'DELETE')

    def test_mark_played_rejects_non_bool_and_bad_id(self):
        self.login()
        with self.assertRaises(lb.LocalBrowserError):
            self.client.mark_played('ep1', 'yes')
        with self.assertRaises(lb.LocalBrowserError):
            self.client.mark_played('../x', True)
        self.assertEqual(self.transport.urls('PlayedItems'), [])

    def test_mark_played_invalidates_resume_cache(self):
        self.login()
        self.client.resume()
        self.assertTrue(self.transport.urls('/Items/Resume'))
        self.client.mark_played('ep1', True)
        before = len(self.transport.urls('/Items/Resume'))
        self.client.resume()
        self.assertEqual(len(self.transport.urls('/Items/Resume')),
                         before + 1)


class ClientIdentityTest(unittest.TestCase):
    def test_identity_constants_match_tsukimi_format(self):
        from utils.configs import CLIENT_NAME, CLIENT_VERSION, USER_AGENT
        self.assertEqual(CLIENT_NAME, 'Tsukimi')
        self.assertEqual(USER_AGENT,
                         f'Tsukimi/{CLIENT_VERSION} - linux')

    def test_no_hardcoded_identity_strings_left(self):
        # Every Emby-facing module must reference the central
        # constants so a version bump cannot drift between them.
        import pathlib
        root = pathlib.Path(__file__).resolve().parent.parent / 'utils'
        for name in ('local_browser.py', 'emby_api.py',
                     'emby_api_thin.py', 'players.py',
                     'downloader.py', 'net_tools.py'):
            text = (root / name).read_text(encoding='utf-8')
            self.assertNotIn('Tsukimi/', text, name)
            self.assertNotIn('Client="embyToLocalPlayer"', text, name)
            self.assertIn('USER_AGENT', text, name)


class WireIdentityTest(unittest.TestCase):
    def test_wire_device_id_hyphenates_hex_only(self):
        from utils.configs import wire_device_id
        self.assertEqual(
            wire_device_id('0123456789abcdef0123456789abcdef'),
            '01234567-89ab-cdef-0123-456789abcdef')
        self.assertEqual(
            wire_device_id('01234567-89ab-cdef-0123-456789abcdef'),
            '01234567-89ab-cdef-0123-456789abcdef')
        self.assertEqual(wire_device_id('browser-id'), 'browser-id')
        self.assertEqual(wire_device_id(''), '')

    def test_auth_headers_emby_and_jellyfin_formats(self):
        from utils.configs import auth_headers, device_name
        emby = auth_headers('a' * 32, user_id='u1', token='t1')
        self.assertEqual(
            emby['X-Emby-authorization'],
            f'Emby Client=Tsukimi,Device={device_name()},'
            f'DeviceId={"aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"},'
            'Version=26.11.1,UserId=u1')
        self.assertEqual(emby['X-Emby-Token'], 't1')
        self.assertNotIn('Authorization', emby)
        jelly = auth_headers('a' * 32, user_id='u1', token='t1',
                             is_emby=False)
        self.assertTrue(jelly['Authorization'].startswith(
            'MediaBrowser Client=Tsukimi,'))
        self.assertTrue(jelly['Authorization'].endswith(',Token=t1'))
        self.assertNotIn('X-Emby-authorization', jelly)

    def test_device_name_is_full_hostname(self):
        import socket
        from utils.configs import device_name
        self.assertEqual(device_name(),
                         socket.gethostname() or 'Unknown')

    def test_thin_browser_headers_cannot_override_identity(self):
        from utils.emby_api_thin import EmbyApiThin
        thin = EmbyApiThin(data={
            'scheme': 'https', 'netloc': 'host', 'api_key': 'k',
            'user_id': 'u', 'device_id': 'b' * 32, 'server': 'emby',
            'headers': {'User-Agent': 'Mozilla/5.0',
                        'Authorization': 'MediaBrowser Client="Web"',
                        'X-Custom': 'keep'}})
        self.assertEqual(thin.headers['User-Agent'],
                         'Tsukimi/26.11.1 - linux')
        self.assertNotIn('Authorization', thin.headers)
        self.assertEqual(thin.headers['X-Custom'], 'keep')


class WireIdentityHardeningTest(unittest.TestCase):
    def test_device_name_strips_non_ascii_and_comma(self):
        from unittest import mock
        from utils import configs
        with mock.patch.object(configs.socket, 'gethostname',
                               return_value='我的电脑,PC'):
            self.assertEqual(configs.device_name(), 'PC')
        with mock.patch.object(configs.socket, 'gethostname',
                               return_value='我的电脑'):
            self.assertEqual(configs.device_name(), 'Unknown')

    def test_auth_fields_cannot_break_format(self):
        from utils.configs import auth_headers
        headers = auth_headers('a' * 32, user_id='u,Version=0',
                               token='t\r\nInjected: 1')
        self.assertNotIn(',Version=0', headers['X-Emby-authorization'])
        self.assertNotIn('\r', headers['X-Emby-Token'])
        self.assertNotIn('\n', headers['X-Emby-Token'])


class AggregateSearchTest(LocalBrowserTestBase):
    def login_two(self):
        self.login('https://one.example.com:8096')
        self.login('https://two.example.com:8096')

    def test_default_all_servers_participate(self):
        self.login_two()
        self.assertEqual(
            self.store.public_state()['aggregate_servers'],
            ['https://one.example.com:8096',
             'https://two.example.com:8096'])
        result = self.client.aggregate_search('found')
        self.assertEqual(len(result['groups']), 2)
        for group in result['groups']:
            self.assertEqual(len(group['items']), 1)
            self.assertEqual(group['items'][0]['_server'],
                             group['server'])
            self.assertTrue(group['items'][0]['_server_name'])

    def test_selection_limits_search_and_persists(self):
        self.login_two()
        self.store.set_aggregate_servers(
            ['https://one.example.com:8096'])
        result = self.client.aggregate_search('found')
        self.assertEqual([g['server'] for g in result['groups']],
                         ['https://one.example.com:8096'])
        # Reload from disk: selection survives.
        store2 = lb.SessionStore(path=self.store.path)
        self.assertEqual(store2.aggregate_servers(),
                         ['https://one.example.com:8096'])
        with self.assertRaises(lb.LocalBrowserError):
            self.store.set_aggregate_servers(['https://nope.example'])
        self.store.set_aggregate_servers([])
        with self.assertRaises(lb.LocalBrowserError):
            self.client.aggregate_search('found')

    def test_one_server_failure_does_not_sink_others(self):
        self.login('https://one.example.com:8096')
        self.login('https://bad.example.com:8096')
        result = self.client.aggregate_search('found')
        by_server = {g['server']: g for g in result['groups']}
        self.assertEqual(
            len(by_server['https://one.example.com:8096']['items']), 1)
        self.assertIn('error',
                      by_server['https://bad.example.com:8096'])

    def test_image_from_non_active_server(self):
        self.login_two()  # active = two
        payload, _ = self.client.image(
            'item-x', server='https://one.example.com:8096')
        self.assertEqual(payload, self.transport.image_payload)
        self.assertTrue(any('one.example.com' in c['url']
                            for c in self.transport.urls('/Images/')))
        with self.assertRaises(lb.LocalBrowserError):
            self.client.image('item-x',
                              server='https://nope.example.com')


class SearchTypesTest(LocalBrowserTestBase):
    def test_search_excludes_episodes(self):
        self.login()
        self.client.items(search='found')
        self.client.aggregate_search('found')
        searches = [c for c in self.transport.calls
                    if (c['params'] or {}).get('SearchTerm')]
        self.assertEqual(len(searches), 2)
        for call in searches:
            self.assertEqual(call['params']['IncludeItemTypes'],
                             'Movie,Series,Video')


class ImageSizeTest(LocalBrowserTestBase):
    def test_poster_request_is_display_sized(self):
        self.login()
        self.client.image('item1')
        call = self.transport.urls('/Images/')[0]
        self.assertEqual(call['params']['maxWidth'], 300)
        self.assertEqual(call['params']['maxHeight'], 300)
        self.assertNotIn('quality', call['params'])


class ClearAllCacheTest(LocalBrowserTestBase):
    def test_clear_all_covers_every_server_refresh_only_active(self):
        self.login('https://one.example.com:8096')
        self.client.views()
        self.client.image('ep1', 'Primary', 'tag1')
        self.login('https://two.example.com:8096')
        self.client.views()
        self.client.image('ep1', 'Primary', 'tag1')
        # Refresh (api) only touches the active server.
        self.assertEqual(self.client.clear_cache('api')['removed'], 1)
        # Clear cache (all) removes every server's api + images:
        # one api + one image, two images.
        self.assertEqual(self.client.clear_cache('all')['removed'], 3)
        self.assertEqual(self.client.cache_stats()['files'], 0)


class FavoritesTest(LocalBrowserTestBase):
    def test_mark_favorite_and_list(self):
        self.login()
        self.client.mark_favorite('item1', True)
        calls = [c for c in self.transport.calls
                 if 'FavoriteItems' in c['url']]
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]['method'], 'POST')
        self.client.mark_favorite('item1', False)
        calls = [c for c in self.transport.calls
                 if 'FavoriteItems' in c['url']]
        self.assertEqual(calls[1]['method'], 'POST')
        self.assertTrue(calls[1]['url'].endswith('/Delete'))
        with self.assertRaises(lb.LocalBrowserError):
            self.client.mark_favorite('item1', 'yes')
        self.client.favorites()
        call = self.transport.urls('/Items')[-1]
        self.assertEqual(call['params']['Filters'], 'IsFavorite')
        self.assertEqual(call['params']['IncludeItemTypes'],
                         'Movie,Series,Video')

    def test_aggregate_favorites_all_servers(self):
        self.login('https://one.example.com:8096')
        self.login('https://two.example.com:8096')
        result = self.client.aggregate_favorites()
        self.assertEqual(len(result['groups']), 2)
        for group in result['groups']:
            self.assertNotIn('error', group)


class MarkFavoriteCacheScopeTest(LocalBrowserTestBase):
    def test_only_target_detail_cache_dropped(self):
        self.login()
        self.client.item('item1')
        self.client.item('item2')
        self.client.favorites()
        before = len(self.transport.calls)
        self.client.mark_favorite('item1', True)
        self.client.item('item2')   # cache hit: no request
        self.client.item('item1')   # dropped: refetched
        self.client.favorites()     # dropped: refetched
        new_calls = self.transport.calls[before:]
        urls = [c['url'] for c in new_calls]
        self.assertFalse(any('item2' in u for u in urls))
        self.assertTrue(any('item1' in u and 'FavoriteItems' not in u
                            for u in urls))


class GoHomeRenderStateTest(unittest.TestCase):
    def test_render_state_runs_before_panel_back_step(self):
        page = lb.PAGE_HTML
        go_home = page[page.index('async function goHome()'):]
        go_home = go_home[:go_home.index('\n}\n')]
        self.assertLess(go_home.index('renderState()'),
                        go_home.index('history.back()'))


class EpisodesCacheRefreshTest(LocalBrowserTestBase):
    def test_stale_episode_cache_refreshed_once_and_written_back(self):
        self.login()
        # Seed cache with an episode list whose source id is old.
        stale = {'Items': [{'Id': 'ep1', 'MediaSources': [
            {'Id': 'ms-old', 'Path': '/m/ep1.mkv'}]}]}
        fresh = {'Items': [{'Id': 'ep1', 'MediaSources': [
            {'Id': 'ms1', 'Path': '/m/ep1.mkv'}]}]}
        responses = [stale, fresh]
        calls = []

        def fake_transport(url, **kwargs):
            if '/Episodes' in url:
                calls.append(url)
                return responses[min(len(calls) - 1, 1)]
            return self.transport(url, **kwargs)

        self.client.transport = fake_transport
        self.client.episodes('show1', 'season1')  # seed stale cache
        payload = self.client.build_play_payload('ep1')
        self.assertEqual(
            payload['extraData']['episodesInfo'][0]
            ['MediaSources'][0]['Id'], 'ms1')
        self.assertEqual(len(calls), 2)  # seed fetch + refresh
        # Second play hits the written-back cache: no new fetch.
        self.client.build_play_payload('ep1')
        self.assertEqual(len(calls), 2)


class EpisodesMultiVersionRefreshTest(LocalBrowserTestBase):
    def test_one_changed_source_of_many_refreshes(self):
        self.login()
        stale = {'Items': [{'Id': 'ep1', 'MediaSources': [
            {'Id': 'ms1', 'Path': '/m/ep1-1080.mkv'},
            {'Id': 'ms2-old', 'Path': '/m/ep1-720.mkv'}]}]}
        fresh = {'Items': [{'Id': 'ep1', 'MediaSources': [
            {'Id': 'ms1', 'Path': '/m/ep1-1080.mkv'},
            {'Id': 'ms2-new', 'Path': '/m/ep1-720.mkv'}]}]}
        responses = [stale, fresh]
        calls = []

        def fake_transport(url, **kwargs):
            if '/Episodes' in url:
                calls.append(url)
                return responses[min(len(calls) - 1, 1)]
            if 'PlaybackInfo' in url:
                return {'MediaSources': [
                    {'Id': 'ms1', 'Path': '/m/ep1-1080.mkv'},
                    {'Id': 'ms2-new', 'Path': '/m/ep1-720.mkv'}],
                    'PlaySessionId': 'ps1'}
            return self.transport(url, **kwargs)

        self.client.transport = fake_transport
        self.client.episodes('show1', 'season1')  # seed stale cache
        # Default version (ms1) is cached: the changed other
        # version does not trigger a refresh.
        self.client.build_play_payload('ep1')
        self.assertEqual(len(calls), 1)
        # Explicitly playing the changed version refreshes once
        # and writes back; repeating it does not refresh again.
        payload = self.client.build_play_payload(
            'ep1', media_source_id='ms2-new')
        ids = [s['Id'] for s in payload['extraData']
               ['episodesInfo'][0]['MediaSources']]
        self.assertEqual(ids, ['ms1', 'ms2-new'])
        self.assertEqual(len(calls), 2)
        self.client.build_play_payload(
            'ep1', media_source_id='ms2-new')
        self.assertEqual(len(calls), 2)
