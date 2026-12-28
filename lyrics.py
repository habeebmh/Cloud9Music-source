"""Explicit-lyric check: after a song downloads, it's marked Explicit or Clean.

How: the song's vocals are separated first (the Stems tab's model, on the graphics chip), then Whisper writes down
the words on this Mac. Whisper on the full mix mishears rap over loud beats (one 9-minute song came back as 7 minutes
of nonsense in the wrong language); on the vocals alone it took 36 s and caught every word. Stretches with no vocals
are skipped, and a song with almost no vocals counts as Clean (instrumental) without running Whisper.
Any word from the lists below (English, Spanish, Portuguese) heard with reasonable confidence marks it Explicit.

The result is kept with the song's analysis (cloud9.db), shown as a badge, and written into the file: iTunes'
advisory tag (ITUNESADVISORY / rtng: 1 explicit, 2 clean) and, when the Grouping field is empty or was set by this
check, "Explicit" or "Clean" in Grouping, which rekordbox and Serato can show as a column.

Whisper's "small" model (about 480 MB) is downloaded once, the first time a song is checked. One song at a time;
about 10-30 s each on Apple silicon. Songs waiting to be checked are remembered if the app quits.
"""
from __future__ import annotations

import json
import os
import queue as _queue
import re
import sys
import threading
import time
import types
import unicodedata
from pathlib import Path

import numpy as np

import faults
import filefinder
import mediain
import stems

VERSION = 1                 # bump when the word lists or the method change
MODEL_NAME = "small"        # Whisper size: tiny < base < small < medium; small is the best speed / accuracy here
MIN_PROB = 0.4              # how sure Whisper must be of a word for it to count
SR = 16000                  # Whisper listens at 16 kHz
MAX_HITS = 12               # stop listening once this many explicit words are found (the badge lists 12 times)
MAX_LISTEN = 300            # seconds: a song that takes longer gets no badge instead of a guess
CTX: dict = {}

# ------------------------------------------------------------------ words
# A word counts if it starts with one of these...
PREFIXES = ("fuck", "motherfuck", "muthafuck", "bullshit", "shit", "bitch", "nigga", "nigger", "pussy", "cunt",
            "asshole", "whore", "faggot",
            "puta", "hijueputa", "hijoeputa", "pendej", "cabron", "mierda", "maricon",          # Spanish
            "caralho", "buceta", "porra")                                                       # Portuguese
# ...or is one of these exactly (too short or too common as the start of other words to match as a prefix).
EXACT = {"dick", "dicks", "cock", "cocks", "hoe", "hoes", "fuk", "fucc",
         "puto", "putos", "cono", "verga", "vergas", "chinga", "chingar", "chingada", "chingado", "chingue",
         "foda", "foder", "fode", "fodendo", "merda"}
_CENSORED = re.compile(r"^[a-z]+\*{2,}[a-z]*$")      # Whisper sometimes writes f*** or s***


def norm(word: str) -> str:
    """Lower case, accents gone (coño → cono), only letters and * kept."""
    w = unicodedata.normalize("NFKD", word.lower())
    return re.sub(r"[^a-z*]", "", "".join(c for c in w if not unicodedata.combining(c)))


def is_explicit(word: str) -> bool:
    w = norm(word)
    return bool(w) and (w in EXACT or w.startswith(PREFIXES) or bool(_CENSORED.match(w)))


# ------------------------------------------------------------------ set-up and queue
def init(*, store, analyzer, data_dir: Path, enabled, tagged=lambda path, before: None) -> None:
    """`enabled()` says whether new downloads are checked (Settings)."""
    CTX.update(store=store, analyzer=analyzer, enabled=enabled, tagged=tagged, models=data_dir / "whisper-models",
               file=data_dir / "lyrics-queue.json", q=_queue.Queue(), pending=[], current=None,
               lock=threading.Lock(), model=None, stage=None)
    try:
        saved = json.loads(CTX["file"].read_text())
    except (OSError, ValueError):
        saved = []
    for p in saved:                                   # the app quit before these were checked
        if isinstance(p, str) and os.path.isfile(p):
            queue(p, asked=True)
    threading.Thread(target=_worker, daemon=True).start()


def queue(path: str, asked: bool = False) -> bool:
    """Check this file's lyrics in the background, once: a file already checked is left alone.
    After a download this follows the setting; `asked` (Check lyrics, or left over from the last run) doesn't."""
    if not CTX or not (asked or CTX["enabled"]()):
        return False
    row = CTX["store"].get(path)
    if row and row.get("lyrics_v") == VERSION:
        return False
    with CTX["lock"]:
        if path in CTX["pending"]:
            return False
        CTX["pending"].append(path)
    _save_queue()
    CTX["q"].put(path)
    return True


_SAVE_LOCK = threading.Lock()


def _save_queue() -> None:
    """One save at a time (downloads, Check lyrics and the worker all save): two at once share the .tmp file."""
    with _SAVE_LOCK:
        with CTX["lock"]:
            data = list(CTX["pending"])
        try:
            tmp = CTX["file"].with_suffix(".tmp")
            tmp.write_text(json.dumps(data))
            tmp.replace(CTX["file"])
        except OSError:
            pass


def busy_under(prefix: str) -> bool:
    """A file in this folder is waiting or being checked (the folder mustn't be renamed meanwhile)."""
    if not CTX:
        return False
    with CTX["lock"]:
        return any(p.startswith(prefix) for p in CTX["pending"])


def badge(path: str | None, row: dict | None) -> dict | None:
    """What the track's lyrics badge shows: explicit / clean / instrumental, checking / waiting, or nothing."""
    if not path or not CTX:
        return None
    with CTX["lock"]:
        if path == CTX["current"]:
            return {"state": "checking", "stage": CTX["stage"]}
        if path in CTX["pending"]:
            return {"state": "waiting"}
    if not row or row.get("lyrics_v") is None:
        return None
    if row.get("explicit") is None:
        return {"state": "error", "note": row.get("lyrics_note")}
    try:
        hits = json.loads(row.get("explicit_hits") or "[]")
    except ValueError:
        hits = []
    if row["explicit"]:
        return {"state": "explicit", "at": sorted({round(h["t"]) for h in hits})[:12], "count": len(hits)}
    return {"state": "instrumental" if row.get("lyrics_note") == "no vocals" else "clean"}


# ------------------------------------------------------------------ the check
def _whisper():
    """Whisper, loaded once and kept in memory (downloaded the first time). On the graphics chip when it works:
    3x faster than the processor (5-8 s against 18-28 s a song) and the same words, in a test on three songs.
    That mode is new in CTranslate2, so any failure there moves Whisper to the processor for good."""
    if CTX["model"] is None:
        os.environ.setdefault("HF_HUB_DISABLE_PROGRESS_BARS", "1")   # the download would fill app.log
        os.environ.setdefault("HF_HUB_DISABLE_TELEMETRY", "1")
        # faster-whisper loads PyAV only to open files. It's given decoded sound here, so PyAV (a second FFmpeg,
        # 45 MB, one part of it without public source code) stays out of the app.
        sys.modules.setdefault("av", types.ModuleType("av"))
        from faster_whisper import WhisperModel
        CTX["models"].mkdir(parents=True, exist_ok=True)
        first = not any(CTX["models"].rglob("model.bin"))
        CTX["stage"] = "Getting the lyrics model (one time, about 480 MB)…" if first else "Loading the lyrics model…"
        if not CTX.get("cpu_only") and stems.CTX.get("device", "mps") != "cpu":
            try:
                CTX["model"] = WhisperModel(MODEL_NAME, device="mps", compute_type="float16",
                                            download_root=str(CTX["models"]))
                CTX["device"] = "mps"
                return CTX["model"]
            except Exception:  # noqa: BLE001
                CTX["cpu_only"] = True
        CTX["model"] = WhisperModel(MODEL_NAME, device="cpu", compute_type="int8", cpu_threads=4,
                                    download_root=str(CTX["models"]))
        CTX["device"] = "cpu"
    return CTX["model"]


def _listen(v: np.ndarray, spans: list[tuple[float, float]]) -> tuple[list[dict], str | None]:
    """Explicit words Whisper hears in the vocal stretches: [{w, t, p}], and the language it heard."""
    model = _whisper()
    CTX["stage"] = "Listening to the lyrics…"
    # temperature 0 only: Whisper's retries at higher temperatures (up to 6 per stretch when the words come out
    # garbled) made one 3-minute song take over 4 minutes (27 s without), with the same explicit words found.
    segments, info = model.transcribe(v, beam_size=1, word_timestamps=True, condition_on_previous_text=False,
                                      temperature=0.0, clip_timestamps=[t for span in spans for t in span])
    hits, started = [], time.time()
    for seg in segments:                             # Whisper does the work as the segments are read
        for w in seg.words or []:
            if w.probability >= MIN_PROB and is_explicit(w.word):
                hits.append({"w": norm(w.word), "t": round(w.start, 1), "p": round(w.probability, 2)})
        if len(hits) >= MAX_HITS:
            break                                    # Explicit for sure; enough times for the badge
        if time.time() - started > MAX_LISTEN and not hits:
            raise TimeoutError("listening took too long")    # no badge rather than a Clean we can't vouch for
    return hits, info.language


def _vocals(path: str) -> np.ndarray:
    """The song's vocals alone, mono at 16 kHz."""
    import torch
    from demucs.apply import apply_model
    m = stems._model()
    audio = mediain.decode(path, sr=m.samplerate, channels=2)
    if audio.shape[1] < m.samplerate * 2:
        raise RuntimeError("This file is too short to check.")
    x = torch.from_numpy(audio)
    ref = x.mean(0)
    mean, std = ref.mean(), ref.std() + 1e-8
    with stems.GPU_LOCK, torch.no_grad():
        try:
            out = apply_model(m, ((x - mean) / std)[None], device=stems.CTX["device"], shifts=1, split=True,
                              overlap=0.25, progress=False)[0]
        except RuntimeError as e:
            if stems.CTX["device"] != "mps" or "out of memory" not in str(e).lower():
                raise
            out = apply_model(m, ((x - mean) / std)[None], device="cpu", shifts=1, split=True, overlap=0.25)[0]
    vocals = (out[m.sources.index("vocals")] * std + mean).mean(0).cpu().numpy()
    n = int(len(vocals) * SR / m.samplerate)       # 44.1 → 16 kHz (plain interpolation is fine for speech)
    return np.interp(np.linspace(0, len(vocals) - 1, n), np.arange(len(vocals)), vocals).astype(np.float32)


def vocal_spans(v: np.ndarray, win: float = 0.5) -> list[tuple[float, float]]:
    """Where someone is singing or rapping: (start, end) in seconds, short gaps joined."""
    hop = int(SR * win)
    frames = len(v) // hop
    if not frames:
        return []
    rms = np.sqrt(np.mean(v[:frames * hop].reshape(frames, hop) ** 2, axis=1))
    level = max(0.012, 0.12 * float(np.percentile(rms, 95)))      # about -38 dBFS, or well under the loud parts
    spans: list[list[float]] = []
    for i in np.flatnonzero(rms > level):
        s, e = i * win, (i + 1) * win
        if spans and s - spans[-1][1] <= 1.5:
            spans[-1][1] = e
        else:
            spans.append([s, e])
    end = len(v) / SR
    return [(max(0.0, s - 0.3), min(end, e + 0.3)) for s, e in spans if e - s >= 0.6]


def check(path: str) -> dict:
    """{explicit: 0 / 1, hits: [{w, t, p}], note, language, secs}."""
    t0 = time.time()
    CTX["stage"] = "Separating the vocals…"
    v = _vocals(path)
    spans = vocal_spans(v)
    if sum(e - s for s, e in spans) < 4:
        return {"explicit": 0, "hits": [], "note": "no vocals", "language": None, "secs": round(time.time() - t0, 1)}
    _whisper()                                       # outside the lock: the first time it downloads
    try:
        if CTX["device"] == "mps":
            with stems.GPU_LOCK:                     # the graphics chip: one job at a time, with the Stems tab
                hits, language = _listen(v, spans)
        else:
            hits, language = _listen(v, spans)
    except TimeoutError:
        raise
    except Exception:  # noqa: BLE001
        if CTX["device"] != "mps":
            raise
        CTX.update(model=None, cpu_only=True)        # the graphics-chip mode failed: the processor from now on
        hits, language = _listen(v, spans)
    return {"explicit": int(bool(hits)), "hits": hits, "note": None, "language": language,
            "secs": round(time.time() - t0, 1)}


def write_advisory(path: str, explicit: bool) -> None:
    """iTunes' advisory tag, and Explicit / Clean in Grouping unless Grouping holds something of yours."""
    import mutagen
    filefinder.must_be_here(path)
    label, code = ("Explicit", 1) if explicit else ("Clean", 2)
    ours = ("", "Explicit", "Clean")
    ext = Path(path).suffix.lower()
    if ext in (".mp3", ".aif", ".aiff", ".wav"):            # ID3 tags (AIFF / WAV keep them in a chunk)
        from mutagen.id3 import ID3, TIT1, TXXX, ID3NoHeaderError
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
        tags.setall("TXXX:ITUNESADVISORY", [TXXX(encoding=3, desc="ITUNESADVISORY", text=str(code))])
        grouping = str(tags["TIT1"].text[0]) if "TIT1" in tags and tags["TIT1"].text else ""
        if grouping in ours:
            tags.setall("TIT1", [TIT1(encoding=3, text=label)])
        tags.save(path) if holder is None else holder.save()
    elif ext in (".m4a", ".aac", ".mp4"):
        from mutagen.mp4 import MP4
        m = MP4(path)
        m["rtng"] = [code]
        if (m.get("\xa9grp") or [""])[0] in ours:
            m["\xa9grp"] = [label]
        m.save()
    else:                                                    # FLAC, Opus, Ogg: Vorbis comments
        m = mutagen.File(path)
        if m is None or m.tags is None:
            raise ValueError("This file type can't hold tags")
        m.tags["ITUNESADVISORY"] = [str(code)]
        if (m.tags.get("GROUPING") or [""])[0] in ours:
            m.tags["GROUPING"] = [label]
        m.save()


def _worker() -> None:
    while True:
        path = CTX["q"].get()
        with CTX["lock"]:
            CTX["current"], CTX["stage"] = path, "Waiting for BPM & key…"
        try:
            _run(path)
        except Exception as e:  # noqa: BLE001 - a check that fails never stops the next
            faults.report(e)
        finally:
            with CTX["lock"]:
                CTX["current"] = CTX["stage"] = None
                if path in CTX["pending"]:
                    CTX["pending"].remove(path)
            _save_queue()


def _run(path: str) -> None:
    store, analyzer = CTX["store"], CTX["analyzer"]
    started = time.time()
    while path in analyzer.pending and time.time() - started < 600:   # let BPM / key finish with the file first
        time.sleep(1)
    if not filefinder.usable(path):
        return
    try:
        res = check(path)
    except filefinder.InCloud:                                # not checked, so it can be asked for again
        return
    except Exception as e:  # noqa: BLE001
        store.update(path, explicit=None, explicit_hits=None, lyrics_v=VERSION,
                     lyrics_note=f"Couldn't check the lyrics: {faults.report(e)}")
        return
    fields = {"explicit": res["explicit"], "explicit_hits": json.dumps(res["hits"]), "lyrics_v": VERSION,
              "lyrics_note": res["note"]}
    try:
        before = os.stat(path)
        write_advisory(path, bool(res["explicit"]))
        CTX["tagged"](path, before)                           # hand-made grids and cues still fit this file
        st = os.stat(path)
        fields.update(size=st.st_size, mtime=st.st_mtime)     # the tag changed the file, the analysis didn't
    except Exception:  # noqa: BLE001 - the badge still shows; the file just has no tag
        pass
    store.update(path, **fields)
