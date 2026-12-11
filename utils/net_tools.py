import atexit
import base64
import http.client
import io
import ipaddress
import json
import math
import os.path
import re
import select
import socket
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Union

from utils.configs import (configs, MyLogger, is_sensitive_header_name,
                           mask_sensitive_text)

_ssl_context_cache = (None, None)


def _get_ssl_context():
    """按当前配置取 TLS context；skip_certificate_verify 热更新即生效。

    跳过验证时从 create_default_context 出发只关主机名/证书校验，
    保留默认协议下限与 cipher 策略，不用裸 SSLContext 放宽一切。
    注意下限 TLSv1.2 是有意硬化：skip 模式下也连不上只支持
    TLS1.0/1.1 的老服务器（与旧裸 SSLContext 行为不同）。
    正常验证时返回 None，让 http.client/urllib 用各自默认 context。
    不要把返回值存成模块全局：配置热更新后全局就是过期快照，
    每次连接现取（有缓存）。
    """
    global _ssl_context_cache
    skip = configs.raw.getboolean('dev', 'skip_certificate_verify',
                                  fallback=False)
    if _ssl_context_cache[0] is not skip:
        context = None
        if skip:
            context = ssl.create_default_context()
            context.check_hostname = False
            context.verify_mode = ssl.CERT_NONE
            context.minimum_version = ssl.TLSVersion.TLSv1_2
        _ssl_context_cache = (skip, context)
    return _ssl_context_cache[1]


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
# Interim (1xx) responses are skipped, but a peer must not be able to
# keep a request busy forever with an endless stream of them: cap both
# the count and the aggregate header size before the final response.
_MAX_INTERIM_RESPONSES = 16
_MAX_INTERIM_HEADER_BYTES = 64 * 1024
# Timeout contract for this module: a finite, positive number of
# seconds, at most a day.  ``inf``/``nan``/``None``/non-positive values
# are caller bugs and raise ValueError before any pool/network state
# is touched (players.py's timeout=inf=indefinite convention is a
# different module's contract and does not apply here).
_MAX_TIMEOUT_SEC = 86400.0


def _validate_timeout(timeout):
    if isinstance(timeout, bool) \
            or not isinstance(timeout, (int, float)) \
            or not math.isfinite(timeout) \
            or not 0 < timeout <= _MAX_TIMEOUT_SEC:
        raise ValueError(f'invalid timeout: {str(timeout)[:50]!r}')
    return float(timeout)


# 请求头中携带凭据的部分，跨主机/降级重定向时必须剥离。判断逻辑
# 与日志打码共用 configs.is_sensitive_header_name（归一化强/弱词干，
# 见 configs 注释），避免两处名单漂移、一处修了另一处漏。
_is_sensitive_header = is_sensitive_header_name


class _RetryBudget:
    """跨重定向累计的重试预算，池化与 urllib 两条路径共用同一份。

    ``retry`` 是失败/瞬时响应允许的总尝试次数（重定向本身不计数，
    否则 retry=1 时连一次 302 都跟不了）；退避睡眠单次不超过调用方
    的 ``timeout``，总睡眠因此被 ``timeout * (retry - 1)`` 界住，
    不会因重定向跳数重置而爆炸。
    """

    def __init__(self, retry, timeout):
        try:
            self.retry = max(1, int(retry)) if retry else 1
        except (TypeError, ValueError, OverflowError):
            self.retry = 1  # garbage retry must not crash the request
        try:
            self.timeout = _validate_timeout(timeout)
        except ValueError:
            self.timeout = 5.0  # only caps backoff sleep; callers validate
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

    def note_transport_failure(self):
        """传输失败也退避：服务器刚重启时不能瞬间连打 retry 次。"""
        self.note_failure()
        self.sleep_before_retry(None, self.failures)
_HTTP_POOL_LAST_SWEEP = 0.0
# Pool epoch, bumped by close_http_pool(): a connection born in an
# earlier epoch was in flight (or idle) when the pool was closed
# and must not repopulate the pool when its request returns it.
_HTTP_POOL_EPOCH = 0
_http_pool = {}


class _BornAt(float):
    """Connection birth time carrying the pool epoch at creation.

    A float subclass so existing born arithmetic/comparisons keep
    working; plain floats (direct callers/tests) carry no epoch and
    are not epoch-checked on return.
    """

    def __new__(cls, value, epoch):
        obj = super().__new__(cls, value)
        obj.epoch = epoch
        return obj


def _born_now():
    return _BornAt(time.monotonic(), _HTTP_POOL_EPOCH)


_http_pool_lock = threading.Lock()


class _NotPoolable(Exception):
    """The (possibly redirected) URL needs urllib's protocol support.

    Carries the pending request so the fallback can issue it directly instead
    of replaying the original one (which may be a non-idempotent POST).
    """

    def __init__(self, url, method='GET', body=None, headers=None,
                 redirects=0):
        # 异常信息可能进日志：URL 先打码再交给 Exception。
        super().__init__(mask_sensitive_text(url))
        self.url = url
        self.method = method
        self.body = body
        self.headers = headers or {}
        # 已跟随的重定向跳数随回退携带，urllib 路径继续计数，
        # 总上限与池化路径一致，不因回退清零翻倍。
        self.redirects = redirects

    def as_request(self):
        # A bodyless POST/PUT/PATCH still needs Content-Length: 0 for some
        # servers, which urllib adds only when data is not None.
        body = self.body
        if body is None and self.method in ('POST', 'PUT', 'PATCH'):
            body = b''
        return _make_request(self.url, data=body, method=self.method,
                             headers=self.headers)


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
    """引用 path/query/fragment 中的空格、控制字符与非 ASCII。

    初始 URL 与重定向目标、池化与 urllib 两条路径统一过这里，
    否则 Location 含空格/中文时一条路径成功、另一条 InvalidURL。
    已有的 %XX 保留（safe 含 %），query 的分隔符原样保留。
    """
    try:
        parts = urllib.parse.urlsplit(url)
    except ValueError:  # 畸形 URL 交给 urllib 路径报错，不在这里崩
        return url
    return urllib.parse.urlunsplit((
        parts.scheme,
        parts.netloc,
        urllib.parse.quote(parts.path, safe="/%"),
        urllib.parse.quote(parts.query, safe="/%&=+;:@!$'()*,-._~?"),
        urllib.parse.quote(parts.fragment, safe="/%&=+;:@!$'()*,-._~?"),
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
    would be sent to the proxy (and a public bare-integer address such as
    ``134744072`` for 8.8.8.8 would wrongly bypass it via the no-dot
    hostname rule). Returns an ``IPv4Address`` or ``None``.
    """
    parts = host.split('.')
    if not 1 <= len(parts) <= 4:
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


_NAT64_NETWORKS = tuple(ipaddress.ip_network(net) for net in (
    '64:ff9b::/96', '64:ff9b:1::/48'))
# IPv4-translated（SIIT）::ffff:0:a.b.c.d（::ffff:0:0:0/96），
# 同样路由到内嵌 IPv4。
_SIIT_NETWORK = ipaddress.ip_network('::ffff:0:0:0/96')


def _embedded_ipv4(ip):
    """IPv6 转换地址内嵌的 IPv4：mapped / SIIT / 6to4 / Teredo / NAT64。

    这些形式路由到的仍是内嵌的 IPv4 目标，内嵌 LAN 地址若送进
    代理会泄漏内网拓扑且多半连不上，按内嵌地址判 bypass。
    """
    if ip.version != 6:
        return None
    if ip.ipv4_mapped is not None:
        return ip.ipv4_mapped
    if ip.sixtofour is not None:
        return ip.sixtofour
    if ip.teredo is not None:
        return ip.teredo[1]  # (server, client)，目标是 client
    if ip in _NAT64_NETWORKS[0]:  # 64:ff9b::/96，IPv4 在末 32 位
        return ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
    if ip in _SIIT_NETWORK:  # ::ffff:0:0:0/96，IPv4 在末 32 位
        return ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
    if ip in _NAT64_NETWORKS[1]:
        # 64:ff9b:1::/48（RFC 6052）：IPv4 被 u 字节劈成两半。
        value = int(ip)
        return ipaddress.IPv4Address(
            ((value >> 64) & 0xFFFF) << 16 | (value >> 40) & 0xFFFF)
    if int(ip) >> 32 == 0 and int(ip) > 1:
        return ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)  # ::a.b.c.d
    return None


def _ip_bypasses_proxy(ip):
    embedded = _embedded_ipv4(ip)
    if embedded is not None:
        ip = embedded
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
    # localhost、mDNS（.local）、家用路由的 .lan/.home/.home.arpa、
    # 无点主机名（nas、emby）与 Plex 直连域名。
    return host == 'localhost' or host == 'plex.direct' \
        or host.endswith(('.localhost', '.local', '.lan', '.home',
                          '.home.arpa', '.plex.direct')) \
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


_TE_TOKEN_RE = re.compile(r"[!#$%&'*+\-.^_`|~0-9a-z]+$")
_CL_VALUE_RE = re.compile(r'[0-9]+$')


def _header_values(headers, name):
    get_all = getattr(headers, 'get_all', None)
    if callable(get_all):
        return get_all(name) or []
    value = headers.get(name)
    return [] if value is None else [value]


def _parse_transfer_encoding(headers):
    """TE token list, or ``None`` when the header is absent.

    http.client only recognises the exact string ``chunked``, so
    ``chunked `` (trailing space), ``gzip, chunked`` and duplicated
    TE headers all fell back to close-delimited reading: on a
    keep-alive connection that stalls to the full timeout and returns
    raw chunk framing as the body.  Parse the token list properly;
    a present-but-empty/garbage TE is a framing error, never a
    silent close-delimited guess.
    """
    values = _header_values(headers, 'transfer-encoding')
    if not values:
        return None
    tokens = []
    for value in values:
        for part in str(value).split(','):
            token = part.split(';', 1)[0].strip().lower()
            if not _TE_TOKEN_RE.match(token):
                raise http.client.HTTPException(
                    f'invalid transfer-encoding: {str(value)[:50]!r}')
            tokens.append(token)
    if not tokens:
        raise http.client.HTTPException('empty transfer-encoding')
    return tokens


def _parse_content_length(headers):
    """Validated Content-Length, or ``None`` when absent.

    Duplicates (separate headers or comma-joined) must all agree;
    invalid, negative or conflicting values are a framing error.
    http.client silently took the first/invalid-as-None, which could
    discard a real body and pool a desynchronised connection, or
    stall reading a close-delimited body on a keep-alive socket.
    """
    values = _header_values(headers, 'content-length')
    if not values:
        return None
    lengths = set()
    for value in values:
        for part in str(value).split(','):
            part = part.strip()
            if not _CL_VALUE_RE.match(part) or len(part) > 18:
                raise http.client.HTTPException(
                    f'invalid content-length: {str(value)[:50]!r}')
            lengths.add(int(part))
    if len(lengths) != 1:
        raise http.client.HTTPException(
            f'conflicting content-length: {sorted(lengths)}')
    return lengths.pop()


class _HTTPResponse(http.client.HTTPResponse):
    """Response parsing shared by the pooled and urllib paths.

    Two root-cause fixes over http.client.begin():

    * Interim 1xx responses (102/103/199/...; http.client skips only
      100) are consumed and discarded until the final response, so
      the final response is never misattributed to the next request
      on a pooled connection.  101 is final (protocol switch) and
      is preserved.  Count/header-size caps bound abuse.
    * Body framing is determined from the parsed TE token list and
      validated Content-Length (see helpers above).  No-body
      statuses (101/204/304/HEAD, CONNECT 2xx tunnel) never yield a
      body; a TE header on them means any bytes that follow cannot
      be trusted as the next response, so the connection is marked
      will_close instead of being pooled.
    """

    def begin(self):
        if self.headers is not None:
            return
        interim = 0
        interim_bytes = 0
        while True:
            version, status, reason = self._read_status()
            if not 100 <= status <= 599:
                raise http.client.HTTPException(
                    f'invalid status code: {status}')
            if status == 101 or not 100 <= status < 200:
                break
            interim += 1
            if interim > _MAX_INTERIM_RESPONSES:
                raise http.client.HTTPException(
                    'too many interim responses')
            headers = http.client.parse_headers(self.fp)
            interim_bytes += sum(len(name) + len(value) + 4
                                 for name, value in headers.items())
            if interim_bytes > _MAX_INTERIM_HEADER_BYTES:
                raise http.client.HTTPException(
                    'interim response headers too large')
        self.code = self.status = status
        self.reason = reason.strip()
        if version in ('HTTP/1.0', 'HTTP/0.9'):
            self.version = 10
        elif version.startswith('HTTP/1.'):
            self.version = 11
        else:
            raise http.client.UnknownProtocol(version)
        self.headers = self.msg = http.client.parse_headers(self.fp)
        framing_will_close = self._apply_framing(status)
        self.will_close = self._check_close() or framing_will_close \
            or (not self.chunked and self.length is None)

    def _apply_framing(self, status):
        """Set chunked/length; return True if the conn must not pool."""
        te_tokens = _parse_transfer_encoding(self.headers)
        self.chunked = False
        self.chunk_left = None
        self.length = None
        connect_tunnel = self._method == 'CONNECT' and 200 <= status < 300
        if status in (101, 204, 304) or self._method == 'HEAD' \
                or connect_tunnel:
            self.length = 0
            if connect_tunnel or status == 101:
                return True  # tunnel/upgraded stream, not HTTP any more
            if te_tokens:
                # e.g. 204 + chunked: the chunk bytes (if any) are
                # not a body we may return, and must not be parsed
                # as the next response either.
                return True
            try:
                length = _parse_content_length(self.headers)
            except http.client.HTTPException:
                return True  # malformed CL: never pool on trust
            if status == 204:
                # 304/HEAD CL is the would-be body length and stays
                # poolable; a non-zero CL on 204 is malformed.
                return length not in (None, 0)
            return False
        if te_tokens:
            if te_tokens[-1] == 'chunked':
                # Final coding chunked (gzip, chunked / duplicated
                # TE / trailing space): dechunk; CL is ignored per
                # RFC 9112, even if conflicting.
                self.chunked = True
                return False
            if 'chunked' in te_tokens:
                raise http.client.HTTPException(
                    'chunked transfer-encoding is not final')
            # Non-chunked TE only: a valid CL still gives the exact
            # boundary, but the encoding is not one we applied, so
            # never pool; without CL the body is close-delimited.
            self.length = _parse_content_length(self.headers)
            return True
        self.length = _parse_content_length(self.headers)
        return False


# Local equivalents of the http.client private helpers _tunnel needs.
# Private stdlib signatures change between Python releases -- 3.15 made
# _read_headers(fp, max_headers) require the second argument, which
# broke every proxied HTTPS request (playlist fetch, progress report)
# with a TypeError.  The tunnel path is too critical to depend on
# private APIs, so keep stdlib-equivalent semantics here instead.
_TUNNEL_MAX_HEADER_LINE = 65536  # http.client._MAXLINE
_TUNNEL_MAX_HEADERS = 100        # http.client._MAXHEADERS
_disallowed_tunnel_host_re = re.compile('[\x00-\x20\x7f]')
_legal_header_name_re = re.compile(rb'[^:\s][^:\r\n]*')
_illegal_header_value_re = re.compile(rb'\n(?![ \t])|\r(?![ \t\n])')


def _read_raw_headers(fp):
    """http.client._read_headers equivalent: raw header lines.

    Matches the 3.15 semantics on every Python version: the
    terminating blank line is neither returned nor counted toward
    the header cap, so exactly _TUNNEL_MAX_HEADERS headers are
    allowed.  (Through 3.14 the stdlib counted the blank line,
    allowing only 99.)
    """
    headers = []
    while True:
        line = fp.readline(_TUNNEL_MAX_HEADER_LINE + 1)
        if len(line) > _TUNNEL_MAX_HEADER_LINE:
            raise http.client.LineTooLong('header line')
        if line in (b'\r\n', b'\n', b''):
            break
        headers.append(line)
        if len(headers) > _TUNNEL_MAX_HEADERS:
            raise http.client.HTTPException(
                f'got more than {_TUNNEL_MAX_HEADERS} headers')
    return headers


class _ConnectionMixin:
    response_class = _HTTPResponse

    def _tunnel(self):
        """CONNECT tunnel setup, skipping interim 1xx from the proxy.

        Mirrors http.client._tunnel (which reads exactly one status
        line) with the same interim caps as _HTTPResponse.begin().
        """
        if _disallowed_tunnel_host_re.search(self._tunnel_host):
            raise ValueError('Tunnel host can\'t contain control '
                             'characters %r' % (self._tunnel_host,))
        connect = b'CONNECT %s:%d %s\r\n' % (
            self._wrap_ipv6(self._tunnel_host.encode('idna')),
            self._tunnel_port, self._http_vsn_str.encode('ascii'))
        headers = [connect]
        for header, value in self._tunnel_headers.items():
            header_bytes = header.encode('latin-1')
            value_bytes = value.encode('latin-1')
            if not _legal_header_name_re.fullmatch(header_bytes):
                raise ValueError('Invalid header name %r' % (header_bytes,))
            if _illegal_header_value_re.search(value_bytes):
                raise ValueError('Invalid header value %r' % (value_bytes,))
            headers.append(b'%s: %s\r\n' % (header_bytes, value_bytes))
        headers.append(b'\r\n')
        self.send(b''.join(headers))
        del headers
        response = self.response_class(self.sock, method=self._method)
        try:
            interim = 0
            interim_bytes = 0
            while True:
                version, code, message = response._read_status()
                raw_headers = _read_raw_headers(response.fp)
                if code == 101 or not 100 <= code < 200:
                    break
                interim += 1
                interim_bytes += sum(len(line) for line in raw_headers)
                if interim > _MAX_INTERIM_RESPONSES \
                        or interim_bytes > _MAX_INTERIM_HEADER_BYTES:
                    self.close()
                    raise http.client.HTTPException(
                        'too many interim responses from proxy')
            self._raw_proxy_headers = raw_headers
            if self.debuglevel > 0:
                for header in self._raw_proxy_headers:
                    print('header:', header.decode())
            if code != 200:
                self.close()
                raise OSError(
                    f'Tunnel connection failed: {code} {message.strip()}')
        finally:
            response.close()


class _HTTPConnection(_ConnectionMixin, http.client.HTTPConnection):
    pass


class _HTTPSConnection(_ConnectionMixin, http.client.HTTPSConnection):
    pass


def _new_http_connection(key, timeout):
    timeout = _validate_timeout(timeout)
    scheme, host, port = key  # host 已在 _pool_key 里转成 IDNA
    if scheme == 'https':
        return _HTTPSConnection(host, port, timeout=timeout, context=_get_ssl_context())
    return _HTTPConnection(host, port, timeout=timeout)


def _close_connections(connections):
    for conn in connections:
        try:
            conn.close()
        except Exception:
            pass  # 关闭是 best-effort，绝不能掩盖原结果/中断清理


def _connection_has_unread_data(conn):
    """空闲连接上有未读字节 = 过读残留/服务器 FIN，绝不能再借出。

    服务器声明 Content-Length: N 却多发字节时，残留会污染下一次
    响应的解析（desync）；FIN 可读同理是死连接。TLS 已解密缓冲
    用 pending() 查，底层 socket 用 select 非阻塞查。
    """
    _missing = object()
    try:
        sock = getattr(conn, 'sock', None)
        pending = getattr(sock, 'pending', _missing) \
            if sock is not None else _missing
    except Exception:
        return True  # 属性访问本身抛错：无法确证，保守判死
    if sock is None:
        return True  # 无 socket 的连接已死，绝不能借出
    if pending is not _missing and not callable(pending):
        # pending 属性存在却不可调用（如 pending=5）：这不是普通
        # socket（无此属性），TLS 缓冲无从确证，保守判死。
        return True
    if callable(pending):
        # pending() 是 TLS 已解密缓冲的唯一窗口：它抛错（SSLError
        # 等）或返回非 int 时无法确证缓冲为空，绝不能退回 fd
        # poll——解密字节可能全在用户态缓冲里、fd 上毫无动静，
        # 照样借出就是 desync。普通 socket 没有 pending 方法，
        # 才走下面的 fd 检查。
        try:
            buffered = pending()
        except Exception:
            return True
        if type(buffered) is not int or buffered < 0:
            return True  # 返回值不可信：保守当作不可复用
        if buffered > 0:
            return True
    try:
        fileno = sock.fileno()
    except Exception:
        return True  # 检查失败保守当作不可复用（与 poll 失败一致）
    # bool 是 int 子类：fileno()=True 会去 poll fd 1（stdout），
    # 必须用 type 精确判 int。负数/超大值同理不可信。
    if type(fileno) is not int or fileno < 0:
        return True  # fd 已关/无效：死连接，不能借出
    try:
        if hasattr(select, 'poll'):
            # poll 无 FD_SETSIZE 上限：fd >= 1024 时 select 抛
            # ValueError，旧实现吞掉后检查静默失效、desync 连接
            # 照样借出。
            poller = select.poll()
            poller.register(fileno, select.POLLIN)
            return bool(poller.poll(0))
        readable, _, _ = select.select([sock], [], [], 0)
        return bool(readable)
    except Exception:
        # 检查本身失败（fd 已关、fileno 超大 OverflowError 等）：
        # 保守当作不可复用，宁可新建连接也不能借出可能 desync 的，
        # 更不能让异常穿透把已 pop 出池的连接丢弃不关。
        return True


def _pool_entry_alive(entry, now):
    conn, stamp, born = entry
    try:
        has_sock = getattr(conn, 'sock', None) is not None
    except Exception:
        has_sock = False
    return has_sock \
        and now - stamp <= _HTTP_POOL_IDLE_SEC \
        and now - born <= _HTTP_POOL_MAX_LIFE_SEC \
        and not _connection_has_unread_data(conn)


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
    # Validate before popping anything: an invalid timeout must not
    # leak a pooled connection (popped, then settimeout raises).
    timeout = _validate_timeout(timeout)
    now = _born_now()
    _sweep_http_pool(now)
    expired = []
    chosen = None
    with _http_pool_lock:
        idle = _http_pool.get(key)
        while idle:
            entry = idle.pop()
            if _pool_entry_alive(entry, now):
                chosen = entry
                break
            expired.append(entry[0])
        if idle is not None and not idle:
            _http_pool.pop(key, None)
    # 过期连接无论是否找到存活条目都要关，不能随 return 丢弃泄漏。
    _close_connections(expired)
    if chosen is not None:
        conn = chosen[0]
        try:
            conn.timeout = timeout
            conn.sock.settimeout(timeout)
        except Exception:
            # Applying the timeout failed for any reason: the popped
            # connection must be closed, not leaked, and a fresh one
            # used instead.
            _close_connections([conn])
        else:
            return conn, True, chosen[2]
    return _new_http_connection(key, timeout), False, now


def _return_http_connection(key, conn, born):
    now = time.monotonic()
    _sweep_http_pool(now)
    with _http_pool_lock:
        idle = _http_pool.get(key, [])
        total = sum(len(bucket) for bucket in _http_pool.values())
        if isinstance(born, (int, float)) and not isinstance(born, bool) \
                and getattr(born, 'epoch', _HTTP_POOL_EPOCH) == _HTTP_POOL_EPOCH \
                and len(idle) < _HTTP_POOL_MAX_IDLE and total < _HTTP_POOL_MAX_TOTAL \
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
    global _HTTP_POOL_EPOCH
    # Bump first, even if the lock is busy: in-flight requests must
    # not repopulate the pool after a close was requested.
    _HTTP_POOL_EPOCH += 1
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
    global _ssl_context_cache, _HTTP_POOL_EPOCH
    _HTTP_POOL_EPOCH += 1  # parent in-flight conns must not pool here
    _http_pool.clear()
    _redirect_cache.clear()
    _ssl_context_cache = (None, None)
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
    # 指数先封顶：attempt 极大时 2 ** attempt 会 OverflowError 穿透契约。
    fallback = min(0.1 * 2 ** min(max(attempt - 1, 0), 4), 1.0)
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


def _mask_url_userinfo(url):
    """日志/异常信息里的 URL 绝不带凭据。

    不只 userinfo：bot token 在路径里、Plex token 在 query 里，
    统一走 configs.mask_sensitive_text 的通用打码。
    """
    return mask_sensitive_text(url)


def _extract_userinfo(url, headers=None, override=False):
    """把 URL 里的 userinfo 提取为 Authorization 头并从 URL 剥离。

    标准库 urllib 不处理 userinfo（会把 ``user:pass@host`` 当主机名
    解析而 DNS 失败），池化路径也无法表达；提取后两条路径行为一致，
    且后续日志/异常里只剩干净 URL。已有 Authorization 时默认保留
    调用方的（显式头优先于 URL），重定向目标自带 userinfo 时传
    ``override=True`` 让目标凭据生效。返回 ``(url, headers)``，
    无 userinfo 时原样返回。
    """
    try:
        parts = urllib.parse.urlsplit(url)
        username, password = parts.username, parts.password
        if username is None and password is None:
            return url, headers
        host = parts.hostname or ''
        port = parts.port
    except ValueError:
        return url, headers  # 畸形 URL 交给 _validate_http_url 报错
    credentials = urllib.parse.unquote_to_bytes(username or '') + b':' \
        + urllib.parse.unquote_to_bytes(password or '')
    auth = 'Basic ' + base64.b64encode(credentials).decode('ascii')
    headers = dict(headers or {})
    existing = [k for k in headers if k.lower() == 'authorization']
    if override:
        for key in existing:
            del headers[key]
        headers['Authorization'] = auth
    elif not existing:
        headers['Authorization'] = auth
    netloc = f'[{host}]' if ':' in host else host
    if port:
        netloc += f':{port}'
    clean = urllib.parse.urlunsplit(
        (parts.scheme, netloc, parts.path, parts.query, parts.fragment))
    return clean, headers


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
        raise ConnectionError(
            f'invalid url: {_mask_url_userinfo(url)!r} ({e})') from None
    if scheme not in ('http', 'https') or not host \
            or any(c.isspace() for c in host) or port == 0:
        raise ConnectionError(f'invalid url: {_mask_url_userinfo(url)!r}')
    return url


# Headers that identify the origin/client or assert forwarding
# provenance: not credentials per se, but they leak the original URL
# (Referer may carry a token in its query), the client IP, or a
# spoofable forwarding chain to a different origin.  Host is also
# dropped cross-origin so the new origin gets its own Host header
# instead of the previous origin's.
_CROSS_ORIGIN_STRIP_HEADERS = frozenset((
    'referer', 'referrer', 'origin', 'forwarded', 'forwarded-for',
    'x-forwarded', 'via', 'host',
    # Client-IP assertions: leak/spoofable provenance, same family.
    'x-real-ip', 'x-client-ip', 'true-client-ip', 'cf-connecting-ip'))


def _headers_for_redirect(old_url, new_url, headers):
    """同主机且不降级时原样保留；跨主机/https→http 时剥离凭据头。

    跨源（含同主机跨端口）除凭据头外还剥离 Referer/Origin/
    Forwarded/X-Forwarded-*/Via/Host：Referer 的 query 可能带
    token，X-Forwarded-For 泄漏客户端 IP 且可被下一跳误信。
    同源重定向全部保留，不改变既有行为。
    """
    old, new = _origin(old_url), _origin(new_url)
    downgrade = old and new and old[0] == 'https' and new[0] == 'http'
    # 同主机同端口，或 http:80 -> https:443 的默认端口升级，视为同一服务。
    same_service = old and new and old[1] == new[1] and (
        old[2] == new[2] or (old[0], old[2], new[0], new[2]) == ('http', 80, 'https', 443))
    if same_service and not downgrade:
        return headers
    def _strip(name):
        # Underscore variants (X_Forwarded_For) are normalised by
        # some servers/proxies to the hyphen form; treat them alike.
        normalized = name.lower().replace('_', '-')
        return _is_sensitive_header(name) \
            or normalized in _CROSS_ORIGIN_STRIP_HEADERS \
            or normalized.startswith('x-forwarded-')

    return {k: v for k, v in headers.items() if not _strip(k)}


class _CaseInsensitiveHeaders(dict):
    """保留头名原始大小写，但查找大小写不敏感。

    urllib 内部用 ``has_header('Content-type')`` 这类 capitalize 后
    的名字查 headers；原始大小写（``Content-Type``）若查不到，
    它会再补一个默认头造成重复。查找不敏感、存储原样，两全。
    """

    def __init__(self, headers=()):
        super().__init__()
        self.update(headers)

    def _find(self, name):
        lowered = name.lower()
        return next((k for k in self if k.lower() == lowered), None)

    def __contains__(self, name):
        return self._find(name) is not None

    def get(self, name, default=None):
        key = self._find(name)
        return self[key] if key is not None else default

    def __getitem__(self, name):
        key = self._find(name)
        if key is None:
            raise KeyError(name)
        return super().__getitem__(key)

    def __setitem__(self, name, value):
        # 写入也大小写不敏感去重：stdlib ProxyHandler 用
        # add_header('Proxy-authorization') 写入时，若已有
        # 'Proxy-Authorization' 必须替换而非双键并存，否则
        # CONNECT 隧道按确切大小写 pop 时会漏一份发给源站。
        existing = self._find(name)
        if existing is not None and existing != name:
            super().__delitem__(existing)
        super().__setitem__(name, value)

    def __delitem__(self, name):
        key = self._find(name)
        if key is None:
            raise KeyError(name)
        super().__delitem__(key)

    def pop(self, name, *default):
        key = self._find(name)
        if key is None:
            if default:
                return default[0]
            raise KeyError(name)
        return super().pop(key)

    def setdefault(self, name, default=None):
        key = self._find(name)
        if key is not None:
            return super().__getitem__(key)
        super().__setitem__(name, default)
        return default

    def update(self, headers=(), **kwargs):
        items = headers.items() if hasattr(headers, 'items') else headers
        for name, value in items:
            self[name] = value
        for name, value in kwargs.items():
            self[name] = value


def _make_request(url, data=None, method=None, headers=None, **kwargs):
    """构造 Request 并保留头名原始大小写。

    ``Request.add_header`` 会把 ``X-AccessToken`` 压成
    ``X-accesstoken``，camelCase 词段信息丢失后凭据头识别就漏了；
    直接赋值 headers dict 绕过它（http.client 按原样发送）。
    """
    req = urllib.request.Request(url, data=data, method=method, **kwargs)
    if headers:
        req.headers = _CaseInsensitiveHeaders(headers)
    return req


_MAX_REDIRECTS = 10


class _RedirectState:
    """一次逻辑请求的重定向状态：已跟随跳数 + 当前 pending 请求。

    池化回退时跳数随 _NotPoolable 携带进来继续计数；urllib 路径
    重试时从 pending（重定向后的最终请求）继续，而不是重放整条
    链——POST 307 的副作用不能执行两次，POST 302 转 GET 后瞬时
    错误也要按 GET 的幂等性判重试。
    """

    def __init__(self, redirects=0):
        # Garbage/negative preset counts must not grant extra hops
        # (or crash on increment): only a non-negative int counts.
        self.redirects = redirects if type(redirects) is int \
            and redirects > 0 else 0
        self.pending = None  # (url, method, body, headers)
        # 同一 state 被显式共享给并发请求时跳数增减也要原子，
        # 上限才能真正界住总跳数。
        self._lock = threading.Lock()


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    """urllib 路径的重定向，与池化路径同一套语义。

    标准库默认会把 Authorization 等头原样复制到新主机、允许跳到
    ftp://、HEAD 跳转后变 GET、POST 的 307 直接报错；这里只跟随
    http/https，跨主机/降级剥离凭据头，301/302/303 时 GET/HEAD 保持
    方法、POST 转 GET、其余方法不跟随，307/308 保留方法与 body。
    畸形目标（:0、空格主机等）在预检就抛 ConnectionError，与池化
    路径一致，不真去 connect 再按预算重试。跳数上限与池化路径
    同为 _MAX_REDIRECTS、超限同抛 ConnectionError，不用标准库的
    max_repeats/max_redirections 双轨计数。
    """

    def __init__(self, state=None):
        super().__init__()
        # 构造时携带的 state（池化回退的已跟随跳数）只供第一条
        # 逻辑请求链使用，之后每条链各自新建，见 _begin_request。
        # self.state 仅是“最近一条链”的引用（供调用方/测试查看
        # pending 与跳数），权威状态挂在请求对象上随链传递：
        # handler/opener 被多线程共享时各链互不干扰，不再有共享
        # 计数器被并发重置/累加、跳数上限失效甚至递归爆栈。
        self.state = state or _RedirectState()
        self._preset_state = self.state
        self._state_lock = threading.Lock()

    def http_error_301(self, req, fp, code, msg, hdrs):
        return self._follow_redirect(req, fp, code, msg, hdrs)

    http_error_302 = http_error_303 = http_error_307 = http_error_308 \
        = http_error_301

    def http_request(self, req):
        # opener 对每条请求（含直达、不重定向的）都会走 request
        # 链：在这里为本条逻辑请求链绑定状态。只在重定向时绑定
        # 的话，先跟随一次重定向、再发直达请求，旧 pending/跳数
        # 会残留被下一条链误用。
        # 同一 Request 对象被 opener.open() 重复使用是新逻辑链：
        # 已 dispatch 过的对象带着上一条链的 state，若不解绑，
        # 跳数跨链累计，第 11 次单跳请求就误报 too-many-redirects。
        # 链内后续跳/重试都是新 Request 对象，不受影响。
        try:
            dispatched = getattr(req, '_etlp_dispatched', False)
            attached = getattr(req, '_etlp_chain_state', None)
        except Exception:
            dispatched, attached = False, None
        if dispatched and isinstance(attached, _RedirectState):
            for attr in ('_etlp_chain_state', '_etlp_redirect_state'):
                try:
                    delattr(req, attr)
                except Exception:
                    try:
                        setattr(req, attr, None)
                    except Exception:
                        pass
        self._begin_request(req)
        try:
            req._etlp_dispatched = True
        except Exception:
            pass
        return req

    https_request = http_request

    def _begin_request(self, req):
        """返回 req 所属逻辑请求链的 _RedirectState，幂等。

        同一请求对象重复调用（http_request 后 _follow_redirect
        再调、或直达 redirect_request）返回同一 state，绝不重置
        预置跳数。链的后续跳与 _urllib_request 的重试通过
        _etlp_redirect_state 显式携带同一 state，跳数继续累计。
        未标记的新请求是新逻辑链：第一条链用构造时预置的 state
        （含池化回退跳数），其后每条链新建零状态，旧 pending/
        跳数不泄漏到下一条链——哪怕第一条链是显式标记或直达
        redirect_request 开始的，预置 state 也随之消费掉。
        """
        # 属性访问/赋值本身可能抛任意异常（raising property、
        # __slots__、冻结对象）：一律当作无标记/无法挂属性处理，
        # 不能穿透把请求崩掉。
        try:
            attached = getattr(req, '_etlp_chain_state', None)
        except Exception:
            attached = None
        if isinstance(attached, _RedirectState):
            return attached
        try:
            explicit = getattr(req, '_etlp_redirect_state', None)
        except Exception:
            explicit = None
        if not isinstance(explicit, _RedirectState):
            explicit = None  # 垃圾标记不当状态用
        with self._state_lock:
            preset, self._preset_state = self._preset_state, None
            state = explicit if explicit is not None \
                else preset or _RedirectState()
            self.state = state
        try:
            req._etlp_chain_state = state
        except Exception:
            pass  # 无法挂属性的请求对象靠显式标记/预置消费兜底
        return state

    def _follow_redirect(self, req, fp, code, msg, hdrs):
        self._begin_request(req)
        location = hdrs.get('Location') or hdrs.get('URI')
        if not location:
            return None
        # 相对/协议相对 Location 按当前 URL 补全，空格/非 ASCII
        # 与池化路径一样引用后再跟随。
        newurl = safe_url(urllib.parse.urljoin(req.full_url, location))
        new = self.redirect_request(req, fp, code, msg, hdrs, newurl)
        if new is None:
            return None  # 交给默认错误处理抛 HTTPError
        return self.parent.open(new, timeout=req.timeout)

    def redirect_request(self, req, fp, code, msg, hdrs, newurl):
        # 直达调用（未经 http_request）也算一条链的开始：绑定/
        # 消费预置状态，否则 stale pending 会泄漏到下一条链。
        state = self._begin_request(req)
        newurl = safe_url(newurl)
        if urllib.parse.urlsplit(newurl).scheme.lower() not in ('http', 'https'):
            return None  # 交给默认错误处理抛 HTTPError，绝不跟随
        _validate_http_url(newurl)
        method = req.get_method()
        if code in (301, 302, 303):
            if method not in ('GET', 'HEAD', 'POST'):
                return None
            new_method = 'GET' if method == 'POST' else method
            body = None
            drop = ('content-type', 'content-length', 'transfer-encoding')
        elif code in (307, 308):
            new_method = method
            body = req.data
            if body is None and method in ('POST', 'PUT', 'PATCH'):
                body = b''  # 保留 Content-Length: 0 语义
            drop = ('content-length',)  # 由 http.client 按 body 重算
        else:
            return None
        with state._lock:
            if type(state.redirects) is not int or state.redirects < 0:
                # Count corrupted after construction: fail closed
                # rather than granting extra hops or crashing.
                state.redirects = _MAX_REDIRECTS
            state.redirects += 1
            over_limit = state.redirects > _MAX_REDIRECTS
        if over_limit:
            raise ConnectionError(
                f'too many redirects: {_mask_url_userinfo(req.full_url)}')
        headers = {k: v for k, v in req.headers.items()
                   if k.lower() not in drop}
        newurl, userinfo_headers = _extract_userinfo(newurl, override=True)
        headers = _headers_for_redirect(req.full_url, newurl, headers)
        headers.update(userinfo_headers or {})
        state.pending = (newurl, new_method, body, dict(headers))
        new = _make_request(
            newurl, data=body, headers=headers, method=new_method,
            origin_req_host=req.origin_req_host, unverifiable=True)
        new._etlp_redirect_state = state
        new._etlp_chain_state = state
        new._etlp_dispatched = False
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


class _HTTPHandler(urllib.request.HTTPHandler):
    """urllib path uses the same response parsing as the pool."""

    def http_open(self, req):
        return self.do_open(_HTTPConnection, req)


class _HTTPSHandler(urllib.request.HTTPSHandler):
    def https_open(self, req):
        return self.do_open(_HTTPSConnection, req, context=self._context)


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
            _HTTPHandler(),
            _HTTPSHandler(context=_get_ssl_context()),
            urllib.request.HTTPDefaultErrorHandler(),
            redirect_handler or _SafeRedirectHandler(),
            urllib.request.HTTPErrorProcessor()):
        opener.add_handler(handler)
    return opener


# body 截断的传输形态：FIN（IncompleteRead）与 RST/断管/读超时
# 语义相同——已收到的状态码/头是可信的，缺的只是 body 尾巴。
# 真实网络截断常伴随 RST（服务端崩溃/代理断开），只认 FIN 会让
# 错误状态变成 ConnectionError 整请求重试、重定向不跟随、
# 不需要 body 的成功请求抛错，与 urllib 路径不一致。相邻形态
# 同理：Windows 的 ConnectionAbortedError(10053)、TLS 突然关闭
# 的 ssl.SSLError/SSLEOFError 都是"状态码可信、body 截断"。
# chunk 形态要分清：畸形 chunk-size（如 zz）被 http.client 转成
# IncompleteRead，而 chunk-size/trailer 行超过 64KiB 抛的是
# LineTooLong（HTTPException 子类，不是 ValueError）——漏了它，
# 错误状态会丢状态码变 ConnectionError、重定向不跟随。
# Any OSError/HTTPException while reading a body whose status is
# already known is the same family (IncompleteRead/LineTooLong are
# HTTPException; reset/aborted/broken-pipe/timeout/SSLError are
# OSError): preserve the status, keep whatever partial body arrived,
# and never pool the connection.  Programming errors (ValueError
# etc.) are deliberately not in this family.
_TRUNCATED_BODY_ERRORS = (OSError, http.client.HTTPException)


def _read_pooled_body(response, status, need_body):
    """Return ``(data, fully_consumed)`` reading no more than needed.

    成功且调用方需要 body 时全量读；错误/重定向/瞬时响应只保留
    ``_ERROR_BODY_MAX`` 字节供 HTTPError 读取，绝不把大 body 全量
    读入内存；成功但不需要 body 时只在能廉价复用连接时读完。
    """
    if 100 <= status < 200:
        # 101 (final) and any interim status that somehow slipped
        # past _HTTPResponse: no body, never consumed/poolable.
        return b'', False
    try:
        length = response.length
    except Exception:
        length = None
    if type(length) is not int or length < 0:
        length = None  # untrustworthy framing metadata: unknown length
    if need_body and 200 <= status < 300:
        # 有意不对称：调用方需要完整 body 时截断必须抛错（走
        # 传输失败重试/契约异常），不能把 partial 当成功返回；
        # 下面不需要 body/错误/重定向分支才吞截断保状态码。
        return response.read(), True
    if 200 <= status < 300 and not need_body:
        if length is not None and length <= _HTTP_POOL_REUSE_MAX_BODY:
            try:
                data = response.read()
            except _TRUNCATED_BODY_ERRORS as e:
                # body 本就不需要：请求已成功，截断（FIN/RST/超时）
                # 只影响连接复用，不能把“发完不管”变成重试/抛错
                # （与 urllib 一致）。RST 时已读字节可能随异常丢失，
                # 返回 partial 或空都行，调用方不需要 body。
                return getattr(e, 'partial', None) or b'', False
            # 短读说明连接已断，不能当作读完把死连接回池。
            return data, len(data) == length
        return b'', False
    # 错误/重定向/瞬时：限量保留。length 未知时多读 1 字节判截断。
    # 循环读满目标或 EOF：单次 read 可能只返回一个 chunk，短读
    # （声明长度未到就 EOF）绝不能误判 consumed 把死连接回池。
    # chunked 中途断开（FIN/RST/超时）时 read(amt) 抛截断异常：
    # 保留已读 chunks 按截断处理（错误抛带状态码的 HTTPError、
    # 重定向照常跟随、瞬时状态照常退避重试），与 urllib 路径
    # _cap_http_error 的语义一致，不当传输失败整请求重试。
    if length == 0:
        # 零长 body 也必须 read(0) 一次：http.client 靠这次读
        # 关闭 fp 并把连接状态从 _CS_REQ_SENT 复位。跳过它就
        # 回池的话，下一次请求会先把请求（含 POST body）全发
        # 出去再抛 CannotSendRequest，调用方重试即重复副作用。
        # 304/HEAD 等 length 被强制为 0 的形态同理。2xx 分支
        # 上面已无条件 read()，所以只有错误/重定向/304 中招。
        try:
            response.read(0)
        except _TRUNCATED_BODY_ERRORS as e:
            return getattr(e, 'partial', None) or b'', False
        return b'', True
    limit = min(length, _ERROR_BODY_MAX) if length is not None \
        else _ERROR_BODY_MAX + 1
    chunks, received = [], 0
    # read1 增量读：read(amt) 在 chunked 中途 RST 时会把已读的
    # chunk 随异常一起丢掉，read1 每段落袋为安。
    try:
        reader = getattr(response, 'read1', None)
    except Exception:
        reader = None
    if not callable(reader):
        reader = response.read
    while received < limit:
        try:
            chunk = reader(limit - received)
        except _TRUNCATED_BODY_ERRORS as e:
            chunks.append(getattr(e, 'partial', None) or b'')
            data = b''.join(chunks)[:_ERROR_BODY_MAX]
            return data, False
        if not chunk:
            break
        chunks.append(chunk)
        received += len(chunk)
    data = b''.join(chunks)
    if length is not None:
        return data, length <= _ERROR_BODY_MAX and len(data) == length
    return data[:_ERROR_BODY_MAX], len(data) <= _ERROR_BODY_MAX


def _pooled_request(url, method, body, headers, timeout, retry, silence=False,
                    need_body=True, budget=None, http_proxy=''):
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
    timeout = _validate_timeout(timeout)
    budget = budget or _RetryBudget(retry, timeout)
    url, headers = _extract_userinfo(url, headers)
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
            if reused and _connection_has_unread_data(conn):
                # 借出检查后、发送前到达的过读字节：发送前再查
                # 一次把 desync 窗口缩到最小，命中就换新连接。
                _close_connections([conn])
                conn, reused, born = _new_http_connection(key, timeout), \
                    False, _born_now()
            # Every path out of the try must settle the connection
            # (pooled or closed); the finally closes it if an
            # unexpected exception (raising property, garbage
            # metadata, ...) escapes the specific handlers.
            settled = False
            try:
                send_headers = headers
                if body is None and method in ('POST', 'PUT', 'PATCH') \
                        and not any(k.lower() == 'content-length' for k in headers):
                    send_headers = {**headers, 'Content-Length': '0'}
                conn.request(method, target, body=body, headers=send_headers)
                response = conn.getresponse()
                status = response.status
                if type(status) is not int or not 100 <= status <= 599 \
                        or (100 <= status < 200 and status != 101):
                    # _HTTPResponse already skips interim 1xx; one
                    # reaching here (foreign connection class) must
                    # never be treated as final or pooled, or the
                    # real final response desyncs the next request.
                    raise http.client.HTTPException(
                        f'unexpected interim/invalid status: {status!r}')
                try:
                    reason = response.reason
                except Exception:
                    reason = ''
                response_headers = response.msg
                try:
                    length = response.length
                except Exception:
                    length = None
                if type(length) is not int or length < 0:
                    length = None
                data, consumed = _read_pooled_body(response, status, need_body)
                # consumed 只说明字节数对得上；fp 没关（isclosed
                # 为假）说明 http.client 状态机还没复位，连接回池
                # 后下一次请求会 CannotSendRequest。两道都过才回池
                # （无 isclosed 属性的假响应以 consumed 为准；
                # isclosed 存在却不可调用/抛错则保守不回池）。
                _missing = object()
                try:
                    isclosed = getattr(response, 'isclosed', _missing)
                    fp_closed = isclosed is _missing or (
                        callable(isclosed) and bool(isclosed()))
                except Exception:
                    fp_closed = False
                try:
                    reusable = consumed and not response.will_close \
                        and method not in ('HEAD', 'CONNECT') \
                        and status != 101 and fp_closed \
                        and len(data) <= _HTTP_POOL_REUSE_MAX_BODY \
                        and (length is None
                             or length <= _HTTP_POOL_REUSE_MAX_BODY) \
                        and not _connection_has_unread_data(conn)
                except Exception:
                    reusable = False
                if reusable:
                    _return_http_connection(key, conn, born)
                else:
                    _close_connections([conn])
                settled = True
            except (ConnectionRefusedError, socket.gaierror) as e:
                # 连接建立/DNS 阶段失败，请求确证未送达：所有方法可重试。
                _close_connections([conn])
                settled = True
                logger.error(f'urllib {url}\n{str(e)[:100]}', silence=silence)
                if not budget.can_retry():
                    raise ConnectionError(f'{_mask_url_userinfo(url)} \n{str(e)[:100]}') from None
                budget.note_transport_failure()
                continue
            except socket.timeout:
                _close_connections([conn])
                settled = True
                logger.error(f'urllib timeout {url=}', silence=silence)
                if method not in _IDEMPOTENT_METHODS or not budget.can_retry():
                    raise TimeoutError(f'url={_mask_url_userinfo(url)!r}') from None
                budget.note_transport_failure()
                continue
            except (http.client.RemoteDisconnected, BrokenPipeError) as e:
                _close_connections([conn])
                settled = True
                _drop_idle_connections(key)  # server may have restarted
                # 只有复用的连接才可能是“空闲时被服务器关闭、请求没送达”；
                # 且即便如此也只对幂等方法免费重试，非幂等可能已处理。
                if reused and method in _IDEMPOTENT_METHODS \
                        and not budget.stale_retry_used:
                    budget.stale_retry_used = True
                    continue
                logger.error(f'urllib {url}\n{str(e)[:100]}', silence=silence)
                if method not in _IDEMPOTENT_METHODS or not budget.can_retry():
                    raise ConnectionError(f'{_mask_url_userinfo(url)} \n{str(e)[:100]}') from None
                budget.note_transport_failure()
                continue
            except (OSError, http.client.HTTPException) as e:
                _close_connections([conn])
                settled = True
                logger.error(f'urllib {url}\n{str(e)[:100]}', silence=silence)
                if method not in _IDEMPOTENT_METHODS or not budget.can_retry():
                    raise ConnectionError(f'{_mask_url_userinfo(url)} \n{str(e)[:100]}') from None
                budget.note_transport_failure()
                continue
            except (ValueError, UnicodeError) as e:
                # 畸形头值/主机名编码失败：重试也不会好，统一契约异常。
                _close_connections([conn])
                settled = True
                raise ConnectionError(f'{_mask_url_userinfo(url)} \n{str(e)[:100]}') from None
            finally:
                if not settled:
                    _close_connections([conn])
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
                if redirects > _MAX_REDIRECTS:
                    raise ConnectionError(f'too many redirects: {_mask_url_userinfo(url)}')
                new_url = safe_url(urllib.parse.urljoin(url, location))
                if urllib.parse.urlsplit(new_url).scheme.lower() not in ('http', 'https'):
                    # file://、ftp:// 等绝不跟随，也不交给 urllib 回退。
                    # 异常 msg 只写 scheme，目标 URL 可能带 userinfo 密码。
                    scheme = urllib.parse.urlsplit(new_url).scheme.lower()
                    raise urllib.error.HTTPError(
                        url, status,
                        f'redirect to non-http(s) url refused: {scheme}://...',
                        response_headers, io.BytesIO(data))
                headers = _headers_for_redirect(url, new_url, headers)
                url, userinfo_headers = _extract_userinfo(new_url, override=True)
                headers.update(userinfo_headers or {})
                if status in (301, 302, 303) and method == 'POST':
                    method, body = 'GET', None
                    headers = {k: v for k, v in headers.items()
                               if k.lower() not in ('content-type', 'content-length', 'transfer-encoding')}
                if http_proxy and not _is_bypass_host(url):
                    # 初始 LAN 直连池化、重定向跳到公网：池化没有代理
                    # 通道，必须回退 urllib 走代理（预算随 budget 携带），
                    # 不能直连绕过代理策略/泄漏真实 IP。
                    _validate_http_url(url)
                    raise _NotPoolable(url, method, body, headers,
                                       redirects=redirects)
                if _pool_key(url) is None:
                    _validate_http_url(url)  # 畸形目标报错，合法才回退 urllib
                    raise _NotPoolable(url, method, body, headers,
                                       redirects=redirects)
                continue

        # Match urllib: any non-2xx status is an HTTPError, including
        # unhandled 300/304/305 responses.
        if not 200 <= status < 300:
            raise urllib.error.HTTPError(url, status, reason, response_headers, io.BytesIO(data))
        return data


def _cap_http_error(error):
    """把 HTTPError 的响应体限量读入内存后替换 fp，保留 status/headers。

    与池化路径同一上限：错误体够看信息即可，绝不让大 body 全量
    占内存；调用方 ``e.read()`` 拿到的是截断后的内容。
    """
    try:
        data = error.read(_ERROR_BODY_MAX)
    except Exception as e:  # IncompleteRead 等：保留已读到的部分
        data = getattr(e, 'partial', b'') or b''
    try:
        error.close()
    except Exception:
        pass
    # 不能只换 error.fp：addinfourl 会把旧 fp 的 read 等方法缓存进
    # 实例 __dict__，换 fp 后 read() 仍读已关闭的旧流。构造新
    # HTTPError 保留 url/code/msg/headers。
    return urllib.error.HTTPError(error.url, error.code, error.msg,
                                  error.headers,
                                  io.BytesIO(data[:_ERROR_BODY_MAX]))


def _urllib_request(url, method, body, headers, timeout, budget, silence,
                    proxy, redirects=0):
    """urllib 路径的一次逻辑请求，与池化路径同一异常/重试契约。

    HTTPError 原样抛出（瞬时状态在预算内重试除外），不再被
    ``except URLError`` 吞掉重试丢状态码；传输失败非幂等方法只在
    连接被拒/DNS 失败（确证未送达）时重试。重试从重定向后的
    pending 请求继续（见 _RedirectState），不重放整条链，方法
    判定也用 pending 的最终方法。每次尝试新建 Request，避免
    代理/重定向对 Request 的原地修改污染重试。
    """
    timeout = _validate_timeout(timeout)
    state = _RedirectState(redirects)
    opener = _build_http_opener(proxy, _SafeRedirectHandler(state))
    url, headers = _extract_userinfo(url, headers)

    def adopt_pending():
        nonlocal url, method, body, headers
        pending, state.pending = state.pending, None
        if isinstance(pending, tuple) and len(pending) == 4:
            url, method, body, headers = pending

    while True:
        data = body
        if data is None and method in ('POST', 'PUT', 'PATCH'):
            data = b''  # 让 urllib 发 Content-Length: 0
        req = _make_request(url, data=data, method=method, headers=headers)
        # 重试与首发同属一条逻辑请求链：标记后 handler 不重置跳数。
        req._etlp_redirect_state = state
        try:
            return opener.open(req, timeout=timeout)
        except urllib.error.HTTPError as e:
            adopt_pending()
            if e.code in _TRANSIENT_STATUSES and budget.can_retry() \
                    and (e.code == 429 or method in _IDEMPOTENT_METHODS):
                logger.error(f'urllib {e.code=} {url=}', silence=silence)
                budget.note_failure()
                delay_headers = e.headers
                e.close()
                budget.sleep_before_retry(delay_headers, budget.failures)
                continue
            raise _cap_http_error(e)
        except ConnectionError:
            raise  # 重定向预检/超限等契约异常，不按传输失败重试
        except (socket.timeout, TimeoutError):
            adopt_pending()
            logger.error(f'urllib timeout {url=}', silence=silence)
            if method not in _IDEMPOTENT_METHODS or not budget.can_retry():
                raise TimeoutError(f'url={_mask_url_userinfo(url)!r}') from None
            budget.note_transport_failure()
        except urllib.error.URLError as e:
            adopt_pending()
            reason = e.reason
            if isinstance(reason, (socket.timeout, TimeoutError)):
                logger.error(f'urllib timeout {url=}', silence=silence)
                if method not in _IDEMPOTENT_METHODS or not budget.can_retry():
                    raise TimeoutError(f'url={_mask_url_userinfo(url)!r}') from None
            elif isinstance(reason, (ConnectionRefusedError, socket.gaierror)):
                # 连接/DNS 阶段失败，请求确证未送达，所有方法可重试。
                logger.error(f'urllib {url}\n{str(e)[:100]}', silence=silence)
                if not budget.can_retry():
                    raise ConnectionError(f'{_mask_url_userinfo(url)} \n{str(e)[:100]}') from None
            else:
                logger.error(f'urllib {url}\n{str(e)[:100]}', silence=silence)
                if method not in _IDEMPOTENT_METHODS or not budget.can_retry():
                    raise ConnectionError(f'{_mask_url_userinfo(url)} \n{str(e)[:100]}') from None
            budget.note_transport_failure()
        except http.client.InvalidURL as e:
            adopt_pending()
            raise ConnectionError(f'invalid url: {_mask_url_userinfo(url)!r} ({e})') from None
        except (ValueError, UnicodeError) as e:
            adopt_pending()
            raise ConnectionError(f'{_mask_url_userinfo(url)} \n{str(e)[:100]}') from None
        except (OSError, http.client.HTTPException) as e:
            adopt_pending()
            logger.error(f'urllib {url}\n{str(e)[:100]}', silence=silence)
            if method not in _IDEMPOTENT_METHODS or not budget.can_retry():
                raise ConnectionError(f'{_mask_url_userinfo(url)} \n{str(e)[:100]}') from None
            budget.note_transport_failure()

def requests_urllib(host, *, params=None, _json=None, decode=False, timeout=5.0, headers=None, req_only=False,
                    http_proxy='', get_json=False, save_path='', retry=5, silence=False, res_only=False,
                    method=None):
    if not req_only:
        # Invalid timeout is a caller bug: ValueError before any
        # pool/network state is touched (see _validate_timeout).
        timeout = _validate_timeout(timeout)
    _json = json.dumps(_json).encode('utf-8') if _json else None
    # 旧语义：带 _json 时即便显式 method='GET' 也发 POST（无调用方
    # 依赖 GET 带 JSON body，恢复旧行为避免静默行为变化）。
    if _json and (method is None or method.upper() == 'GET'):
        method = 'POST'
    params = urllib.parse.urlencode(params) if params else None
    host = host + '?' + params if params else host
    host = safe_url(host)
    _validate_http_url(host)
    host, headers = _extract_userinfo(host, headers)
    http_proxy = http_proxy or configs.script_proxy
    use_proxy = bool(http_proxy) and not _is_bypass_host(host)
    # 合并头并保留原始大小写（camelCase 凭据头识别依赖它），
    # 同名头后写覆盖先写、大小写不敏感去重，与旧 add_header 一致。
    request_headers = {}

    def _set_header(name, value):
        for existing in [k for k in request_headers
                         if k.lower() == name.lower()]:
            del request_headers[existing]
        request_headers[name] = value

    _set_header('User-Agent', 'embyToLocalPlayer/1.1')
    for name, value in (headers or {}).items():
        _set_header(name, value)
    if _json or get_json:
        _set_header('Content-Type', 'application/json; charset=utf-8')
        _set_header('Accept', 'application/json')
    if req_only:
        return _make_request(host, method=method, headers=request_headers)

    request_method = (method or 'GET').upper()
    budget = _RetryBudget(retry, timeout)
    redirects = 0

    # JSON/text requests dominate playback startup and benefit from a warm
    # connection; streaming, downloads and proxied requests keep the
    # battle-tested urllib path.
    if not (res_only or save_path or use_proxy) and _pool_key(host) is not None:
        try:
            data = _pooled_request(host, request_method, _json, request_headers,
                                   timeout, retry, silence,
                                   need_body=bool(decode or get_json), budget=budget,
                                   http_proxy=http_proxy)
        except _NotPoolable as e:
            # A redirect left the poolable subset (IPv6/userinfo); hand the
            # pending request to urllib instead of replaying the original
            # one. The retry budget carries over across the fallback.
            logger.info(f'http pool fallback to urllib: {e}')
            host, request_method, _json, request_headers = \
                e.url, e.method, e.body, e.headers
            redirects = e.redirects
        else:
            if decode:
                return data.decode()
            if get_json:
                return json.loads(data.decode())
            return None

    response = _urllib_request(host, request_method, _json, request_headers,
                               timeout, budget, silence, http_proxy,
                               redirects=redirects)
    if res_only:
        return response
    if not (decode or get_json or save_path):
        response.close()  # 不需要 body 就不全量读入内存
        return None
    try:
        payload = response.read()
    except (OSError, http.client.HTTPException) as e:
        raise ConnectionError(
            f'{_mask_url_userinfo(host)} \n{str(e)[:100]}') from None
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
    """不跟随任何重定向：抛 HTTPError，由调用方提取 Location。"""

    def http_error_301(self, req, fp, code, msg, hdrs):
        return None

    http_error_302 = http_error_303 = http_error_307 = http_error_308 \
        = http_error_301


# follow 模式就是安全跟随 handler 本身。旧实现曾在 301 处截断
# （注释“避免重复301，原因未知”），导致链首 301 时只拿到中间
# 地址；现在跳数上限 _MAX_REDIRECTS 已防重复/循环 301，正常跟随。
FollowHTTPRedirectHandler = _SafeRedirectHandler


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


def _redirect_cache_get(key, pattern_key=None):
    now = time.time()
    with _redirect_cache_lock:
        entry = _redirect_cache.get(key)
        if not entry:
            return None
        target, inserted = entry
        for pattern, expire in _redirect_expire_rules():
            if not pattern.search(pattern_key or str(key)):
                continue
            if now - inserted > expire:
                del _redirect_cache[key]
                logger.info('redirect_cache_expired: '
                            f'{_mask_url_userinfo(pattern_key or key)}')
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
    # skip 模式缓存的是第一跳、follow 模式是最终目标，缓存必须
    # 按模式隔离，否则互相命中返回错误层级的地址。
    cache_key = (bool(follow_redirect), key)
    if cache := _redirect_cache_get(cache_key, pattern_key=key):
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
            location = e.headers.get('Location') if e.headers else None
            if e.code in (301, 302, 303, 307, 308) and location:
                # skip 模式提取第一跳 Location；相对/协议相对先按
                # 当前 URL 补全、引用空格/非 ASCII 再检查。follow
                # 模式走到这里只剩不可跟随目标（如 ftp），提取后
                # 会被下面的校验拒绝并回退原 URL。
                jump_url = safe_url(
                    urllib.parse.urljoin(e.url or url, location))
            else:
                logger.error(f'{e.code=} get_redirect_url: {str(e)[:100]}')
                jump_url = e.url
        finally:
            e.close()
    except Exception as e:
        logger.error(f'disable redirect: code={getattr(e, "code", None)} get_redirect_url: {str(e)[:100]}')
    # 非 http/https 或畸形的跳转目标（如 file://、:0）绝不返回给
    # 播放器或进缓存；目标统一引用空格/非 ASCII 再返回。
    jump_url = safe_url(jump_url)
    try:
        _validate_http_url(jump_url)
    except ConnectionError:
        logger.error('get_redirect_url: refuse invalid target '
                     f'{_mask_url_userinfo(jump_url)!r}')
        jump_url = url
    _log = f'get_redirect_url: used time={str(time.time() - start)[:4]}'
    if jump_url != url:
        logger.info(f'{_log} success')
        _redirect_cache_put(cache_key, jump_url)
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
