"""Send Analyze results straight into rekordbox's own library, with no XML import.

A track is found by its rekordbox ID or file path, else by title, artist and length when that entry's file holds
the very same audio (see `_same_song`). For each track that is already in the rekordbox collection, this writes:

- the beat grid into the track's analysis files, where rekordbox keeps its own grid: the beat list in the
  .DAT file and the precise (sub-millisecond) copy in the .EXT file;
- the phrases into the .EXT file as rekordbox's own phrase strip (Intro / Up / Down / Chorus / Outro);
- the BPM and key into the library;
- memory cues: "Vocal" where each vocal stretch starts (when vocals were analyzed and there are no phrases to
  carry them) and "Bar 1" (when that option was ticked). Earlier cues with those names that this app added are
  replaced; every other cue is left alone;
- hot cues A-H (automatic, or as you changed them in the player), each on its pad with its name and colour, and
  hot cue loops with their end and length (any length; whole beats and beat fractions get rekordbox's beat size). A pad
  that already holds a hot cue of yours keeps it: the app's cue for that pad is left out. Hot cues the app sent
  before are recognised by their IDs (kept in sent-hotcues.json, with how each was written) and replaced, unless
  you changed one in rekordbox since (moved, renamed, recoloured): then it counts as yours and stays.

rekordbox must be closed while this runs. Everything it will change (the library database and each track's
analysis files) is copied to a backup first, and `undo()` puts the backup back.

Analysis file layout (big-endian): a 28-byte file header ("PMAI", header length, file length, …) followed by
tags, each "XXXX" + header length + tag length. Only the PQTZ, PQT2 and PSSI tags are rebuilt; every other byte
of the file is kept as it was.
"""
import json
import math
import os
import shutil
import struct
import subprocess
import time
import unicodedata
import uuid
from pathlib import Path, PurePosixPath

import faults
import filefinder
from libsync.rekordbox_library import dropbox_roots

KEEP_BACKUPS = 3
PHRASE_KIND = {"Intro": 1, "Up": 2, "Down": 3, "Chorus": 5, "Outro": 6}   # rekordbox's "high" phrase set
OUR_CUES = ("Vocal", "Bar 1")                     # memory cue names this app owns (replaced on each send)
ENHARMONIC = {"C#": "Db", "Db": "C#", "D#": "Eb", "Eb": "D#", "F#": "Gb", "Gb": "F#", "G#": "Ab", "Ab": "G#",
              "A#": "Bb", "Bb": "A#"}


class SendError(Exception):
    pass


def rekordbox_running() -> bool:
    return subprocess.run(["pgrep", "-xq", "rekordbox"]).returncode == 0


# ------------------------------------------------------------------ analysis file tags
def read_anlz(raw: bytes) -> tuple[bytes, list[list]]:
    if raw[:4] != b"PMAI":
        raise SendError("Not a rekordbox analysis file.")
    lh = struct.unpack(">I", raw[4:8])[0]
    if struct.unpack(">I", raw[8:12])[0] != len(raw):
        raise SendError("Analysis file length doesn't match its header.")
    tags, i = [], lh
    while i < len(raw):
        fourcc = raw[i:i + 4].decode("ascii", "replace")
        tl = struct.unpack(">I", raw[i + 8:i + 12])[0]
        if tl < 12 or i + tl > len(raw):
            raise SendError(f"Damaged tag {fourcc} in analysis file.")
        tags.append([fourcc, raw[i:i + tl]])
        i += tl
    return raw[:lh], tags


def write_anlz(header: bytes, tags: list[list]) -> bytes:
    body = b"".join(t[1] for t in tags)
    total = len(header) + len(body)
    return header[:8] + struct.pack(">I", total) + header[12:] + body


def _tag(fourcc: str, head: bytes, body: bytes) -> bytes:
    lh = 12 + len(head)
    return fourcc.encode() + struct.pack(">II", lh, lh + len(body)) + head + body


def build_pqtz(old: bytes | None, beats: list[tuple[int, int, int]]) -> bytes:
    """Beat list: (beat in bar 1-4, tempo × 100, time in ms) per beat."""
    keep = old[12:20] if old else struct.pack(">II", 0, 0x80000)
    head = keep + struct.pack(">I", len(beats))
    body = b"".join(struct.pack(">HHI", b, t, ms) for b, t, ms in beats)
    return _tag("PQTZ", head, body)


def build_pqt2(old: bytes, beats: list[tuple[int, int, int]], fracs: list[int]) -> bytes:
    """Precise grid: first and last beat as anchors, then each beat's fraction of a millisecond (×1000);
    a header field holds the sum of every beat's number, tempo and time from the beat list."""
    pad1, pad2 = old[12:16], old[20:24]
    u4u5 = old[48:56] if len(old) >= 56 else bytes(8)
    check = sum(b + t + ms for b, t, ms in beats) & 0xFFFFFFFF
    first, last = beats[0], beats[-1]
    head = (pad1 + struct.pack(">I", 0x01000002) + pad2
            + struct.pack(">HHI", *first) + struct.pack(">HHI", *last)
            + struct.pack(">II", len(beats), check) + u4u5)
    body = b"".join(struct.pack(">H", f) for f in fracs)
    return _tag("PQT2", head, body)


def build_pssi(phrases: list[tuple[int, int]], end_beat: int) -> bytes:
    """Phrase strip, rekordbox's "high" set: (start beat, kind) per phrase."""
    head = struct.pack(">HHHH", 0, 24, len(phrases), 1) + bytes(6) + struct.pack(">H", end_beat) + bytes(4)
    body = b""
    for n, (beat, kind) in enumerate(phrases, 1):
        k1 = 1 if kind in (5, 6) else 0
        body += struct.pack(">HHHBBBBBBHHHBBBBH", n, beat, kind, 0, k1, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0)
    return _tag("PSSI", head, body)


# ------------------------------------------------------------------ grid → rekordbox data
def grid_beats(r: dict) -> tuple[list[tuple[int, int, int]], list[int], float, float] | None:
    """The track's grid as rekordbox stores it: beats from near the start to the end, one steady tempo."""
    secs = r.get("sections") or []
    if not secs or not r.get("bpm"):
        return None
    s = secs[0]
    bpm = float(s["bpm"])
    period = 60.0 / bpm
    shift = float(r.get("rb_shift") or 0.0)
    t = float(s["start"]) + shift
    bn = int(s.get("beat") or 1)
    while t - period >= 0:                         # rekordbox's grid starts within the first beat
        t -= period
        bn = (bn - 2) % 4 + 1
    duration = float(r.get("duration") or 0) + shift
    tempo = int(round(bpm * 100))
    beats, fracs = [], []
    k = 0
    while True:
        tk = t + k * period
        if tk > duration or k > 20000:
            break
        ms = tk * 1000.0
        whole = math.floor(ms)
        frac = int(round((ms - whole) * 1000))
        if frac >= 1000:
            whole, frac = whole + 1, 0
        beats.append(((bn - 1 + k) % 4 + 1, tempo, whole))
        fracs.append(frac)
        k += 1
    if len(beats) < 8:
        return None
    return beats, fracs, t, period


def phrase_beats(r: dict, first: float, period: float, n_beats: int) -> list[tuple[int, int]]:
    shift = float(r.get("rb_shift") or 0.0)
    out = []
    for p in r.get("phrases") or []:
        kind = PHRASE_KIND.get(p.get("kind"))
        if not kind:
            continue
        beat = max(1, min(n_beats, round((float(p["start"]) + shift - first) / period) + 1))
        if out and beat <= out[-1][0]:
            continue
        out.append((beat, kind))
    if out:
        out[0] = (1, out[0][1])                    # the strip starts at the first beat
    return out


def memory_cues(r: dict, bar1_cue: bool) -> list[tuple[str, float]]:
    shift = float(r.get("rb_shift") or 0.0)
    cues = []
    if not r.get("phrases"):
        cues += [("Vocal", float(v["start"]) + shift) for v in r.get("vocals") or []]
    if bar1_cue and r.get("downbeat") is not None:
        cues.append(("Bar 1", float(r["downbeat"]) + shift))
    return [(n, t) for n, t in cues if t >= 0]


# ------------------------------------------------------------------ backups
def _backup_root(data_dir: Path) -> Path:
    return data_dir / "rekordbox-backups"


def list_backups(data_dir: Path) -> list[dict]:
    out = []
    root = _backup_root(data_dir)
    for d in sorted(root.glob("*"), reverse=True) if root.exists() else []:
        try:
            m = json.loads((d / "manifest.json").read_text())
        except (OSError, ValueError):
            continue
        if m.get("complete"):
            out.append(m | {"dir": str(d)})
    return out


def _start_backup(data_dir: Path, db_path: Path, name: str) -> tuple[Path, dict]:
    d = _backup_root(data_dir) / (time.strftime("%Y-%m-%d %H.%M.%S") + f".{time.time_ns() % 10**9:09d}")   # never shared
    (d / "files").mkdir(parents=True, exist_ok=True)
    files = []
    for f in [db_path, db_path.with_name(db_path.name + "-wal"), db_path.with_name(db_path.name + "-shm"),
              db_path.with_name("masterPlaylists6.xml")]:
        if f.exists():
            files.append(_copy_in(d, f, len(files)))
    manifest = {"created": time.time(), "batch": name, "db": str(db_path), "files": files, "tracks": 0,
                "complete": False}
    return d, manifest


def _copy_in(d: Path, f: Path, n: int) -> list[str]:
    dst = d / "files" / f"{n:05d}_{f.name}"
    shutil.copy2(f, dst)
    return [str(f), dst.name]


def _mark_complete(d: Path, manifest: dict) -> None:
    manifest["complete"] = True
    (d / "manifest.json").write_text(json.dumps(manifest, indent=1))


def _delete_backup(d: Path) -> None:
    """The manifest goes first, so a backup that is only partly deleted is never offered to Undo."""
    try:
        (d / "manifest.json").unlink(missing_ok=True)
    except OSError:
        return
    shutil.rmtree(d, ignore_errors=True)


def _log(e: Exception) -> str:
    """`faults.report`, for when the full disk that caused `e` may stop the log being written too."""
    try:
        return faults.report(e)
    except Exception:
        return str(e)[:300] or faults.SORRY


def _prune_backups(data_dir: Path) -> None:
    for old in list_backups(data_dir)[KEEP_BACKUPS:]:
        _delete_backup(Path(old["dir"]))


def _restore(d: Path, manifest: dict) -> None:
    db = Path(manifest["db"])
    for extra in ("-wal", "-shm"):                  # a database without its old log must not pick up a new one
        p = db.with_name(db.name + extra)
        if p.exists() and not any(orig == str(p) for orig, _ in manifest["files"]):
            p.unlink()
    for orig, name in manifest["files"]:
        shutil.copy2(d / "files" / name, orig)


def undo(data_dir: Path, _allow_running: bool = False) -> dict:
    """Put back everything the last send changed."""
    if rekordbox_running() and not _allow_running:
        raise SendError("Quit rekordbox first, then undo.")
    backups = list_backups(data_dir)
    if not backups:
        raise SendError("There's nothing to undo.")
    b = backups[0]
    d = Path(b["dir"])
    try:
        _restore(d, b)
    except Exception as e:
        reason = _log(e).rstrip(".")
        raise SendError(f"Couldn't undo everything: {reason}. Your backup is still here, "
                        "so try Undo again once that's fixed.") from e
    _delete_backup(d)
    return {"restored": b["tracks"], "batch": b.get("batch"), "created": b.get("created")}


# ------------------------------------------------------------------ the send
def _key_id(db, models, key: str | None):
    if not key:
        return None
    names = [key]
    root, minor = (key[:-1], "m") if key.endswith("m") else (key, "")
    if root in ENHARMONIC:
        names.append(ENHARMONIC[root] + minor)
    for n in names:
        row = db.query(models.DjmdKey).filter_by(ScaleName=n).first()
        if row:
            return row.ID
    row = models.DjmdKey.create(ID=db.generate_unused_id(models.DjmdKey), ScaleName=key, Seq=1,
                                UUID=str(uuid.uuid4()))
    db.add(row)
    db.flush()
    return row.ID


def _close(db) -> None:
    """Close the session and every pooled connection, so no handle on rekordbox's library stays open."""
    try:
        if db.session is not None:
            db.close()
    finally:
        db.engine.dispose()


def _bump(value) -> str:
    try:
        return str(int(value or 0) + 1)
    except (TypeError, ValueError):
        return "1"


def _cue_state(row) -> list:
    """What the app remembers about a hot cue it wrote, to tell later whether you changed it in rekordbox."""
    return [int(row.Kind or 0), int(row.InMsec or 0), int(row.OutMsec if row.OutMsec is not None else -1),
            int(row.ColorTableIndex or 0), row.Comment or ""]


def _sent_ids(data_dir: Path) -> dict:
    try:
        return json.loads((data_dir / "sent-hotcues.json").read_text())
    except (OSError, ValueError):
        return {}


OFFSET_RATE, OFFSET_WINDOW = 11025, 45               # Hz; seconds of audio compared, twice


def _track(path, size, service, local_path=None, org_path=None) -> dict:
    return {"path": path, "size": size, "service": service, "local_path": local_path, "org_path": org_path}


def _track_of(c) -> dict:
    return _track(c.FolderPath, c.FileSize, c.ServiceID, c.rb_LocalFolderPath, c.OrgFolderPath)


def _file_of(track: dict) -> str | None:
    """The file an entry in the collection stands for, when it is here to open."""
    own = filefinder.own_files(track, dropbox_roots())
    return own[0] if len(own) == 1 and filefinder.usable(own[0]) else None


def _spellings(path: str) -> set[str]:
    """A path as it is and with its accents stored either way: rekordbox and the disk can differ."""
    return {path, unicodedata.normalize("NFC", path), unicodedata.normalize("NFD", path)}


def _entry(db, it: dict):
    """The collection entry with the item's rekordbox ID, or for its file."""
    from pyrekordbox.masterdb import models
    here = db.query(models.DjmdContent).filter_by(rb_local_deleted=0)
    c = here.filter_by(ID=str(it["rb_id"])).first() if it.get("rb_id") else None
    for p in (it.get("xml_path"), it.get("path")):
        c = c or (here.filter(models.DjmdContent.FolderPath.in_(_spellings(p))).first() if p else None)
    return c or _dropbox_entry(db, it.get("path"))


def _dropbox_entry(db, path: str | None):
    """The entry for a file in Dropbox, which rekordbox records without the Dropbox folder (see filefinder.py)."""
    from pyrekordbox.masterdb import models
    real, roots = PurePosixPath(os.path.realpath(path or "")), dropbox_roots()
    for root in roots:
        for folder in (root / "rekordbox", root):
            if not real.is_relative_to(folder):
                continue
            for c in (db.query(models.DjmdContent).filter_by(ServiceID=filefinder.DROPBOX, rb_local_deleted=0)
                      .filter(models.DjmdContent.FolderPath.in_(_spellings(f"/{real.relative_to(folder)}")))):
                own = filefinder.own_files(_track_of(c), roots)
                if len(own) == 1 and os.path.samefile(own[0], real):
                    return c
    return None


def _opening(path: str):
    """The file's first minute and a half, mono, for `_offset`."""
    import numpy as np
    r = subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-protocol_whitelist", "file", "-i", "file:" + path,
                        "-t", str(2 * OFFSET_WINDOW), "-vn", "-ac", "1", "-ar", str(OFFSET_RATE), "-f", "s16le", "-"],
                       capture_output=True)
    return np.frombuffer(r.stdout[:len(r.stdout) // 2 * 2], np.int16).astype(np.float32)


def _offset(a, b) -> float | None:
    """How many seconds later the recording starts in `b` than in `a` (both from `_opening`), or None when they
    aren't the same recording. Two stretches must match well and agree: a loop also matches itself a bar away."""
    import numpy as np
    found = []
    n = min(len(a), len(b)) // 2
    if n < 5 * OFFSET_RATE:
        return None
    for i in (0, n):
        x, y = a[i:i + n] - a[i:i + n].mean(), b[i:i + n] - b[i:i + n].mean()
        size = 1 << (2 * n - 1).bit_length()
        c = np.fft.irfft(np.fft.rfft(y, size) * np.conj(np.fft.rfft(x, size)), size)
        k = int(np.argmax(c))
        if c[k] < 0.7 * math.sqrt(float(x @ x) * float(y @ y)) or c[k] <= 0:
            return None
        found.append((k - size if k > size // 2 else k) / OFFSET_RATE)
    return found[0] if abs(found[0] - found[1]) <= 0.005 and abs(found[0]) <= 1 else None


def _copies(db, content, shift: float, path: str) -> list:
    """The same song's other entries in the collection (same title, artist and length; with no artist, the same
    file size too), each with how far to move the hot cues of the analyzed file (`path`), so they land on the same
    beats: where the recording starts in the copy's own file, measured, plus rekordbox's MP3 allowance for it.
    A file of exactly the same size isn't measured: it starts at the same point (150 of 150 checked).
    Another recording under the same name is left out. When one of the two files isn't here to compare, the copy
    is only trusted when it's byte-for-byte the same size."""
    import beatgrid
    analyzed, mine = None, filefinder.usable(path)
    from pyrekordbox.masterdb import models
    out = []
    for o in db.query(models.DjmdContent).filter_by(Title=content.Title, ArtistID=content.ArtistID):
        if o.ID == content.ID or o.rb_local_deleted or abs((o.Length or 0) - (content.Length or 0)) > 1:
            continue
        same_size = o.FileSize == content.FileSize
        if not content.ArtistID and not same_size:
            continue
        theirs = _file_of(_track_of(o))
        if theirs and mine:
            trim, later = beatgrid.mp3_trim(theirs), 0.0
            if os.path.getsize(path) != os.path.getsize(theirs) or trim != beatgrid.mp3_trim(path):
                analyzed = analyzed if analyzed is not None else _opening(path)
                later = _offset(analyzed, _opening(theirs))
            if later is not None:
                out.append((o, later + trim))
        elif same_size:
            out.append((o, beatgrid.mp3_trim(theirs) if theirs else shift))
    return out


def _norm(s: str | None) -> str:
    return " ".join(unicodedata.normalize("NFC", s or "").casefold().split())


def _song_index(db) -> dict:
    """The collection by (title, artist): [(ID, length, path, file size, analysis path, service, local
    path, original path)], newest entry first."""
    from pyrekordbox.masterdb import models as m
    out: dict = {}
    rows = (db.query(m.DjmdContent.ID, m.DjmdContent.Length, m.DjmdContent.FolderPath, m.DjmdContent.FileSize,
                     m.DjmdContent.AnalysisDataPath, m.DjmdContent.ServiceID, m.DjmdContent.rb_LocalFolderPath,
                     m.DjmdContent.OrgFolderPath, m.DjmdContent.Title, m.DjmdArtist.Name)
            .outerjoin(m.DjmdArtist, m.DjmdArtist.ID == m.DjmdContent.ArtistID)
            .filter(m.DjmdContent.rb_local_deleted == 0).order_by(m.DjmdContent.created_at.desc(), m.DjmdContent.ID))
    for *entry, title, artist in rows:
        out.setdefault((_norm(title), _norm(artist)), []).append(entry)
    return out


def _audio_id(path: str) -> str | None:
    """A fingerprint of the file's audio as stored, whatever its tags say."""
    r = subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-protocol_whitelist", "file", "-i", "file:" + path,
                        "-map", "0:a:0", "-c", "copy", "-f", "md5", "-"], capture_output=True, text=True)
    return r.stdout.strip() if r.returncode == 0 else None


def _same_song(it: dict, index: dict, share: Path, used: set) -> tuple[str | None, str]:
    """The collection entry with the item's title, artist and length whose file holds the same audio, as (ID, "")
    or (None, why not). Another encode of the same song often starts 10-50 ms earlier or later, which nothing in the
    file tells, so its grid would be off: those are never matched."""
    import beatgrid
    r, path = it.get("result") or {}, it.get("path") or ""
    title = _norm(it.get("title"))
    found = [e for e in index.get((title, _norm(it.get("artist"))), []) if title
             and abs((e[1] or 0) - float(r.get("duration") or 0)) <= 1.5]
    if not found:
        return None, "not in your rekordbox collection"
    here = filefinder.usable(path)
    mine = _audio_id(path) if here else None
    same = []
    for e in found:
        theirs = _file_of(_track(e[2], e[3], *e[5:])) if here else None
        if theirs:
            ok = (mine and _audio_id(theirs) == mine
                  and abs(beatgrid.mp3_trim(theirs) - float(r.get("rb_shift") or 0.0)) < 0.001)
        else:                                       # one of the two files isn't here to compare: same size to the byte
            ok = it.get("size") and e[3] == it["size"]
        if ok:
            same.append(e)
    if not same:
        return None, ("rekordbox has this song as a different file; analyze that one instead" if here else
                      "its file has moved since; analyze it again where it is now")
    free = [e for e in same if e[0] not in used]
    if not free:
        return None, "the same song is in this list twice; it was sent once"
    ready = [e for e in free if e[4] and (share / e[4].lstrip("/")).is_file()]
    return (ready or free)[0][0], ""


def send(items: list[dict], db_path: str, data_dir: Path, name: str, bar1_cue: bool = False,
         hot_cues: bool = True, _allow_running: bool = False) -> dict:
    """items: [{path, title, artist, size, rb_id?, moved?, result}] (result as the Analyze tab keeps it, edits applied;
    size: the analyzed file's, in bytes; moved: whether the file was found only by its name)."""
    if rekordbox_running() and not _allow_running:
        raise SendError("Quit rekordbox first. It must be closed while the app writes into its library.")
    db_path = Path(db_path)
    if not db_path.is_file():
        raise SendError("Couldn't find rekordbox's library.")
    share = db_path.parent / "share"

    import pyrekordbox.masterdb.database as rbdb
    from pyrekordbox.masterdb import models
    if _allow_running:                               # tests on a copy while rekordbox is open
        rbdb.get_rekordbox_pid = lambda: 0
    bdir, manifest = _start_backup(data_dir, db_path, name)
    report = {"sent": 0, "skipped": [], "phrases": 0, "hot_cues": 0, "kept_yours": 0, "copies": 0, "backup": str(bdir)}
    import hotcues
    from gridjobs import cues_of
    sent_ids = _sent_ids(data_dir)                   # content id -> UUIDs of hot cues this app wrote
    cues_touched = False
    sent_file = data_dir / "sent-hotcues.json"
    written: list[tuple[Path, bytes]] = []
    db = rbdb.MasterDatabase(path=str(db_path), db_dir=str(db_path.parent))
    db.playlist_xml = None        # playlists aren't touched, so leave rekordbox's playlist file alone
    try:
        matches = [_entry(db, it) for it in items]        # these come first: a song found by title never takes their entry
        sure = [c is None or filefinder.is_the_song(it.get("path"), it.get("size"), _track_of(c), it.get("moved"))
                for it, c in zip(items, matches)]
        used, index = {c.ID for c, ok in zip(matches, sure) if c and ok}, None
        for it, content, ok in zip(items, matches, sure):
            label = it.get("title") or Path(it.get("path") or "").stem
            r = it.get("result") or {}
            if not ok:
                report["skipped"].append({"title": label, "why": filefinder.MAYBE_ANOTHER})
                continue
            if content is None:
                index = index if index is not None else _song_index(db)
                cid, why = _same_song(it, index, share, used)
                if cid is None:
                    report["skipped"].append({"title": label, "why": why})
                    continue
                used.add(cid)
                content = db.query(models.DjmdContent).filter_by(ID=cid).first()
            if not content.AnalysisDataPath:
                report["skipped"].append({"title": label, "why": "rekordbox hasn't analyzed it yet"})
                continue
            dat = share / content.AnalysisDataPath.lstrip("/")
            ext = dat.with_suffix(".EXT")
            if not dat.is_file():
                report["skipped"].append({"title": label, "why": "rekordbox's analysis file is missing"})
                continue
            if len(r.get("sections") or []) > 1:
                report["skipped"].append({"title": label, "why": "its grid has tempo changes (analyze it again)"})
                continue
            g = grid_beats(r)
            if g is None:
                report["skipped"].append({"title": label, "why": "no beat grid in this analysis"})
                continue
            beats, fracs, first, period = g

            # Analysis files, built in memory first; written only after the database is saved.
            for f in (dat, ext):
                if f.is_file():
                    manifest["files"].append(_copy_in(bdir, f, len(manifest["files"])))
            head, tags = read_anlz(dat.read_bytes())
            old = next((t for t in tags if t[0] == "PQTZ"), None)
            new = build_pqtz(old[1] if old else None, beats)
            if old:
                old[1] = new
            else:
                tags.append(["PQTZ", new])
            written.append((dat, write_anlz(head, tags)))
            sent_phrases = False
            if ext.is_file():
                head, tags = read_anlz(ext.read_bytes())
                old2 = next((t for t in tags if t[0] == "PQT2"), None)
                if old2:
                    old2[1] = build_pqt2(old2[1], beats, fracs)
                pb = phrase_beats(r, first, period, len(beats))
                if pb:
                    pssi = build_pssi(pb, len(beats))
                    oldp = next((t for t in tags if t[0] == "PSSI"), None)
                    if oldp:
                        oldp[1] = pssi
                    else:
                        tags.append(["PSSI", pssi])
                    sent_phrases = True
                written.append((ext, write_anlz(head, tags)))

            # Library: BPM, key, memory cues.
            content.BPM = int(round(float(r["bpm"]) * 100))
            kid = _key_id(db, models, r.get("key"))
            if kid:
                content.KeyID = str(kid)
            content.AnalysisUpdated = _bump(content.AnalysisUpdated)
            cues = memory_cues(r, bar1_cue)
            mine = (db.query(models.DjmdCue).filter_by(ContentID=content.ID, Kind=0)
                    .filter(models.DjmdCue.Comment.in_(OUR_CUES)).all())
            if mine or cues:
                for row in mine:
                    db.delete(row)
                for cname, t in cues:
                    ms = int(round(t * 1000))
                    db.add(models.DjmdCue.create(
                        ID=str(db.generate_unused_id(models.DjmdCue)), ContentID=content.ID, InMsec=ms,
                        InFrame=int(ms * 150 // 1000), InMpegFrame=0, InMpegAbs=0, OutMsec=-1, OutFrame=0,
                        OutMpegFrame=0, OutMpegAbs=0, Kind=0, Color=-1, ColorTableIndex=0, ActiveLoop=0,
                        Comment=cname, BeatLoopSize=0, CueMicrosec=0, ContentUUID=content.UUID,
                        UUID=str(uuid.uuid4())))
                content.CueUpdated = _bump(content.CueUpdated)
            if hot_cues or r.get("cues_edited"):          # cues you placed or changed by hand always go
                cues_touched = True
                bar_s = 240.0 / float(r["bpm"])
                base = float(r.get("rb_shift") or 0.0)
                for target, shift in [(content, base)] + _copies(db, content, base, it.get("path") or ""):
                    ours = sent_ids.get(str(target.ID)) or {}
                    if isinstance(ours, list):                   # written by 0.11.0-0.11.1: IDs only
                        ours = {u: None for u in ours}
                    rows = (db.query(models.DjmdCue).filter_by(ContentID=target.ID)
                            .filter(models.DjmdCue.Kind.in_(list(hotcues.KIND.values()))).all())
                    taken, yours_at = set(), []
                    for row in rows:
                        was = ours.get(row.UUID, False)
                        if was is not False and (was is None or was == _cue_state(row)):
                            db.delete(row)                       # the app's earlier cue, as it left it: replaced below
                            continue
                        if not row.rb_local_deleted:             # yours, or one of the app's you changed in rekordbox
                            taken.add(row.Kind)                  # your own cue on this pad: kept
                            yours_at.append((row.InMsec or 0) / 1000)
                    new_ids = {}
                    for c in cues_of(r, hot_cues):
                        if target is not content and c["start"] + shift < -0.02:
                            continue                             # this copy starts after that point of the song
                        kind = hotcues.KIND[c["pad"]]
                        near = any(abs(c["start"] + shift - y) < bar_s * 0.99 for y in yours_at)
                        if kind in taken or near:                # your cue is on this pad, or already at this spot
                            report["kept_yours"] += 1
                            continue
                        ms = int(round(max(0.0, c["start"] + shift) * 1000))
                        out_ms, out_frame, loop_size = -1, 0, 0
                        if c.get("end") is not None:                 # a hot cue loop
                            out_ms = int(round((c["end"] + shift) * 1000))
                            out_frame = int(out_ms * 150 // 1000)
                            loop_size = hotcues.beat_loop_size(c["start"], c["end"], r.get("bpm"))
                        u = str(uuid.uuid4())
                        db.add(models.DjmdCue.create(
                            ID=str(db.generate_unused_id(models.DjmdCue)), ContentID=target.ID, InMsec=ms,
                            InFrame=int(ms * 150 // 1000), InMpegFrame=0, InMpegAbs=0, OutMsec=out_ms, OutFrame=out_frame,
                            OutMpegFrame=0, OutMpegAbs=0, Kind=kind, Color=255, ColorTableIndex=int(c.get("color") or 22),
                            ActiveLoop=0, Comment=c.get("name") or "", BeatLoopSize=loop_size, CueMicrosec=0,
                            ContentUUID=target.UUID, UUID=u))
                        new_ids[u] = [kind, ms, out_ms, int(c.get("color") or 22), c.get("name") or ""]
                        report["hot_cues"] += 1
                    if new_ids or ours:
                        target.CueUpdated = _bump(target.CueUpdated)
                        sent_ids[str(target.ID)] = new_ids
                    if target is not content and new_ids:
                        report["copies"] += 1
            report["sent"] += 1
            report["phrases"] += sent_phrases
        if report["sent"]:
            if rekordbox_running() and not _allow_running:     # comparing files can take a while
                raise SendError("rekordbox was opened during the send, so nothing was changed. Quit it and send again.")
            manifest["tracks"] = report["sent"]
            if cues_touched and sent_file.exists():
                manifest["files"].append(_copy_in(bdir, sent_file, len(manifest["files"])))
            _mark_complete(bdir, manifest)          # before the commit, so Undo works whatever happens from here on
            db.commit()
    except Exception:
        if db.session is not None:
            db.session.rollback()
        _close(db)
        _delete_backup(bdir)
        raise
    if not report["sent"]:
        _close(db)
        _delete_backup(bdir)
        report["backup"] = None
        return report
    if cues_touched:
        written.append((sent_file, json.dumps(sent_ids).encode()))
    # Database saved: now the other files (each written to a temp file, then moved into place).
    try:
        _close(db)
        for f, data in written:
            tmp = f.with_name(f.name + ".c9tmp")
            tmp.write_bytes(data)
            tmp.replace(f)
    except Exception as e:
        try:
            for f, _ in written:                    # first, to free the room the restore may need
                f.with_name(f.name + ".c9tmp").unlink(missing_ok=True)
            if rekordbox_running() and not _allow_running:     # replacing an open database can damage it
                _log(e)
                raise SendError("Couldn't finish writing to rekordbox, and some changes are still there. "
                                "Quit rekordbox, then use Undo.") from e
            _restore(bdir, manifest)
        except SendError:
            raise
        except Exception as again:
            _log(e)
            _log(again)
            raise SendError("Couldn't finish writing to rekordbox, and some changes are still there. "
                            "Use Undo once there's room on the disk.") from again
        _delete_backup(bdir)
        reason = _log(e).rstrip(".")
        raise SendError(f"Couldn't finish writing to rekordbox: {reason}. Your library is as it was.") from e
    _prune_backups(data_dir)
    return report
