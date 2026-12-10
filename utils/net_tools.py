import atexit
import http.client
import io
import ipaddress
import json
import math
import os.path
import re
import socket
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Union

from utils.configs import configs, MyLogger

ssl_context = ssl.SSLContext() if configs.raw.getboolean('dev', 'skip_certificate_verify', fallback=False) else None
bangumi_api_cache = {'cache_time': time.time(), 'bangumi': None}
sync_third_party_done_ids = {'trakt': [],
                             'bangumi': [],
                             'simkl': []}

logger = MyLogger()

# Keep-alive HTTP connection pool. urllib opens a fresh TCP+TLS connection per
# request, which dominates the latency of the many small JSON calls made while
# starting playback. Each idle connection is owned by one request at a time;
# stale entries are dropped on borrow and a failed keep-alive is retried once
# with a fresh connection (idempotent methods only, see _pooled_request).
_HTTP_POOL_IDLE_SEC = 90
_HTTP_POOL_MAX_IDLE = 4        # per host
_HTTP_POOL_MAX_TOTAL = 32      # idle connections across all hosts
_HTTP_POOL_MAX_LIFE_SEC = 600  # recycle even busy connections (IP/cert changes)
_HTTP_POOL_REUSE_MAX_BODY = 1024 * 1024  # larger bodies are read but not pooled
_HTTP_POOL_SWEEP_SEC = 30
_IDEMPOTENT_METHODS = frozenset(('GET', 'HEAD', 'PUT', 'DELETE', 'OPTIONS', 'TRACE'))
_TRANSIENT_STATUSES = frozenset((429, 502, 503, 504))
# 错误/重定向响应体只保留这么多：够看错误信息，又不让大 body 占内存。
_ERROR_BODY_MAX = 64 * 1024
# 请求头中携带凭据的部分，跨主机/降级重定向时必须剥离。名单之外再按
# 词段模式匹配：浏览器侧合并进来的任意头（如 X-Session-Id、X-Api-Key）
# 只要名字里带 token/auth/key 等词段就剥离，名单式枚举天然会漏项。
_SENSITIVE_HEADERS = frozenset((
    'authorization', 'proxy-authorization', 'cookie', 'set-cookie', 'host',
    'x-emby-token', 'x-emby-authorization', 'x-plex-token', 'trakt-api-key',
    'x-api-key', 'api-key', 'apikey', 'x-auth-token', 'x-access-token'))
_SENSITIVE_HEADER_RE = re.compile(
    r'(^|[-_])(token|auth|authorization|cookie|secret|password|passwd|'
    r'credential|session|apikey|api[-_]?key|key)([-_]|$)', re.IGNORECASE)


def _is_sensitive_header(name):
    name = str(name).lower()
    return name in _SENSITIVE_HEADERS or bool(_SENSITIVE_HEADER_RE.search(name))


class _RetryBudget:
    """跨重定向累计的重试预算，池化与 urllib 两条路径共用同一份。

    ``retry`` 是失败/瞬时响应允许的总尝试次数（重定向本身不计数，
    否则 retry=1 时连一次 302 都跟不了）；退避睡眠单次不超过调用方
    的 ``timeout``，总睡眠因此被 ``timeout * (retry - 1)`` 界住，
    不会因重定向跳数重置而爆炸。
    """

    def __init__(self, retry, timeout):
        self.retry = max(1, int(retry)) if retry else 1
        self.timeout = timeout if timeout and math.isfinite(timeout) and timeout > 0 else 5.0
        self.failures = 0
        self.stale_retry_used = False

    def can_retry(self):
        return self.failures + 1 < self.retry

    def note_failure(self):
        self.failures += 1

    def sleep_before_retry(self, response_headers, attempt):
        delay = min(_retry_delay(response_headers, attempt), self.timeout)
        if delay > 0:
            time.sleep(delay)
_HTTP_POOL_LAST_SWEEP = 0.0
_http_pool = {}
_http_pool_lock = threading.Lock()


class _NotPoolable(Exception):
    """The (possibly redirected) URL needs urllib's protocol support.

    Carries the pending request so the fallback can issue it directly instead
    of replaying the original one (which may be a non-idempotent POST).
    """

    def __init__(self, url, method='GET', body=None, headers=None):
        super().__init__(url)
        self.url = url
        self.method = method
        self.body = body
        self.headers = headers or {}

    def as_request(self):
        # A bodyless POST/PUT/PATCH still needs Content-Length: 0 for some
        # servers, which urllib adds only when data is not None.
        body = self.body
        if body is None and self.method in ('POST', 'PUT', 'PATCH'):
            body = b''
        return urllib.request.Request(self.url, data=body, method=self.method,
                                      headers=dict(self.headers))


# Redirect URL cache: key -> (target_url, inserted_at). TTL is evaluated
# lazily on read, so expired entries disappear even when no background thread
# is scanning the cache.
_redirect_cache = {}
_redirect_cache_lock = threading.Lock()
_redirect_rules_cache = (None, [])


def tg_notify(msg, silence=False):
    base_url = configs.raw.get('tg_notify', 'base_url', fallback='https://api.telegram.org')
    bot_token = configs.raw.get('tg_notify', 'bot_token', fallback='')
    chat_id = configs.raw.get('tg_notify', 'chat_id', fallback='')
    silence_time = configs.ini_str_split('tg_notify', 'silence_time', fallback='')
    if not bot_token:
        return
    if not chat_id and msg == '_get_chat_id':
        res = requests_urllib(f'{base_url}/bot{bot_token}/getUpdates', get_json=True, timeout=8)
        print(res, f'\n_get_chat_id')
        if result := res['result']:
            from_id = result[0]['message']['from']['id']
            chat_id = result[0]['message']['chat']['id']
            if from_id == chat_id:
                msg = f'`chat_id = {chat_id}`'
    if not chat_id:
        return
    if msg == '_get_chat_id':
        msg = f'message test success\n`chat_id = {chat_id}`\nneed to set `get_chat_id = no`'
    if silence_time:
        silence_time = [range(int(start), int(end)) for (start, end) in
                        [time_range.split('-') for time_range in silence_time]]
        silence_time = [str(hour) for hours in silence_time for hour in hours]
        silence = True if time.strftime('%H') in silence_time else False

    if not msg:
        return
    requests_urllib(f'{base_url}/bot{bot_token}/sendMessage',
                    params={'chat_id': chat_id, 'text': msg, 'disable_notification': silence,
                            'parse_mode': 'MarkdownV2'}, decode=True, timeout=8)


def safe_url(url):
    try:
        parts = urllib.parse.urlsplit(url)
    except ValueError:  # 畸形 URL 交给 urllib 路径报错，不在这里崩
        return url
    quoted_path = urllib.parse.quote(parts.path, safe="/%")
    return urllib.parse.urlunsplit((
        parts.scheme,
        parts.netloc,
        quoted_path,
        parts.query,
        parts.fragment,
    ))


# 明确列出局域网段，不用 is_private（它还包含文档段/基准段等公网地址）。
# 100.64.0.0/10 是 CGNAT 共享段，Tailscale 的 100.x 地址在此段内，
# 代理也路由不到，按 LAN 处理。0.0.0.0/:: 是“本机”的常见写法。
_BYPASS_NETWORKS = tuple(ipaddress.ip_network(net) for net in (
    '127.0.0.0/8', '10.0.0.0/8', '172.16.0.0/12', '192.168.0.0/16',
    '169.254.0.0/16', '100.64.0.0/10', '0.0.0.0/32',
    '::1/128', '::/128', 'fe80::/10', 'fc00::/7'))


def _parse_inet_aton(host):
    """Parse inet_aton-style IPv4 forms (``127.1``, ``0177.0.0.1``, hex parts).

    ``socket``/urllib resolve these as addresses, so the bypass decision
    must see the same address; otherwise a LAN target written this way
    would be sent to the proxy. Only dotted forms are parsed here: a bare
    number is more likely a hostname and keeps the no-dot rule below.
    Returns an ``IPv4Address`` or ``None``.
    """
    parts = host.split('.')
    if not 2 <= len(parts) <= 4:
        return None
    values = []
    for part in parts:
        try:
            if part.lower().startswith('0x'):
                value = int(part, 16)
            elif len(part) > 1 and part.startswith('0'):
                value = int(part, 8)
            elif part.isdigit():
                value = int(part, 10)
            else:
                return None
        except ValueError:
            return None
        if value < 0:
            return None
        values.append(value)
    # inet_aton: 前面的段各占一字节，最后一段占剩余全部字节。
    if any(value > 255 for value in values[:-1]):
        return None
    last_bits = 8 * (5 - len(values))
    if values[-1] >= 1 << last_bits:
        return None
    addr = values[-1]
    for index, value in enumerate(values[:-1]):
        addr |= value << (24 - 8 * index)
    return ipaddress.IPv4Address(addr)


def _ip_bypasses_proxy(ip):
    # IPv4-mapped IPv6（::ffff:192.168.1.1）按内嵌的 IPv4 判断。
    mapped = getattr(ip, 'ipv4_mapped', None)
    if mapped is not None:
        ip = mapped
    return any(ip.version == net.version and ip in net for net in _BYPASS_NETWORKS)


def _is_bypass_host(url):
    """Loopback, LAN, link-local and Plex-direct hosts never use a proxy."""
    try:
        host = (urllib.parse.urlsplit(url).hostname or '').rstrip('.').lower()
    except ValueError:
        return False
    if not host:
        return False
    # 先按地址判断（含 inet_aton 形式），再按主机名规则。
    try:
        return _ip_bypasses_proxy(ipaddress.ip_address(host))
    except ValueError:
        pass
    if (ip := _parse_inet_aton(host)) is not None:
        return _ip_bypasses_proxy(ip)
    # localhost、mDNS（.local）、家用路由的 .lan/.home.arpa、无点主机名
    # （nas、emby）与 Plex 直连域名。
    return host == 'localhost' or host == 'plex.direct' \
        or host.endswith(('.localhost', '.local', '.lan', '.home.arpa',
                          '.plex.direct')) \
        or ('.' not in host and ':' not in host)


def _pool_key(url):
    """``(scheme, host, port)`` for poolable URLs, else ``None``.

    Anything the pool cannot reproduce faithfully (userinfo, IPv6, a
    malformed port or an unencodable host) returns ``None`` so the caller
    falls back to urllib instead of raising or silently dropping parts.
    """
    try:
        parts = urllib.parse.urlsplit(url)
        scheme = parts.scheme.lower()
        host = parts.hostname
        if scheme not in ('http', 'https') or not host \
                or parts.username is not None or parts.password is not None:
            return None
        if ':' in host or any(c.isspace() for c in host):
            return None  # IPv6: let urllib keep the Host header correct
        if parts.port == 0:
            return None  # 显式 :0 是畸形端口，不能静默改成默认端口
        port = parts.port or (443 if scheme == 'https' else 80)
        host = host.encode('idna').decode('ascii')
    except (ValueError, UnicodeError):
        return None
    return scheme, host, port


def _new_http_connection(key, timeout):
    scheme, host, port = key  # host 已在 _pool_key 里转成 IDNA
    if scheme == 'https':
        return http.client.HTTPSConnection(host, port, timeout=timeout, context=ssl_context)
    return http.client.HTTPConnection(host, port, timeout=timeout)


def _close_connections(connections):
    for conn in connections:
        try:
            conn.close()
        except OSError:
            pass


def _pool_entry_alive(entry, now):
    conn, stamp, born = entry
    return conn.sock is not None and now - stamp <= _HTTP_POOL_IDLE_SEC \
        and now - born <= _HTTP_POOL_MAX_LIFE_SEC


def _sweep_http_pool(now):
    """Drop idle sockets that outlived their TTL/lifetime and empty buckets."""
    global _HTTP_POOL_LAST_SWEEP
    if now - _HTTP_POOL_LAST_SWEEP < _HTTP_POOL_SWEEP_SEC:
        return
    _HTTP_POOL_LAST_SWEEP = now
    expired = []
    with _http_pool_lock:
        for key in list(_http_pool):
            alive = []
            for entry in _http_pool[key]:
                if _pool_entry_alive(entry, now):
                    alive.append(entry)
                else:
                    expired.append(entry[0])
            if alive:
                _http_pool[key] = alive
            else:
                del _http_pool[key]
    _close_connections(expired)


def _drop_idle_connections(key):
    """Discard all idle sockets for `key` (e.g. after a server restart)."""
    with _http_pool_lock:
        idle = _http_pool.pop(key, [])
    _close_connections(entry[0] for entry in idle)


def _take_http_connection(key, timeout):
    """Return ``(connection, reused, born_at)`` for `key`."""
    now = time.monotonic()
    _sweep_http_pool(now)
    expired = []
    with _http_pool_lock:
        idle = _http_pool.get(key)
        while idle:
            entry = idle.pop()
            if _pool_entry_alive(entry, now):
                conn = entry[0]
                conn.timeout = timeout
                try:
                    conn.sock.settimeout(timeout)
                except OSError:
                    pass
                return conn, True, entry[2]
            expired.append(entry[0])
    _close_connections(expired)
    return _new_http_connection(key, timeout), False, now


def _return_http_connection(key, conn, born):
    now = time.monotonic()
    _sweep_http_pool(now)
    with _http_pool_lock:
        idle = _http_pool.get(key, [])
        total = sum(len(bucket) for bucket in _http_pool.values())
        if len(idle) < _HTTP_POOL_MAX_IDLE and total < _HTTP_POOL_MAX_TOTAL \
                and now - born <= _HTTP_POOL_MAX_LIFE_SEC:
            # 先判上限再建桶，溢出时不留空桶。
            _http_pool.setdefault(key, []).append((conn, now, born))
            return
    _close_connections([conn])


def close_http_pool():
    """Best-effort close of every idle keep-alive connection (shutdown/tests).

    Bounded lock wait so interpreter shutdown cannot hang when a worker thread
    still holds the pool lock; the sockets are then left to interpreter teardown.
    """
    if not _http_pool_lock.acquire(timeout=1):
        logger.debug('http pool lock busy, skip close')
        return
    try:
        idle = [entry[0] for bucket in _http_pool.values() for entry in bucket]
        _http_pool.clear()
    finally:
        _http_pool_lock.release()
    _close_connections(idle)


def _reset_locks_after_fork():
    """A forked child must not reuse sockets or locks owned by the parent."""
    global _http_pool_lock, _redirect_cache_lock, _HTTP_POOL_LAST_SWEEP
    _http_pool.clear()
    _redirect_cache.clear()
    _http_pool_lock = threading.Lock()
    _redirect_cache_lock = threading.Lock()
    _HTTP_POOL_LAST_SWEEP = 0.0


if hasattr(os, 'register_at_fork'):
    os.register_at_fork(after_in_child=_reset_locks_after_fork)
atexit.register(close_http_pool)


def _request_target(url):
    parts = urllib.parse.urlsplit(url)
    target = parts.path or '/'
    if parts.query:
        target += '?' + parts.query
    return target


def _retry_delay(response_headers, attempt):
    """退避秒数：优先 Retry-After（上限 5 秒），否则指数退避。

    服务端给的畸形值（nan/inf/负数/乱码）一律当作没给，绝不能让
    ``time.sleep(nan)`` 把请求崩成 ValueError；HTTP-date 形式也认。
    """
    fallback = min(0.1 * 2 ** max(attempt - 1, 0), 1.0)
    try:
        raw = response_headers.get('Retry-After')
    except AttributeError:
        return fallback
    if raw is None:
        return fallback
    try:
        delay = float(raw)
    except (TypeError, ValueError):
        delay = None
    if delay is None:
        try:
            from email.utils import parsedate_to_datetime
            when = parsedate_to_datetime(str(raw))
            delay = when.timestamp() - time.time() if when else None
        except (TypeError, ValueError, OverflowError):
            delay = None
    if delay is None or not math.isfinite(delay):
        return fallback
    return min(max(delay, 0.0), 5.0)


def _origin(url):
    try:
        parts = urllib.parse.urlsplit(url)
        scheme = parts.scheme.lower()
        if not parts.hostname or parts.port == 0:
            return None
        return scheme, parts.hostname, parts.port or (443 if scheme == 'https' else 80)
    except ValueError:
        return None


def _validate_http_url(url):
    """只允许 http/https 且主机/端口合法，否则抛契约内的 ConnectionError。

    初始 URL 与重定向目标都过这一关：file://、ftp:// 等 scheme 绝不
    跟随（否则恶意/被攻陷的服务器能让客户端读本地文件），畸形端口
    （abc、:0、超范围）也不能穿透成 InvalidURL/ValueError。
    """
    try:
        parts = urllib.parse.urlsplit(url)
        scheme = parts.scheme.lower()
        host = parts.hostname
        port = parts.port  # 畸形/超范围端口在这里抛 ValueError
    except ValueError as e:
        raise ConnectionError(f'invalid url: {url!r} ({e})') from None
    if scheme not in ('http', 'https') or not host \
            or any(c.isspace() for c in host) or port == 0:
        raise ConnectionError(f'invalid url: {url!r}')
    return url


def _headers_for_redirect(old_url, new_url, headers):
    """同主机且不降级时原样保留；跨主机/https→http 时剥离凭据头。"""
    old, new = _origin(old_url), _origin(new_url)
    downgrade = old and new and old[0] == 'https' and new[0] == 'http'
    # 同主机同端口，或 http:80 -> https:443 的默认端口升级，视为同一服务。
    same_service = old and new and old[1] == new[1] and (
        old[2] == new[2] or (old[0], old[2], new[0], new[2]) == ('http', 80, 'https', 443))
    if same_service and not downgrade:
        return headers
    return {k: v for k, v in headers.items() if not _is_sensitive_header(k)}


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    """urllib 路径的重定向：只跟随 http/https，跨主机/降级剥离凭据头。

    标准库默认会把 Authorization 等头原样复制到新主机、还允许跳到
    ftp://；这里与池化路径用同一套 ``_headers_for_redirect`` 规则。
    """

    def redirect_request(self, req, fp, code, msg, hdrs, newurl):
        if urllib.parse.urlsplit(newurl).scheme.lower() not in ('http', 'https'):
            return None  # 交给默认错误处理抛 HTTPError，绝不跟随
        new = super().redirect_request(req, fp, code, msg, hdrs, newurl)
        if new is None:
            return None
        keep = _headers_for_redirect(req.full_url, newurl, dict(new.headers))
        new.headers = keep
        # 重定向响应体没人需要：限量读掉并关闭，避免标准库 fp.read()
        # 把大 body 全量读入内存。走到这里说明方法/状态允许跟随。
        try:
            fp.read(_ERROR_BODY_MAX)
        except Exception:
            pass
        try:
            fp.close()
        except Exception:
            pass
        return new


class _BypassProxyHandler(urllib.request.ProxyHandler):
    """LAN/loopback 目标直连，包括重定向跳到的 LAN 地址。"""

    def proxy_open(self, req, proxy, type):
        if _is_bypass_host(req.full_url):
            return None
        return super().proxy_open(req, proxy, type)


def _build_http_opener(proxy='', redirect_handler=None):
    """只装 http/https 的 opener：没有 File/FTP/Data handler 可被跳到。

    ``proxy`` 为空表示直连（同时关掉环境变量代理，保证 LAN 绕过与
    池化路径行为一致；系统代理已由 configs 读进 script_proxy）。
    给了代理时也由 ``_BypassProxyHandler`` 按每个请求（含重定向后
    的目标）决定是否绕过。
    """
    opener = urllib.request.OpenerDirector()
    proxies = {}
    if proxy:
        proxy_url = proxy if '://' in proxy else f'http://{proxy}'
        proxies = {'http': proxy_url, 'https': proxy_url}
    for handler in (
            _BypassProxyHandler(proxies),
            urllib.request.UnknownHandler(),
            urllib.request.HTTPHandler(),
            urllib.request.HTTPSHandler(context=ssl_context),
            urllib.request.HTTPDefaultErrorHandler(),
            redirect_handler or _SafeRedirectHandler(),
            urllib.request.HTTPErrorProcessor()):
        opener.add_handler(handler)
    return opener


def _read_pooled_body(response, status, need_body):
    """Return ``(data, fully_consumed)`` reading no more than needed.

    成功且调用方需要 body 时全量读；错误/重定向/瞬时响应只保留
    ``_ERROR_BODY_MAX`` 字节供 HTTPError 读取，绝不把大 body 全量
    读入内存；成功但不需要 body 时只在能廉价复用连接时读完。
    """
    if status == 101:
        return b'', False
    length = response.length
    if need_body and 200 <= status < 300:
        return response.read(), True
    if 200 <= status < 300 and not need_body:
        if length is not None and length <= _HTTP_POOL_REUSE_MAX_BODY:
            return response.read(), True
        return b'', False
    # 错误/重定向/瞬时：限量保留。length 未知时多读 1 字节判截断。
    if length is not None:
        data = response.read(min(length, _ERROR_BODY_MAX))
        return data, length <= _ERROR_BODY_MAX
    data = response.read(_ERROR_BODY_MAX + 1)
    return data[:_ERROR_BODY_MAX], len(data) <= _ERROR_BODY_MAX


def _pooled_request(url, method, body, headers, timeout, retry, silence=False,
                    need_body=True, budget=None):
    """Perform one request over a pooled keep-alive connection.

    异常契约：HTTP 状态错误（含重试耗尽的瞬时错误）抛 ``HTTPError``，
    传输失败/畸形 URL 抛 ``ConnectionError``/``TimeoutError``。

    重定向对齐 urllib：301/302/303 仅 GET/HEAD 保持方法、POST 转 GET，
    其余方法抛 ``HTTPError``；上限 10 次。307/308 是有意偏离 urllib
    （它直接报错），按 HTTP 语义保留方法与 body 跟随。跨主机/降级时
    剥离凭据头；非 http/https 的重定向目标直接抛 ``HTTPError`` 不跟随。

    重试预算（``_RetryBudget``）跨重定向累计、退避受 ``timeout`` 界住。
    瞬时状态 429/502/503/504 在预算内退避重试：429 按惯例表示请求
    未被处理（服务端若已处理仍回 429 则不在保证内），所有方法可重试；
    502/503/504 可能已转发到后端，仅幂等方法重试。传输失败同理：
    非幂等方法只在能确证请求未送达时重试（连接被拒/DNS 失败发生在
    发送之前）；超时、断开、IncompleteRead 都无法区分是否已处理，
    保守不重试，避免重复提交。stale 连接的免费重试仅限幂等方法。
    """
    budget = budget or _RetryBudget(retry, timeout)
    redirects = 0
    while True:
        key = _pool_key(url)
        if key is None:
            # 畸形 URL/非 http(s) 在这里就报错，不交给 urllib 读本地文件；
            # 合法但不可池化（IPv6/userinfo）才回退。
            _validate_http_url(url)
            raise _NotPoolable(url, method, body, headers)
        target = _request_target(url)
        while True:
            conn, reused, born = _take_http_connection(key, timeout)
            try:
                send_headers = headers
                if body is None and method in ('POST', 'PUT', 'PATCH') \
                        and not any(k.lower() == 'content-length' for k in headers):
                    send_headers = {**headers, 'Content-Length': '0'}
                conn.request(method, target, body=body, headers=send_headers)
                response = conn.getresponse()
                status, reason, response_headers = response.status, response.reason, response.msg
                length = response.length
                data, consumed = _read_pooled_body(response, status, need_body)
                reusable = consumed and not response.will_close and method != 'HEAD' \
                    and len(data) <= _HTTP_POOL_REUSE_MAX_BODY \
                    and (length is None or length <= _HTTP_POOL_REUSE_MAX_BODY)
                if reusable:
                    _return_http_connection(key, conn, born)
                else:
                    _close_connections([conn])
            except (ConnectionRefusedError, socket.gaierror) as e:
                # 连接建立/DNS 阶段失败，请求确证未送达：所有方法可重试。
                _close_connections([conn])
                logger.error(f'urllib {url}\n{str(e)[:100]}', silence=silence)
                if not budget.can_retry():
                    raise ConnectionError(f'{url} \n{str(e)[:100]}') from None
                budget.note_failure()
                continue
            except socket.timeout:
                _close_connections([conn])
                logger.error(f'urllib timeout {url=}', silence=silence)
                if method not in _IDEMPOTENT_METHODS or not budget.can_retry():
                    raise TimeoutError(f'{url=}') from None
                budget.note_failure()
                continue
            except (http.client.RemoteDisconnected, BrokenPipeError) as e:
                _close_connections([conn])
                _drop_idle_connections(key)  # server may have restarted
                # 只有复用的连接才可能是“空闲时被服务器关闭、请求没送达”；
                # 且即便如此也只对幂等方法免费重试，非幂等可能已处理。
                if reused and method in _IDEMPOTENT_METHODS \
                        and not budget.stale_retry_used:
                    budget.stale_retry_used = True
                    continue
                logger.error(f'urllib {url}\n{str(e)[:100]}', silence=silence)
                if method not in _IDEMPOTENT_METHODS or not budget.can_retry():
                    raise ConnectionError(f'{url} \n{str(e)[:100]}') from None
                budget.note_failure()
                continue
            except (OSError, http.client.HTTPException) as e:
                _close_connections([conn])
                logger.error(f'urllib {url}\n{str(e)[:100]}', silence=silence)
                if method not in _IDEMPOTENT_METHODS or not budget.can_retry():
                    raise ConnectionError(f'{url} \n{str(e)[:100]}') from None
                budget.note_failure()
                continue
            except (ValueError, UnicodeError) as e:
                # 畸形头值/主机名编码失败：重试也不会好，统一契约异常。
                _close_connections([conn])
                raise ConnectionError(f'{url} \n{str(e)[:100]}') from None
            if status in _TRANSIENT_STATUSES and budget.can_retry() \
                    and (status == 429 or method in _IDEMPOTENT_METHODS):
                logger.error(f'urllib {status=} {url=}', silence=silence)
                budget.note_failure()
                budget.sleep_before_retry(response_headers, budget.failures)
                continue
            break

        if status in (301, 302, 303, 307, 308):
            location = response_headers.get('Location')
            if location:
                if status in (301, 302, 303) and method not in ('GET', 'HEAD', 'POST'):
                    # 对齐 urllib：PUT/DELETE/PATCH 的 301/302/303 不跟随。
                    raise urllib.error.HTTPError(url, status, reason, response_headers,
                                                 io.BytesIO(data))
                redirects += 1
                if redirects > 10:
                    raise ConnectionError(f'too many redirects: {url}')
                new_url = safe_url(urllib.parse.urljoin(url, location))
                if urllib.parse.urlsplit(new_url).scheme.lower() not in ('http', 'https'):
                    # file://、ftp:// 等绝不跟随，也不交给 urllib 回退。
                    raise urllib.error.HTTPError(
                        url, status, f'redirect to non-http(s) url refused: {new_url}',
                        response_headers, io.BytesIO(data))
                headers = _headers_for_redirect(url, new_url, headers)
                url = new_url
                if status in (301, 302, 303) and method == 'POST':
                    method, body = 'GET', None
                    headers = {k: v for k, v in headers.items()
                               if k.lower() not in ('content-type', 'content-length', 'transfer-encoding')}
                if _pool_key(url) is None:
                    _validate_http_url(url)  # 畸形目标报错，合法才回退 urllib
                    raise _NotPoolable(url, method, body, headers)
                continue

        # Match urllib: any non-2xx status is an HTTPError, including
        # unhandled 300/304/305 responses.
        if not 200 <= status < 300:
            raise urllib.error.HTTPError(url, status, reason, response_headers, io.BytesIO(data))
        return data


def _urllib_request(url, method, body, headers, timeout, budget, silence, proxy):
    """urllib 路径的一次逻辑请求，与池化路径同一异常/重试契约。

    HTTPError 原样抛出（瞬时状态在预算内重试除外），不再被
    ``except URLError`` 吞掉重试丢状态码；传输失败非幂等方法只在
    连接被拒/DNS 失败（确证未送达）时重试。每次尝试新建 Request，
    避免代理/重定向对 Request 的原地修改污染重试。
    """
    opener = _build_http_opener(proxy)
    while True:
        data = body
        if data is None and method in ('POST', 'PUT', 'PATCH'):
            data = b''  # 让 urllib 发 Content-Length: 0
        req = urllib.request.Request(url, data=data, method=method,
                                     headers=dict(headers))
        try:
            return opener.open(req, timeout=timeout)
        except urllib.error.HTTPError as e:
            if e.code in _TRANSIENT_STATUSES and budget.can_retry() \
                    and (e.code == 429 or method in _IDEMPOTENT_METHODS):
                logger.error(f'urllib {e.code=} {url=}', silence=silence)
                budget.note_failure()
                delay_headers = e.headers
                e.close()
                budget.sleep_before_retry(delay_headers, budget.failures)
                continue
            raise
        except (socket.timeout, TimeoutError):
            logger.error(f'urllib timeout {url=}', silence=silence)
            if method not in _IDEMPOTENT_METHODS or not budget.can_retry():
                raise TimeoutError(f'{url=}') from None
            budget.note_failure()
        except urllib.error.URLError as e:
            reason = e.reason
            if isinstance(reason, (socket.timeout, TimeoutError)):
                logger.error(f'urllib timeout {url=}', silence=silence)
                if method not in _IDEMPOTENT_METHODS or not budget.can_retry():
                    raise TimeoutError(f'{url=}') from None
            elif isinstance(reason, (ConnectionRefusedError, socket.gaierror)):
                # 连接/DNS 阶段失败，请求确证未送达，所有方法可重试。
                logger.error(f'urllib {url}\n{str(e)[:100]}', silence=silence)
                if not budget.can_retry():
                    raise ConnectionError(f'{url} \n{str(e)[:100]}') from None
            else:
                logger.error(f'urllib {url}\n{str(e)[:100]}', silence=silence)
                if method not in _IDEMPOTENT_METHODS or not budget.can_retry():
                    raise ConnectionError(f'{url} \n{str(e)[:100]}') from None
            budget.note_failure()
        except http.client.InvalidURL as e:
            raise ConnectionError(f'invalid url: {url!r} ({e})') from None
        except (ValueError, UnicodeError) as e:
            raise ConnectionError(f'{url} \n{str(e)[:100]}') from None
        except (OSError, http.client.HTTPException) as e:
            logger.error(f'urllib {url}\n{str(e)[:100]}', silence=silence)
            if method not in _IDEMPOTENT_METHODS or not budget.can_retry():
                raise ConnectionError(f'{url} \n{str(e)[:100]}') from None
            budget.note_failure()


def requests_urllib(host, *, params=None, _json=None, decode=False, timeout=5.0, headers=None, req_only=False,
                    http_proxy='', get_json=False, save_path='', retry=5, silence=False, res_only=False,
                    method=None):
    _json = json.dumps(_json).encode('utf-8') if _json else None
    params = urllib.parse.urlencode(params) if params else None
    host = host + '?' + params if params else host
    host = safe_url(host)
    _validate_http_url(host)
    req = urllib.request.Request(host, method=method)
    http_proxy = http_proxy or configs.script_proxy
    use_proxy = bool(http_proxy) and not _is_bypass_host(host)
    req.add_header('User-Agent', 'embyToLocalPlayer/1.1')
    headers and [req.add_header(k, v) for k, v in headers.items()]
    if _json or get_json:
        req.add_header('Content-Type', 'application/json; charset=utf-8')
        req.add_header('Accept', 'application/json')
    if req_only:
        return req

    request_method = (method or ('POST' if _json else 'GET')).upper()
    request_headers = dict(req.header_items())
    budget = _RetryBudget(retry, timeout)

    # JSON/text requests dominate playback startup and benefit from a warm
    # connection; streaming, downloads and proxied requests keep the
    # battle-tested urllib path.
    if not (res_only or save_path or use_proxy) and _pool_key(host) is not None:
        try:
            data = _pooled_request(host, request_method, _json, request_headers,
                                   timeout, retry, silence,
                                   need_body=bool(decode or get_json), budget=budget)
        except _NotPoolable as e:
            # A redirect left the poolable subset (IPv6/userinfo); hand the
            # pending request to urllib instead of replaying the original
            # one. The retry budget carries over across the fallback.
            logger.info(f'http pool fallback to urllib: {e}')
            host, request_method, _json, request_headers = \
                e.url, e.method, e.body, e.headers
        else:
            if decode:
                return data.decode()
            if get_json:
                return json.loads(data.decode())
            return None

    response = _urllib_request(host, request_method, _json, request_headers,
                               timeout, budget, silence, http_proxy)
    if res_only:
        return response
    try:
        payload = response.read()
    except (OSError, http.client.HTTPException) as e:
        raise ConnectionError(f'{host} \n{str(e)[:100]}') from None
    finally:
        response.close()
    if decode:
        return payload.decode()
    if get_json:
        return json.loads(payload.decode())
    if save_path:
        folder = os.path.dirname(save_path)
        if folder:
            os.makedirs(folder, exist_ok=True)
        with open(save_path, 'wb') as f:
            f.write(payload)
        return save_path


class SkipHTTPRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, hdrs, newurl):
        return


class FollowHTTPRedirectHandler(_SafeRedirectHandler):
    def http_error_301(self, req, fp, code, msg, hdrs):
        # 避免重复301，原因未知
        return


def check_miss_runtime_start_sec(netloc, item_id, basename, start_sec=0, stop_sec=None):
    href = configs.raw.get('dev', 'server_side_href', fallback='').strip().strip('/')
    href = href or configs.local_uri
    url = f'{href}/miss_runtime_start_sec'
    params = {'netloc': netloc, 'item_id': item_id, 'basename': basename}
    get_json = True
    if stop_sec is not None:
        params['stop_sec'] = stop_sec
        get_json = False
    try:
        res = requests_urllib(url, params=params, get_json=get_json, timeout=3, retry=3)
        if res and start_sec == 0:
            return res['start_sec']
    except Exception:
        logger.info('check_miss_runtime: can not connect to server, check server_side_href setting')


def _redirect_expire_rules():
    """Compiled ``pattern -> ttl`` rules, cached until the config reloads.

    A malformed entry must never break playback: skip it (the cache entry then
    simply never expires) and keep the valid rules.
    """
    global _redirect_rules_cache
    raw = configs.raw
    if _redirect_rules_cache[0] is raw:
        return _redirect_rules_cache[1]
    rules = []
    for entry in configs.ini_str_split('dev', 'redirect_expire_minute', split_by=';'):
        pattern, sep, minutes = entry.rpartition(':')
        if not sep or not pattern.strip():
            logger.warn(f'redirect_expire_minute invalid entry ignored: {entry}')
            continue
        try:
            rules.append((re.compile(pattern.strip()), int(minutes.strip()) * 60))
        except (re.error, ValueError, TypeError) as e:
            logger.warn(f'redirect_expire_minute invalid entry ignored: {entry} ({e})')
    _redirect_rules_cache = (raw, rules)
    return rules


def _redirect_cache_get(key):
    now = time.time()
    with _redirect_cache_lock:
        entry = _redirect_cache.get(key)
        if not entry:
            return None
        target, inserted = entry
        for pattern, expire in _redirect_expire_rules():
            if not pattern.search(key):
                continue
            if now - inserted > expire:
                del _redirect_cache[key]
                logger.info(f'redirect_cache_expired: {key}')
                return None
            break
        return target


def _redirect_cache_put(key, target):
    with _redirect_cache_lock:
        if len(_redirect_cache) >= 512 and key not in _redirect_cache:
            _redirect_cache.pop(next(iter(_redirect_cache)))
        _redirect_cache[key] = (target, time.time())


def get_redirect_url(url, key_trim='PlaySessionId', follow_redirect=False):
    jump_url = url
    key = url.split(key_trim)[0] if key_trim else url
    if cache := _redirect_cache_get(key):
        return cache
    start = time.time()
    try:
        redirect_handler = FollowHTTPRedirectHandler() if follow_redirect \
            else SkipHTTPRedirectHandler()
        timeout = 30 if follow_redirect else 5
        # 只装 http/https handler（无 File/FTP 可跳），代理按目标绕过 LAN。
        opener = _build_http_opener(configs.script_proxy, redirect_handler)
        response = opener.open(requests_urllib(url, req_only=True), timeout=timeout)
        jump_url = response.url
        response.close()
    except urllib.error.HTTPError as e:
        try:
            if e.code in [301, 302]:
                jump_url = e.headers['Location'] if e.url == url else e.url
            else:
                logger.error(f'{e.code=} get_redirect_url: {str(e)[:100]}')
                jump_url = e.url
        finally:
            e.close()
    except Exception as e:
        logger.error(f'disable redirect: code={getattr(e, "code", None)} get_redirect_url: {str(e)[:100]}')
    # 非 http/https 的跳转目标（如 file://）绝不返回给播放器或进缓存。
    if urllib.parse.urlsplit(jump_url).scheme.lower() not in ('http', 'https'):
        logger.error(f'get_redirect_url: refuse non-http(s) target {jump_url!r}')
        jump_url = url
    _log = f'get_redirect_url: used time={str(time.time() - start)[:4]}'
    if jump_url != url:
        logger.info(f'{_log} success')
        _redirect_cache_put(key, jump_url)
    else:
        logger.info(f'{_log} fail\nredirect not found, may need to disable it')
    return jump_url


def multi_thread_requests(urls: Union[list, tuple, dict], **kwargs):
    return_list = False

    def dict_requests(key, url):
        return {key: requests_urllib(host=url, **kwargs)}

    if not isinstance(urls, dict):
        return_list = True
        urls = dict(zip(range(len(urls)), urls))

    result = {}
    with ThreadPoolExecutor(max_workers=20) as executor:
        for future in as_completed([executor.submit(dict_requests, key, url) for (key, url) in urls.items()]):
            result.update(future.result())
    if return_list:
        return [i[1] for i in sorted(result.items())]
    return result





def change_jellyfin_play_position(scheme, netloc, item_id, stop_sec, play_session_id, headers, **kwargs):
    if stop_sec > 10 * 60 * 60:
        logger.error('stop_sec error, check it')
        return
    ticks = stop_sec * 10 ** 7
    if not kwargs.get('update_success'):  # 由实时回传功能标记
        # 若省略该请求，新版 Jellyfin 继续观看新增条目会跑到末端。
        requests_urllib(f'{scheme}://{netloc}/Sessions/Playing',
                        headers=headers,
                        _json={
                            'ItemId': item_id,
                            'PlaySessionId': play_session_id,
                        })
    requests_urllib(f'{scheme}://{netloc}/Sessions/Playing/Stopped',
                    headers=headers,
                    _json={
                        'PositionTicks': ticks,
                        'ItemId': item_id,
                        'PlaySessionId': play_session_id,
                    })


def change_plex_play_position(scheme, netloc, api_key, stop_sec, rating_key, client_id, duration, **_):
    if stop_sec > 10 * 60 * 60:
        logger.error('stop_sec error, check it')
        return
    ticks = stop_sec * 10 ** 3
    requests_urllib(f'{scheme}://{netloc}/:/timeline',
                    decode=True,
                    headers={'Accept': 'application/json'},
                    params={
                        'ratingKey': rating_key,
                        'state': 'stopped',
                        # 'state': 'playing',
                        'time': ticks,
                        'duration': duration,
                        'X-Plex-Client-Identifier': client_id,
                        'X-Plex-Token': api_key,
                    })
    if stop_sec > 30:
        return
    requests_urllib(f'{scheme}://{netloc}/:/unscrobble',
                    headers={'Accept': 'application/json'},
                    params={
                        'key': rating_key,
                        'X-Plex-Client-Identifier': client_id,
                        'X-Plex-Token': api_key,
                        'identifier': 'com.plexapp.plugins.library',
                    })



emby_last_dict = dict(watched=True, stop_sec=0, data={}, normal_file=True)


def update_server_playback_progress(stop_sec, data):
    if not configs.raw.getboolean('emby', 'update_progress', fallback=True):
        return
    if stop_sec is None:
        logger.error('stop_sec is None skip update progress')
        return
    file_path = data['file_path']
    ext = os.path.splitext(file_path)[-1].lower()
    # iso 回传会被标记已观看。
    normal_file = False if ext.endswith(('.iso', '.m3u8')) else True
    server = data['server']
    stop_sec = int(stop_sec)
    total_sec = int(data.get('total_sec') or 0)
    # 回退两秒避免漏掉最后一句台词；但已完成时保留完整进度，
    # 否则部分服务器会因为永远差两秒而不标记看完。
    if stop_sec > 5 and (not total_sec or stop_sec / total_sec < 0.9):
        stop_sec -= 2

    if not normal_file:
        logger.info(f'skip update progress because media is {ext}')
        return
    if server == 'emby':
        from utils.emby_api_thin import EmbyApiThin
        emby_thin = EmbyApiThin(data)
        emby_thin.change_emby_play_position(stop_sec=stop_sec, data=data)
    elif server == 'jellyfin':
        change_jellyfin_play_position(stop_sec=stop_sec, **data)
    elif server == 'plex':
        change_plex_play_position(stop_sec=stop_sec, **data)
    logger.info(f'update progress: {data["basename"]} {stop_sec=}')


def sync_third_party_for_eps(eps, provider):
    if not eps:
        return
    if not configs.check_str_match(eps[0]['netloc'], provider, 'enable_host', log=True):
        return
    useful_items = []
    for ep in eps:
        item_id = ep['item_id']
        if item_id in sync_third_party_done_ids[provider]:
            logger.info(f"{provider}: skip, cuz updated previously. {ep['basename']}")
            continue
        if ep['_stop_sec'] / ep['total_sec'] > 0.9:
            sync_third_party_done_ids[provider].append(item_id)
            useful_items.append(ep)
    if not useful_items:
        return

    if provider == 'trakt':
        from utils.trakt_sync import trakt_sync_main
        trakt_sync_main(eps_data=useful_items)

    if provider == 'bangumi':
        from utils.bangumi_sync import bangumi_sync_main
        bgm = bangumi_api_cache.get(provider)
        if bgm:
            bgm.username = configs.raw.get('bangumi', 'username', fallback='')
            bgm.private = configs.raw.getboolean('bangumi', 'private', fallback=True)
            bgm.access_token = configs.raw.get('bangumi', 'access_token', fallback='')
            bgm.http_proxy = configs.script_proxy
            bgm.init()
        bgm = bangumi_sync_main(bangumi=bgm, eps_data=useful_items)
        bangumi_api_cache[provider] = bgm
        if bangumi_api_cache['cache_time'] + 86400 < time.time():
            bangumi_api_cache.update({'cache_time': time.time(), 'bangumi': None})

    if provider == 'simkl':
        from utils.simkl_sync import simkl_sync_main
        simkl_sync_main(eps_data=useful_items)

def save_sub_file(url, name='tmp_sub.srt'):
    srt = os.path.join(configs.cwd, '.tmp', name)
    requests_urllib(url, save_path=srt)
    return srt
