"""Title / artist cleaning and query interpretation (DESIGN_NOTES "Track matching" steps 1-2)."""

from __future__ import annotations

import html
import re
import unicodedata

from .models import Query, QueryPlan

# Promo brackets: "(Official Video)", "[4K Remastered 2011]", "(Lyrics)" ... Word boundaries added so that
# e.g. "(Withdrawn)" is not stripped because it contains "hd".
_PROMO_WORDS = (
    r"official|lyric|lyrics|video|audio|visuali[sz]er|4k|hd|hq|mv|m/v|"
    r"remaster(?:ed)?(?: \d{4})?|explicit|clean"
)
# SEC-01: every bracket-content class excludes *all* brackets ([^()[\]]), so matching stays linear on
# hostile inputs like "([([([..." (the old [^)\]] let each "(" start a new super-quadratic backtrack).
_IN = r"[^\(\)\[\]]"
PROMO_RE = re.compile(
    r"\s*[\(\[]" + _IN + r"*\b(?:" + _PROMO_WORDS + r")\b" + _IN + r"*[\)\]]", re.IGNORECASE
)
# "(feat. X)", "[ft X]", "(with X)", "(featuring X)"
FEAT_BRACKET_RE = re.compile(
    r"\s*[\(\[]\s*(?:feat\.?|ft\.?|featuring|with)\s+(" + _IN + r"+)[\)\]]", re.IGNORECASE
)
# bare trailing "ft. X" / "feat. X" / "featuring X" (not bare "with": "Dance With Me")
FEAT_TRAIL_RE = re.compile(r"\s+(?:feat\.?|ft\.?|featuring)\s+(.+)$", re.IGNORECASE)
# unbracketed trailing promo: "Song Video With Lyrics", "Song Official Music Video", "Song Official Audio"
TRAIL_PROMO_RE = re.compile(
    r"\s+(?:(?:official\s+)?(?:music|lyrics?|lyrical|full)\s+video|official\s+video|video\s+(?:with|w/)\s+lyrics?"
    r"|official\s+audio)(?:\s+(?:with|w/)\s+lyrics?)?\s*$",
    re.IGNORECASE,
)
# promo words that indicate a *video / upload* (not "(Remastered 2011)", "(Explicit)", "(Clean)")
VIDEO_TAG_RE = re.compile(
    r"[\(\[]" + _IN + r"*\b(?:official|video|lyric|lyrics|audio|visuali[sz]er|mv|m/v|4k|hd|hq)\b" + _IN + r"*[\)\]]",
    re.IGNORECASE,
)
PIPE_TAIL_RE = re.compile(r"\s*(?:\||//|｜).*$")
# Spotify-style version suffixes: "Song - Remastered 2011", "Song - From \"Film\"", "Song - Radio Edit"
SUFFIX_RE = re.compile(
    r"\s+[-–—]\s+(?:(?:\d{4}\s+)?remaster(?:ed)?(?:\s+\d{4})?(?:\s+version)?|"
    r"from\s+.+|radio\s+edit|single\s+version|album\s+version|mono|stereo|"
    r"original\s+mix|bonus\s+track)\s*$",
    re.IGNORECASE,
)
DASH_SPLIT_RE = re.compile(r"\s+[-–—~]\s+")
ARTIST_SPLIT_RE = re.compile(
    r"\s*(?:,|;|/|&|\+|\s+x\s+|\s+and\s+|\s+feat\.?\s+|\s+ft\.?\s+|\s+featuring\s+|\s+with\s+|\s+vs\.?\s+)\s*",
    re.IGNORECASE,
)
CREDIT_SPLIT_RE = re.compile(
    r"\s*(?:,|;|\s+feat\.?\s+|\s+ft\.?\s+|\s+featuring\s+|\s+with\s+|\s+vs\.?\s+)\s*",
    re.IGNORECASE,
)
CHANNEL_SUFFIX_RE = re.compile(
    r"(?:\s*-\s*topic|vevo|\s+official(?:\s+channel)?|\s+music)\s*$", re.IGNORECASE
)
MAX_TEXT_CHARS = 1024  # every regex below runs on at most this many characters
QUOTES = "\"'“”‘’«»「」"
VERSION_TOKENS = frozenset(
    {
        "remix", "live", "acoustic", "instrumental", "karaoke", "cover", "sped", "slowed",
        "nightcore", "extended", "demo", "reprise", "unplugged", "orchestral", "rework",
        "reverb", "8d", "bootleg", "mashup", "piano", "edit", "version",
    }
)
# Version markers are identity-relevant (Hard rule 0): a promo bracket such as "(Remix / Lyric Video)"
# loses its promo words but keeps the version words.
VERSION_PHRASE_RE = re.compile(
    r"\b(?:remix|live|acoustic|sped[ -]up|slowed(?: \+ reverb| and reverb)?|extended(?: mix| version)?|"
    r"radio edit|edit|unplugged|instrumental|reprise|demo|karaoke|nightcore|8d|piano version|"
    r"(?:acoustic|live|remix|extended|single|album|radio|clean|explicit) version)\b",
    re.IGNORECASE,
)
_VERSION_BRACKET_RE = re.compile(r"\s*[\(\[][^\(\)\[\]]*[\)\]]")
_VERSION_DASH_RE = re.compile(r"\s+[-–—]\s+[^-–—]*$")

BROWSER_HINTS = (
    "msedge", "chrome", "firefox", "308046b0af4a39cb", "opera", "brave", "vivaldi", "arc", "browser",
)


_BIDI_AND_INVISIBLE = dict.fromkeys(
    map(ord, "​‎‏‪‫‬‭‮⁦⁧⁨⁩﻿")
)


def fix_surrogates(v: str) -> str:
    """Keep valid surrogate pairs, replace lone surrogates with U+FFFD (SEC-04)."""
    return v.encode("utf-16", "surrogatepass").decode("utf-16", "replace")


def sanitize_text(v, cap: int = 300) -> str:
    """Untrusted single-line metadata (GSMTC strings, LRCLIB names): no lone surrogates, no control or
    bidi-override characters, whitespace collapsed, length capped (SEC-04)."""
    if not isinstance(v, str):
        return ""
    v = fix_surrogates(v[: cap * 4])
    v = "".join(" " if unicodedata.category(ch) in ("Cc", "Cs") else ch for ch in v)
    v = v.translate(_BIDI_AND_INVISIBLE)
    return " ".join(v.split())[:cap]


def _base(s: str | None) -> str:
    if not s:
        return ""
    s = unicodedata.normalize("NFKC", html.unescape(str(s)[:MAX_TEXT_CHARS]))  # SEC-01 defense in depth
    s = s.replace("​", "")
    return re.sub(r"\s+", " ", s).strip()


def norm(s: str | None) -> str:
    """Comparison key: NFKC, unescape, casefold, & -> and, punctuation removed, spaces collapsed."""
    s = _base(s).casefold()
    s = s.replace("&", " and ").replace("’", "'").replace("'", "")
    s = re.sub(r"[^\w\s]", " ", s)
    s = s.replace("_", " ")
    return re.sub(r"\s+", " ", s).strip()


def is_browser(source_app: str | None) -> bool:
    s = (source_app or "").casefold()
    return any(h in s for h in BROWSER_HINTS)


def _strip_quotes(s: str) -> str:
    s = s.strip()
    while len(s) >= 2 and s[0] in QUOTES and s[-1] in QUOTES:
        s = s[1:-1].strip()
    return s.strip(" " + QUOTES) if s and (s[0] in QUOTES or s[-1] in QUOTES) else s


def clean_title(raw: str | None, *, strip_suffix: bool = True) -> tuple[str, list[str], bool]:
    """Return (clean title, featured artists, had_video_tag).

    had_video_tag is True only for video/upload promo ("(Official Video)", "Video With Lyrics", "(Audio)"),
    never for release tags such as "(Remastered 2011)" / "(Explicit)" that streaming apps also use."""
    s = _base(raw)
    had_promo = bool(VIDEO_TAG_RE.search(s))

    def _keep_version(m: re.Match) -> str:
        kept = [v.group(0) for v in VERSION_PHRASE_RE.finditer(m.group(0))]
        return f" ({' '.join(kept)})" if kept else ""

    s = PROMO_RE.sub(_keep_version, s)
    feats: list[str] = []
    for m in FEAT_BRACKET_RE.finditer(s):
        feats.extend(split_artists(m.group(1)))
    s = FEAT_BRACKET_RE.sub("", s)
    s = PIPE_TAIL_RE.sub("", s)
    if TRAIL_PROMO_RE.search(s):
        had_promo = True
        s = TRAIL_PROMO_RE.sub("", s)
    m = FEAT_TRAIL_RE.search(s)
    if m:
        tail = PROMO_RE.sub("", m.group(1))
        feats.extend(split_artists(tail))
        s = s[: m.start()]
    if strip_suffix:
        s = SUFFIX_RE.sub("", s)
    s = re.sub(r"\s*[\(\[]\s*[\)\]]", "", s)  # empty brackets left behind
    s = _strip_quotes(re.sub(r"\s+", " ", s).strip(" -–—|:"))
    return s, [f for f in feats if f], had_promo


def split_artists(raw: str | None, pattern: re.Pattern = ARTIST_SPLIT_RE) -> list[str]:
    """Split a credit string on every separator (, & x and feat ...). Used for scoring."""
    s = _base(raw)
    if not s:
        return []
    parts = [p.strip(" " + QUOTES) for p in pattern.split(s)]
    return [p for p in parts if p]


def clean_artist(raw: str | None) -> tuple[str, list[str]]:
    """Return (primary credit, other credited artists). Splits only on strong separators
    (comma, feat., with ...) so that "Simon & Garfunkel" stays one artist."""
    parts = split_artists(raw, CREDIT_SPLIT_RE)
    if not parts:
        return "", []
    return parts[0], parts[1:]


def channel_artist(raw: str | None) -> str:
    """'TheWeekndVEVO' -> 'TheWeeknd', 'The Weeknd - Topic' -> 'The Weeknd'."""
    s = _base(raw)
    for _ in range(3):
        t = CHANNEL_SUFFIX_RE.sub("", s).strip()
        if t == s or not t:
            break
        s = t
    return s


def base_title(title: str) -> str:
    """Title without version markers, for *searching* only ("Die For You (Remix)" -> "Die For You");
    scoring still compares the markers."""
    s = _VERSION_BRACKET_RE.sub(lambda m: "" if VERSION_PHRASE_RE.search(m.group(0)) else m.group(0), title)
    s = _VERSION_DASH_RE.sub(lambda m: "" if VERSION_PHRASE_RE.search(m.group(0)) else m.group(0), s)
    return re.sub(r"\s+", " ", s).strip(" -") or title


def version_tokens(s: str) -> frozenset[str]:
    return frozenset(t for t in norm(s).split() if t in VERSION_TOKENS)


def similar_names(a: str, b: str) -> bool:
    from difflib import SequenceMatcher

    na, nb = norm(a).replace(" ", ""), norm(b).replace(" ", "")
    if not na or not nb:
        return False
    return na == nb or SequenceMatcher(None, na, nb).ratio() >= 0.85


def build_plan(artist_raw: str | None, title_raw: str | None, source_app: str | None = "") -> QueryPlan:
    """Interpret session metadata as one or more (artist, title, feats) queries."""
    title, tfeats, promo = clean_title(title_raw)
    primary_artist, afeats = clean_artist(artist_raw)
    channelish = bool(re.search(r"vevo\s*$|-\s*topic\s*$", _base(artist_raw), re.IGNORECASE))
    video_like = is_browser(source_app) or promo or channelish

    meta_artist = channel_artist(primary_artist) if video_like else primary_artist
    meta = Query(meta_artist, title, tuple(dict.fromkeys(tfeats + afeats)), "meta")
    queries: list[Query] = []

    parts = DASH_SPLIT_RE.split(title, maxsplit=1)
    if len(parts) == 2 and parts[0].strip() and parts[1].strip():
        left, right = parts[0].strip(), parts[1].strip()
        if video_like or similar_names(left, primary_artist) or similar_names(left, meta_artist):
            l_artist, l_feats = clean_artist(left)
            r_title, r_feats, _ = clean_title(right)
            if r_title and l_artist:
                feats = tuple(dict.fromkeys(l_feats + r_feats + tfeats))
                queries.append(Query(_strip_quotes(l_artist), r_title, feats, "split"))
                # the meta interpretation must keep the credited features too (identity, Hard rule 0)
                meta = Query(meta.artist, meta.title, tuple(dict.fromkeys(meta.feats + feats)), "meta")
    if meta.title and meta.artist:
        queries.append(meta)
    elif meta.title and not queries:
        queries.append(meta)
    if not queries:
        queries.append(Query(meta_artist, title, (), "meta"))
    # de-duplicate identical interpretations
    seen, uniq = set(), []
    for q in queries:
        k = (norm(q.artist), norm(q.title))
        if k not in seen:
            seen.add(k)
            uniq.append(q)
    return QueryPlan(queries=uniq, primary=uniq[0], video_like=video_like)


def cache_key(artist_raw: str | None, title_raw: str | None, duration_ms: int | None) -> str:
    bucket = "na" if not duration_ms else str(int(round(duration_ms / 1000 / 3)))
    return f"{norm(artist_raw)}|{norm(title_raw)}|{bucket}"
