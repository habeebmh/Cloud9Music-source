import re
from pathlib import Path
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from .safety import SyncError


def grid_problem(text):
    """Why a beat grid can't be used, and how to get a new one."""
    return f'{str(text).rstrip(".")}. Analyze the song again in rekordbox.'


def canonical_date(value):
    """Return an exact YYYY-MM-DD calendar date, or None for an unknown date."""
    if not isinstance(value, str) or len(value) != 10:
        return None
    try:
        parsed = date.fromisoformat(value)
    except ValueError:
        return None
    return value if parsed.isoformat() == value else None


def serato_date(value) -> str:
    if type(value) is not int or value <= 0:
        return ''
    try:
        return datetime.fromtimestamp(value, timezone.utc).strftime('%Y-%m-%d')
    except (ValueError, OverflowError, OSError):
        return ''


def serato_color_rgb(value) -> str:
    if type(value) is not int or not 0 < value < 0xFFFFFF:
        return ''
    return f'{value:06X}'


METADATA_LABEL_LIMIT = 255
MY_TAG_DEPTH_LIMIT = 8
MY_TAG_COUNT_LIMIT = 256


def metadata_label(value):
    if (not isinstance(value, str) or len(value) > METADATA_LABEL_LIMIT
            or not value.strip() or '\x00' in value):
        raise SyncError('Use metadata labels from 1 to 255 characters.')
    return value.strip()


def validate_selection(selected, all_tracks=False):
    if selected == [] and not all_tracks:
        raise SyncError('Choose at least one folder or playlist from the current library')


def selected_branches(choices, selected, allow_empty=False):
    """The ids to show, and the ones whose songs count. A chosen folder brings everything inside it."""
    parents = {row['id']: row['parent'] for row in choices}
    explicit = set(parents if selected is None else selected)
    if (selected is not None and not explicit and not allow_empty) or not explicit <= parents.keys():
        raise SyncError('Choose at least one folder or playlist from the current library')
    tracks_included = set()
    for ident in parents:
        current, seen = ident, set()
        while current in parents and current not in seen:
            if current in explicit:
                tracks_included.add(ident)
                break
            seen.add(current)
            current = parents[current]
    included = tracks_included.copy()
    for ident in tracks_included:
        current = parents[ident]
        while current in parents and current not in included:
            included.add(current)
            current = parents[current]
    return included, tracks_included


def with_song_counts(choices, counts):
    """Add 'songs' to each row: its own songs and those of everything inside it. None means it can't be counted."""
    parents = {row['id']: row['parent'] for row in choices}
    totals = dict.fromkeys(parents, 0)
    for ident in parents:
        current, seen = ident, set()
        while current in parents and current not in seen:
            totals[current] += counts.get(ident, 0) or 0
            seen.add(current)
            current = parents[current]
    return [{**row, 'songs': None if counts.get(row['id'], 0) is None else totals[row['id']]} for row in choices]


@dataclass
class Cue:
    start: int
    end: int = -1
    slot: int | None = None
    label: str = ''
    color: tuple[int, int, int] = (255, 255, 255)
    active: bool = False


@dataclass
class Track:
    id: str
    path: str
    title: str = ''
    artist: str = ''
    album: str = ''
    genre: str = ''
    key: str = ''
    comments: str = ''
    label: str = ''
    composer: str = ''
    remixer: str = ''
    year: str = ''
    bpm: float = 0
    duration: int = 0
    rating: float = 0
    play_count: int = 0
    cues: list[Cue] = field(default_factory=list)
    # Ordered (time in seconds, beat number within bar, BPM).
    beats: list[tuple[float, int, float]] = field(default_factory=list)
    analysis_path: str = ''
    grid: str = ''
    grid_state: str = ''  # Empty for existing/imported grids.
    source_added: str = ''
    release_date: str = ''
    color: str = ''
    my_tags: list[list[str]] = field(default_factory=list)
    last_played: str = ''
    availability: str = ''
    color_rgb: str = ''
    track_number: str = ''
    disc_number: str = ''
    grouping: str = ''


@dataclass
class Playlist:
    id: str
    name: str
    parent: str = 'root'
    order: int = 0
    folder: bool = False
    smart: bool = False
    tracks: list[str] = field(default_factory=list)
    native_rules: dict = field(default_factory=dict)


REKORDBOX_COLORS = {'Pink': 'FF007F', 'Red': 'FF0000', 'Orange': 'FFA500', 'Yellow': 'FFFF00',
                    'Green': '00FF00', 'Aqua': '25FDE9', 'Blue': '0000FF', 'Purple': '660099'}


def nearest_rekordbox_color(rgb):
    if not isinstance(rgb, str) or not re.fullmatch(r'[0-9a-fA-F]{6}', rgb):
        return '', True
    target = [int(rgb[index:index + 2], 16) for index in (0, 2, 4)]
    def distance(hex_value):
        return sum((int(hex_value[index:index + 2], 16) - part) ** 2 for index, part in zip((0, 2, 4), target))
    label = min(REKORDBOX_COLORS, key=lambda name: distance(REKORDBOX_COLORS[name]))
    return label, distance(REKORDBOX_COLORS[label]) == 0


def effective_color_rgb(track):
    rgb = (track.color_rgb or '').upper()
    return rgb if re.fullmatch(r'[0-9A-F]{6}', rgb) else REKORDBOX_COLORS.get(track.color, '')


def summarize_losses(losses, limit=200):
    grouped = {}
    for loss in losses:
        grouped.setdefault((loss['field'], loss['reason']), {})[loss['track']] = None
    return [{'field': name, 'reason': reason, 'count': len(tracks), 'tracks': list(tracks)[:limit]}
            for (name, reason), tracks in sorted(grouped.items())]


def track_display_name(track):
    return ' - '.join(part for part in (track.artist, track.title) if part) or Path(track.path).name


def name_losses(summary, name_of):
    return [{**entry, 'tracks': [name_of(ident) or ident for ident in entry['tracks']]} for entry in summary]


@dataclass
class Library:
    tracks: dict[str, Track] = field(default_factory=dict)
    playlists: list[Playlist] = field(default_factory=list)
    warnings: list[dict] = field(default_factory=list)
    source_fingerprint: dict = field(default_factory=dict)
    analysis_fingerprints: dict = field(default_factory=dict)
    choices: list[dict] = field(default_factory=list)
    sources: dict = field(default_factory=dict)
    losses: list[dict] = field(default_factory=list)

    def warn(self, code, message, track=None):
        self.warnings.append({'code': code, 'message': message, 'track': track})

    def note_loss(self, field, reason, track):
        self.losses.append({'field': field, 'reason': reason, 'track': track})
