"""Analyze tab: batches of tracks run through beatgrid.py, their saved results, and the rekordbox export.

Works on its own, apart from the Playlists tab's analysis: its own results database (grids.db), its own
worker processes. A batch is a download folder or a rekordbox playlist, analyzed with one set of options.

Results are kept per file (path + size + modification time) and per set of options, so analyzing the same
folder again with the same options is instant unless you ask to analyze again.
"""
from __future__ import annotations

import html
import json
import math
import os
import re
import sqlite3
import threading
import time
import urllib.parse
import uuid
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from pathlib import Path

import beatgrid
import faults
import filefinder
import hotcues
from analysis import AUDIO_EXTS, _exit_with_parent, read_tags, write_tags

FINAL = ("done", "error", "missing", "cancelled")


class GridStore:
    def __init__(self, path: Path):
        self.path = path
        self.lock = threading.Lock()
        with self._db() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS results (
                path TEXT, opts TEXT, size INTEGER, mtime REAL, result TEXT, analyzed_at REAL,
                PRIMARY KEY (path, opts))""")
            # grids you corrected in the player: per file, whatever options it is analyzed with
            db.execute("""CREATE TABLE IF NOT EXISTS edits (
                path TEXT PRIMARY KEY, size INTEGER, mtime REAL, patch TEXT, edited_at REAL)""")

    def _db(self):
        db = sqlite3.connect(self.path, timeout=30)
        db.row_factory = sqlite3.Row
        return db

    def get(self, path: str, opts: str, size: int, mtime: float) -> dict | None:
        with self._db() as db:
            r = db.execute("SELECT result FROM results WHERE path=? AND opts=? AND size=? AND abs(mtime-?)<=1",
                           (path, opts, size, mtime)).fetchone()
        return json.loads(r["result"]) if r else None

    def put(self, path: str, opts: str, size: int, mtime: float, result: dict) -> None:
        with self.lock, self._db() as db:
            db.execute("INSERT OR REPLACE INTO results VALUES (?,?,?,?,?,?)",
                       (path, opts, size, mtime, json.dumps(result), time.time()))

    def size(self, path: str) -> int | None:
        """The file's size when it was last analyzed (kept right when the app writes its tags)."""
        with self.lock, self._db() as db:
            r = db.execute("SELECT size FROM results WHERE path=? ORDER BY analyzed_at DESC LIMIT 1", (path,)).fetchone()
        return r[0] if r else None

    def file_changed(self, path: str, before: os.stat_result) -> None:
        """We wrote tags into the file: the audio is still the same, so every result and edit that was right for the
        file as it was `before` still is."""
        st = os.stat(path)
        with self.lock, self._db() as db:
            for table in ("results", "edits"):
                db.execute(f"UPDATE {table} SET size=?, mtime=? WHERE path=? AND size=? AND abs(mtime-?)<=1",
                           (st.st_size, st.st_mtime, path, before.st_size, before.st_mtime))

    def get_edit(self, path: str, size: int, mtime: float) -> dict | None:
        with self._db() as db:
            r = db.execute("SELECT patch FROM edits WHERE path=? AND size=? AND abs(mtime-?)<=1",
                           (path, size, mtime)).fetchone()
        return json.loads(r["patch"]) if r else None

    def put_edit(self, path: str, size: int, mtime: float, patch: dict | None) -> None:
        with self.lock, self._db() as db:
            if patch is None:
                db.execute("DELETE FROM edits WHERE path=?", (path,))
            else:
                db.execute("INSERT OR REPLACE INTO edits VALUES (?,?,?,?,?)",
                           (path, size, mtime, json.dumps(patch), time.time()))


def audio_files(folder: Path, recursive: bool = True) -> list[Path]:
    it = folder.rglob("*") if recursive else folder.iterdir()
    out = []
    for p in it:
        if p.suffix.lower() in AUDIO_EXTS and not p.name.startswith(".") and p.is_file():
            out.append(p)
    return sorted(out, key=lambda p: str(p).lower())


class Batches:
    def __init__(self, store: GridStore, workers: int | None = None):
        self.store = store
        self.workers = workers or max(1, min(4, (os.cpu_count() or 4) - 2))
        self.pool = ThreadPoolExecutor(max_workers=self.workers)
        self.edits = ThreadPoolExecutor(max_workers=1)       # phrases redone after an edit: never behind a batch
        self.procs: ProcessPoolExecutor | None = None
        self.lock = threading.Lock()
        self.batches: dict[str, dict] = {}

    # ---------------------------------------------------------------- running
    def start(self, name: str, source: dict, items: list[dict], options: dict, force: bool = False) -> dict:
        opts = beatgrid.normalize_options(options)
        opts["write_tags"] = bool((options or {}).get("write_tags"))      # what to do once it's finished
        opts["hot_cues"] = (options or {}).get("hot_cues") is not False     # auto hot cues in the send / export
        b = {"id": uuid.uuid4().hex[:10], "name": name, "source": source, "options": opts,
             "opts_key": beatgrid.options_key(opts), "force": bool(force), "created": time.time(),
             "finished": None, "status": "running", "tags": None, "export": None,
             "items": [dict(it, i=i, status="queued", result=None, error=None, cached=False, hot_cues=opts["hot_cues"])
                       for i, it in enumerate(items)]}
        with self.lock:
            self.batches[b["id"]] = b
        for it in b["items"]:
            self.pool.submit(self._run, b, it)
        if not items:
            self._finish(b)
        return b

    def _analyze(self, path: str, opts: dict) -> dict:
        try:
            if self.procs is None:
                self.procs = ProcessPoolExecutor(max_workers=self.workers + 1, initializer=_exit_with_parent,
                                                 initargs=(os.getpid(),))
            return self.procs.submit(beatgrid.analyze, path, opts).result(timeout=600)
        except BrokenProcessPool:
            self.procs = None
            return beatgrid.analyze(path, opts)          # analyze in this process instead

    def _run(self, b: dict, it: dict) -> None:
        try:
            if b["status"] == "cancelled":
                it["status"] = "cancelled"
                return
            path = it["path"]
            if it.get("unclear"):
                it.update(status="error", error=f"Not used: {filefinder.UNCLEAR}.")
                return
            if not filefinder.usable(path):
                it.update(status="missing", error="The file isn't on this Mac or a connected drive.")
                return
            st = os.stat(path)
            if filefinder.cut_off(st.st_size, it.get("rb_size")):
                it.update(status="error", error="The file is cut off (an incomplete copy). Copy it again.")
                return
            if not it.get("title"):
                tags = read_tags(path)
                it.update(title=tags["title"], artist=tags["artist"] or "")
            cached = None if b["force"] else self.store.get(path, b["opts_key"], st.st_size, st.st_mtime)
            if cached:
                it.update(status="done", result=self._with_edit(it, cached, st), cached=True)
                return
            it["status"] = "analyzing"
            try:
                res = self._analyze(path, b["options"])
            except Exception as e:  # noqa: BLE001
                it.update(status="error", error=f"Couldn't analyze: {faults.report(e)}")
                return
            self.store.put(path, b["opts_key"], st.st_size, st.st_mtime, res)
            it.update(status="done", result=self._with_edit(it, res, st))
        except Exception as e:  # noqa: BLE001 - else the pool drops the error and the batch never finishes
            it.update(status="error", error=f"Couldn't analyze: {faults.report(e)}")
        finally:
            if all(x["status"] in FINAL for x in b["items"]) and b["status"] == "running":
                self._finish(b)

    # ---------------------------------------------------------------- your edits
    # Per file, one patch: a corrected grid (GRID_KEYS, grid_edited, version), the phrases and vocals worked out
    # again on it (STRUCT_KEYS), and/or phrases you placed by hand (phrases, phrases_edited). Hand-placed phrases
    # win over worked-out ones, and survive later grid edits.
    GRID_KEYS = ("sections", "bpm", "bpm_min", "bpm_max", "variable", "downbeat", "grid_notes")
    STRUCT_KEYS = ("phrases", "vocals", "vocal_share", "has_vocals")
    KINDS = ("Intro", "Up", "Chorus", "Down", "Outro")

    @classmethod
    def _apply(cls, base: dict, patch: dict | None) -> dict:
        if not patch:
            return base
        keep = [k for k in cls.GRID_KEYS if k in patch] + [k for k in cls.STRUCT_KEYS if k in patch and k in base]
        out = dict(base, **{k: patch[k] for k in keep}, edited=bool(patch.get("grid_edited")),
                   phrases_edited=bool(patch.get("phrases_edited")), cues_edited=bool(patch.get("cues_edited")))
        if patch.get("cues_edited"):
            out["cues"] = patch.get("cues") or []
        return out

    def _with_edit(self, it: dict, result: dict, st) -> dict:
        """The result with your edits on top."""
        patch = self.store.get_edit(it["path"], st.st_size, st.st_mtime)
        it["edited"] = bool(patch and patch.get("grid_edited"))
        it["phrases_edited"] = bool(patch and patch.get("phrases_edited"))
        it["cues_edited"] = bool(patch and patch.get("cues_edited"))
        if not patch:
            return result
        it["orig_result"] = result
        return self._apply(result, patch)

    def _refresh(self, path: str, patch: dict | None, restructuring: bool | None = None) -> None:
        """Every item holding this file shows the analysis with `patch` on top."""
        for it in self._items_for_path(path):
            if it["status"] != "done" or not it.get("result"):
                continue
            base = it.get("orig_result") or it["result"]
            it["orig_result"] = base
            it["result"] = self._apply(base, patch)
            it["edited"] = bool(patch and patch.get("grid_edited"))
            it["phrases_edited"] = bool(patch and patch.get("phrases_edited"))
            it["cues_edited"] = bool(patch and patch.get("cues_edited"))
            if restructuring is not None:
                it["restructuring"] = restructuring

    def _item(self, bid: str, i: int):
        b = self.batches.get(bid)
        if not b or not (0 <= i < len(b["items"])):
            raise KeyError(bid)
        it = b["items"][i]
        if it["status"] != "done" or not it.get("result"):
            raise ValueError("This track hasn't been analyzed yet.")
        return it, os.stat(it["path"]), it.get("orig_result") or it["result"]

    SMALL_MOVE = 0.03       # a grid moved less than this (seconds) keeps its phrases and vocals: they move with it

    @staticmethod
    def _moved(a: dict | None, b: dict) -> float | None:
        """How far grid b sits from grid a, in seconds, when only the position differs (same BPM, same bar 1)."""
        if not a or abs(a["bpm"] - b["bpm"]) > 0.0005:
            return None
        period = 60.0 / b["bpm"]
        beats = round((b["start"] - a["start"]) / period)
        return b["start"] - a["start"] - beats * period if (b["beat"] - a["beat"] - beats) % 4 == 0 else None

    def _slide(self, it: dict, orig: dict, current: dict, section: dict, duration: float) -> dict | None:
        """After a small nudge: the phrases and vocals moved with the grid. None when they need working out again
        (a bigger move, another BPM or bar 1, or many nudges that add up)."""
        r, hand = it["result"], bool(current.get("phrases_edited"))
        want = [k for k in self.STRUCT_KEYS if k in orig and not (k == "phrases" and hand)]
        now = r.get("sections") or []
        if not current.get("grid_edited"):
            made_on = now[0] if len(now) == 1 else None
        else:                                                   # edits saved by older versions: no struct_grid
            made_on = current.get("struct_grid") or (now[0] if all(k in current for k in want) else None)
        total = self._moved(made_on, section)
        if it.get("restructuring") or total is None or abs(total) > self.SMALL_MOVE:
            return None
        by, period = self._moved(now[0], section), 60.0 / section["bpm"]
        if by is None:
            return None

        def at(t: float) -> float:
            return round(max(0.0, min(duration, t + by)), 3)
        out = {k: r[k] for k in want if k in r}
        if "phrases" in out:
            out["phrases"] = [dict(p, start=at(p["start"]), end=at(p["end"]),
                                   beat=max(1, round((at(p["start"]) - section["start"]) / period) + 1))
                              for p in out["phrases"]]
        if "vocals" in out:
            out["vocals"] = [dict(v, start=at(v["start"]), end=at(v["end"])) for v in out["vocals"]]
        return out | {"struct_grid": {k: made_on[k] for k in ("start", "bpm", "beat")}}

    def edit_grid(self, bid: str, i: int, grid: dict | None) -> dict:
        """Save a corrected grid ({start, bpm, beat}: the first beat, the BPM, and which beat of the bar it is) for
        track i, or put back the analyzed one (grid None). Phrases (unless placed by hand) and vocals move along
        with a small nudge; after a bigger change they are redone on it in the background."""
        it, st, orig = self._item(bid, i)
        current = self.store.get_edit(it["path"], st.st_size, st.st_mtime) or {}
        manual = {k: current[k] for k in ("phrases", "phrases_edited") if current.get("phrases_edited")}
        manual |= {k: current[k] for k in ("cues", "cues_edited") if current.get("cues_edited")}
        if grid is None:
            patch = manual or None
            self.store.put_edit(it["path"], st.st_size, st.st_mtime, patch)
            self._refresh(it["path"], patch, restructuring=False)
            return it
        bpm = float(grid["bpm"])
        if not (40 <= bpm <= 499):
            raise ValueError("The BPM has to be between 40 and 499.")
        period = 60.0 / bpm
        start, beat = float(grid["start"]), int(grid.get("beat") or 1)
        steps = math.floor(start / period + 1e-9)               # first beat at or after 0
        start -= steps * period
        beat = (beat - 1 - steps) % 4 + 1
        duration = float(orig.get("duration") or 0)
        section = {"start": round(start, 4), "end": round(duration, 3), "bpm": round(bpm, 3), "beat": beat,
                   "fit_ms": None, "bar_confidence": None, "reason": None, "edited": True}
        patch = {"sections": [section], "bpm": round(bpm, 3), "bpm_min": round(bpm, 3), "bpm_max": round(bpm, 3),
                 "variable": False, "downbeat": round(start + ((5 - beat) % 4) * period, 4), "grid_notes": [],
                 "grid_edited": True, "version": time.time(), **manual}
        slid = self._slide(it, orig, current, section, duration)
        patch.update(slid or {})
        self.store.put_edit(it["path"], st.st_size, st.st_mtime, patch)
        self._refresh(it["path"], patch, restructuring=slid is None)
        if slid is not None:
            return it
        self.edits.submit(self._restructure, it["path"], patch, duration)
        return it

    def edit_phrases(self, bid: str, i: int, phrases: list[dict] | None) -> dict:
        """Save phrases placed by hand ([{start, kind}], in any order) for track i, or put back the worked-out ones
        (phrases None). Starts are kept as given (the player snaps them to bars); each phrase runs to the next."""
        it, st, orig = self._item(bid, i)
        if "phrases" not in orig:
            raise ValueError("This track was analyzed without phrases. Analyze it again with Phrase ticked.")
        current = self.store.get_edit(it["path"], st.st_size, st.st_mtime) or {}
        patch = {k: v for k, v in current.items() if k not in ("phrases", "phrases_edited")}
        duration = float(orig.get("duration") or 0)
        if phrases is None:
            if patch.get("grid_edited"):                        # worked out again on your grid
                patch["version"] = time.time()
                patch.pop("struct_grid", None)
                self.store.put_edit(it["path"], st.st_size, st.st_mtime, patch)
                self._refresh(it["path"], patch, restructuring=True)
                self.edits.submit(self._restructure, it["path"], patch, duration)
            else:
                patch = {k: v for k, v in patch.items() if k not in self.STRUCT_KEYS} or None
                self.store.put_edit(it["path"], st.st_size, st.st_mtime, patch)
                self._refresh(it["path"], patch)
            return it
        clean = []
        for p in sorted(phrases, key=lambda p: float(p["start"])):
            kind = str(p.get("kind"))
            if kind not in self.KINDS:
                raise ValueError(f"Unknown phrase: {kind}")
            t = max(0.0, min(duration, float(p["start"])))
            if clean and t - clean[-1]["start"] < 0.5:
                raise ValueError("Two phrases can't start at the same place.")
            clean.append({"start": round(t, 3), "kind": kind})
        if not clean:
            raise ValueError("A track needs at least one phrase.")
        grid = (patch.get("sections") or orig.get("sections") or [{}])[0]
        period = 60.0 / float(grid.get("bpm") or 120.0)
        first = float(grid.get("start") or 0.0)
        for k, p in enumerate(clean):
            p["end"] = clean[k + 1]["start"] if k + 1 < len(clean) else round(duration, 3)
            p["bars"] = max(1, round((p["end"] - p["start"]) / (4 * period)))
            p["beat"] = max(1, round((p["start"] - first) / period) + 1)
        patch.update(phrases=clean, phrases_edited=True)
        self.store.put_edit(it["path"], st.st_size, st.st_mtime, patch)
        self._refresh(it["path"], patch)
        return it

    def edit_cues(self, bid: str, i: int, cues: list[dict] | None) -> dict:
        """Save hot cues placed, moved, renamed, recoloured or deleted by hand for track i ([{pad, start, name,
        color}]), or go back to the automatic ones (cues None)."""
        it, st, orig = self._item(bid, i)
        current = self.store.get_edit(it["path"], st.st_size, st.st_mtime) or {}
        patch = {k: v for k, v in current.items() if k not in ("cues", "cues_edited")}
        if cues is not None:
            patch.update(cues=hotcues.clean(cues, float(orig.get("duration") or 0)), cues_edited=True)
        patch = patch or None
        self.store.put_edit(it["path"], st.st_size, st.st_mtime, patch)
        self._refresh(it["path"], patch)
        return it

    def _items_for_path(self, path: str) -> list[dict]:
        return [it for b in self.batches.values() for it in b["items"] if it.get("path") == path]

    def _restructure(self, path: str, patch: dict, duration: float) -> None:
        """Phrases and vocals again, on the corrected bars (phrases you placed by hand are kept)."""
        import structure

        def outdated(cur):                                      # edited again since: that run will finish it
            return not cur or cur.get("version") != patch["version"]
        try:
            st = os.stat(path)
            if outdated(self.store.get_edit(path, st.st_size, st.st_mtime)):
                return
        except OSError:
            return
        try:
            filefinder.must_be_here(path)
            if self.procs is None:
                self.procs = ProcessPoolExecutor(max_workers=self.workers + 1, initializer=_exit_with_parent,
                                                 initargs=(os.getpid(),))
            res = self.procs.submit(structure.reanalyze, path, patch["sections"], duration).result(timeout=600)
        except Exception:  # noqa: BLE001 - keep the old phrases rather than none
            res = {}
        try:
            st = os.stat(path)
        except OSError:
            return
        current = self.store.get_edit(path, st.st_size, st.st_mtime)
        if outdated(current):
            return
        keys = [k for k in self.STRUCT_KEYS if k in res and not (k == "phrases" and current.get("phrases_edited"))]
        current.update({k: res[k] for k in keys})
        if res:
            current["struct_grid"] = {k: patch["sections"][0][k] for k in ("start", "bpm", "beat")}
        self.store.put_edit(path, st.st_size, st.st_mtime, current)
        self._refresh(path, current, restructuring=False)

    def _finish(self, b: dict) -> None:
        with self.lock:
            if b["status"] != "running":
                return
            b["status"] = "writing tags" if b["options"].get("write_tags") else "done"
        if b["options"].get("write_tags"):
            b["tags"] = self.write_tags(b["id"])
        b["status"], b["finished"] = "done", time.time()

    def cancel(self, bid: str) -> dict | None:
        b = self.batches.get(bid)
        if not b:
            return None
        if b["status"] == "running":
            b["status"] = "cancelled"
            for it in b["items"]:
                if it["status"] == "queued":
                    it["status"] = "cancelled"
            b["finished"] = time.time()
        return b

    def remove(self, bid: str) -> bool:
        with self.lock:
            b = self.batches.get(bid)
            if not b or b["status"] in ("running", "writing tags"):
                return False
            del self.batches[bid]
            return True

    def shutdown(self) -> None:
        for b in self.batches.values():
            if b["status"] == "running":
                b["status"] = "cancelled"
        self.edits.shutdown(wait=False, cancel_futures=True)
        procs, self.procs = self.procs, None
        if procs is None:
            return
        for p in list(getattr(procs, "_processes", {}).values()):
            try:
                p.terminate()
            except Exception:  # noqa: BLE001
                pass
        procs.shutdown(wait=False, cancel_futures=True)

    # ---------------------------------------------------------------- output
    def write_tags(self, bid: str) -> dict:
        """BPM and key into each file's tags (the tempo that covers most of the track), over any it already has."""
        b = self.batches.get(bid)
        written, failed = 0, []
        for it in (b or {}).get("items", []):
            r = it.get("result")
            if it["status"] != "done" or not r or not (r.get("bpm") or r.get("key")):
                continue
            try:
                before = os.stat(it["path"])
                write_tags(it["path"], r.get("bpm"), r.get("key"), None)
                written += 1
                self.store.file_changed(it["path"], before)
            except Exception as e:  # noqa: BLE001
                failed.append(f"{Path(it['path']).name}: {str(e)[:80]}")
        out = {"written": written, "failed": failed}
        if b is not None:
            b["tags"] = out
        return out

    def export_xml(self, bid: str, folder: Path, app_version: str = "") -> dict:
        b = self.batches.get(bid)
        if not b:
            raise KeyError(bid)
        done = [it for it in b["items"] if it["status"] == "done" and it.get("result")]
        if not done:
            raise ValueError("Nothing analyzed yet in this batch.")
        sure, others = [], []
        for it in done:                                      # importing writes to the entry at `xml_path`
            (sure if self._is_the_song(it) else others).append(it)
        if not sure:
            raise ValueError(f"Nothing was exported: {filefinder.MAYBE_ANOTHER}.")
        res = export_grids(b["name"], sure, folder, cue=b["options"].get("first_beat_cue"),
                           app_version=app_version, hot_cues=b["options"].get("hot_cues", True))
        res["skipped"] = [{"title": it.get("title") or Path(it["path"]).stem, "why": filefinder.MAYBE_ANOTHER}
                          for it in others]
        b["export"] = res
        return res

    def _is_the_song(self, it: dict) -> bool:
        recorded = {"path": it.get("xml_path") or it["path"], "size": it.get("rb_size")}
        return filefinder.is_the_song(it["path"], self.store.size(it["path"]), recorded, it.get("moved"))

    # ---------------------------------------------------------------- views
    @staticmethod
    def _item_view(it: dict) -> dict:
        r = it.get("result") or {}
        return {"i": it["i"], "title": it.get("title") or Path(it.get("path") or "").stem,
                "artist": it.get("artist") or "", "path": it.get("path"), "status": it["status"],
                "error": it.get("error"), "cached": it.get("cached"), "edited": bool(it.get("edited")),
                "phrases_edited": bool(it.get("phrases_edited")), "cues_edited": bool(it.get("cues_edited")),
                "cues": cues_of(r, it.get("hot_cues", True)) if it.get("status") == "done" else [],
                "hot_cues": it.get("hot_cues", True),
                "restructuring": bool(it.get("restructuring")), "rb_shift": r.get("rb_shift") or 0.0,
                **{k: r.get(k) for k in ("bpm", "bpm_min", "bpm_max", "variable", "sections", "downbeat",
                                          "key", "camelot", "energy", "duration", "grid_notes", "phrases",
                                          "vocals", "vocal_share", "has_vocals")}}

    def view(self, bid: str, full: bool = True) -> dict | None:
        b = self.batches.get(bid)
        if not b:
            return None
        counts: dict[str, int] = {}
        for it in b["items"]:
            counts[it["status"]] = counts.get(it["status"], 0) + 1
        out = {k: b[k] for k in ("id", "name", "source", "options", "created", "finished", "status", "tags",
                                 "export")}
        out["sent"] = b.get("sent")
        out["sent_serato"] = b.get("sent_serato")
        out["counts"] = counts
        out["total"] = len(b["items"])
        out["variable"] = sum(1 for it in b["items"] if (it.get("result") or {}).get("variable"))
        if full:
            out["items"] = [self._item_view(it) for it in b["items"]]
        return out

    def list(self) -> list[dict]:
        """Newest first, without their track lists (ask for one batch's with view())."""
        return [self.view(bid, full=False) for bid in sorted(self.batches, key=lambda k: -self.batches[k]["created"])]

    def busy(self) -> bool:
        return any(b["status"] in ("running", "writing tags") for b in self.batches.values())


def cues_of(r: dict, auto: bool = True) -> list[dict]:
    """The track's hot cues: yours if you changed them, otherwise the automatic ones.
    auto: the batch's "Hot cues" box. Off: only cues you placed or changed. Automatic ones that were saved along
    with a change of yours (every edit saves all the pads) are left out too."""
    if not r.get("cues_edited"):
        return hotcues.auto(r) if auto else []
    if auto:
        return list(r["cues"])
    mark = lambda c: (c["pad"], round(c["start"], 2), c.get("name") or "", c.get("color"), c.get("end"))  # noqa: E731
    untouched = {mark(c) for c in hotcues.auto(r)}
    return [c for c in r["cues"] if mark(c) not in untouched]


# -------------------------------------------------------------- rekordbox XML
def _loc(path: str) -> str:
    return "file://localhost" + urllib.parse.quote(path, safe="/()&',!-_.~@")


def _kind(path: str) -> str:
    ext = Path(path).suffix.lower().lstrip(".")
    return {"mp3": "MP3 File", "m4a": "M4A File", "wav": "WAV File", "aif": "AIFF File", "aiff": "AIFF File",
            "flac": "FLAC File"}.get(ext, f"{ext.upper()} File")


def _structure_cues(r: dict, shift: float = 0.0) -> list[str]:
    """Memory cues for the phrases (named and coloured like rekordbox's phrases, "- vocal" when a voice runs
    through most of it), or, without phrases, one "Vocal" cue where each vocal stretch starts."""
    from structure import KIND_COLOURS
    vocals = r.get("vocals") or []

    def vocal_share(a: float, b: float) -> float:
        hit = sum(max(0.0, min(b, v["end"]) - max(a, v["start"])) for v in vocals)
        return hit / max(1e-6, b - a)

    out = []
    for p in r.get("phrases") or []:
        name = p["kind"] + (" - vocal" if vocal_share(p["start"], p["end"]) >= 0.5 else "")
        red, green, blue = KIND_COLOURS.get(p["kind"], (0x80, 0x80, 0x80))
        out.append(f'      <POSITION_MARK Name="{name}" Type="0" Start="{max(0.0, p["start"] + shift):.3f}" Num="-1" '
                   f'Red="{red}" Green="{green}" Blue="{blue}"/>')
    if not r.get("phrases"):
        for v in vocals:
            out.append(f'      <POSITION_MARK Name="Vocal" Type="0" Start="{max(0.0, v["start"] + shift):.3f}" Num="-1" '
                       f'Red="230" Green="60" Blue="200"/>')
    return out


def export_grids(name: str, items: list[dict], folder: Path, cue: bool = False, app_version: str = "",
                 hot_cues: bool = True) -> dict:
    """rekordbox XML with each track's beat grid (a TEMPO mark: one steady BPM from the first beat), the BPM and
    key, memory cues for the phrases (or for where the vocals start), and optionally a memory cue on bar 1.

    Each track's Location is the path rekordbox knows it by (`xml_path`), so importing updates that track."""
    folder.mkdir(parents=True, exist_ok=True)
    safe = re.sub(r'[<>:"/\\|?*]', "_", name).strip() or "Beat grids"
    xml_path = folder / f"{safe} ({time.strftime('%Y-%m-%d %H.%M')}).xml"
    q = lambda v: html.escape(str(v if v is not None else ""), quote=True)  # noqa: E731
    lines = ['<?xml version="1.0" encoding="UTF-8"?>', '<DJ_PLAYLISTS Version="1.0.0">',
             f'  <PRODUCT Name="Cloud9Music" Version="{q(app_version or "1.0")}" Company="Cloud9Music"/>',
             f'  <COLLECTION Entries="{len(items)}">']
    variable = 0
    for n, it in enumerate(items, 1):
        r = it["result"]
        loc = it.get("xml_path") or it["path"]
        attrs = (f'TrackID="{n}" Name="{q(it.get("title"))}" Artist="{q(it.get("artist"))}" '
                 f'Kind="{_kind(loc)}" TotalTime="{int(r.get("duration") or 0)}"')
        if r.get("bpm"):
            attrs += f' AverageBpm="{r["bpm"]:.2f}"'
        if r.get("key"):
            attrs += f' Tonality="{q(r["key"])}"'
        attrs += f' Location="{q(_loc(loc))}"'
        children = []
        sh = float(r.get("rb_shift") or 0.0)        # MP3s: rekordbox's decoder starts this much later
        for s in r.get("sections") or []:
            children.append(f'      <TEMPO Inizio="{max(0.0, s["start"] + sh):.3f}" Bpm="{s["bpm"]:.2f}" '
                            f'Metro="4/4" Battito="{int(s["beat"])}"/>')
        children += _structure_cues(r, sh)
        phrase_starts = [p["start"] for p in r.get("phrases") or []]
        if cue and r.get("downbeat") is not None and not any(abs(t - r["downbeat"]) < 0.05 for t in phrase_starts):
            children.append(f'      <POSITION_MARK Name="Bar 1" Type="0" Start="{r["downbeat"] + sh:.3f}" Num="-1"/>')
        for c in cues_of(r, hot_cues):
            rgb = c.get("rgb") or hotcues.RGB.get(c.get("color"), "#28e214")
            red, green, blue = (int(rgb[k:k + 2], 16) for k in (1, 3, 5))
            loop = f'Type="4" Start="{max(0.0, c["start"] + sh):.3f}" End="{c["end"] + sh:.3f}"' \
                if c.get("end") is not None else f'Type="0" Start="{max(0.0, c["start"] + sh):.3f}"'
            children.append(f'      <POSITION_MARK Name="{q(c.get("name") or "")}" {loop} '
                            f'Num="{hotcues.PADS.index(c["pad"])}" Red="{red}" Green="{green}" Blue="{blue}"/>')
        variable += bool(r.get("variable"))
        if children:
            lines += [f"    <TRACK {attrs}>", *children, "    </TRACK>"]
        else:
            lines.append(f"    <TRACK {attrs}/>")
    lines += ["  </COLLECTION>", "  <PLAYLISTS>", '    <NODE Type="0" Name="ROOT" Count="1">',
              f'      <NODE Name="{q(name)}" Type="1" KeyType="0" Entries="{len(items)}">']
    lines += [f'        <TRACK Key="{i}"/>' for i in range(1, len(items) + 1)]
    lines += ["      </NODE>", "    </NODE>", "  </PLAYLISTS>", "</DJ_PLAYLISTS>", ""]
    xml_path.write_text("\n".join(lines), encoding="utf-8")
    return {"xml": str(xml_path), "tracks": len(items), "variable": variable}
