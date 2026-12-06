# Atlas Music threat model

Scope: Atlas Music at commit 3767e0f. The app runs on Windows 10/11, uses Python 3.13, pywebview 6.2.1 and WebView2. Single user, desktop, no accounts, no server of its own.
Author: Security agent (review only). Companion document: `security/AUDIT.md`.

## 1. Assets

| Asset | Why it matters |
|---|---|
| User's machine / Python process | Code execution in the Python process = full user compromise (file system, other apps). |
| Integrity of what is shown | Wrong-song or attacker-chosen lyrics; spoofed UI text. |
| Availability of the app | Freezes, startup failure, endless error state. |
| Privacy of listening activity | Track titles/artists/durations of every media session on the PC (including any browser tab playing media). Cache file = local listening history. |
| User's network reputation | Requests sent to lrclib.net from the user's IP (abuse → rate-limit/ban). |
| Settings / cache / log files | `%APPDATA%\AtlasMusic\settings.json`, `%LOCALAPPDATA%\AtlasMusic\cache.sqlite3`, `atlasmusic.log*`. |

## 2. Components and trust boundaries

```
 [any app / any browser tab]                    [lrclib.net (crowd-sourced DB)]
        | GSMTC metadata: title, artist,                 ^  HTTPS GET (title, artist, duration)
        | album, thumbnail, timeline (UNTRUSTED)         |  JSON + LRC + YAML (SEMI-TRUSTED, user-submitted)
        v                                                v
 +-------------------- Python process (trusted) ------------------------------------+
 | backend/: gsmtc -> service -> lookup/normalize/matcher -> lrclib client          |
 |           parser (LRC/YAML) -> cache (sqlite)                                    |
 | app/: EventHub --evaluate_js(json.dumps ensure_ascii)--> WebView2                |
 |       Bridge <--- send_command(JSON string) --- WebView2 (pywebview postMessage) |
 |       pywebview: Bottle HTTP server 127.0.0.1:<random port> (static frontend/,   |
 |                  inert POST /js_api/<uuid1>)                                     |
 +-----------------------------------------------------------------------------------+
        ^ loopback TCP (any local process, any local user, DNS-rebinding web pages)
 [WebView2 renderer: frontend/ ES modules, CSP script-src 'self'; pywebview-injected JS]
```

Trust boundaries:
- **B1. GSMTC → backend.** Any app or web page can publish metadata through `navigator.mediaSession`. Treat it as attacker-controlled: titles of 512 chars, control characters, bidi overrides, lone surrogates, arbitrary thumbnails, and rapid changes.
- **B2. lrclib.net → backend.** TLS authenticates the server, but the content comes from users. Anyone can publish records with arbitrary names, lyrics, LRC and `lyricsfile` YAML. Treat it as attacker-controlled data.
- **B3. Page JS → Python (bridge).** The frontend is our own code. Any script running in the page, for example after an XSS, can call `send_command` and pywebview's own internal message names.
- **B4. Python → page (evaluate_js).** Event payloads carry B1/B2 data into the JS realm.
- **B5. Loopback HTTP server.** Reachable by every local process and user, and by web pages in the user's normal browser through a cross-origin request or DNS rebinding.
- **B6. Local file system / named objects.** The data directories, the log, the single-instance mutex in the `Local\` namespace, and `Start Atlas Music.bat`.

## 3. Attackers

| ID | Attacker | Capability |
|---|---|---|
| A1 | Malicious web page the user has open (any browser) | Sets mediaSession metadata/artwork; sends cross-origin requests to 127.0.0.1:any port; DNS rebinding. |
| A2 | LRCLIB content publisher | Publishes records (names up to whatever LRCLIB accepts, lyrics, YAML) that rank for popular songs. |
| A3 | Network attacker | Passive/active on the user's network; TLS + certificate validation in place. |
| A4 | Other local process, same user | Already equivalent to the user; only "unexpected" failures are relevant (mutex squatting). |
| A5 | Other local user on the same PC | Loopback access, own session; cannot read the user's profile. |
| A6 | Script running inside the app page (post-XSS) | Everything page JS can do: `send_command`, pywebview internals. |

## 4. Threats (STRIDE per boundary) and where they are addressed

| # | Boundary | Threat | Status (see AUDIT.md) |
|---|---|---|---|
| T1 | B2 | Catastrophic regex backtracking on candidate names freezes the whole process (GIL) | **Open: SEC-01 (Medium)** |
| T2 | B2 | YAML scalars that raise non-YAMLError exceptions turn a song into a permanent `error`; poisoned word-sync record preferred | Open: SEC-02 (Low) |
| T3 | B2/A3 | Redirect to a foreign host via a URL-parser differential | Open: SEC-03 (Low); TLS makes A3 infeasible |
| T4 | B2 | Oversized / deeply nested / compressed / slow-drip responses | Size: mitigated (2 MB cap on decoded stream, RecursionError handled), verified. Time: open, SEC-15 (Low) |
| T5 | B2 | YAML code execution / alias bombs | Mitigated (`yaml.safe_load`, structural caps), verified |
| T6 | B1 | Script injection via titles into UI / evaluate_js | Mitigated (`json.dumps(ensure_ascii)`, textContent, canvas fillText), verified |
| T7 | B1 | Lone surrogates / control / bidi characters | Open: SEC-04 (Low) |
| T8 | B1 | Page-driven lookup flood, cache eviction, privacy leak of any tab's title | Open: SEC-05 (Low) |
| T9 | B1 | Malicious artwork (non-image, huge) | Mitigated (magic bytes, 1.5 MB cap, strict data-URI regex in UI), verified |
| T10 | B3/A6 | Calling non-exposed Python objects through pywebview | Mostly mitigated (`js_api=None` + `expose`); residual pywebview internals: SEC-06 (Low) |
| T11 | B3/A6 | Command flooding / resource exhaustion | Open: SEC-07 (Low) |
| T12 | B3 | Malformed/huge/nested commands, error leakage | Mitigated (strict validation, 64 KiB cap, fixed error codes), verified |
| T13 | B5/A1/A5 | Invoking the bridge over HTTP (`/js_api/<uid>`), CSRF, DNS rebinding | Endpoint is inert in pywebview 6.2.1/edgechromium (verified). Missing Host check etc.: SEC-08 (Low) |
| T14 | B5 | Path traversal out of `frontend/` | Mitigated by Bottle `static_file`, 17 variants verified |
| T15 | B5/A4/A5 | Port hijack / co-binding | Same-user SO_REUSEADDR co-bind received 0/10 connections; the window loads the page once. Residual. |
| T16 | WebView2 | Navigation to external origins/protocols, new windows, downloads, devtools, permissions | Mitigated, verified live + selftest |
| T17 | B6/A4 | Mutex squatting → app silently never starts | Open: SEC-09 (Low, accept or add message) |
| T18 | Supply chain | Unpinned transitive dependencies, no hashes | Open: SEC-10 (Low) |
| T19 | B6 | Settings/cache corruption, non-atomic writes, SQL injection | Mitigated, verified |
| T20 | Privacy | Data leaving the machine, telemetry, logs with PII | Only lrclib.net receives data (documented in AUDIT.md §Privacy); no telemetry; titles only at DEBUG log level |

## 5. Data that leaves the machine

The only outbound destination is `https://lrclib.net`, contacted by `backend/lrclib.py`. A lookup sends up to 4 GET requests. Each request contains the artist, the track title, the duration in whole seconds (`/api/get` only) and the fixed User-Agent `AtlasMusic/0.1 (desktop lyrics visualizer)`. The requests also carry the user's IP address and TLS metadata. There is no API key, cookie, account or telemetry. JS makes no network requests: CSP `connect-src 'self'` and the navigation lock enforce this.

The lookup uses the metadata of whichever media session is selected, and that can be any browser tab playing audio or video. For example, a private YouTube video title or a site's mediaSession title goes to LRCLIB. `requests` honours system proxy settings (`trust_env=True`).
