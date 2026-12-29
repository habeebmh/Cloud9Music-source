"""Sync tab: moves playlists, cues and beat grids between rekordbox, Serato DJ 4 and playlist files.

The work itself is libsync/engine.py. This file gives it routes, one worker thread and one job at a time. The page
polls /api/sync/state, which only looks at what is in memory or in small files, so it answers at once while a job runs.
A finished job's playlists or report are fetched from /api/sync/result. The last job of each kind is kept beside them,
except reads of the playlists: a page may look only after another page's job has ended too.
"""
from __future__ import annotations

import fcntl
import json
import os
import queue
import threading
import time
import unicodedata
import uuid
from pathlib import Path
from types import SimpleNamespace

from flask import Blueprint, jsonify, request

import faults
import filefinder
import mediain
from libsync.engine import UNFINISHED, Engine, Settings, left_by_sync, name_kept
from libsync.m3u_export import file_name, numbered
from libsync.safety import CratesChanged, OperationCancelled, SyncError, running_dj_apps
from libsync.serato_library import default_path
from libsync.sources import FileSource

bp = Blueprint("synctab", __name__)
CTX: dict = {}
WRITES = ("apply", "undo")
ASKED = ("source", "file", "target", "selected", "tags", "destination_mode")
EXAMPLES = 50          # songs named in each list the page gets; the count is always the full one
PLAYLIST_FILES = (".m3u", ".m3u8", ".xml")
READING = {"rekordbox": "Reading your rekordbox library…", "serato": "Reading your Serato DJ library…"}
BUSY = "Wait for the current sync to finish."
STOPPED = "Stopped. Nothing was changed."
NO_REVIEW = "That review isn't there any more. Check the changes again."


def tagged(path: str, before) -> None:
    """Right after a sync or Undo changed this file's tags: app.py points it at GridStore.file_changed, so hand-made
    grids still fit. `before` has the file's earlier st_size and st_mtime."""


def _log(e: BaseException) -> None:
    """The disk may be too full for the log too, and the work must go on."""
    try:
        faults.report(e)
    except Exception:  # noqa: BLE001
        pass


def init(app, *, data_dir: Path, rekordbox_db, app_version: str, exports: Path, sending=lambda: False) -> None:
    """rekordbox_db() -> the path of the library rekordbox uses, or None. sending() -> whether Send to Serato or its
    Undo runs now: they use an engine of their own, with the same records."""
    engine = Engine(data_dir / "sync", app_version, song_written=_song_written)
    CTX.update(engine=engine, rekordbox_db=rekordbox_db, exports=exports, sending=sending,
               lock=threading.Lock(), q=queue.Queue(), job=None, ended={}, picked=set(), past=({}, []), untold=[])
    try:
        _tell_cut_off(engine)
    except Exception as e:  # noqa: BLE001 - the app must start
        _log(e)
    threading.Thread(target=_worker, daemon=True).start()
    app.register_blueprint(bp)


def _running() -> dict | None:
    job = CTX["job"]
    return job if job and job["status"] == "running" else None


def busy() -> bool:
    return _running() is not None


def writing() -> bool:
    job = _running()
    return job is not None and job["kind"] in WRITES


def _start(kind: str, work, message: str, sync_id: str | None = None, **asked) -> dict | None:
    """Hand work() to the worker, or return None when a job is still running. `asked` holds the ASKED parts of the
    request, so that a page can tell whose answer this is."""
    with CTX["lock"]:
        if _running():
            return None
        job = {"id": uuid.uuid4().hex, "kind": kind, "status": "running", "message": message, "sync_id": sync_id,
               "stopping": False, "result": None, "error": None, "can_keep": False, "kept": [], "new_crates": False,
               "engine_status": CTX["engine"].status, "done": threading.Event()} | dict.fromkeys(ASKED) | asked
        CTX["job"] = job
    CTX["q"].put((job, work))
    return job


def _worker() -> None:
    while True:
        job, work = CTX["q"].get()
        end = _run(job, work)
        with CTX["lock"]:
            job.update(end)
            if job["kind"] != "catalog":
                CTX["ended"].pop(job["kind"], None)
                CTX["ended"][job["kind"]] = job
        job["done"].set()


def _run(job: dict, work) -> dict:
    try:
        if job["stopping"]:
            raise OperationCancelled(STOPPED)
        result = work()
    except OperationCancelled:
        return {"status": "cancelled", "message": STOPPED}
    except SyncError as e:
        return {"status": "error", "error": str(e), "can_keep": e.can_keep, "kept": list(e.kept),
                "new_crates": isinstance(e, CratesChanged)}
    except BaseException as e:  # noqa: BLE001 - the only worker must go on, or Quit is refused for good
        _log(e)
        return {"status": "error", "error": faults.SORRY}
    if result.get("status") == "cancelled":
        return {"status": "cancelled", "message": result.get("message") or STOPPED}
    return {"status": "done", "result": result, "message": _progress(job, "")}


def _progress(job: dict, otherwise: str) -> str:
    """What the engine says about this job. Until it says something, its status is still about the job before."""
    status = CTX["engine"].status
    return otherwise if status is job["engine_status"] else status["message"]


def _settings() -> Settings:
    return Settings(CTX["rekordbox_db"]() or "", str(default_path()))


def _first_kept(kept: list[dict]) -> dict:
    return {"kept": kept[:EXAMPLES], "kept_count": len(kept)}


def _job_view(job: dict | None) -> dict | None:
    if job is None:
        return None
    with CTX["lock"]:
        v = {k: job[k] for k in ("id", "kind", "status", "message", "sync_id", "stopping", "error", "can_keep",
                                 "new_crates", *ASKED)}
        v |= _first_kept(job["kept"]) | {"ready": job["status"] == "done"}
    if v["status"] == "running":
        v["message"] = _progress(job, v["message"])
    return v


def _ended() -> list[dict]:
    """The last finished job of each kind, oldest first."""
    with CTX["lock"]:
        return list(CTX["ended"].values())


def _past() -> list[dict]:
    """Every sync on record. Read again only when a record changed, because one that lists thousands of songs is big."""
    engine, stamps = CTX["engine"], {}
    for record in (engine.state_dir / "jobs").glob("*/journal.json"):
        try:
            stamps[str(record)] = record.stat().st_mtime_ns
        except FileNotFoundError:
            continue
    if stamps != CTX["past"][0]:
        keys = ("id", "date", "status", "source", "playlists", "error", "export_name")
        CTX["past"] = (stamps, [{k: e.get(k) for k in keys} | {"left": name_kept(e["kept"])}
                                for e in engine.history(limit=None)])
    return CTX["past"][1]


def _songs_lost(entries: list[dict]) -> list[dict]:
    return [e | {"tracks": e["tracks"][:EXAMPLES]} for e in entries]


def _report(report: dict) -> dict:
    """A review for the page: warnings by kind, and without what only the engine needs."""
    groups: dict[str, dict] = {}
    for w in report["warnings"]:
        g = groups.setdefault(w["code"], {"code": w["code"], "count": 0, "examples": []})
        g["count"] += 1
        if len(g["examples"]) < EXAMPLES:
            g["examples"].append({k: w[k] for k in ("message", "path") if w.get(k)})
    left_out = ("settings", "choices", "tag_paths", "warning_counts", "plan_hash")
    return {k: v for k, v in report.items() if k not in left_out} | {
        "warnings": list(groups.values()), "not_transferred": _songs_lost(report["not_transferred"])}


def _review(source, target: str, selected: list[str] | None, tags: bool, destination_mode: str) -> dict:
    engine = CTX["engine"]
    from_file = source if isinstance(source, FileSource) else None
    if target == "xml":
        report = engine.preview_xml(_settings(), selected, source=from_file)
    else:
        report = engine.preview(_settings(), selected, source=from_file, tags=tags, destination_mode=destination_mode)
    return report if report["status"] == "cancelled" else _report(report) | {"tags": tags}


def _spellings(path: str) -> list[str]:
    """Every way the grid store may spell this file: rekordbox and macOS can store the same accent differently."""
    on_disk = path
    if filefinder.usable(path):
        with open(path, "rb") as f:
            on_disk = os.fsdecode(fcntl.fcntl(f, fcntl.F_GETPATH, bytes(1024)).split(b"\0", 1)[0])
    names = dict.fromkeys((path, on_disk, unicodedata.normalize("NFC", path), unicodedata.normalize("NFD", path)))
    return [n for n in names if os.path.exists(n) and os.path.samefile(n, path)]


def _tell_grids(path: str, before: dict) -> None:
    was = SimpleNamespace(st_size=before["size"], st_mtime=before["mtime"] / 1e9)
    for name in _spellings(path):
        tagged(name, was)


def _song_written(path: str, before: dict, _after: dict) -> None:
    try:
        _tell_grids(path, before)
    except Exception:  # noqa: BLE001 - tried again when the job ends, and logged if that fails too
        CTX["untold"].append((path, before))


def _tell_untold() -> None:
    songs, CTX["untold"] = CTX["untold"], []
    for path, before in songs:
        try:
            _tell_grids(path, before)
        except Exception as e:  # noqa: BLE001 - the sync itself is finished and must be reported as it went
            _log(e)


def _tell_cut_off(engine: Engine) -> None:
    """A crash can come after a song is written and before the grid store knows. Its record is then unfinished."""
    for entry in engine.pending_recovery():
        job = engine.state_dir / "jobs" / entry["id"]
        for file in sorted((job / "tag-journal").glob("[0-9]*.json")):
            try:
                record = json.loads(file.read_text(encoding="utf-8"))
                if record["status"] not in ("writing", "restoring"):
                    continue
                if left_by_sync(record):
                    for before in filter(None, (record["before"], record.get("after"))):
                        _tell_grids(record["path"], before)
            except Exception as e:  # noqa: BLE001 - the other songs still count, and Undo says what is wrong
                _log(e)


def _write(work) -> dict:
    try:
        result = work()
    finally:
        _tell_untold()
    shown = {k: result[k] for k in ("status", "message", "summary") if k in result}
    return shown | _first_kept(result.get("kept", [])) | {
        "not_transferred": _songs_lost(result.get("not_transferred", []))}


def _unused(folder: Path, name: str, suffix: str = "") -> Path:
    paths = (folder / (n + suffix) for n in numbered(name))
    return next(p for p in paths if not os.path.lexists(p))


def _save_xml(ident: str) -> dict:
    engine, folder = CTX["engine"], CTX["exports"]
    xml = engine.export_xml(ident)
    name = next(e["export_name"] for e in engine.history(limit=None) if e["id"] == ident)
    try:
        folder.mkdir(parents=True, exist_ok=True)
        path = _unused(folder, file_name(name.removesuffix(".xml")), ".xml")
        part = path.with_name(path.name + ".part")
        try:
            part.write_text(xml, encoding="utf-8", newline="")
            part.replace(path)
        finally:
            part.unlink(missing_ok=True)
    except OSError as e:
        raise SyncError(f"Cloud9Music couldn't save the XML file in {folder} ({e.strerror or e}). "
                        "Check that the folder can be written to and the disk isn't full, then try again.") from e
    return {"folder": str(folder), "file": str(path)}


def _save_m3u(source, selected: list[str] | None) -> dict:
    folder = _unused(CTX["exports"], f"Playlists {time.strftime('%Y-%m-%d')}")
    result = CTX["engine"].export_m3u(_settings(), selected, folder, source=source)
    return result if result.get("status") == "cancelled" else result | {"file": None}


class Refused(Exception):
    def __init__(self, text: str, code: int = 400):
        super().__init__(text)
        self.code = code


@bp.errorhandler(Refused)
def refused(e):
    return jsonify(error=str(e)), e.code


def _body() -> dict:
    return request.get_json(silent=True) or {}


def _source(d: dict):
    source = d.get("source")
    if isinstance(source, str) and source in READING:
        return source
    if source != "file":
        raise Refused("Choose rekordbox, Serato DJ or a playlist file.")
    if not isinstance(d.get("file"), str) or d["file"] not in CTX["picked"]:     # only what the picker gave us
        raise Refused("Choose the playlist file again.")
    return FileSource(Path(d["file"]))


def _origin(d: dict) -> dict:
    return {"source": d["source"], "file": d["file"] if d["source"] == "file" else None}


def _selected(d: dict) -> list[str] | None:
    """The chosen playlists. None is the whole library."""
    ids = d.get("selected")
    if ids is not None and not (isinstance(ids, list) and ids and all(isinstance(i, str) for i in ids)):
        raise Refused("Choose at least one playlist.")
    return ids


def _tags(d: dict) -> bool:
    if not isinstance(d.get("tags"), bool):
        raise Refused("Choose whether to send cues and beat grids too.")
    return d["tags"]


def _known(ident, record: str) -> str:
    """The engine's own spelling of an id from the page, if that sync has this record."""
    try:
        ident = str(uuid.UUID(ident))
    except (ValueError, TypeError, AttributeError):
        raise Refused(NO_REVIEW, 404) from None
    if not (CTX["engine"].state_dir / "jobs" / ident / record).is_file():
        raise Refused(NO_REVIEW, 404)
    return ident


def _begin(*args, **asked) -> dict:
    job = _start(*args, **asked)
    if job is None:
        raise Refused(BUSY, 409)
    return job


@bp.get("/api/sync/state")
def api_state():
    job = CTX["job"]
    view = _job_view(job)
    ended = [_job_view(j) for j in _ended()]    # before the records, so that a sync that is done here is in them
    sending = CTX["sending"]()
    past = _past()
    sending = CTX["sending"]() or sending       # one can start or end while the records are read
    ids = {j["sync_id"] for j in (job if view and view["status"] == "running" else None, _running()) if j}
    history = [e | {"status": "running"} if e["id"] in ids or (sending and e["status"] in UNFINISHED) else e
               for e in past]
    try:
        apps = running_dj_apps()
    except SyncError:                    # the engine checks again, and refuses, before it writes
        apps = []
    return jsonify(serato4=default_path().is_file(), rekordbox=bool(CTX["rekordbox_db"]()), running=apps, job=view,
                   last=ended[-1] if ended else None, ended=ended, sending=sending, history=history[:20],
                   recovery=[e for e in history if e["status"] in UNFINISHED])


@bp.get("/api/sync/result")
def api_result():
    ident = request.args.get("id")
    job = next((j for j in (CTX["job"], *_ended()) if j and j["id"] == ident), None)
    if not job:
        return jsonify(error=NO_REVIEW), 404
    if job["status"] != "done":
        return jsonify(error="This isn't finished, so there's nothing to show yet."), 409
    return jsonify(job["result"])


@bp.post("/api/sync/choose-file")
def api_choose_file():
    r = mediain.chooser('POSIX path of (choose file with prompt "Choose a playlist file (M3U, M3U8 or XML)" '
                        'of type {"public.m3u-playlist", "m3u", "m3u8", "public.xml", "xml"} '
                        'default location (path to music folder))')
    path = r.stdout.removesuffix("\n")
    if r.returncode != 0 or not path:
        return jsonify(cancelled=True)
    if Path(path).suffix.lower() not in PLAYLIST_FILES:
        return jsonify(error="That isn't a playlist file. Choose an M3U, M3U8 or XML file."), 400
    CTX["picked"].add(path)
    return jsonify(file=path, name=Path(path).name)


@bp.post("/api/sync/catalog")
def api_catalog():
    d = _body()
    source = _source(d)
    message = READING[source] if isinstance(source, str) else f"Reading {source.label}…"
    _begin("catalog", lambda: {"tree": CTX["engine"].catalog(_settings(), source)}, message, **_origin(d))
    return jsonify(started=True)


@bp.post("/api/sync/preview")
def api_preview():
    d = _body()
    source, target, mode = _source(d), d.get("target"), d.get("destination_mode", "replace")
    if target not in ("serato", "xml") or source == {"serato": "serato", "xml": "rekordbox"}[target]:
        raise Refused("Choose another place to send these playlists.")
    if mode not in ("replace", "new"):
        raise Refused("Choose whether to update your crates or make new ones.")
    selected, tags = _selected(d), _tags(d)
    _begin("preview", lambda: _review(source, target, selected, tags, mode), "Reading your libraries…",
           **_origin(d), target=target, selected=selected, tags=tags, destination_mode=mode)
    return jsonify(started=True)


@bp.post("/api/sync/apply")
def api_apply():
    d = _body()
    ident, tags = _known(d.get("id"), "preview.json"), _tags(d)
    _begin("apply", lambda: _write(lambda: CTX["engine"].apply(ident, tags=tags)),
           "Checking that nothing changed since the review…", ident, target="serato", tags=tags)
    return jsonify(started=True)


@bp.post("/api/sync/undo")
def api_undo():
    d = _body()
    ident, keep = _known(d.get("id"), "journal.json"), d.get("keep_changes") is True
    _begin("undo", lambda: _write(lambda: CTX["engine"].restore(ident, keep_changes=keep)),
           "Undoing the sync…", ident, target="serato")
    return jsonify(started=True)


@bp.post("/api/sync/export")
def api_export():
    """Answers when the files are there. The page can show the progress, and stop it, as for any other job."""
    d = _body()
    if "id" in d:
        ident = _known(d["id"], "preview.json")
        job = _begin("export", lambda: _save_xml(ident), "Making the XML file…", ident, target="xml")
    elif d.get("target") == "m3u":
        source, selected = _source(d), _selected(d)
        job = _begin("export", lambda: _save_m3u(source, selected), "Making the playlist files…",
                     **_origin(d), target="m3u", selected=selected)
    else:
        raise Refused("Check the changes first, then save the XML file.")
    job["done"].wait()
    if job["status"] == "error":
        return jsonify(error=job["error"]), 409
    return jsonify(job["result"] if job["status"] == "done" else {"cancelled": True})


@bp.post("/api/sync/stop")
def api_stop():
    job = _running()
    if job is None or job["id"] != _body().get("id"):
        return jsonify(stopping=False)
    job["stopping"] = True
    # An operation forgets earlier stops as it starts, so one pressed just before that is asked for again.
    for _ in range(5):
        with CTX["lock"]:                # a stop must not reach the next job
            if _running() is not job:
                break
            CTX["engine"].request_stop()
        job["done"].wait(0.1)
    return jsonify(stopping=True)
