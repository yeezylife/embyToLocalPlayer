import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from utils.version_filter import (  # noqa: E402
    build_episode_template_regex,
    filter_by_raw_name,
    shortest_episode,
    version_filter,
    version_prefer_for_playlist,
)


def episode(ep_id, index, path, parent=1):
    return {
        'Id': ep_id,
        'ParentIndexNumber': parent,
        'IndexNumber': index,
        'Path': path,
        'MediaSources': [{'Id': f'src-{ep_id}', 'Path': path}],
    }


class ShortestEpisodeTest(unittest.TestCase):
    def test_raw_derivations_collapse_to_shortest(self):
        eps = [episode('a', 1, '/m/S01E01 - VCB.mkv'),
               episode('b', 1, '/m/S01E01.mkv')]
        chosen, is_raw = shortest_episode(eps)
        self.assertEqual(chosen['Id'], 'b')
        self.assertTrue(is_raw)

    def test_unrelated_names_are_not_derivations(self):
        eps = [episode('a', 1, '/m/Apple.mkv'),
               episode('b', 1, '/m/Banana.mkv')]
        chosen, is_raw = shortest_episode(eps)
        self.assertEqual(chosen['Id'], 'a')
        self.assertFalse(is_raw)

    def test_filter_stops_at_first_unclean_episode(self):
        eps = [episode('a1', 1, '/m/S01E01.mkv'),
               episode('a2', 1, '/m/S01E01 - VCB.mkv'),
               episode('b1', 2, '/m/Apple.mkv'),
               episode('b2', 2, '/m/Banana.mkv')]
        self.assertEqual([e['Id'] for e in filter_by_raw_name(eps)], ['a1'])


class VersionFilterTest(unittest.TestCase):
    def test_single_version_season_passes_through(self):
        eps = [episode('a', 1, '/m/S01E01.mkv'),
               episode('b', 2, '/m/S01E02.mkv')]
        self.assertEqual(version_filter(eps, '/m/S01E01.mkv'), eps)

    def test_template_collapses_without_configured_regex(self):
        # The played file carries a release suffix; the plain sibling should
        # not stay in the playlist. No version_filter regex is configured.
        eps = [episode('a1', 1, '/m/Show S01E01 - 1080p.mkv'),
               episode('a2', 1, '/m/Show S01E01 - 720p.mkv'),
               episode('b1', 2, '/m/Show S01E02 - 1080p.mkv'),
               episode('b2', 2, '/m/Show S01E02 - 720p.mkv')]
        result = version_filter(eps, '/m/Show S01E01 - 1080p.mkv')
        self.assertEqual([e['Id'] for e in result], ['a1', 'b1'])

    def test_official_rule_selects_one_per_episode(self):
        eps = [episode('a1', 1, '/m/Show S01E01 - 1080p.mkv'),
               episode('a2', 1, '/m/Show S01E01 - 720p.mkv'),
               episode('b1', 2, '/m/Show S01E02 - 1080p.mkv'),
               episode('b2', 2, '/m/Show S01E02 - 720p.mkv')]
        result = version_filter(eps, '/m/Show S01E01 - 1080p.mkv',
                                version_filter_re='1080p|720p')
        self.assertEqual([e['Id'] for e in result], ['a1', 'b1'])

    def test_missing_current_episode_returns_input(self):
        eps = [episode('a1', 1, '/m/S01E01.mkv'),
               episode('a2', 1, '/m/S01E01.alt.mkv')]
        self.assertEqual(version_filter(eps, '/m/other.mkv'), eps)

    def test_sequence_guard_does_not_raise_when_current_not_in_subset(self):
        # rule only matches the *other* version, so the played file is absent
        # from the filtered set; this used to raise ValueError.
        eps = [episode('a1', 1, '/m/Show S01E01 - 1080p.mkv'),
               episode('a2', 1, '/m/Show S01E01 - 720p.mkv'),
               episode('b1', 2, '/m/Show S01E02 - 1080p.mkv'),
               episode('b2', 2, '/m/Show S01E02 - 720p.mkv')]
        result = version_filter(eps, '/m/Show S01E01 - 720p.mkv',
                                version_filter_re='1080p')
        self.assertTrue(result)

    def test_paths_with_mixed_separators_match(self):
        eps = [episode('a1', 1, 'C:\\Media\\S01E01.mkv'),
               episode('a2', 1, 'C:\\Media\\S01E01.alt.mkv')]
        result = version_filter(eps, 'C:/Media/S01E01.alt.mkv')
        self.assertEqual([e['Id'] for e in result], ['a2'])

    def test_partial_template_without_prefer_does_not_drop_episodes(self):
        # E03 has an extra suffix and cannot match the template derived from
        # E02. Dropping it silently is worse than keeping one entry for it,
        # but the episodes the template did match must stay collapsed.
        eps = [episode('01a', 1, '/m/Show S01E01 - 1080p.mkv'),
               episode('01b', 1, '/m/Show S01E01 - 720p.mkv'),
               episode('02', 2, '/m/Show S01E02 - 1080p.mkv'),
               episode('03', 3, '/m/Show S01E03 - 1080p extra.mkv'),
               episode('04', 4, '/m/Show S01E04 - 1080p.mkv')]
        result = version_filter(eps, '/m/Show S01E02 - 1080p.mkv',
                                version_filter_re='',
                                version_prefer=(), version_prefer_enabled=False)
        self.assertEqual([e['Id'] for e in result], ['01a', '02', '03', '04'])

    def test_string_episode_index_does_not_raise(self):
        self.assertIsNotNone(build_episode_template_regex('Show - 05.mkv', '05'))
        self.assertIsNone(build_episode_template_regex('Show - 05.mkv', 'not-a-number'))


class PreferTest(unittest.TestCase):
    def test_current_key_beats_success_map(self):
        eps = [episode('open', 1, '/m/S02E06.Open.strm', parent=2),
               episode('tg', 1, '/m/S02E06.TG.strm', parent=2)]
        keys = ['2-6', '2-6']
        success = {'2-6': eps[0]}
        result = version_prefer_for_playlist(
            keys, eps, success, '2-6', '/m/S02E06.TG.strm', ['open'], True)
        self.assertEqual([e['Id'] for e in result], ['tg'])

    def test_filter_success_wins_for_other_keys(self):
        eps = [episode('vcb', 2, '/m/S01E02.VCB.mkv'),
               episode('baha', 2, '/m/S01E02.Baha.mkv')]
        result = version_prefer_for_playlist(
            ['1-2', '1-2'], eps, {'1-2': eps[1]}, '1-1',
            '/m/S01E01.x.mkv', ['vcb'], True)
        self.assertEqual([e['Id'] for e in result], ['baha'])

    def test_disabled_returns_none(self):
        self.assertIsNone(version_prefer_for_playlist([], [], None, '', '', [], False))


if __name__ == '__main__':
    unittest.main()
