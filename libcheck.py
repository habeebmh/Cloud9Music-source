"""What the Library tab looks for: problems with a song, duplicates, and how often a song was played.

Rules only. They read the loaded library's rows, with the marks `filefinder.relocate` gave them, and open no file.
"""
from __future__ import annotations

import unicodedata

PROBLEMS = ("missing", "unclear", "cut_off", "cloud", "moved", "no_cues", "no_genre", "no_bpm", "no_key", "no_playlist")
SAME_LENGTH = 1.0          # seconds
NO_ARTIST = ("unknown artist", "unknown")


def problems(track: dict, *, has_cues: bool, in_playlist: bool) -> list[str]:
    cut_off, cloud = bool(track.get("incomplete")), bool(track.get("cloud_only"))
    unclear = bool(track.get("unclear"))
    missing = (track.get("path") or "").startswith("/") and not (track.get("on_disk") or cut_off or cloud or unclear)
    found = {"missing": missing, "unclear": unclear, "cut_off": cut_off, "cloud": cloud,
             "moved": bool(track.get("moved")), "no_cues": not has_cues, "no_genre": not track.get("genre"),
             "no_bpm": not track.get("bpm"), "no_key": not track.get("key"), "no_playlist": not in_playlist}
    return [name for name in PROBLEMS if found[name]]


def _same(text: str | None) -> str:
    return " ".join(unicodedata.normalize("NFKC", text or "").casefold().split())


def duplicates(tracks: list[dict]) -> list[list[dict]]:
    """Groups of the same song: title, artist and length, and the file size when there is no artist."""
    alike: dict[tuple, list[tuple]] = {}
    for n, t in enumerate(tracks):
        title, artist, size = _same(t.get("title")), _same(t.get("artist")), t.get("size")
        if artist in NO_ARTIST:
            artist = ""
        if title and t.get("duration") and (artist or size):
            alike.setdefault((title, artist, None if artist else size), []).append((t["duration"], n))
    groups = []
    for songs in alike.values():
        if len(songs) < 2:
            continue
        group: list[tuple] = []
        for song in sorted(songs):
            if group and song[0] - group[-1][0] > SAME_LENGTH:
                groups.append(group)
                group = []
            group.append(song)
        groups.append(group)
    in_order = sorted(sorted(n for _, n in group) for group in groups if len(group) > 1)
    return [[tracks[n] for n in group] for group in in_order]


def plays(sessions: list[dict]) -> dict[str, tuple[int, str]]:
    """Track id -> (number of plays, date of the last one). The date is "" when no session with the song has one."""
    out: dict[str, tuple[int, str]] = {}
    for session in sessions:
        date = str(session.get("date") or "")
        for ident in session["track_ids"]:
            count, last = out.get(ident, (0, ""))
            out[ident] = (count + 1, max(last, date))
    return out
