"""Fills in genres for your downloads by itself, so "set genre" is only needed when it really can't tell.

For each download without a usable genre (none at all, or a tag that isn't a genre, like an artist name):
1. The same song in your rekordbox library (same artist and title) → its genre there.
2. Its sound, compared with the songs whose genres you already have (genresound.py) → the genre of the
   closest-sounding ones, when they agree clearly.
3. Online music stores (analysis.lookup_genre: iTunes, then Deezer), once per song → a broad genre ("House",
   "Dance", "Hip-Hop/Rap"). The closest-sounding genres are kept as suggestions, shown first in the bubbles.
(The file's tag and the iTunes Store were already tried when the track was analyzed.)

The songs it learns from are fingerprinted once in the background, lightly (one at a time, two processor
threads), and kept in cloud9.db: up to PER_GENRE songs of each genre, from your downloads first, then your
rekordbox library. A genre you set yourself is never changed.
"""
from __future__ import annotations

import json
import os
import queue
import random
import threading
import time
from pathlib import Path

import analysis
import filefinder
import genresound as G

PER_GENRE = 120          # songs per genre to learn from
MIN_PER_GENRE = 8        # a genre needs this many fingerprinted songs to be guessed
MIN_KNOWN = 150          # below this many fingerprinted songs, only suggest
CONFIDENT = 0.6          # share of the vote the top genre needs (check on your library: 87% exact, 92% same family)
SUGGEST = 0.12           # genres with at least this share are offered as suggestions
USER_SOURCES = ("you",)


class GenreService:
    def __init__(self, store: analysis.Store, model_dir: Path, ffmpeg: str, library):
        self.store, self.model_dir, self.ffmpeg, self.library = store, model_dir, ffmpeg, library
        self.q: queue.Queue = queue.Queue()
        self.queued: set[str] = set()
        self.lock = threading.Lock()
        self.known: list[tuple] | None = None      # [(vector, genre)]
        self.known_at = 0.0
        self.state = {"learning": 0, "learned": 0, "filled": 0}
        with store._db() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS genre_fp (path TEXT PRIMARY KEY, size INTEGER, mtime REAL,
                          vec BLOB, styles TEXT)""")
            for col in ("genre_suggest TEXT",):
                try:
                    db.execute(f"ALTER TABLE tracks ADD COLUMN {col}")
                except Exception:  # noqa: BLE001 - already there
                    pass
        threading.Thread(target=self._worker, daemon=True).start()
        threading.Thread(target=self._learner, daemon=True).start()

    # ------------------------------------------------------------ what needs a genre
    @staticmethod
    def usable(genre: str | None) -> bool:
        """A real genre (known word in it), not an artist name or a label someone typed as the genre."""
        return bool(analysis.norm_genre(genre)) and analysis.genre_family(genre) is not None

    def needs(self, row: dict | None) -> bool:
        if not row or row.get("error") or row.get("genre_source") in USER_SOURCES + ("sound", "rekordbox"):
            return False
        return not self.usable(row.get("genre"))

    def consider(self, path: str) -> None:
        with self.lock:
            if path in self.queued:
                return
            self.queued.add(path)
        self.q.put(path)

    def backfill_all(self) -> None:
        with self.store._db() as db:
            rows = db.execute("SELECT path FROM tracks WHERE error IS NULL AND (genre_source IS NULL OR "
                              "genre_source NOT IN ('you','sound','rekordbox'))").fetchall()
        self.backfill([r["path"] for r in rows if os.path.isfile(r["path"])])

    def backfill(self, paths: list[str]) -> None:
        for p in paths:
            if self.needs(self.store.get(p)):
                self.consider(p)

    # ------------------------------------------------------------ fingerprints (cached)
    def _fp(self, path: str, duration: float | None = None):
        try:
            st = os.stat(path)
        except OSError:
            return None, None
        with self.store._db() as db:
            r = db.execute("SELECT vec, styles FROM genre_fp WHERE path=? AND size=? AND abs(mtime-?)<=1",
                           (path, st.st_size, st.st_mtime)).fetchone()
        if r:
            return G.from_blob(r["vec"]), json.loads(r["styles"] or "{}")
        vec, styles = G.fingerprint(path, self.ffmpeg, self.model_dir, duration)
        with self.store.lock, self.store._db() as db:
            db.execute("INSERT OR REPLACE INTO genre_fp VALUES (?,?,?,?,?)",
                       (path, st.st_size, st.st_mtime, G.to_blob(vec), json.dumps(styles)))
        return vec, styles

    def _labelled(self) -> dict[str, list[tuple[str, float | None]]]:
        """{genre: [(path, duration)]} from your downloads (tag, store, you) and your rekordbox library."""
        out: dict[str, list] = {}
        seen = set()
        with self.store._db() as db:
            rows = db.execute("SELECT path, genre, genre_source, duration FROM tracks WHERE genre IS NOT NULL AND "
                              "(genre_source IS NULL OR genre_source NOT IN ('sound', 'online'))").fetchall()   # broad: not to learn from
        for r in rows:
            g = analysis.display_genre(r["genre"])
            if g and self.usable(g) and os.path.isfile(r["path"]):
                out.setdefault(g, []).append((r["path"], r["duration"]))
                seen.add(r["path"])
        lib, _ = self.library()
        rb = [t for t in (getattr(lib, "tracks", None) or [])]
        random.Random(7).shuffle(rb)
        for t in rb:
            g = analysis.display_genre(t.get("genre"))
            p = t.get("found_path") or t.get("path")
            if g and p and p not in seen and self.usable(g) and len(out.get(g, [])) < PER_GENRE * 3 \
                    and filefinder.usable(p):
                out.setdefault(g, []).append((p, t.get("duration")))
                seen.add(p)
        return out

    def _learner(self) -> None:
        """Fingerprint up to PER_GENRE songs per genre, quietly, then keep the set fresh every few hours."""
        time.sleep(45)                          # let the app finish starting
        while True:
            try:
                import torch
                torch.set_num_threads(2)
                lab = self._labelled()
                todo = [(p, d, g) for g, items in lab.items() for p, d in items[:PER_GENRE]]
                self.state["learning"] = len(todo)
                done = 0
                for p, d, g in todo:
                    if not filefinder.usable(p):
                        continue
                    try:
                        self._fp(p, d)
                    except Exception:  # noqa: BLE001 - unreadable file: skip it
                        pass
                    done += 1
                    self.state["learned"] = done
                    if done % 200 == 0:
                        self.known = None          # rebuild the set with what's done so far
                    time.sleep(0.05)
                self.known = None
                self.state["learning"] = 0
                self.backfill_all()                # songs that only got suggestions can now get a genre
            except Exception:  # noqa: BLE001
                pass
            time.sleep(6 * 3600)

    def _known(self) -> list[tuple]:
        if self.known is not None and time.time() - self.known_at < 600:
            return self.known
        lab = self._labelled()
        g_of = {p: g for g, items in lab.items() for p, _ in items}
        known = []
        with self.store._db() as db:
            for r in db.execute("SELECT path, vec FROM genre_fp"):
                g = g_of.get(r["path"])
                if g:
                    known.append((G.from_blob(r["vec"]), g))
        counts: dict[str, int] = {}
        for _, g in known:
            counts[g] = counts.get(g, 0) + 1
        self.known = [(v, g) for v, g in known if counts[g] >= MIN_PER_GENRE]
        self.known_at = time.time()
        return self.known

    # ------------------------------------------------------------ filling one in
    def _rekordbox_genre(self, row: dict) -> str | None:
        lib, _ = self.library()
        tracks = getattr(lib, "tracks", None) or []
        if not tracks or not row.get("title"):
            return None
        from setid import core_words, artist_words, version_words, norm
        want, aw, vw = core_words(row["title"]), artist_words(row.get("artist") or ""), version_words(row["title"])
        for t in tracks:
            g = analysis.display_genre(t.get("genre"))
            if not g or not self.usable(g):
                continue
            tw = set(norm(t.get("title") or "").split())
            if want and want <= tw and (not aw or aw & (artist_words(t.get("artist") or "") | tw)) \
                    and version_words(t.get("title") or "") == vw:
                return g
        return None

    def resolve(self, path: str) -> None:
        row = self.store.get(path)
        if not self.needs(row):
            return
        old = row.get("genre") if row.get("genre_source") == "tag" else None
        g = self._rekordbox_genre(row)
        if g:
            self.store.update(path, genre=g, genre_source="rekordbox", genre_suggest=None)
            self.state["filled"] += 1
            return
        vec, styles = self._fp(path, row.get("duration"))
        if vec is None:
            return
        known = self._known()
        votes = G.vote(vec, known) if len(known) >= MIN_KNOWN else []
        if votes and votes[0][1] >= CONFIDENT:
            self.store.update(path, genre=votes[0][0], genre_source="sound",
                              genre_suggest=json.dumps([g for g, s in votes[1:4] if s >= SUGGEST]))
            self.state["filled"] += 1
            return
        sug = [g for g, s in votes[:4] if s >= SUGGEST]
        if len(sug) < 3:                          # the network's own style scores fill the list out
            sug += [g for g, s in sorted(styles.items(), key=lambda x: -x[1]) if s >= 0.15 and g not in sug]
        if row.get("genre_source") != "online-none":          # online stores, once per song
            found = analysis.lookup_genre(row.get("artist"), row.get("title"))
            time.sleep(3)                                     # the stores allow about 20 searches a minute
            if found and self.usable(found):
                self.store.update(path, genre=analysis.display_genre(found), genre_source="online",
                                  genre_suggest=json.dumps(sug[:4]))
                self.state["filled"] += 1
                return
        fields = {"genre_suggest": json.dumps(sug[:4]), "genre_source": "online-none"}
        if old and not self.usable(old):
            fields.update(genre=None)                        # not a genre: show "set genre" with suggestions
        self.store.update(path, **fields)

    def _worker(self) -> None:
        while True:
            path = self.q.get()
            try:
                self.resolve(path)
            except Exception:  # noqa: BLE001 - try again next launch
                pass
            finally:
                with self.lock:
                    self.queued.discard(path)
