"""Waveform for the Analyze tab's player: per 10 ms, the peak level and how much of it is low, mid and high
(rekordbox-style colour waveform). Small enough to send whole: 4 bytes per 10 ms, ~120 KB for 5 minutes."""
from __future__ import annotations

import base64
import threading
from collections import OrderedDict

import numpy as np

import filefinder

SR = 44100
FPS = 100
HOP = SR // FPS
N_FFT = 1024
_cache: OrderedDict = OrderedDict()
_lock = threading.Lock()


def _compute(path: str) -> tuple[dict, np.ndarray]:
    """The waveform the player draws, and the attack signal snap() looks for kicks in."""
    import beatgrid
    import essentia
    import essentia.standard as es
    essentia.log.infoActive = False
    essentia.log.warningActive = False
    filefinder.must_be_here(path)
    audio = es.MonoLoader(filename=path, sampleRate=SR)()
    n = len(audio) // HOP
    if n < 2:
        raise ValueError("The file is too short")
    frames = audio[:n * HOP].reshape(n, HOP)
    peak = np.abs(frames).max(1)
    # bands from an FFT every 10 ms
    pad = np.pad(audio, (N_FFT // 2, N_FFT))
    freqs = np.fft.rfftfreq(N_FFT, 1 / SR)
    lo_b, hi_b = np.searchsorted(freqs, 200), np.searchsorted(freqs, 2500)
    win = np.hanning(N_FFT).astype(np.float32)
    bands = np.zeros((n, 3), np.float32)
    step = 4096
    for s in range(0, n, step):
        m = min(step, n - s)
        fr = np.lib.stride_tricks.as_strided(pad[s * HOP:], shape=(m, N_FFT),
                                             strides=(pad.strides[0] * HOP, pad.strides[0]))
        p = np.abs(np.fft.rfft(fr * win, axis=1))
        bands[s:s + m, 0] = p[:, 1:lo_b].sum(1)
        bands[s:s + m, 1] = p[:, lo_b:hi_b].sum(1)
        bands[s:s + m, 2] = p[:, hi_b:].sum(1) * 1.6      # highs carry less energy: lift them so they show
    share = bands / (bands.sum(1, keepdims=True) + 1e-9)
    ref = np.percentile(peak, 99.5) + 1e-9

    def b64(x):
        return base64.b64encode(np.clip(np.round(x * 255), 0, 255).astype(np.uint8).tobytes()).decode()

    # 15 s of loudness in 1 ms steps, for the player to line up the browser's decoding of the file with this
    # one (decoders can start a file a few ms apart; the grid is on this timeline)
    dur = len(audio) / SR
    t0 = max(0.0, min(max(10.0, dur * 0.25), dur - 16.0))
    k = np.arange(15000)
    edges = np.round((t0 + np.append(k, 15000) / 1000.0) * SR).astype(int)
    edges = np.minimum(edges, len(audio))
    c = np.concatenate([[0.0], np.cumsum(audio.astype(np.float64) ** 2)])
    rms = np.sqrt(np.maximum(c[edges[1:]] - c[edges[:-1]], 0) / np.maximum(edges[1:] - edges[:-1], 1))
    env = np.clip((20 * np.log10(rms + 1e-9) + 80) / 80, 0, 1)
    # how sharply it gets louder above 2 kHz (dB per ms, in quarters): the click that starts each kick
    click = np.clip(beatgrid._click_rise(audio) * 4, 0, 255).astype(np.uint8)
    return {"fps": FPS, "frames": n, "duration": round(dur, 3), "ref": float(ref), "peak": b64(np.minimum(peak / ref, 1)),
            "low": b64(share[:, 0]), "mid": b64(share[:, 1]), "high": b64(share[:, 2]),
            "align": {"t0": round(t0, 4), "env": b64(env)}}, click


def _entry(path: str, stamp: float) -> tuple[dict, np.ndarray]:
    """Both, for a file (the last 24 kept in memory, keyed by path and modification time)."""
    key = (path, stamp)
    with _lock:
        if key in _cache:
            _cache.move_to_end(key)
            return _cache[key]
    w = _compute(path)
    with _lock:
        _cache[key] = w
        while len(_cache) > 24:
            _cache.popitem(last=False)
    return w


def get(path: str, stamp: float) -> dict:
    return _entry(path, stamp)[0]


def snap(path: str, stamp: float, t: float, bpm: float) -> float | None:
    """Where the kick nearest t starts (seconds), or None when there isn't a clear one."""
    return snap_in(_entry(path, stamp)[1], t, bpm)


SNAP_BEATS = 8              # beats listened to on each side: hats and claps that don't repeat average out
SNAP_CLEAR = 3.0            # how far the kick has to stand above the rest of its surroundings


def snap_in(click: np.ndarray, t: float, bpm: float) -> float | None:
    """The attack that comes back on every beat around t, the closer to t the better (tested on 132 songs)."""
    from beatgrid import KICK_RATE
    period = 60.0 / bpm
    reach = min(0.08, 0.3 * period)
    n = int(2 * reach * KICK_RATE)
    i0 = np.round((t + np.arange(-SNAP_BEATS, SNAP_BEATS + 1) * period - reach) * KICK_RATE).astype(int)
    i0 = i0[(i0 >= 0) & (i0 + n < len(click))]
    if len(i0) < 4:
        return None
    win = click[i0[:, None] + np.arange(n)].astype(np.float32)
    s = np.minimum(win, np.percentile(win, 99.5)).mean(0)
    off = np.arange(n) / KICK_RATE - reach
    k = int((s * np.exp(-0.5 * (off / 0.04) ** 2)).argmax())
    if s[k] < 4 or s[k] < SNAP_CLEAR * float(s.mean()):         # 4: one dB per ms
        return None
    return max(0.0, t + float(off[k]))
