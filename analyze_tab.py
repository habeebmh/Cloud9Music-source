"""Analyze tab's web API: what can be analyzed (download folders, rekordbox playlists), batches, exports.

Kept apart from app.py: app.py only calls init(), passing in what this tab reads from the rest of the
app (where downloads go, the rekordbox library, the settings file).
"""
from __future__ import annotations

import os
import subprocess
import time
from pathlib import Path

from flask import Blueprint, jsonify, request, send_file

import beatgrid
import faults
import filefinder
import gridjobs
import hotcues
import mediain
import rbsend
import serato
import waveform

bp = Blueprint("analyze", __name__)
CTX: dict = {}
SKIP_FOLDERS = ("Sets", "Beat grids")
RECENT_FOLDERS = 6


def init(app, *, data_dir: Path, download_dir: Path, library, load_settings, save_settings,
         app_version: str = "") -> gridjobs.Batches:
    """`library()` returns (library object or None, its status dict)."""
    batches = gridjobs.Batches(gridjobs.GridStore(data_dir / "grids.db"))
    CTX.update(batches=batches, download_dir=download_dir, exports=download_dir / "Beat grids",
               library=library, load=load_settings, save=save_settings, version=app_version, data_dir=data_dir)
    app.register_blueprint(bp)
    return batches


def _saved_options() -> dict:
    o = beatgrid.normalize_options(CTX["load"]().get("grid_options"))
    saved = CTX["load"]().get("grid_options") or {}
    o["write_tags"] = bool(saved.get("write_tags"))
    o["hot_cues"] = saved.get("hot_cues") is not False
    return o


def _folder_entry(p: Path, label: str | None = None, recursive: bool = True) -> dict:
    files = gridjobs.audio_files(p, recursive=recursive)
    return {"path": str(p), "name": label or p.name, "tracks": len(files),
            "modified": max((f.stat().st_mtime for f in files), default=p.stat().st_mtime)}


def _folders() -> list[dict]:
    """Download folders, newest first, then folders you picked yourself."""
    root: Path = CTX["download_dir"]
    out, loose = [], []
    try:
        for p in root.iterdir():
            if p.is_dir() and p.name not in SKIP_FOLDERS and not p.name.startswith("."):
                out.append(_folder_entry(p))
        loose = gridjobs.audio_files(root, recursive=False)
    except OSError:                    # not there yet, or macOS said no: the rest of the list still shows
        pass
    out.sort(key=lambda f: -f["modified"])
    if loose:
        out.append(_folder_entry(root, "Main folder (files not in a subfolder)", recursive=False) | {"loose": True})
    picked = [f for f in CTX["load"]().get("grid_folders", []) if os.path.isdir(f)
              and not any(o["path"] == f for o in out)]
    for f in picked:
        out.append(_folder_entry(Path(f)) | {"picked": True})
    return [f for f in out if f["tracks"]]


def _node_tracks(lib) -> dict[str, list[str]]:
    """Track ids per playlist-tree node; a folder gets every track in the playlists under it (once each)."""
    nodes = getattr(lib, "nodes", None) or [dict(p, kind="playlist", depth=0, path=[]) for p in lib.playlists]
    out: dict[str, list[str]] = {}
    for i, n in enumerate(nodes):
        if n["kind"] != "folder":
            out[n["id"]] = [t for t in n["track_ids"] if t in lib.by_id]
            continue
        seen: dict[str, None] = {}
        for m in nodes[i + 1:]:
            if m["depth"] <= n["depth"]:
                break
            if m["kind"] != "folder":
                seen.update(dict.fromkeys(t for t in m["track_ids"] if t in lib.by_id))
        out[n["id"]] = list(seen)
    return out


def _playlists() -> tuple[list[dict], dict]:
    """rekordbox's sidebar as a flat, ordered list: folders, playlists and intelligent playlists."""
    lib, status = CTX["library"]()
    if lib is None:
        return [], status
    nodes = getattr(lib, "nodes", None) or [dict(p, kind="playlist", depth=0, path=[]) for p in lib.playlists]
    tracks = _node_tracks(lib)
    out = []
    for i, n in enumerate(nodes):
        ids = tracks.get(n["id"], [])
        if not ids and not n.get("note"):
            continue
        e = {"id": str(n["id"]), "name": n["name"], "kind": n["kind"], "depth": n["depth"], "path": n["path"],
             "tracks": len(ids), "on_disk": sum(1 for t in ids if lib.by_id[t].get("on_disk"))}
        if n.get("note"):
            e["note"] = n["note"]
        if n["kind"] == "folder":
            e["lists"] = 0          # playlists with tracks inside it, at any depth
            for m in nodes[i + 1:]:
                if m["depth"] <= n["depth"]:
                    break
                if m["kind"] != "folder" and tracks.get(m["id"]):
                    e["lists"] += 1
        out.append(e)
    return out, status


@bp.get("/api/grid/sources")
def sources():
    playlists, status = _playlists()
    lib = {k: status.get(k) for k in ("loaded", "kind", "live", "name", "note", "error", "tracks",
                                      "rekordbox_running")}
    return jsonify(folders=_folders(), playlists=playlists, library=lib, options=_saved_options(),
                   serato=serato.crates(), serato_running=serato.running(),
                   bpm_ranges=beatgrid.BPM_RANGES, exports=str(CTX["exports"]),
                   cue_palette=[{"color": c, "rgb": rgb} for c, rgb in hotcues.PALETTE])


@bp.post("/api/grid/choose-folder")
def choose_folder():
    again = (request.get_json(silent=True) or {}).get("path")
    if again:                                      # Open Recent: only a folder picked here before
        if again not in CTX["load"]().get("grid_folders", []) or not os.path.isdir(again):
            return jsonify(error="That folder isn't there any more. If it's on a drive, connect it and try again."), 404
        return _picked(again)
    script = ('POSIX path of (choose folder with prompt "Choose a folder of music" '
              'default location (path to music folder))')
    r = mediain.chooser(script)
    path = r.stdout.strip().rstrip("/")
    if r.returncode != 0 or not path or not Path(path).is_dir():
        return jsonify(cancelled=True)
    return _picked(path)


def _picked(path: str):
    s = CTX["load"]()
    recent = [path] + [f for f in s.get("grid_folders", []) if f != path]
    CTX["save"](s | {"grid_folders": recent[:RECENT_FOLDERS]})
    return jsonify(folder=_folder_entry(Path(path)) | {"picked": True})


def _items_for(src: dict) -> tuple[str, dict, list[dict]]:
    if src.get("kind") == "playlist":
        lib, _ = CTX["library"]()
        nodes = (getattr(lib, "nodes", None) or lib.playlists) if lib else []
        p = next((p for p in nodes if str(p.get("id")) == str(src.get("id"))), None)
        if p is None:
            raise ValueError("That playlist isn't in the rekordbox library any more. Refresh and pick it again.")
        items = []
        for tid in _node_tracks(lib).get(p["id"], []):
            t = lib.by_id[tid]
            items.append({"path": t.get("found_path") or t.get("path"), "xml_path": t.get("path"),
                          "title": t.get("title"), "artist": t.get("artist") or "", "rb_id": tid,
                          "rb_size": t.get("size"), "moved": bool(t.get("moved")), "unclear": bool(t.get("unclear"))})
        where = " › ".join((p.get("path") or []) + [p["name"]])
        kind = {"folder": "folder", "smart": "intelligent playlist"}.get(p.get("kind"), "playlist")
        label = f"rekordbox {kind} · {where}" if kind != "playlist" else f"rekordbox · {where}"
        return p["name"], {"kind": "playlist", "id": str(p.get("id")), "label": label}, items
    if src.get("kind") == "serato":
        name, paths = serato.crate_files(str(src.get("id") or ""))
        return name.split(" › ")[-1], {"kind": "serato", "id": src["id"], "label": f"Serato · {name}"}, [
            {"path": p, "xml_path": p, "title": None, "artist": ""} for p in paths]
    if src.get("kind") == "files":                 # opened from Finder, or picked in the welcome
        files = [p for p in dict.fromkeys(src.get("paths") or []) if isinstance(p, str)
                 and Path(p).suffix.lower() in gridjobs.AUDIO_EXTS and Path(p).is_file()][:500]
        name = Path(files[0]).stem if len(files) == 1 else f"{len(files)} opened songs"
        return name, {"kind": "files", "label": name}, [
            {"path": p, "xml_path": p, "title": None, "artist": ""} for p in files]
    folder = Path(src.get("path") or "")
    if not os.path.isdir(folder):
        raise ValueError("That folder isn't there any more. If it's on a drive, connect it and try again.")
    loose = folder == CTX["download_dir"]
    files = gridjobs.audio_files(folder, recursive=not loose)
    name = "Main folder" if loose else folder.name
    return name, {"kind": "folder", "path": str(folder), "label": name}, [
        {"path": str(f), "xml_path": str(f), "title": None, "artist": ""} for f in files]


@bp.post("/api/grid/start")
def start():
    data = request.get_json(silent=True) or {}
    options = data.get("options") or {}
    try:
        name, source, items = _items_for(data.get("source") or {})
    except ValueError as e:
        return jsonify(error=str(e)), 400
    if not items:
        return jsonify(error="Cloud9Music can't analyze that kind of file. Pick an MP3, WAV, AIFF, FLAC or M4A."
                       if source["kind"] == "files" else "There are no tracks to analyze there."), 400
    opts = beatgrid.normalize_options(options)
    if not (opts["bpm_grid"] or opts["key"] or opts["energy"] or opts["vocal"]):
        return jsonify(error="Pick at least one thing to analyze."), 400
    if source["kind"] == "files":
        options = options | {"write_tags": False}      # opening a song never changes its file
    else:
        CTX["save"](CTX["load"]() | {"grid_options": opts | {"write_tags": bool(options.get("write_tags")),
                                                          "hot_cues": options.get("hot_cues") is not False}})
    b = CTX["batches"].start(name, source, items, options, force=bool(data.get("force")))
    return jsonify(CTX["batches"].view(b["id"]))


@bp.get("/api/grid/batches")
def batches():
    return jsonify(batches=CTX["batches"].list(), busy=CTX["batches"].busy())


@bp.get("/api/grid/batch/<bid>")
def batch(bid):
    v = CTX["batches"].view(bid)
    return jsonify(v) if v else (jsonify(error="That analysis isn't in the list any more. Analyze the tracks again."), 404)


@bp.post("/api/grid/batch/<bid>/cancel")
def cancel(bid):
    b = CTX["batches"].cancel(bid)
    return (jsonify(CTX["batches"].view(bid)) if b else (jsonify(error="That analysis isn't in the list any more. Analyze the tracks again."), 404))


@bp.post("/api/grid/batch/<bid>/remove")
def remove(bid):
    return jsonify(removed=CTX["batches"].remove(bid))


@bp.post("/api/grid/batch/<bid>/export")
def export(bid):
    try:
        res = CTX["batches"].export_xml(bid, CTX["exports"], CTX["version"])
    except KeyError:
        return jsonify(error="That analysis isn't in the list any more. Analyze the tracks again."), 404
    except ValueError as e:
        return jsonify(error=str(e)), 400
    return jsonify(res)


def _rekordbox_db() -> str | None:
    """The rekordbox library this app reads (the live one rekordbox is set to use)."""
    lib, _ = CTX["library"]()
    if lib is not None and getattr(lib, "kind", "") == "rekordbox" and getattr(lib, "path", None):
        return lib.path
    import rekordbox
    return next((d["path"] for d in rekordbox.rekordbox_databases() if d["exists"]), None)


def _backups_view() -> dict:
    last = rbsend.list_backups(CTX["data_dir"])
    return {"running": rbsend.rekordbox_running(),
            "last": ({k: last[0][k] for k in ("created", "batch", "tracks")} if last else None)}


@bp.post("/api/grid/batch/<bid>/send-rekordbox")
def send_rekordbox(bid):
    """Write the batch's grids, phrases, BPM, key and cues straight into rekordbox's library."""
    b = CTX["batches"].batches.get(bid)
    if not b:
        return jsonify(error="That analysis isn't in the list any more. Analyze the tracks again."), 404
    if b["status"] in ("running", "writing tags"):
        return jsonify(error="Wait for the batch to finish first."), 400
    done = [it for it in b["items"] if it["status"] == "done" and it.get("result")]
    if not done:
        return jsonify(error="Nothing analyzed yet in this batch."), 400
    db = _rekordbox_db()
    if not db:
        return jsonify(error="Couldn't find your rekordbox library on this Mac."), 400
    try:
        rep = rbsend.send([it | {"size": CTX["batches"].store.size(it["path"])} for it in done], db, CTX["data_dir"], b["name"], bar1_cue=bool(b["options"].get("first_beat_cue")),
                          hot_cues=b["options"].get("hot_cues", True))
    except rbsend.SendError as e:
        return jsonify(error=str(e), **_backups_view()), 409
    except Exception as e:  # noqa: BLE001 - nothing was written (the send rolls back); say what happened
        return jsonify(error=f"Couldn't write to rekordbox's library: {faults.report(e).rstrip('.')}. Nothing was changed."), 500
    rep["at"] = time.time()
    b["sent"] = rep
    return jsonify(rep | _backups_view())


@bp.post("/api/grid/batch/<bid>/send-serato")
def send_serato(bid):
    """Write the batch's grids (locked), cues, loops, BPM and key into the files' tags, where Serato reads them."""
    b = CTX["batches"].batches.get(bid)
    if not b:
        return jsonify(error="That analysis isn't in the list any more. Analyze the tracks again."), 404
    if b["status"] in ("running", "writing tags"):
        return jsonify(error="Wait for the batch to finish first."), 400
    done = [it for it in b["items"] if it["status"] == "done" and it.get("result")]
    if not done:
        return jsonify(error="Nothing analyzed yet in this batch."), 400
    try:
        rep = serato.send_analysis(done, CTX["data_dir"], hot_cues=b["options"].get("hot_cues", True))
    except serato.SendError as e:
        return jsonify(error=str(e)), 409
    b["sent_serato"] = rep
    return jsonify(rep)


@bp.post("/api/grid/serato/undo")
def serato_undo():
    try:
        res = serato.undo(CTX["data_dir"])
    except serato.SendError as e:
        return jsonify(error=str(e)), 409
    if res.get("kind") == "analysis":
        for b in CTX["batches"].batches.values():
            b.pop("sent_serato", None)
    return jsonify(res)


@bp.get("/api/grid/rekordbox")
def rekordbox_state():
    return jsonify(_backups_view())


@bp.post("/api/grid/rekordbox/undo")
def rekordbox_undo():
    try:
        res = rbsend.undo(CTX["data_dir"])
    except rbsend.SendError as e:
        return jsonify(error=str(e), **_backups_view()), 409
    for b in CTX["batches"].batches.values():
        b.pop("sent", None)
    return jsonify(res | _backups_view())


@bp.post("/api/grid/batch/<bid>/write-tags")
def tags(bid):
    if bid not in CTX["batches"].batches:
        return jsonify(error="That analysis isn't in the list any more. Analyze the tracks again."), 404
    return jsonify(CTX["batches"].write_tags(bid))


def _batch_file(bid: str, i: int) -> tuple[str | None, str]:
    """The file of track i in a batch (only files a batch holds can be played), or None and why not."""
    gone = "That file isn't there any more (moved, renamed, or its drive was unplugged)."
    b = CTX["batches"].batches.get(bid)
    if not b or not (0 <= i < len(b["items"])):
        return None, gone
    path = b["items"][i].get("path")
    if filefinder.usable(path):
        return path, ""
    return None, str(filefinder.InCloud()) if path and os.path.isfile(path) else gone


@bp.get("/api/grid/batch/<bid>/track/<int:i>/audio")
def track_audio(bid, i):
    """The track's audio for the player (with byte ranges, so it can seek)."""
    path, why = _batch_file(bid, i)
    if not path:
        return jsonify(error=why), 404
    return send_file(path, conditional=True, max_age=0)


@bp.get("/api/grid/batch/<bid>/track/<int:i>/wave")
def track_wave(bid, i):
    path, why = _batch_file(bid, i)
    if not path:
        return jsonify(error=why), 404
    try:
        return jsonify(waveform.get(path, Path(path).stat().st_mtime))
    except Exception as e:  # noqa: BLE001 - an unreadable file: say so in the player
        return jsonify(error=f"Couldn't read the audio: {faults.report(e)}"), 500


@bp.post("/api/grid/batch/<bid>/track/<int:i>/snap")
def track_snap(bid, i):
    """The kick nearest {t}, for a song at {bpm}: {t} (null when there's no clear one). Changes nothing."""
    path, why = _batch_file(bid, i)
    if not path:
        return jsonify(error=why), 404
    data = request.get_json(silent=True) or {}
    try:
        t, bpm = float(data["t"]), float(data["bpm"])
        if not (0 <= t < 86400 and 40 <= bpm <= 499):
            raise ValueError
    except (KeyError, TypeError, ValueError):
        return jsonify(error="Pause near a kick and try again."), 400
    try:
        return jsonify(t=waveform.snap(path, Path(path).stat().st_mtime, t, bpm))
    except Exception as e:  # noqa: BLE001 - an unreadable file: say so in the player
        return jsonify(error=f"Couldn't read the audio: {faults.report(e)}"), 500


@bp.get("/api/grid/batch/<bid>/track/<int:i>")
def track_view(bid, i):
    b = CTX["batches"].batches.get(bid)
    if not b or not (0 <= i < len(b["items"])):
        return jsonify(error="That track isn't in this analysis any more. Analyze it again."), 404
    return jsonify(CTX["batches"]._item_view(b["items"][i]))


@bp.post("/api/grid/batch/<bid>/track/<int:i>/grid")
def track_grid(bid, i):
    """Save a corrected grid {start, bpm, beat} for a track, or {reset: true} for the analyzed one."""
    data = request.get_json(silent=True) or {}
    try:
        it = CTX["batches"].edit_grid(bid, i, None if data.get("reset") else data)
    except KeyError:
        return jsonify(error="That track isn't in this analysis any more. Analyze it again."), 404
    except (ValueError, TypeError) as e:
        return jsonify(error=str(e)), 400
    return jsonify(CTX["batches"]._item_view(it))


@bp.post("/api/grid/batch/<bid>/track/<int:i>/phrases")
def track_phrases(bid, i):
    """Save hand-placed phrases {phrases: [{start, kind}, ...]}, or {reset: true} for the worked-out ones."""
    data = request.get_json(silent=True) or {}
    try:
        it = CTX["batches"].edit_phrases(bid, i, None if data.get("reset") else data.get("phrases") or [])
    except KeyError:
        return jsonify(error="That track isn't in this analysis any more. Analyze it again."), 404
    except (ValueError, TypeError) as e:
        return jsonify(error=str(e)), 400
    return jsonify(CTX["batches"]._item_view(it))


@bp.post("/api/grid/batch/<bid>/track/<int:i>/cues")
def track_cues(bid, i):
    """Save hot cues changed by hand {cues: [{pad, start, name, color}, ...]}, or {reset: true} for the automatic ones."""
    data = request.get_json(silent=True) or {}
    try:
        it = CTX["batches"].edit_cues(bid, i, None if data.get("reset") else data.get("cues") or [])
    except KeyError:
        return jsonify(error="That track isn't in this analysis any more. Analyze it again."), 404
    except (ValueError, TypeError) as e:
        return jsonify(error=str(e)), 400
    return jsonify(CTX["batches"]._item_view(it))


@bp.post("/api/grid/reveal")
def reveal():
    """Show an exported file in Finder (only files this tab wrote)."""
    p = Path((request.get_json(silent=True) or {}).get("path") or "")
    if p.parent != CTX["exports"] or not p.is_file():
        return jsonify(error="That file isn't there any more (moved, renamed, or its drive was unplugged)."), 404
    subprocess.run(["open", "-R", str(p)])
    return jsonify(ok=True)


@bp.post("/api/grid/open-exports")
def open_exports():
    CTX["exports"].mkdir(parents=True, exist_ok=True)
    subprocess.run(["open", str(CTX["exports"])])
    return jsonify(ok=True)
