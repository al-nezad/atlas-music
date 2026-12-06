# Atlas Music — frozen contract v1.0

Owner: lead. **No agent edits this file or `frontend/index.html` / `frontend/core/`.** Need a change → write it in your final report.

## Product

Windows desktop app. User plays music in **any** player (Spotify desktop, YouTube in Edge/Chrome, VLC…).
The app reads the current track + playback position from Windows GSMTC, fetches time-synced lyrics from
LRCLIB, and draws them as an animated **constellation** (each word = glowing star, thin lines between
stars, current word/line lights up). English songs only in v1.

Hard rules (non-negotiable):
0. **Lyrics follow the exact media the user is playing** (that video/recording, with its intro/outro/edits), never
   the album version's timing. Timing correctness beats word-sync richness. (User rule, 2026-12-05.)
1. **Never fabricate timing.** No evenly-spread words. `line_synced` → highlight whole line only.
   `unsynced` → show text, no highlight.
2. **Never show the wrong song's lyrics.** Uncertain match → `not_found`.
3. **Backend owns time, frontend owns animation.** JS never invents timestamps or durations.
4. GUI thread never blocks on network or WinRT.

## Stack (frozen)

Python 3.13 (`.venv`), pywebview 6.2 (WebView2), pywinrt (`winrt.windows.media.control`), requests, PyYAML
(`yaml.safe_load` only), stdlib `sqlite3`. Frontend: plain ES modules, Canvas 2D, no frameworks, no CDN,
no network from JS.

## Repository layout & ownership

| Path | Owner |
|---|---|
| `contracts/` (this file, `fixtures/`) | lead (frozen) |
| `frontend/index.html`, `frontend/core/*` | lead (frozen): bus, store, clock, bridge, mock, main |
| `backend/` , `tests/backend/` | **Backend agent** |
| `frontend/renderer/` | **Renderer agent** |
| `frontend/ui/` | **UI agent** |
| `app/`, `run.py`, `tests/app/` | **Integration agent** |
| `security/` | **Security agent** (review only, writes `security/AUDIT.md`) |

## Message envelope (both directions)

```json
{"protocol":"1.0","type":"event|command|response","name":"track.changed",
 "request_id":null,"timestamp":1796430000000,"payload":{}}
```
`timestamp` = Unix ms. All payloads JSON primitives only.

## Python → JS events

Delivered by `window.evaluate_js("window.__APP__.receive(" + json.dumps(msg, ensure_ascii=True) + ")")`.
Never build JS by string-concatenating untrusted text any other way.

**Ready signal:** Python must not call `evaluate_js` until JS has sent its first `app.get_state` command
(JS sends it right after `pywebviewready`). Until then events are only stored as "latest payload per event
name"; the `app.get_state` response carries that snapshot, then live delivery starts. A page reload resets
this. Load the page through pywebview's HTTP server (`webview.start(http_server=True)`) — ES modules do not
load from `file://`. Proven working pattern: `scratch/spike.py`.

### `track.changed`
```json
{"track_id":"t-9f2c…","title":"Starboy","artist":"The Weeknd","album":"Starboy",
 "duration_ms":230000,"source_app":"Spotify.exe","artwork":"data:image/jpeg;base64,…"}
```
`track_id`: new id for each new track instance (hash of source_app+artist+title+duration + counter).
`artwork`: `data:image/jpeg|png;base64,…` ≤ 1.5 MB decoded, magic bytes checked, else `null`.
`duration_ms`: int or `null` if unknown. Payload `null` (whole payload) = nothing playing.

### `lyrics.loaded`
```json
{"track_id":"t-9f2c…","status":"word_synced","source":"lrclib",
 "match":{"lrclib_id":7725680,"artist":"…","title":"…","score":0.94},
 "lines":[{"id":0,"text":"Hello world","start_ms":12000,"end_ms":14500,
           "words":[{"id":0,"text":"Hello","start_ms":12000,"end_ms":12800},
                    {"id":1,"text":"world","start_ms":12800,"end_ms":14500}]}]}
```
`status` ∈ `loading | word_synced | line_synced | unsynced | instrumental | not_found | error`.
- `word_synced`: every line has `words` (word `end_ms` = next word start; last word end = line `end_ms`).
- `line_synced`: `words: []` on every line. Line `end_ms` = next line start; last line end = duration (or start+5000).
- `unsynced`: `start_ms`/`end_ms` are `null`, `words: []`.
- `loading | instrumental | not_found | error`: `lines: []`, `match: null`.
Word `text` has trailing spaces stripped. Lines sorted by `start_ms`; empty-text LRC lines dropped.
JS must drop `lyrics.loaded` whose `track_id` ≠ current track.

### `clock.sync`
```json
{"track_id":"t-9f2c…","position_ms":45000,"anchor_unix_ms":1796430000000,
 "rate":1.0,"status":"playing","seq":42,"kind":"snap|slew"}
```
Meaning: at Unix time `anchor_unix_ms` the media position was `position_ms`. JS extrapolates
`pos = position_ms + (Date.now() - anchor_unix_ms) * rate` while `status=="playing"`, frozen otherwise.
`kind:"snap"` (seek, track change, pause/resume, error > 350 ms) → JS jumps. `"slew"` → JS eases over 400 ms.
Backend sends on every discontinuity/correction ≥ 40 ms, on status change, and a heartbeat every 2 s.
JS drops messages with `seq` ≤ last seen.

### `playback.state`
```json
{"track_id":"t-9f2c…","status":"playing","can_play_pause":true,"can_next":true,
 "can_previous":true,"can_seek":false}
```
`status` ∈ `playing | paused | stopped | changing | unknown`.

### `app.state`
`{"status":"starting|ready|no_session|error","message":null}`

### `settings.changed`
`{"offset_ms":0,"mode":"full","always_on_top":false}` (full settings object every time)

### `app.error`
`{"code":"LRCLIB_NETWORK_ERROR","message":"Could not reach lyrics server","recoverable":true}`

## JS → Python commands

JS: `await window.pywebview.api.send_command(JSON.stringify(envelope))` → returns JSON string of a
`response` envelope with same `request_id`: payload `{"ok":true,"error":null,"data":{…}}` or
`{"ok":false,"error":"INVALID_ARGUMENT","data":null}`. Unknown name → `UNKNOWN_COMMAND`.

| name | payload | notes |
|---|---|---|
| `app.get_state` | `{}` | `data` = `{track, lyrics, clock, playback, app, settings}` (latest payload of each event) |
| `player.toggle_play_pause` | `{}` | |
| `player.next` / `player.previous` | `{}` | |
| `player.seek` | `{"position_ms":int}` | only if `can_seek` |
| `lyrics.retry` | `{"track_id":str}` | ignore if not current |
| `settings.update` | `{"key":str,"value":any}` | keys: `offset_ms` int −60000..60000 (coarse ±1 s keys for long video intros); `always_on_top` bool. Validated; emits `settings.changed` |
| `window.set_mode` | `{"mode":"full"\|"mini"}` | full ≈ 1100×700; mini ≈ 460×260 + always-on-top |
| `window.minimize` / `window.close` | `{}` | |

Offset convention: `lyricsPos = mediaPos - offset_ms` (positive = lyrics later). Applied in JS clock only.

Error codes: `INVALID_ARGUMENT, UNKNOWN_COMMAND, SESSION_NOT_FOUND, NOT_SUPPORTED, WINDOW_OPERATION_FAILED, INTERNAL_ERROR`.

## Python module interfaces

```python
# backend/service.py  (Backend agent)
class LyricsService:
    def __init__(self, emit: Callable[[str, dict | None], None], cache_dir: Path): ...
    def start(self) -> None          # starts own asyncio loop in a daemon thread
    def stop(self) -> None           # idempotent, joins within 2 s
    def command(self, name: str, payload: dict) -> dict   # thread-safe; player.*, lyrics.retry,
                                     # app.get_state(partial: track/lyrics/clock/playback/app)
                                     # returns {"ok":bool,"error":str|None,"data":dict|None}
```
`emit(name, payload)` is called from the backend thread; the integration layer makes it thread-safe.
Settings + window commands are handled by `app/`, not backend.
Settings file: `%APPDATA%\AtlasMusic\settings.json`. Cache: `%LOCALAPPDATA%\AtlasMusic\cache.sqlite3`.

## JS module interfaces

```js
// frontend/renderer/constellation.js  (Renderer agent) — default canvas renderer
export function createConstellation(canvas) {
  return {
    setTrack(track /* track.changed payload or null */) {},
    setLyrics(lyrics /* lyrics.loaded payload or null */) {},
    frame(lyricsPosMs /* number|null */, playing /* bool */, dtMs /* number */) {}, // every rAF
    resize(cssWidth, cssHeight, dpr) {},
    setMode(mode /* "full"|"mini" */) {},
    destroy() {},
  };
}

// frontend/ui/ui.js  (UI agent)
export function mountUI(root /* #ui element */, ctx) {}
// ctx = { store, bus, send(name, payload) -> Promise<responsePayload>, clock }
// store.get() -> {track, lyrics, clock, playback, app, settings, error, connected, mock}
// store.subscribe(fn(state, changedKey)) -> unsubscribe
// bus.on(name, fn) / bus.off ; clock.lyricsPosMs() -> number|null ; clock.playing -> bool
```
`index.html` has `<canvas id="stage">` (full-bleed, z 0) and `<div id="ui">` (z 1, pointer-events none
except children that set `pointer-events:auto`). Window drag region: elements with class
`pywebview-drag-region`.

## Visual design (frozen tokens)

Background `#08080D`. Accent crimson core `#FF244F`, glow `#B00035`. Upcoming words soft white
`rgba(240,236,232,.75)`; past words muted crimson 30 % opacity. Font: `"Segoe UI Variable", "Segoe UI", sans-serif`.
Window chrome: thin glowing crimson frame (1px, outer glow), rounded 10 px.

## Dev / mock mode

Serve repo root: `python -m http.server 5178` → `http://localhost:5178/frontend/index.html?mock=word|line|unsynced|none|nosession`.
Without `window.pywebview`, `core/mock.js` replays `contracts/fixtures/*.json` with a fake clock and answers commands.

---

# v1.1 amendments (2026-12-05, user feedback) — these override v1.0 where they conflict

## A. Stars are born one by one (all modes)
User feedback from the reference reel: **nothing is pre-drawn.** A word's star + label does not exist on screen
until its moment; the constellation *builds up* as the song plays.
- `word_synced`: word `i` appears at its `start_ms` (birth animation ~250 ms: spark flash, then label fades in;
  the link from the previous word's star draws itself toward the new star). Upcoming words are **invisible**
  (the v1.0 "next line fades in 600 ms early" preview is removed). Past words stay, dimming with age; old
  lines drift out of frame as the camera follows. On seek backwards, words after the new position disappear.
- `line_synced`: at the line's `start_ms` its words are born in a quick cascade (≤ 60 ms apart, whole line
  visible within 400 ms) — a draw-in effect, deliberately much faster than singing so it does not pretend
  to be word timing.
- `unsynced`: unchanged (static readable constellation, no highlight).

## B. Fullscreen mode
`window.set_mode {"mode":"fullscreen"}` → true OS fullscreen (pywebview `toggle_fullscreen`). Exit via
`window.set_mode {"mode":"full"|"mini"}` (back to the mode before fullscreen). Keys: **F11** toggles,
**Esc** exits. `settings.changed.mode` reports `"fullscreen"` while active; the **persisted** mode is never
`fullscreen` (restart opens in the last windowed mode). `body[data-mode="fullscreen"]`.
Look: background pure **`#000000`**, no tint/vignette colour (sparse faint dust allowed), stars born one by one,
no window frame; UI chrome hidden, shown briefly on mouse move (auto-hide after 2 s).
**Screen border glows with the beat** (see C).

## C. `audio.pulse` event (Python → JS, ~30 Hz, only while mode == "fullscreen")
```json
{"level":0.42,"bass":0.61,"beat":true,"strength":0.8,"seq":1234}
```
`level` = smoothed loudness 0..1 (auto-gain normalised), `bass` = smoothed 40–150 Hz energy 0..1,
`beat` = true on the frame a bass onset is detected (refractory ≥ 150 ms), `strength` 0..1.
Source: WASAPI loopback of the default output device via **PyAudioWPatch** (installed in .venv; `soundcard`
crashes on Py 3.13 — do not use). Analysis in memory only: **no audio is stored, logged or sent anywhere.**
Capture runs only while fullscreen is active; stops within 1 s after leaving. If capture fails → no pulses
(renderer falls back to a slow steady breathing glow) + one `app.error` `{code:"AUDIO_UNAVAILABLE",recoverable:true}`.
Delivery is lossy: only the latest pulse matters; never queue a backlog. JS: store does **not** keep pulses
(no subscriber notifications at 30 Hz); `bus.emit('audio.pulse', p)` → `main.js` → `renderer.pulse(p)`.

## D. Interface additions
- Renderer: `setMode("full"|"mini"|"fullscreen")`, new `pulse(p /* audio.pulse payload */)`.
- Backend: `backend/audio.py` → `class AudioPulse: __init__(emit); start(); stop()` (own thread; idempotent;
  stop joins ≤ 1 s; reopens the device if the default output changes; never raises into caller).
- Integration starts/stops `AudioPulse` on entering/leaving fullscreen.
- Mock: `?mock=word&mode=fullscreen` starts in fullscreen-look with synthetic 120 BPM pulses.

## A2. One line on screen at a time (user feedback, overrides "past words persist" in §A)
Only the **current lyric line** is on screen. Its words are born one by one (§A). The finished line stays
fully visible (dimmed past words) until the **next line's first word is born**; at that moment the old line
dissolves (stars + labels + links fade/scatter out over ~400 ms) and is then gone — no older lines remain
anywhere on screen. Gaps: the finished line stays through short gaps; in long gaps (> 5 s) it fades per the
instrumental rules. Seek: show only the line containing the new position (its already-sung words).
Applies to full, mini and fullscreen. `line_synced`: same, with the ≤ 60 ms cascade. `unsynced`: unchanged.

## A3. Estimated word reveal for `line_synced` (user request, overrides the ≤ 60 ms cascade in §A/§A2)
User explicitly wants stars born word by word for line-synced songs too. Allowed **only as a renderer-side
visual estimate** — the lyrics payload is unchanged (no fabricated `words[]` in data; backend untouched).
- Per line: weight each word by estimated syllables (vowel groups, min 1) + small extra after `,` `.` `?` `!`.
- Reveal span = `min(0.85 × line duration, Σ syllables × 330 ms)`; minimum 120 ms per word; first word is
  born exactly at the line's `start_ms` (that time is real). Long lines/gaps therefore don't stretch words.
- Each word is born at its estimated time with the normal birth animation; the "active" (red-dot) word is
  the latest born. Handover/dissolve rules of §A2 unchanged.
- UI must label this honestly: status chip "Line sync · words estimated" (tooltip: "This song only has
  line timing; word moments are estimated"). `word_synced` songs keep real word times.

## A4. YAML loading (bug fix, 2026-12-05)
`yaml.safe_load` applies YAML 1.1 implicit typing to lyric text (`no`→False, `yes`→True, `12:30`→750,
`0x10`→16). Lyricsfile YAML must be parsed with `yaml.load(src, Loader=yaml.BaseLoader)` (every scalar stays
the original string; constructs only str/list/dict — safe). Numeric fields are converted explicitly with
strict integer parsing. Never `yaml.load` with any other Loader.
Dependencies: `requirements.txt` is hash-locked (`scripts/lock_requirements.py`); install with `--require-hashes`.

## A5. Auto-sync (audio-locked timing) — fixes "words come before the singer"
Measured on a live song (Demucs vocal separation + phrase-onset matching): LRC line starts were on median
**~180 ms early** vs the real vocal onsets (MAD ~275 ms, some lines 1 s+); CTC speech aligners (wav2vec2 /
MMS_FA) were unreliable on sung vocals (confidence 0.1–0.3) → not used for word timing in v1.2.
- Backend `backend/autosync.py` `class AutoSync(emit, get_track_lines)`: own thread; keeps a rolling ~25 s
  loopback ring buffer (WASAPI via PyAudioWPatch, in memory only, never stored/logged/sent) while a track is
  playing and setting `auto_sync` is true. Every ~8 s (after ≥ 2 lines elapsed) runs Demucs `htdemucs` on the
  last ~20 s on CUDA (CPU fallback: skip separation, use vocal-band energy of the mix, lower confidence),
  detects vocal phrase onsets, matches each elapsed LRC line start (media-time) to the nearest onset in
  [−1.0, +1.5] s, and keeps per-track deltas. Robust estimate: median of ≥ 4 deltas with MAD ≤ 350 ms and
  ≥ 50 % of lines matched → `auto_offset_ms` = round(median), clamp ±1500. Update emitted only if it changes
  by ≥ 40 ms; new tracks start at 0 (or the cached value for that LRCLIB id + duration bucket).
- Event `sync.auto` (Python→JS): `{"track_id":"…","offset_ms":180,"confidence":0.0..1.0,"lines":8,"state":"measuring|locked|unavailable"}`.
  Same sign convention as user `offset_ms` (positive = lyrics later). JS: `lyricsPos = media − offset_ms(user) − auto_offset_ms`,
  auto offset changes are slewed over 800 ms (no jumps).
- Setting `auto_sync` bool (default **true**), via `settings.update`; persisted. When false: no capture for sync,
  `auto_offset_ms` = 0.
- Cache: store the final per-track auto offset (+ per-line deltas for replays) in the lyrics cache.
- Privacy: UI shows a small "Auto-sync" indicator while listening; toggle in settings/offset panel.

## A6. Version-safe matching + wide auto-sync (bug: Pitbull "Rain Over Me" video, lyrics ~5–10 s early)
Cause: best identity match was the video-timed LRC (#9084870, 234 s, first line 10.33 s, line sync); the
word-sync tie preference (±0.03) switched to an album-timed entry (#29667344, 233 s, first line 0.31 s).
1. A candidate may only replace the best-identity candidate for word sync if its **timing agrees**: match
   lines by normalized text, median Δ of line starts ≤ 250 ms with MAD ≤ 150 ms. If Δ is consistent but
   larger, **re-time** its words onto the best candidate's lines (word offsets relative to their line start,
   clipped to the target line span) → `word_synced` with the best candidate's timing. Otherwise keep the best
   candidate (line_synced, estimated words). Never mix timings silently.
2. AutoSync wide search: if the LRC duration differs from the media duration by > 1.5 s, or LRCLIB candidates
   disagree on timing, or fine matching stays at conf 0 for 3 runs → coarse search: normalized cross-correlation
   of the separated-vocal activity envelope vs the LRC singing mask over lag −3 s … +max(15 s, |Δduration|+5 s);
   accept peak if it beats the best non-adjacent peak by ≥ 15 %; then fine onset matching around it. Clamp
   for this case ±20 s (normal ±1.5 s).

## A7. Sync states + provenance (sync-v2)
`sync.auto.state` gains `"provisional"` (lyrics shown with the provisional offset; UI shows "Syncing…",
renderer unchanged) between `measuring` and `locked`. If a provisional alignment is later rejected the backend
emits offset 0 / `measuring` and the UI may briefly fade word highlighting. `lyrics.loaded` gains
`timing_source` ∈ `word_synced_lrc|line_synced_lrc|lyricsfile|acoustic_alignment|syllable_estimate` (per payload;
frontend may ignore). Proposed later: `sync.map` (piecewise segments) — not yet frozen.

## A8. Desktop app packaging + lifecycle (v1.0.0, modelled on C:\PC\desk_cat)
Decisions (user, 2026-12-06): core installer small; Auto-sync pack downloaded on first use; window X button
**minimizes to the taskbar** (does not quit); repo will go public with GitHub Releases + in-app update check.
- **Core exe**: PyInstaller `AtlasMusic.exe` (benchmark onefile vs onedir; pick onefile unless cold start > 2.5 s),
  NO torch/demucs/numpy-heavy inference inside. Inno Setup per-user installer `AtlasMusic-Setup.exe`
  (`%LOCALAPPDATA%\Programs\Atlas Music`, Start menu, optional desktop + "Start with Windows", uninstaller,
  AppMutex = the app's single-instance mutex). WebView2 runtime check with a friendly message.
- **Tray icon** (star) + menu: Show Atlas Music · Auto-sync on/off · Power profile ▸ Performance/Balanced/Battery ·
  Start with Windows · Check for updates · Exit. Close (X) and Alt+F4 → minimize to taskbar;
  "Exit" in the tray menu quits.
- **Settings** additions (persisted, validated): `power_profile` ∈ performance|balanced|battery (default balanced),
  `start_with_windows` bool, `check_updates` bool (default true). Renderer: balanced/performance 60 fps,
  battery 30 fps (`renderer.setPower`).
- **Auto-sync pack** (`%LOCALAPPDATA%\AtlasMusic\Runtime\<pack_version>\`): python.org embeddable CPython 3.13
  + pip + hash-locked `requirements-autosync.txt` (torch cu126 from download.pytorch.org, demucs …) + model weights,
  every download SHA-256 pinned, resumable, atomic (temp dir → rename), disk-space check, removable. Only offered
  when an NVIDIA GPU is present (else Auto-sync shows "needs an NVIDIA GPU" and the app uses LRC timing + nudges).
  The inference worker runs with the pack's python.exe and the worker source shipped as data in the core.
  Dev mode (running from source with a venv that has torch) uses the venv directly. New events/commands:
  event `autosync.pack` `{"state":"absent|unsupported|downloading|installing|ready|error","progress":0..1,
  "bytes_done":int,"bytes_total":int,"message":str|null}`; commands `autosync.pack_install {}`,
  `autosync.pack_cancel {}`, `autosync.pack_remove {}`.
- **Lifecycle**: window minimized/hidden → stop rendering, stop new inference immediately, terminate the worker
  after 45 s (balanced; 120 s performance; 20 s battery); restore → cached alignment first. Battery profile:
  inference only until first lock, beat border off.
- **Alignment cache**: key = LRCLIB id + lyrics content hash + media duration bucket + model/aligner version;
  restore cached offset/segments as `provisional` within ≤ 250 ms, then verify sparsely (run-to-run noise ±100 ms).
- **Updates**: on start (if `check_updates`) query GitHub Releases latest for al-nezad/atlas-music, compare
  VERSION; show a small "Update available" item (tray + settings) linking to the release page — never auto-install.
- **A8 additions:** `app.state` payload gains `"version":"1.0.0"` (from VERSION). New command `app.open_release_page {}`:
  opens ONLY the release URL obtained by the backend's own update check (https://github.com/al-nezad/atlas-music/releases/…,
  host/path validated); never a URL supplied by the page. No-op (`ok:false NOT_SUPPORTED`) when no update is known.

## A9. Intro gate — never show lyrics before the singer (v1.0.2, user P0; ChatGPT review 2026-12-06)
"The playback clock decides when lyrics advance; the sync engine decides when lyrics may appear."
- New `sync.auto.state` **"waiting_vocals"** (offset 0, plus `"gate":{"lrc_first_ms":int,"window_end_ms":int}`):
  emitted at track start (and after a seek to before the first lyric line) whenever audio capture is possible
  (with or without the Auto-sync pack). While it holds, the frontend shows NO lyric stars (ambient sky +
  UI text "Waiting for vocals…").
- **Model-free vocal-onset gate** (numpy on the loopback, CPU < 3 % of a core, no pack needed): 25 ms frames,
  10 ms hop, 16 kHz mono; features 300–3400 Hz band energy vs rolling baseline (+5 dB), spectral flatness
  0.08–0.65, harmonicity, flux; combined score with hysteresis; "sustained" = ≥ 400 ms active within 600 ms.
- **Duration-gap prior** D = media_len − lrc_len (weight up for titles with Official Video/MV/Music Video).
- Release rules (first that applies): (1) a provisional/locked aligner offset exists → use it (normal states);
  (2) sustained vocal onset t_v within [lrc_first − 3 s, lrc_first + max(D,0) + 5 s] → provisional offset
  = t_v − lrc_first (clamped to that window), state "provisional", `reason:"vocal_onset"`; (3) failsafe: if
  media position passes lrc_first + max(D,0) + 8 s with no onset → release with album timing (offset 0,
  state "measuring"/"unavailable" as before). Never hold lyrics longer than that.
- With the pack: Gaussian prior centred on the onset/D estimate (σ ≈ 4 s, 8 s if weak) added to the aligner
  score; first coarse attempt after 2–4 s of detected vocals; full search stays the fallback.
- Metrics (B4 intro benchmark): lyrics before the first sung line = 0 occurrences; false onset < 5 %;
  provisional offset within ±500 ms.
