"""Analyzes downloaded tracks for BPM, key, energy and genre (cached in SQLite).

- BPM + key: Essentia (RhythmExtractor2013 'degara', KeyExtractor with the EDM key profile). ~1.5 s per track.
- Energy 1-10: drop loudness, how squashed/dense the drop is, tempo, kick punch, grit and brightness,
  weighted and calibrated on your own library and ratings (energy_model.py).
- Genre: the file's tag when it's meaningful, else the iTunes Store's genre for that artist + title.
Results are keyed by file path + size + modification time, so each file is analyzed once.
"""
import json
import math
import os
import functools
import re
import sqlite3
import threading
import time
import urllib.parse
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from pathlib import Path

import energy_model
import faults
import filefinder
from energy_model import VERSION as ENERGY_VERSION

AUDIO_EXTS = {".mp3", ".m4a", ".aac", ".flac", ".wav", ".aif", ".aiff", ".opus", ".ogg"}

# ------------------------------------------------------------------ keys
ALIASES = {"C#": "Db", "D#": "Eb", "F#": "Gb", "G#": "Ab", "A#": "Bb", "Cb": "B", "Fb": "E", "E#": "F", "B#": "C"}
# Camelot wheel: number for each major (B) / minor (A) key
CAMELOT_MAJOR = {"B": 1, "Gb": 2, "Db": 3, "Ab": 4, "Eb": 5, "Bb": 6, "F": 7, "C": 8, "G": 9, "D": 10, "A": 11, "E": 12}
CAMELOT_MINOR = {"Ab": 1, "Eb": 2, "Bb": 3, "F": 4, "C": 5, "G": 6, "D": 7, "A": 8, "E": 9, "B": 10, "Gb": 11, "Db": 12}


def to_camelot(key: str | None) -> str | None:
    """'Fm', 'F minor', 'F#m', '4A', '04A', 'Ebm', Open Key '9m' → Camelot code like '4A'."""
    if not key:
        return None
    k = key.strip()
    m = re.fullmatch(r"0*(\d{1,2})\s*([ABab])", k)
    if m and 1 <= int(m.group(1)) <= 12:
        return f"{int(m.group(1))}{m.group(2).upper()}"
    m = re.fullmatch(r"0*(\d{1,2})\s*([dm])", k)          # Open Key (Traktor): 1d = C = 8B, 1m = Am = 8A
    if m and 1 <= int(m.group(1)) <= 12:
        return f"{(int(m.group(1)) + 6) % 12 + 1}{'B' if m.group(2) == 'd' else 'A'}"
    m = re.fullmatch(r"([A-Ga-g])([#b♯♭]?)\s*(m|min|minor|maj|major)?", k)
    if not m:
        return None
    note = m.group(1).upper() + m.group(2).replace("♯", "#").replace("♭", "b")
    note = ALIASES.get(note, note)
    minor = (m.group(3) or "").lower() in ("m", "min", "minor")
    table = CAMELOT_MINOR if minor else CAMELOT_MAJOR
    return f"{table[note]}{'A' if minor else 'B'}" if note in table else None


def camelot_to_key(code: str | None) -> str | None:
    """'4A' → 'Fm' (the notation rekordbox reads from tags)."""
    if not code:
        return None
    n, letter = int(code[:-1]), code[-1]
    table = CAMELOT_MINOR if letter == "A" else CAMELOT_MAJOR
    note = next((k for k, v in table.items() if v == n), None)
    if letter == "A":
        note = {"Db": "C#", "Gb": "F#"}.get(note, note)   # how DJ software usually writes these minors
    return f"{note}{'m' if letter == 'A' else ''}" if note else None


def key_compat(a: str | None, b: str | None) -> float:
    """1.0 same key · 0.9 adjacent / relative (harmonic mix) · 0.5 two steps · 0.2 else · 0.5 unknown."""
    if not a or not b:
        return 0.5
    na, la, nb, lb = int(a[:-1]), a[-1], int(b[:-1]), b[-1]
    step = min((na - nb) % 12, (nb - na) % 12)
    if na == nb and la == lb:
        return 1.0
    if (step == 1 and la == lb) or (na == nb and la != lb):
        return 0.9
    if step == 2 and la == lb:
        return 0.5
    return 0.2


# ---------------------------------------------------------------- genres
JUNK_GENRES = {"music", "entertainment", "people & blogs", "other", "unknown", "none", "misc", "genre", "audio"}
FAMILIES = {
    "house": ["house", "tech house", "deep house", "progressive house", "electro house", "bass house", "afro house",
              "melodic house", "future house", "g-house", "jackin house", "funky house", "organic house", "minimal",
              "uk garage", "garage", "speed garage", "disco", "disco house", "nu disco", "indie dance", "dance"],
    "techno": ["techno", "melodic techno", "hard techno", "peak time techno", "industrial techno", "acid", "trance",
               "psytrance", "hardstyle", "hard dance"],
    "hip hop": ["hip hop", "hip-hop", "hiphop", "rap", "trap", "drill", "r&b", "rnb", "hip-hop/rap", "jersey club",
                "baltimore club", "reggaeton", "dancehall", "afrobeats", "amapiano", "latin"],
    "bass": ["dubstep", "riddim", "drum & bass", "drum and bass", "dnb", "jungle", "bass", "breaks", "breakbeat",
             "future bass", "edm", "electronic", "big room", "moombahton", "electro"],
    "pop": ["pop", "dance pop", "top 40", "rock", "alternative", "indie", "country", "soul", "funk", "throwback"],
}
SYNONYMS = {"hip-hop": "hip hop", "hiphop": "hip hop", "rnb": "r&b", "dnb": "drum & bass", "drum and bass": "drum & bass",
            "hip-hop/rap": "hip hop", "electronica": "electronic", "dance/electronic": "dance",
            "nu-disco": "nu disco", "nudisco": "nu disco", "nu disco / disco": "nu disco", "nu disco/disco": "nu disco",
            "disco-house": "disco house"}


def norm_genre(g: str | None) -> str | None:
    """'House, HipHop, Dance' → 'house'; 'Hip-Hop/Rap' → 'hip hop'; junk like 'Music' → None."""
    if not g:
        return None
    s = SYNONYMS.get(g.strip().lower(), g.strip().lower())
    s = re.sub(r"\s+", " ", re.split(r"\s*[,;|]\s*", s)[0]).strip()
    s = SYNONYMS.get(s, s)
    return None if not s or s in JUNK_GENRES else s


@functools.lru_cache(maxsize=4096)
def genre_family(g: str | None) -> str | None:
    g = norm_genre(g)
    if not g:
        return None
    for fam, members in FAMILIES.items():
        if g in members or g == fam:
            return fam
    # Compound genres: the last word decides ('minimal techno' is techno), else the longest match.
    hits = [(g.endswith(m), len(m), fam) for fam, members in FAMILIES.items() for m in members if m in g]
    return max(hits)[2] if hits else None


@functools.lru_cache(maxsize=4096)
def genre_families(g: str) -> frozenset:
    """Every family a genre names: 'Melodic House & Techno' is both house and techno."""
    return frozenset(fam for fam, members in FAMILIES.items()
                     if any(re.search(rf"\b{re.escape(m)}\b", g) for m in members + [fam]))


UMBRELLA_GENRES = {"dance", "electronic", "edm", "dance & edm", "club", "electronica"}
ELECTRONIC = frozenset({"house", "techno", "bass"})
_GENERIC_WORDS = {"house", "music", "&", "and", "/", "-", "mix", "edm", "dance", "electronic"}


@functools.lru_cache(maxsize=65536)
def genre_sim(a: str | None, b: str | None) -> float:
    """1 same · 0.85 one is a style of the other ('Techno' / 'Minimal Techno') · 0.75 share a style word
    ('Melodic Techno' / 'Melodic House & Techno') · 0.6 a catch-all like 'Dance' with an electronic style ·
    0.65 same family for hip hop / Latin / pop · 0.5 same family but a different dance-music style
    ('Tech House' / 'Melodic House & Techno') · 0.3 unknown · 0."""
    a, b = norm_genre(a), norm_genre(b)
    if not a or not b:
        return 0.3
    if a == b:
        return 1.0
    if re.search(rf"\b{re.escape(a)}\b", b) or re.search(rf"\b{re.escape(b)}\b", a):
        return 0.85
    wa = set(re.split(r"[\s/&,-]+", a)) - _GENERIC_WORDS
    wb = set(re.split(r"[\s/&,-]+", b)) - _GENERIC_WORDS
    if wa & wb:
        return 0.75
    fa, fb = genre_families(a), genre_families(b)
    if a in UMBRELLA_GENRES or b in UMBRELLA_GENRES:
        # 'Dance' fits any electronic style loosely, but isn't a match when you ask for a specific one
        other = fb if a in UMBRELLA_GENRES else fa
        return 0.6 if other & ELECTRONIC or not other else 0.3
    shared = fa & fb
    if not shared:
        return 0.0
    # Hip hop / Latin / pop styles mix freely; house and techno styles are what a DJ picks a set by.
    return 0.65 if shared - ELECTRONIC else 0.5


def display_genre(g: str | None) -> str | None:
    g = norm_genre(g)
    if not g:
        return None
    special = {"r&b": "R&B", "edm": "EDM", "uk garage": "UK Garage", "g-house": "G-House"}
    return special.get(g, " ".join(w.capitalize() for w in g.split(" ")))


# -------------------------------------------------------------- database
class Store:
    def __init__(self, path: Path):
        self.path = path
        self.lock = threading.Lock()
        with self._db() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS tracks (
                path TEXT PRIMARY KEY, size INTEGER, mtime REAL, title TEXT, artist TEXT,
                genre TEXT, genre_source TEXT, bpm REAL, key TEXT, camelot TEXT, energy REAL,
                duration REAL, analyzed_at REAL, error TEXT)""")
            # energy_v: which energy formula made the score (older rows: none).
            # explicit…lyrics_note: the explicit-lyric check (lyrics.py), filled in after a download.
            for col in ("energy_v INTEGER", "explicit INTEGER", "explicit_hits TEXT", "lyrics_v INTEGER",
                        "lyrics_note TEXT"):
                try:
                    db.execute(f"ALTER TABLE tracks ADD COLUMN {col}")
                except sqlite3.OperationalError:
                    pass
            db.execute("""CREATE TABLE IF NOT EXISTS previews (
                path TEXT PRIMARY KEY, size INTEGER, mtime REAL, start REAL, kind TEXT)""")

    def preview(self, path: str, size: int, mtime: float) -> dict | None:
        """Where this file's preview starts, if it was worked out before (and the file hasn't changed)."""
        with self._db() as db:
            r = db.execute("SELECT start, kind FROM previews WHERE path=? AND size=? AND abs(mtime-?)<=1",
                           (path, size, mtime)).fetchone()
            return dict(r) if r else None

    def put_preview(self, path: str, size: int, mtime: float, start: float, kind: str) -> None:
        with self.lock, self._db() as db:
            db.execute("INSERT OR REPLACE INTO previews VALUES (?,?,?,?,?)", (path, size, mtime, start, kind))

    def _db(self):
        db = sqlite3.connect(self.path, timeout=30)
        db.row_factory = sqlite3.Row
        return db

    def get(self, path: str) -> dict | None:
        with self._db() as db:
            r = db.execute("SELECT * FROM tracks WHERE path=?", (path,)).fetchone()
        if not r:
            return None
        row = dict(r)
        row["energy"] = energy_model.calibrated(row.get("energy"), row.get("genre"))   # raw v3 kept in the db
        return row

    def put(self, row: dict) -> None:
        cols = ["path", "size", "mtime", "title", "artist", "genre", "genre_source", "bpm", "key", "camelot",
                "energy", "energy_v", "duration", "analyzed_at", "error"]
        with self.lock, self._db() as db:
            db.execute(f"INSERT OR REPLACE INTO tracks ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})",
                       [row.get(c) for c in cols])

    def update(self, path: str, **fields) -> None:
        with self.lock, self._db() as db:
            sets = ",".join(f"{k}=?" for k in fields)
            db.execute(f"UPDATE tracks SET {sets} WHERE path=?", [*fields.values(), path])

    def move_folder(self, old: str, new: str) -> int:
        """A folder was renamed: keep its tracks' analysis by updating their saved paths."""
        prefix = old.rstrip(os.sep) + os.sep
        with self.lock, self._db() as db:
            cur = db.execute("UPDATE OR REPLACE tracks SET path = ? || substr(path, ?) WHERE substr(path, 1, ?) = ?",
                             (new.rstrip(os.sep) + os.sep, len(prefix) + 1, len(prefix), prefix))
            return cur.rowcount


# -------------------------------------------------------------- analysis
def _load(path: str):
    import essentia
    import essentia.standard as es
    essentia.log.infoActive = False
    essentia.log.warningActive = False
    filefinder.must_be_here(path)
    return es.MonoLoader(filename=path, sampleRate=44100)()


def analyze_audio(path: str) -> dict:
    """BPM, key, energy, duration via Essentia."""
    import essentia.standard as es
    audio = _load(path)
    duration = len(audio) / 44100.0
    bpm, _beats, _conf, _, _ = es.RhythmExtractor2013(method="degara")(audio)  # 5x faster, same BPM on dance music
    key, scale, _strength = es.KeyExtractor(profileType="edma")(audio)
    # Common half-time detections for dance music
    if bpm < 70:
        bpm *= 2
    key_name = f"{key}{'m' if scale == 'minor' else ''}"
    return {"bpm": round(float(bpm), 1), "key": key_name, "camelot": to_camelot(key_name),
            "energy": energy_of(audio, float(bpm)), "energy_v": ENERGY_VERSION, "duration": round(duration, 1)}


def refresh_energy(path: str, bpm: float | None) -> float | None:
    """Energy only, with the newest formula, for a track analyzed by an older one (keeps its BPM and key)."""
    audio = _load(path)
    if not bpm:
        import essentia.standard as es
        bpm = float(es.RhythmExtractor2013(method="degara")(audio)[0])
        bpm = bpm * 2 if bpm < 70 else bpm
    return energy_of(audio, bpm)


# -------------------------------------------------------------- energy
def energy_features(audio, bpm: float | None = None) -> dict | None:
    """What the energy formula listens to, measured in the track's main section (its loudest, fullest
    seconds: the drops). None for clips under 10 seconds."""
    import numpy as np
    import essentia.standard as es
    audio = audio[: 44100 * 15 * 60]                  # long DJ mixes: the first 15 minutes
    if len(audio) < 44100 * 10:
        return None
    sr, n, hop = 22050, 2048, 1024
    y = es.Resample(inputSampleRate=44100, outputSampleRate=sr)(audio).astype(np.float32)
    nfr = 1 + (len(y) - n) // hop
    idx = np.arange(n)[None, :] + hop * np.arange(nfr)[:, None]
    mag = np.abs(np.fft.rfft(y[idx] * np.hanning(n).astype(np.float32), axis=1)).astype(np.float32)
    del idx
    pw = mag ** 2
    freqs = np.fft.rfftfreq(n, 1 / sr)
    band = lambda lo, hi: (freqs >= lo) & (freqs < hi)  # noqa: E731
    fps = sr / hop
    sel = band(40, 11000)
    tot = pw[:, sel].sum(1) + 1e-12
    sub = pw[:, band(30, 60)].sum(1)
    bass = pw[:, band(40, 150)].sum(1)
    db = 10 * np.log10(tot)

    # per-second loudness; the main section is the seconds within 3 dB of the loudest tenth
    per = int(round(fps))
    ns = len(db) // per
    sec = 10 * np.log10(tot[: ns * per].reshape(ns, per).mean(1) + 1e-12)
    p90 = float(np.percentile(sec, 90))
    main = np.repeat(sec >= p90 - 3, per)
    main = np.concatenate([main, np.zeros(len(db) - len(main), bool)])
    if main.sum() < per * 8:
        main = db >= np.percentile(db, 70)

    pm = pw[main][:, sel]
    cent = (pm * freqs[sel]).sum(1) / (pm.sum(1) + 1e-12)
    m_sel = mag[main][:, sel]
    flat = np.exp(np.log(m_sel + 1e-6).mean(1)) / (m_sel.mean(1) + 1e-9)
    lb = np.log1p(100 * bass)
    low_flux = np.maximum(0, np.diff(lb, prepend=lb[0]))
    ym = y[: len(main) * hop][np.repeat(main, hop)[: len(y)]] if main.any() else y
    crest = 20 * np.log10((np.percentile(np.abs(ym), 99.9) + 1e-9) / (np.sqrt((ym ** 2).mean()) + 1e-9))
    return {"loud_main": p90,                                   # how loud the drops are
            "crest_db": float(crest),                           # peaky (spacious) vs squashed wall of sound
            "centroid": float(np.median(cent)),                 # brightness
            "low_flux": float(low_flux[main].mean()),           # kick / bass punch against silence
            "flatness": float(np.median(flat)),                 # noise, distortion, grit
            "sub_ratio": float(sub[main].sum() / tot[main].sum()),
            "bpm": bpm}


def _bpm_eff(b: float | None) -> float:
    if not b:
        return 124.0
    while b < 85:
        b *= 2
    while b > 180:
        b /= 2
    return min(150.0, max(85.0, b))


def energy_score(f: dict) -> float:
    """1-10 from energy_features(): a weighted sum, turned into your library's percentile, on a bell curve."""
    import energy_model as em
    from statistics import NormalDist
    vals = dict(f, bpm=min(_bpm_eff(f.get("bpm")), em.BPM_CAP), log_centroid=math.log(max(f["centroid"], 1.0)))
    raw = em.INTERCEPT + sum(w * max(-3.0, min(3.0, (vals[name] - m) / (q + 1e-9)))
                             for name, m, q, w in zip(em.FEATURES, em.MEDIAN, em.SPREAD, em.WEIGHTS))
    qs = em.QUANTILES
    if raw <= qs[0]:
        p = 0.0
    elif raw >= qs[-1]:
        p = 1.0
    else:
        i = max(k for k in range(len(qs) - 1) if qs[k] <= raw)
        p = (i + (raw - qs[i]) / (qs[i + 1] - qs[i] + 1e-12)) / 100
    e = em.CENTER + em.WIDTH * NormalDist().inv_cdf(min(max(p, 0.001), 0.999))
    return round(max(1.0, min(10.0, e)), 1)


def energy_of(audio, bpm: float | None) -> float | None:
    f = energy_features(audio, bpm)
    return energy_score(f) if f else None


def read_tags(path: str) -> dict:
    import mutagen
    out = {"title": None, "artist": None, "genre": None, "duration": None}
    try:
        filefinder.must_be_here(path)
        m = mutagen.File(path, easy=True)
        if m is not None:
            g = lambda k: (m.get(k) or [None])[0]  # noqa: E731
            out.update(title=g("title"), artist=g("artist"), genre=g("genre"))
            out["duration"] = getattr(m.info, "length", None)
    except Exception:  # noqa: BLE001
        pass
    if not out["title"]:
        out["title"] = Path(path).stem
    return out


def lookup_names(artist: str | None, title: str | None) -> list[tuple[str, str]]:
    """(artist, title) pairs to search for. A YouTube download's artist is often the uploader's channel, with the
    real "Artist - Title" inside the title, so that reading is tried first; then the tags as they are."""
    from sources import clean_title
    if not title:
        return []
    t = re.sub(r"[＊*]?\s*free\s*download\s*[＊*]?", "", title, flags=re.I)

    def tidy(a: str, t: str) -> tuple[str, str]:
        t = re.sub(r"\s*[\(\[].*?[\)\]]|\s*[\(\[].*$", "", clean_title(t)).strip()
        a = re.split(r"\s*(?:,|&| x | feat\.? | ft\.? )\s*", a or "", flags=re.I)[0].strip()
        return a, t
    out = []
    parts = re.split(r"\s+[-–—]\s+", t, maxsplit=1)
    if len(parts) == 2:
        out.append(tidy(*parts))
    out.append(tidy(artist or "", t))
    return [p for i, p in enumerate(out) if p[1] and p not in out[:i]]


DEEZER_GENRES = [("Techno/House", "House"), ("Dance", "Dance"), ("Rap/Hip Hop", "Hip-Hop/Rap"), ("R&B", "R&B"),
                 ("Pop", "Pop"), ("Latin Music", "Latin"), ("Electro", "Electronic")]   # most specific first


def _get_json(url: str):
    import urllib.request
    req = urllib.request.Request(url, headers={"User-Agent": "Cloud9Music/1.0"})
    with urllib.request.urlopen(req, timeout=8) as r:
        return json.load(r)


def lookup_genre(artist: str | None, title: str | None) -> str | None:
    """A genre from online music stores: the iTunes Store, then Deezer (public search, no account). Broad
    genres only ("House", "Dance", "Hip-Hop/Rap"); the song must match by title, and by artist on Deezer."""
    from sources import _norm
    remix = re.compile(r"\b(remix|edit|bootleg|flip|rework|vip|mashup)\b", re.I)
    is_remix = bool(remix.search(title or ""))        # a remix only matches a remix (its genre can differ a lot)
    for a, t in lookup_names(artist, title):
        want = _norm(t)
        try:
            res = _get_json("https://itunes.apple.com/search?" + urllib.parse.urlencode(
                {"term": f"{a} {t}".strip(), "media": "music", "entity": "song", "limit": 5, "country": "US"}))
            for r in res.get("results", []):
                if want and want in _norm(r.get("trackName")) and r.get("primaryGenreName") \
                        and bool(remix.search(r.get("trackName") or "")) == is_remix:
                    return r["primaryGenreName"]
        except Exception:  # noqa: BLE001 - try the next store
            pass
        try:
            res = _get_json("https://api.deezer.com/search?" + urllib.parse.urlencode({"q": f"{a} {t}".strip(), "limit": 8}))
            for r in res.get("data", []):
                if want and want in _norm(r.get("title")) and (not a or _norm(a)[:5] in _norm(r["artist"]["name"])) \
                        and bool(remix.search(r.get("title") or "")) == is_remix:
                    album = _get_json(f"https://api.deezer.com/album/{int(r['album']['id'])}")
                    names = {g["name"] for g in (album.get("genres") or {}).get("data", [])}
                    return next((ours for theirs, ours in DEEZER_GENRES if theirs in names), None)
        except Exception:  # noqa: BLE001
            pass
    return None


PREVIEW_SECONDS = 30
PREVIEW_LEAD_IN = 4.0      # start a few seconds before the drop, so you hear it land


def find_drop(path: str, ffmpeg: str, cues: list[float] | None = None) -> dict:
    """Where a 30-second preview should start: just before the first drop, else the loudest part.

    A drop = the bass jumps by 6 dB or more (from an intro / breakdown) to near its loudest level and
    stays there for 8 s. If one of your rekordbox cues is within 6 s, the preview starts on it, since
    cues usually sit on the start of a phrase.
    """
    import subprocess
    import numpy as np
    sr, hop = 8000, 4000                                   # 0.5 s steps
    raw = subprocess.run([ffmpeg, "-v", "error", "-protocol_whitelist", "file", "-i", "file:" + path, "-vn", "-ac", "1", "-ar", str(sr), "-f", "s16le", "-"],
                         capture_output=True, timeout=120).stdout
    x = np.frombuffer(raw, np.int16).astype(np.float32) / 32768
    n = len(x) // hop
    duration = len(x) / sr
    if n < 2 * PREVIEW_SECONDS:                            # short track: play it from the start
        return {"start": 0.0, "kind": "start", "duration": duration}
    spec = np.abs(np.fft.rfft(x[:n * hop].reshape(n, hop) * np.hanning(hop), axis=1)) ** 2
    freqs = np.fft.rfftfreq(hop, 1 / sr)
    smooth = lambda v: np.convolve(10 * np.log10(v + 1e-10), np.ones(4) / 4, "same")  # noqa: E731
    bass = smooth(spec[:, (freqs >= 30) & (freqs <= 150)].sum(axis=1))
    full = smooth(spec.sum(axis=1))
    high, win = np.percentile(bass, 85), 16                # 8 s windows
    full_on = bass >= high - 4                             # the bass is (near) fully in
    last = n - int((PREVIEW_SECONDS + 10) / 0.5)           # leave room for the whole preview
    entrance, drop = None, None
    for i in range(int(16 / 0.5), max(int(16 / 0.5), last)):
        before, after = bass[i - win:i].mean(), bass[i:i + win].mean()
        if after >= high - 3 and after - before >= 6:
            # the exact moment: the biggest one-second jump around here
            j = max(range(max(2, i - 4), min(n - 2, i + 6)), key=lambda k: bass[k + 2] - bass[k - 2])
            if full_on[: max(0, j - win)].sum() >= 16:     # the bass was in before and dropped out: a real drop
                drop = j
                break
            if entrance is None:                           # the bass coming in after a drums-only intro
                entrance = j
    # Extended DJ mixes: drums-only intro, the bass comes in, then breakdown → drop. Prefer that drop.
    start, kind = (drop * 0.5, "drop") if drop is not None else (entrance * 0.5, "drop") if entrance is not None \
        else (None, None)
    if start is None:                                      # no clear drop: the loudest 30 s
        w = int(PREVIEW_SECONDS / 0.5)
        sums = np.convolve(full, np.ones(w), "valid")
        start, kind = float(np.argmax(sums[: max(1, len(sums))])) * 0.5 + PREVIEW_LEAD_IN, "loudest"
    near = [c for c in (cues or []) if abs(c - start) <= 6]
    if near:
        start = min(near, key=lambda c: abs(c - start))
        kind += "+cue"
    begin = max(0.0, min(start - PREVIEW_LEAD_IN, duration - PREVIEW_SECONDS))
    return {"start": round(begin, 1), "drop": round(start, 1), "kind": kind, "duration": duration}


def _exit_with_parent(parent_pid: int) -> None:
    """Runs in each analysis worker: quit if the app that started us is gone."""
    def watch():
        while True:
            time.sleep(3)
            if os.getppid() != parent_pid:
                os._exit(0)
    threading.Thread(target=watch, daemon=True).start()


class Analyzer:
    """Scans a folder for audio files and analyzes new/changed ones in the background."""

    def __init__(self, store: Store, workers: int | None = None):
        self.store = store
        # Audio analysis runs in separate processes (Essentia holds Python's GIL): ~2.5x faster.
        self.workers = workers or max(1, min(4, (os.cpu_count() or 4) - 2))
        self.pool = ThreadPoolExecutor(max_workers=self.workers)
        self.procs: ProcessPoolExecutor | None = None
        self.pending: set[str] = set()
        self.lock = threading.Lock()
        self.on_done = None                  # called with each newly analyzed path (genres.py fills genres)

    def scan(self, folder: Path, exclude: tuple[str, ...] = ()) -> list[dict]:
        rows = []
        for p in sorted(folder.rglob("*")) if os.path.isdir(folder) else []:   # macOS can keep Downloads from the app
            if p.suffix.lower() not in AUDIO_EXTS or p.name.startswith(".") or any(x in p.parts for x in exclude):
                continue
            st = p.stat()
            row, in_cloud = self.store.get(str(p)), filefinder.cloud_only(st)
            new = not row or row["size"] != st.st_size or abs((row["mtime"] or 0) - st.st_mtime) > 1
            if new and in_cloud:
                row = {"path": str(p), "title": p.stem, "status": "error", "error": str(filefinder.InCloud())}
            elif new:
                self.queue(str(p))
                row = {"path": str(p), "title": p.stem, "status": "analyzing"}
            else:
                row["status"] = "error" if row.get("error") else "ready"
                if not row.get("error") and row.get("energy_v") != ENERGY_VERSION and not in_cloud:
                    self.queue(str(p), energy_only=True)     # scored by an older energy formula
            row["added"] = st.st_mtime
            row["folder"] = p.parent.name if p.parent != folder else ""
            rows.append(row)
        return rows

    def queue(self, path: str, energy_only: bool = False) -> None:
        with self.lock:
            if path in self.pending:
                return
            self.pending.add(path)
        self.pool.submit(self._work_energy if energy_only else self._work, path)

    def busy(self) -> int:
        return len(self.pending)

    def shutdown(self) -> None:
        """Stop the worker processes (called when the app quits)."""
        procs, self.procs = self.procs, None
        if procs is None:
            return
        for p in list(getattr(procs, "_processes", {}).values()):
            try:
                p.terminate()
            except Exception:  # noqa: BLE001
                pass
        procs.shutdown(wait=False, cancel_futures=True)

    def _analyze(self, path: str, fn=analyze_audio, *args):
        try:
            if self.procs is None:
                self.procs = ProcessPoolExecutor(max_workers=self.workers, initializer=_exit_with_parent,
                                                 initargs=(os.getpid(),))
            return self.procs.submit(fn, path, *args).result(timeout=300)
        except BrokenProcessPool:
            self.procs = None
            return fn(path, *args)              # fall back to analyzing in this process

    def _work_energy(self, path: str) -> None:
        """Re-score a track's energy with the newest formula; everything else about it stays."""
        try:
            row = self.store.get(path) or {}
            energy = row.get("energy")
            try:
                filefinder.must_be_here(path)
                energy = self._analyze(path, refresh_energy, row.get("bpm"))
            except filefinder.InCloud:          # scored once it is here
                return
            except Exception:  # noqa: BLE001
                pass                            # keep the old score rather than retrying forever
            self.store.update(path, energy=energy, energy_v=ENERGY_VERSION)
        finally:
            with self.lock:
                self.pending.discard(path)

    def _work(self, path: str) -> None:
        try:
            if not filefinder.usable(path):         # nothing is kept, so the next scan looks again
                return
            st = os.stat(path)
            tags = read_tags(path)
            row = {"path": path, "size": st.st_size, "mtime": st.st_mtime, "title": tags["title"],
                   "artist": tags["artist"], "analyzed_at": time.time(), "error": None}
            genre, source = (tags["genre"], "tag") if norm_genre(tags["genre"]) else (None, None)
            try:
                row.update(self._analyze(path))
            except filefinder.InCloud:
                return
            except Exception as e:  # noqa: BLE001
                row.update(error=f"Couldn't analyze audio: {faults.report(e)}", duration=tags["duration"])
            if not genre:
                found = lookup_genre(tags["artist"], tags["title"])
                genre, source = (found, "itunes") if norm_genre(found) else (None, None)
            row.update(genre=display_genre(genre) if genre else None, genre_source=source)
            old = self.store.get(path) or {}
            if old.get("genre_source") == "you":              # a genre you picked outlives re-reading the file
                row.update(genre=old["genre"], genre_source="you")
            self.store.put(row)
            if self.on_done:
                self.on_done(path)
        finally:
            with self.lock:
                self.pending.discard(path)


def write_tags(path: str, bpm: float | None, key: str | None, genre: str | None) -> None:
    """Save BPM / key / genre into the file so rekordbox shows them on import, over any it already has."""
    import mutagen
    filefinder.must_be_here(path)
    ext = Path(path).suffix.lower()
    if ext in (".mp3", ".aif", ".aiff", ".wav"):            # all three keep ID3 tags (AIFF / WAV in a chunk)
        from mutagen.id3 import ID3, TBPM, TCON, TKEY, ID3NoHeaderError
        if ext == ".mp3":
            try:
                holder, tags = None, ID3(path)
            except ID3NoHeaderError:
                holder, tags = None, ID3()
        else:
            holder = mutagen.File(path)
            if holder is None:
                raise ValueError("This file can't be read")
            if holder.tags is None:
                holder.add_tags()
            tags = holder.tags
        if bpm:
            tags.setall("TBPM", [TBPM(encoding=3, text=str(int(round(bpm))))])
        if key:
            tags.setall("TKEY", [TKEY(encoding=3, text=key)])
        if genre:
            tags.setall("TCON", [TCON(encoding=3, text=genre)])
        tags.save(path) if holder is None else holder.save()
    elif ext in (".m4a", ".aac"):
        from mutagen.mp4 import MP4, MP4FreeForm
        m = MP4(path)
        if bpm:
            m["tmpo"] = [int(round(bpm))]
        if key:
            m["----:com.apple.iTunes:initialkey"] = [MP4FreeForm(key.encode())]
        if genre:
            m["\xa9gen"] = [genre]
        m.save()
    else:
        m = mutagen.File(path)
        if m is None or m.tags is None:
            raise ValueError("This file type can't hold tags")
        if bpm:
            m.tags["BPM"] = [str(int(round(bpm)))]
        if key:
            m.tags["INITIALKEY"] = [key]
        if genre:
            m.tags["GENRE"] = [genre]
        m.save()
