# Atlas Music — design notes (agreed with ChatGPT review, 2026-12-05)

Read together with `PROTOCOL.md` (which wins on any conflict).

## Verified facts

- pywinrt GSMTC works on this machine: `GlobalSystemMediaTransportControlsSessionManager.request_async()`;
  sessions expose `source_app_user_model_id` ("MSEdge", "Spotify.exe"…), `try_get_media_properties_async()`
  (artist, title, album_title, thumbnail), `get_timeline_properties()` (position, end_time, last_updated_time
  [aware UTC datetime], start_time) and `get_playback_info()` (playback_status: 4 = playing, 5 = paused,
  controls.is_*_enabled, playback_rate may be None).
- For YouTube in a browser, `artist` = channel name ("TheWeekndVEVO", "The Weeknd - Topic", random uploader)
  and `title` = video title ("The Weeknd - Starboy ft. Daft Punk (Official Video)").
- LRCLIB (`https://lrclib.net`, no key): `GET /api/get?artist_name&track_name&album_name&duration`,
  `GET /api/get/{id}`, `GET /api/search?q=` or `?track_name=&artist_name=` (≤ 20 results).
  Response fields: id, trackName, artistName, albumName, duration (s, float), instrumental, hasWordSync,
  plainLyrics, syncedLyrics (LRC `[mm:ss.xx] text`), lyricsfile (YAML string).
- `lyricsfile` YAML: `lines: [{text, start_ms, end_ms, words?: [{text, start_ms}]}]`. Words have **no end_ms**
  and carry trailing spaces (`'I '`). Word sync is common for popular songs (Blinding Lights, Levitating,
  Espresso, APT. …). Search results include covers (e.g. "Teddy Swims – Blinding Lights") → artist matters.
- Send a descriptive User-Agent: `AtlasMusic/0.1 (https://github.com/ desktop lyrics visualizer)`.

## Track matching (backend)

1. Normalize: NFKC, html.unescape, casefold; strip promo brackets via regex
   `\s*[\(\[][^\)\]]*(official|lyric|lyrics|video|audio|visuali[sz]er|4k|hd|hq|mv|m/v|remaster(ed)?( \d{4})?|explicit|clean)[^\)\]]*[\)\]]`;
   strip trailing `| …`; split `ft.|feat.|featuring|with` credits into feature list; collapse spaces.
2. YouTube-style title `A - B`: candidate (artist=A, title=B) **and** channel-derived artist
   (strip `VEVO`, ` - Topic`, `Official`, `Music`). Do not blindly cut after a hyphen for Spotify.
3. Retrieval, max 4 HTTP requests per track: `/api/get` (clean artist, title, duration) →
   `/api/search?track_name&artist_name` → `/api/search?q=artist title` → title-only search.
4. Score `S = 0.40·T + 0.30·A + 0.20·D + 0.10·F` (stdlib `difflib.SequenceMatcher` / token-set ratio;
   no extra deps). `D = max(0, 1 - |ds-dc| / max(5, 0.03·ds))`; duration unknown → renormalize weights.
5. Hard reject: duration diff > max(15 s, 8 %), title sim < 0.70, primary artist conflict without feature explanation.
6. Accept only `S ≥ 0.90` **and** margin ≥ 0.08 over best *different song* (same song/other upload is not
   a competitor). 0.75–0.90 → `not_found` in v1 (no manual confirm UI yet). Below → `not_found`.
7. hasWordSync is **not** in the score; among accepted candidates within 0.03 of best, prefer word sync,
   then synced, then plain.
8. `instrumental: true` → status `instrumental`.

## Clock (backend computes, JS interpolates)

- Anchor: `age = utcnow - last_updated_time`; `anchor_unix_ms = now_ms - age_ms`.
  age 0–2 s normal; 2–30 s accept (historical anchor; position still extrapolated); > 30 s keep existing clock
  if one exists; future ≤ 250 ms → clamp age 0; future > 250 ms → reject timestamp (use receipt time only
  if no clock exists yet, mark uncertain).
- Poll every 250 ms + subscribe to `timeline_properties_changed`, `playback_info_changed`,
  `media_properties_changed`, `current_session_changed`, `sessions_changed`.
- Error E = reported − predicted (same instant): < 40 ms ignore; 40–350 slew; > 350 snap; > 750 or
  backwards > 250 ms while playing → seek (snap). Never re-apply the same sample twice (dedupe on
  (position, last_updated_time)).
- Pause → freeze; resume → fresh snapshot, snap. Track change → new clock.
- Rate: None/≤0 → 1.0.
- User offset ±100 ms (UI buttons + `[` / `]` keys in-window; `\` resets). `lyricsPos = mediaPos - offset`.

## Session priority

1. Playing session (if several: the one that most recently *started* playing; never flip between two playing
   sessions more than once per 3 s). 2. Windows "current session" if paused. 3. Most recent paused.
4. None → `track.changed` null + `app.state no_session`.

## Constellation renderer

- Layout per line, deterministic seeded RNG (seed = track_id + line id): x advances by measured word width
  + gap 24–38 px; `y = yc + 35·sin(ω·x) + rand(±18)`; min vertical separation 24 px; collision pass moves
  words vertically, preserves left-to-right order. Wrap long lines into 2 rows. Line spacing ≥ 110 px;
  lines laid out down/diagonally through a large world so the camera travels.
- Each word = small 4-point sparkle/star dot + the word label next to it.
- Connections: sequential thin crimson (0.4–0.7 px, low alpha) between consecutive words; faint secondary
  nearest-neighbour links (max distance, ≤ 2 per star); active link 1–1.5 px glowing.
- States: past = muted crimson 30 %; active = `#FF244F` core + bloom 8–16 px, scale 1→1.25→1 over 120–180 ms;
  upcoming = soft white 65–85 %.
- Camera follows the *current line* (not each word): target puts line centre at ~55–60 % height;
  exponential smoothing k = 3.5; never jump; previous line partly visible.
- `line_synced`: whole line lights together; ambient shimmer that is **not** sequential (no left→right sweep).
- `unsynced`: static readable constellation of all lines, slow drift, no highlight; UI labels it "Lyrics not synced".
- Gaps: 0–5 s keep previous line; 5–10 s fade to 35 %; > 10 s ambient star field + slow drift; next line
  fades in ~600 ms before its start (preview, not highlighted).
- Background: `#08080D` with sparse twinkling dust; subtle vignette. Respect `prefers-reduced-motion`.
- Benchmark: 500 stars / 1000 links at 60 fps; measure frame-time p95.

## UI

Full mode: borderless window, thin crimson glowing frame, top bar (drag region, app name, mini/minimize/close),
player card bottom-left (artwork 64 px, title, artist, source app, progress bar from clock, prev/play/next),
lyrics-status chip (Word sync / Line sync / Not synced / No lyrics / Instrumental / Searching…), offset
control (−100 / value / +100 / reset). Mini mode (≈460×260, always on top): stars fill window, compact
one-line track + play/pause; hover reveals controls. States: starting, no session ("Play a song in Spotify,
YouTube or any player"), loading, not_found ("No synced lyrics found for this song"), instrumental, error
(recoverable message + Retry). Never show stack traces. Keyboard: Space play/pause, ←/→ prev/next, `[` `]` `\`
offset, M mini toggle.

## Security checklist (Security agent, ranked)

P0: js_api exposes only `send_command`; navigation locked to local app origin (block external nav, new
windows, external protocols); bridge validates name/payload types/lengths/ranges, rejects unknown;
evaluate_js only via `json.dumps(..., ensure_ascii=True)`; strict CSP in index.html (no unsafe-eval, no
remote); `yaml.safe_load` + structure/size validation; LRCLIB HTTPS fixed host, `verify` on, timeouts,
redirect host check, response cap 2 MB; artwork magic-byte + size cap; SQLite parameterized only;
cache/settings writes only under app data dirs.
P1: debug/devtools off in release; TLS verify never disabled; logging without lyrics/paths/PII; single
instance mutex; pinned deps; no `open_url`-style bridge method.
P2: no telemetry; bounded cache growth; corrupt DB/settings recovery; malformed GSMTC metadata; no
exception traces in UI.

## Definition of done

- **Backend:** GSMTC tracks sessions/playback/seek/stale samples; LRCLIB matching with thresholds,
  YAML parse, word/line/unsynced + explicit failures; clock + cache + models match PROTOCOL exactly; unit
  tests (no network, fixtures/mocks) for Spotify/YouTube metadata, wrong matches, missing lyrics, malformed
  responses, pause/resume, discontinuities.
- **Renderer:** deterministic readable constellation with collision avoidance; past/active/upcoming,
  line-synced and gap behaviour without fabricated timing; smooth line-following camera, 60 fps target;
  only consumes the frozen payloads; handles resize, missing timestamps, empty lyrics.
- **UI:** dark/crimson design system, full + mini layouts; player card, artwork, controls, window
  controls, offset control via the frozen commands; all states (starting/no session/loading/not found/
  instrumental/error); readable, keyboard accessible; verified against mock mode.
- **Integration:** pywebview shell + validated bridge + queued event delivery, GUI thread never blocked;
  lifecycle, settings, window modes, single instance; startup diagnostics (WebView2 missing); runs
  end-to-end with real GSMTC + LRCLIB; tests for bridge validation.
- **Security:** threat model + audit of every boundary above with severity, file:line, repro, fix;
  does not edit implementation files.

## Day-1 risks to design against

Wrong song match; following the wrong player when several are open; stale clock drift over 30 min;
slow lyrics (show track immediately, cached lyrics instantly); artwork missing (fallback gradient);
DPI scaling in mini mode; WebView2 startup failure; memory growth over long sessions.
