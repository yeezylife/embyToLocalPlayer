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
    def __init__(self, version_filter=''):
        self._version_filter = version_filter

    def get(self, section, option, fallback=''):
        if option == 'version_filter':
            return self._version_filter
        return fallback

    @staticmethod
    def getboolean(section, option, fallback=None):
        return fallback


class _Configs:
    def __init__(self, version_filter='', version_prefer=()):
        self.raw = _Raw(version_filter)
        self._version_prefer = list(version_prefer)

    def ini_str_split(self, section, option):
        return list(self._version_prefer)

    @staticmethod
    def check_str_match(*args, **kwargs):
        return None

    @staticmethod
    def media_title_translate(**kwargs):
        return None


def make_data(**overrides):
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
        'item_id': 'e1a',
        'basename': 'Show S01E01 - 1080p.mkv',
        'media_title': 'Show S01E01 - 1080p.mkv',
        'file_path': '/m/Show S01E01 - 1080p.mkv',
        'media_source_id': 'src-e1a',
        'is_strm': False,
        'is_http_source': False,
        'strm_direct': False,
        'is_http_direct_strm': False,
        'main_ep_info': {'SeasonId': 'season', 'SeriesId': 'series'},
        'episodes_info': [],
    }
    data.update(overrides)
    return data


def run_list_episodes(items, data, configs=None):
    """list_episodes with a fake API; returns (episodes, params, logger)."""
    captured = {}

    class FakeThin:
        def __init__(self, _data):
            pass

        def list_season_eps(self, season_id, params):
            captured['params'] = params
            return {'Items': items}

    fake_logger = mock.Mock()
    with mock.patch.object(data_parser, 'EmbyApiThin', FakeThin), \
            mock.patch.object(data_parser, 'configs', configs or _Configs()), \
            mock.patch.object(data_parser, 'logger', fake_logger):
        episodes = data_parser.list_episodes(data)
    return episodes, captured.get('params', {}), fake_logger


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



class SecondReviewRegressionTest(unittest.TestCase):
    """Cases from the second (adversarial) review of f6de150."""

    @staticmethod
    def item_ids(episodes):
        return [ep['item_id'] for ep in episodes]

    @staticmethod
    def source_ids(episodes):
        return [ep['media_source_id'] for ep in episodes]

    def _mixed_shape_items(self, legacy_first):
        collapsed = item('e1a', 1, 1, '/m/Show S01E01 - 1080p.mkv', [
            source('src-e1a', '/m/Show S01E01 - 1080p.mkv'),
            source('src-e1b', '/m/Show S01E01 - 720p.mkv', item_id='e1b'),
        ])
        legacy = item('e1b', 1, 1, '/m/Show S01E01 - 720p.mkv',
                      [source('src-e1b', '/m/Show S01E01 - 720p.mkv')])
        e2 = item('e2', 1, 2, '/m/Show S01E02 - 1080p.mkv',
                  [source('src-e2', '/m/Show S01E02 - 1080p.mkv')])
        return [legacy, collapsed, e2] if legacy_first else [collapsed, legacy, e2]

    def test_mixed_shape_dedup_collapsed_first(self):
        data = make_data(item_id='e1b', media_source_id='src-e1b',
                         basename='Show S01E01 - 720p.mkv',
                         media_title='Show S01E01 - 720p.mkv',
                         file_path='/m/Show S01E01 - 720p.mkv')
        episodes, _, _ = run_list_episodes(
            self._mixed_shape_items(legacy_first=False), data)
        self.assertEqual(self.item_ids(episodes), ['e1b', 'e2'])

    def test_mixed_shape_dedup_legacy_first(self):
        data = make_data(item_id='e1b', media_source_id='src-e1b',
                         basename='Show S01E01 - 720p.mkv',
                         media_title='Show S01E01 - 720p.mkv',
                         file_path='/m/Show S01E01 - 720p.mkv')
        episodes, _, _ = run_list_episodes(
            self._mixed_shape_items(legacy_first=True), data)
        self.assertEqual(self.item_ids(episodes), ['e1b', 'e2'])

    def test_alternate_without_item_id_or_path_keeps_playing_version(self):
        # The playing alternate has neither ItemId nor Path; it is still
        # streamable by media source id and must not be replaced by the
        # default version.
        items = [
            item('e1', 1, 1, '/m/Show S01E01 - 1080p.mkv', [
                source('src-e1a', '/m/Show S01E01 - 1080p.mkv'),
                source('src-e1b', ''),
            ]),
            item('e2', 1, 2, '/m/Show S01E02 - 1080p.mkv',
                 [source('src-e2', '/m/Show S01E02 - 1080p.mkv')]),
        ]
        data = make_data(item_id='e1', media_source_id='src-e1b',
                         basename='Show S01E01 - 720p.mkv',
                         media_title='Show S01E01 - 720p.mkv',
                         file_path='/m/Show S01E01 - 720p.mkv')
        episodes, _, _ = run_list_episodes(items, data)
        self.assertEqual(self.source_ids(episodes), ['src-e1b', 'src-e2'])
        self.assertIn('MediaSourceId=src-e1b', episodes[0]['stream_url'])

    def test_alternate_without_source_id_is_skipped(self):
        bad = source('', '/m/Show S01E01 - 720p.mkv', item_id='e1b')
        items = [
            item('e1', 1, 1, '/m/Show S01E01 - 1080p.mkv', [
                source('src-e1a', '/m/Show S01E01 - 1080p.mkv'),
                bad,
            ]),
            item('e2', 1, 2, '/m/Show S01E02 - 1080p.mkv',
                 [source('src-e2', '/m/Show S01E02 - 1080p.mkv')]),
        ]
        episodes, _, _ = run_list_episodes(items, make_data(item_id='e1'))
        self.assertEqual(self.source_ids(episodes), ['src-e1a', 'src-e2'])

    def test_remote_alternate_path_construction_and_empty_name(self):
        # Named remote alternate: path spliced from the default source tag.
        # Empty-Name remote alternate: no fake path is spliced; the source
        # is kept by id (here with its own remote Path).
        items = [
            item('e1', 1, 1, '/m/Show S01E01 - 1080p.mkv', [
                source('src-e1a', '/m/Show S01E01 - 1080p.mkv',
                       name='Show S01E01 - 1080p'),
                source('src-e1b', 'http://remote/e1b.mkv',
                       name='Show S01E01 - 720p', item_id='e1b', remote=True),
            ]),
            item('e2', 1, 2, '/m/Show S01E02 - 1080p.mkv', [
                source('src-e2a', '/m/Show S01E02 - 1080p.mkv',
                       name='Show S01E02 - 1080p'),
                source('src-e2b', 'http://remote/e2b.mkv', name='',
                       item_id='e2b', remote=True),
            ]),
        ]
        data = make_data(item_id='e1b', media_source_id='src-e1b',
                         basename='Show S01E01 - 720p.mkv',
                         media_title='Show S01E01 - 720p.mkv',
                         file_path='/m/Show S01E01 - 720p.mkv')
        episodes, _, _ = run_list_episodes(
            items, data, _Configs(version_prefer=['720']))
        self.assertEqual(self.item_ids(episodes), ['e1b', 'e2'])
        self.assertEqual(episodes[0]['file_path'], '/m/Show S01E01 - 720p.mkv')
        # The empty-Name alternate must not appear with a spliced fake path.
        self.assertNotIn('/m/Show S01E02 - .mkv',
                         [ep['file_path'] for ep in episodes])

    def test_remote_alternate_empty_name_and_path_keeps_playing_version(self):
        items = [
            item('e1', 1, 1, '/m/Show S01E01 - 1080p.mkv', [
                source('src-e1a', '/m/Show S01E01 - 1080p.mkv',
                       name='Show S01E01 - 1080p'),
                source('src-e1b', '', name='', item_id='e1b', remote=True),
            ]),
            item('e2', 1, 2, '/m/Show S01E02 - 1080p.mkv',
                 [source('src-e2', '/m/Show S01E02 - 1080p.mkv')]),
        ]
        data = make_data(item_id='e1b', media_source_id='src-e1b',
                         basename='Show S01E01 - 720p.mkv',
                         media_title='Show S01E01 - 720p.mkv',
                         file_path='/m/Show S01E01 - 720p.mkv')
        episodes, _, _ = run_list_episodes(items, data)
        self.assertEqual(self.source_ids(episodes), ['src-e1b', 'src-e2'])
        self.assertEqual(episodes[0]['file_path'], '')

    def test_jellyfin_order_sorted_specials_anchored_no_sortby(self):
        # Jellyfin gets no version_filter pass; the client-side stable sort
        # is its only order guarantee.  S0 keeps its interleaved slot and
        # no SortBy is sent (it would break that interleaving).
        items = [
            item('e2', 1, 2, '/m/Show S01E02.mkv',
                 [source('src-e2', '/m/Show S01E02.mkv')]),
            item('s0', 0, 1, '/m/Show S00E01.mkv',
                 [source('src-s0', '/m/Show S00E01.mkv')]),
            item('e1', 1, 1, '/m/Show S01E01.mkv',
                 [source('src-e1', '/m/Show S01E01.mkv')]),
            item('e3', 1, 3, '/m/Show S01E03.mkv',
                 [source('src-e3', '/m/Show S01E03.mkv')]),
        ]
        data = make_data(
            server='jellyfin', server_version='10.10.0',
            item_id='e1', media_source_id='src-e1',
            basename='Show S01E01.mkv', media_title='Show S01E01.mkv',
            file_path='/m/Show S01E01.mkv',
            main_ep_info={'SeasonId': 'season', 'SeriesId': 'series',
                          'CanDelete': True})
        episodes, params, _ = run_list_episodes(items, data)
        self.assertEqual(self.item_ids(episodes), ['e1', 's0', 'e2', 'e3'])
        self.assertNotIn('SortBy', params)

    def test_dangerous_config_regexes_logged_and_disabled(self):
        items = [
            item('e1a', 1, 1, '/m/Show S01E01 - 1080p.mkv',
                 [source('src-e1a', '/m/Show S01E01 - 1080p.mkv')]),
            item('e1b', 1, 1, '/m/Show S01E01 - 720p.mkv',
                 [source('src-e1b', '/m/Show S01E01 - 720p.mkv')]),
            item('e2a', 1, 2, '/m/Show S01E02 - 1080p.mkv',
                 [source('src-e2a', '/m/Show S01E02 - 1080p.mkv')]),
            item('e2b', 1, 2, '/m/Show S01E02 - 720p.mkv',
                 [source('src-e2b', '/m/Show S01E02 - 720p.mkv')]),
        ]
        configs = _Configs(version_filter=r'(a+)+$',
                           version_prefer=[r'(b*)*', '720'])
        episodes, _, fake_logger = run_list_episodes(
            items, make_data(), configs)
        # Template still collapses to the playing pattern; both dangerous
        # patterns were reported instead of being executed.
        self.assertEqual(self.item_ids(episodes), ['e1a', 'e2a'])
        logged = ' '.join(str(call) for call in fake_logger.error.call_args_list)
        self.assertIn('version_filter', logged)
        self.assertIn('version_prefer', logged)


if __name__ == '__main__':
    unittest.main()
