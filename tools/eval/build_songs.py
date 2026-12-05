"""Build tools/eval/songs.json from tools/eval/artists.txt by enumerating LRCLIB (no lists from memory).

Per artist: /api/search?q=<artist> [+ a common title word] until >= PER_ARTIST distinct clean titles with
synced lyrics are seen (or the word list is exhausted). Titles are cleaned with the backend's own
`candidate_parts` (strips "Artist - " prefixes and promo brackets); records whose credited artist is not the
queried artist, version variants (live/remix/acoustic...), and junk titles are dropped. Titles seen in more
records rank first (popularity proxy, filters one-off uploads). Never prints lyric text.

    python -m tools.eval.build_songs [--per-artist 10]
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections import defaultdict
from pathlib import Path

from tools.eval.lrc import ROOT, CachedClient  # noqa: F401  (sets sys.path)
from backend.lrclib import parse_record
from backend.matcher import artist_sim, candidate_parts
from backend.normalize import norm, version_tokens

HERE = Path(__file__).resolve().parent
WORDS = ["", "love", "you", "the", "me", "my", "night", "heart", "baby", "time", "life", "girl", "go"]
JUNK_RE = re.compile(r"(?i)\b(remix|live|acoustic|version|cover|karaoke|instrumental|demo|edit|mix|medley|"
                     r"mashup|sped|slowed|reverb|nightcore|tiktok|8d|reprise|interlude|intro|outro|skit)\b")


def clean_rows(rows, artist):
    out = []
    for row in rows:
        c = parse_record(row)
        if c is None or c.instrumental or not c.synced_lyrics:
            continue
        t, a, _ = candidate_parts(c)
        if artist_sim(artist, a) < 0.9:
            continue
        t = re.sub(r"\s+", " ", t).strip(" -–—\"'")
        t = re.sub(r"^\d{1,2}[.)]?\s+", "", t)  # track numbers
        an = re.escape(artist)
        t = re.sub(rf"(?i)^{an}\s*[-:–]?\s+(?=\S)", "", t)  # "Queen Killer Queen"
        t = re.sub(rf"(?i)\s*[-–]\s*{an}$", "", t).strip(" -–—\"'")  # "Killer Queen-Queen"
        if not t or len(t) > 60 or JUNK_RE.search(t) or version_tokens(c.track_name):
            continue
        if norm(t) == norm(artist) or " - " in t or "/" in t or not re.search(r"[A-Za-z]", t):
            continue
        if re.search(r"[^\x00-ɏ’‘“”…]", t):  # non-Latin scripts: English-only eval
            continue
        out.append((t, c.duration_s))
    return out


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--per-artist", type=int, default=10)
    args = ap.parse_args(argv)
    artists = list(dict.fromkeys(a.strip() for a in (HERE / "artists.txt").read_text(encoding="utf-8").splitlines()
                                 if a.strip()))
    cli = CachedClient()
    songs = []
    for ai, artist in enumerate(artists):
        counts = defaultdict(int)
        names = {}
        for w in WORDS:
            q = f"{artist} {w}".strip()
            try:
                rows = cli.raw_search(q=q)
            except Exception as e:
                print(f"  {artist!r} q={q!r}: {type(e).__name__} {e}", file=sys.stderr)
                continue
            if not isinstance(rows, list):
                continue
            for t, _ in clean_rows(rows, artist):
                k = norm(t)
                counts[k] += 1
                names.setdefault(k, t)
            if len(counts) >= args.per_artist * 1.5:
                break
        ranked = sorted(counts, key=lambda k: (-counts[k], k))[: args.per_artist]
        for k in ranked:
            songs.append({"artist": artist, "title": names[k], "n_records_seen": counts[k]})
        print(f"[{ai + 1}/{len(artists)}] {artist}: {len(ranked)} titles (net {cli.misses} req)", flush=True)
    seen, uniq = set(), []
    for s in songs:
        k = (norm(s["artist"]), norm(s["title"]))
        if k not in seen:
            seen.add(k)
            uniq.append(s)
    (HERE / "songs.json").write_text(json.dumps(uniq, indent=1, ensure_ascii=False), encoding="utf-8")
    print(f"wrote {len(uniq)} songs")


if __name__ == "__main__":
    main()
