"""Global lyric-to-audio alignment (sync-v2, shadow mode by default).

Aligns the whole LRC line sequence to the captured audio features at once and returns a piecewise monotonic
mapping t_media = f(t_lyrics) (constant offset for intros, separate segments for cut / edited videos) with a
calibrated confidence. Pure numpy; Demucs output is produced by the caller (backend.autosync) and handed in
as a vocal dB envelope indexed by media time.

Modules:
  features  - feature preparation (vocal activity, phrase onsets), media-time feature store, npz loader
  template  - lyrics template (sung spans, gaps, onsets) from LRC lines
  engine    - (line, offset) dynamic programming, segment fit, decoy-calibrated confidence, refinement
  live      - per-track-generation runner used by AutoSync (shadow / on)
  synth     - synthetic features for tests (independent generative model, not the template)
  evaluate  - offline CLI: python -m backend.align.evaluate <features.npz> <lrc.json>
"""

from .engine import AlignResult, Segment, align
from .features import FeatureTrack, load_npz
from .template import build_template

__all__ = ["AlignResult", "Segment", "align", "FeatureTrack", "load_npz", "build_template"]
