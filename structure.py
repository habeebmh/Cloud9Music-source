"""Phrases and vocals for the Analyze tab, worked out on the track's bars (from beatgrid's grid and bar 1).

Phrases use rekordbox's names for dance music, so they read the same as its phrase display:
  Intro   the start, before the track gets going
  Up      the groove: the beat is in, building towards the chorus
  Chorus  the peak: the drop, everything playing at full energy
  Down    the breakdown: the kick drops out
  Outro   the end, after the last chorus

How phrases are found:
1. Per bar: loudness, energy in six bands (sub, low, low-mid, mid, high, air), how strongly the kick hits on
   the beats, timbre (MFCC-style) and harmony (pitch classes).
2. A phrase can only start on a bar 1 every 4 bars (16 beats) from the first downbeat. The bars are split
   where the music changes most (dynamic programming: each phrase as uniform as possible, a price per phrase).
3. Each bar is named by a small model fitted on rekordbox's own phrase analysis (structure_models.PHRASE),
   from its levels against the track's loudest parts, the kick, what comes before and after and where in the
   track it is; each phrase takes the name its bars agree on. An intro only at the start, an outro at the end.

Vocals: the predominant melody (Essentia's PitchMelodia) and how it moves (a voice glides and wavers around its
notes, synths hold them dead steady), plus the voice range's energy and timbre, per bar, into a small model
fitted on vocal / instrumental versions of the same songs (structure_models.VOCAL). It is a guide: tuned or
chopped vocals can pass as synths, and expressive leads can pass as voices.
"""
from __future__ import annotations

import numpy as np

import filefinder

SR = 44100
N_FFT = 2048
HOP = 1024
FPS = SR / HOP
BANDS = [(20, 60), (60, 150), (150, 500), (500, 2000), (2000, 6000), (6000, 16000)]

# Colours for the cues (rekordbox's phrase colours, roughly)
KIND_COLOURS = {"Intro": (0x30, 0x5a, 0xff), "Up": (0xe8, 0x9c, 0x00), "Chorus": (0xe6, 0x28, 0x28),
                "Down": (0x00, 0xa0, 0xd8), "Outro": (0x8a, 0x5a, 0xd8)}


# ------------------------------------------------------------------ features
def _spectrum_bands(audio: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Per ~23 ms frame: energy in BANDS (dB), overall loudness (dB), and timbre + harmony
    (12 MFCC-style coefficients from 24 log-spaced bands, 12 pitch classes)."""
    n = 1 + max(0, (len(audio) - N_FFT) // HOP)
    win = np.hanning(N_FFT).astype(np.float32)
    freqs = np.fft.rfftfreq(N_FFT, 1 / SR)
    idx = [(np.searchsorted(freqs, lo), np.searchsorted(freqs, hi)) for lo, hi in BANDS]
    mel_edges = np.geomspace(40, 16000, 25)
    mel_idx = [(np.searchsorted(freqs, mel_edges[i]), max(np.searchsorted(freqs, mel_edges[i + 1]),
                                                           np.searchsorted(freqs, mel_edges[i]) + 1))
               for i in range(24)]
    pc_bins = (freqs > 80) & (freqs < 5000)
    pc = (np.round(12 * np.log2(np.maximum(freqs, 1) / 440.0)) % 12).astype(int)
    pc_map = np.zeros((len(freqs), 12), np.float32)
    pc_map[np.where(pc_bins)[0], pc[pc_bins]] = 1
    k = np.arange(24)
    dct = np.cos(np.pi / 24 * (k[None, :] + 0.5) * np.arange(1, 13)[:, None]).T     # 24 x 12
    out = np.zeros((n, len(BANDS)), np.float32)
    total = np.zeros(n, np.float32)
    timbre = np.zeros((n, 24), np.float32)
    step = 2048
    for s in range(0, n, step):
        m = min(step, n - s)
        frames = np.lib.stride_tricks.as_strided(audio[s * HOP:], shape=(m, N_FFT),
                                                 strides=(audio.strides[0] * HOP, audio.strides[0]))
        p = np.abs(np.fft.rfft(frames * win, axis=1)) ** 2
        for j, (a, b) in enumerate(idx):
            out[s:s + m, j] = p[:, a:b].sum(1)
        total[s:s + m] = p.sum(1)
        mel = np.log10(np.stack([p[:, a:b].sum(1) for a, b in mel_idx], axis=1) + 1e-9)
        chroma = p @ pc_map
        chroma /= chroma.sum(1, keepdims=True) + 1e-12
        timbre[s:s + m, :12] = mel @ dct
        timbre[s:s + m, 12:] = chroma
    return 10 * np.log10(out + 1e-9), 10 * np.log10(total + 1e-9), timbre


def _kick_strength(audio: np.ndarray, beats: np.ndarray) -> np.ndarray:
    """How hard the low end jumps on each beat (0 = nothing), from a 40-120 Hz envelope."""
    import essentia.standard as es
    lp = es.LowPass(cutoffFrequency=120, sampleRate=SR)(es.HighPass(cutoffFrequency=35, sampleRate=SR)(audio))
    hop = 441
    n = len(lp) // hop
    env = np.sqrt(np.mean(lp[:n * hop].reshape(n, hop) ** 2, axis=1) + 1e-12)
    env_db = 20 * np.log10(env)
    out = np.zeros(len(beats))
    for i, b in enumerate(beats):
        c = int(b * 100)
        if c - 12 < 0 or c + 6 >= n:
            continue
        out[i] = max(0.0, env_db[c - 2:c + 6].max() - env_db[c - 12:c - 3].min())
    return out


def _melody(audio: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Predominant melody pitch (Hz, 0 = none) and its confidence, 128 frames a second... per 2.9 ms * 128."""
    import essentia.standard as es
    eq = es.EqualLoudness(sampleRate=SR)(audio)
    pitch, conf = es.PredominantPitchMelodia(sampleRate=SR, frameSize=2048, hopSize=256, minFrequency=80,
                                             maxFrequency=1100, guessUnvoiced=False)(eq)
    return np.asarray(pitch), np.asarray(conf)


def vocal_features(audio: np.ndarray, pitch: np.ndarray, conf: np.ndarray, edges: np.ndarray,
                   spectrum: tuple | None = None) -> np.ndarray:
    """Per bar: how the melody moves (sung or played) and what the voice range sounds like."""
    hop_s = 256 / SR
    nb = len(edges) - 1
    voiced = pitch > 0
    cents = np.where(voiced, 1200 * np.log2(np.maximum(pitch, 1) / 440.0), np.nan)
    tm = np.arange(len(pitch)) * hop_s
    wm = np.searchsorted(edges, tm, side="right") - 1
    # per 200 ms window: off the note, wobble, glide, vibrato (4-8 Hz pitch modulation)
    win = int(round(0.2 / hop_s))
    feats_w, bar_w = [], []
    vib_f = np.fft.rfftfreq(win, hop_s)
    vib_band = (vib_f >= 4) & (vib_f <= 8)
    for s0 in range(0, len(pitch) - win, win // 2):
        seg = cents[s0:s0 + win]
        ok = ~np.isnan(seg)
        if ok.mean() < 0.6:
            continue
        x = np.interp(np.arange(win), np.where(ok)[0], seg[ok])
        off = np.abs(((x + 50) % 100) - 50)
        d = np.abs(np.diff(x))
        det = x - np.polyval(np.polyfit(np.arange(win), x, 1), np.arange(win))
        sp = np.abs(np.fft.rfft(det * np.hanning(win))) ** 2
        vib = sp[vib_band].sum() / (sp[1:].sum() + 1e-9)
        feats_w.append([np.median(off), np.mean(d < 3), np.median(d), np.std(det), vib, np.std(x),
                        float(np.mean(conf[s0:s0 + win]))])
        bar_w.append(wm[s0 + win // 2])
    k = 7
    out = np.zeros((nb, 2 * k + 2))
    if feats_w:
        fw, bw = np.array(feats_w), np.array(bar_w)
        okb = (bw >= 0) & (bw < nb)
        fw, bw = fw[okb], bw[okb]
        cnt = np.bincount(bw, minlength=nb)
        for j in range(k):
            out[:, j] = np.bincount(bw, weights=fw[:, j], minlength=nb) / (cnt + 1e-9)
            out[:, k + j] = np.bincount(bw, weights=fw[:, j] ** 2, minlength=nb) / (cnt + 1e-9) - out[:, j] ** 2
        okm = (wm >= 0) & (wm < nb)
        out[:, 2 * k] = np.bincount(wm[okm], weights=voiced[okm], minlength=nb) / (np.bincount(wm[okm], minlength=nb) + 1e-9)
        out[:, 2 * k + 1] = cnt / max(1, cnt.max())
    # the voice range against the rest, and timbre (formants show up in the lower MFCCs)
    band, loud, timbre = spectrum or _spectrum_bands(audio)
    t = (np.arange(len(loud)) * HOP + N_FFT / 2) / SR
    w = np.searchsorted(edges, t, side="right") - 1
    ok = (w >= 0) & (w < nb)
    c = np.bincount(w[ok], minlength=nb) + 1e-9
    B = np.stack([np.bincount(w[ok], weights=band[ok, j], minlength=nb) / c for j in range(band.shape[1])], 1)
    M = np.stack([np.bincount(w[ok], weights=timbre[ok, j], minlength=nb) / c for j in range(12)], 1)
    Brel = B - np.percentile(B, 95, axis=0)
    Mz = (M - M.mean(0)) / (M.std(0) + 1e-6)
    return np.column_stack([out, Brel, B[:, 3] - B[:, 1], B[:, 4] - B[:, 1], Mz])


# ------------------------------------------------------------------ phrases
def _bars(sections: list[dict], duration: float) -> tuple[np.ndarray, np.ndarray]:
    from beatgrid import beat_times
    bt = beat_times(sections, duration)
    beats = np.array([t for t, _ in bt])
    downs = np.array([t for t, b in bt if b == 1])
    return beats, downs


KINDS = ["Intro", "Up", "Chorus", "Down", "Outro"]
PARAMS = {"lam": 4.0, "w_energy": 1.0, "w_timbre": 0.5, "w_chroma": 0.5}
# Softmax weights naming each bar from bar_features(); fitted on rekordbox's own phrase analysis of
# DJ tracks (house, tech house, dance, hip hop edits), checked on tracks it wasn't fitted on.
try:
    from structure_models import PHRASE as LABEL_MODEL, VOCAL as VOCAL_MODEL
except ImportError:                       # phrases from rules instead (see _rule_kinds); no vocals
    LABEL_MODEL = VOCAL_MODEL = None


def bar_table(audio: np.ndarray, sections: list[dict], duration: float, vocals: bool = False) -> dict | None:
    """Everything measured per bar. None when the track has too few bars."""
    beats, downs = _bars(sections, duration)
    if len(downs) < 12:
        return None
    bar_len = float(np.median(np.diff(downs)))
    edges = np.append(downs, downs[-1] + bar_len)
    nb = len(downs)

    band_db, loud_db, timbre = _spectrum_bands(audio)
    t_fr = (np.arange(len(loud_db)) * HOP + N_FFT / 2) / SR
    which = np.searchsorted(edges, t_fr, side="right") - 1
    ok = (which >= 0) & (which < nb)
    cnt = np.bincount(which[ok], minlength=nb).astype(float) + 1e-9

    def per_bar(x):
        return np.bincount(which[ok], weights=x[ok], minlength=nb) / cnt

    tab = {"beats": beats, "downs": downs, "edges": edges, "duration": duration,
           "loud": per_bar(loud_db),
           "band": np.stack([per_bar(band_db[:, j]) for j in range(len(BANDS))], axis=1),
           "timbre": np.stack([per_bar(timbre[:, j]) for j in range(timbre.shape[1])], axis=1)}
    kicks = _kick_strength(audio, beats)
    bw = np.searchsorted(edges, beats + 1e-3, side="right") - 1     # beats before the first bar 1: no bar
    okb = (bw >= 0) & (bw < nb)
    kick = np.bincount(bw[okb], weights=kicks[okb], minlength=nb) / (np.bincount(bw[okb], minlength=nb) + 1e-9)
    tab["kick"] = np.clip(kick / (np.percentile(kick, 90) + 1e-9), 0, 1.5)
    if vocals and VOCAL_MODEL:
        pitch, conf = _melody(audio)
        X = vocal_features(audio, pitch, conf, edges, spectrum=(band_db, loud_db, timbre))
        tab["vocal"] = _vocal_probs(X)
    return tab


def _vocal_probs(X: np.ndarray) -> np.ndarray:
    """Chance each bar has a voice in it (the model sees each bar and the average of it and its neighbours)."""
    k = np.ones(3) / 3
    Xs = np.stack([np.convolve(np.pad(X[:, j], 1, mode="edge"), k, mode="valid") for j in range(X.shape[1])], 1)
    m = VOCAL_MODEL
    z = (np.column_stack([X, Xs]) - np.array(m["mean"])) / np.array(m["std"]) @ np.array(m["w"]) + m["b"]
    return 1 / (1 + np.exp(-z))


def _smooth(x: np.ndarray, w: int) -> np.ndarray:
    return np.convolve(np.pad(x, (w // 2, w - 1 - w // 2), mode="edge"), np.ones(w) / w, mode="valid")


def bar_features(tab: dict) -> np.ndarray:
    """Per bar, comparable between tracks: levels against the track's own loudest parts, the kick, what
    comes before and after, and where in the track it is."""
    nb = len(tab["downs"])
    lvl = tab["loud"] - np.percentile(tab["loud"], 95)
    bands = tab["band"] - np.percentile(tab["band"], 95, axis=0)
    kick = tab["kick"]
    l4, k4 = _smooth(lvl, 4), _smooth(kick, 4)
    prev8 = np.array([l4[max(0, i - 8):i].mean() if i else l4[0] for i in range(nb)])
    next8 = np.array([l4[i + 1:i + 9].mean() if i < nb - 1 else l4[-1] for i in range(nb)])
    kprev = np.array([k4[max(0, i - 8):i].mean() if i else k4[0] for i in range(nb)])
    knext = np.array([k4[i + 1:i + 9].mean() if i < nb - 1 else k4[-1] for i in range(nb)])
    best_before = np.maximum.accumulate(l4)
    best_after = np.maximum.accumulate(l4[::-1])[::-1]
    pos = np.arange(nb) / max(1, nb - 1)
    t = tab["timbre"][:, :4]
    t = (t - t.mean(0)) / (t.std(0) + 1e-6)
    return np.column_stack([lvl, l4, bands, kick, k4, prev8 - l4, next8 - l4, kprev - k4, knext - k4,
                            best_before - l4, best_after - l4, pos, pos ** 2,
                            (np.arange(nb) < 8).astype(float), (np.arange(nb) >= nb - 8).astype(float), t])


def _label_probs(X: np.ndarray) -> np.ndarray | None:
    if not LABEL_MODEL:
        return None
    m = LABEL_MODEL
    Z = (X - np.array(m["mean"])) / np.array(m["std"])
    logits = Z @ np.array(m["W"]) + np.array(m["b"])
    logits -= logits.max(1, keepdims=True)
    p = np.exp(logits)
    return p / p.sum(1, keepdims=True)


def _segment(F: np.ndarray, starts_ok: list[int], lam: float) -> list[int]:
    """Split bars into phrases (starting only at `starts_ok` bars) so each phrase is as uniform as it can be,
    paying `lam` for every extra phrase. Dynamic programming over the allowed starts."""
    nb = len(F)
    cs = np.vstack([np.zeros(F.shape[1]), np.cumsum(F, 0)])
    cs2 = np.concatenate([[0.0], np.cumsum((F ** 2).sum(1))])

    def cost(a, b):          # squared spread of bars a..b-1 around their mean
        m = cs[b] - cs[a]
        return (cs2[b] - cs2[a]) - float(m @ m) / (b - a)

    pts = sorted(set([0] + [k for k in starts_ok if 0 < k < nb]))
    best = {0: (0.0, [0])}
    for e in pts[1:] + [nb]:
        cands = [(best[a][0] + cost(a, e) + lam, best[a][1]) for a in pts if a in best and e - a >= 4]
        if not cands:
            continue
        c, path = min(cands, key=lambda x: x[0])
        if e == nb:
            return path
        best[e] = (c, path + [e])
    return [0]


def analyze(audio: np.ndarray, sections: list[dict], duration: float, want_phrases=True,
            want_vocals=True) -> dict:
    """Phrases and/or vocal sections for one track, from its grid. Times in seconds."""
    tab = bar_table(audio, sections, duration, vocals=want_vocals)
    if tab is None:
        return {}
    out: dict = {}
    if want_phrases:
        out["phrases"] = _phrases(tab)
    if want_vocals and "vocal" in tab:
        out.update(_vocal_sections(tab["vocal"], tab["edges"], duration))
    return out


def _phrases(tab: dict) -> list[dict]:
    downs, beats = tab["downs"], tab["beats"]
    nb = len(downs)
    # where phrases start: the music changes (energy, kick, timbre, harmony), on every 4th bar
    F = np.column_stack([tab["loud"], tab["band"], 2 * tab["kick"]])
    F = (F - np.median(F, 0)) / (np.std(F, 0) + 1e-6)
    T = (tab["timbre"] - np.median(tab["timbre"], 0)) / (np.std(tab["timbre"], 0) + 1e-6)
    S = np.column_stack([F * PARAMS["w_energy"], T[:, :12] * PARAMS["w_timbre"], T[:, 12:] * PARAMS["w_chroma"]])
    starts = _segment(S, list(range(4, nb, 4)), PARAMS["lam"] * S.shape[1] / F.shape[1])
    if PARAMS.get("debug"):
        PARAMS["_raw"] = [float(downs[a]) for a in starts]
    segs = [(a, b) for a, b in zip(starts, starts[1:] + [nb])]

    # what each phrase is
    probs = _label_probs(bar_features(tab))
    if probs is not None:
        kinds = [KINDS[int(np.argmax(probs[a:b].mean(0)))] for a, b in segs]
    else:
        kinds = _rule_kinds(tab, segs)
    # an intro only at the start, an outro only at the end
    for i in range(len(kinds)):
        if kinds[i] == "Intro" and i > 0 and kinds[i - 1] != "Intro":
            kinds[i] = "Up"
        if kinds[i] == "Outro" and any(k != "Outro" for k in kinds[i + 1:]):
            kinds[i] = "Down"

    # merge neighbours with the same name
    out = []
    for (a, b), k in zip(segs, kinds):
        if out and out[-1]["kind"] == k:
            out[-1]["bars"] += b - a
            continue
        t = float(downs[a])
        out.append({"start": round(t, 3), "kind": k, "bars": b - a,
                    "beat": int(np.argmin(np.abs(beats - t))) + 1})
    for i, p in enumerate(out):
        p["end"] = out[i + 1]["start"] if i + 1 < len(out) else round(float(min(tab["duration"], tab["edges"][-1])), 3)
    return out


def _rule_kinds(tab: dict, segs: list[tuple[int, int]]) -> list[str]:
    """Names from simple rules: no kick -> Down; the loudest kick phrases -> Chorus; the rest -> Up."""
    lvl = tab["loud"]
    seg_level = np.array([lvl[a:b].mean() for a, b in segs])
    has_kick = np.array([(tab["kick"][a:b] > 0.35).mean() >= 0.5 for a, b in segs])
    top = np.max(seg_level[has_kick]) if has_kick.any() else seg_level.max()
    kinds = ["Down" if not k else "Chorus" if lv >= top - 1.5 else "Up" for lv, k in zip(seg_level, has_kick)]
    kinds[0] = "Intro" if kinds[0] != "Chorus" else kinds[0]
    if len(kinds) > 2 and kinds[-1] != "Chorus":
        kinds[-1] = "Outro"
    return kinds


def _vocal_sections(prob: np.ndarray, edges: np.ndarray, duration: float) -> dict:
    """Vocal stretches (at least 2 bars, gaps of 1 bar bridged) and the share of the track that has vocals."""
    is_v = prob >= 0.5
    for i in range(1, len(is_v) - 1):
        if not is_v[i] and is_v[i - 1] and is_v[i + 1]:
            is_v[i] = True
    secs = []
    i = 0
    while i < len(is_v):
        if not is_v[i]:
            i += 1
            continue
        j = i
        while j < len(is_v) and is_v[j]:
            j += 1
        if j - i >= 2:
            secs.append({"start": round(float(edges[i]), 3), "end": round(float(min(edges[j], duration)), 3),
                         "bars": j - i})
        i = j
    share = sum(s["bars"] for s in secs) / max(1, len(is_v))
    return {"vocals": secs, "vocal_share": round(share, 2), "has_vocals": share >= 0.25}


def reanalyze(path: str, sections: list[dict], duration: float) -> dict:
    """Phrases and vocals again for a file whose grid was corrected by hand. Runs in a worker process."""
    import essentia
    import essentia.standard as es
    essentia.log.infoActive = False
    essentia.log.warningActive = False
    filefinder.must_be_here(path)
    audio = es.MonoLoader(filename=path, sampleRate=SR)()
    return analyze(audio, sections, duration or len(audio) / SR, want_phrases=True, want_vocals=True)
