"""LRCLIB payload -> PROTOCOL `lines` lists. Never fabricates timing.

- word_synced: only from `lyricsfile` words (word end = next word start, last word end = line end_ms);
  every kept line must carry valid words or the whole track is downgraded to line_synced.
- line_synced: from lyricsfile lines or `syncedLyrics` LRC; `words: []`.
  Line end = the next timestamp *including* blank LRC lines (computed before blanks are dropped, so
  instrumental gaps stay gaps); last line end = duration or start + 5000. lyricsfile keeps its own end_ms.
- unsynced: plain text, `start_ms`/`end_ms` null.
"""

from __future__ import annotations

import logging
import re

import yaml

from .models import (
    INSTRUMENTAL, LINE_SYNCED, NOT_FOUND, UNSYNCED, WORD_SYNCED, Candidate,
)

log = logging.getLogger("starlyrics.backend.parser")

MAX_TEXT_BYTES = 1_000_000
MAX_LINES = 2000
MAX_WORDS_PER_LINE = 300
MAX_LINE_CHARS = 1000
MAX_MS = 6 * 3600 * 1000
LAST_LINE_FALLBACK_MS = 5000


class ParseError(ValueError):
    pass


_DIGITS_RE = re.compile(r"[0-9]{1,9}")


def _int_ms(v, what: str) -> int:
    """Strict millisecond field. The lyricsfile is loaded with yaml.BaseLoader, so every scalar is the
    original string: accept only plain ASCII digits (no sign, exponent, hex, sexagesimal, '.inf')."""
    if not isinstance(v, str) or not _DIGITS_RE.fullmatch(v):
        raise ParseError(f"{what} not an integer")
    n = int(v)
    if n > MAX_MS:
        raise ParseError(f"{what} out of range")
    return n


def _opt_int_ms(v, what: str) -> int | None:
    if v is None or v == "" or v in ("null", "~", "Null", "NULL"):
        return None
    return _int_ms(v, what)


def _text(v) -> str:
    """Lyric text exactly as written (BaseLoader: never re-typed; '' for an empty scalar)."""
    if v is None:
        return ""
    if not isinstance(v, str):
        raise ParseError("text not a string")
    if len(v) > MAX_LINE_CHARS:
        raise ParseError("text too long")
    return v


# ------------------------------------------------------------------ lyricsfile (YAML)

def parse_lyricsfile(src: str, duration_ms: int | None = None) -> tuple[str, list[dict]]:
    """Return (WORD_SYNCED | LINE_SYNCED, lines). Raises ParseError on malformed input."""
    if not isinstance(src, str) or not src.strip():
        raise ParseError("empty lyricsfile")
    if len(src.encode("utf-8", "ignore")) > MAX_TEXT_BYTES:
        raise ParseError("lyricsfile too large")
    try:
        # BaseLoader: no implicit typing (YAML 1.1 would turn the lyric word "no" into False, "12:30"
        # into 750, "0x10" into 16 ...). It only constructs str / list / dict, so it is as safe as
        # safe_load; numeric fields are converted explicitly by _int_ms.
        doc = yaml.load(src, Loader=yaml.BaseLoader)  # noqa: S506 - BaseLoader constructs no objects
    except Exception as e:  # YAMLError, and ValueError/OverflowError raised by scalar construction (SEC-02)
        raise ParseError(f"yaml: {type(e).__name__}") from None
    if not isinstance(doc, dict):
        raise ParseError("lyricsfile root not a mapping")
    raw_lines = doc.get("lines")
    if not isinstance(raw_lines, list) or not raw_lines:
        raise ParseError("no lines")
    if len(raw_lines) > MAX_LINES:
        raise ParseError("too many lines")

    parsed = []
    for i, ln in enumerate(raw_lines):
        if not isinstance(ln, dict):
            raise ParseError("line not a mapping")
        text = _text(ln.get("text")).strip()
        start = _int_ms(ln.get("start_ms"), "line start")
        end_raw = ln.get("end_ms")
        end = _opt_int_ms(end_raw, "line end")
        words_raw = ln.get("words")
        words = None
        if words_raw is not None:
            if not isinstance(words_raw, list) or len(words_raw) > MAX_WORDS_PER_LINE:
                raise ParseError("bad words list")
            words = []
            for w in words_raw:
                if not isinstance(w, dict):
                    raise ParseError("word not a mapping")
                words.append((_text(w.get("text")), _int_ms(w.get("start_ms"), "word start")))
        parsed.append((i, text, start, end, words))

    parsed.sort(key=lambda p: (p[2], p[0]))  # stable by start
    # line end: own end_ms if valid, else next line start (incl. blank lines), else duration/+5 s
    with_end = []
    for k, (i, text, start, end, words) in enumerate(parsed):
        nxt = parsed[k + 1][2] if k + 1 < len(parsed) else None
        if end is None or end < start:
            end = nxt if nxt is not None and nxt >= start else _last_end(start, duration_ms)
        with_end.append((text, start, end, words))

    kept = [(t, s, e, w) for (t, s, e, w) in with_end if t]
    if not kept:
        raise ParseError("no non-empty lines")

    word_ok = all(_valid_words(w, s, e) for (t, s, e, w) in kept)
    lines = []
    for idx, (text, start, end, words) in enumerate(kept):
        line = {"id": idx, "text": text, "start_ms": start, "end_ms": end, "words": []}
        if word_ok:
            line["words"] = _build_words(words, end)
        lines.append(line)
    return (WORD_SYNCED if word_ok else LINE_SYNCED), lines


def _valid_words(words, start: int, end: int) -> bool:
    if not words:
        return False
    texts = [t for (t, _) in words if t.strip()]
    if not texts:
        return False
    prev = None
    for (t, ws) in words:
        if ws < start or ws > end:
            return False
        if prev is not None and ws < prev:
            return False
        prev = ws
    return True


def _build_words(words, line_end: int) -> list[dict]:
    kept = [(t.rstrip(), ws) for (t, ws) in words]
    kept = [(t.lstrip() if t.strip() else "", ws) for (t, ws) in kept]
    kept = [(t, ws) for (t, ws) in kept if t]
    out = []
    for j, (t, ws) in enumerate(kept):
        we = kept[j + 1][1] if j + 1 < len(kept) else line_end
        out.append({"id": j, "text": t, "start_ms": ws, "end_ms": max(we, ws)})
    return out


def _last_end(start: int, duration_ms: int | None) -> int:
    if duration_ms and duration_ms > start:
        return int(duration_ms)
    return start + LAST_LINE_FALLBACK_MS


# ------------------------------------------------------------------ LRC

_TS_RE = re.compile(r"\[(\d{1,3}):(\d{1,2})(?:[.:](\d{1,3}))?\]")
_TAG_RE = re.compile(r"^\[([a-zA-Z#]+):(.*)\]\s*$")
_WORD_TAG_RE = re.compile(r"<\d{1,3}:\d{1,2}(?:[.:]\d{1,3})?>")


def _ts_ms(m: re.Match) -> int:
    mm, ss, frac = int(m.group(1)), int(m.group(2)), m.group(3)
    ms = 0
    if frac:
        ms = int(frac.ljust(3, "0")[:3]) if len(frac) <= 3 else int(frac[:3])
    return (mm * 60 + ss) * 1000 + ms


def parse_lrc(src: str, duration_ms: int | None = None) -> list[dict]:
    """LRC -> line_synced lines. Raises ParseError if no timed non-empty line exists."""
    if not isinstance(src, str) or not src.strip():
        raise ParseError("empty LRC")
    if len(src.encode("utf-8", "ignore")) > MAX_TEXT_BYTES:
        raise ParseError("LRC too large")
    offset = 0
    entries: list[tuple[int, int, str]] = []
    for n, raw in enumerate(src.splitlines()):
        line = raw.strip()
        if not line:
            continue
        tag = _TAG_RE.match(line)
        if tag and not _TS_RE.match(line):
            if tag.group(1).lower() == "offset":
                try:
                    offset = int(tag.group(2).strip())
                except ValueError:
                    pass
            continue
        stamps = []
        pos = 0
        while True:
            m = _TS_RE.match(line, pos)
            if not m:
                break
            stamps.append(_ts_ms(m))
            pos = m.end()
        if not stamps:
            continue
        text = _WORD_TAG_RE.sub("", line[pos:])
        text = re.sub(r"\s+", " ", text).strip()
        if len(text) > MAX_LINE_CHARS:
            raise ParseError("LRC line too long")
        for t in stamps:
            entries.append((max(0, t - offset), n, text))
        if len(entries) > MAX_LINES * 2:
            raise ParseError("too many LRC lines")
    if not entries:
        raise ParseError("no timestamps")
    entries.sort(key=lambda e: (e[0], e[1]))
    out = []
    for k, (t, _, text) in enumerate(entries):
        if not text:
            continue
        # end = next strictly later timestamp (blank lines included), else duration / +5 s
        end = next((e[0] for e in entries[k + 1:] if e[0] > t), None)
        if end is None:
            end = _last_end(t, duration_ms)
        out.append({"id": 0, "text": text, "start_ms": t, "end_ms": end, "words": []})
    if not out:
        raise ParseError("no non-empty LRC lines")
    for i, ln in enumerate(out):
        ln["id"] = i
    return out


# ------------------------------------------------------------------ plain

def parse_plain(src: str) -> list[dict]:
    if not isinstance(src, str):
        raise ParseError("plain not a string")
    if len(src.encode("utf-8", "ignore")) > MAX_TEXT_BYTES:
        raise ParseError("plain too large")
    texts = []
    for raw in src.splitlines():
        t = _WORD_TAG_RE.sub("", _TS_RE.sub("", raw))
        t = re.sub(r"\s+", " ", t).strip()
        if t:
            texts.append(t[:MAX_LINE_CHARS])
        if len(texts) > MAX_LINES:
            break
    if not texts:
        raise ParseError("no plain lines")
    return [{"id": i, "text": t, "start_ms": None, "end_ms": None, "words": []} for i, t in enumerate(texts)]


# ------------------------------------------------------------------ candidate -> payload parts

def build_lyrics(c: Candidate, duration_ms: int | None, timed: bool) -> tuple[str, list[dict]]:
    """Return (status, lines) for an accepted candidate. `timed=False` (relaxed match) -> unsynced."""
    if c.instrumental:
        return INSTRUMENTAL, []
    if timed:
        if c.lyricsfile:
            try:
                return parse_lyricsfile(c.lyricsfile, duration_ms)
            except Exception as e:  # a poisoned record must never escape as an exception (SEC-02)
                log.info("lyricsfile rejected for #%s: %s", c.id, type(e).__name__)
        if c.synced_lyrics:
            try:
                return LINE_SYNCED, parse_lrc(c.synced_lyrics, duration_ms)
            except Exception as e:
                log.info("syncedLyrics rejected for #%s: %s", c.id, type(e).__name__)
    for src in (c.plain_lyrics, c.synced_lyrics):
        if src:
            try:
                return UNSYNCED, parse_plain(src)
            except Exception:
                continue
    return NOT_FOUND, []
