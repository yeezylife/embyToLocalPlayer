import base64
import hashlib
import json
import math
import os.path
import platform
import re
import subprocess
import threading
import time
import urllib.parse
from html.parser import HTMLParser

from utils.configs import configs, MyLogger
from utils.data_parser import list_episodes
from utils.net_tools import requests_urllib, save_sub_file
from utils.python_mpv_jsonipc import MPV, MPVError
from utils.tools import activate_window_by_pid, show_version_info
from utils.version_filter import paths_equal

logger = MyLogger()
prefetch_data = dict(on=True, stop_sec_dict={}, done_list=[])
pipe_port_stack = list(reversed(range(25)))
_pipe_port_lock = threading.Lock()


class MpvPersonal:
    settings = {
        'speed': {'series_key': 'speed'},
        'intro_start': {'series_key': 'start_sec'},
    }

    def __init__(self, data, bind_cmd):
        self.series_key = ''
        data = data and data.get('main_ep_info')
        if not data:
            # logger.info('mpv personal not support plex')
            return
        if series_name := data.get('SeriesName'):
            self.series_key = f'{series_name}-{data["SeriesId"]}'
        self.bind_cmd = bind_cmd
        if bind_cmd not in self.settings:
            raise ValueError(f'bind_cmd must in {self.settings.keys()}')

    def get(self):
        if not self.series_key:
            return
        return self.settings[self.bind_cmd].get(self.series_key)

    def set(self, value):
        if not self.series_key:
            return
        self.settings[self.bind_cmd][self.series_key] = value

# *_player_start 返回获取播放时间等操作所需参数字典
# stop_sec_* 接收字典参数

def get_pipe_or_port_str(get_pipe=False):
    pipe_port = 'pipe_name' if get_pipe else 58423
    # Player starts can race on threads; pop/insert is not atomic
    # and two starts could draw the same pipe/port.
    with _pipe_port_lock:
        num = pipe_port_stack.pop()
        pipe_port_stack.insert(0, num)
    pipe_port = pipe_port + num if isinstance(pipe_port, int) else pipe_port + chr(65 + num)
    return str(pipe_port)


def _safe_activate_window(pid, **kwargs):
    """Window activation is garnish: its failure must not lose a
    player that already started (handle, playlist, progress)."""
    try:
        activate_window_by_pid(pid, **kwargs)
    except Exception as e:
        logger.error(f'activate window failed, continuing: {pid=} {e!r}')


def _safe_on_event(mpv, event_name, func):
    """Register an event handler, degrading like other garnish.

    A bind failure after the player started used to propagate and
    lose the mpv handle entirely (no playlist/progress); the
    handler is optional, playback tracking is not.
    """
    try:
        mpv.on_event(event_name)(func)
        return True
    except Exception as e:
        logger.error(f'mpv on_event {event_name!r} failed, continuing '
                     f'without it: {e!r}')
        return False


# 起播时尽快连上播放器，失败再退避重试。语义（deadline 为总预算，默认 12s）：
# - 至少尝试一次：预算再小（甚至为 0）也跑第一次尝试，调用方不必担心
#   timeout 设小了连试都不试；此后尝试只在 deadline 之前开始，退避睡眠
#   若会吃掉全部剩余预算就直接放弃。
# - 快速失败（Unix socket 连接被拒、VLC HTTP 未起）按退避表重试，能早连上。
# - 慢失败不再一律放弃：Windows pipe 轮询约 5s、mpv property-list 超时 2s、
#   MPC 等 web 接口约 5s，都是"内层已等待过"的尝试。重试门槛按单次尝试
#   的已知上界 attempt_budget 估算（而非上次实际时长：尝试时长会变，
#   第一次 pipe 轮询 5s 失败、第二次连上后 property 静默 2s + 清理 join，
#   单次可达十余秒），剩余预算够跑完一次上界尝试才重试。
# - 总耗时上界 = timeout + attempt_budget（一次在 deadline 前开始的尝试
#   最多再跑 attempt_budget）；慢失败后的重试则保证在 deadline 内结束。
#   因此调用方若想让慢失败至少重试一次，timeout 必须大于
#   2 * attempt_budget：attempt_budget >= timeout 时第一次慢失败后
#   剩余预算恒小于上界、零重试（MPV 曾 bound=13 > timeout=12，
#   Windows 慢启动/验活失败直接整场丢播放列表与进度）。
#   已知上界：MPV 约 14s（pipe 轮询约 5s + property-list 2s +
#   command-list 2s + 验活探针 1s + 清理 join 连接/事件线程各 2s，
#   保守求和；仅限 start_mpv=False 且无 log_handler 的 app 路径；
#   log_handler 多一段 2s 命令、start_mpv=True 多至多 3 次 10s 进程
#   启动，调用方须自行计入）、MPC 约 5.5s、VLC 约 1s，由各调用点传入。
#   MPV 的总预算取 2 * 上界 + 1s：正常成功路径第一次尝试即返回、
#   不受影响，变长的只有失败路径的放弃时点——而放弃意味着整场丢
#   播放列表/进度，播放器进程本身早已在播，多等一轮重试严格更划算。
# - attempt_budget=None 时没有已知上界：用上次时长的 1.5 倍作保守估算
#   门控重试，但尝试时长可任意变化，这不构成保证；需要硬上界的调用
#   点必须传 attempt_budget（内部调用点都传了）。
_PLAYER_INIT_DELAYS = (0.05, 0.1, 0.15, 0.3, 0.5, 1.0, 1.0, 1.0, 1.0)
_PLAYER_INIT_TIMEOUT = 12.0
_PLAYER_INIT_SLOW_ATTEMPT = 1.0
# MPV single-attempt upper bound and total budget: the budget must fit
# two worst-case attempts (plus backoff) or a slow first failure can
# never retry -- see the semantics note above.
_MPV_INIT_ATTEMPT_BUDGET = 14.0
_MPV_INIT_TIMEOUT = 2 * _MPV_INIT_ATTEMPT_BUDGET + 1.0


def _validate_init_budget(value, name):
    """Numeric budget or a clean error; inf stays indefinite.

    timeout=nan used to make every deadline comparison False and
    retry forever; a huge int overflowed monotonic arithmetic.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f'{name} must be a number, not {type(value).__name__}')
    try:
        value = float(value)
    except OverflowError:
        return math.inf
    if math.isnan(value):
        raise ValueError(f'{name} must not be nan')
    return value


def init_player_instance(function, timeout=_PLAYER_INIT_TIMEOUT, attempt_budget=None, **kwargs):
    timeout = _validate_init_budget(timeout, 'timeout')
    if attempt_budget is not None:
        attempt_budget = _validate_init_budget(attempt_budget, 'attempt_budget')
    if attempt_budget is not None and timeout < 2 * attempt_budget + 0.15:
        # Misconfiguration: a worst-case slow first attempt (bound)
        # plus the initial delay leaves less than bound+delay, so the
        # slow-retry gate can never pass and a slow first failure is
        # final. (The old check, bound >= timeout, missed e.g.
        # bound=6/timeout=12 and bound=14/timeout=28.1.)
        logger.error(f'init_player: timeout={timeout} < 2*attempt_budget'
                     f'+0.15={2 * attempt_budget + 0.15}, worst-case slow '
                     'failures will not retry')
    deadline = time.monotonic() + timeout
    delay_index = 0

    def next_delay():
        return _PLAYER_INIT_DELAYS[delay_index] if delay_index < len(_PLAYER_INIT_DELAYS) else 1.0

    init_times = 0
    while True:
        delay = next_delay()
        delay_index += 1
        if init_times == 0:
            # First attempt is guaranteed even for a tiny/zero budget;
            # only sleep the initial delay when the budget covers it.
            if delay < timeout:
                time.sleep(delay)
        else:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or delay >= remaining:
                # Sleeping would consume the whole budget; an attempt
                # started at (or after) the deadline is what we must not do.
                return None
            time.sleep(delay)
        init_times += 1
        started = time.monotonic()
        try:
            return function(**kwargs)
        except Exception as e:
            duration = time.monotonic() - started
            logger.error(f'{str(e)[:40]} init_player: {init_times=}')
            if function is MPV or getattr(function, '_is_mpv_init', False):
                logger.error('may need set or unset static pipe -> dev[mpv_input_ipc_server] = <pipe_path>.'
                             '\nstatic pipe required by some lua script, but not support multi mpv instance')
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            # Gate on the known single-attempt upper bound, not the last
            # duration: attempt durations vary, and a retry estimated from
            # a short attempt can overshoot the budget badly.
            bound = attempt_budget if attempt_budget is not None else max(
                duration * 1.5, _PLAYER_INIT_SLOW_ATTEMPT)
            if duration >= _PLAYER_INIT_SLOW_ATTEMPT and remaining < bound + next_delay():
                return None


def _init_mpv_checked(**kwargs):
    """MPV(...) that rejects a connection which died during construction.

    MPV.__init__ re-checks for peer death before returning, but an EOF
    landing after that last check still returns a dead object; the app
    path passes no quit_callback, so nobody would be notified and the
    first command's BrokenPipeError would kill the start thread.
    Raising here lets init_player_instance retry the connection within
    its budget instead.
    """
    mpv = MPV(**kwargs)
    try:
        alive = mpv.is_alive()
        if alive:
            # is_alive only reads flags the recv thread sets: an EOF
            # that landed but has not been processed yet still reads
            # alive. A short real command forces the issue -- on a
            # dead stream it fails with BrokenPipeError (the recv
            # thread wakes the waiter) instead of returning a corpse.
            # A probe *timeout* alone is not death (mpv busy loading
            # a network file): re-check the flags and keep the handle
            # if the connection still looks open, rather than killing
            # a healthy-but-slow connection and retrying into the
            # same busyness until the budget runs out.
            try:
                mpv.command('get_property', 'mpv-version', timeout=1)
            except TimeoutError:
                alive = mpv.is_alive()
    except BaseException as e:
        if not isinstance(e, Exception):
            # Ctrl-C/SystemExit from the probe: terminate must still
            # run (nobody else owns this handle), then the original
            # BaseException propagates -- it is not a retryable
            # connection failure.
            try:
                mpv.terminate()
            except BaseException as terminate_error:
                logger.error('mpv terminate after interrupted init check '
                             f'raised: {terminate_error!r}')
            raise
        alive = False
        probe_error = e
    else:
        probe_error = None
    if not alive:
        # terminate must run even when is_alive/the probe raised, and
        # its own failure must not mask the connection error the
        # retry loop (and the log) needs to see.
        try:
            mpv.terminate()
        except Exception as terminate_error:
            logger.error('mpv terminate after failed init check raised: '
                         f'{terminate_error!r}')
        raise ConnectionError(
            'MPV connection closed during initialization') from probe_error
    return mpv


_init_mpv_checked._is_mpv_init = True


def _mpv_optional_command(mpv, *args, timeout=5):
    """Best-effort startup command; True when it landed.

    Subtitle/chapter/script-message garnish must not kill playback
    startup when the connection died just after init (or old mpv
    rejects the command): the player process may still be playing,
    and returning the mpv handle keeps stop_sec tracking in play
    instead of the start thread dying on BrokenPipeError.
    """
    try:
        # Bounded: garnish on a busy-but-alive mpv must not stall the
        # start thread for the 120s command default.
        mpv.command(*args, timeout=timeout)
        return True
    except Exception as e:
        logger.error(f'mpv startup command failed, continuing: {args[0]!r} {e!r}')
        return False


def _parse_intro_start(raw):
    """Intro-start seconds from a lua client-message, or None.

    Reject bool (True -> 1s overwrote a valid cache), bytes, and
    underscore/grouped spellings float() accepts ('4_2'); lua sends a
    plain number or decimal string. An intro start is inside one
    episode; 999999999.9 used to be cached and become an absurd
    --start on next play.
    """
    if isinstance(raw, bool) or isinstance(raw, (bytes, bytearray)):
        return None
    if isinstance(raw, str) and not re.fullmatch(
            r'[0-9]+(\.[0-9]+)?', raw.strip()):
        return None
    try:
        seconds = float(raw)
    except (TypeError, ValueError, OverflowError):
        # float(10**10000) raises OverflowError, not ValueError.
        return None
    return seconds if 0 < seconds < 86400 else None


def mpv_player_start(cmd, start_sec=None, sub_file=None, media_title=None, get_stop_sec=True, mount_disk_mode=None,
                     data=None):
    intro_start, intro_end = data.get('intro_start'), data.get('intro_end')
    is_darwin = True if platform.system() == 'Darwin' else False
    is_iina = True if 'iina-cli' in cmd[0] else False
    is_mpvnet = True if 'mpvnet' in cmd[0] else False
    pipe_name = get_pipe_or_port_str(get_pipe=True)
    cmd_pipe = fr'\\.\pipe\{pipe_name}' if os.name == 'nt' else f'/tmp/{pipe_name}.pipe'
    if conf_pipe := configs.raw.get('dev', 'mpv_input_ipc_server', fallback=''):
        if os.name == 'nt':
            pipe_name = conf_pipe.replace(r'\\.\pipe', '').strip('/\\').replace('/', '\\')
            cmd_pipe = fr'\\.\pipe\{pipe_name}'
        else:
            pipe_name = conf_pipe
            cmd_pipe = conf_pipe if conf_pipe.startswith('/') else f'/tmp/{pipe_name}'
        logger.warn(f'mpv static pipe found, not support multi instance: {cmd_pipe=}')
    else:
        pipe_name = pipe_name if os.name == 'nt' else cmd_pipe
    osd_title = '${path}' if mount_disk_mode else media_title
    if audio_inner_idx := data.get('audio_inner_idx'):
        cmd.append(f'--aid={audio_inner_idx}')
    if data.get('sub_none'):
        cmd.append('--sid=no')
    elif sub_inner_idx:= data.get('sub_inner_idx'):
        cmd.append(f'--sid={sub_inner_idx}')
    if sub_file:
        if not is_iina and not is_mpvnet:
            # https://github.com/iina/iina/issues/1991
            # https://github.com/kjtsune/embyToLocalPlayer/issues/26
            cmd.append(f'--sub-files-toggle={sub_file}')
        if is_iina and not mount_disk_mode:
            srt = save_sub_file(url=sub_file)
            cmd.append(f'--sub-files={srt}')
    if mount_disk_mode and is_iina:
        # iina 读盘模式下 media-title 会影响下一集
        pass
    else:
        cmd.append(f'--force-media-title={media_title}')
        cmd.append(f'--osd-playing-msg={osd_title}')
    if not mount_disk_mode:
        cmd.append('--force-window=immediate')
        if proxy := configs.player_proxy:
            cmd.append(f'--http-proxy=http://{proxy}')
    if start_sec is not None:
        if is_iina and mount_disk_mode:
            # iina 读盘模式下 start_sec 会影响下一集
            pass
        else:
            cmd.append(f'--start={start_sec}')
    p_start = MpvPersonal(data, 'intro_start')
    intro_cached = p_start.get()
    if not start_sec and intro_cached and int(intro_cached) > 60:
        cmd.append(f'--start={intro_cached}')
    if is_darwin:
        cmd.append('--focus-on=open')
    cmd.append(fr'--input-ipc-server={cmd_pipe}')
    # The server must only ever see this project's own user-agent,
    # never mpv's default (and never a browser's: see local page).
    cmd.append(f'--user-agent=embyToLocalPlayer/{show_version_info()}')
    cmd.append('--script-opts-append=autoload-disabled=yes')
    if configs.fullscreen:
        cmd.append('--fullscreen=yes')
    if configs.disable_audio:
        cmd.append('--no-audio')
        # cmd.append('--no-video')
    cmd = ['--mpv-' + i.replace('--', '', 1) if is_darwin and is_iina and i.startswith('--') else i for i in cmd]
    logger.info(f'{cmd[:2]}\nargs={cmd[2:]}')
    player = subprocess.Popen(cmd, env=os.environ)
    _safe_activate_window(player.pid)

    mpv = init_player_instance(_init_mpv_checked, timeout=_MPV_INIT_TIMEOUT,
                               attempt_budget=_MPV_INIT_ATTEMPT_BUDGET,
                               start_mpv=False, ipc_socket=pipe_name)
    if not mpv:
        if not get_stop_sec:
            return
        return dict(mpv=mpv)

    # The connection can still die between init and these first
    # commands; they are garnish, so degrade instead of letting
    # BrokenPipeError kill the start thread before stop_sec tracking.
    if sub_file and is_mpvnet:
        _mpv_optional_command(mpv, 'sub-add', sub_file)
    if intro_end:
        chapter_list = [{'title': 'Opening', 'time': intro_start}, {'title': 'Main', 'time': intro_end}]
        event_name = 'file-loaded'
        _mpv_optional_command(mpv, 'set_property', 'chapter-list', chapter_list)  # 'file-loaded' 事件在起播快时会失效，此时本行则生效。

        def fist_ep_intro_adder(_event_data):
            try:
                has_chapters = mpv.command('get_property', 'chapter-list', timeout=5)
                if not has_chapters:
                    if media_title != mpv.command('get_property', 'media-title', timeout=5):
                        logger.info('skip add opening scene chapters, cuz media_title not match')
                        return
                    mpv.command('set_property', 'chapter-list', chapter_list, timeout=5)
                    logger.info('opening scene found, add to chapters')
                else:
                    mpv.unbind_event(event_name, fist_ep_intro_adder)
            except Exception as e:
                logger.error(f'add opening scene chapters failed: {e!r}')

        _safe_on_event(mpv, event_name, fist_ep_intro_adder)

    def cache_intro_start(msg):
        # Same hardening as fist_ep_intro_adder: a malformed
        # client-message (missing args, non-numeric/overflow value
        # from a lua script) must be logged and dropped, not raise
        # into the event handler.
        try:
            args = msg.get('args') if isinstance(msg, dict) else None
            if not (isinstance(args, (list, tuple)) and len(args) == 2
                    and args[0] == 'intro-start-sec'):
                return
            seconds = _parse_intro_start(args[1])
            if seconds is None:
                logger.error(f'cache_intro_start: bad value {args[1]!r}')
                return
            p_start.set(str(int(seconds)))
            logger.info(f'lua set found, {p_start.settings}')
        except Exception as e:
            logger.error(f'cache_intro_start failed: {e!r}')

    _safe_on_event(mpv, 'client-message', cache_intro_start)
    if intro_cached:
        _mpv_optional_command(mpv, 'script-message', 'etlp-intro-cached', intro_cached)
    if not get_stop_sec:
        return
    _mpv_optional_command(mpv, 'script-message', 'etlp-cmd-pipe', cmd_pipe)
    mpv.is_iina = is_iina
    mpv.is_mpvnet = is_mpvnet
    return dict(mpv=mpv)


def mpv_intro_chapters_maker(start, end, file_name):
    chapters_text = f''';FFMETADATA1
[CHAPTER]
TIMEBASE=1/1
START={start}
END={end}
title=Opening
[CHAPTER]
TIMEBASE=1/1
START={end}
END=9999
title=Main
'''
    _tmp = os.path.join(configs.cwd, '.tmp')
    safe_name = str(file_name).replace('/', '_').replace('\\', '_')
    chap_path = os.path.join(_tmp, f'{safe_name}-chapters.txt')
    if not os.path.exists(_tmp):
        os.mkdir(_tmp)
    with open(chap_path, 'w', encoding='utf-8') as f:
        f.write(chapters_text)
    return chap_path


def identity_key(value):
    """Normalize an id for comparison: 101, '101' and ' 101 ' are one id.

    Plex exposes numeric ids, Emby/Jellyfin strings, and flattened episode
    data may mix both; a type mismatch must not look like a different
    episode. Leading zeros are significant, though: '0101' is a different
    id from 101 (it may be a zero-padded string id), while '101.0' is the
    float spelling of 101 and matches it. Non-numeric ids compare as
    stripped strings; None/''/bool mean "no id".
    """
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return ('num', value)
    if isinstance(value, float):
        if not math.isfinite(value):
            # nan/inf are "no id": repr-keying them made
            # identity_key(nan) == identity_key('nan') (same inf).
            return None
        return ('num', int(value)) if value.is_integer() else ('str', repr(value))
    if not isinstance(value, str):
        return None  # list/dict/etc. are "no id", not str(value)
    text = value.strip()
    if not text:
        return None
    try:
        number = int(text)
    except ValueError:
        number = None
    if number is not None:
        # Canonical integer spelling only: '0101'/'+0101' stay strings.
        if text in (str(number), f'+{number}'):
            return ('num', number)
        return ('str', text)
    try:
        as_float = float(text)
    except ValueError:
        return ('str', text)
    if as_float.is_integer() and text in (f'{int(as_float)}.0', f'+{int(as_float)}.0'):
        return ('num', int(as_float))
    return ('str', text)


_identity_key = identity_key


def locate_current_index(episodes, data):
    """Index of the playing episode, or ``None`` when it is not in the list.

    Identity fields are tested most specific first over the whole list:
    ``media_source_id`` identifies one version, the path names one file, and
    ``item_id`` identifies the episode (flattened multi-version lists may keep
    the same episode id on every sibling). That keeps both a same-numbered
    episode from another season and another version of this episode from
    shadowing the entry that is actually playing.

    ``index``/``basename`` are weak fallbacks, tried in that order; a vetoed
    index candidate does not block the basename candidate. A weak candidate
    is rejected only on positive evidence it is a different episode: an id
    field (``media_source_id``/``item_id``) present on the candidate itself
    mismatches, or such a field is present on *every* episode and matched
    none (the playing episode is then conclusively absent). ``file_path``
    never seals off the fallback: the same file legitimately appears under
    different representations (drive letter vs mount path), so a path
    mismatch is not positive evidence. Partial data -- the playing entry
    missing a field its siblings have -- must not seal it off either.

    A strong field matching several entries (two versions sharing an
    ``item_id``, or a duplicated ``media_source_id``) is ambiguous, not
    a first-match win: the matched subset is narrowed by basename /
    path / parent-directory / the other id fields, and only a unique
    survivor is returned. Still ambiguous returns ``None`` -- the
    safe degrade (no episode marked as start file, progress not
    swapped between versions), consistent with the ambiguous
    basename fallback below.
    """
    def matches(field, ep_value, wanted):
        if field == 'file_path':
            return bool(ep_value) and paths_equal(ep_value, wanted)
        ep_key, wanted_key = identity_key(ep_value), identity_key(wanted)
        return ep_key is not None and ep_key == wanted_key

    def present(value, field=None):
        if field in ('media_source_id', 'item_id'):
            # Identity-aware: True/[]/'' are "no id" (identity_key),
            # not positive evidence sealing off the weak fallback.
            return identity_key(value) is not None
        return isinstance(value, str) and bool(value.strip())

    def field_of(ep, field):
        # Malformed entries are skipped, not fatal; indices stay aligned
        # with the caller's list.
        return ep.get(field) if isinstance(ep, dict) else None

    if not isinstance(data, dict) or not isinstance(episodes, (list, tuple)):
        return None

    def _path_parts(value):
        if not isinstance(value, str) or not value.strip():
            return '', ''
        parts = [part for part in value.replace('\\', '/').split('/')
                 if part not in ('', '.')]
        if not parts:
            return '', ''
        return parts[-1], parts[-2] if len(parts) > 1 else ''

    def disambiguate(indices):
        """Unique survivor of an ambiguous strong match, or None."""
        wanted_base = data.get('basename')
        if not (isinstance(wanted_base, str) and wanted_base.strip()):
            wanted_base = _path_parts(data.get('file_path'))[0] or \
                _path_parts(data.get('media_path'))[0]
        wanted_parent = _path_parts(data.get('file_path'))[1] or \
            _path_parts(data.get('media_path'))[1]
        discriminators = []
        if wanted_base:
            discriminators.append(lambda ep: wanted_base in (
                field_of(ep, 'basename'),
                _path_parts(field_of(ep, 'file_path'))[0],
                _path_parts(field_of(ep, 'media_path'))[0]))
        for field in ('file_path', 'media_path'):
            if present(data.get(field), field):
                discriminators.append(
                    lambda ep, f=field: paths_equal(field_of(ep, f),
                                                    data.get(field)))
        if wanted_parent:
            discriminators.append(lambda ep: wanted_parent in (
                _path_parts(field_of(ep, 'file_path'))[1],
                _path_parts(field_of(ep, 'media_path'))[1]))
        for field in ('media_source_id', 'item_id'):
            if present(data.get(field), field):
                discriminators.append(
                    lambda ep, f=field: matches(f, field_of(ep, f),
                                                data.get(field)))
        for discriminator in discriminators:
            found = [i for i in indices if discriminator(episodes[i])]
            if len(found) == 1:
                return found[0]
            if found:
                indices = found
        return None

    conclusively_absent = False
    ambiguous = None
    for field in ('media_source_id', 'file_path', 'item_id'):
        wanted = data.get(field)
        if not present(wanted, field):
            continue
        present_everywhere = bool(episodes)
        found = []
        for i, ep in enumerate(episodes):
            value = field_of(ep, field)
            if not present(value, field):
                present_everywhere = False
                continue
            if matches(field, value, wanted):
                found.append(i)
        if len(found) == 1:
            return found[0]
        if len(found) > 1:
            survivor = disambiguate(found)
            if survivor is not None:
                return survivor
            ambiguous = found
            continue
        if field != 'file_path' and present_everywhere:
            conclusively_absent = True
    if ambiguous is not None:
        # Strong identity matched several versions and no
        # discriminator separated them; a weak index/basename
        # candidate outside the subset must not override that.
        return None
    if conclusively_absent:
        return None

    def vetoed(candidate):
        ep = episodes[candidate]
        return any(present(data.get(field), field)
                   and present(field_of(ep, field), field)
                   and not matches(field, field_of(ep, field), data.get(field))
                   for field in ('media_source_id', 'item_id'))

    if any(not isinstance(ep, dict) for ep in episodes):
        # A malformed entry may be the playing episode itself; a
        # same-index/basename sibling must not be mis-marked as the
        # start file (never loadfile'd, progress misattributed).
        # Strong identity matches above already had their chance.
        return None
    candidates = []
    # Plex playback data exposes ``index`` directly; Emby/Jellyfin expose it
    # through ``main_ep_info`` only.
    main_ep_info = data.get('main_ep_info')
    if not isinstance(main_ep_info, dict):
        main_ep_info = {}
    index = data.get('index')
    if index is None:
        index = main_ep_info.get('IndexNumber')
    if identity_key(index) is not None:
        parent = main_ep_info.get('ParentIndexNumber')
        found = [i for i, ep in enumerate(episodes)
                 if identity_key(field_of(ep, 'index')) == identity_key(index)
                 and (parent is None or field_of(ep, 'ParentIndexNumber') is None
                      or identity_key(field_of(ep, 'ParentIndexNumber')) == identity_key(parent))]
        if len(found) == 1:
            candidates.append(found[0])
    basename = data.get('basename')
    if basename:
        found = [i for i, ep in enumerate(episodes)
                 if field_of(ep, 'basename') == basename]
        if len(found) == 1 and found[0] not in candidates:
            candidates.append(found[0])
    for candidate in candidates:
        if not vetoed(candidate):
            return candidate
    return None


def is_pre_start_episode(episodes, ep_index):
    """Whether the episode at ``ep_index`` was inserted before the start file.

    ``playlist_add_mpv`` inserts those episodes reversed at the head of the mpv
    playlist, so the final order still matches ``episodes`` and each one's
    successor here is the next item mpv will play -- except the episode right
    before the start file, whose successor was never loadfile'd (it is already
    playing) and therefore has no ``mpv_cmd`` for the redirect loop to rewrite.
    The redirect guard skips all pre-start episodes rather than only that one:
    earlier ones merely lose redirect pre-resolution, playback is unaffected.
    When the playing episode was not located there is no marker: the playlist
    is appended from its first entry, so nothing precedes the start.
    """
    start_index = next((i for i, ep in enumerate(episodes)
                        if isinstance(ep, dict) and ep.get('is_start_file')), None)
    return start_index is not None and ep_index < start_index


def _normalize_limit(limit, default=10):
    """Episode-count limit: malformed -> default, negative -> 0.

    int(inf) raises OverflowError (uncaught before); a huge int is
    capped so slicing/arithmetic stay sane.
    """
    if isinstance(limit, bool) or not isinstance(limit, int):
        try:
            limit = int(limit)
        except (TypeError, ValueError, OverflowError):
            logger.error(f'playlist: bad limit {limit!r}, using {default}')
            limit = default
    return min(max(limit, 0), 100000)


def _materialize_episodes(raw_episodes):
    """List from any iterable, keeping episodes yielded before a failure.

    A str/bytes/dict is one malformed value, not a list of episodes.
    A BaseException (Ctrl-C) midway keeps the yielded episodes like
    an ordinary failure does, instead of losing them; with nothing
    yielded it propagates, so an interrupt is never swallowed whole.
    """
    if isinstance(raw_episodes, (str, bytes, dict)):
        logger.error(f'playlist: episodes not a list {type(raw_episodes).__name__}')
        return []
    materialized = []
    try:
        for _ep in raw_episodes:
            materialized.append(_ep)
    except BaseException as e:
        if not materialized and not isinstance(e, Exception):
            raise
        logger.error(f'playlist: episodes iterable failed after '
                     f'{len(materialized)} items: {e!r}')
    return materialized


def _version_suffix(ep):
    raw_path = ep.get('file_path') or ep.get('media_path') \
        if isinstance(ep, dict) else None
    path = raw_path.replace('\\', '/').rstrip('/') \
        if isinstance(raw_path, str) else ''
    parent = path.rsplit('/', 2)[-2] if '/' in path else ''
    if parent:
        return parent
    source = ep.get('media_source_id') if isinstance(ep, dict) else None
    return str(source or 'alt')[-6:]


def _disambiguated_keys(episodes, base_keys):
    """Playlist keys with duplicate base keys abolished, IINA-style.

    Players that report only a basename/title cannot tell same-name
    versions apart: keeping the plain key for one version would
    attribute the other's progress to it. Duplicate groups all get
    suffixed keys (which the player never reports, so progress is
    skipped, not swapped); suffixes also avoid every base key, so a
    plain report cannot hit a sibling's suffixed key either.
    """
    counts = {}
    for key in base_keys:
        counts[key] = counts.get(key, 0) + 1
    colliding = {key for key, count in counts.items() if count > 1}
    if colliding:
        logger.warn(f'playlist: duplicate keys {colliding!r}: plain key '
                    'abolished, progress of all versions will be '
                    'skipped, not misattributed')
    reserved = set(counts)
    used = set()
    keys = []
    for ep, base in zip(episodes, base_keys):
        key = base
        if key in used or key in colliding:
            candidate = f'{base} [{_version_suffix(ep)}]'
            n = 2
            while candidate in used or candidate in reserved:
                candidate = f'{base} [{_version_suffix(ep)} #{n}]'
                n += 1
            key = candidate
        used.add(key)
        keys.append(key)
    return keys


def _locate_for_sibling_playlist(episodes, data):
    """Current-episode index for vlc/mpc/pot, or None.

    Exact media_path first (the stream URL the player was started
    with), then the shared identity locate (which disambiguates
    same-basename versions instead of skipping every one of them).
    """
    media_path = data.get('media_path') if isinstance(data, dict) else None
    if isinstance(media_path, str) and media_path:
        found = [i for i, ep in enumerate(episodes)
                 if isinstance(ep, dict) and ep.get('media_path') == media_path]
        if len(found) == 1:
            return found[0]
    return locate_current_index(episodes, data)


def _sibling_append_flags(episodes, data, fallback_indices):
    """Which episodes to append after the playing one (vlc/mpc/pot).

    Located current episode: append everything after it, including
    a same-basename sibling version (previously every same-basename
    episode was skipped as "current"). Not located: keep the old
    basename fallback -- append after the first basename match,
    skipping the other matches, since which of them is playing is
    unknown and appending it would duplicate the current episode.
    """
    cur_index = _locate_for_sibling_playlist(episodes, data)
    if cur_index is not None:
        return [i > cur_index for i in range(len(episodes))]
    if not fallback_indices:
        return [False] * len(episodes)
    first = min(fallback_indices)
    return [i > first and i not in fallback_indices
            for i in range(len(episodes))]


def playlist_add_mpv(mpv: MPV, data, eps_data=None, limit=10):
    playlist_data = {}
    if not mpv:
        logger.error('mpv not found skip playlist_add_mpv')
        return {}
    # Only None means "fetch": an explicit [] is a deliberate empty
    # list (fetch already ran / empty season) and must not re-run
    # the whole network fetch synchronously on this thread.
    raw_episodes = list_episodes(data) if eps_data is None else eps_data
    is_iina = getattr(mpv, 'is_iina', False)
    mount_disk_mode = data['mount_disk_mode']
    # Limit is a count of episodes each side; normalize malformed
    # values instead of slicing with them (limit=-1 used to load all
    # but the last, None/2.5/'2' crashed synchronously, inf raised
    # OverflowError).
    limit = _normalize_limit(limit)
    # Materialize any iterable (a generator used to fail the
    # list/tuple isinstance check and silently drop the whole list).
    raw_episodes = _materialize_episodes(raw_episodes)
    # Locate on the raw list first: if the playing episode itself is
    # the malformed one sanitize drops, locating only the survivors
    # would mis-mark the next episode as the start file (never
    # loadfile'd, silently lost). Knowing the raw position lets the
    # split below keep pre/suffix order without marking anyone.
    raw_cur_index = locate_current_index(raw_episodes, data)
    # Sanitize before key allocation: loop_episodes degrades a bad
    # episode at add time, but a non-dict entry or one missing
    # media_title used to crash key allocation synchronously and drop
    # the whole playlist before any loadfile was sent.
    # A missing/blank title falls back to the basename (the key mpv
    # would report anyway); an entry with neither is skipped alone.
    clean_episodes = []
    clean_raw_indices = []
    seen_ep_ids = set()
    for raw_index, ep in enumerate(raw_episodes):
        if not isinstance(ep, dict):
            logger.error(f'playlist: skip malformed episode {ep!r}')
            continue
        # ep dicts may be reused across sessions: ALL per-session
        # state must not survive into this one -- redirect pending
        # (old entry ids restart and could collide), start marker,
        # loadfile command/final/uncertain flags -- including on an
        # episode sanitize is about to drop, whose stale marker
        # otherwise outlives the session.
        for _stale in ('_redirect_pending_remove', 'redirect_url',
                       '_mpv_cmd_uncertain', 'is_start_file', 'mpv_cmd',
                       '_mpv_cmd_final'):
            ep.pop(_stale, None)
        if id(ep) in seen_ep_ids:
            # Same dict twice: one entry, one loadfile, one key --
            # not a duplicate loadfile with a disambiguated title.
            logger.error('playlist: skip duplicate episode dict')
            continue
        seen_ep_ids.add(id(ep))
        if not isinstance(ep.get('basename'), str):
            ep['basename'] = ep['media_title'] \
                if isinstance(ep.get('media_title'), str) else ''
        if not (isinstance(ep.get('media_title'), str)
                and ep['media_title'].strip()):
            if isinstance(ep.get('basename'), str) and ep['basename'].strip():
                ep['media_title'] = ep['basename']
            else:
                logger.error(f'playlist: skip episode without title/basename {ep!r}')
                continue
        if is_iina and mount_disk_mode and not (
                isinstance(ep.get('basename'), str) and ep['basename'].strip()):
            ep['basename'] = ep['media_title']
        clean_episodes.append(ep)
        clean_raw_indices.append(raw_index)
    episodes = clean_episodes
    if not episodes:
        logger.error('playlist: no usable episodes')
        return {}
    # 检查是否是新版loadfile命令
    # https://github.com/mpv-player/mpv/commit/c678033
    new_loadfile_cmd = False
    if not is_iina:
        # Unknown capability assumes new, like the deliberate
        # timeout case: assuming old silently drops every pre
        # episode (insert unsupported). Only positive evidence of
        # old mpv keeps the old path: command-list unavailable
        # (property unavailable -> None) or a well-formed list whose
        # loadfile has no index arg. An MPVError/malformed reply is
        # not that evidence -- mpv >= 0.38 (2024) supports insert-at,
        # and a genuinely old mpv rejecting new-style loadfile does
        # so per-episode with a logged error, not a silent drop.
        try:
            command_list = mpv.command('get_property', 'command-list', timeout=5)
        except Exception as e:
            logger.warn(f'playlist: command-list failed ({e!r}), assuming '
                        'new loadfile command')
            new_loadfile_cmd = True
        else:
            if command_list is None:
                pass  # property unavailable: genuinely old mpv
            elif not isinstance(command_list, (list, tuple)):
                logger.warn('playlist: command-list malformed, assuming '
                            'new loadfile command')
                new_loadfile_cmd = True
            else:
                loadfile = next((c for c in command_list
                                 if isinstance(c, dict)
                                 and c.get('name') == 'loadfile'), None)
                if loadfile is None or not isinstance(loadfile.get('args'),
                                                      (list, tuple)):
                    logger.warn('playlist: command-list has no usable '
                                'loadfile entry, assuming new loadfile')
                    new_loadfile_cmd = True
                else:
                    new_loadfile_cmd = any(
                        isinstance(a, dict) and a.get('name') == 'index'
                        for a in loadfile['args'])

    gui_without_confirm = data.get('gui_without_confirm')

    def make_chapters(ep, basename):
        """Intro chapters file for one episode, '' when unavailable.

        Writing the file is optional garnish: a failure (permissions,
        disk full) must degrade to playing without chapters, not kill
        the adding thread and drop every remaining episode.
        """
        try:
            # Same-basename versions must not overwrite each other's
            # chapters file before playback reaches them.
            identity = '|'.join(str(ep.get(field) or '') for field in
                                ('file_path', 'media_path',
                                 'media_source_id', 'item_id'))
            suffix = hashlib.sha1(identity.encode('utf-8')).hexdigest()[:8]
            return mpv_intro_chapters_maker(
                start=ep['intro_start'], end=ep['intro_end'],
                file_name=f'{basename}-{suffix}')
        except Exception as e:
            logger.error(f'playlist intro chapters failed, play without: {basename=} {e}')
            return ''

    def add_episode(ep, insert=False):
        """Add one episode; returns 'ok' or 'break' (insert unsupported).

        Raises on failure -- loop_episodes decides per episode whether
        to skip it or stop altogether.
        """
        basename = ep.get('basename') or ep.get('media_title') or ''
        media_title = ep['media_title']
        # 用定位阶段写入的标记，而不是 basename：多版本时 basename 可能不同。
        if ep.get('is_start_file'):
            if ep.get('intro_end'):
                chap_path = make_chapters(ep, basename)
                if chap_path:
                    mpv.command('set_property', 'chapters-file', chap_path, timeout=5)
            return 'ok'
        if is_iina:
            return 'ok'

        sub_file = ep.get('sub_file')
        main_ep_sub = data.get('sub_file', '')
        rotate_sub = bool(sub_file and main_ep_sub and not getattr(mpv, 'is_mpvnet', False))
        chap_path = make_chapters(ep, basename) if ep.get('intro_end') else ''

        # 新版 loadfile 接受字典形式的 options，标题里有逗号/引号也不会被拆坏。
        # sub-files-append 需要重复键，字典无法表达，退回字符串。
        if new_loadfile_cmd and not rotate_sub:
            options = {'force-media-title': media_title,
                       'osd-playing-msg': media_title,
                       'start': '0'}
            if sub_file:
                options['sub-file'] = sub_file
            if chap_path:
                options['chapters-file'] = chap_path
            if audio_inner_idx := ep.get('audio_inner_idx'):
                options['aid'] = str(audio_inner_idx)
            if ep.get('sub_none'):
                options['sid'] = 'no'
            elif sub_inner_idx := ep.get('sub_inner_idx'):
                options['sid'] = str(sub_inner_idx)
        else:
            # 字符串 options 里每个值都加引号并转义反斜杠/引号：
            # 消歧后缀来自父目录名，目录名含 "（Linux/macOS 合法）或
            # 标题/路径含逗号时，未转义会把选项串拆坏、标题错位。
            def _q(value):
                # Control characters (a newline in a title/path) have no
                # known-safe spelling in mpv's string options parser --
                # unverified against a real old mpv -- so flatten them
                # to spaces instead of emitting a bare newline that
                # could split the option string.
                text = ''.join(ch if ch >= ' ' and ch != '\x7f' else ' '
                               for ch in str(value))
                return '"' + text.replace('\\', '\\\\').replace('"', '\\"') + '"'

            if rotate_sub:
                sub_cmd = f',sub-files-remove={_q(main_ep_sub)}' \
                          f',sub-files-append={_q(main_ep_sub)}' \
                          f',sub-files-append={_q(sub_file)}'
            else:
                sub_cmd = f',sub-file={_q(sub_file)}' if sub_file else ''
            chap_cmd = f',chapters-file={_q(chap_path)}' if chap_path else ''
            options = (f'force-media-title={_q(media_title)}'
                       f',osd-playing-msg={_q(media_title)},start=0{sub_cmd}{chap_cmd}')
            if audio_inner_idx := ep.get('audio_inner_idx'):
                options += f',aid={audio_inner_idx}'
            if ep.get('sub_none'):
                options += ',sid=no'
            elif sub_inner_idx := ep.get('sub_inner_idx'):
                options += f',sid={sub_inner_idx}'

        if insert:
            mpv_cmd = ['loadfile', ep['media_path'], 'insert-at', '0', options]
        else:
            mpv_cmd = ['loadfile', ep['media_path'], 'append', '-1', options]
            if gui_without_confirm:
                mpv_cmd[1] = os.path.join(configs.cache_path, ep['fake_name'])
        logger.debug(options)
        if not new_loadfile_cmd:
            del mpv_cmd[-2]
            if insert:
                logger.info('playlist insert disabled, require mpv version >= 0.38')
                return 'break'
        try:
            # Bounded: append/insert-at replies are local IPC, not
            # media loading; 120s per episode stalls the adding
            # thread (and redirect deferral) behind a hung mpv.
            mpv.command(*mpv_cmd, timeout=10)
        except TimeoutError:
            # The loadfile may have landed (reply lost, not command):
            # record the command as uncertain so loop_episodes keeps
            # adding the rest instead of treating mpv as gone. The
            # redirect loop consumes the flag by validating the real
            # playlist snapshot before rewriting (see _apply_redirect)
            # and clearing it on finalize/abandon.
            ep['mpv_cmd'] = mpv_cmd
            ep['_mpv_cmd_uncertain'] = True
            raise
        ep['mpv_cmd'] = mpv_cmd
        return 'ok'


    def loop_episodes(eps, insert=False):
        for ep in eps:
            try:
                if add_episode(ep, insert) == 'break':
                    break
            except TimeoutError:
                # TimeoutError is an OSError subclass but not a death
                # certificate: the command may have landed and mpv
                # may merely be busy. Skip/retry nothing for this ep
                # (re-adding could duplicate it) and keep adding the
                # rest; a truly dead connection fails the next ep
                # with BrokenPipeError and stops there.
                logger.error(f'playlist add episode timed out, continuing: '
                             f"{ep.get('basename')!r}")
                continue
            except OSError:
                # mpv is gone; every further episode would fail the same
                # way. (BrokenPipeError from a dead connection included.)
                logger.error('mpv exit: by playlist_add_mpv: except OSError')
                return {}
            except Exception as e:
                # One bad episode -- a rejected loadfile (old mpv refusing
                # the string options), a rejected chapters-file, malformed
                # episode data -- must not silently drop the rest of the
                # playlist. Previously only the loadfile command itself
                # was guarded; everything around it killed the thread.
                logger.error(f'playlist add episode failed, skip episode: '
                             f"{ep.get('basename')!r} {e!r}")
                continue

    # 多版本时 basename 可能与起播版本不同，先按 media_source_id/路径/item_id
    # 定位，再退回 index/basename。定位失败时不要猜第一集：标记错集会把真正
    # 的一集从列表里删掉。定位在 sanitize 前的 raw 列表上做（见上）：
    # 起播集被过滤时 start_index=None（谁都不标记、照常 loadfile），
    # cur_index 是 raw 位置在 clean 列表中的分界，pre/suffix 顺序不变。
    if raw_cur_index is None:
        logger.warn('playlist: current episode not found, keep the list from the first episode')
        start_index = None
        cur_index = 0
    elif raw_cur_index in clean_raw_indices:
        start_index = clean_raw_indices.index(raw_cur_index)
        cur_index = start_index
    else:
        logger.error('playlist: current episode was malformed and skipped; '
                     'its progress will not be tracked, adding the rest unmarked')
        start_index = None
        cur_index = sum(1 for i in clean_raw_indices if i < raw_cur_index)

    # playlist_data 以 mpv 回报的 media-title（IINA 读盘模式为 basename）为键。
    # 多版本同 basename 不同目录时标题相同，直接作键会互相覆盖：起播标记随
    # 条目一起丢、进度串到另一个版本。冲突时给后到者加版本后缀消歧，并同步
    # 改它的 media_title，loop_episodes 的 force-media-title 才会与键一致。
    # 起播集已经在播、标题改不了，所以优先保留它的原标题，其余版本让路。
    # IINA 限制：loop_episodes 对 IINA 不发 loadfile（非读盘靠 IINA 自己连播，
    # 读盘回报 basename），消歧后的后缀键没有任何途径让 IINA 回报。更关键
    # 的是：兄弟版本若真的在 IINA 里播起来（手动切换、文件夹连播），回报的
    # 仍是 plain title/basename。若起播版保留 plain 键，兄弟版进度会命中它
    # 并覆盖起播版的真实进度——那是串版本，不是跳过。所以 IINA 同名冲突
    # 时 plain 键整体废弃、冲突组全部加后缀：两版进度都跳过，真正 safe
    # degrade。不要为了让键能命中而给任何一版保留 plain 键。
    # 消歧后缀键还必须避开所有集的 base key：后缀键 "T [x]" 若恰等于
    # 另一集的 plain 标题，那集在 IINA 播时回报 plain "T [x]" 就会命中
    # 兄弟版的后缀键，照样串版本。所以 IINA 时全部 base key 预占，
    # 后缀只能落在没人会回报的名字上。非 IINA 靠 force-media-title
    # 同步改名，后缀键就是回报键，无此问题。
    # 局限（未真机验证）：同名判定是精确字符串相等；若 IINA 回报标题
    # 时做大小写/空白归一化，仅差大小写/空白的标题仍可能相撞。
    for _ep in episodes:
        _ep.pop('is_start_file', None)
        _ep.pop('mpv_cmd', None)
        _ep.pop('_mpv_cmd_final', None)
        _ep.pop('_redirect_pending_remove', None)
        _ep.pop('redirect_url', None)
        # ep dict 可能被复用：media_title 若不是上次分配的键，说明外部更新
        # 了标题，基标题要跟着刷新；若正是上次的键（可能带消歧后缀），
        # 保留原基标题，避免后缀越叠越长。
        if _ep['media_title'] != _ep.get('_media_title_key'):
            _ep['_media_title_base'] = _ep['media_title']

    def _base_key(_ep):
        return _ep['basename'] if is_iina and mount_disk_mode else _ep['_media_title_base']

    def _version_suffix(_ep):
        _raw_path = _ep.get('file_path') or _ep.get('media_path')
        path = _raw_path.replace('\\', '/').rstrip('/') if isinstance(_raw_path, str) else ''
        parent = path.rsplit('/', 2)[-2] if '/' in path else ''
        return parent or str(_ep.get('media_source_id') or 'alt')[-6:]

    _base_counts = {}
    for _ep in episodes:
        _base_counts[_base_key(_ep)] = _base_counts.get(_base_key(_ep), 0) + 1
    _iina_colliding = {_k for _k, _n in _base_counts.items() if _n > 1} if is_iina else set()
    if _iina_colliding:
        logger.warn(f'playlist: IINA same-title versions {_iina_colliding!r}: '
                    'plain key abolished, progress of all versions will be skipped, not misattributed')
    _unique_keys = {}
    _used_keys = set()
    _reserved_base_keys = set(_base_counts) if is_iina else set()
    _assign_order = sorted(range(len(episodes)), key=lambda i: i != start_index)
    for _index in _assign_order:
        _ep = episodes[_index]
        _key = _base_key(_ep)
        if _key in _used_keys or _key in _iina_colliding:
            _candidate = f'{_key} [{_version_suffix(_ep)}]'
            _n = 2
            while _candidate in _used_keys or _candidate in _reserved_base_keys:
                _candidate = f'{_key} [{_version_suffix(_ep)} #{_n}]'
                _n += 1
            logger.warn(f'playlist: duplicate title disambiguated: {_key!r} -> {_candidate!r}')
            _key = _candidate
        _used_keys.add(_key)
        _unique_keys[_index] = _key

    for _index, _ep in enumerate(episodes):
        _key = _unique_keys[_index]
        playlist_data[_key] = _ep
        _ep['_media_title_key'] = _key
        if not (is_iina and mount_disk_mode):
            _ep['media_title'] = _key
        if _index == start_index:
            _ep['is_start_file'] = True
    pre_index = max(0, cur_index - limit)
    pre_list = episodes[pre_index:cur_index]
    suf_list = episodes[cur_index:cur_index + limit]

    def adding_thread():
        try:
            if configs.raw.getboolean('dev', 'mpv_ipc_playlist_data', fallback=False):
                try:
                    mpv.command('script-message', 'etlp-playlist-data',
                                json.dumps(playlist_data, ensure_ascii=False), timeout=5)
                except Exception as e:
                    # Optional lua payload: unserializable episode data
                    # (TypeError) or a rejected script-message must not
                    # abort adding the playlist itself.
                    logger.error(f'playlist: etlp-playlist-data failed, adding anyway: {e!r}')
            try:
                # 太早添加可能会导致播放第一个文件，而不是命令行指定文件。#193
                # 但暂停起播时 time-pos 可能长时间不变：超时后照样添加
                # （文件早已加载），而不是让 adding 线程和 redirect 无限等。
                # bind 阶段的 MPVError（observe 被拒）同等降级；OSError
                # 说明 mpv 已退出，继续添加无意义，交给外层退出。
                mpv.wait_for_property('time-pos', timeout=30)
            except TimeoutError:
                logger.warn('playlist: time-pos did not change in 30s (paused?), adding anyway')
            except MPVError as e:
                logger.warn(f'playlist: wait time-pos failed ({e}), adding anyway')
            # Thread construction/start can fail under resource
            # pressure. Run that side synchronously instead: exiting
            # here would set _mpv_cmd_final on every episode while
            # the other side is still loadfile-ing, etlp-playlist-done
            # would never be sent, and redirect would permanently
            # skip not-yet-added episodes. adding_thread only exits
            # (and sets final flags) after both sides really finish.
            started = []

            def run_side(eps, insert=False):
                try:
                    thread = threading.Thread(
                        target=loop_episodes, args=(eps, insert))
                    thread.start()
                except Exception as e:
                    logger.error(f'playlist: adding thread failed to '
                                 f'start ({e!r}), adding synchronously')
                    loop_episodes(eps, insert)
                else:
                    started.append(thread)

            pending = None
            for _eps, _insert in ((suf_list, False),
                                  (reversed(pre_list), True)):
                try:
                    run_side(_eps, _insert)
                except BaseException as e:
                    if pending is None:
                        pending = e
            for thread in started:
                try:
                    thread.join()
                except BaseException as e:
                    if pending is None:
                        pending = e
            if pending is not None:
                raise pending
            mpv.command('script-message', 'etlp-playlist-done', timeout=5)
        except (OSError, MPVError):
            logger.info('mpv adding_thread OSError/MPVError found, exit')
        finally:
            # mpv_cmd 的赋值到此为止：redirect 循环据此区分"下一集还没
            # loadfile 完（延后重试）"与"永远不会有 mpv_cmd（跳过）"。
            for _ep in episodes:
                _ep['_mpv_cmd_final'] = True

    try:
        threading.Thread(target=adding_thread, daemon=True).start()
    except Exception as e:
        # Same sync fallback as the inner sides: playlist_data must
        # still be returned and _mpv_cmd_final must still be set
        # (adding_thread's finally), not lost with the RuntimeError.
        logger.error(f'playlist: adding thread failed to start ({e!r}), '
                     'adding synchronously')
        try:
            adding_thread()
        except Exception as sync_error:
            logger.error(f'playlist: synchronous adding failed: '
                         f'{sync_error!r}')
    # loop_episodes -> ep['mpv_cmd'] = mpv_cmd 貌似没被多线程运行影响
    return playlist_data


def stop_sec_mpv(mpv: MPV, stop_sec_only=True, **_):
    if not mpv:
        logger.error('mpv not found, skip stop_sec_mpv')
        return None if stop_sec_only else {}
    stop_sec = None
    name_stop_sec_dict = {}
    name_total_sec_dict = {}

    chapters_dict = {}
    chapter_skipped = []
    intro_settings = configs.ini_str_split('dev', 'skip_intro', fallback='') or [None] * 6
    dura_start, dura_end, jitter_sec, limit_start, limit_end, *intro_titles = intro_settings
    # Parse the skip-intro settings once: malformed values disable
    # chapter skipping instead of ending progress tracking on the
    # first poll that reaches the conversion.
    intro_conf = None
    if dura_start:
        try:
            intro_conf = (int(dura_start), int(dura_end), int(jitter_sec),
                          int(limit_start) / 100, int(limit_end) / 100,
                          [str(_).lower() for _ in intro_titles if _])
        except (TypeError, ValueError, OverflowError) as e:
            logger.error(f'skip_intro settings malformed, chapter skip '
                         f'disabled: {e!r}')

    def _valid_sec(value):
        return (isinstance(value, (int, float))
                and not isinstance(value, bool)
                and math.isfinite(value) and value >= 0)

    def chapters_info_gen(_event_data):
        # Guarded: a timeout/MPVError here used to raise into the
        # event handler, and a None media-title lost total_sec (and
        # raised TypeError on the .strm check).
        try:
            chapters_dict.clear()
            # 顺便获取判断 strm 是否播放完成所需的 total_sec 数据。
            # 若视频秒加载，会没这个事件，导致首集数据获取失败，不过 strm 一般没这么快加载，先不管。
            total_sec = mpv.command('get_property', 'duration', timeout=5)
            if not _valid_sec(total_sec) or not total_sec:
                return
            _t = mpv.command('get_property', 'media-title', timeout=5)
            if not isinstance(_t, str) or not _t:
                logger.error(f'chapters_info_gen: bad media-title {_t!r}, '
                             'total_sec not recorded')
                return
            name_total_sec_dict[_t] = total_sec
            if '.strm' in _t:
                logger.info(f'mpv: get strm file {total_sec=}')
        except Exception as e:
            logger.error(f'chapters_info_gen failed, continuing: {e!r}')

    _safe_on_event(mpv, 'file-loaded', chapters_info_gen)

    def _player_dead():
        is_alive = getattr(mpv, 'is_alive', None)
        if not callable(is_alive):
            return False
        try:
            return not is_alive()
        except Exception:
            return False

    def _finish():
        result = int(stop_sec) if _valid_sec(stop_sec) and stop_sec else None
        logger.info(f'mpv exit, return stop sec, stop_sec={result}')
        return result if stop_sec_only else (name_stop_sec_dict,
                                              name_total_sec_dict)

    # A bounded timeout / transient MPVError is not player death:
    # one 10s time-pos timeout on a busy mpv used to end tracking
    # (and prefetch) permanently. Retry a bounded number of
    # consecutive core-poll failures; real death (connection
    # closed/BrokenPipe/EOF/quit -> OSError, or is_alive() False)
    # still exits immediately.
    transient_failures = 0
    max_transient_failures = 10
    while True:
        try:
            media_title = mpv.command('get_property', 'media-title', timeout=10)
            tmp_sec = mpv.command('get_property', 'time-pos', timeout=10)
            # Re-check the title: an episode switch between the two
            # reads would attribute the old episode's time-pos to
            # the new title (or vice versa).
            title_again = mpv.command('get_property', 'media-title', timeout=10)
        except (TimeoutError, MPVError) as e:
            transient_failures += 1
            if _player_dead() or transient_failures > max_transient_failures:
                logger.info(f'mpv poll failed {transient_failures}x '
                            f'({e!r}), giving up tracking')
                return _finish()
            logger.info(f'mpv poll transient failure '
                        f'{transient_failures}/{max_transient_failures} '
                        f'({e!r}), retrying')
            time.sleep(0.5)
            continue
        except Exception as e:
            # OSError family (BrokenPipe/ConnectionReset/EOF) and
            # anything unexpected: the player is gone or tracking
            # cannot continue safely.
            logger.info(f'mpv poll ended: {e!r}')
            return _finish()
        transient_failures = 0
        if title_again != media_title:
            time.sleep(0.5)
            continue
        if not isinstance(media_title, str) or not media_title:
            time.sleep(0.5)
            continue
        if not _valid_sec(tmp_sec) or not tmp_sec:
            # None/0: not started yet. nan/inf/negative/non-numeric:
            # malformed -- never recorded, so int(stop_sec) at exit
            # cannot raise and lose the last good progress.
            if tmp_sec:
                logger.error(f'mpv poll: bad time-pos {tmp_sec!r}, ignored')
            print('.', end='')
            time.sleep(0.5)
            continue
        stop_sec = tmp_sec
        if not stop_sec_only:
            name_stop_sec_dict[media_title] = tmp_sec
            prefetch_data['stop_sec_dict'][media_title] = tmp_sec
        if intro_conf is not None:
            # Chapter garnish is isolated: its timeout/MPVError/
            # malformed data degrades this poll's skipping, never
            # the progress tracking above.
            try:
                _skip_intro_chapter(mpv, media_title, intro_conf,
                                    chapters_dict, chapter_skipped)
            except Exception as e:
                logger.error(f'skip intro chapter failed, continuing: {e!r}')
        time.sleep(0.5)


def _skip_intro_chapter(mpv, media_title, intro_conf, chapters_dict,
                        chapter_skipped):
    dura_start, dura_end, jitter_sec, limit_start, limit_end, intro_titles = intro_conf
    chapters_raw = mpv.command('get_property', 'chapter-list', timeout=10)
    chapter_index = mpv.command('get_property', 'chapter', timeout=10)
    chapter_unique = f'{media_title}-{chapter_index}'
    if not chapters_dict and isinstance(chapters_raw, (list, tuple)) and chapters_raw:
        hint_only = 'hint_only' in intro_titles
        duration = mpv.command('get_property', 'duration', timeout=10)
        if not (isinstance(duration, (int, float))
                and not isinstance(duration, bool)
                and math.isfinite(duration) and duration > 0):
            duration = 36000
        built = {}
        for i, c in enumerate(chapters_raw):
            if not isinstance(c, dict):
                continue
            start = c.get('time')
            if not (isinstance(start, (int, float))
                    and not isinstance(start, bool)
                    and math.isfinite(start)):
                continue
            if i == len(chapters_raw) - 1:
                end = duration
            else:
                next_chapter = chapters_raw[i + 1]
                end = next_chapter.get('time') \
                    if isinstance(next_chapter, dict) else None
                if not (isinstance(end, (int, float))
                        and not isinstance(end, bool)
                        and math.isfinite(end)):
                    continue
            c = dict(c, end=end, hint_only=hint_only)
            if (limit_start < end < 0.5) or (0.5 < start and end < limit_end):
                continue
            dura_sec = dura_start if start < 0.5 else dura_end
            title = c.get('title')
            if abs(end - start - dura_sec) < jitter_sec or (
                    isinstance(title, str) and title.lower() in intro_titles):
                built[f'{media_title}-{i}'] = c
        if int(duration) > 3600:
            built = {'_is_movie': False}
        chapters_dict.update(built)
    if chapter_unique in chapters_dict and chapter_unique not in chapter_skipped:
        msg_style = r'${osd-ass-cc/0}{\an3}${osd-ass-cc/1}'
        title_log = f'chapter={chapters_dict[chapter_unique].get("title")}, {media_title=}'
        if chapters_dict[chapter_unique].get('hint_only'):
            chapter_skipped.append(chapter_unique)
            mpv.command('expand-properties', 'show-text', msg_style + 'Intro Chapter Found', 1500, timeout=5)
            logger.info(f'intro found, show hint message, {title_log}')
        else:
            mpv.command('expand-properties', 'show-text', msg_style +
                        'Skip Intro: Jumped to next chapter', 1500, timeout=5)
            # Mark before 'add chapter': if it times out but landed,
            # retrying next poll would skip another chapter.
            chapter_skipped.append(chapter_unique)
            mpv.command('add', 'chapter', 1, timeout=5)
            logger.info(f'intro found, go to next chapter, {title_log}')


def vlc_player_start(cmd: list, start_sec=None, sub_file=None, get_stop_sec=True, mount_disk_mode=None, **_):
    is_nt = True if os.name == 'nt' else False
    port = get_pipe_or_port_str()
    if mount_disk_mode:
        if os.path.splitext(cmd[1])[1]:
            cmd[1] = f'file:///{cmd[1]}'
        else:
            cmd[1] = f'bluray:///{cmd[1]}'
        # base_name = os.path.basename(cmd[1])
        # media_title = base_name
    cmd = [cmd[0], '-I', 'qt', '--extraintf', 'http', '--http-host', '127.0.0.1',
           '--http-port', port, '--http-password', 'embyToLocalPlayer',
           '--one-instance', '--playlist-enqueue',
           # '--extraintf', 'rc', '--rc-quiet', '--rc-host', f'127.0.0.1:{port}'
           ] + cmd[1:]
    if not is_nt or not configs.raw.getboolean('dev', 'one_instance_mode', fallback=True):
        cmd.remove('--one-instance')
        cmd.remove('--playlist-enqueue')
    if sub_file:
        srt = save_sub_file(url=sub_file)
        cmd.append(f':sub-file={srt}')  # vlc不支持http字幕
    if start_sec is not None:
        cmd += [f':start-time={start_sec}']

    # -- 开头是全局选项，会覆盖下一集标题，换成 : 却不生效，原因未知。故放弃添加标题。
    # cmd.append(f':input-title-format={media_title}')
    # cmd.append(f':video-title={media_title}')

    cmd += ['--play-and-exit']
    if configs.fullscreen:
        cmd.append('--fullscreen')
    cmd = cmd if is_nt else [i for i in cmd if i not in ('-I', 'qt', '--rc-quiet')]
    logger.info(cmd)
    player = subprocess.Popen(cmd, env=os.environ)
    _safe_activate_window(player.pid)
    if not get_stop_sec:
        return

    vlc = init_player_instance(VLCHttpApi, attempt_budget=1.0, port=port, passwd='embyToLocalPlayer', exe=cmd[0])
    return dict(vlc=vlc, pid=player.pid)


class VLCHttpApi:
    def __init__(self, port, passwd, exe=None):
        passwd = f':{passwd}'
        self.exe = exe
        self.url = f'http://127.0.0.1:{port}/requests/'
        self.headers = dict(Authorization=f'Basic {base64.b64encode(passwd.encode("ascii")).decode()}', )
        # 起播连接的重试由 init_player_instance 的 deadline 统一控制，这里单次尝试即可。
        _test = self.get_status(retry=1)['version']

    def get(self, path='', params=None, silence=False, retry=5):
        params = '?' + '&'.join(f'{k}={v}' for k, v in params.items()) if params else ''
        host = f'{self.url}{path}.json' + params
        return requests_urllib(host=host, headers=self.headers, get_json=True, timeout=0.5, silence=silence,
                               retry=retry)

    def get_status(self, retry=5):
        return self.get('status', retry=retry)

    def command(self, cmd: str, **params):
        _params = dict(command=cmd)
        _params.update(params)
        return self.get(path='status', params=_params)

    def playlist_add(self, path):
        return self.command('in_enqueue', input=path)


def playlist_add_vlc(vlc: VLCHttpApi, data, eps_data=None, limit=5, **_):
    playlist_data = {}
    if not vlc:
        logger.error('vlc not found skip playlist_add')
        return {}
    # Only None means "fetch": explicit [] must not refetch.
    episodes = _materialize_episodes(
        list_episodes(data) if eps_data is None else eps_data)
    episodes = [ep for ep in episodes if isinstance(ep, dict)]
    data_path = data.get('media_path') or ''
    mount_disk_mode = data['mount_disk_mode']
    limit = _normalize_limit(limit, default=5)
    limit = 10 if limit == 5 and mount_disk_mode else limit
    base_keys = [os.path.basename(ep.get('media_path') or '')
                 or ep.get('basename') or '' for ep in episodes]
    keys = _disambiguated_keys(episodes, base_keys)
    fallback = {i for i, key in enumerate(base_keys)
                if key and key in data_path}
    append_flags = _sibling_append_flags(episodes, data, fallback)
    for ep, key, append in zip(episodes, keys, append_flags):
        playlist_data[key] = ep
        if not append or limit <= 0:
            continue
        media_path = ep.get('media_path')
        if not media_path:
            continue
        limit -= 1
        sub_file = ep.get('sub_file')
        if mount_disk_mode or not sub_file:
            add_path = urllib.parse.quote(media_path)
            vlc.playlist_add(path=add_path)
        # api 貌似不能添加字幕
        else:
            if os.name != 'nt':
                # 非 nt 的 vlc 经常不支持 '--one-instance', '--playlist-enqueue'
                # add_path = urllib.parse.quote(media_path)
                # vlc.playlist_add(path=add_path)
                # 目前采用自动连播方案，故含 http_sub 时，禁用播放列表。
                continue
            sub_ext = sub_file.rsplit('.', 1)[-1]
            sub_file = save_sub_file(sub_file, f'{os.path.splitext(ep["basename"])[0]}.{sub_ext}')
            cmd = [vlc.exe, media_path,
                   '--one-instance', '--playlist-enqueue',
                   f':sub-file={sub_file}']
            subprocess.run(cmd)
        # media_title = os.path.basename(ep['file_path']) # 找不到方法添加标题，命令行，api
    return playlist_data


def stop_sec_vlc(vlc: VLCHttpApi, stop_sec_only=True, **_):
    if not vlc:
        logger.error('vlc not found skip stop_sec_vlc')
        return None if stop_sec_only else {}
    stop_sec = None
    name_stop_sec_dict = {}
    name_total_sec_dict = {}
    # rc interface 的 get_tile 会受到视频文件内置的标题影响。若采用 get_length 作为 id，动漫可能无法正常使用,故放弃，
    # 而 http api 的话，又不能设置标题
    while True:
        try:
            stat = vlc.get('status', silence=True)
            tmp_sec = stat['time']
            total_sec = stat['length']
            file_name = stat['information']['category']['meta']['filename']
            if tmp_sec:
                stop_sec = tmp_sec
                if not stop_sec_only:
                    key = os.path.basename(file_name)
                    name_stop_sec_dict[key] = stop_sec
                    name_total_sec_dict[key] = total_sec
                    prefetch_data['stop_sec_dict'][file_name] = tmp_sec
                time.sleep(0.3)
        except Exception:
            logger.info(f'vlc stop, {stop_sec=}')
            return stop_sec if stop_sec_only else (name_stop_sec_dict, name_total_sec_dict)
        time.sleep(0.2)


def mpc_player_start(cmd, start_sec=None, sub_file=None, media_title=None, get_stop_sec=True, **_):
    port = get_pipe_or_port_str()
    if sub_file:
        cmd += ['/sub', f'"{sub_file}"']
    if start_sec is not None:
        cmd += ['/start', f'"{int(start_sec * 1000)}"']
    if media_title:
        pass
    cmd[1] = f'"{cmd[1]}"'
    if configs.fullscreen:
        cmd.append('/fullscreen')
    cmd += ['/play', '/close']
    cmd += ['/webport', port]
    logger.info(cmd)
    player = subprocess.Popen(cmd)
    _safe_activate_window(player.pid)
    if not get_stop_sec:
        return

    mpc = init_player_instance(MPCHttpApi, attempt_budget=5.5, port=port, pid=player.pid)
    return dict(mpc=mpc, mpc_path=cmd[0])


class MPCHTMLParser(HTMLParser):
    id_value_dict = {}
    _id = None

    def handle_starttag(self, tag: str, attrs: list):
        if attrs and attrs[0][0] == 'id':
            self._id = attrs[0][1]

    def handle_data(self, data):
        if self._id is not None:
            data = int(data) if data.isdigit() else data.strip()
            self.id_value_dict[self._id] = data
            self._id = None


class MPCHttpApi:
    # 等 MPC web 接口起来的预算（仅构造期）。与 init_player_instance 的
    # 慢尝试重试门槛配合：第一次等满 5s 失败后，剩余预算够再等一次。
    _START_WAIT = 5.0

    def __init__(self, port, pid=None):
        from utils.windows_tool import process_is_running_by_pid_window_exist
        self.url = f'http://localhost:{port}/variables.html'
        self.parser = MPCHTMLParser()
        self.pid = pid
        self.is_running = lambda: process_is_running_by_pid_window_exist(pid)
        _test = self.get('version', _wait_for_start=bool(pid))

    def _parse(self, context):
        # 解析器字典是类属性共享的，清掉旧值避免读到上一轮/上一实例的数据。
        self.parser.id_value_dict = {}
        self.parser.feed(context)
        return self.parser.id_value_dict

    @staticmethod
    def _extract(data, key, return_list):
        if isinstance(key, str):
            return data[key]
        elif return_list:
            return [data[k] for k in key]
        else:
            return {k: data[k] for k in key}

    def get(self, key, timeout=0.5, return_list=False, retry=3, _wait_for_start=False):
        # key: str -> value
        # key: iterable object -> value dict
        if not _wait_for_start:
            context = requests_urllib(self.url, decode=True, timeout=timeout, retry=retry)
            return self._extract(self._parse(context), key, return_list)
        # 只在构造期等 web 接口起来，预算有界；播放中的每次 get()
        # 不再重复这段等待，MPC 退出后立即报错让上层收尾。接口已起但
        # 页面缺字段（半初始化页面）同样算"还没好"，继续等而不是
        # KeyError 崩掉构造、靠外层 init 重试拖满预算。
        deadline = time.monotonic() + self._START_WAIT
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError('MPCHttpApi Connection timeout') from None
            try:
                # 单次请求超时也不越过 deadline。
                context = requests_urllib(self.url, decode=True,
                                          timeout=min(1, remaining), retry=1, silence=True)
                return self._extract(self._parse(context), key, return_list)
            except Exception:
                if not self.is_running():
                    raise ConnectionAbortedError('mpc is not running') from None
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError('MPCHttpApi Connection timeout') from None
                print('.', end='')
                # 睡满剩余预算后循环顶部直接抛错，不再多发一次请求。
                time.sleep(min(0.5, remaining))


def playlist_add_mpc(mpc_path, data, eps_data=None, limit=4, **_):
    playlist_data = {}
    if not mpc_path:
        logger.error('mpc_path not found skip playlist_add_mpv')
        return {}
    # Only None means "fetch": explicit [] must not refetch.
    episodes = _materialize_episodes(
        list_episodes(data) if eps_data is None else eps_data)
    episodes = [ep for ep in episodes if isinstance(ep, dict)]
    eps_list = []
    mount_disk_mode = data['mount_disk_mode']
    limit = _normalize_limit(limit, default=4)
    limit = 10 if limit == 4 and mount_disk_mode else limit
    base_keys = [os.path.basename(ep.get('media_path') or '')
                 or ep.get('basename') or '' for ep in episodes]
    keys = _disambiguated_keys(episodes, base_keys)
    fallback = {i for i, ep in enumerate(episodes)
                if ep.get('basename') and ep.get('basename') == data.get('basename')}
    append_flags = _sibling_append_flags(episodes, data, fallback)
    for ep, key, append in zip(episodes, keys, append_flags):
        playlist_data[key] = ep
        if not append or limit <= 0:
            continue
        if not ep.get('media_path'):
            continue
        limit -= 1
        sub_file = ep.get('sub_file')
        add_list = ['/add', ep['media_path'], '/sub', f'"{sub_file}"'] if sub_file else ['/add', ep['media_path']]
        if mount_disk_mode:
            eps_list += add_list
        else:
            # 若一次性添加会导致字幕有问题
            cmd = [mpc_path, *add_list]
            subprocess.run(cmd)
    if eps_list:
        cmd = [mpc_path, *eps_list]
        subprocess.run(cmd)
    return playlist_data


def stop_sec_mpc(mpc: MPCHttpApi, stop_sec_only=True, **_):
    if not mpc:
        logger.error('mpc not found skip stop_sec_mpc')
        return None if stop_sec_only else {}
    stop_stack = [None, None]
    path_stack = [None, None]
    total_stack = [None, None]
    name_stop_sec_dict = {}
    name_total_sec_dict = {}
    while True:
        try:
            state, position, media_path, duration = mpc.get(['state', 'position', 'filepath', 'duration'],
                                                            return_list=True)
            if state == '-1':
                time.sleep(0.3)
                continue
            stop_sec = position // 1000
            total_sec = duration // 1000
            stop = stop_stack.pop(0)
            stop_stack.append(stop_sec)
            path = path_stack.pop(0)
            path_stack.append(media_path)
            total = total_stack.pop(0)
            total_stack.append(total_sec)
            if not stop_sec_only and path:
                # emby 播放多版本时，PlaybackInfo 返回的数据里，不同版本 DirectStreamUrl 的 itemid 都一样（理应不同）。
                # 所以用 basename 去除 itemid 来保证数据准确性。
                key = os.path.basename(path)
                name_stop_sec_dict[key] = stop
                name_total_sec_dict[key] = total
                prefetch_data['stop_sec_dict'][key] = stop
        except Exception:
            logger.info('mpc stop', stop_stack[-2], stop_stack)
            # 播放器关闭时，webui 可能返回 0
            name_stop_sec_dict = {k: v for k, v in name_stop_sec_dict.items() if k is not None}
            return stop_stack[-2] if stop_sec_only else (name_stop_sec_dict, name_total_sec_dict)
        time.sleep(0.5)


def pot_player_start(cmd: list, start_sec=None, sub_file=None, media_title=None, get_stop_sec=True, **_):
    if sub_file:
        if 'Plex-Token' in sub_file or '.sup' in sub_file:
            sub_name = 'pot sub.srt'
            if '.sup' in sub_file:
                sub_name = sub_name.replace('srt', 'sup')
                logger.info('Pot not support http sup, downloading, or may enable disk mode')
            sub_file = save_sub_file(sub_file, name=sub_name)
        cmd.append(f'/sub={sub_file}')
    if start_sec is not None:
        format_time = time.strftime('%H:%M:%S', time.gmtime(int(start_sec)))
        cmd += [f'/seek={format_time}']
    if media_title:
        cmd += [f'/title={media_title}']
    if pot_conf := configs.raw.get('dev', 'pot_conf', fallback=''):
        cmd += [f'config={pot_conf.strip()}']

    logger.info(cmd)
    player = subprocess.Popen(cmd)
    _safe_activate_window(player.pid, sleep=0)
    if not get_stop_sec:
        return

    return dict(pid=player.pid, player_path=cmd[0])


def playlist_add_pot(pid, player_path, data, eps_data=None, limit=5, **_):
    mix_s0 = configs.raw.getboolean('playlist', 'mix_s0', fallback=False)
    playlist_data = {}
    if not player_path:
        logger.error('player_path not found skip playlist_add_pot')
        return {}
    # Only None means "fetch": explicit [] must not refetch.
    episodes = _materialize_episodes(
        list_episodes(data) if eps_data is None else eps_data)
    episodes = [ep for ep in episodes if isinstance(ep, dict)]
    mount_disk_mode = data['mount_disk_mode']
    limit = _normalize_limit(limit, default=5)
    limit = 12 if limit == 5 and mount_disk_mode and mix_s0 else limit
    is_http_sub = bool(data.get('sub_file'))
    is_http_sub and logger.info('disable playlist cuz is_http_sub')
    if not mount_disk_mode and episodes:
        from utils.windows_tool import process_is_running_by_pid_window_exist
        while True:
            if stop_sec_pot(pid=pid, check_only=True):
                break
            if not process_is_running_by_pid_window_exist(pid):
                break
            time.sleep(1)
    # Title and basename keys share one namespace: disambiguate
    # across both so duplicate/cross-colliding keys are abolished
    # instead of overwriting (progress skipped, not swapped).
    entries = []
    for ep in episodes:
        for base in (ep.get('media_title'), ep.get('basename')):
            if base and (ep, base) not in entries:
                entries.append((ep, base))
    entry_keys = _disambiguated_keys([ep for ep, _ in entries],
                                     [base for _, base in entries])
    for (ep, _base), key in zip(entries, entry_keys):
        playlist_data[key] = ep
    fallback = {i for i, ep in enumerate(episodes)
                if ep.get('basename') and ep.get('basename') == data.get('basename')}
    append_flags = _sibling_append_flags(episodes, data, fallback)
    pot_cmds = []
    for ep, append in zip(episodes, append_flags):
        if not append or (mount_disk_mode and not mix_s0) or limit <= 0 or is_http_sub:
            continue
        if not ep.get('media_path'):
            continue
        limit -= 1
        # f'/sub={ep["sub_file"]}' pot 下一集会丢失字幕
        # /add /title 不能复用，会丢失 /title，选项要放后面，否则会有奇怪的问题。
        pot_cmds.append([player_path, ep['media_path'], '/add',
                         f"/title={ep.get('media_title') or ''}"])
    if pot_cmds:
        def add_thread():
            from utils.windows_tool import process_is_running_by_pid_window_exist
            sleep_sec = 1 if mount_disk_mode else 5
            for cmd in pot_cmds:
                if not process_is_running_by_pid_window_exist(pid):
                    break
                subprocess.run(cmd)
                time.sleep(sleep_sec)

        try:
            threading.Thread(target=add_thread, daemon=True).start()
        except Exception as e:
            # Degrade: playlist_data/progress tracking survive even
            # if the adding thread cannot start.
            logger.error(f'pot playlist adding thread failed to start: {e!r}')
    return playlist_data


def stop_sec_pot(pid, stop_sec_only=True, check_only=False, **_):
    if not pid:
        logger.error('pot pid not found skip stop_sec_pot')
        return None if stop_sec_only else {}
    import ctypes
    from utils.windows_tool import user32, EnumWindowsProc, process_is_running_by_pid_window_exist

    def potplayer_time_title_updater(_pid):
        def send_message(hwnd):
            nonlocal stop_sec, name_stop_sec_dict, name_total_sec_dict
            target_pid = ctypes.c_ulong()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(target_pid))
            if _pid == target_pid.value:
                msg_cur_time = user32.SendMessageW(hwnd, 0x400, 0x5004, 1)
                if msg_cur_time:
                    if check_only:
                        stop_sec = 'check_only'
                        return
                    stop_sec = msg_cur_time // 1000

                    length = user32.GetWindowTextLengthW(hwnd)
                    buff = ctypes.create_unicode_buffer(length + 1)
                    user32.GetWindowTextW(hwnd, buff, length + 1)
                    title = buff.value.replace(' - PotPlayer', '')
                    name_stop_sec_dict[title] = stop_sec
                    prefetch_data['stop_sec_dict'][title] = stop_sec

                    if not name_total_sec_dict.get(title):
                        msg_total_time = user32.SendMessageW(hwnd, 0x400, 0x5002, 1)
                        total_sec = msg_total_time // 1000
                        if total_sec != stop_sec:
                            name_total_sec_dict[title] = total_sec
                            if '.strm' in title:
                                logger.info(f'pot: get strm file {total_sec=}')

        def for_each_window(hwnd, _):
            send_message(hwnd)
            return True

        proc = EnumWindowsProc(for_each_window)
        user32.EnumWindows(proc, 0)

    stop_sec = None
    name_stop_sec_dict = {}
    name_total_sec_dict = {}
    while True:
        if not process_is_running_by_pid_window_exist(pid):
            logger.all('pot not running')
            break
        if check_only and stop_sec == 'check_only':
            return True
        potplayer_time_title_updater(pid)
        logger.all(f'pot stop, {stop_sec=}')
        time.sleep(0.3)
    if check_only:
        return False
    logger.info(f'pot stop, {stop_sec=}')
    return stop_sec if stop_sec_only else (name_stop_sec_dict, name_total_sec_dict)


def dandan_player_start(cmd: list, start_sec=None, sub_file=None, media_title=None, get_stop_sec=True,
                        mount_disk_mode=None, **_):
    if sub_file:
        pass
    if not mount_disk_mode:
        file_name = media_title.split('  |  ')[-1]
        cmd[1] += f'|filePath={file_name}'
    if cmd[1].startswith('http'):
        cmd[0] = 'start'
        cmd[1] = 'ddplay:' + urllib.parse.quote(cmd[1])
        subprocess.run(cmd, shell=True)
        is_http = True
        from utils.windows_tool import find_pid_by_process_name
        time.sleep(1)
        _safe_activate_window(find_pid_by_process_name('dandanplay.exe'))
    else:
        player = subprocess.Popen(cmd)
        _safe_activate_window(player.pid)
        is_http = False
    logger.info(cmd)

    if not get_stop_sec:
        return

    return dict(start_sec=start_sec, is_http=is_http)


def playlist_add_dandan(data, eps_data=None, **_):
    playlist_data = {}
    # Only None means "fetch": explicit [] must not refetch.
    episodes = _materialize_episodes(
        list_episodes(data) if eps_data is None else eps_data)
    episodes = [ep for ep in episodes if isinstance(ep, dict)
                and ep.get('size') is not None]
    # Duplicate sizes cannot be told apart by the reported size:
    # abolish the plain key for the group instead of overwriting.
    keys = _disambiguated_keys(episodes, [ep['size'] for ep in episodes])
    for ep, key in zip(episodes, keys):
        playlist_data[key] = ep
    return playlist_data


def stop_sec_dandan(*_, start_sec=None, is_http=None, stop_sec_only=True):
    config = configs.raw
    dandan = config['dandan']
    api_key = dandan['api_key']
    headers = {'Authorization': f'Bearer {api_key}'} if api_key else None
    stop_sec = None
    base_url = f'http://127.0.0.1:{dandan["port"]}'
    status = f'{base_url}/api/v1/current/video'
    time.sleep(5)
    from utils.windows_tool import find_pid_by_process_name, process_is_running_by_pid_window_exist
    pid = find_pid_by_process_name('dandanplay.exe')
    try_sec = 0
    while True:
        try:
            if requests_urllib(status, headers=headers, decode=True, timeout=0.2, retry=1, silence=True):
                break
        except Exception:
            try_sec += 0.3
            print('.', end='')
            if not process_is_running_by_pid_window_exist(pid):
                print()
                try_sec > 10 and logger.error('dandan api time out, may need set api_key or wait 10s after video play')
                logger.info('dandan player exited before dandan api started')
                return start_sec if stop_sec_only else {}
            time.sleep(0.3)
    seek_url = f'{base_url}/api/v1/control/seek/{start_sec * 1000}'
    if start_sec and is_http and dandan.getboolean('http_seek'):
        requests_urllib(seek_url, headers=headers)
    try_sec and print()
    logger.info('dandan api started')
    library = requests_urllib(f'{base_url}/api/v1/library', headers=headers, get_json=True)
    library = {i['EpisodeId']: i['Size'] for i in library}
    size_stop_sec_dict = {}
    stop_flag = False
    disk_mode_seek = not is_http
    while True:
        try:
            api_data = requests_urllib(status, headers=headers, get_json=True, timeout=0.2, retry=1, silence=True)
            position = api_data['Position']
            duration = api_data['Duration']
            ep_id = api_data['EpisodeId']
            tmp_sec = int(duration * position // 1000)
            stop_sec = tmp_sec if tmp_sec else stop_sec
            size_stop_sec_dict[ep_id] = stop_sec
            stop_flag = not api_data['Seekable'] and position > 0
            if disk_mode_seek and tmp_sec > 120:
                disk_mode_seek = False
            if disk_mode_seek and tmp_sec < 30 and start_sec > 90:
                requests_urllib(seek_url, headers=headers)
                disk_mode_seek = False
                logger.info(f'seek by tmp_sec < 30 and start_sec > 90, {start_sec=} {tmp_sec=}')
            if position > 0.98 and is_http or (stop_flag and is_http):
                break
            else:
                time.sleep(0.5)
        except Exception:
            if stop_flag:
                logger.info('stop_flag found, exit')
                break
            if process_is_running_by_pid_window_exist(pid):
                print('_', end='')
                time.sleep(1)
                continue
            break
    raw_dict = {int(k): v for k, v in size_stop_sec_dict.items() if k}
    size_stop_sec_dict = {library[k]: v for k, v in raw_dict.items() if k in library}
    if raw_dict and not size_stop_sec_dict:
        logger.error('media info not in dandan library, need to set dandan library auto add item')
    logger.info(f'dandanplay exit, return stop sec, {stop_sec=}')
    return stop_sec if stop_sec_only else size_stop_sec_dict


playlist_func_dict = dict(mpv=playlist_add_mpv,
                          iina=playlist_add_mpv,
                          vlc=playlist_add_vlc,
                          mpc=playlist_add_mpc,
                          potplayer=playlist_add_pot,
                          dandanplay=playlist_add_dandan)

start_player_func_dict = dict(mpv=mpv_player_start,
                              iina=mpv_player_start,
                              mpc=mpc_player_start,
                              vlc=vlc_player_start,
                              potplayer=pot_player_start,
                              dandanplay=dandan_player_start)
stop_sec_func_dict = dict(mpv=stop_sec_mpv,
                          iina=stop_sec_mpv,
                          mpc=stop_sec_mpc,
                          vlc=stop_sec_vlc,
                          potplayer=stop_sec_pot,
                          dandanplay=stop_sec_dandan)
