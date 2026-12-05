"""Phonetic evidence: CTC character posteriors of the separated vocals (WAV2VEC2_ASR_BASE_960H, English
characters, 50 frames/s), and per-line expected character profiles to match them against.

The model is only ever loaded in the separation worker process (backend.align.sepworker) or by the QA
harness. The app process only does the numpy matching. Weights are cached locally (no network).

Feature keys (EVAL.md `phon_post`): `phon_post` float16 (frames x 29 softmax), `phon_fps` = 50,
`phon_labels` = the label string below (index 0 = CTC blank, 1 = word separator '|').
"""

from __future__ import annotations

import re

import numpy as np

LABELS = "-|ETAONIHSRDLUMWCFGYPBVK'XJQZ"
PHON_FPS = 50
BLANK, SEP = 0, 1
_IDX = {c: i for i, c in enumerate(LABELS)}

_models: dict = {}


def _load(device: str = "cuda", half: bool = False):
    key = (device, half)
    if key not in _models:
        import torchaudio
        m = torchaudio.pipelines.WAV2VEC2_ASR_BASE_960H.get_model().to(device).eval()
        _models[key] = m.half() if half else m
    return _models[key]


def posteriors(vocals: np.ndarray, sr: int, device: str = "cuda", chunk_s: float = 10.0, half: bool = False) -> dict:
    """Separated vocals (mono float) -> {phon_post (T x 29 float16, softmax), phon_fps, phon_labels}.
    Processed in chunk_s pieces (1 s context each side) to bound GPU memory."""
    import torch
    import torchaudio
    model = _load(device, half)
    x = torch.from_numpy(np.ascontiguousarray(vocals, dtype=np.float32))
    if sr != 16000:
        x = torchaudio.functional.resample(x, sr, 16000)
    # vocals from Demucs are quiet in gaps; normalise loudness like ASR training data
    peak = float(x.abs().max()) if x.numel() else 0.0
    if peak > 0:
        x = x / max(peak, 1e-4) * 0.5
    n = x.numel()
    hop = 320  # 20 ms at 16 kHz
    total = n // hop
    out = np.zeros((total, len(LABELS)), np.float32)
    out[:, BLANK] = 1.0
    step = int(chunk_s * 16000)
    ctx = 16000
    with torch.inference_mode():
        for a in range(0, n, step):
            lo, hi = max(0, a - ctx), min(n, a + step + ctx)
            seg = x[lo:hi].to(device).unsqueeze(0)
            if half:
                seg = seg.half()
            if seg.shape[1] < 800:
                continue
            em, _ = model(seg)
            p = torch.softmax(em[0].float(), dim=-1).cpu().numpy()
            f0 = (a - lo) // hop
            f1 = f0 + min(step, n - a) // hop
            dst0 = a // hop
            m = min(f1, p.shape[0]) - f0
            if m > 0:
                out[dst0:dst0 + m] = p[f0:f0 + m]
            del em
    if device == "cuda":
        torch.cuda.empty_cache()
    return {"phon_post": out.astype(np.float16), "phon_fps": PHON_FPS, "phon_labels": LABELS}


# ====================================================================== lyrics side

def tokens(text: str | None) -> list[int]:
    """Character label indexes of a lyric line (letters and apostrophes; words separated by '|')."""
    if not text:
        return []
    words = re.findall(r"[A-Za-z']+", text.upper())
    out: list[int] = []
    for w in words:
        if out:
            out.append(SEP)
        out.extend(_IDX[c] for c in w if c in _IDX)
    return out


def line_profiles(text: str | None, parts: int = 3) -> np.ndarray:
    """(parts x 29) expected character distribution for each consecutive part of the line (blank and
    separator excluded, rows sum to 1; zeros when the line has no letters)."""
    tk = [t for t in tokens(text) if t > SEP]
    prof = np.zeros((parts, len(LABELS)))
    if not tk:
        return prof
    for k in range(parts):
        a, b = len(tk) * k // parts, max(len(tk) * (k + 1) // parts, len(tk) * k // parts + 1)
        for t in tk[a:b]:
            prof[k, t] += 1.0
        s = prof[k].sum()
        if s > 0:
            prof[k] /= s
    return prof
