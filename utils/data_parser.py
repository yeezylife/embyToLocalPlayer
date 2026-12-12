import copy
import hashlib
import os
import re
import unicodedata
import urllib.parse

from utils.configs import configs, MyLogger, wire_device_id
from utils.emby_api_thin import EmbyApiThin
from utils.net_tools import multi_thread_requests, get_redirect_url
from utils.tools import (show_version_info, main_ep_to_title, main_ep_intro_time, logger_setup, version_prefer_emby,
                         match_version_range, sub_via_other_media_version, force_disk_mode_by_path,
                         translate_path_by_ini, debug_beep_win32)
from utils.version_filter import (episode_key, id_key, is_dangerous_regex,
                                  normalize_id, paths_equal,
                                  source_identity, version_filter)

logger = MyLogger()


def _sort_number(value):
    """Int season/episode number, or ``None`` when not plainly numeric.

    Absurd magnitudes count as malformed (``None`` anchors the entry in
    place) instead of tripping Python's int digit limit.
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if abs(value) <= 10 ** 18 else None
    if isinstance(value, float):
        return int(value) if value.is_integer() \
            and abs(value) <= 10 ** 18 else None
    if isinstance(value, str):
        text = value.strip()
        if re.fullmatch(r'[+-]?\d+', text) \
                and len(text.lstrip('+-').lstrip('0')) <= 18:
            return int(text)
    return None


def _safe_int(value, default=0):
    """Int for tick/size fields; malformed values count as ``default``.

    ``None``, bools, non-numeric strings and absurd magnitudes (which
    would trip Python's int digit limit or float conversion downstream)
    must not crash playlist building.
    """
    if isinstance(value, bool):
        return default
    if isinstance(value, int):
        return value if abs(value) <= 10 ** 18 else default
    if isinstance(value, float):
        return int(value) if value == value and abs(value) <= 10 ** 18 \
            else default
    if isinstance(value, str):
        text = value.strip()
        if re.fullmatch(r'[+-]?\d+', text) \
                and len(text.lstrip('+-').lstrip('0')) <= 18:
            return int(text)
    return default


def _str_or_empty(value):
    return value if isinstance(value, str) else ''


def _as_bool(value):
    """Bool for server flag fields; the string ``'false'`` is not true.

    JSON booleans pass through, numbers count by non-zero, and strings
    only count when they plainly say so -- ``bool('false')`` being True
    once forced local sources to stream in mount mode.  The common
    server spellings ``on``/``y``/``t`` and non-zero numeric strings
    (``'2'``) count too; everything else is false.
    """
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, str):
        text = value.strip().lower()
        if text in ('true', '1', 'yes', 'on', 'y', 't'):
            return True
        if re.fullmatch(r'[+-]?\d{1,18}', text):
            return int(text) != 0
    return False


# Junk that .strm files and sloppy servers prepend to a path/URL: a
# UTF-8 BOM, zero-width/format characters, NUL and other control
# characters, plus whitespace in every Unicode spelling (NBSP,
# ideographic space, NEL, line/paragraph separators, ...).  None of
# it can start a real media path, and leaving it in place once made
# ``\ufeffhttps://...`` (and ``\xa0https://...``) classify as a
# local file (mount translation then produced an unplayable path).
_PATH_HEAD_JUNK = ''.join(
    chr(code) for code in range(0x21)) + (
        '\x7f\x85\xa0\u00ad\u061c\u1680\u180e'
        '\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009'
        '\u200a\u200b\u200c\u200d\u200e\u200f\u2028\u2029\u202a\u202b'
        '\u202c\u202d\u202e\u202f\u205f\u2060\u2061\u2062\u2063\u2064'
        '\u2066\u2067\u2068\u2069\u206a\u206b\u206c\u206d\u206e\u206f'
        '\u3000\ufeff\ufff9\ufffa\ufffb')


def _clean_path_head(path):
    """Path with BOM/zero-width/control/whitespace head junk removed."""
    return path.lstrip(_PATH_HEAD_JUNK) if isinstance(path, str) else ''


# Schemes whose ``scheme:host`` / ``scheme:/host`` spellings (no ``//``)
# still unambiguously name a remote source.  An unknown scheme needs
# the full ``scheme://`` form, so a local ``foo:bar.mkv`` stays local,
# and a single-letter scheme is a Windows drive (``C://media``,
# ``C:\media``), never a URL -- ``a://host`` is indistinguishable
# from drive ``A:`` and the drive reading wins deliberately.
# ``blob:`` joins ``data:``/``magnet:`` as an opaque remote source:
# a browser blob URL names no local file a mount could translate,
# whatever inner scheme it wraps (``blob:https://...``).
_KNOWN_REMOTE_SCHEMES = frozenset((
    'http', 'https', 'ftp', 'ftps', 'sftp', 'rtsp', 'rtsps', 'rtmp',
    'rtmps', 'smb', 'nfs', 'webdav', 'dav', 'davs', 'mms', 'mmsh',
    'udp', 'tcp', 'rtp', 'srt', 'data', 'magnet', 'blob'))
# Whitespace between the colon and the slashes/host (``https: //h``)
# is the same sloppy spelling family as the single-slash form; a
# single-letter scheme stays a drive (``C: \media`` never matches
# the known-scheme check, and the slashes check rejects length 1).
_RE_SCHEME_SLASHES = re.compile(
    r'([a-z][a-z0-9+.-]*):\s*[\\/]{2}', re.I)
_RE_KNOWN_SCHEME = re.compile(
    r'([a-z][a-z0-9+.-]*):\s*(?:[\\/]|[^\\/\s])', re.I)
_RE_HTTP_PATH = re.compile(r'https?:\s*[\\/]*[^\\/\s]', re.I)
_RE_PROTOCOL_RELATIVE = re.compile(r'(?:[\\/]{2})')
_RE_UNC_PATH = re.compile(r'\\\\')
# Every ``file:`` spelling is a file URL, including the opaque
# ``file:host/e.mkv`` / ``file:C:e.mkv`` forms: leaving those
# unconverted fed the literal ``file:...`` text to mount translation.
_RE_FILE_URL = re.compile(r'file:', re.I)


def _is_http_path(path, protocol_relative=False):
    """True only for a real http/https source, in any spelling.

    ``HTTPS://``, `` https://``, ``\\ufeffhttps://``, ``http:/host``
    and ``http:host`` count; the local file ``httpfile.mkv``, the
    foreign scheme ``httpx://`` and a bare ``http:`` do not.  A
    protocol-relative ``//host/...`` counts only when the caller
    knows the context is a strm (elsewhere ``//server/share`` is a
    UNC path, see :func:`_source_is_remote`).
    """
    cleaned = _clean_path_head(path)
    if _RE_HTTP_PATH.match(cleaned):
        return True
    return bool(protocol_relative
                and _RE_PROTOCOL_RELATIVE.match(cleaned)
                and not _RE_UNC_PATH.match(cleaned))


def _is_remote_path(path, strm=False):
    """True for URL-shaped source paths, whatever ``IsRemote`` says.

    A strm source's Path is a URL even when the server leaves
    ``IsRemote`` false or absent, and the scheme is not always http:
    ftp/rtsp/... count, as do the single-slash and no-slash spellings
    of known schemes (``http:/host``, ``http:host``), opaque
    ``data:``/``magnet:`` sources, mixed-slash ``http:\\/host`` and
    BOM/zero-width/NUL-prefixed spellings.  ``file://`` and UNC
    ``\\\\server\\share`` are local paths a mount can translate, not
    remote URLs; protocol-relative ``//host`` / ``\\/host`` /
    ``/\\host`` is a URL only in strm context and a UNC spelling
    elsewhere.  A single-letter scheme is a Windows drive.
    """
    cleaned = _clean_path_head(path)
    if not cleaned or _RE_FILE_URL.match(cleaned) \
            or _RE_UNC_PATH.match(cleaned):
        return False
    match = _RE_SCHEME_SLASHES.match(cleaned)
    if match:
        return len(match.group(1)) > 1
    match = _RE_KNOWN_SCHEME.match(cleaned)
    if match and match.group(1).lower() in _KNOWN_REMOTE_SCHEMES:
        return True
    return bool(strm and _RE_PROTOCOL_RELATIVE.match(cleaned))


def _source_is_remote(source, strm=False):
    """One remote-source test for flatten, strm sync and parse_item.

    ``IsRemote`` alone is unreliable for strm alternates (see
    :func:`_is_remote_path`); every stage must agree, or the
    constructed local-shaped path that prefer/filter match on is
    discarded by whichever stage still trusts the flag.  An explicit
    ``IsRemote`` true is honoured even for UNC/file paths (the server
    says the share is not locally reachable); with the flag false or
    absent, UNC and ``file://`` paths are local and mount-translatable
    while URL-shaped paths stay remote.
    """
    if not isinstance(source, dict):
        return False
    if _as_bool(source.get('IsRemote')):
        return True
    return _is_remote_path(source.get('Path'), strm=strm)


def _is_strm_path(path):
    """True when a path names a .strm file, in any case/spelling.

    A query/fragment is stripped for URL-shaped spellings (any
    ``scheme:`` form, not only ``scheme://``); a plain local path
    keeps it, since ``?``/``#`` can be literal filename characters
    there and the server Path field carries no query to strip.
    """
    cleaned = _clean_path_head(path).strip()
    if '://' in cleaned or _RE_KNOWN_SCHEME.match(cleaned) \
            or _RE_FILE_URL.match(cleaned):
        cleaned = cleaned.split('?', 1)[0].split('#', 1)[0]
    return cleaned.replace('\\', '/').rstrip('/.').lower() \
        .endswith('.strm')


def _is_strm_source(file_path, source):
    """One strm test: .strm file path or a ``strm`` container."""
    container = _str_or_empty(
        source.get('Container') if isinstance(source, dict) else '') \
        .strip().strip('.').strip().lower()
    return container == 'strm' or _is_strm_path(file_path)


def _file_url_to_path(path):
    """Local path for a ``file://`` URL, else the path unchanged.

    ``file:///m/e.mkv`` -> ``/m/e.mkv``, ``file:///C:/e.mkv`` ->
    ``C:/e.mkv``, ``file://server/share/e.mkv`` ->
    ``//server/share/e.mkv`` (a UNC spelling mount translation and
    the player both understand), percent-escapes decoded.  The
    ``localhost`` authority is this machine, not a UNC server:
    ``file://localhost/m/e.mkv`` -> ``/m/e.mkv``.  Opaque spellings
    lose only the scheme: ``file:host/e.mkv`` -> ``host/e.mkv``,
    ``file:C:e.mkv`` -> ``C:e.mkv``.
    """
    cleaned = _clean_path_head(path)
    if not _RE_FILE_URL.match(cleaned):
        return path if isinstance(path, str) else ''
    rest = cleaned[len('file:'):].lstrip()
    rest = rest.replace('\\', '/')
    rest = urllib.parse.unquote(rest)
    if rest.startswith('//'):
        rest = rest[2:]
        if rest.startswith('/'):
            return rest[1:] if re.match(r'/[a-zA-Z]:/', rest) else rest
        host, slash, tail = rest.partition('/')
        if host.lower().rstrip('.') == 'localhost':
            tail = f'/{tail}' if slash else '/'
            return tail[1:] if re.match(r'/[a-zA-Z]:/', tail) else tail
        return f'//{rest}'
    return rest


def _local_path(path):
    """Path as a local file path: head junk and file:// removed."""
    return _file_url_to_path(_clean_path_head(path))


def _normalize_http_url(path):
    """Direct-playable http(s) URL from any accepted spelling.

    ``http:/host/e``, ``http:host/e``, ``HTTPS:\\\\host\\e`` and a
    BOM-prefixed spelling all become ``scheme://host/e``; a
    protocol-relative ``//host/e`` gains ``http:``.
    """
    cleaned = _clean_path_head(path).strip()
    match = re.match(r'(https?):(.*)$', cleaned, re.I | re.S)
    if match:
        rest = match.group(2).lstrip()
        rest = rest.lstrip('/\\').lstrip()
        return f'{match.group(1).lower()}://{rest}'
    if _RE_PROTOCOL_RELATIVE.match(cleaned):
        return 'http://' + cleaned.lstrip('/\\')
    return cleaned


def _path_extension(path):
    """Validated container extension of a path/URL, or ``''``.

    A query string is not part of the container: splitext on
    ``a.mkv?token=...`` would otherwise yield the whole tail, and a
    subtitle path like ``x.srt?api_key=evil&x=1`` must not inject
    its tail into a constructed URL.
    """
    cleaned = _clean_path_head(path).strip()
    if '://' in cleaned or _RE_KNOWN_SCHEME.match(cleaned):
        cleaned = cleaned.split('?', 1)[0].split('#', 1)[0]
    ext = os.path.splitext(cleaned.replace('\\', '/'))[-1]
    return ext if re.fullmatch(r'\.[A-Za-z0-9]{1,10}', ext) else ''


def _path_basename(path):
    """Basename of a local, UNC or URL path (query stripped)."""
    cleaned = _clean_path_head(path).strip()
    if _is_remote_path(cleaned, strm=True):
        cleaned = cleaned.split('?', 1)[0].split('#', 1)[0]
    return cleaned.replace('\\', '/').rstrip('/').rsplit('/', 1)[-1]


def _safe_name_component(name):
    """Source Name as one safe path component for constructed paths.

    A Name is supposed to be a bare version tag (``Show - 720p``);
    ``../e2/Show - 720p`` must not traverse into another directory,
    so only the final component is used -- which also keeps the
    constructed path template-shaped for version_filter.  A version
    token stranded in an earlier component (``720p/Show``) is
    appended so the tag stays visible to prefer/filter instead of
    hiding in a directory component.
    """
    text = _str_or_empty(name)
    text = ''.join(' ' if ord(char) < 0x20 or ord(char) == 0x7f
                   else char for char in text)
    parts = [re.sub(r'\s+', ' ', part).strip(' .')
             for part in re.split(r'[/\\]', text)]
    parts = [part for part in parts if part]
    if not parts:
        return ''
    component = parts[-1]
    for part in parts[:-1]:
        for token in re.findall(r'\d{3,4}[pi]|4k|2160p|remux|hdr',
                                part, re.I):
            if token.lower() not in component.lower():
                component = f'{component} {token}'
    return component

def _id_variants(value):
    """Comparison keys for an id, incl. ``+``/space respellings.

    ``parse_qsl`` decodes a query ``a+b`` to ``a b`` while the
    source id really is ``a+b`` (and vice versa for a space id sent
    raw), so both spellings must find each other; percent-encoded
    spellings fold the same way.  Exact ``id_key`` matches are
    always preferred by callers, so a literal ``a b`` source still
    beats an ``a+b`` one for a ``a b`` query.
    """
    wire = normalize_id(value)
    if wire is None:
        return set()
    spellings = {wire, wire.replace('+', ' '), wire.replace(' ', '+'),
                 urllib.parse.unquote(wire)}
    spellings |= {text.replace('+', ' ') for text in list(spellings)}
    spellings |= {text.replace(' ', '+') for text in list(spellings)}
    return {key for key in (id_key(text) for text in spellings)
            if key is not None}


def _find_by_id(candidates, value, id_of):
    """Candidate whose id matches ``value``, exact spelling first.

    Three tiers, each required to be unambiguous: the literal wire
    spelling, the canonical ``id_key`` respelling (zero-padded, int
    vs string, GUID case), then ``+``/space/percent variants
    (:func:`_id_variants`).  A tier matching several distinct
    candidates is ambiguous and returns ``None`` -- first-wins once
    picked the ``0123``/Padded source for a ``00123`` query whose
    playing path was the ``123``/Plain one, and the same for GUID
    case pairs and ``a+b`` vs ``a b`` under an ``a%20b`` query.
    Callers then fall back (prefer/first source, constructed path)
    instead of inheriting from a guessed entry, per the
    ambiguous-identity-inherits-nothing rule.  Duplicate listings of
    one identical entry still count as that entry, and an exact
    unique match still beats every respelling.
    """
    target = id_key(value)
    if target is None:
        return None
    wire = normalize_id(value)
    variants = _id_variants(value)
    tiers = ([], [], [])
    for candidate in candidates:
        candidate_id = id_of(candidate)
        key = id_key(candidate_id)
        if key is None:
            continue
        if normalize_id(candidate_id) == wire:
            tiers[0].append(candidate)
        elif key == target:
            tiers[1].append(candidate)
        elif variants & _id_variants(candidate_id):
            tiers[2].append(candidate)
    for tier in tiers:
        if not tier:
            continue
        if all(candidate == tier[0] for candidate in tier):
            return tier[0]
        return None
    return None


def _quote_wire(text, safe='{}'):
    """``urllib.parse.quote`` that survives lone surrogates.

    A JSON ``"\\ud800"`` in a source id or token reaches here as a
    lone surrogate, which ``quote`` rejects with
    ``UnicodeEncodeError``.  Encoding with ``surrogatepass`` first
    percent-encodes the surrogate's UTF-8-shaped bytes instead, so
    distinct surrogates stay distinct (``\\ud800`` vs ``\\ud801``
    vs a real U+FFFD) and nothing crashes.
    """
    return urllib.parse.quote_from_bytes(
        text.encode('utf-8', 'surrogatepass'), safe=safe)


def _url_id(value):
    """Id as it may appear in a stream URL: quoted, identity kept.

    Normal ids (GUIDs, numbers, zero-padded forms) pass through
    unchanged; an id containing ``+``/``&``/``=``/``/`` is quoted so
    it cannot be decoded as a space or inject extra query
    parameters, an already percent-encoded spelling is not
    double-encoded, and braces stay literal (some servers reject
    ``%7B...%7D`` GUIDs).  ``None`` is the empty string, never
    ``'None'``.  An absurdly long malformed id is truncated with a
    hash suffix instead of flooding every log line the URL lands
    in -- the suffix keeps ids that differ only past the cap
    distinct, so two sources never collapse into one stream URL.
    """
    wire = normalize_id(value)
    if wire is None:
        return ''
    if '%' in wire:
        wire = urllib.parse.unquote(wire)
    if len(wire) > 256:
        digest = hashlib.sha256(wire.encode('utf-8', 'surrogatepass')) \
            .hexdigest()[:32]
        wire = f'{wire[:200]}-{digest}'
    return _quote_wire(wire, safe='{}')


def _url_token(value):
    """Auth/session value for a URL query: quoted, never truncated.

    Truncating a long api_key/JWT or session id would break auth
    outright, which is worse than a long log line (log masking is
    responsible for those); only ids get the hash-capped treatment.
    """
    if value is None or isinstance(value, bool):
        return ''
    wire = value if isinstance(value, str) else str(value)
    if '%' in wire:
        wire = urllib.parse.unquote(wire)
    return _quote_wire(wire, safe='{}')



def _path_key(path):
    """Comparison key for a path: spelling drift folded away.

    Case, Windows separators, trailing spaces, NFC-vs-NFD and
    BOM/head junk must not lose the playing entry when a stale
    source id falls back to path matching.  The key is only for
    comparison; exact matches are always preferred by callers, and
    a folded match must still be unique to be chosen, so two real
    files differing only by case stay ambiguous rather than
    misattributing progress.
    """
    text = _local_path(_clean_path_value(path)).replace('\\', '/')
    text = unicodedata.normalize('NFC', text).strip()
    text = '/'.join(part.rstrip(' .') if part not in ('.', '..')
                    else part for part in text.split('/'))
    return text.rstrip('/').casefold()


def _basename_key(path):
    """Comparison key for a basename (see :func:`_path_key`)."""
    return unicodedata.normalize(
        'NFC', _path_basename(path)).strip().rstrip(' .').casefold()


def _paths_match(left, right):
    """Path equality tolerant of separator/case/Unicode drift."""
    if paths_equal(left, right):
        return True
    left_key, right_key = _path_key(left), _path_key(right)
    return bool(left_key) and left_key == right_key

def _clean_path_value(value):
    """Path field normalized: head junk off, whitespace-only is empty.

    A whitespace-only alternate Path is pathless (the constructed
    path must be used, or the version tag stays invisible); a
    URL-shaped path is also stripped, since trailing spaces in a
    .strm line are never part of the URL.  A real local path keeps
    its interior and trailing spelling.
    """
    text = _clean_path_head(_str_or_empty(value))
    if not text.strip():
        return ''
    return text.strip() if _is_remote_path(text, strm=True) else text


def _clean_source(source):
    """Copy of a media source with malformed fields normalized.

    Ids keep their wire spelling (see ``normalize_id``); comparisons
    canonicalize through ``id_key`` at the comparison site instead of
    rewriting what will be sent back to the server.
    """
    cleaned = dict(source)
    cleaned['Id'] = normalize_id(source.get('Id'))
    if 'ItemId' in cleaned:
        cleaned['ItemId'] = normalize_id(source.get('ItemId'))
    cleaned['Path'] = _clean_path_value(source.get('Path'))
    cleaned['Name'] = _str_or_empty(source.get('Name'))
    cleaned['RunTimeTicks'] = _safe_int(source.get('RunTimeTicks'))
    cleaned['Size'] = _safe_int(source.get('Size'))
    cleaned['IsRemote'] = _as_bool(source.get('IsRemote'))
    streams = source.get('MediaStreams')
    cleaned['MediaStreams'] = [
        dict(stream, IsExternal=_as_bool(stream.get('IsExternal')))
        if 'IsExternal' in stream else dict(stream)
        for stream in streams if isinstance(stream, dict)] \
        if isinstance(streams, (list, tuple)) else []
    return cleaned


def _clean_number(value):
    """Season/episode number kept only when plainly scalar.

    Ints (any magnitude), finite floats and strings pass through for
    ``episode_key`` to canonicalize; bools, lists/dicts and other
    non-scalars become ``None`` (unnumbered) instead of crashing the
    playlist build when formatted downstream.
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return value if value == value and abs(value) != float('inf') \
            else None
    if isinstance(value, str):
        return value
    return None


def _clean_item(item):
    """Copy of an episode item with malformed fields normalized.

    ``MediaSources`` may arrive as ``[None]``, a dict or a string, and
    ``Path``/``Name`` as non-strings; downstream code (sorting, version
    filtering, parse_item) assumes dict sources and string paths.
    Season/episode numbers are cleaned too: a list-valued
    ``ParentIndexNumber`` once crashed the whole playlist build.
    """
    cleaned = dict(item)
    cleaned['Id'] = normalize_id(item.get('Id')) or ''
    cleaned['Path'] = _clean_path_value(item.get('Path'))
    cleaned['Name'] = _str_or_empty(item.get('Name'))
    cleaned['ParentIndexNumber'] = _clean_number(
        item.get('ParentIndexNumber'))
    cleaned['IndexNumber'] = _clean_number(item.get('IndexNumber'))
    sources = item.get('MediaSources')
    cleaned['MediaSources'] = [_clean_source(source) for source in sources
                                if isinstance(source, dict)] \
        if isinstance(sources, (list, tuple)) else []
    cleaned['RunTimeTicks'] = _safe_int(item.get('RunTimeTicks'))
    return cleaned


def _sort_episodes_preserving_specials(episodes):
    """Stable-sort numbered episodes, keeping specials in their slots.

    The season request deliberately carries no ``SortBy``: sorting by
    ``IndexNumber`` on the server would interleave S0 specials by their own
    index and ``ParentIndexNumber,IndexNumber`` would move them all to the
    front, both breaking the interleaved-specials (S0 混播) order the
    server returns.  But trusting the server order blindly leaves the
    playlist at the mercy of an unspecified default (Jellyfin has no
    version_filter pass to correct it).  So sort client-side instead:
    regular numbered episodes are stable-sorted by (season, episode) into
    the slots they already occupy, while unnumbered entries and S0
    specials keep their exact positions -- also in a pure S0 season, where
    the server order may be air-date order rather than index order.
    Stability preserves the server order among versions of one episode,
    which the first-source fallback relies on.
    """
    def numbers(ep):
        parent = _sort_number(ep.get('ParentIndexNumber'))
        index = _sort_number(ep.get('IndexNumber'))
        return (parent, index) if parent is not None and index is not None else None

    sortable = [bool((n := numbers(ep))) and n[0] > 0 for ep in episodes]
    ordered = iter(sorted(
        (ep for ep, flag in zip(episodes, sortable) if flag), key=numbers))
    return [next(ordered) if flag else ep
            for ep, flag in zip(episodes, sortable)]


def _get_sub_order_by_ini(_sub_list):
    for _sub in _sub_list:
        _sub['Order'] = configs.check_str_match(
            f"{(_str_or_empty(_sub.get('Title')) + ',' + _str_or_empty(_sub.get('DisplayTitle'))).lower()}",
            'dev', 'subtitle_priority', log=False, order_only=True)


def subtitle_checker(media_streams, sub_index, mount_disk_mode, log=False):
    sub_inner_idx = 0
    sub_dict = {}
    # sub_index >= 0 选中字幕；-1 未选中字幕；-3 用于播放列表仅检测外挂字幕，内置字幕由播放器决定
    media_streams = [s for s in media_streams or [] if isinstance(s, dict)]
    sub_dict_list = [s for s in media_streams if s.get('Type') == 'Subtitle']
    sub_ext_list = [s for s in sub_dict_list if _as_bool(s.get('IsExternal'))]
    sub_inner_list = [s for s in sub_dict_list if not _as_bool(s.get('IsExternal'))]

    if sub_index == -1 and not sub_ext_list and sub_inner_list:
        _get_sub_order_by_ini(sub_inner_list)
        sub_inner_match = [i for i in sub_inner_list if i['Order'] != 0]
        if sub_inner_match:  # 可能影响多版本补充备选时的字幕顺序，问题不大，先不管。
            sub_inner_match.sort(key=lambda s: s['Order'])
            sub_inner_match = sub_inner_match[0]
            sub_inner_idx = sub_inner_list.index(sub_inner_match) + 1
            log and logger.info(
                f"subtitles: cuz unspecified and not external -> subtitle_priority: --sid={sub_inner_idx} "
                f"(mpv only): {_str_or_empty(sub_inner_match.get('Title'))},{_str_or_empty(sub_inner_match.get('DisplayTitle'))}")

    if 0 <= sub_index < len(media_streams):
        sub_dict = media_streams[sub_index]
        select_external = _as_bool(sub_dict.get('IsExternal'))
        if not select_external:
            sub_inner_idx = sub_inner_list.index(sub_dict) + 1
        if select_external and mount_disk_mode:
            sub_dict = {}

    if sub_index in (-1, -3) and not mount_disk_mode:
        _get_sub_order_by_ini(sub_ext_list)
        sub_ext_list = [i for i in sub_ext_list if i['Order'] != 0]
        sub_ext_list.sort(key=lambda s: s['Order'])
        sub_dict = sub_ext_list[0] if sub_ext_list else {}
        sub_index = sub_dict.get('Index', sub_index)

    return sub_index, sub_inner_idx, sub_dict


def _safe_codec(value):
    """Subtitle codec as a URL extension; injection tails dropped."""
    text = _str_or_empty(value).strip().lstrip('.')
    match = re.match(r'[A-Za-z0-9]{1,10}', text)
    return match.group(0).lower() if match else 'srt'


def _parse_jellyfin_auth(value):
    """``MediaBrowser k="v", ...`` header as a lower-keyed dict.

    Values may contain ``=`` (a base64 token's ``==`` padding once
    made the pair split into four parts and the token was dropped)
    and quoted values may contain commas; keys match
    case-insensitively.  A non-string header degrades to ``{}``.
    """
    if not isinstance(value, str):
        return {}
    pairs = re.findall(
        r'([A-Za-z][\w-]*)\s*=\s*("[^"]*"|\'[^\']*\'|[^,]*)', value)
    return {key.lower(): raw.strip().strip('"\'').strip()
            for key, raw in pairs}


def _parse_server_address(value, is_emby):
    """``(scheme, netloc)`` from an ApiClient ``_serverAddress``.

    The netloc keeps any reverse-proxy base path (``host/jellyfin``)
    because stream/subtitle URLs are built as
    ``scheme://netloc[/emby]/videos/...``.  Spellings normalized:
    trailing slashes (``http://host:8096/``), an already-present
    ``/emby`` base on an Emby server (else ``/emby/emby/``),
    protocol-relative ``//host:8096``, a bare ``host:8096``, and
    scheme case/spacing.  Malformed values degrade to
    ``('http', '')`` rather than raising.
    """
    text = _clean_path_head(_str_or_empty(value)).strip()
    match = re.match(r'(https?):\s*[\\/]*(.*)$', text, re.I | re.S)
    if match:
        scheme, rest = match.group(1).lower(), match.group(2)
    else:
        scheme, rest = 'http', text.lstrip('/\\')
    rest = rest.replace('\\', '/')
    rest = rest.split('?', 1)[0].split('#', 1)[0].strip()
    rest = rest.rstrip('/\\')
    if is_emby and rest.lower().endswith('/emby'):
        rest = rest[:-len('/emby')].rstrip('/\\')
    return scheme, rest


def _join_server_url(scheme, netloc, url):
    """Subtitle DeliveryUrl as an absolute URL, or ``None``.

    The server may hand back an absolute URL on another host (used
    as-is, never spliced after our netloc), a protocol-relative
    URL, or a server-relative path with or without its leading
    slash (joined with exactly one).  Spaces/controls/surrogates
    are percent-encoded; existing escapes and the query survive.
    Non-string/empty values return ``None`` so callers fall back.
    """
    if not isinstance(url, str):
        return None
    text = _clean_path_head(url).strip()
    if not text:
        return None
    if _is_http_path(text):
        absolute = _normalize_http_url(text)
    elif _RE_PROTOCOL_RELATIVE.match(text) \
            and not _RE_UNC_PATH.match(text):
        absolute = f'{scheme}://' + re.sub(r'^[\\/]+', '', text)
    elif _is_remote_path(text):
        absolute = text
    elif _RE_FILE_URL.match(text) or _RE_UNC_PATH.match(text) \
            or re.match(r'[a-zA-Z]:[\\/]', text):
        return _local_path(text)  # a local subtitle path
    else:
        absolute = f'{scheme}://{netloc}/' \
            + text.replace('\\', '/').lstrip('/')
    return _quote_wire(
        absolute, safe=":/?#[]@!$&'()*+,;=~%{}-._")


def _stream_descriptor(stream):
    """Identity of a chosen stream for matching in later episodes."""
    if not isinstance(stream, dict):
        return None
    return {key: _str_or_empty(stream.get(key)).strip().lower()
            for key in ('Language', 'Title', 'DisplayTitle')}


def _match_stream_choice(streams, choice):
    """Best stream matching a chosen descriptor, or None.

    Language+title first, then language+display title, then a
    unique language, then title alone.  Ambiguous language-only
    matches return None so the caller's default rules decide
    instead of guessing between e.g. two Chinese subtitles.
    """
    if not choice:
        return None
    pool = [s for s in streams if isinstance(s, dict)]

    def field(stream, key):
        return _str_or_empty(stream.get(key)).strip().lower()

    for keys in (('Language', 'Title'), ('Language', 'DisplayTitle')):
        if all(choice.get(key) for key in keys):
            matched = [s for s in pool
                       if all(field(s, key) == choice[key]
                              for key in keys)]
            if matched:
                return matched[0]
    if choice.get('Language'):
        matched = [s for s in pool
                   if field(s, 'Language') == choice['Language']]
        if len(matched) == 1:
            return matched[0]
        if matched:
            return None
    if choice.get('Title'):
        matched = [s for s in pool
                   if field(s, 'Title') == choice['Title']]
        if matched:
            return matched[0]
    return None


def parse_received_data_emby(received_data):
    # Every top-level field degrades to its empty form when the
    # userscript/server sends a malformed type (a list mainEpInfo, a
    # string ApiClient, an int playbackUrl, ...): playlist building
    # downstream already copes with empty values, raising here lost
    # the whole playback instead.
    if not isinstance(received_data, dict):
        received_data = {}
    extra_data = received_data.get('extraData')
    if not isinstance(extra_data, dict):
        extra_data = {}
    try:
        show_version_info(extra_data=extra_data)
    except Exception:
        pass
    main_ep_info = extra_data.get('mainEpInfo')
    if not isinstance(main_ep_info, dict):
        main_ep_info = {}
    episodes_info = extra_data.get('episodesInfo')
    if not isinstance(episodes_info, (list, tuple)):
        episodes_info = []
    playlist_info = extra_data.get('playlistInfo')
    if not isinstance(playlist_info, (list, tuple)):
        playlist_info = []
    # 随机播放剧集媒体库时，油猴没获取其他集的 Emby 标题，导致第一集回传数据失败，暂不处理。
    try:
        emby_title = main_ep_to_title(main_ep_info) \
            if not playlist_info else None
    except Exception:
        emby_title = None
    try:
        intro_time = main_ep_intro_time(main_ep_info)
    except Exception:
        intro_time = None
    if not isinstance(intro_time, dict):
        intro_time = {}
    api_client = received_data.get('ApiClient')
    if not isinstance(api_client, dict):
        api_client = {}
    playback_url = received_data.get('playbackUrl')
    url = urllib.parse.urlparse(
        playback_url if isinstance(playback_url, str) else '')
    request = received_data.get('request')
    headers = request.get('headers') if isinstance(request, dict) \
        else None
    if not isinstance(headers, dict):
        headers = {}
    is_emby = '/emby/' in url.path
    header_map = {key.lower(): value for key, value in headers.items()
                  if isinstance(key, str)}
    jellyfin_auth = {} if is_emby else _parse_jellyfin_auth(
        header_map.get('x-emby-authorization')
        or header_map.get('authorization'))

    query = dict(urllib.parse.parse_qsl(url.query))
    query: dict
    # The item id is the segment after ``Items`` (any case); a URL
    # ending at ``.../Items`` has no item id and degrades to ''
    # instead of raising IndexError.
    path_parts = url.path.split('/')
    item_id = ''
    for index, part in enumerate(path_parts):
        if part.lower() == 'items':
            if index + 1 < len(path_parts):
                item_id = urllib.parse.unquote(path_parts[index + 1])
            break
    media_source_id = query.get('MediaSourceId')
    api_key = query.get('X-Emby-Token', '') if is_emby \
        else jellyfin_auth.get('token', '')
    scheme, netloc = _parse_server_address(
        api_client.get('_serverAddress'), is_emby)
    device_id = wire_device_id(
        query.get('X-Emby-Device-Id', '') if is_emby
        else jellyfin_auth.get('deviceid', ''))
    sub_index = _safe_int(query.get('SubtitleStreamIndex'), default=-1)
    # -2 is the local page's explicit "no subtitle" choice; -1 stays
    # "unspecified" (subtitle_priority rules may still pick one).
    sub_none = sub_index == -2
    audio_index = _safe_int(query.get('AudioStreamIndex'), default=-1)
    logger_setup(api_key=api_key, netloc=netloc)

    data = received_data.get('playbackData')
    if not isinstance(data, dict):
        data = {}
    raw_sources = data.get('MediaSources')
    media_sources = [source for source in raw_sources
                     if isinstance(source, dict)] \
        if isinstance(raw_sources, (list, tuple)) else []
    play_session_id = data.get('PlaySessionId', '')
    if isinstance(play_session_id, bool) or not isinstance(
            play_session_id, (str, int, float)):
        play_session_id = ''
    media_source_info = None
    if media_source_id and media_source_id != 'undefined':  # jellyfin 10.10.6
        # The query spelling need not equal the source Id spelling:
        # '0123' vs '123', int vs string, GUID case, and a raw '+'
        # decoded to a space by parse_qsl all name the same source.
        # Exact literal matches win over respellings; an ambiguous
        # respelling (several sources share the canonical key) and
        # a stale id with no match both fall through to the
        # item/path evidence below instead of first-wins.
        media_source_info = _find_by_id(
            media_sources, media_source_id,
            lambda source: source.get('Id'))
        if media_source_info is None and len(media_sources) > 1:
            # The playing source was named, just ambiguously: a
            # unique ItemId match, then a unique path match against
            # the main item's Path, then a unique Name appearing in
            # that path's basename (strm alternates), identify it.
            # Only a still-ambiguous result reaches version_prefer.
            main_path = _clean_path_value(main_ep_info.get('Path'))

            def unique_source(candidates):
                return candidates[0] if len(candidates) == 1 else None

            media_source_info = unique_source([
                source for source in media_sources
                if id_key(item_id) is not None
                and id_key(source.get('ItemId')) == id_key(item_id)])
            if media_source_info is None and main_path:
                media_source_info = unique_source([
                    source for source in media_sources
                    if paths_equal(source.get('Path'), main_path)]) \
                    or unique_source([
                        source for source in media_sources
                        if _paths_match(source.get('Path'), main_path)])
            if media_source_info is None and main_path:
                basename = _path_basename(main_path)
                media_source_info = unique_source([
                    source for source in media_sources
                    if _safe_name_component(source.get('Name'))
                    and _safe_name_component(source.get('Name'))
                    in basename])
    if media_source_info is None:
        try:
            media_source_info = version_prefer_emby(media_sources) \
                if len(media_sources) > 1 and is_emby else media_sources[0]
        except Exception:
            media_source_info = media_sources[0] if media_sources else {}
        if not isinstance(media_source_info, dict):
            media_source_info = media_sources[0] if media_sources else {}
    # Downstream identity and the stream URL use the source's own
    # wire spelling, not the query's respelling of it.
    media_source_id = normalize_id(media_source_info.get('Id')) \
        or media_source_id or ''
    media_sources.sort(key=lambda x: x.get('Type') != 'Default')
    default_source_info = media_sources[0] if media_sources else {}
    # strm 多版本似乎找不到其他版本服务器文件路径，需要额外请求分集数据。不过不需要读盘模式，还好。
    source_path = _clean_path_value(media_source_info.get('Path'))
    # strm 的时候 source_path 和 file_path 不一致，是 strm 里的地址文本；
    # 直播源时 main_ep_info 没有 Path。
    main_path = _clean_path_value(main_ep_info.get('Path'))
    file_path = source_path if main_ep_info.get('Type') == 'TvChannel' \
        else main_path or source_path
    # One strm/http/remote classification everywhere (see helpers):
    # 'HTTPS://', ' https://', BOM-prefixed and single-slash forms
    # are http, 'httpfile.mkv' and 'httpx://' are not, '.STRM' and
    # Container='STRM' are strm, UNC/file:// are local.
    is_strm = _is_strm_source(file_path, media_source_info)
    is_http_source = _is_http_path(source_path, protocol_relative=is_strm)
    is_remote_source = _source_is_remote(media_source_info, strm=is_strm)
    strm_direct = configs.check_str_match(netloc, 'dev', 'strm_direct_host', log_by=True)
    if not is_strm or not is_remote_source:
        # The source's own path is authoritative unless it is a
        # remote strm target, where the .strm file path carries the
        # version tag the basename/title need.
        file_path = source_path or file_path

    if is_strm and is_remote_source and len(media_sources) > 1 \
            and media_source_info.get('Type') != 'Default':
        source_map = [
            (source.get('Id'), ep.get('Path'))
            for ep in episodes_info if isinstance(ep, dict)
            for source in (ep.get('MediaSources')
                           if isinstance(ep.get('MediaSources'),
                                         (list, tuple)) else [])
            if isinstance(source, dict)
        ]  # episodes_info 由油猴拦截点击，手动请求时，会包含多版本条目，此时会解决下方的路径错误问题。4.9 非管理员 可能不全。
        mapped = _find_by_id(source_map, media_source_id,
                             lambda pair: pair[0])
        if mapped and mapped[1]:
            file_path = _clean_path_value(mapped[1])
        else:
            # Season 0/S0E04-ver-a.strm Specials/S0E04-ver-b.strm 这种情况也可能导致路径文件夹名称拼装错误。
            default_name = _str_or_empty(default_source_info.get('Name'))
            alt_name = _safe_name_component(media_source_info.get('Name'))
            if default_name and alt_name and default_name in file_path:
                path_prefix, path_suffix = file_path.rsplit(default_name, 1)
                file_path = f'{path_prefix}{alt_name}{path_suffix}'

    basename = _path_basename(file_path) \
        or _safe_name_component(media_source_info.get('Name'))
    container_name = _str_or_empty(media_source_info.get('Container')) \
        .strip().strip('.')
    source_container = f'.{container_name}' if re.fullmatch(
        r'[A-Za-z0-9]{1,10}', container_name) else ''
    # The stream container is the media's, never '.strm': an
    # http:/host or httpx:// strm target must not yield
    # 'original.strm'.  Source Container wins, then the target's
    # extension, then the file path's; a strm with no usable
    # extension falls back to .mkv rather than .strm.
    container = next(
        (ext for ext in (source_container,
                         _path_extension(source_path),
                         _path_extension(file_path))
         if ext and ext.lower() != '.strm'),
        '.mkv' if is_strm else _path_extension(file_path))
    extra_str = '/emby' if is_emby else ''
    server_version = _str_or_empty(api_client.get('_serverVersion'))
    stream_name = 'original' if match_version_range(server_version, ver_range='4.8.0.40-9') else 'stream'
    if container_name.lower() == 'bluray':  # emby bdmv 根据路径选播放器也够用了，先不管
        container = '.m2ts'
    if media_source_info.get('VideoType') == 'BluRay':  # jellyfin
        stream_name = 'main'
        container = '.m3u8'
        logger.info('WARNING: bluray bdmv found, may trigger transcode')
    stream_url = f'{scheme}://{netloc}{extra_str}/videos/{_url_id(item_id)}/{stream_name}{container}' \
                 f'?DeviceId={_url_token(device_id)}&MediaSourceId={_url_id(media_source_id)}' \
                 f'&PlaySessionId={_url_token(play_session_id)}&api_key={_url_token(api_key)}&Static=true'
    stream_netloc = netloc
    if is_http_direct_strm := is_strm and strm_direct and is_http_source:
        stream_url = _normalize_http_url(source_path)
        stream_netloc = urllib.parse.urlparse(stream_url).netloc

    mount_disk_mode = str(received_data.get('mountDiskEnable')).lower() == 'true'
    if not mount_disk_mode or is_http_direct_strm:
        stream_url = configs.string_replace_by_ini_pair(stream_url, 'dev', 'stream_redirect')

        if configs.check_str_match(stream_netloc, 'dev', 'redirect_check_host'):
            _stream_url = get_redirect_url(stream_url)
            if stream_url != _stream_url:
                logger.info(f'url redirect found {stream_url}')
                stream_url = _stream_url

        if configs.check_str_match(stream_netloc, 'dev', 'stream_prefix', log=False):
            stream_prefix = configs.ini_str_split('dev', 'stream_prefix')[0].strip('/')
            stream_url = f'{stream_prefix}{stream_url}'

    if is_remote_source or (is_strm and not strm_direct):
        mount_disk_mode = False
    if not is_remote_source and not (is_strm and not strm_direct) \
            and force_disk_mode_by_path(file_path):
        mount_disk_mode = True
    if is_strm and not is_remote_source:
        hint = '\nyou may want to set strm_direct_host in ini' if not strm_direct else ''
        logger.info(f'{source_path=}{hint}')

    if is_http_direct_strm:
        media_path = stream_url
    elif mount_disk_mode:
        # UNC and file:// sources reach here as local paths and are
        # translated like any other local file.
        if is_strm:
            media_path = translate_path_by_ini(_local_path(source_path)) \
                if strm_direct and source_path else stream_url
            if not (strm_direct and source_path):
                mount_disk_mode = False
        else:
            media_path = translate_path_by_ini(_local_path(file_path))
    elif is_strm and strm_direct and not is_remote_source and source_path:
        media_path = _local_path(source_path)
    else:
        media_path = stream_url

    media_streams = media_source_info.get('MediaStreams')
    if not isinstance(media_streams, (list, tuple)):
        media_streams = []
    # mpv 可传递首集内封字幕选中序号，其他播放器由播放器自身规则决定。
    sub_index, sub_inner_idx, sub_dict = subtitle_checker(media_streams, sub_index, mount_disk_mode, log=True)
    # Same for the chosen audio track: mpv --aid counts audio tracks
    # only, while AudioStreamIndex is the global stream Index.
    audio_inner_idx = 0
    audio_choice = None
    if audio_index >= 0:
        audio_streams = [s for s in media_streams
                         if isinstance(s, dict) and s.get('Type') == 'Audio']
        for position, stream in enumerate(audio_streams, 1):
            if _safe_int(stream.get('Index'), default=-1) == audio_index:
                audio_inner_idx = position
                audio_choice = _stream_descriptor(stream)
                break
    subtitle_choice = (_stream_descriptor(sub_dict)
                       if sub_dict and not sub_none else None)
    # The dashed-GUID segment only makes sense for a 32-hex item id;
    # anything else would splice a malformed id into the URL raw.
    sub_jellyfin_str = '' if is_emby or not re.fullmatch(
        r'[0-9a-fA-F]{32}', item_id or '') else \
        f'{item_id[:8]}-{item_id[8:12]}-{item_id[12:16]}-{item_id[16:20]}-{item_id[20:]}/'
    if sub_dict and sub_inner_idx == 0:
        sub_emby_str = f'/{_url_id(media_source_id)}' if is_emby else ''
        sub_codec = _safe_codec(sub_dict.get('Codec'))
        fallback_sub = f'{extra_str}/videos/{sub_jellyfin_str}{_url_id(item_id)}{sub_emby_str}/Subtitles' \
                       f'/{_safe_int(sub_index)}/0/Stream.{sub_codec}?api_key={_url_token(api_key)}'
        # pot 240618 不支持 emby DeliveryUrl 的 vtt 格式，实际是 srt。
        delivery_url = sub_dict.get('DeliveryUrl') \
            if _str_or_empty(sub_dict.get('Codec')).strip().lower() \
            not in ('sup', 'srt') else None
        sub_delivery_url = delivery_url if isinstance(
            delivery_url, str) and _clean_path_head(
                delivery_url).strip() else fallback_sub
    else:
        sub_delivery_url = None

    if not sub_none and not sub_delivery_url and configs.raw.get('dev', 'sub_extract_priority', fallback='') and main_ep_info:
        main_sources = main_ep_info.get('MediaSources')
        if isinstance(sub_all_match := sub_via_other_media_version(
                [source for source in main_sources
                 if isinstance(source, dict)]
                if isinstance(main_sources, (list, tuple)) else []),
                dict) and sub_all_match:
            _sub_source_id, _sub_index, _sub_codec = list(sub_all_match.values())[0]
            if not any(_id_variants(key) & _id_variants(media_source_id)
                       for key in sub_all_match):
                sub_emby_str = f'/{_url_id(_sub_source_id)}' if is_emby else ''
                sub_delivery_url = f'{extra_str}/videos/{sub_jellyfin_str}{_url_id(item_id)}{sub_emby_str}/Subtitles' \
                                   f'/{_safe_int(_sub_index)}/0/Stream.{_safe_codec(_sub_codec)}?api_key={_url_token(api_key)}'
                logger.info(f'other version sub found, url={sub_delivery_url}')
    sub_file = _join_server_url(scheme, netloc, sub_delivery_url)
    if _path_extension(file_path).lower() == '.m3u8' \
            and _is_http_path(file_path, protocol_relative=is_strm):
        media_path = stream_url = _normalize_http_url(file_path)

    pretty_title = configs.raw.getboolean('dev', 'pretty_title', fallback=True)
    media_title = f'{emby_title}  |  {basename}' if pretty_title and emby_title else basename
    title_trans = configs.media_title_translate(get_trans=True)
    if title_trans:
        media_title = media_title.translate(title_trans)
        _title_trans = {chr(k): v for k, v in title_trans.items()}
        logger.info(f'media_title_translate {_title_trans}')

    start_sec = _safe_int(query.get('StartTimeTicks')) // (10 ** 7)
    server = 'emby' if is_emby else 'jellyfin'

    fake_name = os.path.splitdrive(file_path)[1].replace('/', '__').replace('\\', '__')
    total_sec = _safe_int(media_source_info.get('RunTimeTicks')) // 10 ** 7 or 3600 * 24
    position = start_sec / total_sec
    user_id = query.get('UserId', '')
    media_basename = _path_basename(media_path)
    size = _safe_int(media_source_info.get('Size'))

    result = dict(
        server=server,
        mount_disk_mode=mount_disk_mode,
        api_key=api_key,
        scheme=scheme,
        netloc=netloc,
        media_path=media_path,
        start_sec=start_sec,
        sub_file=sub_file,
        media_title=media_title,
        play_session_id=play_session_id,
        device_id=device_id,
        headers=headers,
        item_id=item_id,
        media_source_id=media_source_id,
        file_path=file_path,
        stream_url=stream_url,
        fake_name=fake_name,
        position=position,
        total_sec=total_sec,
        user_id=user_id,
        basename=basename,
        media_basename=media_basename,
        main_ep_info=main_ep_info,
        episodes_info=episodes_info,
        playlist_info=playlist_info,
        intro_start=intro_time.get('intro_start'),
        intro_end=intro_time.get('intro_end'),
        server_version=server_version,
        is_strm=is_strm,
        strm_direct=strm_direct,
        is_http_source=is_http_source,
        source_path=source_path,
        is_http_direct_strm=is_http_direct_strm,
        sub_inner_idx=sub_inner_idx,
        sub_none=sub_none,
        audio_inner_idx=audio_inner_idx,
        audio_choice=audio_choice,
        subtitle_choice=subtitle_choice,
        size=size,
    )
    return result


def parse_received_data_plex(received_data):
    extra_data = received_data.get('extraData', {})
    show_version_info(extra_data=extra_data)
    mount_disk_mode = True if received_data['mountDiskEnable'] == 'true' else False
    url = urllib.parse.urlparse(received_data['playbackUrl'])
    query = dict(urllib.parse.parse_qsl(url.query))
    query: dict
    api_key = query['X-Plex-Token']
    client_id = query['X-Plex-Client-Identifier']
    front_end_ver = query['X-Plex-Version']
    netloc = url.netloc
    scheme = url.scheme
    logger_setup(api_key=api_key, netloc=netloc)
    metas = received_data['playbackData']['MediaContainer']['Metadata']
    _file = metas[0]['Media'][0]['Part'][0]['file']
    mount_disk_mode = True if force_disk_mode_by_path(_file) else mount_disk_mode
    base_info_dict = dict(
        server='plex',
        mount_disk_mode=mount_disk_mode,
        api_key=api_key,
        scheme=scheme,
        netloc=netloc,
        client_id=client_id,
        server_version=f'?;front_end/{front_end_ver}'
    )
    res_list = []
    meta_error = False
    title_trans = configs.media_title_translate(get_trans=True)
    for _index, meta in enumerate(metas):
        res = base_info_dict.copy()
        data = meta['Media'][0]
        item_id = data['id']
        duration = data.get('duration')
        if not duration:
            duration = 10 ** 12
            if not meta_error:
                meta_error = True
                logger.info('plex: some metadata missing, external subtitles and other functions may not work')
        file_path = data['Part'][0]['file']
        size = data['Part'][0]['size']
        stream_path = data['Part'][0]['key']
        stream_url = f'{scheme}://{netloc}{stream_path}?download=0&X-Plex-Token={_url_token(api_key)}'
        sub_dict_list = [i for i in data['Part'][0].get('Stream', []) if i.get('streamType') == 3 and i.get('key')]
        sub_selected = None
        sub_key = None
        if _index == 0:
            if sub_selected := [i for i in sub_dict_list if i.get('selected')]:
                sub_key = sub_selected[0].get('key')
        if (_index == 0 and not sub_selected) or _index != 0:
            for _sub in sub_dict_list:
                _sub['order'] = configs.check_str_match(
                    (_sub.get('title', '') + ',' + _sub['displayTitle']).lower(),
                    'dev', 'subtitle_priority', log=False, order_only=True)
            sub_dict_list = [i for i in sub_dict_list if i['order'] != 0]
            sub_dict = sub_dict_list[0] if sub_dict_list else {}
            sub_key = sub_dict.get('key')
        sub_file = f'{scheme}://{netloc}{sub_key}?download=0&X-Plex-Token={_url_token(api_key)}' \
            if not mount_disk_mode and sub_key else None
        media_path = translate_path_by_ini(file_path) if mount_disk_mode else stream_url
        basename = os.path.basename(file_path)
        media_basename = os.path.basename(media_path)
        title = meta.get('title', basename)
        media_title = title if title == basename else f'{title} | {basename}'
        if title_trans:
            media_title = media_title.translate(title_trans)

        seek = meta.get('viewOffset')
        rating_key = meta['ratingKey']
        start_sec = int(seek) // (10 ** 3) if seek and not query.get('extrasPrefixCount') else 0

        fake_name = os.path.splitdrive(file_path)[1].replace('/', '__').replace('\\', '__')
        total_sec = duration // (10 ** 3)
        position = start_sec / total_sec

        provider_ids = [tuple(i['id'].split('://')) for i in meta['Guid']] if meta.get('Guid') else []
        provider_ids = {k.title(): v for (k, v) in provider_ids}

        trakt_emby_ver_dict = dict(
            Type=meta['type'],
            ProviderIds=provider_ids
        )

        playlist_diff_dict = dict(
            basename=basename,
            media_basename=media_basename,
            item_id=item_id,  # 视频流的 ID
            file_path=file_path,
            stream_url=stream_url,
            media_path=media_path,
            fake_name=fake_name,
            total_sec=total_sec,
            sub_file=sub_file,
            index=meta['index'] if meta['type'] == 'episode' else _index,  # 可能会有小数点吗
            size=size
        )

        other_info_dict = dict(
            start_sec=start_sec,
            media_title=media_title,
            duration=duration,
            rating_key=rating_key,
            position=position,
        )
        res.update(trakt_emby_ver_dict)
        res.update(playlist_diff_dict)
        res.update(other_info_dict)
        res_list.append(res)

    result = res_list[0].copy()
    result['list_eps'] = res_list
    return result


def list_episodes_plex(data: dict):
    result = data['list_eps']
    if not data['sub_file'] or data['mount_disk_mode']:
        return result

    scheme = data['scheme']
    netloc = data['netloc']
    api_key = data['api_key']

    key_url_dict = {
        ep['rating_key']: f'{scheme}://{netloc}/library/metadata/{_url_id(ep['rating_key'])}?X-Plex-Token={_url_token(api_key)}'
        for ep in result if not ep['sub_file']}
    key_sub_dict = multi_thread_requests(key_url_dict, get_json=True)
    logger.info(f'send {len(key_url_dict)} requests to check subtitles')

    for ep in result:
        if ep['sub_file']:
            continue
        streams = key_sub_dict[ep['rating_key']]['MediaContainer']['Metadata'][0]['Media'][0]['Part'][0].get('Stream')
        if not streams:  # strm 没有
            continue
        sub_path = [s['key'] for s in streams if s.get('key')
                    and configs.check_str_match(s.get('displayTitle'), 'playlist', 'subtitle_priority', log=False)]
        sub_file = f'{scheme}://{netloc}{sub_path[0]}?download=0&X-Plex-Token={_url_token(api_key)}' if sub_path else None
        ep['sub_file'] = sub_file
    return result



def list_episodes(data: dict):
    if data['server'] == 'plex':
        return list_episodes_plex(data)
    scheme = data['scheme']
    netloc = data['netloc']
    api_key = data['api_key']
    user_id = data['user_id']
    mount_disk_mode = data['mount_disk_mode']
    extra_str = '/emby' if data['server'] == 'emby' else ''
    device_id, play_session_id = data['device_id'], data['play_session_id']

    emby_thin = EmbyApiThin(data)

    playlist_info = data.get('playlist_info')
    playlist_info and logger.info('playlist_info found, skip version filter and pretty title')
    main_ep_info = data.get('main_ep_info') or emby_thin.get_item(item_id=data['item_id'])

    def fill_data_type_provider_ids(): # sync trakt required
        data.update(main_ep_info)
        return data

    # if video is movie
    if not playlist_info and 'SeasonId' not in main_ep_info:
        return [fill_data_type_provider_ids()]
    season_id = main_ep_info.get('SeasonId')
    stream_name = 'original' if match_version_range(data['server_version'], ver_range='4.8.0.40-9') else 'stream'

    main_ep_basename = data['basename']
    is_strm = data['is_strm']
    is_http_source = data['is_http_source']
    strm_direct = data['strm_direct']
    is_http_direct_strm = data['is_http_direct_strm']

    def strm_file_name_sync(file_path, episodes_data):
        if is_strm and not is_http_source:
            for i in episodes_data:
                sources = i.get('MediaSources') or []
                source = sources[0] if sources else {}
                source_path = _clean_path_value(source.get('Path'))
                # A pathless alternate keeps its constructed Path (and
                # container extension); only a real local source path
                # syncs.  A remote alternate's source Path is a URL
                # (whatever IsRemote claims -- same test as flatten,
                # strm context included): overwriting the constructed
                # local-shaped path with it would hide the version tag
                # prefer/filter match on (and the playing remote
                # version would not collapse).  UNC/file:// source
                # paths are local and sync in local form.
                if source_path and not _source_is_remote(
                        source, strm=is_strm):
                    i['Path'] = _local_path(source_path)

        return episodes_data


    title_intro_map_fail = False

    def title_intro_index_map():
        nonlocal title_intro_map_fail
        _res = _title_map, _start_map, _end_map = {}, {}, {}
        if playlist_info:
            return _res
        episodes_info = data.get('episodes_info') or []
        if not isinstance(episodes_info, (list, tuple)):
            episodes_info = []
        title_intro_map_fail = not episodes_info

        def display(value):
            # Season/episode numbers for the pretty title only; absurd
            # magnitudes must not trip the int digit limit or flood it.
            number = _sort_number(value)
            if number is not None:
                return str(number)
            if isinstance(value, int) and not isinstance(value, bool):
                return f'{value:x}'[:32]
            return str(value)[:32] if isinstance(value, (str, float)) \
                else '?'

        # Season membership must be positively established: a missing
        # SeasonId matching a missing season_id (id_key(None) ==
        # id_key(None)) once let other seasons' entries into the map.
        # When the playing season is unknown, infer it only from an
        # unambiguous episodes_info (exactly one distinct season, or
        # no season ids at all -- the legacy shape); entries without
        # a SeasonId are then excluded whenever any entry has one.
        # Legacy rescue: a known playing season with an episodes_info
        # carrying no SeasonId anywhere is the old server shape, not
        # another season, so its entries still count; as soon as any
        # entry carries a (different) SeasonId, season-less entries
        # stay excluded.  Inferring the playing season from a single
        # distinct SeasonId is kept deliberately: it is the only
        # evidence available when main_ep_info lacks one, and a stale
        # single-season episodes_info can at worst mislabel titles,
        # never misattribute progress.
        info_eps = [ep for ep in episodes_info if isinstance(ep, dict)]
        distinct = {id_key(ep.get('SeasonId')) for ep in info_eps}
        distinct.discard(None)
        target_season = id_key(season_id)
        if target_season is None and len(distinct) == 1:
            target_season = next(iter(distinct))
        if target_season is not None:
            season_eps = [ep for ep in info_eps
                          if id_key(ep.get('SeasonId')) == target_season]
            if not season_eps and not distinct:
                season_eps = info_eps  # legacy: no season ids anywhere
        elif not distinct:
            season_eps = info_eps  # legacy shape, season unknown
        else:
            season_eps = []  # several seasons, playing one unknown
        # Unnumbered specials have no episode key, so they are keyed
        # by item identity: a special's title/intro must land on that
        # special, not on whichever lone special the playlist holds.
        # Only an id-less lone special keeps the None key (parse_item
        # looks that up only for a lone playlist special).  Every
        # entry also registers ('special', id) aliases -- its own Id
        # and its sources' ItemIds -- so a special numbered S00E01 on
        # one side and unnumbered on the other (same Id), or a
        # Jellyfin special whose id only rides as a source ItemId,
        # still finds its title.  Title and intro are written as one
        # entry: overwriting a key (multi-episode E01-E02 'Double'
        # vs E01 'Single' sharing 1-1) clears the previous intro, so
        # title and intro never come from different entries.
        special_count = sum(1 for ep in season_eps
                            if episode_key(ep) is None)
        key_owners = {}
        for ep in season_eps:
            # Same normalized key parse_item looks up, so '01' vs 1 and
            # 1.0 vs 1 agree at any magnitude.
            _key = episode_key(ep)
            identity_ids = {id_key(ep.get('Id'))}
            ep_sources = ep.get('MediaSources')
            for source in ep_sources if isinstance(
                    ep_sources, (list, tuple)) else []:
                if isinstance(source, dict):
                    identity_ids.add(id_key(source.get('ItemId')))
            identity_ids.discard(None)
            if _key is None:
                if identity_ids:
                    _key = ('special', sorted(identity_ids,
                                              key=str)[0])
                elif special_count != 1:
                    continue
            series = _str_or_empty(ep.get('SeriesName'))[:128]
            name = _str_or_empty(ep.get('Name'))[:256]
            if episode_key(ep) is None:
                _t = f'{series} - {name}' if series else name
            elif ep.get('IndexNumberEnd') is not None:
                _t = f"{series} S{display(ep.get('ParentIndexNumber'))}" \
                     f":E{display(ep.get('IndexNumber'))}" \
                     f"-{display(ep.get('IndexNumberEnd'))} - {name}"
            else:
                _t = f"{series} S{display(ep.get('ParentIndexNumber'))}" \
                     f":E{display(ep.get('IndexNumber'))} - {name}"

            intro_start = intro_end = None
            chapters_raw = ep.get('Chapters')
            if isinstance(chapters_raw, (list, tuple)):
                chapters = []
                for chapter in chapters_raw[:5]:
                    if not isinstance(chapter, dict):
                        continue
                    ticks = _safe_int(chapter.get('StartPositionTicks'),
                                      default=None)
                    marker = chapter.get('MarkerType')
                    if ticks is None or not marker:
                        continue
                    if str(ticks).endswith('000000000'):
                        continue
                    if ticks == 0 and marker == 'Chapter':
                        continue
                    chapters.append((marker, ticks))
                if 0 < len(chapters) <= 2:
                    for marker, ticks in chapters:
                        if marker == 'IntroStart':
                            intro_start = ticks // (10 ** 7)
                        elif marker == 'IntroEnd':
                            intro_end = ticks // (10 ** 7)

            def store(key, overwrite, alias_identity=None):
                if key in _title_map and not overwrite:
                    # An alias is refreshed only by an entry whose
                    # own Id is that identity (duplicate entries for
                    # one episode stay consistent across key forms);
                    # a stale cross ItemId riding on another entry
                    # cannot steal it.
                    owners = key_owners.get(key) or set()
                    if alias_identity is None \
                            or alias_identity != id_key(ep.get('Id')) \
                            or alias_identity not in owners:
                        return
                key_owners[key] = set(identity_ids)
                _title_map[key] = _t
                _start_map.pop(key, None)
                _end_map.pop(key, None)
                if intro_start is not None:
                    _start_map[key] = intro_start
                if intro_end is not None:
                    _end_map[key] = intro_end

            store(_key, overwrite=True)
            for identity in identity_ids:
                # Aliases never clobber another entry's primary key
                # or an earlier alias: identity collisions stay with
                # the first claimant rather than crossing titles.
                store(('special', identity), overwrite=False,
                      alias_identity=identity)

        return _res


    title_data, start_data, end_data = title_intro_index_map()
    pretty_title = configs.raw.getboolean('dev', 'pretty_title', fallback=True)
    need_check_inner_sub = {True: -1, False: -3}[bool(data.get('sub_inner_idx'))]
    # Set once the final episode list is known, before parse_item runs:
    # which entry (by position) is the one actually playing, and how
    # many unnumbered specials the playlist holds (a lone special may
    # use the None-key title/intro entry).
    chosen_order = None
    playlist_special_count = 0

    def parse_item(item, order):
        sources = item.get('MediaSources') or []
        source_info = sources[0] if sources else {}
        # One fallback chain everywhere (source Id, then source
        # ItemId, then item Id; default and alternate alike), with
        # wire spellings kept for the stream URL.
        item_id = normalize_id(item.get('Id')) \
            or normalize_id(source_info.get('ItemId')) or ''
        media_source_id = source_identity(item, source_info)[0] or ''
        # A flattened alternate may have no Path of its own; it is still
        # streamable by item/media-source id, so fall back to the source
        # container/name instead of assuming a path exists.
        file_path = _clean_path_value(item.get('Path'))
        source_path = _clean_path_value(source_info.get('Path'))
        fake_name = os.path.splitdrive(file_path)[1].replace('/', '__').replace('\\', '__')

        container_name = _str_or_empty(source_info.get('Container')) \
            .strip().strip('.')
        source_container = f'.{container_name}' if re.fullmatch(
            r'[A-Za-z0-9]{1,10}', container_name) else ''
        # The source's own Container is authoritative for the stream:
        # an alternate's constructed path inherits the default
        # version's extension, which may not be its real container.
        # ``strm`` is not a stream container (a pathless strm alternate
        # keeps its constructed ``.strm`` path for naming only), so it
        # yields to the path extensions.
        container = next(
            (ext for ext in (source_container,
                             _path_extension(source_path),
                             _path_extension(file_path))
             if ext and ext.lower() != '.strm'),
            '.mkv' if is_strm else
            _path_extension(file_path) or source_container)
        # No item identity means no stream URL at all: handing the
        # player '/videos//original.mkv?...&MediaSourceId=&...' is
        # unplayable noise; the entry falls back to its local path.
        stream_url = f'{scheme}://{netloc}{extra_str}/videos/{_url_id(item_id)}/{stream_name}{container}' \
                     f'?DeviceId={_url_token(device_id)}&MediaSourceId={_url_id(media_source_id)}' \
                     f'&PlaySessionId={_url_token(play_session_id)}&api_key={_url_token(api_key)}&Static=true' \
            if item_id else ''
        # Per-source direct link: an alternate spelled 'HTTPS://' or
        # 'http:/host' with strm_direct is direct, whatever spelling
        # the playing source used.
        source_is_http = _is_http_path(source_path,
                                       protocol_relative=is_strm)
        if is_strm and strm_direct and source_is_http:
            stream_url = _normalize_http_url(source_path)

        is_remote = _source_is_remote(source_info, strm=is_strm)
        if is_remote:
            # A remote source has no local file to translate to, even in
            # mount mode (its constructed path is only a naming aid);
            # strm_direct http sources keep their direct link.
            media_path = stream_url or source_path
        elif mount_disk_mode:
            if is_strm:
                if strm_direct and source_path:
                    media_path = translate_path_by_ini(
                        _local_path(source_path))
                else:  # strm 文件无法直接播放
                    media_path = stream_url or _local_path(file_path)
            elif file_path:
                # UNC and file:// paths are local here and translate
                # like any other local file.
                media_path = translate_path_by_ini(_local_path(file_path))
            else:  # 无 Path 的 alternate 只能串流
                media_path = stream_url
        else:
            if is_strm and strm_direct and source_path:
                media_path = _local_path(source_path)
            else:
                media_path = stream_url or _local_path(file_path)

        basename = _path_basename(file_path) \
            or _safe_name_component(source_info.get('Name')) \
            or _safe_name_component(item.get('Name'))
        index = item.get('IndexNumber', 0)
        # Title/intro lookup across key forms, title and intro from
        # the same entry: numbered key first, then the identity
        # aliases (a special numbered on one side and unnumbered on
        # the other, or identified only by its source ItemId).  The
        # None-key entry -- an id-less lone special in episodes_info
        # -- is used only by a lone playlist special, never as a
        # cross-special fallback when both sides carry different ids.
        lookup_keys = []
        if episode_key(item) is not None:
            lookup_keys.append(episode_key(item))
        for identity in (id_key(item.get('Id')),
                         id_key(source_info.get('ItemId'))):
            if identity is not None:
                lookup_keys.append(('special', identity))
        if episode_key(item) is None and playlist_special_count == 1:
            lookup_keys.append(None)
        lookup_key = next((key for key in lookup_keys
                           if key in title_data), '')
        emby_title = title_data.get(lookup_key)
        media_title = f'{emby_title}  |  {basename}' if pretty_title and emby_title else basename
        media_title = media_title.replace('"', '”')
        media_basename = _path_basename(media_path)
        total_sec = _safe_int(source_info.get('RunTimeTicks')) // 10 ** 7 or 3600 * 24
        size = _safe_int(source_info.get('Size'))

        media_streams = source_info.get('MediaStreams') or []
        sub_index, sub_inner_idx, sub_dict = subtitle_checker(
            media_streams, need_check_inner_sub,
            mount_disk_mode and not is_remote)

        # Carry the detail-page choice into later episodes: explicit
        # no-subtitle stays off, a chosen subtitle/audio track is
        # matched by language/title in this episode's streams.
        ep_sub_none = bool(data.get('sub_none'))
        if ep_sub_none:
            sub_inner_idx, sub_dict = 0, {}
        elif data.get('subtitle_choice'):
            matched = _match_stream_choice(
                [st for st in media_streams
                 if isinstance(st, dict) and st.get('Type') == 'Subtitle'],
                data['subtitle_choice'])
            if matched is not None:
                sub_dict = matched
                inner = [st for st in media_streams
                         if isinstance(st, dict)
                         and st.get('Type') == 'Subtitle'
                         and not _as_bool(st.get('IsExternal'))]
                sub_inner_idx = (inner.index(matched) + 1
                                 if matched in inner else 0)
        ep_audio_inner_idx = 0
        if data.get('audio_choice'):
            audios = [st for st in media_streams
                      if isinstance(st, dict)
                      and st.get('Type') == 'Audio']
            matched = _match_stream_choice(audios, data['audio_choice'])
            if matched is not None:
                ep_audio_inner_idx = audios.index(matched) + 1

        sub_file = None
        if sub_dict and sub_inner_idx == 0 and item_id:
            # Extension validated like any container: a subtitle
            # Path 'x.srt?api_key=evil&x=1' must not inject its tail.
            sub_ext = _path_extension(sub_dict.get('Path')) or '.srt'
            sub_file = f'{scheme}://{netloc}/Videos/{_url_id(item_id)}/{_url_id(media_source_id)}/Subtitles' \
                       f'/{_safe_int(sub_dict.get("Index"))}/Stream{sub_ext}'

        result = data.copy()
        result['Type'] = item.get('Type')
        result['ProviderIds'] = item.get('ProviderIds') or {}
        result['ParentIndexNumber'] = item.get('ParentIndexNumber')
        if not playlist_info:
            result['SeriesId'] = item.get('SeriesId')
            result['SeasonId'] = season_id
        # Exactly one entry is playing, chosen before parsing (see
        # chosen_order below): identity, not basename, decides -- a
        # pathless alternate's fallback basename never equals the main
        # basename (its start_sec would be dropped), a different
        # episode sharing the basename must not inherit it, and two
        # episodes sharing one source id must not both inherit it.
        is_current = order == chosen_order
        if not is_current:
            for none_key in ['start_sec', 'main_ep_info', 'episodes_info']:
                result[none_key] = None
        else:
            # 因入库时间不同，同一集 ver_a ver_b 的 emby 标题可能不同，网页只会显示 ver_a 的。
            # 起播集标题固定为 ver_a，但通过 version_prefer 实际播放和列表里数据可能为 b，导致回传失败。
            media_title = data['media_title']
        result.update(dict(
            basename=basename,
            media_basename=media_basename,
            item_id=item_id,
            media_source_id=media_source_id,
            file_path=file_path,
            stream_url=stream_url,
            media_path=media_path,
            fake_name=fake_name,
            total_sec=total_sec,
            sub_file=sub_file,
            index=index,
            size=size,  # Jellyfin strm 没有这个键
            media_title=media_title,
            intro_start=start_data.get(lookup_key),
            intro_end=end_data.get(lookup_key),
            order=order,
            sub_inner_idx=sub_inner_idx,
            sub_none=ep_sub_none,
            audio_inner_idx=ep_audio_inner_idx,
        ))
        return result


    params = {'Fields': 'MediaSources,Path,ProviderIds,AlternateMediaSources,Chapters'}
    if playlist_info:
        # jellyfin 花絮 疑似也会被当作播放列表数据。
        # Ids travel comma-joined, so an id containing a comma (or
        # whitespace/control characters) cannot be represented and
        # must not inject extra ids into the request; such malformed
        # ids are dropped.  Duplicates fold by id_key.  Requests are
        # chunked (50 ids keeps the URI well under HTTP 414) instead
        # of truncating at 200, which once dropped the playing item
        # at position 205 and its start_sec with it; a generous cap
        # still bounds a pathological playlist, with the playing
        # item guaranteed a slot inside it.
        ids = []
        seen_ids = set()
        for ep in playlist_info:
            if not isinstance(ep, dict):
                continue
            wire = normalize_id(ep.get('Id'))
            if not wire or re.search(r'[,\s\x00-\x1f\x7f]', wire):
                continue
            key = id_key(wire)
            if key in seen_ids:
                continue
            seen_ids.add(key)
            ids.append(wire)
        if len(ids) > 1000:
            playing_wire = normalize_id(data.get('item_id'))
            ids = ids[:1000]
            if playing_wire and id_key(playing_wire) not in {
                    id_key(wire) for wire in ids} \
                    and not re.search(r'[,\s\x00-\x1f\x7f]',
                                      playing_wire):
                ids[-1] = playing_wire
            logger.info(f'playlist_info items count capped: {len(ids)}')
        _eps_parts = []
        for start in range(0, len(ids), 50):
            _ids = ids[start:start + 50]
            _episodes = emby_thin.get_items(
                ids=_ids, params=dict(params, Ids=','.join(_ids)))
            _eps_parts.append(_episodes)
        episodes = {'Items': []}
        for _part in _eps_parts:
            if isinstance(_part, dict) \
                    and isinstance(_part.get('Items'), (list, tuple)):
                episodes['Items'].extend(_part['Items'])

    else:
        params.update({'SeasonId': season_id, })
        series_id = main_ep_info['SeriesId']
        if not season_id:  # Jellyfin 10.10.7 未知季: mainEpInfo 缺失季 id，导致请求失败。10.9.11 10.11.1 正常。
            season_id = series_id
            del params['SeasonId']
            logger.info('playlist: season_id not found fallback to series_id, may leak error')
        # 改用 season_id，避免S0命名不规范导致美化标题失败，不知道会不会影响S0混播。
        # The caller list (the local page always sends one with
        # media sources, from its cache) is trusted only when it
        # actually contains the playing episode (item or source
        # id): an intercepted list from another season/show must
        # not become the playlist.  When it does contain it, skip
        # the season fetch entirely -- one less server request per
        # play.  When it does not (a just-added newest episode the
        # cache predates), fetch, so the playlist is current.
        playing_ids = {id_key(data.get('item_id')),
                       id_key(data.get('media_source_id'))}
        playing_ids.discard(None)
        caller_eps = [ep for ep in (data.get('episodes_info') or [])
                      if isinstance(ep, dict)]
        # Only a complete list (every episode carries sources,
        # as the local page sends) may replace the fetch; a
        # partial intercepted list would truncate the playlist.
        fallback = caller_eps if caller_eps and all(
            ep.get('MediaSources') for ep in caller_eps) else []
        # The playing source id was fetched fresh (PlaybackInfo)
        # just before playback, so requiring it in the caller
        # list doubles as a staleness check: if the server
        # replaced the file and the source id changed, the cached
        # list no longer matches and we fetch a current one.
        source_key = id_key(data.get('media_source_id'))
        if source_key:
            contains_playing = any(
                isinstance(source, dict)
                and id_key(source.get('Id')) == source_key
                for ep in fallback
                for source in ep.get('MediaSources') or [])
        else:
            contains_playing = any(
                id_key(ep.get('Id')) in playing_ids
                or any(isinstance(source, dict)
                       and id_key(source.get('ItemId'))
                       in playing_ids
                       for source in ep.get('MediaSources') or [])
                for ep in fallback)
        if fallback and contains_playing:
            logger.info('playlist: using caller episode list '
                        f'({len(fallback)} items), season fetch skipped')
            episodes = {'Items': copy.deepcopy(fallback)}
        else:
            try:
                episodes = emby_thin.list_season_eps(
                    season_id=season_id, params=params)
            except Exception as e:
                logger.error(f'playlist season fetch failed: {e!r}')
                episodes = None
            fetched = episodes.get('Items') if isinstance(
                episodes, dict) else None
            if not fetched and fallback and (
                    contains_playing or any(
                        id_key(ep.get('Id'))
                        == id_key(data.get('item_id'))
                        for ep in fallback)):
                # Fetch failed: a possibly stale caller list that
                # at least holds the playing episode (by source
                # match, collapsed-alternate ItemId, or item id)
                # still beats degrading to a single-episode
                # playlist.
                logger.info('playlist: season fetch failed, using '
                            f'caller episode list ({len(fallback)} '
                            'items)')
                episodes = {'Items': copy.deepcopy(fallback)}

    # dump_json_file(episodes, 'z_playlist_movie.json')
    raw_items = episodes.get('Items') if isinstance(episodes, dict) else []
    if not isinstance(raw_items, (list, tuple)):
        raw_items = []
    eps_error = [i for i in raw_items if isinstance(i, dict)
                 and ('Path' not in i or 'RunTimeTicks' not in i)]
    # One cleaning pass at the entrance: dict sources only, string
    # Path/Name, normalized ids, safe tick/size ints (see _clean_item).
    items = [_clean_item(i) for i in raw_items if isinstance(i, dict)]
    if eps_error:
        # 只记录不禁用：缺 Path 的条目靠 MediaSources 展开/按 source id
        # 串流（正在播放的 alternate 也一样），缺 Name/IndexNumber 的
        # 条目按无编号特典保留；真正无源的条目在下面过滤，全部无源时
        # 才禁用播放列表。
        summary = [f"E{(episode_key(i) or '?')[:64]}"
                   f"-{(_str_or_empty(i.get('Name')) or '?')[:64]}"
                   f"-id={(normalize_id(i.get('Id')) or '')[:64]}"
                   for i in eps_error]
        logger.error(f'some ep miss path or runtime data, may leak error\n'
                     f'{summary[:10]}...{len(summary)=}')

    def fill_miss_eps_item(episodes_data):
        if playlist_info:
            return episodes_data
        # Emby 旧版每集每个版本一个条目，新版把所有版本塞进同一集的
        # MediaSources，同一季还可能两种形态混合：逐集扁平化并按 ItemId
        # 去重，旧形态条目与展开的 alternate 不会重复入列。
        # Jellyfin 没有 version_filter 兜底，保持旧的 CanDelete/版本判定：
        # 管理员本就能看到全部条目，4.9 以下也不缺多版本条目，都无需扁平化。
        # 上界写 4.8.99 而不是 4.8：版本比较会补零，'0-4.8' 不含 4.8.x。
        if data['server'] != 'emby' and (main_ep_info.get('CanDelete')
                or match_version_range(data['server_version'], '0-4.8.99')):
            return episodes_data

        # 去重以 (集, 身份来源, media source id 比较键, 版本判别)
        # 为准：旧形态条目与展开的 alternate 指向同一个源时只留
        # 一份，两种先后顺序都一样；跨集恰好同 Id（畸形数据/Id
        # 复用）不能误删整集。身份来源必须进键：真实 source id、
        # 源自己的 ItemId、父条目 Id 兜底是三个命名空间，
        # alternate 的 ItemId 恰等于默认源 source id 或父条目 Id
        # 时，正在播放的 alternate 不能被当作重复丢弃。版本判别
        # 对真实 source id 同样必需：同一集两个版本共享一个
        # source id（1080p/720p 同为 'shared'）时，路径不同就是
        # 不同版本，只按 id 去重会丢掉正在播放的 alternate 并把
        # start_sec 记到默认版本头上。比较走 id_key，'0123' 与
        # 123 是同一个源；写回条目的仍是线格式 id。
        seen_sources = set()

        def dedup_key(scope, origin, source_id, path, name, container=''):
            # Discriminate by normalized path (case/separator/
            # Unicode drift folds, so a duplicate listed with
            # different case still dedups); pathless entries
            # discriminate by name *and* container, so same-Name
            # mkv/mp4 alternates are both kept.
            if path:
                discriminator = _path_key(path)
            else:
                discriminator = '{}\x00{}'.format(
                    _safe_name_component(name).casefold(),
                    _str_or_empty(container).strip().strip('.').lower())
            return scope, origin, id_key(source_id), discriminator

        flat_eps = []

        for position, ep in enumerate(episodes_data):
            ep_id = normalize_id(ep.get('Id'))
            ep_so = ep.get('MediaSources') or []
            if not ep_so:
                continue
            df_so = ep_so[0]
            # 父条目缺 Path 时用默认源的 Path 补齐，alternate 的拼路径
            # 也以此为基准，正在播放的 alternate 不会整集消失。
            # Whitespace-only counts as missing; file:// becomes the
            # local path it names.
            base_path = _clean_path_value(ep.get('Path')) \
                or _clean_path_value(df_so.get('Path'))
            if not _is_remote_path(base_path, strm=is_strm):
                base_path = _local_path(base_path)
            # Unnumbered specials scope by their own identity instead
            # of sharing one None bucket across the whole season: item
            # id when present, else their path, else their position --
            # two id-less specials sharing a source id are two
            # episodes, not duplicates of each other.
            scope = episode_key(ep) or 'item:{}'.format(
                id_key(ep_id) or _path_key(base_path) or f'#{position}')
            df_source_id, df_origin = source_identity(ep, df_so)
            df_key = dedup_key(scope, df_origin or 'path', df_source_id,
                               base_path, _str_or_empty(df_so.get('Name')),
                               df_so.get('Container'))
            if df_key in seen_sources:
                pass  # same source already listed for this episode
            else:
                new_item = ep.copy()
                new_item['Id'] = ep_id \
                    or normalize_id(df_so.get('ItemId')) or ''
                new_item['Path'] = base_path
                # Write the fallback identity into the source itself so
                # version_filter and parse_item agree on who is playing
                # even when the path was translated.
                new_item['MediaSources'] = [dict(df_so, Id=df_source_id)]
                if not df_source_id:
                    # Identity-less default: kept for its path, but
                    # marked so chosen-order never lets it inherit
                    # start_sec/title on an empty identity, and
                    # parse_item builds no broken stream URL for it.
                    new_item['_idless_default'] = True
                seen_sources.add(df_key)
                flat_eps.append(new_item)
            if len(ep_so) == 1:
                continue
            base_tag = _str_or_empty(df_so.get('Name'))
            # 靠 base_tag 拼路径只是 Path 缺失时的补救：本地 alternate
            # 优先用自己的 Path，不能因默认源改名被整批跳过；远程源优先
            # 用拼出的本地形态路径（自己的 Path 可能是远程 URL）。
            path_parts = base_path.rsplit(base_tag, 1) \
                if base_tag and base_tag in base_path else None
            for so in ep_so[1:]:
                so_id = normalize_id(so.get('ItemId')) or ep_id
                # 没有 source id 时用 ItemId 作身份（与默认源的兜底链
                # 对称）：stream_url 只依赖 item id 与 media source
                # id，正在播放的这种 alternate 不能被换成默认源。
                # 身份完全缺失的 alternate 靠路径标识保留（正在播放
                # 时靠路径认领 start_sec），只有连路径/名字都没有
                # 才跳过。其余情况一律保留，缺 Path 时 parse_item
                # 会回退串流。ItemId 与已有条目相同（或两个
                # alternate 共用 ItemId）不是丢弃理由，同集重复条目
                # 由 version_filter 按集 key 折叠。
                source_id, origin = source_identity(ep, so)
                so_name = _str_or_empty(so.get('Name'))
                # The constructed path splices a sanitized Name: a
                # Name with separators must neither traverse into
                # another directory nor hide its version tag in a
                # directory component.
                safe_name = _safe_name_component(so_name)
                constructed = f'{path_parts[0]}{safe_name}{path_parts[1]}' \
                    if path_parts and safe_name else ''
                so_path = _clean_path_value(so.get('Path'))
                if _source_is_remote(so, strm=is_strm):
                    # 远程判定与 strm sync 共用（IsRemote 为假但 Path
                    # 是 URL 时同样优先拼出的本地形态路径，否则
                    # prefer/filter 看不到版本标签）。Name 为空时
                    # 不能拼假路径，退回源自己的 Path。UNC/file://
                    # 且 IsRemote 不为真时是本地路径，用真实路径而
                    # 不是拼出的假路径（见 _source_is_remote）。
                    new_path = constructed or so_path
                else:
                    new_path = _local_path(so_path) if so_path \
                        else constructed
                if not source_id and not new_path:
                    continue
                seen_key = dedup_key(scope, origin or 'path', source_id,
                                     new_path, so_name,
                                     so.get('Container'))
                if seen_key in seen_sources:
                    continue
                new_item = ep.copy()
                new_item.pop('_idless_default', None)
                new_item['Path'] = new_path
                new_item['MediaSources'] = [dict(so, Id=source_id)]
                new_item['Id'] = so_id or ''
                if not source_id:
                    new_item['_path_identity'] = True
                new_item['Size'] = _safe_int(so.get('Size'))
                seen_sources.add(seen_key)
                flat_eps.append(new_item)
        return flat_eps

    # all_ep_ids = list(dict.fromkeys(
    #     so['ItemId'] for ep in episodes['Items'] for so in ep['MediaSources']
    # ))
    # params.update({'Ids': ','.join(all_ep_ids), }) # 4.9.5 无效，非管理员无法查询多版本的id


    # 缺 Path 但有源的条目保留（展开/串流靠 source id）；无源条目无法
    # 播放，直接丢弃。
    episodes = [i for i in items if i.get('MediaSources')]
    for _ in episodes:
        _['MediaSources'] = sorted(_.get('MediaSources') or [],
                                   key=lambda x: x.get('Type') != 'Default')
    episodes = fill_miss_eps_item(episodes)
    episodes = strm_file_name_sync(data['file_path'], episodes)
    if not playlist_info:
        # 客户端稳定排序（理由见 _sort_episodes_preserving_specials）：
        # 编号集按季/集号排，S0 特典与无编号条目保持服务器给的位置。
        # Jellyfin 不走 version_filter，这一步是它唯一的顺序保障。
        episodes = _sort_episodes_preserving_specials(episodes)
    if data['server'] == 'emby':
        version_filter_re = configs.raw.get('playlist', 'version_filter', fallback='')
        if not isinstance(version_filter_re, str):
            version_filter_re = ''
        # Length/danger check first: compiling a deeply nested pattern
        # can raise RecursionError, not just re.error.
        if is_dangerous_regex(version_filter_re.strip().strip('|')):
            logger.error('dangerous [playlist] version_filter regex '
                         '(catastrophic backtracking risk), disabled')
            version_filter_re = ''
        else:
            try:
                re.compile(version_filter_re.strip().strip('|'))
            except (re.error, RecursionError, OverflowError) as e:
                # version_filter 是纯函数不打日志，配置错误在这里提醒；
                # 传空串让它按未配置走模板 + version_prefer。
                logger.error(f'invalid [playlist] version_filter regex: {e}')
                version_filter_re = ''
        version_prefer_rules = []
        for rule in configs.ini_str_split('dev', 'version_prefer') or []:
            if not isinstance(rule, str) or not rule.strip().strip('|'):
                continue
            if is_dangerous_regex(rule):
                logger.error(f'dangerous version_prefer regex {rule[:128]!r} '
                             '(catastrophic backtracking risk), disabled')
                continue
            try:
                re.compile(rule)
            except (re.error, RecursionError, OverflowError) as e:
                logger.error(f'invalid version_prefer regex {rule[:128]!r}: {e}')
                continue
            version_prefer_rules.append(rule)
        episodes = version_filter(
            episodes,
            file_path=data['file_path'],
            media_source_id=data['media_source_id'],
            playlist=bool(playlist_info),
            version_filter_re=version_filter_re,
            version_prefer=version_prefer_rules,
            version_prefer_enabled=configs.raw.getboolean(
                'dev', 'version_prefer_for_playlist', fallback=True),
            item_id=data.get('item_id'),
        )
    if not episodes:
        logger.error('disable playlist, no playable episode data')
        return [fill_data_type_provider_ids()]

    # Decide the single playing entry up front.  Ambiguity always
    # means no entry inherits start_sec/title, never first-wins:
    # a shared source id + shared path, or identity evidence that
    # disagrees (unique source id on E02 while item+path agree on
    # E01), must not misattribute progress to the wrong episode.
    # Within one episode's versions the source id stays
    # authoritative (strm multi-version: the playing path may point
    # at the default version while the source id names the alternate
    # actually playing).  A shared source id is disambiguated by a
    # unique item id first, then by the playing path.  A playing
    # source id with no match at all (stale/reissued id) falls back
    # to a unique item id + basename match or a unique path match,
    # with basename/path compared through spelling-drift folding
    # (case, separators, trailing space, NFC/NFD).  Item identity is
    # the entry's own Id; a source's ItemId counts only when the
    # entry Id is absent, so a stale cross ItemId cannot make the
    # item match two entries and fall through to the path.  An
    # identity-less default never inherits; an identity-less
    # alternate kept by path identity can, via a unique path match.
    playlist_special_count = sum(1 for ep in episodes
                                 if episode_key(ep) is None)
    playing_key = id_key(data.get('media_source_id'))
    playing_item = id_key(data.get('item_id'))
    playing_path = data.get('file_path')
    identities = []
    for ep in episodes:
        sources = ep.get('MediaSources') or []
        source_info = sources[0] if sources else {}
        source_key = id_key(source_identity(ep, source_info)[0])
        item_key = id_key(ep.get('Id')) \
            or id_key(source_info.get('ItemId'))
        identities.append({
            'source': source_key,
            'item': item_key,
            'path': _str_or_empty(ep.get('Path')),
            'episode': episode_key(ep),
            'eligible': bool(source_key or item_key
                             or ep.get('_path_identity')),
        })

    def orders_where(predicate, pool=None):
        return [order for order, identity in enumerate(identities)
                if identity['eligible']
                and (pool is None or order in pool)
                and predicate(identity)]

    def unique(orders):
        return orders[0] if len(orders) == 1 else None

    def path_orders(pool=None):
        # Exact path matches outrank drift-folded ones.
        exact = orders_where(
            lambda identity: paths_equal(identity['path'],
                                         playing_path), pool)
        return exact or orders_where(
            lambda identity: _paths_match(identity['path'],
                                          playing_path), pool)

    def item_orders(pool=None):
        return orders_where(
            lambda identity: bool(playing_item)
            and identity['item'] == playing_item, pool)

    def conflicts(candidate, others):
        # Evidence pointing at a different episode than the
        # candidate is a conflict; evidence pointing at another
        # version of the same episode is not (strm multi-version).
        return any(order != candidate
                   and identities[order]['episode']
                   != identities[candidate]['episode']
                   for order in others)

    chosen_blocked = False
    matches = orders_where(
        lambda identity: bool(playing_key)
        and identity['source'] == playing_key)
    if len(matches) == 1:
        candidate = matches[0]
        strong = set(item_orders()) & set(path_orders())
        medium = set(item_orders()) & set(orders_where(
            lambda identity: _basename_key(identity['path'])
            == _basename_key(main_ep_basename)
            and bool(_basename_key(main_ep_basename))))
        if not conflicts(candidate, strong | medium):
            chosen_order = candidate
        else:
            chosen_blocked = True
    elif matches:
        by_item = item_orders(matches)
        if len(by_item) == 1:
            chosen_order = by_item[0]
        elif by_item:
            chosen_order = unique(path_orders(by_item))
            chosen_blocked = chosen_order is None
        else:
            chosen_order = unique(path_orders(matches))
            chosen_blocked = chosen_order is None
    else:
        by_item_basename = orders_where(
            lambda identity: bool(playing_item)
            and identity['item'] == playing_item
            and bool(_basename_key(main_ep_basename))
            and _basename_key(identity['path'])
            == _basename_key(main_ep_basename))
        by_path = path_orders()
        if len(by_item_basename) == 1 and len(by_path) == 1 \
                and by_item_basename[0] != by_path[0] \
                and conflicts(by_item_basename[0], by_path):
            chosen_order = None  # item+basename vs path disagree
            chosen_blocked = True
        elif len(by_item_basename) == 1:
            chosen_order = by_item_basename[0]
        elif by_item_basename:
            chosen_order = unique(path_orders(by_item_basename))
            chosen_blocked = chosen_order is None
        else:
            chosen_order = unique(by_path)
            chosen_blocked = chosen_order is None and len(by_path) > 1
    episodes = [parse_item(i, o) for (o, i) in enumerate(episodes)]


    if title_intro_map_fail:
        debug_beep_win32()
        logger.info('pretty title: title_intro_map_fail')
        # Stamp the playing title on at most one entry: the chosen
        # one, else a unique path match.  Duplicates sharing the
        # playing path must not both be stamped 'PLAYING'.
        targets = [chosen_order] if chosen_order is not None else [
            order for order, ep in enumerate(episodes)
            if not chosen_blocked
            and identities[order]['eligible']
            and _paths_match(ep['file_path'], playing_path)]
        if len(targets) == 1:
            episodes[targets[0]]['media_title'] = data['media_title']



    stream_redirect = configs.check_str_match(episodes[0]['stream_url'], 'dev', 'stream_redirect', get_pair=True)
    title_trans = configs.media_title_translate(get_trans=True, log=False)
    if stream_redirect or title_trans:
        for i in episodes:
            if stream_redirect:
                _old_url = i['stream_url']
                i['stream_url'] = _old_url.replace(stream_redirect[0], stream_redirect[1])
                if not mount_disk_mode or i['media_path'] == _old_url:
                    i['media_path'] = i['stream_url']
            if title_trans:
                i['media_title'] = i['media_title'].translate(title_trans)

    if configs.check_str_match(netloc, 'dev', 'stream_prefix', log=False):
        stream_prefix = configs.ini_str_split('dev', 'stream_prefix')[0].strip('/')
        for i in episodes:
            if i['stream_url'].startswith(stream_prefix):
                continue
            _old_url = i['stream_url']
            i['stream_url'] = f"{stream_prefix}{_old_url}"
            if not mount_disk_mode or i['media_path'] == _old_url:
                i['media_path'] = i['stream_url']

    return episodes
