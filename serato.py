"""Serato DJ (Pro, Lite, and older Scratch Live): crates of your songs, and the songs in Serato's library.

Serato keeps one library per drive: `~/Music/_Serato_` for songs on this Mac and `/Volumes/<drive>/_Serato_` for
songs on that drive. Each holds `database V2` (every song Serato knows) and `Subcrates/*.crate` (one file per
crate, listing its songs). Paths are stored without the leading "/", and relative to the drive's root on a
drive. All of it is tagged records: a 4-letter tag, a 4-byte big-endian length, then the value (text is UTF-16).

Serato DJ 4 has one library of its own instead, `root.sqlite`, and doesn't look at those files. When it is there, a
crate goes through the Sync tab's engine (libsync) and the older files stay as they are.

Sending a crate: Serato must be closed. The library file, the crate order and any crate being replaced are
backed up first (Undo puts them back); songs not in Serato's library yet are added with what the app knows (title,
artist, genre, BPM, key, length), and Serato reads the rest itself. The details of a song Serato already has stay as
they are. Crates go under a "Cloud9Music" parent crate.
"""
from __future__ import annotations

import base64
import json
import os
import shutil
import sqlite3
import struct
import subprocess
import time
from contextlib import closing, contextmanager, suppress
from pathlib import Path

import faults
import filefinder
from libsync.engine import UNFINISHED, Engine, Settings, load_json
from libsync.safety import SyncError, disk_full, plain_error, running_dj_apps
from libsync.serato_library import default_path
from libsync.sources import ListSource
from version import APP_VERSION

DB_HEADER = "2.0/Serato Scratch LIVE Database"
CRATE_HEADER = "1.0/Serato ScratchLive Crate"
COLUMNS = [("song", "250"), ("artist", "250"), ("bpm", "30"), ("key", "30"), ("album", "250"), ("length", "250"),
           ("comment", "250")]
PARENT = "Cloud9Music"
MAIN = Path.home() / "Music" / "_Serato_"          # songs on this Mac (tests point this elsewhere)
LIBRARY4 = default_path()                          # Serato DJ 4's own library (tests point this elsewhere)


def tagged(path: str, before: os.stat_result) -> None:
    """After this file's tags were written: app.py points it at GridStore.file_changed, so hand-made grids still fit."""


class SendError(Exception):
    pass


def _plain(e: Exception, path: str | Path = Path.home()) -> str | None:
    """A sentence with a next step for a full disk or a file that may not be opened. None for any other error.
    path is where the work was, for an error that names no file."""
    file = getattr(e, "filename2", None) or getattr(e, "filename", None)
    plain = plain_error(e, os.path.abspath(os.fsdecode(file) if file else path))
    return None if plain is e else str(plain)


@contextmanager
def _plain_errors():
    try:
        yield
    except Exception as e:
        if said := _plain(e):
            raise SendError(said) from e
        raise


# ---------------------------------------------------------------- the record format
def _rec(tag: str, payload: bytes) -> bytes:
    return tag.encode("ascii") + struct.pack(">I", len(payload)) + payload


def _txt(s: str) -> bytes:
    return str(s).encode("utf-16-be")


def _walk(buf: bytes):
    i = 0
    while i + 8 <= len(buf):
        n = struct.unpack(">I", buf[i + 4:i + 8])[0]
        yield buf[i:i + 4].decode("latin1"), buf[i + 8:i + 8 + n], buf[i:i + 8 + n]
        i += 8 + n


def crate_tracks(data: bytes) -> list[str]:
    return [dict((t, v) for t, v, _ in _walk(v))["ptrk"].decode("utf-16-be")
            for t, v, _ in _walk(data) if t == "otrk"]


def library_paths(data: bytes) -> set[str]:
    out = set()
    for t, v, _ in _walk(data):
        if t == "otrk":
            f = dict((tt, vv) for tt, vv, _ in _walk(v)).get("pfil")
            if f:
                out.add(f.decode("utf-16-be"))
    return out


# ---------------------------------------------------------------- where a song belongs
def library_for(path: str) -> tuple[Path, str]:
    """(the _Serato_ folder that holds this song, its path as Serato stores it there)."""
    p = os.path.realpath(path)
    parts = p.split("/")
    if p.startswith("/Volumes/") and len(parts) > 3:
        return Path("/", parts[1], parts[2], "_Serato_"), "/".join(parts[3:])
    return MAIN, p.lstrip("/")


def _drive_away(path: str) -> bool:
    p = os.path.realpath(path)                               # a song can be a link to a file on the drive
    parts = p.split("/")
    return p.startswith("/Volumes/") and len(parts) > 3 and not os.path.isdir("/".join(parts[:3]))


def running() -> bool:
    return subprocess.run(["pgrep", "-if", r"Serato DJ|ScratchLIVE|Serato Scratch"],
                          capture_output=True).returncode == 0


# ---------------------------------------------------------------- building records
def _crate(paths: list[str]) -> bytes:
    out = _rec("vrsn", _txt(CRATE_HEADER))
    for name, width in COLUMNS:
        out += _rec("ovct", _rec("tvcn", _txt(name)) + _rec("tvcw", _txt(width)))
    for p in paths:
        out += _rec("otrk", _rec("ptrk", _txt(p)))
    return out


def _track(path: str, rel: str, meta: dict) -> bytes:
    """A library entry, laid out like the ones Serato writes. Serato fills in anything left out."""
    st = os.stat(path)
    now = int(time.time())
    meta = dict(meta)
    try:                                                     # exact length, bitrate, sample rate, year: from the file
        import mutagen
        filefinder.must_be_here(path)
        mf = mutagen.File(path, easy=True)
        info = getattr(mf, "info", None)
        if info and getattr(info, "length", None):
            meta["duration"] = info.length
        if info and getattr(info, "bitrate", None):
            meta["bitrate"] = info.bitrate
        if info and getattr(info, "sample_rate", None):
            meta["sample_rate"] = info.sample_rate
        year = ((mf.get("date") or [""])[0] if mf else "")[:4]
        if year.isdigit():
            meta["year"] = year
    except Exception:  # noqa: BLE001 - Serato reads what's missing itself
        pass
    f = [("ttyp", _txt(Path(path).suffix.lstrip(".").lower())), ("pfil", _txt(rel)),
         ("tsng", _txt(meta.get("title") or Path(path).stem))]
    for tag, key in (("tart", "artist"), ("talb", "album"), ("tgen", "genre")):
        if meta.get(key):
            f.append((tag, _txt(meta[key])))
    if meta.get("duration"):
        d = float(meta["duration"])
        f.append(("tlen", _txt(f"{int(d // 60):02d}:{d % 60:05.2f}")))
    f.append(("tsiz", _txt(f"{st.st_size / 1048576:.1f}MB")))
    if meta.get("bitrate"):
        f.append(("tbit", _txt(f"{meta['bitrate'] / 1000:.1f}kbps")))
    if meta.get("sample_rate"):
        f.append(("tsmp", _txt(f"{meta['sample_rate'] / 1000:g}k")))
    if meta.get("bpm"):
        f.append(("tbpm", _txt(f"{float(meta['bpm']):.2f}")))
    if meta.get("year"):
        f.append(("ttyr", _txt(meta["year"])))
    f.append(("tadd", _txt(str(now))))
    if meta.get("key"):
        f.append(("tkey", _txt(meta["key"])))
    f += [("uadd", struct.pack(">I", now)), ("utme", struct.pack(">I", int(st.st_mtime) & 0xFFFFFFFF)),
          ("ufsb", struct.pack(">I", st.st_size & 0xFFFFFFFF)), ("utpc", struct.pack(">I", 0))]
    f += [(b, b"\x00") for b in ("bhrt", "bmis", "bply", "blop", "bitu", "bovc", "bcrt", "biro", "bwlb", "bwll",
                                 "buns", "bbgl", "bkrk")]
    return _rec("otrk", b"".join(_rec(t, v) for t, v in f))


def _order(pref: bytes | None, names: list[str]) -> bytes:
    """neworder.pref with these crates listed (it keeps Serato's crate order)."""
    text = pref.decode("utf-16-be") if pref else "[begin record]\n[end record]\n"
    lines = text.splitlines()
    missing = [f"[crate]{n}" for n in names if f"[crate]{n}" not in lines]
    end = lines.index("[end record]") if "[end record]" in lines else len(lines)
    lines[end:end] = missing
    return ("\n".join(lines) + "\n").encode("utf-16-be")


def crate_name(name: str) -> str:
    """A crate's file name: Serato puts a sub-crate under its parent with '%%'."""
    safe = "".join("-" if c in '/\\:*?"<>|%' else c for c in name).strip(" .") or "Cloud9 crate"
    return f"{PARENT}%%{safe}"


# ---------------------------------------------------------------- Serato DJ 4
NOT_HERE = "the file isn't on this Mac or a connected drive"
NOT_SENT = {"missing_file": NOT_HERE,
            "external_volume": "it's on an external drive, and Cloud9Music can't send those to Serato DJ 4 yet",
            "cloud_placeholder": "it's in the cloud: download it to this Mac, then send again",
            "case_collision": "Serato DJ has another song whose path differs only in upper and lower case"}


def _stamp() -> str:
    return time.strftime("%Y-%m-%d %H.%M.%S") + f".{time.time_ns() % 10**9:09d}"   # two sends never share a backup


def _title(song: dict) -> str:
    return song.get("title") or os.path.basename(song.get("path") or "?")


def _serato_closed() -> None:
    """The engine's check before each write. A send never touches rekordbox, so rekordbox may stay open."""
    apps = [a for a in running_dj_apps() if a.lower() != "rekordbox"]
    if apps:
        raise SyncError(f"Quit {' and '.join(apps)} first, then try again.")


def _engine(data_dir: Path) -> Engine:
    return Engine(data_dir / "sync", APP_VERSION, process_check=_serato_closed)


def _skipped(songs: list[dict], warnings: list[dict]) -> list[dict]:
    titles = {s.get("path") or f"missing:{n}": _title(s) for n, s in enumerate(songs)}
    return [{"title": titles.get(w["track"]) or os.path.basename(w["track"]), "why": NOT_SENT[w["code"]]}
            for w in warnings if w["code"] in NOT_SENT and "keeps its place" not in w["message"]]


def _name_in_serato(name: str, plan: dict, job: Path) -> str:
    """The crate that has this name already, spelled as in Serato DJ, which ignores upper and lower case."""
    with closing(sqlite3.connect(f"{(job / 'before.sqlite').as_uri()}?mode=ro", uri=True)) as db:
        found = db.execute("select name from container where parent_id=? and type=1 and name=? collate nocase "
                           "order by name=? desc", (plan["state_after"]["root_id"], name, name)).fetchone()
    return found[0] if found else name


def _crate_note(name: str, crate: dict, plan: dict, job: Path) -> str:
    """Why the songs are in another crate than the person may expect, or nothing."""
    earlier = plan["state_before"].get("playlists", {}).get(crate["id"])
    if earlier is not None and earlier != plan["state_after"]["playlists"][crate["id"]]:
        return ("You changed or removed the crate from an earlier send in Serato DJ, so Cloud9Music left it alone and "
                "made this new one.")
    if crate["name"] != name:
        taken = _name_in_serato(name, plan, job)
        return f"Serato DJ already has a crate called “{taken}”, so this one has another name."
    return ""


def _said(e: Exception, cause: BaseException | None = None) -> str:
    """What to show. The system's own error about the library names a file and no way out, so it gets a sentence."""
    folder, error = Path(os.path.realpath(LIBRARY4)).parent, cause or e
    if isinstance(error, OSError) and error.filename and Path(os.fsdecode(error.filename)).parent == folder:
        plain = plain_error(error, folder)
        if isinstance(plain, SyncError):
            return str(plain)
        faults.report(e)
        return (f"Cloud9Music couldn't open or change your Serato library ({error.strerror}). Make sure you can read "
                f"and write the files in {folder}, then try again.")
    return str(e) if isinstance(e, SyncError) else _plain(e) or faults.report(e)


def _send_serato4(name: str, songs: list[dict], data_dir: Path) -> dict:
    engine, ident, source, bdir = None, None, ListSource(name, songs), data_dir / "serato-backups" / _stamp()
    source.has_details = False                               # the DJ's own corrections in Serato stay
    try:
        engine = _engine(data_dir)
        review = engine.preview(Settings("", str(LIBRARY4)), None, source=source, tags=False, all_tracks=False)
        ident, crate = review["id"], review["playlists"][0]
        job = engine.state_dir / "jobs" / ident
        plan = load_json(job / "internal.json")
        label = f"{review['destination_folder']} › {crate['name']}"
        skipped, note = _skipped(songs, review["warnings"]), _crate_note(source.label, crate, plan, job)
        bdir.mkdir(parents=True)                             # before the write, so Undo can finish one that is cut off
        _atomic(bdir / "manifest.json", json.dumps({"created": time.time(), "kind": "serato4", "id": ident,
                                                    "crate": label}).encode())
        written = "backup" in engine.apply(ident, tags=False)
    except Exception as e:
        unfinished = engine is not None and any(sync["id"] == ident for sync in engine.pending_recovery())
        if not unfinished:
            shutil.rmtree(bdir, ignore_errors=True)
        said = _said(e) if unfinished else _said(e, e.__cause__)
        raise SendError(said + (" You'll find Undo in the Sync tab."
                                if unfinished or "was cut off before it finished" in said else "")) from e
    if not written:
        shutil.rmtree(bdir, ignore_errors=True)
    return {"crate": label, "songs": crate["transferred"], "added": review["summary"]["tracks_added"],
            "libraries": ["this Mac"], "missing": [s["title"] for s in skipped], "skipped": skipped,
            "note": note, "backup": str(bdir) if written else None}


def _undo_serato4(m: dict, bdir: Path, data_dir: Path) -> dict:
    status = None
    try:
        engine = _engine(data_dir)
        status = next((e["status"] for e in engine.history(limit=None) if e["id"] == m["id"]), None)
        if status in ("complete", *UNFINISHED, "damaged"):
            engine.restore(m["id"])
    except SyncError as e:
        if status == "damaged":                              # for good, and older sends must stay undoable
            shutil.rmtree(bdir, ignore_errors=True)
        raise SendError(str(e) + (" To keep what changed and undo the rest, use Undo in the Sync tab."
                                  if e.can_keep else "")) from e
    except Exception as e:
        raise SendError(_said(e)) from e
    shutil.rmtree(bdir, ignore_errors=True)
    if status not in ("complete", *UNFINISHED):              # undone in the Sync tab, or too old to be kept there
        raise SendError(f"There's nothing left to undo for “{m['crate']}”. Use Undo again for the send before it.")
    return {"undone": m["crate"]}


# ---------------------------------------------------------------- send and undo
@_plain_errors()
def send_crate(name: str, songs: list[dict], data_dir: Path) -> dict:
    """songs: [{path, title, artist, genre, bpm, key, duration}]. One crate, in Serato DJ 4's library if
    there is one, else in each drive's older library. A song whose file could be another one is left out, since the
    crate would list that file under this song's name."""
    if not name.strip():
        raise SendError("This set needs a name. Type one, then send it to Serato again.")
    if running():
        raise SendError("Serato DJ is open. Quit it first: it rewrites its library when it closes.")
    whys = [_not_the_song(s) for s in songs]
    left_out = [{"title": _title(s), "why": why} for s, why in zip(songs, whys) if why]
    songs = [s for s, why in zip(songs, whys) if not why]
    if left_out and not songs:
        raise SendError("None of these songs were sent: " + "; ".join(dict.fromkeys(s["why"] for s in left_out)) + ".")
    send = _send_serato4 if os.path.lexists(LIBRARY4) else _send_older    # a link to a drive that is away counts too
    report = send(name.strip(), songs, data_dir)
    report["skipped"] = left_out + report["skipped"]
    report["missing"] = [s["title"] for s in left_out] + report["missing"]
    return report


def _not_the_song(song: dict) -> str:
    return filefinder.UNCLEAR if song.get("unclear") else filefinder.MAYBE_ANOTHER if filefinder.maybe_another(song) else ""


def _send_older(name: str, songs: list[dict], data_dir: Path) -> dict:
    groups: dict[Path, list[tuple[str, dict]]] = {}
    missing = []
    for s in songs:
        p = s.get("path")
        if not filefinder.usable(p):
            missing.append(_title(s))
            continue
        root, rel = library_for(p)
        groups.setdefault(root, []).append((rel, s))
    if not groups:
        raise SendError("None of these songs' files are on this Mac or a connected drive.")
    if not MAIN.exists():                                    # Serato makes it the first time it opens
        raise SendError("Serato DJ isn't set up on this Mac yet: open it once, then try again.")
    cname = crate_name(name)
    bdir = data_dir / "serato-backups" / _stamp()
    manifest = {"created": time.time(), "crate": cname, "files": [], "new_files": [], "new_dirs": []}
    report = {"crate": f"{PARENT} › {cname.split('%%', 1)[1]}", "songs": 0, "added": 0, "libraries": [],
              "missing": missing, "skipped": [{"title": t, "why": NOT_HERE} for t in missing], "note": "",
              "backup": str(bdir)}
    bdir.mkdir(parents=True, exist_ok=True)
    plans = []                                               # build everything first, write after
    for root, items in groups.items():
        dbf, pref_f, sub = root / "database V2", root / "neworder.pref", root / "Subcrates"
        crate_f, parent_f = sub / f"{cname}.crate", sub / f"{PARENT}.crate"
        db = dbf.read_bytes() if dbf.exists() else _rec("vrsn", _txt(DB_HEADER))
        known = library_paths(db)
        rels = list(dict.fromkeys(rel for rel, _ in items))
        added = b"".join(_track(s["path"], rel, s) for rel, s in {r: s for r, s in items}.items() if rel not in known)
        plans.append((root, dbf, pref_f, sub, crate_f, parent_f, db + added, sum(1 for r in rels if r not in known),
                      _order(pref_f.read_bytes() if pref_f.exists() else None, [PARENT, cname]), _crate(rels)))
        report["songs"] += len(rels)
        report["libraries"].append("this Mac" if root == MAIN else root.parent.name)
    try:
        for root, dbf, pref_f, sub, crate_f, parent_f, db, n_added, pref, crate in plans:
            if not root.exists():
                manifest["new_dirs"].append(str(root))
            sub.mkdir(parents=True, exist_ok=True)
            for f in (dbf, pref_f, crate_f):
                if f.exists():
                    saved = f"{len(manifest['files']):03d}_{f.name}"
                    shutil.copy2(f, bdir / saved)
                    manifest["files"].append([str(f), saved])
                else:
                    manifest["new_files"].append(str(f))
            if not parent_f.exists():
                manifest["new_files"].append(str(parent_f))
                _atomic(parent_f, _crate([]))
            _atomic(dbf, db)
            _atomic(crate_f, crate)
            _atomic(pref_f, pref)
            report["added"] += n_added
    finally:
        _atomic(bdir / "manifest.json", json.dumps(manifest).encode())
    return report


def _atomic(f: Path, data: bytes) -> None:
    tmp = f.with_name(f.name + ".c9tmp")
    try:
        tmp.write_bytes(data)
    except OSError as e:
        e.filename = e.filename or str(tmp)                  # names the disk that is full
        raise
    tmp.replace(f)


def _backups(data_dir: Path) -> list[Path]:
    """The sends that can be undone, newest first."""
    root = data_dir / "serato-backups"
    return sorted((d for d in root.iterdir() if (d / "manifest.json").exists()), reverse=True) if root.exists() else []


@_plain_errors()
def undo(data_dir: Path) -> dict:
    """Put Serato's files back as they were before the last send."""
    if running():
        raise SendError("Serato DJ is open. Quit it first, then undo.")
    left = "There's nothing to undo."
    for bdir in _backups(data_dir):
        m = json.loads((bdir / "manifest.json").read_text())
        if m.get("kind") == "serato4":
            return _undo_serato4(m, bdir, data_dir)
        if m.get("kind") != "analysis":
            return _undo_files(m, bdir)
        reasons, restored = _undo_analysis(m, data_dir)
        if not reasons:
            shutil.rmtree(bdir, ignore_errors=True)
            return {"undone": m["crate"], "kind": "analysis"}
        only_changed = not restored and set(reasons.values()) == {"changed"}
        _atomic(bdir / "manifest.json", json.dumps(
            {**m, "tags": {p: m["tags"][p] for p in reasons}, "told": True}).encode())
        left = _not_restored(reasons, restored)
        if not (only_changed and m.get("told")):
            break
    raise SendError(left)


def _not_restored(reasons: dict[str, str], restored: int) -> str:
    said = f"Undo restored {restored} of {restored + len(reasons)} files."
    for reason, before, after in (
            ("blocked", "It couldn't restore", "Make them writable or connect their drive, then use Undo again."),
            ("cloud", "These songs are only in the cloud, so they weren't touched",
             "Download them to this Mac, then use Undo again."),
            ("damaged", "These files are damaged", "Put a good copy in the same place or delete the damaged file, then "
                                                   "use Undo again."),
            ("changed", "These songs changed after the send, so they stay as they are now",
             "To restore them too, first undo what changed them, such as a sync in the Sync tab, then use Undo again. "
             "If they are still changed then, Undo goes on to the send before this one.")):
        names = ", ".join(os.path.basename(p) for p, why in reasons.items() if why == reason)
        if names:
            said += f" {before}: {names}. {after}"
    for full in sorted(set(reasons.values()) - {"blocked", "damaged", "changed", "cloud"}):
        said += f" {full.replace('try again', 'use Undo again')}"
    return said


def _undo_files(m: dict, bdir: Path) -> dict:
    for orig, saved in m["files"]:
        shutil.copy2(bdir / saved, orig)
    for f in m["new_files"]:
        Path(f).unlink(missing_ok=True)
    for d in m.get("new_dirs", []):
        shutil.rmtree(d, ignore_errors=True)                  # a library the send created on a drive
    shutil.rmtree(bdir, ignore_errors=True)
    return {"undone": m["crate"].replace("%%", " › ")}


# ---------------------------------------------------------------- reading your crates (Analyze & Prep source)
def libraries() -> list[Path]:
    """Every Serato library: this Mac's, then each connected drive's."""
    out = [MAIN] if MAIN.exists() else []
    vols = Path("/Volumes")
    for v in sorted(vols.iterdir()) if vols.exists() else []:
        lib = v / "_Serato_"
        if os.path.isdir(lib) and lib.resolve() != MAIN.resolve():   # False for a drive macOS keeps from the app
            out.append(lib)
    return out


def _abs(root: Path, rel: str) -> str:
    return "/" + rel if root == MAIN else str(root.parent / rel)


def crates() -> list[dict]:
    """[{id, name ("Parent › Child"), library, tracks, on_disk}] for every crate in every library."""
    out = []
    for root in libraries():
        for f in sorted((root / "Subcrates").glob("*.crate")):
            try:
                paths = [_abs(root, p) for p in crate_tracks(f.read_bytes())]
            except (OSError, ValueError, KeyError, struct.error):
                continue
            if not paths:                       # e.g. a parent crate that only holds subcrates
                continue
            out.append({"id": f"{root}|{f.name}", "name": f.stem.replace("%%", " › "),
                        "library": "this Mac" if root == MAIN else root.parent.name,
                        "tracks": len(paths), "on_disk": sum(os.path.isfile(p) for p in paths)})
    return out


def all_songs() -> list[str]:
    """Full paths of every song in every Serato library on this Mac and connected drives."""
    out = []
    for root in libraries():
        try:
            out += [_abs(root, p) for p in library_paths((root / "database V2").read_bytes())]
        except (OSError, ValueError, KeyError, struct.error):
            continue
    return out


def crate_files(crate_id: str) -> tuple[str, list[str]]:
    """(crate name, the songs' full paths) for a crate from crates()."""
    root_s, _, fname = crate_id.partition("|")
    root = Path(root_s)
    if root not in libraries() or "/" in fname or not fname.endswith(".crate"):
        raise ValueError("That crate isn't in a Serato library on this Mac or a connected drive.")
    f = root / "Subcrates" / fname
    if not f.is_file():
        raise ValueError("That crate isn't there any more. Pick another.")
    return f.stem.replace("%%", " › "), [_abs(root, p) for p in crate_tracks(f.read_bytes())]


# ---------------------------------------------------------------- analysis into the files (Analyze & Prep send)
def _frames_of(tags) -> dict[str, bytes]:
    return {fr.desc: bytes(fr.data) for fr in tags.getall("GEOB") if fr.desc in ("Serato Tempo Map", "Serato BeatGrid",
                                                                                    "Serato Markers2")}


def _held(f) -> dict:
    """What Undo would replace in a song."""
    tags = f.tags if f is not None and hasattr(f.tags, "getall") else {}
    return {"frames": {k: base64.b64encode(v).decode() for k, v in _frames_of(tags).items()} if tags else {},
            "text": {k: [str(t) for t in tags[k].text] for k in ("TBPM", "TKEY", "TCON") if k in tags}}


def _send_file(path: str, r: dict, hot_cues: bool, ours: dict, saved: dict, report: dict) -> str | None:
    """One file's part of send_analysis: the reason it was skipped, or None once it is written."""
    import mutagen
    import analysis
    import hotcues
    import seratotags as st
    from gridjobs import cues_of
    f = mutagen.File(path)
    old = _frames_of(f.tags) if f is not None and f.tags is not None and hasattr(f.tags, "getall") else {}
    text = {k: ([int(f.tags[k].encoding), list(f.tags[k].text)] if k in f.tags else None)
            for k in ("TBPM", "TKEY", "TCON")} \
        if f is not None and f.tags is not None and hasattr(f.tags, "getall") else {}
    # whose cues are in the file now: ours, as we left them, or yours (anything changed in Serato)
    mine_now = old.get("Serato Markers2")
    in_file = st.read_markers2(mine_now) if mine_now else []
    prev = ours.get(path) or {}
    theirs = []
    if mine_now and base64.b64encode(mine_now).decode() != prev.get("m2"):
        theirs = [(n, d) for n, d in in_file if n in ("CUE", "LOOP")]
    elif mine_now:                                       # unchanged since our last send: yours from then
        theirs = [(n, base64.b64decode(d)) for n, d in prev.get("keep", [])]
    taken = {(n, d[1]) for n, d in theirs}
    shift = st.shift_for(path)
    their_at = [struct.unpack(">I", d[2:6])[0] / 1000 - shift for n, d in theirs]
    bar = 240.0 / float(r["bpm"]) if r.get("bpm") else 0
    cues, kept = [], 0
    for c in cues_of(r, hot_cues):
        kind = "LOOP" if c.get("end") is not None else "CUE"
        if (kind, hotcues.PADS.index(c["pad"])) in taken or any(abs(c["start"] - y) < bar * 0.99 for y in their_at):
            kept += 1
            continue
        cues.append(c)
    fr = st.frames(r, path, cues)
    if fr is None:
        return "no single-tempo beat grid in this analysis"
    if in_file:                                          # your colour, cues and Flips go back in with the app's
        entries = st.read_markers2(fr["Serato Markers2"])
        colour = [e for e in in_file if e[0] == "COLOR"] or [e for e in entries if e[0] == "COLOR"]
        rest = [e for e in entries if e[0] != "COLOR"]
        other = [e for e in in_file if e[0] not in ("COLOR", "CUE", "LOOP", "BPMLOCK")]
        fr["Serato Markers2"] = st.wrap_markers2(b"".join(st._entry(n, d) for n, d in colour + theirs + rest + other))
    before = os.stat(path)
    saved[path] = {"frames": {k: base64.b64encode(v).decode() for k, v in old.items()}, "text": text}
    try:
        st.write(path, fr)
    except Exception:
        now = os.stat(path)
        if (now.st_mtime_ns, now.st_size) == (before.st_mtime_ns, before.st_size):
            del saved[path]                              # untouched: Undo must not try to rewrite it
        else:
            with suppress(Exception):                    # a damaged file: Undo says so
                saved[path]["wrote"] = _held(mutagen.File(path))
        raise
    ours[path] = {"m2": base64.b64encode(fr["Serato Markers2"]).decode(),
                  "keep": [[n, base64.b64encode(d).decode()] for n, d in theirs]}
    try:
        analysis.write_tags(path, r.get("bpm"), r.get("key"), None)
    finally:
        with suppress(Exception):
            saved[path]["wrote"] = _held(mutagen.File(path))
        tagged(path, before)
    report["hot_cues"] += len(cues)
    report["kept_yours"] += kept
    return None


@_plain_errors()
def send_analysis(items: list[dict], data_dir: Path, hot_cues: bool = True) -> dict:
    """Write each analyzed track's beat grid (locked), hot cues, loops, BPM and key into its file, for Serato.
    Your colour, cues, loops and Flips in Serato stay: the app's cues go on free pads only, and never within a bar
    of yours."""
    if running():
        raise SendError("Serato DJ is open. Quit it first: it rewrites cues in the files when it closes.")
    sent_f = data_dir / "sent-serato.json"
    ours = json.loads(sent_f.read_text()) if sent_f.exists() else {}      # path -> {m2: what we wrote, keep: yours}
    bdir = data_dir / "serato-backups" / _stamp()
    bdir.mkdir(parents=True, exist_ok=True)
    manifest = {"created": time.time(), "kind": "analysis", "crate": f"analysis of {len(items)} tracks",
                "tags": {}, "sent_before": ours.copy()}
    report = {"sent": 0, "skipped": [], "hot_cues": 0, "kept_yours": 0, "backup": str(bdir)}
    seen = set()
    try:
        for it in items:
            path = it.get("path")
            label = it.get("title") or Path(path or "?").stem
            if not filefinder.usable(path):
                why = "the file isn't on this Mac or a connected drive"
            elif Path(path).suffix.lower() not in (".mp3", ".wav", ".aif", ".aiff"):
                why = "Serato tags for this file type aren't supported yet"
            elif path in seen:                                   # a second write would replace what Undo restores
                continue
            else:
                seen.add(path)
                try:
                    why = _send_file(path, it.get("result") or {}, hot_cues, ours, manifest["tags"], report)
                except Exception as e:
                    why = faults.report(e)
                    why = _plain(e, path) or why
            if why:
                report["skipped"].append({"title": label, "why": why})
            else:
                report["sent"] += 1
    finally:
        if manifest["tags"]:
            _atomic(bdir / "manifest.json", json.dumps(manifest).encode())
            _atomic(sent_f, json.dumps(ours).encode())
        else:                                                    # nothing written: nothing to undo
            shutil.rmtree(bdir, ignore_errors=True)
    return report


def _undo_analysis(m: dict, data_dir: Path) -> tuple[dict[str, str], int]:
    """Restore each file's tags: (why each of the others wasn't, files restored). The reason is "changed", "blocked",
    "damaged", "cloud", or the sentence that names a full disk."""
    import mutagen
    from mutagen.id3 import GEOB, TBPM, TCON, TKEY
    sent_f, sent_before = data_dir / "sent-serato.json", m.get("sent_before") or {}
    ours = json.loads(sent_f.read_text()) if sent_f.exists() else {}
    left, restored = {}, 0
    for path, saved in m["tags"].items():
        try:
            before = os.stat(path)
            if filefinder.cloud_only(before):
                left[path] = "cloud"
                continue
            f = mutagen.File(path)
            if f.tags is None:
                f.add_tags()
            held = _held(f)
            if held == {"frames": saved["frames"], "text": {k: v[1] for k, v in saved["text"].items() if v}}:
                restored += 1
                continue
            if "wrote" in saved:
                changed = held != saved["wrote"]
            else:                                            # sent by an older version, which kept only the cues
                cues = (ours.get(path) or {}).get("m2")
                changed = cues is not None and held["frames"].get("Serato Markers2") != cues
            if changed:
                left[path] = "changed"
                continue
            for desc in ("Serato Tempo Map", "Serato BeatGrid", "Serato Markers2"):
                f.tags.delall(f"GEOB:{desc}")
            for desc, b64 in saved["frames"].items():
                f.tags.add(GEOB(encoding=0, mime="application/octet-stream", filename="", desc=desc,
                                data=base64.b64decode(b64)))
            for k, cls in (("TBPM", TBPM), ("TKEY", TKEY), ("TCON", TCON)):
                f.tags.delall(k)
                if saved["text"].get(k) is not None:
                    enc, text = saved["text"][k]
                    f.tags.add(cls(encoding=enc, text=text))
            f.save(v2_version=4) if path.lower().endswith(".mp3") else f.save()
            tagged(path, before)
            restored += 1
        except Exception as e:
            if isinstance(e, FileNotFoundError) and not _drive_away(path):
                continue
            faults.report(e)
            # mutagen wraps the system's error for a locked file
            cause = e.args[0] if e.args and isinstance(e.args[0], OSError) else e
            if disk_full(cause):
                left[path] = _plain(e, path)
            else:
                left[path] = "blocked" if isinstance(cause, OSError) else "damaged"
    for path in m["tags"].keys() - left.keys():
        if path in sent_before:
            ours[path] = sent_before[path]
        else:
            ours.pop(path, None)
    _atomic(sent_f, json.dumps(ours).encode())
    return left, restored
