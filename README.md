<p align="center">
  <img src="docs/screenshot.jpg" alt="Atlas Music: lyric words appear as glowing stars connected by thin red lines on a black sky" width="720">
</p>

<h1 align="center">Atlas Music</h1>

<p align="center">The lyrics of whatever you're playing, born word by word as a constellation of stars.</p>

<p align="center">
  <a href="https://github.com/al-nezad/atlas-music/releases/latest/download/AtlasMusic-Setup.exe">
    <img src="https://img.shields.io/badge/Download-for%20Windows-ff244f?style=for-the-badge&logo=windows&logoColor=white" alt="Download Atlas Music for Windows" height="48">
  </a>
</p>

<p align="center"><sub>Windows 10 / 11 · free · no admin rights needed ·
<a href="https://github.com/al-nezad/atlas-music/releases/latest">all downloads and release notes</a></sub></p>

---

## Install

**Windows 10 / 11** — open PowerShell and run:

```powershell
irm https://raw.githubusercontent.com/al-nezad/atlas-music/main/install.ps1 | iex
```

**Git Bash on Windows:**

```bash
curl -fsSL https://raw.githubusercontent.com/al-nezad/atlas-music/main/install.sh | bash
```

Both scripts download the newest `AtlasMusic-Setup.exe` from the latest release and check it against the
release's `SHA256SUMS.txt`. They then install it for your user (no admin) and start Atlas Music. Run the
same command again to update.

Or download the installer by hand from the button above and run it.

**macOS** — not available yet. Atlas Music runs on Windows only for now. The same `install.sh` will install
the Mac app once a macOS build is published, and until then it stops with a message.

To uninstall: **Settings → Apps → Atlas Music → Uninstall**.

## What it does
- **Works with any player.** Play music in Spotify, YouTube in Edge or Chrome, VLC or anything that shows up in
  Windows' media controls. Atlas Music follows the track automatically.
- **Stars, word by word.** Each word becomes a star the moment it's sung, scattered across the sky and linked to the
  previous one. One line at a time; the old line dissolves when the next begins.
- **Fullscreen mode (F11).** Pure black, with the screen edge glowing to the beat.
- **Mini window (M).** A small always-on-top window to keep while you work.
- **Auto-sync (optional, NVIDIA GPUs).** Listens to your PC's sound, separates the vocals and lines the lyrics up with
  the singer — including music videos with intros or edits. Downloaded on first use (≈ 3 GB) from the official
  PyTorch / PyPI servers, every file checked against a pinned SHA-256.
- **Manual nudge.** `[` / `]` move lyrics 100 ms earlier / later, `\` resets.

## Privacy
- Lyrics come from [LRCLIB](https://lrclib.net); the app sends the song title, artist and length to look them up.
- Auto-sync analyses audio **in memory only**. Nothing is recorded, saved or sent.
- The update check asks GitHub for the latest release. No accounts, no telemetry.

## Keys
| Key | Action |
|---|---|
| Space | Play / pause |
| ← / → | Previous / next track |
| F11 / Esc | Fullscreen on / off |
| M | Mini window |
| A | Auto-sync on / off |
| `[` `]` `\` | Lyrics earlier / later / reset |

The window's close button minimizes Atlas Music to the taskbar; quit from the tray icon's menu.

## Build from source
```powershell
py -3.13 -m venv .venv
.venv\Scripts\python -m pip install --require-hashes -r requirements.txt
.venv\Scripts\python run.py
```
Optional, for Auto-sync from source (NVIDIA GPU): `.venv\Scripts\python -m pip install -r requirements-autosync.txt`.
Tests: `python -m unittest discover -s tests/backend -t .` and `-s tests/app`.

Lyrics data © their respective owners, served by LRCLIB. Atlas Music shows them for personal use.
