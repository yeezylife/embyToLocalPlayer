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

import functools
import math
import re
import unicodedata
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
# Signs may be spelled fullwidth (``＋`` / ``－``) or with the Unicode
# minus (``−``), just as the digits may be non-ASCII decimal digits.
_RE_INT_TEXT = re.compile(r'[+\-＋－−]?\d+')
_INT_SIGNS = '+-＋－−'
_INT_NEGATIVE_SIGNS = '-－−'


def _int_to_decimal(value):
    """Exact decimal string for an int of any magnitude.

    ``str()`` raises past Python's int<->str digit limit (4300 digits by
    default); chunked division keeps absurd server values (``10**5000``)
    formattable, and the result is the canonical decimal form a numeric
    string of the same value normalizes to, so the int and string
    spellings of one number always share an identity.
    """
    if abs(value) <= 10 ** 18:
        return str(value)
    sign = '-' if value < 0 else ''
    value = abs(value)
    chunks = []
    while value:
        value, chunk = divmod(value, 10 ** 18)
        chunks.append(chunk)
    head, *tail = reversed(chunks)
    return sign + str(head) + ''.join(f'{chunk:018d}' for chunk in tail)


def _canonical_int_text(text):
    """Canonical decimal form of a ``[+-]?digits`` string, or ``None``.

    Unicode decimal digits canonicalize by value (fullwidth ``１２３``
    is ``123``) and fullwidth/Unicode-minus signs fold to ASCII, so
    an id and an episode number spelled with them agree with their
    ASCII forms everywhere this is used.
    """
    text = text.strip()
    if not _RE_INT_TEXT.fullmatch(text):
        return None
    sign = '-' if text[:1] in _INT_NEGATIVE_SIGNS else ''
    digits = ''.join(str(int(char)) for char in text.lstrip(_INT_SIGNS))
    digits = digits.lstrip('0') or '0'
    return digits if digits == '0' else sign + digits


def _key_part(value):
    """Normalize one season/episode number for grouping.

    Ints and plain numeric strings (``"01"``, ``" 2 "``) group together, as
    does an integral float -- at any magnitude, so ``10**30``, ``"1"``
    followed by 30 zeros and ``float(10**30)``'s exact integer value all
    share one identity.  Everything else keeps its own identity: a
    fractional special (``1.5``) must not merge into E01 and ``"1_0"`` is
    not episode 10 (``int()`` would accept the underscore).  Non-scalars
    (lists, dicts, bools, ``None``) return ``None``: they are malformed
    data, not a number, and formatting them could raise (a list holding
    ``10**5000`` trips the digit limit through ``repr``).
    """
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value if abs(value) <= 10 ** 18 else _int_to_decimal(value)
    if isinstance(value, float):
        if not math.isfinite(value):
            return None
        if not value.is_integer():
            return value
        return int(value) if abs(value) <= 10 ** 18 \
            else _int_to_decimal(int(value))
    if isinstance(value, str):
        canonical = _canonical_int_text(value)
        if canonical is None:
            return value.strip()
        # Short values group with their int form via the f-string in
        # episode_key; longer ones stay canonical decimal strings, which
        # is exactly what the int form produces above.
        return int(canonical) if len(canonical.lstrip('-')) <= 18 \
            else canonical
    return None


def episode_key(ep):
    """``ParentIndexNumber-IndexNumber`` or ``None`` when unnumbered.

    ``None``, empty/blank strings, bools, non-finite floats and
    non-scalar values count as unnumbered (specials), so they are
    preserved individually instead of being folded into a numbered
    episode or into each other.  A non-dict episode is unnumbered too:
    malformed server data never raises.
    """
    if not isinstance(ep, dict):
        return None
    parent = _key_part(ep.get('ParentIndexNumber'))
    index = _key_part(ep.get('IndexNumber'))
    if parent is None or index is None:
        return None
    if isinstance(parent, str) and not parent:
        return None
    if isinstance(index, str) and not index:
        return None
    return f'{parent}-{index}'


# User regexes (version_filter / version_prefer) run on the playback-start
# path, so a catastrophic-backtracking pattern would hang startup with no
# log line.  The guard below is a heuristic, not a proof: it rejects the
# classic shapes -- a quantified group that itself contains a quantifier
# or an optional atom (``(a+)+``, ``(aa?)+``) or overlapping alternation
# branches (``(a|aa)+``, including nested/optional/escaped/verbose
# spellings of it) -- and the match inputs are length-capped.  It also
# scores sequential ambiguity: a run of overlapping variable-length
# elements (``a*a*a*b``, ``.*.*.*remux``, ``(a|aa)?`` repeated) is
# polynomial in the input length, and at the 512-character prefer cap
# three unbounded elements already take seconds, so runs past the
# budget in _run_score are rejected even though no group is quantified.
# Two unbounded elements (``.*remux.*``, ``\d+.*720p``) stay allowed:
# quadratic, milliseconds at filename lengths.  Ambiguous alternation
# beyond a shared literal prefix and quantified backreferences can
# still be slow; the rules come from the user's own ini, so the
# residual risk is a self-inflicted slowdown.  Branch prefixes are
# compared after folding each character for case (honouring scoped
# ``(?-i:...)`` / ``(?a:...)`` flags) and matching digit/space classes
# against the literal characters they cover, so spellings such as ſ/s,
# ς/σ, ı/i or ``\d`` against a fullwidth digit cannot hide an ambiguous
# alternation; the guard's own work is globally budget-capped so a
# crafted pattern cannot stall it either (past the budget the verdict
# is conservatively dangerous).
_MAX_TOKEN_TEXT = 2048
_MAX_PREFER_NAME = 512
_MAX_PATTERN_LEN = 2048
# Brace-quantifier counts are ASCII digits only in Python re: a
# ``{١,٢}`` is literal text, not a quantifier, so the guard must not
# read it as one either.
_RE_BRACE_QUANT = re.compile(r'\{([0-9]*)(?:,([0-9]*))?\}')
_RE_OCTAL = re.compile(r'[0-7]{1,3}')
_WILD = object()  # alternation branch that can start with (almost) anything
_BACKREF = object()  # backreference atom: variable length, any alphabet


def _quantifier_at(pattern, pos):
    """``(end, repeats, minimum, maximum)`` for a quantifier at ``pos``.

    ``repeats`` is True when the quantifier can match more than once
    (``+``, ``*``, ``{2,}`` ...); ``?``/``{0,1}`` cannot repeat by
    themselves but still vary the matched length (see
    :func:`_is_variable_length`).  ``maximum`` is ``None`` when
    unbounded.  Returns ``None`` when no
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


def _quantifier_after(pattern, pos, flags):
    """Quantifier following an atom/group, skipping verbose space.

    In verbose mode ``aa ?`` quantifies the second ``a`` and
    ``(aa) +`` quantifies the group, so peeking only at the very
    next character would miss the quantifier (the lazy/possessive
    suffix, by contrast, cannot be space-separated).
    """
    if 'x' in flags:
        while pos < len(pattern):
            if pattern[pos] in ' \t\n\r\f\v':
                pos += 1
            elif pattern[pos] == '#':
                newline = pattern.find('\n', pos)
                pos = len(pattern) if newline == -1 else newline + 1
            else:
                break
    return _quantifier_at(pattern, pos)


def _is_variable_repeat(quant):
    """True when a quantifier can match a varying number of times.

    A fixed count (``{2}``, ``{4}``) cannot repartition the input, so it
    is not an inner repeat for nesting purposes; ``{,n}`` / ``{2,}`` can.
    """
    _end, repeats, minimum, maximum = quant
    return repeats and minimum != maximum


def _is_variable_length(quant):
    """True when a quantifier lets its atom match two different lengths.

    Unlike :func:`_is_variable_repeat` this includes the optional forms
    ``?`` / ``{0,1}`` / ``{,1}``: an optional atom inside a quantified
    group (``(aa?)+``, ``((a)?a)+``) repartitions the input just as
    exponentially as a nested ``+`` does, because each iteration may or
    may not consume the atom.
    """
    _end, _repeats, minimum, maximum = quant
    return minimum != maximum


# Branch prefixes are compared after folding each character to a
# canonical representative of everything the effective flags would
# also match, so an ambiguous alternation cannot hide behind a
# Unicode spelling: ``ı``/``İ`` fold to ``i`` (``casefold`` alone
# leaves ``ı`` untouched and expands ``İ`` to two code points, yet
# ``re.I`` matches all of ``i I ı İ`` against each other).  Only a
# length-1 fold is used: a multi-character ``casefold`` expansion
# (``ß`` -> ``ss``, ``ﬀ`` -> ``ff``) is not something ``re.I`` ever
# matches, so those characters fold by ``lower`` instead and stay
# distinct from the expansion, while the true pair ``ẞ``/``ß``
# still folds together.  Scoped flags are honoured: under
# ``(?-i:...)`` nothing folds, and under ``(?a:...)`` only ASCII
# letters fold.  Digits and whitespace keep their own identity
# (fullwidth ``５`` is not ``5``); the digit/space classes below
# are sentinels that match the literal characters they cover.
_FOLD_SPECIAL = {'ı': 'i', 'İ': 'i'}
# ``\d`` / ``\s`` (and classes covering every digit / whitespace)
# are one sentinel character in branch prefixes, not an enumerated
# set: enumerating made ``\d{4}`` explode the prefix set and reject
# ``(\d{4}|720p)+``.  The ASCII forms (``(?a:\d)``, ``[0-9]``)
# get their own sentinels, so they do not claim to match ``５`` or
# ``\xa0``.  _branches_overlap compares sentinels against literal
# characters (and against each other) by compatibility, never by
# expansion.  A literal sentinel character in a user pattern
# collides with the class meaning -- conservative only (it can add
# a false overlap, never hide a real one).
_DIGIT_SENTINEL = '\ue000'
_SPACE_SENTINEL = '\ue001'
_ASCII_DIGIT_SENTINEL = '\ue002'
_ASCII_SPACE_SENTINEL = '\ue003'
_WORD_SENTINEL = '\ue005'
_ASCII_WORD_SENTINEL = '\ue006'
# A prefix ending in this marker is open-ended: the branch can
# continue arbitrarily past the literal part (an unbounded repeat,
# a wild atom, or a repetition too large to enumerate exactly).
# Everything after the marker is ignored, which over-approximates
# the branch -- it can add a false overlap, never hide a real one --
# while keeping the literal start, so ``(a++b|c)+`` stays allowed
# and ``(a++b|aaab)+`` is caught.
_OPEN_MARKER = '\ue004'
_DIGITS = frozenset('0123456789')
_ASCII_WHITESPACE = frozenset('\t\n\v\f\r ')
_WHITESPACE = frozenset(
    '\t\n\v\f\r \x1c\x1d\x1e\x1f\x85\xa0\u1680'
    '\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009'
    '\u200a\u2028\u2029\u202f\u205f\u3000')
# A branch-prefix character is a two-character token: a context tag
# plus the character.  The tag records the flag context the atom was
# written under, because folding alone cannot compare mixed
# contexts: ``A`` under ``re.I`` and ``(?-i:A)`` overlap (both match
# ``A``), while ``(?-i:A)`` and ``(?-i:a)`` do not, and no single
# folded representative separates those two facts.
_CTX_I = '\ue010'      # case-insensitive: char is the folded form
_CTX_A = '\ue011'      # ASCII case-insensitive: ASCII letters folded
_CTX_EXACT = '\ue012'  # case-sensitive, digit or whitespace: literal
_DIGIT_ATOM = frozenset({_CTX_EXACT + _DIGIT_SENTINEL})
_SPACE_ATOM = frozenset({_CTX_EXACT + _SPACE_SENTINEL})
_ASCII_DIGIT_ATOM = frozenset({_CTX_EXACT + _ASCII_DIGIT_SENTINEL})
_ASCII_SPACE_ATOM = frozenset({_CTX_EXACT + _ASCII_SPACE_SENTINEL})
_WORD_ATOM = frozenset({_CTX_EXACT + _WORD_SENTINEL})
_ASCII_WORD_ATOM = frozenset({_CTX_EXACT + _ASCII_WORD_SENTINEL})
_DIGIT_TOKENS = frozenset(_CTX_EXACT + char for char in _DIGITS)
_WHITESPACE_TOKENS = frozenset(_CTX_EXACT + char for char in _WHITESPACE)
# A negated class (``[^0-9]``) is one prefix token whose character is
# in the supplementary private-use range; the guard state maps the
# offset to the excluded token set, so ``[^0-9]x`` and ``720p`` read
# as the disjoint prefixes they are instead of _WILD.  A literal
# private-use character in a user pattern can collide with the
# encoding -- conservative only, like the sentinels above.
_COMPLEMENT_BASE = 0xF0000
# Global guard-work budget, in rough units of prefix enumeration /
# comparison work.  Per-group budgets alone let a pattern repeat a
# just-under-budget group 130 times and stall the guard for ~1.4s;
# past this total the verdict is conservatively dangerous.  Legit
# rules, including a 200-branch alternation near the pattern cap,
# stay well under it.
_MAX_GUARD_WORK = 262144


class _GuardBudgetExceeded(Exception):
    """The guard's own work budget ran out; verdict is dangerous."""


class _GuardState:
    """Per-run guard bookkeeping: work budget and complement classes."""

    __slots__ = ('work', 'complements', '_complement_ids')

    def __init__(self):
        self.work = 0
        self.complements = []  # excluded-token frozenset per token
        self._complement_ids = {}

    def charge(self, units):
        self.work += units
        if self.work > _MAX_GUARD_WORK:
            raise _GuardBudgetExceeded

    def complement_token(self, excluded):
        index = self._complement_ids.get(excluded)
        if index is None:
            index = len(self.complements)
            self.complements.append(excluded)
            self._complement_ids[excluded] = index
        return _CTX_EXACT + chr(_COMPLEMENT_BASE + index)

    def complement_excluded(self, token):
        """Excluded set for a complement token, else ``None``."""
        index = ord(token[1]) - _COMPLEMENT_BASE
        if 0 <= index < len(self.complements):
            return self.complements[index]
        return None


def _fold_i(char):
    """Length-1 case fold of ``char`` (see the folding note above)."""
    if char in _FOLD_SPECIAL:
        return _FOLD_SPECIAL[char]
    folded = char.casefold()
    if len(folded) == 1:
        return folded
    lowered = char.lower()
    return lowered if len(lowered) == 1 else char


def _char_token(char, flags=frozenset({'i'})):
    """Prefix token for a literal ``char`` under the effective flags.

    User rules compile with ``re.I``, so ``flags`` starts as
    ``{'i'}`` and scoped ``(?-i:...)`` / ``(?a:...)`` groups remove
    or restrict it.  Digits and whitespace are never folded: their
    identity is what the sentinel compatibility check keys on.
    """
    if char.isdecimal() or char.isspace() or 'i' not in flags:
        return _CTX_EXACT + char
    if 'a' in flags:
        return _CTX_A + (char.lower() if char.isascii() else char)
    return _CTX_I + _fold_i(char)


# Prefix-set budgets.  Enumerating every expansion of a class such as
# ``[a-z]{4}`` (456976 prefixes) or every prefix substring of a long
# branch once made the guard itself quadratic on crafted patterns --
# seconds of startup stall from a 261-character rule.  Past the budget
# a repetition degrades to an open-ended prefix (see _OPEN_MARKER)
# instead of a truncated literal one, and prefixes are truncated, so
# two branches sharing their first 128 prefix tokens count as
# overlapping even if they diverge later (128 keeps exact branches
# such as ``a{100}`` vs ``a{99}b`` from reading as overlapping).
_MAX_PREFIX_VARIANTS = 1024
_MAX_PREFIX_LEN = 256  # characters, i.e. 128 prefix tokens
_MAX_OVERLAP_CHARS = 65536
_MAX_OVERLAP_VISITS = 262144


def _truncate_prefix(text):
    """Cap a branch prefix at the length budget, keeping openness."""
    marker = text.find(_OPEN_MARKER)
    if marker != -1:
        return text[:min(marker, _MAX_PREFIX_LEN)] + _OPEN_MARKER
    return text[:_MAX_PREFIX_LEN]


def _chars_compatible(state, left, right):
    """True when two prefix tokens can match a common character.

    Sentinels are compatible with the literal characters they cover
    and with a narrower sentinel of the same kind (``\\d`` and
    ``(?a:\\d)`` share the ASCII digits).  A complement token
    (negated class) is compatible with everything it does not
    exclude: another complement always overlaps it, a digit/space
    sentinel overlaps it unless the whole class is excluded, and a
    literal overlaps it unless the literal is excluded.  Otherwise
    the flag contexts decide: same-context tokens must agree after
    folding, a case-sensitive token must lie in the other token's
    case class, and an ASCII-restricted token overlaps a Unicode
    case-insensitive one exactly when their folds agree.
    """
    if left == right:
        return True
    left_ctx, left_char = left[0], left[1]
    right_ctx, right_char = right[0], right[1]
    excluded = state.complement_excluded(left)
    if excluded is not None or state.complement_excluded(right) is not None:
        if excluded is None:
            excluded, right_char, right = \
                state.complement_excluded(right), left_char, left
        state.charge(len(excluded))
        if state.complement_excluded(right) is not None:
            return True  # two finite exclusions always share a character
        if right_char == _DIGIT_SENTINEL:
            return _CTX_EXACT + _DIGIT_SENTINEL not in excluded
        if right_char == _ASCII_DIGIT_SENTINEL:
            return not {_CTX_EXACT + _DIGIT_SENTINEL,
                        _CTX_EXACT + _ASCII_DIGIT_SENTINEL} & excluded
        if right_char == _SPACE_SENTINEL:
            return _CTX_EXACT + _SPACE_SENTINEL not in excluded
        if right_char == _ASCII_SPACE_SENTINEL:
            return not {_CTX_EXACT + _SPACE_SENTINEL,
                        _CTX_EXACT + _ASCII_SPACE_SENTINEL} & excluded
        if right_char == _WORD_SENTINEL:
            return _CTX_EXACT + _WORD_SENTINEL not in excluded
        if right_char == _ASCII_WORD_SENTINEL:
            return not {_CTX_EXACT + _WORD_SENTINEL,
                        _CTX_EXACT + _ASCII_WORD_SENTINEL} & excluded
        return not any(_chars_compatible(state, token, right)
                       for token in excluded)
    for word_char, other_char in ((left_char, right_char),
                                  (right_char, left_char)):
        if word_char in (_WORD_SENTINEL, _ASCII_WORD_SENTINEL):
            if other_char in (_WORD_SENTINEL, _ASCII_WORD_SENTINEL,
                              _DIGIT_SENTINEL, _ASCII_DIGIT_SENTINEL):
                return True
            if other_char in (_SPACE_SENTINEL, _ASCII_SPACE_SENTINEL):
                return False
            if word_char == _ASCII_WORD_SENTINEL:
                return other_char.isascii() and \
                    (other_char.isalnum() or other_char == '_')
            return other_char == '_' or other_char.isalnum()
    if left_char == _DIGIT_SENTINEL:
        return right_char.isdecimal() \
            or right_char == _ASCII_DIGIT_SENTINEL
    if right_char == _DIGIT_SENTINEL:
        return left_char.isdecimal() \
            or left_char == _ASCII_DIGIT_SENTINEL
    if left_char == _ASCII_DIGIT_SENTINEL:
        return right_char in _DIGITS
    if right_char == _ASCII_DIGIT_SENTINEL:
        return left_char in _DIGITS
    if left_char == _SPACE_SENTINEL:
        return right_char.isspace() \
            or right_char == _ASCII_SPACE_SENTINEL
    if right_char == _SPACE_SENTINEL:
        return left_char.isspace() \
            or left_char == _ASCII_SPACE_SENTINEL
    if left_char == _ASCII_SPACE_SENTINEL:
        return right_char in _ASCII_WHITESPACE
    if right_char == _ASCII_SPACE_SENTINEL:
        return left_char in _ASCII_WHITESPACE
    if left_ctx == right_ctx:
        return left_char == right_char
    if _CTX_EXACT in (left_ctx, right_ctx):
        exact, other_ctx, other = (left_char, right_ctx, right_char) \
            if left_ctx == _CTX_EXACT else (right_char, left_ctx, left_char)
        if other_ctx == _CTX_I:
            return _fold_i(exact) == other
        # ASCII-restricted: only ASCII letters have a case class.
        return exact.lower() == other if other.isascii() \
            and other.isalpha() and exact.isascii() else exact == other
    # One Unicode case-insensitive token, one ASCII-restricted.
    folded, ascii_char = (left_char, right_char) \
        if left_ctx == _CTX_I else (right_char, left_char)
    if ascii_char.isascii() and ascii_char.isalpha():
        return folded == ascii_char
    return _fold_i(ascii_char) == folded


def _branches_overlap(state, branches):
    """True when two alternation branches can match a common prefix.

    A branch is a set of possible literal prefixes (an optional atom
    forks the set, so ``a?b`` yields ``{'b', 'ab'}``), possibly
    open-ended (see _OPEN_MARKER), or ``_WILD``.  Two prefixes
    overlap when one is a prefix of the other under sentinel
    compatibility, or when an open-ended prefix's literal part is
    prefix-compatible with the other.  Branches are checked against
    a trie of the branches before them, so sentinel-vs-sentinel
    overlaps such as ``(\\d\\d\\d|\\d5)+`` are seen directly instead
    of by expanding sentinels over the literal alphabet (which
    missed exactly those); pairwise branch comparison was quadratic
    in the branch count (200 branches of ``aa[ab]{4}`` took ~0.6s,
    and prefer rules are checked on the playback-start path).  The
    trie walk is visit-budgeted like everything else here.  An
    empty prefix is ignored: a branch that can match empty
    (``a{0}``, ``(?=a)``, the empty side of ``a?``) does not by
    itself repartition anything -- Python's repeat stops on an
    empty iteration -- so ``(a{0}|b)+`` is not ambiguous, while
    the consuming prefixes of ``(a?b|b)+`` still overlap.
    """
    branches = [branch if branch is _WILD else branch - {''}
                for branch in branches]
    branches = [branch for branch in branches
                if branch is _WILD or branch]
    if len(branches) < 2:
        return False
    total = sum(len(text) for branch in branches if branch is not _WILD
                for text in branch)
    state.charge(total // 2 + 16)
    if total > _MAX_OVERLAP_CHARS:
        return True  # over budget: conservative, never quadratic
    if any(branch is _WILD for branch in branches):
        return True
    # Trie nodes: [children, a prefix ends here, an open prefix
    # starts here].  Only earlier branches are in the trie, so any
    # hit is a different branch by construction.
    nodes = [[{}, False, False]]
    visits = 0
    for index, branch in enumerate(branches):
        for text in branch if index else ():
            literal, _, _ = text.partition(_OPEN_MARKER)
            # An earlier open-ended prefix with an empty literal part
            # (a leading wild atom) overlaps everything.
            if nodes[0][2]:
                return True
            frontier = {0}
            for char in (literal[k:k + 2]
                         for k in range(0, len(literal) - 1, 2)):
                nxt = set()
                for node in frontier:
                    for key, child in nodes[node][0].items():
                        visits += 1
                        if visits > _MAX_OVERLAP_VISITS:
                            return True  # over budget: conservative
                        if visits % 1024 == 0:
                            state.charge(1024)
                        if _chars_compatible(state, char, key):
                            nxt.add(child)
                if not nxt:
                    frontier = set()
                    break
                frontier = nxt
                # An earlier prefix ending (or opening) at or before
                # this point is a prefix of this one.
                if any(nodes[node][1] or nodes[node][2]
                       for node in frontier):
                    return True
            # This prefix ending here overlaps any earlier prefix
            # that passes through here (it has this one as a prefix,
            # or is equal to it, or opens here).
            if frontier:
                return True
        for text in branch:
            literal, marker, _ = text.partition(_OPEN_MARKER)
            node = 0
            for char in (literal[k:k + 2]
                         for k in range(0, len(literal) - 1, 2)):
                children = nodes[node][0]
                if char not in children:
                    children[char] = len(nodes)
                    nodes.append([{}, False, False])
                node = children[char]
            nodes[node][2 if marker else 1] = True
    return False


_ESCAPE_CHARS = {'n': '\n', 'r': '\r', 't': '\t', 'f': '\f',
                 'v': '\v', 'a': '\a'}


def _escape_atom(state, pattern, pos, flags=frozenset({'i'})):
    """``(atom, end)`` for the escape at ``pos`` (a backslash).

    ``atom`` is a folded literal character (user rules compile
    case-insensitively unless scoped flags say otherwise), a set of
    folded characters for the digit/space classes (see
    ``_DIGIT_ATOM`` / ``_SPACE_ATOM`` and their ASCII forms under
    ``(?a:...)``), ``_WILD`` for other classes/backreferences, or
    ``None`` for zero-width escapes.  Hex/octal/unicode escapes are
    decoded so ``\x61`` and ``\141`` are seen as the ``a`` they
    match, and the full escape is consumed so its digits are not
    mistaken for literals.
    """
    nxt = pattern[pos + 1:pos + 2]
    if not nxt:
        return _WILD, pos + 1
    if nxt in 'bBAZz':  # zero-width escapes start nothing
        return None, pos + 2
    if nxt == 'd':
        return (_ASCII_DIGIT_ATOM if 'a' in flags else _DIGIT_ATOM), pos + 2
    if nxt == 's':
        return (_ASCII_SPACE_ATOM if 'a' in flags else _SPACE_ATOM), pos + 2
    if nxt == 'w':
        return (_ASCII_WORD_ATOM if 'a' in flags else _WORD_ATOM), pos + 2
    if nxt in 'DWS':
        # Negated classes are complement tokens, like [^...] classes.
        excluded = {'D': _ASCII_DIGIT_ATOM if 'a' in flags else _DIGIT_ATOM,
                    'W': _ASCII_WORD_ATOM if 'a' in flags else _WORD_ATOM,
                    'S': _ASCII_SPACE_ATOM if 'a' in flags
                    else _SPACE_ATOM}[nxt]
        return frozenset({state.complement_token(excluded)}), pos + 2
    if nxt in 'xuU':
        width = {'x': 2, 'u': 4, 'U': 8}[nxt]
        digits = pattern[pos + 2:pos + 2 + width]
        if len(digits) == width and all(c in '0123456789abcdefABCDEF'
                                        for c in digits):
            try:
                return _char_token(chr(int(digits, 16)), flags), \
                    pos + 2 + width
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
            return _char_token(chr(int(octal.group(0), 8)), flags), \
                pos + 1 + len(octal.group(0))
        return _BACKREF, pos + 2
    return _char_token(_ESCAPE_CHARS.get(nxt, nxt), flags), pos + 2


# Frame layout for is_dangerous_regex:
# [inner_repeat, branches, current_prefixes, ambiguous, danger_pending,
#  kind, variable_length, flags, current_branch_shapes,
#  completed_branch_shapes]
# kind is '', 'capture', 'atomic', 'lookaround' or 'conditional';
# flags is the set of inline flag letters in effect inside the group
# ('i' starts set because user rules compile with re.I; 'x' changes
# parsing, 'a' restricts folding and the digit/space classes).
# danger_pending records a quantified ambiguous/repeating group
# inside this one: it only becomes a verdict when it reaches a
# group that actually executes, so a ``{0}`` quantifier on an
# enclosing group can still suppress it.
_F_REPEAT, _F_BRANCHES, _F_CURRENT, _F_AMBIG, _F_DANGER, _F_KIND, \
    _F_VARIABLE, _F_FLAGS, _F_SEQ, _F_BRANCH_SEQS = range(10)


def _exact_reps(state, atoms, count):
    """The set of ``count``-fold concatenations of ``atoms``, or None.

    ``None`` means the enumeration exceeded the variant budget or
    the iteration cap; the caller degrades to an open-ended prefix
    instead of a truncated literal one (truncating ``a{5}`` to
    ``aaaa`` both hid ``(a{5}b|aaaaab)+`` and invented an overlap
    for ``(a{5}|a{4}b)+``).  Repetitions are truncated at the
    prefix-length cap, so a huge count of a single atom saturates
    (``a{100000}`` saturates at the cap) instead of looping.
    """
    reps = {''}
    for _ in range(min(count, _MAX_PREFIX_LEN + 2)):
        if len(reps) * len(atoms) > _MAX_PREFIX_VARIANTS:
            return None
        state.charge(sum(8 + len(rep) // 16 for rep in reps)
                     * len(atoms))
        nxt = {_truncate_prefix(rep + one)
               for rep in reps for one in atoms}
        if nxt == reps:
            return reps  # saturated: more repetitions change nothing
        reps = nxt
    return reps if count <= _MAX_PREFIX_LEN + 2 else None


def _open_suffixes(state, atoms, minimum):
    """Open-ended suffixes for a repetition that cannot be enumerated.

    The literal part is the shortest start the repetition can have
    (the exact minimum repetitions when those enumerate cheaply,
    otherwise a single atom), followed by the open marker: every
    real match of the repetition starts with one of these literal
    parts, so no overlap is hidden, while a disjoint first
    character still reads as disjoint.  A repetition that can match
    empty also contributes the empty suffix, so the rest of the
    branch is still tracked on that path.
    """
    suffixes = set()
    if minimum == 0 or '' in atoms:
        suffixes.add('')
    nonempty = {atom for atom in atoms if atom}
    if not nonempty:
        return suffixes
    if minimum <= 1 or '' in atoms:
        # One non-empty atom can be the first thing matched (the
        # other repetitions may all match empty).
        starts = nonempty
    else:
        starts = _exact_reps(state, nonempty, minimum) or nonempty
    suffixes.update(_truncate_prefix(start + _OPEN_MARKER)
                    for start in starts)
    return suffixes


def _rep_suffixes(state, atoms, minimum, maximum):
    """Possible suffixes one (possibly quantified) atom contributes.

    Bounded repetitions enumerate exactly -- every count from the
    minimum to the maximum, so ``a{5}`` is five ``a`` characters and
    ``a{2,5}+`` includes ``aaaaa`` -- while unbounded repetitions
    and enumerations past the budget degrade to open-ended
    suffixes.  Enumerating only the minimum plus one extra (the
    old representative) hid every possessive/atomic family such as
    ``(a*+b|aaab)+`` and ``([ab]++c|ababc)+``, where the branch
    choice itself backtracks even though the repeat commits.
    """
    if any(_OPEN_MARKER in atom for atom in atoms):
        # An already open-ended atom (a merged atomic group, a wild
        # atom) stays open however it repeats; a literal sibling
        # choice is covered by opening after its first occurrence.
        suffixes = {''} if minimum == 0 or '' in atoms else set()
        suffixes.update(atom if _OPEN_MARKER in atom
                        else _truncate_prefix(atom + _OPEN_MARKER)
                        for atom in atoms if atom)
        return suffixes
    if maximum is None:
        return _open_suffixes(state, atoms, minimum)
    suffixes = {''} if minimum == 0 else set()
    reps = {''}
    for count in range(1, maximum + 1):
        if count > _MAX_PREFIX_LEN + 2:
            return _open_suffixes(state, atoms, minimum)
        if len(reps) * len(atoms) > _MAX_PREFIX_VARIANTS:
            return _open_suffixes(state, atoms, minimum)
        state.charge(sum(8 + len(rep) // 16 for rep in reps)
                     * len(atoms))
        nxt = {_truncate_prefix(rep + one)
               for rep in reps for one in atoms}
        if nxt == reps:
            # Saturated at the length cap (or the atom matches only
            # empty): every larger count gives the same suffixes.
            suffixes.update(reps)
            break
        reps = nxt
        if count >= minimum:
            suffixes.update(reps)
            if len(suffixes) > _MAX_PREFIX_VARIANTS:
                return _open_suffixes(state, atoms, minimum)
    # An inverted count (``a{5,2}``) is a compile error; stay
    # conservative rather than contributing no suffix at all.
    return suffixes or _open_suffixes(state, atoms, minimum)


def _note_atom(state, stack, atom, quant=None):
    """Record an atom in the innermost group's current branch prefixes.

    ``quant`` is the ``(minimum, maximum)`` of a quantifier following
    the atom.  Open-ended prefixes are frozen: later atoms append
    only to the prefixes that are still literal, so a branch such
    as ``a*+b`` keeps both its ``b`` (zero repetitions) and its
    open ``a`` start.
    """
    if not stack:
        return
    frame = stack[-1]
    current = frame[_F_CURRENT]
    if current is _WILD:
        return
    minimum, maximum = quant or (1, 1)
    if maximum == 0:
        return  # atom matches empty only; prefixes unchanged
    if atom is _WILD:
        # A wild atom can match (almost) anything: open the prefix
        # here, keeping the literal start and the skip path of an
        # optional wild atom.
        atoms = {_OPEN_MARKER}
    else:
        atoms = atom if isinstance(atom, (set, frozenset)) else {atom}
    suffixes = _rep_suffixes(state, atoms, minimum, maximum)
    state.charge(sum(8 + len(prefix) // 16 for prefix in current)
                 * len(suffixes)
                 + sum(8 + len(suffix) // 16 for suffix in suffixes)
                 * len(current))
    if len(current) * len(suffixes) > _MAX_PREFIX_VARIANTS:
        # Cross-multiplying would explode the prefix set; opening
        # every current prefix keeps their literal starts and
        # over-approximates the rest of the branch.
        frame[_F_CURRENT] = {_truncate_prefix(prefix + _OPEN_MARKER)
                             for prefix in current}
        return
    variants = set()
    for prefix in current:
        if _OPEN_MARKER in prefix:
            variants.add(prefix)  # frozen: the rest is already open
        else:
            variants.update(_truncate_prefix(prefix + suffix)
                            for suffix in suffixes)
    frame[_F_CURRENT] = variants


def _note_atom_at(state, stack, pattern, atom, end, flags):
    """Note an atom ending at ``end``, peeking at its quantifier."""
    quant = _quantifier_after(pattern, end, flags)
    _note_atom(state, stack, atom, quant[2:] if quant else None)


def _class_atom(state, pattern, pos, flags=frozenset({'i'})):
    """``(atom, end)`` for the character class at ``pos`` (a ``[``).

    Small positive classes expand to their folded character set, so
    ``[0-9]p`` and ``720p`` are seen as the disjoint prefixes they are
    and ``[]a]`` really contains ``]`` (a ``]`` right after ``[`` or
    ``[^`` is a literal, not the closer).  Digit/space classes inside
    a class mean what they mean outside under the effective flags
    (``[\\d]`` is the Unicode sentinel, ``[0-9]`` the ASCII one),
    and hex/octal escapes decode like they do outside (``[\\x61]``
    is ``a``).  A negated class becomes one complement token (see
    _GuardState), so ``([^0-9]x|720p)+`` reads as disjoint; huge or
    word-class-bearing classes stay ``_WILD`` (conservative:
    ``([!-~]|é)+`` and ``([\\w]|a)+`` are rejected although safe).
    """
    end = pos + 1
    negated = pattern[end:end + 1] == '^'
    if negated:
        end += 1
    start = end
    if pattern[end:end + 1] == ']':
        end += 1  # literal ']' as first class character
    while end < len(pattern) and pattern[end] != ']':
        end += 2 if pattern[end] == '\\' else 1
    body = pattern[start:end]
    end = min(end + 1, len(pattern))
    if '[:' in body:
        return _WILD, end
    # Tokenize the body into single characters and digit/space sets;
    # ranges only form between two single characters.  Items keep the
    # RAW character alongside its fold: a range must expand over the
    # raw endpoints and fold each code point in between, because
    # folding the endpoints first compresses the range -- ``[A-z]``
    # folded to ``a-z`` and hid ``[\\]^_```, and ``[K-K]`` /
    # ``[0-５]`` / ``[ -\\xa0]`` folded to a single character while
    # really spanning hundreds to tens of thousands of code points,
    # which hid whole families of ambiguous alternations.
    # Item kinds: 'set' (digit/space class), 'char' (bare character --
    # only a bare '-' can be a range operator) and 'esc' (escaped
    # character, so ``[a\\-z]`` is three literals, not a range).
    items = []
    i = 0
    while i < len(body):
        char = body[i]
        if char == '\\':
            nxt = body[i + 1:i + 2]
            if nxt == 'd':
                items.append(('set', None, _ASCII_DIGIT_ATOM
                              if 'a' in flags else _DIGIT_ATOM))
                i += 2
            elif nxt == 's':
                items.append(('set', None, _ASCII_SPACE_ATOM
                              if 'a' in flags else _SPACE_ATOM))
                i += 2
            elif nxt == 'w':
                items.append(('set', None, _ASCII_WORD_ATOM
                              if 'a' in flags else _WORD_ATOM))
                i += 2
            elif nxt in _ESCAPE_CHARS or nxt == 'b':
                # Inside a class \b is the backspace character.
                raw = _ESCAPE_CHARS.get(nxt, '\x08')
                items.append(('esc', raw, _char_token(raw, flags)))
                i += 2
            elif nxt in 'xuU':
                width = {'x': 2, 'u': 4, 'U': 8}[nxt]
                digits = body[i + 2:i + 2 + width]
                if len(digits) != width or not all(
                        c in '0123456789abcdefABCDEF' for c in digits):
                    return _WILD, end
                try:
                    raw = chr(int(digits, 16))
                except ValueError:
                    return _WILD, end
                items.append(('esc', raw, _char_token(raw, flags)))
                i += 2 + width
            elif nxt and nxt.isdigit():
                octal = _RE_OCTAL.match(body, i + 1)
                if nxt != '0' and not (octal
                                       and len(octal.group(0)) == 3):
                    return _WILD, end  # backreference spelling: wild
                raw = chr(int(octal.group(0), 8))
                items.append(('esc', raw, _char_token(raw, flags)))
                i += 1 + len(octal.group(0))
            elif nxt and nxt.isalnum():
                return _WILD, end  # word/negated classes: stay wild
            elif nxt:
                items.append(('esc', nxt, _char_token(nxt, flags)))
                i += 2
            else:
                return _WILD, end
        else:
            items.append(('char', char, _char_token(char, flags)))
            i += 1
    chars = set()
    i = 0
    while i < len(items):
        if i + 2 < len(items) and items[i + 1][:2] == ('char', '-') \
                and items[i][0] != 'set' and items[i + 2][0] != 'set':
            lo, hi = ord(items[i][1]), ord(items[i + 2][1])
            if hi < lo or hi - lo > 64:
                return _WILD, end
            state.charge(hi - lo + 1)
            chars.update(_char_token(chr(code), flags)
                         for code in range(lo, hi + 1))
            i += 3
        elif items[i][0] == 'set':
            chars.update(items[i][2])
            i += 1
        else:
            chars.add(items[i][2])
            i += 1
        if len(chars) > 96:
            return _WILD, end
    if _DIGIT_TOKENS <= chars:
        # The class literally covers the ASCII digits (``[0-9]``);
        # that is the ASCII sentinel, not the Unicode one -- it does
        # not match a fullwidth digit.
        chars = (chars - _DIGIT_TOKENS) | {_CTX_EXACT
                                           + _ASCII_DIGIT_SENTINEL}
    if _WHITESPACE_TOKENS <= chars:
        chars = (chars - _WHITESPACE_TOKENS) | {_CTX_EXACT
                                                 + _SPACE_SENTINEL}
    if not chars:
        return _WILD, end
    if negated:
        return frozenset({state.complement_token(frozenset(chars))}), end
    return frozenset(chars), end


def _group_prefix(pattern, pos, flags):
    """Parse a group opener at ``pos``.

    Returns ``(end, kind, flags)`` for a group that opens a frame,
    ``(end, None, flags)`` for a self-contained zero-width construct
    (comment, global flag group -- whose flags the caller adopts),
    ``(end, 'backref', flags)`` for a named backreference, which is
    content like a numeric one, or ``None`` when ``(?`` does not
    start a recognized construct (``re.compile`` will reject the
    pattern anyway).  Capturing and named groups report kind
    ``'capture'`` so callers that rewrite the pattern know the
    group numbering is load-bearing.
    """
    if pattern[pos + 1:pos + 2] != '?':
        return pos + 1, 'capture', flags
    rest = pattern[pos + 2:]
    if rest.startswith(':'):
        return pos + 3, '', flags
    if rest.startswith('>'):
        return pos + 3, 'atomic', flags
    if rest.startswith(('=', '!')):
        return pos + 3, 'lookaround', flags
    if rest.startswith(('<=', '<!')):
        return pos + 4, 'lookaround', flags
    if rest.startswith('#'):
        close = pattern.find(')', pos + 2)
        return (close + 1 if close != -1 else len(pattern)), None, flags
    if rest.startswith('P<'):
        close = pattern.find('>', pos + 2)
        return (close + 1, 'capture', flags) if close != -1 else None
    if rest.startswith('P='):
        close = pattern.find(')', pos + 2)
        return (close + 1, 'backref', flags) if close != -1 else None
    if rest.startswith('('):
        # Conditional (?(id)yes|no): the branches live in one frame.
        close = pattern.find(')', pos + 2)
        return (close + 1, 'conditional', flags) if close != -1 else None
    match = re.match(r'([a-zA-Z]*)(?:-([a-zA-Z]*))?([:)])', rest)
    if not match or (not match.group(1) and not match.group(2)):
        return None
    new_flags = (flags | set(match.group(1))) - set(match.group(2) or '')
    # ASCII and Unicode matching are mutually exclusive: the most
    # recently scoped of the two wins.
    if 'a' in match.group(1):
        new_flags.discard('u')
    if 'u' in match.group(1):
        new_flags.discard('a')
    if match.group(3) == ')':
        return pos + 2 + match.end(), None, new_flags  # global flags
    return pos + 2 + match.end(), '', new_flags


# Sequential-ambiguity shapes.  A run is a maximal sequence of
# overlapping variable-length elements with no anchoring separator
# between them: ``u`` unbounded elements (``.*``, ``a+``) and ``b``
# bits of bounded choice (``a?`` is 1, ``(a|aa)?`` is log2(3),
# ``a{0,2}`` is log2(3)).  Searching a 512-character name for a run
# explores roughly n^(u+1)/(u+1)! * 2^b boundary combinations --
# the +1 is the search start -- so the score below is log2 of that
# count.  Measured on 512 characters: two unbounded elements
# (``a*a*b``, ``.*.*remux``) score 24.4 and take ~0.2-0.4s, three
# score 31.4 and take seconds; ``a?`` x12 scores 21 (~0.07s) and
# x16 scores 25 (~1s).  The budget keeps two unbounded elements and
# common bounded runs, and rejects three unbounded elements and
# long optional runs.  A mandatory separator containing a character
# disjoint from the run's alphabet anchors the boundary and breaks
# the run (``s\d+e\d+``), as does a disjoint variable element
# (``\d+\s+``) or a possessive/atomic barrier; a separator the run
# can consume does not (``.*remux.*720p.*`` is a run of three).
_MAX_RUN_SCORE = 24.5
_MAX_SHAPES = 16
_MAX_ALPHA = 64


def _run_score(unbounded, bits):
    return 9 * (unbounded + 1) \
        - math.lgamma(unbounded + 2) / math.log(2) + bits


class _Run:
    """One overlapping variable-length run: counts and last alphabet."""

    __slots__ = ('u', 'b', 'alpha')

    def __init__(self, u, b, alpha):
        self.u = u
        self.b = b
        self.alpha = alpha


class _Shape:
    """Summary of one way a sequence element/branch can match.

    ``lead``/``trail`` are the variable-length runs at the edges
    (the same run when ``whole``), with ``lead_anchored`` /
    ``trail_anchored`` recording a disjoint mandatory separator
    next to the run inside this shape.  ``alpha``/``first``/``last``
    are the alphabets the shape can consume / start / end with
    (frozensets of prefix tokens, or _WILD).  ``fixed_atoms`` holds
    the per-atom alphabets of a fixed-length shape, so a separator
    such as ``ab`` can anchor a run of ``a`` (the ``b`` cannot be
    consumed by it) while ``[ab]`` cannot.  ``max_u``/``max_b``/
    ``mixed`` describe the worst run anywhere inside, for the
    anchored-repeat check.  Shapes are treated as immutable.
    """

    __slots__ = ('alpha', 'first', 'last', 'min_len', 'max_len',
                 'lengths', 'score', 'lead', 'trail', 'lead_anchored',
                 'trail_anchored', 'whole', 'barrier', 'zero',
                 'fixed_atoms', 'max_u', 'max_b', 'mixed')

    def __init__(self, **fields):
        for name in self.__slots__:
            setattr(self, name, fields.get(name))
        if self.alpha is None:
            self.alpha = frozenset()
        if self.first is None:
            self.first = frozenset()
        if self.last is None:
            self.last = frozenset()
        if self.min_len is None:
            self.min_len = 0
        if self.score is None:
            self.score = 0.0
        if self.fixed_atoms is None:
            self.fixed_atoms = ()
        if self.max_u is None:
            self.max_u = 0
        if self.max_b is None:
            self.max_b = 0.0


def _clone(shape, **changes):
    fields = {name: getattr(shape, name) for name in _Shape.__slots__}
    fields.update(changes)
    return _Shape(**fields)


def _zero_shape(score=0.0):
    return _Shape(zero=True, whole=True, max_len=0,
                  lengths=frozenset({0}), score=score)


def _fixed_shape(alpha, length=1):
    return _Shape(alpha=alpha, first=alpha, last=alpha,
                  min_len=length, max_len=length,
                  lengths=frozenset({length}),
                  fixed_atoms=(alpha,) if length else ())


def _flex_shape(alpha, u, b, first=None, last=None, min_len=0,
                max_len=None, lengths=None, score=0.0, max_u=0,
                max_b=0.0, mixed=False):
    run = _Run(u, b, alpha)
    return _Shape(alpha=alpha, first=alpha if first is None else first,
                  last=alpha if last is None else last,
                  min_len=min_len, max_len=max_len, lengths=lengths,
                  score=max(score, _run_score(u, b)), lead=run,
                  trail=run, whole=True, max_u=max(max_u, u),
                  max_b=max(max_b, b), mixed=mixed or (u > 0 and b > 0))


def _atom_shape(atom):
    if atom is _WILD:
        return _fixed_shape(_WILD)
    alpha = atom if isinstance(atom, (set, frozenset)) else {atom}
    return _fixed_shape(frozenset(alpha))


def _alpha_overlap(state, left, right):
    if not left or not right:
        return False
    if left is _WILD or right is _WILD:
        return True
    state.charge(len(left) * len(right) // 16 + 1)
    return any(_chars_compatible(state, one, other)
               for one in left for other in right)


def _alpha_union(state, left, right):
    if left is _WILD or right is _WILD:
        return _WILD
    if not left:
        return right
    if not right:
        return left
    state.charge(len(left) + len(right))
    union = left | right
    # Past the cap the alphabet degrades to wild: conservative for
    # overlap (it can extend a run, never break one it should not).
    return union if len(union) <= _MAX_ALPHA else _WILD


def _anchored_by(state, fixed_atoms, alpha):
    """True when a mandatory separator atom cannot be consumed by a run."""
    return any(not _alpha_overlap(state, atom_alpha, alpha)
               for atom_alpha in fixed_atoms)


def _alpha_key(alpha):
    return 'W' if alpha is _WILD else alpha


def _run_key(run):
    return None if run is None else (run.u, round(run.b, 3),
                                     _alpha_key(run.alpha))


def _shape_key(shape):
    return (_alpha_key(shape.alpha), _alpha_key(shape.first),
            _alpha_key(shape.last), shape.min_len, shape.max_len,
            shape.lengths, round(shape.score, 3), _run_key(shape.lead),
            _run_key(shape.trail), shape.lead_anchored,
            shape.trail_anchored, shape.whole, shape.barrier,
            shape.zero,
            tuple(_alpha_key(atom) for atom in shape.fixed_atoms),
            shape.max_u, round(shape.max_b, 3), shape.mixed)


def _cap_shapes(state, shapes):
    """Deduplicate shape alternatives, merging any excess conservatively."""
    seen = {}
    for shape in shapes:
        seen.setdefault(_shape_key(shape), shape)
    shapes = list(seen.values())
    if len(shapes) <= _MAX_SHAPES:
        return shapes
    state.charge(len(shapes) * 16)
    shapes.sort(key=lambda shape: shape.score, reverse=True)
    kept, excess = shapes[:_MAX_SHAPES - 1], shapes[_MAX_SHAPES - 1:]
    alpha = first = last = frozenset()
    for shape in excess:
        alpha = _alpha_union(state, alpha, shape.alpha)
        first = _alpha_union(state, first, shape.first)
        last = _alpha_union(state, last, shape.last)

    def merged_run(runs):
        runs = [run for run in runs if run is not None]
        if not runs:
            return None
        run_alpha = frozenset()
        for run in runs:
            run_alpha = _alpha_union(state, run_alpha, run.alpha)
        return _Run(max(run.u for run in runs),
                    max(run.b for run in runs), run_alpha)

    fixed_atoms = tuple(dict.fromkeys(
        atom for shape in excess for atom in shape.fixed_atoms))
    merged = _Shape(
        alpha=alpha, first=first, last=last,
        min_len=min(shape.min_len for shape in excess),
        max_len=None if any(shape.max_len is None for shape in excess)
        else max(shape.max_len for shape in excess),
        score=max(shape.score for shape in excess),
        lead=merged_run([shape.lead for shape in excess]),
        trail=merged_run([shape.trail for shape in excess]),
        lead_anchored=any(shape.lead_anchored for shape in excess),
        trail_anchored=any(shape.trail_anchored for shape in excess),
        whole=any(shape.whole for shape in excess),
        barrier=all(shape.barrier for shape in excess),
        fixed_atoms=fixed_atoms if len(fixed_atoms) <= 64 else (alpha,),
        max_u=max(shape.max_u for shape in excess),
        max_b=max(shape.max_b for shape in excess),
        mixed=any(shape.mixed for shape in excess))
    return kept + [merged]


def _concat_shape(state, left, right):
    if left.zero:
        return _clone(right, score=max(left.score, right.score))
    if right.zero:
        return _clone(left, score=max(left.score, right.score))
    merged = None
    if left.trail is not None and right.lead is not None \
            and not left.trail_anchored and not right.lead_anchored \
            and _alpha_overlap(state, left.trail.alpha, right.lead.alpha):
        merged = _Run(min(12, left.trail.u + right.lead.u),
                      min(64.0, left.trail.b + right.lead.b),
                      right.lead.alpha)
    score = max(left.score, right.score,
                _run_score(merged.u, merged.b) if merged else 0.0)
    if left.lead is not None and left.whole and merged is not None:
        lead, lead_anchored = merged, left.lead_anchored
    elif left.lead is not None:
        lead, lead_anchored = left.lead, left.lead_anchored
    elif right.lead is not None:
        lead = right.lead
        lead_anchored = right.lead_anchored or left.barrier or \
            _anchored_by(state, left.fixed_atoms, right.lead.alpha)
    else:
        lead, lead_anchored = None, False
    if right.barrier:
        trail, trail_anchored = None, False
    elif right.trail is not None and right.whole and merged is not None:
        trail, trail_anchored = merged, right.trail_anchored
    elif right.trail is not None:
        trail, trail_anchored = right.trail, right.trail_anchored
    elif left.trail is not None:
        trail = left.trail
        trail_anchored = left.trail_anchored or \
            _anchored_by(state, right.fixed_atoms, left.trail.alpha)
    else:
        trail, trail_anchored = None, False
    lengths = None
    if left.lengths is not None and right.lengths is not None \
            and len(left.lengths) * len(right.lengths) <= 64:
        sums = {one + other for one in left.lengths
                for other in right.lengths}
        if max(sums) <= 4096:
            lengths = frozenset(sums)
    alpha = _alpha_union(state, left.alpha, right.alpha)
    fixed_atoms = ()
    if lead is None and trail is None and not right.barrier \
            and not left.barrier:
        fixed_atoms = tuple(dict.fromkeys(
            left.fixed_atoms + right.fixed_atoms))
        if len(fixed_atoms) > 64:
            fixed_atoms = (alpha,)
    whole = lead is not None and trail is not None \
        and lead.u == trail.u and lead.b == trail.b \
        and lead.alpha == trail.alpha \
        and not lead_anchored and not trail_anchored \
        and score <= _run_score(lead.u, lead.b) + 1e-9
    return _Shape(
        alpha=alpha,
        first=left.first if left.first else right.first,
        last=right.last if right.last else left.last,
        min_len=left.min_len + right.min_len,
        max_len=None if left.max_len is None or right.max_len is None
        else left.max_len + right.max_len,
        lengths=lengths, score=score, lead=lead, trail=trail,
        lead_anchored=lead_anchored, trail_anchored=trail_anchored,
        whole=whole, fixed_atoms=fixed_atoms,
        max_u=max(left.max_u, right.max_u, merged.u if merged else 0),
        max_b=max(left.max_b, right.max_b, merged.b if merged else 0.0),
        mixed=left.mixed or right.mixed
        or bool(merged and merged.u > 0 and merged.b > 0))


def _concat_shapes(state, left_shapes, right_shapes):
    state.charge(len(left_shapes) * len(right_shapes) * 16)
    return _cap_shapes(state, [_concat_shape(state, left, right)
                                for left in left_shapes
                                for right in right_shapes])


def _quantified_lengths(shape, minimum, maximum):
    if shape.lengths is None or maximum is None or maximum > 32:
        return None
    lengths = set()
    reps = {0}
    for count in range(maximum + 1):
        if count >= minimum:
            lengths.update(reps)
            if len(lengths) > 64:
                return None
        reps = {rep + one for rep in reps for one in shape.lengths}
        if len(reps) > 64 or (reps and max(reps) > 4096):
            return None
    return frozenset(lengths)


def _quantify_present(state, shape, minimum, maximum):
    """Shape of one present (non-skipped) quantified element."""
    if shape.zero:
        return shape
    min_len = minimum * shape.min_len
    max_len = None if maximum is None or shape.max_len is None \
        else maximum * shape.max_len
    lengths = _quantified_lengths(shape, minimum, maximum)
    if minimum == maximum:
        count = minimum
        if count == 1:
            return shape
        result = _clone(shape, min_len=min_len, max_len=max_len,
                        lengths=lengths)
        if shape.whole and shape.lead is not None:
            run = _Run(min(12, shape.lead.u * count),
                       min(64.0, shape.lead.b * count), shape.lead.alpha)
            result.lead = result.trail = run
            result.score = max(shape.score, _run_score(run.u, run.b))
            result.max_u = max(shape.max_u, run.u)
            result.max_b = max(shape.max_b, run.b)
            result.mixed = shape.mixed or (run.u > 0 and run.b > 0)
        elif count >= 2 and shape.lead is not None \
                and shape.trail is not None \
                and not shape.lead_anchored and not shape.trail_anchored \
                and _alpha_overlap(state, shape.trail.alpha,
                                   shape.lead.alpha):
            # Copies merge across the boundary: (a*ba*){2} contains
            # the run a*a* in the middle.
            merged_u = min(12, shape.trail.u + shape.lead.u)
            merged_b = min(64.0, shape.trail.b + shape.lead.b)
            result.score = max(shape.score,
                               _run_score(merged_u, merged_b))
            result.max_u = max(shape.max_u, merged_u)
            result.max_b = max(shape.max_b, merged_b)
            result.mixed = shape.mixed or (merged_u > 0 and merged_b > 0)
        return result
    if maximum is None:
        # Repeating a fixed/barrier element is one unbounded flex
        # element; repeating a flex element is judged by the
        # quantified-group rules (and the anchored-repeat check),
        # and reads as one unbounded element to its neighbours.
        return _flex_shape(shape.alpha, 1, 0.0, first=shape.first,
                           last=shape.last, min_len=min_len,
                           score=shape.score, max_u=shape.max_u,
                           max_b=shape.max_b, mixed=shape.mixed)
    if shape.lead is None and shape.trail is None:
        if shape.barrier and minimum == 0 and maximum == 1:
            # An optional atomic group is not a free choice: it is
            # present exactly when its committed match succeeds, so
            # the present shape stays a barrier (the zero alternative
            # added by the caller covers its absence).
            return _clone(shape, min_len=0, max_len=max_len,
                          lengths=lengths)
        bits = math.log2(len(lengths)) if lengths \
            else math.log2(maximum - minimum + 1)
        u, b = (1, 0.0) if bits >= 8 else (0, bits)
        return _flex_shape(shape.alpha, u, b, first=shape.first,
                           last=shape.last, min_len=min_len,
                           max_len=max_len, lengths=lengths,
                           score=shape.score, max_u=shape.max_u,
                           max_b=shape.max_b, mixed=shape.mixed)
    if shape.whole and shape.lead is not None:
        u = min(12, shape.lead.u * maximum)
        b = min(64.0, shape.lead.b * maximum)
        if u == 0:
            # Distinct lengths are a floor, not the whole story:
            # (a|aa)? has three lengths but also the branch choice,
            # so the shape's own bits plus the count choice count too.
            b = max(math.log2(len(lengths)) if lengths else 0.0,
                    b + math.log2(maximum - minimum + 1))
        run = _Run(u, b, shape.lead.alpha)
        return _clone(shape, min_len=min_len, max_len=max_len,
                      lengths=lengths, lead=run, trail=run,
                      score=max(shape.score, _run_score(u, b)),
                      max_u=max(shape.max_u, u),
                      max_b=max(shape.max_b, b),
                      mixed=shape.mixed or (u > 0 and b > 0))
    # A non-whole flex shape repeated a bounded number of times,
    # e.g. (a*b)? : edge runs stay, copies may merge in the middle.
    result = _clone(shape, min_len=min_len, max_len=max_len,
                    lengths=lengths)
    if maximum >= 2 and shape.lead is not None \
            and shape.trail is not None \
            and not shape.lead_anchored and not shape.trail_anchored \
            and _alpha_overlap(state, shape.trail.alpha, shape.lead.alpha):
        merged_u = min(12, shape.trail.u + shape.lead.u)
        merged_b = min(64.0, shape.trail.b + shape.lead.b)
        result.score = max(shape.score, _run_score(merged_u, merged_b))
        result.max_u = max(shape.max_u, merged_u)
        result.max_b = max(shape.max_b, merged_b)
    return result


def _quantify_shapes(state, shapes, minimum, maximum, possessive=False):
    """Element shapes for a quantified atom/group.

    A minimum of zero adds a zero-width alternative, so an optional
    separator does not break a run it may simply skip
    (``a*a*(b)?a*`` is a run of three).  A possessive quantifier
    commits, so its element is a barrier that breaks runs.
    """
    if maximum == 0:
        return [_zero_shape()]
    present = [_quantify_present(state, shape, minimum, maximum)
               for shape in shapes]
    if minimum == 0 and maximum == 1 and not possessive and shapes \
            and any(not shape.zero for shape in shapes) \
            and all(shape.zero or (shape.whole
                                   and shape.lead is not None
                                   and shape.lead.u == 0 and shape.lengths)
                    for shape in shapes):
        # An optional ambiguous group chooses among its distinct
        # lengths plus absence: (a|aa)? is log2(3) bits, not the
        # branch bits plus a full optional bit.
        total = math.log2(len(set().union(
            *(shape.lengths for shape in shapes)) | {0}))
        adjusted = []
        for shape in present:
            if shape.lead is None:
                adjusted.append(shape)
                continue
            run = _Run(0, total, shape.lead.alpha)
            score = _run_score(0, total) \
                if shape.score <= _run_score(0, shape.lead.b) + 1e-9 \
                else shape.score
            adjusted.append(_clone(
                shape, lead=run, trail=run, score=score,
                max_b=total if shape.max_b == shape.lead.b
                else shape.max_b))
        present = adjusted
    if possessive:
        return _cap_shapes(state, [
            _clone(shape, lead=None, trail=None, whole=False,
                   barrier=True, fixed_atoms=())
            for shape in present])
    if minimum == 0:
        present.append(_zero_shape())
    return _cap_shapes(state, present)


def _ambiguous_adjust(shape, bits=1.0):
    """Add branch-choice ambiguity bits to a branch shape."""
    if shape.zero or shape.barrier:
        return shape
    if shape.lead is None and shape.trail is None:
        return _flex_shape(shape.alpha, 0, bits, first=shape.first,
                           last=shape.last, min_len=shape.min_len,
                           max_len=shape.max_len, lengths=shape.lengths,
                           score=shape.score)
    lead = _Run(shape.lead.u, shape.lead.b + bits, shape.lead.alpha) \
        if shape.lead is not None else None
    trail = lead if shape.whole else (
        _Run(shape.trail.u, shape.trail.b + bits, shape.trail.alpha)
        if shape.trail is not None else None)
    score = shape.score
    for run in (lead, trail):
        if run is not None:
            score = max(score, _run_score(run.u, run.b))
    return _clone(shape, lead=lead, trail=trail, score=score,
                  max_b=shape.max_b + bits,
                  mixed=shape.mixed or shape.max_u > 0)


def _anchored_repeat_safe(state, branch_shapes, ambiguous):
    """True when repeating this group cannot repartition the input.

    Every run inside must be a single deterministic flex element
    (one unbounded element, or at most one bit of bounded choice,
    never both -- ``(a*a?b)+`` and ``(a?a?c)+`` multiply choices
    across iterations), the branches must not overlap, and each
    edge run must be anchored: by a disjoint separator inside the
    branch, or by the neighbouring iteration's edge alphabet being
    disjoint from it.  ``(s\\d+e\\d+|special)+`` and ``(a?b|c)+``
    qualify; ``([a-z]+|[0-9]+)+`` does not, because a letter run
    can split across iterations, and neither does ``(a+)+``.
    """
    if ambiguous:
        return False
    shapes = [shape for branch in branch_shapes for shape in branch]
    if any(shape.score > _run_score(1, 0) + 1e-9 or shape.max_u > 1
           or shape.max_b > 1 or shape.mixed for shape in shapes):
        return False
    firsts = [shape.first for shape in shapes if shape.first]
    lasts = [shape.last for shape in shapes if shape.last]
    for shape in shapes:
        if shape.lead is not None and not shape.lead_anchored and any(
                _alpha_overlap(state, shape.lead.alpha, last)
                for last in lasts):
            return False
        if shape.trail is not None and not shape.trail_anchored and any(
                _alpha_overlap(state, shape.trail.alpha, first)
                for first in firsts):
            return False
    return True


def _prefix_covers(state, cover, prefix):
    """True when an exact atomic branch prefix makes ``prefix`` unreachable.

    Only a closed, untruncated prefix can cover: an open-ended one
    (``a*+b`` reading as ``a`` + open) may still fail on inputs the
    later branch would match, so it covers nothing.
    """
    if _OPEN_MARKER in cover or len(cover) >= _MAX_PREFIX_LEN:
        return False
    literal = prefix.partition(_OPEN_MARKER)[0]
    if len(cover) > len(literal):
        return False
    state.charge(len(cover) // 2 + 1)
    return all(_chars_compatible(state, cover[k:k + 2], literal[k:k + 2])
               for k in range(0, len(cover), 2))


def _atomic_prefixes(state, branches):
    """Branch prefixes of an atomic group, minus unreachable branches.

    ``(?>a|aa)b`` can only match ``ab``: the ``a`` branch always
    succeeds when ``aa`` would, and the group commits to it, so the
    ``aa`` prefix must not invent an overlap with a sibling ``aab``
    branch.  ``(?>aa|a)b`` keeps both prefixes, because ``a`` is
    reached exactly when ``aa`` fails.
    """
    total = sum(len(branch) for branch in branches)
    state.charge(total * 4)
    if total > 64:
        return set().union(*branches)  # conservative: keep everything
    kept, covering = [], []
    for branch in branches:
        branch_kept = [prefix for prefix in branch
                       if not any(_prefix_covers(state, cover, prefix)
                                  for cover in covering)]
        kept.extend(branch_kept)
        covering.extend(branch_kept)
    return set(kept)


def _is_dangerous_regex(pattern):
    """Heuristic catastrophic-backtracking check for user regexes.

    Returns True for quantified groups containing a variable quantifier,
    an optional atom (``(aa?)+`` repartitions like ``(a+)+``), or
    overlapping alternation branches; for sequential runs of
    overlapping variable-length elements past the _run_score budget
    (``a*a*a*b``, ``.*.*.*remux``, ``(a|aa)?`` repeated -- no
    quantified group is needed for those to hang); and for patterns
    over the length cap (which also keeps ``re.compile`` away from
    deep-nesting recursion in most cases).  Ambiguity and variable
    length propagate outward through nesting, so ``((a|aa))+$`` and
    ``((aa?))+$`` are caught just like their flat spellings, and a
    sequential run inside a group, lookahead or alternation branch
    counts where it sits.  A fixed-count quantifier is just that
    many copies -- ``(a|aa){2}`` and ``(a+){2}`` are allowed, while
    ``(a+){3}`` is a run of three unbounded elements and is not.
    A repeated group whose every run is anchored by a disjoint
    separator or by the neighbouring iteration (see
    _anchored_repeat_safe) cannot repartition, so
    ``(s\\d+e\\d+|special)+`` and ``(a?b|c)+`` are allowed, while
    ``([a-z]+|[0-9]+)+`` stays rejected: a letter run really can
    split across iterations, exponentially.  Atomic groups and
    possessive quantifiers commit their match, so their insides are
    not flagged for ambiguity, wherever they sit: ``(a++)+`` is as
    safe as ``(a|aa)++`` -- but a sequential run inside an atomic
    group still backtracks before the commit, and a
    possessive/atomic branch still overlaps a sibling branch it can
    also match (``(a++b|aaab)+`` backtracks over the branch
    choice), which the open-ended branch prefixes catch.  A ``{0}``
    group never executes, so neither its insides nor its own
    ambiguity count.  Verbose mode and scoped case/ASCII flags are
    tracked (global and scoped), so ``(?x)(a |aa)+`` cannot hide
    its branches behind ignored whitespace or comments, and
    ``((?-i:A|a)x)+`` / ``((?a:\\d)x|５x)+`` are seen as the
    disjoint branches they are.  Conservative: a few safe patterns
    (e.g. ``(\\ba|aa)+``, whose boundary assertion the prefix
    comparison ignores) are rejected too, which the caller logs.
    The guard's own work is globally budgeted; past the budget the
    verdict is conservatively dangerous rather than a stall.
    """
    if not pattern:
        return False
    if not isinstance(pattern, str) or len(pattern) > _MAX_PATTERN_LEN:
        return True
    try:
        return _is_dangerous_regex_inner(_GuardState(), pattern)
    except _GuardBudgetExceeded:
        return True


def _is_dangerous_regex_inner(state, pattern):
    stack = []
    flags = {'i'}  # user rules compile with re.I
    root_shapes = [_zero_shape()]
    pos, end = 0, len(pattern)

    def feed(element_shapes):
        """Add an element to the current sequence; True if dangerous."""
        nonlocal root_shapes
        if stack:
            frame = stack[-1]
            frame[_F_SEQ] = _concat_shapes(state, frame[_F_SEQ],
                                           element_shapes)
            if any(shape.score > _MAX_RUN_SCORE
                   for shape in frame[_F_SEQ]):
                frame[_F_DANGER] = True
            return False
        root_shapes = _concat_shapes(state, root_shapes, element_shapes)
        return any(shape.score > _MAX_RUN_SCORE for shape in root_shapes)

    def feed_atom(shape, atom_end, atom_flags):
        quant = _quantifier_after(pattern, atom_end, atom_flags)
        if quant is None:
            return feed([shape])
        possessive = pattern[quant[0]:quant[0] + 1] == '+'
        return feed(_quantify_shapes(state, [shape], quant[2], quant[3],
                                     possessive))

    while pos < end:
        char = pattern[pos]
        current_flags = stack[-1][_F_FLAGS] if stack else flags
        if 'x' in current_flags:
            # Verbose: unescaped whitespace and #-comments are ignored
            # (inside a character class they are literal, but classes
            # are consumed whole below).
            if char in ' \t\n\r\f\v':
                pos += 1
                continue
            if char == '#':
                newline = pattern.find('\n', pos)
                pos = end if newline == -1 else newline + 1
                continue
        if char == '\\':
            atom, pos = _escape_atom(state, pattern, pos, current_flags)
            if atom is not None:
                _note_atom_at(state, stack, pattern,
                              _WILD if atom is _BACKREF else atom, pos,
                              current_flags)
                shape = _flex_shape(_WILD, 1, 0.0) if atom is _BACKREF \
                    else _atom_shape(atom)
                if feed_atom(shape, pos, current_flags):
                    return True
            continue
        if char == '[':
            atom, pos = _class_atom(state, pattern, pos, current_flags)
            _note_atom_at(state, stack, pattern, atom, pos, current_flags)
            if feed_atom(_atom_shape(atom), pos, current_flags):
                return True
            continue
        if char == '(':
            parsed = _group_prefix(pattern, pos, current_flags)
            if parsed is None:
                # Unrecognized (? construct; treat as a plain group so
                # scanning stays roughly aligned (compile rejects it).
                stack.append([False, [], {''}, False, False, '',
                              False, current_flags, [_zero_shape()], []])
                pos += 1
                continue
            pos, kind, new_flags = parsed
            if kind is None:
                # Global flag group / comment: a global flag change
                # applies to the rest of the enclosing group.
                if stack:
                    stack[-1][_F_FLAGS] = new_flags
                else:
                    flags = new_flags
                continue
            if kind == 'backref':
                # A named backreference matches whatever the group
                # captured, exactly like a numeric one.
                _note_atom_at(state, stack, pattern, _WILD, pos, current_flags)
                if feed_atom(_flex_shape(_WILD, 1, 0.0), pos, current_flags):
                    return True
                continue
            stack.append([False, [], {''}, False, False, kind,
                          False, new_flags, [_zero_shape()], []])
            continue
        if char == ')':
            if not stack:
                return False  # unbalanced; re.compile will reject it anyway
            frame = stack.pop()
            branches = frame[_F_BRANCHES] + [frame[_F_CURRENT]]
            branch_shapes = frame[_F_BRANCH_SEQS] + [frame[_F_SEQ]]
            pos += 1
            quant = _quantifier_after(
                pattern, pos,
                stack[-1][_F_FLAGS] if stack else flags)
            possessive = False
            if quant:
                pos = quant[0]
                suffix = pattern[pos:pos + 1]
                if suffix == '?':  # lazy suffix: still backtracks
                    pos += 1
                elif suffix == '+':  # possessive: commits, cannot repartition
                    possessive = True
                    pos += 1
            never = quant is not None and quant[3] == 0
            # Ambiguity inside this group makes every enclosing group
            # ambiguous too, quantified or not: ((a|aa))+$ must not slip
            # past by hiding the alternation one level down.  It is
            # computed for every alternation, because an unquantified
            # ambiguous group still adds a bit of sequential choice
            # ((a|aa) repeated), and never for a {0} group, which
            # matches empty without executing.
            ambiguous_raw = frame[_F_AMBIG]
            if not ambiguous_raw and not never and len(branches) > 1:
                ambiguous_raw = _branches_overlap(state, branches)
            inner_repeat = frame[_F_REPEAT]
            variable = frame[_F_VARIABLE]
            danger = frame[_F_DANGER]
            ambiguous = ambiguous_raw
            if frame[_F_KIND] in ('atomic', 'lookaround'):
                # An atomic group commits to its first match, and a
                # lookaround consumes nothing, so neither one's
                # ambiguity nor inner repeats/variable length can be
                # repartitioned from outside.  (A quantified ambiguous
                # group INSIDE a lookaround, ``(?=(a|aa)+)``, still
                # executes and stays pending as danger, as does a
                # sequential run inside either.)
                inner_repeat = ambiguous = variable = False
            if never:
                # ((a+){0}b|ab)+ is as safe as (a{0}b|ab)+: the group
                # and everything inside it never run.
                inner_repeat = ambiguous = variable = danger = False
            elif quant and quant[1] and not possessive \
                    and (inner_repeat or ambiguous or variable):
                # A fixed count is just that many copies, scored as
                # a sequential run below; a varying count is safe
                # only when every run is anchored (see
                # _anchored_repeat_safe).
                if quant[2] != quant[3] and not _anchored_repeat_safe(
                        state, branch_shapes, ambiguous_raw):
                    danger = True
            # The group's element shapes for the enclosing sequence.
            if never or frame[_F_KIND] == 'lookaround':
                element_shapes = [_zero_shape()]
            else:
                shapes = [shape for branch in branch_shapes
                          for shape in branch]
                if ambiguous_raw and frame[_F_KIND] in ('', 'capture'):
                    bits = math.log2(len(branch_shapes))
                    shapes = [_ambiguous_adjust(shape, bits)
                              for shape in shapes]
                if frame[_F_KIND] == 'atomic':
                    shapes = [_clone(shape, lead=None, trail=None,
                                     whole=False, barrier=True,
                                     fixed_atoms=())
                              for shape in shapes]
                minimum, maximum = quant[2:] if quant else (1, 1)
                element_shapes = _quantify_shapes(
                    state, shapes, minimum, maximum, possessive)
            if not stack:
                if danger:
                    return True
                if feed(element_shapes):
                    return True
                continue
            parent = stack[-1]
            if danger:
                parent[_F_DANGER] = True
            if not possessive and not never \
                    and frame[_F_KIND] != 'lookaround':
                if inner_repeat or (quant
                                    and _is_variable_repeat(quant)):
                    parent[_F_REPEAT] = True
                # Variable length propagates: the group's own
                # optional atoms, or an optional/variable quantifier
                # on the group itself (an optional atomic group can
                # still be skipped, so that part applies even when
                # the group's insides commit).  A lookaround matches
                # empty either way, so it never varies the length.
                if variable or (quant and _is_variable_length(quant)):
                    parent[_F_VARIABLE] = True
                if ambiguous:
                    parent[_F_AMBIG] = True
            # Merge the group's possible prefixes into the enclosing
            # branch, so a group-led branch is not just _WILD.  A
            # lookaround and a {0} group are zero-width here.
            if frame[_F_KIND] == 'lookaround' or never:
                pass
            elif any(branch is _WILD for branch in branches):
                _note_atom(state, stack, _WILD,
                           quant[2:] if quant else None)
            elif frame[_F_KIND] == 'atomic':
                _note_atom(state, stack,
                           _atomic_prefixes(state, branches),
                           quant[2:] if quant else None)
            else:
                group_prefixes = set().union(*branches)
                _note_atom(state, stack, group_prefixes,
                           quant[2:] if quant else None)
            feed(element_shapes)
            continue
        if char == '|':
            if stack:
                frame = stack[-1]
                frame[_F_BRANCHES].append(frame[_F_CURRENT])
                frame[_F_CURRENT] = {''}
                frame[_F_BRANCH_SEQS].append(frame[_F_SEQ])
                frame[_F_SEQ] = [_zero_shape()]
            else:
                # A top-level branch's run was already scored as it
                # was fed; the next branch starts a fresh sequence.
                root_shapes = [_zero_shape()]
            pos += 1
            continue
        quant = _quantifier_at(pattern, pos)
        if quant:
            pos = quant[0]
            suffix = pattern[pos:pos + 1]
            possessive = suffix == '+'
            if suffix in ('?', '+'):  # lazy / possessive suffix
                pos += 1
            if stack and not possessive:
                if _is_variable_repeat(quant):
                    stack[-1][_F_REPEAT] = True
                if _is_variable_length(quant):
                    stack[-1][_F_VARIABLE] = True
            continue
        if char in '^$':
            pos += 1
            continue
        atom = _WILD if char == '.' else _char_token(char, current_flags)
        _note_atom_at(state, stack, pattern, atom, pos + 1,
                      current_flags)
        if feed_atom(_atom_shape(atom), pos + 1, current_flags):
            return True
        pos += 1
    return False


@functools.lru_cache(maxsize=256)
def _is_dangerous_regex_cached(pattern):
    return _is_dangerous_regex(pattern)


def is_dangerous_regex(pattern):
    """Cached front door for :func:`_is_dangerous_regex`.

    The same user rule is checked several times on the startup path
    (config validation in data_parser, then again inside the token /
    prefer passes); caching keeps that to one guard run per rule.
    """
    if not isinstance(pattern, str):
        return bool(pattern)
    return _is_dangerous_regex_cached(pattern)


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
    """Wire form of a scalar id, or ``None`` when absent.

    This is the spelling sent back to the server (stream URL, API
    query), so it is never rewritten into a comparison-only form: a
    string id keeps its exact characters (``'0123'`` stays ``'0123'``,
    GUID case is preserved) and a numeric id becomes its exact decimal
    string at any magnitude.  Bools and non-scalars are not ids.
    Identity comparisons belong in :func:`id_key`, not here.
    """
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return _int_to_decimal(value)
    if isinstance(value, float):
        return _int_to_decimal(int(value)) \
            if math.isfinite(value) and value.is_integer() else None
    if isinstance(value, str):
        return value.strip() or None
    return None


_RE_GUID = re.compile(
    r'[0-9a-fA-F]{32}'
    r'|[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}'
    r'-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}')


def id_key(value):
    """Comparison key for an id, or ``None`` when absent.

    Server JSON may carry ids as numbers while the playback query
    carries them as strings, and numeric strings may be zero-padded or
    signed (``123`` vs ``'0123'`` vs ``'+123'`` vs ``'＋123'``,
    Unicode digits included): all spellings of one number share a
    key, at any magnitude.  GUID-shaped ids compare
    case-insensitively and ignore dashes and the usual wrappers
    (``{...}``, ``(...)``, ``urn:uuid:...``, nested in any
    combination -- Emby/Jellyfin and .NET-flavoured clients hand
    the same GUID out in all of these); every other string keeps its
    exact case, since opaque ids may be case-sensitive.  The key is
    only for comparison -- never send it to the server (see
    :func:`normalize_id`).
    """
    wire = normalize_id(value)
    if wire is None:
        return None
    canonical = _canonical_int_text(wire)
    if canonical is not None:
        return canonical
    guid = wire
    while True:
        if guid.lower().startswith('urn:uuid:'):
            guid = guid[len('urn:uuid:'):]
        elif len(guid) > 2 and (guid[0], guid[-1]) \
                in (('{', '}'), ('(', ')')):
            guid = guid[1:-1]
        else:
            break
    if _RE_GUID.fullmatch(guid):
        return guid.replace('-', '').lower()
    return wire


def source_identity(ep, source):
    """``(wire_id, origin)`` identifying one media source of an episode.

    A source's own ``Id`` wins; without one, the source's ``ItemId``
    and then the episode's ``Id`` identify it (default and alternate
    alike -- the same fallback chain everywhere, so the filter, the
    flattening dedup and parse_item agree on who is playing).
    ``origin`` names the namespace the id came from -- ``'source'``
    for a real source id, ``'item-self'`` for the source's own
    ItemId, ``'item-parent'`` for the episode Id fallback -- and the
    namespaces must not dedup against each other, or an alternate
    whose ItemId happens to equal the default source's id (or the
    parent episode's Id, when the default source itself fell back to
    it) would be silently dropped.
    """
    wire = normalize_id(source.get('Id')) if isinstance(source, dict) \
        else None
    if wire is not None:
        return wire, 'source'
    candidates = (
        (source.get('ItemId') if isinstance(source, dict) else None,
         'item-self'),
        (ep.get('Id') if isinstance(ep, dict) else None, 'item-parent'))
    for candidate, origin in candidates:
        wire = normalize_id(candidate)
        if wire is not None:
            return wire, origin
    return None, None


def _has_source_id(ep, media_source_id):
    target = id_key(media_source_id)
    if target is None:
        return False
    return any(id_key(source_identity(ep, so)[0]) == target
               for so in _media_sources(ep))


def _path_matches(ep, file_path):
    return paths_equal(_path(ep), file_path) or any(
        paths_equal(so.get('Path'), file_path)
        for so in _media_sources(ep))


def _item_id_keys(ep):
    """Comparison keys of an entry's item identities (own Id, ItemIds)."""
    keys = {id_key(ep.get('Id'))} if isinstance(ep, dict) else set()
    keys.update(id_key(so.get('ItemId')) for so in _media_sources(ep))
    keys.discard(None)
    return keys


def _normalized_basename(path):
    """Basename for stale-id comparison, tolerant of spelling drift.

    The playing file's name may come back with different case, a
    Windows separator, trailing whitespace or a decomposed Unicode
    spelling (NFC vs NFD) than the server's path; none of those is
    a different file, so they must not lose the resume position.
    """
    name = basename(path).strip()
    return unicodedata.normalize(
        'NFC', unicodedata.normalize('NFC', name).casefold())


def find_current(episodes, file_path, media_source_id, item_id=''):
    """Locate the playing episode.

    An explicit media source id names the version actually playing, so it
    wins whenever it matches an entry: ``file_path`` may still point at
    the default version (strm multi-version) or have been rewritten by a
    mount/path translation.  When several entries share one source id
    (malformed data), a unique ``item_id`` match among them outranks
    the path -- the path may point at the default version while the
    item id names the alternate actually playing -- and a unique exact
    path disambiguates only after that.  A shared id with neither
    unique match is ambiguous -- guessing the first entry could swap
    in a sibling version or another episode entirely, so it counts as
    not found and the caller leaves the list untouched.  When no
    source id matches at all (stale/reissued id), the fallback is a
    unique item id whose basename agrees with the playing file, then
    a unique exact path; ambiguous duplicates of either kind are not
    inherited from, matching the unique-match semantics the playlist
    builder uses for the same stale-id situation.
    """
    by_id = [ep for ep in episodes if _has_source_id(ep, media_source_id)]
    playing_item = id_key(item_id)
    if by_id:
        if len(by_id) == 1:
            return by_id[0]
        by_item = [ep for ep in by_id
                   if playing_item and playing_item in _item_id_keys(ep)]
        if len(by_item) == 1:
            return by_item[0]
        by_path = [ep for ep in by_id if _path_matches(ep, file_path)]
        return by_path[0] if len(by_path) == 1 else None
    playing_name = _normalized_basename(file_path)
    by_item = [ep for ep in episodes
               if playing_item and playing_item in _item_id_keys(ep)
               and playing_name
               and playing_name in {
                   _normalized_basename(_path(ep)),
                   *(_normalized_basename(so.get('Path'))
                     for so in _media_sources(ep))}]
    if len(by_item) == 1:
        return by_item[0]
    by_path = [ep for ep in episodes if _path_matches(ep, file_path)]
    # A unique path that contradicts a (necessarily ambiguous) item
    # match is conflicting evidence, not a disambiguation.
    if len(by_path) == 1 and (not by_item
                              or any(ep is by_path[0] for ep in by_item)):
        return by_path[0]
    return None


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
    if not cut_keys:
        return []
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


def _salvage_empty_alternatives(pattern):
    """Drop empty and zero-width alternatives (``720||1080``, ``(^|720)``).

    An empty alternative matches everywhere and carries no signal; the
    token side filters its empty matches out, so the prefer side drops
    the alternative itself instead of discarding the whole rule.  The
    same goes for alternatives made only of zero-width constructs --
    anchors (``^``, ``$``, ``\\b``), empty groups (``(?:)``,
    ``((?:))``, ``(?:^)``) and, in verbose mode, whitespace and
    comments -- which otherwise poison an otherwise usable rule.
    The scan tracks group frames, so prefixed openers salvage like
    plain ones -- ``(?:|720)``, ``(?i:|720)``, ``(?P<x>|720)`` and
    ``(?>|720)`` all keep their non-empty alternative -- while ``|``
    inside a character class, escaped, or anywhere inside a
    conditional / lookaround (where an empty branch is load-bearing:
    ``(?(1)a|)`` and ``(?=|720)`` mean what they say, and the
    empty-match check downstream discards such rules) is kept.  A
    ``(? (`` spelling inside a class or escaped is literal text and
    does not disable salvaging for the whole pattern.  Global flag
    groups inside a dropped alternative are kept, since they govern
    the alternatives that remain; capturing groups are only
    load-bearing when the pattern contains a backreference or a
    conditional that could name them.
    """
    has_backref = bool(re.search(r'\\[1-9]|\(\?P=|\(\?\(', pattern))
    # Kept output as [text, keep_even_if_its_alternative_is_dropped]
    # chunks; only global flag groups are kept that way.
    kept = []
    # Frames of [kind, flags, alternative_is_meaningful,
    # alternative_start, has_meaningful_alternative, separator_index,
    # salvageable]; the bottom frame is the top level.
    stack = [['', set(), False, 0, False, None, True]]

    def append(text, meaningful=False, keep=False):
        kept.append([text, keep])
        if meaningful:
            stack[-1][2] = True

    def drop_zero_alternative(frame):
        # Remove the current alternative's chunks, retaining any
        # global flag groups among them.
        kept[frame[3]:] = [chunk for chunk in kept[frame[3]:]
                            if chunk[1]]
        frame[3] = len(kept)
        frame[2] = False

    def drop_trailing_zero(frame):
        # At a closing paren / end of pattern, a zero-width last
        # alternative takes its separator with it.
        if frame[6] and frame[4] and not frame[2]:
            retained = [chunk for chunk in kept[frame[3]:] if chunk[1]]
            kept[frame[5]:] = retained
            frame[3] = len(kept)

    i = 0
    while i < len(pattern):
        frame = stack[-1]
        char = pattern[i]
        if 'x' in frame[1]:
            # Verbose whitespace and comments are not content.
            if char in ' \t\n\r\f\v':
                append(char)
                i += 1
                continue
            if char == '#':
                newline = pattern.find('\n', i)
                stop = len(pattern) if newline == -1 else newline
                append(pattern[i:stop])
                i = stop
                continue
        if char == '\\' and i + 1 < len(pattern):
            append(pattern[i:i + 2],
                   meaningful=pattern[i + 1] not in 'bBAZz')
            i += 2
            continue
        if char == '[':
            # Copy the whole class verbatim (a leading ']' is literal,
            # '|' inside is literal too).
            j = i + 1
            if pattern[j:j + 1] == '^':
                j += 1
            if pattern[j:j + 1] == ']':
                j += 1
            while j < len(pattern) and pattern[j] != ']':
                j += 2 if pattern[j] == '\\' else 1
            j = min(j + 1, len(pattern))
            append(pattern[i:j], meaningful=True)
            i = j
            continue
        if char == '(':
            parsed = _group_prefix(pattern, i, frame[1])
            if parsed is None:
                append(char, meaningful=True)
                i += 1
                continue
            end, kind, new_flags = parsed
            if kind is None:
                if pattern.startswith('(?#', i):
                    append(pattern[i:end])  # comment: zero-width
                else:
                    # Global flags govern what follows; keep them
                    # even if this alternative is dropped.
                    append(pattern[i:end], keep=True)
                    frame[1] = new_flags
            elif kind == 'backref':
                append(pattern[i:end], meaningful=True)
            else:
                append(pattern[i:end])
                stack.append([kind, new_flags, False, len(kept), False,
                              None, frame[6] and kind not in
                              ('conditional', 'lookaround')])
            i = end
            continue
        if char == ')':
            if len(stack) == 1:
                append(char, meaningful=True)  # unbalanced; compile rejects
                i += 1
                continue
            drop_trailing_zero(frame)
            meaningful = frame[4] or frame[2] \
                or frame[0] in ('conditional', 'lookaround') \
                or (frame[0] == 'capture' and has_backref)
            stack.pop()
            append(char, meaningful=meaningful)
            i += 1
            continue
        if char == '|':
            j = i
            while j < len(pattern) and pattern[j] == '|':
                j += 1
            if not frame[6]:
                append('|' * (j - i))  # load-bearing: keep verbatim
                frame[2] = False
                frame[3] = len(kept)
            elif frame[2]:
                append('|')
                frame[4] = True
                frame[5] = len(kept) - 1
                frame[2] = False
                frame[3] = len(kept)
            else:
                drop_zero_alternative(frame)
            i = j
            continue
        quant = _quantifier_at(pattern, i)
        if quant:
            # A quantifier on a zero-width atom is still zero-width;
            # on a meaningful atom the alternative is already marked.
            stop = quant[0]
            if pattern[stop:stop + 1] in ('?', '+'):
                stop += 1  # lazy / possessive suffix
            append(pattern[i:stop])
            i = stop
            continue
        append(char, meaningful=char not in '^$')
        i += 1
    drop_trailing_zero(stack[-1])
    return ''.join(chunk[0] for chunk in kept)


# Probes for prefer rules that match (almost) every name: a rule
# hitting all of these carries no version signal, exactly like an
# empty-matching rule.  The probes are realistic basename shapes --
# every one has an extension dot, digits and a separator, so rules
# such as ``\.``, ``\d`` and ``[._\- ]``, which match every real
# episode file and would collapse each episode to its first-listed
# version, are recognised as non-discriminating -- while real rules
# (``720``, ``remux``, ``mkv``, ``s01``, ``_``, ``a|0``) miss at
# least one probe.  This also catches zero-width-only rules (a bare
# word-boundary assertion matches every filename but not the empty
# string, so the empty check alone misses it) and universal classes.
_PREFER_PROBES = ('movie.2024.1080p.mkv', 'show s01e02.mp4',
                  'show_s22e34.mov', 'film 1999 480p.strm',
                  'series.s02e11.web-dl.ts', 'title_ep03_2160p.mkv')


def version_prefer_for_playlist(cur_list, eps_data, ep_success_map=None, current_key='',
                                file_path='', rules=(), enabled=True, media_source_id='',
                                item_id=''):
    """Choose one version per episode key for the playlist.

    Priority: a single version; the version actually playing for the current
    key; a version already selected by the filter pass (``ep_success_map``);
    then the first ``version_prefer`` regex that matches a version's own
    basename (matched per name, never on a joined string).  Rules rejected
    by :func:`is_dangerous_regex` are skipped.  Leading/trailing
    whitespace of a rule is trimmed (ini lists are comma-separated, so
    ``720, remux`` must not require a leading space); write ``\\s`` or
    ``[ ]`` in the rule to match a literal edge space.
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
        rule = rule.strip()
        if not rule or len(rule) > _MAX_PATTERN_LEN:
            # Over-cap rules are discarded by the guard anyway;
            # checking the length first keeps a crafted rule from
            # making the salvage scan quadratic before the cap.
            continue
        rule = _salvage_empty_alternatives(rule)
        if not rule or is_dangerous_regex(rule):
            continue
        try:
            compiled = re.compile(rule, re.I)
        except (re.error, RecursionError, OverflowError):
            continue
        if compiled.search('') or all(
                compiled.search(probe) for probe in _PREFER_PROBES):
            # A rule matching the empty string (``a*``, ``(?:)``) or
            # every probe name (a bare word-boundary assertion, ``.``)
            # hits every version and would arbitrarily collapse each
            # episode to its first source.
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
            # Shared source id: a unique item id outranks the path,
            # which may point at the default version (see find_current).
            playing_item = id_key(item_id)
            by_item = [ep for ep in pool
                       if playing_item
                       and playing_item in _item_id_keys(ep)]
            if len(by_item) == 1:
                result.append(by_item[0])
            else:
                result.append(next((ep for ep in pool
                                    if _path_matches(ep, file_path)),
                                   pool[0]))
            continue
        if key in success_map:
            result.append(success_map[key])
            continue

        # Match each name on its own: a rule like ".*remux" must not latch
        # onto the first source through a joined string.
        # Search the original-case basename: the patterns already
        # compile case-insensitively, and lowercasing the name first
        # would make a scoped ``(?-i:720P)`` rule unable to fire.
        picked = next((ep for pattern in patterns for ep in sources
                       if pattern.search(
                           basename(_path(ep))[:_MAX_PREFER_NAME])),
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
                   version_filter_re='', version_prefer=(), version_prefer_enabled=True,
                   item_id=''):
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
            version_filter_re, version_prefer, version_prefer_enabled,
            item_id)
    seq_keys = dedup_keys(keys)
    if len(seq_keys) == len(episodes):
        return list(episodes)

    ep_current = find_current(episodes, file_path, media_source_id, item_id)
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
            media_source_id=media_source_id, item_id=item_id)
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
        media_source_id=media_source_id, item_id=item_id)
    return _assemble(seq_keys, episodes, ep_current,
                     token_hits, primary, secondary, prefer)


def _filter_with_specials(episodes, keys, file_path, media_source_id,
                          playlist, version_filter_re, version_prefer,
                          version_prefer_enabled, item_id=''):
    """Collapse numbered episodes while unnumbered specials stay in place."""
    keyed = [ep for ep, key in zip(episodes, keys) if key is not None]
    if not keyed:
        return list(episodes)
    ep_current = find_current(episodes, file_path, media_source_id, item_id)
    if ep_current is None:
        # The playing file is not in the list at all; do not guess.
        return list(episodes)

    if episode_key(ep_current) is not None:
        filtered = version_filter(
            keyed, file_path, media_source_id, playlist, version_filter_re,
            version_prefer, version_prefer_enabled, item_id)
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
            # A regular season number at any magnitude: _key_part keeps
            # huge seasons as canonical decimal strings, which are
            # still > 0 (only '0' itself is the S0 season).
            parent = _key_part(ep.get('ParentIndexNumber')) \
                if isinstance(ep, dict) else None
            if isinstance(parent, int):
                return parent > 0
            canonical = _canonical_int_text(parent) \
                if isinstance(parent, str) else None
            return canonical not in (None, '0') \
                and not canonical.startswith('-')

        anchor = next((ep for ep in keyed if _path(ep) and is_regular(ep)),
                      next((ep for ep in keyed if _path(ep)), keyed[0]))
        anchor_path = _path(anchor)
        heuristic = _heuristic_partial(
            keyed, keyed_keys, seq_keys, anchor, anchor_path)
        builtin_res = []
        if ver_re:
            # Mirror numbered playback: the builtin pass only runs with
            # a configured filter, and the stronger heuristic (more keys
            # covered) ranks first.  The sequence cut starts at the
            # anchor's key and skips S0 keys wherever they sit:
            # sequence_from_current anchors at cut_keys[0], so leaving
            # an S0 key in front (the common S0-interleaved shape)
            # would make the sequence permanently empty and silently
            # demote builtin below version_prefer.  S0 itself is still
            # assembled from the other layers.
            regular_keys = {episode_key(ep) for ep in keyed
                            if is_regular(ep)}
            anchor_key = episode_key(anchor)
            cut_keys = [key for key in seq_keys[seq_keys.index(anchor_key):]
                        if key in regular_keys] \
                if anchor_key in seq_keys else seq_keys
            _, builtin_res = _builtin_pass(
                keyed, keyed, anchor, seq_keys, cut_keys,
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
