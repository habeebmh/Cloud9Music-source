"""Sending a crate to Serato DJ: the crate, the library entries, the crate order, no duplicates, and Undo.

Run: .venv/bin/python -m unittest tests.test_serato
"""
import io
import json
import os
import struct
import sys
import tempfile
import unittest
import wave
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import serato  # noqa: E402


def song(path: Path) -> Path:
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1), w.setsampwidth(2), w.setframerate(44100)
        w.writeframes(b"\0\0" * 44100)
    return path


class SendCrate(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.main = self.tmp / "_Serato_"
        (self.main / "Subcrates").mkdir(parents=True)
        self.a, self.b = song(self.tmp / "a.wav"), song(self.tmp / "b.wav")
        known = serato._track(str(self.a), serato.library_for(str(self.a))[1], {"title": "A, already in Serato"})
        (self.main / "database V2").write_bytes(serato._rec("vrsn", serato._txt(serato.DB_HEADER)) + known)
        self.before = (self.main / "database V2").read_bytes()
        self.data = self.tmp / "appdata"
        patches = [mock.patch.object(serato, "MAIN", self.main), mock.patch.object(serato, "running", lambda: False),
                   mock.patch.object(serato, "LIBRARY4", self.tmp / "no Serato DJ 4")]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def test_crate_library_order_and_undo(self):
        songs = [{"path": str(self.a), "title": "A"}, {"path": str(self.b), "title": "B", "bpm": 128, "key": "Am"},
                 {"path": str(self.tmp / "gone.mp3"), "title": "Gone"}]
        rep = serato.send_crate("Coba Round 2", songs, self.data)
        self.assertEqual((rep["songs"], rep["added"], rep["missing"]), (2, 1, ["Gone"]))
        crate = (self.main / "Subcrates" / "Cloud9Music%%Coba Round 2.crate").read_bytes()
        self.assertEqual(serato.crate_tracks(crate), [serato.library_for(str(self.a))[1], serato.library_for(str(self.b))[1]])
        self.assertTrue((self.main / "Subcrates" / "Cloud9Music.crate").exists())
        lib = (self.main / "database V2").read_bytes()
        self.assertEqual(len(serato.library_paths(lib)), 2)                      # B added, A not doubled
        order = (self.main / "neworder.pref").read_bytes().decode("utf-16-be")
        self.assertIn("[crate]Cloud9Music%%Coba Round 2\n[end record]", order)

        self.assertEqual(serato.send_crate("Coba Round 2", songs, self.data)["added"], 0)   # again: nothing new
        self.assertEqual(len(serato.library_paths((self.main / "database V2").read_bytes())), 2)

        serato.undo(self.data)                                                  # undoes the second send
        serato.undo(self.data)                                                  # and the first
        self.assertEqual((self.main / "database V2").read_bytes(), self.before)
        self.assertFalse((self.main / "Subcrates" / "Cloud9Music%%Coba Round 2.crate").exists())
        self.assertFalse((self.main / "neworder.pref").exists())

    def test_refuses_while_serato_is_open(self):
        with mock.patch.object(serato, "running", lambda: True):
            with self.assertRaises(serato.SendError):
                serato.send_crate("x", [{"path": str(self.a)}], self.data)

    def test_names_that_would_break_a_file_name(self):
        self.assertEqual(serato.crate_name("Sets / 50% off: Peak?"), "Cloud9Music%%Sets - 50- off- Peak-")


class SendAnalysis(unittest.TestCase):
    def setUp(self):
        import mutagen
        from mutagen.id3 import GEOB
        import seratotags as st
        self.st = st
        self.tmp = Path(tempfile.mkdtemp())
        self.data = self.tmp / "appdata"
        self.data.mkdir()
        self.f = song(self.tmp / "song.wav")
        with wave.open(str(self.f), "wb") as w:            # 40 s, so cues fit
            w.setnchannels(1), w.setsampwidth(2), w.setframerate(44100)
            w.writeframes(b"\0\0" * 44100 * 40)
        m = mutagen.File(str(self.f))
        m.add_tags()
        yours = st.markers2([{"index": 0, "start": 1.0, "name": "Mine", "rgb": "#ff0000"}], lock=False)
        m.tags.add(GEOB(encoding=0, mime="application/octet-stream", filename="", desc="Serato Markers2", data=yours))
        m.save()
        self.yours = yours
        p = mock.patch.object(serato, "running", lambda: False)
        p.start()
        self.addCleanup(p.stop)

    def frames(self):
        import mutagen
        return {fr.desc: bytes(fr.data) for fr in mutagen.File(str(self.f)).tags.getall("GEOB")}

    def test_grid_and_cues_go_in_yours_stay_and_undo_restores(self):
        r = {"bpm": 120.0, "downbeat": 0.5, "sections": [{"start": 0.5, "end": 40, "bpm": 120.0, "beat": 1}],
             "duration": 40.0, "key": "Am", "cues_edited": True,
             "cues": [{"pad": "A", "start": 0.5, "name": "Start", "rgb": "#28e214"},
                      {"pad": "B", "start": 20.0, "name": "Drop", "rgb": "#e62828"},
                      {"pad": "C", "start": 24.0, "end": 28.0, "name": "Loop", "rgb": "#b432ff"}]}
        rep = serato.send_analysis([{"path": str(self.f), "result": r, "title": "song"}], self.data)
        self.assertEqual((rep["sent"], rep["hot_cues"], rep["kept_yours"]), (1, 2, 1))     # pad A is yours
        fr = self.frames()
        self.assertEqual(struct.unpack(">d", fr["Serato Tempo Map"][24:32])[0], 120.0)
        cues = {(n, d[1]): (struct.unpack(">I", d[2:6])[0], d) for n, d in self.st.read_markers2(fr["Serato Markers2"])
                if n in ("CUE", "LOOP")}
        self.assertEqual(cues[("CUE", 0)][0], 1000)                                      # yours, where it was
        self.assertIn(b"Mine", cues[("CUE", 0)][1])
        self.assertEqual(cues[("CUE", 1)][0], 20000)                                     # the app's drop
        self.assertEqual(cues[("LOOP", 2)][0], 24000)
        self.assertEqual(dict(self.st.read_markers2(fr["Serato Markers2"]))["BPMLOCK"], b"\x01")

        rep2 = serato.send_analysis([{"path": str(self.f), "result": r, "title": "song"}], self.data)
        self.assertEqual(rep2["kept_yours"], 1)          # second send: yours from the first send still stay
        self.assertIn(b"Mine", b"".join(d for n, d in self.st.read_markers2(self.frames()["Serato Markers2"])))

        serato.undo(self.data)
        serato.undo(self.data)
        fr = self.frames()
        self.assertEqual(fr.get("Serato Markers2"), self.yours)                          # back to just yours
        self.assertNotIn("Serato Tempo Map", fr)

    def test_a_skipped_file_does_not_count_cues_of_yours(self):
        r = {"bpm": 120.0, "downbeat": 0.5, "sections": [{"start": 0.5, "end": 40, "bpm": 120.0, "beat": 1}],
             "duration": 40.0, "cues_edited": True, "cues": [{"pad": "A", "start": 0.5, "name": "Start"}]}
        with mock.patch.object(self.st, "write", side_effect=ValueError("This file is locked")), \
                mock.patch.object(sys, "stderr", io.StringIO()):
            rep = serato.send_analysis([{"path": str(self.f), "result": r}], self.data)
        self.assertEqual((len(rep["skipped"]), rep["kept_yours"]), (1, 0))


class AnalysisKeepsAndSurvives(unittest.TestCase):
    def setUp(self):
        import mutagen
        from mutagen.id3 import GEOB
        import seratotags as st
        self.tmp = Path(tempfile.mkdtemp())
        self.data = self.tmp / "appdata"
        self.data.mkdir()
        self.a, self.b = song(self.tmp / "a.wav"), song(self.tmp / "b.wav")
        self.flip = b"\x00\x01\x00My flip\x00\x01\x00\x00\x00\x00"
        yours = st.wrap_markers2(st._entry("COLOR", b"\x00\x12\x34\x56") + st._entry("FLIP", self.flip)
                                 + st._entry("BPMLOCK", b"\x00"))
        for f in (self.a, self.b):
            m = mutagen.File(str(f))
            m.add_tags()
            m.tags.add(GEOB(encoding=0, mime="application/octet-stream", filename="", desc="Serato Markers2",
                            data=yours))
            m.save()
        self.before = {"Serato Markers2": yours}
        self.log = io.StringIO()
        for p in (mock.patch.object(serato, "running", lambda: False), mock.patch.object(sys, "stderr", self.log)):
            p.start()
            self.addCleanup(p.stop)

    def send(self, *files):
        r = {"bpm": 120.0, "downbeat": 0.0, "sections": [{"start": 0.0, "end": 1.0, "bpm": 120.0, "beat": 1}],
             "duration": 1.0, "key": "Am", "cues_edited": True,
             "cues": [{"pad": "A", "start": 0.5, "name": "Start", "rgb": "#28e214"}]}
        return serato.send_analysis([{"path": str(f), "result": r, "title": f.stem} for f in files], self.data)

    def frames(self, f):
        import mutagen
        return serato._frames_of(mutagen.File(str(f)).tags)

    def test_track_colour_and_flip_survive(self):
        import seratotags as st
        for _ in range(2):
            self.send(self.a)
            found = st.read_markers2(self.frames(self.a)["Serato Markers2"])
            entries = dict(found)
            self.assertEqual(entries["COLOR"], b"\x00\x12\x34\x56")
            self.assertEqual(entries["FLIP"], self.flip)
            self.assertEqual(entries["BPMLOCK"], b"\x01")
            self.assertEqual([n for n, _ in found], ["COLOR", "CUE", "BPMLOCK", "FLIP"])

    def test_a_file_that_cannot_be_tagged_is_skipped(self):
        import seratotags as st
        real = st.write

        def write(path, fr):
            if path == str(self.a):
                raise ValueError("This file is locked")
            real(path, fr)

        with mock.patch.object(st, "write", write):
            rep = self.send(self.a, self.b)
        self.assertEqual((rep["sent"], len(rep["skipped"])), (1, 1))
        self.assertEqual(rep["skipped"][0], {"title": "a", "why": "This file is locked"})
        self.assertEqual(rep["hot_cues"], 1)
        self.assertIn("This file is locked", self.log.getvalue())
        manifest = json.loads((Path(rep["backup"]) / "manifest.json").read_text())
        self.assertEqual(list(manifest["tags"]), [str(self.b)])

    def test_nothing_written_leaves_nothing_to_undo(self):
        import seratotags as st
        with mock.patch.object(st, "write", side_effect=ValueError("This file is locked")):
            rep = self.send(self.a)
        self.assertEqual(rep["sent"], 0)
        self.assertFalse(Path(rep["backup"]).exists())

    def test_undo_after_a_partly_failed_write_restores_that_file(self):
        import analysis
        with mock.patch.object(analysis, "write_tags", side_effect=ValueError("No room left")):
            rep = self.send(self.a)
        self.assertEqual((rep["sent"], len(rep["skipped"])), (0, 1))
        self.assertNotEqual(self.frames(self.a), self.before)
        serato.undo(self.data)
        self.assertEqual(self.frames(self.a), self.before)

    def test_cues_left_by_a_partly_failed_write_are_not_taken_for_yours(self):
        import analysis
        with mock.patch.object(analysis, "write_tags", side_effect=ValueError("No room left")):
            self.send(self.a)
        self.assertEqual(self.send(self.a)["kept_yours"], 0)

    def test_a_song_listed_twice_keeps_its_undo_when_a_second_write_would_fail(self):
        import seratotags as st
        real, calls = st.write, []

        def write(path, fr):
            calls.append(path)
            if len(calls) > 1:
                raise ValueError("This file is locked")
            real(path, fr)

        with mock.patch.object(st, "write", write):
            rep = self.send(self.a, self.a)
        self.assertEqual((rep["sent"], rep["skipped"], rep["hot_cues"], len(calls)), (1, [], 1, 1))
        serato.undo(self.data)
        self.assertEqual(self.frames(self.a), self.before)

    def test_undo_after_a_song_listed_twice_gives_the_original_bytes(self):
        rep = self.send(self.a, self.a)
        self.assertEqual((rep["sent"], rep["skipped"]), (1, []))
        serato.undo(self.data)
        self.assertEqual(self.frames(self.a), self.before)

    def test_undo_restores_the_rest_when_one_file_fails_and_finishes_on_retry(self):
        rep = self.send(self.a, self.b)
        bdir, sent_f = Path(rep["backup"]), self.data / "sent-serato.json"
        self.a.chmod(0)
        self.addCleanup(self.a.chmod, 0o644)
        with self.assertRaises(serato.SendError) as caught:
            serato.undo(self.data)
        for part in ("restored 1 of 2", "a.wav", "writable", "connect", "Undo again"):
            self.assertIn(part, str(caught.exception))
        self.assertEqual(self.frames(self.b), self.before)
        self.assertEqual(list(json.loads((bdir / "manifest.json").read_text())["tags"]), [str(self.a)])
        self.assertEqual(list(json.loads(sent_f.read_text())), [str(self.a)])

        self.a.chmod(0o644)
        serato.undo(self.data)
        self.assertEqual(self.frames(self.a), self.before)
        self.assertEqual(json.loads(sent_f.read_text()), {})
        self.assertFalse(bdir.exists())

    def test_undo_leaves_a_song_that_is_only_in_the_cloud_and_finishes_later(self):
        rep = self.send(self.a, self.b)
        sent, inode = self.a.read_bytes(), self.a.stat().st_ino
        with mock.patch("filefinder.cloud_only", lambda info: info.st_ino == inode), \
                self.assertRaises(serato.SendError) as caught:
            serato.undo(self.data)
        for part in ("restored 1 of 2", "only in the cloud", "a.wav", "ownload", "Undo again"):
            self.assertIn(part, str(caught.exception))
        self.assertEqual((self.a.read_bytes(), self.frames(self.b)), (sent, self.before))
        self.assertEqual(list(json.loads((Path(rep["backup"]) / "manifest.json").read_text())["tags"]), [str(self.a)])
        serato.undo(self.data)
        self.assertEqual(self.frames(self.a), self.before)
        self.assertFalse(Path(rep["backup"]).exists())

    def test_undo_skips_a_deleted_song_and_older_sends_can_still_be_undone(self):
        self.send(self.b)
        after_first = self.frames(self.b)
        rep = self.send(self.a, self.b)
        self.a.unlink()
        serato.undo(self.data)
        self.assertEqual(self.frames(self.b), after_first)
        self.assertFalse(Path(rep["backup"]).exists())
        serato.undo(self.data)
        self.assertEqual(self.frames(self.b), self.before)

    def test_undo_keeps_the_backup_for_a_song_on_a_drive_that_is_not_connected(self):
        rep = self.send(self.a, self.b)
        away = self.a.rename(self.tmp / "away.wav")
        self.b.unlink()
        with mock.patch.object(serato, "_drive_away", lambda path: path == str(self.a)):
            with self.assertRaises(serato.SendError) as caught:
                serato.undo(self.data)
        self.assertIn("restored 0 of 1", str(caught.exception))
        manifest = json.loads((Path(rep["backup"]) / "manifest.json").read_text())
        self.assertEqual(list(manifest["tags"]), [str(self.a)])
        away.rename(self.a)
        serato.undo(self.data)
        self.assertEqual(self.frames(self.a), self.before)
        self.assertFalse(Path(rep["backup"]).exists())

    def test_undo_keeps_the_backup_for_a_link_to_a_drive_that_is_not_connected(self):
        rep = self.send(self.a)
        self.a.unlink()
        self.a.symlink_to(f"/Volumes/{self.tmp.name} not connected/a.wav")
        with self.assertRaisesRegex(serato.SendError, "restored 0 of 1.*connect"):
            serato.undo(self.data)
        manifest = json.loads((Path(rep["backup"]) / "manifest.json").read_text())
        self.assertEqual(list(manifest["tags"]), [str(self.a)])

    def test_undo_gives_a_damaged_file_its_own_advice_and_a_way_past_it(self):
        self.send(self.a)
        self.send(self.a, self.b)
        self.b.write_bytes(b"garbage" * 50)
        with self.assertRaises(serato.SendError) as caught:
            serato.undo(self.data)
        self.assertRegex(str(caught.exception), "restored 1 of 2.*damaged: b.wav.*good copy.*delete.*Undo again")
        self.assertNotIn("writable", str(caught.exception))
        self.b.unlink()
        serato.undo(self.data)
        serato.undo(self.data)
        self.assertEqual(self.frames(self.a), self.before)

    def test_undo_tells_a_locked_file_from_a_damaged_one(self):
        self.send(self.a, self.b)
        self.b.write_bytes(b"garbage" * 50)
        self.a.chmod(0)
        self.addCleanup(self.a.chmod, 0o644)
        with self.assertRaisesRegex(serato.SendError, r"restore: a\.wav\. Make .*damaged: b\.wav\. Put"):
            serato.undo(self.data)

    def put(self, f, markers=None, genre=None):
        """What another program writes into a song: a whole Serato Markers2 frame, or a genre."""
        import analysis
        import seratotags as st
        if markers is not None:
            st.write(str(f), {"Serato Markers2": markers})
        if genre is not None:
            analysis.write_tags(str(f), None, None, genre)

    def with_a_cue(self, f):
        import seratotags as st
        entries = st.read_markers2(self.frames(f)["Serato Markers2"]) + [("CUE", b"\0\5\0\0\1\0\0\1\2\3\0\0Mine\0")]
        return st.wrap_markers2(b"".join(st._entry(n, d) for n, d in entries))

    def test_undo_leaves_a_song_changed_after_the_send_and_puts_back_the_rest(self):
        for older in (False, True):
            with self.subTest(older=older):
                rep = self.send(self.a, self.b)
                manifest = Path(rep["backup"]) / "manifest.json"
                if older:
                    self.forget_what_was_written(manifest)
                sent = self.frames(self.a)["Serato Markers2"]
                mine = self.with_a_cue(self.a)
                self.put(self.a, mine)
                with self.assertRaisesRegex(serato.SendError, "1 of 2 files.*changed after.*: a.wav.*Undo again"):
                    serato.undo(self.data)
                self.assertEqual(self.frames(self.a)["Serato Markers2"], mine)
                self.assertEqual(self.frames(self.b), self.before)
                self.assertEqual(list(json.loads(manifest.read_text())["tags"]), [str(self.a)])
                self.put(self.a, sent)
                serato.undo(self.data)
                self.assertEqual((self.frames(self.a), manifest.parent.exists()), (self.before, False))

    @staticmethod
    def forget_what_was_written(manifest):
        saved = json.loads(manifest.read_text())
        for entry in saved["tags"].values():
            entry.pop("wrote", None)
        manifest.write_text(json.dumps(saved))

    def test_undo_of_a_record_with_nothing_to_compare_works_as_before(self):
        rep = self.send(self.a)
        self.forget_what_was_written(Path(rep["backup"]) / "manifest.json")
        (self.data / "sent-serato.json").unlink()
        serato.undo(self.data)
        self.assertEqual(self.frames(self.a), self.before)

    def test_undo_never_drops_a_genre_added_after_the_send(self):
        import mutagen
        self.send(self.a)
        self.put(self.a, genre="House")
        with self.assertRaisesRegex(serato.SendError, "changed after"):
            serato.undo(self.data)
        self.assertEqual(list(mutagen.File(str(self.a)).tags["TCON"].text), ["House"])

    def test_undo_counts_a_song_that_already_went_back(self):
        rep = self.send(self.a)
        manifest = (Path(rep["backup"]) / "manifest.json").read_text()
        serato.undo(self.data)
        Path(rep["backup"]).mkdir()
        (Path(rep["backup"]) / "manifest.json").write_text(manifest)
        serato.undo(self.data)
        self.assertFalse(Path(rep["backup"]).exists())

    def test_a_changed_song_never_blocks_undo_of_the_send_before(self):
        self.send(self.b)
        rep = self.send(self.a)
        self.put(self.a, self.with_a_cue(self.a))
        with self.assertRaisesRegex(serato.SendError, "changed after.*goes on to the send before"):
            serato.undo(self.data)
        self.assertNotEqual(self.frames(self.b), self.before)
        self.assertEqual(serato.undo(self.data)["kind"], "analysis")
        self.assertEqual(self.frames(self.b), self.before)
        with self.assertRaisesRegex(serato.SendError, "changed after"):
            serato.undo(self.data)
        self.assertTrue(Path(rep["backup"]).exists())

    def test_undo_names_a_full_disk_and_stays_available(self):
        import errno
        import mutagen
        from mutagen.wave import WAVE
        self.send(self.a, self.b)
        full = mutagen.MutagenError(OSError(errno.ENOSPC, "No space left on device"))
        with mock.patch.object(WAVE, "save", side_effect=full), \
                self.assertRaisesRegex(serato.SendError, "disk is full. Free some space.*Undo again") as caught:
            serato.undo(self.data)
        self.assertNotIn("writable", str(caught.exception))
        serato.undo(self.data)
        self.assertEqual((self.frames(self.a), self.frames(self.b)), (self.before, self.before))

    def test_a_full_drive_is_named_by_the_songs_own_path(self):
        import errno
        import mutagen
        import seratotags as st
        full = mutagen.MutagenError(OSError(errno.ENOSPC, "No space left on device"))
        drive = os.path.realpath(self.a.parent)
        real = os.path.ismount
        with mock.patch.object(st, "write", side_effect=full), \
                mock.patch("os.path.ismount", lambda p: os.path.realpath(p) == drive or real(p)):
            why = self.send(self.a)["skipped"][0]["why"]
        self.assertRegex(why, f"^The disk “{self.a.parent.name}” is full")

    def test_a_full_disk_is_named(self):
        import errno
        import seratotags as st
        full = OSError(errno.ENOSPC, "No space left on device")
        with mock.patch.object(st, "write", side_effect=full):
            self.assertRegex(self.send(self.a)["skipped"][0]["why"], "disk is full. Free some space")
        with mock.patch.object(serato, "_atomic", side_effect=full), \
                self.assertRaisesRegex(serato.SendError, "disk is full. Free some space on it, then try again"):
            self.send(self.a)

    def test_a_full_data_folder_on_another_disk_is_named(self):
        import errno
        real, ismount, data = open, os.path.ismount, os.path.realpath(self.data)

        class Full:
            def __init__(self, handle):
                self.handle = handle

            def __enter__(self):
                return self

            def __exit__(self, *_):
                self.handle.close()

            def write(self, _):
                raise OSError(errno.ENOSPC, "No space left on device")

        def on_a_full_disk(file, mode="r", *args, **kwargs):
            handle = real(file, mode, *args, **kwargs)
            full = "w" in mode and os.path.realpath(file).startswith(data)
            return Full(handle) if full else handle

        with mock.patch("io.open", on_a_full_disk), \
                mock.patch("os.path.ismount", lambda p: os.path.realpath(p) == data or ismount(p)), \
                self.assertRaisesRegex(serato.SendError, f"^The disk “{os.path.basename(data)}” is full"):
            self.send(self.a)

    def test_a_drive_is_away_only_when_its_volume_folder_is_missing(self):
        with mock.patch.object(serato.os.path, "isdir", lambda p: p == "/Volumes/Here"):
            self.assertTrue(serato._drive_away("/Volumes/Gone/Music/a.wav"))
            self.assertFalse(serato._drive_away("/Volumes/Here/Music/a.wav"))
            self.assertFalse(serato._drive_away("/Users/dj/Music/a.wav"))


if __name__ == "__main__":
    unittest.main()
