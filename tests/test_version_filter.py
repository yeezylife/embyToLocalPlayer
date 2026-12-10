import os
import re
import sys
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from utils.version_filter import (  # noqa: E402
    build_episode_template_regex,
    episode_key,
    extract_filter_tokens,
    filter_by_raw_name,
    find_current,
    id_key,
    is_dangerous_regex,
    normalize_id,
    paths_equal,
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
        # The configured token is absent from the played file, so the
        # template derived from it selects the 720p versions.
        self.assertEqual([e['Id'] for e in result], ['a2', 'b2'])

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



class SecondReviewRegressionTest(unittest.TestCase):
    """Cases from the second (adversarial) review of f6de150."""

    def ids(self, result):
        return [e['Id'] for e in result]

    # -- 1. unnumbered specials -------------------------------------------
    def test_playing_unnumbered_special_still_collapses_numbered(self):
        eps = [episode('1a', 1, '/m/Show S01E01 - 1080p.mkv'),
               episode('1b', 1, '/m/Show S01E01 - 720p.mkv'),
               episode('sp', None, '/m/Special.mkv', parent=None),
               episode('2a', 2, '/m/Show S01E02 - 1080p.mkv'),
               episode('2b', 2, '/m/Show S01E02 - 720p.mkv')]
        result = version_filter(eps, '/m/Special.mkv',
                                version_prefer=(), version_prefer_enabled=False)
        self.assertEqual(self.ids(result), ['1a', 'sp', '2a'])

    def test_playing_special_prefer_applies_to_every_numbered_key(self):
        # No template can be derived from the special; version_prefer is
        # explicit config and must not be biased by an anchor episode.
        eps = [episode('1a', 1, '/m/Apple.mkv'),
               episode('1b', 1, '/m/Banana.mkv'),
               episode('sp', None, '/m/Special.mkv', parent=None),
               episode('2a', 2, '/m/Cat.mkv'),
               episode('2b', 2, '/m/Dog.mkv')]
        result = version_filter(eps, '/m/Special.mkv',
                                version_prefer=['banana', 'dog'])
        self.assertEqual(self.ids(result), ['1b', 'sp', '2b'])

    def test_empty_string_index_specials_are_not_folded_together(self):
        eps = [episode('1a', 1, '/m/Show S01E01 - 1080p.mkv'),
               episode('1b', 1, '/m/Show S01E01 - 720p.mkv'),
               episode('sp1', '', '/m/SP1.mkv', parent=''),
               episode('sp2', '', '/m/SP2.mkv', parent=''),
               episode('2a', 2, '/m/Show S01E02 - 1080p.mkv'),
               episode('2b', 2, '/m/Show S01E02 - 720p.mkv')]
        result = version_filter(eps, '/m/SP1.mkv',
                                version_prefer=(), version_prefer_enabled=False)
        self.assertEqual(self.ids(result), ['1a', 'sp1', 'sp2', '2a'])

    # -- 2. user token outranks filename heuristics ------------------------
    def _token_vs_template_eps(self):
        return [episode('1t', 1, '/m/tmpl/Show S01E01 - 1080p.mkv'),
                episode('1k', 1, '/vcb/Other S01E01 - 1080p.mkv'),
                episode('2t', 2, '/m/tmpl/Show S01E02 - 1080p.mkv'),
                episode('2x', 2, '/m/Show S01E02 - 720p.mkv'),
                episode('3a', 3, '/vcb/Show S01E03 - 1080p.mkv'),
                episode('4k', 4, '/vcb/Other S01E04 - 1080p.mkv'),
                episode('4x', 4, '/m/Other S01E04 - 720p.mkv')]

    def test_unambiguous_token_beats_template_partial(self):
        # Template matches 1t/2t/3a; the configured token uniquely matches
        # 1k/3a/4k.  Explicit user config wins for E01, the template still
        # fills E02, and prefer does not override either.
        result = version_filter(self._token_vs_template_eps(),
                                '/vcb/Show S01E03 - 1080p.mkv',
                                version_filter_re='vcb',
                                version_prefer=['720'])
        self.assertEqual(self.ids(result), ['1k', '2t', '3a', '4k'])

    def test_unambiguous_token_beats_template_partial_without_prefer(self):
        result = version_filter(self._token_vs_template_eps(),
                                '/vcb/Show S01E03 - 1080p.mkv',
                                version_filter_re='vcb',
                                version_prefer=(), version_prefer_enabled=False)
        self.assertEqual(self.ids(result), ['1k', '2t', '3a', '4k'])

    # -- 3. find_current identity rules ------------------------------------
    def test_find_current_explicit_id_beats_conflicting_path(self):
        # The media source id names the version actually playing; file_path
        # may still point at the default version (strm multi-version), so
        # an explicit id hit must not be overridden by the path.
        eps = [episode('a', 1, '/m/S01E01.mkv'),
               episode('b', 2, '/m/S01E02.mkv')]
        self.assertEqual(find_current(eps, '/m/S01E02.mkv', 'src-a')['Id'], 'a')

    def test_find_current_id_disambiguates_shared_path(self):
        eps = [episode('a', 1, '/m/S01E01.mkv'),
               episode('b', 1, '/m/S01E01.mkv')]
        self.assertEqual(find_current(eps, '/m/S01E01.mkv', 'src-b')['Id'], 'b')

    def test_find_current_id_fallback_when_path_translated(self):
        eps = [episode('a', 1, '/m/S01E01.mkv'),
               episode('b', 2, '/m/S01E02.mkv')]
        self.assertEqual(
            find_current(eps, '/converted/S01E02.mkv', 'src-b')['Id'], 'b')

    def test_find_current_empty_path_never_matches(self):
        eps = [episode('x', 1, ''), episode('y', 2, '/m/S01E02.mkv')]
        self.assertIsNone(find_current(eps, '', ''))
        self.assertEqual(find_current(eps, '', 'src-y')['Id'], 'y')
        self.assertFalse(paths_equal('', ''))
        self.assertFalse(paths_equal('/m/a.mkv', ''))

    # -- 5. configured-filter fallback completes the season ----------------
    def _unrelated_eps(self):
        return [episode('1a', 1, '/m/Apple.mkv'),
                episode('1b', 1, '/m/Banana.mkv'),
                episode('2a', 2, '/m/Cat.mkv'),
                episode('2b', 2, '/m/Dog.mkv')]

    def test_configured_filter_no_hit_fills_whole_season(self):
        result = version_filter(self._unrelated_eps(), '/m/Apple.mkv',
                                version_filter_re='vcb',
                                version_prefer=(), version_prefer_enabled=False)
        self.assertEqual(self.ids(result), ['1a', '2a'])

    def test_configured_filter_no_hit_with_special_same_semantics(self):
        eps = self._unrelated_eps()
        eps.insert(2, episode('sp', None, '/m/Special.mkv', parent=None))
        result = version_filter(eps, '/m/Apple.mkv',
                                version_filter_re='vcb',
                                version_prefer=(), version_prefer_enabled=False)
        self.assertEqual(self.ids(result), ['1a', 'sp', '2a'])

    def test_unconfigured_no_heuristic_with_special_leaves_duplicates(self):
        # Reconstruction must not collapse the untouched numbered list to
        # first sources (that would swap the playing version for E01).
        eps = [episode('2a', 2, '/m/Cat.mkv'),
               episode('1b', 1, '/m/Banana.mkv'),
               episode('sp', None, '/m/Special.mkv', parent=None),
               episode('1a', 1, '/m/Apple.mkv'),
               episode('2b', 2, '/m/Dog.mkv')]
        result = version_filter(eps, '/m/Apple.mkv',
                                version_prefer=(), version_prefer_enabled=False)
        self.assertEqual(self.ids(result), ['2a', '1b', 'sp', '1a', '2b'])

    def test_unconfigured_no_heuristic_leaves_duplicates(self):
        # Deliberate contrast with the configured case: with no filter, no
        # prefer and no heuristic hit, do not arbitrarily pick versions.
        result = version_filter(self._unrelated_eps(), '/m/Apple.mkv',
                                version_prefer=(), version_prefer_enabled=False)
        self.assertEqual(self.ids(result), ['1a', '1b', '2a', '2b'])

    # -- 6. episode marker matrix ------------------------------------------
    def test_episode_marker_matrix(self):
        def matches(name, index, candidate):
            pattern = build_episode_template_regex(name, index)
            return pattern is not None and \
                re.fullmatch(pattern, candidate, re.I) is not None

        # Glued CamelCase marker.
        self.assertTrue(matches('ShowE01-1080p', 1, 'ShowE02-1080p'))
        self.assertFalse(matches('ShowE01-1080p', 1, 'ShowE02-720p'))
        self.assertTrue(matches('ShowEP01', 1, 'ShowEP02'))
        # Word-internal digits are not markers.
        self.assertIsNone(build_episode_template_regex('The100', 100))
        self.assertTrue(matches('The100 S01E01', 1, 'The100 S01E02'))
        self.assertFalse(matches('The100 S01E01', 1, 'The999 S01E02'))
        self.assertTrue(matches('The100E01', 1, 'The100E02'))
        self.assertFalse(matches('The100E01', 1, 'The999E02'))
        # Conventional forms keep working.
        self.assertTrue(matches('Show S01E01', 1, 'Show S01E02'))
        self.assertTrue(matches('ShowS01E01', 1, 'ShowS01E02'))
        self.assertTrue(matches('Show E01', 1, 'Show E02'))
        self.assertTrue(matches('Show EP01', 1, 'Show EP02'))
        self.assertTrue(matches('Show E100', 100, 'Show E101'))
        # Documented trade-offs: lowercase glued and 3-digit glued markers
        # are indistinguishable from word-internal digits.
        self.assertIsNone(build_episode_template_regex('showe01-1080p', 1))
        self.assertIsNone(build_episode_template_regex('ShowE100-1080p', 100))

    def test_glued_marker_collapses_versions(self):
        eps = [episode('1a', 1, '/m/ShowE01-1080p.mkv'),
               episode('1b', 1, '/m/ShowE01-720p.mkv'),
               episode('2a', 2, '/m/ShowE02-1080p.mkv'),
               episode('2b', 2, '/m/ShowE02-720p.mkv')]
        result = version_filter(eps, '/m/ShowE01-1080p.mkv',
                                version_prefer=(), version_prefer_enabled=False)
        self.assertEqual(self.ids(result), ['1a', '2a'])

    # -- 7. full passes never swap the playing version ---------------------
    def test_token_full_keeps_playing_version(self):
        eps = [episode('1cur', 1, '/m/S01E01.720.mkv'),
               episode('1sib', 1, '/vcb/S01E01.1080.mkv'),
               episode('2a', 2, '/vcb/S01E02.1080.mkv'),
               episode('2b', 2, '/m/S01E02.720.mkv')]
        result = version_filter(eps, '/vcb/S01E01.720.mkv',
                                media_source_id='src-1cur',
                                version_filter_re='vcb|1080',
                                version_prefer=(), version_prefer_enabled=False)
        self.assertEqual(self.ids(result), ['1cur', '2a'])

    def test_builtin_full_keeps_playing_version(self):
        eps = [episode('1cur', 1, '/m/renamed.mkv'),
               episode('1sib', 1, '/m/Show S01E01 - 1080p.mkv'),
               episode('2a', 2, '/m/Other S01E02 - 1080p.mkv'),
               episode('2b', 2, '/m/Other S01E02 - 720p.mkv')]
        result = version_filter(eps, '/converted/Show S01E01 - 1080p.mkv',
                                media_source_id='src-1cur',
                                version_filter_re='zzz',
                                version_prefer=(), version_prefer_enabled=False)
        self.assertEqual(self.ids(result), ['1cur', '2a'])

    # -- 9. dangerous user regexes -----------------------------------------
    def test_dangerous_regex_detection_matrix(self):
        for pattern in (r'(a+)+$', r'(a*)*', r'(.*)+', r'([a-z]+)*$',
                        r'(a|aa)+$', r'(a|a)*', r'((a+))+', r'(a{2,})+',
                        r'(?P<x>a+)+',
                        # Ambiguous alternation must propagate through
                        # nesting, optional atoms and decoded escapes.
                        r'((a|aa))+$', r'(?:(a|aa))+$', r'((a|aa)b)+',
                        r'(a?b|b)+$', r'(a?|b)+', r'(\x61|aa)+$',
                        r'(\141|aa)+$', r'([a]|aa)+'):
            self.assertTrue(is_dangerous_regex(pattern), pattern)
        for pattern in (r'(?:abc)+', r'(vcb|baha)+', r'(vcb|vba)+',
                        r'1080|720', r'a+', r'(a+)?', r'\(a\+\)\+',
                        r'[(+)]+', r'.*remux', r'(?i:vcb|baha)+', '',
                        r'((vcb|baha))+', r'(?:1080p|720p)+',
                        r'(\x76cb|baha)+',
                        # An optional atom anchored by disjoint
                        # neighbours cannot repartition across
                        # iterations (eighth review).
                        r'(1080p?|720p)+', r'(a?b|c)+',
                        r'vcb|baha', r'1080p|720p', r'remux'):
            self.assertFalse(is_dangerous_regex(pattern), pattern)

    def test_dangerous_filter_regex_behaves_like_unconfigured(self):
        self.assertIsNone(extract_filter_tokens(r'(a+)+$', 'a' * 40 + 'b'))
        eps = [episode('1a', 1, '/m/Show S01E01 - 1080p.mkv'),
               episode('1b', 1, '/m/Show S01E01 - 720p.mkv'),
               episode('2a', 2, '/m/Show S01E02 - 1080p.mkv'),
               episode('2b', 2, '/m/Show S01E02 - 720p.mkv')]
        result = version_filter(eps, '/m/Show S01E01 - 1080p.mkv',
                                version_filter_re=r'(a+)+$',
                                version_prefer=(), version_prefer_enabled=False)
        self.assertEqual(self.ids(result), ['1a', '2a'])

    def test_dangerous_prefer_rule_skipped_other_rules_apply(self):
        eps = [episode('a', 2, '/m/S01E02.720.mkv'),
               episode('b', 2, '/m/S01E02.remux.mkv')]
        result = version_prefer_for_playlist(
            ['1-2', '1-2'], eps, None, '1-1', '/m/S01E01.x.mkv',
            [r'(a+)+$', 'remux'], True)
        self.assertEqual(self.ids(result), ['b'])

    # -- 10. episode_key normalization -------------------------------------
    def test_episode_key_normalization(self):
        def key(parent, index):
            return episode_key({'ParentIndexNumber': parent,
                                'IndexNumber': index})

        self.assertEqual(key(1, 1), '1-1')
        self.assertEqual(key('01', ' 2 '), '1-2')
        self.assertEqual(key(0, 1), '0-1')
        self.assertEqual(key(1, 1.0), '1-1')
        self.assertEqual(key(1, 1.5), '1-1.5')
        self.assertNotEqual(key(1, 1.5), key(1, 1))
        self.assertEqual(key(1, '1_0'), '1-1_0')
        self.assertNotEqual(key(1, '1_0'), key(1, 10))
        self.assertIsNone(key(True, 1))
        self.assertIsNone(key(1, True))
        self.assertIsNone(key(1, ''))
        self.assertIsNone(key('', 1))
        self.assertIsNone(key(1, None))
        self.assertIsNone(key(None, 1))
        self.assertIsNone(key(1, float('nan')))


class ThirdReviewRegressionTest(unittest.TestCase):
    """Cases from the review of b0343ac."""

    def ids(self, result):
        return [e['Id'] for e in result]

    def _unrelated_with_special(self):
        return [episode('1a', 1, '/m/Apple.mkv'),
                episode('1b', 1, '/m/Banana.mkv'),
                episode('sp', None, '/m/Special.mkv', parent=None),
                episode('2a', 2, '/m/Cat.mkv'),
                episode('2b', 2, '/m/Dog.mkv')]

    def test_playing_special_no_signal_leaves_duplicates(self):
        # No config, no prefer, no heuristic hit: like the numbered path,
        # the list is left untouched rather than arbitrarily collapsed.
        result = version_filter(self._unrelated_with_special(),
                                '/m/Special.mkv',
                                version_prefer=(), version_prefer_enabled=False)
        self.assertEqual(self.ids(result), ['1a', '1b', 'sp', '2a', '2b'])

    def test_playing_special_dangerous_rules_behave_like_unconfigured(self):
        result = version_filter(self._unrelated_with_special(),
                                '/m/Special.mkv',
                                version_filter_re=r'((a|aa))+$',
                                version_prefer=[r'(a?b|b)+$'])
        self.assertEqual(self.ids(result), ['1a', '1b', 'sp', '2a', '2b'])

    def test_playing_special_heuristic_beats_prefer(self):
        # Same priority as numbered playback: filename heuristics rank
        # above version_prefer even when a special is playing.
        eps = [episode('1a', 1, '/m/Show S01E01 - 1080p.mkv'),
               episode('1b', 1, '/m/Show S01E01 - 720p.mkv'),
               episode('sp', None, '/m/Special.mkv', parent=None),
               episode('2a', 2, '/m/Show S01E02 - 1080p.mkv'),
               episode('2b', 2, '/m/Show S01E02 - 720p.mkv')]
        result = version_filter(eps, '/m/Special.mkv',
                                version_prefer=['720'])
        self.assertEqual(self.ids(result), ['1a', 'sp', '2a'])

    def test_prefer_only_dangerous_or_invalid_rules_returns_none(self):
        eps = [episode('a', 2, '/m/S01E02.720.mkv'),
               episode('b', 2, '/m/S01E02.remux.mkv')]
        for rules in ([r'(a+)+$'], ['[invalid'], [r'((a|aa))+$', '[bad']):
            self.assertIsNone(version_prefer_for_playlist(
                ['1-2', '1-2'], eps, None, '1-1', '/m/S01E01.x.mkv',
                rules, True), rules)

    def test_episode_key_huge_numbers_do_not_raise(self):
        huge = '9' * 5000
        self.assertEqual(
            episode_key({'ParentIndexNumber': 1, 'IndexNumber': huge}),
            f'1-{huge}')
        self.assertEqual(
            episode_key({'ParentIndexNumber': '0001',
                         'IndexNumber': '0' * 100 + '2'}),
            '1-2')
        self.assertIsNotNone(episode_key(
            {'ParentIndexNumber': 10 ** 5000, 'IndexNumber': 1}))
        # Template building with a huge index must not raise either.
        build_episode_template_regex('Show - 05', huge)
        build_episode_template_regex('Show - 05', 10 ** 5000)


class FourthReviewRegressionTest(unittest.TestCase):
    """Cases from the fourth review of 7adcc06."""

    def ids(self, result):
        return [e['Id'] for e in result]

    # -- H1: {,n} quantifiers ----------------------------------------------
    def test_dangerous_regex_omitted_lower_bound_quantifiers(self):
        for pattern in (r'(a{,})+', r'(a|aa){,}', r'(a|aa){,100}',
                        r'(a{,1}b|b)+', r'(a{,5})+', r'((a|aa)){,}'):
            self.assertTrue(is_dangerous_regex(pattern), pattern)
        # ``{}`` without digits or comma is a literal, not a quantifier.
        for pattern in (r'a{}', r'(a{})+', r'(?:1080p|720p){,1}'):
            self.assertFalse(is_dangerous_regex(pattern), pattern)

    # -- L1/L2: pattern caps, fixed counts, classes, atomic/possessive ----
    def test_dangerous_regex_length_cap_and_deep_nesting(self):
        self.assertTrue(is_dangerous_regex('a' * 3000))
        self.assertTrue(is_dangerous_regex('(' * 3000 + 'a' + ')' * 3000))
        # Deep nesting within the cap: the guard itself is iterative
        # and must judge it deterministically, whatever the stack
        # depth re.compile happens to tolerate on this interpreter.
        deep = '(' * 500 + 'a' + ')' * 500
        self.assertFalse(is_dangerous_regex(deep))
        self.assertTrue(is_dangerous_regex(
            '(' * 500 + 'a+' + ')' * 500 + '+'))
        self.assertIn(extract_filter_tokens(deep, 'aaa'), (None, ['a']))
        eps = [episode('a', 2, '/m/S01E02.720.mkv'),
               episode('b', 2, '/m/S01E02.remux.mkv')]
        result = version_prefer_for_playlist(
            ['1-2', '1-2'], eps, None, '1-1', '/m/S01E01.x.mkv',
            [deep], True)
        self.assertIn(result, (None, [eps[0]]))

    def test_dangerous_regex_safe_shapes_not_rejected(self):
        for pattern in (r'(?:ab{2}c|de)+', r'(?:[0-9]p|720p)+',
                        r'(?:(1080p)|720p)+', r'(?>a|aa)+', r'(a|aa)++',
                        r'(a{2})+', r'(?:\d{4}|720p)+',
                        # Possessive quantifiers commit wherever they
                        # sit, not just on the outer group.
                        r'(a++)+', r'(\d++)+', r'([a]++)+', r'(a++|b)+',
                        r'(?>aa?)+', r'([\d]|a)+'):
            self.assertFalse(is_dangerous_regex(pattern), pattern)
        for pattern in (r'(a{1,2})+', r'([a]|aa)+',
                        '(ſ|ss)+$', '(ς|σσ)+$',
                        # Optional atoms, Unicode folds, class-leading
                        # ']' and verbose mode must not hide ambiguity.
                        r'(aa?)+', r'(a?a)+', r'((a)?a)+', r'(a{,1}a)+',
                        r'(aa??)+', '(ıı|i)+$', '([a-z][a-z]|ı)+$',
                        r'([]a][]a]|])+', r'(\d\d|５)+$', r'(\s\s|\xa0)+$',
                        r'(?x)(a |aa)+', r'(?x: a | aa )+'):
            self.assertTrue(is_dangerous_regex(pattern), pattern)

    # -- M2: id identity ----------------------------------------------------
    def test_find_current_int_source_id_matches_string_query(self):
        eps = [episode('a', 1, '/m/S01E01.mkv'),
               episode('b', 1, '/m/S01E01 - 720p.mkv')]
        eps[0]['MediaSources'][0]['Id'] = 123
        eps[1]['MediaSources'][0]['Id'] = 456
        # Path points at the default version; the id names the alternate.
        self.assertEqual(
            find_current(eps, '/m/S01E01.mkv', '456')['Id'], 'b')
        self.assertEqual(
            find_current(eps, '/converted.mkv', 123)['Id'], 'a')

    def test_find_current_source_without_id_uses_item_id(self):
        eps = [episode('a', 1, '/m/S01E01.mkv'),
               episode('b', 1, '/m/S01E01 - 720p.mkv')]
        del eps[0]['MediaSources'][0]['Id']
        self.assertEqual(
            find_current(eps, '/converted.mkv', 'a')['Id'], 'a')

    def test_find_current_shared_id_without_path_match_is_ambiguous(self):
        eps = [episode('a', 1, '/m/S01E01.mkv'),
               episode('b', 2, '/m/S01E02.mkv')]
        eps[1]['MediaSources'][0]['Id'] = eps[0]['MediaSources'][0]['Id']
        shared = eps[0]['MediaSources'][0]['Id']
        self.assertIsNone(find_current(eps, '/converted.mkv', shared))
        # The path still disambiguates a shared id.
        self.assertEqual(
            find_current(eps, '/m/S01E02.mkv', shared)['Id'], 'b')

    # -- M3: malformed paths -------------------------------------------------
    def test_non_string_path_does_not_raise(self):
        eps = [episode('1a', 1, '/m/Show S01E01 - 1080p.mkv'),
               episode('1b', 1, None),
               episode('2a', 2, '/m/Show S01E02 - 1080p.mkv'),
               episode('2b', 2, 12345)]
        eps[1]['MediaSources'][0]['Path'] = None
        eps[3]['MediaSources'][0]['Path'] = 12345
        result = version_filter(eps, '/m/Show S01E01 - 1080p.mkv',
                                version_filter_re='1080p',
                                version_prefer=['720'])
        self.assertEqual(self.ids(result), ['1a', '2a'])

    # -- M7: specials priority / anchor --------------------------------------
    def test_playing_special_builtin_beats_prefer_like_numbered(self):
        # With an S0 entry in front (the common interleaved shape):
        # builtin must still beat prefer for the numbered episodes,
        # exactly as when a numbered episode is playing.
        eps = [episode('s0', 1, '/m/SP - 720p.mkv', parent=0),
               episode('1a', 1, '/m/Apple - 1080p.mkv'),
               episode('1b', 1, '/m/Banana - 720p.mkv'),
               episode('sp', None, '/m/Special.mkv', parent=None),
               episode('2a', 2, '/m/Cat - 1080p.mkv'),
               episode('2b', 2, '/m/Dog - 720p.mkv')]
        special = version_filter(eps, '/m/Special.mkv',
                                 version_filter_re='zzz',
                                 version_prefer=['720'])
        numbered = version_filter(eps, '/m/Apple - 1080p.mkv',
                                  version_filter_re='zzz',
                                  version_prefer=['720'])
        self.assertEqual(self.ids(special), ['s0', '1a', 'sp', '2a'])
        self.assertEqual(self.ids(numbered), ['s0', '1a', 'sp', '2a'])

    def test_playing_special_anchor_skips_s0(self):
        eps = [episode('s0', 1, '/m/SP - 720p.mkv', parent=0),
               episode('1a', 1, '/m/Show S01E01 - 1080p.mkv'),
               episode('1b', 1, '/m/Show S01E01 - 720p.mkv'),
               episode('sp', None, '/m/Special.mkv', parent=None),
               episode('2a', 2, '/m/Show S01E02 - 1080p.mkv'),
               episode('2b', 2, '/m/Show S01E02 - 720p.mkv')]
        result = version_filter(eps, '/m/Special.mkv',
                                version_prefer=['720'])
        self.assertEqual(self.ids(result), ['s0', '1a', 'sp', '2a'])

    # -- L3/L4: raw master and empty prefer rules ----------------------------
    def test_pathless_version_is_not_raw_master(self):
        eps = [episode('a', 1, '/m/S01E01.mkv'),
               episode('b', 1, ''),
               episode('c', 1, '/m/S01E01 - VCB.mkv')]
        chosen, is_raw = shortest_episode(eps)
        self.assertEqual(chosen['Id'], 'a')
        self.assertTrue(is_raw)
        chosen, is_raw = shortest_episode([episode('x', 1, '')])
        self.assertFalse(is_raw)

    def test_empty_prefer_rules_do_not_collapse(self):
        eps = [episode('a', 2, '/m/S01E02.720.mkv'),
               episode('b', 2, '/m/S01E02.remux.mkv')]
        for rules in ([''], ['|'], ['a*'], ['(?:)']):
            self.assertIsNone(version_prefer_for_playlist(
                ['1-2', '1-2'], eps, None, '1-1', '/m/S01E01.x.mkv',
                rules, True), rules)
        # A trailing empty alternative is salvaged, not a free hit.
        result = version_prefer_for_playlist(
            ['1-2', '1-2'], eps, None, '1-1', '/m/S01E01.x.mkv',
            ['remux|'], True)
        self.assertEqual(self.ids(result), ['b'])


class FifthReviewRegressionTest(unittest.TestCase):
    """Cases from the fifth review of eb68cb1."""

    def ids(self, result):
        return [e['Id'] for e in result]

    # -- H1/H2: optional atoms and fold/verbose bypasses -------------------
    def test_optional_atom_in_quantified_group_is_dangerous(self):
        for pattern in (r'(aa?)+$', r'(a?a)+$', r'((a)?a)+$',
                        r'(a{,1}a)+$', r'(aa??)+$', r'((aa?))+$'):
            self.assertTrue(is_dangerous_regex(pattern), pattern)
        # Common safe rules stay allowed.  An optional atom anchored
        # by disjoint neighbours (ab?c) and an optional atomic group
        # (which commits) cannot repartition across iterations
        # (eighth review).
        for pattern in (r'(720p|1080p)+', r'(?:1080p|720p)+',
                        r'(a{2})+', r'(?:ab{2}c|de)+', r'1080p?',
                        r'(?:1080p|720p){,1}', r'(ab?c)+',
                        r'((?>a)?a)+'):
            self.assertFalse(is_dangerous_regex(pattern), pattern)

    def test_verbose_mode_cannot_hide_ambiguity(self):
        for pattern in (r'(?x)(a |aa)+$', r'(?x: a | aa )+$',
                        '(?x)(a # comment\n|aa)+$',
                        r'(?x)(aa ?)+$'):
            self.assertTrue(is_dangerous_regex(pattern), pattern)
        # Escaped space / class space stay literal in verbose mode.
        self.assertFalse(is_dangerous_regex(r'(?x)(a\ b|c d)+'))

    # -- H3: the guard itself must stay fast --------------------------------
    def test_dangerous_regex_guard_is_not_quadratic(self):
        patterns = [
            r'(\d{4}' + 'a' * 124 + r'|\d{4}' + 'a' * 124 + ')',
            r'(\d{4}|\d{4})' * 100,
            r'([a-z]{4}|' + 'b' * 200 + ')+',
            '(' + 'a' * 1000 + '|' + 'a' * 1000 + ')+',
        ]
        for pattern in patterns:
            start = time.perf_counter()
            is_dangerous_regex(pattern)
            self.assertLess(time.perf_counter() - start, 0.5, pattern[:40])

    # -- M3: id wire form vs comparison key ---------------------------------
    def test_id_key_canonicalizes_but_wire_form_is_preserved(self):
        self.assertEqual(normalize_id('0123'), '0123')
        self.assertEqual(normalize_id('+123'), '+123')
        self.assertEqual(normalize_id(10 ** 30), '1' + '0' * 30)
        self.assertEqual(id_key(123), id_key('0123'))
        self.assertEqual(id_key(123), id_key('+123'))
        self.assertEqual(id_key(10 ** 30), id_key('1' + '0' * 30))
        self.assertEqual(id_key(10 ** 5000), '1' + '0' * 5000)
        # GUID spellings compare equal; opaque ids stay case-sensitive.
        guid = '01234567-89ab-cdef-0123-456789abcdef'
        self.assertEqual(id_key(guid.upper()), id_key(guid.replace('-', '')))
        self.assertNotEqual(id_key('AbC'), id_key('aBc'))
        self.assertIsNone(id_key(None))
        self.assertIsNone(id_key(True))
        self.assertIsNone(id_key(['x']))

    def test_find_current_zero_padded_source_id(self):
        eps = [episode('a', 1, '/m/S01E01.mkv'),
               episode('b', 1, '/m/S01E01 - 720p.mkv')]
        eps[0]['MediaSources'][0]['Id'] = '0111'
        eps[1]['MediaSources'][0]['Id'] = '0222'
        self.assertEqual(
            find_current(eps, '/converted.mkv', '222')['Id'], 'b')
        self.assertEqual(
            find_current(eps, '/converted.mkv', 111)['Id'], 'a')

    def test_episode_key_huge_int_str_float_agree(self):
        def key(parent, index):
            return episode_key({'ParentIndexNumber': parent,
                                'IndexNumber': index})
        self.assertEqual(key(1, 10 ** 30), key(1, '1' + '0' * 30))
        self.assertEqual(key(1, 10 ** 5000), key(1, '1' + '0' * 5000))
        self.assertEqual(key(1, float(10 ** 30)),
                         key(1, int(float(10 ** 30))))
        self.assertEqual(key('0001', '+02'), '1-2')

    # -- M6: malformed season/episode values --------------------------------
    def test_episode_key_non_scalar_is_unnumbered(self):
        self.assertIsNone(episode_key(
            {'ParentIndexNumber': [10 ** 5000], 'IndexNumber': 1}))
        self.assertIsNone(episode_key(
            {'ParentIndexNumber': 1, 'IndexNumber': {'x': 1}}))
        self.assertIsNone(episode_key(None))
        self.assertIsNone(episode_key('junk'))

    def test_version_filter_tolerates_non_dict_episodes(self):
        eps = [None,
               episode('1a', 1, '/m/Show S01E01 - 1080p.mkv'),
               episode('1b', 1, '/m/Show S01E01 - 720p.mkv'),
               episode('2a', 2, '/m/Show S01E02 - 1080p.mkv'),
               episode('2b', 2, '/m/Show S01E02 - 720p.mkv')]
        result = version_filter(eps, '/m/Show S01E01 - 1080p.mkv',
                                version_prefer=['720'])
        self.assertEqual([e['Id'] if e else None for e in result],
                         [None, '1a', '2a'])
        self.assertEqual(version_filter([None, None], '/m/x.mkv'),
                         [None, None])

    # -- prefer rule semantics ----------------------------------------------
    def test_prefer_universal_rules_do_not_collapse(self):
        eps = [episode('a', 2, '/m/S01E02.720.mkv'),
               episode('b', 2, '/m/S01E02.remux.mkv')]
        for rules in ([r'\b'], [r'\B'], ['.'], [r'\w+']):
            self.assertIsNone(version_prefer_for_playlist(
                ['1-2', '1-2'], eps, None, '1-1', '/m/S01E01.x.mkv',
                rules, True), rules)

    def test_prefer_empty_alternative_is_salvaged(self):
        eps = [episode('a', 2, '/m/S01E02.720.mkv'),
               episode('b', 2, '/m/S01E02.remux.mkv')]
        for rule in ('720||remux', '(720||remux)', '(|remux)',
                     '(remux|)'):
            result = version_prefer_for_playlist(
                ['1-2', '1-2'], eps, None, '1-1', '/m/S01E01.x.mkv',
                [rule], True)
            self.assertEqual(self.ids(result), ['a'] if '720' in rule
                             and rule.index('720') < rule.index('remux')
                             else ['b'], rule)

    def test_prefer_rule_edge_whitespace_is_trimmed(self):
        # Documented semantics: ini lists are comma-separated, so edge
        # whitespace is trimmed instead of matching a literal space.
        eps = [episode('a', 2, '/m/S01E02.720.mkv'),
               episode('b', 2, '/m/S01E02.remux.mkv')]
        result = version_prefer_for_playlist(
            ['1-2', '1-2'], eps, None, '1-1', '/m/S01E01.x.mkv',
            [' remux '], True)
        self.assertEqual(self.ids(result), ['b'])

    def test_playing_special_with_only_s0_numbered_does_not_crash(self):
        eps = [episode('s0a', 1, '/m/SP - 1080p.mkv', parent=0),
               episode('s0b', 1, '/m/SP - 720p.mkv', parent=0),
               episode('sp', None, '/m/Special.mkv', parent=None)]
        result = version_filter(eps, '/m/Special.mkv',
                                version_filter_re='zzz',
                                version_prefer=['720'])
        self.assertEqual(self.ids(result), ['s0b', 'sp'])

    # -- special anchor with a huge season number ---------------------------
    def test_playing_special_anchor_huge_season_is_regular(self):
        huge = 10 ** 30
        eps = [episode('s0', 1, '/m/SP - 720p.mkv', parent=0),
               episode('1a', 1, '/m/Apple - 1080p.mkv', parent=huge),
               episode('1b', 1, '/m/Banana - 720p.mkv', parent=huge),
               episode('sp', None, '/m/Special.mkv', parent=None),
               episode('2a', 2, '/m/Cat - 1080p.mkv', parent=huge),
               episode('2b', 2, '/m/Dog - 720p.mkv', parent=huge)]
        result = version_filter(eps, '/m/Special.mkv',
                                version_filter_re='zzz',
                                version_prefer=['720'])
        self.assertEqual(self.ids(result), ['s0', '1a', 'sp', '2a'])


class SixthReviewRegressionTest(unittest.TestCase):
    """Cases from the sixth review of e7f6e43."""

    def ids(self, result):
        return [e['Id'] for e in result]

    # -- H1: class ranges expand over raw endpoints ----------------------
    def test_class_range_folded_endpoints_do_not_hide_overlap(self):
        for pattern in (r'([A-z]x|_x)+$', r'([Z-a]x|_x)+$',
                        r'([K-K]x|_x)+$', r'([S-ſ]x|_x)+$',
                        r'([i-İ]x|_x)+$', r'([0-５]x|_x)+$',
                        r'([ -\xa0]x|_x)+$', r'([５-９]x|７x)+$',
                        r'([a-ſ]x|sx)+$', r'([ſ-ſ]x|sx)+$',
                        r'([ı-ı]x|ix)+$', r'([\--0]x|-x)+$',
                        r'([À-Þ]x|àx)+$'):
            self.assertTrue(is_dangerous_regex(pattern), pattern)
        # Ranges that really exclude the sibling branch stay allowed.
        # Digits keep their identity (seventh review): a fullwidth
        # range does not contain the ASCII digit of the same value.
        for pattern in (r'([A-Y]x|_x)+$', r'([５-９]x|4x)+$',
                        r'([５-９]x|7x)+$', r'([a-m]x|zx)+$'):
            self.assertFalse(is_dangerous_regex(pattern), pattern)

    # -- L1: digits/whitespace fold by identity, not to one char ---------
    def test_same_width_digit_rules_not_rejected(self):
        for pattern in (r'(1080p|2160p)+', r'(720|1080)+',
                        r'(x264|x265)+', r'(h264|h265)+', r'(5|6)+',
                        r'(?:\d{4}|720p)+', r'([0-9]{4}|720p)+',
                        r'(\d{10}|720p)+', r'(\s{3}|abc)+',
                        # Arabic-Indic brace counts are literal text.
                        r'(a{١,٢}a)+'):
            self.assertFalse(is_dangerous_regex(pattern), pattern)
        # ...while \d / \s still overlap the literals they cover.
        # A fullwidth digit is not the ASCII digit of the same value
        # (seventh review, for (?a:\\d) to be distinguishable), so
        # (５５|55) and ([0-9][0-9]|５５) are disjoint branches.
        for pattern in (r'(\d\d|５)+$', r'([0-9][0-9]|55)+$',
                        r'(\s\s|\xa0)+$', r'([\d]x|5x)+$',
                        r'([\s]x|\xa0x)+$', r'([0-9a]x|5x)+$'):
            self.assertTrue(is_dangerous_regex(pattern), pattern)
        for pattern in (r'(５５|55)+$', r'([0-9][0-9]|５５)+$'):
            self.assertFalse(is_dangerous_regex(pattern), pattern)

    # -- L2: many-branch overlap check is not quadratic -------------------
    def test_dangerous_regex_many_branches_not_quadratic(self):
        import itertools
        import string

        from utils.version_filter import _is_dangerous_regex_cached
        branches = [f'{a}{b}[ab]{{4}}'
                    for a, b in itertools.islice(
                        itertools.product(string.ascii_lowercase, repeat=2),
                        200)]
        pattern = '(' + '|'.join(branches) + ')+'
        self.assertGreater(len(pattern), 1900)
        _is_dangerous_regex_cached.cache_clear()
        start = time.perf_counter()
        self.assertFalse(is_dangerous_regex(pattern))
        self.assertLess(time.perf_counter() - start, 0.25)
        # Repeated checks of the same rule (config validation, then
        # the prefer pass) are served from cache.
        start = time.perf_counter()
        self.assertFalse(is_dangerous_regex(pattern))
        self.assertLess(time.perf_counter() - start, 0.05)

    # -- L3: id normalization family ---------------------------------------
    def test_id_key_unicode_digits_and_guid_wrappers(self):
        self.assertEqual(id_key('１２３'), id_key(123))
        self.assertEqual(id_key('+１２３'), '123')
        self.assertEqual(id_key('0123'), '123')
        guid = '01234567-89ab-cdef-0123-456789abcdef'
        for spelling in (guid, guid.upper(), guid.replace('-', ''),
                         '{' + guid + '}', '{' + guid.upper() + '}',
                         '(' + guid + ')', 'urn:uuid:' + guid,
                         'URN:UUID:' + guid.upper()):
            self.assertEqual(id_key(spelling), id_key(guid), spelling)
        self.assertEqual(
            episode_key({'ParentIndexNumber': '１', 'IndexNumber': '２'}),
            '1-2')
        # Wire form is still preserved verbatim.
        self.assertEqual(normalize_id('{ABC}'), '{ABC}')

    # -- L4: empty-alternative salvage with prefixed groups ----------------
    def test_prefer_empty_alternative_prefixed_groups_salvaged(self):
        eps = [episode('a', 2, '/m/S01E02.720.mkv'),
               episode('b', 2, '/m/S01E02.remux.mkv')]
        for rule in ('(?:|remux)', '(?i:|remux)', '(?P<x>|remux)',
                     '(?>|remux)', '(?i)|remux', '[(?(]||remux',
                     '((?:|remux))'):
            result = version_prefer_for_playlist(
                ['1-2', '1-2'], eps, None, '1-1', '/m/S01E01.x.mkv',
                [rule], True)
            self.assertEqual(self.ids(result), ['b'], rule)
        # A lookaround empty branch is load-bearing, not a typo: the
        # rule matches everywhere and is discarded, not salvaged.
        self.assertIsNone(version_prefer_for_playlist(
            ['1-2', '1-2'], eps, None, '1-1', '/m/S01E01.x.mkv',
            ['(?=|remux)'], True))

    # -- L7: lookaround contents do not taint the outer group --------------
    def test_lookaround_inner_variable_length_not_flagged(self):
        for pattern in (r'((?=a+))+$', r'((?=aa?)a)+$',
                        r'((?!a+)b|c)+$', r'((?=a)b|c)+$'):
            self.assertFalse(is_dangerous_regex(pattern), pattern)
        for pattern in (r'(?=(a|aa)+)', r'((?=a)b|b)+$'):
            self.assertTrue(is_dangerous_regex(pattern), pattern)

    # -- M2/M3/M4: identity priority ---------------------------------------
    def test_find_current_shared_id_item_id_beats_path(self):
        eps = [episode('e1a', 1, '/m/Show S01E01 - 720p.mkv'),
               episode('e1b', 1, '/m/Show S01E01 - 1080p.mkv')]
        for ep in eps:
            ep['MediaSources'][0]['Id'] = 'shared'
        # Path points at the default version; item id names the
        # alternate actually playing.
        self.assertEqual(find_current(
            eps, '/m/Show S01E01 - 720p.mkv', 'shared',
            item_id='e1b')['Id'], 'e1b')
        # Without an item id the path still disambiguates.
        self.assertEqual(find_current(
            eps, '/m/Show S01E01 - 720p.mkv', 'shared')['Id'], 'e1a')

    def test_version_filter_shared_id_keeps_playing_version(self):
        eps = [episode('e1a', 1, '/m/Show S01E01 - 720p.mkv'),
               episode('e1b', 1, '/m/Show S01E01 - 1080p.mkv'),
               episode('e2a', 2, '/m/Show S01E02 - 720p.mkv'),
               episode('e2b', 2, '/m/Show S01E02 - 1080p.mkv')]
        eps[0]['MediaSources'][0]['Id'] = 'shared'
        eps[1]['MediaSources'][0]['Id'] = 'shared'
        result = version_filter(
            eps, '/m/Show S01E01 - 720p.mkv', media_source_id='shared',
            version_prefer=['720'], item_id='e1b')
        self.assertEqual(self.ids(result), ['e1b', 'e2a'])

    def test_find_current_stale_source_id_falls_back(self):
        eps = [episode('e1a', 1, '/m/Show S01E01 - 720p.mkv'),
               episode('e1b', 1, '/m/Show S01E01 - 1080p.mkv')]
        # Exact path fallback.
        self.assertEqual(find_current(
            eps, '/m/Show S01E01 - 1080p.mkv', 'reissued')['Id'], 'e1b')
        # Translated directory: unique item id + basename fallback.
        self.assertEqual(find_current(
            eps, '/converted/Show S01E01 - 1080p.mkv', 'reissued',
            item_id='e1b')['Id'], 'e1b')
        self.assertIsNone(find_current(
            eps, '/converted/other.mkv', 'reissued', item_id='e1b'))

    def test_source_identity_origins_are_distinct_namespaces(self):
        from utils.version_filter import source_identity
        ep = {'Id': 'parent'}
        self.assertEqual(source_identity(ep, {'Id': 's'}),
                         ('s', 'source'))
        self.assertEqual(source_identity(ep, {'ItemId': 'parent'}),
                         ('parent', 'item-self'))
        self.assertEqual(source_identity(ep, {}),
                         ('parent', 'item-parent'))
        self.assertEqual(source_identity({}, {}), (None, None))


class SeventhReviewRegressionTest(unittest.TestCase):
    """Cases from the seventh review of 34e0e59."""

    def ids(self, result):
        return [e['Id'] for e in result]

    def prefer(self, rules, names=('S01E02.720.mkv', 'S01E02.remux.mkv')):
        eps = [episode('a', 2, '/m/' + names[0]),
               episode('b', 2, '/m/' + names[1])]
        result = version_prefer_for_playlist(
            ['1-2', '1-2'], eps, None, '1-1', '/m/S01E01.x.mkv',
            rules, True)
        return self.ids(result) if result else None

    # -- H1: sentinel-vs-sentinel branch overlap --------------------------
    def test_sentinel_branches_overlap_each_other(self):
        for pattern in (r'(\d\d\d|\d5)+$', r'([0-9]{3}|[0-9]5)+$',
                        r'(\s\s\s|\s\xa0)+$', r'(\d\s\s|\d )+$',
                        # Adjacent spellings: reversed order, ASCII
                        # sentinel against Unicode sentinel, class form.
                        r'(\d5|\d\d\d)+$', r'([0-9]5|\d\d\d)+$',
                        r'((?a:\d)5|\d\d)+$', r'([\d][\d]|55)+$',
                        r'(\d5x|\d\dx)+$'):
            self.assertTrue(is_dangerous_regex(pattern), pattern)
        for pattern in (r'(\d\s|\s\d)+$', r'(\d\dx|\d5y)+$',
                        r'([0-9][0-9]|５５)+$', r'(\d{4}|720p)+'):
            self.assertFalse(is_dangerous_regex(pattern), pattern)

    # -- H2: repetition enumeration past four ------------------------------
    def test_repetition_enumeration_is_exact(self):
        for pattern in (r'(a{5}b|aaaaab)+$', r'([0-9]{5}x|12345x)+$',
                        r'((ab|cd){5}x|abababababx)+$',
                        r'(a{6}b|aaaaaab)+$', r'([ab]{6}x|abababx)+$',
                        r'((ab|cd){6}x|cdcdcdcdcdcdx)+$'):
            self.assertTrue(is_dangerous_regex(pattern), pattern)
        # The mirror false positive: a truncated a{5} used to read as
        # a prefix of a{4}b.
        for pattern in (r'(a{5}|a{4}b)+$', r'(a{6}|a{5}b)+$',
                        r'([a-z]{5}x|12345x)+$'):
            self.assertFalse(is_dangerous_regex(pattern), pattern)

    # -- H3: possessive/atomic unbounded repeats ---------------------------
    def test_possessive_and_atomic_branches_overlap_siblings(self):
        for pattern in (r'(a*+b|aaab)+$', r'((?>a*)b|aaab)+$',
                        r'(a++b|aaab)+$', r'((ab)++c|abababc)+$',
                        r'([ab]++c|ababc)+$', r'(a{2,5}+b|aaaaab)+$',
                        r'(\d++x|123x)+$',
                        r'((?>a{2,5})b|aaaaab)+$', r'(a{0,5}+b|aaaaab)+$',
                        r'(a{3,}+b|aaab)+$', r'([ab]{2,}+c|abc)+$',
                        r'(.++b|c)+$', r'(.?+b|b)+$'):
            self.assertTrue(is_dangerous_regex(pattern), pattern)
        # A disjoint first character still reads as disjoint: the
        # open-ended prefix keeps the branch's literal start.
        for pattern in (r'(a++b|c)+$', r'([ab]++c|d)+$',
                        r'((?>a+)b|c)+$', r'(a{3,}+b|aab)+$',
                        r'(\d{2,}+x|1x)+$'):
            self.assertFalse(is_dangerous_regex(pattern), pattern)

    # -- H4: named backreference -------------------------------------------
    def test_named_backreference_is_content(self):
        for pattern in (r'(?P<x>b)(abx|a(?P=x)x)+$',
                        r'((?P<x>a)|(?P=x))+$',
                        r'(?P<x>ab)(x(?P=x)|xab)+$'):
            self.assertTrue(is_dangerous_regex(pattern), pattern)

    # -- M7: casefold expansions do not invent overlaps ---------------------
    def test_casefold_expansions_are_not_matches(self):
        for pattern in ('(ßx|ssx)+$', '(ﬀx|ffx)+$', '([ß-ÿ]x|ssx)+$',
                        '(straße|strasse)+$', '(weiß|weiss)+$',
                        '(ﬀ|FF)+$', '(ǰx|jx)+$'):
            self.assertFalse(is_dangerous_regex(pattern), pattern)
        # The true case pair and the special folds still overlap.
        for pattern in ('(ẞx|ßx)+$', '(İ|i)+$', '(ı|I)+$',
                        '(K|k)+$', '(ſ|S)+$'):
            self.assertTrue(is_dangerous_regex(pattern), pattern)

    # -- inline flags --------------------------------------------------------
    def test_scoped_flags_are_respected(self):
        for pattern in (r'((?-i:A|a)x)+$', r'((?a:\d)x|５x)+$',
                        r'((?-i:[A]|a)x)+$', r'(?-i)(A|a)+$',
                        '((?a:ſ|s)x)+$', r'((?a:\s)x|\xa0x)+$'):
            self.assertFalse(is_dangerous_regex(pattern), pattern)
        for pattern in (r'((?-i:[A-Z])|a)+$', r'(A|(?-i:A))+$',
                        r'(a|(?-i:A))+$', r'((?u:\d)x|５x)+$',
                        r'((?a:(?u:\d))x|５x)+$',
                        r'((?-i:A|a)(?i:B|b)x)+$',
                        '((?a:[a-z])x|ſx)+$'):
            self.assertTrue(is_dangerous_regex(pattern), pattern)

    def test_prefer_scoped_case_sensitive_rule_fires(self):
        # The basename is searched in its original case, so a
        # (?-i:720P) rule can match the uppercase spelling only.
        self.assertEqual(
            self.prefer([r'(?-i:720P)'],
                        ('S01E02.720p.mkv', 'S01E02.720P.mkv')), ['b'])
        self.assertEqual(
            self.prefer(['720P'],
                        ('S01E02.720p.mkv', 'S01E02.720P.mkv')), ['a'])

    # -- {0} group asymmetry --------------------------------------------------
    def test_zero_count_group_never_executes(self):
        for pattern in (r'((a+){0}b|ab)+$', r'(a{0}b|ab)+$',
                        r'((a|aa){0}b|ab)+$', r'(((a+)+){0}b|ab)+$',
                        r'(a{0,0}b|ab)+$', r'((?>a+){0}b|ab)+$'):
            self.assertFalse(is_dangerous_regex(pattern), pattern)
        for pattern in (r'((a|aa)+){2}', r'((a+){0,1}b|ab)+$'):
            self.assertTrue(is_dangerous_regex(pattern), pattern)

    # -- M2: find_current unique-match semantics ------------------------------
    def test_find_current_stale_id_requires_unique_match(self):
        eps = [episode('a', 1, '/m/S01E01.mkv'),
               episode('b', 1, '/m/S01E01.mkv')]
        # Duplicate exact paths are ambiguous, not first-wins.
        self.assertIsNone(find_current(eps, '/m/S01E01.mkv', 'stale'))
        # A shared source id with duplicate paths is ambiguous too.
        for ep in eps:
            ep['MediaSources'][0]['Id'] = 'shared'
        self.assertIsNone(find_current(eps, '/m/S01E01.mkv', 'shared'))
        # Unique item id + basename still identifies the version.
        self.assertEqual(find_current(
            eps, '/converted/S01E01.mkv', 'stale', item_id='b')['Id'], 'b')

    def test_find_current_basename_spelling_drift(self):
        import unicodedata
        eps = [episode('a', 1, '/m/Café S01E01.mkv'),
               episode('b', 1, '/m/Other S01E01.mkv')]
        nfd = unicodedata.normalize('NFD', '/converted/Café S01E01.mkv')
        self.assertEqual(find_current(
            eps, nfd, 'stale', item_id='a')['Id'], 'a')
        self.assertEqual(find_current(
            eps, 'C:\\converted\\CAFÉ S01E01.MKV  ', 'stale',
            item_id='a')['Id'], 'a')

    # -- salvage: zero-width alternatives --------------------------------------
    def test_prefer_zero_width_alternatives_salvaged(self):
        for rule in ('(^|remux)', '((?:)|remux)', '(remux|(?:))',
                     '(?x)remux | | 1080', '(?x)remux| #foo\n',
                     '($|remux)', r'(\b|remux)', '((?:^)|remux)',
                     'remux|^', 'remux|(?:)'):
            self.assertEqual(self.prefer([rule]), ['b'], rule)
        # A lookaround empty branch is load-bearing, not salvaged.
        self.assertIsNone(self.prefer(['(?=|remux)']))
        self.assertIsNone(self.prefer(['(?=(?:|remux))']))

    def test_prefer_salvage_length_cap_runs_first(self):
        # Salvage used to run before the 2048 cap and was quadratic
        # on a crafted rule; over-cap rules are discarded quickly.
        rule = ('a|' + '(?i)' * 400 + '|b|') * 400
        start = time.perf_counter()
        self.assertIsNone(self.prefer([rule]))
        self.assertLess(time.perf_counter() - start, 0.5)

    # -- prefer probes: domain-universal rules ----------------------------------
    def test_prefer_domain_universal_rules_do_not_collapse(self):
        for rule in (r'\.', r'\d', r'[._\- ]', r'[a-z]', r'[._]'):
            self.assertIsNone(self.prefer([rule]), rule)
        # Discriminating rules still fire.
        self.assertEqual(self.prefer(['mkv'],
                                     ('S01E02.720.mkv',
                                      'S01E02.remux.mp4')), ['a'])
        self.assertEqual(self.prefer(['720']), ['a'])
        self.assertEqual(self.prefer(['_'],
                                     ('S01E02.720.mkv',
                                      'S01E02_remux.mkv')), ['b'])
        self.assertEqual(self.prefer(['a|0'],
                                     ('S01E02.720.mkv',
                                      'show_s22e34.mov')), ['a'])

    # -- id_key wrappers and sign spellings --------------------------------------
    def test_id_key_nested_wrappers_and_fullwidth_sign(self):
        guid = '01234567-89ab-cdef-0123-456789abcdef'
        for spelling in ('{urn:uuid:' + guid + '}', '{{' + guid + '}}',
                         '(urn:uuid:(' + guid + '))',
                         'urn:uuid:{' + guid + '}'):
            self.assertEqual(id_key(spelling), id_key(guid), spelling)
        self.assertEqual(id_key('＋123'), '123')
        self.assertEqual(id_key('−123'), '-123')
        self.assertEqual(id_key('－123'), '-123')
        self.assertEqual(id_key('＋１２３'), '123')
        self.assertEqual(
            episode_key({'ParentIndexNumber': '＋1',
                         'IndexNumber': '−2'}), '1--2')
        # Opaque wrapped ids keep their exact spelling.
        self.assertEqual(id_key('{abc}'), '{abc}')



class EighthReviewRegressionTest(unittest.TestCase):
    """Cases from the eighth review of bcefc04."""

    def ids(self, result):
        return [e['Id'] for e in result]

    # -- H1: sequential overlapping quantifiers ---------------------------
    def test_sequential_ambiguity_is_dangerous(self):
        for pattern in ('a*' * 12 + 'b', 'a*' * 8 + 'b',
                        '.*' * 6 + 'remux', '.*' * 8 + 'remux',
                        '(a|aa)?' * 16 + 'b', '(a+)' * 10 + 'b',
                        '([ab]*)' * 8 + 'c',
                        # Three overlapping unbounded elements are
                        # already cubic at the 512-char prefer cap.
                        r'a*a*a*b', r'.*.*.*remux', r'\d+\d+\d+z',
                        r'.*remux.*720p.*', r'\d+.*720p.*',
                        # The same run inside a group, a lookahead, an
                        # alternation branch, or across group boundaries.
                        r'(a*a*a*b)', r'(?=a*a*a*b)x', r'a*a*|a*a*a*b',
                        r'(a*a*)(a*)b', r'a*(a*a*)b',
                        r'((a*))((a*))((a*))b', r'(a*a*|bb)(a*)b',
                        # Lazy, class-chain, anchor and optional-
                        # separator spellings do not break the run.
                        r'a*?a*?a*?b', r'[ab]*[bc]*[cd]*e',
                        r'a*^a*a*b', r'a*a*(?:b)?a*b',
                        r'(?x)a * a * a * b',
                        # Bounded choices add up too.
                        'a?' * 16 + 'b', '(a|aa)?' * 10 + 'b',
                        '(?:a|aa|aaa)?' * 8 + 'b', 'a{0,100}' * 3 + 'b'):
            self.assertTrue(is_dangerous_regex(pattern), pattern)

    def test_sequential_legit_rules_stay_allowed(self):
        for pattern in (r'.*remux.*', r'\d+.*720p', r'.*720p.*',
                        r'[a-z]+.*x264', r'(1080p|720p)+', r's\d+e\d+',
                        r'.*S\d+E\d+.*', r'.*remux', r'a*a*b',
                        r'.*.*remux', r'\d+\d+z', r'[a-z]+[0-9]+[a-z]+',
                        r'\w+\s+\w+\s+\w+', r'(?:19|20)\d\d.*remux.*',
                        # Anchoring separators and disjoint alphabets
                        # break runs; possessive/atomic elements are
                        # barriers.
                        r'a*ba*ba*b', r'[^a]*a*[^a]*b', r'a*+a*a*b',
                        r'(?>a*)a*a*b', r'(?=a*a*)a*a*b',
                        'a?' * 12 + 'b', '(a|aa)?' * 8 + 'b'):
            self.assertFalse(is_dangerous_regex(pattern), pattern)

    def test_sequential_dangerous_rule_is_disabled_not_run(self):
        # extract_filter_tokens must reject the rule instead of
        # hanging on a 28-character input.
        start = time.perf_counter()
        self.assertIsNone(extract_filter_tokens('a*' * 12 + 'b', 'a' * 28))
        self.assertLess(time.perf_counter() - start, 0.5)
        eps = [episode('a', 2, '/m/S01E02.720.mkv'),
               episode('b', 2, '/m/S01E02.remux.mkv')]
        result = version_prefer_for_playlist(
            ['1-2', '1-2'], eps, None, '1-1', '/m/S01E01.x.mkv',
            ['.*' * 6 + 'remux', 'remux'], True)
        self.assertEqual(self.ids(result), ['b'])

    # -- M1: the guard itself has a global work budget ---------------------
    def test_guard_global_budget_stops_repeated_groups(self):
        from utils.version_filter import _is_dangerous_regex_cached
        patterns = ['([ab]{10}x|y)+' * 130,
                    '([abcd]{5}x|y)+' * 120,
                    '(' + '|'.join('[abcd]{5}' + str(i % 10)
                                   for i in range(150)) + ')+']
        for pattern in patterns:
            _is_dangerous_regex_cached.cache_clear()
            start = time.perf_counter()
            # Past the global budget the verdict is conservatively
            # dangerous instead of a ~1.4s stall.
            self.assertTrue(is_dangerous_regex(pattern), pattern[:40])
            self.assertLess(time.perf_counter() - start, 0.5,
                            pattern[:40])
        # One such group on its own is judged on its merits.
        self.assertFalse(is_dangerous_regex('([ab]{10}x|y)+'))

    # -- L6: false positives fixed where provably safe ---------------------
    def test_fixed_count_quantifier_is_copies_not_repeat(self):
        for pattern in (r'(a|aa){2}$', r'(a+){2}$', r'(a*){2}$',
                        r'(aa?){2}$', r'(a|aa){8}$', r'((a|aa)b){4}$'):
            self.assertFalse(is_dangerous_regex(pattern), pattern)
        # Three copies of an unbounded element are a sequential run
        # of three, exactly like a+a+a+.
        for pattern in (r'(a+){3}$', r'(a*){3}$', r'(a|aa){16}$',
                        r'((a|aa)+){2}$'):
            self.assertTrue(is_dangerous_regex(pattern), pattern)

    def test_atomic_branch_commit_prunes_unreachable_prefixes(self):
        for pattern in (r'((?>a|aa)b|aab)+', r'((?>a|aa|aaa)b|aaab)+',
                        r'((?>[ab]|aa)c|aac)+', r'((?>a?|aa)b|aab)+'):
            self.assertFalse(is_dangerous_regex(pattern), pattern)
        # The longer-first spelling really can match both branches,
        # and an open-ended atomic branch covers nothing.
        for pattern in (r'((?>aa|a)b|aab)+', r'((?>a*+b|aaab)c|aaabc)+',
                        r'(a++b|aaab)+'):
            self.assertTrue(is_dangerous_regex(pattern), pattern)

    def test_empty_branch_is_not_ambiguous(self):
        for pattern in (r'((?=a)|b)+', r'(a{0}|b)+', r'(a{0}|aa)+',
                        r'((?=a)|aa)+'):
            self.assertFalse(is_dangerous_regex(pattern), pattern)
        # Consuming prefixes still overlap.
        for pattern in (r'(a?b|b)+', r'((?=a)b|b)+'):
            self.assertTrue(is_dangerous_regex(pattern), pattern)

    def test_negated_and_escaped_classes_are_exact(self):
        for pattern in (r'([^0-9]x|720p)+', r'([^a]x|ax)+',
                        r'([^\d]x|5x)+', r'([^0-9]x|(?a:\d)x)+',
                        r'([^\s]x| x)+', r'([\x61]x|bx)+',
                        r'([\x61-\x63]x|dx)+', r'(\Dx|5x)+',
                        r'(\Sx| x)+', r'([\w]x| x)+',
                        r'(a{100}|a{99}b)+'):
            self.assertFalse(is_dangerous_regex(pattern), pattern)
        for pattern in (r'([^a]x|bx)+', r'([^\d]x|ax)+',
                        r'([^0-9]x|\dx)+', r'([\x62]x|bx)+',
                        r'([\141]x|ax)+', r'(\Dx|ax)+', r'(\w|x)+'):
            self.assertTrue(is_dangerous_regex(pattern), pattern)

    def test_anchored_repeat_cannot_repartition(self):
        for pattern in (r'(s\d+e\d+|special)+', r'(a?b|c)+',
                        r'(1080p?|720p)+', r'(ab?c)+', r'(a+b+)+',
                        r'([ab]+c|d)+', r'(a?b?c)+', r'((?>a)?a)+'):
            self.assertFalse(is_dangerous_regex(pattern), pattern)
        # Unanchored or choice-multiplying repeats stay dangerous.
        # ([a-z]+|[0-9]+)+ is genuinely exponential -- a letter run
        # splits across iterations -- despite its disjoint branches.
        for pattern in (r'([a-z]+|[0-9]+)+', r'(a+ba+)+',
                        r'(a*a*b|c)+', r'(a?a?c)+', r'(aa?)+',
                        r'(\ba|aa)+'):
            self.assertTrue(is_dangerous_regex(pattern), pattern)

    # -- find_current: source id still wins over item+path agreement -------
    def test_find_current_unique_source_id_beats_item_and_path(self):
        # Strm multi-version: the path and item id can both point at
        # the default version while the source id names the alternate
        # actually playing, so the unique source id keeps winning.
        eps = [episode('default', 1, '/m/S01E01.mkv'),
               episode('alternate', 1, '/m/S01E01 - 720p.mkv')]
        self.assertEqual(find_current(
            eps, '/m/S01E01.mkv', 'src-alternate',
            item_id='default')['Id'], 'alternate')


if __name__ == '__main__':
    unittest.main()
