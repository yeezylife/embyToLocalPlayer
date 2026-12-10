import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from utils import data_parser  # noqa: E402


def source(src_id, path, name='src', item_id=None, remote=False,
           container=None):
    """Media source dict; ``src_id=None`` / ``path=None`` omit the key."""
    result = {
        'Name': name,
        'Type': 'Default',
        'RunTimeTicks': 3600 * 10 ** 7,
        'Size': 100,
        'MediaStreams': [],
        'IsRemote': remote,
    }
    if src_id is not None:
        result['Id'] = src_id
    if path is not None:
        result['Path'] = path
    if container is not None:
        result['Container'] = container
    if item_id:
        result['ItemId'] = item_id
    return result


def item(item_id, parent, index, path, sources, name='Episode'):
    """Episode item dict; ``path=None`` / ``name=None`` omit the key."""
    result = {
        'Id': item_id,
        'Type': 'Episode',
        'ProviderIds': {},
        'SeriesId': 'series',
        'SeasonId': 'season',
        'ParentIndexNumber': parent,
        'IndexNumber': index,
        'RunTimeTicks': 3600 * 10 ** 7,
        'MediaSources': sources,
    }
    if path is not None:
        result['Path'] = path
    if name is not None:
        result['Name'] = name
    return result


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

    def test_alternate_without_source_id_kept_by_item_id(self):
        bad = source('', '/m/Show S01E01 - 720p.mkv', item_id='e1b')
        items = [
            item('e1', 1, 1, '/m/Show S01E01 - 1080p.mkv', [
                source('src-e1a', '/m/Show S01E01 - 1080p.mkv'),
                bad,
            ]),
            item('e2', 1, 2, '/m/Show S01E02 - 1080p.mkv',
                 [source('src-e2', '/m/Show S01E02 - 1080p.mkv')]),
        ]
        # Playing the default version: the alternate is in the flattened
        # list but filtered out like any sibling.
        episodes, _, _ = run_list_episodes(items, make_data(item_id='e1'))
        self.assertEqual(self.source_ids(episodes), ['src-e1a', 'src-e2'])
        # Playing that alternate (identified by its ItemId): it must not
        # be swapped for the default version.
        data = make_data(item_id='e1b', media_source_id='e1b',
                         basename='Show S01E01 - 720p.mkv',
                         media_title='Show S01E01 - 720p.mkv',
                         file_path='/m/Show S01E01 - 720p.mkv')
        episodes, _, _ = run_list_episodes(items, data)
        self.assertEqual(self.source_ids(episodes), ['e1b', 'src-e2'])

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
        # Prefer also names the empty-Name alternate, proving it was kept
        # and is selectable (not merely absent with a spliced fake path).
        episodes, _, _ = run_list_episodes(
            items, data, _Configs(version_prefer=['720', 'e2b']))
        self.assertEqual(self.item_ids(episodes), ['e1b', 'e2b'])
        self.assertEqual(episodes[0]['file_path'], '/m/Show S01E01 - 720p.mkv')
        self.assertEqual(episodes[1]['file_path'], 'http://remote/e2b.mkv')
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


class ThirdReviewRegressionTest(unittest.TestCase):
    """Cases from the review of b0343ac."""

    @staticmethod
    def item_ids(episodes):
        return [ep['item_id'] for ep in episodes]

    @staticmethod
    def source_ids(episodes):
        return [ep['media_source_id'] for ep in episodes]

    def _two_version_items(self, e1_sources, e1_path='/m/Show S01E01 - 1080p.mkv'):
        return [
            item('e1', 1, 1, e1_path, e1_sources),
            item('e2', 1, 2, '/m/Show S01E02 - 1080p.mkv', [
                source('src-e2a', '/m/Show S01E02 - 1080p.mkv',
                       name='Show S01E02 - 1080p'),
                source('src-e2b', '/m/Show S01E02 - 720p.mkv',
                       name='Show S01E02 - 720p', item_id='e2b'),
            ]),
        ]

    def _playing_720_data(self, **overrides):
        data = make_data(item_id='e1b', media_source_id='src-e1b',
                         basename='Show S01E01 - 720p.mkv',
                         media_title='Show S01E01 - 720p.mkv',
                         file_path='/m/Show S01E01 - 720p.mkv')
        data.update(overrides)
        return data

    # -- H1: strm + pathless alternate -------------------------------------
    def test_strm_pathless_alternate_keeps_constructed_path(self):
        for alt_path in (None, ''):
            with self.subTest(alt_path=alt_path):
                items = self._two_version_items([
                    source('src-e1a', '/m/Show S01E01 - 1080p.mkv',
                           name='Show S01E01 - 1080p'),
                    source('src-e1b', alt_path,
                           name='Show S01E01 - 720p', item_id='e1b'),
                ])
                data = self._playing_720_data(is_strm=True)
                episodes, _, _ = run_list_episodes(items, data)
                self.assertEqual(self.source_ids(episodes),
                                 ['src-e1b', 'src-e2b'])
                self.assertEqual(episodes[0]['file_path'],
                                 '/m/Show S01E01 - 720p.mkv')
                self.assertIn('/original.mkv?', episodes[0]['stream_url'])

    # -- M1: alternate ItemId collision must not drop the playing version --
    def test_alternate_item_id_colliding_with_item_keeps_playing(self):
        items = self._two_version_items([
            source('src-e1a', '/m/Show S01E01 - 1080p.mkv'),
            source('src-e1b', '/m/Show S01E01 - 720p.mkv', item_id='e1'),
        ])
        episodes, _, _ = run_list_episodes(items, self._playing_720_data())
        self.assertEqual(self.source_ids(episodes), ['src-e1b', 'src-e2b'])

    def test_two_alternates_sharing_item_id_keep_playing(self):
        items = self._two_version_items([
            source('src-e1a', '/m/Show S01E01 - 1080p.mkv'),
            source('src-e1x', '/m/Show S01E01 - 480p.mkv', item_id='e1x'),
            source('src-e1b', '/m/Show S01E01 - 720p.mkv', item_id='e1x'),
        ])
        episodes, _, _ = run_list_episodes(items, self._playing_720_data())
        self.assertEqual(self.source_ids(episodes), ['src-e1b', 'src-e2b'])

    # -- M2: parent item without Path --------------------------------------
    def test_parent_without_path_playing_alternate_survives(self):
        items = self._two_version_items([
            source('src-e1a', '/m/Show S01E01 - 1080p.mkv',
                   name='Show S01E01 - 1080p'),
            source('src-e1b', '/m/Show S01E01 - 720p.mkv',
                   name='Show S01E01 - 720p', item_id='e1b'),
        ], e1_path=None)
        episodes, _, _ = run_list_episodes(items, self._playing_720_data())
        self.assertEqual(self.source_ids(episodes), ['src-e1b', 'src-e2b'])

    def test_parent_and_alternate_without_path_playing_survives(self):
        items = self._two_version_items([
            source('src-e1a', '/m/Show S01E01 - 1080p.mkv',
                   name='Show S01E01 - 1080p'),
            source('src-e1b', None, name='Show S01E01 - 720p',
                   item_id='e1b', container='mkv'),
        ], e1_path=None)
        episodes, _, _ = run_list_episodes(items, self._playing_720_data())
        self.assertEqual(self.source_ids(episodes), ['src-e1b', 'src-e2b'])
        self.assertIn('/original.mkv?', episodes[0]['stream_url'])

    # -- L4: pure S0 season keeps server order ------------------------------
    def test_pure_s0_season_keeps_server_order(self):
        items = [
            item('s3', 0, 3, '/m/SP3.mkv', [source('src-s3', '/m/SP3.mkv')]),
            item('s1', 0, 1, '/m/SP1.mkv', [source('src-s1', '/m/SP1.mkv')]),
            item('s2', 0, 2, '/m/SP2.mkv', [source('src-s2', '/m/SP2.mkv')]),
        ]
        data = make_data(
            server='jellyfin', server_version='10.10.0',
            item_id='s3', media_source_id='src-s3',
            basename='SP3.mkv', media_title='SP3.mkv',
            file_path='/m/SP3.mkv',
            main_ep_info={'SeasonId': 'season', 'SeriesId': 'series',
                          'CanDelete': True})
        episodes, _, _ = run_list_episodes(items, data)
        self.assertEqual(self.item_ids(episodes), ['s3', 's1', 's2'])

    # -- L5: default source without Id --------------------------------------
    def test_default_source_without_id_falls_back_to_item_id(self):
        items = self._two_version_items([
            source(None, '/m/Show S01E01 - 1080p.mkv'),
            source('src-e1b', '/m/Show S01E01 - 720p.mkv', item_id='e1b'),
        ])
        data = make_data(item_id='e1', media_source_id='e1')
        episodes, _, _ = run_list_episodes(items, data)
        self.assertEqual(self.source_ids(episodes), ['e1', 'src-e2a'])
        self.assertIn('MediaSourceId=e1', episodes[0]['stream_url'])

    # -- L6: eps_error guard must not crash ---------------------------------
    def test_item_without_path_or_sources_is_dropped_not_crash(self):
        items = [
            item('bad', 1, 9, None, []),
            item('e1', 1, 1, '/m/Show S01E01 - 1080p.mkv',
                 [source('src-e1a', '/m/Show S01E01 - 1080p.mkv')]),
            item('e2', 1, 2, '/m/Show S01E02 - 1080p.mkv',
                 [source('src-e2', '/m/Show S01E02 - 1080p.mkv')]),
        ]
        episodes, _, _ = run_list_episodes(items, make_data(item_id='e1'))
        self.assertEqual(self.item_ids(episodes), ['e1', 'e2'])

    def test_all_items_without_path_or_sources_disables_playlist(self):
        items = [item('bad1', 1, 1, None, []),
                 item('bad2', 1, 2, None, [], name=None)]
        episodes, _, _ = run_list_episodes(items, make_data(item_id='e1'))
        self.assertEqual(len(episodes), 1)
        self.assertEqual(episodes[0]['item_id'], 'e1')

    def test_item_without_name_or_path_kept_via_source(self):
        items = [
            item('e1', 1, 1, '/m/Show S01E01 - 1080p.mkv',
                 [source('src-e1a', '/m/Show S01E01 - 1080p.mkv')]),
            item('e2', 1, 2, None,
                 [source('src-e2', '/m/Show S01E02 - 1080p.mkv')],
                 name=None),
        ]
        episodes, _, _ = run_list_episodes(items, make_data(item_id='e1'))
        self.assertEqual(self.item_ids(episodes), ['e1', 'e2'])
        self.assertEqual(episodes[1]['file_path'],
                         '/m/Show S01E02 - 1080p.mkv')

    def test_sort_number_huge_string_does_not_raise(self):
        self.assertIsNone(data_parser._sort_number('9' * 5000))
        self.assertIsNone(data_parser._sort_number(10 ** 5000))
        self.assertEqual(data_parser._sort_number('007'), 7)


class FourthReviewRegressionTest(unittest.TestCase):
    """Cases from the fourth review of 7adcc06."""

    @staticmethod
    def item_ids(episodes):
        return [ep['item_id'] for ep in episodes]

    @staticmethod
    def source_ids(episodes):
        return [ep['media_source_id'] for ep in episodes]

    def _playing_720_data(self, **overrides):
        data = make_data(item_id='e1b', media_source_id='src-e1b',
                         basename='Show S01E01 - 720p.mkv',
                         media_title='Show S01E01 - 720p.mkv',
                         file_path='/m/Show S01E01 - 720p.mkv',
                         start_sec=123)
        data.update(overrides)
        return data

    # -- M1: huge numbers downstream ---------------------------------------
    def test_huge_episode_number_does_not_crash_playlist(self):
        huge = 10 ** 5000
        items = [
            item('e1', 1, huge, '/m/Show - 1080p.mkv',
                 [source('src-e1a', '/m/Show - 1080p.mkv')]),
            item('e2', 1, 2, None, []),  # eps_error summary path
        ]
        items[1]['MediaSources'] = [source('src-e2', '/m/Show S01E02.mkv')]
        items[1]['IndexNumber'] = huge + 1
        data = make_data(item_id='e1', media_source_id='src-e1a',
                         episodes_info=[{
                             'SeasonId': 'season', 'SeriesName': 'Show',
                             'ParentIndexNumber': 1, 'IndexNumber': huge,
                             'Name': 'Huge',
                             'Chapters': [{'MarkerType': 'IntroStart',
                                           'StartPositionTicks': 5 * 10 ** 7}],
                         }])
        episodes, _, _ = run_list_episodes(items, data)
        self.assertEqual(self.item_ids(episodes), ['e1', 'e2'])

    def test_title_map_key_normalization_and_special_skip(self):
        items = [
            item('e1', 1, 1, '/m/Show S01E01.mkv',
                 [source('src-e1a', '/m/Show S01E01.mkv')]),
            item('e2', 1, 2, '/m/Show S01E02.mkv',
                 [source('src-e2', '/m/Show S01E02.mkv')]),
        ]
        data = make_data(item_id='e2', media_source_id='src-e2',
                         basename='Show S01E02.mkv',
                         media_title='Show S01E02.mkv',
                         file_path='/m/Show S01E02.mkv',
                         episodes_info=[
            {'SeasonId': 'season', 'SeriesName': 'Show',
             'ParentIndexNumber': '01', 'IndexNumber': '01',
             'Name': 'First', 'Chapters': []},
            {'SeasonId': 'season', 'SeriesName': 'Show',
             'ParentIndexNumber': None, 'IndexNumber': None,
             'Name': 'Special', 'Chapters': 'bad'},
            {'SeasonId': 'season', 'SeriesName': 'Show',
             'ParentIndexNumber': 1, 'IndexNumber': 2.0,
             'Name': 'Second',
             'Chapters': [{'MarkerType': 'IntroStart',
                           'StartPositionTicks': 'bad'}]},
        ])
        episodes, _, _ = run_list_episodes(items, data)
        self.assertIn('First', episodes[0]['media_title'])

    # -- M2: dedup scope and id types ---------------------------------------
    def test_cross_episode_same_source_id_keeps_both_episodes(self):
        items = [
            item('e1', 1, 1, '/m/Show S01E01 - 1080p.mkv',
                 [source('shared', '/m/Show S01E01 - 1080p.mkv')]),
            item('e2', 1, 2, '/m/Show S01E02 - 1080p.mkv',
                 [source('shared', '/m/Show S01E02 - 1080p.mkv')]),
        ]
        data = make_data(item_id='e2', media_source_id='shared',
                         basename='Show S01E02 - 1080p.mkv',
                         media_title='Show S01E02 - 1080p.mkv',
                         file_path='/m/Show S01E02 - 1080p.mkv')
        episodes, _, _ = run_list_episodes(items, data)
        self.assertEqual(self.item_ids(episodes), ['e1', 'e2'])

    def test_alternate_item_id_does_not_kill_later_idless_default(self):
        items = [
            item('e1', 1, 1, '/m/Show S01E01 - 1080p.mkv', [
                source('src-e1a', '/m/Show S01E01 - 1080p.mkv'),
                source('src-e1b', '/m/Show S01E01 - 720p.mkv',
                       item_id='e2'),
            ]),
            item('e2', 1, 2, '/m/Show S01E02 - 1080p.mkv',
                 [source(None, '/m/Show S01E02 - 1080p.mkv')]),
        ]
        episodes, _, _ = run_list_episodes(
            items, self._playing_720_data())
        self.assertEqual(self.source_ids(episodes), ['src-e1b', 'e2'])

    def test_int_source_id_matches_string_media_source_id(self):
        items = [
            item('e1', 1, 1, '/m/Show S01E01 - 1080p.mkv', [
                source(111, '/m/Show S01E01 - 1080p.mkv'),
                source(222, '/m/Show S01E01 - 720p.mkv', item_id='e1b'),
            ]),
            item('e2', 1, 2, '/m/Show S01E02 - 1080p.mkv',
                 [source(333, '/m/Show S01E02 - 1080p.mkv')]),
        ]
        data = self._playing_720_data(media_source_id='222')
        episodes, _, _ = run_list_episodes(items, data)
        self.assertEqual(self.source_ids(episodes), ['222', '333'])

    def test_idless_default_found_by_id_when_path_translated(self):
        # The idless default is listed after its sibling, so only the
        # item-id identity (not first-source fallback) can keep it as
        # the playing version when the path no longer matches.
        items = [
            item('e1b', 1, 1, '/m/Show S01E01 - 720p.mkv',
                 [source('src-e1b', '/m/Show S01E01 - 720p.mkv')]),
            item('e1', 1, 1, '/m/Show S01E01 - 1080p.mkv', [
                source(None, '/m/Show S01E01 - 1080p.mkv'),
                source('src-e1b', '/m/Show S01E01 - 720p.mkv',
                       item_id='e1b'),
            ]),
            item('e2', 1, 2, '/m/Show S01E02 - 1080p.mkv', [
                source('src-e2a', '/m/Show S01E02 - 1080p.mkv'),
                source('src-e2b', '/m/Show S01E02 - 720p.mkv',
                       item_id='e2b'),
            ]),
        ]
        data = make_data(item_id='e1', media_source_id='e1',
                         file_path='/converted/renamed.mkv')
        episodes, _, _ = run_list_episodes(
            items, data, _Configs(version_prefer=['1080']))
        self.assertEqual(self.source_ids(episodes), ['e1', 'src-e2a'])

    # -- M3: malformed data --------------------------------------------------
    def test_malformed_media_sources_and_fields_do_not_crash(self):
        bad_sources = item('bad', 1, 9, '/m/Bad.mkv', [None, 'x'])
        dict_sources = item('bad2', 1, 10, '/m/Bad2.mkv', {'Id': 'x'})
        e1 = item('e1', 1, 1, '/m/Show S01E01 - 1080p.mkv', [
            source('src-e1a', '/m/Show S01E01 - 1080p.mkv')])
        e1['MediaSources'][0]['RunTimeTicks'] = None
        e1['MediaSources'][0]['Size'] = 'not-a-number'
        e2 = item('e2', 1, 2, 12345, [
            source('src-e2', None, name=999)])
        e2['MediaSources'][0]['RunTimeTicks'] = '36000000000'
        episodes, _, _ = run_list_episodes(
            [bad_sources, dict_sources, e1, e2], make_data(item_id='e1'))
        self.assertEqual(self.item_ids(episodes), ['e1', 'e2'])
        self.assertEqual(episodes[0]['size'], 0)
        self.assertGreater(episodes[0]['total_sec'], 0)

    # -- M4: identity, not basename ------------------------------------------
    def test_pathless_alternate_keeps_start_sec_and_title(self):
        items = [
            item('e1', 1, 1, '/m/Show S01E01 - 1080p.mkv', [
                source('src-e1a', '/m/Show S01E01 - 1080p.mkv'),
                source('src-e1b', '', name='Show S01E01 - 720p',
                       item_id='e1b'),
            ]),
            item('e2', 1, 2, '/m/Show S01E02 - 1080p.mkv',
                 [source('src-e2', '/m/Show S01E02 - 1080p.mkv')]),
        ]
        episodes, _, _ = run_list_episodes(
            items, self._playing_720_data())
        self.assertEqual(episodes[0]['start_sec'], 123)
        self.assertEqual(episodes[0]['media_title'],
                         'Show S01E01 - 720p.mkv')

    def test_same_basename_other_episode_does_not_inherit_start_sec(self):
        items = [
            item('e1', 1, 1, '/a/Show S01E01 - 720p.mkv',
                 [source('src-e1b', '/a/Show S01E01 - 720p.mkv')]),
            item('e2', 1, 2, '/b/Show S01E01 - 720p.mkv',
                 [source('src-e2', '/b/Show S01E01 - 720p.mkv')]),
        ]
        episodes, _, _ = run_list_episodes(
            items, self._playing_720_data(item_id='e1'))
        self.assertEqual(episodes[0]['start_sec'], 123)
        self.assertIsNone(episodes[1]['start_sec'])

    # -- M5: remote alternate in mount mode ----------------------------------
    def test_remote_alternate_streams_in_mount_mode(self):
        items = [
            item('e1', 1, 1, '/m/Show S01E01 - 1080p.mkv', [
                source('src-e1a', '/m/Show S01E01 - 1080p.mkv',
                       name='Show S01E01 - 1080p'),
                source('src-e1b', 'http://remote/e1b.mkv',
                       name='Show S01E01 - 720p', item_id='e1b',
                       remote=True),
            ]),
            item('e2', 1, 2, '/m/Show S01E02 - 1080p.mkv',
                 [source('src-e2', '/m/Show S01E02 - 1080p.mkv')]),
        ]
        data = self._playing_720_data(mount_disk_mode=True)
        with mock.patch.object(data_parser, 'translate_path_by_ini',
                               side_effect=lambda p: f'/local{p}'):
            episodes, _, _ = run_list_episodes(items, data)
        self.assertEqual(episodes[0]['media_path'],
                         episodes[0]['stream_url'])
        self.assertTrue(episodes[0]['media_path'].startswith('http://host/'))

    # -- M6: strm container ----------------------------------------------------
    def test_strm_pathless_alternate_uses_source_container(self):
        items = [
            item('e1', 1, 1, '/m/Show S01E01 - 1080p.strm', [
                source('src-e1a', '/m/Show S01E01 - 1080p.strm',
                       name='Show S01E01 - 1080p', container='mkv'),
                source('src-e1b', None, name='Show S01E01 - 720p',
                       item_id='e1b', container='mkv'),
            ]),
            item('e2', 1, 2, '/m/Show S01E02 - 1080p.strm', [
                source('src-e2a', '/m/Show S01E02 - 1080p.strm',
                       name='Show S01E02 - 1080p', container='mkv'),
                source('src-e2b', '/m/Show S01E02 - 720p.strm',
                       name='Show S01E02 - 720p', item_id='e2b',
                       container='mkv'),
            ]),
        ]
        data = self._playing_720_data(
            is_strm=True, basename='Show S01E01 - 720p.strm',
            media_title='Show S01E01 - 720p.strm',
            file_path='/m/Show S01E01 - 720p.strm')
        episodes, _, _ = run_list_episodes(items, data)
        self.assertEqual(self.source_ids(episodes), ['src-e1b', 'src-e2b'])
        self.assertIn('/original.mkv?', episodes[0]['stream_url'])
        self.assertNotIn('.strm?', episodes[0]['stream_url'])

    def test_http_source_path_query_not_in_container(self):
        items = [
            item('e1', 1, 1, 'http://cdn/Show S01E01.mkv?token=secret', [
                source('src-e1a',
                       'http://cdn/Show S01E01.mkv?token=secret',
                       container='mkv'),
            ]),
            item('e2', 1, 2, '/m/Show S01E02.mkv',
                 [source('src-e2', '/m/Show S01E02.mkv')]),
        ]
        data = make_data(item_id='e1', media_source_id='src-e1a',
                         basename='Show S01E01.mkv',
                         media_title='Show S01E01.mkv',
                         file_path='http://cdn/Show S01E01.mkv?token=secret')
        episodes, _, _ = run_list_episodes(items, data)
        self.assertIn('/original.mkv?', episodes[0]['stream_url'])
        self.assertNotIn('secret', episodes[0]['stream_url'])


if __name__ == '__main__':
    unittest.main()
