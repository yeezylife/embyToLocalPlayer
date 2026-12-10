import math
import os
import re
import threading
import time
import urllib.parse

from utils.configs import configs, MyLogger
from utils.downloader import Downloader
from utils.emby_api_thin import EmbyApiThin, LocalTalk
from utils.net_tools import (get_redirect_url, update_server_playback_progress, sync_third_party_for_eps,
                             check_miss_runtime_start_sec)
from utils.players import (start_player_func_dict, playlist_func_dict, stop_sec_func_dict, prefetch_data,
                           identity_key, is_pre_start_episode)
from utils.tools import activate_window_by_pid

logger = MyLogger()


def pick_strm_source(sources, media_source_id):
    """Pick the MediaSource to take a missing strm runtime from.

    Returns ``(source, borrowed)``. The playing version wins when it has a
    runtime. When the playing version is present but has no ``RunTimeTicks``,
    a sibling version's runtime may be borrowed for the completion check --
    ``borrowed`` is then True and the caller must not adopt the sibling's
    item id, or progress would be reported to the wrong version. When the
    playing version is not among the sources at all (ids changed server
    side), the first timed source is used as before, id included.
    """
    timed = [s for s in sources if s.get('RunTimeTicks')]
    if not timed:
        return None, False
    # Duplicate Id entries happen: the playing version counts as timed if
    # *any* entry with its id has a runtime, not just the first one.
    # identity_key: None/'' is "no id" (str(None) == 'None' must not match
    # a source literally id'd 'None'), 0 is a real id, and 101 == '101'
    # while '0101' stays a different id.
    wanted_key = identity_key(media_source_id)
    same_id = [s for s in sources
               if wanted_key is not None and identity_key(s.get('Id')) == wanted_key]
    current_timed = next((s for s in same_id if s.get('RunTimeTicks')), None)
    if current_timed is not None:
        return current_timed, False
    return timed[0], bool(same_id)


def next_ep_redirect_state(next_ep):
    """Whether redirect pre-resolution can rewrite ``next_ep``'s loadfile.

    ``'ready'``: it has an ``mpv_cmd``. ``'defer'``: the playlist adding
    thread may not have loadfile'd it yet -- retry on a later pass instead
    of giving up permanently. ``'skip'``: adding is finished and it never
    got a command (e.g. it is the start file), so there is nothing to
    rewrite.
    """
    if next_ep.get('mpv_cmd'):
        # Includes _mpv_cmd_uncertain (loadfile reply lost): ready
        # means _apply_redirect may validate it against the real
        # playlist snapshot before rewriting, never blind trust.
        return 'ready'
    return 'skip' if next_ep.get('_mpv_cmd_final') else 'defer'


class BaseInit:
    def __init__(self, data, player_name=None, player_path=None):
        self.data = data
        self.player_name = player_name
        self.player_path = player_path
        self.player_kwargs = {}
        self.playlist_data = {}
        self.playlist_time = {}
        self.playlist_total_sec = {}
        self.is_http_sub = bool(data.get('sub_file'))
        self.emby_thin = EmbyApiThin(data)
        self.local_talk = LocalTalk()


class BaseManager(BaseInit):

    def make_start_sec_correct(self):
        # emby 缺少视频时长时无法储存起播时间
        start_sec, total_sec = self.data['start_sec'], self.data['total_sec']
        if start_sec != 0 or total_sec != 3600 * 24:
            return start_sec
        netloc, item_id, basename = self.data['netloc'], self.data['item_id'], self.data['basename']
        start_sec = check_miss_runtime_start_sec(netloc, item_id, basename)
        logger.info(f'strm: make_start_sec_correct : {start_sec=}')
        return start_sec

    def start_player(self, **kwargs):
        kwargs['start_sec'] = self.make_start_sec_correct() or 0
        media_title = kwargs['media_title']
        if 'pot' in self.player_name and configs.media_title_translate(
                media_title=media_title, get_trans=True, player_path=self.player_path):
            if self.data['mount_disk_mode']:
                self.data['media_title'], kwargs['media_title'] = self.data['basename'], None
            else:
                media_title = configs.media_title_translate(media_title=media_title, player_path=self.player_path,
                                                            log=False)
                self.data['media_title'], kwargs['media_title'] = media_title, media_title
        try:
            self.player_kwargs = start_player_func_dict[self.player_name](**kwargs)
        except FileNotFoundError:
            raise FileNotFoundError(f'player not exists, check config ini file, {kwargs["cmd"][0]}') from None

    def playlist_add(self, eps_data=None):
        limit = configs.raw.getint('playlist', 'item_limit', fallback=-1)
        if self.data.get('gui_cmd') and not self.data.get('gui_without_confirm'):
            logger.info('disable playlist: cuz gui_cmd found')
            limit = 0
        if limit >= 0:
            self.player_kwargs['limit'] = limit

        if 'pot' in self.player_name and not self.data['mount_disk_mode']:
            if trans := configs.media_title_translate(get_trans=True, player_path=self.player_path):
                for ep in eps_data:
                    media_title = ep['media_title']
                    if '  |  ' in media_title:
                        ep['media_title'] = media_title.translate(trans)

        self.playlist_data = playlist_func_dict[self.player_name](data=self.data, eps_data=eps_data,
                                                                  **self.player_kwargs)

    def http_sub_auto_next_ep_time_loop(self, key_field):
        playlist_data = tuple(self.playlist_data.items())
        fist_ep = True
        for index, (key, ep) in enumerate(playlist_data):
            if fist_ep and key != self.data[key_field]:
                continue
            next_title, next_ep = playlist_data[index + 1] if index < len(playlist_data) - 1 else (None, None)
            stop_sec = stop_sec_func_dict[self.player_name](stop_sec_only=True, **self.player_kwargs)
            self.playlist_time[key] = stop_sec
            fist_ep = False
            if not next_ep or not stop_sec:
                break
            next_media_title = next_ep['media_title']
            if stop_sec / ep['total_sec'] < 0.9:
                logger.info(f'skip play {next_media_title}, because watch progress < 0.9')
                break
            # if show_confirm_button('Click To Stop Play Next EP', 200, 40, result=True, fallback=False, timeout=2):
            #     logger.info('Stop Play Next EP by button')
            #     break
            self.player_kwargs = start_player_func_dict[self.player_name](
                cmd=[self.player_path, next_ep['media_path']], sub_file=next_ep.get('sub_file'),
                media_title=next_media_title, mount_disk_mode=False)
            activate_window_by_pid(self.player_kwargs['pid'])
            logger.info(f'auto play: {next_media_title}')

    def update_playlist_time_loop(self):
        if configs.raw.getboolean('dev', 'http_sub_auto_next_ep', fallback=False) and (
                (self.is_http_sub and self.player_name == 'potplayer')
                or (self.is_http_sub and self.player_name == 'vlc' and os.name != 'nt')):
            key_field_map = {'potplayer': 'media_title', 'vlc': 'media_basename'}
            logger.info('disable playlist cuz http sub, auto next ep mode enabled')
            self.http_sub_auto_next_ep_time_loop(key_field=key_field_map[self.player_name])
        else:
            stop_fun_res = stop_sec_func_dict[self.player_name](stop_sec_only=False, **self.player_kwargs)
            if isinstance(stop_fun_res, tuple):
                self.playlist_time, self.playlist_total_sec = stop_fun_res
            else:
                self.playlist_time = stop_fun_res

        # 未兼容播放器多开，暂不处理
        prefetch_data['on'] = False
        prefetch_data['stop_sec_dict'].clear()

    def prefetch_next_ep_playback_info(self):
        try:
            played_eps = [self.playlist_data.get(key) for key in self.playlist_time]
            played_eps = sorted([i for i in played_eps if i], key=lambda d: d['order'])
            next_ep = [i for i in self.playlist_data.values() if i['order'] == played_eps[0]['order'] + 1]
        except Exception:  # not played_eps, movie not order
            return
        if next_ep and next_ep[0].get('total_sec') == 3600 * 24:
            next_ep = next_ep[0]
            logger.info(f'prefetch_next_ep_playback_info {next_ep["basename"]}')
            self.emby_thin.get_playback_info(next_ep['item_id'], timeout=60)

    def update_playback_for_eps(self):
        need_update_eps = []
        if not self.playlist_data:
            logger.error(f'skip update progress: playlist_data not found')
            return
        for key, _stop_sec in self.playlist_time.items():
            ep = self.playlist_data.get(key)
            if not ep:
                logger.error(f'skip update progress: {key=} {_stop_sec=} not in playlist_data')
                continue
            if not _stop_sec:
                continue
            start_sec = ep.get('start_sec') or 0
            _stop_sec = int(_stop_sec)
            if abs(_stop_sec - int(start_sec)) < 20 and not self.data.get('realtime_feedback'):
                logger.info(f"skip update progress, {ep['basename']} start_sec stop_sec too close")
                continue
            if self.data.get('realtime_feedback') and self.data.get('realtime_feedback') != 'end':
                logger.info('waiting for realtime_feedback end')
                for _ in range(6):
                    time.sleep(5)
                    if self.data.get('realtime_feedback') == 'end':
                        break
                else:
                    logger.info('realtime_feedback waiting timeout, may need check')
            ep['_stop_sec'] = _stop_sec
            emby_strm_miss_runtime = bool(ep['server'] != 'plex' and ep['total_sec'] == 3600 * 24)
            mpv_total_sec = self.playlist_total_sec.get(key)
            need_recheck = emby_strm_miss_runtime and bool(not mpv_total_sec or _stop_sec / mpv_total_sec < 0.9)
            if need_recheck:
                # 注意：仅限启用播放列表时候有这些处理，strm 缺失 total_sec 和 缓存播放进度
                netloc, item_id, basename = ep['netloc'], ep['item_id'], ep['basename']
                logger.info('strm: fetching playback info')  # emby 也可能补全媒体信息失败，会返回没有 RunTimeTicks 的。
                _playback_info = self.emby_thin.get_playback_info(item_id, timeout=30)  # Jellyfin 不会在播放中补全媒体信息
                # 优先当前播放版本；多版本时长不同时取错会误判完成度。当前版本
                # 缺时长时只借兄弟版本的时长，不改 item_id，避免进度回传错版本。
                _media_source, _borrowed = pick_strm_source(_playback_info['MediaSources'],
                                                            ep.get('media_source_id'))
                _total_sec = _media_source and _media_source['RunTimeTicks'] // 10 ** 7 or 0
                if _media_source:
                    if _borrowed:
                        logger.info('strm: current version miss runtime, borrow total_sec '
                                    'from another version, keep item_id')
                    else:
                        # 注意此处 id 变动了，为了确保回传成功，目前没不良影响。多版本不同支线的情况极少，emby 自身也是没区分。
                        ep['item_id'] = _media_source.get('ItemId') or _media_source['Id']  # jellyfin/10.11.1 是 Id
                    logger.info('strm: total_sec found by recheck server data')
                else:
                    check_miss_runtime_start_sec(netloc, item_id, basename, stop_sec=_stop_sec)
                    logger.info(f'strm: recheck failed, cache start_sec={_stop_sec} | {basename}')

                total_sec = self.playlist_total_sec.get(key) or _total_sec
                _skip = True
                if total_sec:
                    ep['total_sec'] = total_sec
                    if _stop_sec / total_sec > 0.9 or _total_sec:
                        update_server_playback_progress(stop_sec=_stop_sec, data=ep)
                        _skip = False
                _skip and logger.info(f"skip update progress, {ep['basename']} miss runtime data")
            else:
                if emby_strm_miss_runtime and mpv_total_sec:
                    ep['total_sec'] = mpv_total_sec
                # realtime_playing_request_sender(cur_sec=_stop_sec, data=ep, method='start')
                # # time.sleep(1)
                # # emby 的 simkl 插件 回传由 Progress 触发，可能会造成后台残留正在播放。
                # # simkl 插件有全局 30 秒静默冷却时间，以及只回传首次。
                # realtime_playing_request_sender(cur_sec=_stop_sec, data=ep, method='playing')
                # realtime_playing_request_sender(cur_sec=_stop_sec, data=ep, method='end')
                update_server_playback_progress(stop_sec=_stop_sec, data=ep)
            need_update_eps.append(ep)
        threading.Thread(target=self.prefetch_next_ep_playback_info, daemon=True).start()
        if not need_update_eps:
            return
        for provider in 'trakt', 'bangumi', 'simkl':
            if need_update_eps[0]['total_sec'] == 3600 * 24:
                logger.error('trakt, bgm disabled: cuz miss emby runtime data')
                break
            if configs.raw.get(provider, 'enable_host', fallback=''):
                threading.Thread(target=sync_third_party_for_eps,
                                 kwargs={'eps': need_update_eps, 'provider': provider}, daemon=True).start()


class PrefetchManager(BaseInit):  # 未兼容播放器多开，暂不处理

    def mpv_cache_via_nas_loop(self):
        mpv = self.player_kwargs.get('mpv')
        if not mpv or not configs.check_str_match(self.data['netloc'], 'dev', 'playing_feedback_host', log_by=True):
            return
        if self.data['server'] == 'plex':
            logger.info('playing_feedback not support plex, skip')
            return
        stop_sec_dict = prefetch_data['stop_sec_dict']
        prefetch_data['on'] = True

        source_id = re.compile(r'(?<=MediaSourceId=)\w+')

        while prefetch_data['on']:
            try:
                key = mpv.command('get_property', 'media-title', timeout=10)
                speed = mpv.command('get_property', 'speed', timeout=10)
            except Exception:
                break

    def realtime_playing_feedback_loop(self):
        mpv = self.player_kwargs.get('mpv')
        if not mpv or not configs.check_str_match(self.data['netloc'], 'dev', 'playing_feedback_host', log_by=True):
            return
        if self.data['server'] == 'plex':
            logger.info('playing_feedback not support plex, skip')
            return
        if self.data.get('total_sec') == 3600 * 24:
            # 会造成意外完成播放
            logger.info('playing_feedback not support strm, skip')
            return
        self.data['realtime_feedback'] = 'start'
        stop_sec_dict = prefetch_data['stop_sec_dict']
        prefetch_data['on'] = True
        pre_key = None
        req_sec = 0
        interval = 5
        pre_ep = None
        realtime_key = 'realtime_data'
        pre_paused = False
        while prefetch_data['on']:
            try:
                key = mpv.command('get_property', 'media-title', timeout=10)
                speed = mpv.command('get_property', 'speed', timeout=10)
                paused = bool(mpv.command('get_property', 'pause', timeout=10))
            except Exception:
                break
            cur_sec = stop_sec_dict.get(key)
            ep = self.playlist_data.get(key)
            if not all([cur_sec, ep]):
                time.sleep(0.5)
                continue
            if ep.get('total_sec') == 3600 * 24:
                # 会造成意外完成播放
                logger.info('playing_feedback not support strm, skip')
                break
            realtime_data = ep.setdefault(realtime_key, {})
            if key != pre_key:
                if pre_ep and not pre_ep[realtime_key].get('end'):
                    last_sec = stop_sec_dict[pre_key]
                    logger.trace(f'updating end {last_sec=} {pre_ep["basename"]}')
                    if self.emby_thin.realtime_playing_request_sender(data=pre_ep, cur_sec=last_sec, method='end'):
                        pre_ep[realtime_key]['end'] = True
                if self.emby_thin.realtime_playing_request_sender(
                        data=ep, cur_sec=cur_sec, method='start', paused=paused, speed=speed):
                    realtime_data['start'] = True
                    pre_ep, pre_key = ep, key
                    req_sec, pre_paused = cur_sec, paused
                time.sleep(interval)
                continue
            if paused != pre_paused:
                if self.emby_thin.realtime_playing_request_sender(
                        data=ep, cur_sec=cur_sec, event='Pause' if paused else 'Unpause',
                        paused=paused, speed=speed):
                    pre_paused = paused
                    req_sec = cur_sec
                time.sleep(interval)
                continue
            after_sec = cur_sec - req_sec
            if paused:
                time.sleep(interval * 3)
            elif 0 < after_sec < 20 * speed:
                time.sleep(interval)
                continue
            if self.emby_thin.realtime_playing_request_sender(
                    data=ep, cur_sec=cur_sec, paused=paused, speed=speed):
                req_sec = cur_sec
            time.sleep(interval)
        self.data['realtime_feedback'] = 'end'

    # -- redirect identity helpers -------------------------------------
    # mpv playlist entry ids are unique per entry but may flip type
    # (int <-> str) between snapshots; identity_key normalizes that
    # (101 == '101', '0101' stays distinct, bool/None mean no id).

    @staticmethod
    def _entry_id(item):
        value = item.get('id') if isinstance(item, dict) else None
        if isinstance(value, bool):
            return None
        if isinstance(value, float):
            # mpv ids may flip int -> float between snapshots (JSON
            # number spelling); integral floats are the same id.
            return int(value) if math.isfinite(value) and value.is_integer() else None
        return value if isinstance(value, (int, str)) else None

    @staticmethod
    def _sanitize_pending(pending):
        """Validate/coerce a pending redirect record in place.

        Returns False when essential identity is unusable (caller
        abandons without touching the playlist). Malformed optional
        fields degrade to defaults instead of crashing the redirect
        loop thread and leaving the pending record in place forever.
        """
        if not isinstance(pending, dict):
            return False
        if not isinstance(pending.get('ne_url'), str) \
                or not isinstance(pending.get('copy_filename'), str):
            return False
        for field in ('new_cmd', 'old_cmd'):
            cmd = pending.get(field)
            if cmd is not None and not (isinstance(cmd, (list, tuple))
                                        and len(cmd) >= 2):
                return False
        if not pending.get('new_cmd'):
            return False
        pending['new_cmd'] = list(pending['new_cmd'])
        if pending.get('old_cmd'):
            pending['old_cmd'] = list(pending['old_cmd'])
        cu_filenames = pending.get('cu_filenames')
        if isinstance(cu_filenames, (list, tuple)):
            pending['cu_filenames'] = tuple(
                name for name in cu_filenames if isinstance(name, str))
        else:
            pending['cu_filenames'] = ()
        if not isinstance(pending.get('attempts'), int) \
                or isinstance(pending.get('attempts'), bool):
            pending['attempts'] = 0
        tracked = pending.get('tracked')
        if tracked is not None:
            if isinstance(tracked, list):
                pending['tracked'] = [
                    {'id': t.get('id'), 'filename': t.get('filename')}
                    for t in tracked if isinstance(t, dict)]
            else:
                del pending['tracked']
        restoring = pending.get('_restoring')
        if restoring is not None and not (
                isinstance(restoring, dict)
                and isinstance(restoring.get('filename'), str)):
            pending.pop('_restoring', None)
        elif isinstance(restoring, dict):
            if not isinstance(restoring.get('attempts'), int):
                restoring['attempts'] = 0
            if not isinstance(restoring.get('before_count'), int):
                restoring['before_count'] = 0
            keys = restoring.get('before_id_keys')
            restoring['before_id_keys'] = set(keys) \
                if isinstance(keys, (set, list, tuple)) else set()
            if not isinstance(restoring.get('before_counts'), dict):
                restoring['before_counts'] = {}
        identify = pending.get('_identify')
        if identify is not None and not isinstance(identify, dict):
            pending.pop('_identify', None)
        return True

    @classmethod
    def _entry_id_key(cls, item):
        return identity_key(cls._entry_id(item))

    @classmethod
    def _find_entry_id(cls, playlist, wanted):
        wanted_key = identity_key(wanted)
        if wanted_key is None:
            return None
        return next((i for i, item in enumerate(playlist)
                     if cls._entry_id_key(item) == wanted_key), None)

    @staticmethod
    def _redirect_snapshot(mpv):
        """(playlist, error): error is None/'exit'/'timeout'/'failed'.

        TimeoutError is an OSError subclass but not a death
        certificate -- the command may have landed and mpv may merely
        be busy -- so it is reported separately from BrokenPipeError
        and friends at every redirect step.
        """
        try:
            playlist = mpv.command('get_property', 'playlist', timeout=10)
        except TimeoutError:
            return None, 'timeout'
        except OSError:
            return None, 'exit'
        except Exception:
            return None, 'failed'
        if not isinstance(playlist, list):
            return None, 'failed'
        return playlist, None

    @classmethod
    def _identify_copy(cls, playlist, identify):
        """Locate the appended redirect copy against the pre-load baseline.

        Returns (index, filename, status): status 'ok', 'none' (no
        added entry -- loadfile did not land) or 'ambiguous' (an entry
        was added but cannot be told apart from a legitimate one).
        A filename occurrence that already existed before loadfile is
        never the copy: the old unique-occurrence fallback consumed a
        pre-existing legit episode whose filename equalled the
        redirect URL, deleted the old next, and reported done -- even
        when the loadfile had timed out and never landed.
        """
        from collections import Counter
        ne_re_url = identify['ne_re_url']
        ne_url = identify['ne_url']
        pre_counts = Counter(identify.get('pre_counts') or {})
        entries = [(i, item) for i, item in enumerate(playlist)
                   if isinstance(item, dict)]
        counts = Counter(item.get('filename') for _i, item in entries)
        if identify.get('use_ids'):
            known = identify.get('known_id_keys') or set()
            new_entries = [i for i, item in entries
                           if cls._entry_id_key(item) is not None
                           and cls._entry_id_key(item) not in known]
            matching = [i for i in new_entries
                        if playlist[i].get('filename') == ne_re_url]
            if len(matching) == 1:
                return matching[0], ne_re_url, 'ok'
            if matching:
                return None, ne_re_url, 'ambiguous'
            if len(new_entries) == 1:
                index = new_entries[0]
                return index, playlist[index].get('filename'), 'ok'
            if new_entries:
                return None, ne_re_url, 'ambiguous'
            # Copy got no id: fall through to count-diff identity.
        occurrences = [i for i, item in entries
                       if item.get('filename') == ne_re_url
                       and not item.get('playing')]
        if ne_re_url == ne_url:
            # Redirect resolved to the same URL: old is at cu+1, the
            # copy is the one added occurrence elsewhere.
            others = [i for i in occurrences
                      if i != identify.get('cu_index', -1) + 1]
            if counts[ne_re_url] == pre_counts[ne_re_url] + 1 \
                    and len(others) == 1:
                return others[0], ne_re_url, 'ok'
            if counts[ne_re_url] <= pre_counts[ne_re_url]:
                return None, ne_re_url, 'none'
            return None, ne_re_url, 'ambiguous'
        if pre_counts[ne_re_url] == 0 and len(occurrences) == 1:
            return occurrences[0], ne_re_url, 'ok'
        if counts[ne_re_url] > pre_counts[ne_re_url]:
            # Added, but a pre-existing legit entry shares the name
            # and the copy has no new id to tell them apart.
            return None, ne_re_url, 'ambiguous'
        # No added entry under the expected name: either the loadfile
        # did not land, or mpv normalized the copy's filename. A
        # single added entry by multiset diff is the normalized copy.
        added = [(name, counts[name] - pre_counts[name])
                 for name in counts if counts[name] > pre_counts[name]]
        if not added:
            return None, ne_re_url, 'none'
        if len(added) == 1 and added[0][1] == 1:
            candidates = [i for i, item in entries
                          if item.get('filename') == added[0][0]
                          and not item.get('playing')]
            # The added occurrence is the last one with that name
            # (append); earlier ones pre-existed.
            if candidates:
                return candidates[-1], added[0][0], 'ok'
        return None, ne_re_url, 'ambiguous'

    def _apply_redirect(self, mpv, ep, next_ep, ne_url, ne_re_url, cu_re_url):
        """Rewrite mpv's next entry to the resolved redirect URL.

        Returns 'done', 'stale' (playlist changed under us before
        loadfile; abandon this pass), 'failed' (loadfile never landed;
        caller may retry a bounded number of times),
        'failed_after_load' (the redirect copy was appended but could
        not be put in place safely; retrying would append duplicates,
        so the caller must not retry), 'remove_pending' (the copy is
        appended and _advance_redirect could not finish/verify yet;
        the caller retries just that step) or 'exit' (mpv is gone).

        Identity is the mpv playlist entry ``id`` (unique per entry),
        never the filename or a remembered index: the adding thread
        may append/insert and the user may edit the playlist between
        any two IPC commands, and a same-filename legitimate episode
        must not be mistaken for the redirect copy. The copy is the
        entry whose id was not present before loadfile. Only the
        current/old-next/copy entries need ids for this; an unrelated
        entry without one does not force filename identity on the
        whole playlist. If mpv normalized the copy's filename (e.g.
        a trailing slash) so no new entry matches it, a single new
        entry is still unambiguously the copy.

        IPC has no compare-and-swap: between the final snapshot and
        move/remove another edit can shift indices, so the command
        can hit a legitimate episode. That window cannot be
        eliminated, so _advance_redirect verifies by id after every
        action and repairs (re-move, restore a deleted episode)
        instead of silently reporting 'done'. ``next_ep['mpv_cmd']``
        is only rewritten after a verified final state.

        Old mpv without entry ids degrades to filename identity with
        the same post-action verification; same-filename ambiguity
        then cannot be resolved and the copy is left alone rather
        than guessed at.
        """
        pending = next_ep.get('_redirect_pending_remove')
        if pending:
            return self._advance_redirect(mpv, next_ep, pending)

        playlist, error = self._redirect_snapshot(mpv)
        if error == 'exit':
            return 'exit'
        if error:
            return 'failed'
        cu_index = next(
            (i for i, item in enumerate(playlist)
             if isinstance(item, dict) and item.get('playing')
             and item.get('filename') in (ep['stream_url'], cu_re_url)), None)
        if cu_index is None or cu_index + 1 >= len(playlist) \
                or not isinstance(playlist[cu_index + 1], dict) \
                or playlist[cu_index + 1].get('filename') != ne_url:
            return 'stale'
        cu_id = self._entry_id(playlist[cu_index])
        old_next_id = self._entry_id(playlist[cu_index + 1])
        # Id identity needs cu/old ids present and unique; other
        # entries may lack ids or duplicate each other harmlessly.
        id_keys = [self._entry_id_key(item) for item in playlist]
        use_ids = (identity_key(cu_id) is not None
                   and identity_key(old_next_id) is not None
                   and id_keys.count(identity_key(cu_id)) == 1
                   and id_keys.count(identity_key(old_next_id)) == 1)
        if not use_ids:
            cu_id = old_next_id = None
        known_id_keys = {key for key in id_keys if key is not None}
        if not isinstance(next_ep.get('mpv_cmd'), (list, tuple)) \
                or len(next_ep['mpv_cmd']) < 2:
            return 'stale'
        from collections import Counter
        identify = {
            'use_ids': use_ids, 'known_id_keys': known_id_keys,
            'pre_counts': dict(Counter(
                item.get('filename') for item in playlist
                if isinstance(item, dict))),
            'pre_len': len(playlist), 'cu_index': cu_index,
            'ne_url': ne_url, 'ne_re_url': ne_re_url,
            'tracked': [{'id': self._entry_id(item),
                         'filename': item.get('filename')}
                        for item in playlist if isinstance(item, dict)],
        }

        new_cmd = list(next_ep['mpv_cmd'])
        new_cmd[1] = ne_re_url
        loadfile_timed_out = False
        try:
            mpv.command(*new_cmd, timeout=10)
        except TimeoutError:
            # May have appended despite the lost reply; the snapshot
            # below decides (IPC order: a snapshot that succeeds was
            # processed after the loadfile, so no copy in it means
            # the loadfile really did not land and retry is safe).
            loadfile_timed_out = True
        except OSError:
            return 'exit'
        except Exception:
            return 'failed'

        playlist, error = self._redirect_snapshot(mpv)
        if error == 'exit':
            return 'exit'
        if error:
            # Snapshot timeout/failure after loadfile: the copy may
            # exist, so this is retryable pending state (identify it
            # from the baseline on the next pass), never terminal
            # with a duplicate left at the tail.
            pending = {
                'cu_id': cu_id, 'old_next_id': old_next_id,
                'copy_id': None,
                'cu_filenames': (ep['stream_url'], cu_re_url),
                'ne_url': ne_url, 'ne_re_url': ne_re_url,
                'copy_filename': ne_re_url,
                'new_cmd': new_cmd, 'old_cmd': list(next_ep['mpv_cmd']),
                'attempts': 0, 'acted': False, '_identify': identify,
                # Pre-load baseline; _advance_redirect re-baselines
                # once the copy is identified.
                'tracked': identify.get('tracked') or [],
            }
            next_ep['_redirect_pending_remove'] = pending
            return 'remove_pending'
        copy_index, copy_filename, status = self._identify_copy(
            playlist, identify)
        if copy_index is None:
            if status == 'none' and loadfile_timed_out:
                # No added entry at all (count-diff against the
                # pre-load baseline, not a stale cu_index slice that
                # external deletions could shift the copy into):
                # the loadfile really did not land, retry is safe.
                return 'failed'
            # Ambiguous, or landed-but-unidentifiable: guessing
            # moves/deletes a legitimate episode, so leave the
            # duplicate and give up (nothing lost or reordered).
            next_ep.pop('_mpv_cmd_uncertain', None)
            return 'failed_after_load'

        pending = {
            'cu_id': cu_id, 'old_next_id': old_next_id,
            'copy_id': self._entry_id(playlist[copy_index]),
            'cu_filenames': (ep['stream_url'], cu_re_url),
            'ne_url': ne_url, 'ne_re_url': ne_re_url,
            'copy_filename': copy_filename,
            'new_cmd': new_cmd, 'old_cmd': list(next_ep['mpv_cmd']),
            'attempts': 0, 'acted': False,
            # Baseline for post-action verification: every entry as
            # of the post-load snapshot. _advance_redirect
            # re-baselines once before its first action (external
            # edits up to then are respected), then enforces it.
            'tracked': [{'id': self._entry_id(item),
                         'filename': item.get('filename')}
                        for item in playlist if isinstance(item, dict)],
        }
        next_ep['_redirect_pending_remove'] = pending
        return self._advance_redirect(mpv, next_ep, pending)

    def _retry_redirect_remove(self, mpv, next_ep, pending):
        """Continue a pending redirect (see _advance_redirect)."""
        if not self._sanitize_pending(pending):
            next_ep.pop('_redirect_pending_remove', None)
            next_ep.pop('_mpv_cmd_uncertain', None)
            return 'failed_after_load'
        return self._advance_redirect(mpv, next_ep, pending)

    def _advance_redirect(self, mpv, next_ep, pending):
        """Drive an appended redirect copy to its verified final state.

        One action per snapshot, verifying by entry id after each:
        move the copy behind the playing entry, remove the old next
        entry, restore any legitimate episode a misdirected
        move/remove (index shifted in the snapshot->command window)
        deleted or displaced, and only then finalize. Bounded: at
        most a fixed number of actions per call, timeouts and
        remove rejections hand back 'remove_pending' for the
        caller's bounded retry, everything else terminal clears the
        pending state so a stale one cannot fire in a later session.
        """
        from collections import Counter

        def finalize():
            next_ep['mpv_cmd'] = pending['new_cmd']
            next_ep.pop('_mpv_cmd_uncertain', None)
            # The filename mpv actually reports for the copy (it may
            # have normalized the resolved URL); later cu matching
            # must use this, not the pre-normalization spelling.
            next_ep['redirect_url'] = pending.get('copy_filename') \
                or pending['ne_re_url']
            next_ep.pop('_redirect_pending_remove', None)
            return 'done'

        def abandon():
            next_ep.pop('_redirect_pending_remove', None)
            next_ep.pop('_mpv_cmd_uncertain', None)
            return 'failed_after_load'

        def restore_cmd(filename):
            # Prefer the episode's own loadfile (force-media-title
            # options intact, so progress keys still match); fall
            # back to a plain append of the filename.
            for ep in getattr(self, 'playlist_data', {}).values():
                cmd = ep.get('mpv_cmd') if isinstance(ep, dict) else None
                if cmd and len(cmd) > 1 and cmd[1] == filename:
                    return list(cmd)
                if isinstance(ep, dict) and ep.get('stream_url') == filename \
                        and cmd:
                    return list(cmd)
            if filename == pending.get('ne_url') and pending.get('old_cmd'):
                return list(pending['old_cmd'])
            return ['loadfile', filename, 'append']

        if not self._sanitize_pending(pending):
            return abandon()
        if pending.get('_abandoning'):
            playlist, error = self._redirect_snapshot(mpv)
            if error == 'exit':
                return 'exit'
            if error:
                return 'remove_pending'
            return self._abandon_redirect_copy(
                mpv, next_ep, pending, playlist)
        if pending.get('_identify'):
            # Post-load snapshot failed earlier: identify the copy
            # from the pre-load baseline before any action.
            playlist, error = self._redirect_snapshot(mpv)
            if error == 'exit':
                return 'exit'
            if error:
                return 'remove_pending'
            copy_index, copy_filename, status = self._identify_copy(
                playlist, pending['_identify'])
            if copy_index is None:
                next_ep.pop('_redirect_pending_remove', None)
                next_ep.pop('_mpv_cmd_uncertain', None)
                # 'none': loadfile never landed, caller may retry
                # the whole redirect. 'ambiguous': duplicate stays,
                # never guess.
                return 'failed' if status == 'none' else 'failed_after_load'
            pending['copy_id'] = self._entry_id(playlist[copy_index])
            pending['copy_filename'] = copy_filename
            pending.pop('_identify', None)
            pending['tracked'] = [
                {'id': self._entry_id(item),
                 'filename': item.get('filename')}
                for item in playlist if isinstance(item, dict)]
            pending['acted'] = False
        # Legacy pending (pre-dates tracked/copy_filename): it was
        # only ever created after the move, so treat it as acted.
        pending.setdefault('copy_filename', pending.get('ne_re_url'))
        pending.setdefault('cu_filenames', ())
        if 'tracked' not in pending:
            pending['acted'] = True
        move_rejected = False
        remove_rejected = False
        timeouts = 0
        for _step in range(12):
            playlist, error = self._redirect_snapshot(mpv)
            if error == 'exit':
                return 'exit'
            if error:
                # State unknown; the copy exists, so this is the
                # retryable pending state, never 'exit'/'done'.
                return 'remove_pending'
            entries = [item if isinstance(item, dict) else {}
                       for item in playlist]
            use_ids = pending.get('cu_id') is not None

            # Locate cu/copy/old, validating filenames against the
            # pending record: an id collision (stale pending, id
            # reuse) must not delete whatever now carries the id.
            if use_ids:
                cu_index = self._find_entry_id(playlist, pending['cu_id'])
                old_index = self._find_entry_id(
                    playlist, pending.get('old_next_id'))
                copy_index = self._find_entry_id(
                    playlist, pending.get('copy_id')) \
                    if pending.get('copy_id') is not None else None
                if cu_index is not None and (
                        entries[cu_index].get('filename')
                        not in pending.get('cu_filenames', ())):
                    logger.error('redirect: cu id filename mismatch, abandon')
                    return abandon()
                if old_index is not None and \
                        entries[old_index].get('filename') != pending['ne_url']:
                    logger.error('redirect: old id filename mismatch, abandon')
                    return abandon()
                if copy_index is not None and entries[copy_index].get(
                        'filename') != pending.get('copy_filename'):
                    logger.error('redirect: copy id filename mismatch, abandon')
                    return abandon()
                if copy_index is None and pending.get('copy_id') is None \
                        and cu_index is not None:
                    # Copy without an id in an otherwise id playlist:
                    # position/filename plus NOT being a tracked
                    # legitimate id. A known-id same-filename entry
                    # inserted at cu+1 is a legit episode, never the
                    # copy (the old position-only check consumed it,
                    # deleted old, and finalized done).
                    known_ids = {identity_key(t.get('id'))
                                 for t in pending.get('tracked') or []
                                 if identity_key(t.get('id')) is not None}
                    copy_had_no_id = any(
                        t.get('filename') == pending.get('copy_filename')
                        and identity_key(t.get('id')) is None
                        for t in pending.get('tracked') or [])
                    occurrences = [
                        i for i, item in enumerate(entries)
                        if item.get('filename')
                        == pending.get('copy_filename')
                        and not item.get('playing')
                        and self._entry_id_key(item) not in known_ids
                        and not (copy_had_no_id
                                 and self._entry_id(item) is not None)]
                    if cu_index + 1 in occurrences:
                        copy_index = cu_index + 1
                    elif len(occurrences) == 1:
                        copy_index = occurrences[0]
                    if copy_index is not None and \
                            self._entry_id(entries[copy_index]) is not None:
                        pending['copy_id'] = self._entry_id(
                            entries[copy_index])
                if old_index is None and pending.get('old_next_id') is None \
                        and cu_index is not None \
                        and copy_index == cu_index + 1 \
                        and cu_index + 2 < len(entries) \
                        and entries[cu_index + 2].get('filename') \
                        == pending['ne_url'] \
                        and not entries[cu_index + 2].get('playing'):
                    # Malformed/legacy pending without old id: old is
                    # only the entry right after the copy; never
                    # finalize with it still in the playlist.
                    old_index = cu_index + 2
                if cu_index is None and pending.get('_cu_restored'):
                    matches = [i for i, item in enumerate(entries)
                               if item.get('filename')
                               in pending.get('cu_filenames', ())]
                    cu_index = matches[0] if len(matches) == 1 else None
            else:
                cu_index = next(
                    (i for i, item in enumerate(entries)
                     if item.get('playing')
                     and item.get('filename')
                     in pending.get('cu_filenames', ())), None)
                if cu_index is None and pending.get('_cu_restored'):
                    matches = [i for i, item in enumerate(entries)
                               if item.get('filename')
                               in pending.get('cu_filenames', ())]
                    cu_index = matches[0] if len(matches) == 1 else None
                copy_index = old_index = None
                if cu_index is not None and pending.get('copy_filename') \
                        == pending['ne_url']:
                    # Same-URL redirect: before our move old is at
                    # cu+1 and copy is the added occurrence elsewhere;
                    # after it, copy/old are cu+1/cu+2 (identical
                    # filenames, either entry satisfies the URL).
                    occurrences = [
                        i for i, item in enumerate(entries)
                        if item.get('filename') == pending['ne_url']
                        and not item.get('playing')]
                    if pending.get('acted') and cu_index + 2 < len(entries) \
                            and entries[cu_index + 1].get('filename') \
                            == pending['ne_url'] \
                            and entries[cu_index + 2].get('filename') \
                            == pending['ne_url']:
                        copy_index, old_index = cu_index + 1, cu_index + 2
                    elif len(occurrences) == 2 and cu_index + 1 in occurrences:
                        old_index = cu_index + 1
                        copy_index = next(i for i in occurrences
                                          if i != old_index)
                    elif len(occurrences) == 1:
                        copy_index = occurrences[0]
                elif cu_index is not None:
                    if cu_index + 1 < len(entries) and entries[
                            cu_index + 1].get('filename') == \
                            pending.get('copy_filename'):
                        copy_index = cu_index + 1
                    else:
                        occurrences = [
                            i for i, item in enumerate(entries)
                            if item.get('filename')
                            == pending.get('copy_filename')
                            and not item.get('playing')]
                        copy_index = occurrences[0] \
                            if len(occurrences) == 1 else None
                    # Old is only ever the entry right after the copy:
                    # searching further for a same-filename entry
                    # deletes a legitimate episode when the old one
                    # is already gone.
                    if copy_index == cu_index + 1 \
                            and cu_index + 2 < len(entries) \
                            and entries[cu_index + 2].get('filename') \
                            == pending['ne_url'] \
                            and not entries[cu_index + 2].get('playing'):
                        old_index = cu_index + 2
                    elif cu_index + 1 < len(entries) \
                            and entries[cu_index + 1].get('filename') \
                            == pending['ne_url'] \
                            and not entries[cu_index + 1].get('playing'):
                        old_index = cu_index + 1

            if cu_index is None or not entries[cu_index].get('playing'):
                if cu_index is not None and pending.get('_cu_restored'):
                    pass  # restored anchor; playback moved on / idle
                elif cu_index is None and pending.get('acted'):
                    # Our misdirected remove hit the playing entry
                    # itself (index shifted in the snapshot->remove
                    # window): restore it like any legit episode
                    # deleted in the action window, instead of
                    # abandoning with copy+old duplicates. Move/remove
                    # hitting cu was repaired; remove hitting cu was
                    # the one unrepaired, highest-loss case.
                    cu_filename = next(
                        (t.get('filename')
                         for t in pending.get('tracked') or []
                         if identity_key(t.get('id')) is not None
                         and identity_key(t.get('id'))
                         == identity_key(pending.get('cu_id'))), None) \
                        or next(iter(pending.get('cu_filenames', ())), None)
                    if not cu_filename:
                        return abandon()
                    # Adoption of a just-restored cu happens in the
                    # _restoring block below once it reappears; if it
                    # already reappeared under a new id, locate above
                    # via _cu_restored would have found it.
                    if pending.get('_restoring', {}).get('filename') \
                            == cu_filename and pending.get(
                                '_restoring', {}).get('attempts', 0) >= 2:
                        pending['_restoring']['attempts'] = 0
                        return 'remove_pending'
                    logger.error('redirect: restoring playing episode '
                                 'deleted in action window')
                    pending['_cu_restored'] = True
                    result = self._restore_redirect_entry(
                        mpv, pending, playlist, cu_filename,
                        restore_cmd(cu_filename))
                    if result == 'exit':
                        return 'exit'
                    if result == 'timeout':
                        timeouts += 1
                        if timeouts > 3:
                            return 'remove_pending'
                    continue
                else:
                    # Playing entry changed (user skipped) or vanished
                    # before our first action: never finalize, and do
                    # not touch anything else by stale identity.
                    logger.error('redirect: playing entry not found, abandon')
                    return abandon()

            if not pending.get('acted'):
                # Respect external edits up to our first action:
                # re-baseline tracked entries/order on this snapshot.
                # But the pair must still be intact -- if something
                # was inserted between cu and old, or the copy is no
                # longer after old, abandon and clean the copy up
                # instead of leapfrogging the user's entry.
                copy_in_place = copy_index == cu_index + 1
                pair_intact = (old_index == cu_index + 1
                               and copy_index is not None
                               and copy_index > cu_index + 1) or (
                                   copy_in_place
                                   and old_index == cu_index + 2)
                if not pair_intact:
                    return self._abandon_redirect_copy(
                        mpv, next_ep, pending, playlist)
                pending['tracked'] = [
                    {'id': self._entry_id(item),
                     'filename': item.get('filename')}
                    for item in entries]

            tracked = pending.get('tracked') or [
                {'id': self._entry_id(item),
                 'filename': item.get('filename')} for item in entries]
            pending['tracked'] = tracked
            # Desired relative order of tracked entries: baseline
            # order with the copy right after cu (old removed at the
            # end). Entries without ids are tracked by filename
            # counts only.
            desired = [dict(t) for t in tracked]
            if pending.get('copy_id') is not None:
                copy_tracked = next(
                    (t for t in desired
                     if identity_key(t.get('id'))
                     == identity_key(pending['copy_id'])), None)
            else:
                copies = [t for t in desired
                          if t.get('filename')
                          == pending.get('copy_filename')]
                if len(copies) == 1:
                    copy_tracked = copies[0]
                elif copies:
                    # Legit same-filename entries carry ids, the
                    # copy does not; in no-id mode the copy was
                    # appended last in the baseline.
                    no_id = [t for t in copies
                             if identity_key(t.get('id')) is None]
                    copy_tracked = no_id[-1] if no_id else copies[-1]
                else:
                    copy_tracked = None
            if copy_tracked is not None:
                # Remove by identity: equal dicts (same filename/id)
                # would remove the old entry instead of the copy.
                desired = [t for t in desired if t is not copy_tracked]
                if pending.get('cu_id') is not None:
                    cu_pos = next(
                        (i for i, t in enumerate(desired)
                         if identity_key(t.get('id'))
                         == identity_key(pending.get('cu_id'))), 0)
                else:
                    cu_pos = next(
                        (i for i, t in enumerate(desired)
                         if t.get('filename')
                         in pending.get('cu_filenames', ())), 0)
                desired.insert(cu_pos + 1, copy_tracked)
            present_id_keys = {self._entry_id_key(item) for item in entries}
            missing = [t for t in tracked
                       if identity_key(t.get('id')) is not None
                       and identity_key(t.get('id')) not in present_id_keys]
            # Filename deficit catches entries without ids (and is a
            # cross-check for id entries). The old entry's absence is
            # the goal, not a deficit.
            baseline_counts = Counter(t.get('filename') for t in tracked)
            current_counts = Counter(item.get('filename') for item in entries)
            if old_index is None:
                baseline_counts[pending['ne_url']] -= 1
            deficit = [name for name, count in baseline_counts.items()
                       if name is not None
                       and current_counts.get(name, 0) < count]
            # The copy/old themselves are handled below, not restored
            # as generic missing episodes.
            special_ids = {identity_key(pending.get(k)) for k in
                           ('cu_id', 'old_next_id', 'copy_id')}
            # A restored entry carries a new id; if the filename
            # count is back to baseline it is present again, even
            # when its new id could not be adopted unambiguously.
            missing_legit = [
                t for t in missing
                if identity_key(t.get('id')) not in special_ids
                and current_counts.get(t.get('filename'), 0)
                < baseline_counts.get(t.get('filename'), 0)]
            deficit_legit = [name for name in deficit
                             if name not in (pending.get('copy_filename'),
                                             pending['ne_url'])]

            # Identify a just-restored entry and adopt its new id
            # into tracked/desired so order repair can place it.
            restoring = pending.get('_restoring')
            if restoring:
                # A restored entry may come back with a normalized
                # filename (trailing slash etc., as the copy can):
                # adopt by new id / added-name diff, not exact
                # filename, or it is restored repeatedly and the
                # deficit never clears.
                new_id_entries = [
                    i for i, item in enumerate(entries)
                    if self._entry_id_key(item) is not None
                    and self._entry_id_key(item)
                    not in restoring.get('before_id_keys', set())]
                matching = [i for i in new_id_entries
                            if entries[i].get('filename')
                            == restoring['filename']]
                adopted = matching[0] if matching else (
                    new_id_entries[0] if len(new_id_entries) == 1 else None)
                before_counts = Counter(restoring.get('before_counts') or {})
                added_names = [name for name in current_counts
                               if current_counts[name] > before_counts[name]]
                count_grew = current_counts.get(
                    restoring['filename'], 0) > restoring.get(
                        'before_count', 0)
                if adopted is not None or count_grew or len(added_names) == 1:
                    actual = entries[adopted].get('filename') \
                        if adopted is not None else (
                            restoring['filename'] if count_grew
                            else added_names[0])
                    new_id = self._entry_id(entries[adopted]) \
                        if adopted is not None else None
                    for t in tracked:
                        if t.get('filename') == restoring['filename'] \
                                and identity_key(t.get('id')) \
                                not in present_id_keys:
                            if new_id is not None:
                                if identity_key(t.get('id')) == identity_key(
                                        pending.get('old_next_id')):
                                    pending['old_next_id'] = new_id
                                if identity_key(t.get('id')) == identity_key(
                                        pending.get('cu_id')):
                                    pending['cu_id'] = new_id
                                t['id'] = new_id
                            t['filename'] = actual
                            break
                    pending.pop('_restoring', None)
                    if restoring['filename'] == pending['ne_url']:
                        # Original next episode is back; copy is gone,
                        # so this is the unredirected degrade, done.
                        return abandon()
                    continue
                if restoring.get('attempts', 0) >= 2:
                    # Not landed twice: hand back to the caller's
                    # bounded pending retry instead of terminal
                    # abandon with copy+old duplicates and the legit
                    # episode lost.
                    logger.error('redirect: restore did not land, '
                                 'retrying as pending')
                    restoring['attempts'] = 0
                    return 'remove_pending'
                # else fall through and restore again

            if missing_legit or deficit_legit:
                # A legitimate episode disappeared after our action:
                # restore it (by its own loadfile when known) before
                # anything else, then re-verify from a fresh snapshot.
                filename = (missing_legit[0].get('filename')
                            if missing_legit else deficit_legit[0])
                if not filename:
                    return abandon()
                logger.error(f'redirect: restoring deleted episode '
                             f'{filename!r}')
                result = self._restore_redirect_entry(
                    mpv, pending, playlist, filename, restore_cmd(filename))
                if result == 'exit':
                    return 'exit'
                if result == 'timeout':
                    timeouts += 1
                    if timeouts > 3:
                        return 'remove_pending'
                continue

            if copy_index is None:
                if old_index is not None:
                    # Our remove (or an external edit) deleted the
                    # copy; the old entry still plays. Degrade to
                    # unredirected -- never finalize.
                    logger.error('redirect: copy gone, old remains; '
                                 'degrading to unredirected')
                    return abandon()
                if pending.get('acted'):
                    # Both gone after our action: the next episode
                    # itself was deleted. Put the original back.
                    logger.error('redirect: copy and old both gone, '
                                 'restoring original next episode')
                    result = self._restore_redirect_entry(
                        mpv, pending, playlist,
                        pending['ne_url'], restore_cmd(pending['ne_url']))
                    if result == 'exit':
                        return 'exit'
                    if result == 'timeout':
                        timeouts += 1
                        if timeouts > 3:
                            return 'remove_pending'
                    continue
                return abandon()

            # Order repair: tracked entries displaced by a
            # misdirected move go back to their desired relative
            # order, one verified move at a time. This also moves
            # the copy into place. Keys are entry ids where they
            # uniquely identify a tracked entry, else filename
            # occurrence keys -- duplicate filenames (copy without
            # id beside legit same-name episodes) must not silently
            # disable order verification while still finalizing.
            desired_id_counts = Counter(
                identity_key(t.get('id')) for t in desired
                if identity_key(t.get('id')) is not None)
            desired_keys_all = []
            name_occ = Counter()
            for t in desired:
                id_key = identity_key(t.get('id'))
                if id_key is not None and desired_id_counts[id_key] == 1 \
                        and id_key in present_id_keys:
                    desired_keys_all.append(('id', id_key))
                else:
                    occ = name_occ[t.get('filename')]
                    name_occ[t.get('filename')] += 1
                    desired_keys_all.append(
                        ('name', t.get('filename'), occ))
            key_of_tracked = {id(t): key for t, key
                              in zip(desired, desired_keys_all)}
            copy_order_key = key_of_tracked.get(id(copy_tracked)) \
                if copy_tracked is not None else None
            cu_tracked = next(
                (t for t in desired
                 if identity_key(t.get('id')) is not None
                 and identity_key(t.get('id'))
                 == identity_key(pending.get('cu_id'))), None) or next(
                (t for t in desired
                 if t.get('filename') in pending.get('cu_filenames', ())),
                None)
            cu_order_key = key_of_tracked.get(id(cu_tracked)) \
                if cu_tracked is not None else None
            old_tracked = next(
                (t for t in desired
                 if identity_key(t.get('id')) is not None
                 and identity_key(t.get('id'))
                 == identity_key(pending.get('old_next_id'))), None) or next(
                # No-id: old is the first ne_url entry in desired
                # (copy_tracked has the copy filename, distinct
                # unless redirect resolved to the same URL).
                (t for t in desired
                 if t.get('filename') == pending['ne_url']
                 and t is not copy_tracked), None)
            old_order_key = key_of_tracked.get(id(old_tracked)) \
                if old_tracked is not None else None
            desired_id_keys = {key[1] for key in desired_keys_all
                               if key[0] == 'id'}
            keys_by_index = {}
            seen_id_keys = set()
            name_occ = Counter()
            for i, item in enumerate(entries):
                id_key = self._entry_id_key(item)
                if i == copy_index and copy_order_key is not None:
                    key = copy_order_key
                elif id_key is not None and id_key in desired_id_keys \
                        and id_key not in seen_id_keys:
                    key = ('id', id_key)
                    seen_id_keys.add(id_key)
                else:
                    occ = name_occ[item.get('filename')]
                    name_occ[item.get('filename')] += 1
                    key = ('name', item.get('filename'), occ)
                keys_by_index[i] = key
            desired_key_set = set(desired_keys_all)
            excluded_keys = {old_order_key} if old_index is None else set()
            current_keys = []
            included = set()
            for i in range(len(entries)):
                key = keys_by_index[i]
                # Extra duplicates (external copy of a tracked id /
                # filename) are ignored for order, not counted
                # twice -- counting them made repair oscillate
                # move/move within the step budget. When old is gone
                # its key is excluded entirely, so a same-filename
                # legit entry is neither moved into old's slot nor
                # then deleted as old.
                if key in desired_key_set and key not in included \
                        and key not in excluded_keys:
                    current_keys.append(key)
                    included.add(key)
            desired_keys = [key for key in desired_keys_all
                            if key in included
                            and key not in excluded_keys]
            if current_keys != desired_keys:
                seen_orders = pending.setdefault('_order_seen', [])
                order_state = tuple(current_keys)
                if order_state in seen_orders:
                    logger.error('redirect: order repair oscillating, '
                                 'handing back as pending')
                    seen_orders.clear()
                    return 'remove_pending'
                pos = next(i for i, key in enumerate(desired_keys)
                           if i >= len(current_keys)
                           or current_keys[i] != key)
                wanted_key = desired_keys[pos]
                if wanted_key == cu_order_key and pos < len(current_keys) \
                        and entries[cu_index].get('playing'):
                    # Never move the playing entry itself: move the
                    # displaced entry that sits in its place to that
                    # entry's desired position instead.
                    wanted_key = current_keys[pos]
                    pos = desired_keys.index(wanted_key)
                from_index = next(
                    i for i in range(len(entries))
                    if keys_by_index[i] == wanted_key)
                if pos == 0:
                    to_index = next(
                        i for i in range(len(entries))
                        if keys_by_index[i] in desired_key_set)
                else:
                    prev_key = desired_keys[pos - 1]
                    to_index = next(
                        i for i in range(len(entries))
                        if keys_by_index[i] == prev_key) + 1
                if from_index != to_index:
                    result = self._redirect_action(
                        mpv, pending, 'playlist-move', from_index, to_index)
                    if result == 'exit':
                        return 'exit'
                    if result == 'timeout':
                        timeouts += 1
                        if timeouts > 3:
                            return 'remove_pending'
                    elif result == 'rejected':
                        if move_rejected:
                            return self._abandon_redirect_copy(
                                mpv, next_ep, pending, playlist)
                        move_rejected = True
                    if result != 'rejected':
                        # Only a move that applied can oscillate; a
                        # rejected move legitimately leaves the same
                        # order state for the retry/abandon path.
                        seen_orders.append(order_state)
                        del seen_orders[:-12]
                    continue
                # from == to despite order mismatch: fall through to
                # copy placement / finalize checks below.
            if copy_index != cu_index + 1:
                result = self._redirect_action(
                    mpv, pending, 'playlist-move', copy_index, cu_index + 1)
                if result == 'exit':
                    return 'exit'
                if result == 'timeout':
                    timeouts += 1
                    if timeouts > 3:
                        return 'remove_pending'
                elif result == 'rejected':
                    if move_rejected:
                        return self._abandon_redirect_copy(
                            mpv, next_ep, pending, playlist)
                    move_rejected = True
                continue

            if old_index is None:
                # Verified final state: copy right after cu, old gone,
                # nothing legitimate missing or displaced.
                if copy_index == cu_index + 1:
                    return finalize()
                continue
            if not use_ids and old_index != cu_index + 2:
                # No-id old not right after the copy: do not guess a
                # same-filename entry further down.
                logger.error('redirect: no-id old not after copy, abandon')
                return abandon()
            if entries[old_index].get('playing'):
                return abandon()
            result = self._redirect_action(
                mpv, pending, 'playlist-remove', old_index)
            if result == 'exit':
                return 'exit'
            if result == 'timeout':
                # May have applied; loop verifies from a snapshot
                # instead of killing the redirect loop.
                timeouts += 1
                if timeouts > 3:
                    return 'remove_pending'
                continue
            if result == 'rejected':
                if remove_rejected:
                    return 'remove_pending'
                # Invalid index may mean the playlist already changed
                # under us (old/copy gone): verify from a snapshot
                # once before handing back the pending state.
                remove_rejected = True
                continue
            # Applied: loop to verify before finalizing.
        logger.error('redirect: advance step budget exhausted')
        return 'remove_pending'

    def _redirect_action(self, mpv, pending, *args):
        """Issue one move/remove; 'ok'/'timeout'/'rejected'/'exit'.

        Marks pending acted before issuing: from here on, missing or
        displaced tracked entries are presumed our doing and get
        repaired rather than re-baselined away.
        """
        pending['acted'] = True
        try:
            mpv.command(*args, timeout=10)
        except TimeoutError:
            return 'timeout'
        except OSError:
            return 'exit'
        except Exception:
            return 'rejected'
        return 'ok'

    def _restore_redirect_entry(self, mpv, pending, playlist, filename, cmd):
        """Loadfile a deleted episode back; verify on next snapshot."""
        from collections import Counter
        pending['acted'] = True
        restoring = pending.get('_restoring') or {}
        pending['_restoring'] = {
            'filename': filename,
            'before_id_keys': {self._entry_id_key(item)
                               for item in playlist
                               if isinstance(item, dict)},
            'before_count': Counter(
                item.get('filename') for item in playlist
                if isinstance(item, dict)).get(filename, 0),
            'before_counts': dict(Counter(
                item.get('filename') for item in playlist
                if isinstance(item, dict))),
            'attempts': restoring.get('attempts', 0) + 1,
        }
        try:
            mpv.command(*cmd, timeout=10)
        except TimeoutError:
            return 'timeout'
        except OSError:
            return 'exit'
        except Exception:
            return 'rejected'
        return 'ok'

    def _abandon_redirect_copy(self, mpv, next_ep, pending, playlist):
        """Remove our copy (verified) and abandon the redirect.

        The cleanup remove has the same snapshot->command window as
        any other: verify afterwards, restore a legitimate episode
        if the remove hit it instead, repair the order of restored
        entries (appending them at the tail swaps episodes), and
        retry from a fresh snapshot a bounded number of times.
        Snapshot/restore timeouts hand back 'remove_pending' with
        the pending record kept (_abandoning) instead of clearing it
        and leaving the copy behind forever.
        """
        from collections import Counter
        if not self._sanitize_pending(pending):
            next_ep.pop('_redirect_pending_remove', None)
            next_ep.pop('_mpv_cmd_uncertain', None)
            return 'failed_after_load'
        pending['_abandoning'] = True
        # Baseline is the first fresh snapshot here, so external
        # edits before cleanup are respected; only deletions the
        # cleanup remove itself causes get restored. It persists in
        # pending so a remove_pending retry keeps the same baseline.
        baseline = pending.get('_abandon_baseline')
        tracked = pending.get('_abandon_tracked')
        restore_attempts = pending.setdefault('_abandon_restores', {})
        for _attempt in range(16):
            playlist, error = self._redirect_snapshot(mpv)
            if error == 'exit':
                return 'exit'
            if error:
                return 'remove_pending'
            if baseline is None:
                baseline = Counter(item.get('filename') for item in playlist
                                   if isinstance(item, dict))
                tracked = [{'id': self._entry_id(item),
                            'filename': item.get('filename')}
                           for item in playlist if isinstance(item, dict)]
                pending['_abandon_baseline'] = dict(baseline)
                pending['_abandon_tracked'] = tracked
            else:
                baseline = Counter(baseline)
                pending['_abandon_baseline'] = dict(baseline)
            entries = [item if isinstance(item, dict) else {}
                       for item in playlist]
            known_ids = {identity_key(t.get('id')) for t in tracked or []
                         if identity_key(t.get('id')) is not None}
            if pending.get('copy_id') is not None:
                copy_index = self._find_entry_id(
                    playlist, pending['copy_id'])
                if copy_index is not None and entries[copy_index].get(
                        'filename') != pending.get('copy_filename'):
                    break  # id collision; do not touch it
            else:
                copy_had_no_id = any(
                    t.get('filename') == pending.get('copy_filename')
                    and identity_key(t.get('id')) is None
                    for t in tracked or [])
                occurrences = [
                    i for i, item in enumerate(entries)
                    if item.get('filename') == pending.get('copy_filename')
                    and not item.get('playing')
                    and self._entry_id_key(item) not in known_ids
                    and not (copy_had_no_id
                             and self._entry_id(item) is not None)]
                copy_index = occurrences[0] if len(occurrences) == 1 else None
                if copy_index is not None and \
                        self._entry_id(entries[copy_index]) is not None:
                    pending['copy_id'] = self._entry_id(
                        entries[copy_index])
            current = Counter(item.get('filename') for item in entries)
            # A restore that came back normalized (new filename) has
            # satisfied its deficit: fold it into the baseline
            # instead of restoring copies forever.
            added_names = [name for name in current
                           if current[name] > baseline[name]
                           and name != pending.get('copy_filename')]
            deficit = [name for name, count in baseline.items()
                       if name is not None
                       and name != pending.get('copy_filename')
                       and current.get(name, 0) < count]
            if deficit and added_names and any(
                    restore_attempts.get(name) for name in deficit):
                name = deficit[0]
                baseline[name] -= 1
                baseline[added_names[0]] += 1
                for t in tracked or []:
                    if t.get('filename') == name and \
                            self._find_entry_id(playlist, t.get('id')) is None:
                        t['filename'] = added_names[0]
                        break
                pending['_abandon_baseline'] = dict(baseline)
                continue
            missing_tracked = [
                t for t in tracked or []
                if identity_key(t.get('id')) is not None
                and self._find_entry_id(playlist, t.get('id')) is None
                and identity_key(t.get('id')) != identity_key(
                    pending.get('copy_id'))
                and current.get(t.get('filename'), 0)
                < baseline.get(t.get('filename'), 0)]
            if deficit or missing_tracked:
                filename = (missing_tracked[0].get('filename')
                            if missing_tracked else deficit[0])
                if not filename:
                    break
                if restore_attempts.get(filename, 0) >= 3:
                    return 'remove_pending'
                restore_attempts[filename] = \
                    restore_attempts.get(filename, 0) + 1
                cmd = ['loadfile', filename, 'append']
                for ep in getattr(self, 'playlist_data', {}).values():
                    ep_cmd = ep.get('mpv_cmd') \
                        if isinstance(ep, dict) else None
                    if ep_cmd and len(ep_cmd) > 1 \
                            and ep_cmd[1] == filename:
                        cmd = list(ep_cmd)
                        break
                    if isinstance(ep, dict) and \
                            ep.get('stream_url') == filename and ep_cmd:
                        cmd = list(ep_cmd)
                        break
                try:
                    mpv.command(*cmd, timeout=10)
                except TimeoutError:
                    continue  # verify from next snapshot
                except OSError:
                    return 'exit'
                except Exception:
                    return 'remove_pending'
                continue
            if copy_index is not None and not entries[copy_index].get('playing'):
                result = self._redirect_action(
                    mpv, pending, 'playlist-remove', copy_index)
                if result == 'exit':
                    return 'exit'
                # Loop verifies copy gone / nothing else deleted.
                continue
            # Copy gone and nothing missing: repair order of the
            # tracked entries (restored ones were appended at the
            # tail). Keys: id where unique/present, else filename
            # occurrence; never move the playing entry.
            desired = [t for t in tracked or []
                       if identity_key(t.get('id')) != identity_key(
                           pending.get('copy_id'))
                       or pending.get('copy_id') is None]
            # Drop the copy's tracked entry (filename match, last
            # occurrence in baseline) when it has no id.
            if pending.get('copy_id') is None:
                for i in range(len(desired) - 1, -1, -1):
                    if desired[i].get('filename') == \
                            pending.get('copy_filename'):
                        del desired[i]
                        break
            present_ids = {self._entry_id_key(item) for item in entries}
            id_counts = Counter(identity_key(t.get('id')) for t in desired
                                if identity_key(t.get('id')) is not None)
            desired_keys = []
            name_occ = Counter()
            for t in desired:
                id_key = identity_key(t.get('id'))
                if id_key is not None and id_counts[id_key] == 1 \
                        and id_key in present_ids:
                    desired_keys.append(('id', id_key))
                else:
                    occ = name_occ[t.get('filename')]
                    name_occ[t.get('filename')] += 1
                    desired_keys.append(('name', t.get('filename'), occ))
            desired_id_keys = {k[1] for k in desired_keys if k[0] == 'id'}
            keys_by_index = {}
            seen_ids = set()
            name_occ = Counter()
            for i, item in enumerate(entries):
                id_key = self._entry_id_key(item)
                if id_key is not None and id_key in desired_id_keys \
                        and id_key not in seen_ids:
                    keys_by_index[i] = ('id', id_key)
                    seen_ids.add(id_key)
                else:
                    occ = name_occ[item.get('filename')]
                    name_occ[item.get('filename')] += 1
                    keys_by_index[i] = ('name', item.get('filename'), occ)
            included = set()
            current_keys = []
            for i in range(len(entries)):
                key = keys_by_index[i]
                if key in desired_keys and key not in included:
                    current_keys.append(key)
                    included.add(key)
            desired_keys = [k for k in desired_keys if k in included]
            if current_keys == desired_keys:
                break
            pos = next(i for i, key in enumerate(desired_keys)
                       if i >= len(current_keys)
                       or current_keys[i] != key)
            wanted = desired_keys[pos]
            playing_index = next(
                (i for i, item in enumerate(entries)
                 if item.get('playing')), None)
            from_index = next(i for i in range(len(entries))
                              if keys_by_index[i] == wanted)
            if from_index == playing_index and pos < len(current_keys):
                wanted = current_keys[pos]
                pos = desired_keys.index(wanted)
                from_index = next(i for i in range(len(entries))
                                  if keys_by_index[i] == wanted)
            if pos == 0:
                to_index = next(i for i in range(len(entries))
                                if keys_by_index[i] in desired_keys)
            else:
                prev = desired_keys[pos - 1]
                to_index = next(i for i in range(len(entries))
                                if keys_by_index[i] == prev) + 1
            if from_index == to_index:
                break
            result = self._redirect_action(
                mpv, pending, 'playlist-move', from_index, to_index)
            if result == 'exit':
                return 'exit'
            if result == 'rejected':
                break
        else:
            return 'remove_pending'
        next_ep.pop('_redirect_pending_remove', None)
        next_ep.pop('_mpv_cmd_uncertain', None)
        return 'failed_after_load'

    def redirect_next_ep_loop(self):
        mpv = self.player_kwargs.get('mpv')
        stream_netloc = urllib.parse.urlparse(self.data['stream_url']).netloc
        if not mpv or not configs.check_str_match(stream_netloc, 'dev', 'redirect_check_host', log=False):
            return
        if len(self.playlist_data) == 1:
            return

        done_list = []
        # Bounded retries for transient redirect failures; a failure
        # after loadfile landed is never retried (see _apply_redirect).
        # Counters are per failure kind: a resolve failure, a stale
        # snapshot and an unavailable playlist are independent
        # transients and must not sum into giving up.
        redirect_attempts = {}

        def counted(key, kind):
            attempt_key = (key, kind)
            redirect_attempts[attempt_key] = \
                redirect_attempts.get(attempt_key, 0) + 1
            return redirect_attempts[attempt_key]
        stop_sec_dict = prefetch_data['stop_sec_dict']
        prefetch_data['on'] = True
        while prefetch_data['on']:
            if self.data.get('gui_without_confirm'):
                return
            # mix_sO 可能造成 index 重复
            # next_ep = [e for e in self.playlist_data.values() if e['index'] == ep['index'] + 1]
            # 字典目前保持插入顺序
            # playlist_data 条目数量可能大于实际数量。(目前 mpv 不会)
            list_playlist_data = list(self.playlist_data.values())
            for key, stop_sec in stop_sec_dict.copy().items():
                ep = self.playlist_data.get(key)
                if not isinstance(ep, dict) or not key or key in done_list:
                    continue
                # Malformed / non-http episode: skip this ep only.
                # Returning killed redirect for every later episode,
                # and total_sec=0 / media_path=None crashed the loop
                # thread outright.
                media_path = ep.get('media_path')
                total_sec = ep.get('total_sec')
                if not isinstance(media_path, str) \
                        or not media_path.startswith('http') \
                        or not isinstance(ep.get('stream_url'), str) \
                        or isinstance(total_sec, bool) \
                        or not isinstance(total_sec, (int, float)) \
                        or not total_sec > 0 \
                        or isinstance(stop_sec, bool) \
                        or not isinstance(stop_sec, (int, float)):
                    done_list.append(key)
                    continue
                if not stop_sec:
                    continue
                if stop_sec / total_sec < 0.5 and total_sec != 86400:
                    continue
                if ep == list_playlist_data[-1]:
                    break
                ep_index = list_playlist_data.index(ep)
                if is_pre_start_episode(list_playlist_data, ep_index):
                    logger.info(f'redirect_next_ep: not support pre ep, skip {ep_index + 1}')
                    done_list.append(key)
                    continue
                next_ep_index = ep_index + 1
                next_ep_key = list(self.playlist_data.keys())[next_ep_index]
                next_ep = list_playlist_data[next_ep_index]
                if not isinstance(next_ep, dict) \
                        or not isinstance(next_ep.get('stream_url'), str):
                    done_list.append(key)
                    continue
                pending = next_ep.get('_redirect_pending_remove')
                if pending:
                    # Copy already in place, only the old-next removal
                    # failed: retry just that step, without resolving
                    # or loadfile-ing another copy. Bounded, then the
                    # duplicate is left rather than retried forever.
                    result = self._retry_redirect_remove(mpv, next_ep, pending)
                    if result == 'exit':
                        logger.info('redirect_next_ep: mpv exception found, exit')
                        return
                    if result == 'remove_pending':
                        attempts = pending.get('attempts')
                        pending['attempts'] = attempts + 1 \
                            if isinstance(attempts, int) else 1
                        logger.info(f"redirect_next_ep: remove retry "
                                    f"{pending['attempts']}")
                        if pending['attempts'] >= 3:
                            next_ep.pop('_redirect_pending_remove', None)
                            done_list.append(key)
                        continue
                    if result == 'failed':
                        # Identify phase proved loadfile never landed:
                        # retry the whole redirect, bounded.
                        if counted(key, 'failed') >= 3:
                            done_list.append(key)
                        continue
                    if result == 'done':
                        logger.info(f"redirect_next_ep: {next_ep['mpv_cmd']}")
                    else:
                        logger.info('redirect_next_ep: pending remove abandoned')
                    done_list.append(key)
                    continue
                try:
                    playlist = mpv.command('get_property', 'playlist', timeout=10)
                except TimeoutError:
                    # Busy mpv, not a dead one: count and retry next
                    # pass instead of killing the loop for the session.
                    attempt = counted(key, 'playlist_unavailable')
                    logger.info(f'redirect_next_ep: playlist timeout, '
                                f'attempt {attempt}')
                    if attempt >= 3:
                        done_list.append(key)
                    continue
                except OSError:
                    logger.info('redirect_next_ep: mpv exception found, exit')
                    return
                except Exception:
                    attempt = counted(key, 'playlist_unavailable')
                    logger.info(f'redirect_next_ep: playlist error, '
                                f'attempt {attempt}')
                    if attempt >= 3:
                        done_list.append(key)
                    continue
                ne_url = next_ep['stream_url']
                cu_url = ep['stream_url']
                cu_re_url = self.data['stream_url'] if ep.get('file_path') == self.data.get('file_path') \
                    else ep.get('redirect_url', '')
                if not isinstance(playlist, list):
                    # Property unavailable / malformed reply: count it
                    # like a stale pass instead of re-resolving every
                    # 5 seconds for the whole session.
                    attempt = counted(key, 'playlist_unavailable')
                    logger.info(f"redirect_next_ep: playlist unavailable, "
                                f"attempt {attempt}")
                    if attempt >= 3:
                        done_list.append(key)
                    continue
                cu_mpv_list = [i for i in playlist if isinstance(i, dict) and i.get('playing')
                               and i.get('filename') in (cu_url, cu_re_url)]
                if not cu_mpv_list:
                    logger.info('redirect_next_ep: mpv cur playing filename not match playlist_data, may need check')
                    # 可能是起播时，集进度超50，在未获取重定向就进入下一集了。导致 stop_sec_dict 有未完成的条目，未进入 done_list。
                    done_list.append(key)
                    continue
                cu_mpv_index = playlist.index(cu_mpv_list[0])
                if cu_mpv_index == (len(playlist) - 1):
                    # Next ep not in mpv playlist yet (adding thread
                    # late / user deleted and may re-add): defer this
                    # ep, bounded -- returning killed redirect for
                    # the whole session.
                    if next_ep_redirect_state(next_ep) == 'defer':
                        if counted(key, 'defer') >= 120:
                            done_list.append(key)
                    elif counted(key, 'next_mismatch') >= 3:
                        done_list.append(key)
                    continue
                next_item = playlist[cu_mpv_index + 1]
                if not isinstance(next_item, dict) or next_item.get('filename') != ne_url:
                    logger.info('redirect_next_ep: mpv next filename not match playlist_data, may need check')
                    if next_ep_redirect_state(next_ep) == 'defer':
                        # Adding thread may not have loadfile'd the
                        # next ep yet; defer, but bounded (120 passes
                        # ~10min) in case adding died without setting
                        # _mpv_cmd_final.
                        if counted(key, 'defer') >= 120:
                            done_list.append(key)
                        continue
                    # Adding is finished and the next entry still is
                    # not ours (user edited the playlist): bounded,
                    # not a 5-second poll for the whole session.
                    if counted(key, 'next_mismatch') >= 3:
                        done_list.append(key)
                    continue
                mpv_cmd = next_ep.get('mpv_cmd')
                if not mpv_cmd:
                    if next_ep_redirect_state(next_ep) == 'defer':
                        # adding 线程可能还没 loadfile 到下一集（或刚发出
                        # 命令、mpv_cmd 尚未赋值），下一轮再试，不要永久放弃。
                        # Bounded like other defers.
                        logger.info('redirect_next_ep: next ep mpv_cmd not ready, defer')
                        if counted(key, 'defer') >= 120:
                            done_list.append(key)
                        continue
                    # 下一集未被 loadfile（如起播集本身），没有可重写的命令。
                    logger.info('redirect_next_ep: next ep has no mpv_cmd, skip')
                    done_list.append(key)
                    continue
                try:
                    if configs.check_str_match(self.data['netloc'], 'dev', 'stream_prefix', log=False):
                        stream_prefix = configs.ini_str_split('dev', 'stream_prefix')[0].strip('/')
                        ne_re_url = get_redirect_url(ne_url.replace(stream_prefix, ''), follow_redirect=True)
                        ne_re_url = f'{stream_prefix}{ne_re_url}'
                    else:
                        ne_re_url = get_redirect_url(ne_url, follow_redirect=True)
                except Exception as e:
                    attempt = counted(key, 'resolve')
                    logger.info(f'redirect_next_ep: resolve failed ({e!r}), '
                                f"attempt {attempt}")
                    if attempt >= 3:
                        done_list.append(key)
                    continue
                result = self._apply_redirect(mpv, ep, next_ep, ne_url, ne_re_url, cu_re_url)
                if result == 'exit':
                    logger.info('redirect_next_ep: mpv exception found, exit')
                    return
                if result == 'stale':
                    # Playlist changed during resolution; next pass
                    # re-evaluates from fresh state instead of acting
                    # on stale indices. Counted: a playlist that keeps
                    # changing (or a snapshot that never validates)
                    # must not trigger a network resolve every pass
                    # for the whole session.
                    attempt = counted(key, 'stale')
                    logger.info(f"redirect_next_ep: playlist changed during "
                                f"resolve, attempt {attempt}")
                    if attempt >= 3:
                        done_list.append(key)
                    continue
                if result == 'remove_pending':
                    pending = next_ep.get('_redirect_pending_remove') or {}
                    attempts = pending.get('attempts')
                    pending['attempts'] = attempts + 1 \
                        if isinstance(attempts, int) else 1
                    logger.info(f"redirect_next_ep: remove failed, retry "
                                f"remove only, attempt {pending['attempts']}")
                    if pending['attempts'] >= 3:
                        next_ep.pop('_redirect_pending_remove', None)
                        done_list.append(key)
                    continue
                if result == 'failed':
                    attempt = counted(key, 'failed')
                    logger.info(f"redirect_next_ep: apply failed, attempt {attempt}")
                    if attempt >= 3:
                        done_list.append(key)
                    continue
                if result == 'done':
                    # finalize() already recorded the filename mpv
                    # actually reports (possibly normalized); do not
                    # overwrite it with the pre-normalization URL.
                    self.playlist_data[next_ep_key].setdefault(
                        'redirect_url', ne_re_url)
                    logger.info(f"redirect_next_ep: {next_ep['mpv_cmd']}")
                else:  # failed_after_load: never retry, would duplicate
                    logger.info('redirect_next_ep: apply failed after loadfile, giving up this ep')
                done_list.append(key)
                # pprint.pprint(mpv.command('get_property', 'playlist'))
            time.sleep(5)

    def prefetch_next_ep_loop(self):
        prefetch_percent = configs.raw.getfloat('playlist', 'prefetch_percent', fallback=100)
        prefetch_type = configs.raw.get('playlist', 'prefetch_type', fallback='null')
        if prefetch_percent == 100:
            return
        if len(self.playlist_data) == 1:
            return
        prefetch_data['on'] = True
        stop_sec_dict = prefetch_data['stop_sec_dict']
        done_list = prefetch_data['done_list']
        prefetch_host = configs.raw.get('playlist', 'prefetch_host', fallback='').replace('，', ',')
        prefetch_path = configs.raw.get('playlist', 'prefetch_path', fallback='').replace('，', ',')
        prefetch_path = tuple(p.strip() for p in prefetch_path.split(',') if p.strip())
        while prefetch_data['on']:
            for key, stop_sec in stop_sec_dict.copy().items():
                ep = self.playlist_data.get(key)
                if not ep:
                    continue
                if not ep['media_path'].startswith('http'):
                    return
                if not key or not stop_sec or key in done_list:
                    continue
                if prefetch_host and not configs.check_str_match(ep['netloc'], 'playlist', 'prefetch_host',
                                                                 log_by=False) or not prefetch_host:
                    return
                if prefetch_path and not any(p in ep['file_path'] for p in prefetch_path):
                    logger.info(f'{ep["file_path"]} not contain {prefetch_path=} skip prefetch')
                    return
                total_sec = ep['total_sec']
                if total_sec == 86400:
                    if mpv := self.player_kwargs.get('mpv'):
                        try:
                            total_sec = mpv.duration or 86400
                        except Exception:
                            logger.info('prefetch_next_ep_loop: mpv exit')
                            break
                position = stop_sec / total_sec
                if position * 100 <= prefetch_percent:
                    continue
                list_playlist_data = list(self.playlist_data.values())
                if ep == list_playlist_data[-1]:
                    logger.warn('prefetch_next_ep_loop: ep == list_playlist_data[-1]')
                    break
                next_ep_index = list_playlist_data.index(ep) + 1
                ep = list_playlist_data[next_ep_index]
                if prefetch_type == 'sequence':
                    ep['gui_cmd'] = 'download_only'
                    self.local_talk.playlist(data=ep)
                elif prefetch_type == 'first_last':
                    # if ep['total_sec'] == 86400:
                    #     # strm 媒体信息 无 -> 有：外挂字幕链接会失效。
                    #     # 持久性缓存时会禁用播放列表：获取媒体信息来加速时的第二集播放。
                    #     self.emby_thin.get_playback_info(ep['item_id'], timeout=60)
                    ep['gui_cmd'] = 'download_not_play'
                    # ep['stream_url'] = get_redirect_url(ep['stream_url'], follow_redirect=True)
                    self.local_talk.playlist(data=ep)
                else:
                    null_file = 'NUL' if os.name == 'nt' else '/dev/null'
                    dl = Downloader(ep['stream_url'], ep['basename'], save_path=null_file, size=ep.get('size'))
                    threading.Thread(target=dl.percent_download, args=(0, 0.08), daemon=True).start()
                    threading.Thread(target=dl.percent_download, args=(0.98, 1), daemon=True).start()
                done_list.append(key)
            time.sleep(5)
        logger.info('prefetch_next_ep_loop: exit')


class PlayerManager(BaseManager, PrefetchManager):

    def playlist_add(self, eps_data=None):
        super().playlist_add(eps_data=eps_data)
        threading.Thread(target=self.prefetch_next_ep_loop, daemon=True).start()
        threading.Thread(target=self.redirect_next_ep_loop, daemon=True).start()
        threading.Thread(target=self.realtime_playing_feedback_loop, daemon=True).start()
