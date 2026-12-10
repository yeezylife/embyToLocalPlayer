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
        append 句柄；written 按文件实际大小重算，closed 复位让
        子进程能继续写日志，轮转状态不再与父进程共享。
        """
        self.lock = threading.Lock()
        if self.file is not None:
            self._fork_orphans.append(self.file)
            self.file = None
        self.closed = False
        try:
            self.written = os.path.getsize(self.path) \
                if os.path.exists(self.path) else 0
        except (OSError, ValueError):
            self.written = 0


# 凭据头/参数名判断：net_tools 跨主机剥离与下面日志打码共用同一套
# 归一化逻辑（放 configs 是因为 net_tools 依赖 configs，反之会循环
# import）。头名大小写/分隔符都不敏感：X-AccessToken、X-accesstoken、
# X-ACCESSTOKEN、X.Access.Token 是同一个头。所以先归一化（去分隔符、
# 小写）再判断：
# - 强词干（token/secret/password/apikey/bearer/...）只要出现在
#   归一化名里就敏感，拼接/复数/带数字后缀（X-Tokens、X-Token2）
#   一并覆盖；authorization/authorisation 也走子串（Authorization2、
#   X-Authorisation 不是正常头的一部分）；
# - 弱词干（auth/key/sign/pass/sig/session/...）按词段判断：先拆
#   [-_.] 与 camelCase 边界，词段命中才敏感，Author/Monkey/Keyboard
#   这类正常头不误伤（X-Session-Count 含 session 词段会被剥离，
#   属可接受的安全取舍）；
# - 归一化名以 key 结尾也敏感（X-PrivateKey、clientkey），
#   monkey/donkey/turkey/hockey 等以 key 结尾的正常词除外。
_SENSITIVE_HEADERS = frozenset((
    'authorization', 'proxyauthorization', 'cookie', 'setcookie', 'host'))
_SENSITIVE_STRONG_STEMS = (
    'token', 'secret', 'password', 'passwd', 'passphrase', 'passcode',
    'credential', 'apikey', 'bearer', 'jwt', 'hmac', 'signature',
    'cookie', 'otp', 'csrf', 'xsrf', 'privatekey', 'session', 'signid',
    'keyid', 'authorization', 'authorisation', 'dpop')
# auth 拼接名（X-AUTHID）也要剥，但 author/authority 不是凭据。
_SENSITIVE_AUTH_RE = re.compile(r'auth(?!or)')
_SENSITIVE_SEGMENTS = frozenset((
    'auth', 'authorization', 'authorisation', 'key', 'sign', 'sig',
    'pass', 'pwd', 'pin', 'dpop', 'private', 'session', 'credential',
    'credentials'))
_SAFE_HEADER_NAMES = frozenset((
    'author', 'xauthor', 'monkey', 'xmonkey', 'donkey', 'xdonkey',
    'turkey', 'xturkey', 'hockey', 'xhockey', 'keyboard', 'xkeyboard',
    'authority', 'xauthority'))
_KEY_SUFFIX_SAFE = ('monkey', 'donkey', 'turkey', 'hockey')
_CAMEL_BOUNDARY_RE = re.compile(r'(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])')


def is_sensitive_header_name(name):
    """头/参数名是否携带凭据（归一化判断，见上方注释）。"""
    name = str(name)
    normalized = re.sub(r'[^a-z0-9]', '', name.lower())
    if normalized in _SAFE_HEADER_NAMES:
        return False
    if normalized in _SENSITIVE_HEADERS:
        return True
    if any(stem in normalized for stem in _SENSITIVE_STRONG_STEMS):
        return True
    if _SENSITIVE_AUTH_RE.search(normalized):
        return True
    if normalized.endswith('key') \
            and not normalized.endswith(_KEY_SUFFIX_SAFE):
        return True
    segments = re.split(r'[-_.]+', _CAMEL_BOUNDARY_RE.sub('-', name).lower())
    return any(segment in _SENSITIVE_SEGMENTS for segment in segments)


# 通用凭据打码：与具体配置名单无关的形态一律遮掉，日志常被贴出来
# 排查问题，任何一条漏了都是可直接冒用的凭据。覆盖形态：
# - URL userinfo：scheme:// 或协议相对 //，密码可含 @、空格、?、#
#   （未编码），匹配到第一个 / 之前最后一个 @（host 形态校验）；
# - 无 scheme 的 user:pass@host（代理配置剥掉 scheme 后的形态），
#   密码同样可含 @ 与空格，贪婪到最后一个 @；
# - Telegram bot token：URL 路径 /bot<token>（有无尾斜杠/后续路径
#   都遮）与裸 token 值；
# - 参数/头形态 name=value、name: value、name = value、JSON/dict 的
#   "name": "value" / 'name': 'value'，name 是否敏感走上面的归一化
#   判断（key=/pwd=/pass=/jwt=/sig=/bearer=/accessKey=/private= 等
#   一并覆盖），值可带引号；
# - Authorization/Cookie/Set-Cookie/密码类冒号形态遮到行尾：值里
#   可含空格与多段（Digest ... response="v"、MediaBrowser
#   Token="v"、Cookie 的 ; 分隔多键），只遮第一个词会漏后半段；
#   等号形态遮值本身，Authorization 再多遮一个 scheme 后的词
#   （authorization=Bearer v 不能把 Bearer 当值、真 token 留下）。
# 所有正则的名字/主机段都设长度上限、值段不跨行回溯：打码在每条
# 日志的调用线程同步执行，长字符串（错误体、长 URL）不能把它拖成
# 二次方（旧参数正则对无 = 的长串是二次方的）。
_HOST_LOOKAHEAD = (
    r'(?=(?:\[[0-9A-Fa-f:]{1,45}\]|[A-Za-z0-9._-]{1,255})'
    # 端口段放宽到字母数字：畸形端口（:abc、超长数字）的 URL
    # 进异常/日志时 userinfo 同样不能漏。
    r'(?::[A-Za-z0-9-]{0,16})?(?:[/?#\s\'"<>),;}\]]|$))')
_USERINFO_MASK_RE = re.compile(
    r'((?:[A-Za-z][A-Za-z0-9+.-]{0,31}:)?//)[^/\n]*?@' + _HOST_LOOKAHEAD)
_BARE_USERINFO_MASK_RE = re.compile(
    r'(?<![\w@:/.-])[^\s/@:]{1,128}:[^\s\n][^\n]*?@' + _HOST_LOOKAHEAD)
_BOT_TOKEN_MASK_RE = re.compile(
    r'(/bot)(?:[^\s/\'"<>]*:[^\s/\'"<>]*|[^/\s\'"<>]+(?=/))')
_BOT_TOKEN_VALUE_RE = re.compile(r'\b\d{5,}:[A-Za-z0-9_-]{6,}\b')
# 无分隔符的 Bearer/Basic 裸值（Authorization Bearer v）。
_BEARER_VALUE_RE = re.compile(
    r'(?i)\b(Bearer|Basic)[ \t]+[A-Za-z0-9._~+/=-]{8,}')
# 冒号形态遮到行尾的名字：authorization（含 X-Emby-Authorization
# 等拼接）、cookie、set-cookie、密码类。值里可含空格与多段
# （Digest ... response="v"、MediaBrowser Token="v"、Cookie 的
# ; 分隔多键），只遮第一个词会漏后半段。
_MASK_TO_EOL_NAME_RE = re.compile(
    r'(?i)authorization|authorisation|cookie|password|passwd|'
    r'passphrase|passcode')
# name[:=]value 扫描：只匹配名字与分隔符，值段手动定界。不能用
# 一条正则吃掉非敏感名字的值（如 url=http://h/?api_key=v 里 url
# 的值段会吞掉后面的 api_key），扫描器对非敏感名字只跳过名字
# 本身、继续在值里找。名字长度有界，长串扫描是线性的。
_NAME_SEP_MASK_RE = re.compile(
    r"""(?P<q1>['"]?)(?P<name>[A-Za-z][\w.-]{0,63})(?P=q1)
        [ \t]{0,8}(?P<sep>[:=])[ \t]{0,8}""", re.X)
_VALUE_STOP = frozenset(' \t\r\n&#,;<>}]\'"')


def _mask_name_values(value):
    parts = []
    cursor = 0  # value[:cursor] 已处理并写入 parts
    pos = 0     # 扫描位置
    while True:
        match = _NAME_SEP_MASK_RE.search(value, pos)
        if match is None:
            break
        pos = match.end()
        name, sep = match.group('name'), match.group('sep')
        # host 在剥离名单里（跨主机不能带旧 Host），但不是凭据，
        # 打码时遮它只会把 host:port 的端口/主机名打掉。
        if name.lower() == 'host' or not is_sensitive_header_name(name):
            continue
        start = match.end()
        if start >= len(value):
            break
        quote = value[start]
        if quote in ('\'', '"'):
            # 引号值可含转义引号（JSON \"、dict repr \'），跳过转义
            # 找真闭合，否则后半段凭据留在引号外。
            end = start + 1
            while end < len(value) and value[end] not in (quote, '\n'):
                end += 2 if value[end] == '\\' else 1
            if end < len(value) and value[end] == quote:
                replacement = f'{quote}_hide_{quote}'
                inner = value[start + 1:end]
                end += 1
            else:
                replacement = f'{quote}_hide_'
                inner = value[start + 1:end]
        elif sep == ':' and _MASK_TO_EOL_NAME_RE.search(name):
            end = value.find('\n', start)
            end = len(value) if end == -1 else end
            replacement, inner = '_hide_', value[start:end]
        elif sep == '=' and re.search(
                r'(?i)authorization|authorisation|cookie', name):
            # authorization=Bearer v：scheme + 真 token 两段，
            # 遮到 & 或行尾/闭合符；cookie= 同理遮整段。
            end = start
            while end < len(value) and value[end] not in '&\n\'"}':
                end += 1
            replacement, inner = '_hide_', value[start:end]
        else:
            end = start
            while end < len(value) and value[end] not in _VALUE_STOP:
                end += 1
            replacement, inner = '_hide_', value[start:end]
        if not inner or inner.startswith(('_hide', '_mix')):
            continue  # 空值或已是占位符，不重复遮
        parts.append(value[cursor:start])
        parts.append(replacement)
        cursor = pos = end
    parts.append(value[cursor:])
    return ''.join(parts)


def mask_sensitive_text(text):
    """遮掉文本中所有通用形态的凭据（URL/参数/头），返回新字符串。"""
    value = str(text)
    # 快速预检：没有任何分隔符/标记时不必跑整套扫描。
    if not any(mark in value for mark in ('@', '=', ':', '/bot')) \
            and 'bearer' not in value.lower() \
            and 'basic' not in value.lower():
        return value
    value = _USERINFO_MASK_RE.sub(r'\1_hide_userinfo_@', value)
    value = _BARE_USERINFO_MASK_RE.sub(r'_hide_userinfo_@', value)
    value = _BOT_TOKEN_MASK_RE.sub(r'\1_hide_bot_token_', value)
    value = _BOT_TOKEN_VALUE_RE.sub('_hide_bot_token_', value)
    value = _BEARER_VALUE_RE.sub(r'\1 _hide_', value)
    return _mask_name_values(value)


class Stdout:
    """stdout/stderr 替身：打码后同时写控制台与日志文件。

    print() 会把正文与 end 分两次 write，多线程直接 print 时若不
    做行缓冲，两条日志会在文件里交错成半行。按线程缓冲到换行再
    整段落盘（行原子性 + 打码能看到完整一行）。但进度输出
    （print('.', end='')、\r 进度）没有换行，纯等换行会永不
    输出、无界积压，线程写半行后死亡残余还永久泄漏、ident 被
    复用时拼到别人行首。所以残余还有四条出路：
    - \r 出现即刷到最后一个 \r（进度刷新语义）；
    - 缓冲达到上限即整段刷出（无界积压封顶）；
    - 残余静置超过 _PARTIAL_FLUSH_SEC 由定时器刷出（进度点
      延迟可见、死线程残余自动清理）；
    - flush() 刷全部线程残余，atexit 兜底进程退出。
    另在每次 write 时清扫已死亡线程的残余（ident 复用前先刷）。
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
        atexit.register(self.flush)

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
        if ident in self._timers or self._PARTIAL_FLUSH_SEC is None:
            return
        timer = threading.Timer(self._PARTIAL_FLUSH_SEC,
                                self._flush_thread, args=(ident,))
        timer.daemon = True
        self._timers[ident] = timer
        timer.start()

    def _flush_thread(self, ident):
        with self._buffer_lock:
            self._timers.pop(ident, None)
            rest = self._buffers.pop(ident, '')
        if rest:
            self._emit(rest)

    def write(self, *args, end=''):
        text = str(*args) + end
        ident = threading.get_ident()
        chunks = []
        with self._buffer_lock:
            # 清扫死线程残余：ident 可能已被新线程复用，先刷旧的。
            alive = {t.ident for t in threading.enumerate()}
            for dead in [i for i in self._buffers
                         if i != ident and i not in alive]:
                self._cancel_timer_locked(dead)
                chunks.append(self._buffers.pop(dead))
            buffered = self._buffers.get(ident, '') + text
            cut = max(buffered.rfind('\n'), buffered.rfind('\r'))
            if cut != -1:
                chunks.append(buffered[:cut + 1])
                buffered = buffered[cut + 1:]
            if len(buffered) >= self._BUFFER_MAX:
                chunks.append(buffered)
                buffered = ''
            if buffered:
                self._buffers[ident] = buffered
                self._schedule_timer_locked(ident)
            else:
                self._buffers.pop(ident, None)
                self._cancel_timer_locked(ident)
        for chunk in chunks:
            if chunk:
                self._emit(chunk)
        return len(text)

    def flush(self):
        with self._buffer_lock:
            rests = list(self._buffers.values())
            self._buffers.clear()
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
        atexit.unregister(self.flush)
        self.flush()

    def _reset_after_fork(self):
        # 子进程里锁可能被已消失的线程持有、定时器线程不存在：
        # 全部换新，残余缓冲丢弃（那是父进程的半行），日志文件
        # 按 RotatingLogFile 的 fork 语义重置。atexit 注册随
        # fork 继承，子进程退出时仍会刷自己的残余。
        self._lock = threading.Lock()
        self._buffer_lock = threading.Lock()
        self._buffers = {}
        self._timers = {}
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
