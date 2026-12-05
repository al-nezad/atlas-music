r"""Assert the core exe contains no heavy inference stack (PROTOCOL A8) and has the worker data.

    python packaging/check_core.py <StarLyrics.exe | onedir folder>
"""
import os
import sys

HEAVY = ('torch', 'torchaudio', 'torchvision', 'demucs', 'julius', 'openunmix', 'scipy')
NEEDED = ('frontend/index.html', 'assets/starlyrics.ico', 'VERSION', 'packaging/requirements-autosync.lock',
          'worker/backend/align/sepworker.py')


def names_onefile(exe):
    from PyInstaller.archive.readers import CArchiveReader
    a = CArchiveReader(exe)
    names = set(n.replace(chr(92), '/') for n in a.toc)
    for n in list(a.toc):
        if n.endswith('.pyz') or n == 'PYZ-00.pyz' or n.startswith('PYZ'):
            pyz = a.open_embedded_archive(n)
            names |= {'pyz:' + m for m in pyz.toc}
    return names


def names_onedir(folder):
    from PyInstaller.archive.readers import ZlibArchiveReader
    names = set()
    for root, _, files in os.walk(folder):
        for f in files:
            rel = os.path.relpath(os.path.join(root, f), folder).replace(chr(92), '/')
            names.add(rel.split('_internal/', 1)[-1])
            if f.endswith('.pyz') or f == 'PYZ.pyz':
                names |= {'pyz:' + m for m in ZlibArchiveReader(os.path.join(root, f)).toc}
    exe = os.path.join(folder, 'StarLyrics.exe')
    if os.path.isfile(exe):
        names |= names_onefile(exe)
    return names


def main(target):
    names = names_onedir(target) if os.path.isdir(target) else names_onefile(target)
    mods = {n[4:] for n in names if n.startswith('pyz:')}
    heavy = sorted(m for m in mods if m.split('.')[0] in HEAVY)
    heavy += sorted(n for n in names if any(('/' + h + '/') in ('/' + n) or n.startswith(h + '/') for h in HEAVY))
    missing = [n for n in NEEDED if n not in names]
    print('entries:', len(names), 'python modules:', len(mods))
    print('heavy modules found:', heavy[:10] or 'none')
    print('missing data:', missing or 'none')
    print('numpy bundled:', 'numpy' in mods, '| clr:', any(m.startswith('clr') for m in mods),
          '| winrt:', any(m.startswith('winrt') for m in mods), '| pyaudiowpatch:', 'pyaudiowpatch' in mods)
    ok = not heavy and not missing
    print('PASS' if ok else 'FAIL')
    return 0 if ok else 1


if __name__ == '__main__':
    sys.exit(main(sys.argv[1]))
