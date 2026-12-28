"""Songs whose file is only in the cloud or cut off are listed but never opened, and when the slow file index is built.

Run: .venv/bin/python -m unittest tests.test_songs_not_here
"""
import os
import sys
import tempfile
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


class CloudOnly(Songs):
    def setUp(self):
        super().setUp()
        inode = self.song.stat().st_ino
        self.patch(filefinder, "cloud_only", lambda info: info.st_ino == inode)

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


if __name__ == "__main__":
    unittest.main()
