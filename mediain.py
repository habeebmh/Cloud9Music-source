"""Getting audio into the Stems and Cloud Catch tabs: a link (YouTube, SoundCloud, Mixcloud, TikTok, Instagram, Twitch, X, Facebook), files chosen or dropped
on the window, or a search of this Mac, connected drives and the rekordbox library.

Kept apart from app.py: app.py calls init() with what this reads from the rest of the app.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import threading
import time
import unicodedata
import uuid
from pathlib import Path

import numpy as np
from flask import Blueprint, jsonify, request

import filefinder

bp = Blueprint("media", __name__)
CTX: dict = {}
AUDIO_EXTS = {".mp3", ".m4a", ".aac", ".flac", ".wav", ".aif", ".aiff", ".alac", ".ogg", ".opus", ".mp4",
              ".webm", ".mka"}
# One post, video or set per link: a profile, channel or tag page would pull in everything on it.
LINK_RE = re.compile(r"""^https?://(
    ([a-z0-9-]+\.)*(youtube\.com|youtu\.be|soundcloud\.com)/
  | (www\.|m\.)?tiktok\.com/(@[^/?\#]+/video/\d|t/\w) | (vm|vt)\.tiktok\.com/\w
  | (www\.|m\.)?mixcloud\.com/[^/?\#]+/[^/?\#]+
  | (www\.)?instagram\.com/([^/?\#]+/)?(p|reels?|tv)/\w
  | (www\.|m\.)?twitch\.tv/(videos/\d|[^/?\#]+/clip/) | clips\.twitch\.tv/\w
  | (www\.|mobile\.)?(x|twitter)\.com/[^/?\#]+/status/\d
  | (www\.|m\.|web\.)?facebook\.com/(watch/?\?v=\d|reel/\d|share/[vr]/\w|[^/?\#]+/videos/) | fb\.watch/\w
)""", re.I | re.X)


def init(app, *, data_dir: Path, ffmpeg: str, new_ydl, base_opts, file_index, library, gate_for) -> None:
    """`library()` returns (library object or None, status); `gate_for(url)` is the site's request pacer."""
    CTX.update(data_dir=data_dir, ffmpeg=ffmpeg, new_ydl=new_ydl, base_opts=base_opts, index=file_index,
               library=library, gate_for=gate_for, uploads=data_dir / "uploads")
    cleanup_uploads()                         # files dropped in a browser tab, kept for a week
    app.register_blueprint(bp)


# ------------------------------------------------------------------ helpers used by the tabs
def is_link(url: str) -> bool:
    return bool(LINK_RE.match((url or "").strip()))


def is_audio(path: str) -> bool:
    return os.path.splitext(path)[1].lower() in AUDIO_EXTS and not os.path.basename(path).startswith("._")


def title_from_path(path: str) -> tuple[str, str]:
    """(artist, title) from tags, else from 'Artist - Title.mp3', else the file name."""
    try:
        import mutagen
        filefinder.must_be_here(path)
        f = mutagen.File(path, easy=True)
        if f and f.tags:
            t, a = (f.tags.get("title") or [""])[0], (f.tags.get("artist") or [""])[0]
            if t:
                if a and t.lower().startswith(a.lower() + " - "):     # title tag that repeats the artist
                    t = t[len(a) + 3:]
                return a, t
    except Exception:  # noqa: BLE001 - unreadable tags: use the name
        pass
    stem = Path(path).stem
    if " - " in stem:
        a, t = stem.split(" - ", 1)
        return a.strip(), t.strip()
    return "", stem


def duration_of(path: str) -> float | None:
    try:
        import mutagen
        filefinder.must_be_here(path)
        f = mutagen.File(path)
        return float(f.info.length) if f and f.info else None
    except Exception:  # noqa: BLE001
        return None


def decode(path: str, sr: int = 44100, channels: int = 2, start: float | None = None,
           length: float | None = None) -> np.ndarray:
    """Audio as float32 (channels × samples), decoded by the bundled ffmpeg."""
    filefinder.must_be_here(path)
    cmd = [CTX["ffmpeg"], "-v", "error", "-nostdin", "-protocol_whitelist", "file"]   # as in soundmatch.decode
    if start:
        cmd += ["-ss", f"{start:.3f}"]
    cmd += ["-i", "file:" + str(path)]
    if length:
        cmd += ["-t", f"{length:.3f}"]
    cmd += ["-vn", "-f", "f32le", "-ac", str(channels), "-ar", str(sr), "-"]
    r = subprocess.run(cmd, capture_output=True)
    if r.returncode != 0 and not r.stdout:
        raise RuntimeError((r.stderr.decode(errors="ignore").strip().splitlines() or ["Couldn't read the audio."])[-1])
    a = np.frombuffer(r.stdout, np.float32)
    return a.reshape(-1, channels).T.copy()


def fetch_link(url: str, dest: Path, on_progress=None, cancelled=lambda: False) -> tuple[str, dict]:
    """Download a link's audio as it is on the site (no re-encode). Returns (file, yt-dlp info).

    Goes through the app's paced, signed-in yt-dlp, so long sessions respect the sites' limits."""
    dest.mkdir(parents=True, exist_ok=True)
    gate = CTX["gate_for"](url)
    if gate:
        while time.time() < gate.paused_until and not cancelled():
            time.sleep(1)

    def hook(d):
        if cancelled():
            raise KeyboardInterrupt("cancelled")
        if d.get("status") == "downloading" and on_progress:
            total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
            on_progress(d.get("downloaded_bytes", 0) / total if total else 0)

    opts = CTX["base_opts"]() | {"format": "bestaudio/best", "outtmpl": str(dest / "%(title).150B [%(id)s].%(ext)s"),
                                 "windowsfilenames": True, "noplaylist": True, "progress_hooks": [hook],
                                 "extract_flat": "in_playlist",  # a list link stops at the check below, nothing downloaded
                                 "overwrites": False}
    with CTX["new_ydl"](opts) as ydl:
        info = ydl.extract_info(url, download=True)
        if info.get("entries"):
            raise RuntimeError("That's a playlist. Paste the link to one track or one set.")
        path = (info.get("requested_downloads") or [{}])[0].get("filepath") or ydl.prepare_filename(info)
    if not os.path.isfile(path):
        raise RuntimeError("The download didn't produce an audio file.")
    return path, info


def link_artist_title(info: dict) -> tuple[str, str]:
    import sources
    return sources.guess_artist_title(info)


# ------------------------------------------------------------------ searching the Mac + rekordbox
def _key(s: str) -> str:
    s = unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9]+", " ", s).strip()


def refused(paths: list[str]) -> str:
    """Why these files can't be used: the ones that are only in the cloud, by name. Empty when none is."""
    names = [os.path.basename(p) for p in paths if os.path.isfile(p) and not filefinder.usable(p)]
    if not names:
        return ""
    one = len(names) == 1
    return (f"{', '.join(names)} {'is' if one else 'are'} only in the cloud. Download {'it' if one else 'them'} to this Mac, "
            f"or take {'it' if one else 'them'} off the list, then try again.")


def where_label(path: str) -> str:
    if path.startswith("/Volumes/"):
        return path.split("/")[2]
    return "This Mac"


def _ensure_index() -> bool:
    """Start (re)building the file index if it's old. True while it's being built."""
    idx = CTX["index"]
    if idx.building:
        return True
    if not idx.built_at or idx.stale():
        threading.Thread(target=idx.build, daemon=True).start()
        return not idx.built_at
    return False


def search(q: str, limit: int = 60) -> dict:
    words = _key(q).split()
    if not words:
        return {"results": [], "indexing": _ensure_index()}
    indexing = _ensure_index()
    out, seen = [], set()
    lib, _ = CTX["library"]()
    for t in (getattr(lib, "tracks", None) or []):
        hay = _key(f"{t.get('artist', '')} {t.get('title', '')}")
        if all(w in hay for w in words):
            p = t.get("found_path") or t.get("path") or ""
            on_disk = filefinder.usable(p)
            where = where_label(p) if on_disk else "more than one file fits" if t.get("unclear") else "file not found"
            if p in seen:
                continue
            seen.add(p)
            out.append({"path": p if on_disk else None, "artist": t.get("artist") or "", "title": t.get("title") or "",
                        "where": f"rekordbox · {where}",
                        "duration": t.get("duration"), "bpm": t.get("bpm"), "key": t.get("key"),
                        "rekordbox": True, "playable": on_disk})
            if len(out) >= limit:
                break
    for name, paths in list(CTX["index"].by_name.items()):
        if len(out) >= limit * 2:
            break
        if all(w in _key(name) for w in words):
            for p in paths:
                if p in seen or not is_audio(p):
                    continue
                seen.add(p)
                a, t = ("", Path(p).stem)
                if " - " in t:
                    a, t = (x.strip() for x in t.split(" - ", 1))
                here = filefinder.usable(p)
                out.append({"path": p if here else None, "artist": a, "title": t,
                            "where": where_label(p) + ("" if here else " · only in the cloud, or gone"),
                            "folder": str(Path(p).parent), "playable": here})
    qk = " ".join(words)

    def rank(r):
        t = _key(r["title"])
        closeness = 0 if t == qk else 1 if t.startswith(qk) else 2 if all(w in t for w in words) else 3
        return (not r.get("playable"), closeness, not r.get("rekordbox"), r["title"].lower())
    out.sort(key=rank)
    dedup, seen_songs = [], set()
    for r in out:                     # the same song listed twice in rekordbox, or the same file twice
        k = (_key(r["artist"]), _key(r["title"]), r["where"])
        if k in seen_songs:
            continue
        seen_songs.add(k)
        dedup.append(r)
    return {"results": dedup[:limit], "indexing": indexing, "indexed": CTX["index"].count}


# ------------------------------------------------------------------ routes
@bp.get("/api/media/search")
def api_search():
    return jsonify(search(request.args.get("q", "")))


def chooser(script: str, *args) -> subprocess.CompletedProcess:
    """Run a macOS file window, in front and with the keyboard. Without the first lines the keyboard stays in the app's own
    window, so nobody can pick a file without a mouse. args reach the script as argv, never as script text."""
    return subprocess.run(["osascript", "-e", 'use framework "AppKit"\nuse scripting additions\non run argv\n'
                           "set me_ to current application's NSApplication's sharedApplication()\n"
                           "me_'s setActivationPolicy:1\nme_'s activateIgnoringOtherApps:true\n"
                           f"{script}\nend run", *args], capture_output=True, text=True)


@bp.post("/api/media/choose")
def api_choose():
    """macOS file picker (works in the app window and in a browser tab, since the server is this Mac)."""
    prompt = str((request.get_json(silent=True) or {}).get("prompt") or "Choose audio files")[:200]
    # The prompt reaches AppleScript as an argument (argv), never as script text, so it can't inject code.
    script = ('set fs to choose file with prompt (item 1 of argv) with multiple selections allowed '
              'default location (path to music folder)\n'
              'set out to ""\nrepeat with f in fs\nset out to out & POSIX path of f & linefeed\nend repeat\n'
              'return out')
    r = chooser(script, prompt)
    paths = [p for p in r.stdout.splitlines() if p.strip()]
    if r.returncode != 0 or not paths:
        return jsonify(cancelled=True)
    return jsonify(paths=[p for p in paths if is_audio(p)], skipped=[p for p in paths if not is_audio(p)])


@bp.post("/api/media/upload")
def api_upload():
    """Files dropped on the page in a browser (no full path there): kept in the app's data folder."""
    saved = []
    for f in request.files.getlist("files"):
        name = os.path.basename(f.filename or "")
        if not name or not is_audio(name):
            continue
        d = CTX["uploads"] / uuid.uuid4().hex[:10]
        d.mkdir(parents=True, exist_ok=True)
        f.save(d / name)
        saved.append(str(d / name))
    return jsonify(paths=saved)


@bp.post("/api/media/check")
def api_check():
    """Which dropped paths are audio files (folders are opened up, one level of subfolders deep)."""
    paths = (request.get_json(silent=True) or {}).get("paths") or []
    files: list[str] = []
    for p in paths:
        if os.path.isdir(p):
            for root, dirs, names in os.walk(p):
                dirs[:] = [d for d in dirs if not d.startswith(".")]
                files += [os.path.join(root, n) for n in sorted(names) if is_audio(n)]
                if root.count(os.sep) - p.count(os.sep) >= 1:
                    dirs[:] = []
        elif os.path.isfile(p) and is_audio(p):
            files.append(p)
    return jsonify(paths=files[:200])


def cleanup_uploads(keep_days: int = 7) -> None:
    root = CTX.get("uploads")
    if not root or not root.is_dir():
        return
    for d in root.iterdir():
        try:
            if time.time() - d.stat().st_mtime > keep_days * 86400:
                shutil.rmtree(d, ignore_errors=True)
        except OSError:
            pass
