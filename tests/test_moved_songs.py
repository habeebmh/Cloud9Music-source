"""A song found only by its name can be another song: nothing goes into the DJ's entry for it unless the size is exactly
the recorded one. Runs a whole send into a made-up, encrypted rekordbox library.

Run: .venv/bin/python -m unittest tests.test_moved_songs
"""
import os
import struct
import sys
import tempfile
import unittest
import wave
import xml.etree.ElementTree as ET
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import analyze_tab  # noqa: E402
import filefinder  # noqa: E402
import gridjobs  # noqa: E402
import rbsend  # noqa: E402
import rekordbox  # noqa: E402
import serato  # noqa: E402
from tests.test_rekordbox_paths import make_master  # noqa: E402

SONG = "/contents_1/edit.wav"
WHEN = "2026-01-01 00:00:00.000 +00:00"
RESULT = {"bpm": 140.0, "downbeat": 0.0, "duration": 40, "cues_edited": True, "cues": [{"pad": "A", "start": 1.0}],
          "sections": [{"start": 0.0, "end": 40, "bpm": 140.0, "beat": 1}]}


def connect(path):
    import pyrekordbox.masterdb.database as rbdb
    from sqlcipher3 import dbapi2 as cipher
    con = cipher.connect(str(path))
    con.execute(f"PRAGMA key='{rbdb.deobfuscate(rbdb.BLOB)}'")
    return con


class Moved(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.tmp = Path(folder.name).resolve()
        (self.tmp / "Dropbox").mkdir()
        self.patch("pathlib.Path.home", return_value=self.tmp)
        self.patch("rbsend.rekordbox_running", return_value=False)
        self.patch("serato.running", return_value=False)
        self.index = filefinder.FileIndex()

    def patch(self, target, *args, **kwargs):
        patcher = mock.patch(target, *args, **kwargs)
        self.addCleanup(patcher.stop)
        return patcher.start()

    def song(self, relative):
        path = self.tmp / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        with wave.open(str(path), "wb") as w:
            w.setparams((1, 1, 8000, 0, "NONE", ""))
            w.writeframes(b"\x80" * 8000 * 40)
        self.index.by_name.setdefault(path.name, []).append(str(path))
        return str(path)

    def library(self, size, path=SONG, service=2):
        """A rekordbox library with this song, and a second entry for it (a copy in another place)."""
        from pyrekordbox.masterdb import models
        from sqlalchemy.schema import CreateTable
        row = {"Title": "Edit", "ArtistID": "", "KeyID": "", "FileSize": size, "Length": 40, "BPM": 12000,
               "AnalysisDataPath": "/PIONEER/a/ANLZ0000.DAT"}
        self.db = self.tmp / "master.db"
        make_master(self.db, row | {"ID": "1", "FolderPath": path, "ServiceID": service},
                    row | {"ID": "2", "FolderPath": "/gone/copy.wav", "ServiceID": 0})
        con = connect(self.db)
        con.execute("DROP TABLE djmdCue")          # rekordbox lets more of a cue be empty than pyrekordbox says
        con.execute(str(CreateTable(models.DjmdCue.__table__)).replace("NOT NULL", ""))
        agent = {c.name: None if c.nullable else 0 for c in models.AgentRegistry.__table__.columns}
        agent |= {"registry_id": "localUpdateCount", "int_1": 1, "created_at": WHEN, "updated_at": WHEN}
        con.execute(f"INSERT INTO agentRegistry ({','.join(agent)}) VALUES ({','.join('?' * len(agent))})",
                    list(agent.values()))
        for table in ("djmdContent", "agentRegistry"):
            for column in models.Base.metadata.tables[table].columns:
                if "date" in type(column.type).__name__.lower():
                    con.execute(f"UPDATE {table} SET {column.name}=?", (WHEN,))
        con.commit()
        con.close()
        self.dat = self.tmp / "share/PIONEER/a/ANLZ0000.DAT"
        self.dat.parent.mkdir(parents=True)
        self.dat.write_bytes(b"PMAI" + struct.pack(">II", 28, 28) + bytes(16))

    def track(self):
        lib = rekordbox.LiveLibrary(self.tmp / "copy")
        lib.load(str(self.db))
        filefinder.relocate(lib.tracks, self.index)
        return lib.by_id["1"]

    def item(self):
        """What Analyze makes of the song, analyzed."""
        track = self.track()
        lib = SimpleNamespace(by_id={"1": track}, nodes=[{"id": "p", "name": "Set", "kind": "playlist", "depth": 0,
                                                          "path": [], "track_ids": ["1"]}], playlists=[])
        with mock.patch.dict(analyze_tab.CTX, library=lambda: (lib, {})):
            item, = analyze_tab._items_for({"kind": "playlist", "id": "p"})[2]
        return item | {"status": "done", "result": RESULT, "size": os.path.getsize(item["path"])}

    def send(self, item):
        report = rbsend.send([item], str(self.db), self.tmp / "data", "Set")
        con = connect(self.db)
        self.addCleanup(con.close)
        self.bpm = dict(con.execute("SELECT ID, BPM FROM djmdContent").fetchall())
        self.cues = [c for c, in con.execute("SELECT ContentID FROM djmdCue")]
        return report

    def assert_left_alone(self, report):
        self.assertEqual((report["sent"], self.bpm, self.cues), (0, {"1": 12000, "2": 12000}, []))
        self.assertEqual(self.dat.stat().st_size, 28)
        why, = report["skipped"]
        self.assertIn("elocate", why["why"])


class Send(Moved):
    def test_another_song_with_the_same_name_is_never_written_to_the_entry(self):
        path = self.song("Music/other/edit.wav")
        self.library(os.path.getsize(path) + 500)
        item = self.item()
        self.assertEqual((item["path"], item["moved"]), (path, True))
        self.assert_left_alone(self.send(item))

    def test_the_exact_size_is_sent_to_the_song_and_its_copy(self):
        path = self.song("Music/other/edit.wav")
        self.library(os.path.getsize(path))
        self.assertEqual(self.send(self.item())["sent"], 1)
        self.assertEqual((self.bpm["1"], sorted(self.cues)), (14000, ["1", "2"]))

    def test_a_file_replaced_since_it_was_analyzed_is_not_trusted(self):
        path = self.song("Music/other/edit.wav")
        self.library(os.path.getsize(path))
        item = self.item()
        with open(path, "ab") as f:
            f.write(b"x")
        self.assert_left_alone(self.send(item))

    def test_a_song_at_its_own_place_is_sent_whatever_its_size(self):
        path = self.song("Dropbox" + SONG)
        self.library(os.path.getsize(path) + 500)
        item = self.item()
        self.assertIs(item["moved"], False)
        self.assertEqual(self.send(item)["sent"], 1)

    def test_a_song_relocated_in_rekordbox_since_is_sent(self):
        path = self.song("Music/other/edit.wav")
        self.library(1, path, 0)
        self.assertEqual(self.send(self.item() | {"moved": True, "xml_path": SONG})["sent"], 1)


class WithoutAMark(Moved):
    """A batch from before songs were marked."""

    def old(self):
        item = self.item()
        del item["moved"]
        return item

    def test_a_song_found_by_name_is_left_alone(self):
        path = self.song("Music/other/edit.wav")
        self.library(os.path.getsize(path) + 500)
        self.assert_left_alone(self.send(self.old()))

    def test_one_at_its_own_place_is_sent(self):
        path = self.song("Dropbox/rekordbox" + SONG)
        self.library(os.path.getsize(path) + 500)
        self.assertEqual(self.send(self.old())["sent"], 1)

    def test_so_is_one_at_the_recorded_path_whose_drive_is_away(self):
        path = self.song("Music/edit.wav")
        self.library(os.path.getsize(path) + 500, path, 0)
        item = self.old()
        os.remove(path)
        self.assertEqual(self.send(item)["sent"], 1)


class Files(Moved):
    """The other ways such a song reaches rekordbox or Serato."""

    def batch(self, *items):
        store = gridjobs.GridStore(self.tmp / "grids.db")
        b = gridjobs.Batches(store, workers=1)
        self.addCleanup(b.shutdown)
        for item in items:
            store.put(item["path"], "", item["size"], os.path.getmtime(item["path"]), RESULT)
        b.batches["b"] = {"id": "b", "name": "Set", "status": "done", "items": list(items), "options": {}}
        return b

    def test_an_analysis_xml_leaves_it_out_and_says_so(self):
        path = self.song("Music/other/edit.wav")
        self.library(os.path.getsize(path) + 500)
        wrong = self.item()
        right = wrong | {"title": "Right", "rb_size": wrong["size"]}
        out = self.batch(wrong, right).export_xml("b", self.tmp / "out")
        self.assertEqual([t.get("Name") for t in ET.parse(out["xml"]).iter("TRACK") if t.get("Name")], ["Right"])
        self.assertEqual((out["tracks"], [s["title"] for s in out["skipped"]]), (1, ["Edit"]))
        self.assertIn("elocate", out["skipped"][0]["why"])

    def test_an_analysis_xml_of_nothing_else_is_refused(self):
        path = self.song("Music/other/edit.wav")
        self.library(os.path.getsize(path) + 500)
        with self.assertRaises(ValueError) as caught:
            self.batch(self.item()).export_xml("b", self.tmp / "out")
        self.assertIn("elocate", str(caught.exception))

    def test_a_song_opened_from_its_file_is_exported(self):
        path = self.song("Music/edit.wav")
        item = {"path": path, "xml_path": path, "title": "Edit", "status": "done", "result": RESULT,
                "size": os.path.getsize(path)}
        self.assertEqual(self.batch(item).export_xml("b", self.tmp / "out")["tracks"], 1)

    def test_a_set_names_the_recorded_place_and_counts_it_as_missing(self):
        path = self.song("Music/other/edit.wav")
        self.library(os.path.getsize(path) + 500)
        track = self.track()
        out = rekordbox.export_set("Set", [track, track | {"title": "Right", "size": os.path.getsize(path)}],
                                   self.tmp / "out")
        songs = [line for line in Path(out["m3u"]).read_text().splitlines() if not line.startswith("#")]
        self.assertEqual((songs, out["missing"]), ([SONG, path], 1))

    def test_a_serato_crate_leaves_it_out(self):
        path = self.song("Music/other/edit.wav")
        self.library(os.path.getsize(path) + 500)
        wrong = self.track() | {"path": path}
        main = self.tmp / "_Serato_"
        main.mkdir()
        self.patch("serato.MAIN", main)
        self.patch("serato.LIBRARY4", self.tmp / "none")
        with self.assertRaises(serato.SendError) as caught:
            serato.send_crate("Set", [wrong], self.tmp / "data")
        self.assertIn("elocate", str(caught.exception))
        self.assertEqual(list(main.iterdir()), [])
        report = serato.send_crate("Set", [wrong, wrong | {"title": "Right", "size": os.path.getsize(path)}],
                                   self.tmp / "data")
        self.assertEqual((report["songs"], report["missing"]), (1, ["Edit"]))
        self.assertIn("elocate", report["skipped"][0]["why"])


if __name__ == "__main__":
    unittest.main()
