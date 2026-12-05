"""Pinned artifacts of the Auto-sync pack (PROTOCOL A8). Every download is SHA-256 pinned.

Verification of the pins (2026-12-06, see report): python embed zip, htdemucs weights and pip wheel hashed
after download / taken from PyPI's JSON API; wav2vec2 weights hashed from the identical file in the dev
machine's torch hub cache (size confirmed by HEAD); wheels in packaging/requirements-autosync.lock come from
PyPI JSON digests and download.pytorch.org `#sha256=` index fragments (generator: backend.runtime.lockgen).
"""

from __future__ import annotations

import re
import sys
from dataclasses import dataclass
from pathlib import Path

PACK_VERSION = "1.0.0-py31314-cu126"  # bump whenever any pin below or the lock file changes
MIN_FREE_BYTES = 6 * 1024 ** 3


@dataclass(frozen=True)
class Artifact:
    name: str  # file name inside the downloads folder
    url: str
    sha256: str
    size: int
    kind: str  # python | pip | wheel | demucs | wav2vec2


PYTHON_EMBED = Artifact(
    "python-3.13.14-embed-amd64.zip",
    "https://www.python.org/ftp/python/3.13.14/python-3.13.14-embed-amd64.zip",
    "90b4e5b9898b72d744650524bff92377c367f44bd5fbd09e3148656c080ad907", 10964839, "python")
PIP_WHEEL = Artifact(
    "pip-26.1.2-py3-none-any.whl",
    "https://files.pythonhosted.org/packages/5d/95/6b5cb3461ea5673ba0995989746db58eb18b91b54dbf331e72f569540946/"
    "pip-26.1.2-py3-none-any.whl",
    "382ff9f685ee3bc25864f820aa50505825f10f5458ffff07e30a6d96e5715cab", 1813144, "pip")
HTDEMUCS = Artifact(  # official Demucs release URL (sha256 prefix is part of the file name)
    "955717e8-8726e21a.th",
    "https://dl.fbaipublicfiles.com/demucs/hybrid_transformer/955717e8-8726e21a.th",
    "8726e21a993978c7ba086d3872e7608d7d5bfca646ca4aca459ffda844faa8b4", 84141911, "demucs")
WAV2VEC2 = Artifact(  # torchaudio.pipelines.WAV2VEC2_ASR_BASE_960H
    "wav2vec2_fairseq_base_ls960_asr_ls960.pth",
    "https://download.pytorch.org/torchaudio/models/wav2vec2_fairseq_base_ls960_asr_ls960.pth",
    "488fd4f16de84438ffc945334278c1b9fb9b7159a806c1080b16111a958c945d", 377664473, "wav2vec2")
HTDEMUCS_YAML = "models: ['955717e8']\n"  # the bag definition shipped in demucs/remote/htdemucs.yaml

ALLOWED_HOSTS = frozenset({
    "www.python.org", "files.pythonhosted.org", "download.pytorch.org", "download-r2.pytorch.org",
    "dl.fbaipublicfiles.com",
})

_LOCK_RE = re.compile(
    r"^(?P<name>[A-Za-z0-9_.-]+)==(?P<ver>\S+) @ (?P<url>https://\S+) --hash=sha256:(?P<sha>[0-9a-f]{64})"
    r"\s+# size=(?P<size>\d+)\s*$")


def lock_path() -> Path:
    base = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parents[2]))
    return base / "packaging" / "requirements-autosync.lock"


def parse_lock(text: str) -> list[Artifact]:
    """Wheels from the hash-locked requirements file. Any malformed line is an error (no silent skips)."""
    out = []
    for n, line in enumerate(text.splitlines(), 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        m = _LOCK_RE.match(line)
        if not m:
            raise ValueError(f"lock line {n} malformed")
        fname = m.group("url").rsplit("/", 1)[1].replace("%2B", "+")
        if not fname.endswith(".whl") or "/" in fname or "\\" in fname or ".." in fname:
            raise ValueError(f"lock line {n}: not a wheel")
        out.append(Artifact(fname, m.group("url"), m.group("sha"), int(m.group("size")), "wheel"))
    if not out:
        raise ValueError("lock file is empty")
    return out


def all_artifacts(lock_text: str | None = None) -> list[Artifact]:
    text = lock_text if lock_text is not None else lock_path().read_text(encoding="utf-8")
    return [PYTHON_EMBED, PIP_WHEEL, *parse_lock(text), HTDEMUCS, WAV2VEC2]
