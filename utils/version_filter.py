"""Multi-version playlist filtering.

When a season exposes several files per episode (e.g. ``S01E01.mkv`` and
``S01E01 - VCB.mkv``), the playlist must collapse them to one entry per
episode.  The original implementation lived inline in ``data_parser`` and only
ran when ``[playlist] version_filter`` was configured.  This module ports the
more complete Rust implementation:

* a template pass derives a season/episode-agnostic regex from the played
  file's stem, so derivation variants collapse even without any config;
* ``version_prefer`` applies when no filter regex is configured;
* selection priority per episode key is: the version actually playing
  (current key only), then an unambiguous hit of the user-configured
  ``version_filter`` token, then filename heuristics (template / raw /
  builtin), then ``version_prefer``, then the first source in server order;
* with a configured filter the playlist is always completed to one entry
  per episode instead of being truncated; without any config and without a
  heuristic hit the list is left untouched rather than guessed at;
* malformed server data never raises;
* path comparisons tolerate ``/`` vs ``\\`` differences between Emby and the
  userscript;
* grouping is dict-based (O(n)) instead of repeated list scans.

The module is pure: it never reads the config or performs I/O, which keeps it
unit-testable.
"""

import math
import re
from collections import Counter

_SEASON_EP_PH = '\x01SEASON_EP\x01'
_EP_PH = '\x01EP\x01'

_RE_SEASON_EP = re.compile(r's\d+[-_ ]*e\d+', re.I)
# Episode markers: a delimited ``E01``/``EP01`` of any length, or a glued
# CamelCase ``ShowE01``/``ShowEP01`` (lowercase/digit + capital E + 1-2
# digits).  The glued form is deliberately narrow: a lowercase glued ``e``
# is indistinguishable from a word-internal one ("The100" must not yield an
# "e100" marker), and a glued 3-digit number ("ShowE100") is ambiguous with
# titles like "The100", so both are left unmarked; delimited forms such as
# "Show E100" still match.
_RE_EP = re.compile(
    r'(?<![A-Za-z0-9])ep?\d+|(?-i:(?<=[a-z0-9])E[pP]?\d{1,2}(?!\d))', re.I)
_RE_ZH_EP = re.compile(r'第?\s*\d+\s*[话話集期]')
_RE_CLEAN_PATH = re.compile(r'E\d\d?', re.I)
_RE_INT_TEXT = re.compile(r'[+-]?\d+')


def _key_part(value):
    """Normalize one season/episode number for grouping.

    Ints and plain numeric strings (``"01"``, ``" 2 "``) group together, as
    does an integral float.  Everything else keeps its own identity: a
    fractional special (``1.5``) must not merge into E01, ``"1_0"`` is not
    episode 10 (``int()`` would accept the underscore), and bools are
    rejected by :func:`episode_key` before reaching here.
    """
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value) if value.is_integer() else value
    if isinstance(value, str):
        text = value.strip()
        return int(text) if _RE_INT_TEXT.fullmatch(text) else text
    return value


def episode_key(ep):
    """``ParentIndexNumber-IndexNumber`` or ``None`` when unnumbered.

    ``None``, empty/blank strings, bools and non-finite floats count as
    unnumbered (specials), so they are preserved individually instead of
    being folded into a numbered episode or into each other.
    """
    parent = ep.get('ParentIndexNumber')
    index = ep.get('IndexNumber')
    for value in (parent, index):
        if value is None or isinstance(value, bool):
            return None
        if isinstance(value, float) and not math.isfinite(value):
            return None
        if isinstance(value, str) and not value.strip():
            return None
    return f'{_key_part(parent)}-{_key_part(index)}'


# User regexes (version_filter / version_prefer) run on the playback-start
# path, so a catastrophic-backtracking pattern would hang startup with no
# log line.  The guard below is a heuristic, not a proof: it rejects the
# classic shapes -- a quantified group that itself contains a quantifier
# (``(a+)+``) or overlapping alternation branches (``(a|aa)+``) -- and the
# match inputs are length-capped.  Polynomial patterns (``a*a*a*b``),
# ambiguous alternation beyond a shared literal prefix and quantified
# backreferences can still be slow; the rules come from the user's own ini,
# so the residual risk is a self-inflicted slowdown, bounded by the caps.
_MAX_TOKEN_TEXT = 2048
_MAX_PREFER_NAME = 512
_WILD = object()  # alternation branch that can start with (almost) anything


def _quantifier_at(pattern, pos):
    """``(end, repeats)`` if a quantifier starts at ``pos``, else ``None``.

    ``repeats`` is True when the quantifier can match more than once
    (``+``, ``*``, ``{2,}`` ...); ``?`` and ``{1}`` cannot nest dangerously.
    """
    if pos >= len(pattern):
        return None
    char = pattern[pos]
    if char in '+*':
        return pos + 1, True
    if char == '?':
        return pos + 1, False
    if char == '{':
        match = re.match(r'\{(\d+)(?:,(\d*))?\}', pattern[pos:])
        if match:
            if match.group(2) is None:
                repeats = int(match.group(1)) > 1
            elif match.group(2) == '':
                repeats = True
            else:
                repeats = int(match.group(2)) > 1
            return pos + match.end(), repeats
    return None


def _branches_overlap(branches):
    """True when two alternation branches can match a common prefix."""
    for i, left in enumerate(branches):
        for right in branches[i + 1:]:
            if left is _WILD or right is _WILD:
                return True
            if left.startswith(right) or right.startswith(left):
                return True
    return False


def is_dangerous_regex(pattern):
    """Heuristic catastrophic-backtracking check for user regexes.

    Returns True for quantified groups containing a quantifier or
    overlapping alternation branches.  Conservative: a few safe patterns
    (e.g. ``(ab|a)+``) are rejected too, which the caller logs.
    """
    if not pattern:
        return False
    # Each frame: [has_inner_repeat, branch_prefixes, current_prefix]
    # current_prefix is a literal string, _WILD, or None once the branch
    # stops being a plain literal run.
    stack = []
    pos, end = 0, len(pattern)
    while pos < end:
        char = pattern[pos]
        if char == '\\':
            nxt = pattern[pos + 1:pos + 2]
            if nxt and nxt not in 'bBAZz':  # zero-width escapes start nothing
                _note_atom(stack, _WILD if nxt in 'dDwWsS' else nxt.lower())
            pos += 2
            continue
        if char == '[':
            _note_atom(stack, _WILD)
            pos += 1
            if pattern[pos:pos + 1] == '^':
                pos += 1
            if pattern[pos:pos + 1] == ']':
                pos += 1
            while pos < end and pattern[pos] != ']':
                pos += 2 if pattern[pos] == '\\' else 1
            pos += 1
            continue
        if char == '(':
            prefix = re.match(r'\(\?(?:[:=!<]|P<[^>]*>|P=[^)]*\)|#[^)]*\)|[a-zA-Z-]*[:)])',
                              pattern[pos:])
            if prefix and prefix.group(0).endswith(')'):
                pos += prefix.end()  # flag group / comment / backreference
                continue
            _note_atom(stack, _WILD)
            stack.append([False, [], ''])
            pos += prefix.end() if prefix else 1
            continue
        if char == ')':
            if not stack:
                return False  # unbalanced; re.compile will reject it anyway
            inner_repeat, branches, current = stack.pop()
            branches.append(current if current is not None else _WILD)
            pos += 1
            quant = _quantifier_at(pattern, pos)
            if quant:
                pos = quant[0]
                if pattern[pos:pos + 1] == '?':  # lazy suffix
                    pos += 1
                if quant[1] and (inner_repeat or _branches_overlap(branches)):
                    return True
                if quant[1] and stack:
                    stack[-1][0] = True
            if inner_repeat and stack:
                stack[-1][0] = True
            continue
        if char == '|':
            if stack:
                frame = stack[-1]
                frame[1].append(frame[2] if frame[2] is not None else _WILD)
                frame[2] = ''
            pos += 1
            continue
        quant = _quantifier_at(pattern, pos)
        if quant:
            if quant[1] and stack:
                stack[-1][0] = True
            pos = quant[0]
            if pattern[pos:pos + 1] == '?':
                pos += 1
            continue
        if char in '^$':
            pos += 1
            continue
        _note_atom(stack, _WILD if char == '.' else char.lower())
        pos += 1
    return False


def _note_atom(stack, atom):
    """Record an atom in the innermost group's current branch prefix."""
    if not stack:
        return
    frame = stack[-1]
    if frame[2] is None:
        return
    if atom is _WILD:
        frame[2] = _WILD if frame[2] == '' else None
    elif frame[2] is not _WILD:
        frame[2] += atom


def basename(path):
    path = path or ''
    cut = max(path.rfind('/'), path.rfind('\\'))
    return path[cut + 1:]


def stem(path):
    name = basename(path)
    head, sep, _ = name.rpartition('.')
    return head if sep and head else name


def paths_equal(left, right):
    """Path equality tolerant of platform separator differences.

    Empty paths never match: a missing path is absence of evidence, not
    evidence that two entries are the same file.
    """
    left, right = left or '', right or ''
    if not left or not right:
        return False
    if left == right:
        return True
    return left.replace('\\', '/') == right.replace('\\', '/')


def _media_source_path(ep):
    sources = ep.get('MediaSources') or []
    return (sources[0].get('Path') or '') if sources else ''


def _media_source_id(ep):
    sources = ep.get('MediaSources') or []
    return sources[0].get('Id', '') if sources else ''


def find_current(episodes, file_path, media_source_id):
    """Locate the playing episode.

    The exact path names the file actually playing, so it wins whenever it
    matches an entry; the media source id only disambiguates *within* the
    path matches (two entries can share one Path).  When no path matches --
    e.g. the played path was rewritten by a mount/path translation -- the
    id is the fallback.  An id pointing at a different episode than the
    exact path is treated as stale server data, not as an override.
    """
    by_id = [ep for ep in episodes
             if media_source_id and _media_source_id(ep) == media_source_id]
    by_path = [ep for ep in episodes
               if paths_equal(ep.get('Path') or '', file_path)
               or paths_equal(_media_source_path(ep), file_path)]
    if by_path:
        by_id_ids = {id(ep) for ep in by_id}
        return next((ep for ep in by_path if id(ep) in by_id_ids), by_path[0])
    return by_id[0] if by_id else None


def dedup_keys(keys):
    return list(dict.fromkeys(keys))


def shortest_episode(same_episode):
    """Return ``(shortest_item, is_real_raw)`` for one episode's versions."""
    if not same_episode:
        return None
    shortest = min(same_episode, key=lambda ep: len(basename(ep.get('Path', ''))))
    shortest_stem = stem(shortest.get('Path', ''))
    is_real_raw = all(basename(ep.get('Path', '')).startswith(shortest_stem)
                      for ep in same_episode)
    return shortest, is_real_raw


def filter_by_raw_name(episodes):
    """Keep one file per episode by the shortest-stem rule.

    Stops at the first episode whose files are not all derivations of the
    shortest name.
    """
    groups = {}
    for ep in episodes:
        key = episode_key(ep)
        if key is None:
            groups.setdefault(('_single', id(ep)), []).append(ep)
        else:
            groups.setdefault(key, []).append(ep)

    success = []
    for eps in groups.values():
        if len(eps) == 1:
            success.append(eps[0])
            continue
        found = shortest_episode(eps)
        if not found or not found[1]:
            break
        success.append(found[0])
    return success


def build_episode_template_regex(name, index):
    """Generalize ``name`` into a season/episode-agnostic regex.

    ``S02E06``, ``E06``, ``第6话`` and delimited standalone episode numbers
    become placeholders; everything else is escaped literally.  Returns
    ``None`` when the name carries no recognizable episode marker.
    """
    text = name
    text = _RE_SEASON_EP.sub(_SEASON_EP_PH, text)
    text = _RE_EP.sub(_EP_PH, text)
    text = _RE_ZH_EP.sub(_EP_PH, text)
    if index is not None:
        index_num = _key_part(index)
        if not isinstance(index_num, int) or isinstance(index_num, bool):
            index_num = None
        if index_num is not None:
            number_re = re.compile(r'([\s\-_.\[(]|^)0*%d([\s\-_.\])]|$)' % index_num, re.I)
            text = number_re.sub(lambda m: f'{m.group(1)}{_EP_PH}{m.group(2)}', text)

    if _SEASON_EP_PH not in text and _EP_PH not in text:
        return None

    replacements = {
        _SEASON_EP_PH: r'[sS]\d+[-_ ]*[eE]\d+',
        _EP_PH: r'(?:\d{1,4}|[eE][pP]?\d+|第?\s*\d+\s*[话話集期]?)',
    }
    parts = re.split('(%s|%s)' % (_SEASON_EP_PH, _EP_PH), text)
    pattern = ''.join(replacements.get(part, re.escape(part)) for part in parts)
    return f'^{pattern}$'


def template_match(episodes, ep_current, seq_keys, file_path):
    """Match one candidate per key using a template derived from the play path.

    Returns ``('full', episodes)`` when every key matches exactly, ``('partial',
    episodes)`` when at least two keys (including the current one) match, or
    ``None``.
    """
    current_stem = stem(file_path)
    if not current_stem:
        return None
    pattern = build_episode_template_regex(current_stem, ep_current.get('IndexNumber'))
    if not pattern:
        return None
    try:
        template = re.compile(pattern, re.I)
    except re.error:
        return None
    if not template.fullmatch(current_stem):
        return None

    groups = {}
    for ep in episodes:
        groups.setdefault(episode_key(ep), []).append(ep)

    matched = []
    for key in seq_keys:
        candidates = [ep for ep in groups.get(key, ())
                      if template.fullmatch(stem(ep.get('Path', '')))]
        if len(candidates) == 1:
            matched.append(candidates[0])

    if not any(paths_equal(ep.get('Path', ''), file_path) or ep == ep_current
               for ep in matched):
        return None
    if len(matched) == len(seq_keys):
        return 'full', matched
    if len(matched) >= 2:
        return 'partial', matched
    return None


def _one_per_key(episodes, keys):
    """True when episodes hold exactly one entry for each of keys.

    Comparing counts alone is not enough: one episode may match twice while
    another matches never, with the totals still equal.
    """
    return len(episodes) == len(keys) \
        and {episode_key(ep) for ep in episodes} == set(keys)


def _in_key_order(episodes, keys):
    by_key = {episode_key(ep): ep for ep in episodes}
    return [by_key[key] for key in keys]


def sequence_from_current(ep_data, ep_current, cut_keys):
    """Unambiguous episodes from the current one, stopping at the first gap.

    Grouped by key, so versions need not be adjacent in the source list.
    """
    if len(cut_keys) == 1:
        return [ep_current]
    groups = {}
    for ep in ep_data:
        groups.setdefault(episode_key(ep), []).append(ep)
    if ep_current not in groups.get(cut_keys[0], ()):
        return []
    seq = []
    for key in cut_keys:
        candidates = groups.get(key, ())
        if len(candidates) != 1:
            break
        seq.append(candidates[0])
    return seq


def _name_rules(file_path):
    file_path = file_path or ''
    official = file_path.rsplit(' - ', 1)
    official = official[-1] if len(official) == 2 else None
    clean = _RE_CLEAN_PATH.split(file_path, maxsplit=1)[-1].strip()
    return official, (clean if len(clean) > 5 else None)


def _builtin_pass(episodes, eps_after, ep_current, seq_keys, cut_keys, rules):
    official, clean = rules
    for data, keys in ((episodes, seq_keys), (eps_after, cut_keys)):
        for rule in (official, clean):
            if not rule:
                continue
            matched = [ep for ep in data if rule in ep.get('Path', '')]
            if len(keys) > 1 and _one_per_key(matched, keys):
                return 'full', _in_key_order(matched, keys)
            seq = sequence_from_current(matched, ep_current, cut_keys)
            if len(seq) >= 2:
                return 'seq', seq
    return 'seq', []


def extract_filter_tokens(pattern, text):
    """Deduplicated lowercased regex matches, or ``None`` for a bad pattern.

    A pattern rejected by :func:`is_dangerous_regex` counts as bad, so the
    caller disables it instead of hanging on it.
    """
    pattern = (pattern or '').strip().strip('|').replace('\r', '').replace('\n', '')
    if not pattern:
        return []
    if is_dangerous_regex(pattern):
        return None
    try:
        regex = re.compile(pattern, re.I)
    except re.error:
        return None
    text = (text or '')[:_MAX_TOKEN_TEXT]
    return dedup_keys(match.group(0).lower() for match in regex.finditer(text))


def _unambiguous(ep_data):
    """Token hits for keys with exactly one matching version.

    An episode with two token-matching versions is ambiguous: it must fall
    through to the heuristics / ``version_prefer`` instead of locking in
    whichever file the server listed first.
    """
    counts = Counter(episode_key(ep) for ep in ep_data)
    return [ep for ep in ep_data if counts[episode_key(ep)] == 1]


def _success_map(*selections):
    """(key, episode) pairs the prefer pass must not override.

    Selections are given in priority order (user token first, then filename
    heuristics); the first selection for a key wins.
    """
    return [(episode_key(ep), ep)
            for selection in selections for ep in selection]


def _assemble(seq_keys, episodes, ep_current, *selections):
    """One episode per key from priority-ordered selection layers.

    Earlier layers win per key; keys no layer covers take the first source
    in server order, so the playlist is never truncated.  When
    ``ep_current`` is given, its key always keeps the version actually
    playing, whichever layer selected a sibling for it.
    """
    chosen = {}
    for selection in selections:
        for ep in selection or ():
            chosen.setdefault(episode_key(ep), ep)
    for ep in episodes:
        chosen.setdefault(episode_key(ep), ep)
    if ep_current is not None:
        chosen[episode_key(ep_current)] = ep_current
    return [chosen[key] for key in seq_keys]


def version_prefer_for_playlist(cur_list, eps_data, ep_success_map=None, current_key='',
                                file_path='', rules=(), enabled=True, media_source_id=''):
    """Choose one version per episode key for the playlist.

    Priority: a single version; the version actually playing for the current
    key; a version already selected by the filter pass (``ep_success_map``);
    then the first ``version_prefer`` regex that matches a version's own
    basename (matched per name, never on a joined string).  Rules rejected
    by :func:`is_dangerous_regex` are skipped.
    """
    if not enabled or not rules:
        return None

    groups = {}
    for key, ep in zip(cur_list, eps_data):
        groups.setdefault(key, []).append(ep)

    success_map = {}
    success_items = ep_success_map.items() if isinstance(ep_success_map, dict) else (ep_success_map or ())
    for key, ep in success_items:
        success_map.setdefault(key, ep)
    patterns = []
    for rule in rules:
        if is_dangerous_regex(rule):
            continue
        try:
            patterns.append(re.compile(rule, re.I))
        except re.error:
            continue

    result = []
    for key, sources in groups.items():
        if len(sources) == 1:
            result.append(sources[0])
            continue
        if key == current_key:
            # Identity first: the played path may have been rewritten by a
            # mount/path translation and no longer match any source.
            by_id = [ep for ep in sources
                     if media_source_id and _media_source_id(ep) == media_source_id]
            pool = by_id or sources
            result.append(next((ep for ep in pool
                                if paths_equal(ep.get('Path', ''), file_path)
                                or paths_equal(_media_source_path(ep), file_path)),
                               pool[0]))
            continue
        if key in success_map:
            result.append(success_map[key])
            continue

        # Match each name on its own: a rule like ".*remux" must not latch
        # onto the first source through a joined string.
        picked = next((ep for pattern in patterns for ep in sources
                       if pattern.search(
                           basename(ep.get('Path', ''))[:_MAX_PREFER_NAME].lower())),
                      sources[0])
        result.append(picked)
    return result


def version_filter(episodes, file_path, media_source_id='', playlist=False,
                   version_filter_re='', version_prefer=(), version_prefer_enabled=True):
    """Collapse a season's episodes to one file per episode.

    ``episodes`` are raw Emby items (``Path`` / ``MediaSources`` /
    ``ParentIndexNumber`` / ``IndexNumber``).  Returns a new list; the input
    is never mutated.
    """
    if playlist:
        return list(episodes)
    file_path = file_path or ''
    version_filter_re = version_filter_re or ''

    keys = [episode_key(ep) for ep in episodes]
    if any(key is None for key in keys):
        return _filter_with_specials(
            episodes, keys, file_path, media_source_id, playlist,
            version_filter_re, version_prefer, version_prefer_enabled)
    seq_keys = dedup_keys(keys)
    if len(seq_keys) == len(episodes):
        return list(episodes)

    ep_current = find_current(episodes, file_path, media_source_id)
    if ep_current is None:
        return list(episodes)
    current_key = episode_key(ep_current)
    curr_count = keys.count(current_key)

    # Only the current episode is multi-version: collapse and we are done.
    # Versions need not be adjacent, so filter by key, not by index range.
    if curr_count > 1:
        trimmed, placed = [], False
        for ep, key in zip(episodes, keys):
            if key != current_key:
                trimmed.append(ep)
            elif not placed:
                trimmed.append(ep_current)
                placed = True
        if len(trimmed) == len(seq_keys):
            return trimmed

    cut_keys = seq_keys[seq_keys.index(current_key):]
    eps_after = [ep for ep in episodes if episode_key(ep) in set(cut_keys)]

    # Filename heuristics.  A full raw/template selection is just a partial
    # selection that happens to cover every key: it still ranks below an
    # unambiguous user token and must not swap the playing version, so it
    # goes through the same layered assembly instead of returning early.
    raw_partial = []
    if curr_count > 1:
        group = [ep for ep, key in zip(episodes, keys) if key == current_key]
        found = shortest_episode(group)
        if found and found[1] and paths_equal(found[0].get('Path', ''), file_path):
            raw_partial = filter_by_raw_name(episodes)

    # Template pass: works even when no version_filter regex is configured.
    template = template_match(episodes, ep_current, seq_keys, file_path)
    template_partial = template[1] if template else []

    # One heuristic selection per key; template wins over raw.
    partial_by_key = {episode_key(ep): ep for ep in raw_partial}
    partial_by_key.update({episode_key(ep): ep for ep in template_partial})
    if partial_by_key:
        partial_by_key[current_key] = ep_current
    partial = [partial_by_key[key] for key in seq_keys if key in partial_by_key]

    ver_re = version_filter_re.strip().strip('|')
    tokens = extract_filter_tokens(ver_re, file_path) if ver_re else []
    if tokens is None:
        # A broken or dangerous regex behaves like no regex (the caller
        # logs it), so the template/prefer result is not thrown away.
        ver_re, tokens = '', []

    if not ver_re:
        prefer = version_prefer_for_playlist(
            keys, episodes, _success_map(partial), current_key, file_path,
            version_prefer, version_prefer_enabled,
            media_source_id=media_source_id)
        if prefer or partial:
            return _assemble(seq_keys, episodes, ep_current, partial, prefer)
        # No config and no heuristic hit: leave the duplicates untouched
        # rather than arbitrarily picking a version per episode.
        return list(episodes)

    # A configured filter always completes the season to one entry per
    # episode (see _assemble), even when it matches nothing: truncating the
    # playlist to the current episode -- or doing so only when no special
    # happens to be present -- is never the useful degradation.
    ep_data = [ep for ep in episodes
               if tokens and all(token in ep.get('Path', '').lower()
                                 for token in tokens)]
    token_hits = _unambiguous(ep_data)

    _, builtin_res = _builtin_pass(
        episodes, eps_after, ep_current, seq_keys, cut_keys,
        _name_rules(file_path))
    # The stronger heuristic (more keys covered) ranks first; the other
    # still fills keys it alone covers.  Both rank below the user token
    # and above version_prefer.
    if len(partial) >= len(builtin_res):
        primary, secondary = partial, builtin_res
    else:
        primary, secondary = builtin_res, partial

    prefer = version_prefer_for_playlist(
        keys, episodes, _success_map(token_hits, partial), current_key,
        file_path, version_prefer, version_prefer_enabled,
        media_source_id=media_source_id)
    return _assemble(seq_keys, episodes, ep_current,
                     token_hits, primary, secondary, prefer)


def _filter_with_specials(episodes, keys, file_path, media_source_id,
                          playlist, version_filter_re, version_prefer,
                          version_prefer_enabled):
    """Collapse numbered episodes while unnumbered specials stay in place."""
    keyed = [ep for ep, key in zip(episodes, keys) if key is not None]
    if not keyed:
        return list(episodes)
    ep_current = find_current(episodes, file_path, media_source_id)
    if ep_current is None:
        # The playing file is not in the list at all; do not guess.
        return list(episodes)

    if episode_key(ep_current) is not None:
        filtered = version_filter(
            keyed, file_path, media_source_id, playlist, version_filter_re,
            version_prefer, version_prefer_enabled)
        if len({episode_key(ep) for ep in filtered}) != len(filtered):
            # The numbered pass left duplicates untouched (no config, no
            # heuristic hit); reconstructing from it would arbitrarily
            # collapse to first sources and could swap the playing version.
            return list(episodes)
    else:
        # The playing episode is itself an unnumbered special, so there is
        # no numbered anchor for the template/token passes.  Layer the
        # selections that do not need one -- user token extracted from the
        # special's path, then version_prefer over every numbered key --
        # above a heuristic pass anchored at the first numbered version
        # (its filename pattern is only a weak signal, hence last), and
        # always complete to one entry per numbered episode.
        keyed_keys = [episode_key(ep) for ep in keyed]
        seq_keys = dedup_keys(keyed_keys)
        ver_re = (version_filter_re or '').strip().strip('|')
        tokens = extract_filter_tokens(ver_re, file_path) if ver_re else []
        ep_data = [ep for ep in keyed
                   if tokens and all(token in ep.get('Path', '').lower()
                                     for token in tokens)]
        token_hits = _unambiguous(ep_data)
        prefer = version_prefer_for_playlist(
            keyed_keys, keyed, _success_map(token_hits), '', file_path,
            version_prefer, version_prefer_enabled)
        anchor = keyed[0]
        anchored = version_filter(
            keyed, anchor.get('Path', ''), _media_source_id(anchor),
            playlist, version_filter_re, version_prefer,
            version_prefer_enabled)
        # No numbered episode is "current" here, so no key is forced to
        # the anchor version when token/prefer picked a sibling.
        filtered = _assemble(seq_keys, keyed, None,
                             token_hits, prefer, anchored)

    selected = {}
    for ep in filtered:
        selected.setdefault(episode_key(ep), ep)
    seen, result = set(), []
    for ep, key in zip(episodes, keys):
        if key is None:
            result.append(ep)
        elif key not in seen:
            seen.add(key)
            result.append(selected.get(key, ep))
    return result
