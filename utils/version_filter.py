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

JOIN = '_|_'

_SEASON_EP_PH = '\x01SEASON_EP\x01'
_EP_PH = '\x01EP\x01'

_RE_SEASON_EP = re.compile(r's\d+[-_ ]*e\d+', re.I)
_RE_EP = re.compile(r'ep?\d+', re.I)
_RE_ZH_EP = re.compile(r'第?\s*\d+\s*[话話集期]')
_RE_CLEAN_PATH = re.compile(r'E\d\d?', re.I)


def episode_key(ep):
    """``ParentIndexNumber-IndexNumber`` or ``None`` when either is missing."""
    parent = ep.get('ParentIndexNumber')
    index = ep.get('IndexNumber')
    if parent is None or index is None:
        return None
    return f'{parent}-{index}'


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
    """Locate the playing episode by path, falling back to media source id."""
    for ep in episodes:
        path = ep.get('Path') or ''
        if paths_equal(path, file_path) or paths_equal(_media_source_path(ep), file_path):
            return ep
    if media_source_id:
        for ep in episodes:
            if _media_source_id(ep) == media_source_id:
                return ep
    return None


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


def sequence_from_current(ep_data, ep_current, cut_keys):
    """Episodes from the current one whose keys stay in lock-step with cut_keys."""
    if len(cut_keys) == 1:
        return [ep_current]
    start = next((i for i, ep in enumerate(ep_data) if ep == ep_current), None)
    if start is None:
        return []
    tail = ep_data[start:]
    return [ep for ep, key in zip(tail, cut_keys) if episode_key(ep) == key]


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
            if len(matched) == len(keys) and len(keys) > 1:
                return 'full', matched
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


def _merge_prefer(prefer, filter_res, seq_keys):
    """Splice filter_res into prefer between its first and last key."""
    first_key = episode_key(filter_res[0]) if filter_res else None
    last_key = episode_key(filter_res[-1]) if filter_res else None
    index = {key: i for i, key in enumerate(seq_keys)}
    first = index.get(first_key, 0)
    last = index.get(last_key, 0)
    return prefer[:first] + list(filter_res) + prefer[last + 1:]


def _merge_by_key(prefer, matched, seq_keys):
    """Merge non-contiguous matches with prefer, preserving seq_keys order."""
    by_key = {}
    for ep in matched:
        by_key.setdefault(episode_key(ep), ep)
    for ep in prefer:
        by_key.setdefault(episode_key(ep), ep)
    return [by_key[key] for key in seq_keys if key in by_key]


def _fill_missing_keys(matched, episodes, seq_keys):
    """One episode per key: matches win, unmatched keys take the first source."""
    by_key = {episode_key(ep): ep for ep in matched}
    for ep in episodes:
        by_key.setdefault(episode_key(ep), ep)
    return [by_key[key] for key in seq_keys if key in by_key]


def version_prefer_for_playlist(cur_list, eps_data, ep_success_map=None, current_key='',
                                file_path='', rules=(), enabled=True):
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
            result.append(next((ep for ep in sources
                                if paths_equal(ep.get('Path', ''), file_path)
                                or paths_equal(_media_source_path(ep), file_path)),
                               sources[0]))
            continue
        if key in success_map:
            result.append(success_map[key])
            continue

        names = JOIN.join(basename(ep.get('Path', '')).lower() for ep in sources)
        picked = sources[0]
        for pattern in patterns:
            found = pattern.search(names)
            if not found:
                continue
            index = names[:found.start()].count(JOIN)
            picked = sources[min(index, len(sources) - 1)]
            break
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
        return list(episodes)
    seq_keys = dedup_keys(keys)
    if len(seq_keys) == len(episodes):
        return list(episodes)

    ep_current = find_current(episodes, file_path, media_source_id)
    if ep_current is None:
        return list(episodes)
    current_key = episode_key(ep_current)
    curr_count = keys.count(current_key)
    curr_raw_index = keys.index(current_key)

    # Only the current episode is multi-version: collapse and we are done.
    if curr_count > 1:
        trimmed = [ep for i, ep in enumerate(episodes)
                   if not (curr_raw_index < i < curr_raw_index + curr_count)]
        trimmed[curr_raw_index] = ep_current
        if len(trimmed) == len(seq_keys):
            return trimmed

    cut_keys = seq_keys[seq_keys.index(current_key):]
    cut_key_set = set(cut_keys)
    eps_after = [ep for ep in episodes if episode_key(ep) in cut_key_set]

    # Files derived from a raw original (S01E01.mkv -> S01E01 - ver.mkv).
    if curr_count > 1:
        group = episodes[curr_raw_index:curr_raw_index + curr_count]
        found = shortest_episode(group)
        if found and found[1] and paths_equal(found[0].get('Path', ''), file_path):
            raw = filter_by_raw_name(episodes)
            current_index = next((i for i, ep in enumerate(raw) if ep == ep_current), None)
            if current_index is not None and raw[current_index + 1:]:
                return raw

    # Template pass: works even when no version_filter regex is configured.
    template_partial = []
    template = template_match(episodes, ep_current, seq_keys, file_path)
    if template:
        kind, matched = template
        if kind == 'full':
            return matched
        template_partial = matched

    ver_re = version_filter_re.strip().strip('|')

    if not ver_re:
        success_map = [(episode_key(ep), ep) for ep in template_partial]
        prefer = version_prefer_for_playlist(
            keys, episodes, success_map, current_key, file_path,
            version_prefer, version_prefer_enabled)
        if prefer:
            return _merge_by_key(prefer, template_partial, seq_keys) \
                if template_partial else prefer
        if template_partial:
            # The template matched only part of the season. Fill the gaps with
            # any source rather than dropping those episodes or repeating the
            # ones that already collapsed to a single version.
            return _fill_missing_keys(template_partial, episodes, seq_keys)
        return list(episodes)

    builtin_kind, builtin_res = _builtin_pass(
        episodes, eps_after, ep_current, seq_keys, cut_keys, _name_rules(file_path))
    if builtin_kind == 'full':
        return builtin_res

    tokens = extract_filter_tokens(ver_re, file_path)
    if tokens is None:
        return _fallback(builtin_res, ep_current)

    if tokens:
        ep_data = [ep for ep in episodes
                   if all(token in ep.get('Path', '').lower() for token in tokens)]
    else:
        ep_data = []

    if len(ep_data) == len(seq_keys):
        return ep_data

    success_map = [(episode_key(ep), ep) for ep in ep_data]
    success_map.extend((episode_key(ep), ep) for ep in template_partial)
    prefer = version_prefer_for_playlist(
        keys, episodes, success_map, current_key, file_path,
        version_prefer, version_prefer_enabled)

    if not ep_data:
        if not prefer:
            best = template_partial if len(template_partial) > len(builtin_res) else builtin_res
            return _fallback(best, ep_current)
        seq_res = []
    else:
        seq = sequence_from_current(ep_data, ep_current, cut_keys)
        if not prefer:
            best = template_partial if len(template_partial) > len(builtin_res) else builtin_res
            if len(seq) >= 2 and len(seq) > len(best):
                return seq
            return _fallback(best, ep_current)
        seq_res = seq

    if template_partial and len(template_partial) >= len(seq_res) \
            and len(template_partial) >= len(builtin_res):
        return _merge_by_key(prefer or [], template_partial, seq_keys)

    filter_res = seq_res if len(seq_res) > len(builtin_res) else builtin_res
    if len(filter_res) <= 1:
        return prefer or filter_res
    return _merge_prefer(prefer or [], filter_res, seq_keys)
