import os
import re
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from utils.version_filter import (  # noqa: E402
    build_episode_template_regex,
    filter_by_raw_name,
    find_current,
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


class RegressionTest(unittest.TestCase):
    """Cases from the 2026-12-10 code review."""

    def ids(self, result):
        return [e['Id'] for e in result]

    def test_equal_count_does_not_duplicate_or_drop_episodes(self):
        # Two 1080 versions of E01, no 1080 for E02: the token pass matches
        # 4 files for 4 episodes, but they are not one per episode.
        eps = [episode('1a', 1, '/m/E01.1080.mkv'),
               episode('1b', 1, '/m/E01.1080.alt.mkv'),
               episode('2', 2, '/m/E02.720.mkv'),
               episode('3a', 3, '/m/E03.1080.mkv'),
               episode('3b', 3, '/m/E03.720.mkv'),
               episode('4', 4, '/m/E04.1080.mkv')]
        result = version_filter(eps, '/m/E01.1080.mkv',
                                version_filter_re='1080|720',
                                version_prefer=['720'])
        self.assertEqual(self.ids(result), ['1a', '2', '3a', '4'])

    def test_merge_fills_gap_episode_from_prefer(self):
        # The filter sequence stops at E02 (no 1080 version); prefer must
        # fill it instead of the splice dropping it.
        eps = [episode('1', 1, '/m/E01.1080.mkv'),
               episode('1b', 1, '/m/E01.720.mkv'),
               episode('2', 2, '/m/E02.720.mkv'),
               episode('3', 3, '/m/E03.1080.mkv'),
               episode('3b', 3, '/m/E03.720.mkv'),
               episode('4', 4, '/m/E04.1080.mkv'),
               episode('4b', 4, '/m/E04.720.mkv'),
               episode('5a', 5, '/m/E05.1080.mkv'),
               episode('5b', 5, '/m/E05.1080.alt.mkv')]
        result = version_filter(eps, '/m/E01.1080.mkv',
                                version_filter_re='1080',
                                version_prefer=['720', '1080'])
        self.assertEqual(self.ids(result), ['1', '2', '3', '4', '5a'])

    def test_raw_partial_does_not_truncate_playlist(self):
        # E03 is not a raw derivation; the raw selection for E01/E02 must
        # be completed, not returned as the whole playlist.
        eps = [episode('1a', 1, '/m/S01E01.mkv'),
               episode('1b', 1, '/m/S01E01 - VCB.mkv'),
               episode('2a', 2, '/m/S01E02.mkv'),
               episode('2b', 2, '/m/S01E02 - VCB.mkv'),
               episode('3a', 3, '/m/Apple.mkv'),
               episode('3b', 3, '/m/Banana.mkv'),
               episode('4', 4, '/m/S01E04.mkv')]
        result = version_filter(eps, '/m/S01E01.mkv',
                                version_prefer=(), version_prefer_enabled=False)
        self.assertEqual(self.ids(result), ['1a', '2a', '3a', '4'])

    def test_partial_fill_keeps_playing_version(self):
        # The raw pass stops at E02, before the playing episode; filling
        # the gaps must not replace it with its sibling version.
        eps = [episode('1', 1, '/m/Alpha.mkv'),
               episode('2a', 2, '/m/Apple.mkv'),
               episode('2b', 2, '/m/Banana.mkv'),
               episode('3b', 3, '/m/Gamma - VCB.mkv'),
               episode('3a', 3, '/m/Gamma.mkv'),
               episode('4a', 4, '/m/Delta.mkv'),
               episode('4b', 4, '/m/Delta - VCB.mkv')]
        result = version_filter(eps, '/m/Gamma.mkv',
                                version_prefer=(), version_prefer_enabled=False)
        self.assertEqual(self.ids(result), ['1', '2a', '3a', '4a'])

    def test_ambiguous_token_hit_does_not_override_prefer(self):
        # Both versions contain 1080; only version_prefer can decide, and
        # the ambiguous token hit must not pre-empt it with the first file.
        eps = [episode('1', 1, '/m/S01E01.aaa1080vcb.mkv'),
               episode('2b', 2, '/m/S01E02.baha1080.mkv'),
               episode('2v', 2, '/m/S01E02.vcb1080.mkv'),
               episode('3b', 3, '/m/S01E03.baha1080.mkv'),
               episode('3v', 3, '/m/S01E03.vcb1080.mkv')]
        result = version_filter(eps, '/m/S01E01.aaa1080vcb.mkv',
                                version_filter_re='1080',
                                version_prefer=['vcb'])
        self.assertEqual(self.ids(result), ['1', '2v', '3v'])

    def test_s0_special_keeps_interleaved_position(self):
        eps = [episode('1a', 1, '/m/Show S01E01 - 1080p.mkv'),
               episode('1b', 1, '/m/Show S01E01 - 720p.mkv'),
               episode('s0', 1, '/m/Show S00E01.mkv', parent=0),
               episode('2a', 2, '/m/Show S01E02 - 1080p.mkv'),
               episode('2b', 2, '/m/Show S01E02 - 720p.mkv')]
        result = version_filter(eps, '/m/Show S01E01 - 1080p.mkv')
        self.assertEqual(self.ids(result), ['1a', 's0', '2a'])

    def test_nonadjacent_versions_collapse_by_key(self):
        eps = [episode('1a', 1, '/m/S01E01.mkv'),
               episode('2', 2, '/m/S01E02.mkv'),
               episode('1b', 1, '/m/S01E01.alt.mkv')]
        result = version_filter(eps, '/m/S01E01.alt.mkv')
        self.assertEqual(self.ids(result), ['1b', '2'])

    def test_unnumbered_special_does_not_block_filtering(self):
        special = episode('sp', None, '/m/Special.mkv', parent=None)
        eps = [episode('1a', 1, '/m/Show S01E01 - 1080p.mkv'),
               episode('1b', 1, '/m/Show S01E01 - 720p.mkv'),
               special,
               episode('2a', 2, '/m/Show S01E02 - 1080p.mkv'),
               episode('2b', 2, '/m/Show S01E02 - 720p.mkv')]
        result = version_filter(eps, '/m/Show S01E01 - 1080p.mkv')
        self.assertEqual(self.ids(result), ['1a', 'sp', '2a'])

    def test_invalid_regex_behaves_like_unconfigured(self):
        eps = [episode('1a', 1, '/m/Show S01E01 - 1080p.mkv'),
               episode('1b', 1, '/m/Show S01E01 - 720p.mkv'),
               episode('2a', 2, '/m/Show S01E02 - 1080p.mkv'),
               episode('2b', 2, '/m/Show S01E02 - 720p.mkv'),
               episode('3', 3, '/m/Other.mkv')]
        result = version_filter(eps, '/m/Show S01E01 - 1080p.mkv',
                                version_filter_re='[invalid',
                                version_prefer=(), version_prefer_enabled=False)
        self.assertEqual(self.ids(result), ['1a', '2a', '3'])

    def test_find_current_prefers_unique_media_source_id(self):
        eps = [episode('a', 1, '/m/S01E01.mkv'),
               episode('b', 1, '/m/S01E01.mkv')]
        self.assertEqual(find_current(eps, '/m/S01E01.mkv', 'src-b')['Id'], 'b')

    def test_prefer_keeps_playing_version_when_path_translated(self):
        eps = [episode('1a', 1, '/m/one-1080.mkv'),
               episode('1b', 1, '/m/one-720.mkv'),
               episode('2a', 2, '/m/two-1080.mkv'),
               episode('2b', 2, '/m/two-720.mkv')]
        result = version_filter(eps, '/converted/one-720.mkv',
                                media_source_id='src-1b',
                                version_prefer=['1080'])
        self.assertEqual(self.ids(result), ['1b', '2a'])

    def test_template_ignores_word_internal_digits(self):
        pattern = build_episode_template_regex('The100 S01E01', 1)
        self.assertIsNotNone(re.fullmatch(pattern, 'The100 S01E02', re.I))
        self.assertIsNone(re.fullmatch(pattern, 'The999 S01E02', re.I))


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

    def test_greedy_rule_matches_within_one_name(self):
        eps = [episode('a', 2, '/m/S01E02.720.mkv'),
               episode('b', 2, '/m/S01E02.remux.mkv')]
        result = version_prefer_for_playlist(
            ['1-2', '1-2'], eps, None, '1-1', '/m/S01E01.x.mkv',
            ['.*remux'], True)
        self.assertEqual([e['Id'] for e in result], ['b'])

    def test_disabled_returns_none(self):
        self.assertIsNone(version_prefer_for_playlist([], [], None, '', '', [], False))


if __name__ == '__main__':
    unittest.main()
