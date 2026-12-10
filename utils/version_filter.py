"""Multi-version playlist filtering.

When a season exposes several files per episode (e.g. ``S01E01.mkv`` and
``S01E01 - VCB.mkv``), the playlist must collapse them to one entry per
episode.  The original implementation lived inline in ``data_parser`` and only
ran when ``[playlist] version_filter`` was configured.  This module ports the
more complete Rust implementation:

* a template pass derives a season/episode-agnostic regex from the played
  file's stem, so derivation variants collapse even without any config;
* ``version_prefer`` applies when no filter regex is configured;
* every heuristic degrades safely to "current episode only" or "leave the
  list untouched", never raising on malformed server data;
* path comparisons tolerate ``/`` vs ``\\`` differences between Emby and the
  userscript;
* grouping is dict-based (O(n)) instead of repeated list scans.

The module is pure: it never reads the config or performs I/O, which keeps it
unit-testable.
"""

import re
from collections import Counter

_SEASON_EP_PH = '\x01SEASON_EP\x01'
_EP_PH = '\x01EP\x01'

_RE_SEASON_EP = re.compile(r's\d+[-_ ]*e\d+', re.I)
# The lookbehind keeps titles like "The100" from yielding an "e100" marker.
_RE_EP = re.compile(r'(?<![A-Za-z])ep?\d+', re.I)
_RE_ZH_EP = re.compile(r'第?\s*\d+\s*[话話集期]')
_RE_CLEAN_PATH = re.compile(r'E\d\d?', re.I)


def _key_part(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return value


def episode_key(ep):
    """``ParentIndexNumber-IndexNumber`` or ``None`` when either is missing.

    Numeric strings are normalized so ``"01"`` and ``1`` group together.
    """
    parent = ep.get('ParentIndexNumber')
    index = ep.get('IndexNumber')
    if parent is None or index is None:
        return None
    return f'{_key_part(parent)}-{_key_part(index)}'


def basename(path):
    path = path or ''
    cut = max(path.rfind('/'), path.rfind('\\'))
    return path[cut + 1:]


def stem(path):
    name = basename(path)
    head, sep, _ = name.rpartition('.')
    return head if sep and head else name


def paths_equal(left, right):
    """Path equality tolerant of platform separator differences."""
    left, right = left or '', right or ''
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

    A unique media source id wins (two entries can share one Path); when the
    id is shared by several entries (legacy shape), the path disambiguates.
    """
    by_id = [ep for ep in episodes
             if media_source_id and _media_source_id(ep) == media_source_id]
    if len(by_id) == 1:
        return by_id[0]
    for ep in episodes:
        if paths_equal(ep.get('Path') or '', file_path) \
                or paths_equal(_media_source_path(ep), file_path):
            return ep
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
        try:
            index_num = int(index)
        except (TypeError, ValueError):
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
    """Deduplicated lowercased regex matches, or ``None`` for a bad pattern."""
    pattern = (pattern or '').strip().strip('|').replace('\r', '').replace('\n', '')
    if not pattern:
        return []
    try:
        regex = re.compile(pattern, re.I)
    except re.error:
        return None
    return dedup_keys(match.group(0).lower() for match in regex.finditer(text or ''))


def _fallback(builtin_res, ep_current):
    return builtin_res or [ep_current]


def _merge_by_key(prefer, matched, seq_keys):
    """Merge non-contiguous matches with prefer, preserving seq_keys order."""
    by_key = {}
    for ep in matched:
        by_key.setdefault(episode_key(ep), ep)
    for ep in prefer:
        by_key.setdefault(episode_key(ep), ep)
    return [by_key[key] for key in seq_keys if key in by_key]


def _success_map(partial, ep_data=()):
    """(key, episode) pairs the prefer pass must not override.

    Partial selections (template / raw-name) come first; from the token
    pass only unambiguous hits count, so an episode with two matching
    versions still falls through to ``version_prefer``.
    """
    counts = Counter(episode_key(ep) for ep in ep_data)
    pairs = [(episode_key(ep), ep) for ep in partial]
    pairs += [(episode_key(ep), ep) for ep in ep_data
              if counts[episode_key(ep)] == 1]
    return pairs


def _fill_missing_keys(matched, episodes, seq_keys):
    """One episode per key: matches win, unmatched keys take the first source."""
    by_key = {episode_key(ep): ep for ep in matched}
    for ep in episodes:
        by_key.setdefault(episode_key(ep), ep)
    return [by_key[key] for key in seq_keys if key in by_key]


def version_prefer_for_playlist(cur_list, eps_data, ep_success_map=None, current_key='',
                                file_path='', rules=(), enabled=True, media_source_id=''):
    """Choose one version per episode key for the playlist.

    Priority: a single version; the version actually playing for the current
    key; a version already selected by the filter pass; then the first
    ``version_prefer`` regex that matches the joined basenames.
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
                       if pattern.search(basename(ep.get('Path', '')).lower())),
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
        # Unnumbered specials stay put; the numbered episodes still collapse.
        keyed = [ep for ep, key in zip(episodes, keys) if key is not None]
        filtered = version_filter(keyed, file_path, media_source_id, playlist,
                                  version_filter_re, version_prefer,
                                  version_prefer_enabled)
        if len(filtered) == len(keyed):
            return list(episodes)
        selected = {episode_key(ep): ep for ep in filtered}
        seen, result = set(), []
        for ep, key in zip(episodes, keys):
            if key is None:
                result.append(ep)
            elif key not in seen:
                seen.add(key)
                result.append(selected.get(key, ep))
        return result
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

    # Files derived from a raw original (S01E01.mkv -> S01E01 - ver.mkv).
    # A partial raw selection feeds the merge below instead of truncating
    # the playlist at the first unclean episode.
    raw_partial = []
    if curr_count > 1:
        group = [ep for ep, key in zip(episodes, keys) if key == current_key]
        found = shortest_episode(group)
        if found and found[1] and paths_equal(found[0].get('Path', ''), file_path):
            raw = filter_by_raw_name(episodes)
            if _one_per_key(raw, seq_keys):
                return _in_key_order(raw, seq_keys)
            raw_partial = raw

    # Template pass: works even when no version_filter regex is configured.
    template_partial = []
    template = template_match(episodes, ep_current, seq_keys, file_path)
    if template:
        kind, matched = template
        if kind == 'full':
            return matched
        template_partial = matched

    # One selection per key from the partial passes; template wins over raw.
    partial_by_key = {episode_key(ep): ep for ep in raw_partial}
    partial_by_key.update({episode_key(ep): ep for ep in template_partial})
    if partial_by_key:
        # Gap filling must never swap the playing version for a sibling.
        partial_by_key[current_key] = ep_current
    partial = [partial_by_key[key] for key in seq_keys if key in partial_by_key]

    ver_re = version_filter_re.strip().strip('|')
    tokens = extract_filter_tokens(ver_re, file_path) if ver_re else []
    if tokens is None:
        # A broken regex behaves like no regex (the caller logs it), so the
        # template/prefer result is not thrown away.
        ver_re, tokens = '', []

    if not ver_re:
        prefer = version_prefer_for_playlist(
            keys, episodes, _success_map(partial), current_key, file_path,
            version_prefer, version_prefer_enabled,
            media_source_id=media_source_id)
        if prefer:
            return _merge_by_key(prefer, partial, seq_keys) if partial else prefer
        if partial:
            # Fill the gaps with any source rather than dropping those
            # episodes or repeating the ones already collapsed.
            return _fill_missing_keys(partial, episodes, seq_keys)
        return list(episodes)

    builtin_kind, builtin_res = _builtin_pass(
        episodes, eps_after, ep_current, seq_keys, cut_keys, _name_rules(file_path))
    if builtin_kind == 'full':
        return builtin_res

    ep_data = [ep for ep in episodes
               if tokens and all(token in ep.get('Path', '').lower()
                                 for token in tokens)]
    if _one_per_key(ep_data, seq_keys):
        return _in_key_order(ep_data, seq_keys)

    prefer = version_prefer_for_playlist(
        keys, episodes, _success_map(partial, ep_data), current_key, file_path,
        version_prefer, version_prefer_enabled,
        media_source_id=media_source_id)
    seq_res = sequence_from_current(ep_data, ep_current, cut_keys) if ep_data else []

    if partial and len(partial) >= len(seq_res) \
            and len(partial) >= len(builtin_res):
        return _merge_by_key(prefer, partial, seq_keys) if prefer \
            else _fill_missing_keys(partial, episodes, seq_keys)

    filter_res = seq_res if len(seq_res) > len(builtin_res) else builtin_res
    if prefer:
        # Merge by key: prefer fills every gap, so no episode is dropped
        # or duplicated when the filter result is non-contiguous.
        return _merge_by_key(prefer, filter_res, seq_keys) \
            if len(filter_res) > 1 else prefer
    if len(filter_res) > 1:
        return _fill_missing_keys(filter_res, episodes, seq_keys)
    return _fallback(filter_res, ep_current)
