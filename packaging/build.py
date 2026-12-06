"""Build AtlasMusic.exe with PyInstaller (local + CI). PROTOCOL A8.

    python packaging/build.py [--mode onefile|onedir] [--dist DIR] [--work DIR] [--version X.Y.Z]

* Core exe only: torch / torchaudio / demucs and their deps are EXCLUDED. Auto-sync separation runs
  out of process with the Auto-sync pack's own python.exe; the worker source (backend.runtime.pack.
  WORKER_FILES) is shipped as plain data under `<bundle>/worker/` and copied into the pack on launch.
* Data: frontend/, assets/, VERSION, contracts/fixtures (fake service for the self-test).
* Windowed (no console), star icon, Windows version resource from VERSION.
"""
from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
NAME = 'AtlasMusic'

# Never in the core exe (A8). Heavy inference stack + things pulled in transitively by optional imports.
EXCLUDES = [
    'torch', 'torchaudio', 'torchvision', 'demucs', 'julius', 'openunmix', 'dora', 'einops', 'lameenc',
    'treetable', 'diffq', 'scipy', 'sklearn', 'numba', 'llvmlite', 'sympy', 'pandas', 'matplotlib',
    'IPython', 'jupyter', 'notebook', 'tkinter', '_tkinter', 'PIL', 'cv2', 'onnxruntime', 'transformers',
    'soundfile', 'librosa', 'tqdm', 'pytest', 'setuptools', 'pip',
    'tools', 'scratch', 'security',
]
HIDDEN = [
    'backend.service', 'backend.gsmtc', 'backend.audio', 'backend.autosync', 'backend.align.sepworker',
    'backend.runtime', 'backend.runtime.pack', 'backend.runtime.gpu', 'backend.runtime.fetch',
    'backend.runtime.manifest',
    'winrt.windows.media.control', 'winrt.windows.foundation', 'winrt.windows.foundation.collections',
    'winrt.windows.storage.streams', 'pyaudiowpatch', 'clr', 'clr_loader',
]


def version() -> str:
    try:
        return (ROOT / 'VERSION').read_text(encoding='utf-8').strip() or '0.0.0'
    except OSError:
        return '0.0.0'


def version_file(ver: str, path: Path) -> Path:
    nums = [int(x) for x in (ver.split('.') + ['0', '0', '0', '0'])[:4] if x.isdigit()] + [0, 0, 0, 0]
    t = tuple(nums[:4])
    path.write_text(f"""VSVersionInfo(
  ffi=FixedFileInfo(filevers={t}, prodvers={t}, mask=0x3f, flags=0x0, OS=0x40004, fileType=0x1,
                    subtype=0x0, date=(0, 0)),
  kids=[StringFileInfo([StringTable('040904B0', [
      StringStruct('CompanyName', 'al-nezad'),
      StringStruct('FileDescription', 'Atlas Music'),
      StringStruct('FileVersion', '{ver}'),
      StringStruct('InternalName', '{NAME}'),
      StringStruct('OriginalFilename', '{NAME}.exe'),
      StringStruct('ProductName', 'Atlas Music'),
      StringStruct('ProductVersion', '{ver}')])]),
    VarFileInfo([VarStruct('Translation', [1033, 1200])])])
""", encoding='utf-8')
    return path


def worker_data_args() -> list[str]:
    """Inference-worker source as data: <repo>/<f> -> <bundle>/worker/<f> (backend.runtime.pack.WORKER_FILES),
    plus the hash-locked pack requirements -> <bundle>/packaging/."""
    sys.path.insert(0, str(ROOT))
    from backend.runtime.pack import WORKER_FILES   # single source of truth (backend owns the list)
    args = []
    for rel in WORKER_FILES:
        src = ROOT / rel
        if not src.is_file():
            raise SystemExit(f'worker file missing: {rel}')
        args += ['--add-data', f'{src}{os.pathsep}{Path("worker", rel).parent.as_posix()}']
    lock = ROOT / 'packaging' / 'requirements-autosync.lock'
    if not lock.is_file():
        raise SystemExit('packaging/requirements-autosync.lock missing')
    args += ['--add-data', f'{lock}{os.pathsep}packaging']
    return args


def build(mode: str, dist: Path, work: Path, ver: str) -> Path:
    sep = os.pathsep
    vf = version_file(ver, Path(tempfile.mkdtemp(prefix='sl-ver-')) / 'version.txt')
    cmd = [sys.executable, '-m', 'PyInstaller', '--noconfirm', '--clean', '--windowed',
           f'--{mode}', '--name', NAME, '--icon', str(ROOT / 'assets' / 'atlasmusic.ico'),
           '--version-file', str(vf), '--distpath', str(dist), '--workpath', str(work),
           '--specpath', str(work), '--paths', str(ROOT),
           '--add-data', f'{ROOT / "frontend"}{sep}frontend',
           '--add-data', f'{ROOT / "assets"}{sep}assets',
           '--add-data', f'{ROOT / "VERSION"}{sep}.',
           '--add-data', f'{ROOT / "contracts" / "fixtures"}{sep}contracts/fixtures',
           '--collect-submodules', 'winrt',
           ]
    cmd += worker_data_args()
    for m in EXCLUDES:
        cmd += ['--exclude-module', m]
    for m in HIDDEN:
        cmd += ['--hidden-import', m]
    cmd.append(str(ROOT / 'run.py'))
    print('+', ' '.join(cmd[:12]), '...', flush=True)
    subprocess.run(cmd, check=True, cwd=str(ROOT))
    exe = dist / NAME / f'{NAME}.exe' if mode == 'onedir' else dist / f'{NAME}.exe'
    if not exe.is_file():
        raise SystemExit(f'build produced no exe at {exe}')
    return exe


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument('--mode', choices=('onefile', 'onedir'), default='onefile')
    ap.add_argument('--dist', default=str(ROOT / 'dist'))
    ap.add_argument('--work', default=str(ROOT / 'build'))
    ap.add_argument('--version', default=None)
    a = ap.parse_args()
    dist, work = Path(a.dist), Path(a.work)
    ver = a.version or version()
    if dist.joinpath(NAME).exists() and a.mode == 'onedir':
        shutil.rmtree(dist / NAME)
    exe = build(a.mode, dist, work, ver)
    size = sum(f.stat().st_size for f in exe.parent.rglob('*') if f.is_file()) if a.mode == 'onedir' \
        else exe.stat().st_size
    print(f'built {exe} ({a.mode}, {size / 2**20:.1f} MB, version {ver})')
    return 0


if __name__ == '__main__':
    sys.exit(main())
