"""Song locations from a rekordbox XML export become plain file paths, never something ffmpeg would open as a URL.
A song that rekordbox's database keeps in Dropbox is found in Dropbox.
Run: .venv/bin/python -m unittest tests.test_rekordbox_paths
"""
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import filefinder  # noqa: E402
import rekordbox  # noqa: E402


class Locations(unittest.TestCase):
    def test_only_file_paths(self):
        f = rekordbox._loc_to_path
        self.assertEqual(f("file://localhost/Users/dj/My%20Song.mp3"), "/Users/dj/My Song.mp3")
        self.assertEqual(f("file:///Volumes/USB/a.mp3"), "/Volumes/USB/a.mp3")
        for bad in ("file://http://example.com/a.mp3", "file://localhostconcat:/a|/b", "https://example.com/a.mp3", ""):
            self.assertIsNone(f(bad), bad)


def make_master(path, *songs):
    """An encrypted rekordbox library with empty tables, and these songs."""
    import pyrekordbox.masterdb.database as rbdb
    from pyrekordbox.masterdb import models
    from sqlalchemy.schema import CreateTable
    from sqlcipher3 import dbapi2 as cipher
    con = cipher.connect(str(path))
    con.execute(f"PRAGMA key='{rbdb.deobfuscate(rbdb.BLOB)}'")
    for table in models.Base.metadata.sorted_tables:
        con.execute(str(CreateTable(table)))
    needed = {c.name: 0 for c in models.DjmdContent.__table__.columns if not c.nullable}
    for song in songs:
        row = needed | {"created_at": "2026-01-01", "updated_at": "2026-01-01", "rb_local_deleted": 0} | song
        con.execute(f"INSERT INTO djmdContent ({','.join(row)}) VALUES ({','.join('?' * len(row))})", list(row.values()))
    con.commit()
    con.close()


class DropboxSongs(unittest.TestCase):
    def test_a_song_in_dropbox_is_on_disk_at_its_own_place(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        tmp = Path(folder.name).resolve()
        song = tmp / "Dropbox/rekordbox/contents/edit.mp3"
        song.parent.mkdir(parents=True)
        song.write_bytes(b"x" * 1000)
        make_master(tmp / "master.db",
                    {"ID": "1", "Title": "Edit", "FolderPath": "/contents/edit.mp3", "FileSize": 1000, "Length": 200,
                     "ServiceID": 2},
                    {"ID": "2", "Title": "Edit", "FolderPath": "/contents/edit.mp3", "FileSize": 1000, "Length": 200,
                     "ServiceID": 0})
        lib = rekordbox.LiveLibrary(tmp / "copy")
        lib.load(str(tmp / "master.db"))
        with mock.patch("pathlib.Path.home", return_value=tmp):
            filefinder.relocate(lib.tracks, filefinder.FileIndex())
        there, other = lib.by_id["1"], lib.by_id["2"]
        self.assertEqual((there["on_disk"], there.get("found_path")), (True, str(song)))
        self.assertEqual((other["on_disk"], other.get("found_path")), (False, None))

    def test_the_local_path_is_read_from_the_library(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        tmp = Path(folder.name).resolve()
        song = tmp / "edit.mp3"
        song.write_bytes(b"x" * 1000)
        make_master(tmp / "master.db", {"ID": "1", "Title": "Edit", "FolderPath": "/contents/edit.mp3", "FileSize": 1000,
                                        "Length": 200, "ServiceID": 2, "rb_LocalFolderPath": str(song)})
        lib = rekordbox.LiveLibrary(tmp / "copy")
        lib.load(str(tmp / "master.db"))
        with mock.patch("pathlib.Path.home", return_value=tmp):
            filefinder.relocate(lib.tracks, filefinder.FileIndex())
        self.assertEqual(lib.by_id["1"].get("found_path"), str(song))


class XmlLibrary(unittest.TestCase):
    def test_a_song_in_dropbox_is_found_there_before_a_search_by_name(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        tmp = Path(folder.name).resolve()
        index = filefinder.FileIndex()
        for place in ("Dropbox/rekordbox/contents", "Music/other"):
            (tmp / place).mkdir(parents=True)
            (tmp / place / "edit.mp3").write_bytes(b"x" * 1000)
            index.by_name.setdefault("edit.mp3", []).append(str(tmp / place / "edit.mp3"))
        (tmp / "l.xml").write_text('<DJ_PLAYLISTS><COLLECTION><TRACK TrackID="1" Name="Edit" Size="1000" TotalTime="200" '
                                   'Location="file://localhost/contents/edit.mp3"/></COLLECTION></DJ_PLAYLISTS>')
        lib = rekordbox.Library()
        lib.load(str(tmp / "l.xml"))
        for own, moved in ((tmp / "Dropbox/rekordbox/contents/edit.mp3", None), (tmp / "Music/other/edit.mp3", True)):
            with mock.patch("pathlib.Path.home", return_value=tmp):
                filefinder.relocate(lib.tracks, index)
            self.assertEqual((lib.tracks[0].get("found_path"), lib.tracks[0].get("moved")), (str(own), moved))
            (tmp / "Dropbox/rekordbox/contents/edit.mp3").unlink(missing_ok=True)


class Export(unittest.TestCase):
    def test_a_song_only_in_the_cloud_or_gone_counts_as_missing(self):
        with tempfile.TemporaryDirectory() as folder:
            tmp = Path(folder)
            tracks = []
            for name in ("here", "cloud", "gone"):
                path = tmp / f"{name}.mp3"
                path.write_bytes(b"x" * 1000)
                tracks.append({"title": name, "path": str(path), "size": 1000})
            os.remove(tmp / "gone.mp3")
            inode = (tmp / "cloud.mp3").stat().st_ino
            with mock.patch("filefinder.cloud_only", lambda info: info.st_ino == inode):
                self.assertEqual(rekordbox.export_set("Set", tracks, tmp / "out")["missing"], 2)

    def test_a_folder_with_the_songs_name_does_not_count_as_the_song(self):
        with tempfile.TemporaryDirectory() as folder:
            tmp = Path(folder)
            (tmp / "song.mp3").mkdir()
            track = {"title": "song", "path": str(tmp / "song.mp3"), "size": 1000}
            self.assertEqual(rekordbox.export_set("Set", [track], tmp / "out")["missing"], 1)


if __name__ == "__main__":
    unittest.main()
