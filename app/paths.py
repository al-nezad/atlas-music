"""Application data locations.

Settings: %APPDATA%\\StarLyrics\\settings.json
Cache + log: %LOCALAPPDATA%\\StarLyrics\\

`STARLYRICS_DATA_DIR` (tests / self-test only) redirects both to <dir>\\roaming and <dir>\\local so a
test run never touches the user's real settings.
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from . import APP_NAME

REPO_ROOT = Path(__file__).resolve().parent.parent
FRONTEND_INDEX = REPO_ROOT / 'frontend' / 'index.html'


@dataclass(frozen=True)
class AppPaths:
    roaming_dir: Path
    local_dir: Path

    @property
    def settings_file(self) -> Path:
        return self.roaming_dir / 'settings.json'

    @property
    def cache_dir(self) -> Path:
        return self.local_dir

    @property
    def log_file(self) -> Path:
        return self.local_dir / 'starlyrics.log'

    def ensure(self) -> None:
        self.roaming_dir.mkdir(parents=True, exist_ok=True)
        self.local_dir.mkdir(parents=True, exist_ok=True)


def resolve_paths(env: dict | None = None) -> AppPaths:
    env = os.environ if env is None else env
    override = env.get('STARLYRICS_DATA_DIR')
    if override:
        base = Path(override).resolve()
        return AppPaths(base / 'roaming', base / 'local')
    home = Path.home()
    roaming = Path(env.get('APPDATA') or (home / 'AppData' / 'Roaming'))
    local = Path(env.get('LOCALAPPDATA') or (home / 'AppData' / 'Local'))
    return AppPaths(roaming / APP_NAME, local / APP_NAME)
