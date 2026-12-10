import os
import sys
import threading
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from utils.player_manager import pick_strm_source  # noqa: E402
from utils.players import (  # noqa: E402
    init_player_instance, is_pre_start_episode, locate_current_index, playlist_add_mpv)
from utils.python_mpv_jsonipc import MPV  # noqa: E402


def episode(item_id, basename, index=None, path='', parent=None):
    return {'item_id': item_id, 'basename': basename, 'index': index,
            'file_path': path, 'media_source_id': f'src-{item_id}',
            'ParentIndexNumber': parent}


class LocateCurrentTest(unittest.TestCase):
    def test_item_id_wins_when_multi_version_basename_differs(self):
        episodes = [episode('100', 'S01E01.VCB.mkv', 1),
                    episode('101', 'S01E02.VCB.mkv', 2),
                    episode('102', 'S01E03.VCB.mkv', 3)]
        # No index to fall back on: only the item id can locate the playing
        # episode when its version-specific name differs.
        current = episode('101', 'S01E02.Baha.mkv')
        for ep in episodes + [current]:
            ep.pop('media_source_id')
        self.assertEqual(locate_current_index(episodes, current), 1)

    def test_basename_fallback(self):
        episodes = [{'basename': 'a.mkv'}, {'basename': 'b.mkv'}]
        current = {'basename': 'b.mkv'}
        self.assertEqual(locate_current_index(episodes, current), 1)

    def test_missing_current_returns_none(self):
        episodes = [episode('1', 'a.mkv'), episode('2', 'b.mkv')]
        current = episode('9', 'z.mkv', index=9)
        self.assertIsNone(locate_current_index(episodes, current))

    def test_item_id_wins_over_same_index_from_another_season(self):
        episodes = [episode('205', 'S02E05.mkv', 5, parent=2),
                    episode('105', 'S01E05.mkv', 5, parent=1),
                    episode('103', 'S01E03.mkv', 3, parent=1)]
        # Index 5 is ambiguous and the playing name differs, so only item_id
        # can pick the right season.
        current = episode('105', 'S01E05.Baha.mkv', 5, parent=1)
        for ep in episodes + [current]:
            ep.pop('media_source_id')
        self.assertEqual(locate_current_index(episodes, current), 1)

    def test_index_fallback_uses_main_ep_info(self):
        episodes = [episode('205', 'S02E05.mkv', 5, parent=2),
                    episode('105', 'S01E05.mkv', 5, parent=1)]
        current = {'basename': 'S01E05.other.mkv',
                   'main_ep_info': {'IndexNumber': 5, 'ParentIndexNumber': 1}}
        self.assertEqual(locate_current_index(episodes, current), 1)

    def test_index_fallback_only_when_unambiguous(self):
        episodes = [{'index': 5, 'basename': 'a.mkv'},
                    {'index': 3, 'basename': 'b.mkv'}]
        current = {'index': 3, 'basename': 'b.mkv'}
        self.assertEqual(locate_current_index(episodes, current), 1)

    def test_ambiguous_index_falls_back_to_basename(self):
        episodes = [episode('1', 'a.mkv', 5), episode('2', 'b.mkv', 5)]
        current = {'basename': 'b.mkv', 'main_ep_info': {'IndexNumber': 5}}
        self.assertEqual(locate_current_index(episodes, current), 1)

    def test_media_source_wins_when_versions_share_episode_item_id(self):
        # Flattened multi-version data keeps the episode id on every sibling, so
        # only the media source id tells the versions apart.
        episodes = [episode('100', 'S01E01.1080p.mkv', 1, '/m/S01E01.1080p.mkv', parent=1),
                    episode('100', 'S01E01.720p.mkv', 1, '/m/S01E01.720p.mkv', parent=1),
                    episode('101', 'S01E02.mkv', 2, '/m/S01E02.mkv', parent=1)]
        episodes[1]['media_source_id'] = 'src-720'
        current = {'item_id': '100', 'media_source_id': 'src-720',
                   'file_path': '/m/S01E01.720p.mkv'}
        self.assertEqual(locate_current_index(episodes, current), 1)

    def test_weak_fallback_not_used_when_identity_mismatches(self):
        # Identity fields are present on both sides and match nothing: the
        # playing episode is absent, so an index/basename lookalike must not
        # be marked as the start file.
        episodes = [episode('101', 'S01E01.mkv', 1, '/m/S01E01.mkv', parent=1),
                    episode('102', 'S01E02.mkv', 2, '/m/S01E02.mkv', parent=1)]
        current = {'item_id': '999', 'media_source_id': 'src-999',
                   'file_path': '/elsewhere/S01E01.mkv', 'basename': 'S01E01.mkv',
                   'index': 1, 'main_ep_info': {'IndexNumber': 1, 'ParentIndexNumber': 1}}
        self.assertIsNone(locate_current_index(episodes, current))

    def test_ambiguous_basename_fallback_returns_none(self):
        episodes = [{'basename': 'S01E01.mkv'}, {'basename': 'S01E01.mkv'}]
        current = {'basename': 'S01E01.mkv'}
        self.assertIsNone(locate_current_index(episodes, current))

    def test_version_priority_is_media_source_then_path_then_item_id(self):
        # Both siblings share the episode id; in each case a lower-priority
        # hint would select the 1080p version, while the expected match is 720p.
        episodes = [episode('100', 'S01E01.1080p.mkv', 1, '/m/S01E01.1080p.mkv', parent=1),
                    episode('100', 'S01E01.720p.mkv', 1, '/m/S01E01.720p.mkv', parent=1)]
        episodes[1]['media_source_id'] = 'src-720'
        cases = (
            # The playing media source wins over a stale path to its sibling.
            ({'item_id': '100', 'media_source_id': 'src-720',
              'file_path': '/m/S01E01.1080p.mkv'}, 1),
            # Without a media source id, the path is the next discriminator.
            ({'item_id': '100', 'file_path': '/m/S01E01.720p.mkv'}, 1),
        )
        for data, expected in cases:
            with self.subTest(data=data):
                self.assertEqual(locate_current_index(episodes, data), expected)


class PreStartEpisodeTest(unittest.TestCase):
    def test_missing_start_marker_has_no_pre_start_episodes(self):
        # Locating failed: playlist_add_mpv appends the list from its first
        # episode, so nothing can precede the start file.
        episodes = [{'basename': 'S01E01.mkv'}, {'basename': 'S01E02.mkv'}]
        self.assertFalse(is_pre_start_episode(episodes, 1))

    def test_only_episodes_inserted_before_the_start_file_match(self):
        episodes = [{'basename': 'S01E01.mkv'}, {'basename': 'S01E02.mkv'},
                    {'basename': 'S01E03.mkv', 'is_start_file': True},
                    {'basename': 'S01E04.mkv'}]
        self.assertTrue(is_pre_start_episode(episodes, 0))
        self.assertTrue(is_pre_start_episode(episodes, 1))
        self.assertFalse(is_pre_start_episode(episodes, 2))
        self.assertFalse(is_pre_start_episode(episodes, 3))


class _FakeMpv:
    is_iina = False
    is_mpvnet = False

    def __init__(self):
        self.commands = []
        self.done = threading.Event()

    def command(self, *args):
        self.commands.append(args)
        if args == ('get_property', 'command-list'):
            return [{'name': 'loadfile', 'args': [{'name': 'index'}]}]
        if args == ('script-message', 'etlp-playlist-done'):
            self.done.set()
        return None

    def wait_for_property(self, *_args):
        pass


class PlaylistAddTest(unittest.TestCase):
    def test_current_episode_is_not_appended_when_basename_differs(self):
        current = {
            'item_id': '105', 'media_source_id': 'src-105', 'index': 5,
            'basename': 'S01E05.VCB.mkv', 'media_title': 'S01E05 VCB',
            'media_path': '/media/current', 'file_path': '/media/current',
            'sub_file': None, 'fake_name': 'current', 'intro_end': None,
        }
        other = {
            'item_id': '106', 'media_source_id': 'src-106', 'index': 6,
            'basename': 'S01E06.VCB.mkv', 'media_title': 'S01E06 VCB',
            'media_path': '/media/other', 'file_path': '/media/other',
            'sub_file': None, 'fake_name': 'other', 'intro_end': None,
        }
        data = {
            'item_id': '105', 'media_source_id': 'src-105',
            'basename': 'S01E05.Baha.mkv',  # different version name
            'file_path': '/media/current', 'mount_disk_mode': False,
            'sub_file': '', 'gui_without_confirm': None,
        }
        mpv = _FakeMpv()
        playlist_add_mpv(mpv, data, eps_data=[current, other])
        self.assertTrue(mpv.done.wait(2))
        loadfiles = [cmd for cmd in mpv.commands if cmd[0] == 'loadfile']
        self.assertEqual([cmd[1] for cmd in loadfiles], ['/media/other'])

    def test_missing_current_does_not_skip_first_episode(self):
        first = {
            'item_id': '101', 'media_source_id': 'src-101', 'index': 1,
            'basename': 'S01E01.mkv', 'media_title': 'S01E01',
            'media_path': '/media/first', 'file_path': '/media/first',
            'sub_file': None, 'fake_name': 'first', 'intro_end': None,
        }
        second = {
            'item_id': '102', 'media_source_id': 'src-102', 'index': 2,
            'basename': 'S01E02.mkv', 'media_title': 'S01E02',
            'media_path': '/media/second', 'file_path': '/media/second',
            'sub_file': None, 'fake_name': 'second', 'intro_end': None,
        }
        data = {
            'item_id': '999', 'media_source_id': 'src-999',
            'basename': 'S01E99.mkv', 'file_path': '/media/unknown',
            'mount_disk_mode': False, 'sub_file': '', 'gui_without_confirm': None,
        }
        mpv = _FakeMpv()
        playlist_add_mpv(mpv, data, eps_data=[first, second])
        self.assertTrue(mpv.done.wait(2))
        loadfiles = [cmd[1] for cmd in mpv.commands if cmd[0] == 'loadfile']
        self.assertEqual(loadfiles, ['/media/first', '/media/second'])
        self.assertFalse(any(ep.get('is_start_file') for ep in (first, second)))

    def test_sibling_version_of_current_episode_is_not_appended(self):
        # Jellyfin 10.x (non-admin) keeps one playlist entry per version; the
        # version that is playing must be skipped, not its sibling.
        default = {
            'item_id': '100', 'media_source_id': 'src-1080', 'index': 1,
            'basename': 'S01E01.1080p.mkv', 'media_title': 'S01E01 1080p',
            'media_path': '/media/1080', 'file_path': '/media/1080',
            'sub_file': None, 'fake_name': '1080', 'intro_end': None,
        }
        playing = {
            'item_id': '100', 'media_source_id': 'src-720', 'index': 1,
            'basename': 'S01E01.720p.mkv', 'media_title': 'S01E01 720p',
            'media_path': '/media/720', 'file_path': '/media/720',
            'sub_file': None, 'fake_name': '720', 'intro_end': None,
        }
        other = {
            'item_id': '101', 'media_source_id': 'src-101', 'index': 2,
            'basename': 'S01E02.mkv', 'media_title': 'S01E02',
            'media_path': '/media/next', 'file_path': '/media/next',
            'sub_file': None, 'fake_name': 'next', 'intro_end': None,
        }
        data = {
            'item_id': '100', 'media_source_id': 'src-720',
            'basename': 'S01E01.720p.mkv', 'file_path': '/media/720',
            'mount_disk_mode': False, 'sub_file': '', 'gui_without_confirm': None,
        }
        mpv = _FakeMpv()
        playlist_add_mpv(mpv, data, eps_data=[default, playing, other])
        self.assertTrue(mpv.done.wait(2))
        loadfiles = [cmd[1] for cmd in mpv.commands if cmd[0] == 'loadfile']
        self.assertTrue(playing.get('is_start_file'))
        self.assertNotIn('/media/720', loadfiles)
        self.assertCountEqual(loadfiles, ['/media/1080', '/media/next'])


    def test_same_basename_sibling_versions_do_not_overwrite_each_other(self):
        # Same basename in different directories -> identical media_title.
        # The playing version keeps the title mpv already reports; its sibling
        # is disambiguated, and the sibling's loadfile force-media-title must
        # match its playlist_data key or progress lookup would miss/swap.
        def version(source_id, directory):
            return {
                'item_id': '100', 'media_source_id': source_id, 'index': 1,
                'basename': 'S01E01.mkv', 'media_title': 'Show | S01E01.mkv',
                'media_path': f'/{directory}/S01E01.mkv',
                'file_path': f'/{directory}/S01E01.mkv',
                'sub_file': None, 'fake_name': directory, 'intro_end': None,
            }

        sibling = version('src-a', 'ver_a')
        playing = version('src-b', 'ver_b')
        other = {
            'item_id': '101', 'media_source_id': 'src-101', 'index': 2,
            'basename': 'S01E02.mkv', 'media_title': 'Show | S01E02.mkv',
            'media_path': '/ver_b/S01E02.mkv', 'file_path': '/ver_b/S01E02.mkv',
            'sub_file': None, 'fake_name': 'next', 'intro_end': None,
        }
        # Stale state from a previous playlist_add_mpv on the same dicts.
        sibling['is_start_file'] = True
        sibling['mpv_cmd'] = ['loadfile', '/stale']
        data = {
            'item_id': '100', 'media_source_id': 'src-b',
            'basename': 'S01E01.mkv', 'file_path': '/ver_b/S01E01.mkv',
            'mount_disk_mode': False, 'sub_file': '', 'gui_without_confirm': None,
        }
        mpv = _FakeMpv()
        playlist_data = playlist_add_mpv(mpv, data, eps_data=[sibling, playing, other])
        self.assertTrue(mpv.done.wait(2))

        self.assertEqual(list(playlist_data.values()), [sibling, playing, other])
        self.assertTrue(playing.get('is_start_file'))
        self.assertFalse(sibling.get('is_start_file'))
        self.assertEqual(playlist_data['Show | S01E01.mkv'], playing)
        sibling_key = next(k for k, ep in playlist_data.items() if ep is sibling)
        self.assertNotEqual(sibling_key, 'Show | S01E01.mkv')
        self.assertIn('ver_a', sibling_key)

        loadfiles = {cmd[1]: cmd for cmd in mpv.commands if cmd[0] == 'loadfile'}
        self.assertNotIn('/ver_b/S01E01.mkv', loadfiles)
        options = loadfiles['/ver_a/S01E01.mkv'][-1]
        self.assertEqual(options, {'force-media-title': sibling_key,
                                   'osd-playing-msg': sibling_key, 'start': '0'})
        self.assertEqual(sibling['mpv_cmd'][1], '/ver_a/S01E01.mkv')


class InitPlayerTest(unittest.TestCase):
    def test_retries_with_backoff_instead_of_fixed_one_second(self):
        calls = []

        def flaky():
            calls.append(1)
            if len(calls) < 3:
                raise ConnectionError('not ready')
            return 'connected'

        started = time.monotonic()
        self.assertEqual(init_player_instance(flaky), 'connected')
        self.assertLess(time.monotonic() - started, 1.0)
        self.assertEqual(len(calls), 3)

    def test_fast_failures_stop_at_deadline(self):
        calls = []

        def always_fail():
            calls.append(1)
            raise ConnectionError('not ready')

        started = time.monotonic()
        self.assertIsNone(init_player_instance(always_fail, timeout=0.35))
        elapsed = time.monotonic() - started
        self.assertLess(elapsed, 1.0)
        self.assertGreaterEqual(len(calls), 2)

    def test_slow_attempt_with_inner_retry_is_not_amplified(self):
        # Constructors with their own inner retry (Windows pipe, MPC) block
        # for seconds per call; retrying them would multiply the total wait.
        calls = []

        def slow_fail():
            calls.append(1)
            time.sleep(1.05)
            raise ConnectionError('not ready')

        started = time.monotonic()
        self.assertIsNone(init_player_instance(slow_fail, timeout=6))
        self.assertEqual(len(calls), 1)
        self.assertLess(time.monotonic() - started, 2.0)

    @unittest.skipIf(os.name == 'nt', 'unix socket path')
    def test_failed_mpv_init_does_not_leak_threads(self):
        before = threading.active_count()
        with self.assertRaises(Exception):
            MPV(start_mpv=False, ipc_socket='/tmp/etlp-no-such-socket-xyz')
        deadline = time.monotonic() + 2
        while threading.active_count() > before and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertLessEqual(threading.active_count(), before)


class PickStrmSourceTest(unittest.TestCase):
    def test_current_version_with_runtime_wins(self):
        sources = [{'Id': 'a', 'RunTimeTicks': 10}, {'Id': 'b', 'RunTimeTicks': 20}]
        source, borrowed = pick_strm_source(sources, 'b')
        self.assertEqual(source['Id'], 'b')
        self.assertFalse(borrowed)

    def test_current_version_without_runtime_borrows_duration_only(self):
        sources = [{'Id': 'a', 'RunTimeTicks': 10}, {'Id': 'b'}]
        source, borrowed = pick_strm_source(sources, 'b')
        self.assertEqual(source['Id'], 'a')
        self.assertTrue(borrowed)

    def test_unknown_current_version_uses_first_timed_source(self):
        sources = [{'Id': 'a', 'RunTimeTicks': 10}]
        source, borrowed = pick_strm_source(sources, 'gone')
        self.assertEqual(source['Id'], 'a')
        self.assertFalse(borrowed)

    def test_no_timed_source(self):
        self.assertEqual(pick_strm_source([{'Id': 'a'}], 'a'), (None, False))


if __name__ == '__main__':
    unittest.main()
