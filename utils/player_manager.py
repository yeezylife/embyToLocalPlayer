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
                key = mpv.command('get_property', 'media-title')
                speed = mpv.command('get_property', 'speed')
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
                key = mpv.command('get_property', 'media-title')
                speed = mpv.command('get_property', 'speed')
                paused = bool(mpv.command('get_property', 'pause'))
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

    def _apply_redirect(self, mpv, ep, next_ep, ne_url, ne_re_url, cu_re_url):
        """Rewrite mpv's next entry to the resolved redirect URL.

        Returns 'done', 'stale' (playlist changed under us before
        loadfile; abandon this pass), 'failed' (loadfile never landed;
        caller may retry a bounded number of times),
        'failed_after_load' (the redirect copy was appended but could
        not be put in place safely; retrying would append duplicates,
        so the caller must not retry), 'remove_pending' (the copy is
        in place and only removing the old next entry failed; the
        caller retries just that step, see _retry_redirect_remove) or
        'exit' (mpv is gone).

        Identity is the mpv playlist entry ``id`` (unique per entry),
        never the filename or a remembered index: the adding thread
        may append/insert and the user may edit the playlist between
        any two IPC commands, and a same-filename legitimate episode
        must not be mistaken for the redirect copy. The copy is the
        entry whose id was not present before loadfile; before move
        and before remove a fresh snapshot re-locates current/old-next/
        copy by id and verifies their relative positions, so a shift
        (insert-at 0, append) is absorbed and a real change degrades
        to abandoning the copy instead of deleting the playing
        episode. IPC has no compare-and-swap, so the window between
        the final snapshot and remove cannot be eliminated, only
        narrowed to one command round-trip.

        Old mpv without entry ids degrades to filename identity with
        the same re-validation; same-filename ambiguity then cannot
        be resolved and the copy is left alone rather than guessed at.
        ``next_ep['mpv_cmd']`` is only rewritten after every step
        succeeded.
        """
        pending = next_ep.get('_redirect_pending_remove')
        if pending:
            return self._retry_redirect_remove(mpv, next_ep, pending)

        def entry_id(item):
            value = item.get('id') if isinstance(item, dict) else None
            if isinstance(value, bool) or not isinstance(value, (int, str)):
                return None
            return value

        def raw_snapshot():
            playlist = mpv.command('get_property', 'playlist')
            return playlist if isinstance(playlist, list) else None

        def locate_pair(playlist):
            cu_index = next(
                (i for i, item in enumerate(playlist)
                 if isinstance(item, dict) and item.get('playing')
                 and item.get('filename') in (ep['stream_url'], cu_re_url)), None)
            if cu_index is None or cu_index + 1 >= len(playlist):
                return None
            next_item = playlist[cu_index + 1]
            if not isinstance(next_item, dict) or next_item.get('filename') != ne_url:
                return None
            return cu_index

        def find_id(playlist, wanted):
            return next((i for i, item in enumerate(playlist)
                         if entry_id(item) == wanted), None)

        def remove_copy_by_id(copy_id):
            """Best-effort removal of our appended copy, by id only."""
            if copy_id is None:
                return
            try:
                playlist = raw_snapshot()
                if playlist is None:
                    return
                index = find_id(playlist, copy_id)
                if index is not None and not playlist[index].get('playing'):
                    mpv.command('playlist-remove', index)
            except Exception:
                pass

        try:
            playlist = raw_snapshot()
        except OSError:
            return 'exit'
        except Exception:
            return 'failed'
        if playlist is None or locate_pair(playlist) is None:
            return 'stale'
        cu_index = locate_pair(playlist)
        known_ids = [entry_id(item) for item in playlist]
        use_ids = (all(value is not None for value in known_ids)
                   and len(set(known_ids)) == len(known_ids))
        cu_id = entry_id(playlist[cu_index]) if use_ids else None
        old_next_id = entry_id(playlist[cu_index + 1]) if use_ids else None
        known_id_set = set(known_ids) if use_ids else set()

        new_cmd = list(next_ep['mpv_cmd'])
        new_cmd[1] = ne_re_url
        try:
            mpv.command(*new_cmd)
        except OSError:
            return 'exit'
        except Exception:
            return 'failed'

        try:
            playlist = raw_snapshot()
        except OSError:
            return 'exit'
        except Exception:
            playlist = None
        if playlist is None:
            return 'failed_after_load'
        if use_ids:
            candidates = [i for i, item in enumerate(playlist)
                          if entry_id(item) is not None
                          and entry_id(item) not in known_id_set
                          and item.get('filename') == ne_re_url]
        else:
            candidates = [i for i, item in enumerate(playlist)
                          if isinstance(item, dict)
                          and item.get('filename') == ne_re_url
                          and not item.get('playing')]
        if len(candidates) != 1:
            # Zero: the copy cannot be identified. More than one: a
            # same-filename entry was appended around ours and there
            # is no way to tell which is the copy -- guessing moves/
            # deletes a legitimate episode, so leave both and give up
            # (a duplicate plays, nothing is lost or reordered).
            return 'failed_after_load'
        copy_id = entry_id(playlist[candidates[0]]) if use_ids else None

        # Re-validate immediately before move, re-locating by id so a
        # shift since loadfile (insert-at 0, appends) is absorbed.
        try:
            playlist = raw_snapshot()
        except OSError:
            return 'exit'
        except Exception:
            playlist = None
        if playlist is None:
            remove_copy_by_id(copy_id)
            return 'failed_after_load'
        if use_ids:
            cu_index = find_id(playlist, cu_id)
            old_index = find_id(playlist, old_next_id)
            copy_index = find_id(playlist, copy_id)
            valid = (cu_index is not None and old_index == cu_index + 1
                     and copy_index is not None and copy_index > cu_index + 1
                     and playlist[cu_index].get('playing'))
        else:
            cu_index = locate_pair(playlist)
            copy_index = candidates[0] if cu_index is not None else None
            valid = (cu_index is not None and copy_index is not None
                     and copy_index > cu_index + 1
                     and copy_index < len(playlist)
                     and playlist[copy_index].get('filename') == ne_re_url)
        if not valid:
            remove_copy_by_id(copy_id)
            return 'failed_after_load'
        try:
            mpv.command('playlist-move', copy_index, cu_index + 1)
        except OSError:
            return 'exit'
        except Exception:
            # The move may have applied despite the error reply; only
            # abandon (and clean up the copy) if it clearly did not.
            try:
                playlist = raw_snapshot()
            except Exception:
                playlist = None
            moved = False
            if playlist is not None and use_ids:
                cu_now = find_id(playlist, cu_id)
                copy_now = find_id(playlist, copy_id)
                moved = cu_now is not None and copy_now == cu_now + 1
            if not moved:
                remove_copy_by_id(copy_id)
                return 'failed_after_load'

        pending = {
            'cu_id': cu_id, 'old_next_id': old_next_id, 'copy_id': copy_id,
            'cu_filenames': (ep['stream_url'], cu_re_url),
            'ne_url': ne_url, 'ne_re_url': ne_re_url,
            'new_cmd': new_cmd, 'attempts': 0,
        }
        next_ep['_redirect_pending_remove'] = pending
        return self._retry_redirect_remove(mpv, next_ep, pending)

    def _retry_redirect_remove(self, mpv, next_ep, pending):
        """Remove the old next entry after the redirect copy is in place.

        Only this step is retried (bounded by the caller): re-running
        the whole redirect would loadfile another copy. Identity and
        relative positions are re-validated from a fresh snapshot, so
        inserts/appends since the move shift indices harmlessly and a
        changed playlist degrades to 'failed_after_load' (duplicate
        left playing) instead of removing the wrong entry.
        """
        def entry_id(item):
            value = item.get('id') if isinstance(item, dict) else None
            if isinstance(value, bool) or not isinstance(value, (int, str)):
                return None
            return value

        def find_id(playlist, wanted):
            return next((i for i, item in enumerate(playlist)
                         if entry_id(item) == wanted), None)

        try:
            playlist = mpv.command('get_property', 'playlist')
        except OSError:
            return 'exit'
        except Exception:
            return 'remove_pending'
        if not isinstance(playlist, list):
            return 'remove_pending'

        if pending.get('cu_id') is not None:
            cu_index = find_id(playlist, pending['cu_id'])
            copy_index = find_id(playlist, pending['copy_id'])
            old_index = find_id(playlist, pending['old_next_id'])
        else:
            cu_index = next(
                (i for i, item in enumerate(playlist)
                 if isinstance(item, dict) and item.get('playing')
                 and item.get('filename') in pending['cu_filenames']), None)
            copy_index = cu_index + 1 if cu_index is not None else None
            if copy_index is not None and not (
                    copy_index < len(playlist)
                    and isinstance(playlist[copy_index], dict)
                    and playlist[copy_index].get('filename') == pending['ne_re_url']):
                copy_index = None
            old_index = next(
                (i for i in range((cu_index or 0) + 2, len(playlist))
                 if isinstance(playlist[i], dict)
                 and playlist[i].get('filename') == pending['ne_url']
                 and not playlist[i].get('playing')), None) \
                if cu_index is not None else None

        def finalize():
            next_ep['mpv_cmd'] = pending['new_cmd']
            next_ep['redirect_url'] = pending['ne_re_url']
            next_ep.pop('_redirect_pending_remove', None)
            return 'done'

        if (cu_index is not None and copy_index == cu_index + 1
                and playlist[cu_index].get('playing') and old_index is None):
            # A previous remove applied despite its error reply.
            return finalize()
        valid = (cu_index is not None and copy_index == cu_index + 1
                 and old_index is not None and old_index > cu_index + 1
                 and playlist[cu_index].get('playing')
                 and not playlist[old_index].get('playing'))
        if not valid:
            next_ep.pop('_redirect_pending_remove', None)
            return 'failed_after_load'
        try:
            mpv.command('playlist-remove', old_index)
        except OSError:
            return 'exit'
        except Exception:
            return 'remove_pending'
        return finalize()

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
        redirect_attempts = {}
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
                if not ep:
                    continue
                if not ep['media_path'].startswith('http'):
                    return
                if not key or not stop_sec or key in done_list:
                    continue
                if stop_sec / ep['total_sec'] < 0.5 and ep['total_sec'] != 86400:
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
                        pending['attempts'] = pending.get('attempts', 0) + 1
                        logger.info(f"redirect_next_ep: remove retry "
                                    f"{pending['attempts']}")
                        if pending['attempts'] >= 3:
                            next_ep.pop('_redirect_pending_remove', None)
                            done_list.append(key)
                        continue
                    if result == 'done':
                        logger.info(f"redirect_next_ep: {next_ep['mpv_cmd']}")
                    else:
                        logger.info('redirect_next_ep: pending remove abandoned')
                    done_list.append(key)
                    continue
                try:
                    playlist = mpv.command('get_property', 'playlist')
                except Exception:
                    logger.info('redirect_next_ep: mpv exception found, exit')
                    return
                ne_url = next_ep['stream_url']
                cu_url = ep['stream_url']
                cu_re_url = self.data['stream_url'] if ep['file_path'] == self.data['file_path'] \
                    else ep.get('redirect_url', '')
                if not isinstance(playlist, list):
                    # Property unavailable / malformed reply: count it
                    # like a stale pass instead of re-resolving every
                    # 5 seconds for the whole session.
                    redirect_attempts[key] = redirect_attempts.get(key, 0) + 1
                    logger.info(f"redirect_next_ep: playlist unavailable, "
                                f"attempt {redirect_attempts[key]}")
                    if redirect_attempts[key] >= 3:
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
                    return
                next_item = playlist[cu_mpv_index + 1]
                if not isinstance(next_item, dict) or next_item.get('filename') != ne_url:
                    logger.info('redirect_next_ep: mpv next filename not match playlist_data, may need check')
                    continue
                mpv_cmd = next_ep.get('mpv_cmd')
                if not mpv_cmd:
                    if next_ep_redirect_state(next_ep) == 'defer':
                        # adding 线程可能还没 loadfile 到下一集（或刚发出
                        # 命令、mpv_cmd 尚未赋值），下一轮再试，不要永久放弃。
                        logger.info('redirect_next_ep: next ep mpv_cmd not ready, defer')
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
                    redirect_attempts[key] = redirect_attempts.get(key, 0) + 1
                    logger.info(f'redirect_next_ep: resolve failed ({e!r}), '
                                f"attempt {redirect_attempts[key]}")
                    if redirect_attempts[key] >= 3:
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
                    redirect_attempts[key] = redirect_attempts.get(key, 0) + 1
                    logger.info(f"redirect_next_ep: playlist changed during "
                                f"resolve, attempt {redirect_attempts[key]}")
                    if redirect_attempts[key] >= 3:
                        done_list.append(key)
                    continue
                if result == 'remove_pending':
                    pending = next_ep.get('_redirect_pending_remove') or {}
                    pending['attempts'] = pending.get('attempts', 0) + 1
                    logger.info(f"redirect_next_ep: remove failed, retry "
                                f"remove only, attempt {pending['attempts']}")
                    if pending['attempts'] >= 3:
                        next_ep.pop('_redirect_pending_remove', None)
                        done_list.append(key)
                    continue
                if result == 'failed':
                    redirect_attempts[key] = redirect_attempts.get(key, 0) + 1
                    logger.info(f"redirect_next_ep: apply failed, attempt {redirect_attempts[key]}")
                    if redirect_attempts[key] >= 3:
                        done_list.append(key)
                    continue
                if result == 'done':
                    self.playlist_data[next_ep_key]['redirect_url'] = ne_re_url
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
