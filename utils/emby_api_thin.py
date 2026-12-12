import socket
import time

from utils.configs import MyLogger, configs, USER_AGENT, auth_headers

logger = MyLogger()

class EmbyApiThin:
    hostname = socket.gethostname()
    from utils.net_tools import requests_urllib
    req = staticmethod(requests_urllib)
    from utils.tools import show_version_info
    version = show_version_info()

    def __init__(self, data=None, *, host='', api_key='', user_id='', device_id=''):

        if not data and not all([host, api_key, user_id]):
            raise ValueError('EmbyApiThin: data or host api_key required')
        self.host = host.rstrip('/').split('/web/index')[0]
        self.api_key = api_key
        self.user_id = user_id
        self.device_id = device_id
        self.is_emby = True
        data_headers = {}
        if data:
            self.host = f"{data['scheme']}://{data['netloc']}"
            self.api_key = data['api_key']
            self.user_id = data.get('user_id', '')
            self.device_id = data.get('device_id', '')
            if server := data.get('server'):
                self.is_emby = (server == 'emby')
            data_headers = data['headers']  # 应该是 jellyfin

        self.headers = {'User-Agent': USER_AGENT}
        self.headers.update(auth_headers(
            self.device_id, user_id=self.user_id,
            token=self.api_key, is_emby=self.is_emby))
        # Browser-supplied headers must not override the client
        # identity (that would reintroduce the browser's UA/auth).
        identity = {'user-agent', 'authorization',
                    'x-emby-authorization', 'x-emby-token'}
        self.headers.update({
            key: value for key, value in data_headers.items()
            if isinstance(key, str) and key.lower() not in identity})


    def get(self, path, params=None, get_json=True, user=False, timeout=5):
        ext_str = '/emby' if self.is_emby else ''
        if user:
            ext_str += f'/Users/{self.user_id}'
        url = f'{self.host}{ext_str}/{path}'
        res = self.req(url, params=params, get_json=get_json, headers=self.headers, timeout=timeout)
        return res

    def post(self, path, params=None, _json=None, user=False, timeout=5):
        ext_str = '/emby' if self.is_emby else ''
        if user:
            ext_str += f'/Users/{self.user_id}'
        url = f'{self.host}{ext_str}/{path}'
        res = self.req(url, params=params, _json=_json, method='POST', headers=self.headers, timeout=timeout)
        return res

    def get_playback_info(self, item_id, timeout=15):
        # emby strm 在回传时可以扫出媒体信息，应该是这个请求产生的结果的。
        res = self.get(f'Items/{item_id}/PlaybackInfo', timeout=timeout)
        return res

    def get_resume_items(self):
        params = {
            'Fields': 'MediaStreams,PremiereDate,Path',
            'MediaTypes': 'Video',
            'Limit': '12',
        }
        res = self.get(f'Items/Resume', params=params, user=True)
        return res

    def get_item(self, item_id):
        return self.get(f'Items/{item_id}', user=True)

    def get_items(self, ids, params=None):
        params = params or {}
        params.update({'Ids': ','.join(ids), })
        res = self.get(f'Items', params=params, user=True)
        return res

    def list_season_eps(self, season_id, params):
        # Whole-season payload through a proxy can be slow; the
        # default 5s made the playlist intermittently degrade to
        # the single playing episode.
        return self.get(f'Shows/{season_id}/Episodes', params=params,
                        timeout=15)


    def update_playing(self, data):
        self.post('Sessions/Playing',
                  _json={
                      'ItemId': data['item_id'],
                      'PlaySessionId': data['play_session_id'],
                  })

    def update_stop(self, stop_sec, data):
        ticks = stop_sec * 10 ** 7
        self.post('Sessions/Playing/Stopped',
                  _json={
                      'PositionTicks': ticks,
                      'ItemId': data['item_id'],
                      'PlaySessionId': data['play_session_id'],
                  })

    def change_emby_play_position(self, stop_sec, data):
        if stop_sec > 10 * 60 * 60:
            logger.error('stop_sec error, check it')
            return
        realtime_data = data.get('realtime_data', {})  # 由实时回传功能标记
        if not realtime_data.get('start'):
            # 若省略该请求，低版本 Emby/4.8.0.64 继续观看无法新增条目，高版本 Emby 直接回传失败。
            self.update_playing(data=data)
        if not realtime_data.get('end'):
            self.update_stop(stop_sec=stop_sec, data=data)

    def realtime_playing_request_sender(self, data, cur_sec, method='playing',
                                        event='TimeUpdate', paused=False, speed=1.0):
        url_path = {
            'start': 'Sessions/Playing',
            'playing': 'Sessions/Playing/Progress',
            'end': 'Sessions/Playing/Stopped',
        }[method]
        if method == 'playing' and data.get('total_sec', 0) > 0:
            # 只钳制播放中的心跳：start 事件保留用户明确选择的续播位置。
            # 心跳长期停在 85% 是有意的——完成状态由最后一次 Stopped 决定；
            # 若播放器被强杀导致没有 Stopped，则不会因心跳越过 90% 而误标看完。
            cur_sec = min(cur_sec, data['total_sec'] * 0.85)
        _json = {
            'ItemId': data['item_id'],
            'MediaSourceId': data['media_source_id'],
            'PlaySessionId': data['play_session_id'],
            'PositionTicks': int(cur_sec * 10 ** 7),
            'PlayMethod': 'DirectStream',
            'CanSeek': True,
            'IsPaused': paused,
            'IsMuted': False,
            'PlaybackRate': speed,
            'QueueableMediaTypes': ['Video'],
            'RepeatMode': 'RepeatNone',
        }
        if method == 'playing':
            _json['EventName'] = event
        try:
            self.post(url_path, _json=_json, timeout=10)
            return True
        except Exception as e:
            logger.info(f'playing feedback {method} failed: {e}')
            time.sleep(5)
            return False


class LocalTalk:
    local_uri = configs.local_uri

    def __init__(self):
        from utils.net_tools import requests_urllib

        self.req = requests_urllib

    def post(self, path, data):
        url = f'{self.local_uri}/{path}'
        self.req(url, _json=data)

    def downloader(self, data):
        self.post('dl', data=data)

    def gui(self, data):
        self.post('gui', data=data)

    def playlist(self, data):
        self.post('pl', data=data)
