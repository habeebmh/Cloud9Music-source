"""Song locations from a rekordbox XML export become plain file paths, never something ffmpeg would open as a URL.
A song that rekordbox's database keeps in Dropbox is found in Dropbox.
Run: .venv/bin/python -m unittest tests.test_rekordbox_paths
"""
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


if __name__ == "__main__":
    unittest.main()
