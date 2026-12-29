"""Stem Separator: splits songs into vocals, drums, bass and the rest (or vocals + instrumental),
so each part can be mixed on its own.

One song at a time, on the Mac's graphics chip when it has one (a 4-minute song takes about 10-20 s on
Apple silicon). The separation model ships inside the app, so nothing is downloaded.
Results go to <downloads>/Stems/<Artist - Title>/, as WAV (lossless), FLAC or MP3 320.
"""
from __future__ import annotations

import json
import os
import queue
import shutil
import subprocess
import threading
import time
import uuid
from pathlib import Path

from flask import Blueprint, jsonify, request, send_file

import faults
import filefinder
import mediain

bp = Blueprint("stems", __name__)
CTX: dict = {}
STEM_NAMES = {"vocals": "Vocals", "drums": "Drums", "bass": "Bass", "other": "Melody", "instrumental": "Instrumental"}
FORMATS = {"wav": ("wav", ["-c:a", "pcm_s24le"]), "flac": ("flac", ["-c:a", "flac"]),
           "mp3": ("mp3", ["-c:a", "libmp3lame", "-b:a", "320k"])}
FINAL = ("done", "error", "cancelled")
GPU_LOCK = threading.Lock()   # one separation at a time on the graphics chip (this tab and the lyric check)


def init(app, *, data_dir: Path, download_dir: Path, model_dir: Path, ffmpeg: str) -> None:
    CTX.update(data_dir=data_dir, out_root=download_dir / "Stems", model_dir=model_dir, ffmpeg=ffmpeg,
               file=data_dir / "stems.json", work=data_dir / "stems-work", lock=threading.Lock(),
               jobs={}, q=queue.Queue(), model=None, device=None)
    _load_jobs()
    threading.Thread(target=_worker, daemon=True).start()
    app.register_blueprint(bp)


# ------------------------------------------------------------------ jobs
_SAVE_LOCK = threading.Lock()


def _save_jobs() -> None:
    """One save at a time: the worker and the buttons save from different threads, and two at once share stems.tmp."""
    with _SAVE_LOCK:
        with CTX["lock"]:
            data = [dict(j) for j in CTX["jobs"].values()]
        tmp = CTX["file"].with_suffix(".tmp")
        tmp.write_text(json.dumps(data))
        tmp.replace(CTX["file"])


def _load_jobs() -> None:
    try:
        data = json.loads(CTX["file"].read_text())
    except (OSError, ValueError):
        data = []
    for j in data:
        if j.get("status") not in FINAL:          # the app quit mid-way: run it again
            j.update(status="queued", progress=0, stage=None)
            CTX["q"].put(j["id"])
        CTX["jobs"][j["id"]] = j


def _new_job(src: dict, mode: str, fmt: str) -> dict:
    j = {"id": uuid.uuid4().hex[:10], "src": src, "mode": mode, "format": fmt, "status": "queued",
         "progress": 0.0, "stage": None, "error": None, "title": src.get("title") or "", "artist": src.get("artist") or "",
         "out_dir": None, "stems": {}, "created": time.time(), "secs": None, "device": None}
    with CTX["lock"]:
        CTX["jobs"][j["id"]] = j
    CTX["q"].put(j["id"])
    return j


def _set(j: dict, **kw) -> None:
    with CTX["lock"]:
        j.update(kw)


def _cancelled(j: dict) -> bool:
    return j.get("status") == "cancelled"


# ------------------------------------------------------------------ separation
def _model():
    """The separation model, loaded once (about 4 s) and kept in memory."""
    if CTX["model"] is None:
        import torch
        import yaml
        from demucs.apply import BagOfModels
        from demucs.hf import load_safetensors_model
        d: Path = CTX["model_dir"]
        bag = yaml.safe_load((d / "htdemucs.yaml").read_text())
        models = [load_safetensors_model(d / f"{sig}.safetensors") for sig in bag["models"]]
        m = BagOfModels(models, bag.get("weights"), bag.get("segment"))
        m.eval()
        CTX["device"] = "mps" if torch.backends.mps.is_available() else "cpu"
        CTX["model"] = m
    return CTX["model"]


def _separate(j: dict, path: str) -> dict:
    """{stem name: float32 array (2 × samples)} at 44.1 kHz."""
    import torch
    from demucs.apply import apply_model
    m = _model()
    _set(j, stage="Reading the audio…", progress=0.02)
    audio = mediain.decode(path, sr=m.samplerate, channels=2)
    if audio.shape[1] < m.samplerate:
        raise RuntimeError("This file is too short to separate.")
    x = torch.from_numpy(audio)
    ref = x.mean(0)
    mean, std = ref.mean(), ref.std() + 1e-8
    x = (x - mean) / std
    length = x.shape[1]

    def progress(d):
        if _cancelled(j):
            raise KeyboardInterrupt("cancelled")
        if d.get("state") == "end":
            done = (d.get("segment_offset", 0) + m.samplerate * 7.8) / max(length, 1)
            _set(j, progress=round(0.05 + 0.85 * min(done, 1.0), 3))

    _set(j, stage="Separating…", progress=0.05, device=CTX["device"])
    with GPU_LOCK:
        try:
            with torch.no_grad():
                out = apply_model(m, x[None], device=CTX["device"], shifts=1, split=True, overlap=0.25,
                                  progress=False, callback=progress)[0]
        except RuntimeError as e:
            if CTX["device"] != "mps" or "out of memory" not in str(e).lower():
                raise
            with torch.no_grad():                # graphics memory full: the processor is slower but works
                out = apply_model(m, x[None], device="cpu", shifts=1, split=True, overlap=0.25,
                                  callback=progress)[0]
    out = (out * std + mean).cpu().numpy()
    return {name: out[i] for i, name in enumerate(m.sources)}


def _peaks(parts: dict, n: int = 720) -> dict:
    """A small loudness outline of each stem (0-100), for the stem lanes. One scale for all, so a quiet stem
    looks quiet next to a loud one."""
    import numpy as np
    out, top = {}, 1e-6
    for name, a in parts.items():
        mono = np.abs(a).max(0)
        k = max(1, len(mono) // n)
        p = mono[: k * n].reshape(-1, k).max(1) if len(mono) >= n else mono
        out[name] = p
        top = max(top, float(p.max()))
    # a gentle curve, so quiet parts still show without the loud ones flattening out
    return {k: [int(min(100, (v / top) ** 0.75 * 100)) for v in p] for k, p in out.items()}


def _safe(name: str) -> str:
    bad = '<>:"/\\|?*'
    return ("".join("_" if c in bad else c for c in name).strip(" .") or "Song")[:120]


def _write(arr, dest: Path, fmt: str, meta: dict) -> None:
    ext, codec = FORMATS[fmt]
    cmd = [CTX["ffmpeg"], "-v", "error", "-y", "-f", "f32le", "-ar", "44100", "-ac", "2", "-i", "-"] + codec
    for k, v in meta.items():
        if v:
            cmd += ["-metadata", f"{k}={v}"]
    tmp = dest.with_name(dest.stem + ".part." + ext)
    r = subprocess.run(cmd + [str(tmp)], input=arr.T.astype("float32").tobytes(), capture_output=True)
    if r.returncode != 0:
        raise RuntimeError("Couldn't save a stem: " + r.stderr.decode(errors="ignore").strip()[-200:])
    tmp.replace(dest)


def _run(j: dict) -> None:
    src = j["src"]
    t0 = time.time()
    path = src.get("path")
    if src.get("url"):
        _set(j, status="downloading", stage="Downloading from " + ("YouTube" if "you" in src["url"] else "SoundCloud") + "…")
        path, info = mediain.fetch_link(src["url"], CTX["work"] / j["id"],
                                        on_progress=lambda p: _set(j, progress=round(0.02 * p, 3)),
                                        cancelled=lambda: _cancelled(j))
        a, t = mediain.link_artist_title(info)
        _set(j, title=t or info.get("title") or j["title"], artist=a or j["artist"],
             page_url=info.get("webpage_url") or src["url"])
    elif not path or not os.path.isfile(path):
        raise RuntimeError("The file isn't there any more (moved, renamed, or its drive was unplugged).")
    if not j["title"]:
        a, t = mediain.title_from_path(path)
        _set(j, title=t, artist=a)
    _set(j, status="working")
    parts = _separate(j, path)
    if j["mode"] == "2":
        parts = {"vocals": parts["vocals"], "instrumental": parts["drums"] + parts["bass"] + parts["other"]}
    base = _safe(f"{j['artist']} - {j['title']}" if j["artist"] else j["title"])
    out = CTX["out_root"] / base
    if out.exists() and not (j.get("out_dir") == str(out)):
        n = 2
        while (CTX["out_root"] / f"{base} ({n})").exists():
            n += 1
        out = CTX["out_root"] / f"{base} ({n})"
    out.mkdir(parents=True, exist_ok=True)
    peaks = _peaks(parts)
    stems = {}
    order = ["vocals", "instrumental"] if j["mode"] == "2" else ["vocals", "drums", "bass", "other"]
    for i, name in enumerate(order):
        if _cancelled(j):
            raise KeyboardInterrupt("cancelled")
        _set(j, stage=f"Saving {STEM_NAMES[name].lower()}…", progress=round(0.9 + 0.1 * i / len(order), 3))
        dest = out / f"{base} ({STEM_NAMES[name]}).{FORMATS[j['format']][0]}"
        _write(parts[name], dest, j["format"], {"title": f"{j['title']} ({STEM_NAMES[name]})", "artist": j["artist"],
                                                 "comment": "Stem made with Cloud9Music"})
        stems[name] = str(dest)
    _set(j, status="done", progress=1.0, stage=None, out_dir=str(out), stems=stems, peaks=peaks,
         length=round(next(iter(parts.values())).shape[1] / 44100, 2), secs=round(time.time() - t0, 1))


def _worker() -> None:
    while True:
        jid = CTX["q"].get()
        j = CTX["jobs"].get(jid)
        if not j or j["status"] != "queued":
            continue
        try:
            _set(j, status="working", stage="Loading the separator…", started=time.time())
            _run(j)
        except KeyboardInterrupt:
            _set(j, status="cancelled", stage=None)
        except Exception as e:  # noqa: BLE001
            _set(j, status="error", stage=None, error=faults.in_tab(e))
        finally:
            shutil.rmtree(CTX["work"] / jid, ignore_errors=True)
            _save_jobs()


# ------------------------------------------------------------------ routes
def _view(j: dict) -> dict:
    v = {k: j.get(k) for k in ("id", "status", "progress", "stage", "error", "title", "artist", "mode", "format",
                               "out_dir", "created", "secs", "page_url", "peaks", "length")}
    v["source"] = "link" if j["src"].get("url") else "file"
    v["src_path"] = j["src"].get("path")
    v["src_url"] = j["src"].get("url")
    v["stems"] = [{"name": k, "label": STEM_NAMES[k], "file": os.path.basename(p), "exists": os.path.isfile(p)}
                  for k, p in (j.get("stems") or {}).items()]
    return v


@bp.get("/api/stems")
def api_list():
    with CTX["lock"]:
        jobs = sorted((j for j in CTX["jobs"].values() if not j.get("hidden")), key=lambda j: -j["created"])
        return jsonify(jobs=[_view(j) for j in jobs], out_root=str(CTX["out_root"]),
                       device=CTX["device"], ready=CTX["model"] is not None)


@bp.post("/api/stems")
def api_add():
    d = request.get_json(force=True)
    mode = "2" if str(d.get("mode")) == "2" else "4"
    fmt = d.get("format") if d.get("format") in FORMATS else "wav"
    if why := mediain.refused([p for p in (f if isinstance(f, str) else f.get("path") for f in d.get("files") or []) if p]):
        return jsonify(error=why), 400
    added = []
    for u in d.get("urls") or []:
        u = (u or "").strip()
        if mediain.is_link(u):
            added.append(_new_job({"url": u}, mode, fmt)["id"])
    for item in d.get("files") or []:
        p = item if isinstance(item, str) else item.get("path")
        if p and os.path.isfile(p) and mediain.is_audio(p):
            meta = {} if isinstance(item, str) else {"title": item.get("title"), "artist": item.get("artist")}
            added.append(_new_job({"path": p} | {k: v for k, v in meta.items() if v}, mode, fmt)["id"])
    if not added:
        return jsonify(error="Add a link (YouTube, SoundCloud, Mixcloud, TikTok, Instagram, Twitch, X or Facebook), or an audio file."), 400
    _save_jobs()
    return jsonify(added=added)


@bp.post("/api/stems/<jid>/cancel")
def api_cancel(jid):
    j = CTX["jobs"].get(jid)
    if j and j["status"] not in FINAL:
        _set(j, status="cancelled", stage=None)
        _save_jobs()
    return jsonify(ok=True)


@bp.post("/api/stems/<jid>/retry")
def api_retry(jid):
    j = CTX["jobs"].get(jid)
    if j and j["status"] in ("error", "cancelled"):
        _set(j, status="queued", progress=0, error=None, stage=None)
        CTX["q"].put(jid)
    return jsonify(ok=True)


@bp.post("/api/stems/<jid>/remove")
def api_remove(jid):
    """Takes it off the list (History still has it); the stem files stay where they are."""
    with CTX["lock"]:
        j = CTX["jobs"].get(jid)
        if j and j["status"] in FINAL:
            j["hidden"] = True
    _save_jobs()
    return jsonify(ok=True)


@bp.post("/api/stems/<jid>/unhide")
def api_unhide(jid):
    with CTX["lock"]:
        j = CTX["jobs"].get(jid)
        if j:
            j["hidden"] = False
    _save_jobs()
    return jsonify(ok=True)


@bp.post("/api/stems/clear")
def api_clear():
    with CTX["lock"]:
        for j in CTX["jobs"].values():
            if j["status"] in FINAL:
                j["hidden"] = True
    _save_jobs()
    return jsonify(ok=True)


def _ours(p: str) -> bool:
    """A file in the Stems folder. A restored backup brings its own list, and its paths could point anywhere."""
    return Path(p).resolve().is_relative_to(CTX["out_root"].resolve()) and os.path.isfile(p)


@bp.get("/api/stems/<jid>/audio/<name>")
def api_audio(jid, name):
    j = CTX["jobs"].get(jid)
    p = (j or {}).get("stems", {}).get(name)
    if not p or not _ours(p):
        return jsonify(error="That file isn't there any more (moved, renamed, or its drive was unplugged)."), 404
    if not filefinder.usable(p):
        return jsonify(error=str(filefinder.InCloud())), 404
    return send_file(p, conditional=True)


def merge(j: dict, names: list[str]) -> Path:
    """Layer some of a song's stems into one file next to them, e.g. "Song (Vocals + Melody).wav"."""
    stems = j.get("stems") or {}
    names = [n for n in STEM_NAMES if n in names and n in stems]          # stem order, known names only
    if len(names) < 2:
        raise ValueError("Pick at least two stems to save as one file.")
    if not all(_ours(stems[n]) for n in names):
        raise ValueError("Some stem files were moved or deleted.")
    for n in names:
        filefinder.must_be_here(stems[n])
    ext, codec = FORMATS[j["format"]]
    first = Path(stems[names[0]])
    base = first.name[:first.name.rindex(" (")]
    dest = first.with_name(f"{base} ({' + '.join(STEM_NAMES[n] for n in names)}).{ext}")
    tmp = dest.with_name(dest.stem + ".part." + ext)
    cmd = [CTX["ffmpeg"], "-v", "error", "-y"]
    for n in names:
        cmd += ["-i", stems[n]]
    # normalize=0: plain sum, so the parts keep the levels they have in the song
    cmd += ["-filter_complex", f"amix=inputs={len(names)}:normalize=0:dropout_transition=0", "-map_metadata", "-1",
            "-metadata", f"title={j.get('title') or base} ({' + '.join(STEM_NAMES[n] for n in names)})",
            "-metadata", f"artist={j.get('artist') or ''}", "-metadata", "comment=Stems merged with Cloud9Music"]
    r = subprocess.run(cmd + codec + [str(tmp)], capture_output=True)
    if r.returncode != 0:
        tmp.unlink(missing_ok=True)
        raise RuntimeError("Couldn't save the stems as one file: " + r.stderr.decode(errors="ignore").strip()[-200:])
    tmp.replace(dest)
    return dest


@bp.post("/api/stems/<jid>/merge")
def api_merge(jid):
    j = CTX["jobs"].get(jid)
    if not j or j["status"] != "done":
        return jsonify(error="That song isn't split yet."), 404
    try:
        dest = merge(j, list((request.get_json(silent=True) or {}).get("names") or []))
    except (ValueError, RuntimeError) as e:
        return jsonify(error=str(e)), 400
    subprocess.run(["open", "-R", str(dest)])                              # show it in Finder, selected
    return jsonify(file=dest.name)


@bp.post("/api/stems/<jid>/reveal")
def api_reveal(jid):
    j = CTX["jobs"].get(jid)
    target = (j or {}).get("out_dir")
    # Only a folder this tab made is opened: anything else (an .app is a folder too) could start a program.
    if not target or not os.path.isdir(target) or Path(target).resolve().parent != CTX["out_root"].resolve():
        target = str(CTX["out_root"])
        Path(target).mkdir(parents=True, exist_ok=True)
    subprocess.run(["open", target])
    return jsonify(ok=True)
