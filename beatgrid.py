"""Beat grid analysis for the Analyze tab: BPM and beat grid, bar 1, key and energy (phrases and vocals:
structure.py).

Every track gets one steady BPM and one constant beat grid: the BPM never changes while the track plays.
Two modes, chosen per batch:
- normal:     the BPM to two decimals, for any music (live drummers, older records, anything not made on a grid).
- electronic: the BPM locked to the whole (or half) number the track was made at, when the grid still sits
              on the kicks at that tempo. Tracks that do change tempo (edits, mashups) get a note, and the grid
              follows their main tempo.

How it works (Essentia filters + numpy, nothing else to install):
1. Two onset signals at 100 frames a second: the kick (the low end getting louder, below ~130 Hz) and
   spectral flux (any new sound, across the spectrum).
2. Local tempo every second, from the autocorrelation of an 8-second window. Each tempo is scored with its
   multiples (1 beat, 2 beats, 3 beats, a bar), only inside the BPM range. Windows without a clear beat
   (breakdowns, ambient intros) carry no vote.
3. The track's tempo: the local tempos' vote, weighted by how clear each window's beat is.
4. The grid is fitted to the kicks: the best phase first, then a least-squares line through the
   kick peaks (slope = beat length, so BPM; intercept = where the beats sit). Outliers are dropped.
   The BPM is then snapped to a whole or half number when the snapped grid fits the kicks as well
   (Normal: only when it is a hair off, 127.98 -> 128; Electronic: up to 0.35 BPM off).
   High precision: the grid is then moved onto the kicks' actual attack, measured on the samples.
5. Bar 1: of the 4 beat positions, the one where the most changes land (energy jumps, new sounds).
"""
from __future__ import annotations

import hashlib
import json
import math

import numpy as np

import filefinder

SR = 44100
HOP = 441                      # 10 ms analysis frames
FPS = SR / HOP

# The same choices, in the same order, as rekordbox's BPM Range setting. Electronic music mostly sits in
# 88-175; 70-180 also covers hip hop and reggaeton, but can't tell 87 from 174 (drum & bass) as well.
BPM_RANGES = ["70-180", "48-95", "58-115", "68-135", "78-155", "88-175", "98-195", "108-215", "118-235",
              "128-255"]
DEFAULT_OPTIONS = {
    "bpm_grid": True,          # BPM and beat grid
    "mode": "electronic",      # "normal" (BPM to two decimals) or "electronic" (whole-number BPM)
    "high_precision": True,    # move the grid onto each kick's attack
    "min_bpm": 88, "max_bpm": 175,
    "first_beat_cue": False,   # a memory cue on the first bar 1 (rekordbox XML export)
    "key": True,
    "phrase": True,            # Intro / Up / Chorus / Down / Outro (needs the beat grid); memory cues in the export
    "vocal": True,             # where the vocals are
    "energy": True,            # Cloud9Music's 1-10 energy score
}
ENGINE_VERSION = 5             # bump when results change, so cached results are redone


try:
    import grid_models as _GM                 # fitted choosers for phase, bar 1 and tempo (see grid_models.py)
except ImportError:
    _GM = None


def _model_scores(name: str, F: np.ndarray, fallback: np.ndarray | None) -> np.ndarray:
    """Scores for each candidate row of F, from the fitted model `name` (linear part + one hidden layer), or
    the built-in linear weights when there is no fitted model."""
    m = getattr(_GM, name.upper(), None) if _GM else None
    if m is None:
        return F[:, : len(fallback)] @ fallback
    Z = F / np.array(m["sd"])
    sc = Z @ np.array(m["w"])
    if "W" in m:
        sc = sc + np.tanh(Z @ np.array(m["W"]) + np.array(m["b"])) @ np.array(m["v"])
    return sc


class NoBeat(ValueError):
    """No steady beat in the BPM range (a one-shot, an ambient piece, a spoken intro...)."""


def normalize_options(o: dict | None) -> dict:
    o = dict(DEFAULT_OPTIONS, **{k: v for k, v in (o or {}).items() if k in DEFAULT_OPTIONS})
    o["mode"] = "normal" if o["mode"] == "normal" else "electronic"
    for k in ("bpm_grid", "high_precision", "first_beat_cue", "key", "phrase", "vocal", "energy"):
        o[k] = bool(o[k])
    try:
        lo, hi = int(o["min_bpm"]), int(o["max_bpm"])
    except (TypeError, ValueError):
        lo, hi = 88, 175
    lo, hi = max(40, min(lo, 400)), max(50, min(hi, 499))
    if hi - lo < 20:
        lo, hi = 88, 175
    o["min_bpm"], o["max_bpm"] = lo, hi
    return o


def options_key(o: dict) -> str:
    """What the result depends on (a memory cue is added at export, so it isn't part of it)."""
    keep = {k: o[k] for k in ("bpm_grid", "mode", "high_precision", "min_bpm", "max_bpm", "key", "phrase", "vocal",
                              "energy")}
    keep["v"] = ENGINE_VERSION
    return hashlib.sha1(json.dumps(keep, sort_keys=True).encode()).hexdigest()[:12]


# ------------------------------------------------------------------ signals
def _lowpass(x: np.ndarray, hz: float) -> np.ndarray:
    import essentia.standard as es
    lp = es.LowPass(cutoffFrequency=hz, sampleRate=SR)
    return lp(lp(x.astype(np.float32)))          # twice: a steeper slope, so hats and bass notes stay out


def _band_energy(x: np.ndarray, win_s: float = 0.025) -> np.ndarray:
    """Energy per frame, measured over 25 ms ending at the frame's end: long enough that a 40-60 Hz
    tone doesn't flicker between frames, short enough to catch a kick's attack."""
    n = len(x) // HOP
    c = np.concatenate([[0.0], np.cumsum(x.astype(np.float64) ** 2)])
    w = int(win_s * SR)
    ends = (np.arange(n) + 1) * HOP
    return c[ends] - c[np.maximum(ends - w, 0)]


def _rise(e: np.ndarray) -> np.ndarray:
    """How much louder each frame is than the one before (log scale, rises only)."""
    floor = 1e-4 * (np.percentile(e, 99) + 1e-12)
    le = np.log(e + floor)
    return np.maximum(np.diff(le, prepend=le[:1]), 0.0)


def _spectral_flux(x: np.ndarray, n_fft: int = 2048) -> tuple[np.ndarray, np.ndarray]:
    """Per 10 ms frame (frame t centred on t*HOP): spectral flux (sum of rising magnitudes) and a coarse
    spectrum (24 log-spaced bands, 40 Hz-8 kHz) used to spot where the music changes."""
    pad = np.concatenate([np.zeros(n_fft // 2, np.float32), x.astype(np.float32), np.zeros(n_fft, np.float32)])
    frames = np.lib.stride_tricks.sliding_window_view(pad, n_fft)[::HOP]
    n = min(len(frames), len(x) // HOP)
    win = np.hanning(n_fft).astype(np.float32)
    top = int(11000 / (SR / n_fft))
    edges = np.unique(np.round(np.geomspace(40, 8000, 25) / (SR / n_fft)).astype(int)) - 1
    out = np.zeros(n, np.float32)
    bands = np.zeros((n, len(edges) - 1), np.float32)
    prev = None
    for s in range(0, n, 1024):
        mag = np.log1p(100.0 * np.abs(np.fft.rfft(frames[s:min(n, s + 1024)] * win, axis=1)[:, 1:top]))
        bands[s:s + len(mag)] = np.add.reduceat(mag, edges[:-1], axis=1) / np.diff(edges)
        if prev is not None:
            d = np.maximum(np.diff(np.vstack([prev[None, :], mag]), axis=0), 0).sum(1)
        else:
            d = np.concatenate([[0.0], np.maximum(np.diff(mag, axis=0), 0).sum(1)])
        out[s:s + len(d)] = d
        prev = mag[-1]
    return out, bands


def _norm(v: np.ndarray) -> np.ndarray:
    ref = np.percentile(v, 98) if len(v) else 0
    return v / ref if ref > 0 else v


def _env_at(env: np.ndarray, t: np.ndarray, offset: float = 0.5) -> np.ndarray:
    """Envelope value at times t (seconds); frame i sits at (i + offset) / FPS."""
    return np.interp(t * FPS - offset, np.arange(len(env)), env, left=0.0, right=0.0)


# ------------------------------------------------------------- local tempo
def _local_tempo(env: np.ndarray, lo: float, hi: float, win_s: float = 8.0, step_s: float = 1.0):
    """Tempo scores per window. Returns (window centres in s, bpm bins, scores[win, bin], reliability[win])."""
    W, S = int(win_s * FPS), int(step_s * FPS)
    bpms = np.arange(lo, hi + 1e-9, 0.25)
    lags = 60.0 * FPS / bpms
    weights = ((1, 1.0), (2, 0.7), (3, 0.35), (4, 0.6))       # beat, 2 beats, 3 beats, bar
    starts = list(range(0, max(1, len(env) - W + 1), S))
    centres, scores, rel = [], [], []
    nfft = 1 << int(np.ceil(np.log2(2 * W)))
    for st in starts:
        seg = env[st:st + W].astype(np.float64)
        if len(seg) < W:
            seg = np.pad(seg, (0, W - len(seg)))
        seg = seg - seg.mean()
        f = np.fft.rfft(seg, nfft)
        acf = np.fft.irfft(f * np.conj(f), nfft)[:W]
        if acf[0] <= 1e-12:
            centres.append((st + W / 2) / FPS)
            scores.append(np.zeros(len(bpms)))
            rel.append(0.0)
            continue
        acf = acf / acf[0] * (W / np.maximum(W - np.arange(W), 1))   # unbiased, 1 at lag 0
        s = np.zeros(len(bpms))
        for k, w in weights:
            s += w * np.interp(k * lags, np.arange(W), acf, right=0.0)
        s /= sum(w for _, w in weights)
        centres.append((st + W / 2) / FPS)
        scores.append(np.maximum(s, 0))
        rel.append(float(s.max()))
    return np.array(centres), bpms, np.array(scores), np.array(rel)


class Grid:
    """Beats at start + n * period (seconds)."""

    def __init__(self, start: float, period: float, rms: float = 0.0, inliers: int = 0, score: float = 0.0):
        self.start, self.period, self.rms, self.inliers, self.score = start, period, rms, inliers, score

    @property
    def bpm(self) -> float:
        return 60.0 / self.period

    def beats(self, t0: float, t1: float) -> np.ndarray:
        n0 = math.ceil((t0 - self.start) / self.period - 1e-9)
        n1 = math.floor((t1 - self.start) / self.period - 1e-9)
        return self.start + np.arange(n0, n1 + 1) * self.period

    def index(self, t: float) -> int:
        return int(round((t - self.start) / self.period))


def _peaks_near(env: np.ndarray, beats: np.ndarray, radius_s: float):
    """For each predicted beat: the envelope's peak nearby (sub-frame time) and its height."""
    r = max(1, int(round(radius_s * FPS)))
    times, heights = np.zeros(len(beats)), np.zeros(len(beats))
    for i, b in enumerate(beats):
        c = int(round(b * FPS - 0.5))
        lo, hi = max(1, c - r), min(len(env) - 2, c + r)
        if hi <= lo:
            continue
        j = lo + int(np.argmax(env[lo:hi + 1]))
        y0, y1, y2 = env[j - 1], env[j], env[j + 1]
        den = y0 - 2 * y1 + y2
        frac = 0.5 * (y0 - y2) / den if den < 0 else 0.0
        times[i] = (j + 0.5 + max(-0.5, min(0.5, frac))) / FPS
        heights[i] = y1
    return times, heights


def _fit(env: np.ndarray, t0: float, t1: float, bpm: float, fine: bool,
         weight: np.ndarray | None = None) -> Grid | None:
    """Fit a constant grid to the envelope's peaks between t0 and t1, starting from a rough BPM.
    `weight` (per frame, 0-1): how clear the beat is there, so a vague intro can't pull the grid off."""
    period = 60.0 / bpm
    beats_ref = np.arange(t0, t1, period)
    if len(beats_ref) < 8:
        return None
    # 1. phase: where on the beat the envelope is strongest
    phis = np.arange(0.0, period, 0.002 if fine else 0.005)
    tt = beats_ref[None, :] + phis[:, None]
    vals = _env_at(env, tt.ravel())
    if weight is not None:
        vals = vals * _env_at(weight, tt.ravel())
    score = vals.reshape(tt.shape).sum(1)
    g = Grid(t0 + float(phis[int(np.argmax(score))]), period)
    # 2. least squares through the peaks, dropping the ones that don't fit; twice, with the new grid
    for radius in (0.12, 0.06, 0.035):
        beats = g.beats(t0, t1)
        if len(beats) < 8:
            return None
        times, h = _peaks_near(env, beats, min(radius, 0.3 * g.period))
        n = np.round((beats - g.start) / g.period)
        strong = h >= 0.3 * (np.percentile(h, 90) + 1e-12)
        keep = strong & (times > 0)
        for _ in range(3):
            if keep.sum() < 8:
                return g if radius < 0.12 else None
            A = np.vstack([np.ones(keep.sum()), n[keep]]).T
            w = np.sqrt(h[keep]) * (_env_at(weight, beats[keep]) if weight is not None else 1.0)
            coef, *_ = np.linalg.lstsq(A * w[:, None], times[keep] * w, rcond=None)
            res = times - (coef[0] + coef[1] * n)
            new_keep = keep & (np.abs(res) < max(0.012, 2.5 * np.std(res[keep])))
            if new_keep.sum() == keep.sum():
                break
            keep = new_keep
        if not (0.5 * period < coef[1] < 1.5 * period):
            return None
        rms = float(np.sqrt(np.mean(res[keep] ** 2)))
        g = Grid(float(coef[0]), float(coef[1]), rms, int(keep.sum()))
    # how well it fits, comparable between candidates: peak height near each beat, counted fully when it's
    # dead on and fading out by ~20 ms off (no adaptive outlier cut-off, so a sloppy fit can't look good)
    beats = g.beats(t0, t1)
    times, h = _peaks_near(env, beats, 0.035)
    wv = _env_at(weight, beats) if weight is not None else 1.0
    g.score = float(np.sum(wv * h * np.exp(-((times - beats) / 0.01) ** 2)))
    return g


def _snap_bpm(env: np.ndarray, g: Grid, t0: float, t1: float, reach: float = 0.06,
              weight: np.ndarray | None = None) -> Grid:
    """127.98 -> 128.00 (or .5) when the snapped grid fits the kicks as well. `reach`: how far off it may be.
    `weight`: only beats where it is high count (the part of the track the grid was fitted on)."""
    for step in (1.0, 0.5):
        target = round(g.bpm / step) * step
        if abs(target - g.bpm) > reach * step or target == g.bpm:
            continue
        p = 60.0 / target
        beats = g.beats(t0, t1)
        times, h = _peaks_near(env, beats, 0.035)
        n = np.round((beats - g.start) / g.period)
        res0 = times - (g.start + g.period * n)
        keep = (h > 0) & (np.abs(res0) < 0.03)
        if weight is not None:
            keep &= _env_at(weight, beats) > 0.2 * float(np.max(weight))
        if keep.sum() < 8:
            return g
        start = float(np.average(times[keep] - p * n[keep], weights=h[keep]))
        res = times[keep] - (start + p * n[keep])
        rms = float(np.sqrt(np.mean(res ** 2)))
        if rms <= g.rms + 0.0015:
            return Grid(start, p, rms, int(keep.sum()))
    return g


KICK_STEP = 11                  # the kick-attack signal: one value every 11 samples (0.25 ms)
KICK_RATE = SR / KICK_STEP
# Where a beat sits relative to the kick's attack (its steepest rise), in seconds: where rekordbox puts it,
# measured on 600 tracks it had analyzed.
AFTER_ATTACK = 0.0
MP3_DECODER_DELAY = 529         # samples every MP3 decoder outputs before the audio starts


_MP3_KBPS = {1: [0, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320],
             2: [0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160]}
_MP3_RATES = {3: (44100, 48000, 32000), 2: (22050, 24000, 16000), 0: (11025, 12000, 8000)}


def _mp3_frame(h: bytes) -> tuple[int, int, int, int] | None:
    """(frame length in bytes, samples per frame, sample rate, channel mode) of an MPEG audio layer III frame."""
    if len(h) < 4 or h[0] != 0xFF or (h[1] & 0xE0) != 0xE0 or ((h[1] >> 1) & 3) != 1:
        return None
    ver = (h[1] >> 3) & 3
    if ver == 1 or (h[2] >> 4) in (0, 15) or ((h[2] >> 2) & 3) == 3:
        return None
    kbps = _MP3_KBPS[1 if ver == 3 else 2][h[2] >> 4]
    rate = _MP3_RATES[ver][(h[2] >> 2) & 3]
    samples = 1152 if ver == 3 else 576
    length = (samples // 8) * kbps * 1000 // rate + ((h[2] >> 1) & 1)
    return length, samples, rate, h[3] >> 6


def mp3_trim(path: str) -> float:
    """How much earlier this app's decoder starts an MP3 than rekordbox does, in seconds. With a gapless header
    (Xing / Info, usually with LAME's encoder delay) the app's decoder skips the encoder and decoder delay;
    rekordbox plays them. Without one, both start at the same point. Times exported to rekordbox add this.

    rekordbox also plays the header frame itself (one frame of silence) when it has the same channel mode
    as the music frames after it; when the modes differ, it skips it. Measured on 230 MP3s it had analyzed:
    same mode → its grid sits one frame later in 90% of files, different mode → in 6%."""
    if not str(path).lower().endswith(".mp3"):
        return 0.0
    try:
        with open(path, "rb") as f:
            head = f.read(10)
            start = 0
            if head[:3] == b"ID3" and len(head) == 10:                # skip the whole tag, cover art and all
                start = 10 + ((head[6] << 21) | (head[7] << 14) | (head[8] << 7) | head[9])
                if head[5] & 0x10:
                    start += 10
            f.seek(start)
            b = f.read(65536)
    except OSError:
        return 0.0
    i = 0
    while i < len(b) - 4 and _mp3_frame(b[i:i + 4]) is None:
        i += 1
    first = _mp3_frame(b[i:i + 4])
    if first is None:
        return 0.0
    frame = b[i:i + 2048]
    k = max(frame.find(b"Xing", 0, 64), frame.find(b"Info", 0, 64))
    if k <= 0:
        return 0.0
    delay = 576                                                   # LAME's usual encoder delay
    for enc in (b"LAME", b"Lavc", b"Lavf"):
        j = frame.find(enc, k, k + 200)
        if j > 0 and j + 24 <= len(frame):
            x = frame[j + 21:j + 24]
            delay = (x[0] << 4) | (x[1] >> 4)
            break
    length, samples, rate, mode = first
    nxt = _mp3_frame(b[i + length:i + length + 4])
    extra = samples if nxt is not None and nxt[3] == mode else 0
    return (delay + MP3_DECODER_DELAY + extra) / rate


def _kick_rise(audio: np.ndarray) -> np.ndarray:
    """How fast the kick band (40-120 Hz) gets louder, in dB per ms, at KICK_RATE: peaks at each kick's attack."""
    import essentia.standard as es
    x = es.LowPass(cutoffFrequency=120, sampleRate=SR)(es.HighPass(cutoffFrequency=40, sampleRate=SR)(audio))
    x = x.astype(np.float64) ** 2
    c = np.concatenate([[0.0], np.cumsum(x)])
    w = 88                                                           # 2 ms RMS
    rms = np.sqrt(np.maximum(c[w:] - c[:-w], 0) / w)                 # rms[i]: samples i .. i+w-1
    rms = np.concatenate([np.zeros(w // 2), rms])                     # now centred on its own sample
    db = 20 * np.log10(rms[::KICK_STEP][: len(audio) // KICK_STEP] + 1e-7)
    k = 4                                                            # ~1 ms
    rise = np.zeros(len(db), np.float32)
    rise[k // 2: len(db) - k + k // 2] = db[k:] - db[:-k]
    return rise


def _click_rise(audio: np.ndarray) -> np.ndarray:
    """Like _kick_rise, above 2 kHz: peaks at the click that starts each kick (and at hats, claps...)."""
    import essentia.standard as es
    x = es.HighPass(cutoffFrequency=2000, sampleRate=SR)(audio).astype(np.float64) ** 2
    c = np.concatenate([[0.0], np.cumsum(x)])
    w = 88
    rms = np.concatenate([np.zeros(w // 2), np.sqrt(np.maximum(c[w:] - c[:-w], 0) / w)])
    db = 20 * np.log10(rms[::KICK_STEP][: len(audio) // KICK_STEP] + 1e-7)
    k = 4
    rise = np.zeros(len(db), np.float32)
    rise[k // 2: len(db) - k + k // 2] = db[k:] - db[:-k]
    return rise


CLICK_BACK, CLICK_FWD = 0.09, 0.015      # where to look for the click: up to 90 ms before each beat, 15 ms after
REFIT_ON_CLICKS = True


def _refit_on_clicks(click: np.ndarray, g: Grid, duration: float, whole: bool) -> Grid | None:
    """The tempo and position once more, from the clicks (precise to about 1.5 ms, so far tighter than the kick
    band's rise): a straight line through click time against beat number, dropping clicks that don't fit. For
    electronic music, a whole (or half) number wins when the clicks sit as tightly on it; otherwise the measured
    tempo stays, so an edit really at 98.04 doesn't drift off a 98.00 grid. None when the clicks aren't clear
    enough to trust (then the grid stays as it was)."""
    beats = g.beats(0.5, duration - 0.5)
    if len(beats) < 64:
        return None
    per0 = g.period
    c0, per = g.start, g.period
    for radius in (min(0.02, 0.12 * per0), min(0.01, 0.08 * per0)):
        st, at = _kick_at(click, c0 + per * np.round((beats - g.start) / per0), radius)
        ok = ~np.isnan(st)
        if ok.sum() < 64:
            return None
        clear = ok & (st >= max(3.0, float(np.nanpercentile(st, 50)) * 0.7))
        n = np.round((beats - g.start) / per0)[clear]
        y = at[clear]
        if len(y) < 48:
            return None
        keep = np.ones(len(n), bool)
        for _ in range(5):
            A = np.vstack([np.ones(keep.sum()), n[keep]]).T
            (c0, per), *_ = np.linalg.lstsq(A, y[keep], rcond=None)
            res = y - (c0 + per * n)
            mad = float(np.median(np.abs(res[keep] - np.median(res[keep])))) + 1e-9
            new = np.abs(res - np.median(res[keep])) < max(0.002, 4 * 1.4826 * mad)
            if new.sum() < 32 or np.all(new == keep):
                break
            keep = new
        if keep.sum() < 32 or keep.sum() < 0.35 * len(beats) or abs(per / per0 - 1) > 0.003:
            return None
    rms = float(np.sqrt(np.mean(res[keep] ** 2)))
    if rms > 0.006:
        return None
    if whole:
        for step in (1.0, 0.5):
            bpm = round(60.0 / per / step) * step
            p2 = 60.0 / bpm
            if abs(p2 - per) / per > 0.003:
                continue
            c2 = float(np.median(y[keep] - p2 * n[keep]))
            r2 = float(np.sqrt(np.mean((y[keep] - (c2 + p2 * n[keep])) ** 2)))
            if r2 <= rms * 1.3 + 0.0007:
                c0, per = c2, p2
                break
    return Grid(c0, per, g.rms, int(keep.sum()), g.score)


def _click_snap(click: np.ndarray, g: Grid, duration: float) -> float:
    """How far to move the grid (seconds) so its beats sit on the kicks' clicks: the median of the steepest
    click near each beat, where the click is clear, when at least 30% of them agree to 4 ms. Else 0."""
    beats = g.beats(1.0, duration - 1.0)
    if len(beats) < 32:
        return 0.0
    back = min(CLICK_BACK, 0.3 * g.period)
    i0 = np.round((beats - back) * KICK_RATE).astype(int)
    n = int(round((back + CLICK_FWD) * KICK_RATE))
    ok = (i0 >= 0) & (i0 + n < len(click))
    if ok.sum() < 32:
        return 0.0
    win = click[i0[ok][:, None] + np.arange(n)[None, :]]
    j = win.argmax(1)
    st = win[np.arange(len(j)), j]
    rel = (i0[ok] + j) / KICK_RATE - beats[ok]
    clear = st >= max(3.0, float(np.percentile(st, 50)) * 0.7)
    if clear.sum() < 16:
        return 0.0
    med = float(np.median(rel[clear]))
    if np.mean(np.abs(rel[clear] - med) < 0.004) < 0.3:
        return 0.0
    return med


PHASE_BANDS = ((30, 90), (90, 200), (200, 1500), (1500, 6000), (6000, 16000))


def _band_envelopes(audio: np.ndarray) -> np.ndarray:
    """Per band in PHASE_BANDS: level (dB, 2 ms RMS) at KICK_RATE. Rows: bands."""
    import essentia.standard as es
    out = []
    for lo_hz, hi_hz in PHASE_BANDS:
        x = es.HighPass(cutoffFrequency=lo_hz, sampleRate=SR)(audio)
        x = es.LowPass(cutoffFrequency=hi_hz, sampleRate=SR)(x).astype(np.float64) ** 2
        c = np.concatenate([[0.0], np.cumsum(x)])
        rms = np.concatenate([np.zeros(44), np.sqrt(np.maximum(c[88:] - c[:-88], 0) / 88)])
        out.append(20 * np.log10(rms[::KICK_STEP][: len(audio) // KICK_STEP] + 1e-7))
    return np.array(out, np.float32)


def groove_features(env: np.ndarray, beats: np.ndarray, period: float) -> np.ndarray:
    """The groove around each candidate beat: for the grid shifted by 0, 1/4, 1/2 and 3/4 of a beat, how hard
    each band in PHASE_BANDS hits (its level jump) at the beat and at each 16th after it, and how much those
    hits alternate from one beat to the next (kick, snare, kick, snare: true beats alternate, the 'ands' between
    them carry hats that don't). Centred across the four. Shape (4, bands * 4 * 2)."""
    r = int(round(0.010 * KICK_RATE))
    back = int(round(0.025 * KICK_RATE))
    beats = beats[beats > 0.05]
    if len(beats) > 512:                         # consecutive beats (they alternate), from the middle
        s = (len(beats) - 512) // 2
        beats = beats[s:s + 512]
    if len(beats) % 2:
        beats = beats[:-1]
    F = []
    for q in (0.0, 0.25, 0.5, 0.75):
        row = []
        for k in range(4):
            idx = np.round((beats + (q + k / 4) * period) * KICK_RATE).astype(int)
            good = (idx - back >= 0) & (idx + r < env.shape[1])
            idx = np.where(good, idx, back)
            win = idx[:, None] + np.arange(-r, r + 1)[None, :]
            hit = np.maximum(env[:, win].max(axis=2) - env[:, idx - back], 0)    # bands x beats
            hit = np.where(good[None, :], hit, np.nan)
            even, odd = np.nanmean(hit[:, 0::2], 1), np.nanmean(hit[:, 1::2], 1)
            row += [np.nan_to_num((even + odd) / 2), np.nan_to_num(np.abs(even - odd))]
        F.append(np.concatenate(row))
    F = np.array(F)
    return F - F.mean(0)


def phase_features(env: np.ndarray, beats: np.ndarray, period: float, rise: np.ndarray | None = None) -> np.ndarray:
    """For the grid shifted by 0, 1/4, 1/2 and 3/4 of a beat: per band, the level and the jump in level around
    the beats, and (with `rise`) how sharply the kick band attacks there. Centred across the four, so only the
    differences between them count. Shape (4, 2 * bands [+ 2])."""
    r = int(round(0.010 * KICK_RATE))
    k = 4 * 4                                                        # ~4 ms
    F = []
    for q in (0.0, 0.25, 0.5, 0.75):
        idx = np.round((beats + q * period) * KICK_RATE).astype(int)
        idx = idx[(idx - r - k >= 0) & (idx + r < env.shape[1])]
        win = idx[:, None] + np.arange(-r, r + 1)[None, :]
        lvl = env[:, win].max(axis=2)                                 # bands x beats
        before = env[:, idx - r - k]
        row = [np.median(lvl, 1), np.median(lvl - before, 1)]
        if rise is not None:
            ri = idx[idx + r < len(rise)]
            att = rise[ri[:, None] + np.arange(-r, r + 1)[None, :]].max(axis=1)
            row.append(np.array([np.median(att), np.mean(att > 3)]))
        F.append(np.concatenate(row))
    F = np.array(F)
    return F - F.mean(0)


def _kick_at(rise: np.ndarray, beats: np.ndarray, radius: float) -> tuple[np.ndarray, np.ndarray]:
    """For each beat: the steepest kick-band rise within `radius` (dB/ms) and where it is (seconds)."""
    r = int(round(radius * KICK_RATE))
    idx = np.round(beats * KICK_RATE).astype(int)
    ok = (idx - r >= 0) & (idx + r < len(rise))
    idx = idx[ok]
    win = rise[idx[:, None] + np.arange(-r, r + 1)[None, :]]
    j = np.argmax(win, axis=1)
    strength = np.full(len(beats), np.nan)
    at = np.full(len(beats), np.nan)
    strength[ok] = win[np.arange(len(idx)), j]
    at[ok] = (idx - r + j) / KICK_RATE
    return strength, at


# Weights over phase_features(): which quarter of the beat the beat is on. Fitted on 584 tracks against
# rekordbox's grids (five-fold cross-validated: 90% right on its own; it only overrides the fitted grid when
# it is sure, see PHASE_MARGIN). The 200-1500 Hz level counts most: a kick's body and click.
PHASE_W = np.array([-0.0359, 0.1117, 0.831, 0.1817, 0.0177, 0.0993, -0.0016, -0.0266, 0.1921, 0.0248])
PHASE_MARGIN = 0.7
LOOSE_RMS = 0.015              # an attack fit looser than this (seconds) may lock to a nearby whole BPM


def _choose_quarter(g: Grid, rise: np.ndarray, env: np.ndarray, t1: float) -> float:
    """Which quarter of the beat (0, 1/4, 1/2, 3/4 of a beat later) the real beat is on, for a grid fitted to
    the onsets but not yet moved onto the kicks. The chooser (grid_models.PHASE) was fitted on exactly this
    situation: the engine's own grid at this step, against where rekordbox's beats fall."""
    allb = g.beats(0.5, t1 - 0.5)
    n = len(allb)
    mid = allb[n // 10: n - n // 10]
    if len(mid) < 16:
        return 0.0
    sel = mid if len(mid) <= 400 else mid[np.linspace(0, len(mid) - 1, 400).astype(int)]
    F = phase_features(env, sel, g.period, rise)
    m = getattr(_GM, "PHASE", None) if _GM else None
    if m is not None and len(m["sd"]) > F.shape[1]:                     # a chooser fitted with the groove
        F = np.hstack([F, groove_features(env, mid, g.period)])
    sc = _model_scores("phase", F, PHASE_W)
    k = int(np.argmax(sc))
    return (0.0, 0.25, 0.5, 0.75)[k] if k and sc[k] - sc[0] > PHASE_MARGIN else 0.0


def _align_to_kicks(g: Grid, rise: np.ndarray, env: np.ndarray, t0: float, t1: float, after: float,
                    choose: bool = True) -> Grid:
    """Put the grid on the kicks: first (with `choose`) the right quarter of the beat (a grid can lock onto the
    offbeat bass or a 16th), then exactly `after` seconds after the kicks' attacks."""
    beats = g.beats(t0 + 0.1, t1 - 0.1)
    if len(beats) < 16:
        return g
    if choose:
        q = _choose_quarter(g, rise, env, t1)
        if q:
            g = Grid(g.start + q * g.period, g.period, g.rms, g.inliers, g.score)
            beats = beats + q * g.period
    if len(beats) > 400:
        beats = beats[np.linspace(0, len(beats) - 1, 400).astype(int)]
    # exact place: the median kick attack near each beat, where the kick is clear
    st, at = _kick_at(rise, beats, 0.025)
    clear = st >= max(1.5, np.nanpercentile(st, 60) * 0.6) if np.any(~np.isnan(st)) else np.zeros(len(st), bool)
    if clear.sum() >= 12:
        d = at[clear] - beats[clear]
        g = Grid(g.start + float(np.median(d)) + after, g.period, g.rms, g.inliers, g.score)
    return g


def _refine_with_attacks(g: Grid, rise: np.ndarray, duration: float, after: float, whole: bool,
                         notes: list[str]) -> Grid:
    """Fit the beat length and position again through the kicks' attacks (a straight line through attack time
    against beat number, dropping hits that don't fit), then, for electronic music, lock the BPM to the nearest
    whole or half number when the kicks sit as tightly on that. A loose 10 ms fit can leave the BPM a little off
    (130.16 for 130), which drifts by a beat over a long track; the attacks are measured to 0.25 ms."""
    beats = g.beats(0.2, duration - 0.2)
    if len(beats) < 48:
        return g
    st, at = _kick_at(rise, beats, min(0.03, 0.12 * g.period))
    ok = ~np.isnan(st)
    if ok.sum() < 48:
        return g
    clear = ok & (st >= max(1.5, float(np.nanpercentile(st, 50)) * 0.6))
    if clear.sum() < 32:
        return g
    n = np.round((beats - g.start) / g.period)[clear]
    y = at[clear]
    keep = np.ones(len(n), bool)
    for _ in range(4):
        A = np.vstack([np.ones(keep.sum()), n[keep]]).T
        (c0, per), *_ = np.linalg.lstsq(A, y[keep], rcond=None)
        res = y - (c0 + per * n)
        mad = float(np.median(np.abs(res[keep] - np.median(res[keep])))) + 1e-9
        new = np.abs(res - np.median(res[keep])) < max(0.004, 4 * 1.4826 * mad)
        if new.sum() == keep.sum() and np.all(new == keep):
            break
        if new.sum() < 32:
            break
        keep = new
    if not (0.995 * g.period < per < 1.005 * g.period):
        return g                                          # a different tempo altogether: leave it to the fit
    rms = float(np.sqrt(np.mean(res[keep] ** 2)))
    best = (c0, per, rms)
    if whole:
        for step in (1.0, 0.5):
            bpm = round(60.0 / per / step) * step
            p2 = 60.0 / bpm
            if abs(p2 - per) / per > 0.004:
                continue
            c2 = float(np.median(y[keep] - p2 * n[keep]))
            r2 = float(np.sqrt(np.mean((y[keep] - (c2 + p2 * n[keep])) ** 2)))
            if r2 <= rms * 1.5 + 0.002:                   # music made on a grid: whole numbers win ties
                best = (c2, p2, r2)
                break
    c0, per, rms = best
    # a loose fit (over 15 ms: weak or busy kicks, hip hop edits) within 0.35 BPM of a whole number: music made on
    # a grid is almost always at the whole number, and a BPM a little off drifts by a beat over the track. The
    # beat in the middle of the track keeps its place, so what error is left splits between the two ends.
    target = round(60.0 / per)
    if whole and rms > LOOSE_RMS and abs(60.0 / per - target) <= 0.35 and abs(60.0 / per - target) > 0.004:
        p2 = 60.0 / target
        mid = float(np.median(n[keep]))
        c0, per = c0 + per * mid - p2 * mid, p2
    # beat 0 of the old numbering sits at c0 (attack) + after. The fit shown to people stays the onset fit's:
    # attack times scatter more (a kick's click and its body can both be the steepest rise), so their spread
    # is only used above, to tell a loose fit.
    return Grid(c0 + after, per, g.rms, int(keep.sum()), g.score)


# ------------------------------------------------------------- downbeats
def bar_features(beats: np.ndarray, period: float, low: np.ndarray, flux: np.ndarray,
                 bands: np.ndarray) -> np.ndarray | None:
    """For each of the 4 beats a bar could start on: how much changes there (the low end, the sound, new hits),
    comparing 1, 2, 4 and 8 bars before with as many after (phrases start on bar 1, so the big changes land
    there), and how hard the low end and new sounds hit on it. Centred across the four. Shape (4, 22)."""
    n = len(beats)
    if n < 48:
        return None
    fr = np.clip((beats * FPS).astype(int), 0, len(low) - 1)
    per = max(1, int(period * FPS))
    lvl = np.array([low[f:f + per].mean() for f in fr])
    spec = np.array([bands[f:f + per].mean(0) for f in fr])
    hit = _env_at(flux, beats, 0.0) + _env_at(flux, beats + 0.01, 0.0)
    cl, cs = np.cumsum(np.concatenate([[0.0], np.log(lvl + 1e-9)])), np.vstack([np.zeros(spec.shape[1]), np.cumsum(spec, 0)])
    rows = []
    for i in range(16, n - 16):
        r = []
        for w in (4, 8, 16, 32):
            wb, wa = min(w, i), min(w, n - i)              # near the edges, as much as there is
            r.append(abs((cl[i + wa] - cl[i]) / wa - (cl[i] - cl[i - wb]) / wb))
            r.append(float(np.linalg.norm((cs[i + wa] - cs[i]) / wa - (cs[i] - cs[i - wb]) / wb)))
        same_spot = np.median([hit[i - 8], hit[i - 4], hit[i + 4], hit[i + 8]])
        r += [max(0.0, hit[i] - same_spot), hit[i], np.log(lvl[i] + 1e-9)]
        rows.append(r)
    R = np.array(rows)
    R = (R - R.mean(0)) / (R.std(0) + 1e-9)
    ph = np.arange(16, n - 16) % 4
    F = []
    for q in range(4):
        m = R[ph == q]
        F.append(np.concatenate([m.mean(0), (np.maximum(m, 0) ** 2).mean(0)]))
    F = np.array(F)
    return F - F.mean(0)


# Weights over bar_features(): which beat starts the bar. Fitted on 584 tracks against rekordbox's bar 1
# (five-fold cross-validated: 87% the same, against 70% for the hand-made rules in _bar_phase_rules).
BAR_W = np.array([-2.5119, 0.6451, -1.1997, 8.4066, -3.9024, 16.9985, 2.2132, -0.6221, 0.6586, 1.391, 1.7235, 2.1758, 5.4847, -0.1852, -3.8974, 0.1271, -0.1665, 1.7304])


def _bar_phase(g: Grid, t0: float, t1: float, low: np.ndarray, flux: np.ndarray, bands: np.ndarray):
    """Which beat (0-3, counted from the grid's beat 0) starts the bars, and how sure (0-1)."""
    beats = g.beats(t0, t1)
    F = bar_features(beats, g.period, low, flux, bands)
    if F is None:
        return _bar_phase_rules(g, t0, t1, low, flux, bands)
    first = g.index(beats[0])
    sc = _model_scores("bar", F, BAR_W)
    q = int(np.argmax(sc))
    p = np.exp(sc - sc.max()); p /= p.sum()
    return (first + q) % 4, float(p[q] - np.sort(p)[-2])


def _bar_phase_rules(g: Grid, t0: float, t1: float, low: np.ndarray, flux: np.ndarray, bands: np.ndarray):
    """Which beat (0-3, counted from the grid's beat 0) starts the bars, and how sure (0-1).

    Only changes that break the bar's repeating pattern count: an element coming in or dropping out, a new
    chord or bass note, a crash. Claps on 2 and 4 repeat every bar, so they cancel out."""
    beats = g.beats(t0, t1)
    if len(beats) < 32:
        return None, 0.0
    idx = np.array([g.index(b) for b in beats])
    fr = np.clip((beats * FPS).astype(int), 0, len(low) - 1)
    per = max(1, int(g.period * FPS))
    lvl = np.array([low[f:f + per].mean() for f in fr])                         # low end over each beat
    spec = np.array([bands[f:f + per].mean(0) for f in fr])                       # sound over each beat
    hit = _env_at(flux, beats, 0.0) + _env_at(flux, beats + 0.01, 0.0)            # new sounds at each beat
    jump, sjump, crash = np.zeros(len(beats)), np.zeros(len(beats)), np.zeros(len(beats))
    # skip the first and last 2 bars: next to a tempo change they hold the other tempo's beats
    for i in range(8, len(beats) - 8):
        # one bar before vs one bar after: both hold every beat of the pattern once, so only real changes show
        before, after = lvl[i - 4:i].mean(), lvl[i:i + 4].mean()
        jump[i] = abs(np.log((after + 1e-9) / (before + 1e-9)))
        sjump[i] = np.linalg.norm(spec[i:i + 4].mean(0) - spec[i - 4:i].mean(0))
        if 8 <= i < len(beats) - 8:
            same_spot = np.median([hit[i - 8], hit[i - 4], hit[i + 4], hit[i + 8]])
            crash[i] = max(0.0, hit[i] - same_spot)
    nz = lambda v: v / (np.percentile(v[v > 0], 90) + 1e-9) if np.any(v > 0) else v   # noqa: E731
    total = nz(jump) + nz(sjump) + 0.7 * nz(crash)
    # the biggest changes matter most: phrase starts (every 4/8/16 bars) are always on bar 1
    total = total ** 2
    scores = np.zeros(4)
    for i in range(len(beats)):
        scores[idx[i] % 4] += total[i]
    best = int(np.argmax(scores))
    srt = np.sort(scores)
    conf = float((srt[-1] - srt[-2]) / (srt[-1] + 1e-9))
    return best, conf


# ----------------------------------------------------------- boundaries
def analyze(path: str, options: dict | None = None) -> dict:
    """Analyze one file. Runs in a worker process."""
    import essentia
    import essentia.standard as es
    essentia.log.infoActive = False
    essentia.log.warningActive = False
    o = normalize_options(options)
    filefinder.must_be_here(path)
    audio = es.MonoLoader(filename=path, sampleRate=SR)()
    duration = len(audio) / SR
    out: dict = {"duration": round(duration, 2), "mode": o["mode"], "engine": ENGINE_VERSION}
    if duration < 5:
        raise ValueError("The file is too short to analyze")

    if o["bpm_grid"]:
        try:
            out.update(_grid(audio, o))
            out["rb_shift"] = round(mp3_trim(path), 4)
        except NoBeat as e:                 # still worth giving the key and energy
            out["grid_notes"] = [str(e)]
    if (o["phrase"] and out.get("sections")) or o["vocal"]:
        import structure
        # vocals don't need the grid: without one, 2-second steps stand in for bars
        secs = out.get("sections") or [{"start": 0.0, "bpm": 120.0, "beat": 1}]
        out.update(structure.analyze(audio, secs, duration, want_phrases=o["phrase"] and bool(out.get("sections")),
                                     want_vocals=o["vocal"]))
    if o["key"]:
        key, scale, strength = es.KeyExtractor(profileType="edma")(audio)
        name = f"{key}{'m' if scale == 'minor' else ''}"
        from analysis import to_camelot
        out.update(key=name, camelot=to_camelot(name), key_strength=round(float(strength), 2))
    if o["energy"]:
        from analysis import energy_of
        bpm = out.get("bpm")
        if not bpm:
            bpm = float(es.RhythmExtractor2013(method="degara")(audio)[0])
        out["energy"] = energy_of(audio, bpm)
    return out


def _signals(audio: np.ndarray) -> dict:
    """The onset signals everything below works from (100 frames a second)."""
    lp = _lowpass(audio, 130.0)
    low_e = _band_energy(lp)
    kick = _norm(_rise(low_e))
    flux, bands = _spectral_flux(audio)
    flux = _norm(flux)
    n = min(len(kick), len(flux))
    kick, flux, low_e, bands = kick[:n], flux[:n], low_e[:n], bands[:n]
    return {"lp": lp, "low_e": low_e, "kick": kick, "flux": flux, "bands": bands, "n": n,
            "onset": 0.6 * kick + 0.4 * flux}


TEMPO_RATIOS = (0.5, 2 / 3, 0.75, 1.0, 4 / 3, 1.5, 2.0)
# Weights over tempo_candidates()'s features: which related tempo is the track's. Fitted on 577 tracks against
# the tempos rekordbox gave them (five-fold cross-validated: 97% the same, against 80% before).
TEMPO_W = np.array([1.4211, 0.7476, 0.9969, 0.4915, 1.5063, 1.3724, 2.8307, 1.0669, 0.9482, -3.1152])


def _acf(x: np.ndarray, max_lag: int) -> np.ndarray:
    x = x - x.mean()
    nfft = 1 << int(np.ceil(np.log2(2 * len(x))))
    f = np.fft.rfft(x, nfft)
    a = np.fft.irfft(f * np.conj(f), nfft)[:max_lag]
    return a / (a[0] + 1e-12)


def tempo_candidates(sig: dict, bpm: float, lo: float, hi: float) -> tuple[list[float], np.ndarray]:
    """The tempos related to `bpm` (half, 2/3, 3/4, itself, 4/3, 3/2, double) inside the range, and for each:
    how strongly the kick and the other sounds repeat at its beat, at two beats and at half a beat, and how
    sharply they fold onto one place in its beat."""
    cands = [round(bpm * r, 3) for r in TEMPO_RATIOS if lo - 0.5 <= bpm * r <= hi + 0.5]
    F = []
    acfs = {k: _acf(sig[k], int(FPS * 4)) for k in ("kick", "flux")}
    for c in cands:
        L = 60.0 * FPS / c
        row = []
        for k in ("kick", "flux"):
            a = acfs[k]
            at = lambda lag: float(np.interp(lag, np.arange(len(a)), a, right=0.0))  # noqa: E731
            env = sig[k]
            ph = (np.arange(len(env)) % L) / L
            prof = np.bincount(np.minimum((ph * 16).astype(int), 15), weights=env, minlength=16)
            row += [at(L), at(2 * L), at(L / 2), float(prof.max() / (prof.mean() + 1e-9))]
        x = np.log2(c / 120.0)
        F.append(row + [x, x * x])
    return cands, np.array(F)


def _grid(audio: np.ndarray, o: dict) -> dict:
    duration = len(audio) / SR
    lo, hi, fine = float(o["min_bpm"]), float(o["max_bpm"]), o["high_precision"]
    sig = _signals(audio)
    lp, low_e, kick, flux, bands, n, onset = (sig[k] for k in ("lp", "low_e", "kick", "flux", "bands", "n", "onset"))

    centres, bpms, scores, rel = _local_tempo(onset, lo, hi)
    reliable = rel >= max(0.12, 0.45 * np.percentile(rel, 75))
    # per frame: how clear the beat is around it (1 in the track's clearest parts, falling off steeply, so a
    # vague intro or breakdown can't outvote the main beat)
    clear = np.clip(rel / (np.percentile(rel, 90) + 1e-9), 0.0, 1.0) ** 3
    clarity = np.interp(np.arange(n) / FPS, centres, np.maximum(clear, 0.02))
    if reliable.sum() < 3:
        reliable = rel >= np.percentile(rel, 50)
    notes: list[str] = []

    # --- the track's tempo. Every clear window votes; a track edited from two songs has two tempos, and
    # each candidate is fitted only where the windows agree with it, so the one covering most of the track wins
    total = (scores[reliable] * rel[reliable, None]).sum(0)
    win_bpm = bpms[np.argmax(scores, axis=1)]
    roughs = [float(bpms[int(np.argmax(total))])]
    rv = win_bpm[reliable]
    for b in sorted(set(rv.round(2)), key=lambda b: -np.sum(np.abs(rv / b - 1) < 0.012)):
        votes = np.sum(np.abs(rv / b - 1) < 0.012)
        if len(roughs) == 3 or votes < 0.25 * len(rv):
            break
        if all(abs(b / r - 1) > 0.012 for r in roughs):
            roughs.append(float(np.median(rv[np.abs(rv / b - 1) < 0.012])))

    def agree_weight(r: float) -> np.ndarray:
        ratio = win_bpm / r
        ok = np.any([np.abs(ratio - m) < 0.02 for m in (0.5, 1.0, 2.0)], axis=0) | ~reliable
        return clarity * np.interp(np.arange(n) / FPS, centres, np.where(ok, 1.0, 0.02))

    # --- fit one grid (on the kick when it carries the beat, else on all onsets)
    def coverage(bpm: float) -> int:      # clear windows at this tempo (or half / double it)
        ratio = rv / bpm
        return int(np.sum(np.any([np.abs(ratio - m) < 0.02 for m in (0.5, 1.0, 2.0)], axis=0)))

    best = None
    for r in roughs:
        weight = agree_weight(r) if len(roughs) > 1 else clarity
        cand = None
        # the rough tempo is on a 0.25 BPM grid: start the fit from a few neighbours and keep the best
        for env in (kick, onset):
            for start_bpm in (r, r - 0.25, r + 0.25, r - 0.5, r + 0.5):
                g = _fit(env, 0.0, duration, start_bpm, fine, weight)
                # inside the BPM range you picked, and a real beat: enough kicks on it, sitting tight
                if g is None or not (lo - 0.05 <= g.bpm <= hi + 0.05) or g.inliers < 12 or g.rms > 0.03:
                    continue
                if cand is None or g.score > cand[3] * (1.15 if env is not cand[1] else 1.0):
                    cand = (g, env, weight, g.score)
        # between tempos: the one that covers most of the track
        if cand and (best is None or coverage(cand[0].bpm) > coverage(best[0].bpm)):
            best = cand
    if best is None:
        raise NoBeat(f"No steady beat between {lo:g} and {hi:g} BPM, so no grid.")
    g, env, weight, _ = best

    # --- which of the related tempos (half, double, 2/3, 3/2...) the track is counted in
    cands, cf = tempo_candidates(sig, g.bpm, lo, hi)
    want = cands[int(np.argmax(_model_scores("tempo", cf, TEMPO_W)))] if cands else g.bpm
    if abs(want / g.bpm - 1) > 0.01:
        alt = None
        for env2 in (kick, onset):
            for start_bpm in (want, want - 0.25, want + 0.25):
                g2 = _fit(env2, 0.0, duration, start_bpm, fine, clarity)
                if g2 is None or not (lo - 0.05 <= g2.bpm <= hi + 0.05) or g2.inliers < 12 or g2.rms > 0.03 \
                        or abs(g2.bpm / want - 1) > 0.01:
                    continue
                if alt is None or g2.score > alt[2]:
                    alt = (g2, env2, g2.score)
        if alt:
            g, env, weight = alt[0], alt[1], clarity
    g = _snap_bpm(env, g, 0.0, duration, reach=0.35 if o["mode"] == "electronic" else 0.06, weight=weight)

    # parts of the track at another tempo (an edit, a mashup, an intro at another speed): the grid stays on
    # the main tempo, so say so
    ratio = win_bpm[reliable] / g.bpm
    other = ~np.any([np.abs(ratio - m) < 0.02 for m in (0.5, 2 / 3, 0.75, 1.0, 4 / 3, 1.5, 2.0)], axis=0)
    if reliable.sum() >= 8 and other.mean() > 0.2:
        main = f"{g.bpm:.2f}".rstrip("0").rstrip(".")
        notes.append(f"Parts of this track seem to be at another tempo; the grid follows its main tempo "
                     f"({main} BPM). Check those parts.")

    # --- onto the kicks: the right part of the beat, then exactly where the kicks' attacks are (to the 0.25 ms
    # with high precision, else to the 10 ms frame). Bar 1 below compares the grid with onset signals that peak
    # a little after the attack, so it uses the grid from before this step, moved by whole quarter beats only.
    before = g
    rise, benv, click = _kick_rise(audio), _band_envelopes(audio), _click_rise(audio)
    g = _align_to_kicks(g, rise, benv, 0.0, duration, AFTER_ATTACK)
    shift = g.start - before.start
    quarter = round(shift / g.period * 4) / 4 * g.period
    small = shift - quarter                              # attack vs where the onset signals peak
    # the tempo once more, from the kicks' attacks themselves (0.25 ms) rather than the 10 ms onset signals
    g2 = _refine_with_attacks(g, rise, duration, AFTER_ATTACK, o["mode"] == "electronic", notes)
    # once more on the kicks, at the (possibly new) tempo: the beat's quarter is chosen again here, where the grid
    # already sits on the attacks, which is the situation the chooser was fitted on (rekordbox's beats)
    if abs(g2.period - g.period) / g.period > 2e-5:
        # a new tempo: the old one may have slid off the kicks along the track, so find the beat's place again
        # over the whole track, at the new tempo
        g2 = _align_to_kicks(g2, rise, benv, 0.0, duration, AFTER_ATTACK)
    g = g2
    if not fine:
        g = Grid(round(g.start * FPS) / FPS, g.period, g.rms, g.inliers, g.score)
    shift = small
    g = Grid(g.start - small, g.period, g.rms, g.inliers, g.score)
    # last, onto the kicks' click: rekordbox's beats sit on the sharp high-frequency start of the kick (within
    # ±1.5 ms on most of 557 tracks), while the low end can rise later (long or distorted kicks, a bass rising
    # under the kick). Only when the clicks agree, so hi-hats between the beats don't pull the grid.
    shift += _click_snap(click, Grid(g.start + shift, g.period), duration)
    if fine and REFIT_ON_CLICKS:
        gc = _refit_on_clicks(click, Grid(g.start + shift, g.period, g.rms, g.inliers, g.score), duration,
                              o["mode"] == "electronic")
        if gc is not None:
            g = Grid(gc.start - shift, gc.period, g.rms, g.inliers, g.score)
    phase, conf = _bar_phase(g, 0.0, duration, low_e, flux, bands)
    if phase is None:
        phase, conf = 0, 0.0

    # the grid reaches back to the first beat in the file
    first = g.start + shift
    first -= math.floor(first / g.period + 1e-9) * g.period
    beat_in_bar = (g.index(first - shift) - phase) % 4 + 1
    bpm = round(g.bpm, 2)
    downbeat = first + ((5 - beat_in_bar) % 4) * g.period
    if g.rms > 0.02:
        notes.append("The beat isn't very steady; check the grid.")
    if conf < 0.05:
        notes.append("Bar 1 was hard to tell; check the downbeat.")
    section = {"start": round(first, 4), "end": round(duration, 3), "bpm": bpm, "beat": int(beat_in_bar),
               "fit_ms": round(g.rms * 1000, 1), "bar_confidence": round(float(conf), 2), "reason": None}
    return {"bpm": bpm, "bpm_min": bpm, "bpm_max": bpm, "sections": [section], "variable": False,
            "downbeat": round(downbeat, 4), "grid_notes": notes}


def beat_times(sections: list[dict], duration: float) -> list[tuple[float, int]]:
    """Every beat as (time, beat in bar 1-4), from analyze()'s sections."""
    out = []
    for i, s in enumerate(sections):
        end = sections[i + 1]["start"] if i + 1 < len(sections) else duration
        p = 60.0 / s["bpm"]
        t, b = s["start"], s["beat"]
        while t < end - 1e-6:
            out.append((round(t, 4), b))
            t += p
            b = b % 4 + 1
    return out
