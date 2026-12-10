import atexit
import datetime
import getpass
import os
import pathlib
import platform
import queue
import re
import shutil
import sys
import threading
import typing
from configparser import ConfigParser


def mini_conf():
    cwd = os.path.dirname(os.path.dirname(__file__))
    _platform = 'Android' if hasattr(sys, 'getandroidapilevel') else platform.system()
    path = [os.path.join(cwd, 'embyToLocalPlayer' + ext) for ext in (
        f'-{_platform}.ini', '.ini', '_config.ini') if ext]
    path = [i for i in path if os.path.exists(i)][0]
    config = ConfigParser()
    config.read(path, encoding='utf-8-sig')
    return config


raw_stdout = sys.stdout
raw_stdout.reconfigure(encoding='utf-8-sig', errors='replace')


class RotatingLogFile:
    """Size-based log rotation: ``log.txt``, ``log.txt.1`` … ``log.txt.N``.

    日志路径永不抛异常：轮转/写入失败只丢这一条（或退回 append 续写），
    不能杀死打印线程导致日志队列无界增长。
    """

    def __init__(self, path, max_bytes=10 * 1024 * 1024, max_files=5):
        self.path = path
        self.max_bytes = max_bytes
        self.max_files = max_files
        self.written = 0
        self.lock = threading.Lock()
        self.file = None
        self.closed = False
        self._fork_orphans = []
        folder = os.path.dirname(path)
        try:
            if folder:
                os.makedirs(folder, exist_ok=True)
            self.written = os.path.getsize(path) if os.path.exists(path) else 0
        except (OSError, ValueError):
            pass  # 含空字节等畸形路径也不能让日志构造抛异常
        self._open('a')

    def _open(self, mode):
        try:
            # newline='' 关闭平台换行翻译（Windows \n -> \r\n），
            # written 的 utf-8 字节计数才与实际落盘一致，轮转不偏晚。
            self.file = open(self.path, mode, encoding='utf-8',
                             errors='replace', newline='')
        except (OSError, ValueError):
            self.file = None
        return self.file is not None

    def _close_file(self):
        if self.file is not None:
            try:
                self.file.close()
            except (OSError, ValueError):
                pass
            self.file = None

    def _rotate(self):
        self._close_file()
        try:
            for index in range(self.max_files - 1, 0, -1):
                src = self.path if index == 1 else f'{self.path}.{index - 1}'
                if os.path.exists(src):
                    os.replace(src, f'{self.path}.{index}')
        except OSError:
            # 轮转失败（如历史文件被占用）就 append 续写当前文件，
            # 绝不截断丢历史；written 清零相当于再攒一个周期才重试轮转。
            self._open('a')
            self.written = 0
            return
        if not self._open('w'):
            self._open('a')
        self.written = 0

    def write(self, text):
        with self.lock:
            if self.closed:
                return  # close() 后不再复活重开
            try:
                if self.written >= self.max_bytes:
                    self._rotate()
            except (OSError, ValueError):
                self._close_file()
            # 文件被外部关闭时在写之前就重开；write 本身一旦抛错，
            # 可能已经部分落盘，整条重写会造成重复——宁可丢这一条
            # （或只剩已落盘的部分），关掉文件让下一条重新 append。
            if self.file is None or getattr(self.file, 'closed', False):
                self._close_file()
                if not self._open('a'):
                    return
            try:
                self.file.write(text)
            except (OSError, ValueError):
                self._close_file()
                return
            # write 已接受这条文本：之后 flush 失败也不能整条重写，
            # 否则同一行会出现两次。关掉文件让下一条重新 append。
            self.written += len(text.encode('utf-8', errors='replace'))
            try:
                self.file.flush()
            except (OSError, ValueError):
                self._close_file()

    def close(self):
        with self.lock:
            self.closed = True
            self._close_file()

    def flush(self):
        with self.lock:
            if self.closed:
                return
            try:
                if self.file is not None:
                    self.file.flush()
            except (OSError, ValueError):
                self._close_file()

    def _reset_after_fork(self):
        """fork 子进程：父进程的文件对象/计数不能再用。

        旧文件对象与父进程共享 fd 与缓冲：直接 close 会把父进程
        未落盘的缓冲在子进程再 flush 一份（重复行），丢弃引用又会
        被 GC close 同样 flush。所以把旧对象挂进 _fork_orphans
        永久持有（子进程生命周期内泄漏一个对象），新写打开自己的
        append 句柄；written 按文件实际大小重算，轮转状态不再与
        父进程共享。closed 不复位：父进程已主动 close() 的日志，
        子进程不能复活续写（没关的 closed 本来就是 False）。
        """
        self.lock = threading.Lock()
        if self.file is not None:
            self._fork_orphans.append(self.file)
            self.file = None
        try:
            self.written = os.path.getsize(self.path) \
                if os.path.exists(self.path) else 0
        except (OSError, ValueError):
            self.written = 0


# 凭据头/参数名判断：net_tools 跨主机剥离与下面日志打码共用同一套
# 归一化逻辑（放 configs 是因为 net_tools 依赖 configs，反之会循环
# import）。头名大小写/分隔符都不敏感：X-AccessToken、X-accesstoken、
# X-ACCESSTOKEN、X.Access.Token、X|Pass 是同一个头。所以先归一化
# （NFKC、百分号解码、去分隔符、小写）再按"词干族"判断，而不是
# 逐个枚举形态（前几轮的失败模式正是只覆盖被点名的拼写）：
# - 强词干（token/secret/password/apikey/bearer/...）只要出现在
#   归一化名里就敏感，拼接/复数/带数字后缀（X-Tokens、X-Token2）
#   一并覆盖；
# - 弱词干（pass/pwd/pin/sig/sign/key/private/sid/auth/...）按
#   词段族判断：词段本身、词段带数字/复数后缀（pwd2、keys）、
#   拼接在词段尾部（userpwd、dbpass、xpass、phpsessid）、或
#   拼接在词段头部且后跟值类后缀（pwdhash、keyvalue、authid）
#   都敏感；pwd/private 子串本身足够特异，也直接判敏感；
# - 安全词素（secretary/tokenizer/monkey/author/authenticate/
#   compass/design/publickey/...）先从归一化名里剔除再判断，
#   既不误伤正常头，secretary-token 这类拼接也仍能抓到 token；
# - 元数据后缀（token-count、signature-algorithm、key-length、
#   auth-type）的值是计数/算法名/类型，不是凭据，不剥离不打码。
import unicodedata as _unicodedata

_SENSITIVE_HEADERS = frozenset((
    'authorization', 'proxyauthorization', 'cookie', 'setcookie', 'host'))
_SENSITIVE_STRONG_STEMS = (
    'token', 'secret', 'password', 'passwd', 'passphrase', 'passcode',
    'credential', 'apikey', 'bearer', 'jwt', 'hmac', 'signature',
    'cookie', 'csrf', 'xsrf', 'privatekey', 'session', 'signid',
    'keyid', 'authorization', 'authorisation', 'authentication',
    'dpop', 'sessid')
_SENSITIVE_SEGMENTS = frozenset((
    'auth', 'authorization', 'authorisation', 'authentication', 'key',
    'sign', 'sig', 'pass', 'pwd', 'pin', 'dpop', 'private', 'session',
    'credential', 'credentials', 'sid', 'sess', 'sessid', 'otp'))
_WEAK_STEMS = ('pass', 'pwd', 'pin', 'sig', 'sign', 'key', 'private',
               'sid', 'sessid', 'otp', 'auth')
# 弱词干拼在词段头部时，后跟这些后缀才算凭据名（pwdhash、authid）；
# signal/passage/keyboard 的后缀不在表里，不误伤。
_VALUE_SUFFIXES = frozenset((
    'hash', 'value', 'val', 'data', 'code', 'text', 'string', 'field',
    'header', 'cred', 'creds', 'info', 'detail', 'details', 'content',
    'payload', 'body', 'key', 'file', 'store', 'pair', 'ring',
    'material', 'id', 'token', 'secret', 'pass', 'pwd', 'sign', 'sig',
    'session', 'cookie'))
_SAFE_LEXEMES = (
    'secretaries', 'secretary', 'tokenization', 'tokenisation',
    'tokenizer', 'monkey', 'donkey', 'turkey', 'hockey', 'keyboard',
    'keynote', 'authority', 'authenticate', 'author', 'compass',
    'bypass', 'design', 'assign', 'resign', 'publickey', 'hairpin',
    'spin')
_METADATA_SEGMENTS = frozenset((
    'count', 'algorithm', 'alg', 'type', 'length', 'size', 'format',
    'version', 'expiry', 'expires', 'ttl'))
_CAMEL_BOUNDARY_RE = re.compile(r'(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])')
_PERCENT_RE = re.compile(r'%([0-9A-Fa-f]{2})')


def _strip_safe_lexemes(text):
    for lexeme in _SAFE_LEXEMES:
        if lexeme == 'author':
            # authorisation/authorization 不是 author，不能剔。
            text = re.sub(r'author(?!is|iz)', '', text)
        elif lexeme in text:
            text = text.replace(lexeme, '')
    return text


def _name_segments(name):
    """名字拆词段：camelCase 边界 + 任意非字母数字分隔符。"""
    spaced = _CAMEL_BOUNDARY_RE.sub('-', name)
    return [seg for seg in re.split(r'[^a-z0-9]+', spaced.lower()) if seg]


def _segment_core(segment):
    return re.sub(r'\d+$', '', segment)


def is_sensitive_header_name(name):
    """头/参数名是否携带凭据（归一化判断，见上方注释）。"""
    name = _unicodedata.normalize('NFKC', str(name))
    if '%' in name:  # api%5Fkey 与 api_key 是同一个名
        name = _PERCENT_RE.sub(
            lambda m: chr(int(m.group(1), 16)), name)
    normalized = re.sub(r'[^a-z0-9]', '', name.lower())
    if not normalized:
        return False
    if normalized in _SENSITIVE_HEADERS:
        return True
    segments = _name_segments(name)
    cores = [_segment_core(seg) for seg in segments]
    # 元数据后缀：token-count / signature-algorithm 的值不是凭据。
    if len(cores) >= 2 and cores[-1] in _METADATA_SEGMENTS:
        return False
    reduced = _strip_safe_lexemes(normalized)
    if not reduced or reduced in ('x', 'www'):
        return False
    if any(stem in reduced for stem in _SENSITIVE_STRONG_STEMS):
        return True
    if 'pwd' in reduced or 'private' in reduced:
        return True
    for core in cores:
        if not core:
            continue
        core = _strip_safe_lexemes(core)
        if not core:
            continue
        if core in _SENSITIVE_SEGMENTS or core.rstrip('s') in (
                'key', 'pwd', 'pin', 'sig', 'sign', 'pass', 'sid'):
            return True
        if core.endswith(_WEAK_STEMS):
            return True
        for stem in _WEAK_STEMS:
            if core.startswith(stem) \
                    and core[len(stem):] in _VALUE_SUFFIXES:
                return True
    # 拼接名整体以弱词干结尾（userpwd、connectsid、xauth），
    # 词段拆不开时靠归一化名兜底（安全词素已剔除）。
    trimmed = re.sub(r'(?:\d|s)+$', '', reduced) or reduced
    return trimmed.endswith(_WEAK_STEMS)


# 通用凭据打码：与具体配置名单无关的形态一律遮掉，日志常被贴出来
# 排查问题，任何一条漏了都是可直接冒用的凭据。覆盖形态：
# - URL userinfo：scheme:// 或协议相对 //，密码可含 @、空格、?、#
#   （未编码）；无 scheme 的 user:pass@host（代理配置剥掉 scheme
#   后的形态），密码同样可含 @ 与空格。host 校验接受 IDN、百分号
#   编码、zone-id、任意长端口与各种终止符，但时间/比例类正常
#   文本（12:30@cafe、a:b@c）不误遮；
# - Telegram bot token：/bot<id>:<hash> 路径（大小写/编码冒号/
#   无尾斜杠都遮）与裸 token 值；/botany 这类正常路径不误遮；
# - Bearer/Basic 裸值（含折行、短 token、$ 等字符）、裸 JWT、
#   /token/<value>/ 路径段凭据；
# - 参数/头形态 name=value、name: value、name = value、JSON/dict
#   的 "name": "value" / 'name': 'value'（含 bytes repr 的
#   b'name': b'value'）、PHP 式 name[]=/auth[token]=、XML 元素
#   <name>value</name>、=> / -> / 全角冒号 / %3D 分隔符、值跨行、
#   无分隔符头 X-Api-Key value。name 是否敏感走上面的归一化判断；
# - 冒号形态的值是整行（头语义），密码/cookie/authorization 类
#   等号形态遮到 & 或行尾：值里可含空格与多段，只遮第一个词
#   会漏后半段（代价是同行后续空格分隔参数一并被遮，见下）。
# 性能：打码在每条日志的调用线程同步执行，全部扫描都是线性或
# 有界回溯——userinfo 用手动扫描（每个 @ 只处理一次、有效 host
# 切分扫描区间），名字扫描的名字/空格/括号段都有长度上限。
# 紧凑 JSON、时间戳串、header dump 这类多冒号无 @ 长串不能把它
# 拖成二次方（旧 bare userinfo 正则正是这样爆的）。


def _host_after(value, at):
    """``value[at] == '@'`` 时解析其后 host，返回 (end, strength, port)。

    strength 2 = 强 host（带点/端口/括号/localhost），1 = 裸 host
    名，None = 不是 host（@ 只是密码/文本的一部分）。host 接受
    IDN 与百分号编码，端口不限长且可带字母下划线，终止符覆盖
    / ? # \\ | & ! ~ 等——校验太窄会让密码原样进日志。
    """
    i = at + 1
    if i >= len(value):
        return None
    if value[i] == '[':
        close = value.find(']', i + 1, i + 80)
        if close == -1:
            return None
        inside = value[i + 1:close]
        if (':' not in inside and '.' not in inside) or any(
                not (c.isalnum() or c in ':.%-_') for c in inside):
            return None
        end, port = close + 1, False
        if end < len(value) and value[end] == ':':
            j = end + 1
            while j < len(value) and (value[j].isalnum()
                                      or value[j] in '_-'):
                j += 1
            port, end = j > end + 1, j
        if end < len(value) and value[end] not in _HOST_TERMINATORS:
            return None
        return end, 2, port
    start = i
    while i < len(value) and (value[i].isalnum() or value[i] in '._-%'):
        i += 1
    host = value[start:i]
    if not host or host[0] in '.-' or host[-1] == '-':
        return None
    end, port = i, False
    if i < len(value) and value[i] == ':':
        j = i + 1
        while j < len(value) and (value[j].isalnum() or value[j] in '_-'):
            j += 1
        port, end = j > i + 1, j
    if end < len(value) and value[end] not in _HOST_TERMINATORS:
        return None
    strong = '.' in host or port or host.lower() == 'localhost'
    return end, 2 if strong else 1, port


_HOST_TERMINATORS = frozenset(
    ' \t\r\n/?#\'"<>() ,;}]\\|&!~`:，。；：、')
_USER_CHARS = frozenset('._-%~')
_CREDENTIAL_LABELS = frozenset((
    'user', 'username', 'login', 'proxy', 'account', 'userid',
    'user_id', 'admin', 'root'))


def _userinfo_spans(value):
    """所有 userinfo 的 (start, at) 区间：value[start:at] 应被遮。

    两遍线性扫描：先 // authority（密码可含 @/空格/?/#，取最后
    一个 host 合法的 @），再 bare user:pass@host（有效 host 的 @
    切分扫描区间，区间内冒号逐个试，密码检查扫到下一个冒号/
    分隔符即停，总量线性）。
    """
    spans = []
    covered_at = set()
    pos = 0
    while True:
        idx = value.find('//', pos)
        if idx == -1:
            break
        start = idx + 2
        end = start
        while end < len(value) and value[end] not in '/\n\'"<>()[]{}':
            end += 1
        region = value[start:end]
        # authority 里第一个空白/查询符必须在 userinfo 冒号之后，
        # 否则这是普通 URL 后跟裸 userinfo（example.com and
        # user:pass@host），交给 bare 扫描，别整段吞掉。
        colon = region.find(':')
        first_space = min((region.find(c) for c in ' \t?#&;,='
                           if region.find(c) != -1), default=-1)
        if first_space == -1 or (colon != -1 and colon < first_space):
            at = region.rfind('@')
            while at != -1:
                host = _host_after(value, start + at)
                if host is not None:
                    spans.append((start, start + at))
                    covered_at.add(start + at)
                    break
                at = region.rfind('@', 0, at)
        pos = max(end, idx + 2)
    floor = 0
    pos = 0
    while True:
        at = value.find('@', pos)
        if at == -1:
            break
        pos = at + 1
        if at in covered_at or at < floor:
            continue
        host = _host_after(value, at)
        if host is None:
            continue
        host_end, strength, _port = host
        span = _bare_userinfo_span(value, floor, at, strength)
        if span is not None:
            spans.append(span)
        # 有效 host 切分区间：后续 @ 的 userinfo 不可能跨过它
        # （密码含 @ 时先出现的 @ host 校验必然失败，不切分）。
        floor = host_end
        pos = max(pos, host_end)
    return sorted(spans)


def _bare_userinfo_span(value, floor, at, strength):
    """在 value[floor:at] 里找 user:pass 的 (user_start, at)。"""
    colon = value.find(':', floor, at)
    while colon != -1:
        user_start = colon
        while user_start > floor and (
                value[user_start - 1].isalnum()
                or value[user_start - 1] in _USER_CHARS):
            user_start -= 1
        user = value[user_start:colon]
        boundary = value[user_start - 1] if user_start > floor else ''
        if 1 <= len(user) <= 128 and boundary != '@' \
                and _password_ok(value, colon, at, user, strength):
            return user_start, at
        colon = value.find(':', colon + 1, at)
    return None


def _password_ok(value, colon, at, user, strength):
    """value[colon+1:at] 是否像密码（而非普通文本的冒号后半段）。"""
    start = colon + 1
    if start >= at:
        return strength == 2  # user:@host 空密码也遮用户名
    if value[start] in ' \t':
        # user: SECRET@host 是凭据形态，但 note: alice@example.com
        # 是普通文本——冒号后空格只认凭据类标签名，单 token 值。
        rest = value[start:at].strip()
        if not rest or any(c in rest for c in ' \t:@/'):
            return False
        return user.lower() in _CREDENTIAL_LABELS \
            or is_sensitive_header_name(user)
    # 扫密码段：含空白时不许再含冒号/分隔符（短语密码可以，
    # "error: something user:pass@host" 的第一个冒号不行——
    # 扫到第二个冒号即判定，总量随区间长度线性）。
    seen_space = False
    for i in range(start, at):
        char = value[i]
        if char in '/\n':
            return False
        if char in ' \t':
            seen_space = True
        elif seen_space and char in ':;,&?#<>()[]{}\'"':
            return False
    password = value[start:at].strip()
    if strength == 1:
        # 裸 host 无点无端口：a:b@c、12:30@cafe 这类正常文本
        # 不误遮，要求 user/pass/host 都有最小长度且非时间形态。
        host_len = 0
        i = at + 1
        while i < len(value) and (value[i].isalnum()
                                  or value[i] in '._-%'):
            host_len += 1
            i += 1
        if len(user) < 2 or len(password) < 2 or host_len < 3:
            return False
        if user.isdigit() and password.isdigit():
            return False
    elif user.isdigit() and password.isdigit() \
            and len(user) <= 2 and len(password) <= 2:
        return False  # 12:30@cafe.com 是时间+地点，不是 userinfo
    return True


def _mask_userinfo(value):
    spans = _userinfo_spans(value)
    if not spans:
        return value
    parts, cursor = [], 0
    for start, at in spans:
        if start < cursor:
            continue
        parts.append(value[cursor:start])
        parts.append('_hide_userinfo_')
        cursor = at
    parts.append(value[cursor:])
    return ''.join(parts)


_BOT_PATH_MASK_RE = re.compile(
    r'(?i)(/bot)(?:\d{5,}(?:(?::|%3a)[A-Za-z0-9_-]+)?'
    r'|[A-Za-z0-9_-]{16,})(?=[/\s\'"<>?#&]|$)')
_BOT_VALUE_RE = re.compile(
    r'\b\d{5,}(?::|%3[aA])'
    r'(?=[A-Za-z0-9_-]*[A-Z0-9_-])[A-Za-z0-9_-]{10,}\b')
# 无分隔符的 Bearer/Basic 裸值（Authorization Bearer v），含折行；
# 短 token 要求带数字/混合形态，避免把 "Bearer of ..." 的普通词
# 当凭据。token 字符集含 $ 等，余段不能留在遮蔽外。
_BEARER_VALUE_RE = re.compile(
    r'(?i)\b(Bearer|Basic)([ \t]+|[ \t]*\r?\n[ \t]*)'
    r'([A-Za-z0-9._~+/=$%:-]{3,})')
_JWT_RE = re.compile(
    r'\beyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b')
_PATH_TOKEN_RE = re.compile(
    r'(?i)(/(?:access[-_]?token|api[-_]?key|private[-_]?key|token|'
    r'secret|password|passwd|session|auth|sid)/)'
    r'(?!(?:login|logout|callback|refresh|revoke|info|status|check)'
    r'(?:/|\s|\?|#|$))[A-Za-z0-9._~+/=-]{8,}')


def _mask_bearer(match):
    token = match.group(3)
    if len(token) < 8 and not any(c.isdigit() for c in token) \
            and token.isalpha() and token.islower():
        return match.group(0)  # Bearer + 普通小写词，不是凭据
    return f'{match.group(1)}{match.group(2)}_hide_'


# name 分隔符扫描：只匹配名字与分隔符，值段手动定界。不能用
# 一条正则吃掉非敏感名字的值（如 url=http://h/?api_key=v 里 url
# 的值段会吞掉后面的 api_key），扫描器对非敏感名字只跳过名字
# 本身、继续在值里找。名字/空格/括号长度有界且名字前不许紧贴
# 字母数字（不在长词中间起匹配），长串扫描是线性的。
_NAME_SEP_MASK_RE = re.compile(
    r"""(?<![A-Za-z0-9])
        (?P<q1>['"]?)
        (?P<name>[A-Za-z0-9\uff21-\uff3a\uff41-\uff5a\uff10-\uff19]
            (?:[\w.\-\uff3f\uff0d\uff0e]|%[0-9A-Fa-f]{2}){0,63})
        ['"]?
        (?P<brackets>(?:\[[^\]\n]{0,32}\]){0,2})
        (?:[ \t]{0,64}(?P<sep>=>|->|[:=\uff1a\uff1d]|%3[dDaA])
           [ \t]{0,64}(?:\r?\n[ \t]{0,64})?
         |(?P<space_sep>[ \t]+))""", re.X)
_SENSITIVE_HINT_RE = re.compile(
    r'(?i)token|secret|pass|pwd|pin|sig|sign|key|auth|cookie|session|'
    r'private|credential|bearer|basic|jwt|hmac|otp|sid|sess|csrf|xsrf|'
    r'dpop')
# 等号形态遮到 & / 行尾的名字类：值可含空格与多段（密码短语、
# Cookie 多键、authorization=Bearer v）。代价：同行后续空格分隔
# 的正常参数一并被遮（query 的 & 分隔不受影响）——安全优先。
_EOL_VALUE_NAME_RE = re.compile(
    r'(?i)authorization|authorisation|authentication|cookie|bearer|'
    r'basic|password|passwd|passphrase|passcode|secret|private')
_PLACEHOLDER_RE = re.compile(r'^_(?:hide|mix)(?:_[a-z]+)*_$')
_COMMON_VALUE_WORDS = frozenset((
    'required', 'missing', 'expired', 'invalid', 'failed', 'error',
    'empty', 'none', 'null', 'true', 'false', 'please', 'check',
    'update', 'change', 'reset', 'success', 'ok', 'yes', 'no'))
_NULL_VALUES = frozenset(('null', 'none', 'nil', 'undefined', 'true',
                          'false'))


def _has_sensitive_hint(text):
    # 全角名字（ａｐｉ＿ｋｅｙ）先 NFKC 归一再查提示词，
    # 否则预检会把真凭据名挡在敏感判断之前。
    return bool(_SENSITIVE_HINT_RE.search(
        _unicodedata.normalize('NFKC', text)))


def _value_end(value, start, sep, eol_class):
    """手动定界敏感值，返回 (end, replacement, inner)。"""
    if start >= len(value):
        return start, '_hide_', ''
    # bytes repr 前缀：b'...' / rb"..." 按引号值处理，前缀保留。
    prefix_end = start
    if value[start] in 'bBrR' and start + 1 < len(value) \
            and value[start + 1] in '\'"':
        prefix_end = start + 1
    elif value[start:start + 2].lower() in ('rb', 'br') \
            and start + 2 < len(value) and value[start + 2] in '\'"':
        prefix_end = start + 2
    if prefix_end > start or value[start] in '\'"':
        quote = value[prefix_end]
        end = prefix_end + 1
        while end < len(value) and value[end] not in (quote, '\n'):
            end += 2 if value[end] == '\\' else 1
        inner = value[prefix_end + 1:end]
        if end < len(value) and value[end] == quote:
            end += 1
            replacement = f'{value[start:prefix_end]}{quote}_hide_{quote}'
            # 引号后紧贴的续段（token="abc"SECRET）或空格后还有
            # 一段（password: "abc" SECRET）：结构化分隔符
            # （, } ] & ;）之后才是真结束，否则遮到行尾/&。
            rest = value[end:end + 1]
            if rest and rest not in ',}])&;\n':
                if rest in ' \t':
                    tail = value[end:].lstrip(' \t')
                    if tail and tail[0] not in ',}])&;\n':
                        end = _scan_to(value, end, sep, eol_class)
                        replacement = '_hide_'
                else:
                    end = _scan_to(value, end, sep, eol_class)
                    replacement = '_hide_'
            return end, replacement, inner
        return end, f'{value[start:prefix_end]}{quote}_hide_', inner
    if value[start] in '<[({':
        close = {'<': '>', '[': ']', '(': ')', '{': '}'}[value[start]]
        end = value.find(close, start + 1)
        line_end = value.find('\n', start)
        if end != -1 and (line_end == -1 or end < line_end):
            inner = value[start + 1:end]
            return end + 1, f'{value[start]}_hide_{close}', inner
        end = _scan_to(value, start, sep, eol_class)
        return end, '_hide_', value[start:end]
    end = _scan_to(value, start, sep, eol_class)
    return end, '_hide_', value[start:end]


def _scan_to(value, start, sep, eol_class):
    """无引号值的结束位置（见 _EOL_VALUE_NAME_RE 的取舍）。"""
    if sep in (':', '\uff1a'):
        end = value.find('\n', start)
        return len(value) if end == -1 else end
    if sep == ' ':  # 无分隔符头：只遮一个 token
        end = start
        while end < len(value) and value[end] not in ' \t\r\n&\'"<>,;]}':
            end += 1
        return end
    stops = '&\n\'"' if eol_class else ' \t\r\n&\'"<>'
    end = start
    while end < len(value) and value[end] not in stops:
        end += 1
    return end


def _mask_name_values(value):
    parts = []
    cursor = 0  # value[:cursor] 已处理并写入 parts
    pos = 0     # 扫描位置
    while True:
        match = _NAME_SEP_MASK_RE.search(value, pos)
        if match is None:
            break
        pos = match.end()
        name = match.group('name')
        brackets = match.group('brackets') or ''
        bracket_names = re.findall(r'\[([^\]]*)\]', brackets)
        candidates = [name] + bracket_names
        if not any(_has_sensitive_hint(c) for c in candidates):
            continue
        if not any(is_sensitive_header_name(c) for c in candidates):
            continue
        if name.lower() == 'host' and not bracket_names:
            continue  # host 在剥离名单里，但不是凭据，不打码
        sep = match.group('sep') or ' '
        start = match.end()
        if sep == ' ':
            # 无分隔符头（X-Api-Key value）：名字须像头/参数名
            # （带 -/_ 或本身是强敏感词），值须像凭据而非普通词，
            # 否则 "password required" 这类日志会被误遮。
            if not any(c in name for c in '-_') \
                    and name.lower() not in (
                        'token', 'password', 'secret', 'cookie',
                        'authorization', 'bearer', 'apikey', 'session'):
                continue
            token_end = _scan_to(value, start, sep, False)
            token = value[start:token_end]
            # 值须像凭据：带数字/符号/全大写/足够长。普通词
            # （Secret Garden、token count:）不误遮。
            if len(token) < 6 or token.lower() in _COMMON_VALUE_WORDS \
                    or token.lower().rstrip(':') in _METADATA_SEGMENTS \
                    or token.endswith(':') \
                    or not (any(c.isdigit() for c in token)
                            or any(c in token for c in '-_./+=')
                            or token.isupper() or len(token) >= 16
                            or (token.isalpha() and token.islower()
                                and len(token) >= 12)):
                continue
        eol_class = bool(_EOL_VALUE_NAME_RE.search(
            name + ''.join(bracket_names)))
        end, replacement, inner = _value_end(value, start, sep, eol_class)
        if not inner or _PLACEHOLDER_RE.match(inner.strip()) \
                or inner.strip().lower() in _NULL_VALUES:
            continue  # 空值/占位符/null，不重复遮
        parts.append(value[cursor:start])
        parts.append(replacement)
        cursor = pos = end
    parts.append(value[cursor:])
    return ''.join(parts)


def _mask_xml_values(value):
    """<api_key>value</api_key> 元素形态（手动线性扫描）。"""
    if '<' not in value:
        return value
    parts, cursor, pos = [], 0, 0
    while True:
        lt = value.find('<', pos)
        if lt == -1:
            break
        name_match = re.match(r'<([A-Za-z][\w.-]{0,63})', value[lt:lt + 80])
        if name_match is None:
            pos = lt + 1
            continue
        name = name_match.group(1)
        gt = value.find('>', lt, lt + 512)
        if gt == -1:
            break
        if not _has_sensitive_hint(name) \
                or not is_sensitive_header_name(name) \
                or value[gt - 1] == '/':
            pos = gt + 1
            continue
        close_tag = f'</{name}>'
        close = value.find(close_tag, gt + 1)
        line_end = value.find('\n', gt + 1)
        if close == -1 or (line_end != -1 and line_end < close):
            # 未闭合：遮到行尾（同行后续内容宁可误遮不漏）。
            end = len(value) if line_end == -1 else line_end
            inner = value[gt + 1:end]
            if inner.strip():
                parts.append(value[cursor:gt + 1])
                parts.append('_hide_')
                cursor = end
            pos = end
            continue
        inner = value[gt + 1:close]
        if inner.strip() and not _PLACEHOLDER_RE.match(inner.strip()):
            parts.append(value[cursor:gt + 1])
            parts.append('_hide_')
            cursor = close
        pos = close + len(close_tag)
    parts.append(value[cursor:])
    return ''.join(parts)


def mask_sensitive_text(text):
    """遮掉文本中所有通用形态的凭据（URL/参数/头），返回新字符串。"""
    value = str(text)
    # 快速预检：没有任何分隔符/标记/敏感词提示时不必跑整套扫描。
    lowered = value.lower()
    if '@' not in value and '/bot' not in lowered and 'eyj' not in lowered \
            and not _SENSITIVE_HINT_RE.search(value):
        return value
    value = _mask_userinfo(value)
    value = _mask_xml_values(value)
    value = _BOT_PATH_MASK_RE.sub(r'\1_hide_bot_token_', value)
    value = _BOT_VALUE_RE.sub('_hide_bot_token_', value)
    value = _JWT_RE.sub('_hide_jwt_', value)
    value = _PATH_TOKEN_RE.sub(r'\1_hide_', value)
    value = _BEARER_VALUE_RE.sub(_mask_bearer, value)
    return _mask_name_values(value)


# Stdout 分片刷出的安全切点：打码按 chunk 独立执行，若把凭据从
# 中间切开（write('tok') 定时刷出、再 write('en=SECRET\n')），
# 两半各自都认不出凭据，明文落盘。所以分片刷出只能刷到"安全
# 切点"之前：切点之后的尾巴可能与后续写入拼成凭据（敏感名
# 前缀、敏感名+分隔符+未终止的值、Bearer 后半段、userinfo
# 未完成形态、bot/JWT/XML 未完成形态），留在缓冲里等后续写入
# 拼完整再整段打码。flush() 同样只刷安全前缀；close()/atexit
# 是进程/流的终点，强制刷出全部（打码后）。缓冲上限强制刷出
# 时若切在敏感值中间，后续写入的值续段会被抑制丢弃。
_SAFE_CUT_KEYWORDS = (
    'token', 'apikey', 'authorization', 'authorisation',
    'authentication', 'bearer', 'basic', 'password', 'passwd',
    'passphrase', 'passcode', 'secret', 'cookie', 'session',
    'private', 'credential', 'credentials', 'signature', 'auth',
    'key', 'pwd', 'pass', 'pin', 'sig', 'sign', 'sid', 'sessid',
    'csrf', 'xsrf', 'jwt', 'hmac', 'otp', 'dpop')


def _safe_cut(text):
    """text 中可安全分片刷出的前缀长度（见上方注释）。"""
    cut = len(text)
    for match in _NAME_SEP_MASK_RE.finditer(text):
        name = match.group('name')
        brackets = re.findall(r'\[([^\]]*)\]', match.group('brackets')
                              or '')
        candidates = [name] + brackets
        if not any(_has_sensitive_hint(c) for c in candidates):
            continue
        if not any(is_sensitive_header_name(c) for c in candidates):
            continue
        sep = match.group('sep') or ' '
        start = match.end()
        if start >= len(text):
            cut = min(cut, match.start())
            continue
        # 引号值已闭合且后跟结构化分隔符：值已完整，安全。
        quote_at = start
        if text[quote_at] in 'bBrR' and quote_at + 1 < len(text) \
                and text[quote_at + 1] in '\'"':
            quote_at += 1
        if text[quote_at] in '\'"':
            quote = text[quote_at]
            end = quote_at + 1
            while end < len(text) and text[end] not in (quote, '\n'):
                end += 2 if text[end] == '\\' else 1
            if end < len(text) and text[end] == quote:
                after = text[end + 1:end + 2]
                if after and after in ',}])&;':
                    continue
                cut = min(cut, match.start())
                continue
            cut = min(cut, match.start())
            continue
        if sep in (':', '\uff1a'):
            cut = min(cut, match.start())  # 冒号值到行尾，可能续写
            continue
        end = _scan_to(text, start, sep, False)
        if end >= len(text):
            cut = min(cut, match.start())
    token = re.search(r'([A-Za-z][\w.-]*)$', text)
    if token:
        normalized = re.sub(r'[^a-z0-9]', '', token.group(1).lower())
        if len(normalized) >= 2 and any(
                keyword.startswith(normalized)
                or normalized.endswith(keyword)
                or any(normalized.endswith(keyword[:i])
                       for i in range(3, len(keyword)))
                for keyword in _SAFE_CUT_KEYWORDS):
            cut = min(cut, token.start())
    for pattern in (
            r'(?i)\b(?:bearer|basic)(?:[ \t]+\S*)?$',
            r'//[^\s/]*$',
            r'(?<![\w@])[A-Za-z][\w.-]*:[^\s/@]*$',
            r'(?<![\w@])[A-Za-z][\w.-]*:[^\s]*@\S*$',
            r'(?i)/bot[^\s/]*$',
            r'(?i)/(?:access[-_]?token|api[-_]?key|private[-_]?key|'
            r'token|secret|password|passwd|session|auth|sid)/[^\s/]*$',
            r'eyJ[A-Za-z0-9_.-]*$',
            r'(?i)<(?:token|api[-_]?key|secret|password|passwd|auth|'
            r'session|sid|cookie|private)[^>]*>[^<]*$'):
        match = re.search(pattern, text)
        if match:
            cut = min(cut, match.start())
    xml = re.search(r'<([A-Za-z][\w.-]*)(?:\s[^>]*)?$', text)
    if xml and (_has_sensitive_hint(xml.group(1))
                and is_sensitive_header_name(xml.group(1))):
        cut = min(cut, xml.start())
    return cut


def _pending_cut(line):
    """完整行里"值在下一行"的凭据形态切点（line 不含尾换行）。

    "api_key":\\n"SECRET"、Bearer\\nSECRET、未闭合引号值、未闭合
    XML 敏感元素：这一行单独打码认不出凭据，必须与下一行拼
    完整再刷。其余完整行（含 token=abc）换行即终止，照常刷。
    """
    seg_start = line.rfind('\n') + 1
    seg = line[seg_start:]
    cut = len(seg)
    for match in _NAME_SEP_MASK_RE.finditer(seg):
        name = match.group('name')
        if not _has_sensitive_hint(name) \
                or not is_sensitive_header_name(name):
            continue
        start = match.end()
        if start >= len(seg):
            cut = min(cut, match.start())
            continue
        quote_at = start + (1 if seg[start] in 'bBrR'
                            and start + 1 < len(seg)
                            and seg[start + 1] in '\'"' else 0)
        if seg[quote_at] in '\'"':
            quote = seg[quote_at]
            end = quote_at + 1
            while end < len(seg) and seg[end] not in (quote, '\n'):
                end += 2 if seg[end] == '\\' else 1
            if end >= len(seg):
                cut = min(cut, match.start())
    for pattern in (r'(?i)\b(?:bearer|basic)[ \t]*$',
                    r'(?i)<(?:token|api[-_]?key|secret|password|'
                    r'passwd|auth|session|sid|cookie|private)'
                    r'[^>]*>[^<]*$'):
        match = re.search(pattern, seg)
        if match:
            cut = min(cut, match.start())
    return seg_start + cut


class Stdout:
    """stdout/stderr 替身：打码后同时写控制台与日志文件。

    print() 会把正文与 end 分两次 write，多线程直接 print 时若不
    做行缓冲，两条日志会在文件里交错成半行。按线程缓冲到换行再
    整段落盘（行原子性 + 打码能看到完整一行）。但进度输出
    （print('.', end='')、\\r 进度）没有换行，纯等换行会永不
    输出、无界积压，线程写半行后死亡残余还永久泄漏、ident 被
    复用时拼到别人行首。所以残余还有四条出路：
    - \\r 出现即刷到最后一个 \\r（进度刷新语义）；
    - 缓冲达到上限即整段刷出（无界积压封顶）；
    - 残余静置超过 _PARTIAL_FLUSH_SEC 由定时器刷出（进度点
      延迟可见、死线程残余自动清理；每次写入重置静置计时）；
    - flush() 刷全部线程残余，atexit 兜底进程退出。
    另在每次 write 时清扫已死亡线程的残余（ident 复用前先刷，
    残余后补换行，不与下一行拼成一行）。
    分片刷出（\\r/上限/定时器/flush）只刷安全切点之前的前缀，
    可能与后续写入拼成凭据的尾巴留在缓冲里（见 _safe_cut）；
    close()/atexit 强制刷出全部。
    """

    _BUFFER_MAX = 8192
    _PARTIAL_FLUSH_SEC = 0.5

    def __init__(self):
        self.log_file = mini_conf().get('dev', 'log_file', fallback='')
        if self.log_file:
            if self.log_file.startswith('./'):
                cwd = os.path.dirname(os.path.dirname(__file__))
                self.log_file = os.path.join(cwd, self.log_file.split('./', 1)[1])
            self.log_file = RotatingLogFile(self.log_file)
        self._lock = threading.Lock()          # emit 原子性
        self._buffer_lock = threading.Lock()   # _buffers/_timers
        self._buffers = {}
        self._timers = {}
        self._suppressed = set()  # 缓冲上限切在敏感值中间的线程
        atexit.register(self._flush_forced)

    # 文件对象接口：第三方库会查 isatty/encoding/fileno，缺了
    # 会在启用 log_file 后 AttributeError。委托真实 stdout。
    @property
    def encoding(self):
        return getattr(raw_stdout, 'encoding', None) or 'utf-8'

    @property
    def errors(self):
        return getattr(raw_stdout, 'errors', None) or 'replace'

    @property
    def name(self):
        return getattr(raw_stdout, 'name', '<stdout>')

    def isatty(self):
        isatty = getattr(raw_stdout, 'isatty', None)
        return bool(isatty()) if isatty else False

    def fileno(self):
        fileno = getattr(raw_stdout, 'fileno', None)
        if fileno is None:
            raise OSError('stdout has no fileno')
        return fileno()

    def readable(self):
        return False

    def writable(self):
        return True

    def seekable(self):
        return False

    def writelines(self, lines):
        for line in lines:
            self.write(line)

    def _emit(self, log):
        if MyLogger.need_mix:
            log = MyLogger.mix_args_str(log)[0]
        with self._lock:
            try:
                raw_stdout.write(log)
            except (ValueError, OSError):
                pass
            if self.log_file:
                self.log_file.write(log)

    def _cancel_timer_locked(self, ident):
        timer = self._timers.pop(ident, None)
        if timer is not None:
            timer.cancel()

    def _schedule_timer_locked(self, ident):
        # 静置计时：每次写入都重置，慢滴写入不会被中途切开。
        self._cancel_timer_locked(ident)
        if self._PARTIAL_FLUSH_SEC is None:
            return
        timer = threading.Timer(self._PARTIAL_FLUSH_SEC,
                                self._flush_thread, args=(ident,))
        timer.daemon = True
        self._timers[ident] = timer
        timer.start()

    def _flush_thread(self, ident):
        chunks = []
        with self._buffer_lock:
            self._timers.pop(ident, None)
            rest = self._buffers.get(ident, '')
            if not rest:
                self._buffers.pop(ident, None)
                return
            alive = {t.ident for t in threading.enumerate()}
            if ident not in alive:
                # 死线程残余：强制刷出并补换行，不拼下一行。
                self._buffers.pop(ident, None)
                self._suppressed.discard(ident)
                chunks.append(rest if rest.endswith(('\n', '\r'))
                              else rest + '\n')
            else:
                cut = _safe_cut(rest)
                if cut:
                    chunks.append(rest[:cut])
                held = rest[cut:]
                if held:
                    self._buffers[ident] = held
                    self._schedule_timer_locked(ident)
                else:
                    self._buffers.pop(ident, None)
        for chunk in chunks:
            if chunk:
                self._emit(chunk)

    def write(self, *args, end=''):
        text = str(*args) + end
        original_len = len(text)
        ident = threading.get_ident()
        chunks = []
        with self._buffer_lock:
            if ident in self._suppressed:
                # 上限刷出切在敏感值中间：丢弃值续段到分隔符为止。
                index = next((i for i, c in enumerate(text)
                              if c in ' \t\r\n&\'"<>,;]}'), None)
                if index is None:
                    return original_len
                text = text[index:]
                self._suppressed.discard(ident)
            # 清扫死线程残余：ident 可能已被新线程复用，先刷旧的，
            # 残余后补换行，不与下一行拼成一行。
            alive = {t.ident for t in threading.enumerate()}
            for dead in [i for i in self._buffers
                         if i != ident and i not in alive]:
                self._cancel_timer_locked(dead)
                self._suppressed.discard(dead)
                rest = self._buffers.pop(dead)
                if rest:
                    chunks.append(rest if rest.endswith(('\n', '\r'))
                                  else rest + '\n')
            buffered = self._buffers.get(ident, '') + text
            cut = max(buffered.rfind('\n'), buffered.rfind('\r'))
            if cut != -1:
                chunk, buffered = buffered[:cut + 1], buffered[cut + 1:]
                if chunk.endswith('\n'):
                    pending = _pending_cut(chunk[:-1])
                    if pending < len(chunk) - 1:
                        chunks.append(chunk[:pending])
                        buffered = chunk[pending:] + buffered
                    else:
                        chunks.append(chunk)
                else:  # \r 进度：只刷安全切点之前，尾巴留缓冲
                    body = chunk[:-1]
                    seg_start = body.rfind('\n') + 1
                    safe = seg_start + _safe_cut(body[seg_start:])
                    chunks.append(body[:safe] + '\r')
                    buffered = body[safe:] + buffered
            if len(buffered) >= self._BUFFER_MAX:
                safe = _safe_cut(buffered)
                if safe:
                    chunks.append(buffered[:safe])
                    buffered = buffered[safe:]
                if len(buffered) >= self._BUFFER_MAX:
                    # 尾巴本身超上限（超长敏感值）：强制刷出打码
                    # 后的内容，续段靠 _suppressed 丢弃。
                    chunks.append(buffered)
                    buffered = ''
                    self._suppressed.add(ident)
            if buffered:
                self._buffers[ident] = buffered
                self._schedule_timer_locked(ident)
            else:
                self._buffers.pop(ident, None)
                self._cancel_timer_locked(ident)
        for chunk in chunks:
            if chunk:
                self._emit(chunk)
        return original_len

    def flush(self):
        """刷安全前缀；可能拼成凭据的尾巴留缓冲（见 _safe_cut）。"""
        chunks = []
        with self._buffer_lock:
            for ident, rest in list(self._buffers.items()):
                cut = _safe_cut(rest)
                if cut:
                    chunks.append(rest[:cut])
                held = rest[cut:]
                if held:
                    self._buffers[ident] = held
                    self._schedule_timer_locked(ident)
                else:
                    self._buffers.pop(ident, None)
                    self._cancel_timer_locked(ident)
        for chunk in chunks:
            if chunk:
                self._emit(chunk)
        try:
            raw_stdout.flush()
        except (ValueError, OSError):
            pass
        if self.log_file:
            self.log_file.flush()

    def _flush_forced(self):
        """终点刷出全部残余（close/atexit），打码后落盘。"""
        with self._buffer_lock:
            rests = list(self._buffers.values())
            self._buffers.clear()
            self._suppressed.clear()
            for ident in list(self._timers):
                self._cancel_timer_locked(ident)
        for rest in rests:
            if rest:
                self._emit(rest)
        try:
            raw_stdout.flush()
        except (ValueError, OSError):
            pass
        if self.log_file:
            self.log_file.flush()

    def close(self):
        """刷残余并注销 atexit（测试/替换 stdout 时用）。"""
        atexit.unregister(self._flush_forced)
        self._flush_forced()

    def _reset_after_fork(self):
        # 子进程里锁可能被已消失的线程持有、定时器线程不存在：
        # 全部换新，残余缓冲丢弃（那是父进程的半行），日志文件
        # 按 RotatingLogFile 的 fork 语义重置。atexit 注册随
        # fork 继承，子进程退出时仍会刷自己的残余。
        self._lock = threading.Lock()
        self._buffer_lock = threading.Lock()
        self._buffers = {}
        self._timers = {}
        self._suppressed = set()
        if self.log_file:
            self.log_file._reset_after_fork()


if mini_conf().get('dev', 'log_file', fallback=''):
    sys.stdout = Stdout()
    sys.stderr = sys.stdout

LOG_LEVELS = {
    'ALL': 0,
    'TRACE': 5,
    'DEBUG': 10,
    'INFO': 20,
    'WARNING': 30,
    'ERROR': 40,
    'CRITICAL': 50
}


class MyLogger:
    need_mix = True
    api_key = '_hide_api_key_'
    netloc = '_mix_netloc_'
    netloc_replace = '_mix_netloc_'
    user_name = getpass.getuser()
    _user_names_cache = (None, ())
    _log_queue = queue.SimpleQueue()
    _printer_started = False
    _printer_lock = threading.Lock()
    _owner_pid = os.getpid()

    @property
    def level(self):
        # 动态读 configs：update() 改了 log_level 后已创建的 logger
        # 立即生效，不再固化在实例上。
        return getattr(globals().get('configs'), 'log_level', LOG_LEVELS['INFO'])

    @staticmethod
    def log_printer_thread_start():
        # 加锁防并发调用起双打印线程（两条线程抢同一队列会让
        # 日志顺序/行缓冲全乱）。
        with MyLogger._printer_lock:
            if MyLogger._printer_started:
                return
            MyLogger._printer_started = True

            def printer():
                while True:
                    try:
                        _str, end = MyLogger._log_queue.get()
                        print(_str, end=end)
                    except Exception:
                        pass  # 打印失败丢一条，不能让线程死掉积压队列

            threading.Thread(target=printer, daemon=True).start()

    @staticmethod
    def _restart_after_fork():
        # 只在 fork 子进程里真正重启：父进程误调（或测试直调）
        # 不能多起一个打印线程、换掉正在用的队列。
        if os.getpid() == MyLogger._owner_pid:
            return
        MyLogger._owner_pid = os.getpid()
        # 子进程里打印线程不存在、队列/锁状态未知：换新队列与锁
        # 并重启线程，否则日志无界积压。Stdout 同理重置（含
        # 日志文件对象，见 RotatingLogFile._reset_after_fork）。
        MyLogger._log_queue = queue.SimpleQueue()
        MyLogger._printer_lock = threading.Lock()
        MyLogger._printer_started = False
        MyLogger.log_printer_thread_start()
        stdout = sys.stdout
        if isinstance(stdout, Stdout):
            stdout._reset_after_fork()

    @staticmethod
    def mix_host_gen(netloc):
        host, *port = netloc.split(':')
        port = ':' + port[0] if port else ''
        new = host[:len(host) // 2] + '_mix_host_' + port
        return new

    @classmethod
    def user_names(cls):
        """OS user plus configured Bangumi/Trakt account names to redact."""
        raw = getattr(globals().get('configs'), 'raw', None)
        if raw is cls._user_names_cache[0]:
            return cls._user_names_cache[1]
        names = [cls.user_name] if cls.user_name else []
        for section, option in (('bangumi', 'username'), ('trakt', 'user_name')):
            try:
                value = raw.get(section, option, fallback='').strip() if raw else ''
            except Exception:
                value = ''
            if value and value not in names:
                names.append(value)
        cls._user_names_cache = (raw, tuple(names))
        return cls._user_names_cache[1]

    @classmethod
    def mix_args_str(cls, *args):
        # 空串 replace 会在每个字符间插入占位符，必须跳过。
        # api_key/netloc 是真凭据，再短也要打码：短于 3 时只替换
        # 非字母数字边界包围的完整出现（如 api_key=ab&），避免把
        # about 之类正常词打成占位符汤。用户名过短（如 "an"）子串
        # 替换误伤面太大，仍跳过；用户名与 netloc 大小写不敏感
        # （路径/主机名里大小写不一），api_key 本身大小写敏感，按原样。
        # (secret, replacement, case_insensitive, min_len, boundary_only)
        # 用户名只按非字母数字边界打码：malice/alice2 不是 alice，
        # 子串替换会误伤正常词；api_key/netloc 是真凭据，保持子串。
        secrets = [(cls.api_key, '_hide_api_key_', False, 1, False),
                   (cls.netloc, cls.netloc_replace, True, 1, False)]
        secrets += [(name, '_hide_user_', True, 3, True)
                    for name in cls.user_names()]
        secrets = [(str(s), r, ci, boundary)
                   for s, r, ci, min_len, boundary in secrets
                   if s and len(str(s)) >= min_len]
        masked = []
        for value in args:
            value = str(value)
            # 先按具体名单打码（保留 _hide_api_key_ 等占位符语义），
            # 再遮通用形态（URL userinfo、bot token、token 参数等）；
            # 通用打码不会重复遮已生成的 _hide_ 占位符。
            for secret, replacement, case_insensitive, boundary in secrets:
                if boundary or len(secret) < 3:
                    pattern = r'(?<![A-Za-z0-9])' + re.escape(secret) \
                        + r'(?![A-Za-z0-9])'
                    flags = re.IGNORECASE if case_insensitive else 0
                    value = re.sub(pattern, lambda _: replacement, value, flags=flags)
                elif case_insensitive:
                    if secret.lower() in value.lower():
                        value = re.sub(re.escape(secret), lambda _: replacement, value,
                                       flags=re.IGNORECASE)
                else:
                    value = value.replace(secret, replacement)
            masked.append(mask_sensitive_text(value))
        return masked

    @staticmethod
    def log(*args, end=None, silence=False):
        if silence:
            return
        if MyLogger.need_mix:
            args = MyLogger.mix_args_str(*args)
        t = f"[{datetime.datetime.now().strftime('%m-%d %H:%M:%S.%f')[:16]}] "
        args = ' '.join(str(i) for i in args)
        MyLogger._log_queue.put((t + args, end))

    def _log(self, *args, level=20, end=None, silence=False):
        if level >= self.level:
            self.log(*args, end=end, silence=silence)

    def all(self, *args, end=None, silence=False):
        self._log(*args, level=0, end=end, silence=silence)

    def trace(self, *args, end=None, silence=False):
        self._log(*args, level=5, end=end, silence=silence)

    def debug(self, *args, end=None, silence=False):
        self._log(*args, level=10, end=end, silence=silence)

    def info(self, *args, end=None, silence=False):
        self._log(*args, level=20, end=end, silence=silence)

    def warn(self, *args, end=None, silence=False):
        self._log(*args, level=30, end=end, silence=silence)

    def error(self, *args, end=None, silence=False):
        self._log(*args, level=40, end=end, silence=silence)


MyLogger.log_printer_thread_start()
if hasattr(os, 'register_at_fork'):
    os.register_at_fork(after_in_child=MyLogger._restart_after_fork)


class Configs:

    def __init__(self):
        self.platform = 'Android' if hasattr(sys, 'getandroidapilevel') else platform.system()
        self.cwd = os.path.dirname(os.path.dirname(__file__))
        self.path = [os.path.join(self.cwd, 'embyToLocalPlayer' + ext) for ext in (
            f'-{self.platform}.ini', '.ini', '_config.ini') if ext]
        self.path = [i for i in self.path if os.path.exists(i)][0]
        self.raw: ConfigParser = self.update()
        self.fullscreen = self.raw.getboolean('emby', 'fullscreen', fallback=True)
        self.speed_limit = self.raw.getfloat('gui', 'speed_limit', fallback=0)
        self.log_level = self.raw.get('dev', 'log_level', fallback='INFO')
        self.log_level = LOG_LEVELS.get(self.log_level.upper(), LOG_LEVELS['INFO'])
        self.disable_audio = self.raw.getboolean('dev', 'disable_audio', fallback=False)  # test in vm
        self.gui_is_enable = self.raw.getboolean('gui', 'enable', fallback=False)
        self.cache_path = self.raw.get('gui', 'cache_path', fallback=None)
        self.cache_db = self._get_cache_db()
        self.sys_proxy = self._get_sys_proxy()
        self.dl_proxy = self._get_proxy('download')
        self.script_proxy = self._get_proxy('script')
        self.player_proxy = self._get_proxy('player')
        if self.log_level < 20:
            # dl_proxy 已剥 scheme（user:pass@host 形态），打印前
            # 必须打码，不能依赖 Stdout 的 mix（无 log_file 时没有）。
            print('dl_proxy:', mask_sensitive_text(self.dl_proxy))
            print('cache_db:', MyLogger.mix_args_str(self.cache_db)[0])
        self.listen_port = self.raw.getint('dev', 'listen_port', fallback=58000)
        self.local_uri = f'http://127.0.0.1:{self.listen_port}'

    def print_version(self):
        from utils.tools import show_version_info
        MyLogger.log(MyLogger.mix_args_str(f'Python path: {sys.executable}'))
        MyLogger.log(MyLogger.mix_args_str(f'ini path: {self.path}'))
        MyLogger.log(f'{platform.platform(True)} Python-{platform.python_version()} PyScript-{show_version_info()}')

    def _get_cache_db(self):
        _cache_db = os.path.join(self.cache_path, '.embyToLocalPlayer.json') if self.cache_path else None
        _dev_cache_db = os.path.join(self.cwd, 'z_cache.json')
        return _dev_cache_db if os.path.exists(_dev_cache_db) else _cache_db

    def _get_sys_proxy(self):
        if not self.raw.getboolean('dev', 'use_system_proxy', fallback=True):
            return
        import urllib.request
        proxy = urllib.request.getproxies().get('http')
        if not proxy:
            return
        print(f'system proxy: {mask_sensitive_text(proxy)}')
        proxy = proxy.split('://')
        proxy = proxy[1] if len(proxy) == 2 else proxy[0]
        return proxy

    def _get_proxy(self, for_what):
        if self.sys_proxy:
            return self.sys_proxy
        p_map = dict(download=['gui', 'http_poxy', ''],
                     script=['dev', 'script_proxy', ''],
                     player=['dev', 'player_proxy', ''])
        *args, fallback = p_map[for_what]
        proxy = self.raw.get(*args, fallback=fallback)
        if 'socks' in proxy.lower():
            raise ValueError('only support http proxy')
        proxy = proxy.split('://')
        proxy = proxy[1] if len(proxy) == 2 else proxy[0]
        return proxy

    def update(self):
        config = ConfigParser()
        config.read(self.path, encoding='utf-8-sig')
        self.raw = config
        self.fullscreen = self.raw.getboolean('emby', 'fullscreen', fallback=True)
        self.log_level = LOG_LEVELS.get(
            self.raw.get('dev', 'log_level', fallback='INFO').upper(),
            LOG_LEVELS['INFO'])
        self.debug_mode = self.raw.getboolean('dev', 'debug', fallback=False)
        self.disable_audio = self.raw.getboolean('dev', 'disable_audio', fallback=False)  # test in vm
        self.gui_is_enable = self.raw.getboolean('gui', 'enable', fallback=False)
        self.sys_proxy = self._get_sys_proxy()
        self.dl_proxy = self._get_proxy('download')
        self.script_proxy = self._get_proxy('script')
        self.player_proxy = self._get_proxy('player')
        return config

    def ini_str_split(self, section, option, fallback='', split_by=',', zip_it=False, re_split_by=None):
        ini = self.raw.get(section, option, fallback=fallback).replace('：', ':').replace('，', ',').replace('；', ';')
        ini = [i.strip() for i in ini.split(split_by) if i.strip()]
        if ini and zip_it:
            if re_split_by:
                raise ValueError('re_split_by can not zip')
            return zip(ini[0::2], ini[1::2])
        if ini and re_split_by:
            res = []
            for group in ini:
                res.append([i.strip() for i in group.split(re_split_by) if i.strip()])
            return res
        return ini

    def _pot_version_is_too_high(self, player_path=''):
        player = self.raw['emby']['player']
        exe = self.raw['exe'].get(player, fallback='')
        if player_path:
            exe = player_path
        if 'potplayer' not in exe.lower():
            return

        exe = pathlib.Path(exe)
        pot_history = exe.parent / 'History' / 'English.txt'
        if not pot_history.exists():
            return
        with open(pot_history, 'r', encoding='utf-8') as f:
            for _ in range(50):
                line = f.readline()
                if not line:
                    break
                if line.strip().startswith('[') and line.strip().endswith(']'):
                    version = line.strip()[1:-1]
                    if version.isdigit() and int(version) > 240618:
                        return version

    def media_title_translate(self, media_title=None, get_trans=False, log=True, player_path=''):
        if '--|--' in str(None):
            if get_trans:
                return
            return media_title
        map_pair = self.raw.get('dev', 'media_title_translate', fallback='')
        if not map_pair:
            if pot_ver := self._pot_version_is_too_high(player_path=player_path):
                map_pair = """'，＇，"，＂， ，-"""
                log and MyLogger.log(f'{pot_ver=}, gather than 240618, trans title to fix error')
        if not map_pair:
            if get_trans:
                return
            return media_title
        map_pair = map_pair.strip('，').split('，')
        map_dict = dict(zip(map_pair[0::2], map_pair[1::2]))
        trans = str.maketrans(map_dict)
        if get_trans:
            return trans
        media_title = media_title.translate(trans)
        return media_title

    def get_match_value(self, _str, section, option, split_by=';', map_by=':', get_ini_dict=False):
        ini_list = self.ini_str_split(section, option, split_by=split_by)
        ini_list = [pair.split(map_by) for pair in ini_list]
        ini_dict = {k.strip(): v.strip() for (k, v) in ini_list}
        if get_ini_dict:
            return ini_dict
        if match := re.search('|'.join(ini_dict.keys()), _str):
            return ini_dict[match[0]]

    def check_str_match(self, _str, section, option, return_value=False, log=True,
                        log_by: typing.Literal[True, False] = None, order_only=False, get_next=False, get_pair=False,
                        fallback=None):
        # 注意 order_only 在匹配失败时返回 0
        ini_list = self.ini_str_split(section, option, fallback='')
        match_list = [i for i in ini_list if i in _str]
        match_order = ini_list.index(match_list[0]) + 1 if match_list else 0
        if get_next or get_pair:
            if match_list and match_order:
                if match_order % 2 == 0:
                    return
                if get_next and get_pair:
                    raise ValueError('get_next and get_pair can not enable in same time')
                try:
                    if get_next:
                        return ini_list[match_order]
                    if get_pair:
                        return ini_list[match_order - 1], ini_list[match_order]
                except IndexError:
                    MyLogger.log(f'{section} -> {option} match {match_list[0]} but not next value')
            return
        if ini_list and any(match_list):
            result = match_list[0] if return_value else True
            if order_only:
                result = match_order
        else:
            result = 0 if order_only else False
        if not ini_list and fallback is not None:
            result = fallback
        _log = {True: "match", False: "not match"}[bool(result)]
        if log:
            if log_by is not None and bool(log_by) != bool(result):
                return result
            _log = f'{_str} {_log}: {section}[{option}] {ini_list}'
            if MyLogger.need_mix:
                _log = MyLogger.mix_args_str(_log)
            MyLogger.log(_log)
        return result

    def string_replace_by_ini_pair(self, _str, section, option):
        if replace_pair := self.check_str_match(_str, section=section, option=option, get_pair=True):
            _str = _str.replace(replace_pair[0], replace_pair[1])
        return _str

    def get_server_api_by_ini(self, specify='', use_thin_api=True, get_dict=True, specify_host=''):
        server_list = self.ini_str_split('dev', 'server_data_group', split_by=';', re_split_by=',')
        api_dict = {}
        for server in server_list:
            server_name, host, api_key, user_id = server
            if specify and specify != server_name:
                continue
            if specify_host and specify_host not in host:
                continue
            if use_thin_api:
                from utils.emby_api_thin import EmbyApiThin
                api = EmbyApiThin(data=None, host=host, api_key=api_key, user_id=user_id)
            else:
                from utils.emby_api import EmbyApi
                api = EmbyApi(host=host, api_key=api_key, user_id=user_id,
                              http_proxy=self.script_proxy,
                              cert_verify=(
                                  not self.raw.getboolean('dev', 'skip_certificate_verify', fallback=False)), )
            api_dict[server_name] = api
            if specify or specify_host:
                return api
        if get_dict:
            return api_dict

    def set_player_path_by_mpv_embed_(self):
        ini_mpv = configs.raw.get('exe', 'mpv_embed', fallback='')
        embed_mpv = os.path.join(self.cwd, 'mpv_embed', 'mpv.exe')
        if not os.path.exists(embed_mpv) or ini_mpv == embed_mpv:
            return
        self.overwrite_value_to_ini('exe', 'mpv_embed', embed_mpv)
        self.overwrite_value_to_ini('emby', 'player', 'mpv_embed')
        MyLogger.log(f'use mpv_embed and overwrite ini because mpv_embed folder exists\n{embed_mpv}')

    def overwrite_value_to_ini(self, section, option, value, new_comment='', delete_only=False):
        with open(self.path, encoding='utf-8') as f:
            liens = list(f.readlines())
        str_list = []
        start_section = False
        end_section = False
        sect_str = f'[{section}]'
        option_index = -1
        for line in liens:
            if end_section:
                str_list.append(line)
                continue
            if line.startswith(sect_str):
                start_section = True
                str_list.append(line)
                if not delete_only:
                    if new_comment:
                        str_list.append(f'# {new_comment}\n')
                    str_list.append(f'{option} = {value}\n')
                option_index = len(str_list) - 1
                continue
            if start_section and line.startswith('['):
                end_section = True
                str_list.append(line)
                continue
            if start_section and line.startswith(option) and '=' in line:
                line_op = line.split('=', maxsplit=1)[0].strip()
                if line_op == option:
                    old_comm_list = []
                    while True:
                        old_comment = str_list[-1]
                        if old_comment.startswith(('#', ';')):
                            old_comm_list.append(old_comment)
                            del str_list[-1]
                        else:
                            break
                    if not delete_only and old_comm_list:
                        str_list[option_index:option_index] = old_comm_list
                    end_section = True
                    continue
            str_list.append(line)
        str_res = ''.join(str_list)
        with open(self.path, 'w', encoding='utf-8') as f:
            f.write(str_res)

    def backup_ini_file(self):
        today = datetime.date.today().strftime('%y%m%d')
        new = f'{self.path}-{today}.bak'
        if os.path.exists(new):
            for i in range(99):
                new = f'{self.path}-{today}-{i}.bak'
                if not os.path.exists(new):
                    break
        shutil.copy2(self.path, new)
        MyLogger.log(f'backup ini to {new}')

    def necessary_setting_when_server_start(self):
        self.set_player_path_by_mpv_embed_()
        is_new_subtitle_priority = False
        sub_priority = '中英特效, 双语特效, 简中特效, 简体特效, 特效, 中上, 中英, 双语, 简, simp, 中, chi, ass, srt, sup, und, ('
        sub_p_comment = '''字幕未选中时，尝试按顺序规则加载外挂字幕，规则间逗号隔开。
# 这些字符串是浏览器里选择字幕时，显示的名称小写化后的一部分。'''
        if configs.raw.get('dev', 'sub_lang_check', fallback=''):
            configs.backup_ini_file()
            MyLogger.log('breaking change: [dev] > sub_lang_check was replaced'
                         f' by [dev] > subtitle_priority. overwriting...\n{sub_priority}')
            self.overwrite_value_to_ini('dev', 'sub_lang_check', '', delete_only=True)
            self.overwrite_value_to_ini('dev', 'subtitle_priority', sub_priority, new_comment=sub_p_comment)
            is_new_subtitle_priority = True
        if configs.raw.get('playlist', 'subtitle_priority', fallback=''):
            configs.backup_ini_file()
            MyLogger.log('breaking change: [playlist] > subtitle_priority was replaced'
                         f' by [dev] > subtitle_priority. overwriting...\n{sub_priority}')
            self.overwrite_value_to_ini('playlist', 'subtitle_priority', '', delete_only=True)
            if not is_new_subtitle_priority:
                self.overwrite_value_to_ini('dev', 'subtitle_priority', sub_priority, new_comment=sub_p_comment)
        if strm_direct := configs.raw.get('dev', 'strm_direct', fallback='').strip():
            configs.backup_ini_file()
            MyLogger.log('breaking change: [dev] > strm_direct was replaced'
                         f' by [dev] > strm_direct_host. overwriting...')
            self.overwrite_value_to_ini('dev', 'strm_direct', '', delete_only=True)
            if strm_direct == 'yes':
                strm_direct_host = 'local, .\n'
            else:
                strm_direct_host = '\n'
            strm_host_comment = '启用直接播放 strm 内的文件链接，避免 Emby 中转，的服务器域名的关键词，逗号隔开。'
            self.overwrite_value_to_ini('dev', 'strm_direct_host', strm_direct_host, new_comment=strm_host_comment)


configs = Configs()
