import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from utils import data_parser  # noqa: E402


def source(src_id, path, name='src', item_id=None, remote=False):
    result = {
        'Id': src_id,
        'Path': path,
        'Name': name,
        'Type': 'Default',
        'RunTimeTicks': 3600 * 10 ** 7,
        'Size': 100,
        'MediaStreams': [],
        'IsRemote': remote,
    }
    if item_id:
        result['ItemId'] = item_id
    return result


def item(item_id, parent, index, path, sources):
    return {
        'Id': item_id,
        'Type': 'Episode',
        'ProviderIds': {},
        'SeriesId': 'series',
        'SeasonId': 'season',
        'ParentIndexNumber': parent,
        'IndexNumber': index,
        'Path': path,
        'RunTimeTicks': 3600 * 10 ** 7,
        'MediaSources': sources,
    }


class _Raw:
    @staticmethod
    def get(section, option, fallback=''):
        return fallback

    @staticmethod
    def getboolean(section, option, fallback=None):
        return fallback


class _Configs:
    raw = _Raw()

    @staticmethod
    def ini_str_split(section, option):
        return []

    @staticmethod
    def check_str_match(*args, **kwargs):
        return None

    @staticmethod
    def media_title_translate(**kwargs):
        return None


class ListEpisodesTest(unittest.TestCase):
    def test_mixed_shape_flattens_and_keeps_server_order(self):
        # E01 arrives in the legacy one-item-per-version shape while E02 is
        # a collapsed item whose default source was renamed (its Name is
        # not part of Path). The local alternate must still be flattened,
        # the S0 special must keep its interleaved position, and string
        # season/episode numbers must not crash anything.
        items = [
            item('e1a', 1, 1, '/m/Show S01E01 - 1080p.mkv',
                 [source('src-e1a', '/m/Show S01E01 - 1080p.mkv')]),
            item('s0', '0', '1', '/m/Show S00E01.mkv',
                 [source('src-s0', '/m/Show S00E01.mkv')]),
            item('e2a', 1, 2, '/m/Show S01E02 - 1080p.mkv', [
                source('src-e2a', '/m/Show S01E02 - 1080p.mkv', name='RENAMED'),
                source('src-e2b', '/m/Show S01E02 - 720p.mkv', item_id='e2b'),
            ]),
            item('e1b', 1, 1, '/m/Show S01E01 - 720p.mkv',
                 [source('src-e1b', '/m/Show S01E01 - 720p.mkv')]),
        ]
        data = {
            'server': 'emby',
            'scheme': 'http',
            'netloc': 'host',
            'api_key': 'key',
            'user_id': 'user',
            'mount_disk_mode': False,
            'device_id': 'device',
            'play_session_id': 'session',
            'server_version': '4.9.0.0',
            'item_id': 'e2b',
            'basename': 'Show S01E02 - 720p.mkv',
            'media_title': 'Show S01E02 - 720p.mkv',
            'file_path': '/m/Show S01E02 - 720p.mkv',
            'media_source_id': 'src-e2b',
            'is_strm': False,
            'is_http_source': False,
            'strm_direct': False,
            'is_http_direct_strm': False,
            'main_ep_info': {'SeasonId': 'season', 'SeriesId': 'series'},
            'episodes_info': [],
        }

        class FakeThin:
            def __init__(self, _data):
                pass

            def list_season_eps(self, season_id, params):
                return {'Items': items}

        with mock.patch.object(data_parser, 'EmbyApiThin', FakeThin), \
                mock.patch.object(data_parser, 'configs', _Configs()), \
                mock.patch.object(data_parser, 'logger', mock.Mock()):
            episodes = data_parser.list_episodes(data)

        self.assertEqual([ep['item_id'] for ep in episodes],
                         ['e1b', 's0', 'e2b'])


if __name__ == '__main__':
    unittest.main()
