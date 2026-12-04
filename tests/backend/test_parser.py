import unittest

from backend.models import INSTRUMENTAL, LINE_SYNCED, NOT_FOUND, UNSYNCED, WORD_SYNCED
from backend.parser import ParseError, build_lyrics, parse_lrc, parse_lyricsfile, parse_plain

from .helpers import LINE_YAML, LRC, WORD_YAML, cand


class LyricsfileTests(unittest.TestCase):
    def test_word_end_derivation(self):
        status, lines = parse_lyricsfile(WORD_YAML, 10000)
        self.assertEqual(status, WORD_SYNCED)
        self.assertEqual([l["text"] for l in lines], ["Hello world again", "Second line"])  # blank dropped
        self.assertEqual([l["id"] for l in lines], [0, 1])
        w = lines[0]["words"]
        self.assertEqual([x["text"] for x in w], ["Hello", "world", "again"])  # trailing spaces stripped
        self.assertEqual([(x["start_ms"], x["end_ms"]) for x in w], [(1000, 1500), (1500, 2200), (2200, 3000)])
        self.assertEqual([x["id"] for x in w], [0, 1, 2])
        self.assertEqual((lines[0]["end_ms"], lines[1]["start_ms"]), (3000, 6000))  # gap preserved
        self.assertEqual(lines[1]["words"][-1]["end_ms"], 8000)

    def test_line_only_lyricsfile(self):
        status, lines = parse_lyricsfile(LINE_YAML, 9000)
        self.assertEqual(status, LINE_SYNCED)
        self.assertEqual([(l["start_ms"], l["end_ms"], l["words"]) for l in lines], [(1000, 2500, []), (4000, 5000, [])])

    def test_missing_words_on_one_line_downgrades(self):
        y = WORD_YAML.replace("  words:\n  - text: 'Second '\n    start_ms: 6000\n  - text: line\n    start_ms: 7000\n", "")
        status, lines = parse_lyricsfile(y, 10000)
        self.assertEqual(status, LINE_SYNCED)
        self.assertTrue(all(l["words"] == [] for l in lines))

    def test_non_monotonic_words_downgrade(self):
        y = WORD_YAML.replace("start_ms: 2200", "start_ms: 1200")
        self.assertEqual(parse_lyricsfile(y)[0], LINE_SYNCED)

    def test_word_outside_line_downgrades(self):
        y = WORD_YAML.replace("start_ms: 2200", "start_ms: 3500")
        self.assertEqual(parse_lyricsfile(y)[0], LINE_SYNCED)

    def test_numeric_text_coerced(self):
        status, lines = parse_lyricsfile("lines:\n- text: 20\n  start_ms: 0\n  end_ms: 1000\n")
        self.assertEqual(lines[0]["text"], "20")

    def test_malformed_yaml(self):
        for bad in ["lines: [", "- just a list", "lines: 5", "lines:\n- text: a\n  start_ms: true\n",
                    "lines:\n- text: a\n  start_ms: -5\n", "lines:\n- text: [1,2]\n  start_ms: 1\n", "",
                    "!!python/object:os.system {}", "lines:\n- 1\n"]:
            with self.subTest(bad=bad):
                with self.assertRaises(ParseError):
                    parse_lyricsfile(bad)

    def test_alias_bomb_bounded(self):
        bomb = "a: &a [x,x,x,x,x,x,x,x,x]\nb: &b [*a,*a,*a,*a,*a,*a,*a,*a,*a]\nc: &c [*b,*b,*b,*b,*b,*b,*b,*b,*b]\nlines: *c\n"
        with self.assertRaises(ParseError):
            parse_lyricsfile(bomb)


class LrcTests(unittest.TestCase):
    def test_parse_and_ends(self):
        lines = parse_lrc(LRC, 9000)
        self.assertEqual([l["text"] for l in lines], ["First line", "Second line", "Third"])
        # end of "First line" = the blank line's timestamp (gap preserved)
        self.assertEqual([(l["start_ms"], l["end_ms"]) for l in lines], [(1000, 3500), (5250, 7000), (7000, 9000)])
        self.assertTrue(all(l["words"] == [] for l in lines))

    def test_last_line_without_duration(self):
        self.assertEqual(parse_lrc("[01:00.5]x")[-1]["end_ms"], 65500)

    def test_multi_timestamps_offset_and_word_tags(self):
        lines = parse_lrc("[offset:500]\n[00:10.00][00:02.00]Chorus <00:02.50>word\n[00:05.00]Verse\n")
        self.assertEqual([(l["text"], l["start_ms"]) for l in lines], [("Chorus word", 1500), ("Verse", 4500), ("Chorus word", 9500)])
        self.assertEqual([l["id"] for l in lines], [0, 1, 2])

    def test_no_timestamps(self):
        with self.assertRaises(ParseError):
            parse_lrc("just text\nno times")


class BuildTests(unittest.TestCase):
    def test_priority(self):
        self.assertEqual(build_lyrics(cand(word=True), 10000, True)[0], WORD_SYNCED)
        self.assertEqual(build_lyrics(cand(), 10000, True)[0], LINE_SYNCED)
        self.assertEqual(build_lyrics(cand(synced=False), 10000, True)[0], UNSYNCED)
        self.assertEqual(build_lyrics(cand(instrumental=True), 10000, True)[0], INSTRUMENTAL)
        self.assertEqual(build_lyrics(cand(synced=False, plain=False), 10000, True)[0], NOT_FOUND)

    def test_untimed_relaxed_match_is_unsynced(self):
        status, lines = build_lyrics(cand(word=True), 10000, False)
        self.assertEqual(status, UNSYNCED)
        self.assertTrue(all(l["start_ms"] is None and l["end_ms"] is None and l["words"] == [] for l in lines))

    def test_bad_lyricsfile_falls_back_to_lrc(self):
        c = cand(lyricsfile="lines: [", word=True)
        self.assertEqual(build_lyrics(c, 10000, True)[0], LINE_SYNCED)

    def test_plain(self):
        lines = parse_plain("a\n\n  b  \n")
        self.assertEqual([(l["id"], l["text"], l["start_ms"]) for l in lines], [(0, "a", None), (1, "b", None)])


if __name__ == "__main__":
    unittest.main()
