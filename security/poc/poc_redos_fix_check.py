"""Checks the SEC-01 fix proposal in-process (no repo file is modified).

1. Optional (--full): the ORIGINAL regexes on a full 64 KiB '([' title (takes ~100 s).
2. Patches normalize.PROMO_RE / VIDEO_TAG_RE / FEAT_BRACKET_RE with the bracket-excluding variants
   and re-times the hostile inputs, with and without the proposed 512-char name cap.
3. Runs tests/backend with the patched regexes to show the behaviour is unchanged.
Run: .venv/Scripts/python.exe -m security.poc.poc_redos_fix_check [--full]
"""
from __future__ import annotations

import re
import sys
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from backend import normalize  # noqa: E402


def t(label, s):
    t0 = time.perf_counter()
    normalize.clean_title(s)
    print(f'  [{(time.perf_counter() - t0) * 1000:10.1f} ms] {label}', flush=True)


if '--full' in sys.argv:
    print('ORIGINAL regexes:')
    t('"([" * 32768 (64 KiB)', '([' * 32768)

normalize.PROMO_RE = re.compile(
    r"\s*[\(\[][^\(\)\[\]]*\b(?:" + normalize._PROMO_WORDS + r")\b[^\(\)\[\]]*[\)\]]", re.IGNORECASE)
normalize.VIDEO_TAG_RE = re.compile(
    r"[\(\[][^\(\)\[\]]*\b(?:official|video|lyric|lyrics|audio|visuali[sz]er|mv|m/v|4k|hd|hq)\b[^\(\)\[\]]*[\)\]]",
    re.IGNORECASE)
normalize.FEAT_BRACKET_RE = re.compile(
    r"\s*[\(\[]\s*(?:feat\.?|ft\.?|featuring|with)\s+([^\(\)\[\]]+)[\)\]]", re.IGNORECASE)

print('PATCHED regexes, no cap:')
t('"([" * 32768 (64 KiB)', '([' * 32768)
t('"(official " no close (64 KiB)', ('(' + 'official ' * 8000)[:65536])
t('"(" + "a " * 32767 (64 KiB, single open bracket)', '(' + 'a ' * 32767)
print('PATCHED regexes + 512-char cap:')
t('"([" * 256 (512)', ('([' * 32768)[:512])
t('"(official " no close (512)', ('(' + 'official ' * 8000)[:512])
t('"(" + "a " * 255 (512)', ('(' + 'a ' * 32767)[:512])

print('tests/backend with patched regexes:')
suite = unittest.defaultTestLoader.discover(str(ROOT / 'tests' / 'backend'), top_level_dir=str(ROOT))
res = unittest.TextTestRunner(verbosity=0, stream=sys.stdout).run(suite)
print('  OK' if res.wasSuccessful() else f'  FAILURES {len(res.failures)} ERRORS {len(res.errors)}')
