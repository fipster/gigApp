"""
Unit tests for sync_artists.py, with YouTube Music faked -- no network
calls.

Run with: python -m unittest test_sync_artists.py
"""

import contextlib
import io
import os
import tempfile
import unittest
from unittest import mock

import sync_artists as sync


def track(*artists, title="Song", video_type="MUSIC_VIDEO_TYPE_ATV"):
    return {"title": title, "videoType": video_type, "artists": [{"name": a, "id": None} for a in artists]}


def row(name, playlist="", active="", ignore="", category="", priority="", attended="", visited=""):
    return [name, playlist, active, ignore, category, priority, attended, visited]


class FakeYT:
    def __init__(self, playlists):
        self.playlists = playlists  # id -> (title, tracks)

    def get_playlist(self, playlist_id, limit):
        assert limit is None  # ytmusicapi's default stops at 100 songs
        if playlist_id not in self.playlists:
            raise KeyError(f"Unable to find 'contents' on {{response mentioning {playlist_id}}}")
        title, tracks = self.playlists[playlist_id]
        return {"title": title, "tracks": tracks}


def link(playlist_id):
    return f"https://music.youtube.com/playlist?list={playlist_id}&si=abc"


class PlaylistIdTests(unittest.TestCase):
    def test_link_forms(self):
        for value in (link("PL_a-1"), "https://www.youtube.com/watch?v=xyz&list=PL_a-1", "PL_a-1",
                      "https://music.youtube.com/playlist?list=PL_a-1#tasasem_teknohõng"):
            self.assertEqual(sync.playlist_id(value), "PL_a-1", value)

    def test_not_a_playlist_link(self):
        self.assertIsNone(sync.playlist_id("https://music.youtube.com/watch?v=xyz"))


class MatchKeyTests(unittest.TestCase):
    def test_spelling_variants_match(self):
        for a, b in (("AHAB", "Ahab"), ("Echo & The Bunnymen", "Echo and the Bunnymen"), ("The Cure", "Cure"),
                     ("Motörhead", "Motorhead"), ("A. Savage", "A Savage"), ("Thee Oh Sees", "Oh Sees")):
            self.assertEqual(sync.match_key(a), sync.match_key(b), (a, b))

    def test_distinct_names_stay_distinct(self):
        for a, b in (("Air", "Airiel"), ("!!!", "???"), ("Кино", "Аквариум"), ("The The", "Them")):
            self.assertNotEqual(sync.match_key(a), sync.match_key(b), (a, b))


class ArtistsFromTracksTests(unittest.TestCase):
    def test_first_credited_artist_only_without_repeats(self):
        names, *_ = sync.artists_from_tracks([track("Madlib", "Guest"), track("madlib"), track("Air")])
        self.assertEqual(names, ["Madlib", "Air"])

    def test_invisible_characters_are_stripped(self):
        self.assertEqual(sync.artists_from_tracks([track("Number One Ensemble \u200e")])[0], ["Number One Ensemble"])

    def test_channel_uploads_are_skipped_and_reported(self):
        names, skipped, _ = sync.artists_from_tracks([track("randomuser99", title="Rip", video_type="MUSIC_VIDEO_TYPE_UGC")])
        self.assertEqual((names, skipped), ([], ["randomuser99: Rip"]))

    def test_deleted_video_is_skipped_but_unavailable_song_is_kept(self):
        deleted = {**track("curedude77", video_type=None), "album": None}
        unavailable = {**track("Nitzer Ebb", video_type=None), "album": {"name": "Showtime", "id": None}}
        self.assertEqual(sync.artists_from_tracks([deleted, unavailable])[0], ["Nitzer Ebb"])

    def test_missing_artists_and_compilations_are_ignored(self):
        tracks = [{"title": "x", "artists": None}, {"title": "y", "artists": []}, track("Various Artists")]
        self.assertEqual(sync.artists_from_tracks(tracks), ([], [], set()))

    def test_solo_needs_one_song_without_other_artists(self):
        tracks = [track("The Scorpions", "Saif Abu Bakr"), track("Air", "Beck"), track("Air"), track("Romare", "romare")]
        self.assertEqual(sync.artists_from_tracks(tracks)[2], {"air", "romare"})


class MergeTests(unittest.TestCase):
    def test_new_artist_gets_label_defaults_and_sorted_position(self):
        rows = [row("Air"), row("Cure")]
        added, _ = sync.merge(rows, [("electro", {"category": "electro"}, ["Bicep"])])
        self.assertEqual(rows, [row("Air"), row("Bicep", "electro", category="electro"), row("Cure")])
        self.assertEqual(added, [rows[1]])

    def test_existing_artist_keeps_hand_edited_columns(self):
        rows = [row("AHAB", "metall", "FALSE", "TRUE", "est", "top", "TRUE", "Berlin")]
        added, updated = sync.merge(rows, [("nikumuss", {"category": "electro", "priority": "2"}, ["Ahab"])])
        self.assertEqual(rows, [row("AHAB", "metall; nikumuss", "FALSE", "TRUE", "est", "top", "TRUE", "Berlin")])
        self.assertEqual((added, updated), ([], rows))

    def test_existing_artist_gets_blank_category_but_not_priority(self):
        rows = [row("Air", "electro")]
        _, updated = sync.merge(rows, [("electro", {"category": "electro", "priority": "2"}, ["Air"])])
        self.assertEqual(rows, [row("Air", "electro", category="electro")])
        self.assertEqual(updated, rows)

    def test_artist_in_several_lists_is_added_once_with_first_non_blank_tags(self):
        rows = []
        added, updated = sync.merge(rows, [("funk", {"category": "", "priority": ""}, ["Air"]), ("nikumuss", {"priority": "2"}, ["Air"]),
                                            ("electro", {"category": "electro", "priority": "est"}, ["Air"])])
        self.assertEqual(rows, [row("Air", "funk; nikumuss; electro", category="electro", priority="2")[:6]])
        self.assertEqual((len(added), updated), (1, []))

    def test_playlist_name_differing_only_in_case_is_not_added_twice(self):
        rows = [row("Air", "Pehmemad indiaanlased")]
        self.assertEqual(sync.merge(rows, [("pehmemad indiaanlased", {}, ["Air"])]), ([], []))

    def test_second_run_changes_nothing(self):
        rows = [row("Cure")]
        sources = [("nikumuss", {"priority": "2"}, ["Air", "The Cure"])]
        sync.merge(rows, sources)
        self.assertEqual(sync.merge(rows, sources), ([], []))


def musicbrainz_artist(name, ended, score=100):
    return {"name": name, "score": score, "life-span": {"ended": True if ended else None}}


class HasEndedTests(unittest.TestCase):
    def ended(self, name, *artists):
        return sync.has_ended(name, {"artists": list(artists)})

    def test_ended_and_active(self):
        self.assertTrue(self.ended("Fela Kuti", musicbrainz_artist("Fela Kuti", True)))
        self.assertFalse(self.ended("Acid Arab", musicbrainz_artist("Acid Arab", False)))

    def test_punctuation_differences_still_match(self):
        self.assertTrue(self.ended("Pino D'Angiò", musicbrainz_artist("Pino D\u2019Angiò", True)))

    def test_same_name_still_active_means_not_ended(self):
        self.assertFalse(self.ended("Cern", musicbrainz_artist("Cern", True), musicbrainz_artist("CERN", False)))

    def test_no_confident_match_means_not_ended(self):
        self.assertFalse(self.ended("PALC", musicbrainz_artist("Palace", True), musicbrainz_artist("PALC", True, score=60)))
        self.assertFalse(self.ended("PALC"))
        self.assertFalse(sync.has_ended("PALC", None))  # lookup failed


class MainTests(unittest.TestCase):
    """End to end against a temp copy, so the real artists.csv is never written."""

    SOURCES = '{"_comment": "x", "bestEST": {"priority": "est"}, "electro": {"category": "electro"}}'

    def run_main(self, playlists, links, *argv, sources=SOURCES, ended=()):
        def search_artist(name):
            self.looked_up.append(name)
            return {"artists": [musicbrainz_artist(name, name in ended)]}

        self.looked_up = []
        code, out = 0, io.TextIOWrapper(io.BytesIO(), encoding="utf-8")
        with tempfile.TemporaryDirectory() as d:
            csv_path, sources_path = os.path.join(d, "artists.csv"), os.path.join(d, "sources.json")
            header = "artist_name,playlist,active,ignore,category,priority,attended,visited\r\n"
            before = (header + '"Tyler, The Creator",,,,,top,,\r\n').encode()
            with open(csv_path, "wb") as f:
                f.write(before)
            with open(sources_path, "w", encoding="utf-8") as f:
                f.write(sources)
            with mock.patch.object(sync, "SOURCES_JSON", sources_path), \
                 mock.patch.object(sync, "YTMusic", lambda: FakeYT(playlists)), \
                 mock.patch.object(sync.musicbrainz, "search_artist", search_artist), \
                 mock.patch.object(sync.musicbrainz, "REQUEST_DELAY", 0), \
                 mock.patch.dict(os.environ, {"YTMUSIC_PLAYLISTS": " ".join(links)}), \
                 mock.patch.object(sync.load_rows, "__defaults__", (csv_path,)), \
                 mock.patch.object(sync.save_rows, "__defaults__", (csv_path,)), \
                 mock.patch("sys.argv", ["sync_artists.py", *argv]), contextlib.redirect_stdout(out):
                try:
                    sync.main()
                except SystemExit as e:
                    code = e.code
            out.flush()
            with open(csv_path, "rb") as f:
                return code, before, f.read(), out.buffer.getvalue().decode()

    def test_adds_artists(self):
        code, _, after, _ = self.run_main(
            {"A": ("räps", [track("Tyler, The Creator"), track("Räpina")]), "B": ("electro", [track("Bicep")])},
            [link("A"), link("B")])
        self.assertEqual(code, 0)
        self.assertEqual(after.decode().split("\r\n")[1:], [
            "Bicep,electro,,,electro,,,", "Räpina,räps,,,,,,", '"Tyler, The Creator",räps,,,,top,,', ""])

    def test_tags_follow_config_order_not_link_order(self):
        lists = {"A": ("untagged", [track("Air")]), "B": ("electro", [track("Air")]), "C": ("bestEST", [track("Air")])}
        _, _, after, _ = self.run_main(lists, [link("A"), link("B"), link("C")])
        self.assertIn(b"Air,bestEST; electro; untagged,,,electro,est,,", after)

    def test_ended_and_collaboration_only_artists_are_added_as_ignored(self):
        lists = {"A": ("funk", [track("Fela Kuti"), track("Hoodie", "James K"), track("Bicep"), track("Tyler, The Creator", "Guest")])}
        _, _, after, out = self.run_main(lists, [link("A")], ended=("Fela Kuti", "Tyler, The Creator"))
        self.assertEqual(after.decode().split("\r\n")[1:], [
            "Bicep,funk,,,,,,", "Fela Kuti,funk,,TRUE,,,,", "Hoodie,funk,,TRUE,,,,", '"Tyler, The Creator",funk,,,,top,,', ""])
        self.assertIn("3 new artist(s), 2 of them ignored", out)
        self.assertEqual(self.looked_up, ["Fela Kuti", "Bicep"])  # not collaborations, not existing artists

    def test_collaboration_in_one_playlist_and_solo_in_another_is_not_ignored(self):
        lists = {"A": ("funk", [track("Air", "Beck")]), "B": ("electro", [track("Air")])}
        _, _, after, _ = self.run_main(lists, [link("A"), link("B")])
        self.assertIn(b"Air,electro; funk,,,electro,,,", after)

    def test_dry_run_writes_nothing(self):
        code, before, after, _ = self.run_main({"A": ("electro", [track("Bicep")])}, [link("A")], "--dry-run")
        self.assertEqual((code, after), (0, before))

    def test_unreadable_playlist_is_reported_without_leaking_its_link(self):
        code, _, after, out = self.run_main({"A": ("electro", [track("Bicep")])}, [link("PRIVATE"), link("A")])
        self.assertEqual(code, 1)
        self.assertIn(b"Bicep,electro", after)
        self.assertIn("link 1 of 2 couldn't be read", out)
        self.assertNotIn("PRIVATE", out)

    def test_unknown_tag_stops_before_writing(self):
        for tag in ('{"category": "DJ"}', '{"priority": "top"}'):  # top is reserved for setting by hand
            code, before, after, _ = self.run_main({"A": ("electro", [track("Bicep")])}, [link("A")], sources=f'{{"electro": {tag}}}')
            self.assertIn("'electro' has a value that isn't allowed", code)
            self.assertEqual(after, before)

    def test_no_links_configured(self):
        code, before, after, _ = self.run_main({}, [])
        self.assertIn("YTMUSIC_PLAYLISTS", code)
        self.assertEqual(after, before)


if __name__ == "__main__":
    unittest.main()
