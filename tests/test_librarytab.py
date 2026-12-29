"""librarytab.py: the Library tab's lists, filters, previews and playlist files.

Run: .venv/bin/python -m unittest tests.test_librarytab
"""
import datetime
import itertools
import os
import random
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from flask import Flask

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
TMP = Path(tempfile.mkdtemp()).resolve()
os.environ.update(MD_DATA_DIR=str(TMP / "data"), DOWNLOAD_DIR=str(TMP / "downloads"),
                  SETTINGS_FILE=str(TMP / "settings.json"), C9_SERVICE="", MD_BIN_DIR=str(ROOT / ".venv" / "bin"))
(TMP / "data").mkdir()
import app  # noqa: E402
import libcheck  # noqa: E402
import librarytab  # noqa: E402
from tests.libsync_helpers import make_wav  # noqa: E402

SORTS = ("title", "artist", "bpm", "key", "genre", "stars", "added", "last_played", "plays", "cues", "playlists")


def days_ago(days):
    return (datetime.date.today() - datetime.timedelta(days=days)).isoformat()


def song(ident, title, artist="Someone", **changes):
    return {"id": ident, "title": title, "artist": artist, "genre": "House", "bpm": 124.0, "camelot": "8A", "key": "Am",
            "duration": 300.0, "path": f"/Music/{ident}.mp3", "size": 9_000_000, "added": "2026-01-02 10:00:00",
            "rating": 3, "comments": "", "label": "", "on_disk": True} | changes


def library(tracks, cues=None, playlists=(), sessions=()):
    return SimpleNamespace(kind="rekordbox", tracks=tracks, cues=cues or {}, playlists=list(playlists),
                           sessions=list(sessions), by_id={t["id"]: t for t in tracks})


class LibraryCase(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.tmp = Path(folder.name).resolve()
        self.web = app.app.test_client()
        self.state = {"lib": None, "status": {"loaded": False, "note": None}, "lock": threading.Lock()}
        self.sets = self.tmp / "Sets"
        self.refresh = mock.Mock()
        patcher = mock.patch.dict(librarytab.CTX, {"state": self.state, "refresh": self.refresh, "songs": None,
                                                   "sets": self.sets, "searched": lambda: True})
        patcher.start()
        self.addCleanup(patcher.stop)

    def load(self, *tracks, **parts):
        self.state.update(lib=library(list(tracks), **parts), status={"loaded": True, "note": None})

    def songs(self, code=200, **query):
        response = self.web.get("/api/lib/songs", query_string=query)
        self.assertEqual(response.status_code, code, response.get_data(as_text=True))
        return response.get_json()

    def ids(self, **query):
        return [row["id"] for row in self.songs(**query)["rows"]]

    def row(self, ident, **query):
        return next(row for row in self.songs(**query)["rows"] if row["id"] == ident)

    def facets(self):
        return self.web.get("/api/lib/facets").get_json()

    def export(self, code=200, **body):
        response = self.web.post("/api/lib/export", json=body)
        self.assertEqual(response.status_code, code, response.get_data(as_text=True))
        return response.get_json()


class Lists(LibraryCase):
    def test_a_row_has_what_the_page_shows(self):
        self.load(song("1", "One", rating=4), cues={"1": [1.0, 60.0]},
                  playlists=[{"id": "p", "name": "Set", "path": [], "track_ids": ["1", "1"]}],
                  sessions=[{"id": "h", "name": "Friday", "date": "2026-12-01", "track_ids": ["1"]}])
        self.assertEqual(self.songs()["rows"], [{
            "id": "1", "title": "One", "artist": "Someone", "bpm": 124.0, "camelot": "8A", "key": "Am",
            "genre": "House", "stars": 4, "added": "2026-01-02", "last_played": "2026-12-01", "plays": 1, "cues": 2,
            "playlists": 1, "on_disk": True, "cloud": False, "where": None, "size": None, "problems": [],
            "group": None}])

    def test_stars_from_an_xml_export_are_out_of_five_too(self):
        self.load(*(song(str(n), f"{n}", rating=rating) for n, rating in enumerate((0, 51, 153, 255))))
        self.assertEqual([row["stars"] for row in self.songs()["rows"]], [0, 1, 3, 5])

    def test_no_library(self):
        self.state["status"]["note"] = "rekordbox keeps your library on the drive “USB”, which isn't connected."
        self.assertEqual(self.songs(), {"version": None, "total": 0, "rows": [], "loaded": False,
                                        "note": self.state["status"]["note"]})
        self.assertEqual(self.facets()["genres"], [])
        self.refresh.assert_called()

    def test_a_library_that_can_not_be_read_says_why(self):
        self.state["status"]["error"] = "Couldn't read the library: no"
        self.assertEqual(self.songs()["note"], "Couldn't read the library: no")

    def test_missing_songs_may_still_be_found_until_the_drives_are_searched(self):
        self.load(song("1", "One"))
        with mock.patch.dict(librarytab.CTX, searched=lambda: False):
            self.assertIsNone(self.songs()["note"])
            self.load(song("1", "One", on_disk=False))
            self.assertIn("Still looking", self.songs()["note"])
        self.assertIsNone(self.songs()["note"])

    def test_a_song_whose_file_can_not_be_told_apart_is_not_being_looked_for(self):
        self.load(song("1", "One", on_disk=False, unclear=True))
        with mock.patch.dict(librarytab.CTX, searched=lambda: False):
            self.assertIsNone(self.songs()["note"])
        self.assertEqual(self.row("1")["problems"][0], "unclear")

    def test_needs_attention_starts_with_songs_that_are_not_here(self):
        self.load(song("1", "A", genre=None), song("2", "B", on_disk=False, cloud_only=True),
                  song("3", "C", on_disk=False), song("4", "D"), cues={i: [1.0] for i in "1234"},
                  playlists=[{"id": "p", "name": "Set", "path": [], "track_ids": list("1234")}])
        self.assertEqual(self.ids(view="attention"), ["3", "2", "1"])
        self.assertEqual(self.ids(view="attention", problem="no_genre"), ["1"])
        self.assertEqual(self.facets()["problems"], dict.fromkeys(libcheck.PROBLEMS, 0) | {"missing": 1, "cloud": 1,
                                                                                          "no_genre": 1})

    def test_a_moved_song_says_where_it_is(self):
        self.load(song("1", "One", found_path="/Volumes/USB/1.mp3", moved=True))
        self.assertEqual((self.row("1")["where"], self.row("1")["problems"][0]), ("/Volumes/USB/1.mp3", "moved"))

    def test_a_dropbox_song_is_at_its_own_place(self):
        self.load(song("1", "One", path="/contents/1.mp3", found_path="/Users/dj/Dropbox/contents/1.mp3"),
                  cues={"1": [1.0]}, playlists=[{"id": "p", "name": "Set", "path": [], "track_ids": ["1"]}])
        self.assertEqual((self.row("1")["problems"], self.row("1")["where"]), ([], None))

    def test_copies_stay_together_however_they_are_sorted(self):
        self.load(song("1", "B", bpm=120.0), song("2", "A", bpm=125.0), song("3", "B", bpm=130.0, size=5),
                  song("4", "A", bpm=None), song("5", "Alone"))
        self.assertEqual(self.ids(view="duplicates"), ["2", "4", "1", "3"])
        self.assertEqual(self.ids(view="duplicates", sort="bpm"), ["1", "3", "2", "4"])
        self.assertEqual(self.ids(view="duplicates", sort="bpm", dir="desc"), ["3", "1", "2", "4"])
        rows = self.songs(view="duplicates")["rows"]
        self.assertEqual([(r["group"] == rows[0]["group"], r["where"], r["size"]) for r in rows],
                         [(True, "/Music/2.mp3", 9_000_000), (True, "/Music/4.mp3", 9_000_000),
                          (False, "/Music/1.mp3", 9_000_000), (False, "/Music/3.mp3", 5)])
        self.assertEqual(self.facets()["duplicates"], 4)

    def test_a_copy_that_fits_the_search_brings_the_others(self):
        self.load(song("1", "A", label="Mine"), song("2", "A"), song("3", "B"), song("4", "B"))
        self.assertEqual(self.ids(view="duplicates", q="mine"), ["1", "2"])


class Played(LibraryCase):
    def setUp(self):
        super().setUp()
        self.load(song("1", "One"), song("2", "Two"), song("3", "Three"), sessions=[
            {"id": "new", "name": "Friday", "date": days_ago(10), "track_ids": ["2", "deleted", "1", "2"]},
            {"id": "old", "name": "Summer", "date": days_ago(200), "track_ids": ["1"]}])

    def test_a_session_shows_its_songs_in_the_order_played(self):
        self.assertEqual(self.ids(view="played", session="new"), ["2", "1", "2"])
        self.assertEqual(self.songs(view="played", session="new")["total"], 3)

    def test_the_sessions_and_how_many_songs_each_shows(self):
        self.assertEqual(self.facets()["sessions"], [{"id": "new", "name": "Friday", "date": days_ago(10), "songs": 3},
                                                     {"id": "old", "name": "Summer",
                                                      "date": days_ago(200), "songs": 1}])

    def test_without_a_session_every_played_song_the_latest_first(self):
        self.assertEqual(self.ids(view="played"), ["1", "2"])

    def test_a_song_played_twice_in_a_session_was_played_twice(self):
        self.assertEqual([(self.row(i)["plays"], self.row(i)["last_played"]) for i in "123"],
                         [(2, days_ago(10)), (2, days_ago(10)), (0, None)])

    def test_a_session_can_be_sorted_and_searched(self):
        self.assertEqual(self.ids(view="played", session="new", sort="title"), ["1", "2", "2"])
        self.assertEqual(self.ids(view="played", session="new", q="two"), ["2", "2"])

    def test_not_played_for(self):
        self.load(*(song(str(n), str(n)) for n in range(5)), sessions=[
            {"id": str(n), "name": "", "date": date, "track_ids": [str(n)]}
            for n, date in enumerate((days_ago(27), days_ago(29), f"{days_ago(100)} 21:00:00", days_ago(400)))])
        self.assertEqual({name: self.ids(notplayed=name) for name in ("4w", "3m", "1y", "never")},
                         {"4w": ["1", "2", "3", "4"], "3m": ["2", "3", "4"], "1y": ["3", "4"], "never": ["4"]})

    def test_a_play_without_a_date_is_not_called_long_ago(self):
        self.load(song("1", "One"), sessions=[{"id": "h", "name": "", "date": None, "track_ids": ["1"]}])
        self.assertEqual((self.ids(notplayed="1y"), self.ids(notplayed="never"), self.row("1")["plays"]), ([], [], 1))

    def test_a_library_without_history(self):
        del self.state["lib"].sessions
        self.assertEqual((self.facets()["sessions"], self.ids(view="played")), ([], []))


class Filters(LibraryCase):
    def test_search_looks_in_title_artist_label_and_comments(self):
        self.load(song("1", "Café del Mar", "Énergie"), song("2", "Two", label="Defected"),
                  song("3", "Three", comments="Peak time"), song("4", "Привет"))
        for text, found in {"cafe": ["1"], "CAFÉ energie": ["1"], "defect": ["2"], "time peak": ["3"],
                            "привет": ["4"], "cafe two": [], "   ": ["1", "3", "2", "4"]}.items():
            with self.subTest(text):
                self.assertEqual(self.ids(q=text), found)

    def test_each_filter(self):
        self.load(song("1", "One", genre="Techno", bpm=130.0, camelot="4A", key="Fm", rating=5), song("2", "Two"),
                  song("3", "Unread", key="Unknown", camelot=None),
                  playlists=[{"id": "p", "name": "Set", "path": ["Clubs"], "track_ids": ["2"]}])
        for query, found in (({"genre": "Techno"}, ["1"]), ({"bpm1": "125"}, ["1"]), ({"bpm2": "124"}, ["2", "3"]),
                             ({"bpm1": 124, "bpm2": 130}, ["1", "2", "3"]), ({"key": "4A"}, ["1"]),
                             ({"key": "Fm"}, ["1"]), ({"key": "Unknown"}, ["3"]), ({"stars": "4"}, ["1"]),
                             ({"playlist": "p"}, ["2"]), ({"genre": "House", "key": "8A"}, ["2"]),
                             ({"genre": "", "bpm1": ""}, ["1", "2", "3"])):
            with self.subTest(query):
                self.assertEqual(self.ids(**query), found)
        facets = self.facets()
        self.assertEqual(facets["genres"], [{"name": "House", "songs": 2}, {"name": "Techno", "songs": 1}])
        self.assertEqual(facets["keys"], [{"camelot": "4A", "key": "Fm", "songs": 1},
                                          {"camelot": "8A", "key": "Am", "songs": 1},
                                          {"camelot": None, "key": "Unknown", "songs": 1}])
        self.assertEqual(facets["playlists"], [{"id": "p", "name": "Set", "path": ["Clubs"], "songs": 1}])

    def test_a_key_is_found_as_the_list_of_keys_gives_it(self):
        self.load(song("1", "One", key="Weird ", camelot=None))
        self.assertEqual(self.ids(key=self.facets()["keys"][0]["key"]), ["1"])

    def test_every_sort_puts_songs_without_the_value_last(self):
        bare = {"title": "", "artist": "", "genre": None, "bpm": None, "camelot": None, "key": None, "added": None,
                "rating": 0, "duration": None, "size": None}
        self.load(song("0", "x") | bare, song("1", "A", "A", bpm=99.0, camelot="2A", rating=1, genre="Disco"),
                  song("2", "B", "B", bpm=128.0, camelot="10A", rating=5, added="2026-02-02"), cues={"2": [1.0]},
                  playlists=[{"id": "p", "name": "Set", "path": [], "track_ids": ["2"]}],
                  sessions=[{"id": "h", "name": "", "date": "2026-12-01", "track_ids": ["2", "2", "1"]},
                            {"id": "g", "name": "", "date": "2026-12-02", "track_ids": ["2"]}])
        for name in SORTS:
            with self.subTest(name):
                up = ["0", "1", "2"] if name in ("plays", "cues", "playlists") else ["1", "2", "0"]
                down = ["2", "0", "1"] if name in ("cues", "playlists") else ["2", "1", "0"]
                self.assertEqual((self.ids(sort=name), self.ids(sort=name, dir="desc")), (up, down))

    def test_bare_songs_filter_and_group_without_an_error(self):
        self.load({"id": "1"}, {"id": "2", "title": None, "artist": None, "path": None, "on_disk": False})
        for query in ({"q": "x"}, {"bpm1": 1}, {"key": "8A"}, {"stars": 1}, {"genre": "House"}, {"view": "duplicates"}):
            with self.subTest(query):
                self.assertEqual(self.ids(**query), [])
        self.assertEqual(len(self.ids(view="attention")), 2)
        self.assertEqual(self.facets()["genres"], [])

    def test_bad_values_are_refused(self):
        self.load(song("1", "One"))
        for query in ({"view": "x"}, {"sort": "path"}, {"dir": "up"}, {"bpm1": "fast"}, {"bpm2": "nan"},
                      {"bpm1": "inf"}, {"stars": "6"}, {"stars": "-1"}, {"stars": "2.5"}, {"notplayed": "2w"},
                      {"problem": "bad"}, {"playlist": "gone"}, {"view": "played", "session": "gone"}, {"offset": "-1"},
                      {"offset": "x"},
                      {"limit": "0"}, {"limit": "501"}, {"offset": "9" * 5000}):
            with self.subTest(str(query)[:60]):
                self.assertTrue(self.songs(400, **query)["error"])


class Versions(LibraryCase):
    def setUp(self):
        super().setUp()
        self.load(*(song(str(n), f"{n:03}") for n in range(450)))
        self.version = self.songs()["version"]

    def test_pages_follow_each_other(self):
        first = self.songs()
        self.assertEqual((len(first["rows"]), first["total"], first["loaded"]), (200, 450, True))
        rest = self.ids(offset=200, limit=500, version=self.version)
        self.assertEqual([r["id"] for r in first["rows"]] + rest, [str(n) for n in range(450)])
        self.assertEqual(self.ids(offset=450), [])

    def stale(self):
        self.assertEqual(self.songs(409, offset=200, version=self.version), {"stale": True})
        self.assertNotEqual(self.songs()["version"], self.version)

    def test_a_library_read_again_ends_the_old_pages(self):
        self.load(*self.state["lib"].tracks)
        self.stale()

    def test_a_song_whose_file_was_found_ends_them_too(self):
        self.state["lib"].tracks[300].update(on_disk=True, found_path="/Volumes/USB/300.mp3", moved=True)
        self.stale()

    def test_a_song_found_to_be_unclear_ends_them_too(self):
        self.state["lib"].tracks[300].update(unclear=True)
        self.stale()

    def test_two_first_requests_get_one_version(self):
        both = threading.Barrier(2, timeout=5)
        self.refresh.side_effect = lambda: both.wait()
        librarytab.CTX["songs"], got = None, []
        threads = [threading.Thread(target=lambda: got.append(librarytab._songs())) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(10)
        self.assertEqual((len(got), len({songs.version for songs in got})), (2, 1))

    def test_a_library_that_went_away_ends_them_too(self):
        self.state["lib"] = None
        self.assertEqual(self.songs(409, version=self.version), {"stale": True})

    def test_another_check_that_changed_nothing_does_not(self):
        self.state["status"] = {"loaded": True, "note": None, "checked": time.time()}
        self.assertEqual(self.songs(version=self.version)["version"], self.version)
        self.assertEqual(self.facets()["version"], self.version)

    def test_while_the_library_is_read_again_the_last_one_answers(self):
        with self.state["lock"]:
            self.state["lib"].tracks[0]["on_disk"] = False
            self.assertEqual(self.songs(version=self.version)["total"], 450)
        self.stale()


class Preview(LibraryCase):
    def setUp(self):
        super().setUp()
        self.wav = make_wav(self.tmp / "1.wav")
        self.clip = mock.Mock(return_value=(Path("/x/abc.mp3"), {"start": 2.0, "kind": "drop"}))
        self.enterContext(mock.patch.dict(librarytab.CTX, clip=self.clip))

    def preview(self, code, ident="1"):
        response = self.web.get("/api/lib/preview", query_string={"id": ident})
        self.assertEqual(response.status_code, code)
        return response.get_json()

    def test_it_plays_the_file_where_it_is_now(self):
        self.load(song("1", "One", found_path=str(self.wav)), cues={"1": [2.0]})
        self.assertEqual(self.preview(200), {"start": 2.0, "kind": "drop", "url": "/api/preview/clip/abc.mp3",
                                             "seconds": app.analysis.PREVIEW_SECONDS})
        self.clip.assert_called_once_with(str(self.wav), [2.0])

    def test_a_cloud_only_song_is_never_opened(self):
        self.load(song("1", "One", path=str(self.wav), on_disk=False, cloud_only=True))
        self.assertEqual((self.row("1")["cloud"], self.row("1")["problems"][0]), (True, "cloud"))
        with mock.patch("librarytab.cloud_only", return_value=True):
            self.assertEqual(self.preview(404), {"error": "In the cloud, not on this Mac."})
        self.clip.assert_not_called()

    def test_a_song_that_went_to_the_cloud_since_the_library_was_read(self):
        self.load(song("1", "One", path=str(self.wav)))
        with mock.patch("librarytab.cloud_only", return_value=True):
            self.preview(404)
        self.clip.assert_not_called()

    def test_a_song_that_can_not_be_played_says_why(self):
        self.clip.return_value = None, {"error": "This song's file isn't on this Mac or a connected drive."}
        self.load(song("1", "One"), song("2", "Two", path=None))
        for ident in ("1", "2"):
            self.assertIn("isn't on this Mac", self.preview(404, ident)["error"])
        self.assertIn("isn't in your library", self.preview(404, "9")["error"])


class Export(LibraryCase):
    def setUp(self):
        super().setUp()
        self.load(song("1", "B"), song("2", "A", found_path="/Volumes/USB/2.mp3"), song("3", "C", genre="Techno"),
                  sessions=[{"id": "h", "name": "", "date": "2026-12-01", "track_ids": ["3", "1", "3"]}])

    def paths(self, result):
        return [line for line in Path(result["m3u"]).read_text().splitlines() if not line.startswith("#")]

    def test_the_selected_songs_in_the_order_shown(self):
        result = self.export(name="Friday", ids=["3", "1", "2"])
        self.assertEqual(self.paths(result), ["/Music/3.mp3", "/Music/1.mp3", "/Volumes/USB/2.mp3"])
        self.assertEqual((result["tracks"], result["missing"]), (3, 3))

    def test_the_whole_list_in_the_order_shown(self):
        self.assertEqual(self.paths(self.export(name="All", query={"sort": "title", "dir": "desc", "limit": 1})),
                         ["/Music/3.mp3", "/Music/1.mp3", "/Volumes/USB/2.mp3"])
        self.assertEqual(self.paths(self.export(name="Night", query={"view": "played", "session": "h"})),
                         ["/Music/3.mp3", "/Music/1.mp3", "/Music/3.mp3"])

    def test_only_a_playlist_file_is_written_and_none_is_replaced(self):
        results = [self.export(name="Friday", ids=[i]) for i in "123"]
        self.assertEqual(sorted(self.sets.iterdir()), sorted(Path(r["m3u"]) for r in results))
        self.assertEqual([self.paths(r)[0] for r in results], ["/Music/1.mp3", "/Volumes/USB/2.mp3", "/Music/3.mp3"])
        self.assertEqual({p.suffix for p in self.sets.iterdir()}, {".m3u8"})
        self.assertNotIn("xml", results[0])

    def test_any_name_makes_a_file_in_the_folder(self):
        for name in ("../../up", "a\nb", "🎧" * 200, "", None, 5):
            with self.subTest(str(name)[:10]):
                made = Path(self.export(name=name, ids=["1"])["m3u"])
                self.assertEqual((made.parent, made.is_file()), (self.sets, True))
                self.assertEqual(len(made.read_text().splitlines()), 4)

    def test_nothing_to_save(self):
        self.load(song("1", "Stream", path=None))
        for body in ({"ids": []}, {"ids": ["1"]}, {"query": {"q": "nothing"}}, {}, {"ids": [["1"]]}, {"query": "x"}):
            with self.subTest(body):
                self.assertTrue(self.export(400, name="x", **body)["error"])
        self.assertFalse(self.sets.exists())

    def test_while_moved_songs_are_looked_for_the_place_found_before_is_used(self):
        self.songs()
        with self.state["lock"]:
            del self.state["lib"].by_id["2"]["found_path"]
            self.assertEqual(self.paths(self.export(name="x", ids=["2"])), ["/Volumes/USB/2.mp3"])

    def test_songs_that_are_gone_are_not_left_out_quietly(self):
        self.assertTrue(self.export(409, name="x", ids=["1", "gone"])["error"])

    def test_a_list_from_an_older_library_is_refused(self):
        version = self.songs()["version"]
        self.export(name="x", query={"version": version})
        self.load(*self.state["lib"].tracks)
        self.assertTrue(self.export(409, name="x", query={"version": version})["stale"])

    def test_a_body_that_is_not_an_object_is_refused(self):
        alone = Flask(__name__)
        alone.register_blueprint(librarytab.bp)
        for body, web in itertools.product(([1], "x", 5, True, [], None), (self.web, alone.test_client())):
            with self.subTest(body=body, app=web.application.name):
                response = web.post("/api/lib/export", json=body)
                self.assertEqual((response.status_code, "error" in (response.get_json() or {})), (400, True))

    def test_a_playlist_file_that_could_not_be_finished_is_removed(self):
        def full(path, mode, **kwargs):
            file = open(path, mode, **kwargs)
            file.write = mock.Mock(side_effect=OSError(28, "No space left on device"))
            return file

        with mock.patch("librarytab.open", full, create=True):
            self.assertIn("No space left", self.export(409, name="x", ids=["1"])["error"])
        self.assertEqual(list(self.sets.iterdir()), [])

    def test_a_line_break_in_a_text_adds_no_line_to_the_playlist(self):
        self.load(song("1", "c\n/etc/evil.mp3", "a\r/etc/two.mp3"))
        lines = Path(self.export(name="x\u2028/etc/three.mp3", ids=["1"])["m3u"]).read_text().splitlines()
        self.assertEqual(len(lines), 4)
        self.assertEqual(lines[3], "/Music/1.mp3")

    def test_bad_filters_are_refused_here_too(self):
        for query in ({"bpm1": []}, {"q": ["x"]}, {"stars": True}, {"view": {}}):
            with self.subTest(query):
                self.assertTrue(self.export(400, name="x", query=query)["error"])

    def test_a_folder_that_can_not_be_written(self):
        self.sets.write_text("a file, not a folder")
        self.assertIn("couldn't save", self.export(409, name="x", ids=["1"])["error"])


class Large(LibraryCase):
    def test_30_000_songs_answer_quickly(self):
        pick, words = random.Random(1), [f"word{n}" for n in range(400)]
        tracks = [song(str(n), f"{pick.choice(words)} {pick.choice(words)}", pick.choice(words).title(),
                       genre=pick.choice(("House", "Techno", None)), bpm=pick.choice((None, 120.0, 128.5)),
                       duration=float(pick.randrange(120, 420)), comments="played at the club " * 3)
                  for n in range(30_000)]
        ids = [t["id"] for t in tracks]
        self.load(*tracks, cues={i: [1.0] for i in ids[::2]},
                  playlists=[{"id": str(n), "name": str(n), "path": [], "track_ids": pick.sample(ids, 100)}
                             for n in range(300)],
                  sessions=[{"id": str(n), "name": str(n), "date": days_ago(n), "track_ids": pick.sample(ids, 60)}
                            for n in range(300)])
        self.songs()
        for query in ({"q": "word1 word2"}, {"sort": "artist"}, {"view": "attention"}, {"view": "duplicates"},
                      {"notplayed": "3m", "genre": "House", "sort": "last_played"}, {"offset": 29_000}):
            with self.subTest(query):
                start = time.perf_counter()
                self.songs(**query)
                self.assertLess(time.perf_counter() - start, 1)


class InTheApp(unittest.TestCase):
    def test_the_app_gives_it_its_own_library_and_folder(self):
        self.assertIs(librarytab.CTX["state"], app.lib_state)
        self.assertEqual(librarytab.CTX["sets"], app.SETS_DIR)
        path = make_wav(TMP / "clip.wav")
        with mock.patch.object(app, "clip_of", return_value=(None, {"error": "no"})) as clip:
            librarytab.CTX["clip"](str(path), [1.0])
        clip.assert_called_once_with(str(path), [1.0])


if __name__ == "__main__":
    unittest.main()
