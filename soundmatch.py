"""Sound match: how alike two pieces of music sound, from the audio alone (no tags, no plays).

Cloud Catch uses it to find tracks in your downloads and rekordbox library that sound like a set, and to suggest
what each stretch it couldn't recognise ("ID") sounds closest to.

Each track gets five sets of measurements, each scored 0-100 against another track:
  rhythm   tempo, and how the hits repeat at every 16th note of a bar (all hits, and the low end alone)
  bass     share of power in sub (20-60 Hz), kick (60-120 Hz) and upper bass (120-250 Hz), and how much it pumps
  texture  the spectrum's overall shape (12 MFCCs, average and spread) and noisiness
  harmony  energy in each of the 12 notes, rotated so the strongest comes first (key doesn't matter)
  energy   loud-to-quiet swing, brightness, hits per second
Every 30 s window is brought to the same level first, so how loud a track was mastered doesn't count.
Only numpy and ffmpeg; measurements are kept in cloud9.db, so each file is analyzed once.
"""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import threading
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path

import numpy as np

import filefinder

VERSION = 1            # bump when the measurements change, so saved ones are redone
SR, N, HOP = 22050, 4096, 512
FPS = SR / HOP
WINDOW = 30.0          # seconds of audio per measurement
FREQ = np.fft.rfftfreq(N, 1 / SR)
DIMS = ("rhythm", "bass", "texture", "harmony", "energy")
WEIGHTS = {"rhythm": 2.0, "bass": 1.0, "texture": 1.0, "harmony": 1.0, "energy": 1.0}   # groove matters most to DJs


# ------------------------------------------------------------------ reading audio
def decode(path: str, ffmpeg: str, start: float = 0.0, seconds: float = WINDOW) -> np.ndarray:
    """Mono 22 kHz samples from one stretch of a local file. Only that stretch is decoded, so a 3-hour set is fine.
    'file:' keeps ffmpeg from reading the name as a URL; -protocol_whitelist stops a playlist-like file inside from
    pointing it at the network or other files; the timeout stops a file built to hang it."""
    filefinder.must_be_here(path)
    raw = subprocess.run([ffmpeg, "-v", "error", "-nostdin", "-protocol_whitelist", "file", "-ss", f"{max(0.0, start):.2f}", "-t", f"{seconds:.2f}",
                          "-i", "file:" + str(path), "-map", "0:a:0", "-ac", "1", "-ar", str(SR), "-f", "f32le", "-"],
                         capture_output=True, check=True, timeout=120).stdout
    return np.frombuffer(raw, np.float32)


def duration(path: str) -> float | None:
    try:
        import mutagen
        filefinder.must_be_here(path)
        f = mutagen.File(path)
        return float(f.info.length) if f and f.info else None
    except Exception:  # noqa: BLE001
        return None


# ------------------------------------------------------------------ measuring
def _spectrogram(y):
    frames = np.lib.stride_tricks.sliding_window_view(y, N)[::HOP]
    return np.abs(np.fft.rfft(frames * np.hanning(N), axis=1))


def _onsets(mag):
    """How much new sound appears in each frame: peaks are drum hits and note starts."""
    return np.maximum(np.diff(np.log1p(mag), axis=0), 0).sum(axis=1)


def _autocorr(x):
    """How strongly the signal repeats itself at each time lag (1.0 = perfectly)."""
    x = x - x.mean()
    f = np.fft.rfft(x, 2 * len(x))
    ac = np.fft.irfft(f * np.conj(f))[:len(x)]
    ac = ac / np.arange(len(x), 0, -1)  # fewer overlapping samples at long lags
    return ac / (ac[0] + 1e-12)


def _tempo(ac):
    lags = np.arange(int(FPS * 60 / 200), int(FPS * 60 / 60) + 1)
    weight = np.exp(-0.5 * (np.log2(60 * FPS / lags / 125) / 0.9) ** 2)   # settles half/double time near dance tempos
    best = lags[np.argmax(ac[lags] * weight)]
    a, b, c = ac[best - 1:best + 2]
    offset = 0.5 * (a - c) / (a - 2 * b + c) if a - 2 * b + c else 0
    bpm = 60 * FPS / (best + np.clip(offset, -0.5, 0.5))
    while bpm < 90:
        bpm *= 2
    while bpm >= 180:
        bpm /= 2
    return bpm


def _mel_bank(n=26):
    mel = np.linspace(0, 2595 * np.log10(1 + SR / 2 / 700), n + 2)
    hz = 700 * (10 ** (mel / 2595) - 1)
    return np.array([np.maximum(0, np.minimum((FREQ - lo) / (mid - lo), (hi - FREQ) / (hi - mid)))
                     for lo, mid, hi in zip(hz, hz[1:], hz[2:])])


MEL = _mel_bank()
DCT = np.cos(np.pi / 26 * np.outer(np.arange(1, 13), np.arange(26) + 0.5))
NOTES = (FREQ >= 100) & (FREQ < 2000)
PITCH = np.round(12 * np.log2(FREQ[NOTES] / 440)).astype(int) % 12


def _band(power, lo, hi):
    return power[:, (FREQ >= lo) & (FREQ < hi)].sum(axis=1)


def measure(y: np.ndarray) -> dict | None:
    """The five measurements for one window of samples, or None when it's too short or silent."""
    if len(y) < 8 * SR or np.sqrt(np.mean(y ** 2)) < 1e-4:
        return None
    y = y * (0.1 / np.sqrt(np.mean(y ** 2)))
    mag = _spectrogram(y)
    power = mag ** 2
    total = power.sum(axis=1) + 1e-9
    env = _onsets(mag)
    ac = _autocorr(env)
    bpm = _tempo(ac)
    # sustained sound has almost no new energy per frame, so any "tempo" found in it is jitter
    beat = float(np.percentile(env, 98) > 0.05 * np.log1p(mag).sum(axis=1).mean())
    lags = np.arange(1, 17) / 4 * (60 * FPS / bpm)
    rhythm = np.concatenate([np.interp(lags, np.arange(len(a)), a) for a in (ac, _autocorr(_onsets(mag[:, FREQ < 150])))])
    low = _band(power, 20, 250)
    bass = np.array([_band(power, lo, hi).sum() / total.sum() for lo, hi in ((20, 60), (60, 120), (120, 250))]
                    + [low.std() / (low.mean() + 1e-9)])
    mfcc = np.log(power @ MEL.T + 1e-6) @ DCT.T
    flatness = np.exp(np.log(power + 1e-9).mean(axis=1)) / (power.mean(axis=1) + 1e-9)
    texture = np.concatenate([mfcc.mean(0), mfcc.std(0), [flatness.mean()]])
    chroma = np.bincount(PITCH, weights=mag[:, NOTES].sum(axis=0), minlength=12)
    chroma = np.roll(chroma, -np.argmax(chroma)) / (chroma.sum() + 1e-9)
    db = 10 * np.log10(power.mean(axis=1) / N + 1e-9)
    centroid = (power @ FREQ) / total
    peaks = (env[1:-1] > env[:-2]) & (env[1:-1] >= env[2:]) & (env[1:-1] > env.mean() + env.std())
    energy = np.array([np.percentile(db, 95) - np.percentile(db, 10), np.log2(np.median(centroid) + 1),
                       beat * peaks.sum() / (len(env) / FPS)])
    return {"beat": beat, "bpm": float(bpm), "rhythm": rhythm, "bass": bass, "texture": texture,
            "harmony": chroma, "energy": energy}


def _median(parts: list[dict]) -> dict:
    return {k: np.median([p[k] for p in parts], axis=0) for k in parts[0]}


def analyze_track(path: str, ffmpeg: str) -> dict:
    """A whole song: three windows from its middle (skips DJ intros and outros), combined."""
    dur = duration(path) or 0
    starts = [dur * p for p in (0.2, 0.45, 0.65)] if dur > 3 * WINDOW else [0.0]
    seconds = WINDOW if dur > 3 * WINDOW else 3 * WINDOW
    parts = [m for m in (measure(decode(path, ffmpeg, s, seconds)) for s in starts) if m]
    if not parts:
        raise ValueError("too short or silent")
    return _median(parts)


def analyze_at(path: str, ffmpeg: str, start: float, end: float) -> dict | None:
    """One stretch of a long recording (a song inside a set): up to 30 s from its middle."""
    span = max(0.0, end - start)
    mid = start + span / 2
    return measure(decode(path, ffmpeg, max(start, mid - WINDOW / 2), min(WINDOW, span) if span else WINDOW))


# ------------------------------------------------------------------ comparing
# shortcut: how big a difference counts as "different" is hand-picked on a few hundred house tracks;
# refit it on pairs DJs rate by ear once there's a rating screen.
SCALE = {
    "rhythm": 0.2,
    "bass": np.array([0.15, 0.15, 0.1, 0.4]),
    "texture": np.array([8.0] * 12 + [4.0] * 12 + [0.1]),
    "harmony": 0.04,
    "energy": np.array([6.0, 0.7, 1.5]),
}


def compare(a: dict, b: dict) -> dict:
    """0-100 for each of the five, 100 = the same."""
    scores = {d: float(np.exp(-0.5 * np.mean(((np.asarray(a[d]) - np.asarray(b[d])) / SCALE[d]) ** 2))) for d in DIMS}
    beats = int(a["beat"] > 0.5) + int(b["beat"] > 0.5)
    if beats == 2:
        gap = np.log2(a["bpm"] / b["bpm"])
        gap -= np.round(gap)                           # 87 and 174 BPM are the same pulse
        scores["rhythm"] *= float(np.exp(-0.5 * (gap / 0.08) ** 2))
    else:
        scores["rhythm"] = float(beats == 0)           # both beatless match, one beatless doesn't
    return {d: round(100 * s, 1) for d, s in scores.items()}


def overall(scores: dict, weights: dict = WEIGHTS) -> float:
    return sum(scores[d] * weights[d] for d in DIMS) / sum(weights.values())


# ------------------------------------------------------------------ saved measurements
def _pack(f: dict) -> str:
    return json.dumps({k: np.asarray(v).tolist() for k, v in f.items()})


def _unpack(s: str) -> dict:
    return {k: np.asarray(v) if isinstance(v, list) else v for k, v in json.loads(s).items()}


def _exit_with_parent(parent_pid: int) -> None:
    import analysis
    analysis._exit_with_parent(parent_pid)


class Library:
    """Measurements for every file in the pool, kept in cloud9.db and redone only when a file changes."""

    def __init__(self, db_path: Path, ffmpeg: str, workers: int | None = None):
        self.db_path, self.ffmpeg = db_path, ffmpeg
        self.workers = workers or max(1, min(4, (os.cpu_count() or 4) - 2))
        self.lock = threading.Lock()          # one library scan at a time
        with self._db() as db:
            db.execute("CREATE TABLE IF NOT EXISTS sound (path TEXT PRIMARY KEY, size INTEGER, mtime REAL, "
                       "v INTEGER, features TEXT, error TEXT)")

    def _db(self):
        return sqlite3.connect(self.db_path, timeout=30)

    def measurements(self, paths: list[str], progress=None, cancelled=lambda: False) -> dict[str, dict]:
        """{path: measurements} for the files that could be analyzed. New and changed files are analyzed first,
        in worker processes; progress(done, todo) is called as they finish."""
        with self.lock:
            stamps = {}
            for p in paths:
                try:
                    st = os.stat(p)
                    stamps[p] = (st.st_size, st.st_mtime)
                except OSError:
                    pass
            with self._db() as db:
                saved = {r[0]: r[1:] for r in db.execute("SELECT path, size, mtime, v, features FROM sound")}
            todo = [p for p, (size, mtime) in stamps.items()
                    if not (p in saved and saved[p][0] == size and abs((saved[p][1] or 0) - mtime) <= 1
                            and saved[p][2] == VERSION) and filefinder.usable(p)]
            if todo:
                self._analyze(todo, stamps, progress, cancelled)
                with self._db() as db:
                    saved = {r[0]: r[1:] for r in db.execute("SELECT path, size, mtime, v, features FROM sound")}
            return {p: _unpack(saved[p][3]) for p in stamps if p in saved and saved[p][3] and saved[p][2] == VERSION}

    def _analyze(self, todo, stamps, progress, cancelled) -> None:
        from concurrent.futures.process import BrokenProcessPool
        with ProcessPoolExecutor(max_workers=self.workers, initializer=_exit_with_parent,
                                 initargs=(os.getpid(),)) as pool:
            jobs = {pool.submit(analyze_track, p, self.ffmpeg): p for p in todo}
            for n, job in enumerate(as_completed(jobs), 1):
                p = jobs[job]
                if cancelled():
                    pool.shutdown(wait=False, cancel_futures=True)
                    return
                feats, error = None, None
                try:
                    feats = _pack(job.result())
                except BrokenProcessPool:
                    raise
                except filefinder.InCloud:          # not kept, so it is measured once it is here
                    continue
                except Exception as e:  # noqa: BLE001  (a damaged file: remember it, so it isn't retried every time)
                    error = str(e)[:120]
                with self._db() as db:
                    db.execute("INSERT OR REPLACE INTO sound VALUES (?,?,?,?,?,?)",
                               (p, *stamps[p], VERSION, feats, error))
                if progress:
                    progress(n, len(todo))


def _scores(seed: dict, pool: dict) -> dict:
    """compare() for one seed against every pool track at once: {dimension: array of 0-1}."""
    sc = {d: np.exp(-0.5 * np.mean(((pool[d] - np.asarray(seed[d])) / SCALE[d]) ** 2, axis=1)) for d in DIMS}
    both = (seed["beat"] > 0.5) & (pool["beat"] > 0.5)
    gap = np.log2(seed["bpm"] / pool["bpm"])
    gap -= np.round(gap)
    sc["rhythm"] = np.where(both, sc["rhythm"] * np.exp(-0.5 * (gap / 0.08) ** 2),
                            ((seed["beat"] > 0.5) == (pool["beat"] > 0.5)).astype(float))
    return sc


def rank(seeds: list[dict], pool: dict[str, dict], top: int, song=lambda path: path) -> list[dict]:
    """Pool files closest to any of the seeds: [{path, score, seed (index), scores}], best first.
    Files with the same `song(path)` are copies of one song: only the closest is listed."""
    if not seeds or not pool:
        return []
    paths = list(pool)
    stacked = {k: np.array([pool[p][k] for p in paths], dtype=float) for k in ("beat", "bpm", *DIMS)}
    wsum = sum(WEIGHTS.values())
    best = np.full(len(paths), -1.0)
    best_seed = np.zeros(len(paths), int)
    for i, seed in enumerate(seeds):
        sc = _scores(seed, stacked)
        total = sum(sc[d] * WEIGHTS[d] for d in DIMS) / wsum
        better = total > best
        best[better], best_seed[better] = total[better], i
    out, listed = [], set()
    for k in np.argsort(-best):
        if len(out) == top:
            break
        if song(paths[k]) in listed:
            continue
        listed.add(song(paths[k]))
        sc = compare(seeds[best_seed[k]], pool[paths[k]])
        out.append({"path": paths[k], "score": round(overall(sc)), "seed": int(best_seed[k]), "scores": sc})
    return out
