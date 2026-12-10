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
        # max_bytes<=0 是误配置（ini 写 0 想关轮转）：按不轮转处理，
        # 不能每写一条就轮转一次把历史刷光。
        self.max_bytes = max_bytes if max_bytes and max_bytes > 0 \
            else float('inf')
        self.max_files = max(1, max_files or 1)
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
        # 两阶段轮转：先把现有文件全部挪到暂存名，再挪到目标名。
        # 直接降序 replace 时中途失败（如 .1->.2 成功、path->.1
        # 失败）会把最旧历史覆盖掉；暂存阶段失败可完整回滚，
        # 提交阶段目标名都已腾空、不会覆盖任何历史。
        staged = []  # (暂存名, 原名, 目标名或 None=丢弃最旧)
        try:
            if self.max_files <= 1:
                moves = []
            else:
                moves = [(self.path, f'{self.path}.1')]
                moves += [(f'{self.path}.{i}', f'{self.path}.{i + 1}')
                          for i in range(1, self.max_files - 1)]
                moves.append((f'{self.path}.{self.max_files - 1}', None))
            for src, dst in moves:
                if os.path.exists(src):
                    tmp = f'{src}.rot{os.getpid()}'
                    os.replace(src, tmp)
                    staged.append((tmp, src, dst))
            for tmp, _src, dst in staged:
                if dst is None:
                    os.remove(tmp)
                else:
                    os.replace(tmp, dst)
        except OSError:
            # 回滚尚未提交的暂存文件（已提交的不动，它们已在
            # 正确位置）；回滚失败也只能放弃那一份，不能抛。
            for tmp, src, _dst in staged:
                if os.path.exists(tmp) and not os.path.exists(src):
                    try:
                        os.replace(tmp, src)
                    except OSError:
                        pass
            self._open('a')
            self.written = 0
            return
        if not self._open('w'):
            self._open('a')
        self.written = 0

    def _reopen_if_replaced(self):
        """外部 logrotate 把文件挪走/删掉后，写不能进旧 inode。

        每写前 stat 路径与当前 fd 比对 (dev, ino)：不一致或路径
        不存在就重开 append（logrotate 的 create 语义），written
        按新文件实际大小重算。stat 失败按需要重开处理。
        """
        if self.file is None or getattr(self.file, 'closed', False):
            return True
        try:
            path_stat = os.stat(self.path)
        except (OSError, ValueError):
            return True
        try:
            file_stat = os.fstat(self.file.fileno())
        except (OSError, ValueError, AttributeError, TypeError):
            return False  # 拿不到 fd 信息就不打扰现有句柄
        if (path_stat.st_dev, path_stat.st_ino) != \
                (file_stat.st_dev, file_stat.st_ino):
            return True
        return False

    def write(self, text):
        # 永不抛异常：bytes 按 utf-8 解码，其余类型转 str。
        if isinstance(text, (bytes, bytearray, memoryview)):
            text = bytes(text).decode('utf-8', errors='replace')
        elif not isinstance(text, str):
            text = str(text)
        with self.lock:
            if self.closed:
                return  # close() 后不再复活重开
            try:
                if self.written >= self.max_bytes:
                    self._rotate()
            except (OSError, ValueError):
                self._close_file()
            # 文件被外部关闭/logrotate 挪走时在写之前就重开；
            # write 本身一旦抛错，可能已经部分落盘，整条重写会
            # 造成重复——宁可丢这一条（或只剩已落盘的部分），
            # 关掉文件让下一条重新 append。
            if self._reopen_if_replaced():
                self._close_file()
                if not self._open('a'):
                    return
                try:
                    self.written = os.path.getsize(self.path)
                except (OSError, ValueError):
                    self.written = 0
            try:
                self.file.write(text)
            except (OSError, ValueError, TypeError):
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
    'dpop', 'sessid', 'authenticator')
_SENSITIVE_SEGMENTS = frozenset((
    'auth', 'authorization', 'authorisation', 'authentication', 'key',
    'sign', 'sig', 'pass', 'pwd', 'pin', 'dpop', 'private', 'session',
    'credential', 'credentials', 'sid', 'sess', 'sessid', 'otp',
    'mfa', 'seed', 'mnemonic'))
_WEAK_STEMS = ('pass', 'pwd', 'pin', 'sig', 'sign', 'key', 'private',
               'sid', 'sessid', 'sess', 'otp', 'auth')
# 弱词干拼在词段头部时，后跟这些后缀才算凭据名（pwdhash、authid）；
# signal/passage/keyboard 的后缀不在表里，不误伤。
_VALUE_SUFFIXES = frozenset((
    'hash', 'value', 'val', 'data', 'code', 'text', 'string', 'field',
    'header', 'cred', 'creds', 'info', 'detail', 'details', 'content',
    'payload', 'body', 'key', 'file', 'store', 'pair', 'ring',
    'material', 'id', 'token', 'secret', 'pass', 'pwd', 'sign', 'sig',
    'session', 'cookie', 'str', 'chain', 'port'))
_SAFE_LEXEMES = (
    'secretaries', 'secretary', 'tokenization', 'tokenisation',
    'tokenizer', 'monkey', 'donkey', 'turkey', 'hockey', 'keyboard',
    'keynote', 'authority', 'authenticate', 'author', 'compass',
    'bypass', 'design', 'assign', 'resign', 'publickey', 'hairpin',
    'spin', 'obsess', 'possess', 'assess', 'process')
_METADATA_SEGMENTS = frozenset((
    'count', 'algorithm', 'alg', 'type', 'length', 'size', 'format',
    'version', 'expiry', 'expires', 'ttl'))
_CAMEL_BOUNDARY_RE = re.compile(r'(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])')
_PERCENT_RE = re.compile(r'%([0-9A-Fa-f]{2})')
_DELETE_NON_ALNUM = {i: None for i in range(128)
                     if not chr(i).isalnum()}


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
    # 手动 rstrip：正则 \d+$ / (?:\d|s)+$ 在长 s/数字串后跟字母时
    # 二次方回溯（'s'*50k+'a' 曾 18.5s），rstrip 是线性的。
    return segment.rstrip('0123456789')


_UNICODE_ESCAPE_RE = re.compile(r'\\u([0-9A-Fa-f]{4})')
# 值不是凭据的 key 类头（缓存键/幂等键/WS 握手键/公钥标识）：
# 弱词干 key 会误伤，强词干仍优先（secret-cache-key 仍敏感）。
_SAFE_KEY_SUFFIXES = ('cachekey', 'idempotencykey', 'websocketkey',
                      'publickeyid', 'publickey')
# 裸名即凭据、但作词段出现时是正常词（access-control 等）。
_BARE_SENSITIVE_NAMES = frozenset(('refresh', 'access', 'code'))
_CODE_PREFIX_SEGMENTS = frozenset((
    'access', 'verification', 'recovery', 'mfa', 'otp', 'auth',
    'login', 'security', 'reset', 'confirm', 'confirmation', 'sms',
    'email', 'one', 'two', 'factor', 'backup', 'invite'))


def _decode_name_escapes(name):
    """名字里的百分号/\\uXXXX 编码与原名是同一个名。"""
    if '%' in name:  # api%5Fkey 与 api_key 是同一个名
        name = _PERCENT_RE.sub(
            lambda m: chr(int(m.group(1), 16)), name)
    if '\\u' in name:  # JSON 转义键 tok\u0065n
        name = _UNICODE_ESCAPE_RE.sub(
            lambda m: chr(int(m.group(1), 16)), name)
    return name


def is_sensitive_header_name(name):
    """头/参数名是否携带凭据（归一化判断，见上方注释）。"""
    name = str(name)
    if name.isascii() and '%' not in name and '\\' not in name:
        normalized = name.lower().translate(_DELETE_NON_ALNUM)
    else:
        name = _decode_name_escapes(
            _unicodedata.normalize('NFKC', name))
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
    if normalized.endswith(_SAFE_KEY_SUFFIXES):
        return False
    if len(cores) == 1 and cores[0] in _BARE_SENSITIVE_NAMES:
        return True
    # access_code / verification_code / mfa_code / client_id：
    # 单独 code/id 不是凭据，与这些前缀段组合才是。
    if len(cores) >= 2 and cores[-1] == 'code' \
            and any(c in _CODE_PREFIX_SEGMENTS for c in cores[:-1]):
        return True
    if normalized.endswith('clientid'):
        return True
    for core in cores:
        if not core:
            continue
        core = _strip_safe_lexemes(core)
        if not core:
            continue
        if core in _SENSITIVE_SEGMENTS or core.rstrip('s') in (
                'key', 'pwd', 'pin', 'sig', 'sign', 'pass', 'sid',
                'sess'):
            return True
        if core.endswith(_WEAK_STEMS):
            return True
        for stem in _WEAK_STEMS:
            if core.startswith(stem) and (
                    core[len(stem):] in _VALUE_SUFFIXES
                    or core[len(stem):] in ('x', 'z')):
                return True
    # 拼接名整体以弱词干结尾（userpwd、connectsid、xauth），
    # 词段拆不开时靠归一化名兜底（安全词素已剔除）。
    trimmed = reduced.rstrip('0123456789s') or reduced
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
    # .example.com / host-/x：首尾点/连字符是文本粘连，不是
    # host 本体，剥掉后校验（end 仍指扫描末尾，终止符照常查）。
    trimmed = host.strip('.-')
    if not trimmed:
        return None
    host = trimmed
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
    ' \t\r\n/?#\'"<>() ,;}]\\|&!~`:，。；：、*+=$^')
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


def _is_credential_label(user):
    lowered = user.lower()
    if lowered in _CREDENTIAL_LABELS or is_sensitive_header_name(user):
        return True
    # user_name / proxy_user / login-id 等组合标签。
    segments = [seg for seg in re.split(r'[^a-z0-9]+', lowered) if seg]
    return any(seg in ('user', 'username', 'login', 'account', 'proxy',
                       'admin', 'root') for seg in segments)


def _bare_userinfo_span(value, floor, at, strength):
    """在 value[floor:at] 里找 user:pass 的 (user_start, at)。

    线性：区间内冒号逐个试，但密码校验用预计算的位置表二分
    （旧实现每个冒号都扫到 @，多冒号+一个 @ 是二次方）。
    """
    import bisect
    spaces, puncts, slashes = [], [], []
    for i in range(floor, at):
        char = value[i]
        if char in ' \t':
            spaces.append(i)
        elif char in ':&?#<>()[]{}\'"':
            puncts.append(i)
        elif char in '/\n':
            slashes.append(i)
    host_len = 0
    i = at + 1
    while i < len(value) and (value[i].isalnum()
                              or value[i] in '._-%'):
        host_len += 1
        i += 1
    colon = value.find(':', floor, at)
    while colon != -1:
        # user 与冒号间可有空格（user : pass@host）。
        user_end = colon
        while user_end > floor and value[user_end - 1] in ' \t':
            user_end -= 1
        user_start = user_end
        while user_start > floor and (
                value[user_start - 1].isalnum()
                or value[user_start - 1] in _USER_CHARS):
            user_start -= 1
        user = value[user_start:user_end]
        boundary = value[user_start - 1] if user_start > floor else ''
        if 1 <= len(user) <= 1024 and boundary != '@' and _password_ok(
                value, colon, at, user, strength, host_len,
                (bisect, spaces, puncts, slashes)):
            return user_start, at
        colon = value.find(':', colon + 1, at)
    return None


def _password_ok(value, colon, at, user, strength, host_len=99,
                 tables=None):
    """value[colon+1:at] 是否像密码（而非普通文本的冒号后半段）。"""
    start = colon + 1
    if start >= at:
        return strength == 2  # user:@host 空密码也遮用户名
    if tables is None:
        import bisect
        spaces = [i for i in range(start, at) if value[i] in ' \t']
        puncts = [i for i in range(start, at)
                  if value[i] in ':&?#<>()[]{}\'"']
        slashes = [i for i in range(start, at) if value[i] in '/\n']
        tables = (bisect, spaces, puncts, slashes)
    bisect, spaces, puncts, slashes = tables

    def _any_in(positions, lo, hi):
        idx = bisect.bisect_left(positions, lo)
        return idx < len(positions) and positions[idx] < hi

    if value[start] in ' \t':
        # user: SECRET@host 是凭据形态，但 note: alice@example.com
        # 是普通文本——冒号后空格要求凭据类标签，或值本身像凭据
        # （带数字/大写混合的单 token），单 token 值。
        rest = value[start:at].strip()
        if not rest or any(c in rest for c in ' \t:@/'):
            return False
        if _is_credential_label(user):
            return True
        return strength == 2 and len(rest) >= 6 and (
            any(c.isdigit() for c in rest)
            or (any(c.isupper() for c in rest)
                and any(c.islower() for c in rest))
            or rest.isupper())
    # 密码段：含空白时不许再含冒号/结构分隔符（短语密码可以，
    # 含 ; , 也可以；"error: something user:pass@host" 的第一
    # 个冒号后有空格+冒号，不行）。斜杠只在强 host 且无空格时
    # 允许（密码可含 /，路径形态 a/b:c@host 仍靠 user 校验挡）。
    if _any_in(slashes, start, at):
        password = value[start:at]
        if strength != 2 or ' ' in password or '\t' in password \
                or '\n' in password or len(user) < 2 \
                or user.isdigit():
            return False
    first_space = bisect.bisect_left(spaces, start)
    if first_space < len(spaces) and spaces[first_space] < at \
            and _any_in(puncts, spaces[first_space] + 1, at):
        return False
    password = value[start:at].strip()
    if strength == 1:
        # 裸 host 无点无端口：a:b@c、12:30@cafe 这类正常文本
        # 不误遮，要求 user/pass/host 都有最小长度且非时间形态。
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
    r'(?i)(/bot)(?:\d{4,}(?:(?::|%3a|\uff1a)[A-Za-z0-9_.-]+)?'
    r'|[A-Za-z0-9_-]{16,})(?=[/\s\'"<>?#&]|$)')
# 裸 bot token：id 可 4 位、冒号可全角、hash 可全小写（足够长时）
# 或含点。短全小写 hash 与普通比例文本太像，要求 >=16。
_BOT_VALUE_RE = re.compile(
    r'\b\d{4,}(?::|%3[aA]|\uff1a)(?:'
    r'(?=[A-Za-z0-9_.-]{0,128}[A-Z0-9_-])[A-Za-z0-9_.-]{10,256}'
    r'|[a-z0-9_.-]{16,256})\b')
# 无分隔符的 Bearer/Basic 裸值，含折行；短 token 要求带数字/
# 混合形态，避免把普通词当凭据。token 字符集含 $ 等。
_BEARER_VALUE_RE = re.compile(
    r'(?i)\b(Bearer|Basic)([ \t]+|[ \t]*\r?\n[ \t]*)'
    r'([A-Za-z0-9._~+/=$%:-]{3,})')
# JWT：header 段 ey 开头（JSON 带空格时 eyA 而非 eyJ）；通用三段
# base64url（每段够长且整体含数字/大写/符号，文件名不误遮）。
_JWT_RE = re.compile(
    r'\bey[A-Za-z0-9_-]{8,512}\.[A-Za-z0-9_-]{8,512}'
    r'\.[A-Za-z0-9_-]{8,512}\b'
    r'|\b[A-Za-z0-9_-]{12,512}\.[A-Za-z0-9_-]{12,512}'
    r'\.[A-Za-z0-9_-]{12,512}\b')
_PATH_TOKEN_NAMES = (
    r'access[-_]?tokens?|api[-_]?keys?|private[-_]?keys?|tokens?|'
    r'secret[-_]?keys?|secrets?|passwords?|passwd|pwd|sessions?|'
    r'auth|sid|private|credentials?|cookies?|jwt|bearer|'
    r'signatures?|csrf|xsrf|otp|hmac')
_PATH_TOKEN_RE = re.compile(
    r'(?i)(/(?:' + _PATH_TOKEN_NAMES + r')/)'
    r'(?!(?:login|logout|callback|refresh|revoke|info|status|check|'
    r'list|index|new|edit|verify|reset)(?:/|\s|\?|#|$))'
    r'[A-Za-z0-9._~+/=%:-]{8,1024}')
# 无前导斜杠的 token/<value>（日志里剥掉 scheme/host 后的形态）：
# 值须够长且像凭据，避免普通路径词误遮。
_PATH_TOKEN_BARE_RE = re.compile(
    r'(?i)(?<![\w/])((?:' + _PATH_TOKEN_NAMES + r')/)'
    r'(?=[A-Za-z0-9._~+/=%:-]{0,128}[0-9A-Z_-])'
    r'[A-Za-z0-9._~+/=%:-]{12,1024}')


def _mask_bearer(match):
    token = match.group(3)
    if token.lower().rstrip('=') in ('realm', 'charset', 'error',
                                     'error_description', 'scope'):
        return match.group(0)  # WWW-Authenticate 挑战参数，不是凭据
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
        (?P<q1>['"`\[(]?)
        (?P<name>[A-Za-z0-9\uff21-\uff3a\uff41-\uff5a\uff10-\uff19]
            (?:[\w.\-\uff3f\uff0d\uff0e]
               |%(?!(?:20|3[dDaA]))[0-9A-Fa-f]{2}
               |\\u(?!(?:0020|003[dDaA]))[0-9A-Fa-f]{4}){0,95})
        ['"`\])}]?
        (?P<brackets>(?:[ \t]{0,8}\[[^\]\n]{0,64}\]){0,4})
        (?:[ \t]{0,128}(?P<sep>=>[ \t]*|->[ \t]*|>[ \t]*=|-[ \t]*>|[ \t]*>[ \t]*=|[:=\uff1a\uff1d]|%3[dDaA]|\()
           [ \t]{0,128}(?:\r?\n[ \t]{0,128})?
         |(?P<weak_sep>[ \t]*[;|,~#][ \t]*)
         |(?P<space_sep>[ \t]*\r?\n[ \t]*|[ \t]+|%20|\u00a0+|\u3000+))""", re.X)
_SENSITIVE_HINT_RE = re.compile(
    r'(?i)token|secret|pass|pwd|pin|sig|sign|key|auth|cookie|session|'
    r'private|credential|bearer|basic|jwt|hmac|otp|sid|sess|csrf|xsrf|'
    r'dpop|refresh|access|code|client|mfa|seed|mnemonic')
# 等号形态遮到 & / 行尾的名字类：值可含空格与多段（密码短语、
# Cookie 多键、authorization=Bearer v、auth=Digest response=v）。
# 代价：同行后续空格分隔的正常参数一并被遮（query 的 & 分隔
# 不受影响）——安全优先。判断在归一化名上做（pass%77ord 同样）。
_EOL_VALUE_STEMS = (
    'authorization', 'authorisation', 'authentication', 'cookie',
    'bearer', 'basic', 'password', 'passwd', 'passphrase', 'passcode',
    'pwd', 'pass', 'secret', 'private', 'apikey', 'session',
    'signature', 'jwt', 'auth', 'credential')
_PLACEHOLDER_RE = re.compile(r'^_(?:hide|mix)(?:_[a-z]+)*_$')
_COMMON_VALUE_WORDS = frozenset((
    'required', 'missing', 'expired', 'invalid', 'failed', 'error',
    'empty', 'none', 'null', 'true', 'false', 'please', 'check',
    'update', 'change', 'reset', 'success', 'ok', 'yes', 'no'))
_NULL_VALUES = frozenset(('null', 'none', 'nil', 'undefined', 'true',
                          'false'))
# 无分隔符形态（X-Api-Key value / --pwd value / otp 123456）允许的
# 裸名字（归一化后）；带 -/_ 的敏感名也允许。
_SPACE_SEP_NAMES = frozenset((
    'token', 'password', 'passwd', 'pwd', 'pass', 'secret', 'cookie',
    'authorization', 'authorisation', 'authentication', 'bearer',
    'basic', 'apikey', 'session', 'auth', 'credential', 'credentials',
    'private', 'jwt', 'otp', 'sig', 'sign', 'sid', 'sessid', 'csrf',
    'xsrf', 'hmac', 'pin'))


def _hint_probe(text):
    """提示词探针：NFKC + 解码 + 去分隔符。

    全角/点分/百分号/\\u 转义名字（ａｐｉ＿ｋｅｙ、t.o.k.e.n、
    t%6Fken、tok\\u0065n）归一后与原名同形，预检不能把它们
    挡在敏感判断之前（旧预检只查原始 ASCII，是整族漏口）。
    ASCII 快速路径走 translate，不付 NFKC/正则成本。
    """
    if text.isascii() and '%' not in text and '\\' not in text:
        return text.lower().translate(_DELETE_NON_ALNUM)
    text = _decode_name_escapes(_unicodedata.normalize('NFKC', text))
    return re.sub(r'[^a-z0-9]', '', text.lower())


def _has_sensitive_hint(text):
    return bool(_SENSITIVE_HINT_RE.search(_hint_probe(text)))


def _is_eol_class(candidates):
    probe = _hint_probe(''.join(candidates))
    return any(stem in probe for stem in _EOL_VALUE_STEMS)


def _quote_prefix_len(value, start):
    """b'..' / rb".." / f'..' 等 repr 前缀长度（无前缀为 0）。"""
    if start < len(value) and value[start] in 'bBrRfFuU':
        if start + 1 < len(value) and value[start + 1] in '\'"`':
            return 1
        if start + 2 < len(value) and value[start + 1] in 'bBrRfFuU' \
                and value[start + 2] in '\'"`':
            return 2
    return 0


def _scan_to(value, start, sep, eol_class):
    """无引号值的结束位置（见 _EOL_VALUE_STEMS 的取舍）。"""
    if sep in (':', '\uff1a'):
        end = value.find('\n', start)
        return len(value) if end == -1 else end
    if sep == ' ':  # 无分隔符头：只遮一个 token
        end = start
        while end < len(value) and value[end] not in ' \t\r\n&\'"<>,;]}':
            end += 1
        return end
    stops = '&\n\'"`' if eol_class else ' \t\r\n&\'"<>`'
    end = start
    while end < len(value) and value[end] not in stops:
        end += 1
    return end


def _continuation_end(value, end, sep, eol_class):
    """值后紧贴/空格后续段的结束位置（token="abc"SECRET 等）。

    结构化分隔符（, } ] & ;）之后才是真结束；紧贴续段整段遮，
    空格后续段只在 EOL 类/冒号形态或续段像凭据时遮，避免把
    token="abc" status 的正常词吞掉。手动扫描，不复制尾巴
    （旧 lstrip 复制让重复形态二次方）。
    """
    if end >= len(value):
        return end
    rest = value[end]
    if rest in ',}])&;\n':
        return end
    if rest in ' \t':
        j = end
        while j < len(value) and value[j] in ' \t':
            j += 1
        if j >= len(value) or value[j] in ',}])&;\n':
            return end
        if eol_class or sep in (':', '\uff1a'):
            while j < len(value) and value[j] not in '&\n':
                j += 1
            return j
        token_end = _scan_to(value, j, ' ', False)
        if _credential_like(value[j:token_end], False):
            return token_end
        return end
    if eol_class or sep in (':', '\uff1a'):
        j = end
        while j < len(value) and value[j] not in '&\n':
            j += 1
        return j
    j = end
    while j < len(value) and value[j] not in ' \t\r\n&,;]}':
        j += 1
    return j


def _credential_like(token, strong_name):
    """无分隔符/弱分隔符形态的值是否像凭据而非普通词。"""
    if len(token) < 6 or token.lower() in _COMMON_VALUE_WORDS \
            or token.lower().rstrip(':') in _METADATA_SEGMENTS \
            or token.endswith(':'):
        return False
    return bool(
        any(c.isdigit() for c in token)
        or any(c in token for c in '-_./+=')
        or token.isupper() or len(token) >= 16
        or (token.isalpha() and token.islower() and len(token) >= 12)
        # 带 -/_ 的头名是强信号：X-Api-Key abcdefghij（10 位
        # 小写）也是凭据形态，普通词靠上面的常见词表挡。
        or (strong_name and token.isalpha() and len(token) >= 8))


def _value_end(value, start, sep, eol_class):
    """手动定界敏感值，返回 (end, replacement, inner)。"""
    if start >= len(value):
        return start, '_hide_', ''
    prefix_len = _quote_prefix_len(value, start)
    prefix_end = start + prefix_len
    if prefix_len or value[start] in '\'"`':
        quote = value[prefix_end]
        end = prefix_end + 1
        limit = min(len(value), end + 8192)
        while end < limit and value[end] != quote:
            end += 2 if value[end] == '\\' else 1
        inner = value[prefix_end + 1:end]
        if end < len(value) and value[end] == quote:
            end += 1
            replacement = f'{value[start:prefix_end]}{quote}_hide_{quote}'
            continued = _continuation_end(value, end, sep, eol_class)
            if continued > end:
                return continued, '_hide_', inner
            return end, replacement, inner
        # 未闭合引号：值可能在下一行，遮到下一行行尾为止。
        line_end = value.find('\n', prefix_end)
        if line_end != -1:
            next_end = value.find('\n', line_end + 1)
            end = len(value) if next_end == -1 else next_end
            inner = value[prefix_end + 1:end]
        return end, f'{value[start:prefix_end]}{quote}_hide_', inner
    if value[start] in '<[({':
        close = {'<': '>', '[': ']', '(': ')', '{': '}'}[value[start]]
        # 有界手动扫描找闭合：无界 find 在重复 token=<x 形态下
        # 每处都扫到文末（二次方）。空格后 64 字符内无闭合就
        # 不是括号值；嵌套同开符也放弃。扫描量与输入成正比。
        end = -1
        first_space = -1
        i = start + 1
        limit = min(len(value), start + 8192)
        while i < limit:
            char = value[i]
            if char == close:
                end = i
                break
            if char == '\n' or char == value[start]:
                break
            if char in ' \t' and first_space == -1:
                first_space = i
            elif first_space != -1 and i - first_space > 64:
                break
            i += 1
        if end != -1:
            inner = value[start + 1:end]
            continued = _continuation_end(value, end + 1, sep, eol_class)
            if continued > end + 1:
                return continued, '_hide_', inner
            return end + 1, f'{value[start]}_hide_{close}', inner
        end = _scan_to(value, start, sep, eol_class)
        return end, '_hide_', value[start:end]
    end = _scan_to(value, start, sep, eol_class)
    if end < len(value) and value[end] in '\'"`<[({':
        # token=abc"SECRET" / abc<SECRET>：紧贴续段一并遮。
        continued = _continuation_end(value, end, sep, eol_class)
        if continued > end:
            return continued, '_hide_', value[start:end]
    return end, '_hide_', value[start:end]



def _name_sep_matches(value):
    """name+分隔符匹配流。

    普通 ASCII 文本走候选驱动：敏感名必含提示词，只在提示词
    附近尝试锚定匹配，不逐词扫描整行（正常日志每行省一个
    数量级）。全角/百分号/转义/点分词干形态提示词在原文里
    不可见，退回全扫描。
    """
    if not value.isascii() or '%' in value or '\\' in value \
            or re.search(r'[A-Za-z][._-][A-Za-z][._-]', value):
        yield from _NAME_SEP_MASK_RE.finditer(value)
        return
    pos = 0
    run_end_cache = -1
    for hint in _SENSITIVE_HINT_RE.finditer(value):
        if hint.start() < pos:
            continue
        # 提示词在超长名字字符run里且分隔符在名字上限之外：
        # 不可能形成匹配，整run只算一次（x-token-x-token-...）。
        if hint.start() >= run_end_cache:
            run = re.match(r'[\w.\-]*', value[hint.start():])
            run_end_cache = hint.start() + run.end()
        if run_end_cache - hint.start() > 120:
            continue
        # 名字起点在提示词之前至多 96 字符内（名字长度上限）。
        floor = max(pos, hint.start() - 96)
        start = hint.start()
        while start > floor and (value[start - 1].isalnum()
                                 or value[start - 1] in '._-\'"`[]{}'):
            start -= 1
        match = None
        for candidate in range(start, hint.start() + 1):
            if candidate > 0 and value[candidate - 1].isalnum() \
                    and value[candidate] not in '\'"`[({':
                continue
            found = _NAME_SEP_MASK_RE.match(value, candidate)
            if found and found.end() > hint.start():
                match = found
                break
        if match is None:
            continue
        pos = match.end()
        yield match


def _mask_name_values(value):
    parts = []
    cursor = 0  # value[:cursor] 已处理并写入 parts
    pos = 0     # 扫描位置
    for match in _name_sep_matches(value):
        if match.start() < pos:
            continue
        pos = match.end()
        name = match.group('name')
        brackets = match.group('brackets') or ''
        bracket_names = re.findall(r'\[([^\]]*)\]', brackets) \
            if brackets else []
        candidates = [name] + bracket_names
        if not any(_has_sensitive_hint(c) for c in candidates):
            continue
        if not any(is_sensitive_header_name(c) for c in candidates):
            continue
        normalized = _hint_probe(name)
        if normalized == 'host' and not bracket_names:
            continue  # host 在剥离名单里，但不是凭据，不打码
        if normalized in ('wwwauthenticate', 'proxyauthenticate'):
            continue  # 挑战头：realm 等参数不是凭据（Bearer 值另遮）
        sep = match.group('sep') or (
            ' ' if match.group('space_sep') else ';')
        start = match.end()
        if sep == '(':
            # Token(value='...') / ApiKey('...') 构造形态。
            close = value.find(')', start)
            line_end = value.find('\n', start)
            if close == -1 or (line_end != -1 and line_end < close) \
                    or close - start > 512:
                continue
            inner = value[start:close]
            key = inner.split('=', 1)[0].strip().lower() \
                if '=' in inner else ''
            if key in _METADATA_SEGMENTS or len(inner.strip()) < 6 \
                    or not any(c in inner for c in '\'"0123456789'):
                continue
            parts.append(value[cursor:start])
            parts.append('_hide_')
            cursor = pos = close
            continue
        if sep in ('=', ':', '\uff1a', '\uff1d') \
                and start < len(value) and value[start] in ':=':
            # token =: SECRET / token:=SECRET 的粘连分隔符。
            while start < len(value) and value[start] in ':= \t':
                start += 1
        if sep == ' ' or sep in (';', '|', ','):
            # 无/弱分隔符头（X-Api-Key value、--pwd value、
            # token;value）：名字须像头/参数名，值须像凭据而非
            # 普通词，否则 "password required" 会被误遮。
            if not any(c in name for c in '-_') \
                    and normalized not in _SPACE_SEP_NAMES \
                    and not bracket_names:
                continue
            strong_name = any(c in name for c in '-_')
            if start < len(value) and (
                    value[start] in '\'"`<[({'
                    or _quote_prefix_len(value, start)):
                _end, _repl, inner = _value_end(value, start, sep, False)
                if len(inner.strip()) < 4 \
                        or inner.strip().lower() in _COMMON_VALUE_WORDS:
                    continue
            else:
                token_end = _scan_to(value, start, ' ', False)
                token = value[start:token_end]
                if token.lower().rstrip('=') in (
                        'realm', 'charset', 'error', 'scope'):
                    continue  # Bearer realm="..." 挑战参数
                if not _credential_like(token, strong_name):
                    continue
        eol_class = _is_eol_class(candidates)
        end, replacement, inner = _value_end(value, start, sep, eol_class)
        if not inner or _PLACEHOLDER_RE.match(inner.strip()) \
                or inner.strip().lower() in _NULL_VALUES:
            continue  # 空值/占位符/null，不重复遮
        parts.append(value[cursor:start])
        parts.append(replacement)
        cursor = pos = end
    parts.append(value[cursor:])
    return ''.join(parts)


_XML_ATTR_RE = re.compile(
    r'([A-Za-z_][\w:.-]*)\s*=\s*("[^"]*"|\'[^\']*\'|[^\s>]+)')


def _mask_xml_tag_attrs(tag, tag_sensitive):
    """遮开标签内的凭据属性：<token value="v"/>、
    <input name="token" value="v">、<x token="v">。"""
    attrs = list(_XML_ATTR_RE.finditer(tag))
    if not attrs:
        return tag
    name_attr = ''
    for attr in attrs:
        if attr.group(1).lower() == 'name':
            name_attr = attr.group(2).strip('\'"')
    input_sensitive = bool(name_attr) and _has_sensitive_hint(name_attr) \
        and is_sensitive_header_name(name_attr)
    if not tag_sensitive and not input_sensitive \
            and not any(_has_sensitive_hint(a.group(1))
                        and is_sensitive_header_name(a.group(1))
                        for a in attrs):
        return tag
    parts, cursor = [], 0
    for attr in attrs:
        attr_name = attr.group(1).lower()
        raw = attr.group(2)
        quoted = len(raw) >= 2 and raw[0] in '\'"' and raw[-1] == raw[0]
        inner = raw[1:-1] if quoted else raw
        if not inner or _PLACEHOLDER_RE.match(inner.strip()):
            continue
        if (attr_name in ('value', 'content')
                and (tag_sensitive or input_sensitive)) \
                or (_has_sensitive_hint(attr_name)
                    and is_sensitive_header_name(attr_name)):
            parts.append(tag[cursor:attr.start(2)])
            parts.append(f'{raw[0]}_hide_{raw[0]}' if quoted else '_hide_')
            cursor = attr.end(2)
    parts.append(tag[cursor:])
    return ''.join(parts)


def _mask_xml_values(value):
    """<api_key>value</api_key> 元素形态（手动线性扫描）。

    命名空间 <ns:token>、属性形态、长属性标签都覆盖；未闭合
    元素靠 close/newline 位置缓存保持线性（旧实现每处无界
    find close，未闭合重复形态二次方）。
    """
    if '<' not in value:
        return value
    parts, cursor, pos = [], 0, 0
    close_cache = {}   # name -> (searched_from, close_pos or -1)
    newline_cache = [-2, -1]  # (searched_from, newline_pos or -1)

    def next_newline(from_pos):
        searched, found = newline_cache
        if found >= from_pos:
            return found
        if found == -1 and searched <= from_pos:
            return -1
        found = value.find('\n', from_pos)
        newline_cache[0], newline_cache[1] = from_pos, found
        return found

    while True:
        lt = value.find('<', pos)
        if lt == -1:
            break
        name_match = re.match(r'<([A-Za-z][\w:.-]{0,63})',
                              value[lt:lt + 80])
        if name_match is None:
            pos = lt + 1
            continue
        name = name_match.group(1)
        local = name.rsplit(':', 1)[-1]
        tag_sensitive = (_has_sensitive_hint(local)
                         and is_sensitive_header_name(local)) or (
                             _has_sensitive_hint(name)
                             and is_sensitive_header_name(name))
        gt = value.find('>', lt)
        if gt == -1:
            if tag_sensitive:
                end = next_newline(lt)
                if end != -1:
                    next_end = next_newline(end + 1)
                    end = len(value) if next_end == -1 else next_end
                else:
                    end = len(value)
                inner_start = lt + 1 + len(name)
                if value[inner_start:end].strip():
                    parts.append(value[cursor:inner_start])
                    parts.append('_hide_')
                    cursor = end
            break
        tag = value[lt:gt + 1]
        masked_tag = tag
        if tag_sensitive or 'name' in tag[:8192]:
            masked_tag = _mask_xml_tag_attrs(tag, tag_sensitive)
        self_closing = value[gt - 1] == '/'
        if not tag_sensitive:
            if masked_tag != tag:
                parts.append(value[cursor:lt])
                parts.append(masked_tag)
                cursor = gt + 1
            # 只跳过标签名，标签内嵌的敏感元素还要继续扫。
            pos = lt + 1 + len(name)
            continue
        if self_closing:
            if masked_tag != tag:
                parts.append(value[cursor:lt])
                parts.append(masked_tag)
                cursor = gt + 1
            pos = gt + 1
            continue
        close_tag = f'</{name}>'
        searched, close = close_cache.get(name, (None, None))
        if close is None or (close != -1 and close <= gt) \
                or (close == -1 and searched > gt + 1):
            close = value.find(close_tag, gt + 1)
            close_cache[name] = (gt + 1, close)
        line_end = next_newline(gt + 1)
        if close == -1:
            # 未闭合：遮到下一行行尾（值可能在下一行）。
            if line_end == -1:
                end = len(value)
            else:
                next_end = next_newline(line_end + 1)
                end = len(value) if next_end == -1 else next_end
            inner = value[gt + 1:end]
            if inner.strip() or masked_tag != tag:
                parts.append(value[cursor:lt])
                parts.append(masked_tag)
                if inner.strip():
                    parts.append('_hide_')
                cursor = end
            pos = end
            continue
        inner = value[gt + 1:close]
        if (inner.strip()
                and not _PLACEHOLDER_RE.match(inner.strip())) \
                or masked_tag != tag:
            parts.append(value[cursor:lt])
            parts.append(masked_tag)
            if inner.strip() \
                    and not _PLACEHOLDER_RE.match(inner.strip()):
                parts.append('_hide_')
            cursor = close
        pos = close + len(close_tag)
    parts.append(value[cursor:])
    return ''.join(parts)


def mask_sensitive_text(text):
    """遮掉文本中所有通用形态的凭据（URL/参数/头），返回新字符串。"""
    value = str(text)
    # 快速预检：无标记/敏感词提示时不必跑整套扫描。提示查原始
    # 文本不够——全角/点分/百分号名字要归一后才看得见（见
    # _hint_probe），但归一只在可能出现这些形态时做（非 ASCII
    # 或 % . \\），普通 ASCII 日志不付这个成本。裸 bot/JWT/
    # 路径 token 没有提示词，靠各自形态探针。
    if '@' not in value and '<' not in value \
            and '/bot' not in value.lower() \
            and not _SENSITIVE_HINT_RE.search(value) \
            and not ((':' in value or '\uff1a' in value)
                     and _BOT_VALUE_RE.search(value)) \
            and not ('.' in value and _JWT_RE.search(value)) \
            and not ('/' in value
                     and _PATH_TOKEN_BARE_RE.search(value)):
        if not any(ord(c) > 127 or c in '%.\\_-' for c in value) \
                or not _has_sensitive_hint(value):
            return value
    # 各形态扫描按标记门控，普通行不付全部正则的成本。
    lowered = value.lower()
    if '@' in value:
        value = _mask_userinfo(value)
    if '<' in value:
        value = _mask_xml_values(value)
    if '/bot' in lowered:
        value = _BOT_PATH_MASK_RE.sub(r'\1_hide_bot_token_', value)
    if ':' in value or '\uff1a' in value:
        value = _BOT_VALUE_RE.sub('_hide_bot_token_', value)
    if '.' in value:
        value = _JWT_RE.sub(
            lambda m: '_hide_jwt_' if m.group(0).startswith('ey')
            or any(c.isdigit() or c.isupper() or c in '_-'
                   for c in m.group(0)) else m.group(0), value)
    if '/' in value:
        value = _PATH_TOKEN_RE.sub(r'\1_hide_', value)
        value = _PATH_TOKEN_BARE_RE.sub(r'\1_hide_', value)
    if 'bearer' in lowered or 'basic' in lowered:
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
    'csrf', 'xsrf', 'jwt', 'hmac', 'otp', 'dpop', 'refresh',
    'access', 'code', 'client', 'eyj')
# 拼接名里弱词干单字母前缀的已知前置词（userp = user + p...）。
_SAFE_CUT_NAME_PREFIXES = (
    'user', 'access', 'refresh', 'client', 'api', 'connect', 'x',
    'auth', 'session', 'master', 'db', 'admin', 'login', 'proxy')


def _tail_token_start(text):
    """尾部 token 的起点：手动回扫，线性。

    token 字符含全角字母数字、%XX、点/连字符/下划线与引号
    括号粘连（"api_key"、foo[token]、api%5Fk 都是一个尾巴）。
    """
    i = len(text)
    floor = max(0, i - 512)
    while i > floor:
        char = text[i - 1]
        if char.isalnum() or char in '._-%\'"`[]{}()|\uff3f\uff0d\uff0e':
            i -= 1
        else:
            break
    return i


def _tail_may_be_credential_name(text, start):
    """尾部 token 是否可能是敏感名的前缀/完整名（分片泄漏防线）。

    覆盖：1 字符前缀（t/B/e）、2 字符末段（X-Plex-To、
    access_to、connect.s）、完整引号/括号名（"api_key"、
    foo[token]、api_key[]）、部分分隔符（token%、token >）、
    全角名、已知前置词+单字母（userp）。
    """
    token = text[start:]
    if not token:
        return False
    # 部分分隔符粘连：token% / token > / token - / token =
    stripped = token.rstrip('%>-= \t')
    if stripped != token and _hint_probe(stripped) in _SAFE_CUT_KEYWORDS:
        return True
    probe = _hint_probe(token)
    if not probe:
        return False
    if probe in _SAFE_CUT_KEYWORDS or is_sensitive_header_name(token) \
            or probe in ('user', 'username', 'login', 'account'):
        return True
    # 任一 >=2 字符后缀是关键词的真前缀（accessto -> to）。
    for keyword in _SAFE_CUT_KEYWORDS:
        for length in range(2, min(len(keyword), len(probe) + 1)):
            if probe.endswith(keyword[:length]):
                return True
    # 末段（分隔符后）是关键词真前缀，含 1 字符段
    # （connect.s、x|p、api%5Fk、foo[to）。
    segments = [seg for seg in re.split(
        r'[^A-Za-z0-9\uff21-\uff3a\uff41-\uff5a\uff10-\uff19]+',
        _decode_name_escapes(
            _unicodedata.normalize('NFKC', token))) if seg]
    if segments:
        last = segments[-1].lower()
        if any(keyword.startswith(last) and keyword != last
               for keyword in _SAFE_CUT_KEYWORDS):
            # 单段完整词以关键词首字母结尾（cat）不算：须有
            # 分隔符分段，或 token 本身就是该段（独立单字母）。
            if len(segments) >= 2 or len(probe) == len(last):
                return True
    # 已知前置词 + 单字母弱词干前缀（userp、accessk）。
    if len(probe) >= 2 and any(
            len(probe) == len(prefix) + 1
            and probe[:-1].endswith(prefix)
            and any(keyword.startswith(probe[-1])
                    for keyword in _SAFE_CUT_KEYWORDS)
            for prefix in _SAFE_CUT_NAME_PREFIXES):
        return True
    return False


def _safe_cut_inner(text):
    """text 中可安全分片刷出的前缀长度（见上方注释）。

    全部手动/有界扫描，线性：旧实现尾部正则在 dash/dot/colon
    长串上二次方且在缓冲锁内执行（50k 字符卡 7 秒）。
    """
    cut = len(text)
    if not text:
        return 0
    # 敏感名+分隔符+未终止值：值延伸到文末（或文末只有空格，
    # 续段可能跟来）就从名字处留住。冒号/EOL 类值到行尾，
    # 无换行即未终止。引号/括号值未闭合或闭合后可能续段同理。
    for match in _name_sep_matches(text):
        name = match.group('name')
        brackets = match.group('brackets') or ''
        bracket_names = re.findall(r'\[([^\]]*)\]', brackets) \
            if brackets else []
        candidates = [name] + bracket_names
        if not any(_has_sensitive_hint(c) for c in candidates):
            continue
        if not any(is_sensitive_header_name(c) for c in candidates):
            continue
        if _hint_probe(name) in ('host', 'wwwauthenticate',
                                 'proxyauthenticate'):
            continue
        sep = match.group('sep') or ' '
        start = match.end()
        if start >= len(text):
            cut = min(cut, match.start())
            continue
        if sep == '(':
            if ')' not in text[start:]:
                cut = min(cut, match.start())
            continue
        eol_class = _is_eol_class(candidates)
        end, _repl, _inner = _value_end(text, start, sep, eol_class)
        # 值后只剩空格：续段（短语后半/第二段）可能跟来。
        tail = end
        while tail < len(text) and text[tail] in ' \t':
            tail += 1
        if tail >= len(text) or '\n' not in text[start:]:
            # 无换行时冒号/EOL 值未终止；普通值若已终止且后面
            # 还有非空格内容，整段一起打码是安全的。
            if sep in (':', '\uff1a') or eol_class or tail >= len(text) \
                    or end == start:
                # end == start：值是 > 等部分分隔符字符，续段未定。
                cut = min(cut, match.start())
    # 尾部 token 可能是敏感名前缀/完整名（分隔符还没来）。
    token_start = max(_tail_token_start(text), len(text) - 512)
    if token_start < len(text) \
            and _tail_may_be_credential_name(text, token_start):
        cut = min(cut, token_start)
    lowered = text.lower()
    # Bearer/Basic 裸值未终止。
    for word in ('bearer', 'basic'):
        idx = lowered.rfind(word)
        if idx != -1 and re.fullmatch(r'[ \t]+\S*|[ \t]*',
                                      text[idx + len(word):]):
            cut = min(cut, idx)
    # // authority 未完成（userinfo 可能跟来）。
    idx = text.rfind('//')
    if idx != -1 and not any(c in text[idx + 2:] for c in ' \t\n/'):
        cut = min(cut, idx)
    # bare userinfo 未完成：user:pass（@ 还没来）或 user:pass@host
    # 尾巴。手动找最后一个冒号/ @，不回溯。
    at = text.rfind('@')
    colon = text.rfind(':', 0, at if at != -1 else len(text))
    if colon != -1:
        user_start = colon
        while user_start > max(0, colon - 1024) and (
                text[user_start - 1].isalnum()
                or text[user_start - 1] in '._-%'):
            user_start -= 1
        user = text[user_start:colon]
        rest = text[colon + 1:]
        if user and '\n' not in rest and ' ' not in rest.split('@')[0] \
                and (_is_credential_label(user) or len(user) >= 2):
            # 普通时间/比例尾巴（12:30）不留：纯数字短段放行。
            password = rest.split('@')[0]
            if not (user.isdigit() and password.isdigit()
                    and len(user) <= 2 and len(password) <= 2):
                cut = min(cut, user_start)
    # /bot、路径 token 未完成：尾段是 bot/敏感名的前缀或完整名+值。
    slash = text.rfind('/')
    if slash != -1:
        tail = text[slash + 1:]
        if tail and ' ' not in tail and '\n' not in tail:
            probe = _hint_probe(tail)
            names = ('bot',) + tuple(
                _hint_probe(n) for n in _PATH_TOKEN_NAMES.split('|'))
            if any(name.startswith(probe) or probe.startswith(name)
                   for name in names if name):
                cut = min(cut, slash)
        elif not tail:
            # 以 / 结尾：前一段可能是 token/bot 名，或 / 本身是
            # /bot、/token/ 的开头，先留住斜杠。
            prev = text.rfind('/', 0, slash)
            segment = text[prev + 1:slash]
            if segment and _tail_may_be_credential_name(
                    segment, 0):
                cut = min(cut, prev + 1 if prev != -1 else 0)
            else:
                cut = min(cut, slash)
    # JWT 未完成（ey 前缀起）。
    idx = text.rfind('ey')
    if idx != -1 and re.fullmatch(r'ey[A-Za-z0-9_.-]*', text[idx:]):
        cut = min(cut, idx)
    # XML 未完成：<、<to、<token、<token>value（未闭合）。
    lt = text.rfind('<')
    if lt != -1:
        tail = text[lt:]
        if '>' not in tail:
            name = tail[1:].lstrip('/')
            if not name or _tail_may_be_credential_name(name, 0) \
                    or _has_sensitive_hint(name):
                cut = min(cut, lt)
        else:
            name_match = re.match(r'<([A-Za-z][\w:.-]{0,63})', tail)
            if name_match:
                local = name_match.group(1).rsplit(':', 1)[-1]
                if _has_sensitive_hint(local) \
                        and is_sensitive_header_name(local) \
                        and f'</{name_match.group(1)}>' not in tail:
                    cut = min(cut, lt)
    return cut


def _safe_cut(text):
    # 超长残余只分析尾部窗口：切点只取决于尾巴形态；窗口内
    # 无留住点时仍留最后 512 字符，续段靠缓冲上限的抑制机制
    # 处理，不把超长值尾巴整段放行。
    if len(text) <= 8192:
        return _safe_cut_inner(text)
    offset = len(text) - 8192
    cut = _safe_cut_inner(text[offset:])
    if cut >= 8192:
        return len(text) - 512
    return offset + cut


def _pending_cut(line):
    """完整行里"值在下一行"的凭据形态切点（line 不含尾换行）。

    "api_key":\\n"SECRET"、Bearer\\nSECRET、未闭合引号值、未闭合
    XML 敏感元素：这一行单独打码认不出凭据，必须与下一行拼
    完整再刷。其余完整行（含 token=abc）换行即终止，照常刷。
    CRLF 的 \\r 先剥掉（Windows/HTTP dump 天然 CRLF）。
    """
    seg_start = line.rfind('\n') + 1
    seg = line[seg_start:].rstrip('\r')
    cut = len(seg)
    for match in _name_sep_matches(seg):
        name = match.group('name')
        brackets = match.group('brackets') or ''
        bracket_names = re.findall(r'\[([^\]]*)\]', brackets) \
            if brackets else []
        candidates = [name] + bracket_names
        if not any(_has_sensitive_hint(c) for c in candidates):
            continue
        if not any(is_sensitive_header_name(c) for c in candidates):
            continue
        start = match.end()
        if start >= len(seg):
            cut = min(cut, match.start())
            continue
        prefix_len = _quote_prefix_len(seg, start)
        quote_at = start + prefix_len
        if quote_at < len(seg) and seg[quote_at] in '\'"`':
            quote = seg[quote_at]
            end = quote_at + 1
            while end < len(seg) and seg[end] not in (quote, '\n'):
                end += 2 if seg[end] == '\\' else 1
            if end >= len(seg):
                cut = min(cut, match.start())
    # 行尾就是敏感名（X-Api-Key\\nSECRET）：分隔符还没来。
    token_start = _tail_token_start(seg)
    if token_start < len(seg) and _tail_may_be_credential_name(
            seg, token_start):
        # 只留完整敏感名/强前缀，普通词尾不拖住整行。
        probe = _hint_probe(seg[token_start:])
        token = seg[token_start:]
        if probe in _SAFE_CUT_KEYWORDS or probe in _SPACE_SEP_NAMES \
                or (any(c in token for c in '-_')
                    and is_sensitive_header_name(token)):
            cut = min(cut, token_start)
    lowered = seg.lower()
    for word in ('bearer', 'basic'):
        idx = lowered.rfind(word)
        if idx != -1 and not seg[idx + len(word):].strip(' \t\r'):
            cut = min(cut, idx)
    lt = seg.rfind('<')
    if lt != -1:
        tail = seg[lt:]
        if '>' not in tail:
            name = tail[1:].lstrip('/')
            if not name or _has_sensitive_hint(name) \
                    or _tail_may_be_credential_name(name, 0):
                cut = min(cut, lt)
        else:
            name_match = re.match(r'<([A-Za-z][\w:.-]{0,63})', tail)
            if name_match:
                local = name_match.group(1).rsplit(':', 1)[-1]
                if _has_sensitive_hint(local) \
                        and is_sensitive_header_name(local) \
                        and f'</{name_match.group(1)}>' not in tail:
                    cut = min(cut, lt)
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
    - 残余静置超过 _PARTIAL_FLUSH_SEC 由单个调度线程刷出
      （进度点延迟可见、死线程残余自动清理；每次写入重置
      静置计时；留住的凭据尾巴不反复重扫）；
    - flush() 刷安全前缀，atexit 兜底进程退出。
    另在 write 时节流清扫已死亡线程的残余（ident 复用前先刷，
    残余后补换行，不与下一行拼成一行）。
    分片刷出（\\r/上限/定时器/flush）只刷安全切点之前的前缀，
    可能与后续写入拼成凭据的尾巴留在缓冲里（见 _safe_cut）；
    close()/atexit 强制刷出全部，close 后 write 直接丢弃
    （不复活、不漏明文），日志文件一并关闭。
    """

    _BUFFER_MAX = 8192
    _PARTIAL_FLUSH_SEC = 0.5
    # MyLogger 打印线程已打码的标记，避免 _emit 再打一遍。
    _pre_masked = threading.local()

    def __init__(self):
        self.log_file = mini_conf().get('dev', 'log_file', fallback='')
        if self.log_file:
            if self.log_file.startswith('./'):
                cwd = os.path.dirname(os.path.dirname(__file__))
                self.log_file = os.path.join(cwd, self.log_file.split('./', 1)[1])
            self.log_file = RotatingLogFile(self.log_file)
        self._lock = threading.Lock()          # emit 原子性
        self._buffer_lock = threading.Lock()   # _buffers/_deadlines
        self._buffers = {}       # ident -> [chunk, ...]（避免拼接二次方）
        self._buffer_lens = {}   # ident -> 总长度
        self._deadlines = {}     # ident -> 静置刷出时刻（monotonic）
        self._timer_cond = threading.Condition()
        self._timer_thread = None
        self._suppressed = {}    # ident -> 续段抑制终止类型
        self._closed = False
        self._last_sweep = 0.0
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

    @property
    def closed(self):
        return self._closed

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
        return not self._closed

    def seekable(self):
        return False

    def writelines(self, lines):
        for line in lines:
            self.write(line)

    def _emit(self, log):
        if MyLogger.need_mix and not getattr(
                self._pre_masked, 'active', False):
            log = MyLogger.mix_args_str(log)[0]
        with self._lock:
            try:
                raw_stdout.write(log)
            except (ValueError, OSError):
                pass
            if self.log_file:
                self.log_file.write(log)

    # -- 单调度线程静置刷出（旧实现每次 print 起一个 Timer 线程）--
    def _cancel_timer_locked(self, ident):
        if self._deadlines.pop(ident, None) is not None:
            with self._timer_cond:
                self._timer_cond.notify_all()

    def _schedule_timer_locked(self, ident):
        # 静置计时：每次写入都重置，慢滴写入不会被中途切开。
        if self._PARTIAL_FLUSH_SEC is None or self._closed:
            self._deadlines.pop(ident, None)
            return
        import time
        self._deadlines[ident] = time.monotonic() \
            + self._PARTIAL_FLUSH_SEC
        with self._timer_cond:
            if self._timer_thread is None \
                    or not self._timer_thread.is_alive():
                self._timer_thread = threading.Thread(
                    target=self._timer_loop, daemon=True)
                self._timer_thread.start()
            self._timer_cond.notify_all()

    def _timer_loop(self):
        import time
        while True:
            with self._timer_cond:
                if self._closed:
                    return
                if not self._deadlines:
                    self._timer_cond.wait()
                    continue
                wait = min(self._deadlines.values()) \
                    - time.monotonic()
                if wait > 0:
                    self._timer_cond.wait(wait)
                    continue
                now = time.monotonic()
                due = [ident for ident, deadline
                       in self._deadlines.items() if deadline <= now]
                for ident in due:
                    self._deadlines.pop(ident, None)
            for ident in due:
                self._flush_thread(ident)

    def _buffer_text(self, ident):
        chunks = self._buffers.get(ident)
        if not chunks:
            return ''
        if len(chunks) == 1:
            return chunks[0]
        text = ''.join(chunks)
        self._buffers[ident] = [text]
        return text

    def _set_buffer(self, ident, text):
        if text:
            self._buffers[ident] = [text]
            self._buffer_lens[ident] = len(text)
        else:
            self._buffers.pop(ident, None)
            self._buffer_lens.pop(ident, None)

    def _flush_thread(self, ident):
        chunks = []
        with self._buffer_lock:
            rest = self._buffer_text(ident)
            if not rest:
                self._set_buffer(ident, '')
                return
            alive = {t.ident for t in threading.enumerate()}
            if ident not in alive:
                # 死线程残余：强制刷出并补换行，不拼下一行。
                self._set_buffer(ident, '')
                self._suppressed.pop(ident, None)
                chunks.append(rest if rest.endswith(('\n', '\r'))
                              else rest + '\n')
            else:
                cut = _safe_cut(rest)
                if cut:
                    chunks.append(rest[:cut])
                held = rest[cut:]
                self._set_buffer(ident, held)
                # 留住的凭据尾巴不再定时重扫（旧实现每 0.5s
                # 重扫+重排，held tail 吃半个核不止）：等下一次
                # write/flush/close 或线程死亡清扫。
        for chunk in chunks:
            if chunk:
                self._emit(chunk)

    @staticmethod
    def _suppression_kind(buffered):
        """上限强制刷出时尾巴的续段终止类型。

        冒号/EOL 类值到行尾（空格/分号不是终止符，旧实现按
        空格结束抑制会漏短语后半）；引号值到闭合引号；括号值
        到闭合括号；其余到空白/结构分隔符。
        """
        for match in _name_sep_matches(buffered):
            name = match.group('name')
            brackets = match.group('brackets') or ''
            bracket_names = re.findall(r'\[([^\]]*)\]', brackets) \
                if brackets else []
            candidates = [name] + bracket_names
            if not any(_has_sensitive_hint(c) for c in candidates):
                continue
            if not any(is_sensitive_header_name(c) for c in candidates):
                continue
            sep = match.group('sep') or ' '
            start = match.end()
            if sep in (':', '\uff1a') or _is_eol_class(candidates):
                return ('line', None)
            if start < len(buffered):
                prefix_len = _quote_prefix_len(buffered, start)
                quote_at = start + prefix_len
                if quote_at < len(buffered) \
                        and buffered[quote_at] in '\'"`':
                    return ('quote', buffered[quote_at])
                if buffered[start] in '<[({':
                    return ('bracket', {'<': '>', '[': ']',
                                        '(': ')', '{': '}'}[
                                            buffered[start]])
        return ('token', None)

    def _apply_suppression(self, ident, text):
        """丢弃被上限切断的值续段，返回剩余文本或 None（全丢）。"""
        kind, char = self._suppressed[ident]
        if kind == 'line':
            index = text.find('\n')
            if index == -1:
                return None
            del self._suppressed[ident]
            return text[index:]
        if kind in ('quote', 'bracket'):
            index = text.find(char)
            if index == -1:
                return None
            del self._suppressed[ident]
            return text[index + 1:]
        index = next((i for i, c in enumerate(text)
                      if c in ' \t\r\n&\'"<>,;]}'), None)
        if index is None:
            return None
        del self._suppressed[ident]
        return text[index:]

    def write(self, *args, end=''):
        text = str(*args) + end
        original_len = len(text)
        if self._closed:
            return original_len  # close 后不复活、不漏明文
        ident = threading.get_ident()
        chunks = []
        with self._buffer_lock:
            if ident in self._suppressed:
                text = self._apply_suppression(ident, text)
                if text is None:
                    return original_len
            # 清扫死线程残余（节流：枚举线程每 write 太贵）：
            # ident 可能已被新线程复用，先刷旧的，残余后补换行。
            import time
            now = time.monotonic()
            if any(i != ident for i in self._buffers) and (
                    now - self._last_sweep >= 0.05
                    or '\n' in text or '\r' in text):
                self._last_sweep = now
                alive = {t.ident for t in threading.enumerate()}
                for dead in [i for i in self._buffers
                             if i != ident and i not in alive]:
                    self._cancel_timer_locked(dead)
                    self._suppressed.pop(dead, None)
                    rest = self._buffer_text(dead)
                    self._set_buffer(dead, '')
                    if rest:
                        chunks.append(
                            rest if rest.endswith(('\n', '\r'))
                            else rest + '\n')
            existing = self._buffer_lens.get(ident, 0)
            if existing:
                buffered = self._buffer_text(ident) + text
            else:
                buffered = text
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
                    # 后的内容，续段靠 _suppressed 按值类型丢弃。
                    self._suppressed[ident] = \
                        self._suppression_kind(buffered)
                    chunks.append(buffered)
                    buffered = ''
            self._set_buffer(ident, buffered)
            if buffered:
                self._schedule_timer_locked(ident)
            else:
                self._cancel_timer_locked(ident)
        for chunk in chunks:
            if chunk:
                self._emit(chunk)
        return original_len

    def flush(self):
        """刷安全前缀；可能拼成凭据的尾巴留缓冲（见 _safe_cut）。

        flush 是显式边界：续段抑制到此为止（值恰在上限结束时
        下一行不该被吃掉首词）。
        """
        if self._closed:
            return
        chunks = []
        with self._buffer_lock:
            self._suppressed.clear()
            for ident in list(self._buffers):
                rest = self._buffer_text(ident)
                cut = _safe_cut(rest)
                if cut:
                    chunks.append(rest[:cut])
                self._set_buffer(ident, rest[cut:])
                if not rest[cut:]:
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
            rests = [self._buffer_text(ident)
                     for ident in list(self._buffers)]
            self._buffers.clear()
            self._buffer_lens.clear()
            self._suppressed.clear()
            self._deadlines.clear()
            with self._timer_cond:
                self._timer_cond.notify_all()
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
        """刷残余、关日志文件并注销 atexit；之后 write 丢弃。"""
        if self._closed:
            return
        self._closed = True
        atexit.unregister(self._flush_forced)
        self._flush_forced()
        if self.log_file:
            self.log_file.close()

    def _reset_after_fork(self):
        # 子进程里锁可能被已消失的线程持有、调度线程不存在：
        # 全部换新，残余缓冲丢弃（那是父进程的半行），日志文件
        # 按 RotatingLogFile 的 fork 语义重置。atexit 注册随
        # fork 继承，子进程退出时仍会刷自己的残余。closed 不
        # 复位：父进程已 close 的流子进程不能复活。
        self._lock = threading.Lock()
        self._buffer_lock = threading.Lock()
        self._buffers = {}
        self._buffer_lens = {}
        self._deadlines = {}
        self._timer_cond = threading.Condition()
        self._timer_thread = None
        self._suppressed = {}
        self._last_sweep = 0.0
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
                        # log() 已打码：标记后 Stdout._emit 不再
                        # 重复打一遍（每行日志省一半打码成本）。
                        Stdout._pre_masked.active = True
                        try:
                            print(_str, end=end)
                        finally:
                            Stdout._pre_masked.active = False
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
        # 先重置 stdout/stderr（可能是两个不同 Stdout 实例），
        # 再起打印线程，避免打印线程先往未重置的流里写。
        seen = set()
        for stream in (sys.stdout, sys.stderr):
            if isinstance(stream, Stdout) and id(stream) not in seen:
                seen.add(id(stream))
                stream._reset_after_fork()
        MyLogger.log_printer_thread_start()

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
