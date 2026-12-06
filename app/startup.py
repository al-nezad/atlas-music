"""Start with Windows: an `Atlas Music.lnk` in the user's Startup folder (ported from desk_cat/startup.py).

- The shortcut is written by a child PowerShell (`WScript.Shell.CreateShortcut`). Under Microsoft Store
  Python a write from this process would be virtualized into the package's private AppData; the child's
  write lands in the real Startup folder.
- PowerShell is started by its full System32 path, without a window, never on the GUI thread.
- Frozen exe: target = sys.executable, no arguments, Start-in = the exe's folder (never the onefile _MEI
  temp dir). Source run: pythonw.exe next to sys.executable, argument = run.py.
- Values reach PowerShell only through environment variables, never through the command text.
- The installer's "Start with Windows" task creates the same shortcut name, so both stay in sync.
"""
from __future__ import annotations

import ctypes
import os
import subprocess
import sys
import threading
from ctypes import wintypes
from typing import Callable

from .paths import REPO_ROOT

_STARTUP_REL = r'Microsoft\Windows\Start Menu\Programs\Startup'
LNK_NAME = 'Atlas Music.lnk'
CREATE_NO_WINDOW = 0x08000000
TIMEOUT = 30
ENTRY = str(REPO_ROOT / 'run.py')

_PS_CREATE = ("$ErrorActionPreference='Stop';"
              "$s=(New-Object -ComObject WScript.Shell).CreateShortcut($env:ATLASMUSIC_LNK);"
              "$s.TargetPath=[string]$env:ATLASMUSIC_TGT;$s.Arguments=[string]$env:ATLASMUSIC_ARG;"
              "$s.WorkingDirectory=[string]$env:ATLASMUSIC_WD;$s.Save()")
_PS_REMOVE = "$ErrorActionPreference='Stop';Remove-Item -LiteralPath $env:ATLASMUSIC_LNK -Force"
_lock = threading.Lock()

# FOLDERID_Startup / FOLDERID_RoamingAppData
_FOLDERS = {'startup': '{B97D20BB-F46A-4C97-BA10-5E3608430854}',
            'roaming': '{3EB685DB-65F9-4CF6-A03A-E3EF65729F3D}'}


class _GUID(ctypes.Structure):
    _fields_ = [('Data1', wintypes.DWORD), ('Data2', wintypes.WORD), ('Data3', wintypes.WORD),
                ('Data4', ctypes.c_ubyte * 8)]


def known_folder(name: str) -> str:
    try:
        guid = _GUID()
        ctypes.oledll.ole32.CLSIDFromString(_FOLDERS[name], ctypes.byref(guid))
        out = ctypes.c_wchar_p()
        ctypes.windll.shell32.SHGetKnownFolderPath(ctypes.byref(guid), 0, None, ctypes.byref(out))
        try:
            return out.value or ''
        finally:
            ctypes.windll.ole32.CoTaskMemFree(out)
    except Exception:
        return ''


def startup_dir(environ=None, known=None) -> str:
    """The user's Startup folder (absolute, or '' if unresolvable). A process-redirected APPDATA (tests)
    wins; otherwise FOLDERID_Startup; then fallbacks under APPDATA / ~."""
    env = os.environ if environ is None else environ
    known = known or known_folder
    appdata = env.get('APPDATA', '')
    roaming = known('roaming')
    norm = lambda p: os.path.normcase(os.path.normpath(p))  # noqa: E731
    if os.path.isabs(appdata) and not (roaming and norm(appdata) == norm(roaming)):
        return os.path.join(appdata, _STARTUP_REL)
    for cand in (known('startup'),
                 os.path.join(appdata, _STARTUP_REL) if os.path.isabs(appdata) else None,
                 os.path.expanduser(os.path.join('~', 'AppData', 'Roaming', _STARTUP_REL))):
        if cand and os.path.isabs(cand):
            return cand
    return ''


def default_lnk() -> str:
    d = startup_dir()
    return os.path.join(d, LNK_NAME) if d else ''


def powershell_exe() -> str:
    root = os.environ.get('SystemRoot') or os.environ.get('windir') or r'C:\Windows'
    return os.path.join(root, 'System32', 'WindowsPowerShell', 'v1.0', 'powershell.exe')


def shortcut_spec(entry=None, frozen=None, executable=None) -> tuple[str, str, str]:
    entry = entry or ENTRY
    frozen = getattr(sys, 'frozen', False) if frozen is None else frozen
    exe = os.path.abspath(executable or sys.executable)
    if frozen:
        return exe, '', os.path.dirname(exe)
    pyw = os.path.join(os.path.dirname(exe), 'pythonw.exe')
    entry = os.path.abspath(entry)
    return (pyw if os.path.exists(pyw) else exe), '"%s"' % entry, os.path.dirname(entry)


def is_enabled(lnk=None) -> bool:
    lnk = lnk or default_lnk()
    return bool(lnk) and os.path.exists(lnk)


def _run_ps(script, lnk, extra=None, timeout=TIMEOUT):
    ps = powershell_exe()
    if not os.path.exists(ps):
        return False, 'powershell.exe not found'
    env = {**os.environ, 'ATLASMUSIC_LNK': lnk, **(extra or {})}
    try:
        r = subprocess.run([ps, '-NoLogo', '-NoProfile', '-NonInteractive', '-Command', script], env=env,
                           stdin=subprocess.DEVNULL, capture_output=True, timeout=timeout,
                           creationflags=CREATE_NO_WINDOW)
    except (OSError, subprocess.SubprocessError) as ex:
        return False, type(ex).__name__
    if r.returncode != 0:
        lines = [ln for ln in r.stderr.decode('utf-8', 'replace').splitlines() if ln.strip()]
        return False, ('powershell exit %d: %s' % (r.returncode, lines[0] if lines else ''))[:300]
    return True, None


def apply(on: bool, entry=None, lnk=None, frozen=None, executable=None, timeout=TIMEOUT):
    """Create or remove the shortcut (blocking). Returns (ok, error)."""
    lnk = lnk or default_lnk()
    if not lnk or not os.path.isabs(lnk):
        return False, 'Startup folder could not be resolved'
    with _lock:
        if on:
            tgt, arg, wd = shortcut_spec(entry, frozen, executable)
            ok, err = _run_ps(_PS_CREATE, lnk, {'ATLASMUSIC_TGT': tgt, 'ATLASMUSIC_ARG': arg,
                                                'ATLASMUSIC_WD': wd}, timeout)
            if ok and not os.path.exists(lnk):
                ok, err = False, 'shortcut not found after Save()'
            return ok, err
        if not os.path.exists(lnk):
            return True, None
        try:
            os.remove(lnk)
        except OSError:
            pass
        if os.path.exists(lnk):
            ok, err = _run_ps(_PS_REMOVE, lnk, timeout=timeout)
            if not ok:
                return False, err
        gone = not os.path.exists(lnk)
        return gone, (None if gone else 'shortcut still present')


def set_enabled_async(on: bool, done: Callable[[bool, str | None], None] | None = None, **kw):
    """Non-blocking apply(); done(ok, error) runs on the worker thread."""
    def work():
        try:
            ok, err = apply(on, **kw)
        except Exception as ex:
            ok, err = False, type(ex).__name__
        if done is not None:
            done(ok, err)
    t = threading.Thread(target=work, name='atlasmusic-startup', daemon=True)
    t.start()
    return t
