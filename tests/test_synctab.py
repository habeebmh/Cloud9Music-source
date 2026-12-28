"""synctab.py: the Sync tab's routes, its one job at a time, and quitting while it writes.

Run: .venv/bin/python -m unittest tests.test_synctab
"""
import contextlib
import io
import json
import os
import sys
import sqlite3
import tempfile
import threading
import time
import unicodedata
import unittest
import uuid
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
import faults  # noqa: E402
import synctab  # noqa: E402
from gridjobs import GridStore  # noqa: E402
from libsync.engine import Engine  # noqa: E402
from libsync.safety import CratesChanged, OperationCancelled, SyncError, keepable  # noqa: E402
from libsync.tags import write_tags  # noqa: E402
from tests.libsync_helpers import SyncCase, make_wav  # noqa: E402
from tests.test_libsync_recovery import RecoveryCase  # noqa: E402

BUSY = "Wait for the current sync to finish."


class Routes(SyncCase):
    """The app's own routes, with an engine and libraries that live in this test's folder."""
    def setUp(self):
        super().setUp()
        self.web = app.app.test_client()
        self.eng = self.engine()
        patcher = mock.patch.dict(synctab.CTX, {
            "engine": self.eng, "job": None, "ended": {}, "past": ({}, []), "picked": set(),
            "exports": self.tmp / "exports",
            "rekordbox_db": lambda: str(self.master)})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.patch("synctab.default_path", return_value=self.root)
        self.patch("synctab.running_dj_apps", return_value=[])

    def post(self, route, body=None, **kwargs):
        return self.web.post(f"/api/sync/{route}", json=body or {}, **kwargs)

    def look(self):
        response = self.web.get("/api/sync/state")
        self.assertEqual(response.status_code, 200)
        return response.get_json()

    def finish(self, response=None):
        """Wait for the running job and return how state shows it."""
        if response is not None:
            self.assertEqual((response.status_code, response.get_json()), (200, {"started": True}))
        self.assertTrue(synctab.CTX["job"]["done"].wait(20))
        return self.look()["job"]

    def result(self, job):
        response = self.web.get(f"/api/sync/result?id={job['id']}")
        self.assertEqual(response.status_code, 200)
        return response.get_json()

    def stop(self):
        return self.post("stop", {"id": self.look()["job"]["id"]}).get_json()

    def refused(self, response, code, text=None):
        self.assertEqual(response.status_code, code)
        error = response.get_json()["error"]
        self.assertIn(text or "", error)
        self.assertTrue(error)

    def fake(self, name, *args, **kwargs):
        patcher = mock.patch.object(self.eng, name, *args, **kwargs)
        self.addCleanup(patcher.stop)
        return patcher.start()

    def hold(self, name, result=None):
        """The engine method `name` runs until the returned event is set."""
        started, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)

        def work(*_args, **_kwargs):
            started.set()
            release.wait(20)
            return result if result is not None else []
        self.fake(name, side_effect=work)
        self.started = started
        return release

    def saved(self, name, data=None):
        """An engine id with one saved file."""
        ident = str(uuid.uuid4())
        folder = self.eng.state_dir / "jobs" / ident
        folder.mkdir()
        (folder / name).write_text(json.dumps(data or {}))
        return ident

    def cut_off(self, status="applying"):
        return self.saved("journal.json", {"status": status, "source": "rekordbox", "playlists": 3,
                                           "settings": {"serato": str(self.root)}})

    def choose(self, path):
        with mock.patch("mediain.chooser", return_value=SimpleNamespace(returncode=0, stdout=f"{path}\n")):
            return self.post("choose-file")


REVIEW = {"source": "rekordbox", "target": "serato", "selected": ["p"], "tags": True}


class OneJob(Routes):
    def test_a_second_job_is_refused_while_one_runs(self):
        release = self.hold("catalog")
        self.post("catalog", {"source": "rekordbox"})
        self.started.wait(5)
        review, journal = self.saved("preview.json"), self.cut_off()
        for route, body in (("catalog", {"source": "serato"}), ("preview", REVIEW),
                            ("apply", {"id": review, "tags": True}), ("undo", {"id": journal}),
                            ("export", {"id": review}),
                            ("export", {"source": "rekordbox", "selected": ["p"], "target": "m3u"})):
            self.refused(self.post(route, body), 409, BUSY)
        release.set()
        self.assertEqual(self.finish()["status"], "done")
        self.assertEqual(self.finish(self.post("catalog", {"source": "rekordbox"}))["status"], "done")

    def test_state_answers_while_a_job_holds_the_engine(self):
        release = self.hold("preview", {"status": "cancelled"})
        self.eng.lock.acquire()
        self.addCleanup(self.eng.lock.release)
        self.post("preview", REVIEW)
        self.started.wait(5)
        self.assertEqual(self.look()["job"]["message"], "Reading your libraries…")
        self.eng.status = {"status": "scanning", "message": "Checking songs: 100 / 200"}
        job = self.look()["job"]
        self.assertEqual((job["status"], job["message"], job["ready"]), ("running", "Checking songs: 100 / 200", False))
        self.refused(self.web.get(f"/api/sync/result?id={job['id']}"), 409)
        release.set()
        self.finish()

    def test_a_message_from_the_last_job_is_not_shown_for_the_next(self):
        self.eng.status = {"status": "complete", "message": "Synced. Open Serato DJ to see it."}
        release = self.hold("catalog")
        self.post("catalog", {"source": "serato"})
        self.assertEqual(self.look()["job"]["message"], "Reading your Serato DJ library…")
        release.set()
        self.assertEqual(self.finish()["message"], "")

    def test_stop(self):
        self.assertEqual(self.post("stop", {"id": None}).get_json(), {"stopping": False})
        started = threading.Event()

        def until_stopped(*_args, **_kwargs):
            started.set()
            self.assertTrue(self.eng.stop_requested.wait(10))
            raise OperationCancelled("Stopped by you.")
        self.fake("catalog", side_effect=until_stopped)
        self.post("catalog", {"source": "rekordbox"})
        started.wait(5)
        self.assertEqual(self.stop(), {"stopping": True})
        job = self.finish()
        self.assertEqual((job["status"], job["message"], job["error"]),
                         ("cancelled", "Stopped. Nothing was changed.", None))

    def test_a_stop_for_another_job_stops_nothing(self):
        release = self.hold("catalog")
        self.post("catalog", {"source": "rekordbox"})
        self.started.wait(5)
        for body in ({"id": "some-other-job"}, {"id": None}, {}):
            self.assertEqual(self.post("stop", body).get_json(), {"stopping": False})
        self.assertFalse(self.look()["job"]["stopping"] or self.eng.stop_requested.is_set())
        release.set()
        self.assertEqual(self.finish()["status"], "done")

    def test_a_stop_the_engine_clears_as_it_starts_still_counts(self):
        started, asked = threading.Event(), threading.Event()

        def starts_late(*_args, **_kwargs):
            started.set()
            asked.wait(5)
            self.eng.stop_requested.clear()
            if self.eng.stop_requested.wait(5):
                raise OperationCancelled("Stopped by you.")
            return []
        self.fake("catalog", side_effect=starts_late)
        real = self.eng.request_stop
        self.fake("request_stop", side_effect=lambda: (real(), asked.set()))
        self.post("catalog", {"source": "rekordbox"})
        started.wait(5)
        self.stop()
        self.assertEqual(self.finish()["status"], "cancelled")

    def test_a_stop_during_a_slow_file_check_writes_nothing(self):
        self.add_cue()
        report = self.result(self.finish(self.post("preview", REVIEW)))
        songs, slow, real = [song.read_bytes() for song in self.songs], threading.Event(), os.stat

        def sleeping_drive(path, *args, **kwargs):
            if str(path) == str(self.songs[0]) and not slow.is_set():
                slow.set()
                time.sleep(1.2)
            return real(path, *args, **kwargs)
        with mock.patch("os.stat", sleeping_drive):
            self.post("apply", {"id": report["id"], "tags": True})
            self.assertTrue(slow.wait(5))
            self.assertEqual(self.stop(), {"stopping": True})
            job = self.finish()
        self.assertEqual((job["status"], job["message"]), ("cancelled", "Stopped. Nothing was changed."))
        self.assertEqual((self.root.read_bytes(), [song.read_bytes() for song in self.songs]), (self.before, songs))


class Asked(Routes):
    """Each job says what was asked for, and the last one that isn't a read stays until the next one ends."""
    FIELDS = ("kind", "source", "file", "target", "selected", "tags", "destination_mode", "sync_id")

    def asked(self, job):
        return tuple(job[field] for field in self.FIELDS)

    def test_what_each_job_was_for(self):
        job = self.finish(self.post("catalog", {"source": "serato"}))
        self.assertEqual(self.asked(job), ("catalog", "serato", None, None, None, None, None, None))
        job = self.finish(self.post("preview", REVIEW | {"tags": False, "destination_mode": "new"}))
        self.assertEqual(self.asked(job), ("preview", "rekordbox", None, "serato", ["p"], False, "new", None))
        ident = self.result(job)["id"]
        job = self.finish(self.post("apply", {"id": ident, "tags": False}))
        self.assertEqual(self.asked(job), ("apply", None, None, "serato", None, False, None, ident))
        job = self.finish(self.post("undo", {"id": ident}))
        self.assertEqual(self.asked(job), ("undo", None, None, "serato", None, None, None, ident))

    def test_what_an_export_was_for(self):
        answer = self.post("export", {"source": "rekordbox", "selected": ["p"], "target": "m3u"}).get_json()
        self.assertEqual(self.asked(self.look()["last"]),
                         ("export", "rekordbox", None, "m3u", ["p"], None, None, None))
        file = str(Path(answer["folder"]) / "Set.m3u8")
        self.choose(file)
        body = {"source": "file", "file": file, "target": "xml", "selected": None, "tags": True}
        job = self.finish(self.post("preview", body))
        self.assertEqual(self.asked(job), ("preview", "file", file, "xml", None, True, "replace", None))
        ident = self.result(job)["id"]
        self.post("export", {"id": ident})
        self.assertEqual(self.asked(self.look()["last"]), ("export", None, None, "xml", None, None, None, ident))

    def test_a_review_says_whether_it_has_cues(self):
        for tags in (True, False):
            self.assertIs(self.result(self.finish(self.post("preview", REVIEW | {"tags": tags})))["tags"], tags)

    def test_a_review_outlives_any_number_of_reads(self):
        self.assertIsNone(self.look()["last"])
        review = self.finish(self.post("preview", REVIEW))
        report = self.result(review)
        for source in ("rekordbox", "serato"):
            read = self.finish(self.post("catalog", {"source": source}))
            self.assertEqual(self.look()["last"], review)
            self.assertEqual(self.result(review), report)
            self.assertIn("tree", self.result(read))

    def test_a_finished_sync_stays_until_the_next_sync_ends(self):
        ident = self.result(self.finish(self.post("preview", REVIEW)))["id"]
        sync = self.finish(self.post("apply", {"id": ident, "tags": True}))
        newer = self.result(self.finish(self.post("preview", REVIEW)))["id"]
        release = self.hold("preview", {"status": "cancelled"})
        self.post("preview", REVIEW)
        self.started.wait(5)
        state = self.look()
        self.assertEqual((state["job"]["status"], state["last"]["kind"], state["ended"][0]),
                         ("running", "preview", sync))
        self.assertEqual(self.result(sync)["status"], "complete")
        release.set()
        self.finish()
        state = self.look()
        self.assertEqual(state["last"]["status"], "cancelled")
        self.assertEqual(state["ended"], [sync, state["last"]])
        self.assertEqual(self.result(sync)["status"], "complete")
        newer = self.finish(self.post("apply", {"id": newer, "tags": True}))
        self.assertEqual([job["id"] for job in self.look()["ended"] if job["kind"] == "apply"], [newer["id"]])
        self.refused(self.web.get(f"/api/sync/result?id={sync['id']}"), 404)


class Refusals(Routes):
    def test_a_file_must_come_from_the_picker(self):
        song_list = self.tmp / "set.m3u8"
        song_list.write_text(f"#EXTM3U\n{self.songs[0]}\n")
        body = {"source": "file", "file": str(song_list), "target": "serato", "selected": None, "tags": True}
        for route in ("catalog", "preview"):
            self.refused(self.post(route, body), 400, "Choose the playlist file again.")
        self.refused(self.post("export", body | {"target": "m3u"}), 400, "Choose the playlist file again.")
        self.assertEqual(self.choose(song_list).get_json(), {"file": str(song_list), "name": "set.m3u8"})
        tree = self.result(self.finish(self.post("catalog", body)))["tree"]
        self.assertEqual([row["name"] for row in tree], ["set"])
        self.refused(self.post("catalog", {"source": "file", "file": [str(song_list)]}), 400)
        self.refused(self.post("catalog", {"source": "file", "file": str(self.tmp / "other.m3u8")}), 400)

    def test_the_picker(self):
        with mock.patch("mediain.chooser", return_value=SimpleNamespace(returncode=1, stdout="")):
            self.assertEqual(self.post("choose-file").get_json(), {"cancelled": True})
        self.refused(self.choose(self.songs[0]), 400, "M3U")
        self.assertEqual(synctab.CTX["picked"], set())

    def test_unknown_ids(self):
        for ident in (None, "", 7, ["x"], "../../etc", str(uuid.uuid4())):
            for route, more in (("apply", {"tags": True}), ("undo", {}), ("export", {})):
                self.refused(self.post(route, {"id": ident} | more), 404)
            self.refused(self.web.get("/api/sync/result", query_string={"id": ident or ""}), 404)
        self.assertIsNone(synctab.CTX["job"])

    def test_what_the_page_asks_for(self):
        for source in (["rekordbox"], {"rekordbox": 1}, 7, None):
            for route in ("catalog", "preview"):
                self.refused(self.post(route, REVIEW | {"source": source}), 400, "Choose rekordbox")
        for change in ({"source": "itunes"}, {"target": "rekordbox"}, {"target": "xml"}, {"source": "serato"},
                       {"selected": []}, {"selected": "p"}, {"selected": [1]}, {"tags": "yes"},
                       {"destination_mode": "merge"}):
            self.refused(self.post("preview", REVIEW | change), 400)
        self.refused(self.post("apply", {"id": self.saved("preview.json")}), 400)
        self.refused(self.post("export", {"source": "rekordbox", "selected": ["p"], "target": "xml"}), 400)
        self.assertIsNone(synctab.CTX["job"])

    def test_other_sites(self):
        for route in ("catalog", "choose-file", "preview", "apply", "export", "undo", "stop"):
            self.assertEqual(self.post(route, headers={"Origin": "https://example.com"}).status_code, 403)
            self.assertEqual(self.post(route, headers={"Sec-Fetch-Site": "cross-site"}).status_code, 403)


class Errors(Routes):
    def failed_review(self, error):
        self.fake("preview", side_effect=error)
        return self.finish(self.post("preview", REVIEW))

    def test_a_sync_error_is_shown_as_it_is(self):
        job = self.failed_review(SyncError("Quit rekordbox first, then try again."))
        self.assertEqual((job["status"], job["error"]), ("error", "Quit rekordbox first, then try again."))
        self.assertEqual((job["can_keep"], job["kept"], job["new_crates"], job["ready"]), (False, [], False, False))
        self.refused(self.web.get(f"/api/sync/result?id={job['id']}"), 409)

    def test_changed_crates_can_be_solved_with_new_ones(self):
        self.assertTrue(self.failed_review(CratesChanged())["new_crates"])
        again = self.fake("preview", return_value={"status": "cancelled"})
        self.finish(self.post("preview", REVIEW | {"destination_mode": "new"}))
        self.assertEqual(again.call_args.kwargs["destination_mode"], "new")

    def test_anything_else_is_logged_and_says_sorry(self):
        log = io.StringIO()
        with contextlib.redirect_stderr(log):
            job = self.failed_review(RuntimeError("secret detail"))
        self.assertEqual(job["error"], faults.SORRY)
        self.assertIn("secret detail", log.getvalue())

    def test_what_undo_would_leave_is_counted_and_cut_short(self):
        kept = [{"kind": "song", "path": f"/m/{n}.mp3", "message": "changed"} for n in range(70)]
        ident = self.cut_off()
        undo = self.fake("restore", side_effect=keepable("Songs changed.", kept))
        job = self.finish(self.post("undo", {"id": ident}))
        self.assertEqual((job["can_keep"], len(job["kept"]), job["kept_count"], job["sync_id"]), (True, 50, 70, ident))
        undo.assert_called_with(ident, keep_changes=False)
        self.finish(self.post("undo", {"id": ident, "keep_changes": "yes"}))
        undo.assert_called_with(ident, keep_changes=False)
        self.finish(self.post("undo", {"id": ident, "keep_changes": True}))
        undo.assert_called_with(ident, keep_changes=True)


class Quitting(Routes):
    def test_only_writes_block_quitting_but_every_job_counts_as_work(self):
        review, journal = self.saved("preview.json"), self.cut_off()
        for name, route, body, writes in (("preview", "preview", REVIEW, False),
                                          ("apply", "apply", {"id": review, "tags": False}, True),
                                          ("restore", "undo", {"id": journal}, True)):
            with self.subTest(route):
                release = self.hold(name, {"status": "cancelled"})
                self.post(route, body)
                self.assertEqual((app.writing(), app.running_work()), (writes, {"library sync": 1}))
                release.set()
                self.finish()
                self.assertEqual((app.writing(), app.running_work()), (False, {}))

    def test_a_failed_write_lets_the_app_quit(self):
        self.fake("apply", side_effect=SyncError("No."))
        self.finish(self.post("apply", {"id": self.saved("preview.json"), "tags": True}))
        self.assertEqual((app.writing(), app.running_work()), (False, {}))

    def test_an_error_that_would_end_the_worker_ends_only_the_job(self):
        for name, route, body in (("catalog", "catalog", {"source": "serato"}),
                                  ("apply", "apply", {"id": self.saved("preview.json"), "tags": True})):
            with self.subTest(route):
                self.fake(name, side_effect=SystemExit(1))
                with contextlib.redirect_stderr(io.StringIO()):
                    self.post(route, body)
                    self.assertTrue(synctab.CTX["job"]["done"].wait(5))
                self.assertEqual(self.look()["job"]["error"], faults.SORRY)
                self.assertEqual((app.writing(), app.running_work()), (False, {}))
        self.fake("preview", return_value={"status": "cancelled"})
        self.assertEqual(self.finish(self.post("preview", REVIEW))["status"], "cancelled")


    def test_an_error_that_cannot_be_logged_ends_only_the_job(self):
        self.fake("catalog", side_effect=RuntimeError("secret detail"))
        self.fake("preview", return_value={"status": "cancelled"})
        with mock.patch("faults.report", side_effect=OSError(28, "No space left on device")):
            self.post("catalog", {"source": "serato"})
            self.assertTrue(synctab.CTX["job"]["done"].wait(5))
            job = self.look()["job"]
            self.assertEqual((job["status"], job["error"], synctab.busy()), ("error", faults.SORRY, False))
            self.assertEqual(self.finish(self.post("preview", REVIEW))["status"], "cancelled")


class Grids(Routes):
    """Hand-made grids are found by a song's size and date, and a sync changes both."""
    crash = RecoveryCase.crash

    def setUp(self):
        super().setUp()
        self.patch("libsync.safety.running_dj_apps", return_value=[])
        self.grids = GridStore(self.tmp / "grids.db")
        self.told = self.patch("synctab.tagged", side_effect=self.grids.file_changed)
        self.start_app()
        for number, song in enumerate(self.songs[:2], 1):
            self.add_cue(str(number))
            self.save_grid(song)

    def start_app(self):
        synctab.init(Flask("again"), data_dir=self.tmp / "app", app_version="1.2.3", exports=self.tmp / "exports",
                     rekordbox_db=lambda: str(self.master))
        self.eng = synctab.CTX["engine"]
        self.state = self.eng.state_dir

    def save_grid(self, path):
        info = os.stat(path)
        self.grids.put_edit(str(path), info.st_size, info.st_mtime, {"bpm": 128, "song": str(path)})

    def found(self, *paths):
        return [(self.grids.get_edit(str(p), os.stat(p).st_size, os.stat(p).st_mtime) or {}).get("song") for p in paths]

    def assertGridsKept(self, *paths):
        paths = [str(p) for p in paths or self.songs[:2]]
        self.assertEqual(self.found(*paths), paths)

    def review(self):
        return self.result(self.finish(self.post("preview", REVIEW)))["id"]

    def write(self, ident, route="apply"):
        return self.finish(self.post(route, {"id": ident, "tags": True}))

    def test_during_and_after_a_sync_and_its_undo(self):
        during = []

        def look_first(path, *args, **kwargs):
            during.append(self.found(self.songs[0]))
            write_tags(path, *args, **kwargs)
        self.patch("libsync.engine.write_tags", look_first)
        ident, data = self.review(), [song.read_bytes() for song in self.songs[:2]]
        self.assertEqual(self.write(ident)["status"], "done")
        self.assertNotEqual([song.read_bytes() for song in self.songs[:2]], data)
        self.assertEqual(during, [[str(self.songs[0])]] * 2)
        self.assertGridsKept()
        self.assertEqual(self.write(ident, "undo")["status"], "done")
        self.assertGridsKept()

    def test_after_a_sync_that_failed_and_was_put_back(self):
        def fail_second(path, *args, **kwargs):
            if path == str(self.songs[1]):
                raise SyncError("The sync failed.")
            write_tags(path, *args, **kwargs)
        self.patch("libsync.engine.write_tags", fail_second)
        self.assertIn("were put back", self.write(self.review())["error"])
        self.assertGridsKept()

    def test_after_a_crash_and_undo(self):
        ident = self.review()
        self.crash(ident, "replaced")
        self.assertEqual(self.found(self.songs[0]), [None])
        self.assertEqual(self.write(ident, "undo")["status"], "done")
        self.assertGridsKept()

    def test_after_a_crash_the_next_start_finds_them(self):
        ident = self.review()
        self.crash(ident, "replaced")
        self.start_app()
        self.assertGridsKept()
        self.assertEqual(self.look()["recovery"][0]["id"], ident)

    def test_after_a_crash_during_undo_the_next_start_finds_them(self):
        ident = self.review()
        self.write(ident)
        self.assertGridsKept()
        time.sleep(1.1)                  # the grid store takes dates within a second for the same
        self.crash(ident, "undo replaced", "restore")
        self.assertIn(None, self.found(*self.songs[:2]))
        self.start_app()
        self.assertGridsKept()
        self.write(ident, "undo")
        self.assertGridsKept()

    def test_a_song_another_app_changed_after_a_crash_is_not_claimed(self):
        self.crash(self.review(), "replaced")
        write_tags(self.songs[0], {"Serato BeatGrid": b"theirs"})
        self.start_app()
        self.assertEqual(self.told.call_count, 0)

    def test_the_app_starts_when_a_record_is_damaged(self):
        ident = self.review()
        self.crash(ident, "replaced")
        (self.state / "jobs" / ident / "tags.json").write_text("{")
        with contextlib.redirect_stderr(io.StringIO()):
            self.start_app()
            self.assertEqual(self.look()["recovery"][0]["id"], ident)
            with mock.patch.object(Engine, "pending_recovery", side_effect=PermissionError):
                self.start_app()

    def test_one_failed_call_loses_nothing(self):
        for failures in (1, 2):
            with self.subTest(failures=failures):
                left = [sqlite3.OperationalError("database is locked")] * failures

                def sometimes(*args):
                    if left:
                        raise left.pop()
                    self.grids.file_changed(*args)
                self.told.side_effect = sometimes
                ident = self.review()
                self.assertEqual(self.write(ident)["status"], "done")
                self.assertGridsKept()
                self.write(ident, "undo")
                self.assertGridsKept()

    def test_calls_that_keep_failing_are_logged_and_the_sync_still_ends(self):
        self.told.side_effect = sqlite3.OperationalError("database is locked")
        log = io.StringIO()
        with contextlib.redirect_stderr(log):
            job = self.write(self.review())
        self.assertEqual((job["status"], job["message"]), ("done", "Synced. Open Serato DJ to see it."))
        self.assertIn("database is locked", log.getvalue())

    def test_a_finished_sync_is_reported_as_it_went_when_the_log_is_full_too(self):
        self.told.side_effect = sqlite3.OperationalError("database is locked")
        with mock.patch("faults.report", side_effect=OSError(28, "No space left on device")):
            job = self.write(self.review())
        self.assertEqual((job["status"], job["error"]), ("done", None))

    def test_an_accent_that_is_spelled_another_way(self):
        spelled = {form: str(self.tmp / unicodedata.normalize(form, "Séléction/Café.wav")) for form in ("NFC", "NFD")}
        for saved, sent in (("NFD", "NFC"), ("NFC", "NFD")):
            with self.subTest(saved=saved):
                song = Path(spelled[saved])
                song.parent.mkdir(exist_ok=True)
                make_wav(song, b"\x07\x00" * 4410)
                self.save_grid(song)
                self.rekordbox("update djmdContent set FolderPath=? where ID='1'", spelled[sent])
                ident, data = self.review(), song.read_bytes()
                self.assertEqual(self.write(ident)["status"], "done")
                self.assertNotEqual(song.read_bytes(), data)
                self.assertGridsKept(song)
                self.write(ident, "undo")
                self.assertGridsKept(song)


class Past(Routes):
    def test_a_sync_cut_off_in_an_earlier_run_needs_recovery(self):
        ident = self.cut_off()
        state = self.look()
        self.assertEqual([(row["id"], row["status"]) for row in state["recovery"]], [(ident, "applying")])
        self.assertEqual(state["history"], state["recovery"])

    def test_the_running_sync_does_not(self):
        ident = self.saved("preview.json")
        release = self.hold("apply", {"status": "complete", "message": "Synced."})
        self.post("apply", {"id": ident, "tags": True})
        self.started.wait(5)
        journal = self.eng.state_dir / "jobs" / ident / "journal.json"
        journal.write_text(json.dumps({"status": "applying", "settings": {"serato": str(self.root)}}))
        state = self.look()
        self.assertEqual((state["recovery"], [row["status"] for row in state["history"]]), ([], ["running"]))
        release.set()
        self.finish()
        self.assertEqual([row["id"] for row in self.look()["recovery"]], [ident])

    def test_a_send_that_is_writing_was_not_cut_off(self):
        ident, during = self.cut_off(), []

        def send(*_args):
            during.append(self.look())
            return {}
        with mock.patch.object(app.serato, "send_crate", send), mock.patch.object(app.serato, "undo", send):
            for route, body in (("crate", {"paths": ["/m/a.mp3"], "name": "Set"}), ("undo", {})):
                response = app.app.test_client().post(f"/api/serato/{route}", json=body)
                self.assertEqual(response.status_code, 200)
        self.assertEqual([(state["sending"], state["recovery"], state["history"][0]["status"]) for state in during],
                         [(True, [], "running")] * 2)
        state = self.look()
        self.assertEqual((state["sending"], [row["id"] for row in state["recovery"]]), (False, [ident]))

    def test_a_send_that_starts_or_ends_while_the_records_are_read(self):
        self.cut_off()
        for answers in ([False, True], [True, False]):
            with mock.patch.dict(synctab.CTX, sending=mock.Mock(side_effect=answers)):
                state = self.look()
            self.assertEqual((state["sending"], state["recovery"]), (True, []))

    def test_every_status_the_engine_has(self):
        kept = [{"kind": kind, "path": "x", "message": "changed"} for kind in ("song", "library")]
        partly = self.saved("journal.json", {"status": "partly_restored", "settings": {"serato": "x"}, "kept": kept})
        damaged = self.saved("journal.json", {"no": "status"})
        rows = {row["id"]: row for row in self.look()["history"]}
        self.assertEqual((rows[partly]["status"], rows[partly]["left"]),
                         ("partly_restored", "1 song and your Serato library"))
        self.assertEqual((rows[damaged]["status"], bool(rows[damaged]["error"])), ("damaged", True))
        self.assertEqual(self.look()["recovery"], [])
        self.assertNotIn("kept", rows[partly])

    def test_the_records_are_read_only_when_one_changed(self):
        self.cut_off()
        self.look()
        with mock.patch.object(self.eng, "history", wraps=self.eng.history) as read:
            self.look()
            self.assertEqual(read.call_count, 0)
            self.cut_off()
            self.assertEqual(len(self.look()["recovery"]), 2)
            self.assertEqual(read.call_count, 1)

    def test_libraries_and_running_apps(self):
        synctab.running_dj_apps.return_value = ["rekordbox"]
        state = self.look()
        self.assertEqual((state["serato4"], state["rekordbox"], state["running"], state["job"]),
                         (True, True, ["rekordbox"], None))
        synctab.running_dj_apps.side_effect = SyncError("Could not check running apps.")
        synctab.CTX["rekordbox_db"] = lambda: None
        self.root.unlink()
        state = self.look()
        self.assertEqual((state["serato4"], state["rekordbox"], state["running"]), (False, False, []))


class Report(Routes):
    def test_warnings_are_grouped_and_cut_short_and_paths_stay_out(self):
        report = {"id": "x", "status": "ready", "summary": {"available_tracks": 1}, "settings": {"serato": "/s"},
                  "choices": [{"id": "p"}], "tag_paths": ["/m/a.mp3"], "warning_counts": {},
                  "warnings": [{"code": "missing_file", "message": f"m{n}", "track": str(n)} for n in range(60)]
                  + [{"code": "mp3_timing", "message": "listen"}],
                  "not_transferred": [{"field": "rating", "reason": "r", "count": 90, "tracks": ["t"] * 90}]}
        self.fake("preview", return_value=report)
        job = self.finish(self.post("preview", REVIEW))
        self.assertTrue(job["ready"])
        self.assertNotIn("summary", json.dumps(self.look()))
        shown = self.result(job)
        self.assertEqual([(g["code"], g["count"], len(g["examples"])) for g in shown["warnings"]],
                         [("missing_file", 60, 50), ("mp3_timing", 1, 1)])
        self.assertEqual((shown["not_transferred"][0]["count"], len(shown["not_transferred"][0]["tracks"])), (90, 50))
        self.assertEqual({"settings", "choices", "tag_paths"} & shown.keys(), set())


class RealEngine(Routes):
    """Generated rekordbox and Serato libraries, through the routes."""
    def test_catalog_preview_apply_undo(self):
        self.add_cue()
        songs = [song.read_bytes() for song in self.songs]
        tree = self.result(self.finish(self.post("catalog", {"source": "rekordbox"})))["tree"]
        self.assertEqual([(row["id"], row["name"]) for row in tree], [("p", "Set")])
        report = self.result(self.finish(self.post("preview", REVIEW)))
        self.assertEqual((report["summary"]["available_tracks"], report["summary"]["tag_files"]), (2, 1))
        self.assertEqual(self.root.read_bytes(), self.before)

        job = self.finish(self.post("apply", {"id": report["id"], "tags": True}))
        self.assertEqual((job["status"], job["message"], job["sync_id"]),
                         ("done", "Synced. Open Serato DJ to see it.", report["id"]))
        self.assertEqual(self.crate("Set"), [str(song) for song in self.songs[:2]])
        self.assertNotEqual(self.songs[0].read_bytes(), songs[0])
        self.assertEqual([row["status"] for row in self.look()["history"]], ["complete"])

        job = self.finish(self.post("undo", {"id": report["id"]}))
        self.assertEqual((job["status"], self.result(job)["status"]), ("done", "restored"))
        self.assertEqual(self.root.read_bytes(), self.before)
        self.assertEqual(len(self.audio_files()), 3)

    def test_a_smart_playlist_that_cannot_be_read_has_no_count(self):
        self.rekordbox("insert into djmdPlaylist values('s','root','Smart',4,2)")
        tree = self.result(self.finish(self.post("catalog", {"source": "rekordbox"})))["tree"]
        self.assertEqual({row["name"]: row["songs"] for row in tree}, {"Set": 2, "Smart": None})

    def test_an_open_dj_app_stops_the_write_but_not_the_review(self):
        self.eng.process_check = mock.Mock(side_effect=SyncError("Quit rekordbox first, then try again."))
        report = self.result(self.finish(self.post("preview", REVIEW)))
        job = self.finish(self.post("apply", {"id": report["id"], "tags": True}))
        self.assertEqual((job["status"], job["error"]), ("error", "Quit rekordbox first, then try again."))
        self.assertEqual(self.root.read_bytes(), self.before)

    def test_exports(self):
        answer = self.post("export", {"source": "rekordbox", "selected": ["p"], "target": "m3u"}).get_json()
        folder = Path(answer["folder"])
        self.assertEqual((folder.parent, answer["file"], answer["songs"]), (self.tmp / "exports", None, 2))
        self.assertIn(str(self.songs[0]), (folder / "Set.m3u8").read_text())
        again = self.post("export", {"source": "rekordbox", "selected": ["p"], "target": "m3u"}).get_json()
        self.assertNotEqual(again["folder"], answer["folder"])

        self.choose(folder / "Set.m3u8")
        body = {"source": "file", "file": str(folder / "Set.m3u8"), "target": "xml", "selected": None, "tags": False}
        report = self.result(self.finish(self.post("preview", body)))
        answers = [self.post("export", {"id": report["id"]}).get_json() for _ in range(2)]
        files = [Path(a["file"]) for a in answers]
        self.assertEqual([file.parent for file in files], [self.tmp / "exports"] * 2)
        self.assertEqual(len(set(files)), 2)
        self.assertIn("DJ_PLAYLISTS", files[0].read_text())
        self.assertEqual(files[0].read_bytes(), files[1].read_bytes())
        self.assertFalse(app.writing())

    def test_an_export_names_the_playlists_it_skipped(self):
        self.rekordbox("insert into djmdPlaylist values('s','root','Smart',4,2)")
        answer = self.post("export", {"source": "rekordbox", "selected": ["p", "s"], "target": "m3u"}).get_json()
        self.assertEqual([warning["code"] for warning in answer["warnings"]], ["smart_unsupported"])
        self.assertIn("“Smart” was skipped", answer["warnings"][0]["message"])

    def test_an_export_that_fails_says_why(self):
        report = self.result(self.finish(self.post("preview", REVIEW)))
        self.refused(self.post("export", {"id": report["id"]}), 409, "no XML file")
        (self.tmp / "exports").write_text("a file is in the way")
        body = {"source": "rekordbox", "selected": ["p"], "target": "m3u"}
        self.refused(self.post("export", body), 409, "couldn't save")

    def test_an_xml_file_that_cannot_be_saved(self):
        self.sync(self.eng)
        body = {"source": "serato", "target": "xml", "selected": None, "tags": False}
        self.eng._managed_crates = lambda *_args: set()
        report = self.result(self.finish(self.post("preview", body)))
        (self.tmp / "exports").write_text("a file is in the way")
        self.refused(self.post("export", {"id": report["id"]}), 409, "couldn't save")


class Wiring(unittest.TestCase):
    def test_the_app_starts_it_with_its_own_folders(self):
        self.assertIsInstance(synctab.CTX["engine"], Engine)
        self.assertEqual(synctab.CTX["engine"].state_dir, app.DATA_DIR / "sync")
        self.assertEqual(synctab.CTX["exports"], app.SETS_DIR / "Sync")
        self.assertEqual(synctab.tagged, app.GRIDS.store.file_changed)
        for databases, path in (([], None), ([{"path": "/a", "exists": False}, {"path": "/b", "exists": True}], "/b")):
            with mock.patch.object(app.rekordbox, "rekordbox_databases", return_value=databases):
                self.assertEqual(synctab.CTX["rekordbox_db"](), path)


if __name__ == "__main__":
    unittest.main()
