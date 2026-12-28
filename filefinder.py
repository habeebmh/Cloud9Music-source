"""Finds where music files are: at the library's recorded location, in Dropbox included, or where they moved to.

rekordbox's Dropbox service records a path inside the Dropbox folder, with a leading slash ("/contents/a.mp3"), so
those songs are looked up there first (`own_files`, with the Sync tab's list of places). For files that are at neither
place, it builds an index of audio files on this Mac and any connected drives:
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
from pathlib import Path

from libsync.rekordbox_library import dropbox_places, dropbox_roots, recorded_paths, rekordbox_copy
from libsync.safety import cloud_only

DROPBOX = 2                # djmdContent.ServiceID
MAYBE_ANOTHER = ("its file was found only by its name, so it could be another song. Relocate the song in rekordbox, then "
                 "try again")
UNCLEAR = "more than one file in Dropbox could be this song"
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


class InCloud(RuntimeError):
    """A song whose data isn't on this Mac: opening it would download it."""

    def __init__(self, message: str = "It's only in the cloud. Download it to this Mac, then try again."):
        super().__init__(message)


def must_be_here(path) -> None:
    """Call right before opening a song. A file that isn't there at all is left to whatever opens it."""
    info = _stat(str(path))
    if info and cloud_only(info):
        raise InCloud


def own_files(track: dict, roots: tuple) -> list[str]:
    """The files that fit best at the places the library records for a song. More than one: they can't be told apart.

    The places are the Sync tab's (`recorded_paths`, then `dropbox_places`). A track without a `service` (an XML
    library doesn't say) is looked for in Dropbox too. Nothing is opened, so in Dropbox the size decides, then a copy
    that is downloaded, then rekordbox's own folder."""
    row = {"rb_LocalFolderPath": track.get("local_path"), "FolderPath": track.get("path"),
           "OrgFolderPath": track.get("org_path"), "ServiceID": track.get("service", DROPBOX)}
    for p in recorded_paths(row):
        if p.startswith("/") and _stat(p):
            return [p]
    fits: dict[tuple, dict] = {}
    for root, relative in dropbox_places(row, roots):
        file = root / relative
        info = _stat(str(file))
        if info and file.resolve().is_relative_to(root):
            fit = (_tier(info.st_size, track.get("size")), cloud_only(info))
            fits.setdefault(fit, {})[str(file)] = (root, relative, info.st_size)
    if not fits:
        return []
    best = fits[min(fits)]
    if len(best) > 1 and len({(root, have) for root, _, have in best.values()}) == 1:
        managed = rekordbox_copy({file: relative for file, (_, relative, _) in best.items()})
        if managed:
            return [managed]
    return list(best)


def is_the_song(path: str | None, analyzed: int | None, track: dict, moved: bool | None) -> bool:
    """Whether the file at `path` is the song `track` records, so its results may go into that song's entry.

    A file found only by name (`moved`) can be another song, so its size has to be exactly the recorded one: when it was
    analyzed, and now if it is here. `moved` None: nobody noted how it was found, so that holds unless it is at one of the
    song's own places. A song relocated since then is at its own place too."""
    if moved is False or not path or path in (track.get("path"), track.get("local_path"), track.get("org_path")):
        return True
    own, info = own_files(track, dropbox_roots()), _stat(path)
    if info and len(own) == 1 and os.path.samefile(own[0], path):
        return True
    return bool(track.get("size")) and {analyzed, info.st_size if info else analyzed} == {track["size"]}


def maybe_another(t: dict) -> bool:
    """Whether a library track's file could be another song with the same name (see `is_the_song`)."""
    info = _stat(t["found_path"]) if t.get("moved") and t.get("found_path") else None
    return info is not None and info.st_size != t.get("size")


MARKS = ("found_path", "moved", "incomplete", "cloud_only", "unclear")


def relocate(tracks: list[dict], index: FileIndex) -> dict:
    """Mark each track on_disk / found_path / moved / incomplete / cloud_only / unclear. Returns counts.

    `found_path` is set when the file isn't at `path` as written; `moved` when only the search by name found it.
    `unclear`: more than one file in Dropbox could be the song, so none is used.
    `to_find` counts the songs that need that search, so an index is only worth building when it isn't 0.

    A file far smaller than the size rekordbox recorded is a cut-off copy (e.g. an interrupted
    transfer): it's flagged and not treated as usable. That holds at the song's own place too, and no other
    file is looked for: rekordbox plays the one at that place, so cues for a namesake would go to the wrong song.
    """
    roots = dropbox_roots()
    counts = dict.fromkeys(("on_disk", "relocated", "incomplete", "cloud_only", "unclear", "to_find"), 0)
    for t in tracks:
        marks = _place(t, index, roots)
        counts["to_find"] += marks.pop("to_find", False)
        t.update({"on_disk": False} | marks)
        for k in MARKS:
            if k not in marks:
                t.pop(k, None)
        for k in ("on_disk", "incomplete", "cloud_only", "unclear"):
            counts[k] += bool(marks.get(k))
        counts["relocated"] += bool(t["on_disk"] and t.get("moved"))
    return counts


def _place(t: dict, index: FileIndex, roots: tuple) -> dict:
    p, size = t.get("path"), t.get("size")
    if not p or not p.startswith("/"):            # streaming entries (e.g. Apple Music), not files
        return {}
    own = own_files(t, roots)
    if len(own) > 1:
        return {"unclear": True}
    marks: dict = {} if own else {"to_find": True}
    file = own[0] if own else index.locate(p, size)
    info = _stat(file) if file else None
    if info is None:
        return marks
    if file != p:
        marks["found_path"] = file
    if not own:
        marks["moved"] = True
    state = "cloud_only" if cloud_only(info) else "incomplete" if cut_off(info.st_size, size) else "on_disk"
    return marks | {state: True}
