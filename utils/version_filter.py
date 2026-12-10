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
    is ``123``), so an id and an episode number spelled with them
    agree with their ASCII forms everywhere this is used.
    """
    text = text.strip()
    if not _RE_INT_TEXT.fullmatch(text):
        return None
    sign = '-' if text.startswith('-') else ''
    digits = ''.join(str(int(char)) for char in text.lstrip('+-'))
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
# spellings of it) -- and the match inputs are length-capped.  Polynomial
# patterns (``a*a*a*b``), ambiguous alternation beyond a shared literal
# prefix and quantified backreferences can still be slow; the rules come
# from the user's own ini, so the residual risk is a self-inflicted
# slowdown, bounded by the caps.  Branch prefixes are compared after
# folding each character (case, Unicode digits, Unicode whitespace) so
# spellings such as ſ/s, ς/σ, ı/i or a fullwidth digit cannot hide an
# ambiguous alternation; the guard's own work is budget-capped so a
# crafted pattern cannot stall it either.
_MAX_TOKEN_TEXT = 2048
_MAX_PREFER_NAME = 512
_MAX_PATTERN_LEN = 2048
# Brace-quantifier counts are ASCII digits only in Python re: a
# ``{١,٢}`` is literal text, not a quantifier, so the guard must not
# read it as one either.
_RE_BRACE_QUANT = re.compile(r'\{([0-9]*)(?:,([0-9]*))?\}')
_RE_OCTAL = re.compile(r'[0-7]{1,3}')
_WILD = object()  # alternation branch that can start with (almost) anything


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
# canonical representative of everything ``re.I`` would also match, so
# an ambiguous alternation cannot hide behind a Unicode spelling:
# ``ı``/``İ`` fold to ``i`` (``casefold`` alone leaves ``ı`` untouched
# and expands ``İ`` to two code points, yet ``re.I`` matches all of
# ``i I ı İ`` against each other).  Digits fold by value, not to one
# representative: fullwidth ``５`` is ``5``, while distinct digits
# stay distinct and same-width rules such as ``(1080p|2160p)+`` /
# ``(x264|x265)+`` are not rejected.  Whitespace likewise keeps its
# own identity.  ``\d`` / ``\s`` are sentinel atoms (below) that
# _branches_overlap matches against any literal digit / whitespace,
# ``５`` and ``\xa0`` included.
_FOLD_SPECIAL = {'ı': 'i', 'İ': 'i'}
# ``\d`` / ``\s`` (and classes covering every digit / whitespace)
# are one sentinel character in branch prefixes, not ten / twenty-nine
# enumerated ones: enumerating made ``\d{4}`` explode the prefix set
# into _WILD and reject ``(\d{4}|720p)+``.  _branches_overlap expands
# sentinels only against digit/whitespace characters actually present
# in the other prefixes.  A literal sentinel character in a user
# pattern collides with the class meaning -- conservative only (it
# can add a false overlap, never hide a real one).
_DIGIT_SENTINEL = '\ue000'
_SPACE_SENTINEL = '\ue001'
_DIGITS = frozenset('0123456789')
_WHITESPACE = frozenset(
    '\t\n\v\f\r \x1c\x1d\x1e\x1f\x85\xa0\u1680'
    '\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009'
    '\u200a\u2028\u2029\u202f\u205f\u3000')
_DIGIT_ATOM = frozenset({_DIGIT_SENTINEL})
_SPACE_ATOM = frozenset({_SPACE_SENTINEL})


def _fold_char(char):
    if char in _FOLD_SPECIAL:
        return _FOLD_SPECIAL[char]
    if char.isdecimal():
        return str(int(char))
    if char.isspace():
        return char
    return char.casefold()



# Prefix-set budgets.  Enumerating every expansion of a class such as
# ``[a-z]{4}`` (456976 prefixes) or every prefix substring of a long
# branch once made the guard itself quadratic on crafted patterns --
# seconds of startup stall from a 261-character rule.  Past the budget
# a branch degrades to ``_WILD`` (conservative: an alternation against
# it is rejected, a lone quantified group is not), and prefixes are
# truncated, so two branches sharing their first 64 folded characters
# count as overlapping even if they diverge later.
_MAX_PREFIX_VARIANTS = 1024
_MAX_PREFIX_LEN = 64
_MAX_OVERLAP_CHARS = 32768


def _branches_overlap(branches):
    """True when two alternation branches can match a common prefix.

    A branch is a set of possible literal prefixes (an optional atom
    forks the set, so ``a?b`` yields ``{'b', 'ab'}``) or ``_WILD``.
    Two prefixes overlap when one is a prefix of the other, so a dict
    of every full prefix to its branch plus a probe of each prefix's
    proper prefixes decides it in near-linear time; pairwise branch
    comparison was quadratic in the branch count (200 branches of
    ``aa[ab]{4}`` took ~0.6s, and prefer rules are checked on the
    playback-start path).
    """
    if len(branches) < 2:
        return False
    total = sum(len(text) for branch in branches if branch is not _WILD
                for text in branch)
    if total > _MAX_OVERLAP_CHARS:
        return True  # over budget: conservative, never quadratic
    owner = {}
    for index, branch in enumerate(branches):
        if branch is _WILD or '' in branch:
            return True
        for text in branch:
            if owner.setdefault(text, index) != index:
                return True  # identical prefix in two branches
    for index, branch in enumerate(branches):
        for text in branch:
            for cut in range(1, len(text)):
                other = owner.get(text[:cut])
                if other is not None and other != index:
                    return True
    # Sentinel prefixes (``\d`` / ``\s``) overlap a literal prefix
    # when some concrete spelling of the sentinel does.  Expand each
    # sentinel only over digit/whitespace characters that actually
    # occur in the prefixes -- a spelling using any other character
    # cannot equal, prefix, or be prefixed by another branch's
    # prefix.  The expansion count is budget-capped like everything
    # else here.
    texts = [(index, text) for index, branch in enumerate(branches)
              for text in branch]
    if not any(_DIGIT_SENTINEL in text or _SPACE_SENTINEL in text
               for _index, text in texts):
        return False
    digit_alphabet = sorted({char for _index, text in texts
                             for char in text if char in _DIGITS})
    space_alphabet = sorted({char for _index, text in texts
                             for char in text if char in _WHITESPACE})
    if not digit_alphabet and not space_alphabet:
        return False
    full_owners = {}
    proper_owners = {}
    for index, text in texts:
        full_owners.setdefault(text, set()).add(index)
        for cut in range(1, len(text)):
            proper_owners.setdefault(text[:cut], set()).add(index)
    branch_max = [max((len(text) for text in branch), default=0)
                  for branch in branches]
    budget = _MAX_OVERLAP_CHARS
    for index, text in texts:
        if _DIGIT_SENTINEL not in text and _SPACE_SENTINEL not in text:
            continue
        # Past the longest other-branch prefix, only that prefix
        # being a proper prefix of this one can overlap.
        limit = max(length for j, length in enumerate(branch_max)
                    if j != index)
        variants = ['']
        for char in text[:limit]:
            if char == _DIGIT_SENTINEL:
                choices = digit_alphabet
            elif char == _SPACE_SENTINEL:
                choices = space_alphabet
            else:
                choices = (char,)
            if not choices:
                variants = []
                break
            if len(variants) * len(choices) > budget:
                return True  # over budget: conservative
            variants = [variant + choice for variant in variants
                        for choice in choices]
        budget -= len(variants)
        for variant in variants:
            owners = full_owners.get(variant, set()) \
                | proper_owners.get(variant, set())
            if owners - {index}:
                return True
            for cut in range(1, len(variant)):
                if full_owners.get(variant[:cut], set()) - {index}:
                    return True
    return False


_ESCAPE_CHARS = {'n': '\n', 'r': '\r', 't': '\t', 'f': '\f',
                 'v': '\v', 'a': '\a'}


def _escape_atom(pattern, pos):
    """``(atom, end)`` for the escape at ``pos`` (a backslash).

    ``atom`` is a folded literal character (user rules compile
    case-insensitively), a set of folded characters for the digit/space
    classes (see ``_DIGIT_ATOM`` / ``_SPACE_ATOM``),
    ``_WILD`` for other classes/backreferences, or ``None`` for
    zero-width escapes.  Hex/octal/unicode escapes are decoded so
    ``\x61`` and ``\141`` are seen as the ``a`` they match, and the full
    escape is consumed so its digits are not mistaken for literals.
    """
    nxt = pattern[pos + 1:pos + 2]
    if not nxt:
        return _WILD, pos + 1
    if nxt in 'bBAZz':  # zero-width escapes start nothing
        return None, pos + 2
    if nxt == 'd':
        return _DIGIT_ATOM, pos + 2
    if nxt == 's':
        return _SPACE_ATOM, pos + 2
    if nxt in 'DwWS':
        return _WILD, pos + 2
    if nxt in 'xuU':
        width = {'x': 2, 'u': 4, 'U': 8}[nxt]
        digits = pattern[pos + 2:pos + 2 + width]
        if len(digits) == width and all(c in '0123456789abcdefABCDEF'
                                        for c in digits):
            try:
                return _fold_char(chr(int(digits, 16))), pos + 2 + width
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
            return _fold_char(chr(int(octal.group(0), 8))), \
                pos + 1 + len(octal.group(0))
        return _WILD, pos + 2
    return _fold_char(_ESCAPE_CHARS.get(nxt, nxt)), pos + 2


# Frame layout for is_dangerous_regex:
# [inner_repeat, branches, current_prefixes, ambiguous, prefix_frozen,
#  kind, variable_length, flags]
# kind is '', 'atomic', 'lookaround' or 'conditional'; flags is the set of inline flag
# letters in effect inside the group (only 'x' changes parsing here).
_F_REPEAT, _F_BRANCHES, _F_CURRENT, _F_AMBIG, _F_FROZEN, _F_KIND, \
    _F_VARIABLE, _F_FLAGS = range(8)


def _note_atom(stack, atom, quant=None):
    """Record an atom in the innermost group's current branch prefixes.

    ``quant`` is the ``(minimum, maximum)`` of a quantifier following the
    atom: an optional atom forks the prefix set (the branch may skip it),
    a repeating atom adds a one-extra-repetition representative.
    """
    if not stack:
        return
    frame = stack[-1]
    if frame[_F_FROZEN]:  # prefix already frozen by an earlier wild atom
        return
    current = frame[_F_CURRENT]
    if atom is _WILD:
        if current == {''}:
            frame[_F_CURRENT] = _WILD
        else:
            # The literal prefix so far still names how the branch
            # starts; freeze it instead of discarding it.
            frame[_F_FROZEN] = True
        return
    if current is _WILD:
        return
    minimum, maximum = quant or (1, 1)
    if maximum == 0:
        return  # atom matches empty only; prefixes unchanged
    # ``atom`` is one folded literal string or a set of them (a character
    # class or a merged group); each repetition cross-multiplies the
    # prefixes, bounded by the variant budget.
    atoms = atom if isinstance(atom, (set, frozenset)) else {atom}
    base = minimum if minimum > 0 else 1
    reps = {''}
    for _ in range(min(base, 4)):
        if len(reps) * len(atoms) > _MAX_PREFIX_VARIANTS:
            _note_atom(stack, _WILD)
            return
        reps = {rep + one for rep in reps for one in atoms}
    if len(current) * len(reps) > _MAX_PREFIX_VARIANTS:
        _note_atom(stack, _WILD)
        return
    variants = {prefix + rep for prefix in current for rep in reps}
    if minimum == 0:
        variants |= current
    if (maximum is None or maximum > base) \
            and len(variants) * len(atoms) <= _MAX_PREFIX_VARIANTS:
        variants |= {prefix + rep + one for prefix in current
                     for rep in reps for one in atoms}
    variants = {prefix[:_MAX_PREFIX_LEN] for prefix in variants}
    frame[_F_CURRENT] = variants \
        if len(variants) <= _MAX_PREFIX_VARIANTS else _WILD


def _note_atom_at(stack, pattern, atom, end):
    """Note an atom ending at ``end``, peeking at its quantifier."""
    quant = _quantifier_at(pattern, end)
    _note_atom(stack, atom, quant[2:] if quant else None)


def _class_atom(pattern, pos):
    """``(atom, end)`` for the character class at ``pos`` (a ``[``).

    Small positive classes expand to their folded character set, so
    ``[0-9]p`` and ``720p`` are seen as the disjoint prefixes they are
    and ``[]a]`` really contains ``]`` (a ``]`` right after ``[`` or
    ``[^`` is a literal, not the closer).  Digit/space classes inside a class
    fold like they do outside; negated, huge or otherwise escape-
    bearing classes stay ``_WILD`` (conservative: ``([!-~]|é)+`` and
    ``([\\w]|a)+`` are rejected although they are safe).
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
    if negated or '[:' in body:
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
                items.append(('set', None, _DIGIT_ATOM))
            elif nxt == 's':
                items.append(('set', None, _SPACE_ATOM))
            elif nxt in _ESCAPE_CHARS:
                raw = _ESCAPE_CHARS[nxt]
                items.append(('esc', raw, _fold_char(raw)))
            elif nxt and nxt.isalnum():
                return _WILD, end  # word/negated/hex escapes: stay wild
            elif nxt:
                items.append(('esc', nxt, _fold_char(nxt)))
            else:
                return _WILD, end
            i += 2
        else:
            items.append(('char', char, _fold_char(char)))
            i += 1
    chars = set()
    i = 0
    while i < len(items):
        if i + 2 < len(items) and items[i + 1][:2] == ('char', '-') \
                and items[i][0] != 'set' and items[i + 2][0] != 'set':
            lo, hi = ord(items[i][1]), ord(items[i + 2][1])
            if hi < lo or hi - lo > 64:
                return _WILD, end
            chars.update(_fold_char(chr(code))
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
    if _DIGITS <= chars:
        chars = (chars - _DIGITS) | {_DIGIT_SENTINEL}
    if _WHITESPACE <= chars:
        chars = (chars - _WHITESPACE) | {_SPACE_SENTINEL}
    return (frozenset(chars) if chars else _WILD), end


def _group_prefix(pattern, pos, flags):
    """Parse a group opener at ``pos``.

    Returns ``(end, kind, flags)`` for a group that opens a frame,
    ``(end, None, flags)`` for a self-contained construct (comment,
    backreference, global flag group -- whose flags the caller adopts),
    or ``None`` when ``(?`` does not start a recognized construct
    (``re.compile`` will reject the pattern anyway).
    """
    if pattern[pos + 1:pos + 2] != '?':
        return pos + 1, '', flags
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
        return (close + 1, '', flags) if close != -1 else None
    if rest.startswith('P='):
        close = pattern.find(')', pos + 2)
        return (close + 1, None, flags) if close != -1 else None
    if rest.startswith('('):
        # Conditional (?(id)yes|no): the branches live in one frame.
        close = pattern.find(')', pos + 2)
        return (close + 1, 'conditional', flags) if close != -1 else None
    match = re.match(r'([a-zA-Z]*)(?:-([a-zA-Z]*))?([:)])', rest)
    if not match or (not match.group(1) and not match.group(2)):
        return None
    new_flags = (flags | set(match.group(1))) - set(match.group(2) or '')
    if match.group(3) == ')':
        return pos + 2 + match.end(), None, new_flags  # global flags
    return pos + 2 + match.end(), '', new_flags


def _is_dangerous_regex(pattern):
    """Heuristic catastrophic-backtracking check for user regexes.

    Returns True for quantified groups containing a variable quantifier,
    an optional atom (``(aa?)+`` repartitions like ``(a+)+``), or
    overlapping alternation branches, and for patterns over the length
    cap (which also keeps ``re.compile`` away from deep-nesting
    recursion in most cases).  Ambiguity and variable length propagate
    outward through nesting, so ``((a|aa))+$`` and ``((aa?))+$`` are
    caught just like their flat spellings.  Atomic groups and possessive
    quantifiers commit their match, so they are not flagged, wherever
    they sit: ``(a++)+`` is as safe as ``(a|aa)++``.  Verbose mode is
    tracked (global and scoped), so ``(?x)(a |aa)+`` cannot hide its
    branches behind ignored whitespace or comments.  Conservative: a
    few safe patterns (e.g. ``(ab?c)+``, ``(1080p?|720p)+``,
    ``([a-z]{4}|720p)+``) are rejected too, which the caller logs.
    """
    if not pattern:
        return False
    if not isinstance(pattern, str) or len(pattern) > _MAX_PATTERN_LEN:
        return True
    stack = []
    flags = set()  # flags in effect outside any group
    pos, end = 0, len(pattern)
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
            atom, pos = _escape_atom(pattern, pos)
            if atom is not None:
                _note_atom_at(stack, pattern, atom, pos)
            continue
        if char == '[':
            atom, pos = _class_atom(pattern, pos)
            _note_atom_at(stack, pattern, atom, pos)
            continue
        if char == '(':
            parsed = _group_prefix(pattern, pos, current_flags)
            if parsed is None:
                # Unrecognized (? construct; treat as a plain group so
                # scanning stays roughly aligned (compile rejects it).
                stack.append([False, [], {''}, False, False, '',
                              False, current_flags])
                pos += 1
                continue
            pos, kind, new_flags = parsed
            if kind is None:
                # Global flag group / comment / backreference: a global
                # flag change applies to the rest of the enclosing group.
                if stack:
                    stack[-1][_F_FLAGS] = new_flags
                else:
                    flags = new_flags
                continue
            stack.append([False, [], {''}, False, False, kind,
                          False, new_flags])
            continue
        if char == ')':
            if not stack:
                return False  # unbalanced; re.compile will reject it anyway
            frame = stack.pop()
            branches = frame[_F_BRANCHES] + [frame[_F_CURRENT]]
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
            # Ambiguity inside this group makes every enclosing group
            # ambiguous too, quantified or not: ((a|aa))+$ must not slip
            # past by hiding the alternation one level down.  Only
            # compute it when it can matter (this group is repeat-
            # quantified or an enclosing group might be).
            ambiguous = frame[_F_AMBIG]
            if not ambiguous and (stack or (quant and quant[1])):
                ambiguous = _branches_overlap(branches)
            inner_repeat = frame[_F_REPEAT]
            variable = frame[_F_VARIABLE]
            if frame[_F_KIND] in ('atomic', 'lookaround'):
                # An atomic group commits to its first match, and a
                # lookaround consumes nothing, so neither one's
                # ambiguity nor inner repeats/variable length can be
                # repartitioned from outside.  (A quantified ambiguous
                # group INSIDE a lookaround, ``(?=(a|aa)+)``, is still
                # caught when that inner group itself closes.)
                inner_repeat = ambiguous = variable = False
            if quant and quant[1] and not possessive \
                    and (inner_repeat or ambiguous or variable):
                return True
            if stack:
                parent = stack[-1]
                if not possessive:
                    if inner_repeat or (quant
                                        and _is_variable_repeat(quant)):
                        parent[_F_REPEAT] = True
                    # Variable length propagates: the group's own
                    # optional atoms, or an optional/variable quantifier
                    # on the group itself (an optional atomic group can
                    # still be skipped, so that part applies even when
                    # the group's insides commit).  A lookaround matches
                    # empty either way, so it never varies the length.
                    if variable or (quant and _is_variable_length(quant)
                                    and frame[_F_KIND] != 'lookaround'):
                        parent[_F_VARIABLE] = True
                    if ambiguous:
                        parent[_F_AMBIG] = True
                # Merge the group's possible prefixes into the enclosing
                # branch, so a group-led branch is not just _WILD.
                if frame[_F_KIND] == 'lookaround':
                    pass  # zero-width: the branch prefix is unchanged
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
                frame[_F_BRANCHES].append(frame[_F_CURRENT])
                frame[_F_CURRENT] = {''}
                frame[_F_FROZEN] = False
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
        _note_atom_at(stack, pattern,
                      _WILD if char == '.' else _fold_char(char), pos + 1)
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
    signed (``123`` vs ``'0123'`` vs ``'+123'``, Unicode digits
    included): all spellings of one number share a key, at any
    magnitude.  GUID-shaped ids compare case-insensitively and ignore
    dashes and the usual wrappers (``{...}``, ``(...)``,
    ``urn:uuid:...`` -- Emby/Jellyfin and .NET-flavoured clients hand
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
    if guid.lower().startswith('urn:uuid:'):
        guid = guid[len('urn:uuid:'):]
    if len(guid) > 2 and (guid[0], guid[-1]) in (('{', '}'), ('(', ')')):
        guid = guid[1:-1]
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


def find_current(episodes, file_path, media_source_id, item_id=''):
    """Locate the playing episode.

    An explicit media source id names the version actually playing, so it
    wins whenever it matches an entry: ``file_path`` may still point at
    the default version (strm multi-version) or have been rewritten by a
    mount/path translation.  When several entries share one source id
    (malformed data), a unique ``item_id`` match among them outranks
    the path -- the path may point at the default version while the
    item id names the alternate actually playing -- and the exact path
    disambiguates only after that.  A shared id with neither match is
    ambiguous -- guessing the first entry could swap in a sibling
    version or another episode entirely, so it counts as not found and
    the caller leaves the list untouched.  When no source id matches
    at all (stale/reissued id), the exact path is the fallback, then a
    unique item id whose basename agrees with the playing file.
    """
    by_id = [ep for ep in episodes if _has_source_id(ep, media_source_id)]
    if by_id:
        if len(by_id) == 1:
            return by_id[0]
        playing_item = id_key(item_id)
        by_item = [ep for ep in by_id
                   if playing_item and playing_item in _item_id_keys(ep)]
        if len(by_item) == 1:
            return by_item[0]
        return next((ep for ep in by_id
                     if _path_matches(ep, file_path)), None)
    matched = next((ep for ep in episodes
                    if _path_matches(ep, file_path)), None)
    if matched is not None:
        return matched
    playing_item = id_key(item_id)
    playing_name = basename(file_path)
    by_item = [ep for ep in episodes
               if playing_item and playing_item in _item_id_keys(ep)
               and playing_name
               and basename(_path(ep)) == playing_name]
    return by_item[0] if len(by_item) == 1 else None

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
    """Drop empty alternatives (``720||1080``, ``(720|)``, ``|720``).

    An empty alternative matches everywhere and carries no signal; the
    token side filters its empty matches out, so the prefer side drops
    the alternative itself instead of discarding the whole rule.  The
    scan tracks group frames, so prefixed openers salvage like plain
    ones -- ``(?:|720)``, ``(?i:|720)``, ``(?P<x>|720)`` and
    ``(?>|720)`` all keep their non-empty alternative -- while ``|``
    inside a character class, escaped, or at the top level of a
    conditional / lookaround (where an empty branch is load-bearing:
    ``(?(1)a|)`` and ``(?=|720)`` mean what they say, and the
    empty-match check downstream discards such rules) is kept.  A
    ``(? (`` spelling inside a class or escaped is literal text and
    no longer disables salvaging for the whole pattern.
    """
    kept = []
    # Frames of [kind, current alternative has content]; the bottom
    # frame is the top level.  Zero-width constructs (global flags,
    # comments) do not count as content, so ``(?i)|720`` salvages to
    # ``(?i)720`` instead of keeping its empty first alternative.
    stack = [['', False]]

    def mark_content():
        stack[-1][1] = True

    def right_side_empty(pos):
        # True when only zero-width constructs follow before the
        # closing paren / end of pattern: ``720|(?i)`` has an empty
        # second alternative just like ``720|``.
        while pos < len(pattern):
            if pattern[pos] == '(':
                parsed = _group_prefix(pattern, pos, set())
                if parsed is not None and parsed[1] is None \
                        and not pattern.startswith('(?P=', pos):
                    pos = parsed[0]
                    continue
            break
        return pos >= len(pattern) or pattern[pos] == ')'

    i = 0
    while i < len(pattern):
        char = pattern[i]
        if char == '\\' and i + 1 < len(pattern):
            kept.append(pattern[i:i + 2])
            mark_content()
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
            kept.append(pattern[i:j])
            mark_content()
            i = j
            continue
        if char == '(':
            parsed = _group_prefix(pattern, i, set())
            if parsed is None:
                kept.append(char)
                mark_content()
                i += 1
                continue
            end, kind, _flags = parsed
            kept.append(pattern[i:end])
            if kind is None:
                # Backreference is content; global flags and comments
                # are zero-width.
                if pattern.startswith('(?P=', i):
                    mark_content()
            else:
                mark_content()  # the group itself fills its alternative
                stack.append([kind, False])
            i = end
            continue
        if char == ')':
            kept.append(char)
            if len(stack) > 1:
                stack.pop()
            i += 1
            continue
        if char == '|':
            # Collapse a run of separators to one, then keep it only
            # when it separates two non-empty alternatives at a level
            # where dropping the empty side is a salvage, not a
            # meaning change.
            j = i
            while j < len(pattern) and pattern[j] == '|':
                j += 1
            kind, has_content = stack[-1]
            if kind in ('conditional', 'lookaround'):
                kept.append('|' * (j - i))  # load-bearing: keep verbatim
            elif has_content and not right_side_empty(j):
                kept.append('|')
            stack[-1][1] = False
            i = j
            continue
        kept.append(char)
        mark_content()
        i += 1
    return ''.join(kept)


# Probes for prefer rules that match (almost) every name: a rule
# hitting all of these carries no version signal, exactly like an
# empty-matching rule.  This catches zero-width-only rules (a bare
# word-boundary assertion matches every filename but not the empty
# string, so the empty check alone misses it) and universal classes,
# while real rules (``720``, ``remux``, ``a|0``, ``[a-z]``) miss at
# least one probe.
_PREFER_PROBES = ('a0', '0a', 'z9', '9z', 'ab', '01')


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
        rule = _salvage_empty_alternatives(rule.strip()).strip()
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
            return isinstance(parent, str) \
                and _canonical_int_text(parent) not in (None, '0') \
                and not parent.startswith('-')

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
