"""Library tab: one table of the rekordbox library, with its problems, duplicates and play history.

It only reads what app.py keeps in memory, so a request never looks at the 30,000 files a library can have. `Songs` is
that library, worked out once each time it is read again. A page asks for its rows in parts and names the version they
came from: when the library has changed since, it gets 409 and starts again, so two versions never mix in one list.
The one thing the tab writes is an M3U8 playlist file.
"""
from __future__ import annotations

import datetime
import math
import os
import tempfile
import unicodedata
import uuid
from dataclasses import dataclass
from pathlib import Path

from flask import Blueprint, jsonify, request

import analysis
import libcheck
import rekordbox
from libsync.m3u_export import file_name, numbered
from libsync.safety import cloud_only

bp = Blueprint("librarytab", __name__)
CTX: dict = {}
VIEWS = ("all", "attention", "duplicates", "played")
NOT_PLAYED = {"4w": 28, "3m": 91, "1y": 365}       # days
ROWS, MOST_ROWS = 200, 500
NOT_LOADED = "Your rekordbox library isn't here yet. Try again in a moment."
SEARCHING = "Still looking for songs that moved, so fewer may be missing than this shows."


def init(app, *, state: dict, refresh, searched, clip, sets: Path) -> None:
    """state has the loaded "lib", its "status" and the "lock" held while it changes. refresh() loads it.
    searched() -> whether this Mac and its drives were searched for moved songs. clip(path, cues) opens the file."""
    CTX.update(state=state, refresh=refresh, searched=searched, clip=clip, sets=sets, songs=None)
    app.register_blueprint(bp)


class Refused(Exception):
    def __init__(self, text: str, code: int = 400):
        super().__init__(text)
        self.code = code


class Stale(Exception):
    pass


@bp.errorhandler(Refused)
def refused(e):
    return jsonify(error=str(e)), e.code


@bp.errorhandler(Stale)
def stale(_e):
    return jsonify(stale=True), 409


# ------------------------------------------------------------ the library, ready to search
def _fold(text) -> str:
    """For search and sorting: "Café" is found by "cafe"."""
    text = str(text or "")
    if not text.isascii():
        text = "".join(c for c in unicodedata.normalize("NFKD", text) if not unicodedata.combining(c))
    return text.casefold()


@dataclass(slots=True)
class Song:
    track: dict
    row: dict
    title: str
    artist: str
    text: str


def _key_order(camelot: str | None) -> tuple | None:
    return (int(camelot[:-1]), camelot[-1]) if camelot else None


SORTS = {
    "title": lambda s: (s.title, s.artist) if s.title else None,
    "artist": lambda s: (s.artist, s.title) if s.artist else None,
    "bpm": lambda s: s.row["bpm"] or None,
    "key": lambda s: _key_order(s.row["camelot"]),
    "genre": lambda s: _fold(s.row["genre"]) or None,
    "stars": lambda s: s.row["stars"] or None,
    "added": lambda s: str(s.track.get("added") or "") or None,
    "last_played": lambda s: s.row["last_played"],
    "plays": lambda s: s.row["plays"],
    "cues": lambda s: s.row["cues"],
    "playlists": lambda s: s.row["playlists"],
}


def _sorted(songs: list[Song], by: str, down: bool = False) -> list[Song]:
    """Songs without the value come last, both ways."""
    have, bare = [], []
    for song in songs:
        value = SORTS[by](song)
        if value is None:
            bare.append(song)
        else:
            have.append((value, song))
    have.sort(key=lambda pair: pair[0], reverse=down)
    return [song for _, song in have] + bare


def _stars(rating: int | None) -> int:
    """0 to 5. An XML export has 0, 51, 102 … 255 instead."""
    rating = rating or 0
    return rating if rating <= 5 else round(rating / 51)


def _place(track: dict) -> str | None:
    return track.get("found_path") or track.get("path")


def _marks(tracks: list[dict]) -> list[tuple]:
    """What a search for the files changes in tracks that are already loaded."""
    return [(t.get("on_disk"), t.get("found_path"), t.get("moved"), t.get("incomplete"), t.get("cloud_only"),
             t.get("unclear")) for t in tracks]


class Songs:
    """The library as it was read once."""

    def __init__(self, lib):
        self.version = uuid.uuid4().hex
        self.tracks, self.marks = lib.tracks, _marks(lib.tracks)
        self.sessions = getattr(lib, "sessions", [])
        self.playlists = lib.playlists
        self.members = {p["id"]: set(p["track_ids"]) for p in lib.playlists}
        self.cues = lib.cues
        plays = libcheck.plays(self.sessions)
        group = {t["id"]: n for n, copies in enumerate(libcheck.duplicates(lib.tracks)) for t in copies}
        inside: dict[str, int] = {}
        for ids in self.members.values():
            for ident in ids:
                inside[ident] = inside.get(ident, 0) + 1
        self.songs = [self._song(t, plays.get(t["id"], (0, "")), group.get(t["id"]), inside.get(t["id"], 0))
                      for t in lib.tracks]
        self.by_id = {s.track["id"]: s for s in self.songs}

    def _song(self, t: dict, played: tuple[int, str], group: int | None, playlists: int) -> Song:
        cues = len(self.cues.get(t["id"], ()))
        title, artist = _fold(t.get("title")), _fold(t.get("artist"))
        shown = t.get("moved") or group is not None
        row = {
            "id": t["id"], "title": t.get("title") or "", "artist": t.get("artist") or "", "bpm": t.get("bpm"),
            "camelot": t.get("camelot"), "key": t.get("key"), "genre": t.get("genre"), "stars": _stars(t.get("rating")),
            "added": str(t.get("added") or "")[:10] or None, "last_played": played[1][:10] or None, "plays": played[0],
            "cues": cues, "playlists": playlists, "on_disk": bool(t.get("on_disk")), "cloud": bool(t.get("cloud_only")),
            "where": _place(t) if shown else None, "size": t.get("size") if group is not None else None,
            "problems": libcheck.problems(t, has_cues=cues > 0, in_playlist=playlists > 0), "group": group}
        text = "\n".join((title, artist, _fold(t.get("label")), _fold(t.get("comments"))))
        return Song(dict(t), row, title, artist, text)     # a copy: the search for moved songs edits these in place

    def same_as(self, lib) -> bool:
        return self.tracks is lib.tracks and self.marks == _marks(lib.tracks)

    def session(self, ident: str) -> list[Song]:
        """In the order played. A song deleted from the library since can't be shown."""
        session = next((s for s in self.sessions if s["id"] == ident), None)
        if session is None:
            raise Refused("That session isn't in your rekordbox history any more. Choose another one.")
        return self.known(session)

    def known(self, session: dict) -> list[Song]:
        return [self.by_id[i] for i in session["track_ids"] if i in self.by_id]


def _songs() -> Songs | None:
    """While the library is being read again, which can take a while, this is still the last one."""
    state, songs = CTX["state"], CTX["songs"]
    if songs is None:
        CTX["refresh"]()
    if state["lock"].acquire(blocking=songs is None):
        try:
            songs = CTX["songs"]     # another request may have built it while this one waited
            lib = state["lib"]
            if lib is None:
                songs = None
            elif songs is None or not songs.same_as(lib):
                songs = Songs(lib)
            CTX["songs"] = songs
        finally:
            state["lock"].release()
    return songs


def _note(songs: Songs | None) -> str | None:
    status = CTX["state"]["status"]
    if songs and not CTX["searched"]() and any("missing" in s.row["problems"] for s in songs.songs):
        return SEARCHING
    return status.get("error") or status.get("note")


# ------------------------------------------------------------ what the page asked for
def _text(query: dict, name: str) -> str:
    value = query.get(name)
    if value is None:
        return ""
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        raise Refused(f"“{name}” can't be read.")
    return str(value).strip()


def _choice(query: dict, name: str, allowed, otherwise: str = "") -> str:
    value = _text(query, name) or otherwise
    if value and value not in allowed:
        raise Refused(f"“{name}” can't be {value[:40]}.")
    return value


def _number(query: dict, name: str, kind=float, low: float = 0, high: float = math.inf, otherwise=None):
    text = _text(query, name)
    if not text:
        return otherwise
    try:
        value = kind(text)
    except ValueError:
        value = None
    if value is None or not low <= value <= high or value == math.inf:
        raise Refused(f"“{name}” can't be {text[:40]}.")
    return value


def _tests(songs: Songs, query: dict) -> list:
    """One test for each filter that is set. A song has to pass all of them."""
    tests = []
    words = _fold(_text(query, "q")).split()
    if words:
        tests.append(lambda s: all(word in s.text for word in words))
    genre = _fold(_text(query, "genre"))
    if genre:
        tests.append(lambda s: _fold(s.row["genre"]) == genre)
    low, high = _number(query, "bpm1"), _number(query, "bpm2")
    if low is not None or high is not None:
        tests.append(lambda s: s.row["bpm"] and (low or 0) <= s.row["bpm"] <= (math.inf if high is None else high))
    if _text(query, "key"):
        key = str(query.get("key"))     # as the list of keys gives it, spaces and all
        camelot = analysis.to_camelot(key)
        tests.append(lambda s: s.row["camelot"] == camelot if camelot else s.row["key"] == key)
    stars = _number(query, "stars", int, 0, 5)
    if stars:
        tests.append(lambda s: s.row["stars"] >= stars)
    playlist = _text(query, "playlist")
    if playlist:
        members = songs.members.get(playlist)
        if members is None:
            raise Refused("That playlist isn't in your library any more. Choose another one.")
        tests.append(lambda s: s.row["id"] in members)
    problem = _choice(query, "problem", libcheck.PROBLEMS)
    if problem:
        tests.append(lambda s: problem in s.row["problems"])
    since = _choice(query, "notplayed", (*NOT_PLAYED, "never"))
    if since == "never":
        tests.append(lambda s: not s.row["plays"])
    elif since:
        day = (datetime.date.today() - datetime.timedelta(days=NOT_PLAYED[since])).isoformat()
        tests.append(lambda s: not s.row["plays"] or (s.row["last_played"] or day) < day)
    return tests


def _list(songs: Songs, query: dict) -> list[Song]:
    """Every song the query asks for, in the order shown."""
    view = _choice(query, "view", VIEWS, "all")
    by, down = _choice(query, "sort", SORTS), _choice(query, "dir", ("asc", "desc")) == "desc"
    session = _text(query, "session") if view == "played" else ""
    tests = _tests(songs, query)
    found = songs.session(session) if session else songs.songs
    if tests:
        found = [s for s in found if all(test(s) for test in tests)]
    if view == "attention":
        found = [s for s in found if s.row["problems"]]
    elif view == "played" and not session:
        found = [s for s in found if s.row["plays"]]
    elif view == "duplicates":       # copies are there to be compared, so one that fits brings the others
        groups = {s.row["group"] for s in found} - {None}
        found = [s for s in songs.songs if s.row["group"] in groups]
    if by:
        found = _sorted(found, by, down)
    elif view == "played":
        found = found if session else _sorted(found, "last_played", True)
    else:
        found = _sorted(found, "title")
        if view == "attention":
            found.sort(key=lambda s: libcheck.PROBLEMS.index(s.row["problems"][0]))
    if view == "duplicates":
        order: dict[int, int] = {}
        for s in found:
            order.setdefault(s.row["group"], len(order))
        found.sort(key=lambda s: order[s.row["group"]])
    return found


def _check_version(songs: Songs | None, query: dict) -> None:
    version = _text(query, "version")
    if version and version != (songs.version if songs else None):
        raise Stale


@bp.get("/api/lib/songs")
def api_songs():
    songs, query = _songs(), request.args
    _check_version(songs, query)
    offset = _number(query, "offset", int, otherwise=0)
    limit = _number(query, "limit", int, 1, MOST_ROWS, ROWS)
    found = _list(songs, query) if songs else []
    return jsonify(version=songs.version if songs else None, total=len(found), loaded=songs is not None,
                   rows=[s.row for s in found[offset:offset + limit]], note=_note(songs))


@bp.get("/api/lib/facets")
def api_facets():
    songs = _songs()
    genres: dict[str, int] = {}
    keys: dict[tuple, int] = {}
    problems = dict.fromkeys(libcheck.PROBLEMS, 0)
    for row in (s.row for s in songs.songs) if songs else ():
        if row["genre"]:
            genres[row["genre"]] = genres.get(row["genre"], 0) + 1
        if row["key"]:
            key = (row["camelot"], row["key"])
            keys[key] = keys.get(key, 0) + 1
        for name in row["problems"]:
            problems[name] += 1
    in_order = sorted(keys, key=lambda k: (k[0] is None, _key_order(k[0]) or (), k[1]))
    return jsonify(
        version=songs.version if songs else None, problems=problems,
        genres=[{"name": g, "songs": genres[g]} for g in sorted(genres, key=_fold)],
        keys=[{"camelot": camelot, "key": key, "songs": keys[camelot, key]} for camelot, key in in_order],
        playlists=[{"id": p["id"], "name": p["name"], "path": p["path"], "songs": len(songs.members[p["id"]])}
                   for p in songs.playlists] if songs else [],
        duplicates=sum(s.row["group"] is not None for s in songs.songs) if songs else 0,
        sessions=[{"id": s["id"], "name": s["name"], "date": s["date"], "songs": len(songs.known(s))}
                  for s in songs.sessions] if songs else [])


@bp.get("/api/lib/preview")
def api_preview():
    songs = _songs()
    song = songs.by_id.get(request.args.get("id")) if songs else None
    if song is None:
        return jsonify(error="That song isn't in your library any more."), 404
    path = _place(song.track)
    try:
        in_cloud = bool(path) and cloud_only(os.stat(path))
    except OSError:
        in_cloud = False
    if in_cloud:
        return jsonify(error="In the cloud, not on this Mac."), 404
    out, info = CTX["clip"](path, songs.cues.get(song.track["id"], []))
    if out is None:
        return jsonify(info), 404
    return jsonify(info | {"url": f"/api/preview/clip/{out.name}", "seconds": analysis.PREVIEW_SECONDS})


@bp.post("/api/lib/export")
def api_export():
    """The chosen songs {name, ids}, or everything a list shows {name, query}, where query has what /songs takes."""
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        raise Refused("Choose the songs to save.")
    ids, query, songs = data.get("ids"), data.get("query"), _songs()
    if songs is None:
        raise Refused(NOT_LOADED, 409)
    if isinstance(ids, list) and all(isinstance(i, str) for i in ids):
        chosen = [songs.by_id.get(i) for i in ids]
        if None in chosen:
            raise Refused("Some of those songs aren't in your library any more. Select them again.", 409)
    elif isinstance(query, dict):
        _check_version(songs, query)
        chosen = _list(songs, query)
    else:
        raise Refused("Choose the songs to save.")
    tracks = [s.track for s in chosen if _place(s.track)]
    if not tracks:
        raise Refused("None of these songs has a file, so there's nothing to save.")
    try:
        return jsonify(_save(" ".join(str(data.get("name") or "").split()) or "Cloud9 list", tracks))
    except OSError as e:
        raise Refused(f"Cloud9Music couldn't save the playlist in {CTX['sets']} ({e.strerror or e}).", 409) from e


def _save(name: str, tracks: list[dict]) -> dict:
    """export_set also writes an XML file, and replaces one of the same name from the same minute. So it writes to a
    folder of its own, and only the playlist file goes on to the sets, under a free name."""
    with tempfile.TemporaryDirectory() as folder:
        result = rekordbox.export_set(file_name(name), tracks, Path(folder))
        made = Path(result["m3u"])
        text = made.read_text(encoding="utf-8")
    CTX["sets"].mkdir(parents=True, exist_ok=True)
    for candidate in numbered(made.stem):
        path = CTX["sets"] / f"{candidate}.m3u8"
        try:
            file = open(path, "x", encoding="utf-8")
        except FileExistsError:
            continue
        try:
            with file:
                file.write(text)
        except OSError:
            path.unlink(missing_ok=True)
            raise
        return {"m3u": str(path), "tracks": result["tracks"], "missing": result["missing"]}
