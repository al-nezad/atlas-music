# Atlas Music sync evaluation — spec (2026-12-05, autonomous run while user sleeps)

Branch: `sync-v2` (baseline tag `baseline-v1.2` = what the user last saw). Nothing merges to `main` unless it
beats the baseline on these benchmarks. Hard rule 0 (PROTOCOL.md): lyrics follow the exact media playing.

## Facts already measured
- GSMTC clock is accurate: Edge/YouTube extrapolated position vs fresh position after a pause: +29 ms error
  after 85 s. Errors come from lyric data / version choice / word estimation / auto-sync, not the clock.
- Demucs htdemucs vocals + onset matching: median LRC line bias ≈ +90…180 ms on 3 songs; CTC speech aligners
  (wav2vec2, MMS_FA) unreliable on singing (confidence 0.1–0.3).
- No dataset downloads allowed (user). Only: LRCLIB API (throttled, cached), live playback on this PC.

## Benchmarks
### B1 — Word-timing estimator (offline, no audio), ≥ 1000 songs
Ground truth: LRCLIB records with `hasWordSync` (lyricsfile words[].start_ms). Predictor: the real
`frontend/renderer/estimate.js` (run under node) given only the line times. Metrics: word-onset MAE, P50/P90,
% within 100/200/300 ms. Split by song: 70 % dev / 30 % held-out (fixed seed). Tune only on dev.

### B2 — Version selection (offline, metadata), ≥ 1000 songs
For each song query LRCLIB candidates; measure timing clusters (line-start agreement), how often the chosen
candidate disagrees with the duration-closest cluster, word-sync re-timing success, not_found rate.

### B3 — Live sync (real audio on this PC)
Harness plays a YouTube video per song in a **separate Edge profile** (`--user-data-dir=C:\PC\atlasmusic\.eval\edge-profile`,
`--autoplay-policy=no-user-gesture-required`), pauses any other GSMTC session first, runs the real
`backend` pipeline headless (LyricsService + AutoSync) for ~75–120 s, logs JSONL, closes only windows it opened.
Pairs per song when possible: (a) audio/"Topic"/lyric-video upload (≈ album timing) and (b) official music video.
**Reference truth** for (b) = LRC album timing + Δ where Δ = audio-to-audio alignment between the captured
features of (a) and (b) (cross-correlation of onset/chroma envelopes — robust, independent of lyrics).
Metrics: line-start error vs reference, auto-sync lock rate, false-lock rate (locked offset off by > 300 ms),
time-to-lock, % lines within 100/200/300 ms.

## Storage / privacy rules
- Never write raw audio to disk. Store only features in `C:\PC\atlasmusic\.eval\features\<case>.npz`:
  `t0_media_ms`, `fps` (100), `vocal_env` (Demucs vocals RMS, float16), `onset_env` (vocal-band spectral flux,
  float16), `mix_env` (mix RMS), `chroma` (12×N at 10 Hz, float16), optional `phon_post` (CTC posteriors, float16).
- `.eval/` is gitignored. JSONL results: `.eval/results/*.jsonl` (append-only, resumable by case id).
- Mute gate: before each live case read endpoint mute + loopback RMS; if the system is muted AND loopback is
  silent while media plays → stop live runs, log `MUTED_CAPTURE_SILENT`, continue offline work. Never unmute.
- Keep awake: harness calls `SetThreadExecutionState(ES_CONTINUOUS|ES_SYSTEM_REQUIRED)` while running.
- Throttle LRCLIB ≤ 1 req / 1.2 s, on-disk cache, back off on 429. YouTube search page fetch ≤ 1 / 5 s.
