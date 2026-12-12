"""Local browsing page: pick media without ever opening the Emby web UI.

The browser only talks to 127.0.0.1.  Every request to the Emby server
(login, library browsing, search, poster images, PlaybackInfo) is made
by this Python process with the project's own User-Agent / client
identity, so the server never sees a browser user-agent, client hints
or an "Emby Web" session from this flow.  Playback itself is handed to
the existing parse_received_data_emby/start_play pipeline by
synthesizing the same payload the userscript would have sent, except
the device id is this client's own persistent one.

Sessions for every saved server (address, username, password, access
token) are kept in local_browser_session.json next to the config
file, so an expired token re-logs in with the saved credentials
without bothering the user.

To keep requests to the server to a minimum, everything cacheable is
disk-cached under cache/ in the install directory: cache/images/
(poster images, 30 days by default) and cache/api/ (browsing JSON --
libraries, lists, search, item details, seasons, episodes -- kept
long-term, 180 days by default for metadata; list-like responses
30 days, continue-watching 7 days and invalidated on play).  Only
what must be fresh is never cached: login, PlaybackInfo, and the
item fetch at play time (resume position).  Expired entries are
still served when the server is unreachable.  The session file and
cache/ are unknown local-only files as far as the self-updater is
concerned, so updates preserve them.  The password/token never leave this process: the
page only ever sees server names and usernames.
"""

import hashlib
import ipaddress
import json
import os
import re
import socket
import threading
import time
import urllib.error
import urllib.parse
import uuid

from utils.configs import (configs, MyLogger, USER_AGENT,
                           auth_headers, wire_device_id)
from utils.net_tools import requests_urllib
from utils.tools import show_version_info, version_prefer_emby
from utils.version_filter import id_key

logger = MyLogger()

VERSION = show_version_info()  # internal only; wire identity above
SESSION_FILENAME = 'local_browser_session.json'
CACHE_DIRNAME = 'cache'
LEGACY_CACHE_DIRNAME = 'local_browser_cache'
DEFAULT_IMAGE_CACHE_DAYS = 30
DEFAULT_API_CACHE_DAYS = 180
_LIST_CACHE_DAYS = 30     # items/latest/search/next-up listings
_RESUME_CACHE_DAYS = 7    # continue-watching; also dropped on play
_IMAGE_EXTENSIONS = {'image/jpeg': '.jpg', 'image/png': '.png',
                     'image/webp': '.webp', 'image/gif': '.gif',
                     'image/avif': '.avif', 'image/bmp': '.bmp'}
_EXTENSION_TYPES = {ext: ctype for ctype, ext in _IMAGE_EXTENSIONS.items()}
_RELOGIN_COOLDOWN_SEC = 60
_CACHE_VERSION = 1  # bump when cached request shapes change
DEFAULT_CACHE_MAX_MB = 1024

_ID_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9-]{0,63}$')
_TAG_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$')
_IMAGE_TYPES = ('Primary', 'Backdrop', 'Thumb', 'Logo', 'Banner', 'Art')
_MAX_IMAGE_BYTES = 16 * 1024 * 1024
_ITEM_FIELDS = ('PrimaryImageAspectRatio,BasicSyncInfo,MediaSourceCount,'
                'ProductionYear,CommunityRating,OfficialRating,RunTimeTicks')
_DETAIL_FIELDS = ('Overview,Genres,People,Studios,ProviderIds,Path,'
                  'MediaSources,Chapters,Taglines,ProductionYear,'
                  'CommunityRating,OfficialRating,RunTimeTicks,PremiereDate')
_EPISODE_FIELDS = ('MediaSources,Path,ProviderIds,Overview,'
                   'RunTimeTicks,AlternateMediaSources,Chapters')
_SORTS = {
    'added': ('DateCreated', 'Descending'),
    'name': ('SortName', 'Ascending'),
    'year': ('PremiereDate,SortName', 'Descending'),
    'rating': ('CommunityRating,SortName', 'Descending'),
    'played': ('DatePlayed', 'Descending'),
}


class LocalBrowserError(Exception):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status




def normalize_server_url(text):
    """Canonical ``scheme://host[:port][/base]`` or raise ValueError.

    Accepts what users paste: bare host, host:8096, a full web UI URL
    (``.../web/index.html#!/home``), trailing slashes.  A trailing
    ``/emby`` base is stripped because API paths add it back.
    """
    if not isinstance(text, str):
        raise ValueError('server address must be text')
    text = text.strip()
    if not text or any(c in text for c in ' \t\r\n'):
        raise ValueError('server address is empty or contains spaces')
    if '://' not in text:
        host_part = text.split('/', 1)[0]
        hostname = host_part.rsplit('@', 1)[-1]
        port = hostname.rsplit(':', 1)[-1] if ':' in hostname else ''
        bare = hostname.split(':')[0].strip('[]').lower()
        is_local = (bare in ('localhost',) or bare.endswith('.local')
                    or _is_ip(bare))
        # 8096 is Emby's HTTP port, 8920 its HTTPS port.
        if port == '8920':
            scheme = 'https'
        elif is_local or port == '8096':
            scheme = 'http'
        else:
            scheme = 'https'
        text = f'{scheme}://{text}'
    parts = urllib.parse.urlsplit(text)
    if parts.scheme not in ('http', 'https') or not parts.hostname:
        raise ValueError('server address must be http(s)://host[:port]')
    if parts.username or parts.password:
        raise ValueError('server address must not contain credentials')
    try:
        port = parts.port
    except ValueError:
        raise ValueError('server port is invalid') from None
    host = parts.hostname
    netloc = f'[{host}]' if ':' in host else host
    if port:
        netloc = f'{netloc}:{port}'
    path = urllib.parse.unquote(parts.path or '').rstrip('/')
    path = re.sub(r'/web(/index\.html)?$', '', path, flags=re.I)
    if path.lower().endswith('/emby'):
        path = path[:-len('/emby')].rstrip('/')
    if '..' in path.split('/'):
        raise ValueError('server path is invalid')
    return f'{parts.scheme}://{netloc}{path}'


def _is_ip(text):
    try:
        ipaddress.ip_address(text)
        return True
    except ValueError:
        return False


class SessionStore:
    """Persisted login sessions, keyed by normalized server URL."""

    def __init__(self, path=None):
        self.path = path or os.path.join(configs.cwd, SESSION_FILENAME)
        self._lock = threading.Lock()
        self._data = self._load()

    def _load(self):
        try:
            with open(self.path, encoding='utf-8') as f:
                data = json.load(f)
        except Exception:
            data = {}
        if not isinstance(data, dict):
            data = {}
        servers = data.get('servers')
        data['servers'] = ({url: entry for url, entry in servers.items()
                            if isinstance(entry, dict)}
                           if isinstance(servers, dict) else {})
        if not _ID_RE.match(str(data.get('device_id') or '')):
            data['device_id'] = uuid.uuid4().hex
        if data.get('active') not in data['servers']:
            data['active'] = next(iter(data['servers']), None)
        return data

    def _save_locked(self):
        tmp = f'{self.path}.tmp'
        try:
            os.unlink(tmp)
        except OSError:
            pass
        # 0600 from creation: the file holds passwords/tokens, no
        # world-readable window between write and chmod.
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            json.dump(self._data, f)
        os.replace(tmp, self.path)

    @property
    def device_id(self):
        return self._data['device_id']

    def active(self):
        with self._lock:
            server = self._data.get('active')
            entry = self._data['servers'].get(server) if server else None
            if not isinstance(entry, dict):
                return (None, None)
            return server, dict(entry)

    @staticmethod
    def _display_name(url, entry):
        # The user's own name wins; the server-reported name is only
        # a fallback until they rename it.  No username suffix.
        return (entry.get('custom_name') or entry.get('server_name')
                or url)

    def public_state(self):
        with self._lock:
            servers = [{'server': url,
                        'name': self._display_name(url, entry),
                        'custom_name': entry.get('custom_name', '')}
                       for url, entry in self._data['servers'].items()
                       if isinstance(entry, dict)]
            active = self._data.get('active')
            entry = self._data['servers'].get(active)
            if not isinstance(entry, dict):
                entry = {}
            # Saved credentials count as logged in: a missing/expired
            # token re-logs in automatically on first use.
            can_login = bool(entry.get('token') or (
                entry.get('username') and 'password' in entry))
            return {'logged_in': bool(active and can_login),
                    'aggregate_servers': self._aggregate_locked(),
                    'server': active,
                    'name': self._display_name(active, entry)
                    if active else '',
                    'custom_name': entry.get('custom_name', ''),
                    'username': entry.get('username', ''),
                    'servers': servers}

    def _aggregate_locked(self):
        # Unset means every saved server participates; once the
        # user picks, only the picked ones do (new servers added
        # later stay out until picked).
        picked = self._data.get('aggregate_servers')
        servers = list(self._data['servers'])
        if not isinstance(picked, list):
            return servers
        return [url for url in servers if url in picked]

    def aggregate_servers(self):
        with self._lock:
            return self._aggregate_locked()

    def set_aggregate_servers(self, picked):
        if not isinstance(picked, list) or not all(
                isinstance(url, str) for url in picked):
            raise LocalBrowserError('聚合搜索选择不对')
        with self._lock:
            unknown = [url for url in picked
                       if url not in self._data['servers']]
            if unknown:
                raise LocalBrowserError('聚合搜索选择不对')
            self._data['aggregate_servers'] = [
                url for url in self._data['servers'] if url in picked]
            self._save_locked()

    def rename(self, server, name):
        if name is not None and not isinstance(name, str):
            raise LocalBrowserError('服务器名称不对')
        name = (name or '').strip()[:60]
        with self._lock:
            entry = self._data['servers'].get(server)
            if not isinstance(entry, dict):
                raise LocalBrowserError('该服务器尚未登录', 404)
            if name:
                entry['custom_name'] = name
            else:
                entry.pop('custom_name', None)
            self._save_locked()

    def put(self, server, entry, activate=True):
        with self._lock:
            self._data['servers'][server] = entry
            if activate:
                self._data['active'] = server
            self._save_locked()

    def entry(self, server):
        with self._lock:
            entry = self._data['servers'].get(server)
            return dict(entry) if isinstance(entry, dict) else None

    def switch(self, server):
        with self._lock:
            if server not in self._data['servers']:
                raise LocalBrowserError('该服务器尚未登录', 404)
            self._data['active'] = server
            self._save_locked()

    def replace(self, old_server, new_server, entry):
        with self._lock:
            if old_server not in self._data['servers']:
                raise LocalBrowserError('该服务器尚未登录', 404)
            if new_server != old_server \
                    and new_server in self._data['servers']:
                raise LocalBrowserError('这个服务器地址已经保存过了')
            self._data['servers'] = {
                (new_server if url == old_server else url):
                (entry if url == old_server else existing)
                for url, existing in self._data['servers'].items()}
            if self._data.get('active') == old_server:
                self._data['active'] = new_server
            picked = self._data.get('aggregate_servers')
            if isinstance(picked, list):
                self._data['aggregate_servers'] = [
                    new_server if url == old_server else url
                    for url in picked]
            self._save_locked()

    def reorder(self, order):
        if not isinstance(order, list) or not all(
                isinstance(url, str) for url in order):
            raise LocalBrowserError('服务器排序不对')
        with self._lock:
            if sorted(order) != sorted(self._data['servers']):
                raise LocalBrowserError('服务器排序不对')
            self._data['servers'] = {
                url: self._data['servers'][url] for url in order}
            self._save_locked()

    def remove(self, server=None):
        with self._lock:
            server = server or self._data.get('active')
            self._data['servers'].pop(server, None)
            picked = self._data.get('aggregate_servers')
            if isinstance(picked, list):
                self._data['aggregate_servers'] = [
                    url for url in picked if url != server]
            if self._data.get('active') == server:
                self._data['active'] = next(iter(self._data['servers']), None)
            self._save_locked()


class EmbyClient:
    """All server traffic for the local page, own identity only."""

    def __init__(self, store, transport=None, cache_root=None,
                 image_cache_days=None, api_cache_days=None):
        self.store = store
        self.transport = transport or requests_urllib
        self._image_cache_days = image_cache_days
        self._api_cache_days = api_cache_days
        self.cache_root = cache_root or os.path.join(
            configs.cwd, CACHE_DIRNAME)
        self.image_cache_dir = os.path.join(self.cache_root, 'images')
        self.api_cache_dir = os.path.join(self.cache_root, 'api')
        # Backwards-compatible alias (older name for the image dir).
        self.cache_dir = self.image_cache_dir
        self._relogin_lock = threading.Lock()
        self._last_relogin = {}
        self._resume_version = 0
        self._resume_timer = None
        self._resume_timer_lock = threading.Lock()
        self._prune_started = False
        self._migrate_legacy_image_cache()

    # Cache settings are read from config on each use (the handler
    # reloads the ini per API call), so editing them needs no restart.
    @property
    def image_cache_days(self):
        return max(0, self._config_days(
            self._image_cache_days, 'local_browser_image_cache_days',
            DEFAULT_IMAGE_CACHE_DAYS))

    @image_cache_days.setter
    def image_cache_days(self, value):
        self._image_cache_days = value

    @property
    def api_cache_days(self):
        return max(0, self._config_days(
            self._api_cache_days, 'local_browser_api_cache_days',
            DEFAULT_API_CACHE_DAYS))

    @api_cache_days.setter
    def api_cache_days(self, value):
        self._api_cache_days = value

    @property
    def cache_days(self):
        return self.image_cache_days

    @cache_days.setter
    def cache_days(self, value):
        self._image_cache_days = value

    @property
    def cache_max_bytes(self):
        mb = self._config_days(None, 'local_browser_cache_max_mb',
                               DEFAULT_CACHE_MAX_MB)
        return max(0, mb) * 1024 * 1024

    @staticmethod
    def _config_days(value, option, fallback):
        if value is not None:
            return value
        try:
            return configs.raw.getint('dev', option, fallback=fallback)
        except Exception:
            return fallback

    def _migrate_legacy_image_cache(self):
        """Move cache from the short-lived local_browser_cache/ layout."""
        legacy = os.path.join(configs.cwd, LEGACY_CACHE_DIRNAME, 'images')
        if os.path.abspath(legacy) == os.path.abspath(self.image_cache_dir):
            return
        try:
            names = os.listdir(legacy)
        except OSError:
            return
        if not names:
            return
        try:
            os.makedirs(self.image_cache_dir, exist_ok=True)
            for name in names:
                target = os.path.join(self.image_cache_dir, name)
                if not os.path.exists(target):
                    os.replace(os.path.join(legacy, name), target)
            os.rmdir(legacy)
            os.rmdir(os.path.dirname(legacy))
            logger.info('local browser image cache moved to cache/images')
        except OSError:
            pass

    def _headers(self, token=None, user_id=None):
        headers = {'User-Agent': USER_AGENT,
                   'Accept': 'application/json'}
        headers.update(auth_headers(
            self.store.device_id, user_id=user_id if token else None,
            token=token, is_emby=True))
        return headers

    def _request(self, server, path, *, token=None, params=None, body=None,
                 timeout=15, method=None, get_json=True, user_id=None):
        url = f'{server}/emby/{path}'
        extra = {'method': method} if method else {}
        try:
            return self.transport(url, params=params, _json=body,
                                  headers=self._headers(token, user_id=user_id),
                                  get_json=get_json, timeout=timeout,
                                  retry=2, **extra)
        except urllib.error.HTTPError as e:
            code = e.code
            e.close()
            if code in (401, 403):
                raise LocalBrowserError(
                    '登录已失效或账号无权访问，请重新登录', 401) from None
            raise LocalBrowserError(f'服务器返回 HTTP {code}', 502) from None
        except Exception as e:
            raise LocalBrowserError(
                f'连不上服务器：{type(e).__name__}', 502) from None

    def _session(self):
        server, entry = self.store.active()
        if not server or not entry:
            raise LocalBrowserError('尚未登录', 401)
        return server, entry

    def _get(self, path, params=None, timeout=15, server=None,
             entry=None):
        if server is None:
            server, entry = self._session()
        if not entry.get('token'):
            entry = self._relogin(server, entry)
        try:
            return self._request(server, path, token=entry['token'],
                                 params=params, timeout=timeout,
                                 user_id=entry.get('user_id'))
        except LocalBrowserError as e:
            if e.status != 401:
                raise
            entry = self._relogin(server, entry)
            return self._request(server, path, token=entry['token'],
                                 params=params, timeout=timeout,
                                 user_id=entry.get('user_id'))

    def _send(self, path, method, timeout=15):
        """Authenticated write with the same re-login retry as _get."""
        server, entry = self._session()
        if not entry.get('token'):
            entry = self._relogin(server, entry)
        try:
            return self._request(server, path, token=entry['token'],
                                 timeout=timeout, method=method,
                                 get_json=False,
                                 user_id=entry.get('user_id'))
        except LocalBrowserError as e:
            if e.status != 401:
                raise
            entry = self._relogin(server, entry)
            return self._request(server, path, token=entry['token'],
                                 timeout=timeout, method=method,
                                 get_json=False,
                                 user_id=entry.get('user_id'))

    def mark_played(self, item_id, played):
        """Emby 标记为已看/未看: POST/DELETE PlayedItems."""
        if not isinstance(played, bool):
            raise LocalBrowserError('played 参数不对')
        server, entry = self._session()
        self._send(
            f"Users/{entry['user_id']}/PlayedItems/"
            f"{_valid_id(item_id)}",
            'POST' if played else 'DELETE')
        # Played state shows in resume/next-up/detail/episode
        # lists: drop those caches so the next visit refetches.
        prefix = self._server_prefix(server, entry) + '_'
        self._delete_cache_files(
            self.api_cache_dir,
            lambda name: name.startswith(
                (prefix + 'resume_', prefix + 'nextup_',
                 prefix + 'item_', prefix + 'episodes_')))
        logger.info(f'local browser mark '
                    f'{"played" if played else "unplayed"}: {item_id}')
        return {'ok': True, 'played': played}

    def mark_favorite(self, item_id, favorite):
        """Emby 收藏/取消收藏, Tsukimi-style: POST FavoriteItems,
        and POST FavoriteItems/{id}/Delete to unfavorite (Emby has
        no DELETE route here; Jellyfin does)."""
        if not isinstance(favorite, bool):
            raise LocalBrowserError('favorite 参数不对')
        server, entry = self._session()
        path = (f"Users/{entry['user_id']}/FavoriteItems/"
                f"{_valid_id(item_id)}")
        self._send(path if favorite else path + '/Delete', 'POST')
        prefix = self._server_prefix(server, entry) + '_'
        self._delete_cache_files(
            self.api_cache_dir,
            lambda name: name.startswith(prefix + 'favorites_'))
        # Only this item's detail cache, not every item_ file:
        # its IsFavorite flag is the one that changed.
        try:
            os.unlink(self._api_cache_file(
                server, entry, 'item',
                f"Users/{entry['user_id']}/Items/"
                f"{_valid_id(item_id)}",
                {'Fields': _DETAIL_FIELDS}))
        except OSError:
            pass
        logger.info(f'local browser mark '
                    f'{"favorite" if favorite else "unfavorite"}: '
                    f'{item_id}')
        return {'ok': True, 'favorite': favorite}

    def _relogin(self, server, stale_entry):
        """Token expired: log in again with the saved credentials.

        Serialized so a page full of parallel requests triggers one
        login, and cooled down so a persistent 403 (permission, not
        expiry) does not turn into a login loop.
        """
        with self._relogin_lock:
            current = self.store.entry(server)
            if current and current.get('token') \
                    and current['token'] != stale_entry.get('token'):
                return current  # another thread already refreshed it
            entry = current or stale_entry
            if not entry.get('username') or 'password' not in entry:
                raise LocalBrowserError(
                    '登录已失效，请重新登录', 401)
            last = self._last_relogin.get(server, 0)
            if time.time() - last < _RELOGIN_COOLDOWN_SEC:
                raise LocalBrowserError(
                    '登录已失效或账号无权访问，请重新登录', 401)
            try:
                fresh = self._authenticate(server, entry['username'],
                                           entry['password'])
            except LocalBrowserError as e:
                if e.status == 401:
                    # Wrong saved password: cool down.  A network
                    # failure (502) must not block the next retry.
                    self._last_relogin[server] = time.time()
                raise
            self._last_relogin[server] = time.time()
            fresh.update({key: entry[key] for key in
                          ('server_name', 'server_version', 'server_id')
                          if entry.get(key)})
            self.store.put(server, fresh, activate=False)
            logger.info(f'local browser re-login ok: {server}')
            return fresh

    # -- login ---------------------------------------------------------
    def _authenticate(self, server, username, password):
        try:
            result = self.transport(
                f'{server}/emby/Users/AuthenticateByName',
                _json={'Username': username, 'Pw': password or ''},
                headers=self._headers(), get_json=True, timeout=15, retry=1)
        except urllib.error.HTTPError as e:
            code = e.code
            e.close()
            if code in (401, 403):
                raise LocalBrowserError('用户名或密码不对', 401) from None
            raise LocalBrowserError(f'登录失败，服务器返回 HTTP {code}',
                                    502) from None
        except Exception as e:
            raise LocalBrowserError(
                f'连不上服务器：{type(e).__name__}', 502) from None
        user = result.get('User') if isinstance(result, dict) else None
        token = result.get('AccessToken') if isinstance(result, dict) else None
        if not token or not isinstance(user, dict) or not user.get('Id'):
            raise LocalBrowserError('登录响应不完整', 502)
        return {'token': token,
                'user_id': user['Id'],
                'username': username,
                'display_name': user.get('Name') or username,
                'password': password or ''}

    def login(self, server_text, username, password, name=None):
        if name is not None and not isinstance(name, str):
            raise LocalBrowserError('服务器名称不对')
        try:
            server = normalize_server_url(server_text)
        except ValueError as e:
            raise LocalBrowserError(f'服务器地址不对：{e}') from None
        username = (username or '').strip()
        if not username:
            raise LocalBrowserError('请填写用户名')
        info = self._request(server, 'System/Info/Public', timeout=10)
        if not isinstance(info, dict) or not info.get('Id'):
            raise LocalBrowserError('这不像一个 Emby 服务器', 502)
        entry = self._authenticate(server, username, password)
        entry.update({'server_name': info.get('ServerName') or '',
                      'server_version': info.get('Version') or '',
                      'server_id': info.get('Id') or ''})
        old = self.store.entry(server)
        custom_name = (name or '').strip()[:60] \
            or (old.get('custom_name') if old else '')
        if custom_name:
            entry['custom_name'] = custom_name
        if old and old.get('user_id') != entry['user_id']:
            self._clear_for_entry(server, old, 'all')
        self.store.put(server, entry)
        logger.info(f'local browser login ok: {server}')
        return self.store.public_state()

    def edit_server(self, server, name, address, username, password):
        old = self.store.entry(server)
        if old is None:
            raise LocalBrowserError('该服务器尚未登录', 404)
        if name is not None and not isinstance(name, str):
            raise LocalBrowserError('服务器名称不对')
        try:
            new_server = normalize_server_url(address)
        except ValueError as e:
            raise LocalBrowserError(f'服务器地址不对：{e}') from None
        username = (username or '').strip() \
            if isinstance(username, str) else ''
        if not username:
            raise LocalBrowserError('请填写用户名')
        if password is not None and not isinstance(password, str):
            raise LocalBrowserError('密码不对')
        password = password or old.get('password', '')
        custom_name = (name or '').strip()[:60]
        if new_server == server and username == old.get('username') \
                and password == old.get('password', ''):
            entry = dict(old)  # name-only edit: no server request
        else:
            info = self._request(new_server, 'System/Info/Public',
                                 timeout=10)
            if not isinstance(info, dict) or not info.get('Id'):
                raise LocalBrowserError('这不像一个 Emby 服务器', 502)
            entry = self._authenticate(new_server, username, password)
            entry.update({'server_name': info.get('ServerName') or '',
                          'server_version': info.get('Version') or '',
                          'server_id': info.get('Id') or ''})
        if custom_name:
            entry['custom_name'] = custom_name
        else:
            entry.pop('custom_name', None)
        self.store.replace(server, new_server, entry)
        if new_server != server or old.get('user_id') != entry.get(
                'user_id'):
            # Cache is keyed by server+user; the old keys are orphaned.
            self._clear_for_entry(server, old, 'all')
        logger.info(f'local browser server edited: {new_server}')
        return self.store.public_state()

    # -- API JSON cache (cache/api/) -----------------------------------
    # Everything the page browses is cached long-term so repeat visits
    # make no server requests at all.  Tiers: metadata (libraries,
    # item details, seasons, episodes) for api_cache_days, listings
    # (items/latest/search/next-up) up to 30 days, continue-watching
    # up to 7 days and dropped whenever playback starts.  Login and
    # PlaybackInfo are never cached.
    @staticmethod
    def _server_prefix(server, entry):
        return hashlib.sha256(
            f"{server}|{entry.get('user_id', '')}".encode()
        ).hexdigest()[:16]

    def _api_cache_file(self, server, entry, kind, path, params):
        canonical = json.dumps(params or {}, sort_keys=True, default=str)
        key = hashlib.sha256(f'{path}?{canonical}'.encode()).hexdigest()
        name = (f'{self._server_prefix(server, entry)}_{kind}'
                f'_v{_CACHE_VERSION}_{key}.json')
        return os.path.join(self.api_cache_dir, name)

    def _tier_ttl(self, tier):
        if not self.api_cache_days:
            return 0
        caps = {'meta': self.api_cache_days,
                'list': _LIST_CACHE_DAYS,
                'resume': _RESUME_CACHE_DAYS}
        return min(caps[tier], self.api_cache_days) * 86400

    def _cached_get(self, kind, tier, path, params=None, timeout=15,
                    force=False, server=None, entry=None):
        if server is None:
            server, entry = self._session()
        ttl = self._tier_ttl(tier)
        if not ttl:
            return self._get(path, params=params, timeout=timeout,
                             server=server, entry=entry)
        self._prune_cache_once()
        cache_file = self._api_cache_file(server, entry, kind, path, params)
        stale = None
        try:
            with open(cache_file, encoding='utf-8') as f:
                record = json.load(f)
            if isinstance(record, dict) and 'data' in record:
                age = time.time() - float(record.get('fetched_at', 0))
                if not force and 0 <= age < ttl:
                    return record['data']
                stale = record['data']
        except Exception:
            pass
        try:
            data = self._get(path, params=params, timeout=timeout,
                             server=server, entry=entry)
        except LocalBrowserError as e:
            if stale is not None and e.status == 502:
                logger.info(f'local browser serving stale cache: {kind}')
                return stale
            raise
        tmp = f'{cache_file}.{os.getpid()}.{threading.get_ident()}.tmp'
        try:
            os.makedirs(self.api_cache_dir, exist_ok=True)
            with open(tmp, 'w', encoding='utf-8') as f:
                # ASCII-escaped: server data may contain lone
                # surrogates that UTF-8 encoding would reject.
                json.dump({'fetched_at': time.time(), 'data': data}, f)
            os.replace(tmp, cache_file)
        except OSError:
            try:
                os.unlink(tmp)
            except OSError:
                pass
        return data

    def _delete_cache_files(self, directory, predicate):
        removed = 0
        try:
            entries = list(os.scandir(directory))
        except OSError:
            return 0
        for entry in entries:
            if not predicate(entry.name):
                continue
            try:
                os.unlink(entry.path)
                removed += 1
            except OSError:
                pass
        return removed

    def invalidate_after_play(self):
        """Playback changes continue-watching/next-up: drop those two
        kinds for the active server so the next home visit refetches
        just them; everything else stays cached."""
        server, entry = self._session()
        prefix = self._server_prefix(server, entry) + '_'
        return self._delete_cache_files(
            self.api_cache_dir,
            lambda name: name.startswith(
                (prefix + 'resume_', prefix + 'nextup_')))

    def _clear_for_entry(self, server, entry, scope):
        prefix = self._server_prefix(server, entry) + '_'
        removed = self._delete_cache_files(
            self.api_cache_dir, lambda name: name.startswith(prefix))
        if scope == 'all':
            removed += self._delete_cache_files(
                self.image_cache_dir, lambda name: name.startswith(prefix))
        return removed

    def clear_cache(self, scope='api', server=None):
        """'api' (refresh button) clears the active server's
        browsing JSON only.  'all' (清除缓存) clears every saved
        server's browsing JSON and images; logout passes its own
        server to clear just that one."""
        if scope == 'all' and server is None:
            # Whole directories, so orphaned files from removed
            # servers / switched accounts go too.
            removed = (self._delete_cache_files(
                           self.api_cache_dir, lambda name: True)
                       + self._delete_cache_files(
                           self.image_cache_dir, lambda name: True))
        elif server is None:
            server, entry = self._session()
            removed = self._clear_for_entry(server, entry, scope)
        else:
            entry = self.store.entry(server) or {}
            removed = self._clear_for_entry(server, entry, scope)
        logger.info(f'local browser cache cleared ({scope}): {removed} files')
        return {'ok': True, 'removed': removed}

    def cache_stats(self):
        try:
            server, entry = self._session()
        except LocalBrowserError:
            return {'files': 0, 'bytes': 0}
        prefix = self._server_prefix(server, entry) + '_'
        files = total = 0
        for directory in (self.api_cache_dir, self.image_cache_dir):
            try:
                entries = list(os.scandir(directory))
            except OSError:
                continue
            for entry in entries:
                if not entry.name.startswith(prefix):
                    continue
                try:
                    total += entry.stat().st_size
                    files += 1
                except OSError:
                    pass
        return {'files': files, 'bytes': total}

    # -- browsing ------------------------------------------------------
    def views(self):
        server, entry = self._session()
        data = self._cached_get('views', 'meta',
                                f"Users/{entry['user_id']}/Views")
        return {'items': _items(data)}

    def resume(self, limit=24, force=False):
        server, entry = self._session()
        data = self._cached_get('resume', 'resume',
                                f"Users/{entry['user_id']}/Items/Resume", params={
            'Limit': _clamp_int(limit, 1, 100, 24),
            'Fields': _ITEM_FIELDS, 'MediaTypes': 'Video',
            'EnableImageTypes': 'Primary,Backdrop,Thumb'}, force=force)
        return {'items': _items(data)}

    def refresh_resume(self):
        """Refetch only continue-watching for the active server
        (one request) and rewrite its cache entry.  Called after
        playback progress is reported and on server switch, the two
        moments the cached row is known to be stale; everything
        else stays cached."""
        if not self.api_cache_days:
            self._resume_version += 1
            return True
        try:
            self.resume(force=True)
        except Exception as e:
            logger.info(f'local browser resume refresh skipped: {e}')
            return False
        self._resume_version += 1
        logger.info('local browser resume refreshed')
        return True

    def schedule_resume_refresh(self, delay=5):
        """Refresh continue-watching `delay` seconds from now,
        coalescing repeats.  Playback progress is reported first;
        the short wait lets the server settle (next-up/resume rows
        are computed server-side) before the single refetch.  If the
        user switches server meanwhile, the switch already refreshed
        the new server, so the stale timer does nothing."""
        server = self.store.active()[0]
        if not server:
            return
        with self._resume_timer_lock:
            if self._resume_timer is not None:
                self._resume_timer.cancel()
            def fire():
                if self.store.active()[0] == server:
                    self.refresh_resume()
            self._resume_timer = threading.Timer(delay, fire)
            self._resume_timer.daemon = True
            self._resume_timer.start()

    def latest(self, parent_id=None, limit=24):
        server, entry = self._session()
        params = {'Limit': _clamp_int(limit, 1, 100, 24),
                  'Fields': _ITEM_FIELDS,
                  'EnableImageTypes': 'Primary,Backdrop,Thumb'}
        if parent_id:
            params['ParentId'] = _valid_id(parent_id)
        data = self._cached_get('latest', 'list',
                                f"Users/{entry['user_id']}/Items/Latest",
                                params=params)
        return {'items': data if isinstance(data, list) else _items(data)}

    def items(self, parent_id=None, search=None, start=0, limit=60,
              sort='added', types=None):
        server, entry = self._session()
        sort_by, sort_order = _SORTS.get(sort, _SORTS['added'])
        params = {
            'Recursive': 'true',
            'StartIndex': _clamp_int(start, 0, 100000, 0),
            'Limit': _clamp_int(limit, 1, 200, 60),
            'Fields': _ITEM_FIELDS,
            'SortBy': sort_by, 'SortOrder': sort_order,
            'EnableImageTypes': 'Primary,Backdrop,Thumb',
            'IncludeItemTypes': types or 'Movie,Series,Video',
        }
        if parent_id:
            params['ParentId'] = _valid_id(parent_id)
        if search:
            params['SearchTerm'] = str(search)[:200].encode(
                'utf-8', 'replace').decode('utf-8')
            params['IncludeItemTypes'] = types or 'Movie,Series,Video'
        kind = 'search' if search else 'items'
        data = self._cached_get(kind, 'list',
                                f"Users/{entry['user_id']}/Items",
                                params=params)
        return {'items': _items(data),
                'total': data.get('TotalRecordCount') if isinstance(data, dict)
                else None}

    def aggregate_search(self, term):
        """Search every picked server; one failing server shows
        its error in its group instead of sinking the rest."""
        term = str(term or '').strip()[:200]
        if not term:
            raise LocalBrowserError('请输入搜索词')
        picked = self.store.aggregate_servers()
        if not picked:
            raise LocalBrowserError(
                '还没有选择参与聚合搜索的服务器，在设置里勾选')
        def search_one(server):
            entry = self.store.entry(server)
            name = self.store._display_name(server, entry or {})
            if not entry or not entry.get('user_id'):
                return {'server': server, 'name': name, 'items': [],
                        'error': '该服务器尚未登录'}
            params = {
                'Recursive': 'true', 'StartIndex': 0, 'Limit': 60,
                'Fields': _ITEM_FIELDS,
                'SortBy': 'SortName', 'SortOrder': 'Ascending',
                'EnableImageTypes': 'Primary,Backdrop,Thumb',
                'SearchTerm': term.encode(
                    'utf-8', 'replace').decode('utf-8'),
                'IncludeItemTypes': 'Movie,Series,Video',
            }
            try:
                data = self._cached_get(
                    'search', 'list',
                    f"Users/{entry['user_id']}/Items", params=params,
                    server=server, entry=entry)
            except LocalBrowserError as e:
                return {'server': server, 'name': name, 'items': [],
                        'error': str(e)}
            except Exception as e:  # one bad server, not all
                logger.info(f'aggregate search failed for {server}: '
                            f'{type(e).__name__}: {e}')
                return {'server': server, 'name': name, 'items': [],
                        'error': '搜索失败，看本地日志'}
            items = []
            for item in _items(data):
                if isinstance(item, dict):
                    item = dict(item, _server=server,
                                _server_name=name)
                    items.append(item)
            return {'server': server, 'name': name, 'items': items,
                    'total': data.get('TotalRecordCount')
                    if isinstance(data, dict) else len(items)}
        if len(picked) == 1:
            groups = [search_one(picked[0])]
        else:
            from concurrent.futures import ThreadPoolExecutor
            with ThreadPoolExecutor(
                    max_workers=min(4, len(picked))) as pool:
                groups = list(pool.map(search_one, picked))
        return {'term': term, 'groups': groups}

    def _favorites_params(self):
        return {
            'Recursive': 'true', 'StartIndex': 0, 'Limit': 200,
            'Fields': _ITEM_FIELDS,
            'SortBy': 'SortName', 'SortOrder': 'Ascending',
            'EnableImageTypes': 'Primary,Backdrop,Thumb',
            'IncludeItemTypes': 'Movie,Series,Video',
            'Filters': 'IsFavorite',
            'CollapseBoxSetItems': 'false',
        }

    def favorites(self):
        server, entry = self._session()
        data = self._cached_get(
            'favorites', 'list',
            f"Users/{entry['user_id']}/Items",
            params=self._favorites_params())
        return {'items': _items(data),
                'total': data.get('TotalRecordCount')
                if isinstance(data, dict) else None}

    def aggregate_favorites(self):
        """Favorites from every saved server, grouped like
        aggregate search; one failing server shows its error."""
        servers = [item['server'] for item in
                   self.store.public_state()['servers']]
        def favorites_one(server):
            entry = self.store.entry(server)
            name = self.store._display_name(server, entry or {})
            if not entry or not entry.get('user_id'):
                return {'server': server, 'name': name, 'items': [],
                        'error': '该服务器尚未登录'}
            try:
                data = self._cached_get(
                    'favorites', 'list',
                    f"Users/{entry['user_id']}/Items",
                    params=self._favorites_params(),
                    server=server, entry=entry)
            except LocalBrowserError as e:
                return {'server': server, 'name': name, 'items': [],
                        'error': str(e)}
            except Exception as e:
                logger.info(f'aggregate favorites failed for {server}: '
                            f'{type(e).__name__}: {e}')
                return {'server': server, 'name': name, 'items': [],
                        'error': '加载失败，看本地日志'}
            items = [dict(item, _server=server, _server_name=name)
                     for item in _items(data)
                     if isinstance(item, dict)]
            return {'server': server, 'name': name, 'items': items,
                    'total': data.get('TotalRecordCount')
                    if isinstance(data, dict) else len(items)}
        if len(servers) <= 1:
            groups = [favorites_one(server) for server in servers]
        else:
            from concurrent.futures import ThreadPoolExecutor
            with ThreadPoolExecutor(
                    max_workers=min(4, len(servers))) as pool:
                groups = list(pool.map(favorites_one, servers))
        return {'groups': groups}

    def item(self, item_id):
        server, entry = self._session()
        data = self._cached_get(
            'item', 'meta',
            f"Users/{entry['user_id']}/Items/{_valid_id(item_id)}",
            params={'Fields': _DETAIL_FIELDS})
        return {'item': data, **_playback_defaults(data)}

    def seasons(self, series_id):
        server, entry = self._session()
        data = self._cached_get('seasons', 'meta',
                                f'Shows/{_valid_id(series_id)}/Seasons', params={
            'UserId': entry['user_id'], 'Fields': _ITEM_FIELDS})
        return {'items': _items(data)}

    def episodes(self, series_id, season_id=None, force=False):
        server, entry = self._session()
        params = {'UserId': entry['user_id'], 'Fields': _EPISODE_FIELDS}
        if season_id:
            params['SeasonId'] = _valid_id(season_id)
        data = self._cached_get('episodes', 'meta',
                                f'Shows/{_valid_id(series_id)}/Episodes',
                                params=params, force=force)
        return {'items': _items(data)}

    def next_up(self, series_id):
        server, entry = self._session()
        data = self._cached_get('nextup', 'list', 'Shows/NextUp', params={
            'UserId': entry['user_id'], 'SeriesId': _valid_id(series_id),
            'Fields': _EPISODE_FIELDS, 'Limit': 1})
        return {'items': _items(data)}

    # -- images (proxied + disk-cached; browser never contacts server)
    def _cache_path(self, server, entry, item_id, image_type, tag,
                    content_type=None):
        key = (self._server_prefix(server, entry)
               + f'_img_v{_CACHE_VERSION}_' + hashlib.sha256(
                   '|'.join([item_id, image_type, tag or '']
                            ).encode()).hexdigest())
        ext = _IMAGE_EXTENSIONS.get(content_type or '', '')
        return os.path.join(self.image_cache_dir, key + ext), key

    def _cache_read(self, server, entry, item_id, image_type, tag):
        if not self.image_cache_days:
            return None
        _, key = self._cache_path(server, entry, item_id, image_type,
                                  tag)
        ttl = self.image_cache_days * 86400
        for ext, content_type in _EXTENSION_TYPES.items():
            path = os.path.join(self.image_cache_dir, key + ext)
            try:
                if time.time() - os.path.getmtime(path) > ttl:
                    continue
                with open(path, 'rb') as f:
                    payload = f.read(_MAX_IMAGE_BYTES + 1)
            except OSError:
                continue
            if payload and len(payload) <= _MAX_IMAGE_BYTES:
                return payload, content_type
        return None

    def _cache_write(self, server, entry, item_id, image_type, tag,
                     payload, content_type):
        if not self.image_cache_days or content_type not in _IMAGE_EXTENSIONS:
            return
        path, _ = self._cache_path(server, entry, item_id, image_type,
                                   tag, content_type)
        tmp = f'{path}.{os.getpid()}.{threading.get_ident()}.tmp'
        try:
            os.makedirs(self.image_cache_dir, exist_ok=True)
            with open(tmp, 'wb') as f:
                f.write(payload)
            os.replace(tmp, path)
        except OSError:
            try:
                os.unlink(tmp)
            except OSError:
                pass

    def _prune_cache(self):
        now = time.time()
        survivors = []
        total = 0
        for directory, days in (
                (self.image_cache_dir, self.image_cache_days),
                (self.api_cache_dir, self.api_cache_days)):
            try:
                entries = list(os.scandir(directory))
            except OSError:
                continue
            for entry in entries:
                try:
                    stat = entry.stat()
                except OSError:
                    continue
                if days and now - stat.st_mtime > days * 86400:
                    try:
                        os.unlink(entry.path)
                    except OSError:
                        pass
                    continue
                survivors.append((stat.st_mtime, stat.st_size, entry.path))
                total += stat.st_size
        cap = self.cache_max_bytes
        if cap and total > cap:
            for _mtime, size, path in sorted(survivors):
                if total <= cap:
                    break
                try:
                    os.unlink(path)
                    total -= size
                except OSError:
                    pass

    def _prune_cache_once(self):
        if self._prune_started:
            return
        self._prune_started = True
        threading.Thread(target=self._prune_cache, daemon=True).start()

    def _fetch_image(self, server, entry, item_id, image_type, params):
        url = f'{server}/emby/Items/{item_id}/Images/{image_type}'
        try:
            response = self.transport(
                url, params=params, headers=self._headers(entry.get('token'),
                                      user_id=entry.get('user_id')),
                res_only=True, timeout=15, retry=2)
        except urllib.error.HTTPError as e:
            code = e.code
            e.close()
            if code in (401, 403):
                entry = self._relogin(server, entry)
                return self._fetch_image_once(server, entry, url, params)
            raise LocalBrowserError('图片不存在', 404 if code == 404 else 502) \
                from None
        except Exception as e:
            raise LocalBrowserError(
                f'图片拉取失败：{type(e).__name__}', 502) from None
        return self._read_image_response(response)

    def _fetch_image_once(self, server, entry, url, params):
        try:
            response = self.transport(
                url, params=params, headers=self._headers(entry.get('token'),
                                      user_id=entry.get('user_id')),
                res_only=True, timeout=15, retry=2)
        except urllib.error.HTTPError as e:
            code = e.code
            e.close()
            raise LocalBrowserError('图片不存在', 404 if code == 404 else 502) \
                from None
        except Exception as e:
            raise LocalBrowserError(
                f'图片拉取失败：{type(e).__name__}', 502) from None
        return self._read_image_response(response)

    @staticmethod
    def _read_image_response(response):
        try:
            content_type = (response.headers.get('Content-Type')
                            or 'image/jpeg').split(';')[0].strip().lower()
            if content_type not in _IMAGE_EXTENSIONS:
                # Raster formats only: an SVG served from this origin
                # could script against the local API when navigated to.
                raise LocalBrowserError('服务器返回的不是图片', 502)
            payload = response.read(_MAX_IMAGE_BYTES + 1)
        finally:
            response.close()
        if len(payload) > _MAX_IMAGE_BYTES:
            raise LocalBrowserError('图片过大', 502)
        return payload, content_type

    def image(self, item_id, image_type='Primary', tag=None,
              server=None):
        if server:
            entry = self.store.entry(server)
            if not entry:
                raise LocalBrowserError('该服务器尚未登录', 404)
        else:
            server, entry = self._session()
        item_id = _valid_id(item_id)
        if image_type not in _IMAGE_TYPES:
            raise LocalBrowserError('图片类型不对')
        # Same box Tsukimi requests: maxWidth=300, maxHeight=300,
        # no quality parameter (server default).  Posters display
        # at ~160x245 CSS px, so a 300px box (~200x300 for 2:3
        # art) covers hidpi without hauling full-size images.
        if tag and not _TAG_RE.match(str(tag)):
            raise LocalBrowserError('图片 tag 不对')
        self._prune_cache_once()
        cached = self._cache_read(server, entry, item_id, image_type,
                                  tag)
        if cached:
            return cached
        params = {'maxWidth': 300, 'maxHeight': 300}
        if tag:
            params['tag'] = tag
        payload, content_type = self._fetch_image(
            server, entry, item_id, image_type, params)
        self._cache_write(server, entry, item_id, image_type, tag,
                          payload, content_type)
        return payload, content_type

    # -- playback ------------------------------------------------------
    def build_play_payload(self, item_id, media_source_id=None,
                           start_ticks=None, audio_stream_index=None,
                           subtitle_stream_index=None):
        """Synthesize the userscript payload, all fetched by Python."""
        server, entry = self._session()
        item_id = _valid_id(item_id)
        main_ep_info = self._get(
            f"Users/{entry['user_id']}/Items/{item_id}",
            params={'Fields': _DETAIL_FIELDS})
        if not isinstance(main_ep_info, dict) or not main_ep_info.get('Id'):
            raise LocalBrowserError('条目不存在', 404)
        if start_ticks is None:
            user_data = main_ep_info.get('UserData') or {}
            start_ticks = user_data.get('PlaybackPositionTicks') or 0
        start_ticks = _clamp_int(start_ticks, 0, 10 ** 15, 0)
        params = {'UserId': entry['user_id'],
                  'StartTimeTicks': start_ticks, 'IsPlayback': 'true'}
        if media_source_id:
            params['MediaSourceId'] = _valid_id(media_source_id)
        audio_stream_index = _clamp_int(audio_stream_index, -1, 999, -1)
        # -2 = explicit no-subtitle from the detail page.
        subtitle_stream_index = _clamp_int(
            subtitle_stream_index, -2, 999, -1)
        if audio_stream_index >= 0:
            params['AudioStreamIndex'] = audio_stream_index
        # -2 (explicit no-subtitle) is a local sentinel between the
        # page and the playback pipeline; Emby only knows -1.
        params['SubtitleStreamIndex'] = max(-1, subtitle_stream_index)
        playback_data = self._get(f'Items/{item_id}/PlaybackInfo',
                                  params=params, timeout=20)
        if not isinstance(playback_data, dict) \
                or not playback_data.get('MediaSources'):
            raise LocalBrowserError('服务器没有返回可播放的媒体源', 502)
        episodes_info = []
        series_id = main_ep_info.get('SeriesId')
        season_id = main_ep_info.get('SeasonId')
        if series_id and season_id:
            try:
                # Was the episode list already cached?  A list
                # fetched just now must not be force-fetched
                # again below.
                params = {'UserId': entry['user_id'],
                          'Fields': _EPISODE_FIELDS,
                          'SeasonId': _valid_id(season_id)}
                cache_file = self._api_cache_file(
                    server, entry, 'episodes',
                    f'Shows/{_valid_id(series_id)}/Episodes', params)
                try:
                    was_cached = 0 <= time.time() - json.load(
                        open(cache_file, encoding='utf-8')
                    ).get('fetched_at', 0) < self._tier_ttl('meta')
                except Exception:
                    was_cached = False
                episodes_info = self.episodes(series_id, season_id)['items']
                # PlaybackInfo was fetched fresh.  Only the
                # version that will actually play matters: the
                # detail-page choice, else the version_prefer
                # winner over the fresh sources.  If that source
                # id is absent from the cached episode list, the
                # cache predates a replaced file or a new
                # episode: refresh once and write it back, so
                # later plays hit the cache instead of fetching
                # the season on every play.  A newly added
                # unrelated version does not invalidate it.
                fresh_sources = [
                    source for source in
                    playback_data.get('MediaSources') or []
                    if isinstance(source, dict) and source.get('Id')]
                chosen = _resolve_playing_source(
                    fresh_sources, media_source_id, item_id,
                    main_ep_info.get('Path'))
                item_key = id_key(item_id)
                cached_ids = {
                    id_key(source.get('Id'))
                    for ep in episodes_info if isinstance(ep, dict)
                    for source in ep.get('MediaSources') or []
                    if isinstance(source, dict) and source.get('Id')
                    and (id_key(ep.get('Id')) == item_key
                         or id_key(source.get('ItemId')) == item_key)}
                if was_cached and chosen \
                        and id_key(chosen) not in cached_ids:
                    episodes_info = self.episodes(
                        series_id, season_id, force=True)['items']
            except LocalBrowserError:
                episodes_info = []
        entry = self.store.entry(server) or entry
        query = {'X-Emby-Device-Id': wire_device_id(self.store.device_id),
                 'StartTimeTicks': start_ticks,
                 'X-Emby-Token': entry.get('token', ''),
                 'UserId': entry['user_id'], 'IsPlayback': 'true'}
        if media_source_id:
            query['MediaSourceId'] = media_source_id
        if audio_stream_index >= 0:
            query['AudioStreamIndex'] = audio_stream_index
        query['SubtitleStreamIndex'] = subtitle_stream_index
        playback_url = (f'{server}/emby/Items/{item_id}/PlaybackInfo?'
                        + urllib.parse.urlencode(query))
        return {
            'ApiClient': {'_serverAddress': server,
                          '_serverVersion': entry.get('server_version', '')},
            'playbackData': playback_data,
            'playbackUrl': playback_url,
            'request': {'headers': {}},
            'mountDiskEnable': 'false',
            'extraData': {
                'mainEpInfo': main_ep_info,
                'episodesInfo': episodes_info,
                'playlistInfo': [],
                'gmInfo': {'script': {'version': VERSION},
                           'scriptHandler': 'localBrowser',
                           'version': VERSION},
                'userAgent': USER_AGENT,
            },
        }


def _stream_index(stream):
    index = stream.get('Index')
    return index if isinstance(index, int) and not isinstance(
        index, bool) else -1


def _subtitle_order(stream):
    title = (str(stream.get('Title') or '') + ','
             + str(stream.get('DisplayTitle') or '')).lower()
    try:
        return configs.check_str_match(
            title, 'dev', 'subtitle_priority', log=False,
            order_only=True) or 0
    except Exception:
        return 0


def _is_true(value):
    return value is True or (isinstance(value, str)
                             and value.strip().lower() == 'true')


def _source_defaults(source):
    """Default audio/subtitle stream Index for one media source,
    mirroring what playback would pick without an explicit choice:
    subtitle_priority rules first (external before internal, as in
    subtitle_checker), then the stream the server marks default."""
    streams = [s for s in source.get('MediaStreams') or []
               if isinstance(s, dict)]
    audios = [s for s in streams if s.get('Type') == 'Audio']
    # No server-marked default -> automatic (-1), so mpv's own
    # language preference still applies, as with hover play.
    audio = next((s for s in audios if _is_true(s.get('IsDefault'))),
                 None)
    subtitles = [s for s in streams if s.get('Type') == 'Subtitle']
    subtitle = None
    for pool in ([s for s in subtitles if _is_true(s.get('IsExternal'))],
                 [s for s in subtitles
                  if not _is_true(s.get('IsExternal'))]):
        matched = [s for s in pool if _subtitle_order(s)]
        if matched:
            subtitle = min(matched, key=_subtitle_order)
            break
    if subtitle is None:
        # Forced subtitles (foreign-dialogue) are meant to show.
        subtitle = next((s for s in subtitles
                         if _is_true(s.get('IsForced'))), None)
    if subtitle is None:
        subtitle = next((s for s in subtitles
                         if _is_true(s.get('IsDefault'))), None)
    return {'audio': _stream_index(audio) if audio else -1,
            'subtitle': _stream_index(subtitle) if subtitle else -1}


def _resolve_playing_source(sources, media_source_id, item_id,
                            main_path):
    """Mirror data_parser's version resolution so the cache
    check judges the source that will actually play: exact id,
    then unique ItemId, then unique path/basename match, then
    the version_prefer winner."""
    from utils.data_parser import (_clean_path_value, _path_basename,
                                   _paths_match,
                                   _safe_name_component)
    from utils.version_filter import paths_equal

    def unique(candidates):
        return candidates[0] if len(candidates) == 1 else None

    chosen = None
    if media_source_id:
        chosen = unique([
            source for source in sources
            if id_key(source.get('Id')) == id_key(media_source_id)])
        if chosen is None and len(sources) > 1:
            chosen = unique([
                source for source in sources
                if id_key(item_id) is not None
                and id_key(source.get('ItemId')) == id_key(item_id)])
            path = _clean_path_value(main_path)
            if chosen is None and path:
                chosen = unique([
                    source for source in sources
                    if paths_equal(source.get('Path'), path)]) \
                    or unique([
                        source for source in sources
                        if _paths_match(source.get('Path'), path)])
            if chosen is None and path:
                basename = _path_basename(path)
                chosen = unique([
                    source for source in sources
                    if _safe_name_component(source.get('Name'))
                    and _safe_name_component(source.get('Name'))
                    in basename])
    if chosen is None:
        preferred = _playback_defaults(
            {'MediaSources': sources}).get('preferred_source_id')
        chosen = unique([
            source for source in sources
            if id_key(source.get('Id')) == id_key(preferred)])
    return chosen.get('Id') if chosen else None


def _playback_defaults(item):
    """Detail-page preselection: the version_prefer winner (the same
    rule playback applies when no version is chosen) plus per-source
    audio/subtitle defaults, so the page opens already set to the
    user's configured preferences when they exist."""
    sources = [s for s in (item.get('MediaSources') or [])
               if isinstance(s, dict)] if isinstance(item, dict) else []
    preferred = None
    if sources:
        preferred = sources[0]
        if len(sources) > 1:
            try:
                candidate = version_prefer_emby(sources)
                if isinstance(candidate, dict) and candidate in sources:
                    preferred = candidate
            except Exception:
                pass
    return {
        'preferred_source_id': preferred.get('Id') if preferred else None,
        'source_defaults': {
            str(source.get('Id')): _source_defaults(source)
            for source in sources},
    }


def _items(data):
    if isinstance(data, dict) and isinstance(data.get('Items'), list):
        return data['Items']
    return []


def _valid_id(value):
    text = str(value or '')
    if not _ID_RE.match(text):
        raise LocalBrowserError('条目 id 不对')
    return text


def _clamp_int(value, low, high, fallback):
    if isinstance(value, bool):
        return fallback
    try:
        number = int(value)
    except (TypeError, ValueError):
        return fallback
    return max(low, min(high, number))


# ----------------------------------------------------------------------
# Request guard: the page holds a logged-in token, so only a browser on
# this machine may use it, and cross-site pages must not drive it.
# ----------------------------------------------------------------------

def _hostname_of(authority):
    text = (authority or '').strip().lower()
    if text.startswith('['):
        end = text.find(']')
        return text[1:end] if end > 0 else ''
    return text.rsplit(':', 1)[0] if text.count(':') == 1 else text


def _is_loopback_host(hostname):
    if hostname == 'localhost' or hostname.endswith('.localhost'):
        return True
    try:
        return ipaddress.ip_address(hostname).is_loopback
    except ValueError:
        return False


def is_local_request(client_ip, host_header, origin_header=None,
                     referer_header=None, sec_fetch_site=None):
    """Loopback client + loopback Host (anti DNS-rebinding).

    Origin/Referer, when the browser sends them, must also be
    loopback, and a cross-site fetch (Sec-Fetch-Site) is refused:
    another site the user visits must not drive this page or use it
    as an image proxy.  Same-origin navigation sends 'none' or
    'same-origin'.
    """
    try:
        if not ipaddress.ip_address(client_ip or '').is_loopback:
            return False
    except ValueError:
        return False
    if not _is_loopback_host(_hostname_of(host_header)):
        return False
    for header in (origin_header, referer_header):
        if header:
            host = urllib.parse.urlsplit(header).hostname or ''
            if not _is_loopback_host(host.lower()):
                return False
    if sec_fetch_site and sec_fetch_site.strip().lower() \
            not in ('same-origin', 'none'):
        return False
    return True


_store = None
_client = None
_singleton_lock = threading.Lock()
_config_mtimes = {}


def _reload_config_if_changed():
    """Pick up ini edits (cache days/cap) without a restart, without
    configs.update()'s proxy re-detection on every API call."""
    try:
        paths = [path for path in configs.path if os.path.exists(path)]
        mtimes = {path: os.path.getmtime(path) for path in paths}
    except Exception:
        return
    if mtimes == _config_mtimes:
        return
    _config_mtimes.update(mtimes)
    try:
        from configparser import ConfigParser
        raw = ConfigParser()
        raw.read(paths, encoding='utf-8-sig')
        if raw.sections():
            configs.raw = raw
    except Exception:
        pass


def _default_client():
    global _store, _client
    with _singleton_lock:
        if _client is None:
            _store = SessionStore()
            _client = EmbyClient(_store)
        return _client


def _send(handler, status, payload, content_type, extra_headers=()):
    handler.send_response(status)
    handler.send_header('Content-Type', content_type)
    handler.send_header('Content-Length', str(len(payload)))
    if not any(name.lower() == 'cache-control'
               for name, _ in extra_headers):
        handler.send_header('Cache-Control', 'no-store')
    handler.send_header('X-Content-Type-Options', 'nosniff')
    for name, value in extra_headers:
        handler.send_header(name, value)
    handler.end_headers()
    try:
        handler.wfile.write(payload)
    except (BrokenPipeError, ConnectionResetError):
        pass


def _send_json(handler, status, data):
    # ASCII-escaped JSON: lone surrogates in server data must not
    # crash the response encoding.
    _send(handler, status, json.dumps(data).encode('ascii'),
          'application/json; charset=utf-8')


def _state_with_cache(client, state=None):
    state = state if state is not None else client.store.public_state()
    return {**state, 'cache': client.cache_stats(),
            'resume_version': client._resume_version}


def notify_playback_finished():
    """Called by the player pipeline after progress is reported:
    refresh the local page's continue-watching row shortly after,
    even if the page itself has not been opened yet this run (the
    cache is what the next visit reads).  No saved server, no
    request."""
    try:
        if _client is None and not os.path.exists(
                os.path.join(configs.cwd, SESSION_FILENAME)):
            return
        _default_client().schedule_resume_refresh(delay=5)
    except Exception:
        pass


def handle_local_request(handler, method, play_callback, client=None):
    """Serve /local* ; returns True when the path was ours."""
    parsed = urllib.parse.urlsplit(handler.path)
    path = parsed.path.rstrip('/') or '/'
    if path != '/local' and not path.startswith('/local/'):
        return False
    client = client or _default_client()
    query = dict(urllib.parse.parse_qsl(parsed.query))
    try:
        if not is_local_request(handler.client_address[0],
                                handler.headers.get('Host'),
                                handler.headers.get('Origin'),
                                handler.headers.get('Referer'),
                                handler.headers.get('Sec-Fetch-Site')):
            raise LocalBrowserError('本地选片页只允许本机访问', 403)
        if path == '/local':
            if method != 'GET':
                raise LocalBrowserError('method not allowed', 405)
            _send(handler, 200, PAGE_HTML.encode(),
                  'text/html; charset=utf-8',
                  [('Content-Security-Policy',
                    "default-src 'none'; script-src 'unsafe-inline'; "
                    "style-src 'unsafe-inline'; img-src 'self' data:; "
                    "connect-src 'self'; base-uri 'none'; "
                    "form-action 'none'")])
            return True
        if path == '/local/img':
            if method != 'GET':
                raise LocalBrowserError('method not allowed', 405)
            payload, content_type = client.image(
                query.get('item'), query.get('type', 'Primary'),
                query.get('tag'), server=query.get('server'))
            _send(handler, 200, payload, content_type,
                  [('Cache-Control', 'private, max-age=86400')])
            return True
        if not path.startswith('/local/api/'):
            raise LocalBrowserError('not found', 404)
        _reload_config_if_changed()  # cache settings, no restart
        # A custom header forces a CORS preflight cross-origin, which
        # this server never answers for /local: other sites the user
        # visits cannot call the API or trigger playback.
        if handler.headers.get('X-Etlp-Local') != '1':
            raise LocalBrowserError('missing local header', 403)
        action = path[len('/local/api/'):]
        if method == 'GET':
            routes = {
                'state': lambda: _state_with_cache(client),
                'version': lambda: {
                    'resume_version': client._resume_version},
                'views': client.views,
                'resume': lambda: client.resume(query.get('limit', 24)),
                'latest': lambda: client.latest(query.get('parent_id'),
                                                query.get('limit', 24)),
                'items': lambda: client.items(
                    parent_id=query.get('parent_id'),
                    search=query.get('search'),
                    start=query.get('start', 0),
                    limit=query.get('limit', 60),
                    sort=query.get('sort', 'added')),
                'item': lambda: client.item(query.get('id')),
                'seasons': lambda: client.seasons(query.get('id')),
                'episodes': lambda: client.episodes(
                    query.get('series_id'), query.get('season_id')),
                'nextup': lambda: client.next_up(query.get('series_id')),
                'aggregate_search': lambda: client.aggregate_search(
                    query.get('term')),
                'favorites': client.favorites,
                'aggregate_favorites': client.aggregate_favorites,
            }
            if action not in routes:
                raise LocalBrowserError('not found', 404)
            _send_json(handler, 200, routes[action]())
            return True
        if method == 'POST':
            length = _clamp_int(handler.headers.get('Content-Length'),
                                0, 65536, 0)
            raw = handler.rfile.read(length) if length else b'{}'
            try:
                body = json.loads(raw.decode('utf-8'))
            except Exception:
                raise LocalBrowserError('请求不是 JSON') from None
            if not isinstance(body, dict):
                raise LocalBrowserError('请求格式不对')
            if action == 'login':
                result = _state_with_cache(client, client.login(
                    body.get('server'), body.get('username'),
                    body.get('password'), body.get('name')))
            elif action == 'logout':
                server = body.get('server') or client.store.active()[0]
                if server:
                    client.clear_cache('all', server=server)
                client.store.remove(server)
                result = _state_with_cache(client)
            elif action == 'cache_clear':
                result = client.clear_cache(
                    'all' if body.get('scope') == 'all' else 'api')
            elif action == 'switch':
                client.store.switch(body.get('server'))
                threading.Thread(target=client.refresh_resume,
                                 daemon=True).start()
                result = _state_with_cache(client)
            elif action == 'reorder':
                client.store.reorder(body.get('order'))
                result = _state_with_cache(client)
            elif action == 'edit':
                result = _state_with_cache(client, client.edit_server(
                    body.get('server') or client.store.active()[0],
                    body.get('name'), body.get('address'),
                    body.get('username'), body.get('password')))
            elif action == 'rename':
                client.store.rename(
                    body.get('server') or client.store.active()[0],
                    body.get('name'))
                result = _state_with_cache(client)
            elif action == 'aggregate_select':
                client.store.set_aggregate_servers(body.get('servers'))
                result = _state_with_cache(client)
            elif action == 'mark_played':
                result = client.mark_played(body.get('item_id'),
                                            body.get('played'))
                threading.Thread(target=client.refresh_resume,
                                 daemon=True).start()
            elif action == 'mark_favorite':
                result = client.mark_favorite(body.get('item_id'),
                                              body.get('favorite'))
            elif action == 'play':
                payload = client.build_play_payload(
                    body.get('item_id'),
                    media_source_id=body.get('media_source_id'),
                    start_ticks=body.get('start_ticks'),
                    audio_stream_index=body.get('audio_stream_index'),
                    subtitle_stream_index=body.get(
                        'subtitle_stream_index'))
                client.invalidate_after_play()
                try:
                    play_callback(payload)
                except LocalBrowserError:
                    raise
                except Exception as e:
                    logger.error(
                        f'local browser play failed: {type(e).__name__}: {e}')
                    raise LocalBrowserError(
                        '播放启动失败，看本地日志', 500) from None
                result = {'ok': True}
            else:
                raise LocalBrowserError('not found', 404)
            _send_json(handler, 200, result)
            return True
        raise LocalBrowserError('method not allowed', 405)
    except LocalBrowserError as e:
        _send_json(handler, e.status, {'error': str(e)})
        return True
    except Exception as e:  # never leak a stack to the page
        logger.error(f'local browser error: {type(e).__name__}: {e}')
        _send_json(handler, 500, {'error': '本地服务内部错误，看日志'})
        return True


PAGE_HTML = r'''
<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>embyToLocalPlayer</title>
<link rel="icon" type="image/png" href="data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAABAAAAAQCAYAAAAf8/9hAAACTklEQVR42lWTS29bRwyFP3LmXsl2IQdumtoF0jReuMgiiy666qK/vP+hAdIgQR6FESRpFMmq7tV9zoNdXMlxByAGBOccDg9JqesaAFVFRAwMdQUAliNgiBaYGViebhAzI+eMB/ZAOID73Q3b5TtIPd4r5dGC47Of0OIEIWMHFhFREWEyUPUM3Y53f/5B8+Ev6FfMZWAe1nTLF5ADML094FRETETAwPmC1ce3DNWSuoscnRwzmznaIeHjjtCuEXUcjoiYisjBw8xoqjWSjM/Xn7i52bJebbl+8QaykcbmLnjS7q4DxtB3DDHx+McH2DigYlw9uaQdIyKA2f9I/C2TCDEEqs0XMkqFcDRGtB+JUlDOZlgaMMuA3JLolNhwRcny/UuGZrOv02FaYOJRdah6xt2K0C73cTsQGKKOvq359PdzhmHEFQWiOmUSxYypve2OZvkKy+E2t05Bx+bzNX2zBRRVR546vVcGTAD11OuPxHaNiE5zIyKkGGi2X+i7jhBGUoqkFMlm5DzZJJ5Sb1akfoN9LQFyzrS7LSIO5wvGvieMI3EMxBhJMZBTBPWgJWNf7/8laM4Z5wuOF99x9cvvXDy6omsbcjb6vmXoWkJINNWW+Tffcv7zb2Q5RtRhZnhAcor26MmvlLM5OM+H18+oVv9wdvGYtg1U69c8vLxktvie08UPWBrJMQCIz2aIGWaZPiVOTu9zev+c1G05v3xK/e+Gtr9hcXZBeXSPHIfDRmJmSFVVdyZxWrSxb3FO8eWcnBM5jBRlifoZe83kQPAfol5gsci24vsAAAAASUVORK5CYII=">
<style>
  :root { color-scheme: dark; --bg:#14161a; --panel:#1d2026; --line:#2c3038;
          --text:#e8eaed; --muted:#9aa0a6; --accent:#52b54b; }
  * { box-sizing: border-box; }
  body { margin:0; background:var(--bg); color:var(--text);
         font-family: system-ui, "Microsoft YaHei", sans-serif; }
  header { display:grid; grid-template-columns:1fr auto 1fr; gap:8px;
           align-items:center; padding:10px 16px; background:var(--panel);
           border-bottom:1px solid var(--line); position:sticky; top:0; z-index:5; }
  .header-left { display:flex; gap:8px; align-items:center;
                 justify-self:start; position:relative; }
  .header-search { display:flex; gap:8px; align-items:center;
                   justify-self:center; }
  #settingsBtn { padding:5px 8px; line-height:0; }
  #settingsBtn svg { width:18px; height:18px; fill:var(--muted); }
  #settingsBtn:hover svg { fill:var(--text); }
  .header-right { display:flex; gap:8px; align-items:center;
                  justify-self:end; }
  .heart-btn { padding:5px 8px; line-height:0; }
  .heart-btn svg { width:18px; height:18px; fill:var(--muted); }
  .heart-btn:hover svg { fill:var(--text); }
  #ctxMenu { position:fixed; z-index:30; min-width:150px;
    background:var(--panel); border:1px solid var(--line);
    border-radius:10px; padding:6px;
    box-shadow:0 10px 28px rgba(0,0,0,.45);
    display:flex; flex-direction:column; }
  #ctxMenu button { text-align:left; border:none;
    background:transparent; padding:9px 10px; border-radius:6px; }
  #ctxMenu button:hover { background:#2a2f37; }
  #settingsMenu { position:absolute; top:calc(100% + 8px); left:0;
    min-width:190px; background:var(--panel);
    border:1px solid var(--line); border-radius:10px; padding:6px;
    box-shadow:0 10px 28px rgba(0,0,0,.45); z-index:10;
    display:flex; flex-direction:column; }
  #settingsMenu button { text-align:left; border:none;
    background:transparent; padding:9px 10px; border-radius:6px; }
  #settingsMenu button:hover { background:#262a31; }
  select, input, button { background:#262a31; color:var(--text);
    border:1px solid var(--line); border-radius:6px; padding:6px 10px;
    font-size:14px; }
  button { cursor:pointer; }
  button:hover { border-color:var(--accent); }
  button.primary { background:var(--accent); color:#fff; border-color:var(--accent); }
  main { padding:16px; max-width:1400px; margin:0 auto; }
  .row-title { font-size:17px; font-weight:600; margin:22px 0 10px; }
  .grid { display:grid; gap:14px;
          grid-template-columns:repeat(auto-fill,minmax(150px,1fr)); }
  .card { cursor:pointer; }
  .card .poster { position:relative; aspect-ratio:2/3; background:#262a31;
    border-radius:8px; overflow:hidden; }
  .card img { width:100%; height:100%; object-fit:cover; display:block; }
  /* Hover states, matching Emby: plain poster at rest; hovering the
     poster lays a translucent gray shade over it and shows a gray
     play button; hovering the button itself turns it green while
     the shade stays. */
  .card .poster::after { content:""; position:absolute; inset:0;
    background:rgba(32,36,42,.55); opacity:0; pointer-events:none;
    transition:opacity .15s ease; }
  .card .poster:hover::after, .card:focus-within .poster::after {
    opacity:1; }
  .card .play-overlay { position:absolute; top:50%; left:50%; z-index:1;
    transform:translate(-50%,-50%); width:56px; height:56px;
    border-radius:50%; border:none; padding:0; cursor:pointer;
    background:rgba(58,63,72,.72); opacity:0;
    transition:opacity .15s ease, background .15s ease; display:flex;
    align-items:center; justify-content:center; }
  .card .play-overlay::after { content:""; margin-left:4px;
    border-style:solid; border-width:11px 0 11px 18px;
    border-color:transparent transparent transparent #fff; }
  .card .poster:hover .play-overlay,
  .card:focus-within .play-overlay { opacity:1; }
  .card .play-overlay:hover { background:var(--accent); }
  @media (hover:none) {
    .card .play-overlay { opacity:.9; }
    .card .poster::after { display:none; }
  }
  @media (max-width:720px) {
    header { grid-template-columns:1fr; }
    .header-left { flex-wrap:wrap; }
    .header-left input { flex:1; min-width:0; }
    .header-search { justify-self:stretch; }
    .header-search input { flex:1; min-width:0; }
  }
  .card .noimg { display:flex; align-items:center; justify-content:center;
    height:100%; color:var(--muted); padding:8px; text-align:center; }
  .server-badge { position:absolute; top:6px; left:6px; z-index:2;
    background:rgba(20,22,26,.78); color:#fff; font-size:11px;
    padding:2px 7px; border-radius:20px; max-width:calc(100% - 12px);
    overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
  .card .name { margin-top:6px; font-size:14px; line-height:1.35;
    display:-webkit-box; -webkit-line-clamp:2; -webkit-box-orient:vertical;
    overflow:hidden; }
  .card .sub { color:var(--muted); font-size:12px; margin-top:2px; }
  .progress { position:absolute; z-index:1; left:0; right:0; bottom:0; height:4px;
    background:rgba(255,255,255,.25); }
  .progress > div { height:100%; background:var(--accent); }
  .tabs { display:flex; flex-wrap:wrap; gap:8px; margin:4px 0 6px; }
  .tabs button.active { background:var(--accent); color:#fff;
    border-color:var(--accent); }
  .panel { max-width:420px; margin:40px auto; background:var(--panel);
    border:1px solid var(--line); border-radius:10px; padding:20px; }
  .panel h2 { margin:0 0 14px; font-size:18px; }
  .panel label { display:block; margin:12px 0 4px; color:var(--muted);
    font-size:13px; }
  .panel input { width:100%; }
  .panel input[type="checkbox"] { width:auto; flex:none; }
  #aggregatePanel { max-width:560px; }
  .agg-row { display:flex; gap:10px; align-items:center;
    padding:8px 0; margin:0; cursor:pointer; color:var(--text);
    font-size:14px; }
  /* Same width:100% panel rule would stretch the sort rows'
     up/down buttons across the row. */
  #sortList button { width:auto; margin-top:0; flex:none; }
  .agg-row .agg-name { flex:1; min-width:0; overflow:hidden;
    text-overflow:ellipsis; white-space:nowrap; }
  .panel button { width:100%; margin-top:18px; padding:9px; }
  .saved { margin-top:18px; border-top:1px solid var(--line); padding-top:12px; }
  .saved div { display:flex; justify-content:space-between; align-items:center;
    gap:12px; padding:6px 0; font-size:14px; }
  .saved span { white-space:nowrap; overflow:hidden;
    text-overflow:ellipsis; min-width:0; }
  .saved button { width:auto; margin-top:0; padding:6px 18px; flex:none; }
  .detail { display:flex; gap:20px; flex-wrap:wrap; }
  .detail .poster { width:220px; aspect-ratio:2/3; border-radius:10px;
    overflow:hidden; background:#262a31; flex:none; }
  .detail .poster img { width:100%; height:100%; object-fit:cover; }
  .detail .info { flex:1; min-width:280px; }
  .detail h2 { margin:0 0 8px; }
  .detail .meta { color:var(--muted); margin-bottom:12px; }
  .detail .overview { line-height:1.7; white-space:pre-wrap; }
  .actions { display:flex; gap:10px; flex-wrap:wrap; margin:16px 0;
    align-items:center; }
  .episodes { display:flex; flex-direction:column; gap:6px; margin-top:10px; }
  .episode { display:flex; gap:12px; align-items:center; padding:8px 10px;
    background:var(--panel); border:1px solid var(--line); border-radius:8px;
    cursor:pointer; }
  .episode:hover { border-color:var(--accent); }
  .episode img { width:120px; aspect-ratio:16/9; object-fit:cover;
    border-radius:6px; background:#262a31; flex:none; }
  .episode .sub { color:var(--muted); font-size:12px; margin-top:2px; }
  .muted { color:var(--muted); }
  #toast { position:fixed; left:50%; bottom:28px; transform:translateX(-50%);
    background:#33373f; color:#fff; padding:10px 18px; border-radius:8px;
    display:none; z-index:20; max-width:90vw; }
  .hidden { display:none !important; }
</style>
</head>
<body>
<header>
  <div class="header-left">
    <select id="serverSelect" class="hidden"></select>
    <button id="settingsBtn" class="hidden" title="设置"
      aria-label="设置"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M19.14 12.94c.04-.3.06-.61.06-.94s-.02-.64-.07-.94l2.03-1.58c.18-.14.23-.41.12-.61l-1.92-3.32c-.12-.22-.37-.29-.59-.22l-2.39.96c-.5-.38-1.03-.7-1.62-.94L14.4 2.81c-.04-.24-.24-.41-.48-.41h-3.84c-.24 0-.43.17-.47.41l-.36 2.54c-.59.24-1.13.57-1.62.94l-2.39-.96c-.22-.08-.47 0-.59.22L2.74 8.87C2.62 9.082.66 9.34 2.86 9.48l2.03 1.58c-.05.3-.09.63-.09.94s.02.64.07.94l-2.03 1.58c-.18.14-.23.41-.12.61l1.92 3.32c.12.22.37.29.59.22l2.39-.96c.5.38 1.03.7 1.62.94l.36 2.54c.05.24.24.41.48.41h3.84c.24 0 .44-.17.47-.41l.36-2.54c.59-.24 1.13-.56 1.62-.94l2.39.96c.22.08.47 0.59-.22l1.92-3.32c.12-.22.07-.47-.12-.61l-2.01-1.58zM12 15.6c-1.98 0-3.6-1.62-3.6-3.6s1.62-3.6 3.6-3.6 3.6 1.62 3.6 3.6-1.62 3.6-3.6 3.6z"/></svg></button>
    <div id="settingsMenu" class="hidden">
      <button id="editServerBtn">编辑当前服务器</button>
      <button id="sortServersBtn">服务器排序</button>
      <button id="aggregateSelectBtn">聚合搜索选择</button>
      <button id="addServerBtn">添加服务器</button>
      <button id="removeServerBtn">删除当前服务器</button>
      <button id="refreshBtn"
        title="清掉浏览数据缓存，重新从服务器拉取（图片缓存保留）">刷新数据</button>
      <button id="clearCacheBtn"
        title="清掉所有服务器的全部缓存，包括图片">清除缓存</button>
    </div>
    <input id="aggregateInput" class="hidden" size="16"
      placeholder="聚合搜索"
      title="在勾选的服务器里一起搜索（设置里选服务器）">
  </div>
  <div class="header-search">
    <input id="searchInput" class="hidden" placeholder="搜索片名" size="30">
  </div>
  <div class="header-right">
    <button id="favBtn" class="heart-btn hidden" title="我的收藏"
      aria-label="我的收藏"><svg viewBox="0 0 24 24"
      aria-hidden="true"><path d="M12 21.35l-1.45-1.32C5.4 15.36 2 12.28 2 8.5 2 5.42 4.42 3 7.5 3c1.74 0 3.41.81 4.5 2.09C13.09 3.81 14.76 3 16.5 3 19.58 3 22 5.42 22 8.5c0 3.78-3.4 6.86-8.55 11.54L12 21.35z"/></svg></button>
    <button id="aggFavBtn" class="heart-btn hidden" title="聚合收藏"
      aria-label="聚合收藏"><svg viewBox="0 0 24 24"
      aria-hidden="true"><path d="M12 21.35l-1.45-1.32C5.4 15.36 2 12.28 2 8.5 2 5.42 4.42 3 7.5 3c1.74 0 3.41.81 4.5 2.09C13.09 3.81 14.76 3 16.5 3 19.58 3 22 5.42 22 8.5c0 3.78-3.4 6.86-8.55 11.54L12 21.35z"
      transform="translate(-3.5 -3) scale(.72)"/><path d="M12 21.35l-1.45-1.32C5.4 15.36 2 12.28 2 8.5 2 5.42 4.42 3 7.5 3c1.74 0 3.41.81 4.5 2.09C13.09 3.81 14.76 3 16.5 3 19.58 3 22 5.42 22 8.5c0 3.78-3.4 6.86-8.55 11.54L12 21.35z"
      transform="translate(7 1) scale(.6)" opacity=".75"/><path
      d="M12 21.35l-1.45-1.32C5.4 15.36 2 12.28 2 8.5 2 5.42 4.42 3 7.5 3c1.74 0 3.41.81 4.5 2.09C13.09 3.81 14.76 3 16.5 3 19.58 3 22 5.42 22 8.5c0 3.78-3.4 6.86-8.55 11.54L12 21.35z" transform="translate(6.5 8.5) scale(.62)"
      opacity=".55"/></svg></button>
  </div>
</header>
<div id="ctxMenu" class="hidden">
  <button id="ctxPlay">开始播放</button>
  <button id="ctxPlayed">标记为已看</button>
  <button id="ctxFav">收藏</button>
</div>
<main>
  <section id="loginPanel" class="panel hidden">
    <h2>登录 Emby 服务器</h2>
    <label>服务器名称（可选，自己好认的名字）</label>
    <input id="loginName" placeholder="例如：家里 / 朋友的">
    <label>服务器地址</label>
    <input id="loginServer" placeholder="https://example.com:8096">
    <label>用户名</label>
    <input id="loginUser" autocomplete="username">
    <label>密码</label>
    <input id="loginPass" type="password" autocomplete="current-password">
    <p id="httpWarn" class="hidden" style="color:#e0a030;font-size:13px">
      注意：这是 http 地址，密码会明文传输到服务器（局域网内通常可接受）。</p>
    <button id="loginBtn" class="primary">登录</button>
    <button id="cancelAddBtn" class="hidden">返回首页</button>
    <div id="savedServers" class="saved hidden"></div>
    <p class="muted" style="font-size:12px;line-height:1.6">
      浏览器只连接本机页面；登录、浏览、图片和播放请求都由
      embyToLocalPlayer 本地程序发出，服务器看不到浏览器。
      用户名、密码和 token 保存在本机，token 过期会自动重新登录。
      浏览数据和图片会缓存在安装目录的 cache 文件夹里，重复打开
      不再请求服务器；服务器有新内容时在左上角设置里点“刷新数据”。</p>
  </section>
  <section id="editPanel" class="panel hidden">
    <h2>编辑当前服务器</h2>
    <label>服务器名称</label>
    <input id="editName">
    <label>服务器地址</label>
    <input id="editServer">
    <label>用户名</label>
    <input id="editUser" autocomplete="username">
    <label>密码（留空表示不修改）</label>
    <input id="editPass" type="password" autocomplete="current-password">
    <button id="editSaveBtn" class="primary">保存</button>
    <button id="editCancelBtn">返回首页</button>
  </section>
  <section id="sortPanel" class="panel hidden">
    <h2>服务器排序</h2>
    <p class="muted" style="font-size:13px">用上移/下移调整顺序，
      保存后服务器下拉框按这个顺序显示。</p>
    <div id="sortList"></div>
    <button id="sortSaveBtn" class="primary">保存</button>
    <button id="sortCancelBtn">返回首页</button>
  </section>
  <section id="aggregatePanel" class="panel hidden">
    <h2>聚合搜索选择</h2>
    <p class="muted" style="font-size:13px">勾选参与聚合搜索的服务器，
      页眉的聚合搜索框会同时搜这些服务器。</p>
    <div id="aggregateList"></div>
    <button id="aggregateSaveBtn" class="primary">保存</button>
    <button id="aggregateCancelBtn">返回首页</button>
  </section>
  <section id="browse" class="hidden">
    <div class="tabs" id="viewTabs"></div>
    <div id="content"></div>
  </section>
</main>
<div id="toast"></div>
<script>
"use strict";
const $ = id => document.getElementById(id);
const esc = s => String(s ?? "").replace(/[&<>"']/g,
  c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
let state = null;
let currentView = null;      // null = 首页, otherwise library id
let listStart = 0, listTotal = 0, listParent = null, listSearch = null;
let listSort = "added";
let renderSeq = 0;           // drops out-of-order async renders
let currentDetailId = null;
let currentPage = "home";  // home|list|detail|favorites|aggregate|aggregate-favorites|panel
function pushHistory(navState) {
  // Tag with the current server: after switching/removing/editing a
  // server, Back must not replay another server's item ids.
  navState.server = state ? state.server : null;
  try { history.pushState(navState, ""); } catch (e) { /* file:// */ }
}
function pushPanelHistory(kind) {
  // A home state under every settings panel: Back from a panel
  // always lands on the active server's home, never on the
  // previous panel or page.
  pushHistory({kind: "home"});
  pushHistory({kind});
}
let lastPlayAt = 0, lastPlayId = null;

function toast(msg) {
  const t = $("toast"); t.textContent = msg; t.style.display = "block";
  clearTimeout(t._timer);
  t._timer = setTimeout(() => t.style.display = "none", 3200);
}

async function api(path, options = {}) {
  const res = await fetch("/local/api/" + path, {
    method: options.method || "GET",
    headers: {"X-Etlp-Local": "1", "Content-Type": "application/json"},
    body: options.body ? JSON.stringify(options.body) : undefined,
  });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) {
    const err = new Error(data.error || ("请求失败 HTTP " + res.status));
    err.status = res.status;
    if (res.status === 401 && !path.startsWith("login")) {
      $("browse").classList.add("hidden");
      $("loginPanel").classList.remove("hidden");
    }
    throw err;
  }
  return data;
}

function imgUrl(item, type = "Primary") {
  let tag = item.ImageTags && item.ImageTags[type];
  if (!tag && type === "Thumb") tag = item.ThumbImageTag;
  if (!tag && type === "Backdrop")
    tag = item.BackdropImageTags && item.BackdropImageTags[0];
  if (!tag) return null;
  let url = "/local/img?item=" + encodeURIComponent(item.Id) +
         "&type=" + type + "&tag=" + encodeURIComponent(tag);
  if (item._server && (!state || item._server !== state.server))
    url += "&server=" + encodeURIComponent(item._server);
  return url;
}

function subText(item) {
  const parts = [];
  if (item.Type === "Episode") {
    if (item.SeriesName) parts.push(item.SeriesName);
    if (item.ParentIndexNumber != null && item.IndexNumber != null)
      parts.push("S" + item.ParentIndexNumber + "E" + item.IndexNumber);
  }
  if (item.ProductionYear) parts.push(item.ProductionYear);
  const rating = Number(item.CommunityRating);
  if (Number.isFinite(rating) && rating > 0)
    parts.push("★ " + rating.toFixed(1));
  return parts.join(" · ");
}

function cardHtml(item) {
  const url = imgUrl(item) || imgUrl(item, "Thumb");
  const ud = item.UserData || {};
  let progress = "";
  if (ud.PlaybackPositionTicks && item.RunTimeTicks) {
    const pct = Math.min(100, ud.PlaybackPositionTicks / item.RunTimeTicks * 100);
    progress = `<div class="progress"><div style="width:${pct}%"></div></div>`;
  }
  const badge = item._server_name
    ? `<div class="server-badge">${esc(item._server_name)}</div>` : "";
  return `<div class="card" data-id="${esc(item.Id)}" data-type="${esc(item.Type)}"
      data-server="${esc(item._server || "")}"
      data-played="${ud.Played ? "1" : ""}"
      data-series="${esc(item.SeriesId || "")}"
      data-fav="${ud.IsFavorite ? "1" : ""}">
    <div class="poster">${url
      ? `<img loading="lazy" src="${esc(url)}" alt="">`
      : `<div class="noimg">${esc(item.Name || "")}</div>`}${progress}${badge}
      <button class="play-overlay" title="直接播放"
        aria-label="直接播放"></button></div>
    <div class="name">${esc(item.Name || "")}</div>
    <div class="sub">${esc(subText(item))}</div></div>`;
}

function bindCards(root) {
  root.querySelectorAll(".card").forEach(el => {
    if (el._bound) return;
    el._bound = true;
    // Poster (outside the button) opens the detail page; the
    // centred play button plays straight away, like Emby.
    el.addEventListener("click", async () => {
      if (await ensureServer(el.dataset.server))
        openItem(el.dataset.id, el.dataset.type);
    });
    const btn = el.querySelector(".play-overlay");
    if (btn) btn.addEventListener("click", async e => {
      e.stopPropagation();
      if (await ensureServer(el.dataset.server))
        playCard(el.dataset.id, el.dataset.type);
    });
  });
}

async function ensureServer(server) {
  // Aggregate results may belong to another server: detail/play
  // APIs act on the active server, so switch first (the header
  // selector follows).  Returns false when the switch failed.
  if (!server || (state && server === state.server)) return true;
  try {
    state = await api("switch", {method: "POST", body: {server}});
    renderState();
    await refreshTabs();
    return true;
  } catch (e) { toast(e.message); return false; }
}

async function playCard(id, type) {
  if (type !== "Series") { play(id); return; }
  // A series has nothing to play itself: play its next-up episode,
  // falling back to the detail page when there is none.
  try {
    const {items} = await api("nextup?series_id=" + encodeURIComponent(id));
    if (items && items.length) play(items[0].Id);
    else { toast("没有下一集，进详情页看看"); openItem(id, type); }
  } catch (e) { toast(e.message); }
}

let ctxCard = null;
function hideCtxMenu() { $("ctxMenu").classList.add("hidden"); }
document.addEventListener("contextmenu", e => {
  // No browser menu on the page (inputs keep theirs for paste);
  // posters get ours.
  if (e.target.closest &&
      e.target.closest("input, textarea, select")) return;
  e.preventDefault();
  const card = e.target.closest ? e.target.closest(".card") : null;
  if (!card) { hideCtxMenu(); return; }
  ctxCard = card;
  $("ctxPlayed").textContent =
    card.dataset.played ? "标记为未看" : "标记为已看";
  $("ctxFav").textContent = card.dataset.type === "Episode"
    ? (card.dataset.fav ? "取消收藏剧集" : "收藏剧集")
    : (card.dataset.fav ? "取消收藏" : "收藏");
  if (card.dataset.type === "Episode" && card.dataset.series &&
      (!card.dataset.server || card.dataset.server === state.server)) {
    api("item?id=" + encodeURIComponent(card.dataset.series))
      .then(data => {
        card.dataset.fav =
          (data.item.UserData || {}).IsFavorite ? "1" : "";
        if (ctxCard === card)
          $("ctxFav").textContent =
            card.dataset.fav ? "取消收藏剧集" : "收藏剧集";
      }).catch(() => {});
  }
  const menu = $("ctxMenu");
  menu.classList.remove("hidden");
  menu.style.left = Math.min(e.clientX,
    innerWidth - menu.offsetWidth - 8) + "px";
  menu.style.top = Math.min(e.clientY,
    innerHeight - menu.offsetHeight - 8) + "px";
});
document.addEventListener("click", e => {
  if (!e.target.closest || !e.target.closest("#ctxMenu"))
    hideCtxMenu();
});
addEventListener("scroll", hideCtxMenu, true);
document.addEventListener("keydown", e => {
  if (e.key === "Escape") hideCtxMenu();
});
$("ctxPlay").addEventListener("click", async () => {
  hideCtxMenu();
  if (ctxCard && await ensureServer(ctxCard.dataset.server))
    playCard(ctxCard.dataset.id, ctxCard.dataset.type);
});
$("ctxPlayed").addEventListener("click", async () => {
  hideCtxMenu();
  if (!ctxCard || !await ensureServer(ctxCard.dataset.server)) return;
  const played = !ctxCard.dataset.played;
  try {
    await api("mark_played", {method: "POST", body: {
      item_id: ctxCard.dataset.id, played}});
    ctxCard.dataset.played = played ? "1" : "";
    toast(played ? "已标记为已看" : "已标记为未看");
  } catch (e) { toast(e.message); }
});
$("ctxFav").addEventListener("click", async () => {
  hideCtxMenu();
  if (!ctxCard || !await ensureServer(ctxCard.dataset.server)) return;
  const favorite = !ctxCard.dataset.fav;
  // Episodes favorite their whole series, never the episode.
  const targetId = ctxCard.dataset.type === "Episode" &&
    ctxCard.dataset.series ? ctxCard.dataset.series
    : ctxCard.dataset.id;
  try {
    await api("mark_favorite", {method: "POST", body: {
      item_id: targetId, favorite}});
    ctxCard.dataset.fav = favorite ? "1" : "";
    toast(favorite ? "已收藏" : "已取消收藏");
    if (!favorite) hideUnfavoritedCard(ctxCard);
  } catch (e) { toast(e.message); }
});

function hideUnfavoritedCard(card) {
  // On a favorites page, drop the card locally instead of
  // refetching the whole list (aggregate especially).
  const title = document.querySelector("#content .row-title");
  if (!title || !/^(我的收藏|聚合收藏)/.test(title.textContent))
    return;
  const grid = card.closest(".grid");
  if (!grid) return;
  card.remove();
  const left = grid.querySelectorAll(".card").length;
  const groupTitle = grid.previousElementSibling;
  if (groupTitle && groupTitle.classList.contains("row-title")) {
    const span = groupTitle.querySelector("span");
    if (span) span.textContent = " · " + left + " 个收藏";
  }
  if (!left) {
    const empty = document.createElement("p");
    empty.className = "muted";
    empty.textContent = "没有收藏";
    grid.replaceWith(empty);
  }
}
function showBrowse() {
  hidePanels();
  $("browse").classList.remove("hidden");
  currentDetailId = null;
}
async function renderFavorites() {
  showBrowse();
  currentPage = "favorites";
  const seq = ++renderSeq;
  $("content").innerHTML =
    `<div class="row-title">我的收藏</div><p class="muted">正在加载…</p>`;
  const data = await api("favorites");
  if (seq !== renderSeq) return;
  $("content").innerHTML =
    `<div class="row-title">我的收藏${data.total > data.items.length
      ? `<span class="muted" style="font-size:12px"> 显示 ${
        data.items.length} / 共 ${data.total} 个</span>` : ""}</div>` +
    (data.items.length
      ? `<div class="grid">${data.items.map(cardHtml).join("")}</div>`
      : `<p class="muted">还没有收藏，在海报上右键收藏</p>`);
  bindCards($("content"));
  window.scrollTo(0, 0);
}
async function renderAggregateFavorites() {
  showBrowse();
  currentPage = "aggregate-favorites";
  const seq = ++renderSeq;
  $("content").innerHTML =
    `<div class="row-title">聚合收藏</div><p class="muted">正在加载…</p>`;
  const data = await api("aggregate_favorites");
  if (seq !== renderSeq) return;
  let html = `<div class="row-title">聚合收藏</div>`;
  for (const group of data.groups) {
    html += `<div class="row-title" style="font-size:15px">${
      esc(group.name)}<span class="muted" style="font-size:12px">
      ${group.error ? "" : " · " + (group.total > group.items.length
        ? "显示 " + group.items.length + " / 共 " + group.total + " 个收藏"
        : group.items.length + " 个收藏")}</span></div>`;
    if (group.error)
      html += `<p class="muted">加载失败：${esc(group.error)}</p>`;
    else if (!group.items.length)
      html += `<p class="muted">没有收藏</p>`;
    else
      html += `<div class="grid">${group.items.map(cardHtml).join("")}</div>`;
  }
  $("content").innerHTML = html;
  bindCards($("content"));
  window.scrollTo(0, 0);
}
$("favBtn").addEventListener("click", () => {
  pushHistory({kind: "favorites"});
  renderFavorites().catch(e => toast(e.message));
});
$("aggFavBtn").addEventListener("click", () => {
  pushHistory({kind: "aggregate-favorites"});
  renderAggregateFavorites().catch(e => toast(e.message));
});

async function play(itemId, mediaSourceId, startTicks,
                    audioIndex, subtitleIndex) {
  const now = Date.now();
  if (itemId === lastPlayId && now - lastPlayAt < 3000) return;
  lastPlayId = itemId; lastPlayAt = now;
  toast("正在启动 mpv…");
  try {
    await api("play", {method: "POST", body: {
      item_id: itemId,
      media_source_id: mediaSourceId || null,
      start_ticks: startTicks === undefined ? null : startTicks,
      audio_stream_index: audioIndex === undefined ? null : audioIndex,
      subtitle_stream_index:
        subtitleIndex === undefined ? null : subtitleIndex,
    }});
    toast("已交给 mpv 播放");
  } catch (e) { toast(e.message); }
}

async function openItem(id, type, pushNav = true) {
  if (pushNav) pushHistory({kind: "detail", id});
  const seq = ++renderSeq;
  try {
    const data = await api("item?id=" + encodeURIComponent(id));
    if (seq !== renderSeq) return;
    renderDetail(data.item, data);
  } catch (e) { toast(e.message); }
}

function versionLabel(src) {
  const parts = [src.Name || src.Path || src.Id];
  const video = (src.MediaStreams || []).find(x => x.Type === "Video");
  if (video && video.Height) parts.push(video.Height + "p");
  if (src.Container) parts.push(String(src.Container).toUpperCase());
  if (src.Size) parts.push((src.Size / 1073741824).toFixed(1) + " GB");
  return parts.join(" · ");
}

function streamLabel(stream) {
  const parts = [stream.DisplayTitle || stream.Title ||
                 stream.Language || ""];
  if (stream.Type === "Audio" && stream.Codec)
    parts.push(stream.Codec.toUpperCase());
  if (stream.Type === "Subtitle")
    parts.push(stream.IsExternal ? "外挂" : "内封");
  return parts.filter(Boolean).join(" · ") ||
    ("轨道 " + stream.Index);
}

function renderDetail(item, defaults = {}) {
  const url = imgUrl(item, "Primary");
  const sources = item.MediaSources || [];
  const ud = item.UserData || {};
  const resumeMin = ud.PlaybackPositionTicks
    ? Math.floor(ud.PlaybackPositionTicks / 600000000) : 0;
  const isSeries = item.Type === "Series";
  const markBtn = `<button id="markPlayedBtn">${
    ud.Played ? "标记为未看" : "标记为已看"}</button>
    <button id="favDetailBtn">${
    item.Type === "Episode" ? "收藏剧集"
    : ud.IsFavorite ? "取消收藏" : "收藏"}</button>`;
  const playButtons = isSeries ? markBtn :
    `<button class="primary" id="playBtn">${resumeMin
        ? "继续播放（" + resumeMin + " 分钟处）" : "播放"}</button>
     ${resumeMin ? '<button id="playFromStartBtn">从头播放</button>' : ""}
     ${markBtn}`;
  const pickers = isSeries || !sources.length ? "" : `
    <div class="actions">
      <label class="muted">视频版本</label>
      <select id="versionSelect" ${sources.length < 2 ? "disabled" : ""}>${
        sources.map(src =>
        `<option value="${esc(src.Id)}">${esc(versionLabel(src))}</option>`
        ).join("")}</select>
      <label class="muted">音频</label>
      <select id="audioSelect"></select>
      <label class="muted">字幕</label>
      <select id="subtitleSelect"></select>
    </div>`;
  $("content").innerHTML = `
    <button id="backBtn">← 返回</button>
    <div class="detail" style="margin-top:14px">
      <div class="poster">${url ? `<img src="${esc(url)}" alt="">` : ""}</div>
      <div class="info">
        <h2>${esc(item.Name || "")}</h2>
        <div class="meta">${esc(subText(item))}${
          item.Genres && item.Genres.length
            ? " · " + esc(item.Genres.join(" / ")) : ""}</div>
        <div class="actions">${playButtons}</div>
        ${pickers}
        ${pickers ? '<div class="muted" style="font-size:12px">' +
          '版本/轨道信息来自本地缓存，与服务器不一致时在设置里点“刷新数据”</div>' : ""}
        <div class="overview">${esc(item.Overview || "")}</div>
      </div>
    </div>
    <div id="seriesArea"></div>`;
  currentDetailId = item.Id;
  currentPage = "detail";
  $("backBtn").addEventListener("click", () => history.back());
  if (!isSeries && sources.length) {
    const versionSel = $("versionSelect");
    // Preselect the configured preference (version_prefer winner);
    // audio/subtitle defaults follow the chosen version.
    if (defaults.preferred_source_id != null)
      versionSel.value = String(defaults.preferred_source_id);
    const fillStreams = () => {
      const src = sources.find(
        x => String(x.Id) === versionSel.value) || sources[0];
      const streams = src.MediaStreams || [];
      const def = (defaults.source_defaults || {})[String(src.Id)] || {};
      const audios = streams.filter(x => x.Type === "Audio");
      $("audioSelect").innerHTML =
        '<option value="-1">自动</option>' + audios.map(x =>
          `<option value="${x.Index}">${esc(streamLabel(x))}</option>`
        ).join("");
      $("audioSelect").value =
        String(def.audio != null && def.audio >= 0 ? def.audio : -1);
      const subs = streams.filter(x => x.Type === "Subtitle");
      $("subtitleSelect").innerHTML =
        '<option value="-1">自动</option>' +
        '<option value="-2">无字幕</option>' + subs.map(x =>
          `<option value="${x.Index}">${esc(streamLabel(x))}</option>`
        ).join("");
      $("subtitleSelect").value =
        String(def.subtitle != null && def.subtitle >= 0
               ? def.subtitle : -1);
    };
    versionSel.addEventListener("change", fillStreams);
    fillStreams();
  }
  const choice = () => ({
    source: $("versionSelect") ? $("versionSelect").value : null,
    audio: $("audioSelect") ? Number($("audioSelect").value) : null,
    subtitle: $("subtitleSelect")
      ? Number($("subtitleSelect").value) : null,
  });
  if ($("playBtn")) $("playBtn").addEventListener("click", () => {
    const c = choice();
    play(item.Id, c.source, undefined, c.audio, c.subtitle);
  });
  if ($("playFromStartBtn"))
    $("playFromStartBtn").addEventListener("click", () => {
      const c = choice();
      play(item.Id, c.source, 0, c.audio, c.subtitle);
    });
  if ($("markPlayedBtn"))
    $("markPlayedBtn").addEventListener("click", async () => {
      const btn = $("markPlayedBtn");
      const target = !ud.Played;
      btn.disabled = true;
      try {
        await api("mark_played", {method: "POST",
          body: {item_id: item.Id, played: target}});
        ud.Played = target;
        btn.textContent = target ? "标记为未看" : "标记为已看";
        toast(target ? "已标记为已看" : "已标记为未看");
      } catch (e) { toast(e.message); }
      btn.disabled = false;
    });
  if ($("favDetailBtn")) {
    const btn = $("favDetailBtn");
    const isEpisode = item.Type === "Episode" && item.SeriesId;
    const favId = isEpisode ? item.SeriesId : item.Id;
    let favState = !!ud.IsFavorite;
    const favLabel = () => btn.textContent = isEpisode
      ? (favState ? "取消收藏剧集" : "收藏剧集")
      : (favState ? "取消收藏" : "收藏");
    if (isEpisode) {
      // Episode UserData says nothing about the series: read the
      // series item (meta-cached) for its favorite state.
      api("item?id=" + encodeURIComponent(favId)).then(data => {
        favState = !!(data.item.UserData || {}).IsFavorite;
        favLabel();
      }).catch(() => {});
    }
    btn.addEventListener("click", async () => {
      const target = !favState;
      btn.disabled = true;
      try {
        await api("mark_favorite", {method: "POST",
          body: {item_id: favId, favorite: target}});
        favState = target;
        favLabel();
        toast(target ? "已收藏" : "已取消收藏");
      } catch (e) { toast(e.message); }
      btn.disabled = false;
    });
  }
  // Series detail and episode detail both carry season/episode lists.
  const seriesId = isSeries ? item.Id : item.SeriesId;
  if (seriesId)
    renderSeasons(seriesId, isSeries ? null : item.Id,
                  isSeries ? null : item.SeasonId);
  window.scrollTo(0, 0);
}

async function renderSeasons(seriesId, currentEpisodeId, currentSeasonId) {
  const area = $("seriesArea");
  const seq = renderSeq;
  try {
    const {items} = await api("seasons?id=" + encodeURIComponent(seriesId));
    if (seq !== renderSeq) return;
    if (!items.length) { area.innerHTML = '<p class="muted">没有季信息</p>'; return; }
    let activeSeason = items.findIndex(s => s.Id === currentSeasonId);
    if (activeSeason < 0) activeSeason = 0;
    area.innerHTML = `<div class="row-title">选集</div>
      <div class="tabs" id="seasonTabs">${items.map((s, i) =>
        `<button data-id="${esc(s.Id)}" class="${
          i === activeSeason ? "active" : ""}">
           ${esc(s.Name || ("第 " + (s.IndexNumber ?? i + 1) + " 季"))}</button>`
      ).join("")}</div><div class="episodes" id="episodeList"></div>`;
    let loadSeq = 0;
    const load = async seasonId => {
      const mySeq = ++loadSeq;
      const {items: eps} = await api("episodes?series_id=" +
        encodeURIComponent(seriesId) + "&season_id=" +
        encodeURIComponent(seasonId));
      if (seq !== renderSeq || mySeq !== loadSeq) return;
      $("episodeList").innerHTML = eps.map(ep => {
        const url = imgUrl(ep, "Primary") || imgUrl(ep, "Thumb");
        const ud = ep.UserData || {};
        const watched = ud.Played ? " · 已看" : "";
        const resume = ud.PlaybackPositionTicks
          ? " · 看到 " + Math.floor(ud.PlaybackPositionTicks / 600000000) + " 分钟" : "";
        const current = ep.Id === currentEpisodeId;
        return `<div class="episode" data-id="${esc(ep.Id)}"
          ${current ? 'style="border-color:var(--accent)"' : ""}>
          ${url ? `<img loading="lazy" src="${esc(url)}" alt="">` : ""}
          <div style="flex:1"><div>${esc(ep.IndexNumber != null ? ep.IndexNumber + ". " : "")}${
            esc(ep.Name || "")}${current ? "（当前）" : ""}</div>
          <div class="sub">${esc(subText(ep))}${watched}${resume}</div></div></div>`;
      }).join("") || '<p class="muted">这一季没有集</p>';
      $("episodeList").querySelectorAll(".episode").forEach(el =>
        el.addEventListener("click",
          () => openItem(el.dataset.id, "Episode")));
    };
    area.querySelectorAll("#seasonTabs button").forEach(btn =>
      btn.addEventListener("click", () => {
        area.querySelectorAll("#seasonTabs button")
          .forEach(b => b.classList.toggle("active", b === btn));
        load(btn.dataset.id).catch(e => toast(e.message));
      }));
    await load(items[activeSeason].Id);
  } catch (e) { toast(e.message); }
}

async function renderHome(seq) {
  $("content").innerHTML = '<p class="muted">加载中…</p>';
  const [resume, latest] = await Promise.all([
    api("resume?limit=24").catch(() => ({items: []})),
    api("latest?limit=24").catch(() => ({items: []})),
  ]);
  let html = "";
  if (resume.items.length)
    html += `<div class="row-title">继续观看</div><div class="grid">${
      resume.items.map(cardHtml).join("")}</div>`;
  if (latest.items.length)
    html += `<div class="row-title">最新添加</div><div class="grid">${
      latest.items.map(cardHtml).join("")}</div>`;
  if (seq !== undefined && seq !== renderSeq) return;
  $("content").innerHTML = html || '<p class="muted">暂无内容</p>';
  bindCards($("content"));
}

async function renderList(append = false) {
  currentPage = "list";
  const seq = renderSeq;
  if (!append) { listStart = 0; $("content").innerHTML = `
    <div class="actions"><label class="muted">排序</label>
      <select id="sortSelect">
        <option value="added">最近添加</option>
        <option value="name">名称</option>
        <option value="year">年份</option>
        <option value="rating">评分</option>
        <option value="played">最近观看</option>
      </select></div>
    <div class="grid" id="listGrid"></div>
    <div class="actions"><button id="moreBtn" class="hidden">加载更多</button></div>`;
    $("sortSelect").value = listSort;
    $("sortSelect").addEventListener("change", e => {
      listSort = e.target.value;
      renderList().catch(err => toast(err.message));
    });
  }
  const sort = listSort;
  const params = new URLSearchParams({start: listStart, limit: 60, sort});
  if (listParent) params.set("parent_id", listParent);
  if (listSearch) params.set("search", listSearch);
  const data = await api("items?" + params.toString());
  if (seq !== renderSeq) return;
  listTotal = data.total ?? (listStart + data.items.length);
  const grid = $("listGrid");
  const before = grid.children.length;
  grid.insertAdjacentHTML("beforeend", data.items.map(cardHtml).join(""));
  bindCards(grid);
  listStart += data.items.length;
  const more = $("moreBtn");
  more.classList.toggle("hidden", listStart >= listTotal || !data.items.length);
  more.onclick = () => renderList(true).catch(e => toast(e.message));
  if (!append && !data.items.length)
    grid.innerHTML = '<p class="muted">没有找到内容</p>';
}

async function showView(viewId, pushNav = true) {
  currentDetailId = null;
  if (pushNav) pushHistory(viewId
    ? {kind: "list", view: viewId} : {kind: "home"});
  const seq = ++renderSeq;
  currentView = viewId;
  currentPage = viewId === null ? "home" : "list";
  listParent = viewId; listSearch = null;
  document.querySelectorAll("#viewTabs button").forEach(b =>
    b.classList.toggle("active", (b.dataset.id || null) === viewId));
  try {
    if (viewId === null) await renderHome(seq);
    else await renderList();
  } catch (e) { toast(e.message); }
}

async function goHome() {
  // 返回首页 always lands on the active server's home, however
  // many settings panels were stacked to get here.  Step back
  // onto the home barrier under the panel when there is one, so
  // no duplicate home entry piles up; replace otherwise.
  const kind = history.state && history.state.kind;
  // Refresh header state (server order after sorting, names
  // after editing) before stepping back: the popstate home
  // branch does not call renderState.
  renderState();
  if (["add", "edit", "sort", "aggregate-select"].includes(kind)) {
    history.back();
    return;
  }
  hidePanels();
  try { history.replaceState(
    {kind: "home", server: state ? state.server : null}, ""); }
  catch (e) { /* file:// */ }
  await showView(null, false);
}
function hidePanels() {
  for (const id of ["loginPanel", "editPanel", "sortPanel",
                    "aggregatePanel"])
    $(id).classList.add("hidden");
}

async function refreshTabs() {
  const {items} = await api("views");
  $("viewTabs").innerHTML =
    `<button data-id="" class="active">首页</button>` + items.map(v =>
      `<button data-id="${esc(v.Id)}">${esc(v.Name || "")}</button>`).join("");
  $("viewTabs").querySelectorAll("button").forEach(btn =>
    btn.addEventListener("click", () => showView(btn.dataset.id || null)));
}

function renderState() {
  const loggedIn = state && state.logged_in;
  $("loginPanel").classList.toggle("hidden", !!loggedIn);
  if (loggedIn) $("cancelAddBtn").classList.add("hidden");
  $("browse").classList.toggle("hidden", !loggedIn);
  if (loggedIn) {
    $("editPanel").classList.add("hidden");
    $("sortPanel").classList.add("hidden");
    $("aggregatePanel").classList.add("hidden");
  }
  for (const id of ["serverSelect", "settingsBtn", "aggregateInput",
                    "searchInput", "favBtn", "aggFavBtn"])
    $(id).classList.toggle("hidden", !loggedIn);
  if (!loggedIn) $("settingsMenu").classList.add("hidden");
  $("sortServersBtn").disabled =
    !state.servers || state.servers.length < 2;
  if (loggedIn && state.name)
    $("searchInput").placeholder = `在${state.name}内查找`;
  const sel = $("serverSelect");
  sel.innerHTML = (state.servers || []).map(s =>
    `<option value="${esc(s.server)}" ${s.server === state.server ? "selected" : ""}>
       ${esc(s.name)}</option>`).join("");
  const saved = $("savedServers");
  if (state.servers && state.servers.length) {
    saved.classList.remove("hidden");
    saved.innerHTML = '<div class="muted">已保存的服务器</div>' +
      state.servers.map(s => `<div><span>${esc(s.name)}</span>
        <button data-server="${esc(s.server)}">切换</button></div>`).join("");
    saved.querySelectorAll("button").forEach(btn =>
      btn.addEventListener("click", () => switchServer(btn.dataset.server)));
  } else saved.classList.add("hidden");
}

async function switchServer(server) {
  try {
    state = await api("switch", {method: "POST", body: {server}});
    renderState();
    await refreshTabs();
    await showView(null, false);
  } catch (e) { toast(e.message); }
}

window.addEventListener("popstate", async e => {
  const nav = e.state || {kind: "home"};
  if (!state || !state.logged_in) return;
  if (nav.kind === "aggregate-select") {
    showAggregatePanel(); return;
  }
  if (nav.kind === "aggregate" && nav.term) {
    // Aggregate results span servers; Back from a detail page on
    // a switched-to server must land here, not on home.
    renderAggregate(nav.term).catch(err => toast(err.message));
    return;
  }
  if (nav.kind === "aggregate-favorites") {
    renderAggregateFavorites().catch(err => toast(err.message));
    return;
  }
  if (nav.kind === "favorites" &&
      (!nav.server || nav.server === state.server)) {
    renderFavorites().catch(err => toast(err.message));
    return;
  }
  if (nav.server && nav.server !== state.server) {
    $("editPanel").classList.add("hidden");
    $("sortPanel").classList.add("hidden");
    $("aggregatePanel").classList.add("hidden");
    $("loginPanel").classList.add("hidden");
    $("browse").classList.remove("hidden");
    await showView(null, false);
    return;
  }
  if (nav.kind === "edit") { showEditPanel(); return; }
  if (nav.kind === "sort") { showSortPanel(); return; }
  if (nav.kind === "add") { showAddPanel(); return; }
  if (nav.kind === "aggregate-select") { showAggregatePanel(); return; }
  $("editPanel").classList.add("hidden");
  $("sortPanel").classList.add("hidden");
    $("aggregatePanel").classList.add("hidden");
  $("loginPanel").classList.add("hidden");
  $("browse").classList.remove("hidden");
  try {
    if (nav.kind === "detail" && nav.id) {
      await openItem(nav.id, null, false);
    } else if (nav.kind === "list" && nav.view) {
      await showView(nav.view, false);
    } else if (nav.kind === "search" && nav.term) {
      currentDetailId = null;
      listParent = null; listSearch = nav.term;
      renderSeq++;
      await renderList();
    } else {
      await showView(null, false);
    }
  } catch (err) { toast(err.message); }
});

async function init() {
  try {
    state = await api("state");
    renderState();
    history.replaceState(
      {kind: state.logged_in ? "home" : "login"}, "");
    if (state.logged_in) { await refreshTabs(); await showView(null, false); }
  } catch (e) { toast(e.message); }
}

for (const id of ["loginName", "loginServer", "loginUser", "loginPass"])
  $(id).addEventListener("keydown", e => {
    if (e.key === "Enter") $("loginBtn").click();
  });
$("loginServer").addEventListener("input", e => {
  const v = e.target.value.trim().toLowerCase();
  const isHttp = v.startsWith("http://") &&
    !v.startsWith("http://127.0.0.1") && !v.startsWith("http://localhost");
  $("httpWarn").classList.toggle("hidden", !isHttp);
});
$("cancelAddBtn").addEventListener("click", goHome);
$("loginBtn").addEventListener("click", async () => {
  try {
    state = await api("login", {method: "POST", body: {
      name: $("loginName").value,
      server: $("loginServer").value,
      username: $("loginUser").value,
      password: $("loginPass").value,
    }});
    $("loginPass").value = "";
    $("loginName").value = "";
    renderState();
    await refreshTabs();
    await showView(null, false);
    history.replaceState({kind: "home"}, "");
    toast("登录成功");
  } catch (e) { toast(e.message); }
});
$("serverSelect").addEventListener("change",
  e => switchServer(e.target.value));
$("settingsBtn").addEventListener("click", e => {
  e.stopPropagation();
  $("settingsMenu").classList.toggle("hidden");
});
$("settingsMenu").addEventListener("click",
  () => $("settingsMenu").classList.add("hidden"));
document.addEventListener("click", e => {
  if (!$("settingsMenu").contains(e.target))
    $("settingsMenu").classList.add("hidden");
});
function showEditPanel() {
  currentPage = "panel";
  $("editName").value = state.custom_name || "";
  $("editName").placeholder = state.name || "";
  $("editServer").value = state.server || "";
  $("editUser").value = state.username || "";
  $("editPass").value = "";
  hidePanels();
  $("browse").classList.add("hidden");
  $("editPanel").classList.remove("hidden");
}
$("editServerBtn").addEventListener("click", () => {
  pushPanelHistory("edit");
  showEditPanel();
});
$("editCancelBtn").addEventListener("click", goHome);
$("editSaveBtn").addEventListener("click", async () => {
  try {
    state = await api("edit", {method: "POST", body: {
      server: state.server,
      name: $("editName").value,
      address: $("editServer").value,
      username: $("editUser").value,
      password: $("editPass").value,
    }});
    $("editPass").value = "";
    $("editPanel").classList.add("hidden");
    renderState();
    await refreshTabs();
    await showView(null, false);
    history.replaceState({kind: "home"}, "");
    toast("已保存");
  } catch (e) { toast(e.message); }
});
function showAddPanel() {
  currentPage = "panel";
  $("cancelAddBtn").classList.remove("hidden");
  hidePanels();
  $("browse").classList.add("hidden");
  $("loginPanel").classList.remove("hidden");
}
let sortOrder = [];
function renderSortList() {
  const names = Object.fromEntries(
    (state.servers || []).map(s => [s.server, s.name]));
  $("sortList").innerHTML = sortOrder.map((url, i) => `
    <div draggable="true" data-i="${i}"
      style="display:flex;gap:8px;align-items:center;padding:6px 0;
             cursor:grab">
      <span style="flex:1">${esc(names[url] || url)}<br>
        <span class="muted" style="font-size:12px">${esc(url)}</span></span>
      <button data-move="-1" data-i="${i}" ${i === 0 ? "disabled" : ""}
        aria-label="上移">↑</button>
      <button data-move="1" data-i="${i}"
        ${i === sortOrder.length - 1 ? "disabled" : ""}
        aria-label="下移">↓</button>
    </div>`).join("");
  $("sortList").querySelectorAll("button[data-move]").forEach(btn =>
    btn.addEventListener("click", () => {
      const i = Number(btn.dataset.i);
      const j = i + Number(btn.dataset.move);
      [sortOrder[i], sortOrder[j]] = [sortOrder[j], sortOrder[i]];
      renderSortList();
    }));
  let dragFrom = null;
  $("sortList").querySelectorAll("div[draggable]").forEach(row => {
    row.addEventListener("dragstart", () => {
      dragFrom = Number(row.dataset.i);
    });
    row.addEventListener("dragover", e => e.preventDefault());
    row.addEventListener("drop", e => {
      e.preventDefault();
      const to = Number(row.dataset.i);
      if (dragFrom === null || dragFrom === to) return;
      const [moved] = sortOrder.splice(dragFrom, 1);
      sortOrder.splice(to, 0, moved);
      dragFrom = null;
      renderSortList();
    });
  });
}
function showSortPanel() {
  currentPage = "panel";
  sortOrder = (state.servers || []).map(s => s.server);
  renderSortList();
  hidePanels();
  $("browse").classList.add("hidden");
  $("sortPanel").classList.remove("hidden");
}
$("sortServersBtn").addEventListener("click", () => {
  pushPanelHistory("sort");
  showSortPanel();
});
$("sortCancelBtn").addEventListener("click", goHome);
$("sortSaveBtn").addEventListener("click", async () => {
  try {
    state = await api("reorder", {method: "POST",
                                 body: {order: sortOrder}});
    toast("已保存");
    await goHome();
  } catch (e) {
    try {
      state = await api("state");
      showSortPanel();
      toast("服务器列表已变化，请重新排序");
    } catch (err) { toast(e.message); }
  }
});
function showAggregatePanel() {
  currentPage = "panel";
  const picked = new Set(state.aggregate_servers || []);
  $("aggregateList").innerHTML = (state.servers || []).map(sv => `
    <label class="agg-row">
      <input type="checkbox" data-server="${esc(sv.server)}"
        ${picked.has(sv.server) ? "checked" : ""}>
      <span class="agg-name">${esc(sv.name)}<br>
        <span class="muted" style="font-size:12px">${esc(sv.server)}</span>
      </span></label>`).join("");
  hidePanels();
  $("browse").classList.add("hidden");
  $("aggregatePanel").classList.remove("hidden");
}
$("aggregateSelectBtn").addEventListener("click", () => {
  pushPanelHistory("aggregate-select");
  showAggregatePanel();
});
$("aggregateCancelBtn").addEventListener("click", goHome);
$("aggregateSaveBtn").addEventListener("click", async () => {
  const picked = [...$("aggregateList")
    .querySelectorAll("input[type=checkbox]:checked")]
    .map(el => el.dataset.server);
  try {
    state = await api("aggregate_select",
      {method: "POST", body: {servers: picked}});
    renderState();
    toast(picked.length
      ? `已保存，聚合搜索将搜 ${picked.length} 台服务器`
      : "已保存，未勾选任何服务器");
    await goHome();
  } catch (e) { toast(e.message); }
});
async function renderAggregate(term) {
  $("editPanel").classList.add("hidden");
  $("sortPanel").classList.add("hidden");
  $("aggregatePanel").classList.add("hidden");
  $("loginPanel").classList.add("hidden");
  $("browse").classList.remove("hidden");
  currentDetailId = null;
  currentPage = "aggregate";
  const seq = ++renderSeq;
  $("content").innerHTML =
    `<div class="row-title">聚合搜索：${esc(term)}</div>
     <p class="muted">正在搜索…</p>`;
  const data = await api(
    "aggregate_search?term=" + encodeURIComponent(term));
  if (seq !== renderSeq) return;
  let html = `<div class="row-title">聚合搜索：${esc(term)}</div>`;
  for (const group of data.groups) {
    html += `<div class="row-title" style="font-size:15px">${
      esc(group.name)}<span class="muted" style="font-size:12px">
      ${group.error ? "" : " · " + (group.total > group.items.length
        ? "显示 " + group.items.length + " / 共 " + group.total + " 个结果"
        : group.items.length + " 个结果")}</span></div>`;
    if (group.error)
      html += `<p class="muted">搜索失败：${esc(group.error)}</p>`;
    else if (!group.items.length)
      html += `<p class="muted">没有结果</p>`;
    else
      html += `<div class="grid">${group.items.map(cardHtml).join("")}</div>`;
  }
  $("content").innerHTML = html;
  bindCards($("content"));
  window.scrollTo(0, 0);
}
async function doAggregateSearch() {
  const term = $("aggregateInput").value.trim();
  if (!term) return;
  if (!(state.aggregate_servers || []).length) {
    toast("还没有勾选参与聚合搜索的服务器，在设置里选");
    pushPanelHistory("aggregate-select");
    showAggregatePanel();
    return;
  }
  $("aggregateInput").value = "";
  pushHistory({kind: "aggregate", term});
  try { await renderAggregate(term); } catch (e) { toast(e.message); }
}
$("aggregateInput").addEventListener("keydown",
  e => { if (e.key === "Enter") doAggregateSearch(); });
$("addServerBtn").addEventListener("click", () => {
  pushPanelHistory("add");
  showAddPanel();
});
$("removeServerBtn").addEventListener("click", async () => {
  if (!confirm("删除当前服务器的保存登录信息？")) return;
  try {
    state = await api("logout", {method: "POST", body: {server: state.server}});
    renderState();
    if (state.logged_in) { await refreshTabs(); await showView(null, false); }
  } catch (e) { toast(e.message); }
});
async function doSearch() {
  const term = $("searchInput").value.trim();
  $("searchInput").value = "";
  if (!term) { showView(currentView); return; }
  pushHistory({kind: "search", term});
  listParent = null; listSearch = term;
  renderSeq++;
  try { await renderList(); } catch (e) { toast(e.message); }
}
async function clearCache(scope, label) {
  try {
    const result = await api("cache_clear",
      {method: "POST", body: {scope}});
    toast(`${label}完成，清掉 ${result.removed} 个缓存文件`);
    state = await api("state");
    renderState();
    await refreshTabs();
    await showView(currentView, false);
  } catch (e) { toast(e.message); }
}
$("refreshBtn").addEventListener("click", () => clearCache("api", "刷新"));
$("clearCacheBtn").addEventListener("click", () => {
  if (confirm("清掉所有服务器的全部缓存（包括图片）？"))
    clearCache("all", "清除缓存");
});
$("searchInput").addEventListener("keydown",
  e => { if (e.key === "Enter") doSearch(); });
let resumeVersion = null;
setInterval(async () => {
  if (!state || !state.logged_in || document.hidden) return;
  try {
    const fresh = await api("version");
    if (resumeVersion === null) {
      resumeVersion = fresh.resume_version;
      return;
    }
    if (fresh.resume_version !== resumeVersion) {
      resumeVersion = fresh.resume_version;
      // Background refresh landed: redraw home (cache-only reads,
      // no server request) if that is what is on screen.
      if (currentPage === "home" &&
          !$("browse").classList.contains("hidden")) {
        const y = window.scrollY;
        await showView(null, false);
        window.scrollTo(0, y);
      }
    }
  } catch (e) { /* local service momentarily busy */ }
}, 3000);
init();
</script>
</body>
</html>
'''
