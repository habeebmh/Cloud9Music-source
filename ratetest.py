"""Energy rating test for beta testers: rate 30-second clips of their own songs, a few per genre, from their
rekordbox library, Serato crates and downloads. The ratings go back to the team with what the energy formula
measured on each song (energy_features), so the per-genre energy can be tuned on many DJs' ears.

Saved in rating-test.json as it goes, so a tester can stop and come back.
"""
from __future__ import annotations

import json
import os
import queue
import random
import threading
from pathlib import Path

from flask import Blueprint, jsonify, request

import analysis
import beta
import filefinder

bp = Blueprint("ratetest", __name__)
CTX: dict = {}
PER_GENRE = 3
MAX_GENRES = 20
_q: queue.Queue = queue.Queue()


def init(app, *, data_dir: Path, library, downloads, serato_paths, clip, version: str) -> None:
    """library() -> rekordbox library or None; downloads() -> rows; serato_paths() -> [path]; clip(path) -> (file, info)."""
    CTX.update(data_dir=data_dir, library=library, downloads=downloads, serato_paths=serato_paths, clip=clip,
               version=version, lock=threading.Lock())
    app.register_blueprint(bp)
    threading.Thread(target=_measure_worker, daemon=True).start()


def _file() -> Path:
    return CTX["data_dir"] / "rating-test.json"


def _load() -> dict:
    try:
        return json.loads(_file().read_text())
    except (OSError, ValueError):
        return {}


def _save(t: dict) -> None:
    tmp = _file().with_suffix(".tmp")
    tmp.write_text(json.dumps(t))
    tmp.replace(_file())


def candidates() -> dict[str, list[dict]]:
    """Every song on this Mac with a genre, by genre: rekordbox, then Serato, then downloads (each file once)."""
    seen, out = set(), {}

    def add(path, genre, artist, title, source):
        g = analysis.display_genre(genre)
        if not g or not path or path in seen or Path(path).suffix.lower() not in analysis.AUDIO_EXTS:
            return
        seen.add(path)
        out.setdefault(g, []).append({"path": path, "genre": g, "artist": artist or "", "title": title or Path(path).stem,
                                      "source": source})
    lib = CTX["library"]()
    for t in getattr(lib, "tracks", None) or []:
        if t.get("on_disk") and t.get("genre"):
            add(t.get("found_path") or t.get("path"), t["genre"], t.get("artist"), t.get("title"), "rekordbox")
    for p in CTX["serato_paths"]():
        if p not in seen and filefinder.usable(p):
            tags = analysis.read_tags(p)
            add(p, tags.get("genre"), tags.get("artist"), tags.get("title"), "serato")
    for r in CTX["downloads"]():
        add(r.get("path"), r.get("genre"), r.get("artist"), r.get("title"), "download")
    return out


def pick(by_genre: dict[str, list[dict]], rng: random.Random) -> list[dict]:
    """PER_GENRE songs from each genre that has that many, biggest genres first, different artists where possible."""
    songs = []
    for g in sorted((g for g, s in by_genre.items() if len(s) >= PER_GENRE), key=lambda g: -len(by_genre[g]))[:MAX_GENRES]:
        pool = rng.sample(by_genre[g], len(by_genre[g]))
        chosen, artists = [], set()
        for s in pool:                                      # different artists first
            if len(chosen) < PER_GENRE and s["artist"].lower() not in artists:
                chosen.append(s)
                artists.add(s["artist"].lower())
        chosen += [s for s in pool if s not in chosen][:PER_GENRE - len(chosen)]
        songs += chosen
    rng.shuffle(songs)                       # genres mixed, so each rating isn't anchored on the one before
    return [s | {"id": i} for i, s in enumerate(songs)]


def _measure(path: str) -> dict:
    """What the energy formula hears in this song, and its score now (before the per-genre correction)."""
    import essentia.standard as es
    audio = analysis._load(path)
    bpm = float(es.RhythmExtractor2013(method="degara")(audio)[0])
    bpm = bpm * 2 if bpm < 70 else bpm
    f = analysis.energy_features(audio, bpm)
    return {"bpm": round(bpm, 1), "features": f, "v3": analysis.energy_score(f) if f else None}


def _measure_worker() -> None:
    while True:
        sid = _q.get()
        with CTX["lock"]:
            t = _load()
            s = next((s for s in t.get("songs", []) if s["id"] == sid), None)
        if not s or str(sid) in t.get("measured", {}):
            continue
        try:
            m = _measure(s["path"])
        except Exception as e:  # noqa: BLE001 - a file that won't decode is sent without measurements
            m = {"error": str(e)[:200]}
        with CTX["lock"]:
            t = _load()
            t.setdefault("measured", {})[str(sid)] = m
            _save(t)


def _view(t: dict) -> dict:
    songs = t.get("songs", [])
    rated = t.get("ratings", {})
    return {"started": bool(songs), "sent": t.get("sent", False), "total": len(songs),
            "done": len(rated), "genres": len({s["genre"] for s in songs}),
            "songs": [{k: s[k] for k in ("id", "genre", "artist", "title")} | {"rating": rated.get(str(s["id"]))}
                      for s in songs]}


@bp.get("/api/ratetest")
def api_state():
    return jsonify(_view(_load()))


@bp.post("/api/ratetest/start")
def api_start():
    with CTX["lock"]:
        songs = pick(candidates(), random.Random())
        if not songs:
            return jsonify(error=f"There aren't {PER_GENRE} songs in any genre yet. Songs need a genre in rekordbox, "
                                 "Serato or their tags."), 400
        t = {"songs": songs, "ratings": {}, "measured": {}}
        _save(t)
    return jsonify(_view(t))


@bp.get("/api/ratetest/<int:sid>/clip")
def api_clip(sid):
    s = next((s for s in _load().get("songs", []) if s["id"] == sid), None)
    if not s or not os.path.isfile(s["path"]):
        return jsonify(error="This song's file isn't on this Mac or a connected drive any more. Skip it."), 404
    out, info = CTX["clip"](s["path"])
    if out is None:
        return jsonify(info), 404
    return jsonify(info | {"url": f"/api/preview/clip/{out.name}"})


@bp.post("/api/ratetest/<int:sid>/rate")
def api_rate(sid):
    d = request.get_json(silent=True) or {}
    r = d.get("rating")
    if not (r == "skip" or (isinstance(r, int) and 1 <= r <= 10)):
        return jsonify(error="Rate it 1 to 10, or skip it."), 400
    with CTX["lock"]:
        t = _load()
        if not any(s["id"] == sid for s in t.get("songs", [])):
            return jsonify(error="That song isn't in this test any more. Skip it."), 404
        t["ratings"][str(sid)] = r
        _save(t)
    if r != "skip":
        _q.put(sid)                                   # measure it in the background while they rate the next
    return jsonify(_view(t))


@bp.post("/api/ratetest/send")
def api_send():
    """Sends the ratings once every rated song is measured; until then answers {waiting: n}."""
    t = _load()
    rated = {k: v for k, v in t.get("ratings", {}).items() if v != "skip"}
    if not rated:
        return jsonify(error="Rate at least one song first."), 400
    waiting = [k for k in rated if k not in t.get("measured", {})]
    for k in waiting:
        _q.put(int(k))
    if waiting:
        return jsonify(waiting=len(waiting))
    by_id = {str(s["id"]): s for s in t["songs"]}
    rows = [{k: by_id[i][k] for k in ("genre", "artist", "title", "source")} | {"rating": v} | t["measured"][i]
            for i, v in rated.items()]
    try:
        beta.send("ratings", {"ratings": rows, "skipped": sum(v == "skip" for v in t["ratings"].values())},
                  CTX["version"])
    except ValueError as e:
        return jsonify(error=str(e)), 502
    with CTX["lock"]:
        t = _load()
        t["sent"] = True
        _save(t)
    return jsonify(_view(t) | {"sent_now": len(rows)})
