"""Application data locations.

Settings: %APPDATA%\\AtlasMusic\\settings.json
Cache + log: %LOCALAPPDATA%\\AtlasMusic\\

`ATLASMUSIC_DATA_DIR` (tests / self-test only) redirects both to <dir>\\roaming and <dir>\\local so a
test run never touches the user's real settings.
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from . import APP_NAME

import sys

FROZEN = bool(getattr(sys, 'frozen', False))
# Source run: the repo root. PyInstaller: the bundle's data root (onefile: the _MEI temp dir,
# onedir: <app>\_internal); frontend/, assets/, VERSION and contracts/fixtures are added as data.
REPO_ROOT = Path(getattr(sys, '_MEIPASS', '') or Path(__file__).resolve().parent.parent)
FRONTEND_INDEX = REPO_ROOT / 'frontend' / 'index.html'
ICON_FILE = REPO_ROOT / 'assets' / 'atlasmusic.ico'
VERSION_FILE = REPO_ROOT / 'VERSION'


def app_version() -> str:
    try:
        v = VERSION_FILE.read_text(encoding='utf-8').strip()
        return v if v and len(v) < 32 else '0.0.0'
    except OSError:
        return '0.0.0'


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
        return self.local_dir / 'atlasmusic.log'

    def ensure(self) -> None:
        self.roaming_dir.mkdir(parents=True, exist_ok=True)
        self.local_dir.mkdir(parents=True, exist_ok=True)


def resolve_paths(env: dict | None = None) -> AppPaths:
    env = os.environ if env is None else env
    override = env.get('ATLASMUSIC_DATA_DIR')
    if override:
        base = Path(override).resolve()
        return AppPaths(base / 'roaming', base / 'local')
    home = Path.home()
    roaming = Path(env.get('APPDATA') or (home / 'AppData' / 'Roaming'))
    local = Path(env.get('LOCALAPPDATA') or (home / 'AppData' / 'Local'))
    return AppPaths(roaming / APP_NAME, local / APP_NAME)
