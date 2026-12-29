"""A send to rekordbox that fails after the library was saved puts everything back, or leaves Undo able to.

Needs no real library: rekordbox's database is a stand-in that overwrites a file when committed."""
import contextlib
import errno
import io
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pyrekordbox.masterdb.database as rbdb  # noqa: E402
from pyrekordbox.masterdb import models  # noqa: E402

import rbsend  # noqa: E402

REPLACE = Path.replace


def _full_disk(*suffixes):
    def replace(self, target):
        if Path(target).suffix in suffixes:
            raise OSError(errno.ENOSPC, "No space left on device")
        return REPLACE(self, target)
    return mock.patch.object(Path, "replace", replace)


class _Query:
    def __init__(self, rows):
        self.rows = rows

    def filter_by(self, **_):
        return self

    def filter(self, *_):
        return self

    def first(self):
        return self.rows[0] if self.rows else None

    def all(self):
        return self.rows

    def __iter__(self):
        return iter(self.rows)


class _FakeDatabase:
    def __init__(self, path, content):
        self.path, self.content = Path(path), content
        self.session = mock.Mock()
        self.engine = mock.Mock()

    def query(self, model):
        return _Query([self.content] if model is models.DjmdContent else [])

    def generate_unused_id(self, model):
        return 1

    def add(self, row):
        pass

    def delete(self, row):
        pass

    def commit(self):
        self.path.write_bytes(b"library after the send")

    def close(self):
        pass


class _FullStream(io.StringIO):
    def write(self, _):
        raise OSError(errno.ENOSPC, "No space left on device")


class Recovery(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.data = self.dir / "data"
        self.data.mkdir()
        self.db = self.dir / "master.db"
        self.db.write_bytes(b"library before the send")
        self.db_before = self.db.read_bytes()
        self.sent = self.data / "sent-hotcues.json"
        self.sent.write_text(json.dumps({"99": {}}))
        self.sent_before = self.sent.read_bytes()
        anlz = self.dir / "share" / "anlz"
        anlz.mkdir(parents=True)
        self.dat, self.ext = anlz / "ANLZ0000.DAT", anlz / "ANLZ0000.EXT"
        header = b"PMAI" + bytes(24)
        header = header[:4] + (28).to_bytes(4, "big") + header[8:]
        self.dat.write_bytes(rbsend.write_anlz(header, [["PQTZ", rbsend.build_pqtz(None, [(1, 9000, 0)])]]))
        self.ext.write_bytes(rbsend.write_anlz(header, [["PSSI", rbsend.build_pssi([(1, 1)], 8)]]))
        self.dat_before, self.ext_before = self.dat.read_bytes(), self.ext.read_bytes()
        content = SimpleNamespace(ID="1", rb_local_deleted=0, AnalysisDataPath="/anlz/ANLZ0000.DAT", BPM=0,
                                  KeyID=None, AnalysisUpdated="0", CueUpdated="0", UUID="c", Title="t", ArtistID="a",
                                  FolderPath="/nowhere/t.mp3", FileSize=1, ServiceID=0, rb_LocalFolderPath=None, OrgFolderPath=None)
        database = mock.patch.object(rbdb, "MasterDatabase", lambda path, db_dir: _FakeDatabase(path, content))
        database.start()
        self.addCleanup(database.stop)
        running = mock.patch.object(rbsend, "rekordbox_running", return_value=False)
        self.running = running.start()
        self.addCleanup(running.stop)

    def send(self, stderr=None):
        result = {"bpm": 120.0, "duration": 30.0, "sections": [{"start": 0.1, "beat": 1, "bpm": 120.0}],
                  "phrases": [{"start": 0.1, "kind": "Intro"}], "cues_edited": True,
                  "cues": [{"pad": "A", "start": 1.0}]}
        with contextlib.redirect_stderr(stderr or io.StringIO()):
            return rbsend.send([{"path": "/nowhere/t.mp3", "title": "t", "rb_id": "1", "result": result}],
                               str(self.db), self.data, "batch")

    def assert_as_before(self):
        self.assertEqual(self.db.read_bytes(), self.db_before)
        self.assertEqual(self.dat.read_bytes(), self.dat_before)
        self.assertEqual(self.ext.read_bytes(), self.ext_before)
        self.assertEqual(self.sent.read_bytes(), self.sent_before)
        self.assertEqual(list(self.dir.rglob("*.c9tmp")), [])

    def test_failed_analysis_write_puts_everything_back(self):
        with _full_disk(".DAT", ".EXT"), self.assertRaises(rbsend.SendError) as e:
            self.send()
        self.assert_as_before()
        self.assertIn("Your library is as it was", str(e.exception))
        self.assertEqual(rbsend.list_backups(self.data), [])

    def test_a_write_that_fails_halfway_puts_the_written_files_back(self):
        with _full_disk(".EXT"), self.assertRaises(rbsend.SendError):
            self.send()
        self.assert_as_before()

    def test_when_putting_back_fails_too_undo_still_lists_the_backup(self):
        with _full_disk(".DAT", ".EXT"), \
                mock.patch.object(rbsend, "_restore", side_effect=OSError(errno.ENOSPC, "No space left on device")), \
                self.assertRaises(rbsend.SendError) as e:
            self.send()
        self.assertEqual(len(rbsend.list_backups(self.data)), 1)
        self.assertIn("Use Undo", str(e.exception))
        rbsend.undo(self.data)
        self.assert_as_before()

    def test_undo_after_a_send_that_worked_puts_everything_back(self):
        self.assertEqual(self.send()["sent"], 1)
        self.assertNotEqual(self.dat.read_bytes(), self.dat_before)
        self.assertNotEqual(self.sent.read_bytes(), self.sent_before)
        self.assertEqual(rbsend.undo(self.data)["restored"], 1)
        self.assert_as_before()

    def test_a_log_that_cannot_be_written_does_not_stop_the_putting_back(self):
        with _full_disk(".EXT"), self.assertRaises(rbsend.SendError) as e:
            self.send(stderr=_FullStream())
        self.assert_as_before()
        self.assertIn("Your library is as it was", str(e.exception))

    def test_rekordbox_opened_before_the_putting_back_leaves_it_to_undo(self):
        def replace(path, target):
            self.running.return_value = True
            raise OSError(errno.ENOSPC, "No space left on device")

        with mock.patch.object(Path, "replace", replace), self.assertRaises(rbsend.SendError) as e:
            self.send()
        self.assertEqual(str(e.exception), "Couldn't finish writing to rekordbox, and some changes are still there. "
                                           "Quit rekordbox, then use Undo.")
        self.assertEqual(self.db.read_bytes(), b"library after the send")
        self.assertEqual(list(self.dir.rglob("*.c9tmp")), [])
        self.assertEqual(len(rbsend.list_backups(self.data)), 1)
        self.running.return_value = False
        rbsend.undo(self.data)
        self.assert_as_before()

    def test_a_backup_only_partly_deleted_is_not_offered_to_undo(self):
        self.send()
        rmtree = shutil.rmtree

        def interrupted(d, **_):
            rmtree(Path(d) / "files")
            raise KeyboardInterrupt

        with mock.patch.object(shutil, "rmtree", interrupted), self.assertRaises(KeyboardInterrupt):
            rbsend.undo(self.data)
        self.assertEqual(rbsend.list_backups(self.data), [])

    def test_an_undo_that_fails_keeps_the_backup_for_another_go(self):
        self.send()
        full = OSError(errno.ENOSPC, "No space left on device")
        with mock.patch.object(shutil, "copy2", side_effect=full), \
                contextlib.redirect_stderr(io.StringIO()), self.assertRaises(rbsend.SendError) as e:
            rbsend.undo(self.data)
        self.assertEqual(str(e.exception), f"Couldn't undo everything: {full}. Your backup is still here, "
                                           "so try Undo again once that's fixed.")
        rbsend.undo(self.data)
        self.assert_as_before()


if __name__ == "__main__":
    unittest.main()
