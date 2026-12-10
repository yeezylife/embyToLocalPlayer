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
  builtin), then ``version_prefer``, then the first source in server order.
  The same priority applies when the playing episode is an unnumbered
  special (the heuristic/builtin passes are then anchored at the first
  non-S0 numbered version with a path instead of the playing file; that
  anchor's naming therefore defines the heuristic template, so an atypical
  first version can steer the heuristic layer -- the user token still
  outranks it);
* with a configured filter the playlist is always completed to one entry
  per episode instead of being truncated; without any config and without a
  heuristic hit the list is left untouched rather than guessed at -- also
  when a special is playing, and a dangerous/invalid user regex counts as
  no config;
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
        # Absurd magnitudes are malformed data; keep an identity that
        # cannot trip Python's int<->str digit limit when formatted.
        return value if abs(value) <= 10 ** 18 else f'big:{value:x}'
    if isinstance(value, float):
        return int(value) if value.is_integer() and abs(value) <= 10 ** 18 \
            else value
    if isinstance(value, str):
        text = value.strip()
        if not _RE_INT_TEXT.fullmatch(text):
            return text
        sign = '-' if text.startswith('-') else ''
        digits = text.lstrip('+-').lstrip('0') or '0'
        if digits == '0':
            sign = ''
        # Normalize without int() so a 5000-digit string cannot raise;
        # short values still group with their int form via the f-string
        # in episode_key.
        return int(sign + digits) if len(digits) <= 18 else sign + digits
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
# (``(a+)+``) or overlapping alternation branches (``(a|aa)+``, including
# nested/optional/escaped spellings of it) -- and the match inputs are
# length-capped.  Polynomial patterns (``a*a*a*b``), ambiguous alternation
# beyond a shared literal prefix and quantified backreferences can still
# be slow; the rules come from the user's own ini,
# so the residual risk is a self-inflicted slowdown, bounded by the caps.
# Branch prefixes are compared case-folded (not just lowercased) so Unicode
# foldings such as ſ/s and ς/σ cannot hide an ambiguous alternation.
_MAX_TOKEN_TEXT = 2048
_MAX_PREFER_NAME = 512
_MAX_PATTERN_LEN = 2048
_RE_BRACE_QUANT = re.compile(r'\{(\d*)(?:,(\d*))?\}')
_RE_OCTAL = re.compile(r'[0-7]{1,3}')
_RE_GROUP_PREFIX = re.compile(
    r'\(\?(?:[:=!>]|<[=!]|P<[^>]*>|P=[^)]*\)|#[^)]*\)|[a-zA-Z-]*[:)])')
_WILD = object()  # alternation branch that can start with (almost) anything


def _quantifier_at(pattern, pos):
    """``(end, repeats, minimum, maximum)`` for a quantifier at ``pos``.

    ``repeats`` is True when the quantifier can match more than once
    (``+``, ``*``, ``{2,}`` ...); ``?`` and ``{1}`` cannot nest dangerously.
    ``maximum`` is ``None`` when unbounded.  Returns ``None`` when no
    quantifier starts at ``pos``.
    """
    if pos >= len(pattern):
        return None
    char = pattern[pos]
    if char == '+':
        return pos + 1, True, 1, None
    if char == '*':
        return pos + 1, True, 0, None
    if char == '?':
        return pos + 1, False, 0, 1
    if char == '{':
        match = _RE_BRACE_QUANT.match(pattern, pos)
        # ``{}`` (no digits, no comma) is a literal, not a quantifier;
        # ``{,}`` / ``{,n}`` omit the lower bound and mean ``{0,}`` /
        # ``{0,n}``.
        if match and (match.group(1) or match.group(2) is not None):
            # Cap absurd counts: only 0 / 1 / many matters here, and a
            # 5000-digit count must not trip the int digit limit.
            def count(digits):
                return int(digits) if len(digits) <= 9 else 10 ** 9
            minimum = count(match.group(1)) if match.group(1) else 0
            if match.group(2) is None:
                maximum = minimum
            elif match.group(2) == '':
                maximum = None
            else:
                maximum = count(match.group(2))
            repeats = maximum is None or maximum > 1
            return match.end(), repeats, minimum, maximum
    return None


def _is_variable_repeat(quant):
    """True when a quantifier can match a varying number of times.

    A fixed count (``{2}``, ``{4}``) cannot repartition the input, so it
    is not an inner repeat for nesting purposes; ``{,n}`` / ``{2,}`` can.
    """
    _end, repeats, minimum, maximum = quant
    return repeats and minimum != maximum


def _branches_overlap(branches):
    """True when two alternation branches can match a common prefix.

    A branch is a set of possible literal prefixes (an optional atom
    forks the set, so ``a?b`` yields ``{'b', 'ab'}``) or ``_WILD``.
    Prefix indexing keeps this linear in total prefix length even for
    expanded classes such as ``\\d{4}`` (10000 prefixes).
    """
    for i, left in enumerate(branches):
        for right in branches[i + 1:]:
            if left is _WILD or right is _WILD or '' in left or '' in right:
                return True
            right_prefixes = {text[:n] for text in right
                              for n in range(1, len(text) + 1)}
            for text in left:
                if text in right_prefixes or any(
                        text[:n] in right for n in range(1, len(text))):
                    return True
    return False


_ESCAPE_CHARS = {'n': '\n', 'r': '\r', 't': '\t', 'f': '\f',
                 'v': '\v', 'a': '\a'}


def _escape_atom(pattern, pos):
    """``(atom, end)`` for the escape at ``pos`` (a backslash).

    ``atom`` is a literal character (lowercased; user rules compile
    case-insensitively), ``_WILD`` for classes/backreferences, or ``None``
    for zero-width escapes.  Hex/octal/unicode escapes are decoded so
    ``\x61`` and ``\141`` are seen as the ``a`` they match, and the full
    escape is consumed so its digits are not mistaken for literals.
    """
    nxt = pattern[pos + 1:pos + 2]
    if not nxt:
        return _WILD, pos + 1
    if nxt in 'bBAZz':  # zero-width escapes start nothing
        return None, pos + 2
    if nxt == 'd':
        return frozenset('0123456789'), pos + 2
    if nxt == 's':
        return frozenset(' \t\n\r\f\v'), pos + 2
    if nxt in 'DwWS':
        return _WILD, pos + 2
    if nxt in 'xuU':
        width = {'x': 2, 'u': 4, 'U': 8}[nxt]
        digits = pattern[pos + 2:pos + 2 + width]
        if len(digits) == width and all(c in '0123456789abcdefABCDEF'
                                        for c in digits):
            try:
                return chr(int(digits, 16)).casefold(), pos + 2 + width
            except ValueError:
                pass
        return _WILD, pos + 2  # malformed; re.compile will reject it
    if nxt == 'N':
        close = pattern.find('}', pos + 2)
        return _WILD, close + 1 if pattern[pos + 2:pos + 3] == '{' \
            and close != -1 else pos + 2
    if nxt.isdigit():
        octal = _RE_OCTAL.match(pattern, pos + 1)
        # Three octal digits (or a leading zero) are a character escape;
        # anything else is a backreference, which can match almost
        # anything the group captured.
        if nxt == '0' or (octal and len(octal.group(0)) == 3):
            return chr(int(octal.group(0), 8)).casefold(), \
                pos + 1 + len(octal.group(0))
        return _WILD, pos + 2
    return _ESCAPE_CHARS.get(nxt, nxt).casefold(), pos + 2


def _note_atom(stack, atom, quant=None):
    """Record an atom in the innermost group's current branch prefixes.

    ``quant`` is the ``(minimum, maximum)`` of a quantifier following the
    atom: an optional atom forks the prefix set (the branch may skip it),
    a repeating atom adds a one-extra-repetition representative.
    """
    if not stack:
        return
    frame = stack[-1]
    if frame[4]:  # prefix already frozen by an earlier wild atom
        return
    current = frame[2]
    if atom is _WILD:
        if current == {''}:
            frame[2] = _WILD
        else:
            # The literal prefix so far still names how the branch
            # starts; freeze it instead of discarding it.
            frame[4] = True
        return
    if current is _WILD:
        return
    minimum, maximum = quant or (1, 1)
    if maximum == 0:
        return  # atom matches empty only; prefixes unchanged
    # ``atom`` is one literal string or a set of them (a character class
    # or a merged group); each repetition cross-multiplies the prefixes.
    atoms = atom if isinstance(atom, (set, frozenset)) else {atom}
    base = minimum if minimum > 0 else 1
    reps = {''}
    for _ in range(min(base, 4)):
        if len(reps) * len(atoms) > 10000:
            # Too many prefix combinations to enumerate; degrade to the
            # same conservative _WILD a negated class would produce.
            _note_atom(stack, _WILD)
            return
        reps = {rep + one for rep in reps for one in atoms}
    if len(current) * len(reps) > 20000:
        _note_atom(stack, _WILD)
        return
    variants = {prefix + rep for prefix in current for rep in reps}
    if minimum == 0:
        variants |= current
    if (maximum is None or maximum > base) and len(variants) * len(atoms) <= 20000:
        variants |= {prefix + rep + one for prefix in current
                     for rep in reps for one in atoms}
    variants = {prefix[:128] for prefix in variants}
    frame[2] = variants if len(variants) <= 10000 else _WILD


def _note_atom_at(stack, pattern, atom, end):
    """Note an atom ending at ``end``, peeking at its quantifier."""
    quant = _quantifier_at(pattern, end)
    _note_atom(stack, atom, quant[2:] if quant else None)


def _class_atom(pattern, pos):
    """``(atom, end)`` for the character class at ``pos`` (a ``[``).

    Small positive classes expand to their case-folded character set, so
    ``[0-9]p`` and ``720p`` are seen as the disjoint prefixes they are;
    negated, huge or escape-bearing classes stay ``_WILD``.
    """
    end = pos + 1
    negated = pattern[end:end + 1] == '^'
    if negated:
        end += 1
    if pattern[end:end + 1] == ']':
        end += 1
    start = end
    while end < len(pattern) and pattern[end] != ']':
        end += 2 if pattern[end] == '\\' else 1
    body = pattern[start:end]
    end = min(end + 1, len(pattern))
    if negated or '\\' in body or '[:' in body:
        return _WILD, end
    chars = set()
    i = 0
    while i < len(body):
        if i + 2 < len(body) and body[i + 1] == '-':
            lo, hi = ord(body[i]), ord(body[i + 2])
            if hi - lo > 64:
                return _WILD, end
            chars.update(chr(code).casefold()
                         for code in range(lo, hi + 1))
            i += 3
        else:
            chars.add(body[i].casefold())
            i += 1
        if len(chars) > 64:
            return _WILD, end
    return (frozenset(chars) if chars else _WILD), end


def is_dangerous_regex(pattern):
    """Heuristic catastrophic-backtracking check for user regexes.

    Returns True for quantified groups containing a variable quantifier
    or overlapping alternation branches, and for patterns over the length
    cap (which also keeps ``re.compile`` away from deep-nesting recursion
    in most cases).  Ambiguity propagates outward through nesting, so
    ``((a|aa))+$`` is caught just like ``(a|aa)+$``.  Atomic groups and
    possessive quantifiers commit their match, so they are not flagged.
    Conservative: a few safe patterns (e.g. ``(ab|a)+``) are rejected too,
    which the caller logs.
    """
    if not pattern:
        return False
    if not isinstance(pattern, str) or len(pattern) > _MAX_PATTERN_LEN:
        return True
    # Each frame: [has_inner_repeat, branch_prefixes, current_prefixes,
    #              has_ambiguous_alternation, prefix_frozen, kind]
    # kind is '', 'atomic' or 'lookaround'.  A branch's prefixes are a
    # set of literal strings or _WILD.
    stack = []
    pos, end = 0, len(pattern)
    while pos < end:
        char = pattern[pos]
        if char == '\\':
            atom, pos = _escape_atom(pattern, pos)
            if atom is not None:
                _note_atom_at(stack, pattern, atom, pos)
            continue
        if char == '[':
            atom, pos = _class_atom(pattern, pos)
            _note_atom_at(stack, pattern, atom, pos)
            continue
        if char == '(':
            prefix = _RE_GROUP_PREFIX.match(pattern, pos)
            if prefix and prefix.group(0).endswith(')'):
                pos = prefix.end()  # flag group / comment / backreference
                continue
            head = prefix.group(0) if prefix else '('
            kind = 'atomic' if head == '(?>' else \
                'lookaround' if head in ('(?=', '(?!', '(?<=', '(?<!') else ''
            stack.append([False, [], {''}, False, False, kind])
            pos = prefix.end() if prefix else pos + 1
            continue
        if char == ')':
            if not stack:
                return False  # unbalanced; re.compile will reject it anyway
            inner_repeat, branches, current, ambiguous, _frozen, kind = \
                stack.pop()
            branches.append(current)
            # Ambiguity inside this group makes every enclosing group
            # ambiguous too, quantified or not: ((a|aa))+$ must not slip
            # past by hiding the alternation one level down.  An atomic
            # group commits to its first match, so neither its ambiguity
            # nor its inner repeats can be repartitioned from outside.
            ambiguous = ambiguous or _branches_overlap(branches)
            if kind == 'atomic':
                inner_repeat = ambiguous = False
            pos += 1
            quant = _quantifier_at(pattern, pos)
            possessive = False
            if quant:
                pos = quant[0]
                suffix = pattern[pos:pos + 1]
                if suffix == '?':  # lazy suffix: still backtracks
                    pos += 1
                elif suffix == '+':  # possessive: commits, cannot repartition
                    possessive = True
                    pos += 1
                if quant[1] and not possessive \
                        and (inner_repeat or ambiguous):
                    return True
            if stack:
                if not possessive and (inner_repeat
                                       or (quant and _is_variable_repeat(quant))):
                    stack[-1][0] = True
                if ambiguous and not possessive:
                    stack[-1][3] = True
                # Merge the group's possible prefixes into the enclosing
                # branch, so a group-led branch is not just _WILD.
                if kind == 'lookaround':
                    _note_atom(stack, _WILD)
                elif any(branch is _WILD for branch in branches):
                    _note_atom(stack, _WILD, quant[2:] if quant else None)
                else:
                    group_prefixes = set().union(*branches)
                    _note_atom(stack, group_prefixes,
                               quant[2:] if quant else None)
            continue
        if char == '|':
            if stack:
                frame = stack[-1]
                frame[1].append(frame[2])
                frame[2] = {''}
                frame[4] = False
            pos += 1
            continue
        quant = _quantifier_at(pattern, pos)
        if quant:
            if _is_variable_repeat(quant) and stack:
                stack[-1][0] = True
            pos = quant[0]
            if pattern[pos:pos + 1] in ('?', '+'):  # lazy / possessive
                pos += 1
            continue
        if char in '^$':
            pos += 1
            continue
        _note_atom_at(stack, pattern,
                      _WILD if char == '.' else char.casefold(), pos + 1)
        pos += 1
    return False

def _path(ep):
    """Episode Path as a string; malformed non-str values count as absent."""
    path = ep.get('Path') if isinstance(ep, dict) else None
    return path if isinstance(path, str) else ''


def basename(path):
    if not isinstance(path, str):
        return ''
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
    left = left if isinstance(left, str) else ''
    right = right if isinstance(right, str) else ''
    if not left or not right:
        return False
    if left == right:
        return True
    return left.replace('\\', '/') == right.replace('\\', '/')


def _media_sources(ep):
    sources = ep.get('MediaSources') if isinstance(ep, dict) else None
    if not isinstance(sources, (list, tuple)):
        return []
    return [so for so in sources if isinstance(so, dict)]


def normalize_id(value):
    """Canonical string form of a scalar id, or ``None`` when absent.

    Server JSON may carry ids as numbers while the playback query carries
    them as strings (``123`` vs ``'123'``); identity comparisons must not
    depend on that accident.  Bools and non-scalars are not ids.
    """
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return str(value) if abs(value) <= 10 ** 18 else f'big:{value:x}'
    if isinstance(value, float):
        return str(int(value)) if value.is_integer() \
            and abs(value) <= 10 ** 18 else None
    if isinstance(value, str):
        return value.strip() or None
    return None


def _has_source_id(ep, media_source_id):
    target = normalize_id(media_source_id)
    if target is None:
        return False
    for so in _media_sources(ep):
        source_id = normalize_id(so.get('Id'))
        if source_id is not None:
            if source_id == target:
                return True
        elif normalize_id(ep.get('Id')) == target:
            # A source without its own Id is identified by its item id
            # (the same fallback parse_item uses for the stream URL), so
            # the filter and the parser agree on who is playing.
            return True
    return False


def _path_matches(ep, file_path):
    return paths_equal(_path(ep), file_path) or any(
        paths_equal(so.get('Path'), file_path)
        for so in _media_sources(ep))


def find_current(episodes, file_path, media_source_id):
    """Locate the playing episode.

    An explicit media source id names the version actually playing, so it
    wins whenever it matches an entry: ``file_path`` may still point at
    the default version (strm multi-version) or have been rewritten by a
    mount/path translation.  The exact path is the fallback when no id
    matches, and disambiguates when several entries share one source id.
    A shared id with no path match is ambiguous -- guessing the first
    entry could swap in a sibling version or another episode entirely,
    so it counts as not found and the caller leaves the list untouched.
    """
    by_id = [ep for ep in episodes if _has_source_id(ep, media_source_id)]
    if by_id:
        matched = next((ep for ep in by_id
                        if _path_matches(ep, file_path)), None)
        if matched is not None:
            return matched
        return by_id[0] if len(by_id) == 1 else None
    return next((ep for ep in episodes if _path_matches(ep, file_path)),
                None)

def dedup_keys(keys):
    return list(dict.fromkeys(keys))


def shortest_episode(same_episode):
    """Return ``(shortest_item, is_real_raw)`` for one episode's versions.

    Versions without a path are ignored: an empty basename is the
    shortest possible name and its empty stem is a prefix of everything,
    which would otherwise crown a pathless alternate as the raw master.
    """
    if not same_episode:
        return None
    named = [ep for ep in same_episode if basename(_path(ep))]
    if not named:
        return same_episode[0], False
    shortest = min(named, key=lambda ep: len(basename(_path(ep))))
    shortest_stem = stem(_path(shortest))
    is_real_raw = bool(shortest_stem) and all(
        basename(_path(ep)).startswith(shortest_stem) for ep in named)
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
    except (re.error, RecursionError, OverflowError):
        return None
    if not template.fullmatch(current_stem):
        return None

    groups = {}
    for ep in episodes:
        groups.setdefault(episode_key(ep), []).append(ep)

    matched = []
    for key in seq_keys:
        candidates = [ep for ep in groups.get(key, ())
                      if template.fullmatch(stem(_path(ep)))]
        if len(candidates) == 1:
            matched.append(candidates[0])

    if not any(paths_equal(_path(ep), file_path) or ep == ep_current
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
            matched = [ep for ep in data if rule in _path(ep)]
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
    except (re.error, RecursionError, OverflowError):
        return None
    text = text[:_MAX_TOKEN_TEXT] if isinstance(text, str) else ''
    # An empty alternative (``a||b``) matches everywhere and would make
    # every version a token hit; empty matches carry no signal.
    return dedup_keys(match.group(0).lower()
                      for match in regex.finditer(text) if match.group(0))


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
        if not isinstance(rule, str):
            continue
        rule = rule.strip().strip('|').strip()
        if not rule or is_dangerous_regex(rule):
            continue
        try:
            compiled = re.compile(rule, re.I)
        except (re.error, RecursionError, OverflowError):
            continue
        if compiled.search(''):
            # A rule that matches the empty string (``a|`` after the
            # strip above is salvaged, but ``a*`` / ``(?:)`` are not)
            # hits every name and would arbitrarily collapse each
            # episode to its first version.
            continue
        patterns.append(compiled)
    if not patterns:
        # Every rule was dangerous/invalid: behave as unconfigured
        # instead of arbitrarily collapsing to first sources.
        return None

    result = []
    for key, sources in groups.items():
        if len(sources) == 1:
            result.append(sources[0])
            continue
        if key == current_key:
            # Identity first: the played path may have been rewritten by a
            # mount/path translation and no longer match any source.
            by_id = [ep for ep in sources
                     if _has_source_id(ep, media_source_id)]
            pool = by_id or sources
            result.append(next((ep for ep in pool
                                if _path_matches(ep, file_path)),
                               pool[0]))
            continue
        if key in success_map:
            result.append(success_map[key])
            continue

        # Match each name on its own: a rule like ".*remux" must not latch
        # onto the first source through a joined string.
        picked = next((ep for pattern in patterns for ep in sources
                       if pattern.search(
                           basename(_path(ep))[:_MAX_PREFER_NAME].lower())),
                      sources[0])
        result.append(picked)
    return result


def _heuristic_partial(episodes, keys, seq_keys, ep_anchor, file_path,
                       force_anchor=False):
    """Filename-heuristic selection (template over raw), one per key.

    Only keys a heuristic actually decided are returned; filling the rest
    is the caller's layered assembly, so ``version_prefer`` can still win
    keys no heuristic covered.  ``force_anchor`` pins the anchor's key to
    the anchor episode itself (numbered playback: never swap the version
    actually playing); when a special is playing the anchor is merely the
    first numbered version, so its key is decided like any other.
    """
    anchor_key = episode_key(ep_anchor)
    raw_partial = []
    if keys.count(anchor_key) > 1:
        group = [ep for ep, key in zip(episodes, keys) if key == anchor_key]
        found = shortest_episode(group)
        if found and found[1] and paths_equal(_path(found[0]),
                                              file_path):
            raw_partial = filter_by_raw_name(episodes)
    template = template_match(episodes, ep_anchor, seq_keys, file_path)
    partial_by_key = {episode_key(ep): ep for ep in raw_partial}
    partial_by_key.update(
        {episode_key(ep): ep for ep in (template[1] if template else [])})
    if force_anchor and partial_by_key:
        partial_by_key[anchor_key] = ep_anchor
    return [partial_by_key[key] for key in seq_keys if key in partial_by_key]


def version_filter(episodes, file_path, media_source_id='', playlist=False,
                   version_filter_re='', version_prefer=(), version_prefer_enabled=True):
    """Collapse a season's episodes to one file per episode.

    ``episodes`` are raw Emby items (``Path`` / ``MediaSources`` /
    ``ParentIndexNumber`` / ``IndexNumber``).  Returns a new list; the input
    is never mutated.
    """
    if playlist:
        return list(episodes)
    file_path = file_path if isinstance(file_path, str) else ''
    version_filter_re = version_filter_re \
        if isinstance(version_filter_re, str) else ''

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
    # The template pass works even with no version_filter regex configured.
    partial = _heuristic_partial(episodes, keys, seq_keys, ep_current,
                                 file_path, force_anchor=True)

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
               if tokens and all(token in _path(ep).lower()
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
        # no playing numbered version to anchor on.  The priority is the
        # same as numbered playback -- user token extracted from the
        # special's path, then filename heuristics (template/raw and,
        # with a configured filter, builtin) anchored at the first
        # non-S0 numbered version with a path, then version_prefer --
        # and so is the no-signal rule: without a configured filter, a
        # token hit, a heuristic hit or a usable prefer rule, the
        # duplicates are left untouched rather than arbitrarily
        # collapsed.  A dangerous or invalid filter regex counts as
        # unconfigured.  The anchor is a naming sample, not a playing
        # version: if the first version happens to be atypical (say the
        # 720p file listed first), the heuristic layer follows it and
        # still outranks version_prefer, exactly as the playing file's
        # naming does for numbered playback.
        keyed_keys = [episode_key(ep) for ep in keyed]
        seq_keys = dedup_keys(keyed_keys)
        ver_re = version_filter_re.strip().strip('|') \
            if isinstance(version_filter_re, str) else ''
        tokens = extract_filter_tokens(ver_re, file_path) if ver_re else []
        if tokens is None:
            ver_re, tokens = '', []
        ep_data = [ep for ep in keyed
                   if tokens and all(token in _path(ep).lower()
                                     for token in tokens)]
        token_hits = _unambiguous(ep_data)

        def is_regular(ep):
            parent = _key_part(ep.get('ParentIndexNumber'))
            return isinstance(parent, int) and parent > 0

        anchor = next((ep for ep in keyed if _path(ep) and is_regular(ep)),
                      next((ep for ep in keyed if _path(ep)), keyed[0]))
        anchor_path = _path(anchor)
        heuristic = _heuristic_partial(
            keyed, keyed_keys, seq_keys, anchor, anchor_path)
        builtin_res = []
        if ver_re:
            # Mirror numbered playback: the builtin pass only runs with
            # a configured filter, and the stronger heuristic (more keys
            # covered) ranks first.
            _, builtin_res = _builtin_pass(
                keyed, keyed, anchor, seq_keys, seq_keys,
                _name_rules(anchor_path))
        if len(heuristic) >= len(builtin_res):
            primary, secondary = heuristic, builtin_res
        else:
            primary, secondary = builtin_res, heuristic
        prefer = version_prefer_for_playlist(
            keyed_keys, keyed, _success_map(token_hits, heuristic), '',
            file_path, version_prefer, version_prefer_enabled)
        if not ver_re and not token_hits and not heuristic and not prefer:
            return list(episodes)
        # No numbered episode is "current" here, so no key is forced to
        # the anchor version when token/prefer picked a sibling.
        filtered = _assemble(seq_keys, keyed, None,
                             token_hits, primary, secondary, prefer)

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
