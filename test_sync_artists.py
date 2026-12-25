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
        for value in (link("PL_a-1"), "https://www.youtube.com/watch?v=xyz&list=PL_a-1", "PL_a-1"):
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
        names, _ = sync.artists_from_tracks([track("Madlib", "Guest"), track("madlib"), track("Air")])
        self.assertEqual(names, ["Madlib", "Air"])

    def test_channel_uploads_are_skipped_and_reported(self):
        names, skipped = sync.artists_from_tracks([track("randomuser99", title="Rip", video_type="MUSIC_VIDEO_TYPE_UGC")])
        self.assertEqual((names, skipped), ([], ["randomuser99: Rip"]))

    def test_deleted_video_is_skipped_but_unavailable_song_is_kept(self):
        deleted = {**track("curedude77", video_type=None), "album": None}
        unavailable = {**track("Nitzer Ebb", video_type=None), "album": {"name": "Showtime", "id": None}}
        self.assertEqual(sync.artists_from_tracks([deleted, unavailable])[0], ["Nitzer Ebb"])

    def test_missing_artists_and_compilations_are_ignored(self):
        tracks = [{"title": "x", "artists": None}, {"title": "y", "artists": []}, track("Various Artists")]
        self.assertEqual(sync.artists_from_tracks(tracks), ([], []))


class MergeTests(unittest.TestCase):
    def test_new_artist_gets_label_defaults_and_sorted_position(self):
        rows = [row("Air"), row("Cure")]
        added, _ = sync.merge(rows, [("electro", {"category": "DJ"}, ["Bicep"])])
        self.assertEqual(rows, [row("Air"), row("Bicep", "electro", category="DJ"), row("Cure")])
        self.assertEqual(added, [rows[1]])

    def test_existing_artist_keeps_hand_edited_columns(self):
        rows = [row("AHAB", "metall", "FALSE", "TRUE", "DJ", "1", "TRUE", "Berlin")]
        added, labelled = sync.merge(rows, [("nikumuss", {"priority": "2"}, ["Ahab"])])
        self.assertEqual(rows, [row("AHAB", "metall; nikumuss", "FALSE", "TRUE", "DJ", "1", "TRUE", "Berlin")])
        self.assertEqual((added, len(labelled)), ([], 1))

    def test_artist_in_two_lists_is_added_once_with_first_defaults(self):
        rows = []
        added, labelled = sync.merge(rows, [("nikumuss", {"priority": "2"}, ["Air"]), ("electro", {"category": "DJ"}, ["Air"])])
        self.assertEqual(rows, [row("Air", "nikumuss; electro", priority="2")[:6]])
        self.assertEqual((len(added), labelled), (1, []))

    def test_second_run_changes_nothing(self):
        rows = [row("Cure")]
        sources = [("nikumuss", {"priority": "2"}, ["Air", "The Cure"])]
        sync.merge(rows, sources)
        self.assertEqual(sync.merge(rows, sources), ([], []))


class MainTests(unittest.TestCase):
    """End to end against a temp copy, so the real artists.csv is never written."""

    def run_main(self, playlists, links, *argv):
        code, out = 0, io.TextIOWrapper(io.BytesIO(), encoding="utf-8")
        with tempfile.TemporaryDirectory() as d:
            csv_path, sources_path = os.path.join(d, "artists.csv"), os.path.join(d, "sources.json")
            header = "artist_name,playlist,active,ignore,category,priority,attended,visited\r\n"
            before = (header + '"Tyler, The Creator",,,,,1,,\r\n').encode()
            with open(csv_path, "wb") as f:
                f.write(before)
            with open(sources_path, "w", encoding="utf-8") as f:
                f.write('{"_comment": "x", "bestEST": {"priority": "est"}, "electro": {"category": "DJ"}}')
            with mock.patch.object(sync, "SOURCES_JSON", sources_path), \
                 mock.patch.object(sync, "YTMusic", lambda: FakeYT(playlists)), \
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
            "Bicep,electro,,,DJ,,,", "Räpina,räps,,,,,,", '"Tyler, The Creator",räps,,,,1,,', ""])

    def test_tags_follow_config_order_not_link_order(self):
        lists = {"A": ("untagged", [track("Air")]), "B": ("electro", [track("Air")]), "C": ("bestEST", [track("Air")])}
        _, _, after, _ = self.run_main(lists, [link("A"), link("B"), link("C")])
        self.assertIn(b"Air,bestEST; electro; untagged,,,,est,,", after)

    def test_dry_run_writes_nothing(self):
        code, before, after, _ = self.run_main({"A": ("electro", [track("Bicep")])}, [link("A")], "--dry-run")
        self.assertEqual((code, after), (0, before))

    def test_unreadable_playlist_is_reported_without_leaking_its_link(self):
        code, _, after, out = self.run_main({"A": ("electro", [track("Bicep")])}, [link("PRIVATE"), link("A")])
        self.assertEqual(code, 1)
        self.assertIn(b"Bicep,electro", after)
        self.assertIn("link 1 of 2 couldn't be read", out)
        self.assertNotIn("PRIVATE", out)

    def test_no_links_configured(self):
        code, before, after, _ = self.run_main({}, [])
        self.assertIn("YTMUSIC_PLAYLISTS", code)
        self.assertEqual(after, before)


if __name__ == "__main__":
    unittest.main()
