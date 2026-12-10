import json
import os
import sys
import threading
import time
import unittest
import urllib.error
from configparser import ConfigParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from utils import net_tools  # noqa: E402


class _Handler(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'
    connections = 0
    hits = {}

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

    def _hit(self):
        type(self).hits[self.path] = type(self).hits.get(self.path, 0) + 1
        return type(self).hits[self.path]

    def do_GET(self):
        if self.path == '/redirect':
            self._send(302, {}, {'Location': '/json'})
        elif self.path == '/redirect-cross-host':
            port = self.server.server_port
            self._send(307, {}, {'Location': f'http://localhost:{port}/json'})
        elif self.path == '/flaky503':
            if self._hit() == 1:
                self._send(503, {'error': 'busy'}, {'Retry-After': '0'})
            else:
                self._send(200, {'path': self.path})
        elif self.path == '/always503':
            self._hit()
            self._send(503, {'error': 'busy'}, {'Retry-After': '0'})
        elif self.path == '/multiple':
            self._send(300, {'choices': []})
        elif self.path.startswith('/json'):
            self._send(200, {'path': self.path,
                             'headers': {k.lower(): v for k, v in self.headers.items()}})
        else:
            self._send(404, {'error': 'missing'})

    def do_POST(self):
        length = int(self.headers.get('Content-Length', 0))
        body = json.loads(self.rfile.read(length) or b'{}')
        if self.path == '/always503':
            self._hit()
            self._send(503, {'error': 'busy'}, {'Retry-After': '0'})
        elif self.path == '/flaky429' and self._hit() == 1:
            self._send(429, {'error': 'slow down'}, {'Retry-After': '0'})
        else:
            self._send(200, {'echo': body})

    def do_PUT(self):
        length = int(self.headers.get('Content-Length', 0))
        self.rfile.read(length)
        self._send(302, {}, {'Location': '/json'})


class NetToolsTest(unittest.TestCase):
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
        net_tools.close_http_pool()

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
            msg = {'Location': 'file:///tmp/target.json'}
            will_close = True
            length = 0

            def __init__(self, status):
                self.status = status

            def read(self):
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
                self.assertEqual(pending.url, 'file:///tmp/target.json')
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

    def read(self):
        return self.body


class _FakeConn:
    sock = object()

    def __init__(self, reply=None, error=None):
        self.reply = reply or _FakeReply()
        self.error = error
        self.closed = False

    def request(self, *args, **kwargs):
        if self.error:
            raise self.error

    def getresponse(self):
        return self.reply

    def close(self):
        self.closed = True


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
                    'http://[fd00::1]:8096/x', 'http://[::1]:8096/x'):
            self.assertTrue(net_tools._is_bypass_host(url), url)

    def test_public_hosts_use_proxy(self):
        for url in ('https://api.trakt.tv/x', 'http://8.8.8.8/x',
                    'https://example.com/x',
                    'https://example.com/?x=plex.direct',
                    'https://evilplex.direct.attacker.com/x',
                    'http://192.0.2.1/x', 'http://198.18.0.1/x',
                    'http://[2606:4700::1]/x'):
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


if __name__ == '__main__':
    unittest.main()
