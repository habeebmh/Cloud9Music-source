"""Genre from the sound: a small audio network (PANNs Cnn10, trained on AudioSet; CC BY 4.0, see
models/genre/CREDITS.txt) turns a few 10-second excerpts of a song into a 512-number "sound fingerprint".

Songs whose genre is known (your rekordbox library, tagged downloads, genres you set) teach the app what
each of YOUR genres sounds like: a new song gets the genre of the songs it sounds closest to (nearest
neighbours), but only when they agree clearly. When they don't, the closest genres are offered as
suggestions instead. The network's own music-style scores are a fallback while the library is small.
"""
from __future__ import annotations

import csv
import subprocess
import threading
from pathlib import Path

import numpy as np

import filefinder

SR = 32000
EXCERPT = 10.0
_LOCK = threading.Lock()
_MODEL: dict = {}

# AudioSet music-style classes → genre names used in DJ libraries (only clear ones).
AUDIOSET_GENRES = {
    "House music": "House", "Techno": "Techno", "Trance music": "Trance", "Drum and bass": "Drum & Bass",
    "Dubstep": "Dubstep", "Electro": "Electro", "Hip hop music": "Hip Hop", "Reggae": "Reggae",
    "Disco": "Disco", "Funk": "Funk", "Soul music": "Soul", "Rhythm and blues": "R&B", "Pop music": "Pop",
    "Rock music": "Rock", "Heavy metal": "Metal", "Punk rock": "Punk", "Country": "Country", "Jazz": "Jazz",
    "Blues": "Blues", "Classical music": "Classical", "Ambient music": "Ambient", "Salsa music": "Latin",
    "Reggaeton": "Reggaeton", "Afrobeat": "Afrobeat", "Dance music": "Dance", "Drum and bass ": "Drum & Bass",
    "Electronic dance music": "Dance", "Grime music": "Grime", "Trap music": "Trap", "UK garage": "UK Garage",
    "Music of Latin America": "Latin", "Bossa nova": "Latin", "Flamenco": "Latin", "Folk music": "Folk",
}


def _mel_and_net(model_dir: Path):
    import torch
    import torch.nn as nn
    import torch.nn.functional as F

    class ConvBlock(nn.Module):
        def __init__(self, i, o):
            super().__init__()
            self.conv1 = nn.Conv2d(i, o, 3, 1, 1, bias=False)
            self.conv2 = nn.Conv2d(o, o, 3, 1, 1, bias=False)
            self.bn1, self.bn2 = nn.BatchNorm2d(o), nn.BatchNorm2d(o)

        def forward(self, x):
            x = F.relu_(self.bn1(self.conv1(x)))
            x = F.relu_(self.bn2(self.conv2(x)))
            return F.avg_pool2d(x, 2)

    class Cnn10(nn.Module):
        def __init__(self):
            super().__init__()
            self.bn0 = nn.BatchNorm2d(64)
            self.conv_block1, self.conv_block2 = ConvBlock(1, 64), ConvBlock(64, 128)
            self.conv_block3, self.conv_block4 = ConvBlock(128, 256), ConvBlock(256, 512)
            self.fc1 = nn.Linear(512, 512)
            self.fc_audioset = nn.Linear(512, 527)

        def forward(self, logmel):                     # (batch, 1, frames, 64)
            x = self.bn0(logmel.transpose(1, 3)).transpose(1, 3)
            for b in (self.conv_block1, self.conv_block2, self.conv_block3, self.conv_block4):
                x = b(x)
            x = x.mean(3)
            x = x.max(2)[0] + x.mean(2)
            emb = F.relu_(self.fc1(x))
            return emb, torch.sigmoid(self.fc_audioset(emb))

    ck = torch.load(model_dir / "Cnn10_mAP=0.380.pth", map_location="cpu", weights_only=True)
    sd = ck.get("model", ck)
    net = Cnn10()
    missing, unexpected = net.load_state_dict({k: v for k, v in sd.items() if not k.startswith(
        ("spectrogram_extractor", "logmel_extractor"))}, strict=False)
    if missing:
        raise RuntimeError(f"genre model: missing weights {missing[:3]}")
    net.eval()
    melW = sd["logmel_extractor.melW"].float()       # (513, 64)
    with open(model_dir / "class_labels_indices.csv") as f:
        labels = [r["display_name"] for r in csv.DictReader(f)]
    return net, melW, labels


def load(model_dir: Path) -> dict:
    with _LOCK:
        if not _MODEL:
            import torch
            net, melW, labels = _mel_and_net(model_dir)
            _MODEL.update(net=net, melW=melW, labels=labels, torch=torch,
                          window=torch.hann_window(1024),
                          genre_idx={i: AUDIOSET_GENRES[n] for i, n in enumerate(labels) if n in AUDIOSET_GENRES})
    return _MODEL


def _excerpts(path: str, ffmpeg: str, duration: float | None, n: int = 3) -> np.ndarray:
    """n 10-second excerpts from the middle of the song (skipping intro / outro), mono 32 kHz."""
    d = duration or 240.0
    starts = [d * f for f in (0.3, 0.5, 0.7)][:n] if d > 60 else [max(0.0, d / 2 - EXCERPT / 2)]
    out = []
    for s in starts:
        filefinder.must_be_here(path)
        raw = subprocess.run([ffmpeg, "-v", "error", "-nostdin", "-protocol_whitelist", "file", "-ss", f"{s:.2f}",
                              "-i", "file:" + path, "-t", str(EXCERPT),
                              "-vn", "-f", "f32le", "-ac", "1", "-ar", str(SR), "-"], capture_output=True).stdout
        a = np.frombuffer(raw, np.float32)
        if len(a) >= SR * 3:
            out.append(np.pad(a, (0, max(0, int(SR * EXCERPT) - len(a))))[: int(SR * EXCERPT)])
    if not out:
        raise RuntimeError("couldn't read audio for the genre")
    return np.stack(out)


def fingerprint(path: str, ffmpeg: str, model_dir: Path, duration: float | None = None) -> tuple[np.ndarray, dict]:
    """(512-number fingerprint, {genre: score} from the network's own music-style classes)."""
    m = load(model_dir)
    torch = m["torch"]
    x = torch.from_numpy(_excerpts(path, ffmpeg, duration))
    with torch.no_grad():
        spec = torch.stft(x, 1024, 320, 1024, window=m["window"], center=True, pad_mode="reflect",
                          return_complex=True).abs() ** 2                     # (n, 513, frames)
        mel = torch.matmul(spec.transpose(1, 2), m["melW"])                  # (n, frames, 64)
        logmel = 10 * torch.log10(mel.clamp(min=1e-10))
        emb, probs = m["net"](logmel[:, None])
    e = emb.mean(0).numpy()
    p = probs.mean(0).numpy()
    styles: dict[str, float] = {}
    for i, g in m["genre_idx"].items():
        styles[g] = max(styles.get(g, 0.0), float(p[i]))
    return e.astype(np.float32), styles


def to_blob(v: np.ndarray) -> bytes:
    return v.astype(np.float32).tobytes()


def from_blob(b: bytes) -> np.ndarray:
    return np.frombuffer(b, np.float32)


def vote(vec: np.ndarray, known: list[tuple[np.ndarray, str]], k: int = 12) -> list[tuple[str, float]]:
    """Genres of the k closest-sounding known songs, weighted by closeness: [(genre, share)], best first."""
    if not known:
        return []
    M = np.stack([v for v, _ in known])
    sims = (M @ vec) / (np.linalg.norm(M, axis=1) * (np.linalg.norm(vec) + 1e-9) + 1e-9)
    top = np.argsort(-sims)[:k]
    score: dict[str, float] = {}
    for i in top:
        w = max(0.0, float(sims[i])) ** 4
        score[known[i][1]] = score.get(known[i][1], 0.0) + w
    total = sum(score.values()) or 1.0
    return sorted(((g, s / total) for g, s in score.items()), key=lambda x: -x[1])
