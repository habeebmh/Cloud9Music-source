"""Reads your rekordbox library and writes sets back in rekordbox's import formats.

Two ways to read the library:
- LiveLibrary: rekordbox's own database (master.db), found through rekordbox's settings, so it
  follows the library wherever rekordbox keeps it (e.g. on an external drive). `filefinder.relocate` then says
  which songs are on this Mac: a Dropbox song's `path` is not where its file is. The database is
  encrypted; it's opened with the key from the open-source pyrekordbox project, always from a
  read-only copy, so rekordbox's files are never touched. Refreshes whenever rekordbox saves.
- Library: an XML export (File → Export Collection in xml format), used as a fallback.
"""
import json
import shutil
import subprocess
import html
import os
import re
import time
import unicodedata
import urllib.parse
import xml.etree.ElementTree as ET
from pathlib import Path

import filefinder
from analysis import camelot_to_key, display_genre, norm_genre, to_camelot


def _loc_to_path(loc: str) -> str | None:
    if not loc or not loc.startswith("file://"):
        return None
    path = urllib.parse.unquote(re.sub(r"^file://(localhost)?", "", loc))
    return path if path.startswith("/") else None   # never "http://…" or "concat:…": ffmpeg would treat those as sources


def _path_to_loc(path: str) -> str:
    return "file://localhost" + urllib.parse.quote(path, safe="/()&',!-_.~@")


def find_exports(max_depth: int = 2) -> list[dict]:
    """rekordbox XML exports in the usual places, newest first."""
    home = Path.home()
    found = []
    for root in (home / "Documents", home / "Desktop", home / "Music", home / "Downloads"):
        if not root.is_dir():
            continue
        base_depth = len(root.parts)
        for dirpath, dirnames, filenames in os.walk(root):
            if len(Path(dirpath).parts) - base_depth >= max_depth:
                dirnames[:] = []
            dirnames[:] = [d for d in dirnames if not d.startswith(".") and not d.endswith((".app", ".photoslibrary"))]
            for f in filenames:
                if not f.lower().endswith(".xml"):
                    continue
                p = Path(dirpath) / f
                try:
                    with open(p, "rb") as fh:
                        head = fh.read(400)
                    # skip sets and beat grids Cloud9Music exported itself: they aren't your library
                    if b"DJ_PLAYLISTS" in head and b'Name="Cloud9Music"' not in head and p.stat().st_size > 2000:
                        found.append({"path": str(p), "modified": p.stat().st_mtime, "size": p.stat().st_size})
                except OSError:
                    continue
    return sorted(found, key=lambda x: -x["modified"])


REKORDBOX_OPTIONS = Path.home() / "Library/Application Support/Pioneer/rekordboxAgent/storage/options.json"
LOCAL_DB = Path.home() / "Library/Pioneer/rekordbox/master.db"


def rekordbox_databases() -> list[dict]:
    """rekordbox databases on this Mac, the one rekordbox is set to use first."""
    out, seen = [], set()
    try:
        opts = dict(json.loads(REKORDBOX_OPTIONS.read_text())["options"])
        active = opts.get("db-path")
    except Exception:  # noqa: BLE001 - rekordbox not installed / never opened
        active = None
    for path, role in ((active, "active"), (str(LOCAL_DB), "local")):
        if not path or path in seen:
            continue
        seen.add(path)
        p = Path(path)
        vol = p.parts[2] if len(p.parts) > 2 and p.parts[1] == "Volumes" else None
        usable = p.is_file() and p.stat().st_size > 0       # rekordbox can leave an empty master.db behind
        out.append({"path": path, "role": role, "exists": usable, "volume": vol,
                    "modified": p.stat().st_mtime if usable else None})
    return out


def rekordbox_running() -> bool:
    return subprocess.run(["pgrep", "-xq", "rekordbox"]).returncode == 0


def _db_mtime(path: Path) -> float:
    """Latest change to the database, including its write-ahead log while rekordbox is open."""
    times = [f.stat().st_mtime for f in (path, path.with_name(path.name + "-wal")) if f.exists()]
    return max(times) if times else 0.0


def _key_fields(key: str | None) -> dict:
    """rekordbox keeps whatever notation the tags had ('Fm', '4A', '011A', '9m'): show one style."""
    cam = to_camelot(key)
    return {"key": camelot_to_key(cam) if cam else (key or None), "camelot": cam}


# ------------------------------------------------------------ playlist tree
def _tree_nodes(raw: list[dict]) -> list[dict]:
    """Order rekordbox's playlist nodes as its sidebar does (depth first) and give each its folder path.

    raw: {id, name, kind ('folder' | 'playlist' | 'smart'), parent (None at the top), seq, track_ids}.
    Returns the same dicts plus depth and path (names of the folders it sits in), skipping nodes whose
    parent chain is broken.
    """
    kids: dict = {}
    for n in raw:
        kids.setdefault(n["parent"], []).append(n)
    out: list[dict] = []

    def walk(parent, path):
        for n in sorted(kids.get(parent, []), key=lambda n: n["seq"]):
            out.append(n | {"depth": len(path), "path": list(path)})
            if n["kind"] == "folder":
                walk(n["id"], path + [n["name"]])

    walk(None, [])
    return out


_SMART_TEXT = {"artist", "album", "albumArtist", "originalArtist", "comments", "producer", "fileName", "genre",
               "key", "label", "remixedBy", "name"}
_SMART_NUM = {"bpm", "counter", "rating", "duration", "year"}
_SMART_DATE = {"stockDate", "dateCreated", "dateReleased"}
_SMART_LABELS = {"mixName": "mix name", "grouping": "color", "myTag": "My Tag"}


def _smart_value(prop: str, raw: str):
    if prop in _SMART_NUM:
        v = float(raw)
        return v / 100 if prop == "bpm" and v >= 1000 else v   # BPM may be stored ×100
    return raw


def _smart_match(cond: dict, t: dict, today) -> bool | None:
    """One intelligent-playlist rule against one track's fields. None = a rule this app can't check."""
    import datetime as dt
    prop, op, left, right = cond["prop"], cond["op"], cond["left"], cond["right"]
    try:
        if prop in _SMART_TEXT:
            have = [str(v or "").casefold() for v in (t.get(prop) if isinstance(t.get(prop), list) else [t.get(prop)])]
            want = left.casefold()
            tests = {1: lambda h: h == want, 2: lambda h: h != want, 8: lambda h: want in h,
                     9: lambda h: want not in h, 10: lambda h: h.startswith(want), 11: lambda h: h.endswith(want)}
            if op not in tests:
                return None
            hits = [tests[op](h) for h in have]
            return all(hits) if op in (2, 9) else any(hits)
        if prop in _SMART_NUM:
            v = t.get(prop)
            if v is None:
                v = 0.0
            a = _smart_value(prop, left)
            if op == 1:
                return round(v, 2) == round(a, 2) if prop == "bpm" else int(v) == int(a)
            if op == 2:
                return not (round(v, 2) == round(a, 2) if prop == "bpm" else int(v) == int(a))
            if op == 3:
                return v > a
            if op == 4:
                return v < a
            if op == 5:
                return a <= v <= _smart_value(prop, right)
            return None
        if prop in _SMART_DATE:
            v = (t.get(prop) or "")[:10]
            if op in (6, 7):
                n = int(left)
                unit = (cond["unit"] or "day").lower()
                days = {"day": 1, "week": 7, "month": 30.44, "year": 365.25}.get(unit.rstrip("s"))
                if days is None:
                    return None
                cutoff = (today - dt.timedelta(days=n * days)).isoformat()
                inside = bool(v) and v >= cutoff
                return inside if op == 6 else (bool(v) and not inside)
            if not v:
                return op == 2
            tests = {1: v == left[:10], 2: v != left[:10], 3: v > left[:10], 4: v < left[:10],
                     5: left[:10] <= v <= (right or "")[:10]}
            return tests.get(op)
        if prop == "grouping":
            return {1: str(t.get("grouping") or "") == left, 2: str(t.get("grouping") or "") != left}.get(op)
        if prop == "myTag":
            tag = str(int(left) + 2**32) if left.lstrip("-").isdigit() and int(left) < 0 else left
            has = tag in (t.get("myTag") or ())
            return {8: has, 9: not has}.get(op)
    except (TypeError, ValueError):
        return None
    return None


def parse_smartlist(xml_text: str) -> dict | None:
    """rekordbox's intelligent-playlist rules: {'any': bool, 'conds': [{prop, op, unit, left, right}]}."""
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return None
    conds = [{"prop": c.get("PropertyName", ""), "op": int(c.get("Operator") or 0), "unit": c.get("ValueUnit", ""),
              "left": c.get("ValueLeft", ""), "right": c.get("ValueRight", "")} for c in root.iter("CONDITION")]
    return {"any": root.get("LogicalOperator") == "2", "conds": conds}


def eval_smartlist(rules: dict, fields: dict[str, dict], order: list[str]) -> tuple[list[str], list[str]]:
    """Track ids matching the rules (in library order) and the names of rules that couldn't be checked."""
    import datetime as dt
    today = dt.date.today()
    unknown = sorted({_SMART_LABELS.get(c["prop"], c["prop"]) for c in rules["conds"]
                      if c["prop"] not in _SMART_TEXT | _SMART_NUM | _SMART_DATE | {"grouping", "myTag"}})
    if not rules["conds"]:
        return [], unknown
    out = []
    for tid in order:
        t = fields.get(tid)
        if t is None:
            continue
        res = [_smart_match(c, t, today) for c in rules["conds"]]
        known = [r for r in res if r is not None]
        if rules["any"]:
            ok = any(known)
        else:
            ok = bool(known) and all(known)   # rules it can't check are left out rather than failing every track
        if ok:
            out.append(tid)
    return out, unknown


class LiveLibrary:
    """rekordbox's own database, read from a fresh read-only copy whenever it changes."""

    kind = "rekordbox"

    def __init__(self, cache_dir: Path):
        self.cache_dir = cache_dir
        self.path: str | None = None
        self.mtime = 0.0
        self.tracks: list[dict] = []
        self.by_id: dict[str, dict] = {}
        self.cues: dict[str, list[float]] = {}   # track id -> cue points (seconds)
        self.playlists: list[dict] = []   # ordinary playlists with tracks: {id, name, path, track_ids}
        self.nodes: list[dict] = []       # the whole sidebar tree: folders, playlists, intelligent playlists
        self.info: dict = {}
        self.loaded_at = 0.0

    @staticmethod
    def _smart_fields(con) -> dict[str, dict]:
        """Every field intelligent-playlist rules can test, per track id."""
        rows = con.execute("""
            SELECT c.ID, c.Title, a.Name, al.Name, aa.Name, oa.Name, c.BPM, c.ColorID, c.Commnt, co.Name,
                   c.StockDate, c.created_at, c.DJPlayCount, c.FileNameL, g.Name, k.ScaleName, l.Name, c.Rating,
                   c.ReleaseDate, r.Name, c.Length, c.ReleaseYear
            FROM djmdContent c
            LEFT JOIN djmdArtist a ON a.ID = c.ArtistID LEFT JOIN djmdAlbum al ON al.ID = c.AlbumID
            LEFT JOIN djmdArtist aa ON aa.ID = al.AlbumArtistID LEFT JOIN djmdArtist oa ON oa.ID = c.OrgArtistID
            LEFT JOIN djmdArtist co ON co.ID = c.ComposerID LEFT JOIN djmdArtist r ON r.ID = c.RemixerID
            LEFT JOIN djmdGenre g ON g.ID = c.GenreID LEFT JOIN djmdKey k ON k.ID = c.KeyID
            LEFT JOIN djmdLabel l ON l.ID = c.LabelID
            WHERE c.rb_local_deleted = 0""").fetchall()
        tags: dict[str, set] = {}
        try:
            for cid, tag in con.execute("SELECT ContentID, MyTagID FROM djmdSongMyTag WHERE rb_local_deleted = 0"):
                tags.setdefault(str(cid), set()).add(str(tag))
        except Exception:  # noqa: BLE001 - no My Tag table: My Tag rules match nothing
            pass
        out = {}
        for (cid, title, artist, album, album_artist, org_artist, bpm, color, comment, composer, stock, created,
             plays, fname, genre, key, label, rating, released, remixer, length, year) in rows:
            cam = to_camelot(key)
            out[str(cid)] = {
                "name": title, "artist": artist, "album": album, "albumArtist": album_artist,
                "originalArtist": org_artist, "bpm": (bpm or 0) / 100, "grouping": color, "comments": comment,
                "producer": composer, "stockDate": str(stock or ""), "dateCreated": str(created or ""),
                "counter": float(plays or 0), "fileName": fname, "genre": genre,
                "key": [key, cam, camelot_to_key(cam) if cam else None], "label": label,
                "rating": float(rating or 0), "dateReleased": str(released or ""), "remixedBy": remixer,
                "duration": float(length or 0), "year": float(year or 0), "myTag": tags.get(str(cid), set()),
            }
        return out

    def changed(self, path: str) -> bool:
        if self.path != path:
            return True
        m = _db_mtime(Path(path))
        if m == self.mtime:
            return False
        # rekordbox saves often while you work and the database is large: wait until it has been
        # quiet for a few seconds, and copy it at most every 30 s (Refresh reloads right away).
        now = time.time()
        return now - m > 3 and now - self.loaded_at > 30

    def load(self, path: str, place=lambda tracks: None) -> dict:
        """`place(tracks)` finds the songs' files. It runs before other pages can see the new tracks."""
        src = Path(path)
        if not src.is_file():
            raise FileNotFoundError(path)
        if self.path == str(src) and self.mtime == _db_mtime(src):
            place(self.tracks)
            return self.info
        # Copy the database (+ its write-ahead log) so rekordbox's files are never opened by us.
        # If rekordbox saved while we were copying, copy again so the snapshot is consistent.
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        copy = self.cache_dir / "master.db"
        for attempt in range(4):
            mtime = _db_mtime(src)
            for suffix in ("-wal", "-shm"):
                (self.cache_dir / f"master.db{suffix}").unlink(missing_ok=True)
            shutil.copy2(src, copy)
            for suffix in ("-wal", "-shm"):
                extra = src.with_name(src.name + suffix)
                if extra.exists():
                    shutil.copy2(extra, self.cache_dir / f"master.db{suffix}")
            if _db_mtime(src) == mtime:
                break
            time.sleep(2)

        from sqlcipher3 import dbapi2 as sqlcipher
        import pyrekordbox.masterdb.database as rbdb
        con = sqlcipher.connect(str(copy))
        try:
            con.execute(f"PRAGMA key='{rbdb.deobfuscate(rbdb.BLOB)}'")
            columns = {r[1] for r in con.execute("PRAGMA table_info(djmdContent)")}      # not in every version
            local, org = (f"c.{n}" if n in columns else "NULL" for n in ("rb_LocalFolderPath", "OrgFolderPath"))
            rows = con.execute(f"""
                SELECT c.ID, c.Title, a.Name, g.Name, k.ScaleName, l.Name, c.BPM, c.Length, c.FolderPath,
                       c.FileSize, c.Rating, c.DJPlayCount, c.created_at, c.Commnt, c.ReleaseYear, c.ServiceID,
                       {local}, {org}
                FROM djmdContent c
                LEFT JOIN djmdArtist a ON a.ID = c.ArtistID LEFT JOIN djmdGenre g ON g.ID = c.GenreID
                LEFT JOIN djmdKey k ON k.ID = c.KeyID LEFT JOIN djmdLabel l ON l.ID = c.LabelID
                WHERE c.rb_local_deleted = 0""").fetchall()
            try:
                pls = con.execute("SELECT ID, Name, Attribute, ParentID, Seq, SmartList FROM djmdPlaylist "
                                  "WHERE rb_local_deleted = 0").fetchall()
            except Exception:  # noqa: BLE001 - older databases: no intelligent-playlist rules column
                pls = [r + (None,) for r in con.execute("SELECT ID, Name, Attribute, ParentID, Seq FROM djmdPlaylist "
                                                        "WHERE rb_local_deleted = 0").fetchall()]
            smart_fields = self._smart_fields(con) if any(r[2] == 4 and r[5] for r in pls) else {}
            songs = con.execute("SELECT PlaylistID, ContentID FROM djmdSongPlaylist WHERE rb_local_deleted = 0 "
                                "ORDER BY PlaylistID, TrackNo").fetchall()
            try:   # hot cues + memory cues: song previews start on one when it's near the drop
                cue_rows = con.execute("SELECT ContentID, InMsec FROM djmdCue WHERE rb_local_deleted = 0 "
                                       "AND InMsec >= 0").fetchall()
            except Exception:  # noqa: BLE001 - older databases: previews just don't snap to cues
                cue_rows = []
        finally:
            con.close()
        cues: dict[str, list[float]] = {}
        for cid, ms in cue_rows:
            cues.setdefault(str(cid), []).append(ms / 1000)

        tracks, by_id = [], {}
        for (cid, title, artist, genre, key, label, bpm, length, fpath, size, rating, plays, added,
             comment, year, service, local_path, org_path) in rows:
            if not fpath or not fpath.startswith("/") or "/rekordbox/Sampler/" in fpath or (length or 0) < 30:
                continue                      # skip sampler one-shots and streaming / non-file entries
            bpm = (bpm or 0) / 100 or None
            row = {
                "id": str(cid), "title": title or Path(fpath).stem, "artist": artist or "",
                "genre": display_genre(genre) if norm_genre(genre) else None,
                "bpm": round(bpm, 1) if bpm else None, **_key_fields(key),
                "duration": float(length or 0) or None, "path": fpath, "size": size, "service": service,
                "local_path": local_path, "org_path": org_path,
                "added": added, "rating": int(rating or 0), "comments": comment or "", "label": label or "",
                "year": str(year or ""), "playcount": int(plays or 0), "source": "rekordbox",
            }
            m = re.search(r"energy\s*(\d{1,2})", row["comments"], re.I)
            row["energy"] = float(m.group(1)) if m else None
            tracks.append(row)
            by_id[row["id"]] = row
        members: dict[str, list[str]] = {}
        for pid, cid in songs:
            if str(cid) in by_id:
                members.setdefault(str(pid), []).append(str(cid))
        order = [t["id"] for t in tracks]
        raw = []
        for pid, name, attr, parent, seq, smart in pls:
            pid = str(pid)
            kind = {0: "playlist", 1: "folder", 4: "smart"}.get(attr)
            if kind is None:
                continue
            node = {"id": pid, "name": name or "", "kind": kind, "seq": seq or 0,
                    "parent": None if str(parent or "root") == "root" else str(parent), "track_ids": []}
            if kind == "playlist":
                node["track_ids"] = members.get(pid, [])
            elif kind == "smart":
                rules = parse_smartlist(smart) if smart else None
                if rules is None:
                    node["note"] = "Its rules couldn't be read, so no tracks are picked here."
                else:
                    node["track_ids"], unknown = eval_smartlist(rules, smart_fields, order)
                    if unknown:
                        node["note"] = (f"Rules on {', '.join(unknown)} can't be checked here, so the tracks "
                                          "may differ a little from rekordbox's list.")
            raw.append(node)
        nodes = _tree_nodes(raw)
        place(tracks)
        self.path, self.mtime, self.loaded_at = str(src), mtime, time.time()
        self.tracks, self.by_id = tracks, by_id
        self.cues = {k: sorted(set(v)) for k, v in cues.items() if k in by_id}
        self.nodes = nodes
        self.playlists = [{"id": n["id"], "name": n["name"], "path": n["path"], "track_ids": n["track_ids"]}
                          for n in nodes if n["kind"] == "playlist" and n["track_ids"]]
        self.info = {"path": str(src), "exported": mtime, "tracks": len(tracks), "playlists": len(self.playlists),
                     "version": None}
        return self.info


class Library:
    """Parsed rekordbox export, cached until the file changes."""

    kind = "xml"

    def changed(self, path: str) -> bool:
        p = Path(path)
        return self.path != str(p) or not p.is_file() or p.stat().st_mtime != self.mtime

    def __init__(self):
        self.path: str | None = None
        self.mtime = 0.0
        self.tracks: list[dict] = []
        self.by_id: dict[str, dict] = {}
        self.cues: dict[str, list[float]] = {}   # track id -> cue points (seconds)
        self.playlists: list[dict] = []   # ordinary playlists with tracks: {id, name, path, track_ids}
        self.nodes: list[dict] = []       # the whole playlist tree, folders included
        self.info: dict = {}

    def load(self, path: str, place=lambda tracks: None) -> dict:
        """`place(tracks)` finds the songs' files. It runs before other pages can see the new tracks."""
        p = Path(path)
        if not p.is_file():
            raise FileNotFoundError(path)
        if self.path == str(p) and self.mtime == p.stat().st_mtime:
            place(self.tracks)
            return self.info
        root = ET.parse(p).getroot()
        tracks, by_id, cues = [], {}, {}
        for t in root.iterfind("./COLLECTION/TRACK"):
            a = t.attrib
            marks = sorted({float(m.get("Start")) for m in t.iterfind("POSITION_MARK") if m.get("Start")})
            if marks:
                cues[a.get("TrackID")] = marks
            fpath = _loc_to_path(a.get("Location", ""))
            bpm = float(a.get("AverageBpm") or 0) or None
            key = a.get("Tonality") or None
            row = {
                "id": a.get("TrackID"), "title": a.get("Name") or "", "artist": a.get("Artist") or "",
                "genre": display_genre(a.get("Genre")) if norm_genre(a.get("Genre")) else None,
                "bpm": round(bpm, 1) if bpm else None, **_key_fields(key),
                "duration": float(a.get("TotalTime") or 0) or None, "path": fpath,
                "size": int(a.get("Size") or 0) or None,
                "kind": a.get("Kind"), "added": a.get("DateAdded"), "rating": int(a.get("Rating") or 0),
                "comments": a.get("Comments") or "", "label": a.get("Label") or "", "year": a.get("Year") or "",
                "playcount": int(a.get("PlayCount") or 0), "source": "rekordbox",
            }
            m = re.search(r"energy\s*(\d{1,2})", row["comments"], re.I)
            row["energy"] = float(m.group(1)) if m else None
            tracks.append(row)
            by_id[row["id"]] = row
        by_loc = {t["path"]: t for t in tracks if t["path"]}
        raw = []

        def walk(el, parent):
            for i, node in enumerate(el.iterfind("NODE")):
                nid = f"x{len(raw)}"
                if node.get("Type") == "0":
                    raw.append({"id": nid, "name": node.get("Name") or "", "kind": "folder", "seq": i,
                                "parent": parent, "track_ids": []})
                    walk(node, nid)
                    continue
                key_type = node.get("KeyType", "0")
                ids = []
                for e in node.iterfind("TRACK"):
                    k = e.get("Key", "")
                    t = by_id.get(k) if key_type == "0" else by_loc.get(_loc_to_path(k) or "")
                    if t:
                        ids.append(t["id"])
                raw.append({"id": nid, "name": node.get("Name") or "", "kind": "playlist", "seq": i,
                            "parent": parent, "track_ids": ids})

        top = root.find("./PLAYLISTS/NODE")          # the ROOT folder
        if top is not None:
            walk(top, None)
        nodes = _tree_nodes(raw)
        playlists = [{"id": n["id"], "name": n["name"], "path": n["path"], "track_ids": n["track_ids"]}
                     for n in nodes if n["kind"] == "playlist" and n["track_ids"]]
        on_disk = sum(1 for t in tracks if t["path"] and os.path.exists(t["path"]))
        for t in tracks:
            t["on_disk"] = bool(t["path"]) and os.path.exists(t["path"])
        place(tracks)
        self.path, self.mtime = str(p), p.stat().st_mtime
        self.tracks, self.by_id, self.playlists, self.cues = tracks, by_id, playlists, cues
        self.nodes = nodes
        self.info = {"path": str(p), "exported": p.stat().st_mtime, "tracks": len(tracks),
                     "playlists": len(playlists), "on_disk": on_disk,
                     "version": (root.find("PRODUCT").attrib.get("Version") if root.find("PRODUCT") is not None else None)}
        return self.info


def _kind(path: str) -> str:
    ext = Path(path).suffix.lower().lstrip(".")
    return {"mp3": "MP3 File", "m4a": "M4A File", "wav": "WAV File", "aif": "AIFF File", "aiff": "AIFF File",
            "flac": "FLAC File"}.get(ext, f"{ext.upper()} File")


def export_set(name: str, tracks: list[dict], folder: Path) -> dict:
    """Write the set as rekordbox XML (playlist + tracks) and as an .m3u8 playlist."""
    from libsync.m3u_export import one_line

    folder.mkdir(parents=True, exist_ok=True)
    safe = re.sub(r'[<>:"/\\|?*]', "_", name).strip() or "Cloud9 set"
    stamp = time.strftime("%Y-%m-%d %H.%M")
    xml_path = folder / f"{safe} ({stamp}).xml"
    m3u_path = folder / f"{safe} ({stamp}).m3u8"
    # Use the file's current location if it was found somewhere else on this Mac, but never what could be another song
    usable = [dict(t, path=t.get("path") if filefinder.maybe_another(t) else t.get("found_path") or t.get("path"))
              for t in tracks if t.get("found_path") or t.get("path")]

    q = lambda v: html.escape(str(v if v is not None else ""), quote=True)  # noqa: E731
    lines = ['<?xml version="1.0" encoding="UTF-8"?>', '<DJ_PLAYLISTS Version="1.0.0">',
             '  <PRODUCT Name="Cloud9Music" Version="1.0" Company="Cloud9Music"/>',
             f'  <COLLECTION Entries="{len(usable)}">']
    for i, t in enumerate(usable, 1):
        lines.append(
            f'    <TRACK TrackID="{i}" Name="{q(t.get("title"))}" Artist="{q(t.get("artist"))}" '
            f'Genre="{q(t.get("genre"))}" Kind="{_kind(t["path"])}" TotalTime="{int(t.get("duration") or 0)}" '
            f'AverageBpm="{(t.get("bpm") or 0):.2f}" Tonality="{q(t.get("key"))}" '
            f'Location="{q(_path_to_loc(t["path"]))}"/>')
    lines += ["  </COLLECTION>", "  <PLAYLISTS>", '    <NODE Type="0" Name="ROOT" Count="1">',
              f'      <NODE Name="{q(name)}" Type="1" KeyType="0" Entries="{len(usable)}">']
    lines += [f'        <TRACK Key="{i}"/>' for i in range(1, len(usable) + 1)]
    lines += ["      </NODE>", "    </NODE>", "  </PLAYLISTS>", "</DJ_PLAYLISTS>", ""]
    xml_path.write_text("\n".join(lines), encoding="utf-8")

    m3u = ["#EXTM3U", f"#PLAYLIST:{one_line(name)}"]
    for t in usable:
        artist, title = (one_line(t.get(k) or "") for k in ("artist", "title"))
        same = lambda x: unicodedata.normalize("NFKC", x).casefold()   # 'A， B' (full-width comma) = 'A, B'
        label = title if (not artist or same(title).startswith(same(artist))) else f"{artist} - {title}"
        m3u.append(f"#EXTINF:{int(t.get('duration') or 0)},{label}")
        m3u.append(t["path"])
    m3u_path.write_text("\n".join(m3u) + "\n", encoding="utf-8")
    missing = sum(1 for t in usable if t.get("incomplete") or not filefinder.usable(t["path"]))
    return {"xml": str(xml_path), "m3u": str(m3u_path), "tracks": len(usable), "missing": missing}
