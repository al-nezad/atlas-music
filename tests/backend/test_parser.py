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


class YamlNoImplicitTypingTests(unittest.TestCase):
    """v1.1 regression: YAML 1.1 implicit typing must never alter lyric text (live bug: "no" -> "false")."""

    WORDS = ["no", "yes", "on", "off", "null", "~", "12:30", "0x10", "1e3", ".inf", "010", "True", "'quoted'",
             "NO", "Off", "-.inf", ".nan", "2001-12-14", "+12", "<<", "=", "false"]

    def _doc(self, words):
        out = ["lines:", "- text: " + " ".join(w for w in words), "  start_ms: 1000", "  end_ms: 9000", "  words:"]
        t = 1000
        for w in words:
            out += [f"  - text: {w}", f"    start_ms: {t}"]
            t += 100
        out += ["- text: no", "  start_ms: 9000", "  end_ms: 9500", "  words:", "  - text: no", "    start_ms: 9000"]
        return "\n".join(out) + "\n"

    def test_words_round_trip_exactly(self):
        status, lines = parse_lyricsfile(self._doc(self.WORDS))
        self.assertEqual(status, WORD_SYNCED)
        expected = [("quoted" if w == "'quoted'" else w) for w in self.WORDS]  # YAML quoting removed, text kept
        self.assertEqual([w["text"] for w in lines[0]["words"]], expected)
        self.assertEqual(lines[0]["text"], " ".join(self.WORDS))
        self.assertEqual(lines[1]["text"], "no")
        self.assertEqual(lines[1]["words"][0]["text"], "no")

    def test_quoted_and_empty_text(self):
        status, lines = parse_lyricsfile(
            "lines:\n- text: \"yes\"\n  start_ms: 0\n  end_ms: 10\n- text:\n  start_ms: 10\n  end_ms: 20\n"
            "- text: ''\n  start_ms: 20\n  end_ms: 30\n- text: off\n  start_ms: 30\n  end_ms: 40\n")
        self.assertEqual([(l["text"], l["start_ms"]) for l in lines], [("yes", 0), ("off", 30)])

    def test_numeric_fields_strict(self):
        ok = "lines:\n- text: a\n  start_ms: {v}\n  end_ms: 99999\n"
        self.assertEqual(parse_lyricsfile(ok.format(v="0012"))[1][0]["start_ms"], 12)
        for bad in ["-5", "1e3", "0x10", "12:30", ".inf", "1.5", "true", "''", "999999999999", "1_000", " 5"]:
            with self.subTest(bad=bad):
                with self.assertRaises(ParseError):
                    parse_lyricsfile(ok.format(v=bad if bad != " 5" else "'  5'"))
        # optional end_ms may be absent/empty -> next start / duration
        _, lines = parse_lyricsfile("lines:\n- text: a\n  start_ms: 5\n  end_ms:\n", 1000)
        self.assertEqual(lines[0]["end_ms"], 1000)

    def test_no_python_objects(self):
        with self.assertRaises(ParseError):
            parse_lyricsfile("!!python/object/apply:os.system ['echo x']\n")
        with self.assertRaises(ParseError):
            parse_lyricsfile("lines: !!python/name:os.system\n")
