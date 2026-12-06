"""Update check (PROTOCOL A8; ported from desk_cat/updater.py, check-only).

One HTTPS GET to the GitHub Releases API (`/repos/al-nezad/atlas-music/releases/latest`) at start when
`check_updates` is on, or when the user picks "Check for updates" in the tray. Nothing about the user is
sent. Never downloads or installs anything: when a newer version exists the tray and the settings panel
show "Update available" linking to the release page (opened in the default browser).
A private repo / no releases yet (HTTP 404), no network, or a rate limit are quiet: state "unavailable"
(logged at INFO), no error shown to the user unless they asked explicitly.
"""
from __future__ import annotations

import json
import logging
import re
import threading
import urllib.error
import urllib.request
from typing import Any, Callable

log = logging.getLogger('atlasmusic.updater')

REPO = 'al-nezad/atlas-music'
API_LATEST = 'https://api.github.com/repos/%s/releases/latest' % REPO
RELEASES_PAGE = 'https://github.com/%s/releases' % REPO
TIMEOUT_S = 15
MAX_BODY = 1024 * 1024


def parse_version(text) -> tuple:
    m = re.match(r'\s*v?(\d+(?:\.\d+)*)', str(text or ''))
    return tuple(int(p) for p in m.group(1).split('.')) if m else ()


def is_newer(latest, current) -> bool:
    a, b = parse_version(latest), parse_version(current)
    n = max(len(a), len(b))
    return bool(a) and a + (0,) * (n - len(a)) > b + (0,) * (n - len(b))


RELEASES_PATH = '/al-nezad/atlas-music/releases'


def is_release_url(url) -> bool:
    """https://github.com/al-nezad/atlas-music/releases[/...] only: no other scheme/host/port/userinfo,
    no query or fragment, no path tricks."""
    from urllib.parse import urlsplit
    if not isinstance(url, str) or len(url) > 512 or chr(92) in url or any(c.isspace() for c in url):
        return False
    try:
        u = urlsplit(url)
        port = u.port
    except ValueError:
        return False
    if u.scheme != 'https' or u.hostname != 'github.com' or u.netloc != 'github.com' or port is not None:
        return False
    if u.query or u.fragment or '..' in u.path or '%' in u.path:
        return False
    return u.path == RELEASES_PATH or u.path.startswith(RELEASES_PATH + '/')


def safe_release_url(url) -> str:
    """The API's html_url if it is a release URL of our repo; otherwise the releases page."""
    return url if is_release_url(url) else RELEASES_PAGE


def fetch_latest(timeout=TIMEOUT_S) -> dict:
    req = urllib.request.Request(API_LATEST, headers={'User-Agent': 'AtlasMusic-updater',
                                                      'Accept': 'application/vnd.github+json'})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read(MAX_BODY).decode('utf-8'))


class Updater:
    """state: idle | checking | none | available | unavailable"""

    def __init__(self, current: str, on_change: Callable[[dict], None] | None = None,
                 fetch: Callable[[], dict] = fetch_latest, thread: bool = True):
        self.current = str(current)
        self._fetch = fetch
        self._on_change = on_change
        self._thread = thread
        self._lock = threading.Lock()
        self._busy = False
        self.info: dict[str, Any] = {'state': 'idle', 'current': self.current, 'latest': None,
                                     'url': RELEASES_PAGE, 'error': None}

    def snapshot(self) -> dict:
        with self._lock:
            return dict(self.info)

    def payload(self) -> dict | None:
        """`app.update` event payload (store.js: {latest, url}) - only when an update exists."""
        s = self.snapshot()
        if s['state'] != 'available':
            return None
        return {'latest': s['latest'], 'url': s['url'], 'current': s['current']}

    def check(self, manual: bool = False) -> bool:
        with self._lock:
            if self._busy:
                return False
            self._busy = True
            self.info.update(state='checking', error=None)
        if self._thread:
            threading.Thread(target=self._work, args=(manual,), name='atlasmusic-updater', daemon=True).start()
        else:
            self._work(manual)
        return True

    def _work(self, manual: bool) -> None:
        try:
            data = self._fetch()
            tag = str(data.get('tag_name') or '')
            if not parse_version(tag):
                raise ValueError('release has no version tag')
            url = safe_release_url(data.get('html_url'))
            state = 'available' if is_newer(tag, self.current) else 'none'
            upd = dict(state=state, latest=tag.lstrip('v'), url=url, error=None)
            log.info('update check: latest %s, current %s -> %s', upd['latest'], self.current, state)
        except urllib.error.HTTPError as e:
            # 404: repo private or no release yet; 403: rate limited. Quiet.
            upd = dict(state='unavailable', error=f'HTTP {e.code}')
            log.info('update check unavailable (HTTP %s)', e.code)
        except Exception as e:
            upd = dict(state='unavailable', error=type(e).__name__)
            log.info('update check unavailable (%s)', type(e).__name__)
        with self._lock:
            self._busy = False
            self.info.update(upd)
            snap = dict(self.info)
        if self._on_change:
            try:
                self._on_change(dict(snap, manual=manual))
            except Exception:
                log.exception('update callback failed')
