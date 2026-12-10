import os
import sys
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from utils.players import init_player_instance, locate_current_index  # noqa: E402


def episode(item_id, basename, index=None, path=''):
    return {'item_id': item_id, 'basename': basename, 'index': index,
            'file_path': path, 'media_source_id': f'src-{item_id}'}


class LocateCurrentTest(unittest.TestCase):
    def test_item_id_wins_when_multi_version_basename_differs(self):
        episodes = [episode('100', 'S01E01.VCB.mkv', 1),
                    episode('101', 'S01E02.VCB.mkv', 2),
                    episode('102', 'S01E03.VCB.mkv', 3)]
        current = episode('101', 'S01E02.Baha.mkv', 2)
        self.assertEqual(locate_current_index(episodes, current), 1)

    def test_basename_fallback(self):
        episodes = [{'basename': 'a.mkv'}, {'basename': 'b.mkv'}]
        current = {'basename': 'b.mkv'}
        self.assertEqual(locate_current_index(episodes, current), 1)

    def test_missing_current_defaults_to_first(self):
        episodes = [episode('1', 'a.mkv'), episode('2', 'b.mkv')]
        current = episode('9', 'z.mkv', index=9)
        self.assertEqual(locate_current_index(episodes, current), 0)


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


if __name__ == '__main__':
    unittest.main()
