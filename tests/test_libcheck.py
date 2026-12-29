"""What the Library tab calls a problem, a duplicate and a play.

Run: .venv/bin/python -m unittest tests.test_libcheck
"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import libcheck  # noqa: E402

FINE = {"id": "1", "title": "Song", "artist": "Someone", "genre": "House", "bpm": 124.0, "camelot": "8A", "key": "Am",
        "duration": 300.0, "path": "/Music/song.mp3", "size": 9_000_000, "on_disk": True}


def song(ident="1", **changes):
    return FINE | {"id": ident} | changes


class Problems(unittest.TestCase):
    def problems(self, has_cues=True, in_playlist=True, **changes):
        return libcheck.problems(song(**changes), has_cues=has_cues, in_playlist=in_playlist)

    def test_a_song_with_everything_has_none(self):
        self.assertEqual(self.problems(), [])

    def test_each_one_alone(self):
        for name, changes in {"missing": {"on_disk": False}, "cut_off": {"on_disk": False, "incomplete": True},
                              "cloud": {"on_disk": False, "cloud_only": True},
                              "unclear": {"on_disk": False, "unclear": True}, "moved": {"moved": True},
                              "no_cues": {"has_cues": False}, "no_genre": {"genre": None}, "no_bpm": {"bpm": None},
                              "no_key": {"key": None, "camelot": None}, "no_playlist": {"in_playlist": False}}.items():
            with self.subTest(name):
                self.assertEqual(self.problems(**changes), [name])

    def test_together_they_come_in_the_order_of_the_list(self):
        self.assertEqual(self.problems(has_cues=False, in_playlist=False, on_disk=False, incomplete=True, genre=None,
                                       bpm=None, key=None, camelot=None, moved=True),
                         [name for name in libcheck.PROBLEMS if name not in ("missing", "unclear", "cloud")])

    def test_a_dropbox_song_at_its_own_place_is_neither_missing_nor_moved(self):
        self.assertEqual(self.problems(path="/contents/song.mp3", found_path="/Users/dj/Dropbox/contents/song.mp3"), [])

    def test_only_a_song_with_a_file_can_be_missing(self):
        for path in (None, "", "spotify:track:1"):
            with self.subTest(path):
                self.assertEqual(self.problems(path=path, on_disk=False), [])

    def test_a_song_without_most_fields(self):
        self.assertEqual(libcheck.problems({"id": "1"}, has_cues=False, in_playlist=False),
                         ["no_cues", "no_genre", "no_bpm", "no_key", "no_playlist"])


class Duplicates(unittest.TestCase):
    def groups(self, *songs):
        return [[s["id"] for s in group] for group in libcheck.duplicates(list(songs))]

    def test_the_same_title_artist_and_length(self):
        self.assertEqual(self.groups(song("1"), song("2", title="Other"), song("3", path="/b.wav", size=5)),
                         [["1", "3"]])

    def test_capitals_and_spaces_make_no_difference(self):
        self.assertEqual(self.groups(song("1"), song("2", title=" SONG "), song("3", artist="SOMEONE ")),
                         [["1", "2", "3"]])

    def test_a_remix_is_another_song(self):
        self.assertEqual(self.groups(song("1"), song("2", title="Song (Remix)")), [])

    def test_the_length_may_differ_by_one_second(self):
        self.assertEqual(self.groups(song("1", duration=300), song("2", duration=301)), [["1", "2"]])
        self.assertEqual(self.groups(song("1", duration=300), song("2", duration=301.5)), [])

    def test_a_song_within_a_second_of_its_neighbour_joins_the_group(self):
        self.assertEqual(self.groups(*(song(str(n), duration=length) for n, length in enumerate((302, 300, 301, 304)))),
                         [["0", "1", "2"]])

    def test_without_an_artist_the_size_must_match_too(self):
        self.assertEqual(self.groups(song("1", artist=""), song("2", artist="", size=7)), [])
        self.assertEqual(self.groups(song("1", artist=""), song("2", artist=None)), [["1", "2"]])
        self.assertEqual(self.groups(song("1", artist="", size=None), song("2", artist="", size=None)), [])

    def test_a_placeholder_is_no_artist(self):
        for artist in ("Unknown Artist", "UNKNOWN", " unknown  artist "):
            with self.subTest(artist):
                self.assertEqual(self.groups(song("1", artist=artist), song("2", artist=artist, size=7)), [])
                self.assertEqual(self.groups(song("1", artist=artist), song("2", artist="")), [["1", "2"]])
        self.assertEqual(self.groups(song("1", artist="Various Artists"), song("2", artist="Various Artists", size=7)),
                         [["1", "2"]])

    def test_songs_without_a_title_or_a_length_are_left_out(self):
        self.assertEqual(self.groups(song("1", title=""), song("2", title=None), song("3", duration=None),
                                     song("4", duration=None)), [])

    def test_groups_and_copies_keep_the_order_of_the_library(self):
        self.assertEqual(self.groups(song("1", title="B", duration=301), song("2", title="A"), song("3", title="A"),
                                     song("4", title="B", duration=300)), [["1", "4"], ["2", "3"]])


class Plays(unittest.TestCase):
    def test_counts_every_play_and_keeps_the_last_date(self):
        sessions = [{"id": "b", "date": "2026-12-01", "track_ids": ["1", "2", "1"]},
                    {"id": "a", "date": "2026-11-01", "track_ids": ["1", "gone"]}]
        self.assertEqual(libcheck.plays(sessions),
                         {"1": (3, "2026-12-01"), "2": (1, "2026-12-01"), "gone": (1, "2026-11-01")})

    def test_a_session_without_a_date_still_counts(self):
        self.assertEqual(libcheck.plays([{"id": "a", "date": None, "track_ids": ["1"]},
                                         {"id": "b", "date": "2026-11-01", "track_ids": ["1"]}]),
                         {"1": (2, "2026-11-01")})
        self.assertEqual(libcheck.plays([{"id": "a", "date": None, "track_ids": ["1"]}]), {"1": (1, "")})

    def test_no_history(self):
        self.assertEqual(libcheck.plays([]), {})


if __name__ == "__main__":
    unittest.main()
