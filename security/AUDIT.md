# Atlas Music security audit

Commit audited: `3767e0f`, plus the working tree as of 2026-12-05. Auditor: Security agent (review only). No implementation file was modified.
Threat model: `security/THREAT_MODEL.md`. Proof-of-concept scripts and their captured output: `security/poc/`.
Environment: Windows 11, Python 3.13.14, pywebview 6.2.1, bottle 0.13.5, requests 2.34.2, urllib3 2.8.0, PyYAML 6.0.4.

After the PoCs ran, the existing test suites still pass:

- `python -m unittest discover -s tests/backend -t .`: 98 tests OK
- `python -m unittest discover -s tests/app -t .`: 37 tests OK

## Summary

| ID | Severity | Area | Title | Owner |
|---|---|---|---|---|
| SEC-01 | **Medium** | backend | Catastrophic regex backtracking on LRCLIB candidate names freezes the whole process (GIL held, 7 s at 16 KiB, ~99 s at 64 KiB) | backend |
| SEC-02 | Low | backend | YAML scalars raise `ValueError` (not `YAMLError`) and escape `parse_lyricsfile`; a poisoned word-sync record turns a song into a permanent `error`; YAML 1.1 coercion alters lyric text | backend |
| SEC-03 | Low | backend | Redirect host check uses `urlsplit`, requests uses urllib3: `https://evil\@lrclib.net/` passes the check but connects to `evil`; bad port raises an uncaught `ValueError` | backend |
| SEC-04 | Low | backend | GSMTC strings only lose NUL: lone surrogates crash the lookup (`UnicodeEncodeError` escapes the client) and the cache write; control and bidi-override characters reach UI and queries | backend |
| SEC-05 | Low | backend | Page-controlled metadata drives unthrottled LRCLIB lookups (11.7 req/s), evicts the user's cache, and sends any tab's media title to LRCLIB | backend |
| SEC-06 | Low | integration | pywebview's internal message names stay callable from page JS: window move, modal alert, attribute walk from `js_api=None`, Python tracebacks with paths, unescaped `value_id` in pywebview's own f-string `evaluate_js` (CSP-bypassing eval gadget) | integration |
| SEC-07 | Low | integration | Thread per bridge call plus a synchronous fsync per `settings.update`: 2000 page commands spawned 2000 Python threads and 2000 fsyncs | integration |
| SEC-08 | Low | integration | pywebview HTTP server has no Host-header check (DNS rebinding reads `frontend/`), sends `ACAO: *` on `/js_api`, logs the attacker-supplied body uid unbounded (5 MB log line); uid is a `uuid1` (MAC + time + 14 random bits) | integration |
| SEC-09 | Low | integration | Single-instance mutex squatting: any process in the session makes Atlas Music exit 0 in 0.14 s with no message and no log | integration |
| SEC-10 | Low | integration | Only direct dependencies are pinned; 11 transitive packages (including the HTTP server `bottle` and `pythonnet`) are unpinned and there are no hashes | integration |
| SEC-15 | Low | backend | `TOTAL_DEADLINE_S` is not enforced during a blocking read: a slow-drip response keeps the lookup thread blocked indefinitely (still blocked after 45 s; ~19 h for 70 KB) and the track stays `loading` | backend |
| SEC-11 | Info | lead (frozen) | CSP is effective at runtime; `style-src 'unsafe-inline'` is required by pywebview's injected `<style>` and is the only relaxation | lead / integration |
| SEC-12 | Info | backend | Cache = plaintext listening history; up to 2000 rows x 2 MiB (theoretical 4 GiB); no clear-cache control | backend / ui |
| SEC-13 | Info | lead | Dev server in `.claude/launch.json` serves the whole repo root (including `.venv`, `security/poc` output) on 127.0.0.1:5178 with no Host check; it was running during the audit | lead |
| SEC-14 | Info | integration | Minor robustness: `GET /` returns HTTP 500; `SettingsStore.update()` reports success when the save failed | integration |

Counts: Critical 0, High 0, Medium 1, Low 10, Info 4.

Note: the lead asked me to stop launching app instances during a live demo. All live-app evidence below comes from the one run of `poc_live_app.py` made before that request. Checks I could not re-run live are marked "by source". Fix code marked *sketch* has not been executed; the SEC-01 regex fix has been (see below).

**Release-blocking:** none in the strict sense. No code execution, no XSS, no bridge escape and no remote reachability were found.

SEC-01 is the one I recommend fixing before release. The fix is two lines, and the trigger only needs someone to publish a poisoned record to a public, crowd-sourced database. SEC-02, SEC-03 and SEC-04 are cheap to fix in the same change.

---

## Findings

### SEC-01: Catastrophic regex backtracking on LRCLIB candidate names (Medium)

- **Where:**
  - `backend/lrclib.py:29` (`MAX_FIELD = 64 * 1024`) and `:196-198`: names are accepted up to 64 KiB.
  - `backend/normalize.py:288-290` (`PROMO_RE`), `:292-294` (`FEAT_BRACKET_RE`), `:304-307` (`VIDEO_TAG_RE`).
  - Called for every candidate from `backend/matcher.py:121-135` (`candidate_parts` → `clean_title`) and `:52-57` (`SequenceMatcher` on the full strings).
- **Description:** `[\(\[][^\)\]]*\b(?:…)\b[^\)\]]*[\)\]]` lets the inner class match `(` and `[`. On input such as `([([([…` every bracket is a new start position, and each start backtracks over the rest of the string, so the cost is super-quadratic. LRCLIB is user-submitted. A record named `Starboy ([([…` by "The Weeknd" ranks in the search results for that song, and every user who plays it then runs `clean_title` on the name. Python's `re` engine does not release the GIL, so bridge calls, event delivery and GSMTC polling all stall in multi-second bursts. A completed lookup is cached, so a later play of the same track does not repeat the stall. It does repeat when the track changes before the lookup completes (the stalled lookup is abandoned and nothing is cached), when the result is `error`, and for every other song whose search results include the poisoned record. GSMTC titles are capped at 512 chars (`gsmtc.py:127-130`) and are cheap (6.7 ms worst case).
- **PoC:** `security/poc/poc_backend_inputs.py` section 1. Output is in `poc_backend_inputs.out.txt`:
  ```
  [    100.1 ms] clean_title LRCLIB trackName "([" * 1024 (2048 ch)
  [    406.9 ms] clean_title LRCLIB trackName "([" * 2048 (4096 ch)
  [   1604.9 ms] clean_title LRCLIB trackName "([" * 4096 (8192 ch)
  [   7179.4 ms] clean_title LRCLIB trackName "([" * 8192 (16384 ch)
  [   7860.2 ms] matcher.decide ONE poisoned candidate "Starboy ([([..." (8 KiB)
     -> worst gap of a 10 ms ticker thread: 2288 ms (GIL held by re engine)
  ```
  A full 64 KiB `([` title took **103.7 s** in a single `clean_title` call (`poc_redos_fix_check.py --full`, saved in `poc_redos_fix_check.out.txt`). The growth is roughly x4 per doubling.
  I could not verify offline whether LRCLIB limits name length when a record is published. Even a 4 KiB limit would still give a ~0.4 s stall per candidate, and there are up to 50 candidates per search.
- **Fix (backend):**
  1. In `parse_record`, cap names the way GSMTC titles are capped. Truncate, don't reject, so that legitimate long titles still match:
     ```python
     MAX_NAME = 512
     track, artist = track[:MAX_NAME], artist[:MAX_NAME]
     album = album[:MAX_NAME] if album else album
     ```
  2. Make the bracket regexes linear by excluding brackets from the inner classes:
     ```python
     PROMO_RE = re.compile(r"\s*[\(\[][^\(\)\[\]]*\b(?:" + _PROMO_WORDS + r")\b[^\(\)\[\]]*[\)\]]", re.I)
     VIDEO_TAG_RE = re.compile(r"[\(\[][^\(\)\[\]]*\b(?:official|video|…)\b[^\(\)\[\]]*[\)\]]", re.I)
     FEAT_BRACKET_RE = re.compile(r"\s*[\(\[]\s*(?:feat\.?|ft\.?|featuring|with)\s+([^\(\)\[\]]+)[\)\]]", re.I)
     ```
  3. Add a unit test that `clean_title('(['*4096)` finishes in under 50 ms.

  **Fix verified in-process** (`security/poc/poc_redos_fix_check.py`; no repo file changed). I patched the three regexes as above and re-ran the timings:
  - `([` x 32768: 103.7 s → **15.7 ms**;
  - the single-bracket `(official …` 64 KiB case: still **3.85 s** with the new regexes alone, and 0.4 ms with the 512-char cap. **The cap is what bounds the single-bracket case, so both parts are needed;**
  - `tests/backend` with the patched regexes: 98 tests OK.

### SEC-02: YAML exceptions escape the parser; poisoned word-sync record wins (Low)

- **Where:**
  - `backend/parser.py:66-71` catches only `yaml.YAMLError` and `RecursionError`.
  - `backend/parser.py:255-259` (`build_lyrics`) catches only `ParseError`.
  - `backend/lookup.py:334` has no handler.
  - `backend/service.py:586-593` turns the exception into `error`.
  - `backend/matcher.py:243-245` prefers word sync among accepted candidates.
- **Description:** PyYAML's SafeLoader raises builtin `ValueError` in two cases:
  - an implicit timestamp that is out of range, such as `2001-13-45`;
  - an int literal longer than 4300 digits, which hits Python's `int_max_str_digits`.

  Either can appear anywhere in the document, for example `meta: 2001-13-45`. The exception skips the LRC fallback and crashes `lookup()`. The service then emits `lyrics.loaded{status:error}` plus `app.error LYRICS_LOOKUP_FAILED`. `error` is never cached, so every retry fails the same way.

  An attacker who publishes an exact-match duplicate with `hasWordSync=true` is preferred over the legitimate record, because duplicates of the same song are not competitors and word sync wins the tie. That lets the attacker deny lyrics for any chosen song.

  Separately, YAML 1.1 implicit typing rewrites lyric text: `text: yes` becomes `"true"`, `text: 0x1F` becomes `"31"`, and `text: null` drops the line.
- **PoC:** `security/poc/poc_poisoned_record.py`:
  ```
  legit record only                    -> status=line_synced match={'lrclib_id': 1, ...}
  legit + poisoned word-sync record    -> lookup() RAISED ValueError: month must be in 1..12
  ```
  `poc_backend_inputs.py` section 2 shows the same for the 5000-digit int and the coercion output `['true', '31']`.
- **Fix (backend), *sketch*:**
  - Primary fix, within the frozen contract (`yaml.safe_load` only): change `parser.py:68-71` to `except Exception as e: raise ParseError(f"yaml: {type(e).__name__}") from None`. Do the same in `build_lyrics` (`except (ParseError, ValueError, TypeError, OverflowError)`), so a bad `lyricsfile` falls back to `syncedLyrics`, then plain lyrics, then the next candidate, never to `error`.
  - The text coercion needs a contract change, so it is the lead's decision: a loader without implicit resolvers, for example `yaml.load(src, Loader=yaml.BaseLoader)`, makes every scalar a string. `_int_ms` would then parse digit strings itself, and `null`, which becomes the string `"null"`, would need explicit handling.

### SEC-03: Redirect host-check parser differential; uncaught `ValueError` (Low)

- **Where:** `backend/lrclib.py:123-127` and `:170-173` (`_check_url`).
- **Description:** `_check_url` validates `urlsplit(url).hostname`, but requests/urllib3 parse the URL differently. With `Location: https://evil.example\@lrclib.net/api/get`:
  - `urlsplit` gives host `lrclib.net`, so the check passes;
  - `requests.Request(...).prepare()` gives host `evil.example`, because urllib3 ends the authority at the backslash.

  The follow-up GET therefore goes to a foreign host, and its JSON response is parsed as lyrics.

  `Location: https://lrclib.net:abc/` makes `parts.port` raise `ValueError`, which escapes as an uncaught exception and ends in `error` status. Both need lrclib.net itself, or something on its path, to emit the redirect. TLS rules out a network attacker, so this is defense in depth.
- **PoC:** `poc_backend_inputs.py` sections 4-5:
  ```
  Location='https://evil.example\\@lrclib.net/api/get'  _check_url=ALLOWED  urlsplit.host='lrclib.net'  requests.host='evil.example'
  Location='https://lrclib.net:abc/'                    _check_url=UNCAUGHT ValueError
  302 -> https://lrclib.net:abc/ (bad port)  -> RAISED builtins.ValueError: Port could not be cast to integer value as 'abc'
  ```
- **Fix (backend), *sketch*:** The LRCLIB API does not need redirects, so the simplest fix is to treat any 3xx as `LrclibResponseError("redirect refused")`. If redirects are kept:
  ```python
  def _check_url(url):
      if any(c in url for c in '\\@') or any(ord(c) < 0x21 for c in url):
          raise LrclibResponseError("bad redirect")
      try:
          host = urllib3.util.parse_url(requests.Request('GET', url).prepare().url).host
          parts = urlsplit(url); port = parts.port
      except Exception:
          raise LrclibResponseError("bad redirect") from None
      if parts.scheme != "https" or (host or "").lower() != HOST or port not in (None, 443): raise ...
  ```

### SEC-04: GSMTC strings not sanitized: lone surrogates, control and bidi characters (Low)

- **Where:**
  - `backend/gsmtc.py:127-130` (`_s` strips only NUL).
  - `backend/lrclib.py:112-120` catches only `requests.RequestException`.
  - `backend/cache.py:382-385` (sqlite bind).
- **Description:** A media session title such as `"\ud800 …"` makes `requests` raise `UnicodeEncodeError` while encoding the query. That is not a `RequestException`, so it escapes `_request`, crashes `lookup()`, and the track shows `error` with `app.error LYRICS_LOOKUP_FAILED`. `cache.put` with the same key also raises `UnicodeEncodeError`; the DB worker's catch-all swallows it.

  I did not verify whether Chromium or Edge forward an unpaired surrogate from `navigator.mediaSession` into SMTC unchanged. Other GSMTC publishers, which are native apps, can.

  BEL, ESC, CR/LF and U+202E (RLO) survive into titles. They are rendered only through `textContent` and canvas `fillText`, so there is no injection. RLO can reorder the visible title, for example to make a page's title look like a different song. The log is safe because titles are logged only at DEBUG level and with `%r`.
- **PoC:** `poc_backend_inputs.py` sections 6-7:
  ```
  _s(): len 651 -> 512; contains NUL=False, BEL=True, ESC=True, CRLF=True, RLO=True, lone surrogate=True
  requests encodes lone surrogate: RAISED UnicodeEncodeError (caught as LrclibNetworkError? False)
  put() with lone surrogate key RAISED UnicodeEncodeError: 'utf-8' codec can't encode character '\ud800' ...
  ```
- **Fix (backend), *sketch*:**
  ```python
  _BIDI = dict.fromkeys(map(ord, '\u200e\u200f\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069'))
  def _s(v, cap=512):
      if not isinstance(v, str): return ""
      v = v.encode('utf-16', 'surrogatepass').decode('utf-16', 'replace')   # pair or replace surrogates
      v = ''.join(ch if unicodedata.category(ch) not in ('Cc', 'Cs') else ' ' for ch in v).translate(_BIDI)
      return ' '.join(v.split())[:cap]
  ```
  Also, in `_request`, catch `(ValueError, UnicodeError)` around `sess.get` and raise `LrclibResponseError`.

### SEC-05: Page-driven lookup flood, cache eviction and title disclosure (Low)

- **Where:**
  - `backend/service.py:421-424` (any change of title/artist means a new track).
  - `:454-486` (`_new_track` → `_start_lyrics` with no debounce).
  - `backend/lookup.py:295-302` (cancellation is checked only between requests).
  - `backend/cache.py:269` (`MAX_ROWS = 2000`, LRU).
- **Description:** Any web page can call `navigator.mediaSession.metadata = new MediaMetadata({title})` on a timer, and the selector prefers the session that most recently started playing. Every title change starts a lookup of up to 4 requests, every completed `not_found` is cached for a day, and there is no debounce or global rate limit. The results:
  - the user's IP sends a page-chosen request stream to lrclib.net, which risks a 429 or ban;
  - the page evicts the user's 2000-row cache in minutes;
  - the page shows arbitrary text as "track title" in an always-on-top window.

  By design, any tab's media title, including private videos, is sent to a third party.
- **PoC:** `security/poc/poc_title_flood.py` drives the real `LyricsService` with the real `lookup` and `LrclibClient`, a fake GSMTC source and a fake HTTP session. Output is in `poc_title_flood.out.txt`:
  ```
  run 10 s, title changes every 250 ms poll, fake LRCLIB latency 0.05 s
    track.changed events      : 39
    HTTP requests to lrclib   : 117  (11.7 req/s)
    not_found rows written to cache: 39
  ```
  With 1.5 s latency, the rate is 4 req/s with up to 6 requests in flight.
- **Fix (backend), *sketch*:**
  - Start a lookup only after the track key has been stable for 1 s. Show the track immediately, but delay the network call.
  - Add a global token bucket, for example 20 lookups/min, beyond which new tracks get `not_found` without network access.
  - Don't cache `not_found` for browser-sourced sessions, or cap them at 10 % of `MAX_ROWS`.
  - For product/UI: consider a setting "Look up lyrics for browser tabs" or a source-app allowlist, and state in the README that titles are sent to lrclib.net.

### SEC-06: pywebview internals reachable from page JS (post-XSS amplification) (Low)

- **Where:**
  - `.venv/Lib/site-packages/webview/platforms/edgechromium.py:225-251` (`on_script_notify`, no allowlist, no origin check).
  - `webview/util.py:247-337` (`js_bridge_call`); `:264-265` is the f-string `evaluate_js` with `func_name`/`value_id` from the page; `:268-274` (`get_nested_attribute`); `:330`.
  - The `app/bridge.py:3-9` docstring claims "No object graph is reachable from JS".
- **Description:** `js_api=None` plus `window.expose(send_command)` correctly hides the app objects. However, page JS can still post any `[func_name, params, value_id]`:
  - `pywebviewMoveWindow` moves the window;
  - `_pywebviewAlert` opens a modal WinForms `MessageBox` on the GUI thread;
  - `pywebviewStateUpdate` sets attributes on `window.state`;
  - any dotted name is resolved with `getattr` starting from `None`, which reaches `NoneType`, `object` and `type` methods and calls them with JSON arguments. I found no path to code execution, because only attribute walks plus one call with JSON primitives are possible.

  Exceptions return the full Python traceback, including install paths, to the page, and log it at ERROR. `value_id` is pasted unescaped into pywebview's own `evaluate_js`. A page that has been stopped from using `eval` by CSP can therefore still run arbitrary strings, so this works as a CSP bypass gadget. All of this requires script execution in the page first, and no XSS was found (see Verified OK).
- **PoC:** `security/poc/poc_live_app.py` runs against the real window. Output is in `poc_live_app.out.json`:
  ```
  pywebviewMoveWindow_from_page : {"before": [87, 72, 1375, 875], "after": [6, 6, 1375, 875]}
  dunder_walk_from_None:__class__.__base__.__subclasses__ : {"isError": true, "name": "TypeError", ... "stack_leaks_paths": true}
  value_id_injection_into_pywebview_fstring_evaluate_js : 1      (window.__pwn set by injected code)
  ```
- **Fix (integration), *sketch* (`EdgeChrome` is the class name in `webview/platforms/edgechromium.py:58`):** Before `webview.start()`, install an allowlist in front of pywebview's dispatcher. This is a class patch, so it applies to the handler bound when the form is created:
  ```python
  import json, re
  from webview.platforms import edgechromium as _ec
  _VID = re.compile(r'^[0-9e-]{1,24}$')   # api.js: (Math.random()+"").substring(2), may contain 'e-'
  _orig = _ec.EdgeChrome.on_script_notify
  def _filtered(self, sender, args):
      try:
          m = json.loads(args.get_WebMessageAsJson())
          ok = (isinstance(m, list) and len(m) == 3 and (
                (m[0] == 'send_command' and isinstance(m[2], str) and _VID.match(m[2])
                 and isinstance(m[1], str) and len(m[1]) <= 70_000)
             or (m[0] == 'pywebviewMoveWindow' and m[2] == 'move')))   # needed by drag regions
      except Exception:
          ok = False
      if ok:
          return _orig(self, sender, args)
  _ec.EdgeChrome.on_script_notify = _filtered
  ```
  Also correct the docstring in `bridge.py`. Add a selftest check that posting `__class__` and `_pywebviewAlert` has no effect.

### SEC-07: Unbounded thread-per-call and fsync per settings update (Low)

- **Where:**
  - `webview/util.py:330-335` (new `Thread` per call).
  - `app/bridge.py:144-152`.
  - `app/settings.py:314-348` (`update` → `save` → `fsync` on every call).
  - `app/window.py:352-359` (window ops queue without a bound).
- **Description:** Page JS can issue commands as fast as it likes. The `[`/`]` handler (`ui.js:264-265`) does not ignore `e.repeat`, but the ±2000 clamp limits a held key to at most 20 writes per direction, so this is mainly the post-XSS case. Each call gets its own Python thread, and each `settings.update` does a synchronous temp-file write, fsync and rename.
- **PoC:** `poc_live_app.py`, 2000 concurrent `settings.update` from page JS:
  ```
  flood_2000_settings_update : {"ok_count": 2000, "seconds": 6.86, "python_threads_before": 7, "python_threads_peak": 2008}
  ```
- **Fix (integration), *sketch*:**
  - In `Bridge.handle`, add a semaphore (for example 16 concurrent commands) and a token bucket (for example 50 commands/s). Over the limit, return `INTERNAL_ERROR` immediately.
  - In `SettingsStore.update`, set `_dirty` and schedule `save()` on a 500 ms debounce timer. `flush()` already exists for shutdown.

### SEC-08: Loopback HTTP server hardening gaps (Low)

- **Where:**
  - `webview/http.py:42-53` (random port), `:82` (`uid = uuid1()`), `:106-120` (`/js_api/<uid>`: `ACAO: *`, logs `body['uid']` at ERROR), `:122-130` (static).
  - `app/main.py:242` (`http_server=True`).
- **Description (verified live):**
  - The server binds **127.0.0.1 only** (netstat: `TCP 127.0.0.1:14392 LISTENING <app pid>`), on a random port in 1023-65535.
  - Static files are served from `frontend/` with **no Host-header check**. A web page can reach them by DNS rebinding, but `frontend/` holds only public source and no secrets.
  - `POST /js_api/<uid>` is **inert**: pywebview 6.2.1 never populates `server.js_callback` on edgechromium. A POST with the correct uid and a `send_command` body returned an empty 200 and dispatched nothing (the window was not minimized). A wrong uid returns 405.
  - The endpoint logs the attacker-supplied `body['uid']` unbounded. A 5 MB body produced a single 5 MB record in `atlasmusic.log.1`; `RotatingFileHandler` cannot cap one record. This needs the correct path uid.
  - The uid is a time-based UUIDv1. It embeds the MAC (`0x9074ae46d4d9` in the run) and the creation time, plus 14 random bits. That is weak as a secret, but the endpoint is inert, so it does not matter today. It would matter if a future pywebview wired `js_callback`.
- **PoC:** `poc_live_app.py`, external-process section. Output is in `poc_live_app.out.json` under `external_process`, `server` and `listening_sockets_of_app_pid`.
- **Fix (integration), *sketch*:** Pass a custom server class, `webview.start(..., server=AtlasMusicServer)`. It is a copy of `BottleServer.start_server` that:
  1. registers only the static GET route;
  2. adds `@app.hook('before_request')` that aborts with 403 unless `request.get_header('Host') == f'127.0.0.1:{port}'`;
  3. sets `X-Content-Type-Options: nosniff`;
  4. uses `uuid4()` if any secret path is kept.

  Re-check this whenever pywebview is upgraded, because the `/js_api` handler would become live if `js_callback` were ever populated.

### SEC-09: Single-instance mutex squatting (Low, acceptable with a message)

- **Where:** `app/main.py:28` and `:196-200`; `app/winutil.py:67-99`.
- **Description:** Any process in the same logon session can create `Local\AtlasMusic.SingleInstance.v1` first. Atlas Music then calls `bring_to_front('Atlas Music')`, finds no window, and exits with code 0. Nothing is logged and no message is shown, so the user sees "the app doesn't start". `bring_to_front` also focuses any foreign window whose title is "Atlas Music". A same-user attacker can do worse anyway, so this is mainly a supportability issue.
- **PoC:** `security/poc/poc_mutex_squat.py`:
  ```
  squatter holds mutex: True last_error 0
  app exit code 0 after 0.14 s; stdout='' stderr=''
  log file written: False
  ```
- **Fix (integration), *sketch*:** If the mutex exists and `bring_to_front` returns False, retry for about 2 s, because the first instance may still be creating its window. Then show `message_box("Atlas Music is already running or could not start (another program holds its lock).")` and return a non-zero code. Optionally scope the name per user: `Local\Atlas Music.<user SID>.v1`.

### SEC-10: Transitive dependencies unpinned, no hashes (Low)

- **Where:** `requirements.txt:1-8`.
- **Description:** Direct dependencies are pinned with `==`. The installed transitive set is not pinned and not hashed:
  - bottle 0.13.5, the HTTP server facing loopback;
  - pythonnet 3.2.1, clr_loader 0.3.1, proxy_tools 0.1.0;
  - urllib3 2.8.0, certifi 2026.11.20, idna 3.21, charset-normalizer 3.5.3;
  - typing_extensions 4.16.0, cffi 2.1.1, pycparser 3.12.

  A fresh install can therefore pull different code. From offline knowledge, I am not aware of open advisories against these exact versions. urllib3 2.8.0 is past the 2.6.0 fix for streaming decompression bombs, and requests 2.34.2 is past the 2.32.4 `.netrc` leak fix. My knowledge of advisories published after mid-2026 is incomplete, so run `pip-audit` before release.
- **Fix:** Generate a full lock file with hashes, for example `pip-compile --generate-hashes`, or `pip freeze` plus `pip hash`, and install with `pip install --require-hashes -r requirements.lock`.

### SEC-11: CSP notes (Info)

- **Where:** `frontend/index.html:7`.
- **Description:** The policy is verified effective at runtime (see Verified OK 8). There are two relaxations:
  - `img-src data:` is needed for the artwork data URIs; the UI accepts only a strict JPEG/PNG base64 pattern.
  - `style-src 'unsafe-inline'` appears to be needed because pywebview injects a `<style>` element (`webview/js/customize.js`, used when `text_select=False`). I did not test removing it.

  pywebview's own `new Function` in `api.js` `_createApi` works because it runs inside the CDP/ExecuteScript evaluation, which the page's eval restriction does not cover. The same `new Function` called later from page code is blocked.

  Adding Trusted Types would break pywebview's `innerHTML` style injection, so don't add it without testing.
- **Optional:** Pass `text_select=True` to `create_window` and keep `user-select: none` in `ui.css`. pywebview then injects no style, and `'unsafe-inline'` could be dropped from `style-src`. Test the UI with that change.

### SEC-12: Cache privacy and size (Info)

- **Where:** `backend/cache.py:266-270`, `:373-379`, `backend/normalize.py:477-479`.
- **Description:** The keys `a|<artist>|<title>|<bucket>` and `match` form a plaintext listening history in `%LOCALAPPDATA%`, protected by the user-profile ACL. Size is bounded by 2000 rows, but each row can hold up to 2 MiB of characters, so the theoretical maximum is about 4 GiB; realistic use is about 100 MB. There is no `VACUUM` and no clear-cache action.
- **Fix:** Lower `MAX_PAYLOAD` to about 256 KiB (real lyrics are under 50 KiB). Run `VACUUM` when the file exceeds a threshold. Add "Clear lyrics cache" later.

### SEC-13: Dev server serves the whole repository (Info, dev only)

- **Where:** `.claude/launch.json:3`.
- **Description:** It runs `python -m http.server 5178 --bind 127.0.0.1 --directory C:/PC/atlasmusic`. It serves everything, including `.venv`, source, `security/poc/*.out*` and any logs copied there, with no Host check. A DNS-rebinding page can read it while it runs. It was running during this audit (two processes).
- **Fix:** Stop it when not in use. Serving the repo root is needed for mock mode, which reads `contracts/fixtures`, so keep it dev-only and never ship it.

### SEC-14: Minor robustness (Info)

- `GET /` returns HTTP 500 (`webview/http.py:122-124`: the `/` route calls `asset()` without `file`). This is cosmetic.
- `SettingsStore.update()` (`app/settings.py:314-323`) returns the new snapshot and the bridge answers `ok:true` even when `save()` failed. The UI then claims the offset was persisted. Return an error, or at least log it at WARNING (it is already logged at ERROR).

### SEC-15: Overall deadline not enforced during a blocking read (Low)

- **Where:** `backend/lrclib.py:147-167` (`_read_capped`: the deadline is checked only after a chunk arrives) and `backend/service.py:580-583` (`_lyrics_job` awaits the lookup with no timeout).
- **Description:** `iter_content(65536)` blocks until 64 KiB or EOF have arrived. If the server sends one byte every few seconds, each socket read finishes inside the 8 s read timeout. No chunk is ever yielded, so the 15 s `TOTAL_DEADLINE_S` check never runs.

  The daemon HTTP thread then blocks for as long as the drip lasts, and that track stays `loading`. Changing track starts a fresh lookup, but the blocked thread leaks. Triggering this needs lrclib.net itself or something on its path, such as a TLS-intercepting proxy the user trusts, or a pathological network.
- **PoC:** `security/poc/poc_transport_real.py` uses real requests/urllib3 against a loopback server, with `BASE` and `_check_url` patched in-process:
  ```
  drip : {'r': 'STILL BLOCKED after 45 s (TOTAL_DEADLINE_S=15.0)'}; bytes dripped so far 45
  ```
  For a 70 KB body at 1 B/s, this is about 19 h.
- **Fix (backend), *sketch*:**
  - In `_lyrics_job`, wrap the lookup in `asyncio.wait_for(…, 40)` (4 requests x deadline) and map the timeout to `error`. This bounds the user-visible state even if a thread leaks.
  - In `_read_capped`, read with `resp.raw.read1(65536)` (urllib3 2.x returns available bytes). Alternatively, set the socket timeout to the remaining deadline before each read.

---

## Verified OK (with evidence)

1. **Bridge surface.**
   - Live: `Object.keys(window.pywebview.api)` returns `["send_command"]`.
   - `app/main.py:165-170` uses `js_api=None` plus `window.expose(...)`.
   - `send_command` with dict params is mapped to `INVALID_ARGUMENT`.
2. **Bridge validation.**
   - `app/protocol.py:238-334` checks exact envelope and payload keys, rejects bool-as-int, checks ranges, caps names, request ids and track ids by length, and caps the whole message at 64 KiB in characters and in bytes.
   - Unknown names return `UNKNOWN_COMMAND`.
   - Live: 120 KB of nested JSON returns `INVALID_ARGUMENT`; a 60 KB nested payload returns `INVALID_ARGUMENT`; neither crashes.
   - Error codes come only from a fixed set (`protocol.py:182-185`, `normalize_backend_result`), and exception text never reaches JS (`bridge.py:60-62` logs the type name only).
3. **Python→JS.**
   - The only producer is `app/delivery.py:102-104`, using `dumps()` with `ensure_ascii=True, allow_nan=False` (`protocol.py:229-231`). Grep confirms nothing else in `app/` or `backend/` calls `evaluate_js`; `selftest.py` is test-only.
   - U+2028/2029 and `</script>` are escaped as `\uXXXX`.
   - The `send_command` **return value**, for example the `app.get_state` snapshot with GSMTC titles, reaches JS by a second path: pywebview's own f-string `evaluate_js` (`webview/util.py:254-266`). That path JSON-encodes and then escapes backslash and `'`.
   - `security/poc/poc_return_path.py` rebuilds both scripts with a hostile title (quotes, backslash, U+2028/2029, `</script>`, `${…}`, backticks, quote-breakouts, a lone surrogate, NUL, CRLF) and executes them in Node. Result: `{"ret_ok":true,"evt_ok":true,"PWN":null,"ascii_only":true}`. Titles round-trip exactly, nothing executes, and both scripts are pure ASCII.
   - The selftest contains an injection check (`injection_string_not_executed`). It is present but I did not execute it, because the selftest navigates to example.com.
4. **Loopback server.**
   - It binds `127.0.0.1` (netstat).
   - 17 path variants were tried. The 14 traversal attempts (`/../app/main.py`, `%2e%2e`, `%5c`, `C:/Windows/win.ini`, `//?/C:/…`, `%c0%af`, `....//`, `core/../../`) were all refused with 403, 404 or 500. The other 3 (`index.html::$DATA`, `index.html.`, `INDEX.HTML`) returned 200, but resolve to `frontend/index.html` itself, inside the root.
   - Bottle's `static_file` checks `startswith(root + sep)` after `abspath` (`bottle.py:2877-2883`).
   - The CORS preflight (`OPTIONS`) returns 405.
5. **Port co-binding** from another process run as the same user: a plain `bind` fails with WSAEADDRINUSE. `SO_REUSEADDR` binds but received 0 of 10 connections, which stayed with the app.
6. **Navigation lock** (`app/window.py:298-313`, `:433-444`, `:481-487`).
   - Live: `ms-settings:privacy` and `window.open('http://127.0.0.2:9/')` were blocked, and the origin was unchanged.
   - The selftest has checks for `https://example.com`, `window.open`, `file:///` and reload. They are present, but I did not execute them.
   - The check fails closed on exceptions and on a non-loopback app URL (by source: `origin_of` returns None for `file:` etc.).
7. **WebView2 settings** (`app/main.py:175-183`, `window.py:489-499`):
   - `ALLOW_DOWNLOADS=False` (DownloadStarting is cancelled), `ALLOW_FILE_URLS=False`, `REMOTE_DEBUGGING_PORT=None`, `IGNORE_SSL_ERRORS=False`;
   - devtools, context menus and accelerator keys are on only with `ATLASMUSIC_DEBUG=1`;
   - zoom, autofill and password save are off;
   - `PermissionRequested` is answered with Deny (by source, `window.py:453-459`; I did not exercise a permission prompt live);
   - `LaunchingExternalUriScheme` is cancelled;
   - `private_mode=True` gives an ephemeral profile.

   These settings are verified by source, except devtools, which the live run showed off without `ATLASMUSIC_DEBUG`: no devtools window opened, and `AreDevToolsEnabled` follows `_debug`.
8. **CSP effective at runtime.** These were tried live from code running after the `evaluate_js` call stack had unwound, and each was blocked with a `securitypolicyviolation`:
   - an inline `<script>`, an inline `onerror` handler, and string `setTimeout`;
   - `eval` and `new Function` (`EvalError`);
   - `fetch('http://127.0.0.2:9/x')` (`connect-src`);
   - an `<iframe>` (`frame-src`).
9. **Frontend XSS.**
   - Grep over `frontend/` finds no `innerHTML`, `outerHTML`, `insertAdjacentHTML`, `document.write`, `eval`, `new Function` or string timers.
   - All data goes through `textContent` (`ui/ui.js:26-29`), `title` and `aria-*` properties, or canvas `fillText`.
   - `setAttribute` is called only with constant attribute names (`ui.js:18`, `icons.js`).
   - Artwork must match `^data:image/(jpeg|png);base64,[A-Za-z0-9+/]+={0,2}$` and be under 2.2 M chars (`ui/format.js:6-10`).
   - Error text is filtered for traces (`format.js:64-72`).
10. **LRCLIB transport** (`backend/lrclib.py`). The client uses:
    - fixed `https://lrclib.net`;
    - `verify=True`;
    - `allow_redirects=False` with manual checks (see SEC-03 for the gap);
    - `timeout=(4, 8)` plus a 15 s overall deadline;
    - query params capped at 500 chars.

    PoC results:
    - a 655 MB stream without Content-Length is aborted after 2,162,688 bytes;
    - `Content-Length: 1 GB` is refused before reading;
    - `http://` redirects are refused;
    - nested JSON raises `invalid json`.

    `iter_content` yields decoded bytes, so the 2 MiB cap applies after gzip. Verified with real requests/urllib3 2.8.0 (`poc_transport_real.py`): a 2 MB gzip that inflates to 2 GiB was aborted with `response too large` in 8 ms, after the server had written about 304 KiB. The overall deadline does **not** hold (SEC-15). Records are type-checked (`parse_record`).
11. **YAML.** Only `yaml.safe_load` is used (grep). PoC results:
    - an alias bomb with 9^9 references is rejected in 3.8 ms (`text not a string`);
    - nesting depth 20000 returns `ParseError("yaml too deep")`;
    - 1 MB of YAML takes 1.1 s;
    - caps of 2000 lines, 300 words per line and 1000 chars per line are enforced (`parser.py:24-27`).

    See SEC-02 for the exception gap.
12. **Artwork.** `gsmtc.py:212-225` rejects streams larger than 1.5 MB before reading. `artwork_data_uri` checks JPEG/PNG magic bytes and size. PoC: GIF returns None and 1.6 MB returns None. A JPEG with an HTML payload is only ever an `<img>` data URI, never parsed as HTML.
13. **SQLite.** Every statement with data is parameterized; the statements without `?` are constants (`PRAGMA`, schema, `COUNT`). An injection-shaped key is stored as data. A corrupt DB file is detected by `quick_check`, deleted and recreated (PoC). The connection stays on one worker thread.
14. **Settings.**
    - Writes are atomic: `mkstemp` in the same directory, then `fsync`, then `os.replace` (`settings.py:325-348`).
    - Files over 64 KiB are refused.
    - A corrupt file falls back to defaults and is kept as `.bad`.
    - Only `offset_ms`, `mode` and `always_on_top` are read, and each is validated.
    - The path comes only from `%APPDATA%`/`%LOCALAPPDATA%`, or from `ATLASMUSIC_DATA_DIR`, which is test-only.
15. **Logging.**
    - Titles and artists are logged only at DEBUG, with `%r` (`service.py:473-474`). Lyrics are never logged.
    - Blocked navigations log only `scheme://host`.
    - Rotation is 512 KiB x 3 (`main.py:59`). Single oversized records are an exception (SEC-08).
16. **`Start Atlas Music.bat`.** It quotes `%~dp0`, uses `cd /d`, checks that the venv exists, and starts `pythonw` with an absolute script path. Nothing user-controlled is passed in.
17. **No telemetry.** Grep over `app/`, `backend/` and `frontend/` finds no outbound host other than `lrclib.net`; `example.com` appears only in selftest navigation, which is blocked. JS has no network access (CSP plus the navigation lock).

## Privacy: what leaves the machine

- **To `https://lrclib.net` only.** A lookup sends up to 4 GET requests per track. They contain artist and title (cleaned; YouTube-style titles are split into artist and title), the duration in whole seconds (`/api/get` only), and the User-Agent `AtlasMusic/0.1 (desktop lyrics visualizer)`. lrclib.net also sees the client IP and timing.
- **Applies to every selected media session**, including browser tabs. A private or unlisted video title is disclosed to LRCLIB.
- **Respects system proxy settings** (`trust_env=True`), which also honours `REQUESTS_CA_BUNDLE` and `.netrc` for lrclib.net.
- **Stays local:** the cache with its listening history, the settings, and a log containing source-app names and statuses (titles only in DEBUG).
- **No telemetry, crash reporting or update checks.**

## Residual risks (accepted or out of scope)

- **Crowd-sourced content integrity.** LRCLIB records are user-submitted. A well-formed but malicious record (offensive or wrong lyrics, correct metadata) is displayed. The matcher's word-sync preference makes a fresh duplicate likely to win. This is inherent in the data source; consider preferring the older record id or the record LRCLIB itself returns from `/api/get`.
- **Page-controlled UI text.** Any page that plays media can set what Atlas Music shows as title and artist. This is by design.
- **Same-user local processes** can kill, squat (SEC-09), co-bind ports, or inject into the process. Out of scope.
- **Other local users** can reach the loopback server, but only public frontend files are served, and `/js_api` is inert today. A pywebview upgrade could change that (SEC-08).
- **WebView2 runtime vulnerabilities** are patched by the Evergreen runtime; the app requires version 86 or later. The page loads only local code, which limits exposure.
- **pywebview internals** (SEC-06) remain reachable if any future XSS appears. The allowlist patch is defense in depth.
- **`ATLASMUSIC_DEBUG=1`** enables devtools for anyone who can set environment variables, which means the same user.

## PoC index

| Script | What it does | Output |
|---|---|---|
| `security/poc/poc_live_app.py` | Starts the real app (temp data dir, fake service) and probes the HTTP server from a separate process: bind, Host, traversal, `/js_api`, co-bind. In the page it tests CSP, pywebview internals, a flood and the navigation lock, then closes the window. | `poc_live_app.out.json` |
| `security/poc/poc_backend_inputs.py` | Offline: regex/matcher cost, YAML, LRC, redirect differential, capped read, GSMTC strings, SQLite | `poc_backend_inputs.out.txt` |
| `security/poc/poc_poisoned_record.py` | Poisoned word-sync duplicate leads to `lookup()` crash | `poc_poisoned_record.out.txt` |
| `security/poc/poc_title_flood.py` | Real `LyricsService` + `lookup` with a page-like title flood (fake GSMTC and HTTP) | `poc_title_flood.out.txt` |
| `security/poc/poc_mutex_squat.py` | Holds the mutex, then the app exits 0 silently | `poc_mutex_squat.out.txt` |
| `security/poc/poc_redos_fix_check.py` | Original 64 KiB timing (`--full`); proposed regexes and cap timed; `tests/backend` run with the patch | `poc_redos_fix_check.out.txt` |
| `security/poc/poc_transport_real.py` | Real requests/urllib3 against a loopback server: gzip bomb, slow drip | `poc_transport_real.out.txt` |
| `security/poc/poc_return_path.py` | Hostile titles through the pywebview return path and the event path, executed in Node | `poc_return_path.out.txt` |

All PoCs ran without contacting any third-party host. Temporary data directories were deleted afterwards. The user's settings, cache and media player were not touched, because the live app ran with `ATLASMUSIC_FAKE_SERVICE=1` and a temp `ATLASMUSIC_DATA_DIR`.

---

## Re-verification (v1.1)

**Code checked:** HEAD `c50fab8`. The fixes are in `ad52388`. The later commits `debdac9`, `8cb081b` and `c50fab8` touch only the contract, renderer and UI; I re-checked them for new DOM sinks and found none.

**Tests:** `tests/backend` 128 OK and `tests/app` 61 OK. The new `tests/backend/test_security.py` and `tests/app/test_hardening.py` are included.

**PoCs re-run against the new code.** Output is in `security/poc/v1.1/`:
- **Live app** (`poc_live_v11.py`):
  - uses a private lock name, a temp data dir and the fake lyrics service; it did not touch the lead's demo instance;
  - briefly entered OS fullscreen to exercise audio capture.
- **SEC-09** (`poc_mutex_squat_v11.py`): uses a private lock name and a window title that no window has.
- **Offline:** `poc_backend_inputs.py`, `poc_poisoned_record.py`, `poc_title_flood.py`, `poc_transport_real.py`, `poc_return_path.py`, `poc_redos_fix_check.py`.

### Status of each finding

| ID | Status | Evidence |
|---|---|---|
| SEC-01 | **Fixed** | All three bracket regexes exclude brackets (`normalize.py`, `_IN`). `_base()` truncates to 1024 chars. `parse_record` truncates names to 512 and sanitizes them. Timings: `([`x8192 (16 KiB) 7179 ms → **0.2 ms**; the 64 KiB `(official` case 3921 ms → **1.0 ms**; `matcher.decide` on a poisoned 8 KiB candidate 7860 ms → **2.0 ms**. Worst ticker gap (GIL) 2288 ms → **11 ms**. |
| SEC-02 | **Fixed** (coercion still Info) | `parse_lyricsfile` maps any exception to `ParseError` (`yaml: ValueError` for the 5000-digit int and the bad timestamps). `build_lyrics` catches everything, and `lookup` tries up to 5 same-song alternatives. The poisoned-record PoC now gives `status=line_synced` instead of a crash. The result comes from record 666's own valid LRC, so crowd-sourced content integrity remains a residual risk. YAML 1.1 coercion (`yes`→`true`, `0x1F`→`31`) is unchanged; it needs a contract decision by the lead. |
| SEC-03 | **Fixed** | Redirects are no longer followed: any 3xx gives `LrclibResponseError("redirect refused")`. PoC: the `\@` differential, a bad port and an `http://` downgrade are all refused, and only one request is made. `_check_url` is gone. |
| SEC-04 | **Fixed** | `sanitize_text` and `fix_surrogates` (`normalize.py`) run on GSMTC strings (`gsmtc._s`, cap 300), on LRCLIB names, on query params, and on cache keys and body (now `ensure_ascii=True`). PoC: NUL, BEL, ESC, CRLF, RLO and lone surrogates are all gone. The client sends `q=%EF%BF%BDx`. `cache.put` with a surrogate key returns True. `_request` also catches `ValueError`/`UnicodeError`. |
| SEC-05 | **Fixed** | Three controls: a 0.7 s lookup debounce (`service.py:584`); a global token bucket of 6 requests per 10 s, with a 12 s maximum wait (`lrclib.TokenBucket`); and `not_found` rows capped at 10 % of the cache. Flood PoC: a title change every 250 ms gives **0 requests** (was 117 in 10 s). A change every 1 s gives 23 requests in 30 s (0.8 req/s, which matches burst 6 + 0.6/s) and 2 `not_found` rows. Title disclosure to LRCLIB is by design and is documented under Privacy. |
| SEC-06 | **Fixed** | `app/hardening.py` `install_message_filter` class-patches `EdgeChrome.on_script_notify`. Live results: `pywebviewMoveWindow` with id `m` is blocked (window not moved); `__class__`, `__class__.__base__.__subclasses__`, `pywebviewStateUpdate` and `pywebviewAsyncCallback` get no reply; the `value_id` injection is blocked (`__pwn` = 0); `send_command` with dict params gives `INVALID_ARGUMENT`; normal `send_command` works; `_pywebviewAlert` is classified None (pure-function evidence; I did not post it live, to avoid a modal if it were wrong). 7 messages were blocked and logged. If a hook point is missing, startup fails closed (exit 7). |
| SEC-07 | **Fixed** | `CommandPool`: 4 workers, 256 queued, then an immediate `INTERNAL_ERROR`. Settings writes are debounced (0.3 s). Live result for 2000 concurrent `settings.update`: 260 ok, 1740 `INTERNAL_ERROR`, **peak threads 16** (was 2008), **1 disk write** (was 2000), 2.9 s. |
| SEC-08 | **Fixed** | `AtlasMusicServer` is active (`webview.start(server=…)`). It binds `127.0.0.1` only, has no `/js_api` route (POST gives 405 with no ACAO header, and the 5 MB body is not logged), and its uid is a uuid4. Live results: a foreign `Host` gets **403**, and a `Host` without the port gets 403. `127.0.0.1:<port>` and `localhost:<port>` get 200 with `nosniff`, `frame-ancestors 'none'` and `no-store`. Every traversal variant gives 403. `//?/C:/Windows/win.ini` now gives 200, but `?` starts the query string, so it serves `index.html` (773 B; `server_query_path.out.txt`). `TruncatingFilter` is on the file handler, and the longest log line in the live run was 135 chars. |
| SEC-09 | **Fixed** | `main.py` retries `bring_to_front` for 2.5 s. `bring_to_front` now requires a `WindowsForms10.*` window class. Otherwise the app logs, shows `MSG_BLOCKED` and exits 6. PoC: `app exit code 6 after 2.51 s`, the message was shown, and a log line was written. Residual: a same-session process could still create a WinForms window titled "Atlas Music" to get a silent exit 0. That is accepted, because a same-user attacker can do more anyway. |
| SEC-10 | **Open (Low)** | `numpy==2.5.5` and `PyAudioWPatch==0.2.12.9` are now pinned. Transitive dependencies are still unpinned (bottle, pythonnet, urllib3, certifi, …) and there are still no hashes. |
| SEC-11 | Info, unchanged | CSP is unchanged. A grep found no new sinks in `frontend/` (`estimate.js` and `border.js` are pure math and canvas). |
| SEC-12 | **Partially fixed** | `not_found` rows are capped at 10 %. `MAX_PAYLOAD` is still 2 MiB, and there is no VACUUM or clear-cache control. |
| SEC-13 | Info, unchanged | Dev server; not part of the product. |
| SEC-14 | **Partially fixed** | `GET /` now gives 200 (`index.html`). Settings saves are now asynchronous (debounced), so a failed save is still not reported to the UI; it is only logged. |
| SEC-15 | **Fixed** | `_read_capped` uses `raw.read1()` and checks the deadline after every socket read. The lookup is also bounded by `asyncio.wait_for(…, 45 s)`. Real-transport PoC: the drip now gives **`deadline exceeded` after 15.03 s** (it was still blocked after 45 s). The gzip bomb is aborted in 32 ms. |

### v1.1 surface review

**Audio capture (`backend/audio.py`, `app/audio_ctl.py`, fullscreen in `app/window.py`)**
- **Nothing stored, logged or sent.** A grep of both files finds no `open(`, `write`, `requests`, `socket`, `urllib`, `print`, `np.save` or `wave`. The log calls carry only exception type names, the sample rate and the channel count; the device name is not logged.
- **Samples stay in memory.** They live in a bounded deque (64 chunks) and a 2048-sample ring, and are reduced to 4 scalars (`level`, `bass`, `beat`, `strength`). Only those scalars reach the page, which cannot send them anywhere (CSP `connect-src 'self'`, navigation lock).
- **Live:** after the run, the data dir held only `local\atlasmusic.log` and `roaming\settings.json`. The only audio log line was `audio capture started (48000 Hz, 2 ch)`.
- **Capture runs only while fullscreen.** Live results:
  - before fullscreen: controller not running, no `atlasmusic-audio` thread, 0 pulses;
  - during fullscreen: controller running, thread present, 86 pulses in 3 s (about 29 Hz), 1 overwritten;
  - after `set_mode full`: controller stopped, the thread was gone by the time the command response arrived, and 0 pulses followed in 1.5 s.

  Shutdown calls `audio.stop()`. An exit from fullscreen made by the OS outside the app (Alt-Tab, Win+Down) is detected every 0.75 s and also stops capture (`_check_fullscreen` → `_exit_fullscreen` → `on_fullscreen(False)`). I verified that by source; the selftest has `fullscreen_external_exit_detected`, which I did not run.
- **`audio.pulse` delivery:**
  - lossy, with a latest-only slot and its own thread, rate-limited to 30 Hz;
  - dropped before the page is ready and after a reload (generation check);
  - not stored in `_latest`: live, `hub.latest('audio.pulse')` was None and `app.get_state` keys do not include it;
  - serialized with the same `dumps(ensure_ascii=True)`.

**Message filter and pool (`app/hardening.py`):** reviewed above under SEC-06/07. The value_id regex `^[0-9e-]{1,24}$` makes the f-string return path safe. The pool's response script is built from the bridge's own ASCII JSON, re-escaped exactly as pywebview does (`poc_return_path.py` → `{"ret_ok":true,"evt_ok":true,"PWN":null}`).

### New findings (v1.1)

| ID | Severity | Where | Finding | Recommendation |
|---|---|---|---|---|
| SEC-16 | Info | `app/window.py:367-370` | Loopback capture keeps running while the fullscreen window is **minimized**: `fullscreen_consistent()` treats iconic as still fullscreen. This is a deliberate design choice, but the user may not expect speaker audio to be analysed while the app is out of sight. | Stop `AudioPulse` on minimize and restart it on restore, or document the behaviour. |
| SEC-17 | Info | `app/hardening.py:249-250` | `CommandPool._overflow` is unbounded "on purpose". A post-XSS flood grows it by one small tuple per rejected command, and each gets an `evaluate_js` on one thread. Threads stay bounded (verified: peak 16); memory and latency grow only while the flood lasts. | Optionally cap it (for example 4096) and drop the excess silently. |
| SEC-18 | Info | `backend/audio.py:153` | `default_render_endpoint_id()` calls `CoInitializeEx` every 2 s on the audio thread and never calls `CoUninitialize`. This is a harmless COM reference-count imbalance per thread; no security impact. | Call `CoInitializeEx` once per capture thread and pair it with `CoUninitialize`. |
| SEC-19 | Info | `backend/audio.py`, `contracts/PROTOCOL.md` §C | Page JS, including any future XSS, can start speaker-audio capture by sending `window.set_mode {"mode":"fullscreen"}`. Exposure is limited to four aggregate scalars per tick, and the page has no network egress. | None needed. Keep `connect-src 'self'` and the navigation lock; they are what make this safe. |

### Updated counts (open only)

- Critical 0, High 0, Medium 0, Low 1 (SEC-10), Info 8 (SEC-11, SEC-12 partial, SEC-13, SEC-14 partial, SEC-16–19).
- Nothing is release-blocking. Before release: generate a hashed lock file (SEC-10) and run `pip-audit` (new dependencies: numpy, PyAudioWPatch/PortAudio).
