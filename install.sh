#!/usr/bin/env bash
# Atlas Music installer for macOS (and Git Bash on Windows).
#
#   curl -fsSL https://raw.githubusercontent.com/al-nezad/atlas-music/main/install.sh | bash
#
# Finds the latest GitHub release, downloads the build for this OS, checks it against the release's
# SHA256SUMS.txt and installs it.
#   macOS: needs a release asset named AtlasMusic-<version>-macos-<arm64|x64>.zip containing
#          "Atlas Music.app"; it is copied to /Applications (or ~/Applications if that is not writable).
#   Windows (Git Bash / MSYS / Cygwin): runs AtlasMusic-Setup.exe silently for the current user.
# ATLAS_DRY_RUN=1 only resolves the release and prints what would happen.
set -euo pipefail

REPO="al-nezad/atlas-music"
API="https://api.github.com/repos/${REPO}/releases/latest"
UA="AtlasMusic-install"

say()  { printf '  %s\n' "$*"; }
fail() { printf '  Atlas Music install failed: %s\n' "$*" >&2; exit 1; }

need() { command -v "$1" >/dev/null 2>&1 || fail "'$1' is required but not installed."; }
need curl

sha256_of() {
  if command -v shasum >/dev/null 2>&1; then shasum -a 256 "$1" | awk '{print $1}'
  elif command -v sha256sum >/dev/null 2>&1; then sha256sum "$1" | awk '{print $1}'
  else fail "no shasum or sha256sum found to verify the download."; fi
}

printf '\n  Atlas Music installer\n'

os="$(uname -s)"
arch="$(uname -m)"
case "$os" in
  Darwin)
    case "$arch" in
      arm64)  pattern="AtlasMusic-[^\"]*-macos-arm64\\.zip" ;;
      x86_64) pattern="AtlasMusic-[^\"]*-macos-x64\\.zip" ;;
      *) fail "unsupported Mac CPU: $arch." ;;
    esac ;;
  MINGW*|MSYS*|CYGWIN*)
    pattern="AtlasMusic-Setup\\.exe" ;;
  Linux)
    fail "Linux is not supported yet." ;;
  *)
    fail "unsupported system: $os." ;;
esac

say "Finding the latest release..."
json="$(curl -fsSL -H "User-Agent: $UA" -H "Accept: application/vnd.github+json" "$API")" \
  || fail "could not reach GitHub."
tag="$(printf '%s' "$json" | grep -o '"tag_name": *"[^"]*"' | head -n1 | sed 's/.*"\([^"]*\)"$/\1/' || true)"
[ -n "$tag" ] || fail "could not read the latest release."
say "Latest version: $tag"

url="$(printf '%s' "$json" | grep -o "\"browser_download_url\": *\"[^\"]*/${pattern}\"" | head -n1 | sed 's/.*"\(https[^"]*\)"$/\1/' || true)"
sums_url="$(printf '%s' "$json" | grep -o '"browser_download_url": *"[^"]*/SHA256SUMS\.txt"' | head -n1 | sed 's/.*"\(https[^"]*\)"$/\1/' || true)"

if [ -z "$url" ]; then
  if [ "$os" = "Darwin" ]; then
    fail "release $tag has no macOS build yet. Atlas Music currently runs on Windows 10/11 only."
  fi
  fail "release $tag has no installer for this system."
fi
[ -n "$sums_url" ] || fail "release $tag has no SHA256SUMS.txt."
name="${url##*/}"

if [ "${ATLAS_DRY_RUN:-0}" = "1" ]; then
  say "Dry run: would download $url"
  say "Dry run: would verify against $sums_url, then install."
  exit 0
fi

tmp="$(mktemp -d 2>/dev/null || mktemp -d -t atlasmusic)"
trap 'rm -rf "$tmp"' EXIT

say "Downloading $name..."
curl -fL --progress-bar -H "User-Agent: $UA" -o "$tmp/$name" "$url" || fail "download failed."
curl -fsSL -H "User-Agent: $UA" -o "$tmp/SHA256SUMS.txt" "$sums_url" || fail "could not download SHA256SUMS.txt."

expected="$(tr -d '\r' < "$tmp/SHA256SUMS.txt" | awk -v f="$name" '$NF == f {h = $1; gsub(/[^0-9a-fA-F]/, "", h); print tolower(h)}' | head -n1 || true)"
[ -n "$expected" ] || fail "SHA256SUMS.txt has no entry for $name."
actual="$(sha256_of "$tmp/$name" | tr 'A-F' 'a-f')"
[ "$actual" = "$expected" ] || fail "checksum mismatch (expected $expected, got $actual). Nothing was installed."
say "Checksum OK."

case "$os" in
  Darwin)
    need ditto
    ditto -x -k "$tmp/$name" "$tmp/app" || fail "could not unpack $name."
    app_src="$(find "$tmp/app" -maxdepth 2 -name '*.app' -type d | head -n1)"
    [ -n "$app_src" ] || fail "$name does not contain an .app."
    dest="/Applications"
    [ -w "$dest" ] || { dest="$HOME/Applications"; mkdir -p "$dest"; }
    app_name="$(basename "$app_src")"
    osascript -e 'quit app "Atlas Music"' >/dev/null 2>&1 || true
    rm -rf "${dest:?}/$app_name"
    ditto "$app_src" "$dest/$app_name"
    xattr -dr com.apple.quarantine "$dest/$app_name" 2>/dev/null || true
    say "Installed $tag to $dest/$app_name"
    open "$dest/$app_name"
    ;;
  *)
    taskkill //IM AtlasMusic.exe //F >/dev/null 2>&1 || true
    say "Installing (no admin needed)..."
    win_exe="$(cygpath -w "$tmp/$name" 2>/dev/null || printf '%s' "$tmp/$name")"
    cmd.exe //c "\"$win_exe\" /VERYSILENT /SUPPRESSMSGBOXES /NORESTART /CURRENTUSER" || fail "the installer failed."
    app="$(cygpath -u "$LOCALAPPDATA" 2>/dev/null || printf '%s' "$LOCALAPPDATA")/Programs/AtlasMusic/AtlasMusic.exe"
    [ -f "$app" ] || fail "AtlasMusic.exe was not found after install."
    say "Installed $tag."
    cmd.exe //c start "" "$(cygpath -w "$app")" >/dev/null 2>&1 || true
    ;;
esac

printf '  Atlas Music is running.\n\n'
