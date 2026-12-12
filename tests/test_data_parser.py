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
        # Int on one side, decimal string on the other: the title/intro
        # lookup must still agree, not merely avoid crashing.  A
        # 5000-digit magnitude rides along for the digit-limit paths.
        huge = 10 ** 30
        items = [
            item('e1', 1, huge, '/m/Show - 1080p.mkv',
                 [source('src-e1a', '/m/Show - 1080p.mkv')]),
            item('e2', 1, str(huge + 1), None, []),  # eps_error path
            item('e3', 1, 10 ** 5000, '/m/Show - 720p.mkv',
                 [source('src-e3', '/m/Show - 720p.mkv')]),
        ]
        items[1]['MediaSources'] = [source('src-e2', '/m/Show S01E02.mkv')]
        data = make_data(
            item_id='e2', media_source_id='src-e2',
            basename='Show S01E02.mkv', media_title='PLAYING',
            file_path='/m/Show S01E02.mkv',
            episodes_info=[
                {'SeasonId': 'season', 'SeriesName': 'Show',
                 'ParentIndexNumber': 1, 'IndexNumber': str(huge),
                 'Name': 'Huge',
                 'Chapters': [{'MarkerType': 'IntroStart',
                               'StartPositionTicks': 5 * 10 ** 7},
                              {'MarkerType': 'IntroEnd',
                               'StartPositionTicks': 9 * 10 ** 7}]},
                {'SeasonId': 'season', 'SeriesName': 'Show',
                 'ParentIndexNumber': '01', 'IndexNumber': huge + 1,
                 'Name': 'Huger', 'Chapters': []},
            ])
        episodes, _, _ = run_list_episodes(items, data)
        self.assertEqual(self.item_ids(episodes), ['e1', 'e2', 'e3'])
        self.assertIn('Huge', episodes[0]['media_title'])
        self.assertEqual(episodes[0]['intro_start'], 5)
        self.assertEqual(episodes[0]['intro_end'], 9)

    def test_title_map_key_normalization_and_special_skip(self):
        items = [
            item('e1', 1, 1, '/m/Show S01E01.mkv',
                 [source('src-e1a', '/m/Show S01E01.mkv')]),
            item('e2', 1, 2, '/m/Show S01E02.mkv',
                 [source('src-e2', '/m/Show S01E02.mkv')]),
        ]
        data = make_data(item_id='e1', media_source_id='src-e1a',
                         basename='Show S01E01.mkv',
                         media_title='Show S01E01.mkv',
                         file_path='/m/Show S01E01.mkv',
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
        # e1 is playing (title forced); e2 shows the float-index entry.
        self.assertIn('Second', episodes[1]['media_title'])
        # The lone special's title must not leak into either numbered
        # episode, and bad chapter ticks yield no intro anywhere.
        self.assertNotIn('Special', episodes[0]['media_title'])
        self.assertNotIn('Special', episodes[1]['media_title'])
        self.assertIsNone(episodes[0]['intro_start'])
        self.assertIsNone(episodes[1]['intro_start'])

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
                         media_title='PLAYING TITLE',
                         file_path='/m/Show S01E02 - 1080p.mkv',
                         start_sec=99)
        episodes, _, _ = run_list_episodes(items, data)
        self.assertEqual(self.item_ids(episodes), ['e1', 'e2'])
        # Only the playing episode inherits start_sec and the playing
        # title; the other episode sharing the source id must not.
        self.assertIsNone(episodes[0]['start_sec'])
        self.assertNotEqual(episodes[0]['media_title'], 'PLAYING TITLE')
        self.assertEqual(episodes[1]['start_sec'], 99)
        self.assertEqual(episodes[1]['media_title'], 'PLAYING TITLE')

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
        # None ticks fall back to exactly the 24h placeholder...
        self.assertEqual(episodes[0]['total_sec'], 3600 * 24)
        # ...while string ticks really convert (3600s, not the
        # placeholder), and the pathless/non-string-Name episode
        # falls back to the item Name as its basename.
        self.assertEqual(episodes[1]['total_sec'], 3600)
        self.assertEqual(episodes[1]['file_path'], '')
        self.assertEqual(episodes[1]['basename'], 'Episode')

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
            # No Container field: only query stripping can produce
            # the .mkv container here.
            item('e1', 1, 1, 'http://cdn/Show S01E01.mkv?token=secret', [
                source('src-e1a',
                       'http://cdn/Show S01E01.mkv?token=secret'),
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


class FifthReviewRegressionTest(unittest.TestCase):
    """Cases from the fifth review of eb68cb1."""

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

    # -- M4: identity namespaces and scope ----------------------------------
    def test_alternate_item_id_colliding_with_default_source_id(self):
        # The alternate has no source Id; its ItemId equals the
        # default source's real Id.  Different identity namespaces:
        # the playing alternate must not be deduped away.
        items = [
            item('e1', 1, 1, '/m/Show S01E01 - 1080p.mkv', [
                source('shared-id', '/m/Show S01E01 - 1080p.mkv'),
                source(None, '/m/Show S01E01 - 720p.mkv',
                       item_id='shared-id'),
            ]),
            item('e2', 1, 2, '/m/Show S01E02 - 1080p.mkv',
                 [source('src-e2', '/m/Show S01E02 - 1080p.mkv')]),
        ]
        data = self._playing_720_data(item_id='shared-id',
                                      media_source_id='shared-id')
        episodes, _, _ = run_list_episodes(items, data)
        self.assertEqual(self.source_ids(episodes), ['shared-id', 'src-e2'])
        self.assertEqual(episodes[0]['basename'],
                         'Show S01E01 - 720p.mkv')
        self.assertEqual(episodes[0]['start_sec'], 123)
        self.assertIsNone(episodes[1]['start_sec'])

    def test_two_idless_specials_sharing_source_id_both_kept(self):
        items = [
            item('e1', 1, 1, '/m/Show S01E01.mkv',
                 [source('src-e1', '/m/Show S01E01.mkv')]),
            item('', None, None, '/m/Special A.mkv',
                 [source('shared', '/m/Special A.mkv')], name='Special A'),
            item('', None, None, '/m/Special B.mkv',
                 [source('shared', '/m/Special B.mkv')], name='Special B'),
        ]
        data = make_data(item_id='e1', media_source_id='src-e1',
                         basename='Show S01E01.mkv',
                         media_title='Show S01E01.mkv',
                         file_path='/m/Show S01E01.mkv')
        episodes, _, _ = run_list_episodes(items, data)
        self.assertEqual([ep['basename'] for ep in episodes],
                         ['Show S01E01.mkv', 'Special A.mkv',
                          'Special B.mkv'])

    def test_default_source_item_id_fallback_when_path_translated(self):
        # Default source without Id but with ItemId: the same fallback
        # chain alternates get, so it is found by that identity even
        # when the playing path was translated.
        items = [
            item('', 1, 1, '/m/Show S01E01 - 1080p.mkv', [
                source(None, '/m/Show S01E01 - 1080p.mkv', item_id='e1x'),
                source('src-e1b', '/m/Show S01E01 - 720p.mkv',
                       item_id='e1b'),
            ]),
            item('e2', 1, 2, '/m/Show S01E02 - 1080p.mkv', [
                source('src-e2a', '/m/Show S01E02 - 1080p.mkv'),
                source('src-e2b', '/m/Show S01E02 - 720p.mkv',
                       item_id='e2b'),
            ]),
        ]
        data = make_data(item_id='e1x', media_source_id='e1x',
                         file_path='/converted/renamed.mkv',
                         start_sec=42)
        episodes, _, _ = run_list_episodes(
            items, data, _Configs(version_prefer=['720']))
        self.assertEqual(self.source_ids(episodes), ['e1x', 'src-e2b'])
        self.assertEqual(episodes[0]['item_id'], 'e1x')
        self.assertEqual(episodes[0]['start_sec'], 42)

    def test_shared_source_id_ambiguous_inherits_nothing(self):
        items = [
            item('e1', 1, 1, '/m/Show S01E01.mkv',
                 [source('shared', '/m/Show S01E01.mkv')]),
            item('e2', 1, 2, '/m/Show S01E02.mkv',
                 [source('shared', '/m/Show S01E02.mkv')]),
        ]
        data = make_data(item_id='other', media_source_id='shared',
                         file_path='/converted/renamed.mkv',
                         media_title='PLAYING', start_sec=99)
        episodes, _, _ = run_list_episodes(items, data)
        self.assertEqual([ep['start_sec'] for ep in episodes],
                         [None, None])
        self.assertNotIn('PLAYING',
                         [ep['media_title'] for ep in episodes])

    # -- M3: wire id preserved, comparison canonical -------------------------
    def test_zero_padded_source_id_wire_form_preserved(self):
        items = [
            item('e1', 1, 1, '/m/Show S01E01 - 1080p.mkv', [
                source('0111', '/m/Show S01E01 - 1080p.mkv'),
                source('0222', '/m/Show S01E01 - 720p.mkv', item_id='e1b'),
            ]),
            item('e2', 1, 2, '/m/Show S01E02 - 1080p.mkv',
                 [source('0333', '/m/Show S01E02 - 1080p.mkv')]),
        ]
        data = self._playing_720_data(media_source_id='222',
                                      file_path='/converted/x.mkv')
        episodes, _, _ = run_list_episodes(items, data)
        self.assertEqual(self.source_ids(episodes), ['0222', '0333'])
        self.assertIn('MediaSourceId=0222', episodes[0]['stream_url'])
        self.assertEqual(episodes[0]['start_sec'], 123)

    def test_huge_int_id_wire_form_is_decimal(self):
        huge = 10 ** 30
        items = [
            item(huge, 1, 1, '/m/Show S01E01.mkv',
                 [source(huge + 1, '/m/Show S01E01.mkv')]),
            item('e2', 1, 2, '/m/Show S01E02.mkv',
                 [source('src-e2', '/m/Show S01E02.mkv')]),
        ]
        data = make_data(item_id=str(huge),
                         media_source_id=str(huge + 1),
                         basename='Show S01E01.mkv',
                         media_title='Show S01E01.mkv',
                         file_path='/m/Show S01E01.mkv', start_sec=7)
        episodes, _, _ = run_list_episodes(items, data)
        self.assertEqual(episodes[0]['item_id'], str(huge))
        self.assertIn(f'/videos/{huge}/', episodes[0]['stream_url'])
        self.assertIn(f'MediaSourceId={huge + 1}',
                      episodes[0]['stream_url'])
        self.assertNotIn('big:', episodes[0]['stream_url'])
        self.assertEqual(episodes[0]['start_sec'], 7)

    # -- M5: strm sync must not clobber remote alternates --------------------
    def _strm_remote_items(self):
        # Names carry no episode marker, so no template heuristic can
        # mask whether prefer sees the constructed 720p path.
        return [
            item('e1', 1, 1, '/m/Apple - 1080p.strm', [
                source('src-e1a', '/m/Apple - 1080p.strm',
                       name='Apple - 1080p'),
                source('src-e1b', 'http://remote/e1b.mkv',
                       name='Banana - 720p', item_id='e1b',
                       remote=True),
            ]),
            item('e2', 1, 2, '/m/Cat - 1080p.strm', [
                source('src-e2a', '/m/Cat - 1080p.strm',
                       name='Cat - 1080p'),
                source('src-e2b', 'http://remote/e2b.mkv',
                       name='Dog - 720p', item_id='e2b',
                       remote=True),
            ]),
        ]

    def test_strm_remote_alternate_selectable_by_prefer(self):
        data = make_data(is_strm=True,
                         basename='Apple - 1080p.strm',
                         media_title='Apple - 1080p.strm',
                         file_path='/m/Apple - 1080p.strm')
        episodes, _, _ = run_list_episodes(
            self._strm_remote_items(), data,
            _Configs(version_prefer=['720']))
        self.assertEqual(self.source_ids(episodes),
                         ['src-e1a', 'src-e2b'])
        self.assertEqual(episodes[1]['file_path'], '/m/Dog - 720p.strm')

    def test_strm_playing_remote_alternate_collapses(self):
        data = self._playing_720_data(
            is_strm=True, basename='Banana - 720p.strm',
            media_title='Banana - 720p.strm',
            file_path='/m/Banana - 720p.strm')
        episodes, _, _ = run_list_episodes(
            self._strm_remote_items(), data,
            _Configs(version_prefer=['720']))
        self.assertEqual(self.source_ids(episodes),
                         ['src-e1b', 'src-e2b'])

    # -- M6 / low: malformed numbers, bool strings, container ----------------
    def test_malformed_season_number_does_not_crash(self):
        items = [
            item('e1', 1, 1, '/m/Show S01E01.mkv',
                 [source('src-e1', '/m/Show S01E01.mkv')]),
            item('bad', [10 ** 5000], {'x': 1}, '/m/Bad.mkv',
                 [source('src-bad', '/m/Bad.mkv')], name='Bad'),
            item('e2', 1, 2, '/m/Show S01E02.mkv',
                 [source('src-e2', '/m/Show S01E02.mkv')]),
        ]
        data = make_data(item_id='e1', media_source_id='src-e1',
                         basename='Show S01E01.mkv',
                         media_title='Show S01E01.mkv',
                         file_path='/m/Show S01E01.mkv')
        episodes, _, _ = run_list_episodes(items, data)
        self.assertEqual(self.item_ids(episodes), ['e1', 'bad', 'e2'])

    def test_is_remote_string_false_stays_local_in_mount_mode(self):
        items = [
            item('e1', 1, 1, '/m/Show S01E01.mkv', [
                dict(source('src-e1', '/m/Show S01E01.mkv'),
                     IsRemote='false'),
            ]),
            item('e2', 1, 2, '/m/Show S01E02.mkv', [
                dict(source('src-e2', 'http://remote/e2.mkv'),
                     IsRemote='true'),
            ]),
        ]
        data = make_data(item_id='e1', media_source_id='src-e1',
                         basename='Show S01E01.mkv',
                         media_title='Show S01E01.mkv',
                         file_path='/m/Show S01E01.mkv',
                         mount_disk_mode=True)
        with mock.patch.object(data_parser, 'translate_path_by_ini',
                               side_effect=lambda p: f'/local{p}'):
            episodes, _, _ = run_list_episodes(items, data)
        self.assertEqual(episodes[0]['media_path'],
                         '/local/m/Show S01E01.mkv')
        self.assertEqual(episodes[1]['media_path'],
                         episodes[1]['stream_url'])

    def test_source_container_beats_constructed_path_extension(self):
        items = [
            item('e1', 1, 1, '/m/Show S01E01 - 1080p.mkv', [
                source('src-e1a', '/m/Show S01E01 - 1080p.mkv',
                       name='Show S01E01 - 1080p', container='mkv'),
                source('src-e1b', '/m/Show S01E01 - 720p.mkv',
                       name='Show S01E01 - 720p', item_id='e1b',
                       container='mp4'),
            ]),
            item('e2', 1, 2, '/m/Show S01E02 - 1080p.mkv',
                 [source('src-e2', '/m/Show S01E02 - 1080p.mkv')]),
        ]
        episodes, _, _ = run_list_episodes(
            items, self._playing_720_data())
        self.assertIn('/original.mp4?', episodes[0]['stream_url'])

    # -- lone special keeps pretty title / intro ------------------------------
    def test_lone_special_keeps_title_and_intro(self):
        items = [
            item('e1', 1, 1, '/m/Show S01E01.mkv',
                 [source('src-e1', '/m/Show S01E01.mkv')]),
            item('sp', None, None, '/m/Special.mkv',
                 [source('src-sp', '/m/Special.mkv')], name='Special'),
        ]
        data = make_data(
            item_id='e1', media_source_id='src-e1',
            basename='Show S01E01.mkv', media_title='Show S01E01.mkv',
            file_path='/m/Show S01E01.mkv',
            episodes_info=[
                {'SeasonId': 'season', 'SeriesName': 'Show',
                 'ParentIndexNumber': 1, 'IndexNumber': 1,
                 'Name': 'First', 'Chapters': []},
                {'SeasonId': 'season', 'SeriesName': 'Show',
                 'ParentIndexNumber': None, 'IndexNumber': None,
                 'Name': 'Beach Episode',
                 'Chapters': [{'MarkerType': 'IntroStart',
                               'StartPositionTicks': 3 * 10 ** 7},
                              {'MarkerType': 'IntroEnd',
                               'StartPositionTicks': 8 * 10 ** 7}]},
            ])
        episodes, _, _ = run_list_episodes(items, data)
        self.assertIn('Beach Episode', episodes[1]['media_title'])
        self.assertEqual(episodes[1]['intro_start'], 3)
        self.assertEqual(episodes[1]['intro_end'], 8)

    def test_two_specials_do_not_share_title(self):
        items = [
            item('e1', 1, 1, '/m/Show S01E01.mkv',
                 [source('src-e1', '/m/Show S01E01.mkv')]),
            item('sp1', None, None, '/m/Special A.mkv',
                 [source('src-sp1', '/m/Special A.mkv')],
                 name='Special A'),
            item('sp2', None, None, '/m/Special B.mkv',
                 [source('src-sp2', '/m/Special B.mkv')],
                 name='Special B'),
        ]
        data = make_data(
            item_id='e1', media_source_id='src-e1',
            basename='Show S01E01.mkv', media_title='Show S01E01.mkv',
            file_path='/m/Show S01E01.mkv',
            episodes_info=[
                {'SeasonId': 'season', 'SeriesName': 'Show',
                 'ParentIndexNumber': None, 'IndexNumber': None,
                 'Name': 'Beach Episode', 'Chapters': []},
            ])
        episodes, _, _ = run_list_episodes(items, data)
        self.assertNotIn('Beach Episode', episodes[1]['media_title'])
        self.assertNotIn('Beach Episode', episodes[2]['media_title'])


class SixthReviewRegressionTest(unittest.TestCase):
    """Cases from the sixth review of e7f6e43."""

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

    # -- M1: strm remote alternate, IsRemote false/missing, any scheme --
    def _strm_items(self, alt_path, remote_marker):
        def alt(src_id, name, item_id):
            src = source(src_id, alt_path, name=name, item_id=item_id,
                         remote=remote_marker is True)
            if remote_marker is None:
                del src['IsRemote']
            return src
        return [
            item('e1', 1, 1, '/m/Apple - 1080p.strm', [
                source('src-e1a', '/m/Apple - 1080p.strm',
                       name='Apple - 1080p'),
                alt('src-e1b', 'Banana - 720p', 'e1b'),
            ]),
            item('e2', 1, 2, '/m/Cat - 1080p.strm', [
                source('src-e2a', '/m/Cat - 1080p.strm',
                       name='Cat - 1080p'),
                alt('src-e2b', 'Dog - 720p', 'e2b'),
            ]),
        ]

    def test_strm_remote_alternate_flag_and_scheme_family(self):
        for alt_path in ('http://remote/e.mkv', 'ftp://remote/e.mkv',
                         'rtsp://remote/e.mkv', '//remote/e.mkv',
                         ' https://remote/e.mkv'):
            for remote_marker in (False, None):
                with self.subTest(alt_path=alt_path,
                                  remote=remote_marker):
                    data = make_data(
                        is_strm=True, basename='Apple - 1080p.strm',
                        media_title='Apple - 1080p.strm',
                        file_path='/m/Apple - 1080p.strm')
                    episodes, _, _ = run_list_episodes(
                        self._strm_items(alt_path, remote_marker), data,
                        _Configs(version_prefer=['720']))
                    self.assertEqual(self.source_ids(episodes),
                                     ['src-e1a', 'src-e2b'])
                    self.assertEqual(episodes[1]['file_path'],
                                     '/m/Dog - 720p.strm')

    def test_strm_playing_remote_alternate_flag_false(self):
        data = self._playing_720_data(
            is_strm=True, basename='Banana - 720p.strm',
            media_title='Banana - 720p.strm',
            file_path='/m/Banana - 720p.strm')
        episodes, _, _ = run_list_episodes(
            self._strm_items('ftp://remote/e.mkv', False), data,
            _Configs(version_prefer=['720']))
        self.assertEqual(self.source_ids(episodes),
                         ['src-e1b', 'src-e2b'])
        self.assertEqual(episodes[0]['start_sec'], 123)

    def test_http_source_flag_false_streams_in_mount_mode(self):
        items = [
            item('e1', 1, 1, '/m/Show S01E01.mkv',
                 [source('src-e1', '/m/Show S01E01.mkv')]),
            item('e2', 1, 2, '/m/Show S01E02.mkv',
                 [source('src-e2', 'http://remote/e2.mkv',
                         remote=False)]),
        ]
        data = make_data(item_id='e1', media_source_id='src-e1',
                         basename='Show S01E01.mkv',
                         media_title='Show S01E01.mkv',
                         file_path='/m/Show S01E01.mkv',
                         mount_disk_mode=True)
        with mock.patch.object(data_parser, 'translate_path_by_ini',
                               side_effect=lambda p: f'/local{p}'):
            episodes, _, _ = run_list_episodes(items, data)
        self.assertEqual(episodes[1]['media_path'],
                         episodes[1]['stream_url'])

    # -- M2: shared source id, item identity beats default path ----------
    def test_shared_source_id_item_beats_path_for_start_sec(self):
        items = [
            item('e1', 1, 1, '/m/Show S01E01.mkv',
                 [source('shared', '/m/Show S01E01.mkv')]),
            item('e2', 1, 2, '/m/Show S01E02.mkv',
                 [source('shared', '/m/Show S01E02.mkv')]),
        ]
        data = make_data(item_id='e2', media_source_id='shared',
                         basename='Show S01E01.mkv',
                         media_title='PLAYING',
                         file_path='/m/Show S01E01.mkv', start_sec=99)
        episodes, _, _ = run_list_episodes(items, data)
        self.assertIsNone(episodes[0]['start_sec'])
        self.assertEqual(episodes[1]['start_sec'], 99)
        self.assertEqual(episodes[1]['media_title'], 'PLAYING')

    # -- M3: alternate ItemId == parent Id, both sides id-less ------------
    def test_alternate_item_id_equals_parent_id_keeps_playing(self):
        items = [
            item('X', 1, 1, '/m/Apple - 720p.mkv', [
                source(None, '/m/Apple - 720p.mkv'),
                source(None, '/m/Banana - 1080p.mkv', item_id='X'),
            ]),
            item('e2', 1, 2, '/m/Cat - 720p.mkv', [
                source('src-e2a', '/m/Cat - 720p.mkv'),
                source('src-e2b', '/m/Dog - 1080p.mkv',
                       item_id='e2b'),
            ]),
        ]
        data = make_data(item_id='X', media_source_id='X',
                         basename='Banana - 1080p.mkv',
                         media_title='Banana - 1080p.mkv',
                         file_path='/m/Banana - 1080p.mkv',
                         start_sec=99)
        episodes, _, _ = run_list_episodes(
            items, data, _Configs(version_prefer=['720']))
        self.assertEqual(self.source_ids(episodes), ['X', 'src-e2a'])
        self.assertEqual(episodes[0]['basename'],
                         'Banana - 1080p.mkv')
        self.assertEqual(episodes[0]['start_sec'], 99)

    def test_idless_alternates_distinct_paths_all_kept(self):
        items = [
            item('X', 1, 1, '/m/Show S01E01 - 720p.mkv', [
                source(None, '/m/Show S01E01 - 720p.mkv'),
                source(None, '/m/Show S01E01 - 480p.mkv'),
                source(None, '/m/Show S01E01 - 1080p.mkv'),
            ]),
            item('e2', 1, 2, '/m/Show S01E02 - 720p.mkv',
                 [source('src-e2', '/m/Show S01E02 - 720p.mkv')]),
        ]
        data = make_data(item_id='X', media_source_id='X',
                         basename='Show S01E01 - 1080p.mkv',
                         media_title='Show S01E01 - 1080p.mkv',
                         file_path='/m/Show S01E01 - 1080p.mkv',
                         start_sec=99)
        episodes, _, _ = run_list_episodes(
            items, data, _Configs(version_prefer=['720']))
        self.assertEqual(episodes[0]['basename'],
                         'Show S01E01 - 1080p.mkv')
        self.assertEqual(episodes[0]['start_sec'], 99)

    # -- M4/L3: stale or respelled source id still finds playing entry ---
    def test_guid_brace_source_id_matches(self):
        guid = '01234567-89ab-cdef-0123-456789abcdef'
        items = [
            item('e1', 1, 1, '/m/Show S01E01.mkv',
                 [source(guid, '/m/Show S01E01.mkv')]),
            item('e2', 1, 2, '/m/Show S01E02.mkv',
                 [source('src-e2', '/m/Show S01E02.mkv')]),
        ]
        data = make_data(item_id='e1',
                         media_source_id='{' + guid.upper() + '}',
                         basename='Show S01E01.mkv',
                         media_title='PLAYING',
                         file_path='/m/Show S01E01.mkv', start_sec=55)
        episodes, _, _ = run_list_episodes(items, data)
        self.assertEqual(episodes[0]['start_sec'], 55)
        self.assertEqual(episodes[0]['media_title'], 'PLAYING')

    def test_stale_source_id_falls_back_to_item_and_basename(self):
        items = [
            item('e1', 1, 1, '/m/Apple - 1080p.mkv', [
                source('src-e1a', '/m/Apple - 1080p.mkv'),
                source('src-e1b', '/m/Banana - 720p.mkv',
                       item_id='e1b'),
            ]),
            item('e2', 1, 2, '/m/Cat - 1080p.mkv', [
                source('src-e2a', '/m/Cat - 1080p.mkv'),
                source('src-e2b', '/m/Dog - 720p.mkv',
                       item_id='e2b'),
            ]),
        ]
        data = self._playing_720_data(
            media_source_id='reissued-id',
            basename='Banana - 720p.mkv',
            media_title='Banana - 720p.mkv',
            file_path='/converted/Banana - 720p.mkv')
        episodes, _, _ = run_list_episodes(
            items, data, _Configs(version_prefer=['1080']))
        self.assertEqual(self.source_ids(episodes),
                         ['src-e1b', 'src-e2a'])
        self.assertEqual(episodes[0]['start_sec'], 123)

    # -- L3: ids are quoted in stream URLs ----------------------------------
    def test_stream_url_quotes_id_special_characters(self):
        items = [
            item('e1/x', 1, 1, '/m/Show S01E01.mkv',
                 [source('a+b&Static=false', '/m/Show S01E01.mkv')]),
            item('e2', 1, 2, '/m/Show S01E02.mkv',
                 [source('src-e2', '/m/Show S01E02.mkv')]),
        ]
        data = make_data(item_id='e1/x',
                         media_source_id='a+b&Static=false',
                         basename='Show S01E01.mkv',
                         media_title='Show S01E01.mkv',
                         file_path='/m/Show S01E01.mkv')
        episodes, _, _ = run_list_episodes(items, data)
        self.assertIn('/videos/e1%2Fx/', episodes[0]['stream_url'])
        self.assertIn('MediaSourceId=a%2Bb%26Static%3Dfalse&',
                      episodes[0]['stream_url'])
        self.assertEqual(episodes[0]['stream_url'].count('Static='),
                         1)

    # -- L5: special title/intro by identity, season positively matched ---
    def test_lone_special_title_not_crossed_by_identity(self):
        items = [
            item('e1', 1, 1, '/m/Show S01E01.mkv',
                 [source('src-e1', '/m/Show S01E01.mkv')]),
            item('sp-a', None, None, '/m/Special A.mkv',
                 [source('src-spa', '/m/Special A.mkv')],
                 name='Special A'),
        ]
        data = make_data(
            item_id='e1', media_source_id='src-e1',
            basename='Show S01E01.mkv', media_title='Show S01E01.mkv',
            file_path='/m/Show S01E01.mkv',
            episodes_info=[
                {'Id': 'sp-b', 'SeasonId': 'season',
                 'SeriesName': 'Show', 'ParentIndexNumber': None,
                 'IndexNumber': None, 'Name': 'Beach Episode',
                 'Chapters': [{'MarkerType': 'IntroStart',
                               'StartPositionTicks': 3 * 10 ** 7},
                              {'MarkerType': 'IntroEnd',
                               'StartPositionTicks': 8 * 10 ** 7}]},
            ])
        episodes, _, _ = run_list_episodes(items, data)
        self.assertNotIn('Beach Episode', episodes[1]['media_title'])
        self.assertIsNone(episodes[1]['intro_start'])
        self.assertIsNone(episodes[1]['intro_end'])

    def test_two_specials_titles_by_identity(self):
        items = [
            item('e1', 1, 1, '/m/Show S01E01.mkv',
                 [source('src-e1', '/m/Show S01E01.mkv')]),
            item('sp-a', None, None, '/m/Special A.mkv',
                 [source('src-spa', '/m/Special A.mkv')],
                 name='Special A'),
            item('sp-b', None, None, '/m/Special B.mkv',
                 [source('src-spb', '/m/Special B.mkv')],
                 name='Special B'),
        ]
        data = make_data(
            item_id='e1', media_source_id='src-e1',
            basename='Show S01E01.mkv', media_title='Show S01E01.mkv',
            file_path='/m/Show S01E01.mkv',
            episodes_info=[
                {'Id': 'sp-a', 'SeasonId': 'season',
                 'SeriesName': 'Show', 'ParentIndexNumber': None,
                 'IndexNumber': None, 'Name': 'Alpha', 'Chapters': []},
                {'Id': 'sp-b', 'SeasonId': 'season',
                 'SeriesName': 'Show', 'ParentIndexNumber': None,
                 'IndexNumber': None, 'Name': 'Beta', 'Chapters': []},
            ])
        episodes, _, _ = run_list_episodes(items, data)
        self.assertIn('Alpha', episodes[1]['media_title'])
        self.assertIn('Beta', episodes[2]['media_title'])

    def test_missing_season_id_does_not_cross_seasons(self):
        items = [
            item('e1', 1, 1, '/m/Show S01E01.mkv',
                 [source('src-e1', '/m/Show S01E01.mkv')]),
            item('e2', 1, 2, '/m/Show S01E02.mkv',
                 [source('src-e2', '/m/Show S01E02.mkv')]),
            item('e3', 1, 3, '/m/Show S01E03.mkv',
                 [source('src-e3', '/m/Show S01E03.mkv')]),
        ]
        data = make_data(
            item_id='e1', media_source_id='src-e1',
            basename='Show S01E01.mkv', media_title='Show S01E01.mkv',
            file_path='/m/Show S01E01.mkv',
            main_ep_info={'SeasonId': None, 'SeriesId': 'series'},
            episodes_info=[
                {'SeasonId': 'season', 'SeriesName': 'Show',
                 'ParentIndexNumber': 1, 'IndexNumber': 1,
                 'Name': 'First', 'Chapters': []},
                {'SeasonId': None, 'SeriesName': 'OtherShow',
                 'ParentIndexNumber': 1, 'IndexNumber': 2,
                 'Name': 'WrongSeason', 'Chapters': []},
                {'SeasonId': 'season', 'SeriesName': 'Show',
                 'ParentIndexNumber': 1, 'IndexNumber': 3,
                 'Name': 'Third', 'Chapters': []},
            ])
        episodes, _, _ = run_list_episodes(items, data)
        self.assertNotIn('WrongSeason', episodes[1]['media_title'])
        self.assertIn('Third', episodes[2]['media_title'])

    # -- L6: malformed lengths are capped in logs and URLs -----------------
    def test_huge_name_and_id_capped_in_log_and_stream_url(self):
        huge_name = 'N' * 100000
        huge_id = 's' * 100000
        items = [
            item(huge_id, 1, 1, None,
                 [source(huge_id, '/m/Show S01E01.mkv')],
                 name=huge_name),
            item('e2', 1, 2, '/m/Show S01E02.mkv',
                 [source('src-e2', '/m/Show S01E02.mkv')]),
        ]
        data = make_data(item_id='e2', media_source_id='src-e2',
                         basename='Show S01E02.mkv',
                         media_title='Show S01E02.mkv',
                         file_path='/m/Show S01E02.mkv')
        episodes, _, logger = run_list_episodes(items, data)
        logged = [str(arg) for call in logger.error.call_args_list
                  for arg in call.args]
        self.assertTrue(logged)
        self.assertLess(max(len(text) for text in logged), 2000)
        self.assertLess(len(episodes[0]['stream_url']), 700)
        # Identity survives the cap: the truncated id carries a hash
        # suffix, so ids differing only past the cap stay distinct.
        self.assertIn('s' * 200 + '-', episodes[0]['stream_url'])
        self.assertNotEqual(
            data_parser._url_id(huge_id),
            data_parser._url_id('s' * 99999 + 't'))


class _ReceivedConfigs:
    """Configs stub for parse_received_data_emby."""

    def __init__(self, strm_direct=False):
        self.raw = _Raw()
        self._strm_direct = strm_direct

    def check_str_match(self, *args, **kwargs):
        if len(args) > 2 and args[2] == 'strm_direct_host':
            return self._strm_direct
        return None

    @staticmethod
    def string_replace_by_ini_pair(url, *args):
        return url

    @staticmethod
    def ini_str_split(section, option):
        return []

    @staticmethod
    def media_title_translate(**kwargs):
        return None


def received_source(src_id, path, name='Show - 720p', type_='Default',
                    container='mkv', remote=False, streams=None):
    return {
        'Id': src_id, 'Path': path, 'Name': name, 'Type': type_,
        'Container': container, 'IsRemote': remote,
        'RunTimeTicks': 3600 * 10 ** 7, 'Size': 100,
        'MediaStreams': streams or [],
    }


def run_received(sources, query_id='src1', main_path='/m/Show - 720p.mkv',
                 mount=False, strm_direct=False, episodes_info=None,
                 api_key='key', sub_index=-1, item_id='e1', server_address='http://host:8096',
                 playback_url=None, headers=None, mutate=None):
    """parse_received_data_emby with stubbed config/IO helpers."""
    received = {
        'extraData': {
            'mainEpInfo': {
                'Type': 'Episode', 'Path': main_path, 'Name': 'Ep',
                'SeriesName': 'Show', 'ParentIndexNumber': 1,
                'IndexNumber': 1, 'SeasonId': 'season',
                'Chapters': [], 'MediaSources': sources,
            },
            'episodesInfo': episodes_info or [],
            'playlistInfo': [],
        },
        'ApiClient': {'_serverAddress': server_address,
                      '_serverVersion': '4.9.0.0'},
        'playbackUrl': playback_url if playback_url is not None else (
            f'http://host/emby/Items/{item_id}/PlaybackInfo'
            f'?MediaSourceId={query_id}&X-Emby-Token={api_key}'
            f'&X-Emby-Device-Id=device&SubtitleStreamIndex={sub_index}'
            '&StartTimeTicks=1230000000&UserId=user'),
        'request': {'headers': headers or {}},
        'playbackData': {'MediaSources': sources,
                         'PlaySessionId': 'session'},
        'mountDiskEnable': 'true' if mount else 'false',
    }
    if mutate is not None:
        mutate(received)
    with mock.patch.object(data_parser, 'configs',
                           _ReceivedConfigs(strm_direct)), \
            mock.patch.object(data_parser, 'logger', mock.Mock()), \
            mock.patch.object(data_parser, 'logger_setup',
                              mock.Mock()), \
            mock.patch.object(data_parser, 'show_version_info',
                              mock.Mock()), \
            mock.patch.object(data_parser, 'translate_path_by_ini',
                              side_effect=lambda p: f'/local{p}'), \
            mock.patch.object(data_parser, 'force_disk_mode_by_path',
                              return_value=False), \
            mock.patch.object(data_parser, 'get_redirect_url',
                              side_effect=lambda url: url):
        return data_parser.parse_received_data_emby(received)


class SeventhReviewReceivedTest(unittest.TestCase):
    """First-ever parse_received_data_emby tests (H5/H6/H7/M1)."""

    def test_normal_local_stream_and_mount(self):
        sources = [received_source('src1', '/m/Show - 720p.mkv')]
        result = run_received(sources)
        self.assertEqual(result['media_source_id'], 'src1')
        self.assertEqual(result['basename'], 'Show - 720p.mkv')
        self.assertEqual(result['start_sec'], 123)
        self.assertFalse(result['is_strm'])
        self.assertFalse(result['is_http_source'])
        self.assertIn('/videos/e1/original.mkv?', result['stream_url'])
        self.assertEqual(result['media_path'], result['stream_url'])
        mounted = run_received(
            [received_source('src1', '/m/Show - 720p.mkv')], mount=True)
        self.assertTrue(mounted['mount_disk_mode'])
        self.assertEqual(mounted['media_path'],
                         '/local/m/Show - 720p.mkv')

    def test_respelled_source_ids_match(self):
        guid = '01234567-89ab-cdef-0123-456789abcdef'
        cases = [
            ('123', '0123'), (123, '123'), ('0123', '123'),
            (guid, guid.upper()), ('a+b', 'a+b'), ('a b', 'a%20b'),
            ('a+b', 'a%2Bb'),
        ]
        for src_id, query_id in cases:
            with self.subTest(src_id=src_id, query_id=query_id):
                result = run_received(
                    [received_source(src_id, '/m/Show - 720p.mkv')],
                    query_id=query_id)
                self.assertEqual(result['media_source_id'], str(src_id))
                self.assertEqual(result['basename'], 'Show - 720p.mkv')

    def test_exact_id_beats_plus_space_respelling(self):
        sources = [
            received_source('a+b', '/m/Plus.mkv', name='Plus'),
            received_source('a b', '/m/Space.mkv', name='Space'),
        ]
        # Raw 'a+b' in the query decodes to 'a b': the exact space
        # source wins over the plus respelling.
        result = run_received(sources, query_id='a+b',
                              main_path='/m/Space.mkv')
        self.assertEqual(result['media_source_id'], 'a b')
        self.assertEqual(result['basename'], 'Space.mkv')

    def test_stale_source_id_falls_back_not_index_error(self):
        result = run_received(
            [received_source('src1', '/m/Show - 720p.mkv')],
            query_id='reissued')
        self.assertEqual(result['media_source_id'], 'src1')

    def test_source_map_respelled_id(self):
        sources = [
            received_source('src0', 'https://remote/e0.mkv',
                            name='Show - 1080p'),
            received_source('123', 'https://remote/e1.mkv',
                            name='Show - 720p', type_='Alternate'),
        ]
        episodes_info = [{
            'Path': '/m/Show - 720p.strm',
            'MediaSources': [{'Id': '0123'}],
        }]
        result = run_received(
            sources, query_id='0123',
            main_path='/m/Show - 1080p.strm',
            episodes_info=episodes_info)
        self.assertEqual(result['file_path'], '/m/Show - 720p.strm')
        self.assertEqual(result['basename'], 'Show - 720p.strm')

    def test_strm_http_spelling_family(self):
        for source_path in ('https://remote/e.mkv',
                            'HTTPS://remote/e.mkv',
                            ' https://remote/e.mkv',
                            '\ufeffhttps://remote/e.mkv',
                            '\x00https://remote/e.mkv',
                            '\u200bhttps://remote/e.mkv',
                            'http:/remote/e.mkv',
                            'http:remote/e.mkv',
                            'http:\\\\remote\\e.mkv'):
            with self.subTest(source_path=source_path):
                result = run_received(
                    [received_source('src1', source_path,
                                     container='strm')],
                    main_path='/m/Show - 720p.strm', mount=True)
                self.assertTrue(result['is_strm'])
                self.assertTrue(result['is_http_source'])
                self.assertEqual(result['basename'], 'Show - 720p.strm')
                self.assertFalse(result['mount_disk_mode'])
                self.assertIn('/original.mkv?', result['stream_url'])
                self.assertEqual(result['media_path'],
                                 result['stream_url'])

    def test_strm_direct_normalizes_http_spellings(self):
        for source_path, expected in (
                ('HTTPS://remote/e.mkv', 'https://remote/e.mkv'),
                ('\ufeffhttps://remote/e.mkv', 'https://remote/e.mkv'),
                ('http:/remote/e.mkv', 'http://remote/e.mkv'),
                ('http:remote/e.mkv', 'http://remote/e.mkv'),
                ('//remote/e.mkv', 'http://remote/e.mkv')):
            with self.subTest(source_path=source_path):
                result = run_received(
                    [received_source('src1', source_path,
                                     container='strm')],
                    main_path='/m/Show - 720p.strm', mount=True,
                    strm_direct=True)
                self.assertTrue(result['is_http_direct_strm'])
                self.assertEqual(result['media_path'], expected)
                self.assertEqual(result['stream_url'], expected)

    def test_strm_non_http_remote_streams_with_real_container(self):
        for source_path in ('ftp://remote/e.mkv', 'httpx://remote/e.mkv',
                            'data:video/x', 'magnet:?xt=urn:btih:abc'):
            with self.subTest(source_path=source_path):
                result = run_received(
                    [received_source('src1', source_path,
                                     container='strm')],
                    main_path='/m/Show - 720p.strm', mount=True,
                    strm_direct=True)
                self.assertTrue(result['is_strm'])
                self.assertFalse(result['is_http_source'])
                self.assertFalse(result['mount_disk_mode'])
                self.assertNotIn('.strm?', result['stream_url'])
                self.assertEqual(result['media_path'],
                                 result['stream_url'])

    def test_httpfile_local_and_strm_case_family(self):
        mounted = run_received(
            [received_source('src1', '/m/httpfile.mkv')],
            main_path='/m/httpfile.mkv', mount=True)
        self.assertFalse(mounted['is_http_source'])
        self.assertTrue(mounted['mount_disk_mode'])
        self.assertEqual(mounted['media_path'], '/local/m/httpfile.mkv')
        for main_path, container in (('/m/Show - 720p.STRM', 'mkv'),
                                     ('/m/Show - 720p.strm', 'STRM'),
                                     ('/m/Show - 720p.Strm', '.strm')):
            with self.subTest(main_path=main_path, container=container):
                result = run_received(
                    [received_source('src1', 'https://remote/e.mkv',
                                     container=container)],
                    main_path=main_path)
                self.assertTrue(result['is_strm'])
                self.assertTrue(result['is_http_source'])
                self.assertEqual(result['basename'], main_path[3:])

    def test_unc_and_file_url_mount_translated(self):
        cases = [
            ('\\\\server\\share\\Show - 720p.mkv',
             '/local\\\\server\\share\\Show - 720p.mkv'),
            ('//server/share/Show - 720p.mkv',
             '/local//server/share/Show - 720p.mkv'),
            ('\\\\?\\C:\\Show - 720p.mkv',
             '/local\\\\?\\C:\\Show - 720p.mkv'),
            ('file:///m/Show - 720p.mkv', '/local/m/Show - 720p.mkv'),
            ('file://server/share/Show - 720p.mkv',
             '/local//server/share/Show - 720p.mkv'),
        ]
        for path, expected in cases:
            with self.subTest(path=path):
                result = run_received(
                    [received_source('src1', path, remote=False)],
                    main_path=path, mount=True)
                self.assertFalse(result['is_http_source'])
                self.assertTrue(result['mount_disk_mode'])
                self.assertEqual(result['media_path'], expected)

    def test_subtitle_fallback_quotes_and_sanitizes(self):
        streams = [{'Type': 'Subtitle', 'IsExternal': True,
                    'Codec': 'srt?api_key=evil&x=1', 'Index': 0}]
        result = run_received(
            [received_source('src1', '/m/Show - 720p.mkv',
                             streams=streams)],
            api_key='k%26x%3D1', sub_index=0)
        self.assertIn('/Stream.srt?api_key=k%26x%3D1', result['sub_file'])
        self.assertNotIn('evil', result['sub_file'])
        self.assertIn('api_key=k%26x%3D1&Static=true',
                      result['stream_url'])

    def test_url_id_identity_rules(self):
        self.assertEqual(data_parser._url_id(None), '')
        self.assertEqual(data_parser._url_id('e1%20x'), 'e1%20x')
        self.assertEqual(data_parser._url_id('{abc}'), '{abc}')
        long_a = 's' * 300 + 'a'
        long_b = 's' * 300 + 'b'
        self.assertNotEqual(data_parser._url_id(long_a),
                            data_parser._url_id(long_b))
        self.assertLess(len(data_parser._url_id(long_a)), 260)
        # Tokens (api_key/JWT) are never truncated.
        token = 't' * 500
        self.assertEqual(data_parser._url_token(token), token)


class SeventhReviewRegressionTest(unittest.TestCase):
    """Cases from the seventh review of 34e0e59 (data_parser side)."""

    @staticmethod
    def item_ids(episodes):
        return [ep['item_id'] for ep in episodes]

    @staticmethod
    def source_ids(episodes):
        return [ep['media_source_id'] for ep in episodes]

    def _two_version_items(self, alt_path, alt_name='Show S01E01 - 720p',
                           alt_remote=False, ext='mkv'):
        return [
            item('e1', 1, 1, f'/m/Show S01E01 - 1080p.{ext}', [
                source('src-e1a', f'/m/Show S01E01 - 1080p.{ext}',
                       name='Show S01E01 - 1080p'),
                source('src-e1b', alt_path, name=alt_name,
                       item_id='e1b', remote=alt_remote),
            ]),
            item('e2', 1, 2, f'/m/Show S01E02 - 1080p.{ext}', [
                source('src-e2a', f'/m/Show S01E02 - 1080p.{ext}',
                       name='Show S01E02 - 1080p'),
                source('src-e2b', alt_path, name='Show S01E02 - 720p',
                       item_id='e2b', remote=alt_remote),
            ]),
        ]

    def _playing_720_data(self, **overrides):
        data = make_data(item_id='e1b', media_source_id='src-e1b',
                         basename='Show S01E01 - 720p.mkv',
                         media_title='PLAYING',
                         file_path='/m/Show S01E01 - 720p.mkv',
                         start_sec=123)
        data.update(overrides)
        return data

    # -- H7/M1: remote spellings, UNC/file local in mount mode --------
    def test_remote_spelling_alternates_constructed_and_stream(self):
        for alt_path in ('http:/remote/e.mkv', 'http:remote/e.mkv',
                         '\ufeffhttps://remote/e.mkv',
                         '\x00https://remote/e.mkv',
                         'data:video/x', 'magnet:?xt=urn:btih:abc'):
            with self.subTest(alt_path=alt_path):
                data = self._playing_720_data(mount_disk_mode=True)
                with mock.patch.object(
                        data_parser, 'translate_path_by_ini',
                        side_effect=lambda p: f'/local{p}'):
                    episodes, _, _ = run_list_episodes(
                        self._two_version_items(alt_path), data)
                self.assertEqual(episodes[0]['file_path'],
                                 '/m/Show S01E01 - 720p.mkv')
                self.assertEqual(episodes[0]['media_path'],
                                 episodes[0]['stream_url'])
                self.assertNotIn('/localhttp', episodes[0]['media_path'])

    def test_protocol_relative_alternate_strm_vs_unc(self):
        # Strm context: //host is a URL, constructed path wins.
        data = self._playing_720_data(
            is_strm=True, basename='Show S01E01 - 720p.strm',
            file_path='/m/Show S01E01 - 720p.strm')
        episodes, _, _ = run_list_episodes(
            self._two_version_items('//remote/e.mkv', ext='strm'), data)
        self.assertEqual(episodes[0]['file_path'],
                         '/m/Show S01E01 - 720p.strm')
        # Non-strm mount context: //server/share is UNC, translated.
        data = self._playing_720_data(mount_disk_mode=True)
        with mock.patch.object(data_parser, 'translate_path_by_ini',
                               side_effect=lambda p: f'/local{p}'):
            episodes, _, _ = run_list_episodes(
                self._two_version_items(
                    '//server/share/Show S01E01 - 720p.mkv'), data)
        self.assertEqual(episodes[0]['file_path'],
                         '//server/share/Show S01E01 - 720p.mkv')
        self.assertEqual(
            episodes[0]['media_path'],
            '/local//server/share/Show S01E01 - 720p.mkv')

    def test_unc_and_file_alternates_mount_translated(self):
        cases = [
            ('\\\\server\\share\\Show S01E01 - 720p.mkv',
             '\\\\server\\share\\Show S01E01 - 720p.mkv'),
            ('file:///m/Show S01E01 - 720p.mkv',
             '/m/Show S01E01 - 720p.mkv'),
            ('\\\\?\\C:\\Show S01E01 - 720p.mkv',
             '\\\\?\\C:\\Show S01E01 - 720p.mkv'),
        ]
        for alt_path, expected_path in cases:
            with self.subTest(alt_path=alt_path):
                data = self._playing_720_data(mount_disk_mode=True)
                with mock.patch.object(
                        data_parser, 'translate_path_by_ini',
                        side_effect=lambda p: f'/local{p}'):
                    episodes, _, _ = run_list_episodes(
                        self._two_version_items(alt_path), data)
                self.assertEqual(episodes[0]['file_path'], expected_path)
                self.assertEqual(episodes[0]['media_path'],
                                 f'/local{expected_path}')
                self.assertEqual(episodes[0]['start_sec'], 123)

    def test_single_letter_scheme_is_drive_not_url(self):
        for alt_path in ('C:\\media\\Show S01E01 - 720p.mkv',
                         'C://media/Show S01E01 - 720p.mkv',
                         'a://media/Show S01E01 - 720p.mkv'):
            with self.subTest(alt_path=alt_path):
                self.assertFalse(data_parser._is_remote_path(alt_path))
                data = self._playing_720_data(mount_disk_mode=True)
                with mock.patch.object(
                        data_parser, 'translate_path_by_ini',
                        side_effect=lambda p: f'/local{p}'):
                    episodes, _, _ = run_list_episodes(
                        self._two_version_items(alt_path), data)
                self.assertEqual(episodes[0]['media_path'],
                                 f'/local{alt_path}')

    def test_alternate_https_strm_direct(self):
        data = self._playing_720_data(
            is_strm=True, strm_direct=True,
            basename='Show S01E01 - 720p.strm',
            file_path='/m/Show S01E01 - 720p.strm')
        episodes, _, _ = run_list_episodes(
            self._two_version_items('HTTPS://remote/e.mkv', ext='strm'),
            data, _Configs(version_prefer=['720']))
        self.assertEqual(episodes[1]['media_path'],
                         'https://remote/e.mkv')

    def test_is_remote_spellings(self):
        for marker in ('on', 'y', '2', 'yes', 'true'):
            with self.subTest(marker=marker):
                items = [
                    item('e1', 1, 1, '/m/Show S01E01.mkv',
                         [source('src-e1', '/m/Show S01E01.mkv')]),
                    item('e2', 1, 2, '/m/Show S01E02.mkv', [
                        dict(source('src-e2', '/m/Show S01E02.mkv'),
                             IsRemote=marker)]),
                ]
                data = make_data(item_id='e1', media_source_id='src-e1',
                                 basename='Show S01E01.mkv',
                                 media_title='Show S01E01.mkv',
                                 file_path='/m/Show S01E01.mkv',
                                 mount_disk_mode=True)
                with mock.patch.object(
                        data_parser, 'translate_path_by_ini',
                        side_effect=lambda p: f'/local{p}'):
                    episodes, _, _ = run_list_episodes(items, data)
                self.assertEqual(episodes[1]['media_path'],
                                 episodes[1]['stream_url'])

    # -- M4: whitespace/traversal alternate paths ----------------------
    def test_whitespace_alternate_path_is_pathless(self):
        episodes, _, _ = run_list_episodes(
            self._two_version_items('   '), self._playing_720_data())
        self.assertEqual(self.source_ids(episodes),
                         ['src-e1b', 'src-e2b'])
        self.assertEqual(episodes[0]['file_path'],
                         '/m/Show S01E01 - 720p.mkv')

    def test_traversal_alternate_name_sanitized(self):
        for alt_name in ('../e2/Show S01E01 - 720p', '720p/Show S01E01',
                         '..\\e2\\Show S01E01 - 720p'):
            with self.subTest(alt_name=alt_name):
                episodes, _, _ = run_list_episodes(
                    self._two_version_items(
                        'https://remote/e.mkv', alt_name=alt_name),
                    self._playing_720_data())
                playing = [ep for ep in episodes
                           if ep['media_source_id'] == 'src-e1b']
                self.assertEqual(len(playing), 1)
                self.assertEqual(playing[0]['start_sec'], 123)
                file_path = playing[0]['file_path']
                self.assertTrue(file_path.startswith('/m/'), file_path)
                self.assertNotIn('..', file_path)
                self.assertIn('720p', file_path)

    # -- M2/M3: chosen-order ambiguity and identity conflict ----------
    def test_ambiguous_shared_source_and_path_inherits_nothing(self):
        items = [
            item('e1', 1, 1, '/m/Show.mkv',
                 [source('shared', '/m/Show.mkv')]),
            item('e2', 1, 2, '/m/Show.mkv',
                 [source('shared', '/m/Show.mkv')]),
        ]
        data = make_data(item_id='other', media_source_id='shared',
                         basename='Show.mkv', media_title='PLAYING',
                         file_path='/m/Show.mkv', start_sec=99)
        episodes, _, _ = run_list_episodes(items, data)
        self.assertEqual([ep['start_sec'] for ep in episodes],
                         [None, None])
        self.assertNotIn('PLAYING',
                         [ep['media_title'] for ep in episodes])

    def test_unique_source_conflicting_with_item_and_path(self):
        items = [
            item('e1', 1, 1, '/m/Show S01E01.mkv',
                 [source('src-e1', '/m/Show S01E01.mkv')]),
            item('e2', 1, 2, '/m/Show S01E02.mkv',
                 [source('src-e2', '/m/Show S01E02.mkv')]),
        ]
        # Item+path say E01, the unique source id sits on E02:
        # conflict means nobody inherits progress/title.
        data = make_data(item_id='e1', media_source_id='src-e2',
                         basename='Show S01E01.mkv',
                         media_title='PLAYING',
                         file_path='/m/Show S01E01.mkv', start_sec=99)
        episodes, _, _ = run_list_episodes(items, data)
        self.assertEqual([ep['start_sec'] for ep in episodes],
                         [None, None])
        self.assertNotIn('PLAYING',
                         [ep['media_title'] for ep in episodes])

    def test_stale_cross_item_id_does_not_steal_item_match(self):
        items = [
            item('e1', 1, 1, '/m/Show S01E01.mkv', [
                dict(source('shared', '/m/Show S01E01.mkv'),
                     ItemId='stale')]),
            item('e2', 1, 2, '/m/Show S01E02.mkv', [
                dict(source('shared', '/m/Show S01E02.mkv'),
                     ItemId='e1')]),
        ]
        data = make_data(item_id='e1', media_source_id='shared',
                         basename='Show S01E02.mkv',
                         media_title='PLAYING',
                         file_path='/m/Show S01E02.mkv', start_sec=99)
        episodes, _, _ = run_list_episodes(items, data)
        self.assertEqual(episodes[0]['start_sec'], 99)
        self.assertIsNone(episodes[1]['start_sec'])

    def test_stale_id_basename_drift_family(self):
        cases = [
            ('C:\\m\\SHOW S01E01 - 720p.mkv ', 'Show S01E01 - 720p.mkv'),
            ('/m/Cafe\u0301 - 720p.mkv', 'Café - 720p.mkv'),
            ('/m/Show S01E01 - 720p.mkv', 'show s01e01 - 720p.mkv'),
        ]
        for alt_path, basename in cases:
            with self.subTest(alt_path=alt_path, basename=basename):
                items = [
                    item('e1b', 1, 1, alt_path,
                         [source('src-e1b', alt_path)]),
                    item('e2', 1, 2, '/m/Show S01E02.mkv',
                         [source('src-e2', '/m/Show S01E02.mkv')]),
                ]
                data = self._playing_720_data(
                    media_source_id='reissued', basename=basename,
                    file_path='/converted/renamed.mkv')
                episodes, _, _ = run_list_episodes(items, data)
                self.assertEqual(episodes[0]['start_sec'], 123)
                self.assertIsNone(episodes[1]['start_sec'])

    # -- M5: title/intro identity collisions --------------------------
    def _title_items(self):
        return [
            item('e1', 1, 1, '/m/Show S01E01.mkv',
                 [source('src-e1', '/m/Show S01E01.mkv')]),
            item('e2', 1, 2, '/m/Show S01E02.mkv',
                 [source('src-e2', '/m/Show S01E02.mkv')]),
        ]

    def _title_data(self, episodes_info, **overrides):
        data = make_data(item_id='e2', media_source_id='src-e2',
                         basename='Show S01E02.mkv',
                         media_title='Show S01E02.mkv',
                         file_path='/m/Show S01E02.mkv',
                         episodes_info=episodes_info)
        data.update(overrides)
        return data

    def test_multi_episode_overwrite_clears_intro(self):
        double = {'Id': 'e1', 'SeasonId': 'season',
                  'SeriesName': 'Show', 'ParentIndexNumber': 1,
                  'IndexNumber': 1, 'IndexNumberEnd': 2,
                  'Name': 'Double',
                  'Chapters': [
                      {'MarkerType': 'IntroStart',
                       'StartPositionTicks': 5 * 10 ** 7},
                      {'MarkerType': 'IntroEnd',
                       'StartPositionTicks': 9 * 10 ** 7}]}
        single = {'Id': 'e1', 'SeasonId': 'season',
                  'SeriesName': 'Show', 'ParentIndexNumber': 1,
                  'IndexNumber': 1, 'Name': 'Single', 'Chapters': []}
        episodes, _, _ = run_list_episodes(
            self._title_items(), self._title_data([double, single]))
        self.assertIn('Single', episodes[0]['media_title'])
        self.assertIsNone(episodes[0]['intro_start'])
        self.assertIsNone(episodes[0]['intro_end'])
        episodes, _, _ = run_list_episodes(
            self._title_items(), self._title_data([single, double]))
        self.assertIn('Double', episodes[0]['media_title'])
        self.assertEqual(episodes[0]['intro_start'], 5)
        self.assertEqual(episodes[0]['intro_end'], 9)

    def test_special_numbered_unnumbered_key_forms(self):
        # Info numbers the special S00E01; the playlist item is
        # unnumbered with the same Id.
        items = [
            item('e1', 1, 1, '/m/Show S01E01.mkv',
                 [source('src-e1', '/m/Show S01E01.mkv')]),
            item('sp', None, None, '/m/Special.mkv',
                 [source('src-sp', '/m/Special.mkv')], name='Special'),
        ]
        info = [{'Id': 'sp', 'SeasonId': 'season',
                 'SeriesName': 'Show', 'ParentIndexNumber': 0,
                 'IndexNumber': 1, 'Name': 'Beach', 'Chapters': []}]
        episodes, _, _ = run_list_episodes(
            items, self._title_data(info, item_id='e1',
                                    media_source_id='src-e1',
                                    basename='Show S01E01.mkv',
                                    media_title='Show S01E01.mkv',
                                    file_path='/m/Show S01E01.mkv'))
        self.assertIn('Beach', episodes[1]['media_title'])
        # And the reverse: info unnumbered, playlist S00E01.
        items[1] = item('sp', 0, 1, '/m/Special.mkv',
                        [source('src-sp', '/m/Special.mkv')],
                        name='Special')
        info[0] = dict(info[0], ParentIndexNumber=None,
                       IndexNumber=None)
        episodes, _, _ = run_list_episodes(
            items, self._title_data(info, item_id='e1',
                                    media_source_id='src-e1',
                                    basename='Show S01E01.mkv',
                                    media_title='Show S01E01.mkv',
                                    file_path='/m/Show S01E01.mkv'))
        self.assertIn('Beach', episodes[1]['media_title'])

    def test_legacy_info_without_season_id_rescued(self):
        info = [
            {'SeriesName': 'Show', 'ParentIndexNumber': 1,
             'IndexNumber': 1, 'Name': 'First', 'Chapters': []},
            {'SeriesName': 'Show', 'ParentIndexNumber': 1,
             'IndexNumber': 2, 'Name': 'Second', 'Chapters': []},
        ]
        episodes, _, _ = run_list_episodes(
            self._title_items(), self._title_data(info))
        self.assertIn('First', episodes[0]['media_title'])

    def test_jellyfin_special_id_only_as_source_item_id(self):
        items = [
            item('e1', 1, 1, '/m/Show S01E01.mkv',
                 [source('src-e1', '/m/Show S01E01.mkv')]),
            item('sp', None, None, '/m/Special.mkv',
                 [source('src-sp', '/m/Special.mkv')], name='Special'),
        ]
        info = [{'SeasonId': 'season', 'SeriesName': 'Show',
                 'ParentIndexNumber': None, 'IndexNumber': None,
                 'Name': 'Beach', 'Chapters': [],
                 'MediaSources': [{'ItemId': 'sp'}]}]
        data = self._title_data(
            info, server='jellyfin', server_version='10.10.0',
            item_id='e1', media_source_id='src-e1',
            basename='Show S01E01.mkv',
            media_title='Show S01E01.mkv',
            file_path='/m/Show S01E01.mkv',
            main_ep_info={'SeasonId': 'season', 'SeriesId': 'series',
                          'CanDelete': True})
        episodes, _, _ = run_list_episodes(items, data)
        self.assertIn('Beach', episodes[1]['media_title'])

    def test_stale_cross_item_id_cannot_steal_special_title(self):
        items = [
            item('e1', 1, 1, '/m/Show S01E01.mkv',
                 [source('src-e1', '/m/Show S01E01.mkv')]),
            item('sp', None, None, '/m/Special.mkv',
                 [source('src-sp', '/m/Special.mkv')], name='Special'),
        ]
        info = [
            {'Id': 'sp', 'SeasonId': 'season', 'SeriesName': 'Show',
             'ParentIndexNumber': None, 'IndexNumber': None,
             'Name': 'Beach', 'Chapters': []},
            {'Id': 'e1', 'SeasonId': 'season', 'SeriesName': 'Show',
             'ParentIndexNumber': 1, 'IndexNumber': 1,
             'Name': 'First', 'Chapters': [],
             'MediaSources': [{'ItemId': 'sp'}]},
        ]
        episodes, _, _ = run_list_episodes(
            items, self._title_data(info, item_id='e1',
                                    media_source_id='src-e1',
                                    basename='Show S01E01.mkv',
                                    media_title='Show S01E01.mkv',
                                    file_path='/m/Show S01E01.mkv'))
        self.assertIn('Beach', episodes[1]['media_title'])

    # -- M6: empty-identity alternate/default -------------------------
    def test_empty_identity_alternate_kept_by_path(self):
        items = [
            item('', 1, 1, '/m/Show S01E01 - 1080p.mkv', [
                source('src-e1a', '/m/Show S01E01 - 1080p.mkv',
                       name='Show S01E01 - 1080p'),
                source(None, '/m/Show S01E01 - 720p.mkv',
                       name='Show S01E01 - 720p'),
            ]),
            item('e2', 1, 2, '/m/Show S01E02 - 1080p.mkv',
                 [source('src-e2', '/m/Show S01E02 - 1080p.mkv')]),
        ]
        data = self._playing_720_data(item_id='',
                                      media_source_id='')
        episodes, _, _ = run_list_episodes(items, data)
        self.assertEqual(episodes[0]['basename'],
                         'Show S01E01 - 720p.mkv')
        self.assertEqual(episodes[0]['start_sec'], 123)
        self.assertEqual(episodes[0]['media_path'],
                         '/m/Show S01E01 - 720p.mkv')
        self.assertEqual(episodes[0]['stream_url'], '')

    def test_idless_default_no_broken_url_no_inherit(self):
        items = [
            item('', 1, 1, '/m/Show S01E01.mkv',
                 [source(None, '/m/Show S01E01.mkv')]),
            item('e2', 1, 2, '/m/Show S01E02.mkv',
                 [source('src-e2', '/m/Show S01E02.mkv')]),
        ]
        data = make_data(item_id='', media_source_id='',
                         basename='Show S01E01.mkv',
                         media_title='PLAYING',
                         file_path='/m/Show S01E01.mkv', start_sec=99)
        episodes, _, _ = run_list_episodes(items, data)
        self.assertEqual(episodes[0]['stream_url'], '')
        self.assertNotIn('/videos//', episodes[0]['media_path'])
        self.assertEqual(episodes[0]['media_path'],
                         '/m/Show S01E01.mkv')
        self.assertEqual([ep['start_sec'] for ep in episodes],
                         [None, None])
        self.assertNotIn('PLAYING',
                         [ep['media_title'] for ep in episodes])

    # -- LOW: playlist ids, dedup discriminator, sub extension --------
    def test_playlist_ids_validated_deduped_chunked(self):
        playlist_info = [{'Id': f'e{i}'} for i in range(1, 206)]
        playlist_info += [{'Id': 'e1'}, {'Id': 'bad,evil'},
                          {'Id': 'bad id'}, {'Id': ''}, 'junk']
        captured = []

        class FakeThin:
            def __init__(self, _data):
                pass

            def get_items(self, ids, params):
                captured.append((list(ids), params['Ids']))
                return {'Items': [
                    item(wire, 1, int(wire[1:]),
                         f'/m/Show {wire}.mkv',
                         [source(f'src-{wire}', f'/m/Show {wire}.mkv')])
                    for wire in ids]}

        data = make_data(
            item_id='e205', media_source_id='src-e205',
            basename='Show e205.mkv', media_title='PLAYING',
            file_path='/m/Show e205.mkv', start_sec=77,
            playlist_info=playlist_info)
        with mock.patch.object(data_parser, 'EmbyApiThin', FakeThin), \
                mock.patch.object(data_parser, 'configs', _Configs()), \
                mock.patch.object(data_parser, 'logger', mock.Mock()):
            episodes = data_parser.list_episodes(data)
        all_ids = [wire for ids, _ in captured for wire in ids]
        self.assertEqual(len(all_ids), 205)
        self.assertEqual(len(set(all_ids)), 205)
        self.assertTrue(all(len(ids) <= 50 for ids, _ in captured))
        self.assertNotIn('bad,evil', ','.join(
            joined for _, joined in captured))
        self.assertEqual(len(episodes), 205)
        playing = [ep for ep in episodes if ep['item_id'] == 'e205']
        self.assertEqual(playing[0]['start_sec'], 77)

    def test_dedup_casefold_and_container_discriminators(self):
        # Fallback identities differing only by path case dedup.
        items = [
            item('e1', 1, 1, '/m/Show S01E01.mkv',
                 [source('src-e1', '/m/Show S01E01.mkv')]),
            item('sp', None, None, '/m/Special.mkv',
                 [source(None, '/m/Special.mkv')], name='Special'),
            item('sp', None, None, '/M/SPECIAL.MKV',
                 [source(None, '/M/SPECIAL.MKV')], name='Special'),
        ]
        data = make_data(
            server='jellyfin', server_version='10.10.0',
            item_id='e1', media_source_id='src-e1',
            basename='Show S01E01.mkv',
            media_title='Show S01E01.mkv',
            file_path='/m/Show S01E01.mkv',
            main_ep_info={'SeasonId': 'season', 'SeriesId': 'series',
                          'CanDelete': False})
        episodes, _, _ = run_list_episodes(items, data)
        self.assertEqual(len(episodes), 2)
        # Pathless same-Name entries with different containers keep.
        items = [
            item('e1', 1, 1, '/m/Show S01E01.mkv',
                 [source('src-e1', '/m/Show S01E01.mkv')]),
            item('sp', None, None, '',
                 [source(None, '', name='Special',
                         container='mkv')], name='Special'),
            item('sp', None, None, '',
                 [source(None, '', name='Special',
                         container='mp4')], name='Special'),
        ]
        episodes, _, _ = run_list_episodes(items, data)
        self.assertEqual(len(episodes), 3)
        self.assertIn('.mkv?', episodes[1]['stream_url'])
        self.assertIn('.mp4?', episodes[2]['stream_url'])

    def test_parse_item_sub_extension_sanitized(self):
        streams = [{'Type': 'Subtitle', 'IsExternal': True,
                    'Path': 'x.srt?api_key=evil&x=1', 'Index': 3}]
        items = [
            item('e1', 1, 1, '/m/Show S01E01.mkv', [
                dict(source('src-e1', '/m/Show S01E01.mkv'),
                     MediaStreams=streams)]),
            item('e2', 1, 2, '/m/Show S01E02.mkv',
                 [source('src-e2', '/m/Show S01E02.mkv')]),
        ]
        data = make_data(item_id='e1', media_source_id='src-e1',
                         basename='Show S01E01.mkv',
                         media_title='Show S01E01.mkv',
                         file_path='/m/Show S01E01.mkv',
                         sub_inner_idx=1)
        episodes, _, _ = run_list_episodes(items, data)
        self.assertTrue(episodes[0]['sub_file'].endswith('/Stream.srt'))
        self.assertNotIn('evil', episodes[0]['sub_file'])



class EighthReviewListTest(unittest.TestCase):
    """H2: same-episode versions sharing one source id."""

    @staticmethod
    def basenames(episodes):
        return [ep['basename'] for ep in episodes]

    def _playing_shared_720(self, **overrides):
        data = make_data(item_id='e1b', media_source_id='shared',
                         basename='Show S01E01 - 720p.mkv',
                         media_title='PLAYING',
                         file_path='/m/Show S01E01 - 720p.mkv',
                         start_sec=55)
        data.update(overrides)
        return data

    def test_same_episode_shared_source_id_collapsed(self):
        items = [
            item('e1a', 1, 1, '/m/Show S01E01 - 1080p.mkv', [
                source('shared', '/m/Show S01E01 - 1080p.mkv',
                       name='Show S01E01 - 1080p'),
                source('shared', '/m/Show S01E01 - 720p.mkv',
                       name='Show S01E01 - 720p', item_id='e1b'),
            ]),
            item('e2', 1, 2, '/m/Show S01E02 - 1080p.mkv',
                 [source('src-e2', '/m/Show S01E02 - 1080p.mkv')]),
        ]
        episodes, _, _ = run_list_episodes(
            items, self._playing_shared_720())
        self.assertEqual(self.basenames(episodes), [
            'Show S01E01 - 720p.mkv', 'Show S01E02 - 1080p.mkv'])
        self.assertEqual([ep['item_id'] for ep in episodes],
                         ['e1b', 'e2'])
        self.assertEqual([ep['start_sec'] for ep in episodes],
                         [55, None])
        self.assertEqual(episodes[0]['media_title'], 'PLAYING')

    def test_same_episode_shared_source_id_legacy(self):
        items = [
            item('e1a', 1, 1, '/m/Show S01E01 - 1080p.mkv',
                 [source('shared', '/m/Show S01E01 - 1080p.mkv')]),
            item('e1b', 1, 1, '/m/Show S01E01 - 720p.mkv',
                 [source('shared', '/m/Show S01E01 - 720p.mkv')]),
            item('e2', 1, 2, '/m/Show S01E02 - 1080p.mkv',
                 [source('src-e2', '/m/Show S01E02 - 1080p.mkv')]),
        ]
        episodes, _, _ = run_list_episodes(
            items, self._playing_shared_720())
        self.assertEqual(self.basenames(episodes), [
            'Show S01E01 - 720p.mkv', 'Show S01E02 - 1080p.mkv'])
        self.assertEqual([ep['start_sec'] for ep in episodes],
                         [55, None])

    def test_same_episode_shared_source_id_path_disambiguates(self):
        # No alternate ItemId: both flattened entries carry the
        # parent item id, so the playing path identifies the 720p.
        items = [
            item('e1', 1, 1, '/m/Show S01E01 - 1080p.mkv', [
                source('shared', '/m/Show S01E01 - 1080p.mkv',
                       name='Show S01E01 - 1080p'),
                source('shared', '/m/Show S01E01 - 720p.mkv',
                       name='Show S01E01 - 720p'),
            ]),
            item('e2', 1, 2, '/m/Show S01E02 - 1080p.mkv',
                 [source('src-e2', '/m/Show S01E02 - 1080p.mkv')]),
        ]
        episodes, _, _ = run_list_episodes(
            items, self._playing_shared_720(item_id='e1'))
        self.assertEqual(self.basenames(episodes), [
            'Show S01E01 - 720p.mkv', 'Show S01E02 - 1080p.mkv'])
        self.assertEqual(episodes[0]['start_sec'], 55)

    def test_same_episode_shared_source_id_ambiguous_keeps_both(self):
        # Truly ambiguous (unknown item, renamed path): both
        # versions stay in the playlist and neither inherits.
        items = [
            item('e1a', 1, 1, '/m/Show S01E01 - 1080p.mkv', [
                source('shared', '/m/Show S01E01 - 1080p.mkv',
                       name='Show S01E01 - 1080p'),
                source('shared', '/m/Show S01E01 - 720p.mkv',
                       name='Show S01E01 - 720p', item_id='e1b'),
            ]),
            item('e2', 1, 2, '/m/Show S01E02 - 1080p.mkv',
                 [source('src-e2', '/m/Show S01E02 - 1080p.mkv')]),
        ]
        data = self._playing_shared_720(
            item_id='other', basename='renamed.mkv',
            file_path='/converted/renamed.mkv')
        episodes, _, _ = run_list_episodes(items, data)
        self.assertEqual(self.basenames(episodes), [
            'Show S01E01 - 1080p.mkv', 'Show S01E01 - 720p.mkv',
            'Show S01E02 - 1080p.mkv'])
        self.assertEqual([ep['start_sec'] for ep in episodes],
                         [None, None, None])
        self.assertNotIn('PLAYING',
                         [ep['media_title'] for ep in episodes])

    def test_shared_source_id_true_duplicate_still_dedups(self):
        # Collapsed alternate + legacy listing of the same file
        # under the same shared id is one version, not two.
        items = [
            item('e1a', 1, 1, '/m/Show S01E01 - 1080p.mkv', [
                source('shared', '/m/Show S01E01 - 1080p.mkv',
                       name='Show S01E01 - 1080p'),
                source('shared', '/m/Show S01E01 - 720p.mkv',
                       name='Show S01E01 - 720p', item_id='e1b'),
            ]),
            item('e1b', 1, 1, '/m/Show S01E01 - 720p.mkv',
                 [source('shared', '/m/Show S01E01 - 720p.mkv')]),
            item('e2', 1, 2, '/m/Show S01E02 - 1080p.mkv',
                 [source('src-e2', '/m/Show S01E02 - 1080p.mkv')]),
        ]
        episodes, _, _ = run_list_episodes(
            items, self._playing_shared_720())
        self.assertEqual(self.basenames(episodes), [
            'Show S01E01 - 720p.mkv', 'Show S01E02 - 1080p.mkv'])
        self.assertEqual(episodes[0]['start_sec'], 55)


class EighthReviewReceivedTest(unittest.TestCase):
    """M2/M3/M4 and L1-L7 in parse_received_data_emby."""

    # -- M2: lone surrogates -------------------------------------------
    def test_lone_surrogate_id_and_tokens_do_not_crash(self):
        self.assertNotEqual(data_parser._url_id('x\ud800y'),
                            data_parser._url_id('x\ud801y'))
        self.assertNotEqual(data_parser._url_id('x\ud800y'),
                            data_parser._url_id('x\ufffdy'))
        self.assertEqual(data_parser._url_id('x\ud800y'),
                         'x%ED%A0%80y')
        long_a = 's' * 300 + '\ud800'
        long_b = 's' * 300 + '\ud801'
        self.assertNotEqual(data_parser._url_id(long_a),
                            data_parser._url_id(long_b))

        def mutate(received):
            received['playbackData']['PlaySessionId'] = 's\ud802'

        result = run_received(
            [received_source('x\ud800y', '/m/Show - 720p.mkv')],
            query_id='x\ud800y', api_key='k\ud801y',
            item_id='e\ud803', mutate=mutate)
        self.assertEqual(result['media_source_id'], 'x\ud800y')
        self.assertIn('MediaSourceId=x%ED%A0%80y',
                      result['stream_url'])
        self.assertIn('api_key=k%ED%A0%81y', result['stream_url'])
        self.assertIn('PlaySessionId=s%ED%A0%82',
                      result['stream_url'])
        self.assertIn('/videos/e%ED%A0%83/', result['stream_url'])

    # -- M3: ambiguous respellings --------------------------------------
    def test_find_by_id_ambiguous_respellings(self):
        padded = {'Id': '0123', 'Path': '/m/Padded.mkv'}
        plain = {'Id': '123', 'Path': '/m/Plain.mkv'}
        find = lambda cands, value: data_parser._find_by_id(
            cands, value, lambda c: c.get('Id'))
        self.assertIsNone(find([padded, plain], '00123'))
        self.assertIs(find([padded, plain], '0123'), padded)
        self.assertIs(find([padded, plain], '123'), plain)
        self.assertIs(find([plain], '00123'), plain)
        guid = '01234567-89ab-cdef-0123-456789abcdef'
        lower = {'Id': guid}
        upper = {'Id': guid.upper()}
        mixed = guid[:18] + guid[18:].upper()
        self.assertIsNone(find([upper, lower], mixed))
        self.assertIs(find([upper, lower], guid.upper()), upper)
        plus = {'Id': 'a+b'}
        space = {'Id': 'a b'}
        self.assertIsNone(find([plus, space], 'a%20b'))
        self.assertIs(find([plus, space], 'a b'), space)
        self.assertIs(find([plus, space], 'a+b'), plus)
        # Duplicate listings of one identical entry are that entry.
        self.assertEqual(find([dict(plain), dict(plain)], '00123'),
                         plain)

    def test_ambiguous_source_id_falls_back_to_path_and_item(self):
        sources = [
            received_source('0123', '/m/Padded.mkv', name='Padded'),
            received_source('123', '/m/Plain.mkv', name='Plain',
                            type_='Alternate'),
        ]
        result = run_received(sources, query_id='00123',
                              main_path='/m/Plain.mkv')
        self.assertEqual(result['media_source_id'], '123')
        self.assertEqual(result['basename'], 'Plain.mkv')
        # Shared id, distinct versions: ItemId identifies playing.
        sources = [
            received_source('shared', '/m/Show - 1080p.mkv',
                            name='Show - 1080p'),
            dict(received_source('shared', '/m/Show - 720p.mkv',
                                 name='Show - 720p',
                                 type_='Alternate'),
                 ItemId='e1b'),
        ]
        result = run_received(sources, query_id='shared',
                              main_path='/m/Show - 720p.mkv',
                              item_id='e1b')
        self.assertEqual(result['basename'], 'Show - 720p.mkv')
        self.assertEqual(result['item_id'], 'e1b')

    # -- M4: Items as last segment / lowercase --------------------------
    def test_items_segment_edge_cases(self):
        result = run_received(
            [received_source('src1', '/m/Show - 720p.mkv')],
            playback_url='http://host/emby/Items'
                         '?MediaSourceId=src1&X-Emby-Token=key')
        self.assertEqual(result['item_id'], '')
        self.assertEqual(result['media_source_id'], 'src1')
        result = run_received(
            [received_source('src1', '/m/Show - 720p.mkv')],
            playback_url='http://host/emby/items/e9/PlaybackInfo'
                         '?MediaSourceId=src1&X-Emby-Token=key')
        self.assertEqual(result['item_id'], 'e9')
        self.assertIn('/videos/e9/', result['stream_url'])
        result = run_received(
            [received_source('src1', '/m/Show - 720p.mkv')],
            playback_url='http://host/emby/Items/'
                         '?MediaSourceId=src1&X-Emby-Token=key')
        self.assertEqual(result['item_id'], '')

    # -- L1: Unicode head junk, https: //, blob: ------------------------
    def test_unicode_head_junk_and_scheme_spacing(self):
        for source_path in ('\xa0https://remote/e.mkv',
                            '\u3000https://remote/e.mkv',
                            '\x85https://remote/e.mkv',
                            '\u202fhttps://remote/e.mkv',
                            '\u200ehttps://remote/e.mkv',
                            '\u00adhttps://remote/e.mkv',
                            'https: //remote/e.mkv',
                            'https:\xa0//remote/e.mkv'):
            with self.subTest(source_path=repr(source_path)):
                result = run_received(
                    [received_source('src1', source_path,
                                     container='strm')],
                    main_path='/m/Show - 720p.strm', mount=True)
                self.assertTrue(result['is_http_source'])
                self.assertFalse(result['mount_disk_mode'])
                self.assertEqual(result['basename'],
                                 'Show - 720p.strm')
        result = run_received(
            [received_source('src1', 'https: //remote/e.mkv',
                             container='strm')],
            main_path='/m/Show - 720p.strm', mount=True,
            strm_direct=True)
        self.assertEqual(result['media_path'],
                         'https://remote/e.mkv')
        result = run_received(
            [received_source('src1', 'blob:https://remote/e.mkv',
                             container='strm')],
            main_path='/m/Show - 720p.strm', mount=True)
        self.assertTrue(result['is_strm'])
        self.assertFalse(result['is_http_source'])
        self.assertFalse(result['mount_disk_mode'])
        self.assertEqual(result['media_path'], result['stream_url'])
        # Windows drive spellings stay local.
        self.assertFalse(data_parser._is_remote_path(
            'C: \\media\\e.mkv'))
        self.assertFalse(data_parser._is_remote_path(
            'a://media/e.mkv'))
        self.assertTrue(data_parser._is_remote_path(
            'blob:https://remote/e.mkv'))

    # -- L2: Jellyfin token containing '=' ------------------------------
    def test_jellyfin_auth_token_with_equals(self):
        url = ('http://host/Items/e1/PlaybackInfo'
               '?MediaSourceId=src1')
        result = run_received(
            [received_source('src1', '/m/Show - 720p.mkv')],
            playback_url=url,
            headers={'Authorization':
                     'MediaBrowser Client="x=y", DeviceId="dev=1", '
                     'Token="abc123=="'})
        self.assertEqual(result['server'], 'jellyfin')
        self.assertEqual(result['api_key'], 'abc123==')
        self.assertEqual(result['device_id'], 'dev=1')
        self.assertIn('api_key=abc123%3D%3D', result['stream_url'])
        result = run_received(
            [received_source('src1', '/m/Show - 720p.mkv')],
            playback_url=url,
            headers={'authorization':
                     'MediaBrowser token=abc==, deviceid=dev'})
        self.assertEqual(result['api_key'], 'abc==')
        self.assertEqual(result['device_id'], 'dev')

    # -- L3: server-address spellings -----------------------------------
    def test_server_address_spellings(self):
        cases = [
            ('http://host:8096/', 'http://host:8096/emby/videos/'),
            ('http://host:8096/emby',
             'http://host:8096/emby/videos/'),
            ('http://host:8096/emby/',
             'http://host:8096/emby/videos/'),
            ('//host:8096', 'http://host:8096/emby/videos/'),
            ('host:8096/', 'http://host:8096/emby/videos/'),
            ('HTTPS://host:8096/', 'https://host:8096/emby/videos/'),
            ('http://host:8096/proxy',
             'http://host:8096/proxy/emby/videos/'),
        ]
        for address, prefix in cases:
            with self.subTest(address=address):
                result = run_received(
                    [received_source('src1', '/m/Show - 720p.mkv')],
                    server_address=address)
                self.assertTrue(
                    result['stream_url'].startswith(prefix),
                    result['stream_url'])
                self.assertNotIn('//videos', result['stream_url']
                                 .split('://', 1)[1])
        result = run_received(
            [received_source('src1', '/m/Show - 720p.mkv')],
            server_address='http://host:8096/jellyfin/',
            playback_url='http://host/Items/e1/PlaybackInfo'
                         '?MediaSourceId=src1',
            headers={'Authorization': 'MediaBrowser Token="t"'})
        self.assertTrue(result['stream_url'].startswith(
            'http://host:8096/jellyfin/videos/'),
            result['stream_url'])

    # -- L4: subtitle DeliveryUrl ---------------------------------------
    def test_subtitle_delivery_url_joining(self):
        def run_delivery(delivery, codec='ass'):
            streams = [{'Type': 'Subtitle', 'IsExternal': True,
                        'Codec': codec, 'Index': 0,
                        'DeliveryUrl': delivery}]
            return run_received(
                [received_source('src1', '/m/Show - 720p.mkv',
                                 streams=streams)],
                sub_index=0)

        cases = [
            ('https://other/sub.ass', 'https://other/sub.ass'),
            ('//other/sub.ass', 'http://other/sub.ass'),
            ('https: //other/sub.ass', 'https://other/sub.ass'),
            ('Videos/e1/Subtitles/0/Stream.ass?api_key=x',
             'http://host:8096/Videos/e1/Subtitles/0/Stream.ass'
             '?api_key=x'),
            ('/Videos/e1/Subtitles/0/Stream.ass?api_key=x',
             'http://host:8096/Videos/e1/Subtitles/0/Stream.ass'
             '?api_key=x'),
        ]
        for delivery, expected in cases:
            with self.subTest(delivery=delivery):
                self.assertEqual(run_delivery(delivery)['sub_file'],
                                 expected)
        # Malformed DeliveryUrl falls back to the constructed URL.
        result = run_delivery(123)
        self.assertIn('/emby/videos/e1/src1/Subtitles/0/0/'
                      'Stream.ass', result['sub_file'])
        # The pot/srt rule applies whatever the codec case.
        result = run_delivery('https://other/sub.srt', codec='SRT')
        self.assertIn('/Stream.srt', result['sub_file'])
        self.assertNotIn('other', result['sub_file'])

    # -- L5: file://localhost and opaque file: --------------------------
    def test_file_url_localhost_and_opaque(self):
        self.assertEqual(
            data_parser._local_path('file://localhost/m/e.mkv'),
            '/m/e.mkv')
        self.assertEqual(
            data_parser._local_path('file://LOCALHOST/C:/e.mkv'),
            'C:/e.mkv')
        self.assertEqual(
            data_parser._local_path('file://localhost'), '/')
        self.assertEqual(
            data_parser._local_path('file:host/e.mkv'), 'host/e.mkv')
        self.assertEqual(
            data_parser._local_path('file:C:e.mkv'), 'C:e.mkv')
        self.assertEqual(
            data_parser._local_path('file://server/share/e.mkv'),
            '//server/share/e.mkv')
        result = run_received(
            [received_source(
                'src1', 'file://localhost/m/Show - 720p.mkv')],
            main_path='file://localhost/m/Show - 720p.mkv',
            mount=True)
        self.assertTrue(result['mount_disk_mode'])
        self.assertEqual(result['media_path'],
                         '/local/m/Show - 720p.mkv')

    # -- L7: malformed top-level types ----------------------------------
    def test_malformed_top_level_types_degrade(self):
        sources = [received_source('src1', '/m/Show - 720p.mkv')]

        def set_key(key, value):
            return lambda received: received.__setitem__(key, value)

        def set_extra(key, value):
            return lambda received: received['extraData'] \
                .__setitem__(key, value)

        cases = [
            (set_extra('mainEpInfo', ['junk']), 'src1'),
            (set_extra('episodesInfo', {'junk': 1}), 'src1'),
            (set_extra('playlistInfo', 'junk'), 'src1'),
            (set_key('extraData', ['junk']), 'src1'),
            (set_key('playbackData', ['junk']), 'src1'),
            (set_key('ApiClient', 'junk'), 'src1'),
            (set_key('playbackUrl', 12345), 'src1'),
            (set_key('request', ['junk']), 'src1'),
            (set_key('request', {'headers': ['junk']}), 'src1'),
            (lambda received: received.clear(), ''),
        ]
        for mutate, expected_id in cases:
            with self.subTest(mutate=mutate):
                result = run_received(list(sources), mutate=mutate)
                self.assertEqual(result['media_source_id'],
                                 expected_id)
                self.assertIn('stream_url', result)
        result = run_received(
            list(sources), mutate=set_extra('episodesInfo',
                                            {'junk': 1}))
        self.assertEqual(result['episodes_info'], [])
        result = run_received(
            list(sources), mutate=set_extra('playlistInfo', 'junk'))
        self.assertEqual(result['playlist_info'], [])
        result = run_received(
            list(sources), mutate=set_key('ApiClient', 'junk'))
        self.assertEqual(result['netloc'], '')
        self.assertEqual(result['scheme'], 'http')
        result = run_received(
            list(sources), mutate=set_key('playbackUrl', 12345))
        self.assertEqual(result['item_id'], '')

        def bad_session(received):
            received['playbackData']['PlaySessionId'] = ['junk']
            received['playbackData']['MediaSources'] = {'junk': 1}

        result = run_received(list(sources), mutate=bad_session)
        self.assertEqual(result['play_session_id'], '')
        self.assertIn('PlaySessionId=&', result['stream_url'])

    # -- Speculative: strm query/container spellings --------------------
    def test_strm_query_and_container_spellings(self):
        self.assertTrue(data_parser._is_strm_path(
            'https:e.strm?x=1'))
        self.assertTrue(data_parser._is_strm_path(
            'file:///m/Show.strm?x=1'))
        # Plain local paths keep '?' as a possible filename char.
        self.assertFalse(data_parser._is_strm_path(
            'Show.strm?x=1'))
        self.assertTrue(data_parser._is_strm_source(
            '/m/e.mkv', {'Container': 'strm.'}))
        self.assertTrue(data_parser._is_strm_source(
            '/m/e.mkv', {'Container': '.STRM.'}))
        result = run_received(
            [received_source('src1', 'https://remote/e.mkv',
                             container='strm.')],
            main_path='/m/Show - 720p.mkv', mount=True)
        self.assertTrue(result['is_strm'])
        self.assertFalse(result['mount_disk_mode'])


if __name__ == '__main__':
    unittest.main()


class AudioSubtitleChoiceTest(unittest.TestCase):
    """Detail-page audio/subtitle selection reaches mpv arguments."""

    def test_audio_index_and_explicit_no_subtitle(self):
        streams = [
            {'Type': 'Video', 'Index': 0},
            {'Type': 'Audio', 'Index': 1},
            {'Type': 'Audio', 'Index': 2},
            {'Type': 'Subtitle', 'Index': 3, 'Title': '简体中文'},
        ]
        data = run_received(
            [received_source('src1', '/m/Show - 720p.mkv',
                             streams=streams)],
            playback_url=(
                'http://host/emby/Items/item1/PlaybackInfo'
                '?MediaSourceId=src1&X-Emby-Token=t'
                '&X-Emby-Device-Id=device&AudioStreamIndex=2'
                '&SubtitleStreamIndex=-2&StartTimeTicks=0&UserId=user'))
        # Global stream Index 2 is the second audio track for mpv.
        self.assertEqual(data['audio_inner_idx'], 2)
        self.assertTrue(data['sub_none'])
        self.assertEqual(data['sub_inner_idx'], 0)


class StreamChoiceMatchTest(unittest.TestCase):
    """Playlist episodes carry the detail-page stream choice."""

    def test_match_by_language_and_title(self):
        from utils import data_parser
        choice = data_parser._stream_descriptor(
            {'Language': 'jpn', 'Title': 'Japanese',
             'DisplayTitle': 'Japanese - AAC'})
        streams = [
            {'Type': 'Audio', 'Index': 1, 'Language': 'eng',
             'Title': 'English'},
            {'Type': 'Audio', 'Index': 2, 'Language': 'jpn',
             'Title': 'Japanese'},
        ]
        matched = data_parser._match_stream_choice(streams, choice)
        self.assertEqual(matched['Index'], 2)

    def test_ambiguous_language_only_does_not_guess(self):
        from utils import data_parser
        choice = {'language': 'chi', 'title': '', 'displaytitle': ''}
        streams = [
            {'Type': 'Subtitle', 'Index': 2, 'Language': 'chi',
             'Title': '简体'},
            {'Type': 'Subtitle', 'Index': 3, 'Language': 'chi',
             'Title': '繁体'},
        ]
        self.assertIsNone(
            data_parser._match_stream_choice(streams, choice))

    def test_no_subtitle_blocks_borrowed_subtitle(self):
        # sub_extract_priority borrows a subtitle from another
        # version; explicit no-subtitle must win over it.
        import inspect
        from utils import data_parser
        source = inspect.getsource(data_parser.parse_received_data_emby)
        self.assertIn('not sub_none and not sub_delivery_url', source)


class PlaylistFallbackTest(unittest.TestCase):
    """Season fetch failure must not degrade to a single episode
    when the caller already supplied the episode list (local page)."""

    def _items(self):
        return [
            item('e1a', 1, 1, '/m/Show S01E01 - 1080p.mkv',
                 [source('src-e1a', '/m/Show S01E01 - 1080p.mkv')]),
            item('e2', 1, 2, '/m/Show S01E02 - 1080p.mkv',
                 [source('src-e2', '/m/Show S01E02 - 1080p.mkv')]),
        ]

    def _run(self, thin_result, episodes_info):
        class FakeThin:
            def __init__(self, _data):
                pass

            def list_season_eps(self, season_id, params):
                if isinstance(thin_result, Exception):
                    raise thin_result
                return thin_result

        data = make_data(episodes_info=episodes_info)
        with mock.patch.object(data_parser, 'EmbyApiThin', FakeThin), \
                mock.patch.object(data_parser, 'configs', _Configs()), \
                mock.patch.object(data_parser, 'logger', mock.Mock()):
            return data_parser.list_episodes(data)

    def test_fetch_error_falls_back_to_caller_list(self):
        episodes = self._run(TimeoutError('slow proxy'), self._items())
        self.assertEqual([ep['item_id'] for ep in episodes],
                         ['e1a', 'e2'])

    def test_empty_fetch_falls_back_to_caller_list(self):
        episodes = self._run({'Items': []}, self._items())
        self.assertEqual([ep['item_id'] for ep in episodes],
                         ['e1a', 'e2'])

    def test_sourceless_caller_list_not_used(self):
        episodes = self._run({'Items': []},
                             [{'Id': 'e1a'}, {'Id': 'e2'}])
        self.assertEqual(len(episodes), 1)  # single-episode degrade

    def test_fallback_does_not_mutate_caller_list(self):
        items = self._items()
        self._run(TimeoutError('slow proxy'), items)
        self.assertEqual(items[0]['Id'], 'e1a')
        self.assertNotIn('_path_identity', items[0])

    def test_wrong_season_caller_list_not_used(self):
        wrong = [
            item('f1', 2, 1, '/m/Show S02E01.mkv',
                 [source('src-f1', '/m/Show S02E01.mkv')]),
            item('f2', 2, 2, '/m/Show S02E02.mkv',
                 [source('src-f2', '/m/Show S02E02.mkv')]),
        ]
        data = make_data(item_id='e2', media_source_id='src-e2',
                         basename='Show S01E02.mkv',
                         media_title='Show S01E02.mkv',
                         file_path='/m/Show S01E02.mkv',
                         episodes_info=wrong)
        episodes, _, _ = run_list_episodes([], data)
        self.assertEqual(len(episodes), 1)  # single-episode degrade
        self.assertNotIn(episodes[0]['item_id'], ('f1', 'f2'))

    def test_caller_list_matched_by_source_item_id(self):
        # Collapsed alternate: playing id only rides as a source
        # ItemId inside another entry.
        caller = [
            item('e1', 1, 1, '/m/Show S01E01.mkv', [
                source('src-e1', '/m/Show S01E01.mkv'),
                source('src-e1b', '/m/Show S01E01 - 720p.mkv',
                       item_id='e1b'),
            ]),
            item('e2', 1, 2, '/m/Show S01E02.mkv',
                 [source('src-e2', '/m/Show S01E02.mkv')]),
        ]
        data = make_data(item_id='e1b', media_source_id='src-e1b',
                         basename='Show S01E01 - 720p.mkv',
                         media_title='Show S01E01 - 720p.mkv',
                         file_path='/m/Show S01E01 - 720p.mkv',
                         episodes_info=caller)
        episodes, _, _ = run_list_episodes([], data)
        self.assertEqual([ep['item_id'] for ep in episodes],
                         ['e1b', 'e2'])


class PlaylistSkipFetchTest(PlaylistFallbackTest):
    """Caller list containing the playing episode replaces the
    season fetch; a list predating the newest episode does not."""

    def test_caller_list_with_playing_episode_skips_fetch(self):
        fetched = {'Items': [
            item('x1', 1, 1, '/m/Other S01E01.mkv',
                 [source('src-x1', '/m/Other S01E01.mkv')])]}
        episodes = self._run(fetched, self._items())
        self.assertEqual([ep['item_id'] for ep in episodes],
                         ['e1a', 'e2'])

    def test_caller_list_without_playing_episode_fetches(self):
        stale = [item('e1a', 1, 1, '/m/Show S01E01 - 1080p.mkv',
                      [source('src-e1a',
                              '/m/Show S01E01 - 1080p.mkv')])]
        data = make_data(item_id='e2', media_source_id='src-e2',
                         basename='Show S01E02 - 1080p.mkv',
                         media_title='Show S01E02 - 1080p.mkv',
                         file_path='/m/Show S01E02 - 1080p.mkv',
                         episodes_info=stale)
        fetched = {'Items': self._items()}

        class FakeThin:
            def __init__(self, _data):
                pass

            def list_season_eps(self, season_id, params):
                return fetched

        with mock.patch.object(data_parser, 'EmbyApiThin', FakeThin), \
                mock.patch.object(data_parser, 'configs', _Configs()), \
                mock.patch.object(data_parser, 'logger', mock.Mock()):
            episodes = data_parser.list_episodes(data)
        self.assertEqual([ep['item_id'] for ep in episodes],
                         ['e1a', 'e2'])


class PlaylistStaleSourceTest(PlaylistFallbackTest):
    """A changed source id (file replaced server-side) must
    invalidate the cached caller list and trigger a fetch."""

    def test_stale_source_id_fetches(self):
        stale = [
            item('e1a', 1, 1, '/m/Show S01E01 - 1080p.mkv',
                 [source('src-old', '/m/Show S01E01 - 1080p.mkv')]),
            item('e2', 1, 2, '/m/Show S01E02 - 1080p.mkv',
                 [source('src-e2-old',
                         '/m/Show S01E02 - 1080p.mkv')]),
        ]
        fetched = {'Items': self._items()}
        episodes = self._run(fetched, stale)
        self.assertEqual([ep['item_id'] for ep in episodes],
                         ['e1a', 'e2'])
        # The fetched list won: its source id is in the URL,
        # the stale cached one is not.
        urls = ' '.join(ep.get('stream_url') or '' for ep in episodes)
        self.assertIn('src-e1a', urls)
        self.assertNotIn('src-old', urls)


class PlaylistFetchFailureFallbackTest(PlaylistFallbackTest):
    """Fetch failure reuses the same contains-playing predicate
    as the skip path, including collapsed-alternate ItemId."""

    def test_item_id_match_fallback_on_fetch_failure(self):
        # No media_source_id; playing episode only identifiable
        # via a source's ItemId inside another entry.
        caller = [
            item('e1a', 1, 1, '/m/Show S01E01 - 1080p.mkv',
                 [dict(source('src-e1a',
                              '/m/Show S01E01 - 1080p.mkv'),
                       ItemId='e2')]),
            item('e3', 1, 3, '/m/Show S01E03 - 1080p.mkv',
                 [source('src-e3', '/m/Show S01E03 - 1080p.mkv')]),
        ]
        data = make_data(item_id='e2', media_source_id=None,
                         basename='Show S01E02 - 1080p.mkv',
                         media_title='Show S01E02 - 1080p.mkv',
                         file_path='/m/Show S01E02 - 1080p.mkv',
                         episodes_info=caller)

        class FakeThin:
            def __init__(self, _data):
                pass

            def list_season_eps(self, season_id, params):
                raise TimeoutError('slow proxy')

        with mock.patch.object(data_parser, 'EmbyApiThin', FakeThin), \
                mock.patch.object(data_parser, 'configs', _Configs()), \
                mock.patch.object(data_parser, 'logger', mock.Mock()):
            episodes = data_parser.list_episodes(data)
        self.assertEqual([ep['item_id'] for ep in episodes],
                         ['e1a', 'e3'])
