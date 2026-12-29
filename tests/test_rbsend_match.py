"""Send to rekordbox finds a song in another folder by title, artist and length, but only when the audio is identical:
another encode starts at a slightly different point, so its beat grid would be off. A song rekordbox keeps in Dropbox
is matched by its file, wherever Dropbox is on this Mac."""
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ["PATH"] = f"{Path(sys.executable).parent}{os.pathsep}{os.environ['PATH']}"      # the bundled ffmpeg, as in app.py

import beatgrid  # noqa: E402
import rbsend  # noqa: E402


class FindSong(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.mine = self.make("mine.mp3", "192k")
        self.item = {"path": self.mine, "title": "Night  Bus", "artist": "Caf\u00e9 Uno", "size": os.path.getsize(self.mine),
                     "result": {"duration": 40.0, "rb_shift": round(beatgrid.mp3_trim(self.mine), 4)}}

    def make(self, name, rate):
        out = str(self.dir / name)
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "sine=frequency=220:duration=40", "-b:a", rate, out],
                       check=True)
        return out

    def find(self, *entries, used=(), item=None):
        index = {(rbsend._norm("night bus"), rbsend._norm("CAFE\u0301 UNO")): [[*e, 0][:6] for e in entries]}
        return rbsend._same_song(item or self.item, index, self.dir, set(used))

    def test_the_same_audio_with_other_tags_is_found(self):
        import mutagen.id3
        copy = shutil.copy2(self.mine, self.dir / "copy.mp3")
        tags = mutagen.id3.ID3()
        tags.add(mutagen.id3.COMM(encoding=3, lang="eng", desc="", text="x" * 5000))
        tags.save(copy)
        self.assertNotEqual(os.path.getsize(copy), os.path.getsize(self.mine))
        self.assertEqual(self.find(("7", 40, str(copy), 1, None)), ("7", ""))

    def test_another_encode_is_not(self):
        cid, why = self.find(("7", 40, self.make("other.mp3", "320k"), self.item["size"], None))
        self.assertIsNone(cid)
        self.assertIn("different file", why)

    def test_another_length_or_title_is_not(self):
        self.assertIsNone(self.find(("7", 43, self.mine, 1, None))[0])
        self.assertIsNone(self.find(("7", 40, self.mine, 1, None), item=self.item | {"title": "Night Bus (Remix)"})[0])

    def test_the_copy_rekordbox_analyzed_is_picked(self):
        (self.dir / "a.DAT").write_bytes(b"x")
        self.assertEqual(self.find(("7", 40, self.mine, 1, "/gone.DAT"), ("8", 40, self.mine, 1, "/a.DAT"))[0], "8")

    def test_one_entry_is_sent_to_once(self):
        self.assertIsNone(self.find(("7", 40, self.mine, 1, None), used=["7"])[0])

    def test_a_moved_file_needs_the_same_size(self):
        gone = self.item | {"path": str(self.dir / "gone.mp3")}
        self.assertEqual(self.find(("7", 40, self.mine, self.item["size"], None), item=gone)[0], "7")
        cid, why = self.find(("7", 40, self.mine, 1, None), item=gone)
        self.assertIsNone(cid)
        self.assertIn("moved", why)

    def in_dropbox(self, name):
        path = self.dir.resolve() / "Dropbox/rekordbox/contents" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(self.mine, path)
        patcher = mock.patch("pathlib.Path.home", return_value=self.dir.resolve())
        patcher.start()
        self.addCleanup(patcher.stop)
        return str(path)

    def library(self, *songs):
        from pyrekordbox.masterdb import models
        from sqlalchemy import create_engine
        from sqlalchemy.orm import Session
        engine = create_engine("sqlite://")
        models.Base.metadata.create_all(engine)
        db = Session(engine)
        self.addCleanup(engine.dispose)
        self.addCleanup(db.close)
        needed = {c.name: 0 for c in models.DjmdContent.__table__.columns
                  if not c.nullable and c.name not in ("created_at", "updated_at")}
        with mock.patch.object(models.DjmdContent, "__setattr__", object.__setattr__):
            db.add_all(models.DjmdContent(**needed | {"rb_local_deleted": 0, "Title": "Night Bus", "Length": 40} | s)
                       for s in songs)
            db.flush()
        return db

    def test_a_dropbox_entry_is_compared_by_its_own_file(self):
        self.in_dropbox("song.mp3")
        self.assertEqual(self.find(("7", 40, "/contents/song.mp3", 1, None, 2)), ("7", ""))

    def test_a_file_in_dropbox_finds_its_entry_by_path(self):
        path = self.in_dropbox("song.mp3")
        size = os.path.getsize(path)
        db = self.library({"ID": "6", "FolderPath": "/contents/song.mp3", "FileSize": size, "ServiceID": 0},
                          {"ID": "7", "FolderPath": "/contents/song.mp3", "FileSize": size, "ServiceID": 2},
                          {"ID": "8", "FolderPath": "/other/song.mp3", "FileSize": size, "ServiceID": 2})
        self.assertEqual(rbsend._entry(db, {"path": path, "xml_path": path}).ID, "7")
        self.assertIsNone(rbsend._entry(db, {"path": self.mine}))

    def test_an_accent_stored_the_other_way_is_the_same_path(self):
        path = self.in_dropbox("cafe\u0301.mp3")
        plain = str(shutil.copy2(self.mine, self.dir.resolve() / "e\u0301.mp3"))
        db = self.library({"ID": "7", "FolderPath": "/contents/caf\u00e9.mp3", "FileSize": 1, "ServiceID": 2},
                          {"ID": "8", "FolderPath": plain.replace("e\u0301", "\u00e9"), "FileSize": 1, "ServiceID": 0})
        self.assertEqual(rbsend._entry(db, {"path": path}).ID, "7")
        self.assertEqual(rbsend._entry(db, {"path": plain}).ID, "8")

    def test_a_deleted_entry_does_not_hide_the_one_for_the_same_file(self):
        path = self.in_dropbox("song.mp3")
        db = self.library({"ID": "6", "FolderPath": path, "FileSize": 1, "ServiceID": 0, "rb_local_deleted": 1},
                          {"ID": "7", "FolderPath": "/contents/song.mp3", "FileSize": 1, "ServiceID": 2})
        for item in ({"path": path}, {"path": path, "xml_path": path}, {"path": path, "rb_id": "6"}):
            self.assertEqual(rbsend._entry(db, item).ID, "7")

    def test_a_file_that_another_copy_stands_in_front_of_is_not_that_entry(self):
        path = self.in_dropbox("song.mp3")
        front = self.dir.resolve() / "Dropbox/contents/song.mp3"
        front.parent.mkdir()
        front.write_bytes(b"x" * 5000)
        db = self.library({"ID": "7", "FolderPath": "/contents/song.mp3", "FileSize": 5000, "ServiceID": 2})
        self.assertIsNone(rbsend._entry(db, {"path": path}))
        self.assertEqual(rbsend._entry(db, {"path": str(front)}).ID, "7")

    def test_a_copy_in_dropbox_is_measured_by_its_own_file(self):
        self.in_dropbox("song.mp3")
        db = self.library({"ID": "1", "ArtistID": "5", "FolderPath": self.mine, "FileSize": 3},
                          {"ID": "7", "ArtistID": "5", "FolderPath": "/contents/song.mp3", "FileSize": 4, "ServiceID": 2})
        song = rbsend._entry(db, {"rb_id": "1"})
        copies = rbsend._copies(db, song, 0.0, self.mine)
        self.assertEqual([(c.ID, round(shift, 4)) for c, shift in copies], [("7", self.item["result"]["rb_shift"])])

    def test_a_song_that_goes_to_the_cloud_while_its_copies_are_compared_is_not_opened(self):
        self.in_dropbox("song.mp3")
        copy = {"ArtistID": "5", "FolderPath": "/contents/song.mp3", "FileSize": 3, "ServiceID": 2}
        db = self.library({"ID": "1", "ArtistID": "5", "FolderPath": self.mine, "FileSize": 3},
                          copy | {"ID": "7"}, copy | {"ID": "8"})
        song, inode, gone = rbsend._entry(db, {"rb_id": "1"}), os.stat(self.mine).st_ino, []
        measured = beatgrid.mp3_trim

        def trim(path):
            if path == self.mine:
                self.assertEqual(gone, [])
                gone.append(path)
            return measured(path)

        with mock.patch("filefinder.cloud_only", lambda info: bool(gone) and info.st_ino == inode), \
                mock.patch.object(beatgrid, "mp3_trim", trim):
            self.assertEqual({c.ID for c, _ in rbsend._copies(db, song, 0.0, self.mine)}, {"7", "8"})

    def test_a_cloud_only_file_is_never_opened(self):
        inode = os.stat(self.in_dropbox("song.mp3")).st_ino
        entry = ("7", 40, "/contents/song.mp3", self.item["size"], None, 2)
        with mock.patch("filefinder.cloud_only", lambda info: info.st_ino == inode), \
                mock.patch.object(rbsend, "_audio_id", side_effect=AssertionError("opened")) as opened:
            opened.side_effect = lambda path: self.assertEqual(path, self.mine)
            self.assertEqual(self.find(entry), ("7", ""))

    def noise(self, name, seed=1, delay=0, *args):
        out = str(self.dir / name)
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", f"anoisesrc=seed={seed}:duration=60:color=pink",
                        "-af", f"adelay={delay}", *args, out], check=True)
        return rbsend._opening(out)

    def test_where_a_recording_starts_in_another_file(self):
        a = self.noise("a.wav")
        self.assertAlmostEqual(rbsend._offset(a, self.noise("b.mp3", 1, 46, "-b:a", "128k")), 0.046, delta=0.002)
        self.assertAlmostEqual(rbsend._offset(self.noise("c.wav", 1, 300), a), -0.3, delta=0.002)
        self.assertEqual(rbsend._offset(a, a), 0)

    def test_another_recording_or_a_loop_has_no_offset(self):
        a = self.noise("a.wav")
        self.assertIsNone(rbsend._offset(a, self.noise("b.wav", 2)))
        self.assertIsNone(rbsend._offset(a, a * 0))
        self.assertIsNone(rbsend._offset(a, a[:1000]))
        self.assertIsNone(rbsend._offset(a, self.noise("c.wav", 1, 1875)))          # a bar away is not the same start


if __name__ == "__main__":
    unittest.main()
