import json
import os
import socket
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
from configparser import ConfigParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from utils import net_tools  # noqa: E402


class _Handler(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'
    connections = 0
    hits = {}
    raw_paths = []

    def setup(self):
        super().setup()
        type(self).connections += 1

    def log_message(self, *args):
        pass

    def _send(self, status, body, headers=None):
        payload = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(status)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(payload)))
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(payload)

    def _hit(self, path=None):
        path = path or self.path
        type(self).hits[path] = type(self).hits.get(path, 0) + 1
        return type(self).hits[path]

    @property
    def _path(self):
        # 代理请求是 absolute-form：http://host/path
        parts = urllib.parse.urlsplit(self.path)
        return parts.path + ('?' + parts.query if parts.query else '')

    def do_GET(self):
        type(self).raw_paths.append(self.path)
        self.path = self._path
        if self.path == '/redirect':
            self._send(302, {}, {'Location': '/json'})
        elif self.path == '/redirect-cross-host':
            port = self.server.server_port
            self._send(307, {}, {'Location': f'http://localhost:{port}/json'})
        elif self.path == '/redirect-to-public':
            port = self.server.server_port
            self._send(302, {}, {'Location': f'http://example.com:{port}/json'})
        elif self.path == '/redirect-relative':
            self._send(302, {}, {'Location': '/final'})
        elif self.path == '/redirect-protocol-relative':
            port = self.server.server_port
            self._send(302, {}, {'Location': f'//localhost:{port}/final'})
        elif self.path == '/redirect-303':
            self._send(303, {}, {'Location': '/final'})
        elif self.path == '/redirect-307':
            self._send(307, {}, {'Location': '/final'})
        elif self.path == '/chain-302-301':
            self._send(302, {}, {'Location': '/step301'})
        elif self.path == '/step301':
            self._send(301, {}, {'Location': '/final'})
        elif self.path == '/chain-301-302':
            self._hit()
            self._send(301, {}, {'Location': '/step302'})
        elif self.path == '/step302':
            self._hit()
            self._send(302, {}, {'Location': '/final'})
        elif self.path == '/redirect-space':
            self._send(302, {}, {'Location': '/final space?x=a b'})
        elif self.path.startswith('/final%20space'):
            self._send(200, {'path': self.path})
        elif self.path == '/loop-a':
            self._hit()
            self._send(302, {}, {'Location': '/loop-b'})
        elif self.path == '/loop-b':
            self._hit()
            self._send(302, {}, {'Location': '/loop-a'})
        elif self.path == '/redirect-lan-again':
            port = self.server.server_port
            self._send(302, {}, {
                'Location': f'http://localhost:{port}/redirect-to-public'})
        elif self.path == '/redirect-userinfo':
            port = self.server.server_port
            self._send(302, {}, {
                'Location': f'http://alice:secretpw@127.0.0.1:{port}/json'})
        elif self.path == '/final':
            self._send(200, {'path': self.path})
        elif self.path == '/redirect-big-body':
            self._send(302, b'x' * 200000, {'Location': '/json'})
        elif self.path == '/redirect-port-zero':
            self._hit()
            self._send(302, {}, {'Location': 'http://127.0.0.1:0/json'})
        elif self.path == '/big-ok':
            self._send(200, b'x' * 200000)
        elif self.path == '/flaky503':
            if self._hit() == 1:
                self._send(503, {'error': 'busy'}, {'Retry-After': '0'})
            else:
                self._send(200, {'path': self.path})
        elif self.path == '/always503':
            self._hit()
            self._send(503, {'error': 'busy'}, {'Retry-After': '0'})
        elif self.path == '/redirect-file':
            self._send(302, {}, {'Location': 'file:///etc/hosts'})
        elif self.path == '/redirect-ftp':
            self._send(302, {}, {'Location': 'ftp://127.0.0.1/x'})
        elif self.path == '/flaky503-nan':
            if self._hit() == 1:
                self._send(503, {'error': 'busy'}, {'Retry-After': 'nan'})
            else:
                self._send(200, {'path': self.path})
        elif self.path == '/chain1':
            if self._hit() == 1:
                self._send(503, {'error': 'busy'}, {'Retry-After': '0'})
            else:
                self._send(302, {}, {'Location': '/chain2'})
        elif self.path == '/chain2':
            if self._hit() == 1:
                self._send(503, {'error': 'busy'}, {'Retry-After': '0'})
            else:
                self._send(302, {}, {'Location': '/json'})
        elif self.path == '/big-error':
            self._send(404, b'x' * 200000)
        elif self.path == '/error-unknown-length':
            payload = b'error-body-unknown-length'
            self.send_response(404)
            self.send_header('Connection', 'close')
            self.end_headers()
            self.wfile.write(payload)
            self.close_connection = True
        elif self.path == '/multiple':
            self._send(300, {'choices': []})
        elif self.path.startswith('/json'):
            self._send(200, {'path': self.path,
                             'headers': {k.lower(): v for k, v in self.headers.items()}})
        else:
            self._hit()
            self._send(404, {'error': 'missing'})

    def do_HEAD(self):
        type(self).hits[f'HEAD:{self.path}'] = \
            type(self).hits.get(f'HEAD:{self.path}', 0) + 1
        if self.path == '/redirect-head':
            self.send_response(302)
            self.send_header('Location', '/json')
            self.send_header('Content-Length', '0')
            self.end_headers()
        else:
            self.send_response(200)
            self.send_header('Content-Length', '0')
            self.end_headers()

    def do_POST(self):
        length = int(self.headers.get('Content-Length', 0))
        raw = self.rfile.read(length)
        if self.path == '/redirect-307-echo':
            self._hit()
            self._send(307, {}, {'Location': '/echo'})
            return
        if self.path == '/post-302-flaky':
            self._hit()
            self._send(302, {}, {'Location': '/flaky503'})
            return
        if self.path == '/post-307-refused':
            self._hit()
            self._send(307, {}, {'Location': 'http://127.0.0.1:1/echo'})
            return
        body = json.loads(raw or b'{}')
        if self.path == '/always503':
            self._hit()
            self._send(503, {'error': 'busy'}, {'Retry-After': '0'})
        elif self.path == '/missing':
            self._hit()
            self._send(404, {'error': 'missing'})
        elif self.path == '/flaky429' and self._hit() == 1:
            self._send(429, {'error': 'slow down'}, {'Retry-After': '0'})
        else:
            self._send(200, {'echo': body})

    def do_PUT(self):
        length = int(self.headers.get('Content-Length', 0))
        self.rfile.read(length)
        self._send(302, {}, {'Location': '/json'})


class _NetToolsServerBase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(('127.0.0.1', 0), _Handler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.base = f'http://127.0.0.1:{cls.server.server_port}'

    @classmethod
    def tearDownClass(cls):
        net_tools.close_http_pool()
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        _Handler.connections = 0
        _Handler.hits = {}
        _Handler.raw_paths = []
        net_tools.close_http_pool()

class NetToolsTest(_NetToolsServerBase):
    def test_keep_alive_reuses_connection(self):
        first = net_tools.requests_urllib(f'{self.base}/json?a=1', get_json=True)
        second = net_tools.requests_urllib(f'{self.base}/json?a=2', get_json=True)
        self.assertEqual(first['path'], '/json?a=1')
        self.assertEqual(second['path'], '/json?a=2')
        self.assertEqual(_Handler.connections, 1)

    def test_post_json_body_and_headers(self):
        result = net_tools.requests_urllib(
            f'{self.base}/echo', _json={'hello': '世界'}, get_json=True)
        self.assertEqual(result, {'echo': {'hello': '世界'}})

    def test_redirect_is_followed(self):
        result = net_tools.requests_urllib(f'{self.base}/redirect', get_json=True)
        self.assertEqual(result['path'], '/json')

    def test_http_error_is_raised(self):
        with self.assertRaises(urllib.error.HTTPError) as raised:
            net_tools.requests_urllib(f'{self.base}/missing', get_json=True)
        self.assertEqual(raised.exception.code, 404)
        raised.exception.close()

    def test_unhandled_3xx_is_an_error(self):
        with self.assertRaises(urllib.error.HTTPError) as raised:
            net_tools.requests_urllib(f'{self.base}/multiple', get_json=True)
        self.assertEqual(raised.exception.code, 300)
        raised.exception.close()

    def test_cross_host_redirect_strips_credentials(self):
        headers = {'Authorization': 'Bearer x', 'X-Emby-Token': 't',
                   'Cookie': 'c=1', 'X-Custom': 'keep'}
        result = net_tools.requests_urllib(
            f'{self.base}/redirect-cross-host', headers=headers, get_json=True)
        received = result['headers']
        for name in ('authorization', 'x-emby-token', 'cookie'):
            self.assertNotIn(name, received)
        self.assertEqual(received['x-custom'], 'keep')

    def test_same_host_redirect_keeps_credentials(self):
        result = net_tools.requests_urllib(
            f'{self.base}/redirect', headers={'Authorization': 'Bearer x'}, get_json=True)
        self.assertEqual(result['headers']['authorization'], 'Bearer x')

    def test_https_downgrade_strips_credentials(self):
        headers = {'Authorization': 'Bearer x', 'X-Custom': 'keep'}
        stripped = net_tools._headers_for_redirect(
            'https://example.com/a', 'http://example.com/a', headers)
        self.assertEqual(stripped, {'X-Custom': 'keep'})
        kept = net_tools._headers_for_redirect(
            'http://example.com/a', 'https://example.com/a', headers)
        self.assertEqual(kept, headers)

    def test_transient_503_is_retried_for_get(self):
        result = net_tools.requests_urllib(f'{self.base}/flaky503', get_json=True, retry=3)
        self.assertEqual(result['path'], '/flaky503')
        self.assertEqual(_Handler.hits['/flaky503'], 2)

    def test_transient_503_exhausts_retry_budget(self):
        with self.assertRaises(urllib.error.HTTPError) as raised:
            net_tools.requests_urllib(f'{self.base}/always503', get_json=True, retry=2)
        self.assertEqual(raised.exception.code, 503)
        raised.exception.close()
        self.assertEqual(_Handler.hits['/always503'], 2)

    def test_transient_503_is_not_retried_for_post(self):
        with self.assertRaises(urllib.error.HTTPError) as raised:
            net_tools.requests_urllib(f'{self.base}/always503', _json={'a': 1},
                                      get_json=True, retry=3)
        self.assertEqual(raised.exception.code, 503)
        raised.exception.close()
        self.assertEqual(_Handler.hits['/always503'], 1)

    def test_429_is_retried_even_for_post(self):
        result = net_tools.requests_urllib(f'{self.base}/flaky429', _json={'a': 1},
                                           get_json=True, retry=3)
        self.assertEqual(result, {'echo': {'a': 1}})
        self.assertEqual(_Handler.hits['/flaky429'], 2)

    def test_put_302_is_not_followed_like_urllib(self):
        with self.assertRaises(urllib.error.HTTPError) as raised:
            net_tools.requests_urllib(f'{self.base}/put', _json={'a': 1},
                                      method='PUT', get_json=True)
        self.assertEqual(raised.exception.code, 302)
        raised.exception.close()

    def test_not_poolable_fallback_requests_pending_url(self):
        # A redirect to a non-poolable URL must not replay the original POST.
        pending = net_tools._NotPoolable(
            f'{self.base}/echo', 'POST', json.dumps({'a': 1}).encode(),
            {'Content-type': 'application/json'})
        with mock.patch.object(net_tools, '_pooled_request', side_effect=pending):
            result = net_tools.requests_urllib(f'{self.base}/missing', _json={'a': 2}, get_json=True)
        self.assertEqual(result, {'echo': {'a': 1}})

    def test_redirect_to_unpoolable_carries_pending_request(self):
        # The redirect target, not the original URL, must be handed to urllib;
        # 301/302/303 downgrade the method before the pending request is built.
        payload = json.dumps({'a': 1}).encode()

        class _Reply:
            reason = 'redirect'
            msg = {'Location': 'http://[::1]:8096/target.json'}
            will_close = True
            length = 0

            def __init__(self, status):
                self.status = status

            def read(self, amt=None):
                return b''

        class _Conn:
            def __init__(self, status):
                self.status = status

            def request(self, *args, **kwargs):
                pass

            def getresponse(self):
                return _Reply(self.status)

            def close(self):
                pass

        for status, method, body, keeps_content_type in (
                (301, 'GET', None, False), (302, 'GET', None, False),
                (303, 'GET', None, False), (307, 'POST', payload, True),
                (308, 'POST', payload, True)):
            with self.subTest(status=status):
                with mock.patch.object(net_tools, '_take_http_connection',
                                       return_value=(_Conn(status), False, time.monotonic())):
                    with self.assertRaises(net_tools._NotPoolable) as raised:
                        net_tools._pooled_request(
                            f'{self.base}/echo', 'POST', payload,
                            {'Content-type': 'application/json'}, timeout=1, retry=1)
                pending = raised.exception
                self.assertEqual(pending.url, 'http://[::1]:8096/target.json')
                self.assertEqual(pending.method, method)
                self.assertEqual(pending.body, body)
                self.assertEqual('Content-type' in pending.headers, keeps_content_type)


class PoolCleanupTest(unittest.TestCase):
    def test_idle_sweep_closes_expired_sockets(self):
        class FakeConnection:
            sock = object()
            closed = False

            def close(self):
                self.closed = True

        key = ('http', 'idle.example', 80)
        fake = FakeConnection()
        with net_tools._http_pool_lock:
            net_tools._http_pool[key] = [(fake, time.monotonic() - 1000,
                                          time.monotonic() - 1000)]
        last_sweep = net_tools._HTTP_POOL_LAST_SWEEP
        try:
            net_tools._HTTP_POOL_LAST_SWEEP = 0
            # A synthetic "now" keeps the interval guard testable on hosts whose
            # monotonic clock has not reached the sweep interval yet.
            net_tools._sweep_http_pool(time.monotonic() + net_tools._HTTP_POOL_SWEEP_SEC)
        finally:
            net_tools._HTTP_POOL_LAST_SWEEP = last_sweep
        self.assertTrue(fake.closed)
        with net_tools._http_pool_lock:
            self.assertNotIn(key, net_tools._http_pool)


class _FakeReply:
    reason = 'OK'
    will_close = False

    def __init__(self, status=200, body=b'{}', headers=None):
        self.status = status
        self.body = body
        self.msg = headers or {}
        self.length = len(body)
        self.read_amts = []
        self._offset = 0

    def read(self, amt=None):
        self.read_amts.append(amt)
        if amt is None:
            chunk = self.body[self._offset:]
            self._offset = len(self.body)
            return chunk
        chunk = self.body[self._offset:self._offset + amt]
        self._offset += len(chunk)
        return chunk


class _FakeConn:
    def __init__(self, reply=None, error=None, close_error=None):
        self.reply = reply or _FakeReply()
        self.error = error
        self.close_error = close_error
        self.closed = False
        # 真 socketpair：_connection_has_unread_data 对无 fileno 的
        # 假 sock 保守判死（第六轮），假连接也要有真 fd 才可复用。
        self._pair = socket.socketpair()
        self.sock = self._pair[0]

    def request(self, *args, **kwargs):
        if self.error:
            raise self.error

    def getresponse(self):
        return self.reply

    def close(self):
        self.closed = True
        for sock in self._pair:
            try:
                sock.close()
            except OSError:
                pass
        if self.close_error:
            raise self.close_error


class StaleRetryTest(unittest.TestCase):
    def _run(self, method, reused, retry=1):
        import http.client
        dead = _FakeConn(error=http.client.RemoteDisconnected('gone'))
        alive = _FakeConn()
        born = time.monotonic()
        takes = [(dead, reused, born), (alive, False, born)]
        with mock.patch.object(net_tools, '_take_http_connection', side_effect=takes):
            return net_tools._pooled_request(
                'http://example.com/x', method, None, {}, timeout=1, retry=retry)

    def test_reused_connection_gets_free_retry_for_get(self):
        self.assertEqual(self._run('GET', reused=True), b'{}')

    def test_fresh_connection_failure_counts_against_retry(self):
        with self.assertRaises(ConnectionError):
            self._run('GET', reused=False)

    def test_reused_connection_no_free_retry_for_post(self):
        with self.assertRaises(ConnectionError):
            self._run('POST', reused=True)


class PoolLimitsTest(unittest.TestCase):
    def setUp(self):
        net_tools.close_http_pool()

    def tearDown(self):
        net_tools.close_http_pool()

    def test_total_cap_and_max_life_close_connections(self):
        key = ('http', 'a.example', 80)
        born = time.monotonic()
        net_tools._return_http_connection(key, _FakeConn(), born)
        with mock.patch.object(net_tools, '_HTTP_POOL_MAX_TOTAL', 1):
            overflow = _FakeConn()
            net_tools._return_http_connection(('http', 'b.example', 80), overflow, born)
            self.assertTrue(overflow.closed)
        old = _FakeConn()
        net_tools._return_http_connection(
            key, old, born - net_tools._HTTP_POOL_MAX_LIFE_SEC - 1)
        self.assertTrue(old.closed)

    def test_101_is_not_pooled(self):
        conn = _FakeConn(reply=_FakeReply(status=101, body=b''))
        conn.reply.length = None
        with mock.patch.object(net_tools, '_take_http_connection',
                               return_value=(conn, False, time.monotonic())):
            with self.assertRaises(urllib.error.HTTPError):
                net_tools._pooled_request('http://example.com/x', 'GET', None, {},
                                          timeout=1, retry=1)
        self.assertTrue(conn.closed)
        self.assertEqual(net_tools._http_pool, {})

    def test_unneeded_large_body_is_not_read_or_pooled(self):
        reply = _FakeReply(body=b'x' * 10)
        reply.length = net_tools._HTTP_POOL_REUSE_MAX_BODY + 1
        reply.read = mock.Mock(side_effect=AssertionError('body should not be read'))
        conn = _FakeConn(reply=reply)
        with mock.patch.object(net_tools, '_take_http_connection',
                               return_value=(conn, False, time.monotonic())):
            data = net_tools._pooled_request('http://example.com/x', 'GET', None, {},
                                             timeout=1, retry=1, need_body=False)
        self.assertEqual(data, b'')
        self.assertTrue(conn.closed)


class PoolKeyTest(unittest.TestCase):
    def test_malformed_or_userinfo_urls_are_not_poolable(self):
        for url in ('http://example.com:99999/x', 'http://example.com:abc/x',
                    'http://:pass@example.com/x', 'http://user@example.com/x',
                    'http://' + 'a' * 64 + '.com/x', 'http://exa mple.com/x'):
            self.assertIsNone(net_tools._pool_key(url), url)

    def test_unicode_host_is_idna_encoded(self):
        key = net_tools._pool_key('https://例子.example/x')
        self.assertTrue(key[1].startswith('xn--'))


class ProxyBypassTest(unittest.TestCase):
    def test_local_and_lan_hosts_bypass_proxy(self):
        for url in ('http://127.0.0.1:8096/x', 'https://localhost/x',
                    'http://192.168.1.10:8096/x', 'http://10.0.0.2/x',
                    'http://172.16.0.5/x', 'http://169.254.1.1/x',
                    'https://host.plex.direct:32400/x',
                    'http://nas.local:8096/x', 'http://emby:8096/x',
                    'http://[fd00::1]:8096/x', 'http://[::1]:8096/x',
                    'http://0.0.0.0:8096/x', 'http://[::]:8096/x',
                    'http://[::ffff:192.168.1.1]:8096/x',
                    'http://100.64.1.1:41641/x',  # Tailscale/CGNAT
                    'http://nas.lan:8096/x', 'http://host.home.arpa/x',
                    'http://127.1:8096/x', 'http://0177.0.0.1:8096/x',
                    'http://0300.0250.0.1:8096/x',  # 八进制 192.168.0.1
                    'http://192.168.1:8096/x'):
            self.assertTrue(net_tools._is_bypass_host(url), url)

    def test_public_hosts_use_proxy(self):
        for url in ('https://api.trakt.tv/x', 'http://8.8.8.8/x',
                    'https://example.com/x',
                    'https://example.com/?x=plex.direct',
                    'https://evilplex.direct.attacker.com/x',
                    'http://192.0.2.1/x', 'http://198.18.0.1/x',
                    'http://[2606:4700::1]/x',
                    'http://[::ffff:8.8.8.8]/x',
                    'http://100.128.0.1/x',  # CGNAT 段外
                    'http://8.8.257/x'):  # inet_aton 形式 8.8.1.1
            self.assertFalse(net_tools._is_bypass_host(url), url)


class RedirectCacheTest(unittest.TestCase):
    def setUp(self):
        self._old_raw = net_tools.configs.raw
        raw = ConfigParser()
        raw.read_dict({'dev': {'redirect_expire_minute': 'example:1'}})
        net_tools.configs.raw = raw
        net_tools._redirect_rules_cache = (None, [])
        with net_tools._redirect_cache_lock:
            net_tools._redirect_cache.clear()

    def tearDown(self):
        net_tools.configs.raw = self._old_raw
        net_tools._redirect_rules_cache = (None, [])
        with net_tools._redirect_cache_lock:
            net_tools._redirect_cache.clear()

    def test_malformed_rule_is_ignored_instead_of_raising(self):
        raw = ConfigParser()
        raw.read_dict({'dev': {'redirect_expire_minute': 'bad-entry; example:2'}})
        net_tools.configs.raw = raw
        net_tools._redirect_rules_cache = (None, [])
        rules = net_tools._redirect_expire_rules()
        self.assertEqual([pattern.pattern for pattern, _ in rules], ['example'])

    def test_ttl_is_evaluated_lazily(self):
        key = 'https://example.com/a'
        with net_tools._redirect_cache_lock:
            net_tools._redirect_cache[key] = ('https://cdn/a', time.time() - 61)
        self.assertIsNone(net_tools._redirect_cache_get(key))

    def test_unmatched_key_never_expires(self):
        key = 'https://other.com/a'
        with net_tools._redirect_cache_lock:
            net_tools._redirect_cache[key] = ('https://cdn/a', time.time() - 10 ** 6)
        self.assertEqual(net_tools._redirect_cache_get(key), 'https://cdn/a')


_CREDENTIAL_HEADERS = {
    'Authorization': 'Bearer x', 'X-Emby-Token': 't', 'Cookie': 'c=1',
    'X-Plex-Token': 'p', 'trakt-api-key': 'k', 'Proxy-Authorization': 'Basic y',
    'X-Api-Key': 'a', 'X-Session-Id': 's', 'X-Custom': 'keep',
    # camelCase 拼接名同样是凭据，跨主机必须剥离。
    'X-AccessToken': 'at', 'X-SessionId': 'sid', 'X-CSRFToken': 'csrf',
    'ApiToken': 'api', 'RefreshToken': 'rt', 'X-SecretKey': 'sk',
    'ClientSecret': 'cs', 'X-Signature': 'sig',
    # 含 auth/key 子串的正常头不能误伤。
    'X-Author': 'someone', 'X-Monkey': 'banana'}
_CREDENTIAL_NAMES = ('authorization', 'x-emby-token', 'cookie', 'x-plex-token',
                     'trakt-api-key', 'proxy-authorization', 'x-api-key',
                     'x-session-id', 'x-accesstoken', 'x-sessionid',
                     'x-csrftoken', 'apitoken', 'refreshtoken',
                     'x-secretkey', 'clientsecret', 'x-signature')


class CredentialStripTest(_NetToolsServerBase):
    def _assert_stripped(self, received):
        for name in _CREDENTIAL_NAMES:
            self.assertNotIn(name, received)
        self.assertEqual(received['x-custom'], 'keep')
        self.assertEqual(received['x-author'], 'someone')
        self.assertEqual(received['x-monkey'], 'banana')

    def test_pooled_cross_host_strips_all_credential_headers(self):
        result = net_tools.requests_urllib(
            f'{self.base}/redirect-cross-host',
            headers=dict(_CREDENTIAL_HEADERS), get_json=True)
        self._assert_stripped(result['headers'])

    def test_urllib_res_only_cross_host_strips_credentials(self):
        response = net_tools.requests_urllib(
            f'{self.base}/redirect-cross-host',
            headers=dict(_CREDENTIAL_HEADERS), res_only=True)
        try:
            result = json.loads(response.read().decode())
        finally:
            response.close()
        self._assert_stripped(result['headers'])

    def test_urllib_save_path_cross_host_strips_credentials(self):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, 'sub', 'out.json')
            saved = net_tools.requests_urllib(
                f'{self.base}/redirect-cross-host',
                headers=dict(_CREDENTIAL_HEADERS), save_path=path)
            self.assertEqual(saved, path)
            with open(path, encoding='utf-8') as file:
                result = json.load(file)
        self._assert_stripped(result['headers'])

    def test_proxy_path_cross_host_strips_credentials(self):
        # 不 mock _is_bypass_host：example.com 是公网走代理，
        # 重定向到 localhost 后按 bypass 规则直连。
        proxy = f'127.0.0.1:{self.server.server_port}'
        result = net_tools.requests_urllib(
            f'http://example.com:{self.server.server_port}'
            '/redirect-cross-host',
            headers=dict(_CREDENTIAL_HEADERS), get_json=True,
            http_proxy=proxy)
        # 确实走了代理（absolute-form 请求），且凭据在跨主机跳被剥离。
        self.assertTrue(any(p.startswith('http://example.com')
                            for p in _Handler.raw_paths), _Handler.raw_paths)
        self.assertIn('/json', _Handler.raw_paths)  # LAN 目标直连
        self._assert_stripped(result['headers'])

    def test_lan_redirect_to_public_goes_through_proxy(self):
        # 初始 LAN 直连池化，重定向跳到公网时必须回退 urllib 走代理，
        # 不能池化直连绕过代理。
        proxy = f'127.0.0.1:{self.server.server_port}'
        result = net_tools.requests_urllib(
            f'{self.base}/redirect-to-public',
            headers=dict(_CREDENTIAL_HEADERS), get_json=True,
            http_proxy=proxy, timeout=3, retry=1)
        self.assertTrue(any(p.startswith('http://example.com')
                            for p in _Handler.raw_paths), _Handler.raw_paths)
        self._assert_stripped(result['headers'])

    def test_same_host_redirect_keeps_all_headers(self):
        result = net_tools.requests_urllib(
            f'{self.base}/redirect', headers=dict(_CREDENTIAL_HEADERS),
            get_json=True)
        for name in _CREDENTIAL_NAMES:
            self.assertIn(name, result['headers'])


class NonHttpRedirectTest(_NetToolsServerBase):
    def test_pooled_redirect_to_file_or_ftp_is_refused(self):
        for endpoint in ('/redirect-file', '/redirect-ftp'):
            with self.subTest(endpoint=endpoint):
                with self.assertRaises(urllib.error.HTTPError) as raised:
                    net_tools.requests_urllib(f'{self.base}{endpoint}',
                                              get_json=True)
                self.assertEqual(raised.exception.code, 302)
                raised.exception.close()

    def test_urllib_redirect_to_file_is_refused(self):
        with self.assertRaises(urllib.error.HTTPError) as raised:
            net_tools.requests_urllib(f'{self.base}/redirect-file',
                                      res_only=True)
        self.assertEqual(raised.exception.code, 302)
        raised.exception.close()

    def test_save_path_redirect_to_file_writes_nothing(self):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, 'out.txt')
            with self.assertRaises(urllib.error.HTTPError):
                net_tools.requests_urllib(f'{self.base}/redirect-file',
                                          save_path=path)
            self.assertFalse(os.path.exists(path))

    def test_direct_non_http_url_is_connection_error(self):
        for url in ('file:///etc/hosts', 'ftp://example.com/x',
                    'example.com/x'):
            with self.subTest(url=url):
                with self.assertRaises(ConnectionError):
                    net_tools.requests_urllib(url, decode=True)

    def test_get_redirect_url_refuses_file_target(self):
        url = f'{self.base}/redirect-file'
        self.assertEqual(net_tools.get_redirect_url(url), url)


class RetryBudgetTest(_NetToolsServerBase):
    def test_retry_after_nan_does_not_crash(self):
        result = net_tools.requests_urllib(f'{self.base}/flaky503-nan',
                                           get_json=True, retry=3)
        self.assertEqual(result['path'], '/flaky503-nan')
        self.assertEqual(_Handler.hits['/flaky503-nan'], 2)

    def test_retry_delay_sanitizes_malformed_values(self):
        for raw in ('nan', 'inf', '-inf', 'garbage', None):
            delay = net_tools._retry_delay({'Retry-After': raw}, 1)
            self.assertEqual(delay, 0.1, raw)
        self.assertEqual(net_tools._retry_delay({'Retry-After': '-5'}, 1), 0.0)
        self.assertEqual(net_tools._retry_delay({'Retry-After': '100'}, 1), 5.0)
        from email.utils import formatdate
        future = formatdate(time.time() + 3, usegmt=True)
        delay = net_tools._retry_delay({'Retry-After': future}, 1)
        self.assertTrue(1.5 < delay <= 3.0, delay)

    def test_backoff_sleep_is_capped_by_timeout(self):
        busy = _FakeConn(reply=_FakeReply(
            status=503, body=b'{}', headers={'Retry-After': '5'}))
        alive = _FakeConn()
        born = time.monotonic()
        with mock.patch.object(net_tools, '_take_http_connection',
                               side_effect=[(busy, False, born),
                                            (alive, False, born)]), \
                mock.patch.object(net_tools.time, 'sleep') as sleep:
            data = net_tools._pooled_request(
                'http://example.com/x', 'GET', None, {}, timeout=0.2, retry=2)
        self.assertEqual(data, b'{}')
        sleep.assert_called_once_with(0.2)

    def test_retry_budget_is_cumulative_across_redirects(self):
        with self.assertRaises(urllib.error.HTTPError) as raised:
            net_tools.requests_urllib(f'{self.base}/chain1',
                                      get_json=True, retry=2)
        self.assertEqual(raised.exception.code, 503)
        raised.exception.close()
        self.assertEqual(_Handler.hits['/chain1'], 2)
        self.assertEqual(_Handler.hits['/chain2'], 1)

    def test_redirect_chain_succeeds_with_enough_budget(self):
        result = net_tools.requests_urllib(f'{self.base}/chain1',
                                           get_json=True, retry=3)
        self.assertEqual(result['path'], '/json')
        self.assertEqual(_Handler.hits['/chain1'], 2)
        self.assertEqual(_Handler.hits['/chain2'], 2)

    def test_urllib_path_transient_503_retried_404_not(self):
        response = net_tools.requests_urllib(f'{self.base}/flaky503',
                                             res_only=True, retry=3)
        response.close()
        self.assertEqual(_Handler.hits['/flaky503'], 2)
        with self.assertRaises(urllib.error.HTTPError) as raised:
            net_tools.requests_urllib(f'{self.base}/always503',
                                      res_only=True, retry=2)
        self.assertEqual(raised.exception.code, 503)
        raised.exception.close()
        self.assertEqual(_Handler.hits['/always503'], 2)
        # 404 不是瞬时错误：urllib 路径只打一次。
        with self.assertRaises(urllib.error.HTTPError) as raised:
            net_tools.requests_urllib(f'{self.base}/missing',
                                      res_only=True, retry=3)
        self.assertEqual(raised.exception.code, 404)
        raised.exception.close()
        self.assertEqual(_Handler.hits['/missing'], 1)

    def test_post_http_error_is_not_retried_on_either_path(self):
        for kwargs in ({'get_json': True}, {'res_only': True}):
            _Handler.hits = {}
            with self.assertRaises(urllib.error.HTTPError) as raised:
                net_tools.requests_urllib(f'{self.base}/missing',
                                          _json={'a': 1}, retry=3, **kwargs)
            self.assertEqual(raised.exception.code, 404)
            raised.exception.close()
            self.assertEqual(_Handler.hits['/missing'], 1, kwargs)


class NonIdempotentRetryTest(unittest.TestCase):
    def _run_pooled(self, method, errors, retry=3):
        born = time.monotonic()
        takes = [(_FakeConn(error=error), False, born) for error in errors]
        takes.append((_FakeConn(), False, born))
        take = mock.Mock(side_effect=takes)
        with mock.patch.object(net_tools, '_take_http_connection', take):
            try:
                result = net_tools._pooled_request(
                    'http://example.com/x', method, b'{}', {},
                    timeout=1, retry=retry)
            except Exception as e:
                return e, take.call_count
            return result, take.call_count

    def test_post_transport_failures_are_not_retried(self):
        import http.client
        for error, expected in (
                (http.client.RemoteDisconnected('gone'), ConnectionError),
                (socket.timeout('slow'), TimeoutError),
                (ConnectionResetError('reset'), ConnectionError)):
            with self.subTest(error=type(error).__name__):
                result, calls = self._run_pooled('POST', [error])
                self.assertIsInstance(result, expected)
                self.assertEqual(calls, 1)

    def test_post_incomplete_read_is_not_retried(self):
        import http.client

        class _Truncated(_FakeConn):
            def getresponse(self):
                raise http.client.IncompleteRead(b'partial')

        born = time.monotonic()
        take = mock.Mock(side_effect=[(_Truncated(), False, born),
                                      (_FakeConn(), False, born)])
        with mock.patch.object(net_tools, '_take_http_connection', take):
            with self.assertRaises(ConnectionError):
                net_tools._pooled_request('http://example.com/x', 'POST',
                                          b'{}', {}, timeout=1, retry=3)
        self.assertEqual(take.call_count, 1)

    def test_post_connect_failures_are_retried(self):
        for error in (ConnectionRefusedError('refused'),
                      socket.gaierror('dns')):
            with self.subTest(error=type(error).__name__):
                result, calls = self._run_pooled('POST', [error])
                self.assertEqual(result, b'{}')
                self.assertEqual(calls, 2)

    def test_get_transport_failure_still_retried(self):
        import http.client
        result, calls = self._run_pooled(
            'GET', [http.client.RemoteDisconnected('gone')], retry=2)
        self.assertEqual(result, b'{}')
        self.assertEqual(calls, 2)

    def test_urllib_post_transport_failure_not_retried(self):
        opener = mock.Mock()
        opener.open.side_effect = urllib.error.URLError(
            ConnectionResetError('reset'))
        budget = net_tools._RetryBudget(3, 1)
        with mock.patch.object(net_tools, '_build_http_opener',
                               return_value=opener):
            with self.assertRaises(ConnectionError):
                net_tools._urllib_request('http://example.com/x', 'POST',
                                          b'{}', {}, 1, budget, True, '')
        self.assertEqual(opener.open.call_count, 1)

    def test_urllib_post_connect_failure_retried(self):
        opener = mock.Mock()
        opener.open.side_effect = [
            urllib.error.URLError(ConnectionRefusedError('refused')),
            mock.Mock()]
        budget = net_tools._RetryBudget(3, 1)
        with mock.patch.object(net_tools, '_build_http_opener',
                               return_value=opener):
            response = net_tools._urllib_request(
                'http://example.com/x', 'POST', b'{}', {}, 1, budget, True, '')
        self.assertIsNotNone(response)
        self.assertEqual(opener.open.call_count, 2)


class MalformedUrlTest(_NetToolsServerBase):
    def test_malformed_urls_raise_connection_error(self):
        for url in ('http://127.0.0.1:abc/x', 'http://127.0.0.1:0/x',
                    'http://127.0.0.1:99999/x', 'http://[::1/x',
                    'http://exa mple.com/x'):
            with self.subTest(url=url):
                with self.assertRaises(ConnectionError):
                    net_tools.requests_urllib(url, get_json=True)

    def test_port_zero_is_not_rewritten(self):
        self.assertIsNone(net_tools._pool_key('http://example.com:0/x'))
        self.assertIsNone(net_tools._origin('http://example.com:0/x'))


class ErrorBodyTest(_NetToolsServerBase):
    def test_error_body_preserved_when_body_not_needed(self):
        # 不传 decode/get_json 时 need_body=False，错误体仍须可读。
        with self.assertRaises(urllib.error.HTTPError) as raised:
            net_tools.requests_urllib(f'{self.base}/missing')
        self.assertIn(b'missing', raised.exception.read())
        raised.exception.close()

    def test_error_body_preserved_unknown_length(self):
        with self.assertRaises(urllib.error.HTTPError) as raised:
            net_tools.requests_urllib(f'{self.base}/error-unknown-length')
        self.assertEqual(raised.exception.read(),
                         b'error-body-unknown-length')
        raised.exception.close()

    def test_big_error_body_is_capped(self):
        # 池化（get_json/无 body）与 urllib（res_only/save_path）都限量。
        for kwargs in ({'get_json': True}, {}, {'res_only': True}):
            with self.assertRaises(urllib.error.HTTPError) as raised:
                net_tools.requests_urllib(f'{self.base}/big-error', **kwargs)
            self.assertEqual(len(raised.exception.read()),
                             net_tools._ERROR_BODY_MAX, kwargs)
            self.assertEqual(raised.exception.code, 404)
            raised.exception.close()
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, 'out.bin')
            with self.assertRaises(urllib.error.HTTPError) as raised:
                net_tools.requests_urllib(f'{self.base}/big-error',
                                          save_path=path)
            self.assertEqual(len(raised.exception.read()),
                             net_tools._ERROR_BODY_MAX)
            raised.exception.close()
            self.assertFalse(os.path.exists(path))

    def test_redirect_body_read_is_capped(self):
        reply = _FakeReply(status=302, body=b'x' * 200000,
                           headers={'Location': '/json'})
        data, consumed = net_tools._read_pooled_body(reply, 302, True)
        self.assertEqual(len(data), net_tools._ERROR_BODY_MAX)
        self.assertFalse(consumed)
        self.assertEqual(reply.read_amts, [net_tools._ERROR_BODY_MAX])

    def test_big_redirect_body_followed_on_both_paths(self):
        # 真实大 body 重定向：池化与 urllib 都只读上限并成功跟随。
        result = net_tools.requests_urllib(f'{self.base}/redirect-big-body',
                                           get_json=True)
        self.assertEqual(result['path'], '/json')
        response = net_tools.requests_urllib(f'{self.base}/redirect-big-body',
                                             res_only=True)
        try:
            self.assertEqual(json.loads(response.read().decode())['path'],
                             '/json')
        finally:
            response.close()

    def test_unneeded_body_is_not_read_on_urllib_path(self):
        response = mock.Mock()
        response.read.side_effect = AssertionError('body should not be read')
        with mock.patch.object(net_tools, '_urllib_request',
                               return_value=response):
            self.assertIsNone(net_tools.requests_urllib(
                'http://example.com/big-ok', http_proxy='127.0.0.1:1'))
        response.close.assert_called_once_with()

    def test_short_read_is_not_consumed(self):
        # 声明 100 字节只到 10 字节就 EOF：死连接不能回池。
        reply = _FakeReply(status=302, body=b'0123456789',
                           headers={'Location': '/json'})
        reply.length = 100
        data, consumed = net_tools._read_pooled_body(reply, 302, True)
        self.assertEqual(data, b'0123456789')
        self.assertFalse(consumed)


class GetRedirectUrlTest(_NetToolsServerBase):
    def setUp(self):
        super().setUp()
        with net_tools._redirect_cache_lock:
            net_tools._redirect_cache.clear()

    def test_relative_and_protocol_relative_location(self):
        self.assertEqual(
            net_tools.get_redirect_url(f'{self.base}/redirect-relative'),
            f'{self.base}/final')
        self.assertEqual(
            net_tools.get_redirect_url(
                f'{self.base}/redirect-protocol-relative'),
            f'http://localhost:{self.server.server_port}/final')

    def test_303_and_307_location_extracted_in_skip_mode(self):
        for endpoint in ('/redirect-303', '/redirect-307'):
            with self.subTest(endpoint=endpoint):
                self.assertEqual(
                    net_tools.get_redirect_url(f'{self.base}{endpoint}'),
                    f'{self.base}/final')

    def test_follow_chain_returns_final_not_intermediate(self):
        self.assertEqual(
            net_tools.get_redirect_url(f'{self.base}/chain-302-301',
                                       follow_redirect=True),
            f'{self.base}/final')


class UrllibRedirectSemanticsTest(_NetToolsServerBase):
    def test_post_307_followed_with_body_on_urllib_path(self):
        response = net_tools.requests_urllib(
            f'{self.base}/redirect-307-echo', _json={'a': 1}, res_only=True)
        try:
            result = json.loads(response.read().decode())
        finally:
            response.close()
        self.assertEqual(result, {'echo': {'a': 1}})

    def test_head_redirect_keeps_head_on_urllib_path(self):
        response = net_tools.requests_urllib(
            f'{self.base}/redirect-head', method='HEAD', res_only=True)
        response.close()
        self.assertEqual(_Handler.hits.get('HEAD:/json'), 1)
        self.assertNotIn('/json', _Handler.raw_paths)

    def test_redirect_to_port_zero_is_connection_error(self):
        with self.assertRaises(ConnectionError):
            net_tools.requests_urllib(f'{self.base}/redirect-port-zero',
                                      res_only=True, retry=3)
        self.assertEqual(_Handler.hits['/redirect-port-zero'], 1)


class UserinfoTest(_NetToolsServerBase):
    def test_userinfo_becomes_authorization_header(self):
        import base64
        url = (f'http://alice:secretpw@127.0.0.1:'
               f'{self.server.server_port}/json')
        result = net_tools.requests_urllib(url, get_json=True)
        expected = 'Basic ' + base64.b64encode(b'alice:secretpw').decode()
        self.assertEqual(result['headers']['authorization'], expected)

    def test_explicit_authorization_wins_over_userinfo(self):
        url, headers = net_tools._extract_userinfo(
            'http://alice:secretpw@example.com/x',
            {'Authorization': 'Bearer keep'})
        self.assertEqual(url, 'http://example.com/x')
        self.assertEqual(headers, {'Authorization': 'Bearer keep'})

    def test_password_not_in_exception_message(self):
        with self.assertRaises(ConnectionError) as raised:
            net_tools.requests_urllib(
                'http://alice:secretpw@127.0.0.1:abc/x', get_json=True)
        self.assertNotIn('secretpw', str(raised.exception))


class MiscFixTest(_NetToolsServerBase):
    def test_explicit_get_with_json_still_posts(self):
        result = net_tools.requests_urllib(
            f'{self.base}/echo', _json={'a': 1}, method='GET', get_json=True)
        self.assertEqual(result, {'echo': {'a': 1}})

    def test_request_headers_keep_case_but_lookup_insensitive(self):
        req = net_tools._make_request(
            'http://example.com/x',
            headers={'Content-Type': 'application/json',
                     'X-AccessToken': 't'})
        self.assertIn('X-AccessToken', req.headers)
        self.assertTrue(req.has_header('Content-type'))
        self.assertEqual(req.get_header('Content-type'),
                         'application/json')

    def test_retry_delay_huge_attempt_does_not_overflow(self):
        self.assertEqual(net_tools._retry_delay({}, 10 ** 6), 1.0)
        self.assertEqual(net_tools._retry_delay(None, 10 ** 6), 1.0)

    def test_bare_integer_and_home_suffix_bypass_rules(self):
        self.assertFalse(net_tools._is_bypass_host('http://134744072/x'))
        self.assertTrue(net_tools._is_bypass_host('http://2130706433/x'))
        self.assertTrue(net_tools._is_bypass_host('http://nas.home/x'))
        self.assertFalse(net_tools._is_bypass_host('http://example.home.com/x'))

    def test_take_connection_leaves_no_empty_bucket(self):
        net_tools.close_http_pool()
        key = ('http', 'a.example', 80)
        conn = _FakeConn()
        conn.sock = mock.Mock()
        conn.sock.pending.return_value = 0
        conn.sock.fileno.return_value = conn._pair[0].fileno()
        with net_tools._http_pool_lock:
            net_tools._http_pool[key] = [(conn, time.monotonic(),
                                          time.monotonic())]
        taken, reused, _ = net_tools._take_http_connection(key, timeout=1)
        self.assertIs(taken, conn)
        self.assertTrue(reused)
        self.assertNotIn(key, net_tools._http_pool)


class PoolReturnTest(unittest.TestCase):
    def setUp(self):
        net_tools.close_http_pool()

    def tearDown(self):
        net_tools.close_http_pool()

    def test_overflow_leaves_no_empty_bucket(self):
        born = time.monotonic()
        net_tools._return_http_connection(('http', 'a.example', 80),
                                          _FakeConn(), born)
        with mock.patch.object(net_tools, '_HTTP_POOL_MAX_TOTAL', 1):
            overflow = _FakeConn()
            net_tools._return_http_connection(('http', 'b.example', 80),
                                              overflow, born)
        self.assertTrue(overflow.closed)
        self.assertNotIn(('http', 'b.example', 80), net_tools._http_pool)

    def test_close_error_does_not_mask_success(self):
        reply = _FakeReply()
        reply.will_close = True
        conn = _FakeConn(reply=reply, close_error=OSError('close failed'))
        with mock.patch.object(net_tools, '_take_http_connection',
                               return_value=(conn, False, time.monotonic())):
            data = net_tools._pooled_request('http://example.com/x', 'GET',
                                             None, {}, timeout=1, retry=1)
        self.assertEqual(data, b'{}')
        self.assertTrue(conn.closed)

    def test_return_close_error_is_swallowed(self):
        conn = _FakeConn(close_error=OSError('close failed'))
        with mock.patch.object(net_tools, '_HTTP_POOL_MAX_TOTAL', 0):
            net_tools._return_http_connection(('http', 'a.example', 80),
                                              conn, time.monotonic())
        self.assertTrue(conn.closed)
        self.assertEqual(net_tools._http_pool, {})


class FourthReviewNetTest(_NetToolsServerBase):
    """第四轮审查修复的回归测试（旧代码上应失败）。"""

    def test_credential_header_name_variants_are_stripped(self):
        variants = {
            'X-accesstoken': 'a', 'x-csrftoken': 'b', 'clientsecret': 'c',
            'X-ACCESSTOKEN': 'd', 'X-AUTHTOKEN': 'e', 'X-SESSIONID': 'f',
            'X.Api.Key': 'g', 'X.Access.Token': 'h', 'X-JWT': 'i',
            'X-Bearer': 'j', 'X-HMAC': 'k', 'X-Sign': 'l',
            'X-Passphrase': 'm', 'X-OTP': 'n', 'X-Tokens': 'o',
            'X-Token2': 'p', 'X-Custom': 'keep', 'X-Author': 'someone',
            'X-Monkey': 'banana', 'X-Keyboard': 'qwerty'}
        result = net_tools.requests_urllib(
            f'{self.base}/redirect-cross-host', headers=variants,
            get_json=True)
        received = result['headers']
        for name in variants:
            if name in ('X-Custom', 'X-Author', 'X-Monkey', 'X-Keyboard'):
                self.assertIn(name.lower(), received, name)
            else:
                self.assertNotIn(name.lower(), received, name)

    def test_masking_covers_bot_plex_and_userinfo_variants(self):
        cases = [
            ('https://api.telegram.org/bot123456:AAsecret/sendMessage',
             'AAsecret'),
            ('http://plex:32400/:/timeline?X-Plex-Token=plextoken&x=1',
             'plextoken'),
            ('http://user:pass@word@example.com/x', 'pass@word'),
            ('http://user:pa ss@example.com/x', 'pa ss'),
            ('//user:secretpw@example.com/x', 'secretpw'),
            ('proxy user:secretpw@proxy.example:8080', 'secretpw'),
            ('Authorization: Bearer bearertoken', 'bearertoken'),
            ('ftp://user:secretpw@example.com/x', 'secretpw'),
        ]
        for text, secret in cases:
            with self.subTest(text=text):
                self.assertNotIn(secret, net_tools._mask_url_userinfo(text))

    def test_non_http_redirect_message_has_no_password(self):
        # 池化路径：异常 msg 只写 scheme，不带目标 URL 密码。
        reply = _FakeReply(status=302, body=b'{}', headers={
            'Location': 'ftp://user:secretpw@example.com/x'})
        conn = _FakeConn(reply=reply)
        with mock.patch.object(net_tools, '_take_http_connection',
                               return_value=(conn, False, time.monotonic())):
            with self.assertRaises(urllib.error.HTTPError) as raised:
                net_tools._pooled_request('http://example.com/x', 'GET',
                                          None, {}, timeout=1, retry=1)
        self.assertNotIn('secretpw', str(raised.exception))
        self.assertNotIn('secretpw', raised.exception.msg)
        raised.exception.close()

    def test_get_redirect_url_301_first_hop_and_cache_modes(self):
        with net_tools._redirect_cache_lock:
            net_tools._redirect_cache.clear()
        url = f'{self.base}/chain-301-302'
        # skip 先行缓存第一跳，follow 不能命中 skip 的缓存。
        self.assertEqual(net_tools.get_redirect_url(url),
                         f'{self.base}/step302')
        self.assertEqual(
            net_tools.get_redirect_url(url, follow_redirect=True),
            f'{self.base}/final')
        # 反过来 skip 也不能拿到 follow 的最终目标。
        self.assertEqual(net_tools.get_redirect_url(url),
                         f'{self.base}/step302')

    def test_redirect_location_with_space_both_paths(self):
        result = net_tools.requests_urllib(
            f'{self.base}/redirect-space', get_json=True)
        self.assertIn('%20', result['path'])
        response = net_tools.requests_urllib(
            f'{self.base}/redirect-space', res_only=True)
        try:
            result = json.loads(response.read().decode())
        finally:
            response.close()
        self.assertIn('%20', result['path'])
        self.assertEqual(
            net_tools.get_redirect_url(f'{self.base}/redirect-space'),
            f'{self.base}/final%20space?x=a%20b')

    def test_safe_url_quotes_query_and_fragment(self):
        self.assertEqual(
            net_tools.safe_url('http://example.com/a b?x=1 2&y=中文#节 1'),
            'http://example.com/a%20b?x=1%202&y=%E4%B8%AD%E6%96%87'
            '#%E8%8A%82%201')

    def test_urllib_retry_uses_pending_method_and_url(self):
        # POST 302 -> GET /flaky503 首次 503：按 GET 幂等重试，
        # 且只重试 pending 目标，不重放 POST。
        response = net_tools.requests_urllib(
            f'{self.base}/post-302-flaky', _json={'a': 1},
            res_only=True, retry=3)
        response.close()
        self.assertEqual(_Handler.hits['/post-302-flaky'], 1)
        self.assertEqual(_Handler.hits['/flaky503'], 2)

    def test_urllib_307_retry_does_not_replay_origin_post(self):
        with self.assertRaises(ConnectionError):
            net_tools.requests_urllib(
                f'{self.base}/post-307-refused', _json={'a': 1},
                res_only=True, retry=2, timeout=2)
        self.assertEqual(_Handler.hits['/post-307-refused'], 1)

    def test_redirect_limit_unified_both_paths(self):
        for kwargs in ({'get_json': True}, {'res_only': True}):
            _Handler.hits = {}
            with self.assertRaises(ConnectionError):
                net_tools.requests_urllib(f'{self.base}/loop-a',
                                          retry=1, **kwargs)
            total = _Handler.hits['/loop-a'] + _Handler.hits['/loop-b']
            self.assertEqual(total, net_tools._MAX_REDIRECTS + 1, kwargs)

    def test_fallback_redirect_count_not_reset(self):
        # 池化已跟随 10 跳后回退 urllib：下一跳即超限，不清零重数。
        with self.assertRaises(ConnectionError):
            net_tools._urllib_request(
                f'{self.base}/loop-a', 'GET', None, {}, 2,
                net_tools._RetryBudget(1, 2), True, '',
                redirects=net_tools._MAX_REDIRECTS)
        self.assertEqual(_Handler.hits['/loop-a'], 1)

    def test_transport_failure_backs_off_both_paths(self):
        # 两次失败：退避递增 0.1 -> 0.2，两条路径一致（只验首次
        # 退避测不出 attempt 计数接线错误）。
        born = time.monotonic()
        takes = [(_FakeConn(error=ConnectionRefusedError('refused')),
                  False, born),
                 (_FakeConn(error=ConnectionRefusedError('refused')),
                  False, born),
                 (_FakeConn(), False, born)]
        with mock.patch.object(net_tools, '_take_http_connection',
                               side_effect=takes), \
                mock.patch.object(net_tools.time, 'sleep') as sleep:
            net_tools._pooled_request('http://example.com/x', 'GET',
                                      None, {}, timeout=5, retry=3)
        self.assertEqual([c.args[0] for c in sleep.call_args_list],
                         [0.1, 0.2])
        opener = mock.Mock()
        opener.open.side_effect = [
            urllib.error.URLError(ConnectionRefusedError('refused')),
            urllib.error.URLError(ConnectionRefusedError('refused')),
            mock.Mock()]
        with mock.patch.object(net_tools, '_build_http_opener',
                               return_value=opener), \
                mock.patch.object(net_tools.time, 'sleep') as sleep:
            net_tools._urllib_request('http://example.com/x', 'GET', None,
                                      {}, 5, net_tools._RetryBudget(3, 5),
                                      True, '')
        self.assertEqual([c.args[0] for c in sleep.call_args_list],
                         [0.1, 0.2])

    def test_take_connection_closes_expired_before_alive(self):
        net_tools.close_http_pool()
        key = ('http', 'a.example', 80)
        alive, expired = _FakeConn(), _FakeConn()
        alive.sock = mock.Mock()
        alive.sock.pending.return_value = 0
        alive.sock.fileno.return_value = alive._pair[0].fileno()
        now = time.monotonic()
        with net_tools._http_pool_lock:
            # pop 从尾部取：expired 在尾部先被弹出、alive 在其后。
            net_tools._http_pool[key] = [(alive, now, now),
                                         (expired, now - 1000, now - 1000)]
        taken, reused, _ = net_tools._take_http_connection(key, timeout=1)
        self.assertIs(taken, alive)
        self.assertTrue(reused)
        self.assertTrue(expired.closed)

    def test_short_read_connection_not_pooled(self):
        reply = _FakeReply(status=200, body=b'0123456789')
        reply.length = 100
        conn = _FakeConn(reply=reply)
        with mock.patch.object(net_tools, '_take_http_connection',
                               return_value=(conn, False, time.monotonic())):
            net_tools._pooled_request('http://example.com/x', 'GET', None,
                                      {}, timeout=1, retry=1,
                                      need_body=False)
        self.assertTrue(conn.closed)
        self.assertEqual(net_tools._http_pool, {})

    def test_chunked_truncation_semantics(self):
        import http.client

        class _TruncatedReply(_FakeReply):
            def read(self, amt=None):
                raise http.client.IncompleteRead(b'partial-body')

        # 错误状态：保留 partial 抛带状态码的 HTTPError，不重试整请求。
        conn = _FakeConn(reply=_TruncatedReply(status=404, body=b''))
        conn.reply.length = None
        with mock.patch.object(net_tools, '_take_http_connection',
                               return_value=(conn, False, time.monotonic())):
            with self.assertRaises(urllib.error.HTTPError) as raised:
                net_tools._pooled_request('http://example.com/x', 'GET',
                                          None, {}, timeout=1, retry=3)
        self.assertEqual(raised.exception.code, 404)
        self.assertEqual(raised.exception.read(), b'partial-body')
        raised.exception.close()
        self.assertTrue(conn.closed)
        # 2xx 且不需要 body：截断不抛错，连接不回池。
        conn = _FakeConn(reply=_TruncatedReply(status=200, body=b''))
        conn.reply.length = 100
        with mock.patch.object(net_tools, '_take_http_connection',
                               return_value=(conn, False, time.monotonic())):
            data = net_tools._pooled_request(
                'http://example.com/x', 'GET', None, {}, timeout=1,
                retry=1, need_body=False)
        self.assertEqual(data, b'partial-body')
        self.assertTrue(conn.closed)
        self.assertEqual(net_tools._http_pool, {})

    def test_overread_connection_not_pooled(self):
        left, right = socket.socketpair()
        try:
            right.sendall(b'EXTRA')
            conn = _FakeConn()
            conn.sock = left
            with mock.patch.object(
                    net_tools, '_take_http_connection',
                    return_value=(conn, False, time.monotonic())):
                net_tools._pooled_request('http://example.com/x', 'GET',
                                          None, {}, timeout=1, retry=1)
            self.assertTrue(conn.closed)
            self.assertEqual(net_tools._http_pool, {})
        finally:
            left.close()
            right.close()

    def test_error_body_read_amount_is_capped(self):
        # 验读取量而非只验结果长度：实现退化为全量 read 时应失败。
        read_amts = []

        class _FakeError:
            url, code, msg, headers = 'http://example.com/x', 404, 'nf', {}

            def read(self, amt=None):
                read_amts.append(amt)
                return b'x' * (amt or 0)

            def close(self):
                pass

        capped = net_tools._cap_http_error(_FakeError())
        self.assertEqual(read_amts, [net_tools._ERROR_BODY_MAX])
        capped.close()
        # 重定向 handler 读 fp 同样限量。
        fp = mock.Mock()
        fp.read.return_value = b''
        handler = net_tools._SafeRedirectHandler()
        req = net_tools._make_request('http://example.com/a', method='GET')
        new = handler.redirect_request(req, fp, 302, 'found', {},
                                       'http://example.com/b')
        self.assertIsNotNone(new)
        fp.read.assert_called_once_with(net_tools._ERROR_BODY_MAX)

    def test_userinfo_urllib_redirect_ipv6_and_percent(self):
        import base64
        expected = 'Basic ' + base64.b64encode(b'alice:secretpw').decode()
        # urllib 路径初始 userinfo。
        response = net_tools.requests_urllib(
            f'http://alice:secretpw@127.0.0.1:{self.server.server_port}'
            '/json', res_only=True)
        try:
            result = json.loads(response.read().decode())
        finally:
            response.close()
        self.assertEqual(result['headers']['authorization'], expected)
        # 重定向目标自带 userinfo：两条路径都提取为 Authorization。
        for kwargs in ({'get_json': True}, {'res_only': True}):
            if kwargs.get('res_only'):
                response = net_tools.requests_urllib(
                    f'{self.base}/redirect-userinfo', **kwargs)
                try:
                    result = json.loads(response.read().decode())
                finally:
                    response.close()
            else:
                result = net_tools.requests_urllib(
                    f'{self.base}/redirect-userinfo', **kwargs)
            self.assertEqual(result['headers']['authorization'], expected,
                             kwargs)
        # IPv6 + 百分号编码凭据。
        url, headers = net_tools._extract_userinfo(
            'http://alice%40corp:p%40ss%3Aw@[::1]:8096/x')
        self.assertEqual(url, 'http://[::1]:8096/x')
        expected = 'Basic ' + base64.b64encode(
            b'alice@corp:p@ss:w').decode()
        self.assertEqual(headers['Authorization'], expected)

    def test_password_not_in_log_output(self):
        # 假队列的 get 阻塞到测试结束：打印线程即使切到假队列也
        # 抢不走记录（旧测试换真 SimpleQueue 与打印线程竞态）。
        from utils.configs import MyLogger
        release = threading.Event()
        recorded = []

        class _BlockingQueue:
            def put(self, item):
                recorded.append(item)

            def get(self):
                release.wait(5)
                return '', ''

        old_queue = MyLogger._log_queue
        MyLogger._log_queue = _BlockingQueue()
        try:
            net_tools.logger.error(
                'urllib http://plex:32400/:/timeline'
                '?X-Plex-Token=plextoken')
        finally:
            MyLogger._log_queue = old_queue
            release.set()
        # 其他线程的日志也可能落进假队列：只断言目标行存在且
        # 所有记录都不含 token。
        self.assertTrue(any('timeline' in text for text, _ in recorded))
        for text, _ in recorded:
            self.assertNotIn('plextoken', text)

    def test_proxy_bypass_embedded_ipv4_forms(self):
        for url in ('http://[64:ff9b::192.168.1.1]/x',      # NAT64
                    'http://[64:ff9b:1:a00:0:100::]/x',     # 本地 NAT64 10.0.0.1
                    'http://[2002:c0a8:101::]/x',           # 6to4
                    'http://[2001:0:0:0:0:0:3f57:fefe]/x',  # Teredo 192.168.1.1
                    'http://[::192.168.1.1]/x'):            # 兼容形式
            self.assertTrue(net_tools._is_bypass_host(url), url)
        self.assertFalse(net_tools._is_bypass_host(
            'http://[64:ff9b::8.8.8.8]/x'))
        self.assertFalse(net_tools._is_bypass_host(
            'http://[2002:808:808::]/x'))

    def test_multi_hop_lan_to_public_uses_proxy(self):
        proxy = f'127.0.0.1:{self.server.server_port}'
        result = net_tools.requests_urllib(
            f'{self.base}/redirect-lan-again', get_json=True,
            http_proxy=proxy, timeout=3, retry=1)
        self.assertTrue(any(p.startswith('http://example.com')
                            for p in _Handler.raw_paths),
                        _Handler.raw_paths)
        self.assertEqual(result['path'], '/json')

    def test_case_insensitive_headers_write_and_delete(self):
        headers = net_tools._CaseInsensitiveHeaders(
            {'Proxy-Authorization': 'Basic old', 'X-A': '1'})
        headers['Proxy-authorization'] = 'Basic new'
        self.assertEqual(list(headers), ['X-A', 'Proxy-authorization'])
        self.assertEqual(headers.pop('PROXY-AUTHORIZATION'), 'Basic new')
        headers.setdefault('x-a', '2')
        self.assertEqual(headers['X-A'], '1')
        del headers['x-A']
        self.assertEqual(dict(headers), {})

    def test_ssl_context_follows_config(self):
        import ssl as ssl_module
        # 模块全局 ssl_context 是导入时快照、热更新后过期，已删除。
        self.assertFalse(hasattr(net_tools, 'ssl_context'))
        old_raw = net_tools.configs.raw
        net_tools._ssl_context_cache = (None, None)
        try:
            raw = ConfigParser()
            raw.read_dict({'dev': {'skip_certificate_verify': 'yes'}})
            net_tools.configs.raw = raw
            context = net_tools._get_ssl_context()
            self.assertFalse(context.check_hostname)
            self.assertEqual(context.verify_mode, ssl_module.CERT_NONE)
            self.assertGreaterEqual(context.minimum_version,
                                    ssl_module.TLSVersion.TLSv1_2)
            raw = ConfigParser()
            raw.read_dict({'dev': {'skip_certificate_verify': 'no'}})
            net_tools.configs.raw = raw
            self.assertIsNone(net_tools._get_ssl_context())
            # 切回 yes 必须重建而非命中旧缓存对象。
            raw = ConfigParser()
            raw.read_dict({'dev': {'skip_certificate_verify': 'yes'}})
            net_tools.configs.raw = raw
            rebuilt = net_tools._get_ssl_context()
            self.assertIsNot(rebuilt, context)
            self.assertFalse(rebuilt.check_hostname)
        finally:
            net_tools.configs.raw = old_raw
            net_tools._ssl_context_cache = (None, None)


class FifthReviewNetTest(_NetToolsServerBase):
    """第五轮审查修复的回归测试（旧代码上应失败）。"""

    def test_credential_header_adjacent_variants(self):
        variants = {
            'Authorisation': 'a', 'X-Authorisation': 'b',
            'Authorization2': 'c', 'X-Authorization2': 'd',
            'X-Pass': 'e', 'X-Passcode': 'f', 'X-Sig': 'g',
            'DPoP': 'h', 'X-Custom': 'keep', 'X-Turkey': 'dinner',
            'X-Hockey': 'game', 'X-Author': 'someone',
            'X-Monkey': 'banana', 'X-Keyboard': 'qwerty'}
        result = net_tools.requests_urllib(
            f'{self.base}/redirect-cross-host', headers=variants,
            get_json=True)
        received = result['headers']
        keep = ('X-Custom', 'X-Turkey', 'X-Hockey', 'X-Author',
                'X-Monkey', 'X-Keyboard')
        for name in variants:
            if name in keep:
                self.assertIn(name.lower(), received, name)
            else:
                self.assertNotIn(name.lower(), received, name)

    def test_proxy_bypass_siit_embedded_ipv4(self):
        self.assertTrue(net_tools._is_bypass_host(
            'http://[::ffff:0:192.168.1.1]/x'))
        self.assertFalse(net_tools._is_bypass_host(
            'http://[::ffff:0:8.8.8.8]/x'))

    def test_redirect_handler_reuse_resets_per_request(self):
        handler = net_tools.FollowHTTPRedirectHandler()
        opener = net_tools._build_http_opener('', handler)
        for _ in range(net_tools._MAX_REDIRECTS + 2):
            response = opener.open(f'{self.base}/redirect', timeout=5)
            try:
                result = json.loads(response.read().decode())
            finally:
                response.close()
            self.assertEqual(result['path'], '/json')

    def test_fallback_wiring_carries_redirect_count(self):
        # requests_urllib 接线：池化已跟随 MAX 跳后回退，urllib
        # 下一跳即超限（redirects=e.redirects 漏写时这里会循环
        # 11 次而不是 1 次）。
        pending = net_tools._NotPoolable(
            f'{self.base}/loop-a', 'GET', None, {},
            redirects=net_tools._MAX_REDIRECTS)
        with mock.patch.object(net_tools, '_pooled_request',
                               side_effect=pending):
            with self.assertRaises(ConnectionError):
                net_tools.requests_urllib(f'{self.base}/missing',
                                          get_json=True, retry=1)
        self.assertEqual(_Handler.hits['/loop-a'], 1)

    def _rst_server(self, response):
        """原始 socket 服务端：发 response 后延迟 RST 关闭。"""
        import struct
        listener = socket.socket()
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind(('127.0.0.1', 0))
        listener.listen(5)
        hits = []

        def serve():
            try:
                while True:
                    conn, _ = listener.accept()
                    hits.append(1)
                    conn.settimeout(2)
                    try:
                        conn.recv(65536)
                    except OSError:
                        pass
                    conn.sendall(response)
                    time.sleep(0.3)  # 让客户端先读到头与 partial
                    conn.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER,
                                    struct.pack('ii', 1, 0))
                    conn.close()
            except OSError:
                pass

        thread = threading.Thread(target=serve, daemon=True)
        thread.start()
        self.addCleanup(listener.close)
        return f'http://127.0.0.1:{listener.getsockname()[1]}', hits

    def test_chunked_rst_truncation_semantics(self):
        # 404 chunked 中途 RST：带状态码 HTTPError、不整请求重试。
        base, hits = self._rst_server(
            b'HTTP/1.1 404 Not Found\r\n'
            b'Transfer-Encoding: chunked\r\n\r\n'
            b'5\r\nhello\r\n5\r\nhel')
        with self.assertRaises(urllib.error.HTTPError) as raised:
            net_tools._pooled_request(base + '/x', 'GET', None, {},
                                      timeout=5, retry=3)
        self.assertEqual(raised.exception.code, 404)
        self.assertIn(b'hello', raised.exception.read())
        raised.exception.close()
        self.assertEqual(len(hits), 1)
        # 302 chunked 中途 RST：照常跟随重定向。
        base, hits = self._rst_server(
            b'HTTP/1.1 302 Found\r\n'
            + f'Location: {self.base}/final\r\n'.encode()
            + b'Transfer-Encoding: chunked\r\n\r\n'
            b'5\r\nhello\r\n5\r\nhel')
        data = net_tools._pooled_request(base + '/x', 'GET', None, {},
                                         timeout=5, retry=1)
        self.assertIn(b'/final', data)
        # 200 不需要 body + CL 截断 RST + POST：请求已成功不抛错。
        net_tools.close_http_pool()  # 清掉 302 目标回池的连接
        base, hits = self._rst_server(
            b'HTTP/1.1 200 OK\r\nContent-Length: 100\r\n\r\n'
            b'0123456789')
        net_tools._pooled_request(base + '/x', 'POST', b'{}', {},
                                  timeout=5, retry=1, need_body=False)
        self.assertEqual(net_tools._http_pool, {})

    def test_rst_mock_truncation_branches(self):
        class _RstReply(_FakeReply):
            def read(self, amt=None):
                raise ConnectionResetError('rst')

        conn = _FakeConn(reply=_RstReply(status=503, body=b''))
        conn.reply.length = None
        with mock.patch.object(net_tools, '_take_http_connection',
                               return_value=(conn, False,
                                             time.monotonic())):
            with self.assertRaises(urllib.error.HTTPError) as raised:
                net_tools._pooled_request('http://example.com/x', 'GET',
                                          None, {}, timeout=1, retry=1)
        self.assertEqual(raised.exception.code, 503)
        raised.exception.close()

    def test_overread_delayed_arrival_rejected_on_borrow(self):
        left, right = socket.socketpair()
        try:
            conn = _FakeConn()
            conn.sock = left
            key = ('http', 'a.example', 80)
            now = time.monotonic()
            with net_tools._http_pool_lock:
                net_tools._http_pool[key] = [(conn, now, now)]
            right.sendall(b'EXTRA')  # 回池后才到达的过读字节
            sentinel = _FakeConn()
            with mock.patch.object(net_tools, '_new_http_connection',
                                   return_value=sentinel):
                taken, reused, _ = net_tools._take_http_connection(
                    key, timeout=1)
            self.assertIs(taken, sentinel)
            self.assertFalse(reused)
            self.assertTrue(conn.closed)
        finally:
            left.close()
            right.close()

    def test_overread_check_survives_select_fd_limit(self):
        # fd >= FD_SETSIZE 时 select 抛 ValueError：poll 路径仍
        # 能查出未读字节（旧实现吞异常返回 False）。
        left, right = socket.socketpair()
        try:
            conn = _FakeConn()
            conn.sock = left
            self.assertFalse(net_tools._connection_has_unread_data(conn))
            right.sendall(b'EXTRA')
            with mock.patch.object(net_tools.select, 'select',
                                   side_effect=ValueError('fd too large')):
                self.assertTrue(
                    net_tools._connection_has_unread_data(conn))
        finally:
            left.close()
            right.close()

    def test_update_and_downloader_prints_are_masked(self):
        import io
        from contextlib import redirect_stdout
        from utils import downloader as downloader_module
        from utils import update as update_module
        output = io.StringIO()
        with mock.patch.object(update_module.configs, 'script_proxy',
                               'user:secretpw@proxy.example:8080'), \
                mock.patch.object(update_module, 'requests_urllib',
                                  side_effect=RuntimeError('stop')), \
                redirect_stdout(output):
            with self.assertRaises(RuntimeError):
                update_module.main()
        self.assertNotIn('secretpw', output.getvalue())
        # downloader get_size 无 Content-Length 时打印响应头。
        dl = object.__new__(downloader_module.Downloader)
        dl.size, dl.url, dl.id = None, 'http://example.com/x', 'x'
        resp = mock.Mock()
        resp.getheader.return_value = None
        resp.headers = {'Set-Cookie': 'id=secretcookie'}
        output = io.StringIO()
        with mock.patch.object(downloader_module, 'requests_urllib',
                               return_value=resp), \
                redirect_stdout(output):
            with self.assertRaises(TypeError):
                dl.get_size()
        self.assertNotIn('secretcookie', output.getvalue())


if __name__ == '__main__':
    unittest.main()


class SixthReviewNetTest(_NetToolsServerBase):
    """第六轮审查修复的回归测试（旧代码上应失败）。"""

    def test_credential_header_weak_stem_family_stripped(self):
        strip = ('X-Pwd2', 'X-Key2', 'xpass', 'X-Pass2', 'X-Sig2',
                 'X-Keys', 'Userpwd', 'Dbpass', 'Masterpwd', 'X-Sign2',
                 'X-Private2', 'Sessid', 'Sid', 'Phpsessid',
                 'Connect.Sid', 'x|pass', 'Authorisation',
                 'Authentication')
        keep = ('WWW-Authenticate', 'Authenticate', 'X-Token-Count',
                'Signature-Algorithm', 'Public-Key', 'Secretary',
                'Tokenizer', 'X-Custom', 'X-Author', 'X-Monkey')
        headers = {name: 'v' for name in strip + keep}
        result = net_tools._headers_for_redirect(
            'http://a.example/x', 'http://b.example/x', headers)
        for name in strip:
            self.assertNotIn(name, result, name)
        for name in keep:
            self.assertIn(name, result, name)

    def test_weak_stem_headers_stripped_cross_host_integration(self):
        variants = {'X-Pwd2': 'a', 'X-Key2': 'b', 'Sessid': 'c',
                    'WWW-Authenticate': 'Basic realm="x"',
                    'X-Token-Count': '3', 'Public-Key': 'pub',
                    'X-Custom': 'keep'}
        result = net_tools.requests_urllib(
            f'{self.base}/redirect-cross-host', headers=variants,
            get_json=True)
        received = result['headers']
        for name in ('x-pwd2', 'x-key2', 'sessid'):
            self.assertNotIn(name, received, name)
        for name in ('www-authenticate', 'x-token-count', 'public-key',
                     'x-custom'):
            self.assertIn(name, received, name)

    def test_truncated_body_error_family(self):
        import ssl as ssl_module

        class RaisingReply(_FakeReply):
            def __init__(self, error):
                super().__init__(status=200, body=b'x' * 10)
                self.error = error

            def read(self, amt=None):
                raise self.error

            read1 = read

        errors = (ConnectionAbortedError('aborted'),
                  ssl_module.SSLError('tls'),
                  ssl_module.SSLEOFError('eof'),
                  ValueError('invalid chunk size'))
        for error in errors:
            for status, need_body in ((404, True), (302, True),
                                      (200, False)):
                with self.subTest(error=type(error).__name__,
                                  status=status):
                    data, consumed = net_tools._read_pooled_body(
                        RaisingReply(error), status, need_body)
                    self.assertEqual(data, b'')
                    self.assertFalse(consumed)

    def test_unread_check_fileno_failure_is_conservative(self):
        conn = _FakeConn()
        try:
            conn.sock = mock.Mock()
            conn.sock.pending.return_value = 0
            conn.sock.fileno.side_effect = OSError('closed')
            self.assertTrue(net_tools._connection_has_unread_data(conn))
            conn.sock = mock.Mock()
            conn.sock.pending.return_value = 0
            conn.sock.fileno.return_value = -1
            self.assertTrue(net_tools._connection_has_unread_data(conn))
            conn.sock = None
            self.assertTrue(net_tools._connection_has_unread_data(conn))
        finally:
            conn.close()

    def test_overread_check_with_real_high_fd(self):
        # 真造 fd >= FD_SETSIZE：select 在此抛 ValueError，poll
        # 路径必须仍能查出未读字节（旧假绿测试 mock 掉 select，
        # 删掉 poll 分支也能靠 except 返回 True 通过）。
        if not hasattr(net_tools.select, 'poll'):
            self.skipTest('no select.poll')
        left, right = socket.socketpair()
        high = None
        try:
            try:
                os.dup2(left.fileno(), 1025)
            except OSError:
                self.skipTest('cannot dup2 to high fd')
            high = socket.socket(fileno=1025)
            conn = _FakeConn()
            conn.sock = high
            try:
                self.assertFalse(
                    net_tools._connection_has_unread_data(conn))
                right.sendall(b'EXTRA')
                self.assertTrue(
                    net_tools._connection_has_unread_data(conn))
            finally:
                conn.close()
        finally:
            left.close()
            right.close()
            if high is not None:
                try:
                    high.close()
                except OSError:
                    pass

    def test_redirect_handler_reuse_direct_request_resets_pending(self):
        handler = net_tools.FollowHTTPRedirectHandler()
        opener = net_tools._build_http_opener('', handler)
        response = opener.open(f'{self.base}/redirect', timeout=5)
        response.read()
        response.close()
        self.assertIsNotNone(handler.state.pending)
        # 直达请求（不重定向）后 pending/跳数必须重置，
        # 不能残留上一条链的目标。
        response = opener.open(f'{self.base}/json', timeout=5)
        response.read()
        response.close()
        self.assertIsNone(handler.state.pending)
        self.assertEqual(handler.state.redirects, 0)
        # 之后再跟随重定向仍正常（跳数从 0 计）。
        for _ in range(net_tools._MAX_REDIRECTS + 2):
            response = opener.open(f'{self.base}/redirect', timeout=5)
            try:
                result = json.loads(response.read().decode())
            finally:
                response.close()
            self.assertEqual(result['path'], '/json')

    def test_update_and_downloader_prints_mask_idn_and_bytes(self):
        import io
        from contextlib import redirect_stdout
        from utils import downloader as downloader_module
        from utils import update as update_module
        output = io.StringIO()
        with mock.patch.object(
                update_module.configs, 'script_proxy',
                'user:secretpw@münchen.de:8080'), \
                mock.patch.object(update_module, 'requests_urllib',
                                  side_effect=RuntimeError('stop')), \
                redirect_stdout(output):
            with self.assertRaises(RuntimeError):
                update_module.main()
        self.assertNotIn('secretpw', output.getvalue())
        dl = object.__new__(downloader_module.Downloader)
        dl.size, dl.url, dl.id = None, 'http://example.com/x', 'x'
        resp = mock.Mock()
        resp.getheader.return_value = None
        resp.headers = {b'X-Api-Key': b'secretcookie',
                        'Set-Cookie': 'id=secretcookie2'}
        output = io.StringIO()
        with mock.patch.object(downloader_module, 'requests_urllib',
                               return_value=resp), \
                redirect_stdout(output):
            with self.assertRaises(TypeError):
                dl.get_size()
        self.assertNotIn('secretcookie', output.getvalue())
