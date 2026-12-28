"""Where a rekordbox song's file is: its own place first, Dropbox included, then a search by name.
Run: .venv/bin/python -m unittest tests.test_filefinder
"""
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import filefinder  # noqa: E402

SONG = "/contents_123/artist/edit.mp3"


class Places(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.tmp = Path(folder.name).resolve()
        (self.tmp / "Dropbox").mkdir()
        self.patch("pathlib.Path.home", return_value=self.tmp)
        self.index = filefinder.FileIndex()

    def patch(self, target, *args, **kwargs):
        patcher = mock.patch(target, *args, **kwargs)
        self.addCleanup(patcher.stop)
        return patcher.start()

    def file(self, relative, size=1000):
        path = self.tmp / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"x" * size)
        self.index.by_name.setdefault(path.name, []).append(str(path))
        return str(path)

    def in_cloud(self, *paths):
        inodes = {os.stat(p).st_ino for p in paths}
        self.patch("filefinder.cloud_only", lambda info: info.st_ino in inodes)
        self.patch("builtins.open", side_effect=AssertionError("opened a file"))

    def find(self, path=SONG, size=1000, service=2):
        self.track = {"path": path, "size": size, "service": service}
        self.counts = filefinder.relocate([self.track], self.index)
        return self.track.get("found_path") if self.track["on_disk"] else None


class OwnPlace(Places):
    def test_a_dropbox_song_is_found_at_its_own_place_not_at_a_same_named_file(self):
        self.file("Music/artist/edit.mp3", 1000)
        for folder in ("Dropbox", "Dropbox/rekordbox"):
            with self.subTest(folder):
                own = self.file(folder + SONG, 1300)
                self.assertEqual(self.find(), own)
                self.assertNotIn("moved", self.track)
                self.assertEqual((self.counts["relocated"], self.counts["to_find"]), (0, 0))
                os.remove(own)

    def test_the_recorded_path_is_kept(self):
        self.file("Dropbox" + SONG)
        self.find()
        self.assertEqual(self.track["path"], SONG)

    def test_only_a_dropbox_song_is_looked_for_in_dropbox(self):
        self.file("Dropbox" + SONG)
        self.index.by_name.clear()
        self.assertIsNone(self.find(service=0))
        self.assertIsNone(self.find(service=None))

    def test_an_absolute_path_that_exists_wins(self):
        real = self.file("Music/edit.mp3")
        self.file("Dropbox" + real)
        self.find(real)
        self.assertTrue(self.track["on_disk"])
        self.assertNotIn("found_path", self.track)

    def test_a_song_that_really_moved_is_found_by_name(self):
        new = self.file("Dropbox/sorted/edit.mp3")
        self.assertEqual(self.find(), new)
        self.assertTrue(self.track["moved"])
        self.assertEqual((self.counts["relocated"], self.counts["to_find"]), (1, 1))

    def test_a_path_cannot_climb_out_of_dropbox(self):
        self.file("Music/edit.mp3")
        self.index.by_name.clear()
        self.assertIsNone(self.find("/../Music/edit.mp3"))


class TwoCopies(Places):
    def test_the_size_rekordbox_recorded_decides(self):
        plain, managed = self.file("Dropbox" + SONG, 1000), self.file("Dropbox/rekordbox" + SONG, 700)
        self.assertEqual(self.find(size=1000), plain)
        self.assertEqual(self.find(size=700), managed)

    def test_the_same_size_in_one_dropbox_picks_the_rekordbox_folder(self):
        self.file("Dropbox" + SONG)
        managed = self.file("Dropbox/rekordbox" + SONG)
        self.assertEqual(self.find(), managed)

    def test_two_that_cannot_be_told_apart_are_not_guessed_at(self):
        self.file("Dropbox" + SONG, 600_000)
        self.file("Dropbox/rekordbox" + SONG, 700_000)
        self.assertIsNone(self.find(size=1_000_000))
        self.assertNotIn("found_path", self.track)
        self.assertEqual(self.counts["to_find"], 0)


class CutOff(Places):
    def test_a_far_smaller_file_at_its_own_place_is_flagged_and_no_other_is_used(self):
        self.file("Music/artist/edit.mp3", 1000)
        for size in (400, 0):
            with self.subTest(size):
                own = self.file("Dropbox" + SONG, size)
                self.assertIsNone(self.find())
                self.assertEqual((self.track["found_path"], self.track["incomplete"]), (own, True))
                self.assertEqual((self.counts["incomplete"], self.counts["to_find"]), (1, 0))

    def test_a_whole_copy_at_the_other_dropbox_place_is_used(self):
        self.file("Dropbox/rekordbox" + SONG, 400)
        whole = self.file("Dropbox" + SONG, 1000)
        self.assertEqual(self.find(), whole)


class InTheCloud(Places):
    def check(self, own):
        self.assertTrue(self.track["cloud_only"])
        self.assertFalse(self.track["on_disk"])
        self.assertEqual(self.track.get("found_path") or self.track["path"], own)
        self.assertEqual((self.counts["cloud_only"], self.counts["on_disk"], self.counts["to_find"]), (1, 0, 0))

    def test_a_cloud_only_dropbox_song_is_recognised_and_never_opened(self):
        own = self.file("Dropbox" + SONG)
        self.in_cloud(own)
        self.find()
        self.check(own)

    def test_so_is_one_with_an_absolute_path(self):
        own = self.file("Music/edit.mp3")
        self.in_cloud(own)
        self.find(own, service=0)
        self.check(own)

    def test_a_downloaded_copy_of_the_same_size_comes_first(self):
        here = self.file("Dropbox" + SONG)
        self.in_cloud(self.file("Dropbox/rekordbox" + SONG))
        self.assertEqual(self.find(), here)

    def test_only_a_file_on_this_mac_is_usable(self):
        path = self.file("Music/edit.mp3")
        self.assertTrue(filefinder.usable(path))
        for bad in (str(self.tmp), str(self.tmp / "gone.mp3"), "", None):
            self.assertFalse(filefinder.usable(bad), bad)
        self.in_cloud(path)
        self.assertFalse(filefinder.usable(path))


if __name__ == "__main__":
    unittest.main()
