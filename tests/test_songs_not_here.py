"""Songs whose file is only in the cloud or cut off are listed but never opened, and when the slow file index is built.

Run: .venv/bin/python -m unittest tests.test_songs_not_here
"""
import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
TMP = Path(tempfile.mkdtemp()).resolve()
os.environ.update(MD_DATA_DIR=str(TMP / "data"), DOWNLOAD_DIR=str(TMP / "downloads"),
                  SETTINGS_FILE=str(TMP / "settings.json"), C9_SERVICE="", MD_BIN_DIR=str(ROOT / ".venv" / "bin"))
(TMP / "data").mkdir()
import analyze_tab  # noqa: E402
import app  # noqa: E402
import filefinder  # noqa: E402
from tests.test_rekordbox_paths import make_master  # noqa: E402


class Songs(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.song = Path(folder.name).resolve() / "edit.wav"
        self.song.write_bytes(b"x" * 1000)
        self.track = {"id": "1", "path": "/contents/edit.wav", "size": 1000, "title": "Edit", "artist": "Someone",
                      "genre": "House", "duration": 200.0, "source": "rekordbox", "found_path": str(self.song)}
        self.lib = SimpleNamespace(tracks=[self.track], by_id={"1": self.track}, cues={}, kind="rekordbox",
                                   nodes=[{"id": "p", "name": "Set", "kind": "playlist", "depth": 0, "path": [],
                                           "track_ids": ["1"]}], playlists=[])
        self.patch(app, "lib_state", app.lib_state | {"lib": self.lib, "status": {"loaded": True}})

    def patch(self, target, name, *args, **kwargs):
        patcher = mock.patch.object(target, name, *args, **kwargs)
        self.addCleanup(patcher.stop)
        return patcher.start()

    def analyze(self):
        with mock.patch.dict(analyze_tab.CTX, library=lambda: (self.lib, {})):
            _, _, items = analyze_tab._items_for({"kind": "playlist", "id": "p"})
        batch = {"status": "running", "items": items + [{"status": "queued"}], "opts_key": "", "force": True, "options": {}}
        items[0]["status"] = "queued"
        app.GRIDS._run(batch, items[0])
        return items[0]


class InTheCloud(Songs):
    def setUp(self):
        super().setUp()
        inode = self.song.stat().st_ino
        self.patch(filefinder, "cloud_only", lambda info: info.st_ino == inode)


class CloudOnly(InTheCloud):
    def test_no_preview(self):
        self.patch(app.analysis, "find_drop", side_effect=AssertionError("opened"))
        self.assertIsNone(app.clip_of(str(self.song))[0])

    def test_not_in_the_sound_pool(self):
        self.assertEqual(app.sound_pool(), [])

    def test_search_does_not_offer_to_play_it(self):
        with mock.patch.dict(app.mediain.CTX, library=lambda: (self.lib, {}), index=filefinder.FileIndex()), \
                mock.patch.object(app.mediain, "_ensure_index", return_value=False):
            found, = app.mediain.search("edit")["results"]
        self.assertEqual((found["path"], found["playable"]), (None, False))

    def test_cloud_catch_does_not_say_you_have_it(self):
        index = filefinder.FileIndex()
        index.built_at, index.volumes = 1e12, index.mounted_volumes()
        with mock.patch.dict(app.setid.CTX, library=lambda: (self.lib, {}), index=index):
            found, = app.setid.HaveIndex().find("Edit", "Someone")
        self.assertEqual((found["path"], found["on_disk"]), (None, False))

    def test_not_used_to_learn_genres(self):
        self.patch(app.GENRES, "library", lambda: (self.lib, {}))
        self.assertEqual(app.GENRES._labelled(), {})

    def test_not_analyzed(self):
        self.patch(app.GRIDS, "_analyze", side_effect=AssertionError("opened"))
        self.assertEqual(self.analyze()["status"], "missing")

    def test_not_sent_to_serato(self):
        self.patch(app.serato, "running", return_value=False)
        write = self.patch(app.serato, "_send_file", return_value=None)
        report = app.serato.send_analysis([{"path": str(self.song), "title": "Edit"}], TMP / "data")
        write.assert_not_called()
        self.assertEqual((report["sent"], [s["title"] for s in report["skipped"]]), (0, ["Edit"]))


OPENED = []
sys.addaudithook(lambda event, args: OPENED.append(str(args)) if event in ("open", "subprocess.Popen") else None)


class NeverOpened(InTheCloud):
    """Every function that opens a song leaves a cloud-only one alone, whoever calls it."""

    def quiet(self, call):
        OPENED.clear()
        with mock.patch("essentia.standard.MonoLoader", side_effect=AssertionError("opened")):
            try:
                said = call()
            except filefinder.InCloud as e:
                said = str(e)
        self.assertEqual([o for o in OPENED if self.song.name in o], [])
        return said

    def test_the_functions_that_open_a_song(self):
        import beatgrid, genresound, lyrics, ratetest, serato, setid, soundmatch, structure, waveform  # noqa: E401
        path, analysis, mediain = str(self.song), app.analysis, app.mediain
        for name, call in {
                "tags read": lambda: analysis.read_tags(path), "tags written": lambda: analysis.write_tags(path, 120, "Am", None),
                "song analyzed": lambda: analysis.analyze_audio(path), "energy": lambda: ratetest._measure(path),
                "grid": lambda: beatgrid.analyze(path, {}), "phrases": lambda: structure.reanalyze(path, [], 200),
                "waveform": lambda: waveform.get(path, 1), "kick": lambda: waveform.snap(path, 2, 1, 120),
                "title": lambda: mediain.title_from_path(path), "length": lambda: mediain.duration_of(path),
                "decoded": lambda: mediain.decode(path), "set clip": lambda: setid._clip_wav(path, 0),
                "sound length": lambda: soundmatch.duration(path), "sound": lambda: soundmatch.decode(path, "ffmpeg"),
                "genre": lambda: genresound._excerpts(path, "ffmpeg", 200),
                "lyrics tag": lambda: lyrics.write_advisory(path, True),
                "same length": lambda: app.downloader.same_length(path, 100),
                "crate entry": lambda: serato._track(path, "edit.wav", {})}.items():
            with self.subTest(name):
                self.quiet(call)

    def test_the_sync_tab_does_not_open_it_to_learn_its_name(self):
        self.assertEqual(self.quiet(lambda: app.synctab._spellings(str(self.song))), [str(self.song)])

    def test_the_energy_test_does_not_read_the_serato_library(self):
        import ratetest
        with mock.patch.dict(ratetest.CTX, library=lambda: None, serato_paths=lambda: [str(self.song)], downloads=lambda: []):
            self.assertEqual(self.quiet(ratetest.candidates), {})

    def test_a_download_waits_until_it_is_here(self):
        path = str(self.song)
        queued = self.patch(app.ANALYZER, "queue")
        row, = app.ANALYZER.scan(self.song.parent)
        queued.assert_not_called()
        self.assertEqual(row["status"], "error")
        self.assertIn("in the cloud", row["error"])
        self.quiet(lambda: app.ANALYZER._work(path))
        self.quiet(lambda: app.ANALYZER._work_energy(path))
        self.assertIsNone(app.STORE.get(path))

    def test_lyrics_wait_too(self):
        app.STORE.put({"path": str(self.song), "size": 1000, "mtime": 1})
        self.addCleanup(app.STORE.put, {"path": str(self.song)})
        self.quiet(lambda: app.lyrics._run(str(self.song)))
        self.assertIsNone(app.STORE.get(str(self.song)).get("lyrics_v"))

    def test_the_sound_match_measures_it_later(self):
        library = app.setid.CTX["sound_library"]
        self.assertEqual(self.quiet(lambda: library.measurements([str(self.song)])), {})
        with library._db() as db:
            self.assertEqual(db.execute("SELECT path FROM sound WHERE path=?", (str(self.song),)).fetchall(), [])


class AnalyzedThenInTheCloud(InTheCloud):
    def setUp(self):
        super().setUp()
        self.item = {"i": 0, "path": str(self.song), "status": "done", "title": "Edit",
                     "result": {"bpm": 120.0, "key": "Am", "duration": 200.0,
                                "sections": [{"start": 0.0, "end": 200, "bpm": 120.0, "beat": 1}]}}
        app.GRIDS.batches["c"] = {"id": "c", "items": [self.item], "status": "done", "options": {}}
        self.addCleanup(app.GRIDS.batches.pop, "c")
        self.client = app.app.test_client()
        self.client.environ_base["HTTP_HOST"] = "127.0.0.1:5005"

    def test_the_player_says_so(self):
        for call in (lambda u: self.client.get(u + "audio"), lambda u: self.client.get(u + "wave"),
                     lambda u: self.client.post(u + "snap", json={"t": 1, "bpm": 120})):
            r = call("/api/grid/batch/c/track/0/")
            self.assertEqual(r.status_code, 404)
            self.assertIn("in the cloud", r.get_json()["error"])

    def test_its_tags_are_not_written_and_the_list_says_so(self):
        before = self.song.stat()
        done = app.GRIDS.write_tags("c")
        self.assertEqual((done["written"], self.song.stat()), (0, before))
        self.assertIn("then try again", done["failed"][0])

    def test_phrases_are_not_worked_out_again(self):
        self.patch(app.GRIDS, "procs", mock.Mock())
        patch = {"version": 1, "sections": [{"start": 0.0, "bpm": 121.0, "beat": 1}], "phrases": ["old"]}
        st = self.song.stat()
        app.GRIDS.store.put_edit(str(self.song), st.st_size, st.st_mtime, patch)
        self.item["restructuring"] = True
        app.GRIDS._restructure(str(self.song), patch, 200.0)
        app.GRIDS.procs.submit.assert_not_called()
        self.assertFalse(self.item["restructuring"])

    def test_stems_and_cloud_catch_refuse_it_by_name(self):
        for where in ("stems", "setid"):
            with mock.patch.object(getattr(app, where), "_new_job" if where == "stems" else "new_job",
                                   side_effect=AssertionError("queued")):
                r = self.client.post(f"/api/{where}", json={"files": [str(self.song)]})
            self.assertEqual(r.status_code, 400)
            self.assertIn("edit.wav is only in the cloud", r.get_json()["error"])

    def test_a_set_that_was_caught_is_not_played(self):
        with mock.patch.dict(app.setid.CTX["jobs"], {"j": {"id": "j", "src": {"path": str(self.song)}, "status": "done"}}):
            r = self.client.get("/api/setid/j/audio")
        self.assertEqual(r.status_code, 404)
        self.assertIn("in the cloud", r.get_json()["error"])

    def test_nor_are_stems(self):
        with mock.patch.dict(app.stems.CTX, out_root=self.song.parent), \
                mock.patch.dict(app.stems.CTX["jobs"], {"j": {"id": "j", "status": "done", "format": "wav", "stems": {
                    "vocals": str(self.song), "drums": str(self.song)}}}):
            r = self.client.get("/api/stems/j/audio/vocals")
            merged = self.client.post("/api/stems/j/merge", json={"names": ["vocals", "drums"]})
        for answer, status in ((r, 404), (merged, 400)):
            self.assertEqual(answer.status_code, status)
            self.assertIn("in the cloud", answer.get_json()["error"])

    def test_a_file_name_that_matches_is_not_playable(self):
        index = filefinder.FileIndex()
        index.by_name["edit.wav"] = [str(self.song)]
        self.track["title"] = "Another title"
        self.track["artist"] = ""
        self.track["found_path"] = None
        with mock.patch.dict(app.mediain.CTX, library=lambda: (self.lib, {}), index=index), \
                mock.patch.object(app.mediain, "_ensure_index", return_value=False):
            found, = app.mediain.search("edit")["results"]
        self.assertEqual((found["path"], found["playable"]), (None, False))
        self.assertIn("in the cloud", found["where"])

    def test_nor_does_cloud_catch_say_you_have_it(self):
        index = filefinder.FileIndex()
        index.built_at, index.volumes = 1e12, index.mounted_volumes()
        index.by_name["edit.wav"] = [str(self.song)]
        with mock.patch.dict(app.setid.CTX, library=lambda: (None, {}), index=index):
            found, = app.setid.HaveIndex().find("Edit", "")
        self.assertEqual((found["path"], found["on_disk"]), (None, False))


class Unclear(Songs):
    """More than one file in Dropbox could be the song."""

    def setUp(self):
        super().setUp()
        del self.track["found_path"]
        self.track.update(unclear=True, on_disk=False)

    def test_analyze_says_so(self):
        item = self.analyze()
        self.assertEqual(item["status"], "error")
        self.assertIn("more than one file", item["error"])

    def test_search_says_so(self):
        with mock.patch.dict(app.mediain.CTX, library=lambda: (self.lib, {}), index=filefinder.FileIndex()), \
                mock.patch.object(app.mediain, "_ensure_index", return_value=False):
            found, = app.mediain.search("edit")["results"]
        self.assertIn("more than one file", found["where"])

    def test_a_preview_says_so(self):
        with mock.patch.dict(app.last_sets, {"r:1": self.track}):
            self.assertIn("more than one file", app.preview_clip("r:1")[1]["error"])

    def test_a_serato_crate_says_so(self):
        self.patch(app.serato, "running", return_value=False)
        with self.assertRaises(app.serato.SendError) as caught:
            app.serato.send_crate("Set", [self.track], TMP / "data")
        self.assertIn("more than one file", str(caught.exception))


class CutOff(Songs):
    def test_a_cut_off_file_is_not_analyzed(self):
        self.patch(app.GRIDS, "_analyze", side_effect=AssertionError("opened"))
        self.track["size"] = 5000
        item = self.analyze()
        self.assertEqual(item["status"], "error")
        self.assertIn("cut off", item["error"])


class Watching(Songs):
    def setUp(self):
        super().setUp()
        self.to_find, self.loads = 0, []
        self.index = self.patch(app, "FILE_INDEX", filefinder.FileIndex())
        self.patch(self.index, "mounted_volumes", side_effect=lambda: self.volumes)
        self.volumes = ("USB",)
        self.build = self.patch(self.index, "build", side_effect=self.built)
        self.patch(app, "refresh_library", side_effect=self.refresh)
        self.seen = app.watch_library(None)

    def built(self):
        self.index.built_at, self.index.volumes = app.time.time(), self.volumes

    def refresh(self, force=False):
        self.loads.append(force)
        return {"to_find": self.to_find}

    def test_nothing_left_to_find_builds_no_index(self):
        app.watch_library(self.seen)
        self.build.assert_not_called()
        self.assertEqual(self.loads, [False, False])

    def test_a_missing_song_builds_it_once(self):
        self.to_find, self.loads[:] = 1, []
        app.watch_library(app.watch_library(self.seen))
        self.build.assert_called_once()
        self.assertEqual(self.loads, [False, True, False])

    def test_a_drive_that_comes_or_goes_has_the_files_looked_at_again(self):
        self.volumes, self.loads[:] = (), []
        app.watch_library(app.watch_library(self.seen))
        self.assertEqual(self.loads, [False, True, False])

    def test_so_does_half_an_hour(self):
        self.loads.clear()
        with mock.patch.object(app.time, "time", return_value=app.time.time() + 1801):
            app.watch_library(self.seen)
        self.assertEqual(self.loads, [False, True])
        self.build.assert_not_called()


class WhileItLoads(unittest.TestCase):
    """Other pages read the library while a new copy of it loads."""

    def watch(self, lib, path):
        """What a page sees of the one song's marks just before and after its file is looked for."""
        seen, relocate = [], app.filefinder.relocate

        def looking(tracks, index):
            seen.append([t.get("on_disk") for t in lib.tracks])
            counts = relocate(tracks, index)
            seen.append([t.get("on_disk") for t in lib.tracks])
            return counts

        state = {"lock": threading.RLock(), "lib": lib if lib.tracks else None, "status": {}}
        with mock.patch.object(app, "lib_state", state), mock.patch.object(app, "_pick_library", lambda: (lib, path, None)), \
                mock.patch.object(app.filefinder, "relocate", looking):
            status = app.refresh_library(force=True)
        self.assertNotIn("error", status)
        self.assertEqual((status["on_disk"], [t["on_disk"] for t in lib.tracks]), (1, [True]))
        return seen

    def check(self, lib, path, change):
        self.assertEqual(self.watch(lib, path)[0], [])
        self.assertEqual(self.watch(lib, path), [[True], [True]])
        change()
        self.assertEqual(self.watch(lib, path), [[True], [True]])

    def test_an_xml_library(self):
        with tempfile.TemporaryDirectory() as folder:
            song, xml = Path(folder) / "song.mp3", Path(folder) / "l.xml"
            song.write_bytes(b"x" * 1000)
            xml.write_text(f'''<DJ_PLAYLISTS><COLLECTION><TRACK TrackID="1" Name="Song" Size="1000"
                Location="file://localhost{song}"/></COLLECTION></DJ_PLAYLISTS>''')
            self.check(app.rekordbox.Library(), str(xml), lambda: os.utime(xml, (1, 1)))

    def test_the_live_library(self):
        with tempfile.TemporaryDirectory() as folder:
            tmp = Path(folder)
            song, db = tmp / "song.mp3", tmp / "master.db"
            song.write_bytes(b"x" * 1000)
            make_master(db, {"ID": "1", "Title": "Song", "FolderPath": str(song), "FileSize": 1000, "Length": 200,
                             "ServiceID": 0, "ArtistID": "", "KeyID": ""})
            self.check(app.rekordbox.LiveLibrary(tmp / "copy"), str(db), lambda: os.utime(db, (1, 1)))


if __name__ == "__main__":
    unittest.main()
