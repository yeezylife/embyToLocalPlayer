import os
import re
import urllib.parse

from utils.configs import configs, MyLogger
from utils.emby_api_thin import EmbyApiThin
from utils.net_tools import multi_thread_requests, get_redirect_url
from utils.tools import (show_version_info, main_ep_to_title, main_ep_intro_time, logger_setup, version_prefer_emby,
                         match_version_range, sub_via_other_media_version, force_disk_mode_by_path,
                         translate_path_by_ini, debug_beep_win32)
from utils.version_filter import is_dangerous_regex, version_filter

logger = MyLogger()


def _sort_number(value):
    """Int season/episode number, or ``None`` when not plainly numeric.

    Absurd magnitudes count as malformed (``None`` anchors the entry in
    place) instead of tripping Python's int digit limit.
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if abs(value) <= 10 ** 18 else None
    if isinstance(value, float):
        return int(value) if value.is_integer() \
            and abs(value) <= 10 ** 18 else None
    if isinstance(value, str):
        text = value.strip()
        if re.fullmatch(r'[+-]?\d+', text) \
                and len(text.lstrip('+-').lstrip('0')) <= 18:
            return int(text)
    return None


def _sort_episodes_preserving_specials(episodes):
    """Stable-sort numbered episodes, keeping specials in their slots.

    The season request deliberately carries no ``SortBy``: sorting by
    ``IndexNumber`` on the server would interleave S0 specials by their own
    index and ``ParentIndexNumber,IndexNumber`` would move them all to the
    front, both breaking the interleaved-specials (S0 混播) order the
    server returns.  But trusting the server order blindly leaves the
    playlist at the mercy of an unspecified default (Jellyfin has no
    version_filter pass to correct it).  So sort client-side instead:
    regular numbered episodes are stable-sorted by (season, episode) into
    the slots they already occupy, while unnumbered entries and S0
    specials keep their exact positions -- also in a pure S0 season, where
    the server order may be air-date order rather than index order.
    Stability preserves the server order among versions of one episode,
    which the first-source fallback relies on.
    """
    def numbers(ep):
        parent = _sort_number(ep.get('ParentIndexNumber'))
        index = _sort_number(ep.get('IndexNumber'))
        return (parent, index) if parent is not None and index is not None else None

    sortable = [bool((n := numbers(ep))) and n[0] > 0 for ep in episodes]
    ordered = iter(sorted(
        (ep for ep, flag in zip(episodes, sortable) if flag), key=numbers))
    return [next(ordered) if flag else ep
            for ep, flag in zip(episodes, sortable)]


def _get_sub_order_by_ini(_sub_list):
    for _sub in _sub_list:
        _sub['Order'] = configs.check_str_match(
            f"{str(_sub.get('Title', '') + ',' + _sub['DisplayTitle']).lower()}",
            'dev', 'subtitle_priority', log=False, order_only=True)


def subtitle_checker(media_streams, sub_index, mount_disk_mode, log=False):
    sub_inner_idx = 0
    sub_dict = {}
    # sub_index >= 0 选中字幕；-1 未选中字幕；-3 用于播放列表仅检测外挂字幕，内置字幕由播放器决定
    sub_dict_list = [s for s in media_streams if s['Type'] == 'Subtitle']
    sub_ext_list = [s for s in sub_dict_list if s['IsExternal']]
    sub_inner_list = [s for s in sub_dict_list if not s['IsExternal']]

    if sub_index == -1 and not sub_ext_list and sub_inner_list:
        _get_sub_order_by_ini(sub_inner_list)
        sub_inner_match = [i for i in sub_inner_list if i['Order'] != 0]
        if sub_inner_match:  # 可能影响多版本补充备选时的字幕顺序，问题不大，先不管。
            sub_inner_match.sort(key=lambda s: s['Order'])
            sub_inner_match = sub_inner_match[0]
            sub_inner_idx = sub_inner_list.index(sub_inner_match) + 1
            log and logger.info(
                f"subtitles: cuz unspecified and not external -> subtitle_priority: --sid={sub_inner_idx} "
                f"(mpv only): {sub_inner_match.get('Title', '')},{sub_inner_match['DisplayTitle']}")

    if sub_index >= 0:
        sub_dict = media_streams[sub_index]
        select_external = sub_dict.get('IsExternal')
        if not select_external:
            sub_inner_idx = sub_inner_list.index(sub_dict) + 1
        if select_external and mount_disk_mode:
            sub_dict = {}

    if sub_index in (-1, -3) and not mount_disk_mode:
        _get_sub_order_by_ini(sub_ext_list)
        sub_ext_list = [i for i in sub_ext_list if i['Order'] != 0]
        sub_ext_list.sort(key=lambda s: s['Order'])
        sub_dict = sub_ext_list[0] if sub_ext_list else {}
        sub_index = sub_dict.get('Index', sub_index)

    return sub_index, sub_inner_idx, sub_dict

def parse_received_data_emby(received_data):
    extra_data = received_data['extraData']
    show_version_info(extra_data=extra_data)
    main_ep_info = extra_data['mainEpInfo']
    episodes_info = extra_data.get('episodesInfo') or []
    playlist_info = extra_data.get('playlistInfo') or []
    # 随机播放剧集媒体库时，油猴没获取其他集的 Emby 标题，导致第一集回传数据失败，暂不处理。
    emby_title = main_ep_to_title(main_ep_info) if not playlist_info else None
    intro_time = main_ep_intro_time(main_ep_info)
    api_client = received_data['ApiClient']
    url = urllib.parse.urlparse(received_data['playbackUrl'])
    headers = received_data['request'].get('headers', {})
    is_emby = True if '/emby/' in url.path else False
    jellyfin_auth = headers.get('X-Emby-Authorization', headers.get('Authorization')) if not is_emby else ''
    jellyfin_auth = [i.replace('\'', '').replace('"', '').strip().split('=')
                     for i in jellyfin_auth.split(',')] if not is_emby else []
    jellyfin_auth = dict((i[0], i[1]) for i in jellyfin_auth if len(i) == 2)

    query = dict(urllib.parse.parse_qsl(url.query))
    query: dict
    item_id = [str(i) for i in url.path.split('/')]
    item_id = item_id[item_id.index('Items') + 1]
    media_source_id = query.get('MediaSourceId')
    api_key = query['X-Emby-Token'] if is_emby else jellyfin_auth['Token']
    scheme, netloc = api_client['_serverAddress'].split('://')
    device_id = query['X-Emby-Device-Id'] if is_emby else jellyfin_auth['DeviceId']
    sub_index = int(query.get('SubtitleStreamIndex', -1))
    logger_setup(api_key=api_key, netloc=netloc)

    data = received_data['playbackData']
    media_sources = data['MediaSources']
    play_session_id = data['PlaySessionId']
    if media_source_id and media_source_id != 'undefined': # jellyfin 10.10.6
        media_source_info = [i for i in media_sources if i['Id'] == media_source_id][0]
    else:
        media_source_info = version_prefer_emby(media_sources) \
            if len(media_sources) > 1 and is_emby else media_sources[0]
        media_source_id = media_source_info['Id']
    media_sources.sort(key=lambda x: x['Type'] != 'Default')
    default_source_info = media_sources[0]
    # strm 多版本似乎找不到其他版本服务器文件路径，需要额外请求分集数据。不过不需要读盘模式，还好。
    source_path = media_source_info['Path']  # strm 的时候和 file_path 不一致，是 strm 里的地址文本
    file_path = source_path if main_ep_info.get('Type') == 'TvChannel' else  main_ep_info['Path']  # 多版本时候有误，直播源时没有。
    is_strm = file_path != source_path and file_path.endswith('.strm') or media_source_info.get('Container') == 'strm'
    is_http_source =  source_path.startswith('http')
    strm_direct = configs.check_str_match(netloc, 'dev', 'strm_direct_host', log_by=True)
    if not is_strm or (is_strm and not is_http_source):
        file_path = source_path

    if is_strm and is_http_source and len(media_sources) > 1 and media_source_info['Type'] != 'Default':
        source_map = {
            s['Id']: i['Path']
            for i in episodes_info
            for s in i.get('MediaSources', [])
        }  # episodes_info 由油猴拦截点击，手动请求时，会包含多版本条目，此时会解决下方的路径错误问题。4.9 非管理员 可能不全。
        if media_source_id in source_map:
            file_path = source_map[media_source_id]
        else:
            # Season 0/S0E04-ver-a.strm Specials/S0E04-ver-b.strm 这种情况也可能导致路径文件夹名称拼装错误。
            path_prefix, path_suffix = file_path.rsplit(default_source_info['Name'], 1)
            file_path = f'{path_prefix}{media_source_info["Name"]}{path_suffix}'

    # stream_url = f'{scheme}://{netloc}{media_source_info["DirectStreamUrl"]}' # 可能为转码后的链接
    basename = os.path.basename(file_path)
    container = os.path.splitext(file_path)[-1]
    extra_str = '/emby' if is_emby else ''
    server_version = api_client['_serverVersion']
    _a, _b, _c, *_d = [int(i) for i in server_version.split('.')]
    stream_name = 'original' if match_version_range(server_version, ver_range='4.8.0.40-9') else 'stream'
    if media_source_info.get('Container') == 'bluray':  # emby bdmv 根据路径选播放器也够用了，先不管
        container = '.m2ts'
    if media_source_info.get('VideoType') == 'BluRay':  # jellyfin
        stream_name = 'main'
        container = '.m3u8'
        logger.info('WARNING: bluray bdmv found, may trigger transcode')
    stream_url = f'{scheme}://{netloc}{extra_str}/videos/{item_id}/{stream_name}{container}' \
                 f'?DeviceId={device_id}&MediaSourceId={media_source_id}' \
                 f'&PlaySessionId={play_session_id}&api_key={api_key}&Static=true'
    stream_netloc = netloc
    if is_http_direct_strm := is_strm and strm_direct and is_http_source:
        stream_url = source_path
        stream_netloc = urllib.parse.urlparse(stream_url).netloc

    mount_disk_mode = received_data['mountDiskEnable'] == 'true'
    if not mount_disk_mode or is_http_direct_strm:
        stream_url = configs.string_replace_by_ini_pair(stream_url, 'dev', 'stream_redirect')

        if configs.check_str_match(stream_netloc, 'dev', 'redirect_check_host'):
            _stream_url = get_redirect_url(stream_url)
            if stream_url != _stream_url:
                logger.info(f'url redirect found {stream_url}')
                stream_url = _stream_url

        if configs.check_str_match(stream_netloc, 'dev', 'stream_prefix', log=False):
            stream_prefix = configs.ini_str_split('dev', 'stream_prefix')[0].strip('/')
            stream_url = f'{stream_prefix}{stream_url}'

    if is_strm and not strm_direct or is_http_source:
        mount_disk_mode = False
    if not is_http_source and force_disk_mode_by_path(file_path):
        mount_disk_mode = True
    if is_strm and not is_http_source:
        if strm_direct:
            mount_disk_mode = True
        hint = '\nyou may want to set strm_direct_host in ini' if not strm_direct else ''
        logger.info(f'{source_path=}{hint}')

    if mount_disk_mode:  # 肯定不会是 http
        if is_strm:
            if strm_direct:
                media_path = translate_path_by_ini(source_path)
            else:  # strm 文件无法直接播放
                media_path = stream_url
                mount_disk_mode = False
        else:
            media_path = translate_path_by_ini(file_path)
    else:
        if is_strm and strm_direct and not is_http_direct_strm:
            media_path = source_path
        else:
            media_path = stream_url

    media_streams = media_source_info['MediaStreams']
    # mpv 可传递首集内封字幕选中序号，其他播放器由播放器自身规则决定。
    sub_index, sub_inner_idx, sub_dict = subtitle_checker(media_streams, sub_index, mount_disk_mode, log=True)
    sub_jellyfin_str = '' if is_emby \
        else f'{item_id[:8]}-{item_id[8:12]}-{item_id[12:16]}-{item_id[16:20]}-{item_id[20:]}/'
    if sub_dict and sub_inner_idx == 0:
        sub_emby_str = f'/{media_source_id}' if is_emby else ''
        # sub_data = media_source_info['MediaStreams'][sub_index]
        fallback_sub = f'{extra_str}/videos/{sub_jellyfin_str}{item_id}{sub_emby_str}/Subtitles' \
                       f'/{sub_index}/0/Stream.{sub_dict["Codec"]}?api_key={api_key}'
        # pot 240618 不支持 emby DeliveryUrl 的 vtt 格式，实际是 srt。
        sub_delivery_url = sub_dict['Codec'] not in ('sup', 'srt') and sub_dict.get('DeliveryUrl') or fallback_sub
    else:
        sub_delivery_url = None

    if not sub_delivery_url and configs.raw.get('dev', 'sub_extract_priority', fallback='') and main_ep_info:
        if sub_all_match := sub_via_other_media_version(main_ep_info['MediaSources']):
            _sub_source_id, _sub_index, _sub_codec = list(sub_all_match.values())[0]
            if not sub_all_match.get(media_source_id):
                sub_emby_str = f'/{_sub_source_id}' if is_emby else ''
                sub_delivery_url = f'{extra_str}/videos/{sub_jellyfin_str}{item_id}{sub_emby_str}/Subtitles' \
                                   f'/{_sub_index}/0/Stream.{_sub_codec}?api_key={api_key}'
                logger.info(f'other version sub found, url={sub_delivery_url}')
    sub_file = f'{scheme}://{netloc}{sub_delivery_url}' if sub_delivery_url else None
    if '.m3u8' in file_path:
        media_path = stream_url = file_path

    pretty_title = configs.raw.getboolean('dev', 'pretty_title', fallback=True)
    media_title = f'{emby_title}  |  {basename}' if pretty_title and emby_title else basename
    title_trans = configs.media_title_translate(get_trans=True)
    if title_trans:
        media_title = media_title.translate(title_trans)
        _title_trans = {chr(k): v for k, v in title_trans.items()}
        logger.info(f'media_title_translate {_title_trans}')

    seek = query['StartTimeTicks']
    start_sec = int(seek) // (10 ** 7) if seek else 0
    server = 'emby' if is_emby else 'jellyfin'

    fake_name = os.path.splitdrive(file_path)[1].replace('/', '__').replace('\\', '__')
    total_sec = int(media_source_info.get('RunTimeTicks', 0)) // 10 ** 7 or 3600 * 24
    position = start_sec / total_sec
    user_id = query['UserId']
    media_basename = os.path.basename(media_path)
    size = int(media_source_info.get('Size', 0)) or 0

    result = dict(
        server=server,
        mount_disk_mode=mount_disk_mode,
        api_key=api_key,
        scheme=scheme,
        netloc=netloc,
        media_path=media_path,
        start_sec=start_sec,
        sub_file=sub_file,
        media_title=media_title,
        play_session_id=play_session_id,
        device_id=device_id,
        headers=headers,
        item_id=item_id,
        media_source_id=media_source_id,
        file_path=file_path,
        stream_url=stream_url,
        fake_name=fake_name,
        position=position,
        total_sec=total_sec,
        user_id=user_id,
        basename=basename,
        media_basename=media_basename,
        main_ep_info=main_ep_info,
        episodes_info=episodes_info,
        playlist_info=playlist_info,
        intro_start=intro_time.get('intro_start'),
        intro_end=intro_time.get('intro_end'),
        server_version=server_version,
        is_strm=is_strm,
        strm_direct=strm_direct,
        is_http_source=is_http_source,
        source_path=source_path,
        is_http_direct_strm=is_http_direct_strm,
        sub_inner_idx=sub_inner_idx,
        size=size,
    )
    return result


def parse_received_data_plex(received_data):
    extra_data = received_data.get('extraData', {})
    show_version_info(extra_data=extra_data)
    mount_disk_mode = True if received_data['mountDiskEnable'] == 'true' else False
    url = urllib.parse.urlparse(received_data['playbackUrl'])
    query = dict(urllib.parse.parse_qsl(url.query))
    query: dict
    api_key = query['X-Plex-Token']
    client_id = query['X-Plex-Client-Identifier']
    front_end_ver = query['X-Plex-Version']
    netloc = url.netloc
    scheme = url.scheme
    logger_setup(api_key=api_key, netloc=netloc)
    metas = received_data['playbackData']['MediaContainer']['Metadata']
    _file = metas[0]['Media'][0]['Part'][0]['file']
    mount_disk_mode = True if force_disk_mode_by_path(_file) else mount_disk_mode
    base_info_dict = dict(
        server='plex',
        mount_disk_mode=mount_disk_mode,
        api_key=api_key,
        scheme=scheme,
        netloc=netloc,
        client_id=client_id,
        server_version=f'?;front_end/{front_end_ver}'
    )
    res_list = []
    meta_error = False
    title_trans = configs.media_title_translate(get_trans=True)
    for _index, meta in enumerate(metas):
        res = base_info_dict.copy()
        data = meta['Media'][0]
        item_id = data['id']
        duration = data.get('duration')
        if not duration:
            duration = 10 ** 12
            if not meta_error:
                meta_error = True
                logger.info('plex: some metadata missing, external subtitles and other functions may not work')
        file_path = data['Part'][0]['file']
        size = data['Part'][0]['size']
        stream_path = data['Part'][0]['key']
        stream_url = f'{scheme}://{netloc}{stream_path}?download=0&X-Plex-Token={api_key}'
        sub_dict_list = [i for i in data['Part'][0].get('Stream', []) if i.get('streamType') == 3 and i.get('key')]
        sub_selected = None
        sub_key = None
        if _index == 0:
            if sub_selected := [i for i in sub_dict_list if i.get('selected')]:
                sub_key = sub_selected[0].get('key')
        if (_index == 0 and not sub_selected) or _index != 0:
            for _sub in sub_dict_list:
                _sub['order'] = configs.check_str_match(
                    (_sub.get('title', '') + ',' + _sub['displayTitle']).lower(),
                    'dev', 'subtitle_priority', log=False, order_only=True)
            sub_dict_list = [i for i in sub_dict_list if i['order'] != 0]
            sub_dict = sub_dict_list[0] if sub_dict_list else {}
            sub_key = sub_dict.get('key')
        sub_file = f'{scheme}://{netloc}{sub_key}?download=0&X-Plex-Token={api_key}' \
            if not mount_disk_mode and sub_key else None
        media_path = translate_path_by_ini(file_path) if mount_disk_mode else stream_url
        basename = os.path.basename(file_path)
        media_basename = os.path.basename(media_path)
        title = meta.get('title', basename)
        media_title = title if title == basename else f'{title} | {basename}'
        if title_trans:
            media_title = media_title.translate(title_trans)

        seek = meta.get('viewOffset')
        rating_key = meta['ratingKey']
        start_sec = int(seek) // (10 ** 3) if seek and not query.get('extrasPrefixCount') else 0

        fake_name = os.path.splitdrive(file_path)[1].replace('/', '__').replace('\\', '__')
        total_sec = duration // (10 ** 3)
        position = start_sec / total_sec

        provider_ids = [tuple(i['id'].split('://')) for i in meta['Guid']] if meta.get('Guid') else []
        provider_ids = {k.title(): v for (k, v) in provider_ids}

        trakt_emby_ver_dict = dict(
            Type=meta['type'],
            ProviderIds=provider_ids
        )

        playlist_diff_dict = dict(
            basename=basename,
            media_basename=media_basename,
            item_id=item_id,  # 视频流的 ID
            file_path=file_path,
            stream_url=stream_url,
            media_path=media_path,
            fake_name=fake_name,
            total_sec=total_sec,
            sub_file=sub_file,
            index=meta['index'] if meta['type'] == 'episode' else _index,  # 可能会有小数点吗
            size=size
        )

        other_info_dict = dict(
            start_sec=start_sec,
            media_title=media_title,
            duration=duration,
            rating_key=rating_key,
            position=position,
        )
        res.update(trakt_emby_ver_dict)
        res.update(playlist_diff_dict)
        res.update(other_info_dict)
        res_list.append(res)

    result = res_list[0].copy()
    result['list_eps'] = res_list
    return result


def list_episodes_plex(data: dict):
    result = data['list_eps']
    if not data['sub_file'] or data['mount_disk_mode']:
        return result

    scheme = data['scheme']
    netloc = data['netloc']
    api_key = data['api_key']

    key_url_dict = {
        ep['rating_key']: f'{scheme}://{netloc}/library/metadata/{ep["rating_key"]}?X-Plex-Token={api_key}'
        for ep in result if not ep['sub_file']}
    key_sub_dict = multi_thread_requests(key_url_dict, get_json=True)
    logger.info(f'send {len(key_url_dict)} requests to check subtitles')

    for ep in result:
        if ep['sub_file']:
            continue
        streams = key_sub_dict[ep['rating_key']]['MediaContainer']['Metadata'][0]['Media'][0]['Part'][0].get('Stream')
        if not streams:  # strm 没有
            continue
        sub_path = [s['key'] for s in streams if s.get('key')
                    and configs.check_str_match(s.get('displayTitle'), 'playlist', 'subtitle_priority', log=False)]
        sub_file = f'{scheme}://{netloc}{sub_path[0]}?download=0&X-Plex-Token={api_key}' if sub_path else None
        ep['sub_file'] = sub_file
    return result



def list_episodes(data: dict):
    if data['server'] == 'plex':
        return list_episodes_plex(data)
    scheme = data['scheme']
    netloc = data['netloc']
    api_key = data['api_key']
    user_id = data['user_id']
    mount_disk_mode = data['mount_disk_mode']
    extra_str = '/emby' if data['server'] == 'emby' else ''
    device_id, play_session_id = data['device_id'], data['play_session_id']

    emby_thin = EmbyApiThin(data)

    playlist_info = data.get('playlist_info')
    playlist_info and logger.info('playlist_info found, skip version filter and pretty title')
    main_ep_info = data.get('main_ep_info') or emby_thin.get_item(item_id=data['item_id'])

    def fill_data_type_provider_ids(): # sync trakt required
        data.update(main_ep_info)
        return data

    # if video is movie
    if not playlist_info and 'SeasonId' not in main_ep_info:
        return [fill_data_type_provider_ids()]
    season_id = main_ep_info.get('SeasonId')
    stream_name = 'original' if match_version_range(data['server_version'], ver_range='4.8.0.40-9') else 'stream'

    main_ep_basename = data['basename']
    is_strm = data['is_strm']
    is_http_source = data['is_http_source']
    strm_direct = data['strm_direct']
    is_http_direct_strm = data['is_http_direct_strm']

    def strm_file_name_sync(file_path, episodes_data):
        if is_strm and not is_http_source:
            for i in episodes_data:
                sources = i.get('MediaSources') or []
                source_path = sources[0].get('Path') if sources else None
                # A pathless alternate keeps its constructed Path (and
                # container extension); only a real source path syncs.
                if source_path:
                    i['Path'] = source_path

        return episodes_data


    title_intro_map_fail = False

    def title_intro_index_map():
        nonlocal title_intro_map_fail
        _res = _title_map, _start_map, _end_map = {}, {}, {}
        if playlist_info:
            return _res
        episodes_info = data.get('episodes_info') or []
        title_intro_map_fail = not episodes_info

        for ep in episodes_info:
            if ep['SeasonId'] != season_id:  # 影响S0混播，使用频率过低，先不管
                continue
            if 'ParentIndexNumber' not in ep or 'IndexNumber' not in ep:
                title_intro_map_fail = True
                logger.info('disable title_intro_index_map, cuz season or ep index num error found')
                return _res
            if 'IndexNumberEnd' in ep:
                _t = f"{ep['SeriesName']} S{ep['ParentIndexNumber']}" \
                     f":E{ep['IndexNumber']}-{ep['IndexNumberEnd']} - {ep['Name']}"
            else:
                _t = f"{ep['SeriesName']} S{ep['ParentIndexNumber']}:E{ep['IndexNumber']} - {ep['Name']}"
            _key = f"{ep['ParentIndexNumber']}-{ep['IndexNumber']}"
            _title_map[_key] = _t

            if not ep.get('Chapters'):
                continue
            chapters = [i for i in ep['Chapters'][:5] if i.get('MarkerType')
                        and not str(i['StartPositionTicks']).endswith('000000000')
                        and not (i['StartPositionTicks'] == 0 and i['MarkerType'] == 'Chapter')]
            if not chapters or len(chapters) > 2:
                continue
            for i in chapters:
                if i['MarkerType'] == 'IntroStart':
                    _start_map[_key] = i['StartPositionTicks'] // (10 ** 7)
                elif i['MarkerType'] == 'IntroEnd':
                    _end_map[_key] = i['StartPositionTicks'] // (10 ** 7)

        return _res

    title_data, start_data, end_data = title_intro_index_map()
    pretty_title = configs.raw.getboolean('dev', 'pretty_title', fallback=True)
    need_check_inner_sub = {True: -1, False: -3}[bool(data.get('sub_inner_idx'))]

    def parse_item(item, order):
        source_info = item['MediaSources'][0]
        # A default source without Id is identified by its item id (the
        # alternate case is skipped during flattening instead).
        media_source_id = source_info.get('Id') or item['Id']
        # A flattened alternate may have no Path of its own; it is still
        # streamable by item/media-source id, so fall back to the source
        # container/name instead of assuming a path exists.
        file_path = item.get('Path') or ''
        source_path = source_info.get('Path') or ''
        fake_name = os.path.splitdrive(file_path)[1].replace('/', '__').replace('\\', '__')
        item_id = item['Id']
        container = os.path.splitext(file_path)[-1] \
            or os.path.splitext(source_path)[-1] or (
                f".{source_info['Container']}"
                if source_info.get('Container') else '')
        stream_url = f'{scheme}://{netloc}{extra_str}/videos/{item_id}/{stream_name}{container}' \
                     f'?DeviceId={device_id}&MediaSourceId={media_source_id}' \
                     f'&PlaySessionId={play_session_id}&api_key={api_key}&Static=true'
        if is_http_direct_strm:
            stream_url = source_path

        if mount_disk_mode:  # 肯定不会是 http
            if is_strm:
                if strm_direct and source_path:
                    media_path = translate_path_by_ini(source_path)
                else:  # strm 文件无法直接播放
                    media_path = stream_url
            elif file_path:
                media_path = translate_path_by_ini(file_path)
            else:  # 无 Path 的 alternate 只能串流
                media_path = stream_url
        else:
            if is_strm and strm_direct and not is_http_direct_strm:
                media_path = source_path or stream_url
            else:
                media_path = stream_url

        basename = os.path.basename(file_path) \
            or source_info.get('Name') or item.get('Name') or ''
        index = item.get('IndexNumber', 0)
        unique_key = f"{item.get('ParentIndexNumber')}-{index}"
        emby_title = title_data.get(unique_key)
        media_title = f'{emby_title}  |  {basename}' if pretty_title and emby_title else basename
        media_title = media_title.replace('"', '”')
        media_basename = os.path.basename(media_path)
        total_sec = int(source_info.get('RunTimeTicks', 0)) // 10 ** 7 or 3600 * 24
        size = int(source_info.get('Size', 0)) or 0

        media_streams = source_info.get('MediaStreams') or []
        sub_index, sub_inner_idx, sub_dict = subtitle_checker(media_streams, need_check_inner_sub, mount_disk_mode)

        sub_file = None
        if sub_dict and sub_inner_idx == 0:
            sub_file = f'{scheme}://{netloc}/Videos/{item_id}/{media_source_id}/Subtitles' \
                       f'/{sub_dict["Index"]}/Stream{os.path.splitext(sub_dict.get("Path") or "")[-1]}'

        result = data.copy()
        result['Type'] = item.get('Type')
        result['ProviderIds'] = item.get('ProviderIds') or {}
        result['ParentIndexNumber'] = item.get('ParentIndexNumber')
        if not playlist_info:
            result['SeriesId'] = item.get('SeriesId')
            result['SeasonId'] = season_id
        if basename != main_ep_basename:
            for none_key in ['start_sec', 'main_ep_info', 'episodes_info']:
                result[none_key] = None
        else:
            # 因入库时间不同，同一集 ver_a ver_b 的 emby 标题可能不同，网页只会显示 ver_a 的。
            # 起播集标题固定为 ver_a，但通过 version_prefer 实际播放和列表里数据可能为 b，导致回传失败。
            media_title = data['media_title']
        result.update(dict(
            basename=basename,
            media_basename=media_basename,
            item_id=item_id,
            media_source_id=media_source_id,
            file_path=file_path,
            stream_url=stream_url,
            media_path=media_path,
            fake_name=fake_name,
            total_sec=total_sec,
            sub_file=sub_file,
            index=index,
            size=size,  # Jellyfin strm 没有这个键
            media_title=media_title,
            intro_start=start_data.get(unique_key),
            intro_end=end_data.get(unique_key),
            order=order,
            sub_inner_idx=sub_inner_idx,
        ))
        return result

    params = {'Fields': 'MediaSources,Path,ProviderIds,AlternateMediaSources,Chapters'}
    if playlist_info:
        # jellyfin 花絮 疑似也会被当作播放列表数据。
        def chunk_list(lst, chunk_size):
            for i in range(0, len(lst), chunk_size):
                yield lst[i:i + chunk_size]
        # 限制随机播放列表条目数量避免 HTTP Error 414: URI Too Long
        ids = [ep['Id'] for ep in playlist_info][:200]
        _eps_parts = []
        for _ids in chunk_list(ids, 200):
            params.update({'Ids': ','.join(_ids), })
            _episodes = emby_thin.get_items(ids=_ids, params=params)
            _eps_parts.append(_episodes)
        episodes = _eps_parts[0]
        if len(_eps_parts) > 1:
            for _part in _eps_parts[1:]:
                episodes['Items'].extend(_part['Items'])
            logger.info(f'playlist_info items count: {len(ids)}, may too large')

    else:
        params.update({'SeasonId': season_id, })
        series_id = main_ep_info['SeriesId']
        if not season_id:  # Jellyfin 10.10.7 未知季: mainEpInfo 缺失季 id，导致请求失败。10.9.11 10.11.1 正常。
            season_id = series_id
            del params['SeasonId']
            logger.info('playlist: season_id not found fallback to series_id, may leak error')
        # 改用 season_id，避免S0命名不规范导致美化标题失败，不知道会不会影响S0混播。
        # if _ := data['episodes_info']: 可能没有视频数据。
        #     episodes = {'Items': _}
        # else:
        episodes = emby_thin.list_season_eps(season_id=season_id, params=params)
    # dump_json_file(episodes, 'z_playlist_movie.json')
    eps_error = [i for i in episodes['Items']
                 if 'Path' not in i or 'RunTimeTicks' not in i]
    if eps_error:
        # 只记录不禁用：缺 Path 的条目靠 MediaSources 展开/按 source id
        # 串流（正在播放的 alternate 也一样），缺 Name/IndexNumber 的
        # 条目按无编号特典保留；真正无源的条目在下面过滤，全部无源时
        # 才禁用播放列表。
        summary = [f"E{i.get('IndexNumber')}-{i.get('Name') or '?'}"
                   f"-id={i.get('Id')}" for i in eps_error]
        logger.error(f'some ep miss path or runtime data, may leak error\n'
                     f'{summary[:10]}...{len(summary)=}')

    def fill_miss_eps_item(episodes_data):
        if playlist_info:
            return episodes_data
        # Emby 旧版每集每个版本一个条目，新版把所有版本塞进同一集的
        # MediaSources，同一季还可能两种形态混合：逐集扁平化并按 ItemId
        # 去重，旧形态条目与展开的 alternate 不会重复入列。
        # Jellyfin 没有 version_filter 兜底，保持旧的 CanDelete/版本判定：
        # 管理员本就能看到全部条目，4.9 以下也不缺多版本条目，都无需扁平化。
        # 上界写 4.8.99 而不是 4.8：版本比较会补零，'0-4.8' 不含 4.8.x。
        if data['server'] != 'emby' and (main_ep_info.get('CanDelete')
                or match_version_range(data['server_version'], '0-4.8.99')):
            return episodes_data

        # 去重以 media source id 为准：旧形态条目与展开的 alternate 指向
        # 同一个源时只留一份，两种先后顺序都一样。没有 source id 时退回
        # 按条目 Id 去重。
        id_set = set()
        source_id_set = set()
        flat_eps = []

        def already_seen(item_id, source_id):
            return source_id in source_id_set if source_id \
                else item_id in id_set

        def remember(item_id, source_id):
            id_set.add(item_id)
            if source_id:
                source_id_set.add(source_id)

        for ep in episodes_data:
            ep_id = ep.get('Id')
            ep_so = ep.get('MediaSources') or []
            if not ep_so:
                continue
            df_so = ep_so[0]
            # 父条目缺 Path 时用默认源的 Path 补齐，alternate 的拼路径
            # 也以此为基准，正在播放的 alternate 不会整集消失。
            base_path = ep.get('Path') or df_so.get('Path') or ''
            if not already_seen(ep_id, df_so.get('Id')):
                new_item = ep.copy()
                new_item['Path'] = base_path
                new_item['MediaSources'] = [df_so]
                remember(ep_id, df_so.get('Id'))
                flat_eps.append(new_item)
            if len(ep_so) == 1:
                continue
            base_tag = df_so.get('Name', '')
            # 靠 base_tag 拼路径只是 Path 缺失时的补救：本地 alternate
            # 优先用自己的 Path，不能因默认源改名被整批跳过；远程源优先
            # 用拼出的本地形态路径（自己的 Path 可能是远程 URL）。
            path_parts = base_path.rsplit(base_tag, 1) \
                if base_tag and base_tag in base_path else None
            for so in ep_so[1:]:
                source_id = so.get('Id')
                # 没有 source id 就无法串流/标识这个版本，只能跳过；
                # 其余情况一律保留：stream_url 只依赖 item id 与
                # media source id，缺 ItemId 时用父条目 Id（与起播时
                # alternate 源的串流方式一致），缺 Path 时 parse_item
                # 会回退串流。正在播放的版本绝不能因此被换成默认源。
                # 只按 source id 去重：ItemId 与已有条目相同（或两个
                # alternate 共用 ItemId）不是丢弃理由，同集重复条目由
                # version_filter 按集 key 折叠。
                if not source_id or already_seen(so.get('ItemId'), source_id):
                    continue
                so_id = so.get('ItemId') or ep_id
                so_name = so.get('Name') or ''
                constructed = f'{path_parts[0]}{so_name}{path_parts[1]}' \
                    if path_parts and so_name else ''
                if so.get('IsRemote'):
                    # Name 为空时不能拼假路径，退回源自己的 Path。
                    new_path = constructed or so.get('Path') or ''
                else:
                    new_path = so.get('Path') or constructed
                new_item = ep.copy()
                new_item['Path'] = new_path
                new_item['MediaSources'] = [so]
                new_item['Id'] = so_id
                new_item['Size'] = so.get('Size', 0)
                remember(so_id, source_id)
                flat_eps.append(new_item)
        return flat_eps

    # all_ep_ids = list(dict.fromkeys(
    #     so['ItemId'] for ep in episodes['Items'] for so in ep['MediaSources']
    # ))
    # params.update({'Ids': ','.join(all_ep_ids), }) # 4.9.5 无效，非管理员无法查询多版本的id


    # 缺 Path 但有源的条目保留（展开/串流靠 source id）；无源条目无法
    # 播放，直接丢弃。
    episodes = [i for i in episodes['Items'] if i.get('MediaSources')]
    for _ in episodes:
        _['MediaSources'] = sorted(_.get('MediaSources') or [],
                                   key=lambda x: x.get('Type') != 'Default')
    episodes = fill_miss_eps_item(episodes)
    episodes = strm_file_name_sync(data['file_path'], episodes)
    if not playlist_info:
        # 客户端稳定排序（理由见 _sort_episodes_preserving_specials）：
        # 编号集按季/集号排，S0 特典与无编号条目保持服务器给的位置。
        # Jellyfin 不走 version_filter，这一步是它唯一的顺序保障。
        episodes = _sort_episodes_preserving_specials(episodes)
    if data['server'] == 'emby':
        version_filter_re = configs.raw.get('playlist', 'version_filter', fallback='')
        try:
            re.compile(version_filter_re.strip().strip('|'))
        except re.error as e:
            # version_filter 是纯函数不打日志，配置错误在这里提醒；
            # 传空串让它按未配置走模板 + version_prefer。
            logger.error(f'invalid [playlist] version_filter regex: {e}')
            version_filter_re = ''
        else:
            if is_dangerous_regex(version_filter_re.strip().strip('|')):
                logger.error('dangerous [playlist] version_filter regex '
                             '(catastrophic backtracking risk), disabled')
                version_filter_re = ''
        version_prefer_rules = []
        for rule in configs.ini_str_split('dev', 'version_prefer') or []:
            try:
                re.compile(rule)
            except re.error as e:
                logger.error(f'invalid version_prefer regex {rule!r}: {e}')
                continue
            if is_dangerous_regex(rule):
                logger.error(f'dangerous version_prefer regex {rule!r} '
                             '(catastrophic backtracking risk), disabled')
                continue
            version_prefer_rules.append(rule)
        episodes = version_filter(
            episodes,
            file_path=data['file_path'],
            media_source_id=data['media_source_id'],
            playlist=bool(playlist_info),
            version_filter_re=version_filter_re,
            version_prefer=version_prefer_rules,
            version_prefer_enabled=configs.raw.getboolean(
                'dev', 'version_prefer_for_playlist', fallback=True),
        )
    if not episodes:
        logger.error('disable playlist, no playable episode data')
        return [fill_data_type_provider_ids()]
    episodes = [parse_item(i, o) for (o, i) in enumerate(episodes)]

    if title_intro_map_fail:
        debug_beep_win32()
        logger.info('pretty title: title_intro_map_fail')
        _file_path = data['file_path']
        for ep in episodes:
            if ep['file_path'] == _file_path:
                ep['media_title'] = data['media_title']

    stream_redirect = configs.check_str_match(episodes[0]['stream_url'], 'dev', 'stream_redirect', get_pair=True)
    title_trans = configs.media_title_translate(get_trans=True, log=False)
    if stream_redirect or title_trans:
        for i in episodes:
            if stream_redirect:
                i['stream_url'] = i['stream_url'].replace(stream_redirect[0], stream_redirect[1])
                if not mount_disk_mode:
                    i['media_path'] = i['stream_url']
            if title_trans:
                i['media_title'] = i['media_title'].translate(title_trans)

    if configs.check_str_match(netloc, 'dev', 'stream_prefix', log=False):
        stream_prefix = configs.ini_str_split('dev', 'stream_prefix')[0].strip('/')
        for i in episodes:
            if i['stream_url'].startswith(stream_prefix):
                continue
            i['stream_url'] = f"{stream_prefix}{i['stream_url']}"
            if not mount_disk_mode:
                i['media_path'] = i['stream_url']

    return episodes
