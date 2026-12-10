import json
import os
import socket
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from utils import players as players_module  # noqa: E402
from utils import player_manager as player_manager_module  # noqa: E402
from utils.player_manager import (  # noqa: E402
    PrefetchManager, next_ep_redirect_state, pick_strm_source)
from utils.players import (  # noqa: E402
    MPCHttpApi, init_player_instance, is_pre_start_episode, locate_current_index,
    playlist_add_mpv)
from utils import python_mpv_jsonipc as ipc_module  # noqa: E402
from utils.python_mpv_jsonipc import (  # noqa: E402
    MPV, MPVError, MPVInter, UnixSocket, WindowsSocket)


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

    def command(self, *args, **_kwargs):
        self.commands.append(args)
        if args == ('get_property', 'command-list'):
            return [{'name': 'loadfile', 'args': [{'name': 'index'}]}]
        if args == ('script-message', 'etlp-playlist-done'):
            self.done.set()
        return None

    def wait_for_property(self, *_args, **_kwargs):
        pass


def wait_mpv_cmd_final(testcase, episodes, timeout=2):
    """_mpv_cmd_final is set in adding_thread's finally, after the
    etlp-playlist-done command sets _FakeMpv.done: poll instead of
    asserting immediately and racing the adding thread."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if all(ep.get('_mpv_cmd_final') for ep in episodes):
            return
        time.sleep(0.01)
    testcase.fail('_mpv_cmd_final not set for all episodes')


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



    def _plain_ep(self, item_id, name):
        return {
            'item_id': item_id, 'media_source_id': f'src-{item_id}',
            'index': int(item_id), 'basename': f'{name}.mkv',
            'media_title': name, 'media_path': f'/media/{name}',
            'file_path': f'/media/{name}', 'sub_file': None,
            'fake_name': name, 'intro_end': None,
        }

    def _plain_data(self, item_id='1', name='ep1'):
        return {
            'item_id': item_id, 'media_source_id': f'src-{item_id}',
            'basename': f'{name}.mkv', 'file_path': f'/media/{name}',
            'mount_disk_mode': False, 'sub_file': '',
            'gui_without_confirm': None,
        }

    def test_malformed_start_episode_does_not_mis_mark_next(self):
        playing = self._plain_ep('1', 'ep1')
        playing['media_title'] = ''
        playing['basename'] = ''
        second = self._plain_ep('2', 'ep2')
        third = self._plain_ep('3', 'ep3')
        mpv = _FakeMpv()
        playlist_data = playlist_add_mpv(
            mpv, self._plain_data(), eps_data=[playing, second, third])
        self.assertTrue(mpv.done.wait(2))
        # ep2 is loadfile'd (not mis-marked as already playing) and
        # nobody carries the start marker.
        loadfiles = [cmd[1] for cmd in mpv.commands if cmd[0] == 'loadfile']
        self.assertEqual(loadfiles, ['/media/ep2', '/media/ep3'])
        self.assertFalse(any(ep.get('is_start_file')
                             for ep in (second, third)))
        self.assertEqual(list(playlist_data.values()), [second, third])

    def test_generator_episodes_and_blank_title_fallback(self):
        playing = self._plain_ep('1', 'ep1')
        second = self._plain_ep('2', 'ep2')
        second['media_title'] = '   '
        mpv = _FakeMpv()
        playlist_data = playlist_add_mpv(
            mpv, self._plain_data(),
            eps_data=(ep for ep in [playing, second]))
        self.assertTrue(mpv.done.wait(2))
        loadfiles = [cmd[1] for cmd in mpv.commands if cmd[0] == 'loadfile']
        self.assertEqual(loadfiles, ['/media/ep2'])
        self.assertIn('ep2.mkv', playlist_data)

    def test_stale_redirect_state_cleared_on_episode_reuse(self):
        playing = self._plain_ep('1', 'ep1')
        second = self._plain_ep('2', 'ep2')
        second['_redirect_pending_remove'] = {
            'cu_id': 1, 'copy_id': 3, 'old_next_id': 2}
        second['redirect_url'] = 'http://cdn/old-session'
        mpv = _FakeMpv()
        playlist_add_mpv(mpv, self._plain_data(),
                         eps_data=[playing, second])
        self.assertTrue(mpv.done.wait(2))
        self.assertNotIn('_redirect_pending_remove', second)
        self.assertNotIn('redirect_url', second)

    def test_loadfile_timeout_does_not_drop_remaining_episodes(self):
        class TimeoutMpv(_FakeMpv):
            def command(self, *args, **_kwargs):
                if args[0] == 'loadfile' and args[1] == '/media/ep2':
                    self.commands.append(args)
                    raise TimeoutError('reply lost')
                return super().command(*args)

        playing = self._plain_ep('1', 'ep1')
        second = self._plain_ep('2', 'ep2')
        third = self._plain_ep('3', 'ep3')
        mpv = TimeoutMpv()
        playlist_add_mpv(mpv, self._plain_data(),
                         eps_data=[playing, second, third])
        self.assertTrue(mpv.done.wait(2))
        loadfiles = [cmd[1] for cmd in mpv.commands if cmd[0] == 'loadfile']
        self.assertEqual(loadfiles, ['/media/ep2', '/media/ep3'])
        self.assertTrue(second.get('_mpv_cmd_uncertain'))
        self.assertIn('mpv_cmd', third)
        wait_mpv_cmd_final(self, (playing, second, third))



    def test_malformed_start_keeps_pre_episodes_inserted(self):
        pre = self._plain_ep('0', 'ep0')
        playing = self._plain_ep('1', 'ep1')
        playing['media_title'] = None
        playing['basename'] = None
        second = self._plain_ep('2', 'ep2')
        mpv = _FakeMpv()
        playlist_add_mpv(mpv, self._plain_data(),
                         eps_data=[pre, playing, second])
        self.assertTrue(mpv.done.wait(2))
        loadfiles = [(cmd[1], cmd[2]) for cmd in mpv.commands
                     if cmd[0] == 'loadfile']
        self.assertCountEqual(loadfiles, [('/media/ep0', 'insert-at'),
                                          ('/media/ep2', 'append')])
        self.assertFalse(any(ep.get('is_start_file')
                             for ep in (pre, second)))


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
        # Attempts at ~0.05/0.15/0.30s; the next 0.3s delay would consume
        # the remaining budget, so no attempt starts at the deadline.
        self.assertEqual(len(calls), 3)
        self.assertGreaterEqual(elapsed, 0.28)
        self.assertLess(elapsed, 0.45)

    def test_slow_failure_retries_when_budget_allows(self):
        # A constructor that waited internally (Windows pipe poll, slow
        # property-list) and failed once may succeed on a second attempt
        # when the deadline still has room for another such attempt.
        calls = []

        def slow_then_ok():
            calls.append(1)
            if len(calls) == 1:
                time.sleep(1.05)
                raise ConnectionError('pipe not ready yet')
            return 'connected'

        started = time.monotonic()
        self.assertEqual(init_player_instance(slow_then_ok, timeout=3), 'connected')
        self.assertEqual(len(calls), 2)
        self.assertLess(time.monotonic() - started, 2.6)

    def test_slow_attempts_are_not_amplified_beyond_budget(self):
        calls = []

        def slow_fail():
            calls.append(1)
            time.sleep(1.05)
            raise ConnectionError('not ready')

        started = time.monotonic()
        self.assertIsNone(init_player_instance(slow_fail, timeout=6))
        elapsed = time.monotonic() - started
        # Retries happen only while another 1.05s attempt plus its backoff
        # fits the budget: 4 attempts ending at ~4.8s, never a 5th attempt
        # overshooting the 6s deadline.
        self.assertEqual(len(calls), 4)
        self.assertGreaterEqual(elapsed, 4.6)
        self.assertLess(elapsed, 5.2)

    def test_slow_failure_is_final_when_budget_cannot_fit_another(self):
        calls = []

        def slow_fail():
            calls.append(1)
            time.sleep(1.05)
            raise ConnectionError('not ready')

        started = time.monotonic()
        self.assertIsNone(init_player_instance(slow_fail, timeout=2.0))
        self.assertEqual(len(calls), 1)
        self.assertLess(time.monotonic() - started, 1.4)

    def test_default_attempt_bound_is_conservative(self):
        # Without attempt_budget the retry gate estimates the next
        # attempt at 1.5x the last duration: a 1.05s failure with 2.6s
        # budget must not retry (estimating from the raw duration
        # would, and a slower retry would overshoot).
        calls = []

        def slow_fail():
            calls.append(1)
            time.sleep(1.05)
            raise ConnectionError('not ready')

        self.assertIsNone(init_player_instance(slow_fail, timeout=2.6))
        self.assertEqual(len(calls), 1)

    def test_tiny_budget_still_attempts_once(self):
        calls = []

        def ok():
            calls.append(1)
            return 'connected'

        started = time.monotonic()
        self.assertEqual(init_player_instance(ok, timeout=0.01), 'connected')
        self.assertEqual(len(calls), 1)
        self.assertLess(time.monotonic() - started, 0.04)

    def test_slow_retry_gated_on_attempt_upper_bound_not_last_duration(self):
        # First attempt takes 1.05s; a retry could take up to the known
        # 2.5s upper bound (durations vary), which no longer fits the 3s
        # budget -- estimating from the last duration would wrongly retry.
        calls = []

        def slow_fail():
            calls.append(1)
            time.sleep(1.05)
            raise ConnectionError('not ready')

        started = time.monotonic()
        self.assertIsNone(init_player_instance(slow_fail, timeout=3, attempt_budget=2.5))
        self.assertEqual(len(calls), 1)
        self.assertLess(time.monotonic() - started, 1.4)

    @unittest.skipIf(os.name == 'nt', 'unix socket path')
    def test_failed_mpv_init_raises_oserror(self):
        with self.assertRaises(OSError):
            MPV(start_mpv=False, ipc_socket='/tmp/etlp-no-such-socket-xyz')

    def test_checked_init_rejects_dead_object_for_retry(self):
        # EOF after MPV.__init__'s last check: the checked wrapper
        # must raise so init_player_instance retries, not hand back
        # a dead object.
        dead = mock.Mock()
        dead.is_alive.return_value = False
        with mock.patch.object(players_module, 'MPV', return_value=dead):
            with self.assertRaises(ConnectionError):
                players_module._init_mpv_checked(
                    start_mpv=False, ipc_socket='pipe')
        dead.terminate.assert_called_once_with()
        alive = mock.Mock()
        alive.is_alive.return_value = True
        with mock.patch.object(players_module, 'MPV', return_value=alive):
            self.assertIs(players_module._init_mpv_checked(
                start_mpv=False, ipc_socket='pipe'), alive)

    def test_player_start_survives_dead_connection_first_commands(self):
        # Connection dies right after init: sub-add/chapters/script
        # messages all BrokenPipe, but startup returns the handle
        # for stop_sec tracking instead of dying in the start thread.
        fake_mpv = mock.Mock()
        fake_mpv.command = mock.Mock(
            side_effect=BrokenPipeError('mpv gone'))
        fake_mpv.on_event = lambda _name: (lambda func: func)
        captured = {}

        def fake_init(_function, timeout=None, attempt_budget=None, **_kwargs):
            captured['timeout'] = timeout
            captured['attempt_budget'] = attempt_budget
            return fake_mpv

        with mock.patch.object(players_module.subprocess, 'Popen',
                               return_value=mock.Mock(pid=123)), \
                mock.patch.object(players_module, 'activate_window_by_pid'), \
                mock.patch.object(players_module, 'init_player_instance',
                                  fake_init), \
                mock.patch.object(players_module.configs.raw, 'get',
                                  return_value=''), \
                mock.patch.object(players_module.configs, 'fullscreen', False), \
                mock.patch.object(players_module.configs, 'disable_audio', False):
            result = players_module.mpv_player_start(
                ['mpvnet', 'http://host/ep1'], start_sec=0,
                sub_file='http://host/sub.srt', media_title='Ep1',
                data={'intro_start': 0, 'intro_end': 90,
                      'main_ep_info': None})
        self.assertIs(result['mpv'], fake_mpv)
        # Budget covers pipe poll + both list commands + probe +
        # cleanup joins, and the total fits two worst-case attempts
        # so a slow first failure can always retry (bound >= timeout
        # previously made slow retries impossible).
        self.assertEqual(captured['attempt_budget'],
                         players_module._MPV_INIT_ATTEMPT_BUDGET)
        self.assertGreater(captured['timeout'],
                           2 * captured['attempt_budget'])



    def test_mpv_slow_failure_retries_with_real_budget(self):
        # Integration with the actual mpv budget/timeout pair: a
        # >1s first failure (Windows pipe poll / dead-on-verify)
        # must retry, not return None. Previously attempt_budget=13
        # exceeded the 12s total and this never retried.
        calls = []

        def slow_then_ok():
            calls.append(1)
            if len(calls) == 1:
                time.sleep(1.05)
                raise ConnectionError('pipe not ready yet')
            return 'connected'

        self.assertEqual(
            init_player_instance(
                slow_then_ok, timeout=players_module._MPV_INIT_TIMEOUT,
                attempt_budget=players_module._MPV_INIT_ATTEMPT_BUDGET),
            'connected')
        self.assertEqual(len(calls), 2)

    def test_checked_init_probe_and_terminate_failures(self):
        # is_alive raising must still terminate and surface as
        # ConnectionError; terminate raising must not mask it.
        broken = mock.Mock()
        broken.is_alive.side_effect = RuntimeError('flag read failed')
        with mock.patch.object(players_module, 'MPV', return_value=broken):
            with self.assertRaises(ConnectionError):
                players_module._init_mpv_checked(
                    start_mpv=False, ipc_socket='pipe')
        broken.terminate.assert_called_once_with()

        dead = mock.Mock()
        dead.is_alive.return_value = False
        dead.terminate.side_effect = RuntimeError('cleanup failed')
        with mock.patch.object(players_module, 'MPV', return_value=dead):
            with self.assertRaises(ConnectionError):
                players_module._init_mpv_checked(
                    start_mpv=False, ipc_socket='pipe')

        # EOF not yet processed by the recv thread: flags read alive
        # but the probe command dies -> reject for retry.
        corpse = mock.Mock()
        corpse.is_alive.return_value = True
        corpse.command.side_effect = BrokenPipeError('eof')
        with mock.patch.object(players_module, 'MPV', return_value=corpse):
            with self.assertRaises(ConnectionError):
                players_module._init_mpv_checked(
                    start_mpv=False, ipc_socket='pipe')
        corpse.terminate.assert_called_once_with()

        # Probe timeout with flags still alive is a busy mpv, not a
        # dead one: keep the handle.
        busy = mock.Mock()
        busy.is_alive.return_value = True
        busy.command.side_effect = TimeoutError('busy loading')
        with mock.patch.object(players_module, 'MPV', return_value=busy):
            self.assertIs(players_module._init_mpv_checked(
                start_mpv=False, ipc_socket='pipe'), busy)
        busy.terminate.assert_not_called()

        # Probe timeout and flags now dead: reject.
        dying = mock.Mock()
        dying.is_alive.side_effect = [True, False]
        dying.command.side_effect = TimeoutError('no reply')
        with mock.patch.object(players_module, 'MPV', return_value=dying):
            with self.assertRaises(ConnectionError):
                players_module._init_mpv_checked(
                    start_mpv=False, ipc_socket='pipe')
        dying.terminate.assert_called_once_with()

    def test_cache_intro_start_malformed_messages_do_not_raise(self):
        handlers = {}
        fake_mpv = mock.Mock()
        fake_mpv.command = mock.Mock(return_value=None)
        fake_mpv.on_event = lambda name: (
            lambda func: handlers.setdefault(name, func))
        with mock.patch.object(players_module.subprocess, 'Popen',
                               return_value=mock.Mock(pid=123)), \
                mock.patch.object(players_module, 'activate_window_by_pid'), \
                mock.patch.object(players_module, 'init_player_instance',
                                  lambda *_a, **_k: fake_mpv), \
                mock.patch.object(players_module.configs.raw, 'get',
                                  return_value=''), \
                mock.patch.object(players_module.configs, 'fullscreen', False), \
                mock.patch.object(players_module.configs, 'disable_audio', False):
            players_module.mpv_player_start(
                ['mpv', 'http://host/ep1'], start_sec=0,
                media_title='Ep1',
                data={'intro_start': 0, 'intro_end': None,
                      'main_ep_info': {'SeriesName': 'IntroTestShow',
                                       'SeriesId': 'intro-test-1'}})
        handler = handlers['client-message']
        for msg in (None, {}, {'args': None}, {'args': ['intro-start-sec']},
                    {'args': ['intro-start-sec', 'abc']},
                    {'args': ['intro-start-sec', '1e999']},
                    {'args': ['intro-start-sec', float('nan')]},
                    {'args': ['intro-start-sec', -5]},
                    {'args': 'intro-start-sec'}):
            handler(msg)  # must not raise
        handler({'args': ['intro-start-sec', '42.9']})
        settings = players_module.MpvPersonal.settings['intro_start']
        self.assertEqual(settings.get('IntroTestShow-intro-test-1'), '42')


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


class LocatePartialIdentityTest(unittest.TestCase):
    def test_int_item_id_matches_string_item_id(self):
        episodes = [episode('101', 'S01E01.mkv', 1), episode('102', 'S01E02.mkv', 2)]
        for ep in episodes:
            ep.pop('media_source_id')
        self.assertEqual(locate_current_index(episodes, {'item_id': 102}), 1)

    def test_missing_field_on_playing_entry_does_not_seal_fallback(self):
        # The playing entry has no media_source_id while its sibling does;
        # the old any-field-checked rule returned None here.
        episodes = [
            {'item_id': '100', 'basename': 'S01E01.mkv', 'index': 1,
             'file_path': '/a/S01E01.mkv'},
            {'item_id': '101', 'media_source_id': 'src-b', 'basename': 'S01E02.mkv',
             'index': 2, 'file_path': '/b/S01E02.mkv'},
        ]
        data = {'media_source_id': 'src-a', 'basename': 'S01E01.mkv', 'index': 1}
        self.assertEqual(locate_current_index(episodes, data), 0)

    def test_weak_candidate_with_mismatching_identity_is_vetoed(self):
        episodes = [
            {'item_id': '101', 'basename': 'S01E01.mkv', 'index': 1},
            {'basename': 'S01E02.mkv', 'index': 2},
        ]
        data = {'item_id': '999', 'basename': 'S01E01.mkv', 'index': 1}
        self.assertIsNone(locate_current_index(episodes, data))

    def test_vetoed_index_candidate_falls_through_to_basename(self):
        episodes = [
            {'item_id': '101', 'basename': 'S01E01.mkv', 'index': 1},
            {'basename': 'S01E02.mkv', 'index': 2},
        ]
        data = {'item_id': '999', 'basename': 'S01E02.mkv', 'index': 1}
        self.assertEqual(locate_current_index(episodes, data), 1)

    def test_path_representation_difference_does_not_seal_fallback(self):
        # Same file as a drive-letter path vs a mount path: the mismatch
        # must not conclusively seal off the index/basename fallback.
        episodes = [{'basename': 'S01E01.mkv', 'index': 1,
                     'file_path': '/media/S01E01.mkv'},
                    {'basename': 'S01E02.mkv', 'index': 2,
                     'file_path': '/media/S01E02.mkv'}]
        data = {'file_path': r'D:\media\S01E01.mkv',
                'basename': 'S01E01.mkv', 'index': 1}
        self.assertEqual(locate_current_index(episodes, data), 0)

    def test_missing_parent_index_number_still_allows_index_fallback(self):
        episodes = [{'basename': 'S01E05.mkv', 'index': 5},
                    {'basename': 'S01E03.mkv', 'index': 3}]
        data = {'basename': 'other.mkv',
                'main_ep_info': {'IndexNumber': 5, 'ParentIndexNumber': 1}}
        self.assertEqual(locate_current_index(episodes, data), 0)

    def test_leading_zero_id_is_distinct_but_float_spelling_matches(self):
        episodes = [episode('0101', 'a.mkv'), episode('101', 'b.mkv')]
        for ep in episodes:
            ep.pop('media_source_id')
        self.assertEqual(locate_current_index(episodes, {'item_id': 101}), 1)
        self.assertEqual(locate_current_index(episodes, {'item_id': '101.0'}), 1)
        self.assertEqual(locate_current_index(episodes, {'item_id': '0101'}), 0)

    def test_item_id_zero_is_a_real_id(self):
        episodes = [episode(0, 'a.mkv'), episode(1, 'b.mkv')]
        for ep in episodes:
            ep.pop('media_source_id')
        self.assertEqual(locate_current_index(episodes, {'item_id': 0}), 0)


def _version_episode(source_id, directory, index=1, title='Show | S01E01.mkv',
                     basename='S01E01.mkv'):
    return {
        'item_id': '100', 'media_source_id': source_id, 'index': index,
        'basename': basename, 'media_title': title,
        'media_path': f'/{directory}/{basename}',
        'file_path': f'/{directory}/{basename}',
        'sub_file': None, 'fake_name': directory, 'intro_end': None,
    }


class _OldMpv(_FakeMpv):
    """mpv < 0.38: loadfile has no index argument, string options only."""

    def command(self, *args, **_kwargs):
        self.commands.append(args)
        if args == ('get_property', 'command-list'):
            return [{'name': 'loadfile', 'args': [{'name': 'url'}]}]
        if args == ('script-message', 'etlp-playlist-done'):
            self.done.set()
        return None


class _IinaMpv(_FakeMpv):
    is_iina = True


class PlaylistDisambiguationTest(unittest.TestCase):
    def _data(self, mount_disk_mode=False):
        return {
            'item_id': '100', 'media_source_id': 'src-b',
            'basename': 'S01E01.mkv', 'file_path': '/ver_b/S01E01.mkv',
            'mount_disk_mode': mount_disk_mode, 'sub_file': '',
            'gui_without_confirm': None,
        }

    def test_old_mpv_string_options_escape_quotes_in_directory_name(self):
        playing = _version_episode('src-b', 'ver_b')
        sibling = _version_episode('src-a', 'ver"a,x')
        mpv = _OldMpv()
        playlist_data = playlist_add_mpv(mpv, self._data(), eps_data=[playing, sibling])
        self.assertTrue(mpv.done.wait(2))
        sibling_key = next(k for k, ep in playlist_data.items() if ep is sibling)
        self.assertEqual(sibling_key, 'Show | S01E01.mkv [ver"a,x]')
        loadfiles = [cmd for cmd in mpv.commands if cmd[0] == 'loadfile']
        self.assertEqual(len(loadfiles), 1)
        options = loadfiles[0][-1]
        self.assertIn(r'force-media-title="Show | S01E01.mkv [ver\"a,x]"', options)
        self.assertIn(r'osd-playing-msg="Show | S01E01.mkv [ver\"a,x]"', options)

    def test_iina_same_title_plain_key_abolished_never_swapped(self):
        # IINA sends no loadfile, so whichever version actually plays, it
        # reports the plain title/basename. If the playing version kept
        # the plain key, a sibling version playing in IINA would have its
        # progress attributed to the playing version. The plain key is
        # therefore abolished for the whole colliding group: both
        # versions' progress is skipped, never swapped.
        sibling = _version_episode('src-a', 'ver_a')
        playing = _version_episode('src-b', 'ver_b')
        for mount_disk_mode in (False, True):
            with self.subTest(mount_disk_mode=mount_disk_mode):
                sib = dict(sibling)
                play = dict(playing)
                mpv = _IinaMpv()
                playlist_data = playlist_add_mpv(
                    mpv, self._data(mount_disk_mode), eps_data=[sib, play])
                self.assertTrue(mpv.done.wait(2))
                self.assertEqual(len(playlist_data), 2)
                self.assertTrue(play.get('is_start_file'))
                reported = 'S01E01.mkv' if mount_disk_mode else 'Show | S01E01.mkv'
                # Simulate the sibling version playing and reporting the
                # plain title: the lookup must miss (skip), not hit the
                # playing version.
                self.assertNotIn(reported, playlist_data)
                self.assertIsNone(playlist_data.get(reported))
                for key in playlist_data:
                    self.assertNotEqual(key, reported)
                self.assertFalse([c for c in mpv.commands if c[0] == 'loadfile'])

    def test_old_mpv_string_options_flatten_newline_and_escape_sub_path(self):
        playing = _version_episode('src-b', 'ver_b', title='Show\nE01.mkv')
        sibling = _version_episode('src-a', 'ver_a', title='Show\nE01.mkv')
        sibling['sub_file'] = 'C:\\subs\\a"b.srt'
        mpv = _OldMpv()
        playlist_add_mpv(mpv, self._data(), eps_data=[playing, sibling])
        self.assertTrue(mpv.done.wait(2))
        loadfiles = [cmd for cmd in mpv.commands if cmd[0] == 'loadfile']
        self.assertEqual(len(loadfiles), 1)
        options = loadfiles[0][-1]
        self.assertNotIn('\n', options)
        self.assertIn('force-media-title="Show E01.mkv [ver_a]"', options)
        self.assertIn(r'sub-file="C:\\subs\\a\"b.srt"', options)

    def test_loadfile_mpv_error_does_not_drop_remaining_episodes(self):
        class RejectingMpv(_FakeMpv):
            def command(self, *args, **_kwargs):
                if args[0] == 'loadfile' and args[1] == '/ver_a/S01E02.mkv':
                    self.commands.append(args)
                    raise MPVError('invalid parameter')
                return super().command(*args)

        playing = _version_episode('src-b', 'ver_b')
        rejected = _version_episode('src-a', 'ver_a', index=2,
                                     title='Show | S01E02.mkv', basename='S01E02.mkv')
        later = _version_episode('src-c', 'ver_c', index=3,
                                  title='Show | S01E03.mkv', basename='S01E03.mkv')
        mpv = RejectingMpv()
        playlist_add_mpv(mpv, self._data(), eps_data=[playing, rejected, later])
        self.assertTrue(mpv.done.wait(2))
        loadfiles = [cmd[1] for cmd in mpv.commands if cmd[0] == 'loadfile']
        self.assertEqual(loadfiles, ['/ver_a/S01E02.mkv', '/ver_c/S01E03.mkv'])
        self.assertIn('mpv_cmd', later)
        wait_mpv_cmd_final(self, (playing, rejected, later))

    def test_adding_thread_continues_after_wait_for_property_timeout(self):
        class PausedMpv(_FakeMpv):
            def wait_for_property(self, *_args, **_kwargs):
                raise TimeoutError('time-pos did not change')

        playing = _version_episode('src-b', 'ver_b')
        other = _version_episode('src-a', 'ver_a', index=2,
                                  title='Show | S01E02.mkv', basename='S01E02.mkv')
        mpv = PausedMpv()
        playlist_add_mpv(mpv, self._data(), eps_data=[playing, other])
        self.assertTrue(mpv.done.wait(2))
        loadfiles = [cmd[1] for cmd in mpv.commands if cmd[0] == 'loadfile']
        self.assertEqual(loadfiles, ['/ver_a/S01E02.mkv'])
        wait_mpv_cmd_final(self, (playing, other))

    def test_iina_three_versions_and_suffix_avoids_plain_titles(self):
        # Three same-title versions: plain key abolished for all. The
        # sibling in ver_a would get suffix key 'Show | S01E01.mkv
        # [ver_a]', but a later episode's plain title is exactly that:
        # the suffix must move aside, or that episode playing in IINA
        # (reporting its plain title) would hit the sibling's key.
        playing = _version_episode('src-b', 'ver_b')
        sibling_a = _version_episode('src-a', 'ver_a')
        sibling_c = _version_episode('src-c', 'ver_c')
        later = _version_episode('src-d', 'ver_d', index=2,
                                  title='Show | S01E01.mkv [ver_a]',
                                  basename='S01E02.mkv')
        mpv = _IinaMpv()
        playlist_data = playlist_add_mpv(
            mpv, self._data(), eps_data=[sibling_a, playing, sibling_c, later])
        self.assertTrue(mpv.done.wait(2))
        self.assertEqual(len(playlist_data), 4)
        self.assertNotIn('Show | S01E01.mkv', playlist_data)
        self.assertIs(playlist_data['Show | S01E01.mkv [ver_a]'], later)
        sibling_a_key = next(k for k, ep in playlist_data.items() if ep is sibling_a)
        self.assertNotEqual(sibling_a_key, 'Show | S01E01.mkv [ver_a]')
        keys = {id(ep): k for k, ep in playlist_data.items()}
        self.assertEqual(len(set(keys.values())), 4)

    def test_iina_plain_title_report_hits_only_the_plain_episode(self):
        # Simulate IINA reporting plain titles: the later episode
        # whose plain title equals a sibling's would-be suffix key
        # must hit itself, and the colliding versions' plain title
        # must hit nobody (skip, never swap).
        playing = _version_episode('src-b', 'ver_b')
        sibling_a = _version_episode('src-a', 'ver_a')
        later = _version_episode('src-d', 'ver_d', index=2,
                                 title='Show | S01E01.mkv [ver_a]',
                                 basename='S01E02.mkv')
        mpv = _IinaMpv()
        playlist_data = playlist_add_mpv(
            mpv, self._data(), eps_data=[sibling_a, playing, later])
        self.assertTrue(mpv.done.wait(2))
        reported_later = 'Show | S01E01.mkv [ver_a]'
        self.assertIs(playlist_data.get(reported_later), later)
        self.assertIsNone(playlist_data.get('Show | S01E01.mkv'))

    def test_chapters_maker_failure_does_not_drop_episodes(self):
        playing = _version_episode('src-b', 'ver_b')
        playing.update(intro_start=0, intro_end=90)
        other = _version_episode('src-a', 'ver_a', index=2,
                                  title='Show | S01E02.mkv', basename='S01E02.mkv')
        other.update(intro_start=0, intro_end=90)
        later = _version_episode('src-c', 'ver_c', index=3,
                                  title='Show | S01E03.mkv', basename='S01E03.mkv')
        mpv = _FakeMpv()
        with mock.patch.object(players_module, 'mpv_intro_chapters_maker',
                               side_effect=OSError('disk full')):
            playlist_add_mpv(mpv, self._data(), eps_data=[playing, other, later])
        self.assertTrue(mpv.done.wait(2))
        loadfiles = [cmd[1] for cmd in mpv.commands if cmd[0] == 'loadfile']
        # Chapters are garnish: both later episodes still get added.
        self.assertEqual(loadfiles, ['/ver_a/S01E02.mkv', '/ver_c/S01E03.mkv'])

    def test_start_episode_chapters_rejection_does_not_drop_episodes(self):
        class RejectingChaptersMpv(_FakeMpv):
            def command(self, *args, **_kwargs):
                if args[:2] == ('set_property', 'chapters-file'):
                    self.commands.append(args)
                    raise MPVError('invalid parameter')
                return super().command(*args)

        playing = _version_episode('src-b', 'ver_b')
        playing.update(intro_start=0, intro_end=90)
        other = _version_episode('src-a', 'ver_a', index=2,
                                  title='Show | S01E02.mkv', basename='S01E02.mkv')
        mpv = RejectingChaptersMpv()
        with mock.patch.object(players_module, 'mpv_intro_chapters_maker',
                               return_value='/tmp/chapters.txt'):
            playlist_add_mpv(mpv, self._data(), eps_data=[playing, other])
        self.assertTrue(mpv.done.wait(2))
        loadfiles = [cmd[1] for cmd in mpv.commands if cmd[0] == 'loadfile']
        self.assertEqual(loadfiles, ['/ver_a/S01E02.mkv'])

    def test_malformed_episode_does_not_drop_remaining(self):
        playing = _version_episode('src-b', 'ver_b')
        broken = _version_episode('src-a', 'ver_a', index=2,
                                   title='Show | S01E02.mkv', basename='S01E02.mkv')
        del broken['sub_file']
        later = _version_episode('src-c', 'ver_c', index=3,
                                  title='Show | S01E03.mkv', basename='S01E03.mkv')
        mpv = _FakeMpv()
        playlist_add_mpv(mpv, self._data(), eps_data=[playing, broken, later])
        self.assertTrue(mpv.done.wait(2))
        loadfiles = [cmd[1] for cmd in mpv.commands if cmd[0] == 'loadfile']
        # Missing sub_file defaults to None: the episode itself loads
        # too, not just the remaining ones.
        self.assertEqual(loadfiles, ['/ver_a/S01E02.mkv', '/ver_c/S01E03.mkv'])

    def test_malformed_entries_do_not_crash_key_allocation(self):
        # Non-dict entries and a missing media_title used to crash
        # key allocation synchronously, dropping the whole playlist
        # before any loadfile. The title-less ep falls back to its
        # basename; the rest still load, in order.
        playing = _version_episode('src-b', 'ver_b')
        titleless = _version_episode('src-a', 'ver_a', index=2,
                                     title='Show | S01E02.mkv',
                                     basename='S01E02.mkv')
        del titleless['media_title']
        later = _version_episode('src-c', 'ver_c', index=3,
                                 title='Show | S01E03.mkv',
                                 basename='S01E03.mkv')
        mpv = _FakeMpv()
        playlist_data = playlist_add_mpv(
            mpv, self._data(),
            eps_data=[playing, 'not-a-dict', None, titleless, later])
        self.assertTrue(mpv.done.wait(2))
        loadfiles = [cmd[1] for cmd in mpv.commands if cmd[0] == 'loadfile']
        self.assertEqual(loadfiles,
                         ['/ver_a/S01E02.mkv', '/ver_c/S01E03.mkv'])
        self.assertIs(playlist_data['S01E02.mkv'], titleless)
        self.assertTrue(playing.get('is_start_file'))

    def test_adding_thread_continues_after_wait_mpv_error(self):
        class RejectingWaitMpv(_FakeMpv):
            def wait_for_property(self, *_args, **_kwargs):
                raise MPVError('observe rejected')

        playing = _version_episode('src-b', 'ver_b')
        other = _version_episode('src-a', 'ver_a', index=2,
                                  title='Show | S01E02.mkv', basename='S01E02.mkv')
        mpv = RejectingWaitMpv()
        playlist_add_mpv(mpv, self._data(), eps_data=[playing, other])
        self.assertTrue(mpv.done.wait(2))
        loadfiles = [cmd[1] for cmd in mpv.commands if cmd[0] == 'loadfile']
        self.assertEqual(loadfiles, ['/ver_a/S01E02.mkv'])
        wait_mpv_cmd_final(self, (playing, other))

    def test_unserializable_playlist_data_does_not_abort_adding(self):
        playing = _version_episode('src-b', 'ver_b')
        other = _version_episode('src-a', 'ver_a', index=2,
                                  title='Show | S01E02.mkv', basename='S01E02.mkv')
        other['unserializable'] = object()
        mpv = _FakeMpv()
        with mock.patch.object(players_module.configs.raw, 'getboolean',
                               return_value=True):
            playlist_add_mpv(mpv, self._data(), eps_data=[playing, other])
        self.assertTrue(mpv.done.wait(2))
        loadfiles = [cmd[1] for cmd in mpv.commands if cmd[0] == 'loadfile']
        self.assertEqual(loadfiles, ['/ver_a/S01E02.mkv'])
        wait_mpv_cmd_final(self, (playing, other))

    def test_reused_episode_dicts_refresh_updated_title(self):
        sibling = _version_episode('src-a', 'ver_a')
        playing = _version_episode('src-b', 'ver_b')
        mpv = _FakeMpv()
        playlist_add_mpv(mpv, self._data(), eps_data=[sibling, playing])
        self.assertTrue(mpv.done.wait(2))
        # External title update on the same dicts must rebase the keys.
        for ep in (sibling, playing):
            ep['media_title'] = 'New | S01E01.mkv'
        mpv = _FakeMpv()
        playlist_data = playlist_add_mpv(mpv, self._data(), eps_data=[sibling, playing])
        self.assertTrue(mpv.done.wait(2))
        self.assertIs(playlist_data['New | S01E01.mkv'], playing)
        sibling_key = next(k for k, ep in playlist_data.items() if ep is sibling)
        self.assertEqual(sibling_key, 'New | S01E01.mkv [ver_a]')
        # A further call without external changes keeps keys stable.
        mpv = _FakeMpv()
        playlist_data = playlist_add_mpv(mpv, self._data(), eps_data=[sibling, playing])
        self.assertTrue(mpv.done.wait(2))
        self.assertEqual(sorted(playlist_data),
                         ['New | S01E01.mkv', 'New | S01E01.mkv [ver_a]'])


class PickStrmSourceDuplicateTest(unittest.TestCase):
    def test_duplicate_id_with_runtime_on_second_entry_is_not_borrowed(self):
        sources = [{'Id': 'b'}, {'Id': 'b', 'RunTimeTicks': 20},
                   {'Id': 'a', 'RunTimeTicks': 10}]
        source, borrowed = pick_strm_source(sources, 'b')
        self.assertEqual(source['RunTimeTicks'], 20)
        self.assertFalse(borrowed)

    def test_none_id_does_not_match_literal_none_string(self):
        sources = [{'Id': None}, {'Id': 'a', 'RunTimeTicks': 10}]
        source, borrowed = pick_strm_source(sources, 'None')
        self.assertEqual(source['Id'], 'a')
        self.assertFalse(borrowed)

    def test_id_zero_is_a_real_id(self):
        sources = [{'Id': 0}, {'Id': 'a', 'RunTimeTicks': 10}]
        source, borrowed = pick_strm_source(sources, 0)
        self.assertEqual(source['Id'], 'a')
        self.assertTrue(borrowed)
        source, borrowed = pick_strm_source([{'Id': 0, 'RunTimeTicks': 5}], '0')
        self.assertEqual(source['RunTimeTicks'], 5)
        self.assertFalse(borrowed)

    def test_leading_zero_id_does_not_match_numeric_id(self):
        sources = [{'Id': 101}, {'Id': 'a', 'RunTimeTicks': 10}]
        _source, borrowed = pick_strm_source(sources, '0101')
        self.assertFalse(borrowed)


class RedirectStateTest(unittest.TestCase):
    def test_defer_until_adding_finished_then_skip(self):
        next_ep = {}
        self.assertEqual(next_ep_redirect_state(next_ep), 'defer')
        next_ep['_mpv_cmd_final'] = True
        self.assertEqual(next_ep_redirect_state(next_ep), 'skip')
        next_ep['mpv_cmd'] = ['loadfile', 'http://x']
        self.assertEqual(next_ep_redirect_state(next_ep), 'ready')


class _RedirectFakeMpv:
    """mpv playlist stand-in: commands mutate a real list.

    ``hook(fake, args)`` runs after each command is handled (for a
    get_property, after the snapshot copy is made), which lets tests
    mutate the playlist at deterministic points between IPC commands
    -- the adding thread's insert-at/append landing mid-redirect.
    Entries with an ``id`` get fresh ids on loadfile, like real mpv.
    """

    def __init__(self, playlist, fail_move=False, fail_remove=0, hook=None,
                 pre_hook=None, timeout_once=(), timeout_snapshots=(),
                 normalize_copy=False):
        self.playlist = [dict(item) for item in playlist]
        self.commands = []
        self.fail_move = fail_move
        self.fail_remove = fail_remove
        self.hook = hook
        # pre_hook runs after the caller took its snapshot but before
        # the command applies: the final-snapshot->move/remove window.
        self.pre_hook = pre_hook
        # Command names that apply, then raise TimeoutError once
        # (reply lost, not command lost).
        self.timeout_once = set(timeout_once)
        # 1-based get_property counts that raise TimeoutError.
        self.timeout_snapshots = set(timeout_snapshots)
        self.normalize_copy = normalize_copy
        self.gets = 0

    def command(self, *args, **_kwargs):
        self.commands.append(args)
        if self.pre_hook is not None:
            self.pre_hook(self, args)
        if args == ('get_property', 'playlist'):
            self.gets += 1
            if self.gets in self.timeout_snapshots:
                self.timeout_snapshots.discard(self.gets)
                raise TimeoutError('snapshot reply lost')
        result = self._handle(args)
        if self.hook is not None:
            self.hook(self, args)
        if args[0] in self.timeout_once:
            self.timeout_once.discard(args[0])
            raise TimeoutError(f'{args[0]} reply lost')
        return result

    def _handle(self, args):
        if args == ('get_property', 'playlist'):
            return [dict(item) for item in self.playlist]
        if args[0] == 'loadfile':
            filename = args[1] + '/' if self.normalize_copy else args[1]
            entry = {'filename': filename}
            ids = [i['id'] for i in self.playlist if isinstance(i.get('id'), int)]
            if ids:
                entry['id'] = max(ids) + 1
            self.playlist.append(entry)
            return None
        if args[0] == 'playlist-move':
            if self.fail_move:
                raise MPVError('invalid index')
            item = self.playlist.pop(args[1])
            self.playlist.insert(args[2], item)
            return None
        if args[0] == 'playlist-remove':
            if self.fail_remove:
                self.fail_remove -= 1
                raise MPVError('invalid index')
            self.playlist.pop(args[1])
            return None
        raise AssertionError(args)


class RedirectLoopTest(unittest.TestCase):
    def _run_loop(self, mpv, resolve, passes=1):
        ep = {'media_path': 'http://host/ep1', 'stream_url': 'http://host/ep1',
              'file_path': '/ep1', 'total_sec': 100}
        next_ep = {'media_path': 'http://host/ep2', 'stream_url': 'http://host/ep2',
                   'file_path': '/ep2', 'total_sec': 100,
                   'mpv_cmd': ['loadfile', 'http://host/ep2', 'append', '-1', {}]}
        manager = PrefetchManager.__new__(PrefetchManager)
        manager.data = {'stream_url': 'http://host/ep1', 'file_path': '/ep1',
                        'netloc': 'host', 'gui_without_confirm': False}
        manager.player_kwargs = {'mpv': mpv}
        manager.playlist_data = {'ep1': ep, 'ep2': next_ep}
        prefetch = {'on': True, 'stop_sec_dict': {'ep1': 90}}
        sleeps = []

        def fake_sleep(_seconds):
            sleeps.append(1)
            if len(sleeps) >= passes:
                prefetch['on'] = False

        def check_str_match(*args, **_kwargs):
            return 'redirect_check_host' in args

        with mock.patch.object(player_manager_module, 'prefetch_data', prefetch), \
                mock.patch.object(player_manager_module.configs, 'check_str_match',
                                  check_str_match), \
                mock.patch.object(player_manager_module, 'get_redirect_url', resolve), \
                mock.patch.object(player_manager_module.time, 'sleep', fake_sleep):
            manager.redirect_next_ep_loop()
        return ep, next_ep

    def test_stale_snapshot_abandons_pass_without_touching_playlist(self):
        mpv = _RedirectFakeMpv([
            {'filename': 'http://host/ep1', 'playing': True},
            {'filename': 'http://host/ep2'},
        ])

        def resolve(_url, follow_redirect=True):
            # User/adding thread changes the playlist during the
            # network request: ep2 is no longer next.
            mpv.playlist.insert(1, {'filename': 'http://host/other'})
            return 'http://cdn/ep2'

        _ep, next_ep = self._run_loop(mpv, resolve)
        self.assertEqual([c[0] for c in mpv.commands], ['get_property', 'get_property'])
        self.assertEqual(next_ep['mpv_cmd'][1], 'http://host/ep2')
        self.assertEqual([i['filename'] for i in mpv.playlist],
                         ['http://host/ep1', 'http://host/other', 'http://host/ep2'])

    def test_append_during_resolve_still_moves_redirect_entry(self):
        mpv = _RedirectFakeMpv([
            {'filename': 'http://host/ep1', 'playing': True},
            {'filename': 'http://host/ep2'},
        ])

        def resolve(_url, follow_redirect=True):
            mpv.playlist.append({'filename': 'http://host/ep3'})
            return 'http://cdn/ep2'

        _ep, next_ep = self._run_loop(mpv, resolve)
        self.assertEqual([i['filename'] for i in mpv.playlist],
                         ['http://host/ep1', 'http://cdn/ep2', 'http://host/ep3'])
        self.assertEqual(next_ep['mpv_cmd'][1], 'http://cdn/ep2')
        self.assertEqual(next_ep['redirect_url'], 'http://cdn/ep2')

    def _apply_direct(self, mpv):
        ep = {'stream_url': 'http://host/ep1'}
        next_ep = {'stream_url': 'http://host/ep2',
                   'mpv_cmd': ['loadfile', 'http://host/ep2', 'append', '-1', {}]}
        manager = PrefetchManager.__new__(PrefetchManager)
        result = manager._apply_redirect(
            mpv, ep, next_ep, 'http://host/ep2', 'http://cdn/ep2',
            'http://host/ep1')
        return result, next_ep

    @staticmethod
    def _id_playlist():
        return [
            {'filename': 'http://host/ep1', 'playing': True, 'id': 1},
            {'filename': 'http://host/ep2', 'id': 2},
        ]

    def test_insert_after_post_load_snapshot_does_not_delete_playing(self):
        # Adding thread insert-at 0 lands after the snapshot that
        # located the copy, before move: re-validation by entry id
        # must absorb the shift instead of removing the playing ep.
        gets = []

        def hook(fake, args):
            if args == ('get_property', 'playlist'):
                gets.append(1)
                if len(gets) == 2:  # post-load snapshot returned
                    fake.playlist.insert(
                        0, {'filename': 'http://host/pre', 'id': 90})

        mpv = _RedirectFakeMpv(self._id_playlist(), hook=hook)
        result, next_ep = self._apply_direct(mpv)
        self.assertEqual(result, 'done')
        self.assertEqual([i['filename'] for i in mpv.playlist],
                         ['http://host/pre', 'http://host/ep1',
                          'http://cdn/ep2'])
        self.assertEqual(next_ep['mpv_cmd'][1], 'http://cdn/ep2')

    def test_insert_after_move_does_not_delete_redirect_copy(self):
        # Insert-at 0 between move and remove: the old next entry is
        # re-located by id, so the copy (not the old ep2) survives.
        def hook(fake, args):
            if args[0] == 'playlist-move':
                fake.playlist.insert(
                    0, {'filename': 'http://host/pre', 'id': 90})

        mpv = _RedirectFakeMpv(self._id_playlist(), hook=hook)
        result, _next_ep = self._apply_direct(mpv)
        self.assertEqual(result, 'done')
        self.assertEqual([i['filename'] for i in mpv.playlist],
                         ['http://host/pre', 'http://host/ep1',
                          'http://cdn/ep2'])

    def test_same_filename_append_is_not_mistaken_for_copy(self):
        # A legitimate episode whose filename equals the redirect URL
        # is appended after loadfile: identity by entry id is
        # ambiguous between the two new same-name entries, so nothing
        # may be moved/removed (old filename lookup moved the legit
        # ep and deleted the old next).
        def hook(fake, args):
            if args[0] == 'loadfile':
                fake.playlist.append({'filename': 'http://cdn/ep2', 'id': 91})

        mpv = _RedirectFakeMpv(self._id_playlist(), hook=hook)
        result, next_ep = self._apply_direct(mpv)
        self.assertEqual(result, 'failed_after_load')
        self.assertEqual([i['filename'] for i in mpv.playlist],
                         ['http://host/ep1', 'http://host/ep2',
                          'http://cdn/ep2', 'http://cdn/ep2'])
        self.assertEqual(next_ep['mpv_cmd'][1], 'http://host/ep2')
        self.assertNotIn('playlist-move', [c[0] for c in mpv.commands])
        self.assertNotIn('playlist-remove', [c[0] for c in mpv.commands])

    def test_remove_failure_retries_remove_only_next_pass(self):
        mpv = _RedirectFakeMpv(self._id_playlist(), fail_remove=1)
        resolves = []

        def resolve(_url, follow_redirect=True):
            resolves.append(1)
            return 'http://cdn/ep2'

        _ep, next_ep = self._run_loop(mpv, resolve, passes=2)
        self.assertEqual([i['filename'] for i in mpv.playlist],
                         ['http://host/ep1', 'http://cdn/ep2'])
        self.assertEqual(len(resolves), 1)  # no re-resolve on retry
        self.assertEqual(
            len([c for c in mpv.commands if c[0] == 'loadfile']), 1)
        self.assertEqual(
            len([c for c in mpv.commands if c[0] == 'playlist-remove']), 2)
        self.assertEqual(next_ep['redirect_url'], 'http://cdn/ep2')
        self.assertNotIn('_redirect_pending_remove', next_ep)

    def test_unavailable_playlist_counts_attempts_and_gives_up(self):
        class NoPlaylistMpv:
            def __init__(self):
                self.gets = 0

            def command(self, *args, **_kwargs):
                self.gets += 1
                return None  # property unavailable

        mpv = NoPlaylistMpv()
        self._run_loop(mpv, lambda _u, follow_redirect=True: 'http://cdn/ep2',
                       passes=6)
        # Bounded: after 3 attempts the ep is done, not re-checked
        # (and never resolved) every pass for the whole session.
        self.assertEqual(mpv.gets, 3)

    def test_move_failure_after_loadfile_is_not_retried(self):
        mpv = _RedirectFakeMpv([
            {'filename': 'http://host/ep1', 'playing': True},
            {'filename': 'http://host/ep2'},
        ], fail_move=True)
        _ep, next_ep = self._run_loop(
            mpv, lambda _url, follow_redirect=True: 'http://cdn/ep2', passes=2)
        loadfiles = [c for c in mpv.commands if c[0] == 'loadfile']
        self.assertEqual(len(loadfiles), 1)
        # mpv_cmd is only rewritten after full success.
        self.assertEqual(next_ep['mpv_cmd'][1], 'http://host/ep2')
        self.assertNotIn('redirect_url', next_ep)


    def _filenames(self, mpv):
        return [i['filename'] for i in mpv.playlist]

    def test_insert_in_final_move_window_is_repaired(self):
        # Insert-at-0 after the pre-move snapshot, before move
        # applies: the stale index moves ep3 instead of the copy.
        # Post-move verification must restore order and finish.
        playlist = self._id_playlist() + [
            {'filename': 'http://host/ep3', 'id': 3}]
        inserted = []

        def pre_hook(fake, args):
            if args[0] == 'playlist-move' and not inserted:
                inserted.append(1)
                fake.playlist.insert(
                    0, {'filename': 'http://host/pre', 'id': 90})

        mpv = _RedirectFakeMpv(playlist, pre_hook=pre_hook)
        result, next_ep = self._apply_direct(mpv)
        self.assertEqual(result, 'done')
        self.assertEqual(self._filenames(mpv), [
            'http://host/pre', 'http://host/ep1',
            'http://cdn/ep2', 'http://host/ep3'])
        self.assertEqual(next_ep['mpv_cmd'][1], 'http://cdn/ep2')

    def test_insert_in_final_remove_window_does_not_false_done(self):
        # Insert-at-0 in the pre-remove window: remove deletes the
        # copy, not the old entry. Must degrade, not report done.
        playlist = self._id_playlist() + [
            {'filename': 'http://host/ep3', 'id': 3}]
        inserted = []

        def pre_hook(fake, args):
            if args[0] == 'playlist-remove' and not inserted:
                inserted.append(1)
                fake.playlist.insert(
                    0, {'filename': 'http://host/pre', 'id': 90})

        mpv = _RedirectFakeMpv(playlist, pre_hook=pre_hook)
        result, next_ep = self._apply_direct(mpv)
        self.assertEqual(result, 'failed_after_load')
        self.assertEqual(self._filenames(mpv), [
            'http://host/pre', 'http://host/ep1',
            'http://host/ep2', 'http://host/ep3'])
        self.assertEqual(next_ep['mpv_cmd'][1], 'http://host/ep2')
        self.assertNotIn('redirect_url', next_ep)
        self.assertNotIn('_redirect_pending_remove', next_ep)

    def test_delete_in_final_remove_window_restores_legit_episode(self):
        # Pre entry deleted in the window: remove hits ep3 instead
        # of old ep2. Verification restores ep3, removes old, done.
        playlist = [{'filename': 'http://host/pre', 'id': 90}] \
            + self._id_playlist() + [{'filename': 'http://host/ep3', 'id': 3}]
        deleted = []

        def pre_hook(fake, args):
            if args[0] == 'playlist-remove' and not deleted:
                deleted.append(1)
                fake.playlist.pop(0)

        mpv = _RedirectFakeMpv(playlist, pre_hook=pre_hook)
        result, next_ep = self._apply_direct(mpv)
        self.assertEqual(result, 'done')
        # Both the externally deleted pre entry and the ep3 our
        # remove hit are restored: after our action, a missing
        # tracked entry is presumed our doing. Nothing is lost.
        self.assertEqual(self._filenames(mpv), [
            'http://host/pre', 'http://host/ep1',
            'http://cdn/ep2', 'http://host/ep3'])
        self.assertEqual(next_ep['redirect_url'], 'http://cdn/ep2')

    def test_insert_in_remove_copy_cleanup_window_restores_legit(self):
        # Move always rejected -> abandon removes the copy; insert
        # in that window makes cleanup delete ep3 instead.
        playlist = self._id_playlist() + [
            {'filename': 'http://host/ep3', 'id': 3}]
        inserted = []

        def pre_hook(fake, args):
            if args[0] == 'playlist-remove' and not inserted:
                inserted.append(1)
                fake.playlist.insert(
                    0, {'filename': 'http://host/pre', 'id': 90})

        mpv = _RedirectFakeMpv(playlist, fail_move=True, pre_hook=pre_hook)
        result, next_ep = self._apply_direct(mpv)
        self.assertEqual(result, 'failed_after_load')
        self.assertEqual(self._filenames(mpv), [
            'http://host/pre', 'http://host/ep1',
            'http://host/ep2', 'http://host/ep3'])
        self.assertEqual(next_ep['mpv_cmd'][1], 'http://host/ep2')

    def test_command_timeouts_verify_instead_of_exiting(self):
        # Loadfile/move/remove each apply but lose their reply:
        # verification from snapshots finishes correctly.
        for command in ('loadfile', 'playlist-move', 'playlist-remove'):
            with self.subTest(command=command):
                mpv = _RedirectFakeMpv(self._id_playlist(),
                                       timeout_once={command})
                result, next_ep = self._apply_direct(mpv)
                self.assertEqual(result, 'done')
                self.assertEqual(self._filenames(mpv), [
                    'http://host/ep1', 'http://cdn/ep2'])
                self.assertEqual(next_ep['redirect_url'],
                                 'http://cdn/ep2')

    def test_snapshot_timeout_is_remove_pending_then_recovers(self):
        # Snapshot 3 is the pre-move validation; 4 is post-move.
        for timeout_at in (3, 4):
            with self.subTest(timeout_at=timeout_at):
                mpv = _RedirectFakeMpv(
                    self._id_playlist(), timeout_snapshots={timeout_at})
                result, next_ep = self._apply_direct(mpv)
                self.assertEqual(result, 'remove_pending')
                self.assertIn('_redirect_pending_remove', next_ep)
                manager = PrefetchManager.__new__(PrefetchManager)
                result = manager._retry_redirect_remove(
                    mpv, next_ep, next_ep['_redirect_pending_remove'])
                self.assertEqual(result, 'done')
                self.assertEqual(self._filenames(mpv), [
                    'http://host/ep1', 'http://cdn/ep2'])

    def test_mixed_id_playlist_still_uses_id_identity(self):
        # An unrelated entry without id (same filename as the copy!)
        # must not force filename identity on the whole playlist.
        playlist = self._id_playlist() + [
            {'filename': 'http://cdn/ep2'},
            {'filename': 'http://host/ep3', 'id': 3}]
        mpv = _RedirectFakeMpv(playlist)
        result, _next_ep = self._apply_direct(mpv)
        self.assertEqual(result, 'done')
        self.assertEqual([i.get('id') for i in mpv.playlist],
                         [1, 4, None, 3])

    def test_normalized_copy_filename_recognized_by_new_id(self):
        mpv = _RedirectFakeMpv(self._id_playlist(), normalize_copy=True)
        result, next_ep = self._apply_direct(mpv)
        self.assertEqual(result, 'done')
        self.assertEqual(self._filenames(mpv), [
            'http://host/ep1', 'http://cdn/ep2/'])
        self.assertEqual(next_ep['redirect_url'], 'http://cdn/ep2/')

    def test_no_id_insert_in_move_window_restores_order(self):
        playlist = [
            {'filename': 'http://host/ep1', 'playing': True},
            {'filename': 'http://host/ep2'},
            {'filename': 'http://host/ep3'},
        ]
        inserted = []

        def pre_hook(fake, args):
            if args[0] == 'playlist-move' and not inserted:
                inserted.append(1)
                fake.playlist.insert(0, {'filename': 'http://host/pre'})

        mpv = _RedirectFakeMpv(playlist, pre_hook=pre_hook)
        result, _next_ep = self._apply_direct(mpv)
        self.assertEqual(result, 'done')
        self.assertEqual(self._filenames(mpv), [
            'http://host/pre', 'http://host/ep1',
            'http://cdn/ep2', 'http://host/ep3'])

    def test_no_id_pending_does_not_delete_same_name_legit(self):
        # Old already removed; a legitimate same-filename episode
        # sits later. Pending retry must finalize, not delete it.
        mpv = _RedirectFakeMpv([
            {'filename': 'http://host/ep1', 'playing': True},
            {'filename': 'http://cdn/ep2'},
            {'filename': 'http://host/ep3'},
            {'filename': 'http://host/ep2'},
        ])
        next_ep = {'stream_url': 'http://host/ep2',
                   'mpv_cmd': ['loadfile', 'http://host/ep2']}
        pending = {
            'cu_id': None, 'old_next_id': None, 'copy_id': None,
            'cu_filenames': ('http://host/ep1',),
            'ne_url': 'http://host/ep2', 'ne_re_url': 'http://cdn/ep2',
            'copy_filename': 'http://cdn/ep2',
            'new_cmd': ['loadfile', 'http://cdn/ep2'],
            'attempts': 0, 'acted': True,
            'tracked': [
                {'id': None, 'filename': 'http://host/ep1'},
                {'id': None, 'filename': 'http://host/ep2'},
                {'id': None, 'filename': 'http://host/ep3'},
                {'id': None, 'filename': 'http://host/ep2'},
                {'id': None, 'filename': 'http://cdn/ep2'},
            ],
        }
        next_ep['_redirect_pending_remove'] = pending
        manager = PrefetchManager.__new__(PrefetchManager)
        result = manager._retry_redirect_remove(mpv, next_ep, pending)
        self.assertEqual(result, 'done')
        self.assertEqual(self._filenames(mpv), [
            'http://host/ep1', 'http://cdn/ep2',
            'http://host/ep3', 'http://host/ep2'])

    def test_pending_id_collision_filename_mismatch_abandons(self):
        # Stale pending ids now belong to a new session's episodes:
        # filename validation must stop any move/remove.
        mpv = _RedirectFakeMpv([
            {'filename': 'http://new/ep1', 'playing': True, 'id': 1},
            {'filename': 'http://new/ep2', 'id': 2},
            {'filename': 'http://new/ep3', 'id': 3},
        ])
        next_ep = {'stream_url': 'http://host/ep2',
                   'mpv_cmd': ['loadfile', 'http://host/ep2']}
        pending = {
            'cu_id': 1, 'old_next_id': 2, 'copy_id': 3,
            'cu_filenames': ('http://host/ep1',),
            'ne_url': 'http://host/ep2', 'ne_re_url': 'http://cdn/ep2',
            'copy_filename': 'http://cdn/ep2',
            'new_cmd': ['loadfile', 'http://cdn/ep2'],
            'attempts': 0, 'acted': True, 'tracked': [],
        }
        next_ep['_redirect_pending_remove'] = pending
        manager = PrefetchManager.__new__(PrefetchManager)
        result = manager._retry_redirect_remove(mpv, next_ep, pending)
        self.assertEqual(result, 'failed_after_load')
        self.assertEqual(self._filenames(mpv), [
            'http://new/ep1', 'http://new/ep2', 'http://new/ep3'])
        self.assertNotIn('playlist-remove', [c[0] for c in mpv.commands])
        self.assertNotIn('playlist-move', [c[0] for c in mpv.commands])

    def test_next_mismatch_is_bounded_not_polled_forever(self):
        mpv = _RedirectFakeMpv([
            {'filename': 'http://host/ep1', 'playing': True, 'id': 1},
            {'filename': 'http://host/other', 'id': 9},
        ])
        resolves = []
        self._run_loop(
            mpv,
            lambda _u, follow_redirect=True: resolves.append(1),
            passes=6)
        self.assertEqual(mpv.gets, 3)
        self.assertEqual(resolves, [])

    def test_failure_counters_are_per_kind(self):
        # Two unavailable-playlist passes + two resolve failures
        # must not sum into giving up before the successful pass.
        class FlakyPlaylistMpv(_RedirectFakeMpv):
            def command(self, *args, **_kwargs):
                if args == ('get_property', 'playlist') \
                        and getattr(self, 'unavailable', 0) < 2:
                    self.unavailable = getattr(self, 'unavailable', 0) + 1
                    self.commands.append(args)
                    return None
                return super().command(*args)

        mpv = FlakyPlaylistMpv(self._id_playlist())
        resolves = []

        def resolve(_url, follow_redirect=True):
            resolves.append(1)
            if len(resolves) <= 2:
                raise ConnectionError('resolve down')
            return 'http://cdn/ep2'

        _ep, next_ep = self._run_loop(mpv, resolve, passes=5)
        self.assertEqual(self._filenames(mpv), [
            'http://host/ep1', 'http://cdn/ep2'])
        self.assertEqual(next_ep['redirect_url'], 'http://cdn/ep2')

    def test_loop_playlist_timeout_counts_and_recovers(self):
        mpv = _RedirectFakeMpv(self._id_playlist(),
                               timeout_snapshots={1, 2})
        _ep, next_ep = self._run_loop(
            mpv, lambda _u, follow_redirect=True: 'http://cdn/ep2',
            passes=3)
        self.assertEqual(self._filenames(mpv), [
            'http://host/ep1', 'http://cdn/ep2'])
        self.assertEqual(next_ep['redirect_url'], 'http://cdn/ep2')


class MpcHttpApiTest(unittest.TestCase):
    def _api(self):
        api = MPCHttpApi.__new__(MPCHttpApi)
        api.url = 'http://localhost:1/variables.html'
        from utils.players import MPCHTMLParser
        api.parser = MPCHTMLParser()
        api.pid = 123
        api.is_running = lambda: True
        return api

    def test_start_wait_is_bounded_without_extra_request(self):
        api = self._api()
        api._START_WAIT = 0.35
        calls = []

        def fail(*args, **kwargs):
            calls.append(kwargs)
            raise ConnectionError('not up')

        started = time.monotonic()
        with mock.patch.object(players_module, 'requests_urllib', fail):
            with self.assertRaises(TimeoutError):
                api.get('version', _wait_for_start=True)
        elapsed = time.monotonic() - started
        self.assertEqual(len(calls), 1)
        self.assertLessEqual(calls[0]['timeout'], 0.35)
        self.assertGreaterEqual(elapsed, 0.3)
        self.assertLess(elapsed, 0.8)

    def test_start_wait_retries_page_missing_fields(self):
        api = self._api()
        api._START_WAIT = 2
        pages = iter(['<p id="state">1</p>', '<p id="version">1.7</p>'])
        calls = []

        def fetch(*args, **kwargs):
            calls.append(kwargs)
            return next(pages)

        with mock.patch.object(players_module, 'requests_urllib', fetch):
            self.assertEqual(api.get('version', _wait_for_start=True), '1.7')
        self.assertEqual(len(calls), 2)

    def test_playback_get_does_not_wait_for_start(self):
        api = self._api()
        calls = []

        def fail(*args, **kwargs):
            calls.append(kwargs)
            raise ConnectionError('mpc exited')

        started = time.monotonic()
        with mock.patch.object(players_module, 'requests_urllib', fail):
            with self.assertRaises(ConnectionError):
                api.get('state', timeout=0.5, retry=3)
        self.assertLess(time.monotonic() - started, 0.3)
        self.assertEqual(calls, [{'decode': True, 'timeout': 0.5, 'retry': 3}])


class _FakeMpvServer:
    """One-connection Unix-socket mpv stand-in; handler(conn) runs in a thread."""

    def __init__(self, handler):
        self.dir = tempfile.mkdtemp(prefix='etlp-test-')
        self.path = os.path.join(self.dir, 'mpv.sock')
        self.listener = socket.socket(socket.AF_UNIX)
        self.listener.bind(self.path)
        self.listener.listen(1)
        self.conn = None
        self.thread = threading.Thread(target=self._serve, args=(handler,), daemon=True)
        self.thread.start()

    def _serve(self, handler):
        try:
            self.conn, _ = self.listener.accept()
            handler(self.conn)
        except OSError:
            pass

    def close(self):
        for sock in (self.conn, self.listener):
            if sock is not None:
                try:
                    sock.close()
                except OSError:
                    pass
        try:
            os.unlink(self.path)
            os.rmdir(self.dir)
        except OSError:
            pass


def _read_command(conn):
    data = b''
    while not data.endswith(b'\n'):
        chunk = conn.recv(4096)
        if not chunk:
            return None
        data += chunk
    return json.loads(data)


def _reply(conn, request, data=None, error='success'):
    conn.sendall((json.dumps(
        {'request_id': request['request_id'], 'error': error, 'data': data}) + '\n').encode())


@unittest.skipIf(os.name == 'nt', 'unix socket path')
class MpvIpcTest(unittest.TestCase):
    def _construct(self, server, **kwargs):
        """MPV(...) in a thread so a hang fails the test instead of the suite."""
        result = {}

        def build():
            try:
                result['mpv'] = MPV(start_mpv=False, ipc_socket=server.path, **kwargs)
            except BaseException as e:  # noqa: BLE001 - asserted by caller
                result['error'] = e

        started = time.monotonic()
        thread = threading.Thread(target=build, daemon=True)
        thread.start()
        thread.join(8)
        self.assertFalse(thread.is_alive(), 'MPV construction hung')
        return result, time.monotonic() - started

    def _init_then(self, after):
        """Server handler: answer init queries, then run after(conn)."""
        def handler(conn):
            while True:
                request = _read_command(conn)
                if request is None:
                    return
                command = request['command']
                if command == ['get_property', 'property-list']:
                    _reply(conn, request, ['media-title'])
                elif command == ['get_property', 'command-list']:
                    _reply(conn, request, [{'name': 'loadfile'}])
                    after(conn)
                    return
                else:
                    _reply(conn, request)
        return handler

    def _connected(self, after, **kwargs):
        server = _FakeMpvServer(self._init_then(after))
        result, _ = self._construct(server, **kwargs)
        self.assertIn('mpv', result, result.get('error'))
        return server, result['mpv']

    def test_silent_peer_fails_bounded_and_closes_socket(self):
        # Connects and accepts the property-list command but never replies:
        # the exact half-built cleanup path that used to hang forever.
        disconnected = threading.Event()

        def handler(conn):
            _read_command(conn)
            if conn.recv(4096) == b'':
                disconnected.set()

        server = _FakeMpvServer(handler)
        try:
            result, elapsed = self._construct(server)
            self.assertIsInstance(result.get('error'), TimeoutError)
            self.assertLess(elapsed, 5)
            # Cleanup closed the client socket (no leaked connection/thread
            # left talking to the peer), observed from the server side
            # rather than via the global thread count.
            self.assertTrue(disconnected.wait(2))
        finally:
            server.close()

    def test_property_unavailable_lists_use_fallback(self):
        def handler(conn):
            while True:
                request = _read_command(conn)
                if request is None:
                    return
                _reply(conn, request, error='property unavailable')

        server = _FakeMpvServer(handler)
        try:
            result, _ = self._construct(server)
            mpv = result['mpv']
            self.assertEqual(mpv.properties, set())
            self.assertTrue(callable(mpv.loadfile))  # fallback command list
            mpv.terminate()
            mpv.terminate()  # idempotent
            with self.assertRaises(OSError):
                mpv.command('get_property', 'media-title')
        finally:
            server.close()

    def test_peer_disconnect_during_init_fails_bounded(self):
        def handler(conn):
            conn.close()

        server = _FakeMpvServer(handler)
        try:
            result, elapsed = self._construct(server)
            self.assertIn('error', result)
            self.assertLess(elapsed, 5)
        finally:
            server.close()

    def test_command_after_peer_exit_raises_oserror(self):
        quit_seen = threading.Event()
        release = threading.Event()

        def after(conn):
            release.wait(5)
            conn.close()

        server, mpv = self._connected(after, quit_callback=quit_seen.set)
        try:
            self.assertTrue(mpv.is_alive())
            release.set()
            self.assertTrue(quit_seen.wait(3), 'peer exit never noticed')
            self.assertFalse(mpv.is_alive())
            with self.assertRaises(OSError):
                mpv.command('get_property', 'media-title', timeout=0.2)
        finally:
            server.close()

    def _in_flight_command(self, mpv):
        """Start a command that will not be answered; return (thread, result)."""
        result = {}

        def run():
            try:
                result['value'] = mpv.command('get_property', 'media-title', timeout=30)
            except BaseException as e:  # noqa: BLE001 - asserted by caller
                result['error'] = e

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        return thread, result

    def test_in_flight_command_woken_by_peer_disconnect(self):
        received = threading.Event()
        release = threading.Event()

        def after(conn):
            _read_command(conn)  # the in-flight command; never answered
            received.set()
            release.wait(5)
            conn.close()

        server, mpv = self._connected(after)
        try:
            inter = mpv.mpv_inter
            thread, result = self._in_flight_command(mpv)
            self.assertTrue(received.wait(3))
            started = time.monotonic()
            release.set()  # peer disconnects with the command in flight
            thread.join(3)
            self.assertFalse(thread.is_alive(), 'in-flight command hung after disconnect')
            self.assertLess(time.monotonic() - started, 3)
            self.assertIsInstance(result.get('error'), BrokenPipeError)
            self.assertEqual(inter.cid_wait, {})
            self.assertEqual(inter.cid_result, {})
        finally:
            release.set()
            server.close()

    def test_in_flight_command_woken_by_terminate(self):
        received = threading.Event()

        def after(conn):
            _read_command(conn)  # the in-flight command; never answered
            received.set()
            while conn.recv(4096):
                pass

        quit_callback = mock.Mock()
        server, mpv = self._connected(after, quit_callback=quit_callback)
        try:
            inter = mpv.mpv_inter
            thread, result = self._in_flight_command(mpv)
            self.assertTrue(received.wait(3))
            mpv.terminate()
            thread.join(3)
            self.assertFalse(thread.is_alive(), 'in-flight command hung after terminate')
            self.assertIsInstance(result.get('error'), BrokenPipeError)
            self.assertEqual(inter.cid_wait, {})
            self.assertEqual(inter.cid_result, {})
            # Intentional terminate is not a peer death.
            quit_callback.assert_not_called()
        finally:
            server.close()

    def test_peer_disconnect_fires_quit_callback_once(self):
        quit_callback = mock.Mock()
        release = threading.Event()

        def after(conn):
            release.wait(5)
            conn.close()

        server, mpv = self._connected(after, quit_callback=quit_callback)
        try:
            release.set()
            deadline = time.monotonic() + 3
            while not quit_callback.called and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertTrue(quit_callback.called)
            mpv.terminate()
            self.assertEqual(quit_callback.call_count, 1)
        finally:
            server.close()

    def test_disconnect_during_handler_start_fails_init(self):
        # EOF lands after the pre-start _terminated check but before
        # __init__ returns: construction must fail instead of returning
        # a dead object the caller treats as success.
        release = threading.Event()

        def after(conn):
            release.wait(5)
            while conn.recv(4096):
                pass

        server = _FakeMpvServer(self._init_then(after))
        real_start = ipc_module.EventHandler.start

        def start_then_disconnect(handler):
            release.set()
            server.conn.close()  # peer dies during handler.start()
            time.sleep(0.3)  # let the socket thread fire _quit_callback
            return real_start(handler)

        try:
            with mock.patch.object(ipc_module.EventHandler, 'start',
                                   start_then_disconnect):
                result, elapsed = self._construct(server)
            self.assertIsInstance(result.get('error'), ConnectionError)
            self.assertLess(elapsed, 5)
        finally:
            release.set()
            server.close()

    def test_quit_callback_may_terminate_reentrantly(self):
        release = threading.Event()
        holder = {}
        calls = []

        def after(conn):
            release.wait(5)
            conn.close()

        def quit_callback():
            calls.append(1)
            mpv = holder.get('mpv')
            if mpv is not None:
                mpv.terminate()  # reentrant, from the socket thread

        server, mpv = self._connected(after, quit_callback=quit_callback)
        holder['mpv'] = mpv
        try:
            release.set()
            deadline = time.monotonic() + 3
            while not calls and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertEqual(calls, [1])
            mpv.terminate()
            self.assertEqual(calls, [1])
            with self.assertRaises(OSError):
                mpv.command('get_property', 'media-title', timeout=0.2)
        finally:
            server.close()

    def test_late_init_failure_cleans_up_socket(self):
        # request_log_messages fails after the connection is up: cleanup
        # must still close the socket (try used to end earlier).
        disconnected = threading.Event()

        def handler(conn):
            while True:
                request = _read_command(conn)
                if request is None:
                    disconnected.set()
                    return
                command = request['command']
                if command == ['get_property', 'property-list']:
                    _reply(conn, request, ['media-title'])
                elif command == ['get_property', 'command-list']:
                    _reply(conn, request, [{'name': 'loadfile'}])
                elif command[0] == 'request_log_messages':
                    _reply(conn, request, error='invalid parameter')
                else:
                    _reply(conn, request)

        server = _FakeMpvServer(handler)
        try:
            result, elapsed = self._construct(
                server, log_handler=lambda *a: None, loglevel='info')
            self.assertIsInstance(result.get('error'), MPVError)
            self.assertLess(elapsed, 5)
            self.assertTrue(disconnected.wait(2))
        finally:
            server.close()



class MpvInterBookkeepingTest(unittest.TestCase):
    def _inter(self, send):
        inter = MPVInter.__new__(MPVInter)
        inter.callback = lambda event, data: None
        inter.quit_callback = None
        inter.command_id = 1
        inter.rid_lock = threading.Lock()
        inter.socket_lock = threading.Lock()
        inter.cid_lock = threading.Lock()
        inter.cid_result = {}
        inter.cid_wait = {}
        inter._closed = threading.Event()
        inter.socket = mock.Mock()
        inter.socket.send = lambda data, timeout=None: send(data)
        return inter

    def test_send_failure_does_not_leak_waiter(self):
        def send(_data):
            raise BrokenPipeError('mpv gone')

        inter = self._inter(send)
        for _ in range(3):
            with self.assertRaises(BrokenPipeError):
                inter.command('get_property', 'media-title', timeout=0.1)
        self.assertEqual(inter.cid_wait, {})
        self.assertEqual(inter.cid_result, {})

    def test_late_reply_after_timeout_is_ignored(self):
        inter = self._inter(lambda _data: None)
        with self.assertRaises(TimeoutError):
            inter.command('get_property', 'media-title', timeout=0.05)
        # The reply arrives after the waiter was popped: no KeyError, and
        # no resurrected bookkeeping entry.
        inter.event_callback({'request_id': 1, 'error': 'success', 'data': 'x'})
        self.assertEqual(inter.cid_wait, {})
        self.assertEqual(inter.cid_result, {})

    def test_malformed_request_id_ignored_then_valid_reply_works(self):
        holder = {}

        def send(data):
            inter = holder['inter']
            # request_id as a list used to raise TypeError in the socket
            # thread and tear down the connection.
            inter.event_callback({'request_id': ['x'], 'error': 'success', 'data': 'bad'})
            inter.event_callback({'request_id': data['request_id'],
                                  'error': 'success', 'data': 'ok'})

        inter = self._inter(send)
        holder['inter'] = inter
        self.assertEqual(inter.command('get_property', 'media-title', timeout=1), 'ok')
        self.assertEqual(inter.cid_wait, {})
        self.assertEqual(inter.cid_result, {})

    def test_command_timeout_covers_send_lock_wait(self):
        # A stuck sender holds socket_lock: another command must time
        # out on its own deadline instead of waiting for the lock with
        # its timeout not yet started.
        inter = self._inter(lambda _data: None)
        inter.socket_lock.acquire()
        started = time.monotonic()
        try:
            with self.assertRaises(TimeoutError):
                inter.command('get_property', 'media-title', timeout=0.2)
        finally:
            inter.socket_lock.release()
        self.assertLess(time.monotonic() - started, 1)
        self.assertEqual(inter.cid_wait, {})
        self.assertEqual(inter.cid_result, {})

    def test_close_wakes_command_waiting_for_send_lock(self):
        sent = []
        inter = self._inter(sent.append)
        inter.socket_lock.acquire()
        result = {}

        def run():
            try:
                inter.command('get_property', 'media-title', timeout=30)
            except BaseException as e:  # noqa: BLE001 - asserted below
                result['error'] = e

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        time.sleep(0.1)  # let it block on the lock
        inter._close()
        thread.join(2)
        inter.socket_lock.release()
        self.assertFalse(thread.is_alive())
        self.assertIsInstance(result.get('error'), BrokenPipeError)
        self.assertEqual(sent, [])
        self.assertEqual(inter.cid_wait, {})

    def test_reply_arriving_with_disconnect_still_counts(self):
        holder = {}

        def send(data):
            inter = holder['inter']
            inter.event_callback({'request_id': data['request_id'],
                                  'error': 'success', 'data': 'ok'})
            inter._close()

        inter = self._inter(send)
        holder['inter'] = inter
        self.assertEqual(inter.command('get_property', 'media-title', timeout=1), 'ok')
        self.assertEqual(inter.cid_wait, {})
        self.assertEqual(inter.cid_result, {})

    def test_send_receives_remaining_deadline(self):
        seen = {}
        holder = {}

        def send(data, timeout=None):
            seen['timeout'] = timeout
            holder['inter'].event_callback(
                {'request_id': data['request_id'], 'error': 'success', 'data': 1})

        inter = self._inter(lambda _data: None)
        inter.socket.send = send
        holder['inter'] = inter
        inter.command('get_property', 'media-title', timeout=5)
        self.assertIsNotNone(seen['timeout'])
        self.assertGreater(seen['timeout'], 4)
        self.assertLessEqual(seen['timeout'], 5)

    def test_close_wakes_in_flight_command(self):
        started = threading.Event()
        inter = self._inter(lambda _data: started.set())
        result = {}

        def run():
            try:
                inter.command('get_property', 'media-title', timeout=30)
            except BaseException as e:  # noqa: BLE001 - asserted below
                result['error'] = e

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        self.assertTrue(started.wait(2))
        inter._close()
        thread.join(2)
        self.assertFalse(thread.is_alive())
        self.assertIsInstance(result.get('error'), BrokenPipeError)
        self.assertEqual(inter.cid_wait, {})
        self.assertEqual(inter.cid_result, {})


class UnixSocketFramingTest(unittest.TestCase):
    def _socket(self, chunks):
        sock = UnixSocket.__new__(UnixSocket)
        sock.callback = mock.Mock()
        sock.quit_callback = mock.Mock()
        sock._quit_gate = ipc_module._QuitGate()
        sock.socket = mock.Mock()
        sock.socket.recv = mock.Mock(side_effect=chunks)
        return sock

    def test_complete_line_before_partial_chunk_is_dispatched(self):
        # A full reply plus half of the next message in one chunk, then
        # disconnect: the reply must still be delivered.
        sock = self._socket([b'{"a": 1}\n{"b"', b''])
        sock.run()
        sock.callback.assert_called_once_with({'a': 1})
        sock.quit_callback.assert_called_once_with()

    def test_partial_lines_reassembled_across_chunks(self):
        sock = self._socket([b'{"a"', b': 1}\n{"b": 2}\n', b''])
        sock.run()
        self.assertEqual([c.args[0] for c in sock.callback.call_args_list],
                         [{'a': 1}, {'b': 2}])

    def test_endless_line_without_newline_is_capped(self):
        sock = self._socket([b'123456789', b'{"a": 1}\n', b''])
        with mock.patch.object(ipc_module, '_MAX_IPC_LINE', 8):
            sock.run()
        sock.callback.assert_not_called()
        sock.quit_callback.assert_called_once_with()

    def test_intentional_stop_suppresses_quit_callback(self):
        sock = self._socket([b''])
        sock._quit_gate.request_stop()
        sock.run()
        sock.quit_callback.assert_not_called()

    def test_send_writes_full_json_line(self):
        # Behaviour, not method name: the whole JSON line plus newline
        # must reach the socket in one sendall (a plain send could
        # short-write and truncate the line).
        sock = UnixSocket.__new__(UnixSocket)
        sock.socket = mock.Mock()
        sock.send({'command': ['loadfile', 'x']}, timeout=1)
        payload = sock.socket.sendall.call_args.args[0]
        self.assertEqual(json.loads(payload), {'command': ['loadfile', 'x']})
        self.assertTrue(payload.endswith(b'\n'))
        sock.socket.send.assert_not_called()
        sock.socket.settimeout.assert_any_call(1)
        sock.socket.settimeout.assert_called_with(None)

    def test_send_timeout_shuts_down_desynchronized_stream(self):
        sock = UnixSocket.__new__(UnixSocket)
        raw = mock.Mock()
        raw.sendall = mock.Mock(side_effect=socket.timeout('slow peer'))
        sock.socket = raw
        quit_fired = threading.Event()
        sock.quit_callback = quit_fired.set
        sock._quit_gate = ipc_module._QuitGate()
        with self.assertRaises(TimeoutError):
            sock.send({'command': ['loadfile', 'x']}, timeout=0.1)
        # A partial write may have truncated the line: the stream must
        # not be reused for the next command, and quit must fire from
        # the send path itself, not only if recv happens to wake.
        raw.shutdown.assert_called_once()
        raw.close.assert_called_once()
        self.assertIsNone(sock.socket)
        self.assertTrue(quit_fired.wait(2))
        with self.assertRaises(BrokenPipeError):
            sock.send({'command': ['quit']})

    def test_overlong_terminated_line_is_capped(self):
        # The cap used to check only the residual: a huge line ending in
        # a newline went straight to json.loads.
        sock = self._socket([b'123456789\n{"a": 1}\n', b''])
        with mock.patch.object(ipc_module, '_MAX_IPC_LINE', 8):
            sock.run()
        sock.callback.assert_not_called()
        sock.quit_callback.assert_called_once_with()

    def test_malformed_line_between_valid_lines(self):
        sock = self._socket([b'{"a": 1}\nnot json\n{"b": 2}\n', b''])
        sock.run()
        self.assertEqual([c.args[0] for c in sock.callback.call_args_list],
                         [{'a': 1}, {'b': 2}])

    def test_eof_with_partial_residual_dispatches_complete_lines_only(self):
        sock = self._socket([b'{"a": 1}\n{"b"', b''])
        sock.run()
        sock.callback.assert_called_once_with({'a': 1})
        sock.quit_callback.assert_called_once_with()

    def test_quit_gate_stop_first_suppresses_peer_death_first_fires_once(self):
        gate = ipc_module._QuitGate()
        gate.request_stop()
        self.assertFalse(gate.claim_quit())
        gate = ipc_module._QuitGate()
        self.assertTrue(gate.claim_quit())
        gate.request_stop()  # too late: peer death already claimed
        self.assertFalse(gate.claim_quit())

    def test_quit_gate_concurrent_claims_fire_exactly_once(self):
        for _ in range(20):
            gate = ipc_module._QuitGate()
            barrier = threading.Barrier(8)
            results = []

            def claim():
                barrier.wait(2)
                results.append(gate.claim_quit())

            threads = [threading.Thread(target=claim) for _ in range(8)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(2)
            self.assertEqual(results.count(True), 1)

    def test_split_ipc_lines_discards_after_overlong_line(self):
        # Same semantics as _IpcLineBuffer: lines before the overlong
        # one are kept, it and everything after are discarded.
        with mock.patch.object(ipc_module, '_MAX_IPC_LINE', 8):
            lines, residual, overflow = ipc_module._split_ipc_lines(
                b'{"a": 1}\n123456789\n{"b": 2}\n')
            self.assertEqual(lines, [b'{"a": 1}'])
            self.assertEqual(residual, b'')
            self.assertTrue(overflow)
            lines, residual, overflow = ipc_module._split_ipc_lines(
                b'{"a": 1}\n123456789')
            self.assertEqual(lines, [b'{"a": 1}'])
            self.assertTrue(overflow)

    def test_overlong_line_across_chunks_closes_socket(self):
        # Overflow arriving in pieces (no single chunk over the cap)
        # still caps, and run() closes our end even with no
        # quit_callback to do it.
        sock = self._socket([b'12345', b'6789', b'{"a": 1}\n', b''])
        sock.quit_callback = None
        raw = sock.socket
        with mock.patch.object(ipc_module, '_MAX_IPC_LINE', 8):
            sock.run()
        sock.callback.assert_not_called()
        raw.close.assert_called()
        self.assertIsNone(sock.socket)

    @unittest.skipIf(os.name == 'nt', 'socketpair is unix here')
    def test_send_partial_write_then_timeout_desyncs_and_shuts_down(self):
        # Real socketpair with a tiny send buffer and a peer that
        # never reads: sendall partial-writes then times out; the
        # stream must be shut down, not reused for the next command.
        client, peer = socket.socketpair()
        try:
            client.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4096)
            sock = UnixSocket.__new__(UnixSocket)
            sock.socket = client
            # Real gate/callback: quit claim + socket teardown are
            # part of the contract, not just peer EOF.
            sock._quit_gate = ipc_module._QuitGate()
            quit_fired = threading.Event()
            sock.quit_callback = quit_fired.set
            big = {'command': ['loadfile', 'x' * 200000]}
            with self.assertRaises(TimeoutError):
                sock.send(big, timeout=0.3)
            self.assertIsNone(sock.socket)
            self.assertTrue(quit_fired.wait(2))
            self.assertEqual(client.fileno(), -1)
            # Peer sees the partial line then EOF from the shutdown.
            peer.settimeout(2)
            received = b''
            while True:
                chunk = peer.recv(65536)
                if not chunk:
                    break
                received += chunk
            self.assertTrue(received)
            self.assertFalse(received.endswith(b'\n'))
        finally:
            client.close()
            peer.close()



    def test_send_non_oserror_closes_and_fires_quit(self):
        sock = UnixSocket.__new__(UnixSocket)
        raw = mock.Mock()
        raw.sendall = mock.Mock(side_effect=RuntimeError('send exploded'))
        sock.socket = raw
        quit_fired = threading.Event()
        sock.quit_callback = quit_fired.set
        sock._quit_gate = ipc_module._QuitGate()
        with self.assertRaises(RuntimeError):
            sock.send({'command': ['quit']})
        self.assertIsNone(sock.socket)
        raw.close.assert_called_once()
        self.assertTrue(quit_fired.wait(2))

    def test_run_quit_callback_base_exception_does_not_propagate(self):
        sock = self._socket([b''])
        sock.quit_callback = mock.Mock(
            side_effect=KeyboardInterrupt('callback boom'))
        sock.run()  # must not raise
        self.assertIsNone(sock.socket)


class WindowsSocketSendTest(unittest.TestCase):
    def _socket(self, pipe):
        sock = WindowsSocket.__new__(WindowsSocket)
        sock.callback = mock.Mock()
        sock.quit_callback = mock.Mock()
        sock._quit_gate = ipc_module._QuitGate()
        sock.socket = pipe
        return sock

    def test_chunk_failure_closes_pipe_and_fires_quit_once(self):
        # Second 64K chunk fails after the first landed: the half
        # line must not stay reusable. Pipe is closed, socket is
        # None, quit fires exactly once, next send fails fast.
        pipe = mock.Mock()
        pipe.send_bytes = mock.Mock(
            side_effect=[None, OSError('pipe broken')])
        sock = self._socket(pipe)
        quit_fired = threading.Event()
        sock.quit_callback = mock.Mock(side_effect=quit_fired.set)
        with self.assertRaises(OSError):
            sock.send({'command': ['loadfile', 'x' * 100000]})
        self.assertEqual(pipe.send_bytes.call_count, 2)
        pipe.close.assert_called_once_with()
        self.assertIsNone(sock.socket)
        self.assertTrue(quit_fired.wait(2))
        sock.quit_callback.assert_called_once_with()
        with self.assertRaises(BrokenPipeError):
            sock.send({'command': ['quit']})
        sock.quit_callback.assert_called_once_with()

    def test_handle_closed_becomes_broken_pipe_and_closes(self):
        pipe = mock.Mock()
        pipe.send_bytes = mock.Mock(side_effect=OSError('handle is closed'))
        sock = self._socket(pipe)
        with self.assertRaises(BrokenPipeError):
            sock.send({'command': ['quit']})
        pipe.close.assert_called_once_with()
        self.assertIsNone(sock.socket)



    def test_send_failure_close_and_quit_exceptions_do_not_mask(self):
        pipe = mock.Mock()
        pipe.send_bytes = mock.Mock(side_effect=OSError('pipe broken'))
        pipe.close = mock.Mock(side_effect=RuntimeError('close failed'))
        sock = self._socket(pipe)
        quit_fired = threading.Event()

        def quit_callback():
            quit_fired.set()
            raise KeyboardInterrupt('callback boom')

        sock.quit_callback = quit_callback
        with self.assertRaisesRegex(OSError, 'pipe broken'):
            sock.send({'command': ['quit']})
        self.assertTrue(quit_fired.wait(2))
        self.assertIsNone(sock.socket)

    def test_quit_callback_blocking_does_not_stall_sender(self):
        # Sender holds MPVInter.socket_lock in real use; a blocking
        # quit_callback must run on its own thread.
        pipe = mock.Mock()
        pipe.send_bytes = mock.Mock(side_effect=OSError('pipe broken'))
        sock = self._socket(pipe)
        started = threading.Event()
        release = threading.Event()
        finished = threading.Event()

        def quit_callback():
            started.set()
            release.wait(5)
            finished.set()

        sock.quit_callback = quit_callback
        try:
            with self.assertRaises(OSError):
                sock.send({'command': ['quit']})
            self.assertTrue(started.wait(2))
            self.assertFalse(finished.is_set())
        finally:
            release.set()
        self.assertTrue(finished.wait(2))


class MpvBindingsAndTerminateTest(unittest.TestCase):
    def _mpv(self):
        mpv = MPV.__new__(MPV)
        mpv.event_bindings = {}
        mpv._bindings_lock = threading.Lock()
        mpv.event_handler = mock.Mock()
        return mpv

    def test_bind_during_callback_dispatch_does_not_raise(self):
        mpv = self._mpv()
        first, second = mock.Mock(), mock.Mock()
        mpv.bind_event('file-loaded', first)
        # Binding from within dispatch (handler thread) used to raise
        # "Set changed size during iteration" on the socket thread.
        mpv.event_handler.put_task = mock.Mock(
            side_effect=lambda *_a: mpv.bind_event('file-loaded', second))
        mpv._callback('file-loaded', {})
        self.assertEqual(mpv.event_handler.put_task.call_count, 1)
        mpv.unbind_event('file-loaded', first)
        mpv.unbind_event('file-loaded', second)
        self.assertEqual(mpv.event_bindings, {})

    def test_terminate_isolates_cleanup_failures(self):
        mpv = MPV.__new__(MPV)
        mpv._state_lock = threading.Lock()
        mpv._terminated = False
        mpv.mpv_process = mock.Mock()
        mpv.mpv_process.stop = mock.Mock(side_effect=RuntimeError('remove race'))
        mpv.mpv_inter = mock.Mock()
        mpv.event_handler = mock.Mock()
        process, inter, handler = mpv.mpv_process, mpv.mpv_inter, mpv.event_handler
        mpv.terminate()  # must not raise, and must not skip inter/handler
        process.stop.assert_called_once_with()
        inter.stop.assert_called_once_with(True)
        handler.stop.assert_called_once_with(True)
        self.assertIsNone(mpv.mpv_process)
        self.assertIsNone(mpv.mpv_inter)
        self.assertIsNone(mpv.event_handler)
        mpv.terminate()
        inter.stop.assert_called_once_with(True)


class WaitForPropertyTest(unittest.TestCase):
    def _mpv(self, command):
        mpv = MPV.__new__(MPV)
        mpv.property_bindings = {}
        mpv.observer_id = 1
        mpv.observer_lock = threading.Lock()
        mpv.mpv_inter = mock.Mock()
        mpv.mpv_inter._closed = threading.Event()
        mpv.command = command
        return mpv

    def test_returns_on_change_after_initial_value_and_unbinds(self):
        holder = {}

        def command(*args, **_kwargs):
            if args[0] == 'get_property':
                return 10.0
            if args[0] == 'observe_property':
                handler = list(holder['mpv'].property_bindings.values())[0]
                handler('time-pos', 10.0)  # initial value, ignored
                handler('time-pos', 10.5)  # actual change
            return None

        mpv = self._mpv(command)
        holder['mpv'] = mpv
        mpv.wait_for_property('time-pos', timeout=1)
        self.assertEqual(mpv.property_bindings, {})

    def test_first_event_not_swallowed_when_property_was_unavailable(self):
        # No initial event for an unavailable property: the first event
        # is the first real value and must count as the change.
        holder = {}

        def command(*args, **_kwargs):
            if args[0] == 'get_property':
                return None  # unavailable
            if args[0] == 'observe_property':
                handler = list(holder['mpv'].property_bindings.values())[0]
                handler('time-pos', 0.0)
            return None

        mpv = self._mpv(command)
        holder['mpv'] = mpv
        mpv.wait_for_property('time-pos', timeout=1)
        self.assertEqual(mpv.property_bindings, {})

    def test_timeout_raises_and_unbinds(self):
        mpv = self._mpv(lambda *a, **k: None)
        with self.assertRaises(TimeoutError):
            mpv.wait_for_property('time-pos', timeout=0.05)
        self.assertEqual(mpv.property_bindings, {})

    def test_closed_connection_fails_at_bind_without_leaking(self):
        # The connection dies between the initial read and the bind:
        # get_property succeeds, observe_property raises
        # BrokenPipeError, and the binding must not leak. (An earlier
        # version raised at get_property, so bind was never reached
        # and the no-leak assertion was vacuous.)
        seen = []

        def command(*args, **_kwargs):
            seen.append(args[0])
            if args[0] == 'observe_property':
                raise BrokenPipeError('MPV connection is closed')
            return 10.0

        mpv = self._mpv(command)
        started = time.monotonic()
        with self.assertRaises(BrokenPipeError):
            mpv.wait_for_property('time-pos', timeout=30)
        self.assertLess(time.monotonic() - started, 1)
        self.assertEqual(seen[:2], ['get_property', 'observe_property'])
        self.assertEqual(mpv.property_bindings, {})

    def test_bind_failure_does_not_leak_binding(self):
        def command(*args, **_kwargs):
            if args[0] == 'observe_property':
                raise MPVError('invalid parameter')
            return None

        mpv = self._mpv(command)
        with self.assertRaises(MPVError):
            mpv.wait_for_property('time-pos', timeout=1)
        self.assertEqual(mpv.property_bindings, {})

    def test_bind_and_unbind_timeouts_are_bounded_by_total_budget(self):
        seen_timeouts = []

        def command(*args, **kwargs):
            seen_timeouts.append(kwargs.get('timeout'))
            return None

        mpv = self._mpv(command)
        started = time.monotonic()
        with self.assertRaises(TimeoutError):
            mpv.wait_for_property('time-pos', timeout=0.2)
        # Total budget: initial read + bind + wait + unbind together
        # stay around 0.2s, and every stage command got a short timeout
        # (previously bind/unbind used the 120s default).
        self.assertLess(time.monotonic() - started, 0.6)
        self.assertTrue(seen_timeouts)
        self.assertTrue(all(t is not None and t <= 0.2 for t in seen_timeouts))

    def test_silent_peer_bind_does_not_stall_past_budget(self):
        # Initial read succeeds; only the bind goes silent. (An
        # earlier version went silent at get_property, so bind and
        # its binding cleanup were never exercised.)
        seen = []

        def command(*args, **kwargs):
            seen.append(args[0])
            if args[0] == 'observe_property':
                # Silent peer: the command burns its whole timeout.
                time.sleep(min(kwargs.get('timeout') or 2, 2))
                raise TimeoutError('no response')
            return 10.0

        mpv = self._mpv(command)
        started = time.monotonic()
        with self.assertRaises(TimeoutError):
            mpv.wait_for_property('time-pos', timeout=0.4)
        self.assertLess(time.monotonic() - started, 0.8)
        self.assertEqual(seen[:2], ['get_property', 'observe_property'])
        self.assertEqual(mpv.property_bindings, {})

    def test_stage_caps_scale_with_total_budget(self):
        # timeout=30 must not cap get/observe at 2s: a busy mpv
        # answering in 3s is not "paused". Caps are a third of the
        # budget, still inside the total deadline.
        seen = {}

        def command(*args, **kwargs):
            seen[args[0]] = kwargs.get('timeout')
            if args[0] == 'observe_property':
                handler = list(mpv.property_bindings.values())[0]
                handler('time-pos', 10.5)
            return 10.0

        mpv = self._mpv(command)
        mpv.wait_for_property('time-pos', timeout=30)
        self.assertGreater(seen['get_property'], 2)
        self.assertGreater(seen['observe_property'], 2)
        self.assertLessEqual(seen['observe_property'], 10)

    def test_bind_timeout_best_effort_unobserves_server_side(self):
        # Observe reply timed out but mpv may register the observer
        # anyway: a background unobserve must follow, and the local
        # binding is gone immediately.
        unobserved = threading.Event()

        def command(*args, **_kwargs):
            if args[0] == 'observe_property':
                raise TimeoutError('no response')
            if args[0] == 'unobserve_property':
                unobserved.set()
            return None

        mpv = self._mpv(command)
        with self.assertRaises(TimeoutError):
            mpv.bind_property_observer('time-pos', lambda *a: None, timeout=0.1)
        self.assertEqual(mpv.property_bindings, {})
        self.assertTrue(unobserved.wait(2))

    def test_queued_property_event_not_delivered_after_unbind(self):
        # Real EventHandler queue: the event is queued while bound,
        # then unbound before delivery; the callback must not run.
        mpv = MPV.__new__(MPV)
        mpv.property_bindings = {}
        mpv.event_handler = ipc_module.EventHandler()
        calls = []
        blocker_started = threading.Event()
        release = threading.Event()

        def blocker():
            blocker_started.set()
            release.wait(2)

        mpv.event_handler.start()
        try:
            mpv.event_handler.put_task(blocker)
            self.assertTrue(blocker_started.wait(2))
            mpv.property_bindings[7] = lambda name, data: calls.append(data)
            mpv._dispatch_property_change(
                {'id': 7, 'name': 'time-pos', 'data': 10.5})
            del mpv.property_bindings[7]  # unbind before delivery
            release.set()
            # A marker task after the event proves the queue drained.
            drained = threading.Event()
            mpv.event_handler.put_task(drained.set)
            self.assertTrue(drained.wait(2))
            self.assertEqual(calls, [])
            # And a still-bound observer does receive via the queue.
            mpv.property_bindings[8] = lambda name, data: calls.append(data)
            mpv._dispatch_property_change(
                {'id': 8, 'name': 'time-pos', 'data': 11.0})
            deadline = time.monotonic() + 2
            while not calls and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertEqual(calls, [11.0])
        finally:
            release.set()
            mpv.event_handler.stop()


    def test_bind_any_failure_best_effort_unobserves(self):
        for error in (MPVError('rejected'), BrokenPipeError('died'),
                      TimeoutError('silent')):
            with self.subTest(error=type(error).__name__):
                unobserved = threading.Event()
                seen = []

                def command(*args, **_kwargs):
                    seen.append(args[0])
                    if args[0] == 'observe_property':
                        raise error
                    if args[0] == 'unobserve_property':
                        unobserved.set()
                    return None

                mpv = self._mpv(command)
                with self.assertRaises(type(error)):
                    mpv.bind_property_observer(
                        'time-pos', lambda *a: None, timeout=0.1)
                self.assertEqual(mpv.property_bindings, {})
                self.assertTrue(unobserved.wait(2))

    def test_best_effort_unobserve_retries_timeout_once(self):
        calls = []

        def command(*args, **kwargs):
            calls.append((args[0], kwargs.get('timeout')))
            if len(calls) == 1:
                raise TimeoutError('send lock starved')
            return None

        mpv = self._mpv(command)
        mpv._best_effort_unobserve(7, budget=5)
        self.assertEqual([c[0] for c in calls],
                         ['unobserve_property'] * 2)
        self.assertTrue(all(t is not None and t <= 2 for _n, t in calls))

        calls.clear()

        def dead(*args, **kwargs):
            calls.append((args[0], kwargs.get('timeout')))
            raise BrokenPipeError('gone')

        mpv = self._mpv(dead)
        mpv._best_effort_unobserve(7, budget=5)
        self.assertEqual([c[0] for c in calls], ['unobserve_property'])

    def test_best_effort_unobserve_survives_lock_starvation(self):
        # Real lock held by a stuck sender longer than one attempt:
        # unobserve must keep retrying within its budget and land
        # after the sender releases, not give up after 2x2s shape.
        lock = threading.Lock()
        lock.acquire()
        landed = threading.Event()
        attempts = []

        def command(*args, **kwargs):
            attempts.append(kwargs.get('timeout'))
            if not lock.acquire(timeout=kwargs.get('timeout') or 0):
                raise TimeoutError('send lock starved')
            lock.release()
            landed.set()
            return None

        mpv = self._mpv(command)
        thread = threading.Thread(
            target=mpv._best_effort_unobserve, args=(7,),
            kwargs={'budget': 10}, daemon=True)
        thread.start()
        time.sleep(2.5)  # first attempt starved out
        lock.release()
        self.assertTrue(landed.wait(5))
        thread.join(5)
        self.assertGreaterEqual(len(attempts), 2)



class SeventhReviewRedirectTest(RedirectLoopTest):
    """Round-7 findings: sibling variants of the round-6 fixes."""

    def test_remove_window_hitting_playing_episode_restores_it(self):
        playlist = [{'filename': 'http://host/pre', 'id': 90}] \
            + self._id_playlist() + [
                {'filename': 'http://host/ep3', 'id': 3},
                {'filename': 'http://host/ep4', 'id': 4}]
        inserted = []

        def pre_hook(fake, args):
            if args[0] == 'playlist-remove' and not inserted:
                inserted.append(1)
                # Two inserts shift the stale remove index onto ep1.
                fake.playlist.insert(0, {'filename': 'http://host/preA', 'id': 191})
                fake.playlist.insert(0, {'filename': 'http://host/preB', 'id': 192})

        mpv = _RedirectFakeMpv(playlist, pre_hook=pre_hook)
        result, next_ep = self._apply_direct(mpv)
        self.assertEqual(result, 'done')
        self.assertEqual(self._filenames(mpv), [
            'http://host/preB', 'http://host/preA', 'http://host/pre',
            'http://host/ep1', 'http://cdn/ep2',
            'http://host/ep3', 'http://host/ep4'])
        self.assertEqual(next_ep['redirect_url'], 'http://cdn/ep2')

    def test_preexisting_same_filename_legit_not_consumed_as_copy(self):
        class NoIdCopyMpv(_RedirectFakeMpv):
            def _handle(self, args):
                if args[0] == 'loadfile':
                    self.playlist.append({'filename': args[1]})  # no id
                    return None
                return super()._handle(args)

        playlist = self._id_playlist() + [
            {'filename': 'http://cdn/ep2', 'id': 9},
            {'filename': 'http://host/ep3', 'id': 3}]
        mpv = NoIdCopyMpv(playlist)
        result, next_ep = self._apply_direct(mpv)
        # Ambiguous no-id copy beside a legit same-name entry: give
        # up without moving/deleting the legit entry or old.
        self.assertEqual(result, 'failed_after_load')
        self.assertNotIn('playlist-remove', [c[0] for c in mpv.commands])
        self.assertNotIn('playlist-move', [c[0] for c in mpv.commands])
        self.assertEqual(
            [(i['filename'], i.get('id')) for i in mpv.playlist], [
                ('http://host/ep1', 1), ('http://host/ep2', 2),
                ('http://cdn/ep2', 9), ('http://host/ep3', 3),
                ('http://cdn/ep2', None)])
        self.assertEqual(next_ep['mpv_cmd'][1], 'http://host/ep2')

    def test_loadfile_timeout_never_landed_does_not_consume_legit(self):
        class TimeoutNoLandMpv(_RedirectFakeMpv):
            def command(self, *args, **_kwargs):
                if args[0] == 'loadfile':
                    self.commands.append(args)
                    raise TimeoutError('never landed')
                return super().command(*args, **_kwargs)

        playlist = self._id_playlist() + [
            {'filename': 'http://cdn/ep2', 'id': 9}]
        mpv = TimeoutNoLandMpv(playlist)
        result, _next_ep = self._apply_direct(mpv)
        self.assertEqual(result, 'failed')  # safe to retry
        self.assertNotIn('playlist-remove', [c[0] for c in mpv.commands])
        self.assertEqual(self._filenames(mpv), [
            'http://host/ep1', 'http://host/ep2', 'http://cdn/ep2'])

    def test_copy_no_id_revalidation_rejects_known_legit_id(self):
        mpv = _RedirectFakeMpv([
            {'filename': 'http://host/ep1', 'playing': True, 'id': 1},
            {'filename': 'http://cdn/ep2', 'id': 77},
            {'filename': 'http://host/ep3', 'id': 3},
            {'filename': 'http://cdn/ep2'},
        ])
        next_ep = {'stream_url': 'http://host/ep2',
                   'mpv_cmd': ['loadfile', 'http://host/ep2']}
        pending = {
            'cu_id': 1, 'old_next_id': 2, 'copy_id': None,
            'cu_filenames': ('http://host/ep1',),
            'ne_url': 'http://host/ep2', 'ne_re_url': 'http://cdn/ep2',
            'copy_filename': 'http://cdn/ep2',
            'new_cmd': ['loadfile', 'http://cdn/ep2'],
            'attempts': 0, 'acted': True,
            'tracked': [
                {'id': 1, 'filename': 'http://host/ep1'},
                {'id': 2, 'filename': 'http://host/ep2'},
                {'id': 3, 'filename': 'http://host/ep3'},
                {'id': None, 'filename': 'http://cdn/ep2'},
            ],
        }
        next_ep['_redirect_pending_remove'] = pending
        manager = PrefetchManager.__new__(PrefetchManager)
        result = manager._retry_redirect_remove(mpv, next_ep, pending)
        self.assertEqual(result, 'done')
        # Real copy moved behind cu; legit id77 preserved, not consumed.
        self.assertEqual([i.get('id') for i in mpv.playlist],
                         [1, None, 77, 3])

    def test_post_load_snapshot_timeout_is_pending_then_recovers(self):
        mpv = _RedirectFakeMpv(self._id_playlist(), timeout_snapshots={2})
        result, next_ep = self._apply_direct(mpv)
        self.assertEqual(result, 'remove_pending')
        manager = PrefetchManager.__new__(PrefetchManager)
        result = manager._retry_redirect_remove(
            mpv, next_ep, next_ep['_redirect_pending_remove'])
        self.assertEqual(result, 'done')
        self.assertEqual(self._filenames(mpv),
                         ['http://host/ep1', 'http://cdn/ep2'])
        self.assertEqual(
            len([c for c in mpv.commands if c[0] == 'loadfile']), 1)

    def test_abandon_snapshot_timeout_is_pending_then_recovers(self):
        mpv = _RedirectFakeMpv(self._id_playlist(), fail_move=True,
                               timeout_snapshots={5})
        result, next_ep = self._apply_direct(mpv)
        self.assertEqual(result, 'remove_pending')
        self.assertIn('_redirect_pending_remove', next_ep)
        manager = PrefetchManager.__new__(PrefetchManager)
        result = manager._retry_redirect_remove(
            mpv, next_ep, next_ep['_redirect_pending_remove'])
        self.assertEqual(result, 'failed_after_load')
        self.assertEqual(self._filenames(mpv),
                         ['http://host/ep1', 'http://host/ep2'])

    def test_abandon_restore_repairs_order(self):
        playlist = self._id_playlist() + [
            {'filename': 'http://host/ep3', 'id': 3},
            {'filename': 'http://host/ep4', 'id': 4}]
        inserted = []

        def pre_hook(fake, args):
            if args[0] == 'playlist-remove' and not inserted:
                inserted.append(1)
                fake.playlist.insert(0, {'filename': 'http://host/preA', 'id': 91})
                fake.playlist.insert(0, {'filename': 'http://host/preB', 'id': 92})

        class FailFirstMovesMpv(_RedirectFakeMpv):
            def __init__(self, *a, **k):
                super().__init__(*a, **k)
                self.move_failures = 2

            def _handle(self, args):
                if args[0] == 'playlist-move' and self.move_failures:
                    self.move_failures -= 1
                    raise MPVError('invalid index')
                return super()._handle(args)

        mpv = FailFirstMovesMpv(playlist, pre_hook=pre_hook)
        result, _next_ep = self._apply_direct(mpv)
        self.assertEqual(result, 'failed_after_load')
        self.assertEqual(self._filenames(mpv), [
            'http://host/preB', 'http://host/preA', 'http://host/ep1',
            'http://host/ep2', 'http://host/ep3', 'http://host/ep4'])

    def test_restore_normalized_filename_not_restored_repeatedly(self):
        playlist = [{'filename': 'http://host/pre', 'id': 90}] \
            + self._id_playlist() + [{'filename': 'http://host/ep3', 'id': 3}]
        deleted = []

        def pre_hook(fake, args):
            if args[0] == 'playlist-remove' and not deleted:
                deleted.append(1)
                fake.playlist.pop(0)

        mpv = _RedirectFakeMpv(playlist, pre_hook=pre_hook,
                               normalize_copy=True)
        result, _next_ep = self._apply_direct(mpv)
        self.assertEqual(result, 'done')
        self.assertEqual(self._filenames(mpv), [
            'http://host/pre/', 'http://host/ep1', 'http://cdn/ep2/',
            'http://host/ep3/'])

    def test_no_id_normalized_copy_and_same_url_redirect(self):
        mpv = _RedirectFakeMpv([
            {'filename': 'http://host/ep1', 'playing': True},
            {'filename': 'http://host/ep2'},
        ], normalize_copy=True)
        result, next_ep = self._apply_direct(mpv)
        self.assertEqual(result, 'done')
        self.assertEqual(next_ep['redirect_url'], 'http://cdn/ep2/')

        mpv = _RedirectFakeMpv([
            {'filename': 'http://host/ep1', 'playing': True},
            {'filename': 'http://host/ep2'},
            {'filename': 'http://host/ep3'},
        ])
        ep = {'stream_url': 'http://host/ep1'}
        next_ep = {'stream_url': 'http://host/ep2',
                   'mpv_cmd': ['loadfile', 'http://host/ep2']}
        manager = PrefetchManager.__new__(PrefetchManager)
        result = manager._apply_redirect(
            mpv, ep, next_ep, 'http://host/ep2', 'http://host/ep2',
            'http://host/ep1')
        self.assertEqual(result, 'done')
        self.assertEqual(self._filenames(mpv), [
            'http://host/ep1', 'http://host/ep2', 'http://host/ep3'])

    def test_float_id_flip_still_identifies_entries(self):
        def hook(fake, args):
            if args[0] == 'loadfile':
                for item in fake.playlist:
                    if isinstance(item.get('id'), int):
                        item['id'] = float(item['id'])

        mpv = _RedirectFakeMpv(self._id_playlist(), hook=hook)
        result, _next_ep = self._apply_direct(mpv)
        self.assertEqual(result, 'done')
        self.assertEqual(
            [(i['filename'], i.get('id')) for i in mpv.playlist],
            [('http://host/ep1', 1.0), ('http://cdn/ep2', 3)])

    def test_malformed_pending_degrades_not_crashes(self):
        manager = PrefetchManager.__new__(PrefetchManager)
        for pending in ({'ne_url': 'http://host/ep2'},
                        {'ne_url': 'http://host/ep2',
                         'copy_filename': 'http://cdn/ep2',
                         'new_cmd': 'x', 'tracked': 'abc'},
                        'not-a-dict', 42):
            next_ep = {'_redirect_pending_remove': pending}
            mpv = _RedirectFakeMpv(self._id_playlist())
            result = manager._retry_redirect_remove(mpv, next_ep, pending)
            self.assertEqual(result, 'failed_after_load')
            self.assertNotIn('_redirect_pending_remove', next_ep)

    def test_cu_last_defers_instead_of_killing_loop(self):
        # Next ep not yet in mpv playlist on pass 1, appears pass 2.
        mpv = _RedirectFakeMpv([
            {'filename': 'http://host/ep1', 'playing': True, 'id': 1},
        ])

        def resolve(_url, follow_redirect=True):
            return 'http://cdn/ep2'

        orig_command = mpv.command
        gets = []

        def command(*args, **kwargs):
            result = orig_command(*args, **kwargs)
            if args == ('get_property', 'playlist'):
                gets.append(1)
                if len(gets) == 1:
                    mpv.playlist.append(
                        {'filename': 'http://host/ep2', 'id': 2})
            return result

        mpv.command = command
        _ep, next_ep = self._run_loop(mpv, resolve, passes=3)
        self.assertEqual(next_ep['mpv_cmd'][1], 'http://cdn/ep2')


class SeventhReviewPlayersTest(PlaylistAddTest):
    def test_empty_eps_data_does_not_refetch(self):
        mpv = _FakeMpv()
        with mock.patch.object(players_module, 'list_episodes') as fetch:
            result = playlist_add_mpv(mpv, self._plain_data(), eps_data=[])
        fetch.assert_not_called()
        self.assertEqual(result, {})

    def test_generator_failure_keeps_yielded_episodes(self):
        playing = self._plain_ep('1', 'ep1')
        second = self._plain_ep('2', 'ep2')

        def gen():
            yield playing
            yield second
            raise RuntimeError('fetch died midway')

        mpv = _FakeMpv()
        playlist_add_mpv(mpv, self._plain_data(), eps_data=gen())
        self.assertTrue(mpv.done.wait(2))
        loadfiles = [cmd[1] for cmd in mpv.commands if cmd[0] == 'loadfile']
        self.assertEqual(loadfiles, ['/media/ep2'])

    def test_limit_normalization(self):
        for limit, expected in ((-1, []), (None, ['/media/ep2',
                                                  '/media/ep3']),
                                ('2', ['/media/ep2']),
                                (2.5, ['/media/ep2']), (True, []),
                                (float('inf'), ['/media/ep2',
                                                '/media/ep3'])):
            with self.subTest(limit=limit):
                eps = [self._plain_ep(str(i), f'ep{i}') for i in (1, 2, 3)]
                mpv = _FakeMpv()
                playlist_add_mpv(mpv, self._plain_data(), eps_data=eps,
                                 limit=limit)
                self.assertTrue(mpv.done.wait(2))
                self.assertEqual(
                    [c[1] for c in mpv.commands if c[0] == 'loadfile'],
                    expected)

    def test_duplicate_dict_and_dropped_episode_stale_state(self):
        playing = self._plain_ep('1', 'ep1')
        second = self._plain_ep('2', 'ep2')
        dropped = self._plain_ep('3', 'ep3')
        dropped['media_title'] = ''
        dropped['basename'] = ''
        dropped['is_start_file'] = True
        dropped['mpv_cmd'] = ['loadfile', '/stale']
        dropped['_mpv_cmd_final'] = True
        mpv = _FakeMpv()
        playlist_add_mpv(mpv, self._plain_data(),
                         eps_data=[playing, second, second, dropped])
        self.assertTrue(mpv.done.wait(2))
        loadfiles = [cmd[1] for cmd in mpv.commands if cmd[0] == 'loadfile']
        self.assertEqual(loadfiles, ['/media/ep2'])
        self.assertNotIn('is_start_file', dropped)
        self.assertNotIn('mpv_cmd', dropped)
        self.assertNotIn('_mpv_cmd_final', dropped)

    def test_command_list_timeout_keeps_pre_episodes(self):
        class SlowListMpv(_FakeMpv):
            def command(self, *args, **kwargs):
                if args == ('get_property', 'command-list'):
                    self.commands.append(args)
                    raise TimeoutError('busy mpv')
                return super().command(*args, **kwargs)

        eps = [self._plain_ep(str(i), f'ep{i}') for i in (0, 1, 2)]
        mpv = SlowListMpv()
        playlist_add_mpv(mpv, self._plain_data(), eps_data=eps)
        self.assertTrue(mpv.done.wait(2))
        loadfiles = [(cmd[1], cmd[2]) for cmd in mpv.commands
                     if cmd[0] == 'loadfile']
        self.assertCountEqual(loadfiles, [('/media/ep0', 'insert-at'),
                                          ('/media/ep2', 'append')])

    def test_garnish_and_loadfile_timeouts_bounded(self):
        seen = {}

        class RecordingMpv(_FakeMpv):
            def command(self, *args, **kwargs):
                seen.setdefault(args[0], []).append(kwargs.get('timeout'))
                return super().command(*args, **kwargs)

        eps = [self._plain_ep(str(i), f'ep{i}') for i in (1, 2)]
        mpv = RecordingMpv()
        playlist_add_mpv(mpv, self._plain_data(), eps_data=eps)
        self.assertTrue(mpv.done.wait(2))
        self.assertTrue(all(t is not None and t <= 10
                            for t in seen['loadfile']))
        self.assertTrue(all(t is not None and t <= 5
                            for t in seen['get_property']))
        self.assertTrue(seen.get('script-message'))
        self.assertTrue(all(t is not None and t <= 5
                            for t in seen['script-message']))
        optional = {}
        fake = mock.Mock()
        fake.command = lambda *a, **k: optional.update(k)
        self.assertTrue(players_module._mpv_optional_command(
            fake, 'script-message', 'x'))
        self.assertLessEqual(optional['timeout'], 5)

    def test_locate_bool_id_and_non_dict_sibling(self):
        episodes = [{'item_id': '1', 'basename': 'a.mkv', 'index': 1},
                    {'item_id': '2', 'basename': 'b.mkv', 'index': 2}]
        # Bool id is "no id", not conclusive absence.
        self.assertEqual(locate_current_index(
            episodes, {'item_id': True, 'basename': 'b.mkv'}), 1)
        self.assertEqual(locate_current_index(
            episodes, {'item_id': [], 'basename': 'b.mkv',
                       'main_ep_info': 'x'}), 1)
        # Malformed entry may be the playing ep: no weak mis-mark.
        self.assertIsNone(locate_current_index(
            [42, {'basename': 'b.mkv', 'index': 1}],
            {'basename': 'b.mkv', 'index': 1}))

    def test_intro_start_validation(self):
        parse = players_module._parse_intro_start
        self.assertEqual(parse(90), 90.0)
        self.assertEqual(parse('90.5'), 90.5)
        for bad in (True, False, b'42', '4_2', '90_000', 999999999.9,
                    float('inf'), float('nan'), 0, -5, None, [90]):
            self.assertIsNone(parse(bad), bad)

    def test_init_misconfig_warning_threshold(self):
        for timeout, bound, warns in ((20, 14, True), (12, 6, True),
                                      (28.1, 14, True), (29, 14, False),
                                      (12, 5.5, False)):
            with self.subTest(timeout=timeout, bound=bound):
                with mock.patch.object(players_module, 'logger') as log:
                    result = init_player_instance(
                        lambda: 'ok', timeout=timeout,
                        attempt_budget=bound)
                self.assertEqual(result, 'ok')
                warned = any('attempt_budget' in str(c)
                             for c in log.error.call_args_list)
                self.assertEqual(warned, warns)


class SeventhReviewIpcTest(unittest.TestCase):
    def _unix(self, raw):
        sock = UnixSocket.__new__(UnixSocket)
        sock.socket = raw
        sock._quit_gate = ipc_module._QuitGate()
        sock.quit_callback = mock.Mock()
        return sock

    def test_send_base_exception_desyncs_and_quits_both_platforms(self):
        for error in (KeyboardInterrupt(), SystemExit()):
            raw = mock.Mock()
            raw.sendall = mock.Mock(side_effect=error)
            sock = self._unix(raw)
            with self.assertRaises(type(error)):
                sock.send({'command': ['quit']}, timeout=1)
            self.assertIsNone(sock.socket)
            raw.close.assert_called()
            sock.quit_callback.assert_called_once_with()

            pipe = mock.Mock()
            pipe.send_bytes = mock.Mock(side_effect=error)
            wsock = WindowsSocket.__new__(WindowsSocket)
            wsock.socket = pipe
            wsock._quit_gate = ipc_module._QuitGate()
            wsock.quit_callback = mock.Mock()
            with self.assertRaises(type(error)):
                wsock.send({'command': ['quit']})
            self.assertIsNone(wsock.socket)
            pipe.close.assert_called()
            wsock.quit_callback.assert_called_once_with()

    def test_timeout_inf_nan_huge_do_not_destroy_connection(self):
        raw = mock.Mock()
        sock = self._unix(raw)
        sock.send({'command': ['quit']}, timeout=float('inf'))
        raw.settimeout.assert_not_called()  # indefinite, like None
        sock.send({'command': ['quit']}, timeout=1e100)
        self.assertLessEqual(raw.settimeout.call_args_list[0].args[0], 1e9)
        with self.assertRaises(ValueError):
            sock.send({'command': ['quit']}, timeout=float('nan'))
        self.assertIs(sock.socket, raw)  # healthy connection intact
        sock.quit_callback.assert_not_called()

        pipe = mock.Mock()
        wsock = WindowsSocket.__new__(WindowsSocket)
        wsock.socket = pipe
        wsock._quit_gate = ipc_module._QuitGate()
        wsock.quit_callback = mock.Mock()
        wsock.send({'command': ['quit']}, timeout=float('inf'))
        with self.assertRaises(ValueError):
            wsock.send({'command': ['quit']}, timeout=float('nan'))
        self.assertIs(wsock.socket, pipe)

    def test_unix_async_dispatch_does_not_stall_sender(self):
        raw = mock.Mock()
        raw.sendall = mock.Mock(side_effect=OSError('broken'))
        sock = self._unix(raw)
        started, release, finished = (threading.Event() for _ in range(3))

        def quit_callback():
            started.set()
            release.wait(5)
            finished.set()

        sock.quit_callback = quit_callback
        try:
            with self.assertRaises(OSError):
                sock.send({'command': ['quit']}, timeout=1)
            self.assertTrue(started.wait(2))
            self.assertFalse(finished.is_set())
            self.assertTrue(sock._quit_gate.quit_claimed)
        finally:
            release.set()
        self.assertTrue(finished.wait(2))

    def test_thread_start_failure_delivers_quit_synchronously(self):
        raw = mock.Mock()
        raw.sendall = mock.Mock(side_effect=OSError('pipe broken'))
        sock = self._unix(raw)
        real_thread = threading.Thread

        class FailingThread(real_thread):
            def start(self):
                raise RuntimeError("can't start new thread")

        with mock.patch.object(ipc_module.threading, 'Thread',
                               FailingThread):
            with self.assertRaisesRegex(OSError, 'pipe broken'):
                sock.send({'command': ['quit']}, timeout=1)
        sock.quit_callback.assert_called_once_with()
        self.assertIsNone(sock.socket)

    def test_terminate_waits_for_async_quit_delivery(self):
        mpv = MPV.__new__(MPV)
        mpv._state_lock = threading.Lock()
        mpv._terminated = False
        mpv._cleanup_done = threading.Event()
        mpv._cleanup_done.set()
        mpv._cleanup_thread = None
        gate = ipc_module._QuitGate()
        inter = mock.Mock()
        inter.socket._quit_gate = gate
        mpv.mpv_process = None
        mpv.mpv_inter = inter
        mpv.event_handler = mock.Mock()
        order = []

        def deliver():
            time.sleep(0.2)
            order.append('quit_callback')

        owner = mock.Mock()
        owner.quit_callback = deliver
        owner._quit_gate = gate
        owner._quit_claimed_callback = None
        self.assertTrue(ipc_module._notify_quit(owner, async_dispatch=True))
        mpv.terminate(join=True)
        order.append('terminate returned')
        self.assertEqual(order, ['quit_callback', 'terminate returned'])

    def test_concurrent_terminate_waits_for_cleanup(self):
        mpv = MPV.__new__(MPV)
        mpv._state_lock = threading.Lock()
        mpv._terminated = False
        mpv._cleanup_done = threading.Event()
        mpv._cleanup_done.set()
        mpv._cleanup_thread = None
        release = threading.Event()
        inter = mock.Mock()
        inter.socket = None
        inter.stop = mock.Mock(side_effect=lambda join: release.wait(5))
        mpv.mpv_process = None
        mpv.mpv_inter = inter
        mpv.event_handler = None
        first = threading.Thread(target=mpv.terminate, daemon=True)
        first.start()
        time.sleep(0.1)
        returned = threading.Event()
        second = threading.Thread(
            target=lambda: (mpv.terminate(join=True), returned.set()),
            daemon=True)
        second.start()
        self.assertFalse(returned.wait(0.3))
        release.set()
        self.assertTrue(returned.wait(5))
        first.join(5)
        second.join(5)

    def test_terminate_base_exception_isolation(self):
        mpv = MPV.__new__(MPV)
        mpv._state_lock = threading.Lock()
        mpv._terminated = False
        mpv._cleanup_done = threading.Event()
        mpv._cleanup_done.set()
        mpv._cleanup_thread = None
        mpv.mpv_process = mock.Mock()
        mpv.mpv_process.stop = mock.Mock(
            side_effect=KeyboardInterrupt('ctrl-c'))
        mpv.mpv_inter = mock.Mock()
        mpv.mpv_inter.socket = None
        mpv.event_handler = mock.Mock()
        process, inter, handler = (mpv.mpv_process, mpv.mpv_inter,
                                   mpv.event_handler)
        with self.assertRaises(KeyboardInterrupt):
            mpv.terminate()
        inter.stop.assert_called_once_with(True)
        handler.stop.assert_called_once_with(True)

    def test_bind_base_exception_and_thread_start_fallback_unobserve(self):
        for error in (KeyboardInterrupt('ctrl-c'), MPVError('rejected')):
            with self.subTest(error=type(error).__name__):
                seen = []

                def command(*args, **_kwargs):
                    seen.append(args[0])
                    if args[0] == 'observe_property':
                        raise error
                    return None

                mpv = MPV.__new__(MPV)
                mpv.property_bindings = {}
                mpv.observer_id = 1
                mpv.observer_lock = threading.Lock()
                mpv.mpv_inter = mock.Mock()
                mpv.mpv_inter._closed = threading.Event()
                mpv.command = command
                real_thread = threading.Thread

                class FailingThread(real_thread):
                    def start(self):
                        raise RuntimeError("can't start new thread")

                with mock.patch.object(ipc_module.threading, 'Thread',
                                       FailingThread):
                    with self.assertRaises(type(error)):
                        mpv.bind_property_observer(
                            'time-pos', lambda *a: None, timeout=0.1)
                # Observe attempted first, unobserve followed (sync
                # fallback), binding gone.
                self.assertEqual(seen, ['observe_property',
                                        'unobserve_property'])
                self.assertEqual(mpv.property_bindings, {})


class EighthReviewRedirectTest(RedirectLoopTest):
    """Round-8: identity-by-elimination in sibling branches."""

    _PD = {f'ep{i}': {'stream_url': f'http://host/ep{i}'}
           for i in range(1, 6)}

    def _apply_pd(self, mpv):
        manager = PrefetchManager.__new__(PrefetchManager)
        manager.playlist_data = dict(self._PD)
        next_ep = {'stream_url': 'http://host/ep2',
                   'mpv_cmd': ['loadfile', 'http://host/ep2', 'append',
                               '-1', {}]}
        result = manager._apply_redirect(
            mpv, {'stream_url': 'http://host/ep1'}, next_ep,
            'http://host/ep2', 'http://cdn/ep2', 'http://host/ep1')
        return result, next_ep

    def _state(self, mpv):
        return [(i['filename'], i.get('id')) for i in mpv.playlist]

    def test_copy_no_id_plus_legit_append_not_consumed(self):
        class NoIdCopy(_RedirectFakeMpv):
            def _handle(self, args):
                if args[0] == 'loadfile':
                    self.playlist.append({'filename': args[1]})
                    self.playlist.append(
                        {'filename': 'http://host/ep4', 'id': 44})
                    return None
                return super()._handle(args)

        mpv = NoIdCopy(self._id_playlist()
                       + [{'filename': 'http://host/ep3', 'id': 3}])
        result, next_ep = self._apply_pd(mpv)
        self.assertEqual(result, 'done')
        self.assertEqual(self._state(mpv), [
            ('http://host/ep1', 1), ('http://cdn/ep2', None),
            ('http://host/ep3', 3), ('http://host/ep4', 44)])
        self.assertEqual(next_ep['mpv_cmd'][1], 'http://cdn/ep2')

    def test_loadfile_timeout_plus_legit_append_retryable(self):
        class TimeoutAppend(_RedirectFakeMpv):
            def command(self, *args, **kwargs):
                if args[0] == 'loadfile':
                    self.commands.append(args)
                    self.playlist.append(
                        {'filename': 'http://host/ep4', 'id': 44})
                    raise TimeoutError('never landed')
                return super().command(*args, **kwargs)

        mpv = TimeoutAppend(self._id_playlist())
        result, next_ep = self._apply_pd(mpv)
        self.assertEqual(result, 'failed')
        self.assertEqual(self._state(mpv), [
            ('http://host/ep1', 1), ('http://host/ep2', 2),
            ('http://host/ep4', 44)])
        self.assertEqual(next_ep['mpv_cmd'][1], 'http://host/ep2')

    def test_unknown_append_during_loadfile_not_consumed(self):
        class UnknownAppend(_RedirectFakeMpv):
            def command(self, *args, **kwargs):
                if args[0] == 'loadfile':
                    self.commands.append(args)
                    self.playlist.append(
                        {'filename': 'http://elsewhere/x', 'id': 44})
                    raise TimeoutError('never landed')
                return super().command(*args, **kwargs)

        mpv = UnknownAppend(self._id_playlist())
        result, _next_ep = self._apply_pd(mpv)
        self.assertNotEqual(result, 'done')
        self.assertEqual(self._state(mpv), [
            ('http://host/ep1', 1), ('http://host/ep2', 2),
            ('http://elsewhere/x', 44)])
        self.assertNotIn('playlist-remove', [c[0] for c in mpv.commands])

    def test_cu_restore_with_legit_duplicate_filename(self):
        playlist = [{'filename': 'http://host/pre', 'id': 90}] \
            + self._id_playlist() + [
                {'filename': 'http://host/ep3', 'id': 3},
                {'filename': 'http://host/ep1', 'id': 9}]
        inserted = []

        def pre_hook(fake, args):
            if args[0] == 'playlist-remove' and not inserted:
                inserted.append(1)
                fake.playlist.insert(
                    0, {'filename': 'http://host/preA', 'id': 191})
                fake.playlist.insert(
                    0, {'filename': 'http://host/preB', 'id': 192})

        mpv = _RedirectFakeMpv(playlist, pre_hook=pre_hook)
        result, next_ep = self._apply_pd(mpv)
        for _ in range(3):
            if '_redirect_pending_remove' not in next_ep:
                break
            manager = PrefetchManager.__new__(PrefetchManager)
            manager.playlist_data = dict(self._PD)
            result = manager._retry_redirect_remove(
                mpv, next_ep, next_ep['_redirect_pending_remove'])
        self.assertEqual(result, 'done')
        self.assertEqual(self._filenames(mpv), [
            'http://host/preB', 'http://host/preA', 'http://host/pre',
            'http://host/ep1', 'http://cdn/ep2',
            'http://host/ep3', 'http://host/ep1'])
        self.assertEqual(mpv.playlist[-1]['id'], 9)
        self.assertEqual(
            self._filenames(mpv).count('http://host/ep1'), 2)

    def test_old_deleted_after_loadfile_keeps_copy(self):
        class DelOld(_RedirectFakeMpv):
            def _handle(self, args):
                result = super()._handle(args)
                if args[0] == 'loadfile':
                    self.playlist = [i for i in self.playlist
                                     if i.get('id') != 2]
                return result

        mpv = DelOld(self._id_playlist()
                     + [{'filename': 'http://host/ep3', 'id': 3}])
        result, next_ep = self._apply_pd(mpv)
        self.assertEqual(result, 'done')
        self.assertEqual(self._filenames(mpv), [
            'http://host/ep1', 'http://cdn/ep2', 'http://host/ep3'])
        self.assertEqual(next_ep['mpv_cmd'][1], 'http://cdn/ep2')

    def test_cu_deleted_or_skip_to_old_cleans_copy(self):
        for mode in ('delete_cu', 'skip_old', 'skip_copy'):
            with self.subTest(mode=mode):
                class Mutate(_RedirectFakeMpv):
                    def _handle(self, args):
                        result = super()._handle(args)
                        if args[0] == 'loadfile':
                            if mode == 'delete_cu':
                                self.playlist = [
                                    i for i in self.playlist
                                    if i.get('id') != 1]
                            else:
                                for i in self.playlist:
                                    i.pop('playing', None)
                                target = (self.playlist[1]
                                          if mode == 'skip_old'
                                          else self.playlist[-1])
                                target['playing'] = True
                        return result

                mpv = Mutate(self._id_playlist()
                             + [{'filename': 'http://host/ep3', 'id': 3}])
                result, _next_ep = self._apply_pd(mpv)
                if mode == 'skip_copy':
                    self.assertEqual(result, 'done')
                    self.assertEqual(self._filenames(mpv), [
                        'http://host/ep1', 'http://host/ep3',
                        'http://cdn/ep2'])
                else:
                    self.assertEqual(result, 'failed_after_load')
                    self.assertNotIn('http://cdn/ep2',
                                     self._filenames(mpv))
                    self.assertIn('http://host/ep2',
                                  self._filenames(mpv))

    def _pending_retry(self, mpv, pending):
        manager = PrefetchManager.__new__(PrefetchManager)
        manager.playlist_data = dict(self._PD)
        next_ep = {'mpv_cmd': ['loadfile', 'http://host/ep2'],
                   '_redirect_pending_remove': pending}
        return manager._retry_redirect_remove(mpv, next_ep, pending), next_ep

    @staticmethod
    def _no_id_pending(tracked_names):
        return {'cu_id': None, 'old_next_id': None, 'copy_id': None,
                'cu_filenames': ('http://host/ep1',),
                'ne_url': 'http://host/ep2',
                'ne_re_url': 'http://cdn/ep2',
                'copy_filename': 'http://cdn/ep2',
                'new_cmd': ['loadfile', 'http://cdn/ep2'],
                'attempts': 0, 'acted': True,
                'tracked': [{'id': None, 'filename': n}
                            for n in tracked_names]}

    def test_no_id_old_gone_legit_same_name_preserved(self):
        mpv = _RedirectFakeMpv([
            {'filename': 'http://host/ep1', 'playing': True},
            {'filename': 'http://cdn/ep2'},
            {'filename': 'http://host/ep2'},
            {'filename': 'http://host/ep3'}])
        pending = self._no_id_pending([
            'http://host/ep1', 'http://host/ep2', 'http://host/ep2',
            'http://host/ep3', 'http://cdn/ep2'])
        result, _ = self._pending_retry(mpv, pending)
        self.assertEqual(result, 'done')
        self.assertEqual(self._filenames(mpv), [
            'http://host/ep1', 'http://cdn/ep2',
            'http://host/ep2', 'http://host/ep3'])

    def test_no_id_legit_same_name_as_copy_restored(self):
        mpv = _RedirectFakeMpv([
            {'filename': 'http://host/ep1', 'playing': True},
            {'filename': 'http://cdn/ep2'},
            {'filename': 'http://host/ep2'},
            {'filename': 'http://host/ep3'}])
        pending = self._no_id_pending([
            'http://host/ep1', 'http://host/ep2', 'http://cdn/ep2',
            'http://host/ep3', 'http://cdn/ep2'])
        result, _ = self._pending_retry(mpv, pending)
        self.assertEqual(result, 'done')
        self.assertEqual(self._filenames(mpv), [
            'http://host/ep1', 'http://cdn/ep2',
            'http://host/ep3', 'http://cdn/ep2'])

    def test_restore_then_copy_gone_repairs_order(self):
        mpv = _RedirectFakeMpv([
            {'filename': 'http://host/ep1', 'playing': True, 'id': 1},
            {'filename': 'http://host/ep2', 'id': 2},
            {'filename': 'http://host/ep4', 'id': 4},
            {'filename': 'http://host/ep3', 'id': 30}])
        pending = {'cu_id': 1, 'old_next_id': 2, 'copy_id': 5,
                   'cu_filenames': ('http://host/ep1',),
                   'ne_url': 'http://host/ep2',
                   'ne_re_url': 'http://cdn/ep2',
                   'copy_filename': 'http://cdn/ep2',
                   'new_cmd': ['loadfile', 'http://cdn/ep2'],
                   'attempts': 0, 'acted': True,
                   'tracked': [
                       {'id': 1, 'filename': 'http://host/ep1'},
                       {'id': 2, 'filename': 'http://host/ep2'},
                       {'id': 30, 'filename': 'http://host/ep3'},
                       {'id': 4, 'filename': 'http://host/ep4'},
                       {'id': 5, 'filename': 'http://cdn/ep2'}]}
        result, _ = self._pending_retry(mpv, pending)
        self.assertEqual(result, 'failed_after_load')
        self.assertEqual(self._state(mpv), [
            ('http://host/ep1', 1), ('http://host/ep2', 2),
            ('http://host/ep3', 30), ('http://host/ep4', 4)])

    def test_restore_does_not_adopt_external_entry(self):
        playlist = [{'filename': 'http://host/pre', 'id': 90}] \
            + self._id_playlist() + [
                {'filename': 'http://host/ep3', 'id': 3},
                {'filename': 'http://host/ep4', 'id': 4}]
        deleted = []

        def pre_hook(fake, args):
            if args[0] == 'playlist-remove' and not deleted:
                deleted.append(1)
                fake.playlist.pop(0)

        class RestoreNoId(_RedirectFakeMpv):
            def _handle(self, args):
                if args[0] == 'loadfile' and (
                        'ep3' in args[1] or 'pre' in args[1]):
                    self.playlist.append({'filename': args[1]})
                    if 'ep3' in args[1]:
                        self.playlist.insert(
                            0, {'filename': 'http://host/preX', 'id': 99})
                    return None
                return super()._handle(args)

        mpv = RestoreNoId(playlist, pre_hook=pre_hook)
        result, _ = self._apply_pd(mpv)
        self.assertEqual(result, 'done')
        self.assertEqual(self._state(mpv)[0], ('http://host/preX', 99))
        self.assertEqual(self._filenames(mpv), [
            'http://host/preX', 'http://host/pre', 'http://host/ep1',
            'http://cdn/ep2', 'http://host/ep3', 'http://host/ep4'])

    def test_malformed_pending_shapes_degrade(self):
        import copy as _copy
        base = {'cu_id': 1, 'old_next_id': 2, 'copy_id': 3,
                'cu_filenames': ('http://host/ep1',),
                'ne_url': 'http://host/ep2',
                'ne_re_url': 'http://cdn/ep2',
                'copy_filename': 'http://cdn/ep2',
                'new_cmd': ['loadfile', 'http://cdn/ep2'],
                'attempts': 0, 'acted': True,
                'tracked': [
                    {'id': 1, 'filename': 'http://host/ep1'},
                    {'id': 2, 'filename': 'http://host/ep2'},
                    {'id': 3, 'filename': 'http://cdn/ep2'}]}
        cases = []
        p = _copy.deepcopy(base); p['tracked'] = [{'filename': []}]
        cases.append(p)
        p = _copy.deepcopy(base); p['_order_seen'] = 'x'
        p['tracked'].append({'id': 4, 'filename': 'http://host/ep3'})
        cases.append(p)
        p = _copy.deepcopy(base); p['_abandoning'] = True
        p['_abandon_tracked'] = {'a': 1}; p['_abandon_baseline'] = 'abc'
        cases.append(p)
        p = _copy.deepcopy(base)
        p['_restoring'] = {'filename': 'http://host/ep3',
                           'before_id_keys': [[1]],
                           'before_counts': 'abc', 'attempts': 'x'}
        cases.append(p)
        p = _copy.deepcopy(base)
        p['_identify'] = {'ne_re_url': 'http://cdn/ep2'}
        cases.append(p)
        p = _copy.deepcopy(base); p['_abandoning'] = True
        p['_abandon_baseline'] = 'abc'
        p['_abandon_tracked'] = [{'id': 1, 'filename': 'http://host/ep1'}]
        cases.append(p)
        for pending in cases:
            with self.subTest(pending=str(pending)[:60]):
                mpv = _RedirectFakeMpv([
                    {'filename': 'http://host/ep1', 'playing': True,
                     'id': 1},
                    {'filename': 'http://host/ep2', 'id': 2},
                    {'filename': 'http://cdn/ep2', 'id': 3}])
                result, _ = self._pending_retry(mpv, pending)
                self.assertIn(result, ('done', 'failed_after_load'))
                self.assertNotIn(
                    'a', [c[1] for c in mpv.commands
                          if c[0] == 'loadfile'])
                self.assertIn('http://host/ep1', self._filenames(mpv))

    def test_pick_strm_source_malformed(self):
        for sources in (None, 'x', [None, 42,
                                     {'Id': 1, 'RunTimeTicks': True}],
                        [{'Id': 1, 'RunTimeTicks': '100'}],
                        [{'Id': 1, 'RunTimeTicks': 0}]):
            self.assertEqual(pick_strm_source(sources, 1), (None, False))
        good = {'Id': 1, 'RunTimeTicks': 100}
        self.assertEqual(pick_strm_source([good], 1), (good, False))

    def test_cu_temporarily_not_playing_defers(self):
        mpv = _RedirectFakeMpv([
            {'filename': 'http://host/ep1', 'id': 1},
            {'filename': 'http://host/ep2', 'id': 2}])
        orig = mpv.command
        gets = []

        def command(*args, **kwargs):
            result = orig(*args, **kwargs)
            if args == ('get_property', 'playlist'):
                gets.append(1)
                if len(gets) == 1:
                    mpv.playlist[0]['playing'] = True
            return result

        mpv.command = command
        _ep, next_ep = self._run_loop(
            mpv, lambda _u, follow_redirect=True: 'http://cdn/ep2',
            passes=3)
        self.assertEqual(self._filenames(mpv),
                         ['http://host/ep1', 'http://cdn/ep2'])
        self.assertEqual(next_ep['mpv_cmd'][1], 'http://cdn/ep2')

    def test_snapshot_timeout_pending_recovers_after_many_passes(self):
        mpv = _RedirectFakeMpv(
            self._id_playlist(), timeout_snapshots={3, 4, 5, 6, 7, 8})
        _ep, next_ep = self._run_loop(
            mpv, lambda _u, follow_redirect=True: 'http://cdn/ep2',
            passes=10)
        self.assertEqual(self._filenames(mpv),
                         ['http://host/ep1', 'http://cdn/ep2'])
        self.assertNotIn('_redirect_pending_remove', next_ep)
        self.assertEqual(
            len([c for c in mpv.commands if c[0] == 'loadfile']), 1)

    def test_large_rotation_pending_completes_with_progress(self):
        entries = self._id_playlist() + [
            {'filename': f'http://host/ep{i}', 'id': i}
            for i in range(50, 2, -1)] + [
            {'filename': 'http://cdn/ep2', 'id': 100}]
        mpv = _RedirectFakeMpv(entries)
        tracked = [{'id': 1, 'filename': 'http://host/ep1'},
                   {'id': 2, 'filename': 'http://host/ep2'}] + [
            {'id': i, 'filename': f'http://host/ep{i}'}
            for i in range(3, 51)] + [
            {'id': 100, 'filename': 'http://cdn/ep2'}]
        pending = {'cu_id': 1, 'old_next_id': 2, 'copy_id': 100,
                   'cu_filenames': ('http://host/ep1',),
                   'ne_url': 'http://host/ep2',
                   'ne_re_url': 'http://cdn/ep2',
                   'copy_filename': 'http://cdn/ep2',
                   'new_cmd': ['loadfile', 'http://cdn/ep2'],
                   'attempts': 0, 'acted': True, 'tracked': tracked}
        manager = PrefetchManager.__new__(PrefetchManager)
        manager.playlist_data = dict(self._PD)
        next_ep = {'mpv_cmd': ['loadfile', 'http://host/ep2'],
                   '_redirect_pending_remove': pending}
        result = None
        for _ in range(10):
            result = manager._retry_redirect_remove(mpv, next_ep, pending)
            if result != 'remove_pending':
                break
        self.assertEqual(result, 'done')
        self.assertEqual(self._filenames(mpv)[:3], [
            'http://host/ep1', 'http://cdn/ep2', 'http://host/ep3'])
        self.assertEqual(self._filenames(mpv)[-1], 'http://host/ep50')
        self.assertEqual(len(mpv.playlist), 50)


class _ScriptedMpv:
    is_iina = False
    is_mpvnet = False

    def __init__(self, script):
        self.script = list(script)
        self.handlers = {}

    def on_event(self, name):
        def deco(fn):
            self.handlers[name] = fn
            return fn
        return deco

    def command(self, *_args, **_kwargs):
        value = self.script.pop(0)
        if isinstance(value, BaseException):
            raise value
        return value

    def is_alive(self):
        return True


class EighthReviewPlayersTest(PlaylistAddTest):
    """Round-8 players.py findings."""

    def test_stop_sec_transient_timeout_and_nan_survive(self):
        script = ['T', 42.0, 'T', TimeoutError('busy'),
                  'T', float('nan'), 'T',
                  'T', 55.0, 'T', BrokenPipeError('dead')]
        with mock.patch.object(players_module.time, 'sleep',
                               lambda _s: None):
            self.assertEqual(
                players_module.stop_sec_mpv(_ScriptedMpv(script)), 55)

    def test_stop_sec_title_race_discards_sample(self):
        script = ['A', 99.0, 'B', 'B', 3.0, 'B', BrokenPipeError()]
        with mock.patch.object(players_module.time, 'sleep',
                               lambda _s: None):
            self.assertEqual(
                players_module.stop_sec_mpv(_ScriptedMpv(script)), 3)

    def test_stop_sec_bind_failure_degrades(self):
        class BadBind(_ScriptedMpv):
            def on_event(self, _name):
                raise RuntimeError('bind fail')

        with mock.patch.object(players_module.time, 'sleep',
                               lambda _s: None):
            self.assertEqual(players_module.stop_sec_mpv(
                BadBind(['T', 7.0, 'T', BrokenPipeError()])), 7)

    def test_chapters_handler_timeout_and_none_title_guarded(self):
        mpv = _ScriptedMpv(['T', 10.0, 'T', BrokenPipeError()])
        with mock.patch.object(players_module.time, 'sleep',
                               lambda _s: None):
            players_module.stop_sec_mpv(mpv, stop_sec_only=False)
        handler = mpv.handlers['file-loaded']
        mpv.script = [5.0, None]
        handler({})
        mpv.script = [TimeoutError('duration')]
        handler({})

    def test_locate_ambiguous_identity_uses_discriminators(self):
        eps = [{'item_id': '100', 'basename': 'ep.1080.mkv',
                'file_path': '/a/ep.1080.mkv'},
               {'item_id': '100', 'basename': 'ep.720.mkv',
                'file_path': '/b/ep.720.mkv'}]
        self.assertEqual(locate_current_index(
            eps, {'item_id': '100', 'basename': 'ep.720.mkv'}), 1)
        eps = [{'item_id': '100', 'basename': 'ep.mkv',
                'file_path': '/1080/ep.mkv'},
               {'item_id': '100', 'basename': 'ep.mkv',
                'file_path': '/720/ep.mkv'}]
        self.assertEqual(locate_current_index(
            eps, {'item_id': '100', 'basename': 'ep.mkv',
                  'file_path': 'D:/x/720/ep.mkv'}), 1)
        self.assertIsNone(locate_current_index(
            eps, {'item_id': '100', 'basename': 'ep.mkv'}))
        eps = [{'media_source_id': 's', 'basename': 'a.mkv'},
               {'media_source_id': 's', 'basename': 'b.mkv'}]
        self.assertEqual(locate_current_index(
            eps, {'media_source_id': 's', 'basename': 'b.mkv'}), 1)

    def test_malformed_numerics(self):
        self.assertIsNone(players_module.identity_key(float('nan')))
        self.assertEqual(players_module.identity_key('nan'), ('str', 'nan'))
        self.assertIsNone(players_module.identity_key(float('inf')))
        self.assertIsNone(players_module._parse_intro_start(10 ** 10000))
        self.assertEqual(players_module._normalize_limit(float('inf')), 10)
        with self.assertRaises(ValueError):
            init_player_instance(lambda: 1, timeout=float('nan'))
        with self.assertRaises(TypeError):
            init_player_instance(lambda: 1, timeout='5')

    def test_generator_keyboard_interrupt_keeps_yielded(self):
        def gen():
            yield {'a': 1}
            raise KeyboardInterrupt

        self.assertEqual(
            players_module._materialize_episodes(gen()), [{'a': 1}])

        def empty_gen():
            raise KeyboardInterrupt
            yield

        with self.assertRaises(KeyboardInterrupt):
            players_module._materialize_episodes(empty_gen())

    def _ep(self, i, base):
        return {'item_id': str(i), 'media_source_id': f's{i}',
                'basename': base, 'media_title': base,
                'media_path': f'/media/{base}',
                'file_path': f'/media/{base}', 'sub_file': None,
                'fake_name': base, 'intro_end': None}

    _DATA = {'item_id': '1', 'media_source_id': 's1',
             'basename': 'ep1.mkv', 'file_path': '/media/ep1.mkv',
             'media_path': '/media/ep1.mkv', 'mount_disk_mode': False,
             'sub_file': '', 'gui_without_confirm': None}

    def test_command_list_error_assumes_new_loadfile(self):
        for cmdlist, expect_insert in [
                (MPVError('nope'), True), ('junk', True),
                ([{'name': 'quit', 'args': []}], True),
                (None, False),
                ([{'name': 'loadfile', 'args': [{'name': 'url'}]}], False)]:
            with self.subTest(cmdlist=repr(cmdlist)):
                mpv = _FakeMpv()
                orig = mpv.command

                def command(*args, **kwargs):
                    if args == ('get_property', 'command-list'):
                        mpv.commands.append(args)
                        if isinstance(cmdlist, BaseException):
                            raise cmdlist
                        return cmdlist
                    return orig(*args, **kwargs)

                mpv.command = command
                eps = [self._ep(0, 'ep0.mkv'), self._ep(1, 'ep1.mkv'),
                       self._ep(2, 'ep2.mkv')]
                playlist_add_mpv(mpv, dict(self._DATA), eps_data=eps)
                self.assertTrue(mpv.done.wait(2))
                inserts = [c for c in mpv.commands
                           if c[0] == 'loadfile' and 'insert-at' in c]
                self.assertEqual(bool(inserts), expect_insert)

    def test_thread_start_failure_sync_fallback(self):
        real_thread = threading.Thread

        class FailStart(real_thread):
            def start(self):
                raise RuntimeError("can't start")

        mpv = _FakeMpv()
        eps = [self._ep(1, 'ep1.mkv'), self._ep(2, 'ep2.mkv')]
        with mock.patch.object(players_module.threading, 'Thread',
                               FailStart):
            result = playlist_add_mpv(mpv, dict(self._DATA), eps_data=eps)
        self.assertTrue(result)
        self.assertTrue(mpv.done.is_set())
        self.assertTrue(all(e.get('_mpv_cmd_final') for e in eps))
        self.assertIn('/media/ep2.mkv',
                      [c[1] for c in mpv.commands if c[0] == 'loadfile'])

    def test_inner_thread_start_failure_sync_fallback(self):
        real_thread = threading.Thread
        count = [0]

        class FailThird(real_thread):
            def start(self):
                count[0] += 1
                if count[0] == 3:
                    raise RuntimeError("can't start pre")
                return super().start()

        mpv = _FakeMpv()
        eps = [self._ep(0, 'ep0.mkv'), self._ep(1, 'ep1.mkv'),
               self._ep(2, 'ep2.mkv')]
        with mock.patch.object(players_module.threading, 'Thread',
                               FailThird):
            result = playlist_add_mpv(mpv, dict(self._DATA), eps_data=eps)
        self.assertTrue(result)
        self.assertTrue(mpv.done.wait(3))
        wait_mpv_cmd_final(self, eps)
        self.assertEqual(
            sorted(c[1] for c in mpv.commands if c[0] == 'loadfile'),
            ['/media/ep0.mkv', '/media/ep2.mkv'])

    def test_sibling_players_empty_and_duplicate_basename(self):
        eps = [
            {'item_id': '1', 'media_source_id': 'a', 'basename': 'ep.mkv',
             'media_path': '/1080/ep.mkv', 'file_path': '/1080/ep.mkv'},
            {'item_id': '1', 'media_source_id': 'b', 'basename': 'ep.mkv',
             'media_path': '/720/ep.mkv', 'file_path': '/720/ep.mkv'},
            {'item_id': '2', 'media_source_id': 'c', 'basename': 'ep2.mkv',
             'media_path': '/720/ep2.mkv', 'file_path': '/720/ep2.mkv'}]
        data = {'item_id': '1', 'media_source_id': 'a',
                'basename': 'ep.mkv', 'file_path': '/1080/ep.mkv',
                'media_path': '/1080/ep.mkv', 'mount_disk_mode': True}

        class FakeVlc:
            exe = 'vlc'

            def __init__(self):
                self.added = []

            def playlist_add(self, path):
                self.added.append(path)

        vlc = FakeVlc()
        with mock.patch.object(players_module, 'list_episodes',
                               side_effect=AssertionError('refetch')):
            pd = players_module.playlist_add_vlc(vlc, data, eps_data=eps)
            self.assertEqual(len(vlc.added), 2)
            self.assertNotIn('ep.mkv', pd)
            self.assertEqual(len(pd), 3)
            self.assertEqual(players_module.playlist_add_vlc(
                vlc, data, eps_data=[]), {})
            self.assertEqual(players_module.playlist_add_mpc(
                'mpc.exe', {'mount_disk_mode': False, 'basename': 'x'},
                eps_data=[]), {})
            self.assertEqual(
                players_module.playlist_add_dandan({}, eps_data=[]), {})
            self.assertEqual(players_module.playlist_add_pot(
                123, 'pot.exe', {'mount_disk_mode': True},
                eps_data=[]), {})
        with mock.patch.object(players_module.subprocess, 'run') as run:
            pd = players_module.playlist_add_mpc(
                'mpc.exe', dict(data, mount_disk_mode=False),
                eps_data=[dict(e) for e in eps])
            self.assertEqual([c.args[0][2] for c in run.call_args_list],
                             ['/720/ep.mkv', '/720/ep2.mkv'])
            self.assertNotIn('ep.mkv', pd)
        pd = players_module.playlist_add_dandan({}, eps_data=[
            {'size': 100, 'file_path': '/a/x'},
            {'size': 100, 'file_path': '/b/x'}, {'size': 200}])
        self.assertNotIn(100, pd)
        self.assertIn(200, pd)
        self.assertEqual(len(pd), 3)

    def test_mpv_start_activate_and_bind_failure_keeps_handle(self):
        class FakeMpv:
            def command(self, *_a, **_k):
                return None

            def on_event(self, _name):
                raise RuntimeError('bind fail')

        fake = FakeMpv()
        data = {'intro_start': 10, 'intro_end': 90,
                'sub_inner_idx': None, 'main_ep_info': None}
        with mock.patch.object(players_module.subprocess, 'Popen',
                               return_value=mock.Mock(pid=123)), \
                mock.patch.object(players_module, 'activate_window_by_pid',
                                  side_effect=RuntimeError('activate')), \
                mock.patch.object(players_module, 'init_player_instance',
                                  return_value=fake):
            result = players_module.mpv_player_start(
                ['mpv', 'http://x/ep.mkv'], media_title='T', data=data)
        self.assertEqual(result, {'mpv': fake})
        self.assertFalse(fake.is_iina)
        self.assertFalse(fake.is_mpvnet)

    def test_init_probe_base_exception_terminates_once(self):
        for error in (KeyboardInterrupt, SystemExit):
            with self.subTest(error=error.__name__):
                mpv = mock.Mock()
                mpv.is_alive = mock.Mock(return_value=True)
                mpv.command = mock.Mock(side_effect=error)
                with mock.patch.object(players_module, 'MPV',
                                       return_value=mpv):
                    with self.assertRaises(error):
                        players_module._init_mpv_checked()
                self.assertEqual(mpv.terminate.call_count, 1)


class EighthReviewIpcTest(unittest.TestCase):
    """Round-8 python_mpv_jsonipc.py findings."""

    def test_timeout_type_edges(self):
        for bad, exc in [('5', TypeError), ('inf', TypeError),
                         (float('nan'), ValueError), (True, ValueError)]:
            with self.assertRaises(exc):
                ipc_module._normalize_timeout(bad)
        self.assertEqual(ipc_module._normalize_timeout(10 ** 400), 1e9)
        self.assertIsNone(ipc_module._normalize_timeout(float('inf')))
        mpv = MPV.__new__(MPV)
        mpv.mpv_inter = None
        with self.assertRaises(ValueError):
            mpv.command('quit', timeout=float('nan'))
        with self.assertRaises(TypeError):
            mpv.command('quit', timeout='5')

    def test_direct_send_expired_timeout_sends_nothing(self):
        raw = mock.Mock()
        sock = UnixSocket.__new__(UnixSocket)
        sock.socket = raw
        sock._quit_gate = ipc_module._QuitGate()
        sock.quit_callback = mock.Mock()
        with self.assertRaises(TimeoutError):
            sock.send({'command': ['quit']}, timeout=0)
        self.assertEqual(raw.sendall.call_count, 0)
        self.assertIs(sock.socket, raw)
        pipe = mock.Mock()
        wsock = WindowsSocket.__new__(WindowsSocket)
        wsock.socket = pipe
        wsock._quit_gate = ipc_module._QuitGate()
        wsock.quit_callback = mock.Mock()
        with self.assertRaises(TimeoutError):
            wsock.send({'command': ['quit']}, timeout=float('-inf'))
        self.assertEqual(pipe.send_bytes.call_count, 0)
        self.assertIs(wsock.socket, pipe)

    def test_notify_quit_thread_constructor_failure(self):
        owner = mock.Mock()
        owner.quit_callback = mock.Mock()
        owner._quit_gate = ipc_module._QuitGate()
        owner._quit_claimed_callback = None

        class BadCtor:
            def __init__(self, *_a, **_k):
                raise RuntimeError('no thread')

        with mock.patch.object(ipc_module.threading, 'Thread', BadCtor):
            ok = ipc_module._notify_quit(owner, async_dispatch=True)
        self.assertTrue(ok)
        self.assertEqual(owner.quit_callback.call_count, 1)
        self.assertTrue(owner._quit_gate._delivery_done.is_set())

    def test_event_handler_survives_callback_base_exception(self):
        handler = ipc_module.EventHandler()
        handler.start()
        done = threading.Event()
        handler.put_task(lambda: (_ for _ in ()).throw(SystemExit('x')))
        handler.put_task(done.set)
        try:
            self.assertTrue(done.wait(2))
            self.assertTrue(handler.is_alive())
        finally:
            handler.stop()
            handler.join(2)
        self.assertFalse(handler.is_alive())

    def test_unbind_bad_timeout_pops_and_bind_zero_sends_nothing(self):
        mpv = MPV.__new__(MPV)
        mpv.property_bindings = {7: lambda *_a: None}
        mpv.mpv_inter = mock.Mock()
        with self.assertRaises(ValueError):
            mpv.unbind_property_observer(7, timeout=float('nan'))
        self.assertEqual(mpv.property_bindings, {})
        mpv.observer_id = 1
        mpv.observer_lock = threading.Lock()
        mpv.command = mock.Mock(
            side_effect=AssertionError('should not send'))
        with self.assertRaises(TimeoutError):
            mpv.bind_property_observer(
                'time-pos', lambda *_a: None, timeout=0)
        self.assertEqual(mpv.property_bindings, {})
        self.assertEqual(mpv.command.call_count, 0)

    def test_terminate_join_waits_for_claimed_quit_delivery(self):
        mpv = MPV.__new__(MPV)
        mpv._state_lock = threading.Lock()
        mpv._terminated = True
        mpv._cleanup_done = threading.Event()
        mpv._cleanup_done.set()
        mpv._cleanup_thread = None
        mpv.mpv_process = None
        mpv.mpv_inter = None
        mpv.event_handler = None
        gate = ipc_module._QuitGate()
        mpv._quit_gate = gate
        started = threading.Event()
        release = threading.Event()
        owner = mock.Mock()

        def user_cb():
            started.set()
            release.wait(5)

        owner.quit_callback = user_cb
        owner._quit_gate = gate
        owner._quit_claimed_callback = None
        delivery = threading.Thread(
            target=lambda: ipc_module._notify_quit(
                owner, async_dispatch=False), daemon=True)
        delivery.start()
        self.assertTrue(started.wait(2))
        term_done = threading.Event()
        terminator = threading.Thread(
            target=lambda: (mpv.terminate(join=True), term_done.set()),
            daemon=True)
        terminator.start()
        self.assertFalse(term_done.wait(0.4))
        release.set()
        self.assertTrue(term_done.wait(3))

    def test_keyboard_interrupt_in_reply_wait_leaks_nothing(self):
        inter = MPVInter.__new__(MPVInter)
        inter.command_id = 1
        inter.rid_lock = threading.Lock()
        inter.socket_lock = threading.Lock()
        inter.cid_lock = threading.Lock()
        inter.cid_result = {}
        inter.cid_wait = {}
        inter._closed = threading.Event()
        inter.socket = mock.Mock()
        real_event = threading.Event

        class KIEvent(real_event):
            def wait(self, timeout=None):
                raise KeyboardInterrupt

        with mock.patch.object(threading, 'Event', KIEvent):
            with self.assertRaises(KeyboardInterrupt):
                inter.command('get_property', 'x', timeout=5)
        self.assertEqual(inter.cid_wait, {})
        self.assertEqual(inter.cid_result, {})

    def test_duplicate_reply_first_wins(self):
        inter = MPVInter.__new__(MPVInter)
        inter.cid_lock = threading.Lock()
        inter.cid_wait = {1: threading.Event()}
        inter.cid_result = {}
        inter.event_callback(
            {'request_id': 1, 'error': 'success', 'data': 'first'})
        inter.event_callback(
            {'request_id': 1, 'error': 'success', 'data': 'second'})
        self.assertEqual(inter.cid_result[1]['data'], 'first')

    def test_unix_socket_connect_base_exception_closes(self):
        raw = mock.Mock()
        raw.connect = mock.Mock(side_effect=KeyboardInterrupt)
        with mock.patch.object(ipc_module.socket, 'socket',
                               return_value=raw):
            with self.assertRaises(KeyboardInterrupt):
                UnixSocket('/tmp/nope')
        self.assertTrue(raw.close.called)

    def test_mpv_process_keyboard_interrupt_terminates(self):
        proc = mock.Mock()
        proc.poll = mock.Mock()
        proc.returncode = None
        with mock.patch.object(ipc_module.subprocess, 'Popen',
                               return_value=proc), \
                mock.patch.object(ipc_module.time, 'sleep',
                                  side_effect=KeyboardInterrupt), \
                mock.patch.object(ipc_module.os.path, 'exists',
                                  return_value=False):
            with self.assertRaises(KeyboardInterrupt):
                ipc_module.MPVProcess('/tmp/x.sock')
        self.assertTrue(proc.terminate.called)

    def test_unix_stop_close_error_contract(self):
        for err, should_raise in [(KeyboardInterrupt(), True),
                                  (OSError('x'), False)]:
            with self.subTest(err=type(err).__name__):
                raw = mock.Mock()
                raw.close = mock.Mock(side_effect=err)
                raw.shutdown = mock.Mock()
                sock = UnixSocket.__new__(UnixSocket)
                sock.socket = raw
                sock._quit_gate = ipc_module._QuitGate()
                sock.quit_callback = None
                threading.Thread.__init__(sock, daemon=True)
                if should_raise:
                    with self.assertRaises(KeyboardInterrupt):
                        sock.stop(join=False)
                else:
                    sock.stop(join=False)


if __name__ == '__main__':
    unittest.main()
