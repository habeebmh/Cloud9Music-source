"""Download tab: YouTube / SoundCloud / Spotify / Apple Music links → tagged MP3 or the original audio.

Jobs and their tracks live in memory (`jobs`, `tracks`); a thread pool downloads them, waits out site limits,
falls back to YouTube for locked SoundCloud tracks and lists where to buy what stays locked. Downloads go into
a dated folder that gets its genres added once the tracks are analyzed.

The app's shared pieces (paced yt-dlp, settings, the analysis store) are handed over by `init`.
"""
import html
import os
import re
import shutil
import subprocess
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from flask import Blueprint, Response, jsonify, request
from yt_dlp.utils import DownloadCancelled
from yt_dlp.version import __version__ as YTDLP_VERSION

import analysis
import faults
import filefinder
import history
import lyrics
import mediain
import pacing
import streamlinks
from sources import _norm, clean_title, find_sources, guess_artist_title
from version import APP_VERSION

bp = Blueprint("downloader", __name__)
MAX_PARALLEL = int(os.environ.get("MAX_PARALLEL", "3"))

# Set by init() (from app.py)
new_ydl = base_opts = QuietLogger = load_settings = None
STORE = ANALYZER = DOWNLOAD_DIR = WORK_DIR = YTDLP_SOURCE = None
last_sets: dict = {}


def init(app, *, new_ydl_, base_opts_, quiet_logger, load_settings_, store, analyzer, download_dir, sets,
         ytdlp_source, work_dir) -> None:
    global new_ydl, base_opts, QuietLogger, load_settings, STORE, ANALYZER, DOWNLOAD_DIR, last_sets, YTDLP_SOURCE, WORK_DIR
    new_ydl, base_opts, QuietLogger, load_settings = new_ydl_, base_opts_, quiet_logger, load_settings_
    STORE, ANALYZER, DOWNLOAD_DIR, last_sets, YTDLP_SOURCE = store, analyzer, download_dir, sets, ytdlp_source
    WORK_DIR = work_dir
    shutil.rmtree(WORK_DIR, ignore_errors=True)          # left over if the app quit during a download
    app.register_blueprint(bp)


def start() -> None:
    """Once at startup: name dated folders left without genres, and keep History pointing at renamed ones."""
    # Dated folders still without genres (e.g. the app quit before naming them) get named too.
    session["touched"].update(b for b, p in dated_folders().items() if p.name == b)
    # History recorded before a folder got its genres: point it at the folder's current name.
    for b, p in dated_folders().items():
        if p.name != b and not (DOWNLOAD_DIR / b).exists():
            try:
                history.move_folder(str(DOWNLOAD_DIR / b), str(p))
            except Exception:  # noqa: BLE001 - history is a convenience
                pass
    threading.Thread(target=folder_namer, daemon=True).start()

pool = ThreadPoolExecutor(max_workers=MAX_PARALLEL)
lock = threading.Lock()
jobs: dict = {}    # job_id -> {id, url, title, kind, status, error, tracks: [track_id]}
tracks: dict = {}  # track_id -> {id, job, url, title, status, progress, ...}

FINAL = ("done", "skipped", "error", "locked", "cancelled")

# Best first: yt-dlp ranks SoundCloud's original file (quality 10), SoundCloud Go+
# and YouTube Premium 256 kbps (high quality tier) above normal streams.
FORMAT_BEST = "bestaudio/best"
# Used if a premium/original file fails to download: normal streams only.
FORMAT_STANDARD = ("bestaudio[format_id!=download][format_id!=141][format_id!=774][format_note!=?Premium]"
                   "/best[format_id!=download]")
PREMIUM_IDS = {"141", "774"}

def outtmpl(folder: Path, work: Path) -> dict:
    """A song is put together in `work` and moved to `folder` once it's finished, so nothing finds it half done."""
    return {"outtmpl": "%(title)s.%(ext)s", "paths": {"home": str(folder), "temp": str(work)}, "windowsfilenames": True}


def download_opts(fmt: str, folder: Path, work: Path, source_ext: str, format_spec: str) -> dict:
    opts = base_opts() | outtmpl(folder, work) | {
        "format": format_spec,
        "overwrites": False,
        "writethumbnail": True,
        "postprocessors": [],
    }
    pps = opts["postprocessors"]
    if fmt == "mp3":
        # Re-encodes to 320 kbps CBR; an original MP3 upload is copied as-is (no second encode).
        pps.append({"key": "FFmpegExtractAudio", "preferredcodec": "mp3", "preferredquality": "320"})
    elif source_ext in ("wav", "aif", "aiff"):
        # Lossless original upload → FLAC: identical audio, smaller, and can hold tags + cover art.
        pps.append({"key": "FFmpegExtractAudio", "preferredcodec": "flac"})
    else:  # keep the source audio untouched
        pps.append({"key": "FFmpegExtractAudio", "preferredcodec": "best"})
    pps += [
        {"key": "FFmpegMetadata", "add_metadata": True},
        {"key": "EmbedThumbnail", "already_have_thumbnail": False},
    ]
    return opts

# -------------------------------------------------------------------- helpers
def title_from_url(url: str) -> str:
    """Readable placeholder until the real title is known (e.g. 'soundcloud.com/a/my-song' → 'my song')."""
    slug = url.split("?")[0].rstrip("/").rsplit("/", 1)[-1]
    return slug.replace("-", " ").replace("_", " ") if slug and "watch" not in slug else url


def new_track(job_id: str, url: str, title: str, folder: Path) -> dict:
    t = {
        "id": uuid.uuid4().hex[:10], "job": job_id, "url": url, "title": title or title_from_url(url),
        "status": "queued", "progress": 0.0, "speed": None, "eta": None,
        "source_codec": None, "source_kbps": None, "source_tier": None, "note": None,
        "file": None, "error": None, "sources": None, "folder": str(folder), "created": time.time(),
        "page_url": url,  # the song's own page, so it can be reopened if it fails
        "via": None,      # {url, label} when a locked SoundCloud track was taken from YouTube instead
    }
    tracks[t["id"]] = t
    jobs[job_id]["tracks"].append(t["id"])
    return t


def friendly_error(msg: str, site: bool = True) -> str:
    """One plain sentence. `site` False: the audio is a file of the user's, so no site can be to blame."""
    m = msg.lower()
    if any(x in m for x in ("failed to resolve", "nodename nor servname", "network is unreachable", "no route to host")):
        return "No internet connection. Check it, then Retry."
    if "no space left on device" in m:
        return "The disk is full. Free up some space, then Retry."
    if "operation not permitted" in m:                # macOS, not the folder's own permissions ("permission denied")
        return ("macOS isn't letting Cloud9Music use this folder. Allow it in System Settings › Privacy & Security › "
                "Files & Folders, then Retry.")
    if not site:
        return msg
    if "429" in m or "too many requests" in m:
        return "The site is limiting requests right now. Retry in a few minutes."
    if "sign in to confirm your age" in m or "age-restricted" in m:
        return "Age-restricted: connect your browser sign-in in Settings, then Retry."
    if "private video" in m:
        return "This video is private."
    if "video unavailable" in m or "video is unavailable" in m or "track is unavailable" in m or "404" in m:
        return "Unavailable: it was deleted, made private, or the link is wrong."
    if "not available in your country" in m or ("geo" in m and "restrict" in m):
        return "Blocked in your region."
    if "drm" in m:
        return "DRM-protected: the site only streams this track encrypted."
    if "sign in to confirm you" in m and "bot" in m:
        return "YouTube bot check. Connect your browser sign-in in Settings, or wait a while and Retry."
    if "unable to extract" in m or "nsig" in m or "signature" in m:
        return "The site changed. Click Update downloader, then Retry."
    if "error 403" in m:
        return "The site refused this download. Click Update downloader, then Retry."
    if "unsupported url" in m:
        return "That link isn't supported. Paste a link to a song, playlist, set or album."
    return msg.replace("ERROR: ", "").strip()[:300]


def safe_folder_name(name: str) -> str:
    bad = '<>:"/\\|?*'
    cleaned = "".join("_" if c in bad else c for c in (name or "")).strip(" .")
    return cleaned[:120] or "Playlist"


def describe_source(info: dict) -> tuple[str, str | None, int | None]:
    """(tier, codec, kbps) for the format yt-dlp picked."""
    f = (info.get("requested_formats") or [info])[0]
    fid, note = str(f.get("format_id") or ""), (f.get("format_note") or "")
    if fid == "download":
        tier = f"Original upload ({(f.get('ext') or '').upper()})"
    elif fid in PREMIUM_IDS or note == "Premium":
        tier = "Premium stream"
    else:
        tier = "Standard stream"
    kbps = f.get("abr") or f.get("tbr")
    return tier, f.get("acodec") if f.get("acodec") not in (None, "none") else f.get("ext"), round(kbps) if kbps else None


def is_preview_only(info: dict) -> bool:
    f = (info.get("requested_formats") or [info])[0]
    return "preview" in str(f.get("format_id") or "")


# ------------------------------------------------------------------- workers
LIMIT_RETRIES = 40   # a track waits out this many site pauses before it's marked failed (hours, in practice)


NET_RETRIES = 3
NETWORK_HICCUPS = ("timed out", "timeout", "connection reset", "connection aborted", "remote end closed",
                   "temporarily unavailable", "temporary failure in name resolution", "connection refused",
                   "incompleteread", "http error 500", "http error 502", "http error 503", "http error 504",
                   "below throttle limit")                       # a stalled download: fetched again with a fresh link


def is_network_hiccup(msg: str) -> bool:
    m = msg.lower()
    return any(h in m for h in NETWORK_HICCUPS)


def limit_note(gate: "pacing.Gate") -> str:
    return (f"{gate.label} is limiting requests, so downloads are paused for a few minutes. "
            "This track continues on its own; nothing needs retrying.")


def is_youtube_mix(url: str) -> bool:
    """A song played inside a YouTube Mix (list=RD…): an endless radio list YouTube makes up, often thousands of
    songs. Such a link means just that song. Real playlists (list=PL…, OLAK…) and albums aren't Mixes."""
    u = urlsplit(url)
    host = (u.hostname or "").lower()
    if not (host == "youtu.be" or host.endswith("youtube.com")) or u.path == "/playlist":
        return False
    return any(lst.startswith("RD") for lst in parse_qs(u.query).get("list", []))


# A profile, channel, tag or "likes" page lists everything someone posted: hundreds of downloads by accident.
# The Download tab takes one song / video, a playlist, a set or an album per link instead.
YT_PROFILE = ("/@", "/channel/", "/c/", "/user/", "/feed/", "/results")
SC_PROFILE_TABS = {"tracks", "albums", "sets", "reposts", "likes", "popular-tracks", "followers", "following",
                   "comments", "spotlight"}
SC_NOT_ARTISTS = {"discover", "search", "stream", "feed", "you", "charts", "upload", "messages", "notifications"}
MIXCLOUD_LISTS = {"uploads", "favorites", "listens", "playlists", "stream", "followers", "following", "reposts"}


def is_profile_page(url: str) -> bool:
    u = urlsplit(url)
    host = (u.hostname or "").lower().removeprefix("www.").removeprefix("m.")
    parts = [p for p in u.path.split("/") if p]
    if host.endswith("youtube.com"):
        return u.path.startswith(YT_PROFILE) or (host == "music.youtube.com" and u.path.startswith("/channel/"))
    if host == "soundcloud.com":
        return (len(parts) == 1 or parts[0] in SC_NOT_ARTISTS
                or (len(parts) == 2 and parts[1] in SC_PROFILE_TABS))
    if host == "mixcloud.com":
        return len(parts) < 2 or parts[1] in MIXCLOUD_LISTS
    if host in ("open.spotify.com", "music.apple.com", "geo.music.apple.com"):
        return not streamlinks.is_stream_link(url)          # artist, show or profile pages
    if any(host == d or host.endswith("." + d) for d in
                                      ("tiktok.com", "instagram.com", "twitch.tv", "x.com", "twitter.com",
                                       "facebook.com", "fb.watch")):
        return not mediain.is_link(url)                     # same single-post rule as Stems and Cloud Catch
    return False


def resolve_job(job_id: str, url: str, fmt: str) -> None:
    """Expand a URL into one or more track downloads (playlists, sets, albums)."""
    job = jobs[job_id]
    if streamlinks.is_stream_link(url):
        return resolve_stream_job(job_id, url, fmt)
    for attempt in range(LIMIT_RETRIES):
        try:
            with new_ydl(base_opts() | {"extract_flat": "in_playlist", "skip_download": True, "ignore_no_formats_error": True,
                                        "noplaylist": is_youtube_mix(url)}) as ydl:
                info = ydl.extract_info(url, download=False)
            break
        except Exception as e:  # noqa: BLE001
            gate = pacing.gate_for_error(str(e), url)
            if gate and attempt < LIMIT_RETRIES - 1:
                with lock:
                    job.update(status="resolving", note=limit_note(gate))
                while time.time() < gate.paused_until and not job.get("cancelled"):
                    time.sleep(1)
                if job.get("cancelled"):
                    return
                continue
            with lock:
                job.update(status="error", error=friendly_error(faults.report(e)))
            return
    job["note"] = None
    if job.get("cancelled"):                    # cancelled while the link was being read
        return

    entries = info.get("entries")
    with lock:
        root = session_folder(touch=True)       # today's dated folder, or the one picked for this session
        if entries is not None:
            entries = [e for e in entries if e]
            job.update(kind="playlist", title=info.get("title") or url)
            folder = root / safe_folder_name(info.get("title"))
            for e in entries:
                t_url = e.get("url") or e.get("webpage_url")
                if e.get("ie_key") == "Youtube" and e.get("id"):
                    t_url = f"https://www.youtube.com/watch?v={e['id']}"
                if t_url:
                    new_track(job_id, t_url, e.get("title"), folder)
        else:
            job.update(kind="single", title=info.get("title") or url)
            new_track(job_id, info.get("webpage_url") or url, info.get("title"), root)
        job["status"] = "downloading" if job["tracks"] else "error"
        if not job["tracks"]:
            job["error"] = "No playable tracks found at this link."
        track_ids = list(job["tracks"])

    for tid in track_ids:
        pool.submit(download_track, tid, fmt)


def resolve_stream_job(job_id: str, url: str, fmt: str) -> None:
    """A Spotify / Apple Music link: read its song list, then each song is found on YouTube (see download_track)."""
    job = jobs[job_id]
    try:
        found = streamlinks.read(url)
        if job.get("cancelled"):
            return
    except Exception as e:  # noqa: BLE001
        said = faults.report(e)
        with lock:
            job.update(status="error", error=said if isinstance(e, RuntimeError) else
                       f"Couldn't read this {streamlinks.service(url)} link: {friendly_error(said)}")
        return
    with lock:
        root = session_folder(touch=True)
        many = found["kind"] in ("playlist", "album")
        folder = root / safe_folder_name(found["title"]) if many else root
        job.update(kind="playlist" if many else "single", title=f"{found['title']} ({found['service']})",
                   note=found.get("note"))
        for s in found["tracks"]:
            t = new_track(job_id, s.get("page_url") or url, f"{s['artist']} - {s['title']}", folder)
            t["match"] = {"artist": s["artist"], "title": s["title"], "duration": s.get("duration"),
                          "service": found["service"]}
            t["page_url"] = s.get("page_url") or url
        job["status"] = "downloading" if job["tracks"] else "error"
        if not job["tracks"]:
            job["error"] = "No songs found at this link."
        track_ids = list(job["tracks"])
    for tid in track_ids:
        pool.submit(download_track, tid, fmt)


def match_stream_track(t: dict) -> bool:
    """Find a Spotify / Apple Music song on YouTube. True when found (t["url"] then points at it)."""
    m = t["match"]
    first_artist = re.split(r",\s*|\s+&\s+|\s+feat\.?\s+|\s+x\s+", m["artist"])[0].strip()
    info = {"title": f"{first_artist} - {m['title']}", "track": m["title"], "artist": first_artist,
            "artists": [first_artist], "duration": m.get("duration"), "webpage_url": t["page_url"]}
    with lock:
        t.update(status="searching", note=f"Finding this {m['service']} song on YouTube…")
    match, candidate = find_on_youtube(info)
    if match:
        yt_url = f"https://www.youtube.com/watch?v={match['id']}"
        channel = match.get("channel") or match.get("uploader") or "YouTube"
        with lock:
            t.update(url=yt_url, matched=True, via={"url": yt_url, "label": f"{channel}: {match.get('title')}"},
                     note=f"{m['service']} song, downloaded from YouTube ({channel}): same artist, title and length.")
        return True
    extra = None
    if candidate:
        extra = [{"label": "Possible YouTube match (not verified)", "kind": "link",
                  "url": f"https://www.youtube.com/watch?v={candidate['id']}",
                  "note": f"{candidate.get('channel') or ''}: {candidate.get('title')}"}]
    with lock:
        t["note"] = None
    mark_locked(t, info, f"{m['service']} doesn't allow downloads, and no official YouTube upload of this song "
                         "with the same length was found.", extra)
    return False


def soundcloud_release(url: str) -> dict | None:
    """The label's release data on SoundCloud: label, ISRC, UPC, album, release date, Buy link."""
    try:
        with new_ydl(base_opts()) as ydl:
            ie = ydl.get_info_extractor("Soundcloud")
            ie.initialize()
            return ie._call_api(ie._resolv_url(url), "release", headers=ie._HEADERS)
    except Exception:  # noqa: BLE001 - best-effort
        return None


def mark_locked(t: dict, info: dict, reason: str, extra_sources: list | None = None) -> None:
    """Track can't be downloaded: record why, and where to get it legitimately."""
    with lock:
        t.update(status="locked", progress=0.0, error=reason, title=info.get("title") or t["title"])
    release = soundcloud_release(info.get("webpage_url") or t["url"]) \
        if "soundcloud" in (info.get("extractor_key") or "").lower() else None
    found = find_sources(info | {"webpage_url": info.get("webpage_url") or t["url"]}, release)
    if extra_sources:
        found["sources"] = extra_sources + found["sources"]
    with lock:
        t["sources"] = found


# ------------------------------------------------- YouTube match for locked tracks
# Words that mean "a different recording" unless the original title has them too.
OTHER_VERSION = {"live", "cover", "karaoke", "instrumental", "nightcore", "sped", "slowed", "reverb",
                 "8d", "remix", "acoustic", "piano", "edit", "mashup", "bootleg", "reaction", "tutorial",
                 "extended", "vip", "concert", "rehearsal", "demo", "festival"}


def youtube_fallback_enabled() -> bool:
    return load_settings().get("youtube_fallback", True)


def find_on_youtube(info: dict) -> tuple[dict | None, dict | None]:
    """Search YouTube for the same recording. Returns (confident match, best unconfirmed candidate)."""
    artist, title = guess_artist_title(info)
    if not title:
        return None, None
    base_title = clean_title(title)
    want_words = set(_norm(base_title).split())
    want_artist = _norm(artist)
    src_words = set(_norm(info.get("title") or "").split())
    duration = info.get("duration")
    with new_ydl(base_opts() | {"extract_flat": True, "skip_download": True}) as ydl:
        res = ydl.extract_info(f"ytsearch10:{artist} {base_title}", download=False)
    best, best_score, candidate = None, None, None
    for e in res.get("entries") or []:
        if not e or not e.get("id"):
            continue
        e_words = set(_norm(e.get("title")).split())
        channel = _norm(e.get("channel") or e.get("uploader"))
        if not want_words <= e_words:                       # every title word must be there
            continue
        if (e_words - src_words) & OTHER_VERSION:             # live / cover / remix of something else
            continue
        candidate = candidate or e
        artist_ok = bool(want_artist) and (want_artist in channel or want_artist in _norm(e.get("title")))
        topic = channel.endswith(" topic")                    # label-delivered "Artist - Topic" upload
        if not artist_ok:
            continue
        diff = abs((e.get("duration") or 0) - duration) if duration and e.get("duration") else None
        if diff is not None and diff > 4:                     # must be the same length (±4 s)
            continue
        own_channel = want_artist in channel
        if diff is None and not (topic or own_channel):       # no length to compare: trust only official uploads
            continue
        # Extra words beyond artist + title (e.g. "NASCAR Soundtrack") suggest a fan upload.
        extra = e_words - want_words - set(want_artist.split()) - {"official", "audio", "video", "music",
                                                                    "lyrics", "lyric", "hd", "hq", "topic"}
        score = (3 if topic else 0) + (2 if own_channel else 0) - (diff or 0) * 0.5 - len(extra) * 0.3
        if best_score is None or score > best_score:
            best, best_score = e, score
    return best, (None if best else candidate)


def download_track(track_id: str, fmt: str) -> None:
    t = tracks[track_id]
    cancelled = lambda: jobs[t["job"]].get("cancelled") or t.get("cancel")   # noqa: E731 - the job's or the song's Cancel
    if cancelled():                                       # still queued when Cancel was clicked
        with lock:
            t.update(status="cancelled", progress=0.0, note=None)
        return refresh_job(t["job"])
    folder = Path(t["folder"])
    work = WORK_DIR / track_id

    def on_progress(d):
        if cancelled():
            raise DownloadCancelled("Cancelled")         # stops yt-dlp mid-download
        with lock:
            if d["status"] == "downloading":
                total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
                t["status"] = "downloading"
                t["progress"] = (d.get("downloaded_bytes", 0) / total * 100) if total else 0
                t["speed"], t["eta"] = d.get("speed"), d.get("eta")
            elif d["status"] == "finished":
                t["progress"], t["status"] = 100.0, "converting"

    def on_saved(path):                                   # finished, and in its folder
        with lock:
            t["file"] = path

    def probe(url: str):
        """Metadata + best format, without downloading. Unavailable tracks still return metadata."""
        log = QuietLogger()
        opts = base_opts() | outtmpl(folder, work) | {"format": FORMAT_BEST, "ignore_no_formats_error": True,
                                                "logger": log}
        with new_ydl(opts) as ydl:
            info = ydl.extract_info(url, download=False)
            stem = os.path.splitext(ydl.prepare_filename(info))[0]
        return info, stem, " ".join(log.warnings)

    def run(info: dict, format_spec: str) -> None:
        opts = download_opts(fmt, folder, work, (info.get("ext") or "").lower(), format_spec)
        if info.get("_c9_unique_name"):     # another song already has this title: keep both files
            opts["outtmpl"] = "%(title)s [%(id)s].%(ext)s"
        opts["progress_hooks"] = [on_progress]
        opts["post_hooks"] = [on_saved]
        with new_ydl(opts) as ydl:
            ydl.process_ie_result(info, download=True)

    def save(info: dict, stem: str) -> None:
        tier, codec, kbps = describe_source(info)
        artist = (info.get("artist") or ", ".join(info.get("artists") or []) or info.get("creator")
                  or re.sub(r"\s*-\s*Topic$", "", info.get("uploader") or ""))
        with lock:
            t.update(source_tier=tier, source_codec=codec, source_kbps=kbps,
                     artist=artist or None, duration=info.get("duration"))
        # Skip if this track was already downloaded in the chosen format (this folder, or any other
        # folder inside the main one, e.g. an earlier date).
        exts = [".mp3"] if fmt == "mp3" else [".opus", ".m4a", ".ogg", ".aac", ".flac", ".wav"]
        existing = find_downloaded(stem, exts)
        if existing and not same_length(existing, info.get("duration")):
            existing = None                     # same title, different song (e.g. two tracks called "ID")
            info["_c9_unique_name"] = True
        if existing:
            ensure_analyzed(existing)           # before the status change, so its folder isn't renamed mid-way
            lyrics.queue(existing)              # explicit-lyric check, unless it was checked before
            elsewhere = os.path.dirname(existing) != os.path.dirname(stem)
            with lock:
                t.update(status="skipped", progress=100.0, file=existing,
                         note=f"Already downloaded, in “{Path(existing).parent.name}”." if elsewhere else t["note"])
            return
        # If a premium/original file fails, fall back to the standard stream.
        try:
            run(info, FORMAT_BEST)
        except Exception:  # noqa: BLE001
            if tier == "Standard stream" or cancelled():
                raise
            with lock:
                t.update(status="starting", progress=0.0,
                         note=f"{tier} failed to download; used the standard stream instead.")
            run(info, FORMAT_STANDARD)
            with lock:
                t["source_tier"] = "Standard stream"
        if t.get("file"):
            ensure_analyzed(t["file"])          # BPM + key for the track card (queued before "done", see above)
            lyrics.queue(t["file"])             # then Explicit / Clean, in the background (lyrics.py)
        with lock:
            t["status"], t["progress"] = "done", 100.0

    pacing.context.key = track_id
    gate = pacing.gate_for(t["url"])
    if gate and time.time() < gate.paused_until:      # wait out a site pause before starting
        with lock:
            t.update(status="waiting", note=limit_note(gate))
        while time.time() < gate.paused_until and not cancelled():
            time.sleep(1)
    with lock:
        t.update(status="starting", error=None, note=None if not t.get("matched") else t["note"], sources=None,
                 via=None if not t.get("matched") else t.get("via"))
    try:
        folder.mkdir(parents=True, exist_ok=True)        # in here, so a refused or full disk fails the song, not hangs it
        if t.get("match") and not t.get("matched") and not match_stream_track(t):
            return
        info, stem, warnings = probe(t["url"])
        if cancelled():
            raise DownloadCancelled("Cancelled")
        with lock:
            t["title"] = info.get("title") or t["title"]
            t["page_url"] = info.get("webpage_url") or t["page_url"]

        unavailable = not info.get("formats") or not info.get("format_id")
        if unavailable and warnings and pacing.gate_for_error(warnings, t["url"]):
            raise RuntimeError(warnings)      # no formats only because the site was limiting requests
        preview = not unavailable and is_preview_only(info)
        if unavailable and "drm" not in warnings.lower() and "geo" not in warnings.lower() \
                and "country" not in warnings.lower():
            # Deleted / private / broken: nothing to buy, just report it.
            with lock:
                t["status"] = "error"
                t["error"] = friendly_error(warnings) if warnings else "No downloadable audio for this track."
            return
        if unavailable or preview:
            reason = ("SoundCloud Go+ only: just a 30-second preview is public." if preview
                      else friendly_error(warnings) if warnings else "No downloadable audio for this track.")
            extra = None
            if "soundcloud" in (info.get("extractor_key") or "").lower() and youtube_fallback_enabled():
                with lock:
                    t.update(status="searching", note="Locked on SoundCloud. Looking for the same song on YouTube…")
                match, candidate = find_on_youtube(info)
                if match:
                    yt_url = f"https://www.youtube.com/watch?v={match['id']}"
                    yt_info, yt_stem, _ = probe(yt_url)
                    if yt_info.get("format_id"):
                        channel = match.get("channel") or match.get("uploader") or "YouTube"
                        with lock:
                            t["via"] = {"url": yt_url, "label": f"{channel}: {match.get('title')}"}
                            t["note"] = (f"{reason.split(':')[0]} on SoundCloud, so the same song was "
                                         f"downloaded from YouTube ({channel}).")
                        return save(yt_info, yt_stem)
                if candidate:
                    extra = [{"label": "Possible YouTube match (not verified)", "kind": "link",
                              "url": f"https://www.youtube.com/watch?v={candidate['id']}",
                              "note": f"{candidate.get('channel') or ''}: {candidate.get('title')}"}]
                with lock:
                    t["note"] = "No reliable match on YouTube (same artist, title and length)."
            return mark_locked(t, info, reason, extra)

        save(info, stem)
    except Exception as e:  # noqa: BLE001
        if cancelled():
            with lock:
                t.update(status="cancelled", progress=0.0, speed=None, eta=None, note=None, error=None)
            if folder != session_folder():                # a playlist's folder with nothing finished in it
                try:
                    folder.rmdir()
                except OSError:
                    pass
            return
        gate = pacing.gate_for_error(str(e), t["url"])
        if gate and t.get("limit_retries", 0) < LIMIT_RETRIES:
            # The site is limiting requests: wait for the pause, then go to the back of the queue.
            with lock:
                t.update(status="waiting", progress=0.0, error=None, note=limit_note(gate),
                         limit_retries=t.get("limit_retries", 0) + 1)
            pool.submit(download_track, track_id, fmt)
            return
        if is_network_hiccup(str(e)) and t.get("net_retries", 0) < NET_RETRIES:
            # A dropped connection or timeout: try again shortly, a few times, before calling it failed.
            with lock:
                t.update(status="waiting", progress=0.0, error=None, net_retries=t.get("net_retries", 0) + 1,
                         note="The connection dropped; trying this track again in a moment.")
            threading.Timer(15, lambda: pool.submit(download_track, track_id, fmt)).start()
            return
        with lock:
            t["status"], t["error"] = "error", friendly_error(faults.report(e))
    finally:
        pacing.context.key = None
        if t["status"] in FINAL:                          # a waiting song carries on from what it has
            shutil.rmtree(work, ignore_errors=True)
        refresh_job(t["job"])
        try:
            if t["status"] != "cancelled":
                history.record_download(t, jobs[t["job"]])
        except Exception:  # noqa: BLE001 - history never stops a download
            pass


def refresh_job(job_id: str) -> None:
    with lock:
        job = jobs[job_id]
        if job.get("cancelled"):
            return
        states = [tracks[i]["status"] for i in job["tracks"]]
        if states and all(s in FINAL for s in states):
            job["status"] = ("cancelled" if all(s == "cancelled" for s in states)
                             else "done" if any(s in ("done", "skipped", "locked") for s in states) else "error")


# ------------------------------------------------------------ session folders
# Downloads go into a dated folder inside the main one, e.g. "2026-11-12 · Tech House, Afro House & House".
# The folder starts as just the date; the genres are added once its tracks are analyzed.
# You can pick another folder for this session (an earlier date, a new one, or the main folder).
DATED = re.compile(r"^(\d{4}-\d{2}-\d{2}(?: \(\d+\))?)(?: · .*)?$")
SETTLE_SECONDS = 6          # wait this long after the last download/analysis before renaming a folder
session = {"choice": "today", "touched": set()}   # choice: "today", "main", or a folder base like "2026-11-12 (2)"


def folder_base(name: str) -> str | None:
    m = DATED.match(name)
    return m.group(1) if m else None


def dated_folders() -> dict[str, Path]:
    """Dated folders in the main folder, by base ('2026-11-12' or '2026-11-12 (2)')."""
    out: dict[str, Path] = {}
    try:
        for p in sorted(DOWNLOAD_DIR.iterdir()):
            b = folder_base(p.name) if p.is_dir() else None
            if b:
                out.setdefault(b, p)
    except OSError:
        pass
    return out


def chosen_base() -> str | None:
    c = session["choice"]
    return None if c == "main" else time.strftime("%Y-%m-%d") if c == "today" else c


def session_folder(touch: bool = False) -> Path:
    """Where new downloads go. Created when the first track starts downloading."""
    base = chosen_base()
    if base is None:
        return DOWNLOAD_DIR
    if touch:
        session["touched"].add(base)
    return dated_folders().get(base) or DOWNLOAD_DIR / base


def start_new_folder() -> None:
    """'Start a new folder': the next free dated folder for today, e.g. '2026-11-12 (2)'."""
    today, existing = time.strftime("%Y-%m-%d"), set(dated_folders())
    if today not in existing:
        session["choice"] = "today"
        return
    n = 2
    while f"{today} ({n})" in existing:
        n += 1
    session["choice"] = f"{today} ({n})"


def dest_payload() -> dict:
    """The 'Saving to' picker: today's folder, a new one, earlier dated folders, or the main folder."""
    folders, today, choice = dated_folders(), time.strftime("%Y-%m-%d"), session["choice"]
    if choice not in ("today", "main") and choice == today:
        choice = "today"
    options = [{"value": "today", "label": f"Today: {folders[today].name if today in folders else today}"},
               {"value": "new", "label": "+ Start a new folder"}]
    bases = sorted(set(folders) | ({choice} if choice not in ("today", "main") else set()), reverse=True)
    for b in [b for b in bases if b != today][:15]:
        options.append({"value": "dir:" + b, "label": folders[b].name if b in folders else f"{b} (new)"})
    options.append({"value": "main", "label": "Main folder (no subfolder)"})
    selected = choice if choice in ("today", "main") else "dir:" + choice
    return {"selected": selected, "options": options, "name": session_folder().name
            if choice != "main" else None}


def genre_summary(files: list[Path]) -> str:
    """'Tech House, Afro House & House' — the 3 most common genres among these files."""
    counts: dict[str, int] = {}
    for f in files:
        row = STORE.get(str(f))
        g = row and row.get("genre")
        if g:
            counts[g] = counts.get(g, 0) + 1
    top = [g for g, _ in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))[:3]]
    if not top:
        return ""
    desc = top[0] if len(top) == 1 else ", ".join(top[:-1]) + " & " + top[-1]
    if len(counts) > 3:
        desc += " + more"
    return "".join("_" if c in '<>:"/\\|?*' else c for c in desc)[:90].strip(" .")


def folder_busy(folder: Path) -> bool:
    """A track is still downloading into it, or one of its files is being analyzed or its lyrics checked.
    Call with `lock` held."""
    prefix = str(folder) + os.sep
    if any(t["status"] not in FINAL and (t["folder"] + os.sep).startswith(prefix) for t in tracks.values()):
        return True
    if lyrics.busy_under(prefix):
        return True
    with ANALYZER.lock:
        return any(p.startswith(prefix) for p in ANALYZER.pending)


def rename_folder(old: Path, new: Path) -> None:
    """Rename a dated folder and everything that remembers paths inside it. Call with `lock` held."""
    os.rename(old, new)
    STORE.move_folder(str(old), str(new))
    o, n = str(old), str(new)
    moved = lambda v: n + v[len(o):] if isinstance(v, str) and (v == o or v.startswith(o + os.sep)) else v  # noqa: E731
    for t in tracks.values():
        t["folder"], t["file"] = moved(t["folder"]), moved(t.get("file"))
    for t in last_sets.values():
        if t.get("path"):
            t["path"] = moved(t["path"])
    history.move_folder(o, n)


def name_session_folders(idle_since: dict) -> None:
    """Add the genres to dated folders used this session, once their tracks are downloaded and analyzed."""
    folders = dated_folders()
    for base in sorted(session["touched"]):
        folder = folders.get(base)
        if folder is None:
            continue
        audio = [f for f in folder.rglob("*") if f.is_file() and f.suffix.lower() in analysis.AUDIO_EXTS
                 and not f.name.startswith(".")]
        unanalyzed = [f for f in audio if not STORE.get(str(f))]
        for f in unanalyzed:
            ensure_analyzed(str(f))
        with lock:
            busy = bool(unanalyzed) or folder_busy(folder)
        if busy:
            idle_since.pop(base, None)
            continue
        if time.time() - idle_since.setdefault(base, time.time()) < SETTLE_SECONDS:
            continue
        desc = genre_summary(audio)
        want = DOWNLOAD_DIR / (f"{base} · {desc}" if desc else base)
        # Named once only: songs already imported into rekordbox (or anywhere) keep working, so a later
        # download that changes the top genres doesn't move the folder again.
        if folder.name != base or want.name == folder.name or want.exists():
            continue
        with lock:
            if not folder_busy(folder):
                rename_folder(folder, want)


def folder_namer() -> None:
    idle_since: dict = {}
    while True:
        time.sleep(3)
        try:
            name_session_folders(idle_since)
        except Exception:  # noqa: BLE001 - try again next round
            pass


def same_length(path: str, duration) -> bool:
    """Whether a file already on disk is as long as the song about to be downloaded (±3 s). Only the title
    is in the file name, so this tells two different songs with the same title apart. Unknown → assume same."""
    if not duration:
        return True
    row = STORE.get(path) or {}
    length = row.get("duration")
    if not length:
        try:
            import mutagen
            filefinder.must_be_here(path)
            length = getattr(getattr(mutagen.File(path), "info", None), "length", None)
        except Exception:  # noqa: BLE001 - unreadable: keep the old behaviour
            length = None
    return not length or abs(float(length) - float(duration)) <= 3


def find_downloaded(stem: str, exts: list[str]) -> str | None:
    """The same song already downloaded: in its own folder first, then anywhere in the main folder."""
    here = next((stem + e for e in exts if os.path.exists(stem + e)), None)
    if here:
        return here
    names = {os.path.basename(stem) + e for e in exts}
    for root, dirs, files in os.walk(DOWNLOAD_DIR):
        dirs[:] = [d for d in dirs if d != "Sets" and not d.startswith(".")]
        hit = next((f for f in files if f in names), None)
        if hit:
            return os.path.join(root, hit)
    return None

# ----------------------------------------------------------------------- API
@bp.post("/api/download")
def api_download():
    data = request.get_json(force=True)
    fmt = "original" if data.get("format") == "original" else "mp3"
    urls = [u.strip() for u in (data.get("urls") or "").split() if u.strip().startswith("http")]
    refused = [u for u in urls if is_profile_page(u)]
    urls = [u for u in urls if u not in refused]
    note = (f"Left out {len(refused)} link{'s' if len(refused) > 1 else ''} to a profile or channel page "
            "(it would download everything posted there). Paste a song, video, playlist, set or album instead."
            if refused else None)
    if not urls:
        return jsonify(error=note or "Paste at least one YouTube, SoundCloud, Spotify or Apple Music link."), 400
    return jsonify(jobs=[start_job(url, fmt) for url in urls], note=note)


def start_job(url: str, fmt: str = "mp3") -> str:
    jid = uuid.uuid4().hex[:10]
    with lock:
        jobs[jid] = {"id": jid, "url": url, "title": url, "kind": None, "status": "resolving",
                     "error": None, "tracks": [], "format": fmt, "created": time.time()}
    threading.Thread(target=resolve_job, args=(jid, url, fmt), daemon=True).start()
    return jid


def read_again(jid: str) -> bool:
    """Retry for a link that couldn't be read at all, so it has no songs to retry."""
    with lock:
        job = jobs.get(jid)
        if not job or job["status"] != "error" or job["tracks"]:
            return False
        job.update(status="resolving", error=None, note=None)
    threading.Thread(target=resolve_job, args=(jid, job["url"], job["format"]), daemon=True).start()
    return True


def ensure_analyzed(path: str) -> None:
    """Queue BPM/key analysis for a downloaded file unless it's already analyzed."""
    try:
        st = os.stat(path)
    except OSError:
        return
    row = STORE.get(path)
    if not row or row.get("size") != st.st_size or abs((row.get("mtime") or 0) - st.st_mtime) > 1:
        ANALYZER.queue(path)


def track_meta(t: dict) -> dict:
    """Artist, length, BPM and key (both styles) for a track card."""
    meta = {"artist": t.get("artist"), "duration": t.get("duration"), "bpm": None, "key": None,
            "camelot": None, "analyzing": False}
    f = t.get("file")
    if f:
        row = STORE.get(f)
        if row and not row.get("error"):
            meta.update(bpm=row.get("bpm"), key=row.get("key"), camelot=row.get("camelot"),
                        genre=row.get("genre"), energy=row.get("energy"))
            meta["duration"] = row.get("duration") or meta["duration"]
            meta["artist"] = meta["artist"] or row.get("artist")
        meta["analyzing"] = f in ANALYZER.pending or (row is None and t["status"] in ("done", "skipped"))
        meta["lyrics"] = lyrics.badge(f, row)
    return meta


@bp.get("/api/status")
def api_status():
    with lock:
        out = []
        for job in sorted(jobs.values(), key=lambda j: j["created"], reverse=True):
            out.append(job | {"tracks": [tracks[i] | {"meta": track_meta(tracks[i])} for i in job["tracks"]]})
        return jsonify(jobs=out, folder=str(DOWNLOAD_DIR).replace(str(Path.home()), "~", 1),
                       dest=dest_payload(), version=YTDLP_VERSION, ytdlp_source=YTDLP_SOURCE,
                       app_version=APP_VERSION, limits=pacing.status())


@bp.post("/api/session")
def api_session():
    """Pick where this session's downloads go: 'today', 'new', 'main' or 'dir:<dated folder>'."""
    dest = str((request.get_json(silent=True) or {}).get("dest") or "")
    with lock:
        if dest in ("today", "main"):
            session["choice"] = dest
        elif dest == "new":
            start_new_folder()
        elif dest.startswith("dir:") and DATED.fullmatch(dest[4:]) and folder_base(dest[4:]) == dest[4:]:
            session["choice"] = dest[4:]
        else:
            return jsonify(error="That folder isn't there any more. Pick another."), 400
        return jsonify(dest_payload())


@bp.post("/api/retry/<track_id>")
def api_retry(track_id):
    if read_again(track_id):
        return jsonify(ok=True)
    with lock:
        t = tracks.get(track_id)
        if not t or t["status"] not in ("error", "locked", "cancelled"):
            return jsonify(error="That song can't be retried now. Paste its link again."), 400
        t.update(status="queued", progress=0.0, error=None, limit_retries=0, net_retries=0, cancel=False)
        jobs[t["job"]].update(status="downloading", cancelled=False)      # a cancelled song can be fetched again
        fmt = jobs[t["job"]]["format"]
    pool.submit(download_track, track_id, fmt)
    return jsonify(ok=True)

@bp.post("/api/cancel-track/<track_id>")
def api_cancel_track(track_id):
    """Stop one song: skipped if it hasn't started, stopped (partial file removed) if it's downloading."""
    with lock:
        t = tracks.get(track_id)
        if not t or t["status"] in FINAL or t["status"] == "converting":
            return jsonify(error="That song is finished or almost finished, so it can't be cancelled."), 400
        t["cancel"] = True
        if t["status"] in ("queued", "waiting"):
            t.update(status="cancelled", progress=0.0, note=None)
    refresh_job(t["job"])
    return jsonify(ok=True)


@bp.post("/api/cancel/<job_id>")
def api_cancel(job_id):
    """Stop a download: songs not started yet are skipped, ones downloading stop and their partial files go.
    Songs already finished stay."""
    with lock:
        job = jobs.get(job_id)
        if not job or job["status"] not in ("resolving", "downloading"):
            return jsonify(error="That download is already finished."), 400
        job.update(cancelled=True, status="cancelled", note=None)
        for i in job["tracks"]:
            if tracks[i]["status"] in ("queued", "waiting"):
                tracks[i].update(status="cancelled", progress=0.0, note=None)
    return jsonify(ok=True)


@bp.post("/api/clear")
def api_clear():
    with lock:
        for jid in [j for j, job in jobs.items() if job["status"] in ("done", "error", "cancelled")]:
            for tid in jobs[jid]["tracks"]:
                tracks.pop(tid, None)
            jobs.pop(jid)
    return jsonify(ok=True)


@bp.post("/api/open")
def api_open():
    path = (request.get_json(silent=True) or {}).get("path")
    if not path:                                  # "Open folder": this session's folder, once it exists
        with lock:
            path = str(session_folder()) if os.path.isdir(session_folder()) else str(DOWNLOAD_DIR)
    p = Path(path).resolve()  # resolved first, so "../" can't step out of the download folder
    if not p.is_relative_to(DOWNLOAD_DIR.resolve()):
        return jsonify(error="That file isn't in your download folder any more."), 400
    subprocess.Popen(["open", "-R", str(p)] if p.is_file() else ["open", str(p)])
    return jsonify(ok=True)

@bp.post("/api/retry-all")
def api_retry_all():
    with lock:
        ids = [t["id"] for t in tracks.values() if t["status"] in ("error", "locked")]
        for tid in ids:
            tracks[tid].update(status="queued", progress=0.0, error=None, limit_retries=0, net_retries=0)
            jobs[tracks[tid]["job"]]["status"] = "downloading"
        fmts = {tid: jobs[tracks[tid]["job"]]["format"] for tid in ids}
    for tid in ids:
        pool.submit(download_track, tid, fmts[tid])
    links = [j for j in list(jobs) if read_again(j)]
    return jsonify(retried=len(ids) + len(links))

@bp.get("/locked")
def locked_page():
    """Printable list of every track that couldn't be downloaded, with where to get it."""
    job_id = request.args.get("job")
    with lock:
        sel = [jobs[job_id]] if job_id in jobs else list(jobs.values())
        items = [tracks[i] | {"job_title": j["title"]} for j in sel for i in j["tracks"]
                 if tracks[i]["status"] in ("locked", "error")]
    e = html.escape
    rows = []
    for t in items:
        s = t.get("sources") or {}
        groups = [("verified", "✓ Exact match found"), ("buy", "From the label / uploader"),
                  ("free", "Free downloads"), ("pool", "DJ record pools (subscription)"),
                  ("search", "Store searches"), ("link", "Other links")]
        links = "".join(
            f"<h3>{title}</h3><ul>" + "".join(
                f'<li><a href="{e(x["url"])}" target="_blank" rel="noopener noreferrer">{e(x["label"])}</a>'
                f'{" · " + e(x["note"]) if x.get("note") and x["note"] != "Search" else ""}</li>'
                for x in s.get("sources", []) if x["kind"] == kind) + "</ul>"
            for kind, title in groups if any(x["kind"] == kind for x in s.get("sources", [])))
        f = s.get("facts") or {}
        facts = " · ".join(f"{k}: <b>{e(str(v))}</b>" for k, v in
                           [("Label", f.get("label")), ("Release", f.get("album")), ("Year", f.get("year")),
                            ("Cat #", f.get("catalog")), ("ISRC", f.get("isrc")), ("UPC", f.get("upc"))] if v)
        facts = f"<p class=f>{facts}</p>" if facts else ""
        page_url = t.get("page_url") or t["url"]
        original = (f'<p class=o>Original link: <a href="{e(page_url)}" target="_blank" '
                    f'rel="noopener noreferrer">{e(page_url)}</a></p>')
        if t["status"] == "locked":
            extra = facts + (links or "<p class=r>Still looking…</p>")
        else:
            extra = "<p class=r>Failed to download. Open the link to check the song, or use Retry in the app.</p>"
        rows.append(f"<section><h2>{e(s.get('artist') or '')}{' – ' if s.get('artist') else ''}"
                    f"{e(s.get('title') or t['title'])}</h2><p class=r>{e(t.get('error') or '')}"
                    f" · from {e(t['job_title'])}</p>{original}{extra}</section>")
    body = "".join(rows) or "<p>Every track downloaded. Nothing to show here.</p>"
    page = f"""<!DOCTYPE html><html><head><meta charset=utf-8><title>Tracks that didn't download</title>
<style>body{{font:15px/1.5 -apple-system,sans-serif;max-width:760px;margin:40px auto;padding:0 20px;color:#222}}
h1{{font-size:22px}}h2{{font-size:16px;margin:0}}section{{border-top:1px solid #ddd;padding:14px 0}}
.r{{color:#636363;margin:2px 0 6px;font-size:13px}}ul{{margin:0;padding-left:18px}}a{{color:#0a0a0a}}
.k{{font-size:11px;color:#636363}}h3{{font-size:11px;text-transform:uppercase;letter-spacing:.05em;color:#636363;margin:10px 0 2px}}.f{{font-size:13px;margin:0 0 4px}}.o{{margin:0 0 6px;font-size:13px;word-break:break-all}}</style></head><body><h1>Tracks that didn't download ({len(items)})</h1>
<p class=r>Each track links back to its original page. Locked tracks (DRM-protected or Go+-only) also list where to get them.
“Exact match” means the same recording (by its ISRC code) or the same release (by its UPC barcode), taken from the label’s data on SoundCloud.</p>
{body}</body></html>"""
    return Response(page, mimetype="text/html")
