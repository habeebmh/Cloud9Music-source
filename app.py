"""Cloud9Music's server: YouTube / SoundCloud → 320 kbps MP3 (or original audio), plus the other tabs.

Runs only on your machine (http://127.0.0.1:5320). This file holds what the tabs share: the window's page,
settings, browser sign-in, paced yt-dlp, the analysis store and your rekordbox library. The Download tab is
downloader.py; the other tabs have their own modules too (see the init calls below).

Quality: always takes the best source the site offers you. If you connect your
browser's sign-in (Settings), that includes the SoundCloud original upload file
(when the artist allows downloads), SoundCloud Go+ 256 kbps, and YouTube Premium
256 kbps audio.
"""
import hashlib
import html
import json
import re
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

from flask import Flask, g, jsonify, request, send_from_directory
import yt_dlp
from yt_dlp.cookies import SUPPORTED_BROWSERS, YoutubeDLCookieJar, extract_cookies_from_browser
from yt_dlp.version import __version__ as YTDLP_VERSION
# Where yt-dlp was loaded from: an update downloaded by the app, the copy inside the app, or this folder.
YTDLP_SOURCE = ("updated" if "Application Support" in yt_dlp.__file__
                else "bundled" if getattr(sys, "frozen", False) else "local")

from yt_dlp.networking.exceptions import HTTPError as YtdlpHTTPError, TransportError as YtdlpTransportError

import faults
import pacing
from version import APP_VERSION

ROOT = Path(__file__).resolve().parent
FROZEN = getattr(sys, "frozen", False)                  # running inside Cloud9Music.app
RES = Path(getattr(sys, "_MEIPASS", ROOT))              # bundled read-only files (static/)
VENV_BIN = Path(os.environ.get("MD_BIN_DIR") or Path(sys.executable).parent)  # ffmpeg + deno
# Make the bundled ffmpeg and deno (needed for YouTube) visible to yt-dlp.
os.environ["PATH"] = f"{VENV_BIN}{os.pathsep}{os.environ.get('PATH', '')}"

DOWNLOAD_DIR = Path(os.environ.get("DOWNLOAD_DIR", Path.home() / "Downloads" / "Cloud9Music"))
_OLD_DOWNLOADS = Path.home() / "Downloads" / "Music Downloader"  # folder name before the rename
try:
    if "DOWNLOAD_DIR" not in os.environ and _OLD_DOWNLOADS.is_dir() and not DOWNLOAD_DIR.exists():
        _OLD_DOWNLOADS.rename(DOWNLOAD_DIR)  # keep your earlier downloads (and "already in folder" detection)
    DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)
except OSError as e:  # someone chose Don't Allow when macOS asked about Downloads: the app still has to open
    print(f"The download folder can't be used: {e}")
PORT = int(os.environ.get("PORT", "5320"))
SETTINGS_FILE = Path(os.environ.get("SETTINGS_FILE", ROOT / "settings.json"))

app = Flask(__name__, static_folder=str(RES / "static"))
app.json.sort_keys = False  # keep set-type presets in their intended order
app.config["MAX_CONTENT_LENGTH"] = 4 * 1024 ** 3   # dropped files: room for a 3-hour WAV set, refuses anything bigger
LOCAL_HOSTS = ("127.0.0.1", "localhost")


# Scripts only from the app itself; cover art may come from any https site. Inline styles stay (style attributes).
# 'unsafe-eval': pywebview runs the window's native calls (file drops) through eval; the app's own scripts never do.
CSP = ("default-src 'self'; script-src 'self' 'unsafe-eval'; style-src 'self' 'unsafe-inline'; img-src 'self' data: blob: https:; "
       "media-src 'self' blob:; connect-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'; "
       "form-action 'self'; report-uri /api/csp-report")
STATIC_TYPES = (".html", ".js", ".ttf")   # all the static folder should ever serve


@app.after_request
def security_headers(resp):
    resp.headers["X-Content-Type-Options"] = "nosniff"   # a file is only ever shown as the type the app says it is
    resp.headers["Content-Security-Policy"] = CSP
    resp.headers["Referrer-Policy"] = "no-referrer"
    resp.headers["Cross-Origin-Opener-Policy"] = "same-origin"   # no other window can keep a handle on this one
    resp.headers["Cross-Origin-Resource-Policy"] = "same-origin"   # no other site can embed a file, on any WebKit
    if resp.mimetype == "application/json":
        resp.headers["Cache-Control"] = "no-store"
    return resp


@app.before_request
def only_this_app():
    """The app's server is only for its own window. Web pages open in a browser on this Mac could otherwise
    send it requests (start downloads, undo a rekordbox send…): refuse anything addressed to another host
    name (DNS rebinding), any request a page from another site makes (even an embedded audio file), methods the
    app never uses, and static files that aren't the app's own HTML, scripts or font."""
    from urllib.parse import urlsplit
    if (request.host or "").rsplit(":", 1)[0].strip("[]") not in LOCAL_HOSTS + ("::1",):
        return jsonify(error="Forbidden"), 403
    if request.method not in ("GET", "POST"):
        print(f"Refused {request.method} {request.path[:100]}")   # in app.log, in case WebKit ever needs one
        return jsonify(error="Method not allowed"), 405
    origin = request.headers.get("Origin")
    if request.headers.get("Sec-Fetch-Site") in ("cross-site", "same-site") or (
            request.method == "POST" and origin is not None and urlsplit(origin).netloc != request.host):
        return jsonify(error="Forbidden"), 403
    if request.path.startswith("/static/") and Path(request.path).suffix not in STATIC_TYPES:
        return jsonify(error="Not found"), 404
    if request.mimetype == "application/json" and request.content_length and not isinstance(request.get_json(silent=True), dict):
        return jsonify(error="That request couldn't be read."), 400   # every route expects an object


@app.errorhandler(500)
def crashed(_e):
    """Flask has already written the traceback to app.log."""
    return jsonify(error=faults.SORRY), 500


@app.post("/api/csp-report")
def api_csp_report():
    """The window's Content Security Policy blocked something: write it to app.log (Help › Report a bug sends it)."""
    print("CSP violation: " + request.get_data(cache=False)[:2000].decode("utf-8", "replace"))
    return "", 204

# ------------------------------------------------------------ browser sign-in
BROWSERS = sorted(b for b in SUPPORTED_BROWSERS if b not in ("whale",))
COOKIE_DOMAINS = ("youtube.com", "google.com", "soundcloud.com", "mixcloud.com", "tiktok.com", "instagram.com",
                  "twitch.tv", "x.com", "twitter.com", "facebook.com")
auth = {"browser": None, "jar": None, "youtube": False, "soundcloud": False, "error": None, "loading": False}


class QuietLogger:
    def __init__(self):
        self.warnings: list[str] = []

    def debug(self, msg):
        pass

    info = debug

    def warning(self, msg):
        self.warnings.append(str(msg))

    def error(self, msg):
        self.warnings.append(str(msg))


def load_settings() -> dict:
    try:
        return json.loads(SETTINGS_FILE.read_text())
    except (OSError, ValueError):
        return {}


_settings_lock = threading.RLock()


def save_settings(data: dict) -> None:
    """Written to a temporary file and moved into place, so a crash never leaves half a settings file."""
    with _settings_lock:
        tmp = SETTINGS_FILE.with_name(SETTINGS_FILE.name + ".tmp")
        tmp.write_text(json.dumps(data, indent=2))
        tmp.replace(SETTINGS_FILE)


# Request limits learned from SoundCloud / YouTube carry over to the next launch.
def _save_pacing(_gate) -> None:
    with _settings_lock:                 # read-modify-write, so other settings saved meanwhile aren't lost
        data = load_settings()
        data["pacing"] = pacing.snapshot()
        save_settings(data)


pacing.load(load_settings().get("pacing"))
for _g in pacing.GATES:
    _g.on_learn = _save_pacing


def load_browser_signin(browser: str | None) -> None:
    """Read YouTube/SoundCloud sign-in cookies from your browser (kept in memory only)."""
    auth.update(browser=browser, jar=None, youtube=False, soundcloud=False, error=None, loading=bool(browser))
    if not browser:
        return
    try:
        raw = extract_cookies_from_browser(browser, logger=QuietLogger())
        jar = YoutubeDLCookieJar()
        for c in raw:
            if c.domain.lstrip(".").endswith(COOKIE_DOMAINS):
                jar.set_cookie(c)
        names = {(c.domain.lstrip("."), c.name) for c in jar}
        auth["youtube"] = any(d.endswith("youtube.com") and n in ("SAPISID", "__Secure-3PAPISID", "LOGIN_INFO")
                              for d, n in names)
        auth["soundcloud"] = any(d.endswith("soundcloud.com") and n == "oauth_token" for d, n in names)
        auth["jar"] = jar
    except Exception as e:  # noqa: BLE001
        msg = str(e)
        if browser == "safari" and ("Operation not permitted" in msg or "PermissionError" in msg):
            msg = ("macOS blocked access to Safari's cookies. Give Cloud9Music 'Full Disk Access' in "
                   "System Settings → Privacy & Security, then restart the app. Or pick another browser.")
        elif "could not find" in msg.lower() or "no such file" in msg.lower():
            msg = f"Couldn't find {browser.title()} on this Mac (or it has no profile yet)."
        auth["error"] = msg[:300]
    finally:
        auth["loading"] = False


class PacedYDL(yt_dlp.YoutubeDL):
    """yt-dlp, with every request to SoundCloud's / YouTube's servers paced (see pacing.py)."""

    def urlopen(self, req):
        url = req if isinstance(req, str) else getattr(req, "url", None) or req.get_full_url()
        gate = pacing.gate_for(url)
        if gate is None:
            return super().urlopen(req)
        gate.before()
        try:
            res = super().urlopen(req)
        except YtdlpHTTPError as e:
            if e.status == 429:
                gate.limited()
            elif e.status == 403 and gate.name == "soundcloud":
                gate.forbidden()
            raise
        except YtdlpTransportError as e:
            if "timed out" in str(e).lower():
                gate.timed_out()
            raise
        gate.ok()
        return res


def new_ydl(opts: dict) -> yt_dlp.YoutubeDL:
    ydl = PacedYDL(opts)
    if auth["jar"] is not None:
        ydl.cookiejar = auth["jar"]  # shared, in-memory; never written to disk
    return ydl


# ---------------------------------------------------------------- yt-dlp opts
def base_opts() -> dict:
    return {
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "retries": 10,
        "fragment_retries": 10,
        "extractor_retries": 5,
        "socket_timeout": 30,
        "throttledratelimit": 50_000,   # a download stuck under 50 KB/s for 3 s is fetched again with a fresh link
        "concurrent_fragment_downloads": 4,
        "ffmpeg_location": str(VENV_BIN / "ffmpeg"),
    }


# ----------------------------------------------------------------------- API
def theme_choice() -> str:
    t = load_settings().get("theme")
    return t if t in ("light", "auto") else "dark"


def theme_setting() -> str:
    """The theme to show now. "auto" follows the Mac."""
    if theme_choice() != "auto":
        return theme_choice()
    r = subprocess.run(["defaults", "read", "-g", "AppleInterfaceStyle"], capture_output=True, text=True)
    return "dark" if r.stdout.strip() == "Dark" else "light"       # the Mac only keeps this setting while it's dark


# What the page remembers for next time (the window itself forgets everything when the app quits)
PAGE_CHOICES = ("tab", "setView", "setMore", "setPlay", "setFolder")


def page_choices() -> dict:
    saved = load_settings().get("page")
    out = {k: v for k, v in (saved if isinstance(saved, dict) else {}).items() if k in PAGE_CHOICES and isinstance(v, str)}
    if out.get("setFolder") and not os.path.isdir(out["setFolder"]):      # deleted, or on a drive that isn't connected
        del out["setFolder"]
    return out


def first_time() -> bool:
    """Nobody has used the app here yet: show the welcome."""
    s = load_settings()
    try:
        return not s.get("welcomed") and not s.get("grid_folders") and not any(
            not p.name.startswith(".") for p in DOWNLOAD_DIR.iterdir())
    except OSError:                  # deleted meanwhile, or macOS said no: the page still has to open
        return False


@app.get("/")
def index():
    """The page opens in the saved theme (dark or light) and with what it remembered, written in before it's sent so
    nothing flashes."""
    page = (Path(app.static_folder) / "index.html").read_text(encoding="utf-8")
    page = page.replace('<html lang="en" data-theme="dark">', f'<html lang="en" data-theme="{theme_setting()}" data-theme-choice="{theme_choice()}" '
                        f'data-page="{html.escape(json.dumps(page_choices()))}"{" data-welcome" if first_time() else ""}>', 1)
    return app.response_class(page, mimetype="text/html")


@app.post("/api/update")
def api_update():
    """Upgrade yt-dlp. Takes effect after the app restarts."""
    if FROZEN or os.environ.get("MD_DATA_DIR"):
        import updater
        st = updater.update(Path(os.environ["MD_DATA_DIR"]) / "yt-dlp", YTDLP_VERSION)
        if st.get("error"):
            return jsonify(error=st["error"]), 500
        return jsonify(running=YTDLP_VERSION, installed=st.get("installed") or YTDLP_VERSION)
    uv = ROOT / ".tools" / "bin" / "uv"
    r = subprocess.run([str(uv), "pip", "install", "--python", sys.executable, "-q", "-U", "yt-dlp[default]"],
                       capture_output=True, text=True)
    new = subprocess.run([sys.executable, "-m", "yt_dlp", "--version"], capture_output=True, text=True).stdout.strip()
    if r.returncode != 0:
        return jsonify(error=r.stderr[-500:]), 500
    return jsonify(running=YTDLP_VERSION, installed=new)


@app.post("/api/copy")
def api_copy():
    """Copy text to the clipboard (works in the app window and in any browser)."""
    text = str((request.get_json(silent=True) or {}).get("text") or "")[:2000]
    subprocess.run(["pbcopy"], input=text, text=True, check=False)
    return jsonify(ok=True)


def downloads_blocked() -> bool:
    """macOS isn't letting the app into the download folder (Don't Allow, or switched off in System Settings)."""
    for d in (DOWNLOAD_DIR, DOWNLOAD_DIR.parent):
        try:
            os.scandir(d).close()
        except PermissionError:
            return True
        except OSError:
            pass
    return False


def settings_payload() -> dict:
    return {"browser": auth["browser"], "browsers": BROWSERS, "loading": auth["loading"],
            "youtube_fallback": downloader.youtube_fallback_enabled(),
            "lyrics_check": load_settings().get("lyrics_check", True),
            "youtube": auth["youtube"], "soundcloud": auth["soundcloud"], "error": auth["error"],
            "theme": theme_setting(), "text_size": load_settings().get("text_size", "normal"),
            "waveform": load_settings().get("waveform", "3band"), "downloads_blocked": downloads_blocked()}


@app.get("/api/settings")
def api_settings():
    return jsonify(settings_payload())


@app.post("/api/settings")
def api_settings_save():
    data = request.get_json(silent=True) or {}
    if "youtube_fallback" in data:
        save_settings(load_settings() | {"youtube_fallback": bool(data["youtube_fallback"])})
    if "lyrics_check" in data:
        save_settings(load_settings() | {"lyrics_check": bool(data["lyrics_check"])})
    if data.get("theme") in ("dark", "light", "auto"):
        save_settings(load_settings() | {"theme": data["theme"]})
    if data.get("text_size") in ("normal", "large", "larger"):
        save_settings(load_settings() | {"text_size": data["text_size"]})
    if isinstance(data.get("page"), dict) or data.get("welcomed") is True:
        with _settings_lock:                       # closing the welcome and changing tab arrive together
            s = load_settings()
            if isinstance(data.get("page"), dict):
                s["page"] = (s["page"] if isinstance(s.get("page"), dict) else {}) | {
                    k: v[:2000] for k, v in data["page"].items() if k in PAGE_CHOICES and isinstance(v, str)}
            if data.get("welcomed") is True:
                s["welcomed"] = True
            save_settings(s)
    if data.get("waveform") in ("3band", "rgb", "blue"):
        save_settings(load_settings() | {"waveform": data["waveform"]})
    if "browser" in data:
        browser = data["browser"] or None
        if browser and browser not in BROWSERS:
            return jsonify(error="Pick a browser from the list."), 400
        load_browser_signin(browser)  # may show a one-time macOS Keychain prompt for Chrome-type browsers
        save_settings(load_settings() | {"browser": browser})
    return jsonify(settings_payload())


@app.get("/api/shortcuts")
def api_shortcuts():
    return jsonify(commands=commands.view(load_settings().get("shortcuts")))


@app.post("/api/shortcuts")
def api_shortcuts_save():
    """{id, key, replace} gives a command a new shortcut ("" for none); {reset: id or "all"} puts the default back."""
    data, mine = request.get_json(silent=True) or {}, load_settings().get("shortcuts") or {}
    try:
        if data.get("reset") == "all":
            mine = {}
        elif "reset" in data:
            c = commands.COMMANDS.get(str(data["reset"]))
            mine, taken = commands.change(mine, str(data["reset"]), c["default"] if c else None, bool(data.get("replace")))
        else:
            mine, taken = commands.change(mine, str(data.get("id")), data.get("key"), bool(data.get("replace")))
        if data.get("reset") != "all" and taken:
            return jsonify(taken=commands.COMMANDS[taken]["title"]), 409
    except ValueError as e:
        return jsonify(error=str(e)), 400
    save_settings(load_settings() | {"shortcuts": mine})
    return api_shortcuts()


# ------------------------------------------------------------ playlists / sets
import analysis  # noqa: E402
import rekordbox  # noqa: E402
import setbuilder  # noqa: E402
import filefinder  # noqa: E402
import analyze_tab  # noqa: E402
import mediain  # noqa: E402
import setid  # noqa: E402
import soundmatch  # noqa: E402
import stems  # noqa: E402
import history  # noqa: E402
import genres  # noqa: E402
import lyrics  # noqa: E402
import serato  # noqa: E402
import synctab  # noqa: E402
import librarytab  # noqa: E402
import beta  # noqa: E402
import crashes  # noqa: E402
import appupdate  # noqa: E402
import backup
import commands  # noqa: E402


@app.get("/api/service")
def api_service():
    """Whether reports and the rating test can be sent anywhere."""
    return jsonify(online=bool(beta.SERVICE))


@app.post("/api/feedback")
def api_feedback():
    """Report a bug or send feedback: emailed to the Cloud9Music team."""
    d = request.get_json(silent=True) or {}
    kind = d.get("kind") if d.get("kind") in ("bug", "feedback") else "feedback"
    text = str(d.get("text") or "").strip()[:5000]
    if len(text) < 3:
        return jsonify(error="Write a few words first."), 400
    body = {"text": text, "contact": str(d.get("contact") or "")[:200]}
    if kind == "bug" and d.get("include_log", True):
        body["log"] = beta.log_tail(DATA_DIR)
    try:
        beta.send(kind, body, APP_VERSION)
    except ValueError as e:
        return jsonify(error=str(e)), 502
    return jsonify(ok=True)


@app.get("/api/crash")
def api_crash():
    """The report of a crash they haven't answered yet: exactly the text that would be sent."""
    return jsonify(text=crashes.report(DATA_DIR) if beta.SERVICE else "")


@app.post("/api/crash")
def api_crash_answer():
    """Send it (only on their click), or throw it away. If sending fails it stays, so they can try again."""
    text = crashes.report(DATA_DIR)
    if (request.get_json(silent=True) or {}).get("send") is True and text:
        try:
            beta.send("bug", {"text": text}, APP_VERSION)
        except ValueError as e:
            return jsonify(error=str(e)), 502
    crashes.clear(DATA_DIR)
    return jsonify(ok=True)


@app.get("/api/newer")
def api_newer():
    """Is a newer Cloud9Music out? Asked by the page, at most once a day; ?now=1 from Check for Updates."""
    return jsonify(appupdate.check(DATA_DIR, request.args.get("now") == "1"))


import downloader  # noqa: E402

DATA_DIR = Path(os.environ.get("MD_DATA_DIR") or ROOT)
SETS_DIR = DOWNLOAD_DIR / "Sets"
STORE = analysis.Store(DATA_DIR / "cloud9.db")
ANALYZER = analysis.Analyzer(STORE)
XML_LIBRARY = rekordbox.Library()
LIVE_LIBRARY = rekordbox.LiveLibrary(DATA_DIR / "rekordbox-copy")
FILE_INDEX = filefinder.FileIndex()
lib_state = {"lib": None, "status": {"loaded": False}, "lock": threading.Lock()}
last_sets: dict = {}   # uid -> track, from the latest built set (used by export)

# Download tab (downloader.py): jobs, workers, dated folders; shares the paced yt-dlp and the analysis store.
downloader.init(app, new_ydl_=new_ydl, base_opts_=base_opts, quiet_logger=QuietLogger, load_settings_=load_settings,
                store=STORE, analyzer=ANALYZER, download_dir=DOWNLOAD_DIR, sets=last_sets, ytdlp_source=YTDLP_SOURCE,
                work_dir=DATA_DIR / "downloading")


# ---- what's going on right now, for Quit, closing the window and keeping the Mac awake (macapp.py)
WRITES = ("/send-rekordbox", "/send-serato", "/write-tags", "/rekordbox/undo", "/serato/undo", "/serato/crate")
_writing: set = set()


@app.before_request
def note_writing():
    if request.method == "POST" and request.path.endswith(WRITES):
        g.writing = (request.path, object())
        _writing.add(g.writing)


@app.teardown_request
def done_writing(_err=None):
    _writing.discard(g.pop("writing", None))


def sending_to_serato() -> bool:
    """A crate for Serato DJ, or its Undo, is being written."""
    return any(path.endswith(("/serato/crate", "/serato/undo")) for path, _ in list(_writing))


def writing() -> bool:
    """Changing music files or a DJ library: stopping halfway could leave them half changed."""
    return bool(_writing) or synctab.writing() or any(b["status"] == "writing tags" for b in list(GRIDS.batches.values()))


def running_work(background: bool = False) -> dict:
    """How much of each kind of work you started is still going. `background` adds what the app does by itself after
    a download (and picks up again next time, so quitting needn't ask about it)."""
    def going(jobs) -> int:
        return sum(j["status"] not in ("done", "error", "cancelled") for j in list(jobs.values()))
    with downloader.lock:
        downloads = (sum(t["status"] not in downloader.FINAL for t in downloader.tracks.values())
                     + sum(j["status"] == "resolving" for j in downloader.jobs.values()))
    work = {"download": downloads, "song analysis": sum(it["status"] not in ("done", "error", "missing", "cancelled")
                                                       for b in list(GRIDS.batches.values()) for it in b["items"]),
            "stem split": going(stems.CTX["jobs"]), "set scan": going(setid.CTX["jobs"]), "library sync": int(synctab.busy())}
    if background:
        work["other"] = len(ANALYZER.pending) + len(lyrics.CTX.get("pending", []))
    return {k: n for k, n in work.items() if n}


def work_left() -> float:
    """What running_work counts, less the part of each that's already done: 2 downloads at half way are 1.0."""
    with downloader.lock:
        left = sum(1 - min(100, t["progress"] or 0) / 100 for t in downloader.tracks.values()
                   if t["status"] not in downloader.FINAL)
        left += sum(j["status"] == "resolving" for j in downloader.jobs.values())
    left += sum(it["status"] not in ("done", "error", "missing", "cancelled")
                for b in list(GRIDS.batches.values()) for it in b["items"])
    for jobs in (stems.CTX["jobs"], setid.CTX["jobs"]):
        left += sum(1 - min(1, j.get("progress") or 0) for j in list(jobs.values())
                    if j["status"] not in ("done", "error", "cancelled"))
    return left + synctab.busy()


def download_rows(days: int | None = None) -> list[dict]:
    rows = ANALYZER.scan(DOWNLOAD_DIR, exclude=("Sets", "Stems", "Beat grids"))
    if days:
        cutoff = time.time() - days * 86400
        rows = [r for r in rows if r.get("added", 0) >= cutoff]
    return rows


def _pick_library() -> tuple[object | None, str | None, str | None]:
    """(library object, path, note). Prefers the database rekordbox is set to use."""
    note = None
    if load_settings().get("library_source", "auto") == "auto":
        dbs = rekordbox.rekordbox_databases()
        active = next((d for d in dbs if d["role"] == "active"), None)
        usable = next((d for d in dbs if d["exists"]), None)
        if usable:
            if active and not active["exists"] and usable is not active:
                when = time.strftime("%b %-d, %Y", time.localtime(usable["modified"]))
                note = (f"rekordbox keeps your library on the drive “{active['volume']}”, which isn't connected. "
                        f"Using the older copy on this Mac (last changed {when}) until you connect it."
                        if active["volume"] else
                        f"rekordbox's library ({active['path']}) wasn't found. Using the copy on this Mac.")
            return LIVE_LIBRARY, usable["path"], note
        if active and active["volume"]:
            note = f"rekordbox keeps your library on the drive “{active['volume']}”, which isn't connected."
    path = load_settings().get("library_xml")
    if not path or not Path(path).is_file():
        found = rekordbox.find_exports()
        path = found[0]["path"] if found else None
    return (XML_LIBRARY, path, note) if path else (None, None, note)


def refresh_library(force: bool = False) -> dict:
    """Load / reload the library if it changed, and find moved files. Safe to call often."""
    with lib_state["lock"]:
        lib, path, note = _pick_library()
        if lib is None:
            lib_state.update(lib=None, status={"loaded": False, "note": note})
            return lib_state["status"]
        try:
            changed = force or lib is not lib_state["lib"] or (lib.changed(path) if hasattr(lib, "changed")
                                                                 else lib.path != path)
            if changed:
                counts: dict = {}
                info = lib.load(path, lambda tracks: counts.update(filefinder.relocate(tracks, FILE_INDEX)))
                lib_state["lib"] = lib
                age_days = (time.time() - info["exported"]) / 86400
                live = getattr(lib, "kind", "") == "rekordbox"
                lib_state["status"] = info | counts | {
                    "loaded": True, "kind": lib.kind, "live": live, "name": Path(path).name,
                    "location": str(Path(path).parent).replace(str(Path.home()), "~"),
                    "age_days": round(age_days), "note": note, "checked": time.time(),
                    "files_indexed": FILE_INDEX.count,
                    "stale": (not live and age_days > 30) or counts["on_disk"] < info["tracks"] * 0.5}
        except Exception as e:  # noqa: BLE001
            lib_state["status"] = {"loaded": lib_state["lib"] is not None, "path": path, "note": note,
                                   "error": f"Couldn't read the library: {faults.report(e)}"} | (
                {k: v for k, v in lib_state["status"].items() if k not in ("error",)} if lib_state["lib"] else {})
        lib_state["status"]["checked"] = time.time()
        return lib_state["status"]


def library_status(load: bool = True) -> dict:
    st = refresh_library() if load or not lib_state["status"].get("loaded") else lib_state["status"]
    return st | {"rekordbox_running": rekordbox.rekordbox_running(),
                 "source_setting": load_settings().get("library_source", "auto")}


def library_watcher() -> None:
    """Keeps the library in sync while the app is open: rekordbox edits, drives connected, moved files.
    Loads the library right away; the moved-file scan (slow on big drives) runs after, outside the lock."""
    seen = None
    while True:
        try:
            seen = watch_library(seen)
        except Exception:  # noqa: BLE001
            pass
        time.sleep(10)


def watch_library(seen: tuple | None) -> tuple:
    """One look: (the drives connected, when every song's file was last looked for), to pass to the next one."""
    status, now, drives = refresh_library(), time.time(), FILE_INDEX.mounted_volumes()
    if seen is None:
        seen = drives, now
    elif seen[0] != drives or now - seen[1] > 1800:
        status, seen = refresh_library(force=True), (drives, now)
    if status.get("to_find") and FILE_INDEX.stale():
        FILE_INDEX.build()
        refresh_library(force=True)          # now with moved files found
    return seen


def current_library() -> tuple[object | None, dict]:
    """The rekordbox library (reloaded first if it changed) and its status."""
    status = library_status()
    return lib_state["lib"], status


# Analyze tab (analyze_tab.py): its own batches, results and workers; it only reads the library from here.
GRIDS = analyze_tab.init(app, data_dir=DATA_DIR, download_dir=DOWNLOAD_DIR, library=current_library,
                         load_settings=load_settings, save_settings=save_settings, app_version=APP_VERSION)

# Stems and Cloud Catch tabs: links, chosen / dropped files, and a search of this Mac, drives and rekordbox.
mediain.init(app, data_dir=DATA_DIR, ffmpeg=str(VENV_BIN / "ffmpeg"), new_ydl=new_ydl, base_opts=base_opts,
             file_index=FILE_INDEX, library=current_library, gate_for=pacing.gate_for)
stems.init(app, data_dir=DATA_DIR, download_dir=DOWNLOAD_DIR, model_dir=RES / "models" / "htdemucs",
           ffmpeg=str(VENV_BIN / "ffmpeg"))


def sound_pool() -> list[dict]:
    """What Cloud Catch's "In this set's sound" picks from: your downloads, and rekordbox tracks whose file is here."""
    out, seen = [], set()
    skip = ("Sets", "Stems", "Beat grids")
    for p in sorted(DOWNLOAD_DIR.rglob("*")) if os.path.isdir(DOWNLOAD_DIR) else []:
        if mediain.is_audio(str(p)) and not any(x in p.relative_to(DOWNLOAD_DIR).parts for x in skip):
            out.append({"path": str(p), "name": p.stem, "where": "Downloads"})
            seen.add(str(p))
    lib = lib_state["lib"] if library_status(load=False).get("loaded") else None
    for t in getattr(lib, "tracks", None) or []:
        p = t.get("found_path") or t.get("path") or ""
        if p and p not in seen and mediain.is_audio(p) and filefinder.usable(p):
            seen.add(p)
            out.append({"path": p, "name": f"{t.get('artist') or ''} - {t.get('title') or ''}".strip(" -") or Path(p).stem,
                        "where": "rekordbox"})
    return out


setid.init(app, data_dir=DATA_DIR, download_dir=DOWNLOAD_DIR, new_ydl=new_ydl, base_opts=base_opts,
           file_index=FILE_INDEX, library=current_library, find_on_youtube=downloader.find_on_youtube,
           queue_download=lambda url: downloader.start_job(url, load_settings().get("setid_format", "mp3")),
           sound_library=soundmatch.Library(DATA_DIR / "cloud9.db", str(VENV_BIN / "ffmpeg")),
           sound_pool=sound_pool, ffmpeg=str(VENV_BIN / "ffmpeg"), clip=lambda path: clip_of(path))
# Genres filled in by themselves: same song in rekordbox, else from the sound (genres.py).
GENRES = genres.GenreService(STORE, RES / "models" / "genre", str(VENV_BIN / "ffmpeg"),
                             lambda: (lib_state["lib"], lib_state["status"]))     # the loaded library, no reload
ANALYZER.on_done = GENRES.consider
# Explicit / Clean for each new download: vocals separated, then Whisper listens (lyrics.py).
serato.tagged = synctab.tagged = GRIDS.store.file_changed
# Sync tab (synctab.py): playlists, cues and beat grids between rekordbox, Serato DJ 4 and playlist files.
synctab.init(app, data_dir=DATA_DIR, app_version=APP_VERSION, exports=SETS_DIR / "Sync", sending=sending_to_serato,
             rekordbox_db=lambda: next((d["path"] for d in rekordbox.rekordbox_databases() if d["exists"]), None))
# Library tab (librarytab.py): the loaded rekordbox library as one table, its problems, duplicates and history.
librarytab.init(app, state=lib_state, refresh=refresh_library, searched=lambda: bool(FILE_INDEX.built_at),
                clip=lambda path, cues: clip_of(path, cues), sets=SETS_DIR)
lyrics.init(store=STORE, analyzer=ANALYZER, data_dir=DATA_DIR, tagged=GRIDS.store.file_changed,
            enabled=lambda: load_settings().get("lyrics_check", True))
# History by date (Download, Set builder, Stems, Cloud Catch).
history.init(app, data_dir=DATA_DIR, download_dir=DOWNLOAD_DIR, store=STORE,
             stems_jobs=lambda: list(stems.CTX["jobs"].values()), catch_jobs=lambda: list(setid.CTX["jobs"].values()))


@app.get("/api/music")
def api_music():
    days = request.args.get("days", type=int)
    rows = download_rows(days)
    for r in rows:
        try:
            r["genre_suggest"] = json.loads(r.get("genre_suggest") or "[]")
        except ValueError:
            r["genre_suggest"] = []
        r["lyrics"] = lyrics.badge(r["path"], r)
        r.pop("explicit_hits", None)
    return jsonify(tracks=rows, analyzing=ANALYZER.busy(), folder=str(DOWNLOAD_DIR), genres=GENRES.state,
                   genre_queue=len(GENRES.queued), lyrics_queue=len(lyrics.CTX["pending"]))


@app.get("/api/music/genres")
def api_music_genres():
    """Every genre in your downloads and rekordbox library, most used first (for the genre bubbles)."""
    counts: dict[str, int] = {}
    for r in download_rows():
        g = analysis.display_genre(r.get("genre"))
        if g:
            counts[g] = counts.get(g, 0) + 1
    lib = lib_state.get("lib") if library_status(load=False).get("loaded") else None
    for t in getattr(lib, "tracks", None) or []:
        g = analysis.display_genre(t.get("genre"))
        if g:
            counts[g] = counts.get(g, 0) + 1
    names = sorted(counts, key=lambda g: -counts[g])
    return jsonify(genres=[{"name": g, "count": counts[g]} for g in names[:90]])


@app.post("/api/music/genre")
def api_music_genre():
    data = request.get_json(silent=True) or {}
    path, genre = data.get("path"), (data.get("genre") or "").strip()
    if not path or not STORE.get(path):
        return jsonify(error="That song isn't in your downloads any more."), 400
    STORE.update(path, genre=genre or None, genre_source="you")   # yours, even when cleared: never re-guessed
    return jsonify(ok=True)


@app.post("/api/music/check-lyrics")
def api_music_check_lyrics():
    """Explicit / Clean for downloads from before the check (or from while it was off), when you ask."""
    paths = (request.get_json(silent=True) or {}).get("paths") or []
    queued = sum(lyrics.queue(p, asked=True) for p in paths
                 if isinstance(p, str) and filefinder.usable(p) and DOWNLOAD_DIR in Path(p).parents)
    return jsonify(queued=queued)


@app.post("/api/music/write-tags")
def api_music_write_tags():
    """Save analyzed BPM / key / genre into the files, so rekordbox shows them on import, over any they already have."""
    paths = (request.get_json(silent=True) or {}).get("paths") or []
    done, failed = 0, []
    for p in paths:
        row = STORE.get(p)
        if not row or not Path(p).is_file() or DOWNLOAD_DIR not in Path(p).parents:
            continue
        try:
            st = os.stat(p)
            current = row["size"] == st.st_size and abs((row["mtime"] or 0) - st.st_mtime) <= 1   # as Analyzer.scan does
            analysis.write_tags(p, row.get("bpm"), row.get("key"), row.get("genre"))
            done += 1
            GRIDS.store.file_changed(p, st)                       # your grids and cues still fit this file
            if current:                       # else it was edited since it was read: it still gets read again
                st = os.stat(p)
                STORE.update(p, size=st.st_size, mtime=st.st_mtime)   # tags changed the file, analysis didn't
        except Exception as e:  # noqa: BLE001
            failed.append(f"{Path(p).name}: {str(e)[:80]}")
    return jsonify(written=done, failed=failed)


# ---- back up and restore (backup.py): File menu
def _pick(script: str, *args) -> str:
    r = mediain.chooser(script, *args)
    return r.stdout.strip() if r.returncode == 0 else ""


@app.errorhandler(backup.BackupError)
def backup_error(e):
    return jsonify(error=str(e)), 400


@app.post("/api/backup")
def api_backup():
    path = _pick('POSIX path of (choose file name with prompt "Save your Cloud9Music backup" default name (item 1 of argv) '
                 "default location (path to documents folder))", f"Cloud9Music Backup {time.strftime('%Y-%m-%d')}.zip")
    if not path:
        return jsonify(cancelled=True)
    dest = Path(path)
    if dest.suffix.lower() != ".zip":                  # the Mac asked about replacing the name as typed, not this one
        dest = dest.with_name(dest.name + ".zip")
        if dest.exists():
            raise backup.BackupError(f"There's already a file called {dest.name} there. Choose another name.")
    return jsonify(name=dest.name, size=backup.make(dest, DATA_DIR, SETTINGS_FILE, APP_VERSION))


@app.get("/api/restore")
def api_restore_state():
    note, backup.note = backup.note, ""
    return jsonify(note=note, before=backup.before(DATA_DIR))


@app.post("/api/restore/choose")
def api_restore_choose():
    path = _pick('POSIX path of (choose file with prompt "Choose a Cloud9Music backup" of type {"public.zip-archive", "zip"} '
                 "default location (path to documents folder))")
    return jsonify(backup.read(Path(path), DATA_DIR, APP_VERSION) if path else {"cancelled": True})


@app.post("/api/restore")
def api_restore():
    """Used at the next start. {undo: true}: back to before the last restore."""
    backup.confirm(DATA_DIR, undo=(request.get_json(silent=True) or {}).get("undo") is True)
    return jsonify(ok=True)


@app.get("/api/library")
def api_library():
    return jsonify(library_status() | {"presets": {k: v["label"] for k, v in setbuilder.PRESETS.items()}})


@app.post("/api/library/choose")
def api_library_choose():
    """Native file picker for the rekordbox XML export."""
    script = ('POSIX path of (choose file with prompt "Choose your rekordbox library export (.xml)" '
              'of type {"public.xml", "xml"} default location (path to documents folder))')
    r = mediain.chooser(script)
    path = r.stdout.strip()
    if r.returncode != 0 or not path:
        return jsonify(cancelled=True)
    save_settings(load_settings() | {"library_xml": path, "library_source": "xml"})
    return jsonify(library_status() | {"presets": {k: v["label"] for k, v in setbuilder.PRESETS.items()}})


@app.post("/api/library/source")
def api_library_source():
    src = (request.get_json(silent=True) or {}).get("source")
    if src not in ("auto", "xml"):
        return jsonify(error="That library choice isn't available. Press Refresh and pick again."), 400
    save_settings(load_settings() | {"library_source": src})
    refresh_library(force=True)
    return jsonify(library_status(load=False) | {"presets": {k: v["label"] for k, v in setbuilder.PRESETS.items()}})


@app.post("/api/library/refresh")
def api_library_refresh():
    if refresh_library(force=True).get("to_find"):
        FILE_INDEX.build()               # also re-scan for moved files
        refresh_library(force=True)
    return jsonify(library_status(load=False) | {"presets": {k: v["label"] for k, v in setbuilder.PRESETS.items()}})


@app.post("/api/sets/build")
def api_sets_build():
    req = request.get_json(silent=True) or {}
    info = None
    if req.get("folder"):                    # a set from one folder: its songs, in the best order
        folder = Path(str(req["folder"]))
        if not os.path.isdir(folder):
            return jsonify(error="That folder isn't there any more. If it's on a drive, connect the drive and try again."), 400
        rows = ANALYZER.scan(folder)
        downloads = [r for r in rows if r.get("bpm")]
        bpms = sorted(r["bpm"] for r in downloads)
        info = {"name": folder.name, "path": str(folder), "songs": len(rows),
                "analyzing": sum(r.get("status") == "analyzing" for r in rows),
                "failed": sum(r.get("status") == "error" for r in rows),
                "bpm": [round(bpms[0]), round(bpms[-1])] if bpms else None,
                "bpm_mid": round(bpms[len(bpms) // 2]) if bpms else None}
    else:
        downloads = [r for r in download_rows(req.get("days")) if r.get("bpm")] if req.get("include_downloads", True) else []
    lib = lib_state["lib"] if req.get("include_library", True) and library_status(load=False).get("loaded") else None
    result = setbuilder.build(req, downloads, lib, seed=req.get("seed"), download_dir=str(DOWNLOAD_DIR))
    if info:                                 # songs your genre, key, BPM or energy choices kept out (not ones you removed)
        gone = set(req.get("exclude") or [])
        info["left_out"] = sum("d:" + r["path"] not in gone for r in downloads) - len(result["tracks"])
    result["folder"] = info
    for t in result["tracks"] + [s["track"] for s in result["suggestions"]]:
        last_sets[t["uid"]] = t                  # ideas too, so they can be added and exported
    try:
        if result["tracks"]:                     # not while a new folder is still being analyzed
            result["history_key"] = history.record_set(result, req)
    except Exception:  # noqa: BLE001
        pass
    return jsonify(result)


@app.get("/api/sets/search")
def api_sets_search():
    """Any of your songs, to add to a set by hand: downloads and the rekordbox library."""
    words = mediain._key(request.args.get("q") or "").split()
    if not words:
        return jsonify(results=[])
    lib = lib_state["lib"]
    found = {}
    for pre, rows in (("d:", download_rows()), ("r:", getattr(lib, "tracks", None) or [])):
        for t in rows:
            title = mediain._key(t.get("title") or "")
            hay = mediain._key(t.get("artist") or "") + " " + title
            if not all(w in hay for w in words):
                continue
            row = {k: t.get(k) for k in ("title", "artist", "bpm", "camelot", "key", "energy", "genre", "duration")} | {
                "uid": pre + (t["path"] if pre == "d:" else t["id"]), "on_disk": pre == "d:" or bool(t.get("on_disk")),
                "source": "download" if pre == "d:" else "rekordbox"}
            k = setbuilder._song_key(t)                 # listed twice: the copy whose file is here, downloads first
            if k not in found or (row["on_disk"] and not found[k][1]["on_disk"]):
                found[k] = ((not row["on_disk"], not title.startswith(words[0]), title), row)
    hits = sorted(found.values(), key=lambda x: x[0])
    return jsonify(results=[r for _, r in hits[:40]], total=len(hits))


def song_by_uid(uid: str, spec: dict) -> dict | None:
    """A download ("d:" + path) or rekordbox track ("r:" + id), ready to go in a set."""
    lib, names = lib_state["lib"], []
    if uid.startswith("d:"):
        t = next((r for r in download_rows() if r["path"] == uid[2:]), None)
    else:
        t = next((r for r in getattr(lib, "tracks", None) or [] if "r:" + r["id"] == uid), None)
        names = [p["name"] for p in lib.playlists if uid[2:] in p["track_ids"]] if t else []
    return setbuilder.hand_pick(t, uid, spec, names, str(DOWNLOAD_DIR)) if t else None


@app.post("/api/sets/order")
def api_sets_order():
    """You changed the set (dragged, added an idea or one of your songs, removed a track): new start times, mixes
    and stats. "add" holds songs to put wherever they mix best."""
    data = request.get_json(silent=True) or {}
    uids = data.get("uids") or []
    tracks_ = [last_sets[u] for u in uids if u in last_sets]
    if len(tracks_) != len(uids):
        return jsonify(error="This set is out of date. Build it again."), 400
    spec = data.get("spec") if isinstance(data.get("spec"), dict) else {}
    added = []
    for uid in data.get("add") or []:
        t = song_by_uid(str(uid), spec)
        if t is None:
            return jsonify(error="That song isn't in your downloads or rekordbox library any more."), 400
        if any(setbuilder._song_key(t) == setbuilder._song_key(x) for x in tracks_):
            continue                                    # already in the set
        last_sets[uid] = t
        tracks_.insert(setbuilder.best_spot(tracks_, t), t)
        added.append(uid)
    return jsonify(setbuilder.sequence(tracks_) | {"added": added})


@app.post("/api/sets/export")
def api_sets_export():
    data = request.get_json(silent=True) or {}
    tracks_ = [last_sets[u] for u in data.get("uids") or [] if u in last_sets]
    if not tracks_:
        return jsonify(error="Build a set first."), 400
    res = rekordbox.export_set(data.get("name") or "Cloud9 set", tracks_, SETS_DIR)
    try:
        history.record_export(data.get("history_key"), res)
    except Exception:  # noqa: BLE001
        pass
    return jsonify(res)


# ------------------------------------------------------------ song previews
PREVIEW_DIR = DATA_DIR / "previews"
PREVIEW_KEEP = 300                       # clips kept on disk (about 0.7 MB each)
preview_lock = threading.Lock()


def preview_clip(uid: str) -> tuple[Path | None, dict]:
    """A 30-second clip of a set track or idea, starting just before its first drop (or its loudest part)."""
    t = last_sets.get(uid)
    if not t:
        return None, {"error": "Build a set first."}
    if t.get("unclear"):
        return None, {"error": f"Not used: {filefinder.UNCLEAR}."}
    lib = lib_state["lib"]
    return clip_of(t.get("found_path") or t.get("path"),
                   getattr(lib, "cues", {}).get(uid[2:], []) if uid.startswith("r:") and lib else [])


def clip_of(path: str | None, cues: list | None = None) -> tuple[Path | None, dict]:
    """A 30-second clip of any song file, starting just before its first drop (or its loudest part)."""
    if not filefinder.usable(path) or Path(path).suffix.lower() not in analysis.AUDIO_EXTS:
        return None, {"error": "This song's file isn't on this Mac or a connected drive."}
    st = os.stat(path)
    with preview_lock:
        if not filefinder.usable(path):                       # the wait for other previews can be long
            return None, {"error": str(filefinder.InCloud())}
        info = STORE.preview(path, st.st_size, st.st_mtime)
        if not info:
            found = analysis.find_drop(path, str(VENV_BIN / "ffmpeg"), cues or [])
            STORE.put_preview(path, st.st_size, st.st_mtime, found["start"], found["kind"])
            info = {"start": found["start"], "kind": found["kind"]}
        name = hashlib.sha1(f"{path}|{st.st_size}|{st.st_mtime}|{info['start']}".encode()).hexdigest()[:20] + ".mp3"
        out = PREVIEW_DIR / name
        if not out.exists():
            PREVIEW_DIR.mkdir(parents=True, exist_ok=True)
            tmp = out.with_suffix(".tmp.mp3")
            secs = analysis.PREVIEW_SECONDS
            r = subprocess.run([str(VENV_BIN / "ffmpeg"), "-v", "error", "-y", "-protocol_whitelist", "file",
                                "-ss", str(info["start"]), "-t", str(secs), "-i", "file:" + path, "-vn", "-ac", "2", "-ar", "44100", "-b:a", "192k",
                                "-af", f"afade=t=in:d=0.5,afade=t=out:st={secs - 2}:d=2", str(tmp)],
                               capture_output=True, text=True, timeout=120)
            if r.returncode != 0 or not tmp.exists():
                return None, {"error": "Couldn't make a preview of this file."}
            os.replace(tmp, out)
            clips = sorted(PREVIEW_DIR.glob("*.mp3"), key=lambda p: p.stat().st_mtime)
            for old in clips[:-PREVIEW_KEEP]:
                old.unlink(missing_ok=True)
    return out, info


import ratetest  # noqa: E402
ratetest.init(app, data_dir=DATA_DIR, library=lambda: lib_state["lib"], downloads=download_rows,
              serato_paths=serato.all_songs, clip=clip_of, version=APP_VERSION)


@app.get("/api/preview/info")
def api_preview_info():
    """Works out where the preview starts (first time only) and returns the clip's address."""
    out, info = preview_clip(request.args.get("uid") or "")
    if out is None:
        return jsonify(info), 404
    return jsonify(info | {"url": f"/api/preview/clip/{out.name}", "seconds": analysis.PREVIEW_SECONDS})


@app.get("/api/preview/clip/<name>")
def api_preview_clip(name: str):
    if not re.fullmatch(r"[0-9a-f]{20}\.mp3", name):
        return jsonify(error="Not found"), 404
    return send_from_directory(PREVIEW_DIR, name, mimetype="audio/mpeg", conditional=True)


@app.post("/api/serato/crate")
def api_serato_crate():
    """A Serato DJ crate (under "Cloud9Music") from downloads {paths, name} or from the built set {uids, name}."""
    data = request.get_json(silent=True) or {}
    name = str(data.get("name") or "").strip()[:120]
    if data.get("uids"):
        songs = [dict(last_sets[u], path=last_sets[u].get("found_path") or last_sets[u].get("path"))
                 for u in data["uids"] if u in last_sets]
    else:
        songs = [(STORE.get(p) or {}) | {"path": p} for p in data.get("paths") or []
                 if isinstance(p, str) and Path(p).suffix.lower() in analysis.AUDIO_EXTS]
    if not songs:
        return jsonify(error="No songs to send."), 400
    try:
        return jsonify(serato.send_crate(name, songs, DATA_DIR))
    except serato.SendError as e:
        return jsonify(error=str(e)), 409


@app.post("/api/serato/undo")
def api_serato_undo():
    try:
        return jsonify(serato.undo(DATA_DIR))
    except serato.SendError as e:
        return jsonify(error=str(e)), 409


@app.post("/api/music/export-group")
def api_music_export_group():
    """Export a group of downloads (one genre / key / BPM range) as a rekordbox playlist."""
    data = request.get_json(silent=True) or {}
    rows = [STORE.get(p) for p in data.get("paths") or []]
    rows = [r for r in rows if r]
    if not rows:
        return jsonify(error="None of those songs are in your downloads any more."), 400
    return jsonify(rekordbox.export_set(data.get("name") or "Cloud9 downloads", rows, SETS_DIR))


def start_background(port: int = PORT) -> None:
    """Things to do once at startup (also called by the desktop app)."""
    threading.Thread(target=library_watcher, daemon=True).start()
    downloader.start()
    browser = load_settings().get("browser")
    if browser:
        threading.Thread(target=load_browser_signin, args=(browser,), daemon=True).start()
    # Downloads still without a usable genre get one (or suggestions), quietly, after startup.
    threading.Timer(30, GENRES.backfill_all).start()


if __name__ == "__main__":
    start_background()
    print(f"Cloud9Music → http://127.0.0.1:{PORT}   (saving to {DOWNLOAD_DIR})")
    app.run(host="127.0.0.1", port=PORT, threaded=True)
