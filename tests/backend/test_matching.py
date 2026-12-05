import unittest

from backend.matcher import decide, duration_hard_reject, feature_score
from backend.normalize import build_plan, channel_artist, clean_title, norm

from .helpers import cand, load_fixture_records


class NormalizeTests(unittest.TestCase):
    def test_promo_and_feat_stripped(self):
        t, feats, promo = clean_title("The Weeknd - Starboy ft. Daft Punk (Official Video)")
        self.assertEqual(t, "The Weeknd - Starboy")
        self.assertEqual(feats, ["Daft Punk"])
        self.assertTrue(promo)

    def test_bracket_feat_and_suffix(self):
        self.assertEqual(clean_title("Levitating (feat. DaBaby)")[:2], ("Levitating", ["DaBaby"]))
        self.assertEqual(clean_title("Let It Be - Remastered 2009")[0], "Let It Be")
        self.assertEqual(clean_title("Song [4K Remastered] | Some Channel")[0], "Song")

    def test_unbracketed_trailing_promo(self):
        t, _, promo = clean_title("Murder 2: Aye Khuda Video With Lyrics | Emraan Hashmi")
        self.assertEqual((t, promo), ("Murder 2: Aye Khuda", True))
        self.assertEqual(clean_title("Starboy Official Music Video")[0], "Starboy")
        self.assertEqual(clean_title("Video Killed the Radio Star")[0], "Video Killed the Radio Star")

    def test_word_boundary_keeps_real_brackets(self):
        self.assertEqual(clean_title("Love (Withdrawn)")[0], "Love (Withdrawn)")

    def test_channel_artist(self):
        self.assertEqual(channel_artist("TheWeekndVEVO"), "TheWeeknd")
        self.assertEqual(channel_artist("The Weeknd - Topic"), "The Weeknd")
        self.assertEqual(channel_artist("Dua Lipa Official"), "Dua Lipa")

    def test_norm(self):
        self.assertEqual(norm("  Beyoncé &amp; JAY-Z  "), "beyoncé and jay z")

    def test_youtube_plan(self):
        p = build_plan("TheWeekndVEVO", "The Weeknd - Starboy ft. Daft Punk (Official Video)", "MSEdge")
        self.assertTrue(p.video_like)
        self.assertEqual((p.primary.artist, p.primary.title, p.primary.feats), ("The Weeknd", "Starboy", ("Daft Punk",)))

    def test_release_tags_are_not_video(self):
        for t in ["Bohemian Rhapsody (Remastered 2011)", "Song (Explicit)", "Song (Clean)", "Home Video"]:
            with self.subTest(t=t):
                p = build_plan("Queen", t, "Spotify.exe")
                self.assertFalse(p.video_like)
        self.assertEqual(clean_title("Home Video")[0], "Home Video")
        self.assertEqual(build_plan("Queen", "Bohemian Rhapsody (Remastered 2011)", "Spotify.exe").primary.title,
                         "Bohemian Rhapsody")
        self.assertTrue(build_plan("Queen", "Bohemian Rhapsody (Official Video)", "Spotify.exe").video_like)

    def test_spotify_hyphen_not_split(self):
        p = build_plan("Some Artist", "Part One - Part Two", "Spotify.exe")
        self.assertFalse(p.video_like)
        self.assertEqual(p.primary.title, "Part One - Part Two")

    def test_spotify_split_when_left_is_artist(self):
        p = build_plan("Dua Lipa", "Dua Lipa - Levitating", "Spotify.exe")
        self.assertEqual((p.primary.artist, p.primary.title), ("Dua Lipa", "Levitating"))


class MatcherTests(unittest.TestCase):
    def test_spotify_exact(self):
        plan = build_plan("The Weeknd", "Starboy", "Spotify.exe")
        d = decide([cand(1)], plan, 230000)
        self.assertEqual(d.path, "strict")
        self.assertEqual(d.accepted.id, 1)
        self.assertTrue(d.timed)

    def test_real_fixture_spotify_starboy(self):
        rows = load_fixture_records("starboy_get.json")
        d = decide(rows, build_plan("The Weeknd", "Starboy", "Spotify.exe"), 230000)
        self.assertEqual((d.path, d.accepted.id), ("strict", 1017820))

    def test_youtube_starboy_relaxed_unsynced(self):
        # 274 s video vs 230 s recording: identity accepted, timing not trusted
        rows = load_fixture_records("starboy_get.json")
        plan = build_plan("TheWeekndVEVO", "The Weeknd - Starboy ft. Daft Punk (Official Video)", "MSEdge")
        d = decide(rows, plan, 274000)
        self.assertEqual(d.path, "relaxed")
        self.assertFalse(d.timed)
        self.assertEqual(d.accepted.artist_name, "The Weeknd")

    def test_youtube_matching_duration_is_strict(self):
        plan = build_plan("TheWeekndVEVO", "The Weeknd - Starboy (Official Video)", "MSEdge")
        d = decide([cand(1)], plan, 231000)
        self.assertEqual(d.path, "strict")

    def test_levitating_fixture_video_and_spotify(self):
        rows = load_fixture_records("levitating_search.json")
        d = decide(rows, build_plan("Dua Lipa", "Dua Lipa - Levitating (Official Music Video)", "Chrome"), 243000)
        self.assertEqual(d.path, "relaxed")
        d = decide(rows, build_plan("Dua Lipa", "Levitating", "Spotify.exe"), 203500)
        self.assertEqual(d.path, "strict")
        self.assertTrue(d.accepted.has_word_sync)  # word sync preferred among equal matches

    def test_real_fixture_levitating_video_uploads_not_competitors(self):
        # captured search results include user uploads titled "Dua Lipa - Levitating (Official Lyrics Video)"
        # by "Dua Lipa - Topic"; they are the same song, not competitors
        rows = load_fixture_records("levitating_video_search.json")
        d = decide(rows, build_plan("Dua Lipa", "Dua Lipa - Levitating (Official Music Video)", "MSEdge"), 243000)
        self.assertEqual(d.path, "relaxed")
        self.assertEqual((d.accepted.artist_name, d.accepted.track_name), ("Dua Lipa", "Levitating"))

    def test_spotify_never_relaxed(self):
        d = decide([cand(1, duration=274.0)], build_plan("The Weeknd", "Starboy", "Spotify.exe"), 230000)
        self.assertIsNone(d.accepted)

    def test_cover_rejected(self):
        plan = build_plan("The Weeknd", "Blinding Lights", "Spotify.exe")
        d = decide([cand(5, "Blinding Lights", "Teddy Swims", 200.0)], plan, 200000)
        self.assertIsNone(d.accepted)
        self.assertEqual(d.scored[0].reject, "artist")

    def test_cover_not_accepted_on_youtube_either(self):
        plan = build_plan("random uploader", "Blinding Lights (Official Video)", "MSEdge")
        d = decide([cand(5, "Blinding Lights", "Teddy Swims", 200.0)], plan, 260000)
        self.assertIsNone(d.accepted)

    def test_wrong_song_same_artist_rejected(self):
        plan = build_plan("The Weeknd", "Starboy", "Spotify.exe")
        d = decide([cand(2, "Save Your Tears", "The Weeknd", 230.0)], plan, 230000)
        self.assertIsNone(d.accepted)

    def test_remix_penalised(self):
        plan = build_plan("The Weeknd", "Starboy", "Spotify.exe")
        d = decide([cand(3, "Starboy (Kygo Remix)", "The Weeknd", 230.0)], plan, 230000)
        self.assertIsNone(d.accepted)

    def test_duration_tolerance(self):
        plan = build_plan("The Weeknd", "Starboy", "Spotify.exe")
        self.assertEqual(decide([cand(1, duration=232.0)], plan, 230000).path, "strict")
        self.assertIsNone(decide([cand(1, duration=238.0)], plan, 230000).accepted)  # D too low
        self.assertTrue(duration_hard_reject(230000, 250.0))
        self.assertFalse(duration_hard_reject(230000, 244.0))

    def test_unknown_duration_renormalised(self):
        d = decide([cand(1)], build_plan("The Weeknd", "Starboy", "Spotify.exe"), None)
        self.assertEqual(d.path, "strict")
        self.assertAlmostEqual(d.score, 1.0, places=3)

    def test_margin_against_different_song(self):
        plan = build_plan("Artist", "Lose Yourself", "Spotify.exe")
        a = cand(1, "Lose Yourself", "Artist", 200.0)
        b = cand(2, "Lose Myself", "Artist", 200.0)  # different song, S within 0.08
        d = decide([a, b], plan, 200000)
        self.assertIsNone(d.accepted)

    def test_same_song_other_upload_not_competitor(self):
        plan = build_plan("The Weeknd", "Starboy", "Spotify.exe")
        d = decide([cand(1), cand(2, duration=231.0, word=True)], plan, 230000)
        self.assertEqual(d.path, "strict")
        self.assertEqual(d.accepted.id, 2)  # word-synced upload within 0.03 preferred

    def test_features(self):
        self.assertEqual(feature_score([], []), 1.0)
        self.assertEqual(feature_score(["Daft Punk"], ["daft punk"]), 1.0)
        self.assertEqual(feature_score(["Daft Punk"], []), 0.5)
        plan = build_plan("The Weeknd", "Starboy (feat. Daft Punk)", "Spotify.exe")
        d = decide([cand(1, "Starboy", "The Weeknd, Daft Punk")], plan, 230000)
        self.assertEqual(d.path, "strict")

    def test_non_english_random_upload_not_found(self):
        plan = build_plan("R z Musical PANDA", "Atif aslam (AADAT UNPLUGGED)", "MSEdge")
        d = decide([cand(9, "Aadat", "Atif Aslam", 280.0), cand(10, "Aadat (Unplugged)", "Juggy D", 265.0)],
                   plan, 265221)
        self.assertIsNone(d.accepted)

    def test_instrumental_candidate(self):
        d = decide([cand(1, instrumental=True)], build_plan("The Weeknd", "Starboy", "Spotify.exe"), 230000)
        self.assertTrue(d.accepted.instrumental)


if __name__ == "__main__":
    unittest.main()


class VersionIdentityTests(unittest.TestCase):
    """Hard rule 0: a remix/live/acoustic... is a different recording (live bug: "Die For You (Remix /
    Lyric Video)" matched the original #6868210 without Ariana Grande's verse). Metadata-only fixture."""

    TITLE = "The Weeknd, Ariana Grande - Die For You (Remix / Lyric Video)"

    def rows(self):
        return load_fixture_records("die_for_you_versions.json")

    def test_promo_bracket_keeps_version_words(self):
        self.assertEqual(clean_title(self.TITLE)[0], "The Weeknd, Ariana Grande - Die For You (Remix)")
        self.assertEqual(clean_title("Song (Official Lyric Video)")[0], "Song")
        self.assertEqual(clean_title("Song (Live at Wembley) [Official Video]")[0], "Song (Live at Wembley)")
        from backend.normalize import base_title
        self.assertEqual(base_title("Die For You (Remix)"), "Die For You")
        self.assertEqual(base_title("Die For You - Remix"), "Die For You")
        self.assertEqual(base_title("Love (Withdrawn)"), "Love (Withdrawn)")

    def test_remix_matches_a_remix_record(self):
        from backend.matcher import record_versions
        d = decide(self.rows(), build_plan("TheWeekndVEVO", self.TITLE, "MSEdge"), 232000)
        self.assertEqual(d.path, "strict")
        self.assertNotEqual(d.accepted.id, 6868210)
        self.assertIn("remix", record_versions(d.accepted))
        self.assertAlmostEqual(d.accepted.duration_s, 233, delta=2)
        self.assertNotIn(6868210, [c.id for c in d.alternatives])
        rejected = {s.cand.id: s.reject for s in d.scored}
        self.assertEqual(rejected[6868210], "version")  # no marker, no Ariana credit

    def test_original_does_not_match_remix_records(self):
        from backend.matcher import record_versions
        d = decide(self.rows(), build_plan("The Weeknd", "Die For You", "Spotify.exe"), 260000)
        self.assertEqual(d.path, "strict")
        self.assertEqual(record_versions(d.accepted), frozenset())
        self.assertAlmostEqual(d.accepted.duration_s, 260, delta=2)

    def test_markerless_record_needs_duration_and_features(self):
        plan = build_plan("TheWeekndVEVO", self.TITLE, "MSEdge")
        same_rec = cand(1, "Die For You", "The Weeknd, Ariana Grande", 232.5)  # credits Ariana, same length
        self.assertEqual(decide([same_rec], plan, 232000).path, "strict")
        far = cand(2, "Die For You", "The Weeknd, Ariana Grande", 260.0)
        self.assertIsNone(decide([far], plan, 232000).accepted)  # duration differs -> other version
        solo = cand(3, "Die For You", "The Weeknd", 232.5)
        self.assertIsNone(decide([solo], plan, 232000).accepted)  # Ariana missing -> original

    def test_no_remix_record_gives_not_found(self):
        rows = [r for r in self.rows() if "remix" not in (r.track_name + (r.album_name or "")).lower()]
        d = decide(rows, build_plan("TheWeekndVEVO", self.TITLE, "MSEdge"), 232000)
        self.assertIsNone(d.accepted)

    def test_live_and_acoustic_rejected_for_studio_query(self):
        plan = build_plan("The Weeknd", "Starboy", "Spotify.exe")
        for t in ["Starboy (Live)", "Starboy - Acoustic", "Starboy (Sped Up)"]:
            with self.subTest(t=t):
                self.assertIsNone(decide([cand(4, t, "The Weeknd", 230.0)], plan, 230000).accepted)

    def test_search_uses_base_title(self):
        from backend.lookup import _steps
        steps = _steps(build_plan("TheWeekndVEVO", self.TITLE, "MSEdge"), 232000)
        self.assertEqual(steps[0], ("search", {"track_name": "Die For You", "artist_name": "The Weeknd"}))
        self.assertIn("Remix", steps[1][1]["q"])
