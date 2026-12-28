"""Finds where music files are: at the library's recorded location, in Dropbox included, or where they moved to.

rekordbox's Dropbox service records a path inside the Dropbox folder, with a leading slash ("/contents/a.mp3"), so
those songs are looked up there first (`dropbox_files`). For files that are at neither place, it builds an index of
audio files on this Mac and any connected drives:
1. Spotlight (mdfind) - fast, covers everything Spotlight has indexed.
2. A direct walk of connected drives Spotlight returned nothing for (e.g. drives it doesn't index).
Missing tracks are matched by file name (accents compared the same however the drive stores them).
When several files share the name, the one closest in size to what rekordbox recorded wins (tag edits
change a file by a few bytes; a broken or different copy is far off), then the one whose folder
path matches the most.
"""
import os
import stat
import subprocess
import threading
import time
import unicodedata
from pathlib import Path, PurePosixPath

from libsync.rekordbox_library import dropbox_roots
from libsync.safety import cloud_only

DROPBOX = 2                # djmdContent.ServiceID
AUDIO_EXTS = {".mp3", ".m4a", ".aac", ".flac", ".wav", ".aif", ".aiff", ".alac", ".ogg", ".opus", ".mp4"}


def _name_key(name: str) -> str:
    """Same key for 'Café' whether the disk stores é as one character or as e + accent."""
    return unicodedata.normalize("NFC", name).casefold()


def cut_off(have: int, size: int | None) -> bool:
    """Whether a file is far smaller than the recorded size: an interrupted copy, not the song."""
    return bool(size) and have < size * 0.5


def _tier(have: int, size: int | None) -> int:
    """How well a file's size fits the recorded one: 0 exact … 3 cut off."""
    if not size:
        return 1
    if cut_off(have, size):
        return 3
    if have == size:
        return 0
    if abs(have - size) <= max(65536, size * 0.02):
        return 1                               # same recording, tags rewritten
    return 2                                   # different or damaged copy


SKIP_DIRS = {".Spotlight-V100", ".Trashes", ".fseventsd", ".DocumentRevisions-V100", ".TemporaryItems",
             "System", "Library", "Applications", "PIONEER"}


class FileIndex:
    def __init__(self):
        self.by_name: dict[str, list[str]] = {}
        self.built_at = 0.0
        self.volumes: tuple = ()
        self.count = 0
        self.building = False
        self.lock = threading.Lock()

    @staticmethod
    def mounted_volumes() -> tuple:
        try:
            return tuple(sorted(v for v in os.listdir("/Volumes")
                                if not os.path.islink(f"/Volumes/{v}") and v != "Macintosh HD"))
        except OSError:
            return ()

    def stale(self, max_age: float = 1800) -> bool:
        return (time.time() - self.built_at > max_age) or self.volumes != self.mounted_volumes()

    def build(self) -> None:
        with self.lock:
            if self.building:
                return
            self.building = True
        try:
            paths: set[str] = set()
            try:
                out = subprocess.run(["mdfind", "-0", "kMDItemContentTypeTree == 'public.audio'"],
                                     capture_output=True, timeout=60).stdout
                paths.update(p for p in out.decode("utf-8", "ignore").split("\0") if p)
            except Exception:  # noqa: BLE001 - Spotlight off / timed out
                pass
            volumes = self.mounted_volumes()
            for vol in volumes:                     # drives Spotlight doesn't cover: walk them
                root = f"/Volumes/{vol}"
                if any(p.startswith(root + "/") for p in paths):
                    continue
                for dirpath, dirnames, filenames in os.walk(root):
                    dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS and not d.startswith(".")]
                    for f in filenames:
                        if os.path.splitext(f)[1].lower() in AUDIO_EXTS and not f.startswith("._"):
                            paths.add(os.path.join(dirpath, f))
            index: dict[str, list[str]] = {}
            for p in paths:
                if os.path.splitext(p)[1].lower() in AUDIO_EXTS:
                    index.setdefault(_name_key(os.path.basename(p)), []).append(p)
            self.by_name, self.count, self.volumes, self.built_at = index, len(paths), volumes, time.time()
        finally:
            self.building = False

    def locate(self, path: str, size: int | None = None) -> str | None:
        """Where a file recorded at `path` is now (None if not found)."""
        cands = self.by_name.get(_name_key(os.path.basename(path)))
        if not cands:
            return None
        want_dirs = [_name_key(d) for d in Path(path).parent.parts[::-1]]

        def score(c: str) -> tuple:
            try:
                have = os.path.getsize(c)
            except OSError:
                return (9, 0)
            tier = min(_tier(have, size), 2)
            same = 0
            for a, b in zip(want_dirs, [_name_key(d) for d in Path(c).parent.parts[::-1]]):
                if a != b:
                    break
                same += 1
            return (tier, -same)

        tier, same, best = min((*score(c), c) for c in cands)
        # A same-named file of a different size in an unrelated folder is likely another song
        # (e.g. "01 Intro.mp3"): don't claim it.
        return None if tier >= 2 and same == 0 else best


def _stat(p: str) -> os.stat_result | None:
    try:
        info = os.stat(p)
    except OSError:
        return None
    return info if stat.S_ISREG(info.st_mode) else None


def usable(path: str | None) -> bool:
    """Whether a song can be opened: a file that is here. Opening a cloud-only one would download it."""
    info = _stat(path) if path else None
    return info is not None and not cloud_only(info)


def dropbox_files(path: str, size: int | None, roots: tuple) -> list[str]:
    """The files that fit a Dropbox song's recorded path best. More than one: they can't be told apart.

    rekordbox keeps some songs under a "rekordbox" folder in Dropbox and leaves that folder out of the path.
    Nothing is opened, so the size decides, then a copy that is downloaded, then rekordbox's own folder."""
    relative = PurePosixPath(path.lstrip("/"))
    if not relative.parts or ".." in relative.parts:
        return []
    fits: dict[tuple, list[tuple]] = {}
    for root in roots:
        for folder in (root, root / "rekordbox"):
            info = _stat(str(folder / relative))
            if info:
                fits.setdefault((_tier(info.st_size, size), cloud_only(info)), []).append(
                    (str(folder / relative), root, info.st_size))
    if not fits:
        return []
    best = fits[min(fits)]
    if len({(root, have) for _, root, have in best}) == 1:
        best = best[-1:]
    return [found for found, *_ in best]


def relocate(tracks: list[dict], index: FileIndex) -> dict:
    """Mark each track on_disk / found_path / moved / incomplete / cloud_only. Returns counts.

    `found_path` is set when the file isn't at `path` as written; `moved` when only the search by name found it.
    `to_find` counts the songs that need that search, so an index is only worth building when it isn't 0.

    A file far smaller than the size rekordbox recorded is a cut-off copy (e.g. an interrupted
    transfer): it's flagged and not treated as usable. That holds at the song's own place too, and no other
    file is looked for: rekordbox plays the one at that place, so cues for a namesake would go to the wrong song.
    """
    roots = dropbox_roots() if any(t.get("service") == DROPBOX for t in tracks) else ()
    counts = dict.fromkeys(("on_disk", "relocated", "incomplete", "cloud_only", "to_find"), 0)
    for t in tracks:
        for k in ("found_path", "moved", "incomplete", "cloud_only"):
            t.pop(k, None)
        t["on_disk"] = False
        p, size = t.get("path"), t.get("size")
        if not p or not p.startswith("/"):        # streaming entries (e.g. Apple Music), not files
            continue
        info = _stat(p)
        if info is None:
            own = dropbox_files(p, size, roots) if t.get("service") == DROPBOX else []
            if len(own) > 1:
                continue
            new = own[0] if own else index.locate(p, size)
            counts["to_find"] += not own
            info = _stat(new) if new else None
            if info is None:
                continue
            t["found_path"] = new
            if not own:
                t["moved"] = True
        if cloud_only(info):
            t["cloud_only"] = True
            counts["cloud_only"] += 1
        elif cut_off(info.st_size, size):
            t["incomplete"] = True
            counts["incomplete"] += 1
        else:
            t["on_disk"] = True
            counts["on_disk"] += 1
            counts["relocated"] += bool(t.get("moved"))
    return counts
