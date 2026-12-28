"""Cloud Catch (was "Set ID"): works out which songs are played in a DJ set (a link to it, see mediain.LINK_RE, or an audio
file), when each starts, which ones you already have (rekordbox, this Mac, connected drives), and where to
get the rest.

How:
1. A link's description and chapters are read for a posted tracklist.
2. The set is listened to in short 12 s clips: first one every 90 s through the whole set, then more clips
   between neighbours that heard different songs. Recognition takes only a few clips a minute, so clips
   are paced (about 10 minutes for the first pass of an hour-long set); if it's asked to slow down, it
   pauses and continues on its own.
3. Clips that hear the same song are merged into one tracklist entry; the song's start is estimated from
   where in the song the clip was heard. Stretches nobody recognised become "ID" entries.
4. Posted tracklist lines are matched to what was heard; lines that weren't heard are added, marked as
   "from the tracklist".
5. Each song is looked up in your rekordbox library and in the files on this Mac and connected drives.
   Missing songs get a "Where to get it" list, and can be sent to the Downloader (found on YouTube).
6. When you ask, "In this set's sound" measures each song's stretch of the set (soundmatch.py) and lists the
   tracks in your downloads and rekordbox library that sound closest, plus what each "ID" sounds closest to.
"""
from __future__ import annotations

import asyncio
import io
import json
import os
import re
import shutil
import subprocess
import threading
import time
import unicodedata
import uuid
import wave
from pathlib import Path

from flask import Blueprint, jsonify, request, send_file

import faults
import filefinder
import mediain
import soundmatch
import sources

bp = Blueprint("setid", __name__)
CTX: dict = {}
CLIP = 12.0          # seconds per recognised clip
FINAL = ("done", "error", "cancelled")
class Pacer:
    """Song recognition takes only a few clips a minute (a short burst, then about one every 15 s).
    Clips are spaced to fit; if it still says "slow down", listening pauses (20 s, then longer) and the
    pace drops a little, creeping back up after a clean run."""

    def __init__(self, per_min: float = 4.0, burst: int = 3):
        self.rate, self.max_rate, self.burst = per_min, per_min, burst
        self.tokens, self.at = float(burst), time.time()
        self.paused_until, self.strikes, self.ok_run = 0.0, 0, 0
        self.lock = threading.Lock()

    def before(self) -> None:
        while True:
            with self.lock:
                now = time.time()
                if now >= self.paused_until:
                    self.tokens = min(self.burst, self.tokens + (now - max(self.at, self.paused_until)) * self.rate / 60)
                    self.at = now
                    if self.tokens >= 1:
                        self.tokens -= 1
                        return
                    wait = (1 - self.tokens) * 60 / self.rate
                else:
                    wait = self.paused_until - now
            time.sleep(min(wait, 1.0))

    def ok(self) -> None:
        with self.lock:
            self.ok_run += 1
            if self.ok_run % 30 == 0:
                self.strikes = max(0, self.strikes - 1)
                self.rate = min(self.max_rate, self.rate * 1.1)

    def limited(self) -> float:
        """Seconds until listening resumes."""
        with self.lock:
            now = time.time()
            if now < self.paused_until:
                return self.paused_until - now
            self.strikes += 1
            self.ok_run = 0
            pause = min(20 * 2 ** (self.strikes - 1), 300)
            self.paused_until, self.tokens, self.at = now + pause, 0.0, now + pause
            self.rate = max(1.5, self.rate * 0.8)
            return pause

    def state(self) -> dict | None:
        left = self.paused_until - time.time()
        return {"state": "paused", "seconds": round(left)} if left > 0 else None


GATE = Pacer()


def init(app, *, data_dir: Path, download_dir: Path, new_ydl, base_opts, file_index, library,
         find_on_youtube, queue_download, sound_library=None, sound_pool=None, ffmpeg: str = "ffmpeg", clip=None) -> None:
    """`find_on_youtube(info)` → (match, candidate) like the Downloader's; `queue_download(url)` → job id.
    `sound_pool()` → [{path, name, where}]: the files "In this set's sound" picks from (downloads, rekordbox).
    `clip(path)` → (30-second preview file or None, info), as in app.py."""
    CTX.update(data_dir=data_dir, sets_dir=download_dir / "Sets", file=data_dir / "setid.json",
               audio_dir=data_dir / "setid-audio", new_ydl=new_ydl, base_opts=base_opts, index=file_index,
               library=library, find_on_youtube=find_on_youtube, queue_download=queue_download,
               sound_library=sound_library, sound_pool=sound_pool, ffmpeg=ffmpeg, clip=clip,
               lock=threading.Lock(), jobs={}, sem=threading.Semaphore(1))
    _load()
    app.register_blueprint(bp)


# ------------------------------------------------------------------ storage
_SAVE_LOCK = threading.Lock()


def _save() -> None:
    """Saved from several threads (the set being listened to, Cancel, Remove, lookups). One at a time: two saves at
    once shared setid.tmp, and the second found it already moved into place (FileNotFoundError)."""
    with _SAVE_LOCK:
        with CTX["lock"]:
            data = json.dumps(list(CTX["jobs"].values()))
        tmp = CTX["file"].with_suffix(".tmp")
        tmp.write_text(data)
        tmp.replace(CTX["file"])


def _load() -> None:
    try:
        data = json.loads(CTX["file"].read_text())
    except (OSError, ValueError):
        data = []
    for j in data:
        CTX["jobs"][j["id"]] = j
        for e in j.get("entries") or []:     # a YouTube lookup cut short by quitting: offer it again
            if (e.get("download") or {}).get("status") in ("waiting", "searching"):
                e.pop("download")
        if (j.get("sound") or {}).get("status") == "working":     # the app closed while it was measuring
            j["sound"] = {"status": "error", "error": "Stopped when the app closed. Run it again."}
        if j.get("status") not in FINAL:
            j.update(status="queued", stage=None)
            threading.Thread(target=_run, args=(j["id"],), daemon=True).start()


def _set(j: dict, **kw) -> None:
    with CTX["lock"]:
        j.update(kw)


def _cancelled(j: dict) -> bool:
    return j.get("status") == "cancelled"


# ------------------------------------------------------------------ text matching
VERSION_WORDS = re.compile(r"\s*[\(\[]([^)\]]*)[\)\]]")
FILLER = {"original", "mix", "feat", "ft", "featuring", "the", "a", "and", "x", "vs", "extended", "radio", "edit",
          "official", "audio", "video", "remastered", "remaster", "version", "clean", "dirty", "explicit"}


NUMBERS = {"one": "1", "two": "2", "three": "3", "four": "4", "five": "5", "six": "6", "seven": "7", "eight": "8",
           "nine": "9", "ten": "10", "i": "1", "ii": "2", "iii": "3", "iv": "4"}


def norm(s: str) -> str:
    s = unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode().lower().replace("&", " and ")
    words = re.sub(r"[^a-z0-9]+", " ", s).split()
    return " ".join(NUMBERS.get(w, w) if w != "i" or len(words) > 1 else w for w in words)


def core_words(title: str) -> set[str]:
    """Title words without the (Remix / Edit) part and filler words."""
    return {w for w in norm(VERSION_WORDS.sub(" ", title or "")).split() if w not in FILLER} \
        or set(norm(title).split())


def version_words(title: str) -> set[str]:
    """Words of the (... Remix) part that make it a different version: the remixer and remix/edit/dub/vip."""
    inside = " ".join(VERSION_WORDS.findall(title or ""))
    w = set(norm(inside).split()) - FILLER
    return w if w & {"remix", "rmx", "dub", "vip", "bootleg", "rework", "flip", "refix", "edit", "mashup", "remake"} else set()


def artist_words(artist: str) -> set[str]:
    return {w for w in norm(artist).split() if w not in FILLER and len(w) > 1}


def same_song(a_title: str, a_artist: str, b_title: str, b_artist: str) -> float:
    """0 (different) … 1 (same song and version)."""
    ca, cb = core_words(a_title), core_words(b_title)
    if not ca or not cb:
        return 0.0
    overlap = len(ca & cb) / max(len(ca), len(cb))
    aa, ab = artist_words(a_artist), artist_words(b_artist) | set(norm(b_title).split())
    if aa and not (aa & ab):
        return 0.0
    if overlap < 0.75:
        # "Can You Touch Me" (a mashup) vs "Touch Me": one title inside the other, same artist
        return 0.62 if (ca <= cb or cb <= ca) and aa and (aa & ab) else 0.0
    va, vb = version_words(a_title), version_words(b_title)
    return overlap if va == vb or (va and va <= set(norm(b_title).split())) else overlap * 0.7


# ------------------------------------------------------------------ posted tracklists
TS = r"\[?((?:\d{1,2}:)?\d{1,2}:\d{2})\]?"
LINE_TS = re.compile(rf"^\s*(?:\d{{1,3}}[.)]\s*)?{TS}\s*[-–—.:)|]*\s*(.+?)\s*$")
LINE_NUM = re.compile(r"^\s*\d{1,3}\s*[.)]\s*(.+?)\s*$")
SEPS = (" - ", " – ", " — ", " -- ")


def _secs(ts: str) -> int:
    n = [int(x) for x in ts.split(":")]
    return n[0] * 3600 + n[1] * 60 + n[2] if len(n) == 3 else n[0] * 60 + n[1]


def _split(text: str) -> tuple[str, str] | None:
    text = re.sub(r"\s*\[[^\]]*\]\s*$", "", text).strip()        # "[Label]" at the end
    for sep in SEPS:
        if sep in text:
            a, t = text.split(sep, 1)
            if a.strip() and t.strip():
                return a.strip(), t.strip()
    return None


def tracklist_from(info: dict) -> list[dict]:
    """[{time, artist, title}] from the link's chapters or description (empty if there's none)."""
    out = []
    for c in info.get("chapters") or []:
        at = _split(c.get("title") or "")
        if at:
            out.append({"time": int(c.get("start_time") or 0), "artist": at[0], "title": at[1]})
    if len(out) >= 3:
        return out
    out = []
    for line in (info.get("description") or "").splitlines():
        m = LINE_TS.match(line)
        if m:
            at = _split(m.group(2))
            if at:
                out.append({"time": _secs(m.group(1)), "artist": at[0], "title": at[1]})
            continue
        m = LINE_NUM.match(line)
        if m:
            at = _split(m.group(1))
            if at:
                out.append({"time": None, "artist": at[0], "title": at[1]})
    return out if len(out) >= 3 else []


# ------------------------------------------------------------------ recognition
def _clip_wav(path: str, start: float) -> bytes:
    filefinder.must_be_here(path)
    raw = subprocess.run([mediain.CTX["ffmpeg"], "-v", "error", "-nostdin", "-protocol_whitelist", "file",
                          "-ss", f"{start:.2f}", "-i", "file:" + path, "-t", str(CLIP), "-vn", "-f", "s16le", "-ac", "1", "-ar", "16000", "-"],
                         capture_output=True).stdout
    b = io.BytesIO()
    with wave.open(b, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(raw)
    return b.getvalue() if len(raw) > 16000 * 2 * 4 else b""


def _parse_match(r: dict) -> dict | None:
    t = r.get("track") or {}
    if not t.get("title"):
        return None
    meta = {}
    for s in t.get("sections") or []:
        for m in s.get("metadata") or []:
            meta[m.get("title")] = m.get("text")
    links = {"shazam": t.get("url")}
    for a in ((t.get("hub") or {}).get("options") or []) + [(t.get("hub") or {})]:
        for act in a.get("actions") or []:
            uri = act.get("uri") or ""
            if uri.startswith("https://music.apple.com") or "itunes.apple.com" in uri:
                links["apple"] = uri.split("?")[0]
    for p in (t.get("hub") or {}).get("providers") or []:
        for act in p.get("actions") or []:
            if (p.get("type") or "").upper() == "SPOTIFY" and act.get("uri"):
                links["spotify_search"] = act["uri"]
    m0 = (r.get("matches") or [{}])[0]
    return {"key": str(t.get("key")), "title": t.get("title"), "artist": t.get("subtitle") or "",
            "isrc": t.get("isrc"), "cover": (t.get("images") or {}).get("coverart"),
            "genre": (t.get("genres") or {}).get("primary"), "label": meta.get("Label"), "album": meta.get("Album"),
            "year": meta.get("Released"), "links": {k: v for k, v in links.items() if v},
            "offset": m0.get("offset"), "skew": m0.get("timeskew")}


FIRST_STEP = 90.0     # first pass: one clip every 90 s, so every song of a usual length is heard once or twice
FINEST = 22.0         # refining stops when samples are this close


async def _recognise(j: dict, path: str, duration: float) -> None:
    """First a clip every 90 s through the whole set, so a full tracklist appears quickly. Then, where two
    neighbouring clips heard different songs (or nothing), a clip halfway between them, again and again until
    clips are ~22 s apart there: that sharpens each song's start and catches short ones.

    If recognition says "slow down" (or stops answering), listening pauses and picks up where it left off.
    With no internet it keeps trying at its usual pace."""
    from aiohttp_retry import ExponentialRetry
    from shazamio import Shazam
    from shazamio.client import HTTPClient
    client = HTTPClient(retry_options=ExponentialRetry(attempts=1, statuses=set()))   # we pace and retry ourselves
    shazam = Shazam(http_client=client)
    wins = {w["start"]: w for w in j.get("windows") or []}
    first = list(_frange(min(20.0, duration / 3), max(duration - 8, 1), FIRST_STEP))
    j["plan"] = len(first)
    state = {"hard": 0}

    async def listen(start: float, label: str) -> None:
        res = None
        while not _cancelled(j):
            await asyncio.to_thread(GATE.before)
            _set(j, stage=label)
            data = await asyncio.to_thread(_clip_wav, path, start)
            if not data:
                break
            try:
                r = await asyncio.wait_for(shazam.recognize(data), 25)
                GATE.ok()
                res, state["hard"] = _parse_match(r), 0
                break
            except Exception as e:  # noqa: BLE001
                from downloader import friendly_error
                if friendly_error(str(e), site=False).startswith("No internet"):     # not a limit: no pause, no giving up
                    _set(j, stage="No internet connection. Listening continues on its own once it's back.")
                    continue
                pause = GATE.limited()
                state["hard"] += 1
                if state["hard"] >= 25:
                    raise RuntimeError("Song recognition isn't answering. Try again later; what was recognized "
                                       "so far is kept.") from e
                _set(j, stage=f"Recognition asked to slow down. Listening continues in {max(1, round(pause))} s, on its own.")
        if _cancelled(j):
            return
        with CTX["lock"]:
            w = {"start": round(start, 1), "m": res}
            wins[w["start"]] = w
            j.setdefault("windows", []).append(w)
            j["progress"] = round(min(0.99, len(j["windows"]) / max(j["plan"], 1)), 3)
            j["entries"] = build_entries(j)
        if len(j["windows"]) % 8 == 0:
            _save()

    def key(t: float):
        m = wins[t]["m"]
        return m["key"] if m else None

    try:
        todo = [t for t in first if round(t, 1) not in wins]
        for n, t in enumerate(todo):
            if _cancelled(j):
                return
            await listen(t, f"First listen-through: {len(first) - len(todo) + n + 1} of {len(first)} clips")
        for rnd in range(1, 4):
            pts = sorted(wins)
            mids = [round((a + b) / 2, 1) for a, b in zip(pts, pts[1:])
                    if b - a > FINEST * 1.5 and (key(a) != key(b) or key(a) is None)]
            mids = [m for m in mids if m not in wins]
            if not mids:
                break
            with CTX["lock"]:
                j["plan"] = len(j["windows"]) + len(mids) + (len(mids) if rnd < 3 else 0)
            for n, t in enumerate(mids):
                if _cancelled(j):
                    return
                await listen(t, f"Filling in between songs: {n + 1} of {len(mids)}")
    finally:
        try:
            await client.close()
        except Exception:  # noqa: BLE001
            pass


def _frange(a: float, b: float, step: float):
    x = a
    while x < b:
        yield round(x, 1)
        x += step


def build_entries(j: dict) -> list[dict]:
    """Merge the clips into a tracklist (keeps per-song extras like 'have' and 'sources' from before)."""
    wins = sorted(j.get("windows") or [], key=lambda w: w["start"])
    old = {(e.get("key") or e.get("tl_key"), e.get("occ", 0)): e for e in j.get("entries") or []}
    segs: list[dict] = []
    for w in wins:
        m = w["m"]
        if not m:
            continue
        cur = segs[-1] if segs else None
        if cur and cur["key"] == m["key"]:
            cur["last"] = w["start"]
            cur["hits"] += 1
            if m.get("offset") is not None:
                cur["starts"].append(w["start"] - float(m["offset"]))
            continue
        # A blip between two clips of the same song (A, B, A) doesn't split it.
        if len(segs) >= 2 and segs[-2]["key"] == m["key"] and cur["hits"] == 1 and w["start"] - segs[-2]["last"] <= 75:
            segs.pop()
            cur = segs[-1]
            cur["last"] = w["start"]
            cur["hits"] += 1
            cur["blips"] = cur.get("blips", 0) + 1
            continue
        segs.append({"key": m["key"], "m": m, "first": w["start"], "last": w["start"], "hits": 1,
                     "starts": [w["start"] - float(m["offset"])] if m.get("offset") is not None else []})
    step = 30.0
    # A song heard in just one clip right next to a song heard in several is usually the blend between
    # two songs being mistaken for a third: leave it out. One clip on its own (gaps around it) stays, marked.
    keep = []
    for i, s in enumerate(segs):
        if s["hits"] == 1:
            nb = [x for x in (segs[i - 1] if i else None, segs[i + 1] if i + 1 < len(segs) else None) if x]
            if any(x["hits"] >= 2 and min(abs(x["first"] - s["last"]), abs(s["first"] - x["last"])) <= step * 1.5 for x in nb):
                continue
        keep.append(s)
    segs = keep
    entries: list[dict] = []
    seen: dict[str, int] = {}
    prev_end = 0.0
    for s in segs:
        m = s["m"]
        occ = seen.get(s["key"], 0)
        seen[s["key"]] = occ + 1
        start = s["first"]
        est = sorted(x for x in s["starts"] if s["first"] - 240 <= x <= s["first"])
        if est:
            # where the song itself started, but never earlier than shortly before it was first heard
            # (a DJ often brings a song in after its intro)
            start = max(est[len(est) // 2], s["first"] - step if entries else 0, prev_end - 30, 0)
        if entries and s["first"] - prev_end > 3 * step:             # a long stretch nothing recognised
            entries.append({"id_gap": True, "time": prev_end + step / 2, "end": s["first"],
                            "title": "ID", "artist": "Not recognized", "key": f"gap{int(prev_end)}"})
        e = old.get((s["key"], occ), {}) | {
            "key": s["key"], "occ": occ, "time": round(start), "heard": [s["first"], s["last"] + CLIP],
            "title": m["title"], "artist": m["artist"], "isrc": m.get("isrc"), "cover": m.get("cover"),
            "genre": m.get("genre"), "label": m.get("label"), "album": m.get("album"), "year": m.get("year"),
            "links": m.get("links") or {}, "hits": s["hits"],
            "confidence": "high" if s["hits"] >= 2 else "check"}
        entries.append(e)
        prev_end = s["last"] + CLIP
    _merge_tracklist(j, entries, old)
    return entries


def _merge_tracklist(j: dict, entries: list[dict], old: dict) -> None:
    tl = j.get("tracklist") or []
    if not tl:
        entries.sort(key=lambda e: e.get("time") or 0)
        return
    matched: dict[int, dict] = {}
    for e in entries:
        if e.get("id_gap"):
            continue
        best, score = None, 0.0
        for i, t in enumerate(tl):
            if i in matched:
                continue
            sc = max(same_song(t["title"], t["artist"], e["title"], e["artist"]),
                     same_song(e["title"], e["artist"], t["title"], t["artist"]))
            if sc > score:
                best, score = i, sc
        if best is not None and score >= 0.6:
            matched[best] = e
            e["in_tracklist"] = True
    if j.get("listened"):                      # posted-only lines are added once listening is finished
        for i, t in enumerate(tl):
            if i in matched:
                continue
            k = f"tl{i}"
            e = old.get((k, 0), {}) | {"tl_key": k, "key": None, "occ": 0, "time": t["time"], "title": t["title"],
                                       "artist": t["artist"], "confidence": "tracklist", "from_tracklist": True,
                                       "links": {}, "hits": 0}
            if e["time"] is None:
                # no time posted: it sits between the posted songs around it that were heard
                before = [matched[x]["time"] for x in matched if x < i and matched[x].get("time") is not None]
                after = [matched[x]["time"] for x in matched if x > i and matched[x].get("time") is not None]
                lo, hi = (max(before) if before else 0), (min(after) if after else (j.get("duration") or 0))
                gap = next((g for g in entries if g.get("id_gap") and lo <= g["time"] <= hi), None)
                if gap:                                   # an "ID" stretch there: that's probably this song
                    e["time"] = gap["time"]
                    entries.remove(gap)
                else:
                    e["sort"] = lo + 0.5
            entries.append(e)
    # An "ID" stretch a timed posted line falls into isn't unknown any more
    for g in [g for g in entries if g.get("id_gap")]:
        if any(e.get("from_tracklist") and e.get("time") is not None and g["time"] - 30 <= e["time"] <= g["end"]
               for e in entries):
            entries.remove(g)
    entries.sort(key=lambda e: e["time"] if e.get("time") is not None else e.get("sort", 1e9))


# ------------------------------------------------------------------ what you already have
class HaveIndex:
    def __init__(self):
        lib, _ = CTX["library"]()
        self.lib = [(core_words(t.get("title") or ""), artist_words(t.get("artist") or ""), t)
                    for t in (getattr(lib, "tracks", None) or [])]
        idx = CTX["index"]
        if not idx.built_at or idx.stale():
            idx.build()
        # stems made by the Stems tab aren't the song itself
        stem = re.compile(r"\((vocals|drums|bass|melody|instrumental)\)$", re.I)
        self.files = [(set(norm(Path(n).stem).split()), ps) for n, ps in list(idx.by_name.items())
                      if not stem.search(Path(n).stem)]

    def find(self, title: str, artist: str) -> list[dict]:
        want, aw, vw = core_words(title), artist_words(artist), version_words(title)
        out, seen = [], set()
        for cw, a, t in self.lib:
            if want and want <= cw | set(norm(t.get("title") or "").split()) and (not aw or aw & (a | cw)):
                tw = set(norm(t.get("title") or "").split())
                p = t.get("found_path") or t.get("path") or ""
                on = filefinder.usable(p)
                if p in seen:
                    continue
                seen.add(p)
                out.append({"where": "rekordbox", "rekordbox": True, "path": p if on else None, "on_disk": on,
                            "name": f"{t.get('artist') or ''} - {t.get('title') or ''}".strip(" -"),
                            "drive": mediain.where_label(p) if on else None,
                            "other_version": bool(vw and not vw <= tw) or bool(version_words(t.get("title") or "")
                                                                                and not vw)})
        for words, paths in self.files:
            if want and want <= words and (not aw or aw & words):
                for p in paths:
                    if p in seen or not mediain.is_audio(p):
                        continue
                    seen.add(p)
                    on = filefinder.usable(p)
                    out.append({"where": mediain.where_label(p), "path": p if on else None, "on_disk": on,
                                "name": Path(p).name, "drive": mediain.where_label(p) if on else None,
                                "other_version": bool(vw and not vw <= words)})
        out.sort(key=lambda h: (h["other_version"], not h.get("rekordbox"), not h["on_disk"]))
        return out[:6]


def _check_have(j: dict) -> None:
    _set(j, stage="Checking your library and drives…")
    hv = HaveIndex()
    with CTX["lock"]:
        entries = [e for e in j.get("entries") or [] if not e.get("id_gap")]
    for e in entries:
        have = hv.find(e["title"], e["artist"])
        with CTX["lock"]:
            e["have"] = have
            e["have_exact"] = any(h["on_disk"] and not h["other_version"] for h in have)


def _lookup_sources(j: dict) -> None:
    with CTX["lock"]:
        missing = [e for e in j.get("entries") or [] if not e.get("id_gap") and not e.get("have_exact")
                   and not e.get("sources")]
    for i, e in enumerate(missing):
        if _cancelled(j):
            return
        _set(j, stage=f"Finding where to get the songs you don't have ({i + 1} of {len(missing)})…")
        info = {"title": f"{e['artist']} - {e['title']}", "artist": e["artist"], "artists": [e["artist"]],
                "track": e["title"]}
        release = {"publisher_metadata": {"isrc": e["isrc"]}} if e.get("isrc") else None
        try:
            found = sources.find_sources(info, release)
        except Exception:  # noqa: BLE001 - lookups are best-effort
            found = {"sources": [], "facts": {}}
        extra = []
        if e.get("links", {}).get("apple"):
            extra.append({"label": "Apple Music / iTunes", "url": e["links"]["apple"], "kind": "verified",
                          "note": "The exact song that was recognized"})
        found["sources"] = extra + [s for s in found["sources"]
                                    if not (extra and s["label"].startswith(("Apple Music", "iTunes")))]
        with CTX["lock"]:
            e["sources"] = found


# ------------------------------------------------------------------ the job
def _run(jid: str) -> None:
    j = CTX["jobs"][jid]
    with CTX["sem"]:                       # one set at a time: they share the recognition pace
        if _cancelled(j):
            return
        try:
            _work(j)
        except Exception as e:  # noqa: BLE001
            if not _cancelled(j):
                _set(j, status="error", stage=None, error=faults.in_tab(e))
        _save()


def _work(j: dict) -> None:
    src = j["src"]
    path = src.get("path")
    if src.get("url") and not (path and os.path.isfile(path)):
        _set(j, status="working", stage="Reading the link…", progress=0)
        with CTX["new_ydl"](CTX["base_opts"]() | {"skip_download": True, "noplaylist": True, "extract_flat": "in_playlist"}) as ydl:
            info = ydl.extract_info(src["url"], download=False)
        if info.get("entries"):
            raise RuntimeError("That's a list of posts. Paste the link to one set or one video.")
        _set(j, title=info.get("title") or j["title"], artist=info.get("uploader") or "", duration=info.get("duration"),
             page_url=info.get("webpage_url") or src["url"], tracklist=tracklist_from(info),
             cover=info.get("thumbnail"))
        _set(j, stage="Downloading the set…")
        path, _ = mediain.fetch_link(src["url"], CTX["audio_dir"] / j["id"],
                                     on_progress=lambda p: _set(j, stage=f"Downloading the set… {int(p * 100)}%"),
                                     cancelled=lambda: _cancelled(j))
        src["path"] = path
        _save()
    elif not path or not os.path.isfile(path):
        raise RuntimeError("The file isn't there any more (moved, renamed, or its drive was unplugged).")
    if not j.get("duration"):
        _set(j, duration=mediain.duration_of(path))
    if not j.get("title"):
        a, t = mediain.title_from_path(path)
        _set(j, title=t, artist=a)
    dur = j.get("duration") or 0
    if dur < 20:
        raise RuntimeError("This audio is too short to be a set.")
    _set(j, status="working", stage="Listening…")
    asyncio.run(_recognise(j, path, dur))
    if _cancelled(j):
        return
    with CTX["lock"]:
        j["listened"] = True                # lets posted-only tracklist lines join
        j["entries"] = build_entries(j)
        j["status"] = "checking"
    _save()
    _check_have(j)
    _save()
    _lookup_sources(j)
    _set(j, status="done", stage=None, progress=1.0, finished=time.time())


def new_job(src: dict) -> dict:
    j = {"id": uuid.uuid4().hex[:10], "src": src, "status": "queued", "stage": None, "progress": 0.0,
         "error": None, "title": src.get("title") or "", "artist": "", "duration": None, "windows": [],
         "entries": [], "tracklist": [], "created": time.time()}
    with CTX["lock"]:
        CTX["jobs"][j["id"]] = j
    threading.Thread(target=_run, args=(j["id"],), daemon=True).start()
    return j


# ------------------------------------------------------------------ routes
def _summary(j: dict) -> dict:
    es = [e for e in j.get("entries") or [] if not e.get("id_gap")]
    return {k: j.get(k) for k in ("id", "status", "stage", "progress", "error", "title", "artist", "duration",
                                  "created", "page_url", "cover")} | {
        "source": "link" if j["src"].get("url") else "file", "songs": len(es),
        "have": sum(1 for e in es if e.get("have_exact")),
        "ids": sum(1 for e in j.get("entries") or [] if e.get("id_gap")),
        "posted": len(j.get("tracklist") or []), "sound_status": (j.get("sound") or {}).get("status")}


@bp.get("/api/setid")
def api_list():
    with CTX["lock"]:
        jobs = sorted((j for j in CTX["jobs"].values() if not j.get("hidden")), key=lambda j: -j["created"])
        return jsonify(jobs=[_summary(j) for j in jobs], limit=GATE.state())


@bp.get("/api/setid/<jid>")
def api_get(jid):
    with CTX["lock"]:
        j = CTX["jobs"].get(jid)
        if not j:
            return jsonify(error="That set isn't in the list any more. Catch it again."), 404
        return jsonify(_summary(j) | {"entries": j.get("entries") or [], "tracklist": j.get("tracklist") or [],
                                      "sound": j.get("sound")})


@bp.post("/api/setid")
def api_add():
    d = request.get_json(force=True)
    if why := mediain.refused([p for p in d.get("files") or [] if isinstance(p, str)]):
        return jsonify(error=why), 400
    added = []
    for u in d.get("urls") or []:
        u = (u or "").strip()
        if mediain.is_link(u):
            added.append(new_job({"url": u})["id"])
    for p in d.get("files") or []:
        if isinstance(p, str) and os.path.isfile(p) and mediain.is_audio(p):
            added.append(new_job({"path": p})["id"])
    if not added:
        return jsonify(error="Add a link to a set or video (YouTube, SoundCloud, Mixcloud, TikTok, Instagram, Twitch, X or Facebook), or a set's audio file."), 400
    _save()
    return jsonify(added=added)


@bp.post("/api/setid/<jid>/cancel")
def api_cancel(jid):
    j = CTX["jobs"].get(jid)
    if j and j["status"] not in FINAL:
        _set(j, status="cancelled", stage=None)
        _save()
    return jsonify(ok=True)


@bp.post("/api/setid/<jid>/retry")
def api_retry(jid):
    j = CTX["jobs"].get(jid)
    if j and j["status"] in ("error", "cancelled"):
        _set(j, status="queued", error=None, stage=None)
        threading.Thread(target=_run, args=(jid,), daemon=True).start()
    return jsonify(ok=True)


@bp.post("/api/setid/<jid>/remove")
def api_remove(jid):
    with CTX["lock"]:
        j = CTX["jobs"].get(jid)
        if not j or j["status"] not in FINAL:
            return jsonify(ok=False)
        j["hidden"] = True                     # off the list; History still has it
    shutil.rmtree(CTX["audio_dir"] / jid, ignore_errors=True)    # the downloaded set audio, not your files
    _save()
    return jsonify(ok=True)


@bp.post("/api/setid/<jid>/unhide")
def api_unhide(jid):
    with CTX["lock"]:
        j = CTX["jobs"].get(jid)
        if j:
            j["hidden"] = False
    _save()
    return jsonify(ok=True)


@bp.get("/api/setid/<jid>/audio")
def api_audio(jid):
    j = CTX["jobs"].get(jid)
    p = (j or {}).get("src", {}).get("path")
    if not p or not os.path.isfile(p):
        return jsonify(error="That file isn't there any more (moved, renamed, or its drive was unplugged)."), 404
    if not filefinder.usable(p):
        return jsonify(error=str(filefinder.InCloud())), 404
    return send_file(p, conditional=True)


@bp.post("/api/setid/<jid>/recheck")
def api_recheck(jid):
    """Look again in rekordbox and on the drives (e.g. after downloading or plugging a drive in)."""
    j = CTX["jobs"].get(jid)
    if not j or j["status"] != "done":
        return jsonify(ok=False)

    def go():
        _set(j, status="checking")
        try:
            with CTX["lock"]:
                j["entries"] = build_entries(j)
            _check_have(j)
            _lookup_sources(j)
        finally:
            _set(j, status="done", stage=None)
            _save()
    threading.Thread(target=go, daemon=True).start()
    return jsonify(ok=True)


def _download_one(j: dict, e: dict) -> None:
    info = {"title": f"{e['artist']} - {e['title']}", "artist": e["artist"], "artists": [e["artist"]],
            "track": e["title"], "duration": None}
    with CTX["lock"]:
        e["download"] = {"status": "searching"}
    try:
        match, cand = CTX["find_on_youtube"](info)
    except Exception:  # noqa: BLE001
        match, cand = None, None
    if not match:
        with CTX["lock"]:
            e["download"] = {"status": "none", "candidate": f"https://www.youtube.com/watch?v={cand['id']}" if cand else None,
                             "note": "No official upload of this exact song found on YouTube."}
        return
    url = f"https://www.youtube.com/watch?v={match['id']}"
    job = CTX["queue_download"](url)
    with CTX["lock"]:
        e["download"] = {"status": "queued", "url": url, "job": job,
                         "note": f"Sent to Downloads ({match.get('channel') or match.get('uploader') or 'YouTube'})"}


@bp.post("/api/setid/<jid>/download")
def api_download(jid):
    """Find songs you don't have on YouTube (official uploads only) and send them to the Downloader."""
    j = CTX["jobs"].get(jid)
    d = request.get_json(force=True)
    if not j:
        return jsonify(error="That set isn't in the list any more. Catch it again."), 404
    keys = set(d.get("keys") or [])
    with CTX["lock"]:
        todo = [e for e in j.get("entries") or [] if not e.get("id_gap")
                and (f"{e.get('key') or e.get('tl_key')}:{e.get('occ', 0)}" in keys)
                and (e.get("download") or {}).get("status") not in ("waiting", "searching", "queued")]
        for e in todo:                       # every one is taken at once; YouTube is then asked one by one
            e["download"] = {"status": "waiting"}

    def go():
        for e in todo:
            _download_one(j, e)
        _save()
    threading.Thread(target=go, daemon=True).start()
    return jsonify(started=len(todo))


@bp.post("/api/setid/reveal")
def api_reveal():
    """Show a song you have in Finder (only paths this tab found, nothing else)."""
    path = (request.get_json(silent=True) or {}).get("path") or ""
    with CTX["lock"]:
        known = any(h.get("path") == path for j in CTX["jobs"].values() for e in j.get("entries") or []
                    for h in e.get("have") or []) or any(
            m.get("path") == path for j in CTX["jobs"].values() for m in _sound_paths(j.get("sound")))
    if not known or not os.path.isfile(path):
        return jsonify(error="That file isn't there any more (moved, renamed, or its drive was unplugged)."), 404
    subprocess.run(["open", "-R", path])
    return jsonify(ok=True)


@bp.post("/api/setid/preview")
def api_preview():
    """30 seconds of a track "In this set's sound" found (only those, nothing else)."""
    path = (request.get_json(silent=True) or {}).get("path") or ""
    with CTX["lock"]:
        known = any(m.get("path") == path for j in CTX["jobs"].values() for m in _sound_paths(j.get("sound")))
    out, info = CTX["clip"](path) if known else (None, {"error": "That song isn't in the list any more. Search again."})
    if out is None:
        return jsonify(info), 404
    return jsonify(url=f"/api/preview/clip/{out.name}")


@bp.post("/api/setid/<jid>/playlist")
def api_playlist(jid):
    """An M3U8 playlist of the songs you have as files, in set order (opens in rekordbox, Serato, Music…)."""
    j = CTX["jobs"].get(jid)
    if not j:
        return jsonify(error="That set isn't in the list any more. Catch it again."), 404
    lines = ["#EXTM3U"]
    n = 0
    for e in j.get("entries") or []:
        h = next((h for h in e.get("have") or [] if h["on_disk"] and not h["other_version"]
                  and not re.search(r"[\x00-\x1f]", h["path"])), None)   # a file name with a line break would split it
        if h:
            label = " ".join(f"{e['artist']} - {e['title']}".split())   # titles come from the internet: one line only
            lines += [f"#EXTINF:-1,{label}", h["path"]]
            n += 1
    if not n:
        return jsonify(error="None of the songs are on this Mac or a connected drive yet."), 400
    CTX["sets_dir"].mkdir(parents=True, exist_ok=True)
    name = re.sub(r'[<>:"/\\|?*]', "_", f"Cloud Catch · {j.get('title') or 'set'}")[:140] + ".m3u8"
    dest = CTX["sets_dir"] / name
    dest.write_text("\n".join(lines) + "\n", encoding="utf-8")
    subprocess.run(["open", "-R", str(dest)])
    return jsonify(path=str(dest), tracks=n)


# ------------------------------------------------------------------ in this set's sound
SOUND_TOP = 30       # tracks listed for the whole set
SOUND_ID_TOP = 3     # suggestions for each "ID"


def _sound_paths(sound: dict | None) -> list[dict]:
    sound = sound or {}
    return (sound.get("matches") or []) + [m for ms in (sound.get("ids") or {}).values() for m in ms]


def sound_stretches(entries: list[dict]) -> list[tuple[dict, float, float]]:
    """(entry, start, end) of the set's audio to measure for each song heard, and for each "ID" stretch.
    Songs only in the posted tracklist weren't heard, so their place in the set isn't known: they're left out."""
    out = []
    for e in entries:
        if e.get("id_gap") and e.get("time") is not None and e.get("end"):
            out.append((e, float(e["time"]), float(e["end"])))
        elif e.get("heard"):
            a, b = float(e["heard"][0]), float(e["heard"][1])
            out.append((e, a, max(b, a + soundmatch.WINDOW)))
    return out


def _sound_work(j: dict) -> None:
    def stage(text, progress=None):
        with CTX["lock"]:
            j["sound"] = (j.get("sound") or {}) | {"stage": text, "progress": progress}

    path = j["src"].get("path")
    if not path or not os.path.isfile(path):
        raise RuntimeError("The set's audio isn't there any more. Remove it and catch it again.")
    with CTX["lock"]:
        entries = list(j.get("entries") or [])
    stretches = sound_stretches(entries)
    seeds, ids = [], []                     # songs heard; "ID" stretches
    for n, (e, a, b) in enumerate(stretches, 1):
        stage(f"Listening to the set's sound… {n}/{len(stretches)}", n / max(1, len(stretches)) * 0.2)
        try:
            f = soundmatch.analyze_at(path, CTX["ffmpeg"], a, b)
        except (subprocess.SubprocessError, OSError):
            f = None
        if f is None:
            continue
        (ids if e.get("id_gap") else seeds).append((e, f))
    if not seeds and not ids:
        raise RuntimeError("Couldn't measure any part of this set's audio.")

    stage("Gathering your library…", 0.2)
    have = {h["path"] for e in entries for h in e.get("have") or [] if h.get("path") and not h.get("other_version")}
    pool = {p["path"]: p for p in CTX["sound_pool"]()
            if p["path"] != path and p["path"] not in have and os.path.isfile(p["path"])}
    lib = CTX["sound_library"]
    feats = lib.measurements(list(pool), cancelled=lambda: j.get("hidden"),
                             progress=lambda n, total: stage(f"Measuring your library's sound… {n}/{total} "
                                                             "(once: saved for next time)", 0.2 + 0.8 * n / total))

    def label(r, seed_list):
        p = pool[r["path"]]
        e = seed_list[r["seed"]][0]
        best = sorted(soundmatch.DIMS, key=lambda d: -r["scores"][d])[:2]
        return {"path": r["path"], "name": p["name"], "where": p["where"], "score": r["score"],
                "scores": r["scores"], "closest": best,
                "like": None if e.get("id_gap") else f"{e.get('artist') or ''} - {e.get('title') or ''}".strip(" -"),
                "like_time": e.get("time")}

    def song(path):
        return pool[path]["name"].casefold()

    matches = [label(r, seeds) for r in soundmatch.rank([f for _, f in seeds], feats, SOUND_TOP, song)]
    id_matches = {}
    for e, f in ids:
        id_matches[e["key"]] = [label(r | {"seed": 0}, [(e, f)])
                               for r in soundmatch.rank([f], feats, SOUND_ID_TOP, song)]
    with CTX["lock"]:
        j["sound"] = {"status": "done", "matches": matches, "ids": id_matches, "searched": len(feats),
                      "measured": len(seeds) + len(ids), "finished": time.time()}


def _sound_run(j: dict) -> None:
    try:
        _sound_work(j)
    except Exception as e:  # noqa: BLE001
        said = faults.in_tab(e)
        with CTX["lock"]:
            j["sound"] = {"status": "error", "error": said}
    _save()


@bp.post("/api/setid/<jid>/sound")
def api_sound(jid):
    """Find the tracks in your library that sound like this set (runs in the background; GET the set to follow it)."""
    if CTX.get("sound_library") is None:
        return jsonify(error="Sound matching isn't set up."), 400
    with CTX["lock"]:
        j = CTX["jobs"].get(jid)
        if not j or j["status"] != "done":
            return jsonify(error="Wait until the set has been listened to."), 400
        if (j.get("sound") or {}).get("status") == "working":
            return jsonify(ok=True)
        j["sound"] = {"status": "working", "stage": "Starting…", "progress": 0}
    threading.Thread(target=_sound_run, args=(j,), daemon=True).start()
    return jsonify(ok=True)
