"""Review a sync, write it, undo it, and finish the undo of one that was cut off."""
import base64
import hashlib
import json
import os
import shutil
import sqlite3
import threading
import time
import uuid
from collections import Counter
from collections.abc import Callable
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass, field, replace
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory

from .m3u_export import write_playlists
from .model import (Library, name_losses, summarize_losses, track_display_name, validate_selection,
                    with_song_counts)
from .rekordbox_library import playlist_catalog, read_library
from .safety import (CratesChanged, LibraryChanged, OperationCancelled, OperationLock, SyncError, acquire_media_batch,
                     atomic_json, cloud_only, destination_lock, digest, discard_copy, disk_full, durable_mkdir,
                     durable_replace, file_stamp, fingerprint, fsync_file, has_journals, keepable, locked_media_file,
                     plain_error, replace_unchanged, require_apps_closed, require_no_journals, same_data, same_file,
                     snapshot, stat_stamp)
from .serato_export import asset_display_name, crate_catalog, make_export, read_crates
from .serato_library import (check_integrity, complete_ownership, finalize_sizes, stage_library, unchanged_crates,
                             validate, validate_ownership)
from .sources import FileSource, ListSource
from .tags import (SUPPORTED, SongChanged, build_tags, cue_entries, read_tags, restore_tags, song_copy,
                   write_problem, write_tags)
from .xml_export import make_library_export

REVIEW_SECONDS = 3600
KEPT_BACKUPS = 10
TAG_CACHE_LIMIT = 512
TAG_CACHE_VERSION = 1
APPS_CHECK_SECONDS = 1
UNFINISHED = ('applying', 'recovery_required')
CHECK_AGAIN = 'Check the changes again.'
BUSY = 'Another sync is running. Wait for it to finish, then try again.'
EXPIRED = f'This review is more than an hour old. {CHECK_AGAIN}'
DAMAGED = f'This review is incomplete or damaged. {CHECK_AGAIN}'
STAGED_CHANGED = f'The prepared Serato library changed. {CHECK_AGAIN}'
SERATO_CHANGED = f'Your Serato library changed since the review. {CHECK_AGAIN}'
NEWER_EDITS = ("Your Serato library changed after this sync, and Undo would lose those newer edits, so it wasn't "
               'changed. Undo newer syncs first, if there are any. Or keep your library as it is and put back only '
               'the songs.')
UNSAVED = "Serato DJ hasn't finished saving its library. Open Serato DJ, quit it, then use Undo again."
CHANGED_DURING_UNDO = 'Your Serato library changed during Undo. Use Undo again.'
NO_SONGS = "None of these songs are on this Mac, so there's nothing to sync."
UNDO_DAMAGED = 'What Undo needs for this is damaged, so nothing was written to it: {}.'
RECORD_LOST = ("Cloud9Music's record of this song is missing, so it wasn't put back: {}. It may still have the cues "
               'and beat grid from this sync.')
NAME_DAMAGED = ("Cloud9Music's record of one song is damaged, so it can't tell which song it was. That song may still "
                'have the cues and beat grid from this sync.')
BACKUP_DAMAGED = 'The backup for this sync is missing or damaged, so nothing was written.'
INSTALL_COPY = '.cloud9music-install.tmp'
PLAN_KEYS = {'tags_hash', 'backup_hash', 'target_fingerprint', 'ownership_key', 'state_before', 'state_after'}
RECORD_DAMAGED = "Cloud9Music's record of this sync is damaged, so it can't be undone."
OWNERSHIP_DAMAGED = {'code': 'ownership_damaged', 'track': None, 'message':
                     "Cloud9Music's record of the crates it made in Serato DJ is damaged, so it treats them all as "
                     'yours. They stay as they are, and the next sync makes new ones.'}


@dataclass
class Settings:
    rekordbox: str
    serato: str


@dataclass
class AudioReview:
    """What a review learns about the music files while the crates are staged."""
    library: Library
    write_tags: bool
    read: Callable
    media: dict = field(default_factory=dict)
    updates: list = field(default_factory=list)
    warnings: list = field(default_factory=list)
    counts: dict = field(default_factory=lambda: dict.fromkeys(
        ('grid_updates', 'locked_grids_skipped', 'cue_files', 'cues_replaced'), 0))


def pack_tags(tags):
    return {name: base64.b64encode(value).decode() for name, value in tags.items()}


def unpack_tags(tags):
    return {name: base64.b64decode(value) for name, value in tags.items()}


def load_json(path, default=None):
    path = Path(path)
    return json.loads(path.read_text(encoding='utf-8')) if path.exists() else default


@contextmanager
def readable_serato_library():
    try:
        yield
    except sqlite3.Error as error:
        if disk_full(error):
            raise
        raise SyncError(f"Cloud9Music couldn't read your Serato library ({error}). "
                        'Open Serato DJ, quit it, then try again.') from error


def require_reviewed_song(path, stamp):
    try:
        info = Path(path).stat()
    except OSError:
        info = None
    if info is None or stat_stamp(info) != stamp:
        raise SyncError(f'This song changed since the review: {path}. {CHECK_AGAIN}')
    if cloud_only(info):
        raise SyncError(f'This song is in the cloud, not on this Mac: {path}. '
                        'Download it to this Mac, then check the changes again.')


def held_tags(path):
    """The Serato tags in a song, or None when they can't be read. A song in the cloud is never opened."""
    try:
        return None if cloud_only(Path(path).stat()) else read_tags(path)
    except Exception:
        return None


def visible_stamp(path):
    """The song's stamp, or None when it is gone or in a folder that may not be opened."""
    try:
        return file_stamp(path)
    except PermissionError:
        return None


def unchanged_stamp(path, stamp, tags):
    """The song's stamp now, or None when its content changed.

    A Finder tag, a lock or a sync app's attributes give a file a new ctime and leave what is in it alone.
    """
    now = file_stamp(path)
    if now == stamp:
        return now
    if not now or not stamp or any(now[key] != stamp[key] for key in ('size', 'mtime')):
        return None
    if cloud_only(Path(path).stat()) or held_tags(path) == tags:
        return now
    return now if same_data(stamp, now) and not os.access(path, os.R_OK) else None


def require_same_songs(songs):
    # An older writer that locks one file at a time may come back to a song that was already written.
    for path, stamp, tags in songs:
        try:
            unchanged = unchanged_stamp(path, stamp, tags)
        except PermissionError:
            # The folder was closed. Every write to this song is done, so there is nothing left to protect.
            continue
        if unchanged is None:
            raise SyncError(f'This song was changed by another app while Cloud9Music was working: {path}.')


def changed_after_sync(path):
    return keepable(f"This song changed after the sync, so it wasn't put back: {path}.")


def changed_by_later_sync(path):
    return keepable(f"A later sync changed this song too, so it wasn't put back: {path}. Undo the later sync first, "
                    'then use Undo again.')


def cannot_write(path):
    """The error for a song that is there but can't be replaced now, or None."""
    try:
        if file_stamp(path) is None:
            return None
    except PermissionError:
        pass
    problem = write_problem(path)
    return keepable(f'{problem}, then use Undo again.') if problem else None


def library_problem(serato):
    """What stops the Serato library from being replaced, and the first step to fix it. None when nothing does."""
    try:
        if file_stamp(serato) is None:
            return None
    except PermissionError:
        pass
    problem = write_problem(serato)
    if problem and problem.startswith('This song'):
        return 'Your Serato library' + problem.removeprefix('This song')
    if problem and not problem.startswith('This folder'):
        return (f"Cloud9Music isn't allowed to change your Serato library: {serato}. In Finder, check Sharing & "
                'Permissions for the file and its folder')
    return problem


def cannot_replace(serato):
    """The error for a library that is there but can't be replaced now, or None."""
    problem = library_problem(serato)
    return keepable(f'{problem}, then use Undo again.') if problem else None


def require_replaceable(serato):
    # Unlocking the library changes its stamp, so the review has to be made again.
    if problem := library_problem(serato):
        raise SyncError(f'{problem}, then check the changes again.')


def missing_file(path):
    return keepable(f"This file isn't there any more: {path}. If it's on a drive, connect it, then use Undo again.")


def name_kept(kept):
    songs, kinds = sum(entry['kind'] == 'song' for entry in kept), {entry['kind'] for entry in kept}
    return ' and '.join([f'{songs:,} song{"s" * (songs != 1)}'] * bool(songs)
                        + ['your Serato library'] * ('library' in kinds)
                        + ["Cloud9Music's record of its crates"] * ('crates' in kinds))


def cannot_undo(kept):
    total = f" In all, {name_kept(kept)} can't be put back now." if len(kept) > 1 else ''
    return keepable(kept[0]['message'] + total, kept)


def finish_with_undo(message):
    if 'use undo again' in message.lower():
        return message
    if message.endswith(', then try again.'):
        return message.removesuffix('try again.') + 'use Undo to finish.'
    return f'{message} Then use Undo to finish.'


def left_by_sync(record):
    """Whether a song is still the file that this sync or its Undo put there.

    The size and date tell. Tags can't: a new recording and the old song may both have none.
    """
    now = visible_stamp(record['path'])
    return bool(now) and any(now['size'] == left['size'] and now['mtime'] == left['mtime']
                             for left in record.get('left', ()))


def record_copy(job, record):
    """The temporary copy of one song. Its fixed name lets a later Undo remove one left by a crash."""
    return song_copy(Path(record['path']).resolve(), f"{job.name}-{record['index']:07d}")


class Engine:
    def __init__(self, state_dir: Path, app_version: str, process_check: Callable = require_apps_closed,
                 song_written: Callable[[str, dict, dict], None] | None = None):
        """song_written(path, before, after) gets a song's file stamps as soon as its tags were written or put back.

        Undo may repeat one, because a crash can come between a write and its call.
        """
        self.state_dir = Path(state_dir).resolve()
        durable_mkdir(self.state_dir)
        self.state_dir.chmod(0o700)
        (self.state_dir / 'jobs').mkdir(exist_ok=True, mode=0o700)
        lock = self.state_dir / 'operation.lock'
        lock.touch(mode=0o600)
        self.app_version = app_version
        self.process_check = process_check
        self._apps_checked = float('-inf')
        self.song_written = song_written
        self.lock = OperationLock(lock)
        self.stop_requested = threading.Event()
        self.status = {'status': 'idle', 'message': 'Ready to read your libraries.'}
        self._catalog = None

    def request_stop(self) -> None:
        self.stop_requested.set()

    def _check_apps(self):
        started = time.monotonic()
        self.process_check()
        self._apps_checked = started

    def _check_apps_between_songs(self):
        """Listing every running app takes far longer than writing a song, so one check serves about a second."""
        if time.monotonic() - self._apps_checked >= APPS_CHECK_SECONDS:
            self._check_apps()

    def _tell_written(self, path, before):
        try:
            after = file_stamp(path)
            if self.song_written and before and after and not same_data(before, after):
                self.song_written(path, before, after)
        except Exception:
            # The song is written either way, and the rest of the work must go on.
            pass

    def _tell_left(self, record, before):
        if left_by_sync(record):
            self._tell_written(record['path'], before)

    def _save_copy_stamp(self, job, record, path):
        """Save what the song will look like before it is replaced, so a crash can't leave that unknown."""
        record.setdefault('left', []).append(file_stamp(record_copy(job, record)))
        atomic_json(path, record)

    def catalog(self, settings: Settings, source) -> list[dict]:
        with self._exclusive():
            if isinstance(source, FileSource):
                path, ownership = source.path, None
            elif source == 'serato':
                path, ownership = self._serato_path(settings), file_stamp(self._ownership_file)
            else:
                path, ownership = self._rekordbox_path(settings, source), None
            key = (source if isinstance(source, str) else 'file', path, fingerprint(path), ownership)
            if self._catalog is not None and self._catalog[0] == key:
                return self._catalog[1]
            if isinstance(source, FileSource):
                library = source.library()
                choices = with_song_counts(library.choices, {p.id: len(p.tracks) for p in library.playlists})
            else:
                with self._private_folder('catalog-') as temp:
                    private = temp / path.name
                    snapshot(path, private)
                    if source == 'serato':
                        with readable_serato_library():
                            choices = crate_catalog(private, self._managed_crates(path, private), self._check_cancel)
                    else:
                        choices = playlist_catalog(private)
            self._catalog = (key, choices)
            return choices

    def preview(self, settings: Settings, selected: list[str] | None, *, source=None, tags: bool = True,
                all_tracks: bool | None = None, destination_mode: str = 'replace') -> dict:
        """Prepare a sync to Serato DJ in private copies. source=None reads the rekordbox library.

        all_tracks=True adds every song, None adds them only when selected is None, and False sends the chosen
        playlists alone. Files and lists always send their playlists alone.
        """
        if all_tracks is None:
            all_tracks = selected is None
        validate_selection(selected, all_tracks)
        ident = str(uuid.uuid4())
        job = self._job(ident)
        with self._exclusive():
            self.status = {'status': 'scanning', 'message': 'Reading your libraries…', 'id': ident}
            try:
                durable_mkdir(job)
                self._drop_expired_reviews(job)
                report = self._review(job, settings, selected, source, tags, all_tracks, destination_mode)
                self.status = {'status': 'ready', 'id': ident, 'summary': report['summary'],
                               'message': 'Review the changes. Nothing has been written yet.'}
                return report
            except OperationCancelled:
                shutil.rmtree(job)
                return self._cancelled(ident)
            except Exception as error:
                shutil.rmtree(job, ignore_errors=True)
                self.status = {'status': 'error', 'message': str(error), 'id': ident}
                raise

    def _review(self, job, settings, selected, source, tags, all_tracks, destination_mode):
        serato = self._serato_path(settings)
        origin = source.path if source else self._rekordbox_path(settings)
        if origin == serato:
            raise SyncError('Choose two different libraries.')
        settings = Settings(settings.rekordbox if source else str(origin), str(serato))
        # Snapshot the destination first, so a library that isn't set up fails before a long read.
        target_fingerprint = self._snapshot_destination(serato, job)
        if source:
            all_tracks = False
            library = source.library(selected)
        else:
            with TemporaryDirectory(prefix='read-', dir=job) as temp:
                library = read_library(origin, temp, progress=self._progress, check_cancel=self._check_cancel,
                                       selected=selected, include_all_tracks=all_tracks)
        self._check_cancel()

        ownership_key = ('cloud9music:' + str(serato) if source else
                         'forward:' + json.dumps([str(origin), str(serato)], separators=(',', ':')))
        owned, ownership_damaged = self._read_ownership()
        state_before = owned.get(ownership_key, {})
        stage_state = self._stage_state(job, state_before, destination_mode, per_crate=source is not None)

        self._progress('Preparing crates and song details…')
        read_cached_tags, save_tag_cache = self._tag_reader()
        review = AudioReview(library, tags, read_cached_tags)
        # stage_library adds an All Tracks playlist to what it is given.
        staged = replace(library, playlists=list(library.playlists))
        changes, state_after = stage_library(
            staged, job / 'staged.sqlite', stage_state, check_cancel=self._check_cancel, library_path=serato,
            sync_date=None if source else date.today().isoformat(),
            root_label='Cloud9Music' if source else 'Rekordbox Sync', all_tracks=bool(all_tracks),
            update_existing=source is None or source.has_details, append=source is not None,
            review_audio=lambda *asset: self._review_audio(review, *asset))
        if all_tracks and selected is not None and not review.media:
            raise SyncError(NO_SONGS)
        if selected is not None:
            changes['warnings'] = [w for w in changes['warnings'] if w['code'] != 'removed_playlist']
        if ownership_damaged:
            changes['warnings'].append(OWNERSHIP_DAMAGED)
        database_changed = any(changes[key] for key in ('tracks_added', 'tracks_updated', 'crates_added',
                                                        'crates_updated', 'memberships_changed'))
        if database_changed or any(entry['grid_changed'] for entry in review.updates):
            if problem := library_problem(serato):
                changes['warnings'].append({'code': 'library_locked', 'track': None,
                                            'message': f'{problem}, then check the changes again.'})
        stale = (fingerprint(serato) != target_fingerprint
                 or origin is not None and fingerprint(origin) != library.source_fingerprint)
        report = self._report(job, settings, source, selected, all_tracks, destination_mode, staged, changes, review,
                              stale)
        self._check_cancel()
        save_tag_cache()
        for name in ('before.sqlite', 'staged.sqlite'):
            fsync_file(job / name)
        atomic_json(job / 'tags.json', review.updates)
        atomic_json(job / 'internal.json', {
            'settings': asdict(settings), 'source_path': str(origin) if origin else None,
            'source_fingerprint': library.source_fingerprint, 'target_fingerprint': target_fingerprint,
            'analysis_fingerprints': library.analysis_fingerprints, 'media': review.media,
            'database_changed': database_changed,
            'sent': isinstance(source, ListSource), 'ownership_key': ownership_key,
            'state_before': state_before, 'state_after': state_after,
            'manifest_stamp': file_stamp(self._ownership_file), 'created': report['created'],
            'staged_hash': digest(job / 'staged.sqlite'), 'backup_hash': digest(job / 'before.sqlite'),
            'tags_hash': digest(job / 'tags.json')})
        report['plan_hash'] = digest(job / 'internal.json')
        # Written last: a review exists only once everything it needs is on disk.
        atomic_json(job / 'preview.json', report)
        return report

    def _snapshot_destination(self, serato, job):
        try:
            target_fingerprint = snapshot(serato, job / 'before.sqlite')
        except PermissionError:
            require_replaceable(serato)
            raise
        with readable_serato_library(), closing(sqlite3.connect(job / 'before.sqlite')) as conn:
            validate(conn)
            check_integrity(conn)
            conn.execute('pragma wal_checkpoint(truncate)')
            conn.execute('pragma journal_mode=delete')
        (job / 'staged.sqlite').touch(mode=0o600)
        shutil.copyfile(job / 'before.sqlite', job / 'staged.sqlite')
        return target_fingerprint

    def _stage_state(self, job, saved, destination_mode, per_crate):
        if per_crate:
            if destination_mode == 'new':
                return {}
            with closing(sqlite3.connect(job / 'before.sqlite')) as conn:
                return unchanged_crates(conn, saved)
        state = saved
        try:
            self._validate_ownership(job / 'before.sqlite', saved)
        except CratesChanged:
            if destination_mode != 'new':
                raise
            state = {}
        if destination_mode != 'new':
            return state
        roots = {*state.get('archived_root_ids', []), state.get('root_id')} - {None}
        playlists = {*state.get('archived_playlist_ids', []), *state.get('playlists', {}).values()}
        archived = {'archived_root_ids': sorted(roots), 'archived_playlist_ids': sorted(playlists)}
        return {**archived, 'identity': state['identity']} if state.get('identity') else archived

    def _review_audio(self, review, track, asset, database_locked):
        """Plan one song's tag update and return its locked grid's BPM: 0 if unknown, None without a locked grid."""
        if len(review.media) % 100 == 0:
            self._progress(f'Checking songs: {len(review.media):,} / {len(review.library.tracks):,}')
        path = track.path
        stamp = file_stamp(path)
        if not stamp:
            raise SyncError(f'This song disappeared during the check: {path}. {CHECK_AGAIN}')
        review.media[path] = stamp
        if Path(path).suffix.lower() not in SUPPORTED:
            if review.write_tags and (track.cues or track.beats or track.grid):
                review.warnings.append({'code': 'unsupported_tags', 'track': track.id,
                                        'message': f"Cloud9Music can't write cues to this kind of file: {path}"})
            return None
        plan, losses = {}, []
        try:
            old = review.read(path, stamp)
            new, issues = build_tags(track, old, database_locked=database_locked, grid_plan=plan, losses=losses)
            if review.write_tags:
                self._plan_tag_update(review, track, asset, stamp, old, new, issues, plan, losses)
        except Exception as error:
            if review.write_tags and not self._warn_unwritable(review, track):
                review.warnings.append({'code': 'tag_read', 'track': track.id, 'message':
                                        f'Cues and beat grid skipped for {path}: '
                                        f'{type(error).__name__}: {str(error)[:180]}'})
        if file_stamp(path) != stamp:
            raise SyncError(f'This song changed during the check: {path}. {CHECK_AGAIN}')
        return plan.get('kept_bpm', 0)

    def _warn_unwritable(self, review, track):
        problem = write_problem(track.path)
        if problem:
            review.warnings.append({'code': 'not_writable', 'track': track.id, 'path': track.path, 'message':
                                    f"{problem}, then check again. This song's cues and beat grid were left as they "
                                    'are. Its places in crates still sync.'})
        return bool(problem)

    def _plan_tag_update(self, review, track, asset, stamp, old, new, issues, plan, losses):
        if new != old and self._warn_unwritable(review, track):
            return
        held, planned = cue_entries(old), cue_entries(new)
        for name, reason in dict.fromkeys(losses):
            review.library.note_loss(name, reason, track.id)
        review.warnings.extend({'code': 'grid_mapping' if 'beatgrid' in issue else 'cue_mapping', 'track': track.id,
                                'path': track.path, 'message': issue} for issue in issues)
        if new != old:
            review.updates.append({'path': track.path, 'old': pack_tags(old), 'new': pack_tags(new), 'stamp': stamp,
                                   'asset': asset, 'grid_changed': bool(plan['grid_updates'])})
        for key in ('grid_updates', 'locked_grids_skipped'):
            review.counts[key] += plan[key]
        if track.cues and held != planned:
            review.counts['cue_files'] += 1
            review.counts['cues_replaced'] += bool(held)

    def _report(self, job, settings, source, selected, all_tracks, destination_mode, library, changes, review, stale):
        counts = changes['playlist_counts']
        not_transferred = name_losses(
            summarize_losses(library.losses),
            lambda ident: ident in library.tracks and track_display_name(library.tracks[ident]))
        warnings = self._warnings(library, changes['warnings'], review, stale)
        return {
            'id': job.name, 'target': 'serato', 'source': source.label if source else 'rekordbox', 'status': 'ready',
            'stale': stale, 'created': time.time(), 'settings': asdict(settings), 'choices': library.choices,
            'selected': selected, 'all_tracks': all_tracks, 'destination_mode': destination_mode,
            'destination_folder': changes['destination_folder'],
            'summary': {**{key: value for key, value in changes.items() if type(value) is int}, **review.counts,
                        'source_tracks': len(library.tracks), 'available_tracks': len(review.media),
                        'playlists': sum(not p.folder for p in library.playlists),
                        'folders': sum(p.folder for p in library.playlists),
                        'tag_files': len(review.updates), 'warnings': len(warnings),
                        'not_transferred': len(not_transferred), 'sources': dict(library.sources)},
            'warnings': warnings, 'warning_counts': dict(Counter(w['code'] for w in warnings)),
            'not_transferred': not_transferred,
            'playlists': [{'name': p.name, 'id': p.id, 'parent': p.parent, 'tracks': len(p.tracks), 'smart': p.smart,
                           'folder': p.folder, **counts[p.id]} for p in library.playlists],
            'tag_paths': [entry['path'] for entry in review.updates]}

    def _warnings(self, library, staging, review, stale):
        warnings, seen = [], set()
        # For a song in the cloud, only the stage knows whether Serato DJ already has it.
        staged_cloud = {warning['track'] for warning in staging if warning['code'] == 'cloud_placeholder'}
        read = [warning for warning in library.warnings
                if warning['code'] != 'cloud_placeholder' or warning.get('track') not in staged_cloud]
        for warning in read + staging:
            code, track = warning['code'], library.tracks.get(warning.get('track'))
            if code in ('missing_grid', 'grid_read', 'analysis_path') and track:
                warning = {**warning, 'path': track.path}
            # The reader and the stage both report a song that can't be used.
            if code in ('missing_file', 'cloud_placeholder'):
                if (code, warning.get('track')) in seen:
                    continue
                seen.add((code, warning.get('track')))
            warnings.append(warning)
        warnings += review.warnings
        if any(Path(entry['path']).suffix.lower() == '.mp3' for entry in review.updates):
            warnings.append({'code': 'mp3_timing', 'message': 'Some MP3 decoders differ by 26–50 ms. '
                             'Listen to the cues in your MP3 files before you play.'})
        if stale:
            warnings.append({'code': 'stale_preview', 'message': 'A library or playlist file changed during the '
                             "check, so these changes can't be written. Close the DJ apps, then check again."})
        return warnings

    def apply(self, ident: str, *, tags: bool) -> dict:
        """Write a reviewed sync. tags=False leaves every music file alone."""
        if type(tags) is not bool:
            raise SyncError('Choose whether to send cues and beat grids too.')
        job = self._job(ident)
        with self._exclusive():
            try:
                report = self._saved_report(job)
                if report['target'] != 'serato':
                    raise SyncError('This review is for a rekordbox XML file. Export it instead.')
                internal, updates = self._recovery_inputs(job, report)
                if (job / 'journal.json').exists():
                    raise SyncError(f'This review was already used. {CHECK_AGAIN}')
                if not report['summary']['available_tracks']:
                    raise SyncError(NO_SONGS)
                serato = internal['settings']['serato']
                if any(entry['destination'] == serato for entry in self.pending_recovery()):
                    raise SyncError('An earlier sync was cut off before it finished. Undo it first, then try again.')
                skipped = 0 if tags else len(updates)
                summary = {**report['summary'], 'skipped_tag_files': skipped}
                if not tags:
                    updates = []
                    summary.update(dict.fromkeys(('grid_updates', 'cue_files', 'cues_replaced', 'tag_files'), 0))
                result = {'status': 'complete', 'id': ident, 'summary': summary,
                          'not_transferred': report['not_transferred']}
                left_alone = ' Cues and beat grids were not sent, so your music files are unchanged.' if skipped else ''
                replaces_library = internal['database_changed'] or any(entry['grid_changed'] for entry in updates)
                with self._reserved(serato, updates):
                    if replaces_library or visible_stamp(serato) is None:
                        require_replaceable(serato)
                    try:
                        self._validate_review(job, internal)
                    except PermissionError:
                        require_replaceable(serato)
                        raise
                    if not (internal['database_changed'] or updates
                            or internal['state_before'] != internal['state_after']):
                        self.status = {**result, 'message': 'Nothing has changed since the last sync.' + left_alone}
                        return self.status
                    self.status = {'status': 'applying', 'id': ident, 'message': 'Saving what Undo needs…'}
                    journal = {'id': ident, 'status': 'applying', 'settings': internal['settings'],
                               'source': report['source'], 'sent': internal.get('sent', False),
                               'playlists': summary['playlists'],
                               'skipped_tag_files': skipped, 'database_started': False, 'database_installed': False}
                    try:
                        atomic_json(job / 'journal.json', journal)
                        self._write(job, journal, internal, updates)
                    except Exception as error:
                        return self._roll_back(job, error)
                self._prune(job)
                self.status = {**result, 'backup': str(job),
                               'message': f'Synced.{left_alone} Open Serato DJ to see it.'}
                return self.status
            except OperationCancelled:
                return self._cancelled(ident)
            except Exception as error:
                plain = plain_error(error, self.state_dir)
                self.status = {'status': 'error', 'message': str(plain), 'id': ident,
                               'can_keep': getattr(plain, 'can_keep', False), 'kept': list(getattr(plain, 'kept', ()))}
                if plain is error:
                    raise
                raise plain from error

    def _validate_review(self, job, internal):
        self._check_cancel()
        self.process_check()
        if time.time() - internal['created'] > REVIEW_SECONDS:
            raise SyncError(EXPIRED)
        if internal['source_path'] and fingerprint(internal['source_path']) != internal['source_fingerprint']:
            raise SyncError(f'{Path(internal["source_path"]).name} changed since the review. {CHECK_AGAIN}')
        if fingerprint(internal['settings']['serato']) != internal['target_fingerprint']:
            raise SyncError(SERATO_CHANGED)
        if file_stamp(self._ownership_file) != internal['manifest_stamp']:
            raise SyncError(f'Another sync finished since the review. {CHECK_AGAIN}')
        for path, stamp in internal['media'].items():
            self._check_cancel()
            require_reviewed_song(path, stamp)
        for path, stamp in internal['analysis_fingerprints'].items():
            if file_stamp(path) != stamp:
                raise SyncError(f'A rekordbox beat grid changed since the review. {CHECK_AGAIN}')
        if digest(job / 'staged.sqlite') != internal['staged_hash']:
            raise SyncError(STAGED_CHANGED)
        require_no_journals(internal['settings']['serato'])

    def _write(self, job, journal, internal, updates):
        serato = internal['settings']['serato']
        written = self._write_all_tags(job, updates)
        self._check_cancel()
        self.process_check()
        self._check_cancel()
        require_same_songs(written)
        if internal['database_changed'] or visible_stamp(serato) is None:
            require_replaceable(serato)
        if fingerprint(serato) != internal['target_fingerprint']:
            raise SyncError(SERATO_CHANGED)
        sizes = {entry['asset']: stamp['size'] for entry, (_, stamp, _) in zip(updates, written)
                 if entry['grid_changed'] and stamp['size'] != entry['stamp']['size']}
        if internal['database_changed'] or sizes:
            with TemporaryDirectory(prefix='install-', dir=job) as temp:
                staged, install_hash = job / 'staged.sqlite', internal['staged_hash']
                if sizes:
                    # The reviewed database stays as it was. Only finished tag writes give the final file sizes.
                    prepared = Path(temp) / 'install.sqlite'
                    prepared.touch(mode=0o600)
                    shutil.copyfile(staged, prepared)
                    if digest(prepared) != install_hash:
                        raise SyncError(STAGED_CHANGED)
                    finalize_sizes(prepared, sizes, internal['database_changed'])
                    staged, install_hash = prepared, digest(prepared)
                    self._check_cancel()
                    require_same_songs(written)
                self.process_check()
                journal.update(database_started=True, install_hash=install_hash)
                atomic_json(job / 'journal.json', journal)
                try:
                    self._install_database(staged, serato, internal['target_fingerprint'])
                except LibraryChanged:
                    # It never took the new library, so putting the sync back leaves it alone.
                    journal['database_started'] = False
                    atomic_json(job / 'journal.json', journal)
                    require_replaceable(serato)
                    raise
                except (OSError, SyncError):
                    require_replaceable(serato)
                    raise
                journal['database_installed'] = True
                atomic_json(job / 'journal.json', journal)
                if digest(serato) != install_hash:
                    raise SyncError("The new Serato library didn't match what was prepared.")
        self._check_cancel()
        if internal['state_before'] != internal['state_after']:
            journal['ownership_started'] = True
            atomic_json(job / 'journal.json', journal)
            self._save_ownership(internal['ownership_key'], internal['state_after'])
        journal.update(status='complete', completed_at=time.time())
        atomic_json(job / 'journal.json', journal)

    def _write_all_tags(self, job, updates):
        written = []
        if updates:
            self._check_apps()
        for index, entry in enumerate(updates):
            path = entry['path']
            self._check_cancel()
            self._check_apps_between_songs()
            self._progress(f'Writing cues and beat grids: {index + 1:,} / {len(updates):,}')
            with locked_media_file(path):
                stamp, new = unchanged_stamp(path, entry['stamp'], unpack_tags(entry['old'])), unpack_tags(entry['new'])
                require_reviewed_song(path, stamp)
                record = {'index': index, 'path': path, 'status': 'writing', 'before': stamp}
                record_path = job / 'tag-journal' / f'{index:07d}.json'
                atomic_json(record_path, record)

                def before_replace():
                    self._check_apps_between_songs()
                    self._save_copy_stamp(job, record, record_path)

                try:
                    write_tags(path, new, stamp, copy=record_copy(job, record), before_replace=before_replace)
                    self._tell_left(record, stamp)
                    record['status'] = 'written'
                finally:
                    record['after'] = file_stamp(path)
                    atomic_json(record_path, record)
                written.append((path, record['after'], new))
        return written

    def _install_database(self, source, destination, expected):
        """Replace a closed Serato library. The caller has checked that the DJ apps are quit."""
        destination = Path(destination)
        require_no_journals(destination)
        # One fixed name: a file left by a crash is overwritten and removed by the next install.
        temp = destination.with_name(INSTALL_COPY)
        try:
            temp.unlink(missing_ok=True)
            temp.touch(mode=0o600)
            shutil.copyfile(source, temp)
            temp.chmod(destination.stat().st_mode & 0o777)
            fsync_file(temp)
            require_no_journals(destination)
            if fingerprint(destination) != expected or not replace_unchanged(
                    temp, destination, expected[''], lambda: not has_journals(destination)):
                raise LibraryChanged('Your Serato library changed while the new one was being put in place.')
            fsync_file(destination)
        except OSError as error:
            plain = plain_error(error, destination)
            if plain is error:
                raise
            raise plain from error
        finally:
            temp.unlink(missing_ok=True)

    def _roll_back(self, job, error):
        """Put back a sync that failed or was stopped, while the library and the songs are still reserved."""
        cancelled = isinstance(error, OperationCancelled)
        error = plain_error(error, self.state_dir)
        self.status = {'status': 'stopping' if cancelled else 'restoring', 'id': job.name,
                       'message': 'Putting everything back before stopping…'}
        try:
            if (job / 'journal.json').exists():
                self._restore(job, automatic=True)
        except Exception as failure:
            recovery = plain_error(failure, self.state_dir)
            journal = load_json(job / 'journal.json')
            journal.update(status='recovery_required', error=str(error), recovery_error=str(recovery))
            atomic_json(job / 'journal.json', journal)
            unfinished = SyncError("The sync was cut off, and Cloud9Music couldn't put everything back yet. "
                                   + finish_with_undo(str(recovery)))
            unfinished.can_keep, unfinished.kept = getattr(recovery, 'can_keep', False), getattr(recovery, 'kept', ())
            raise unfinished from error
        if cancelled:
            return self._cancelled(job.name, 'Stopped. Your Serato library and cues were put back.')
        raise SyncError(f'The sync failed, and your Serato library and cues were put back. {error}') from error

    def restore(self, ident: str, *, keep_changes: bool = False) -> dict:
        """Undo a finished sync, or finish undoing one that was cut off.

        keep_changes=True leaves whatever changed since the sync, or can't be put back, and undoes the rest. The sync
        is then 'partly_restored', and Undo can run again for what is left.
        """
        job = self._job(ident)
        with self._exclusive():
            try:
                journal = self._saved_journal(job) if (job / 'journal.json').exists() else None
                if journal is None or journal['status'] == 'exported':
                    raise SyncError("There's nothing to undo for this sync.")
                serato = journal['settings']['serato']
                if journal['status'] not in UNFINISHED and any(
                        entry['destination'] == serato for entry in self.pending_recovery()):
                    raise SyncError('Another sync to this Serato library was cut off before it finished. '
                                    'Undo that one first, then try again.')
                _, updates, _ = self._undo_inputs(job)
                songs = updates or [record for _, record in self._tag_records(job, journal, updates) if record['path']]
                with self._reserved(serato, songs):
                    self.status = {'status': 'restoring', 'id': ident, 'message': 'Undoing the sync…'}
                    return self._restore(job, keep_changes=keep_changes)
            except Exception as error:
                plain = plain_error(error, self.state_dir)
                try:
                    journal = self._saved_journal(job)
                except (OSError, SyncError):
                    journal = {}
                if journal.get('restore_started') and journal['status'] != 'restored':
                    journal.update(status='recovery_required', recovery_error=str(plain))
                    atomic_json(job / 'journal.json', journal)
                if isinstance(error, OperationCancelled):
                    return self._cancelled(ident, 'Undo stopped. Use Undo again to put back the rest.')
                unfinished = journal.get('status') in UNFINISHED
                self.status = {'status': 'recovery_required' if unfinished else 'error', 'id': ident,
                               'message': str(plain), 'can_keep': getattr(plain, 'can_keep', False),
                               'kept': list(getattr(plain, 'kept', ()))}
                if plain is error:
                    raise
                raise plain from error

    def _restore(self, job, automatic=False, keep_changes=False):
        check_cancel = (lambda: None) if automatic else self._check_cancel
        journal = self._saved_journal(job)
        if journal['status'] == 'restored':
            raise SyncError('This sync was already undone.')
        check_cancel()
        self.process_check()
        internal, updates, backup_usable = self._undo_inputs(job)
        serato = journal['settings']['serato']
        records = self._tag_records(job, journal, updates)
        kept = []

        def attempt(kind, path, action, *args):
            try:
                return action(*args)
            except (OSError, SyncError) as error:
                if isinstance(error, OSError):
                    problem = {'song': cannot_write, 'library': cannot_replace}.get(kind, lambda _: None)(path)
                    if problem is None:
                        raise
                    error = problem
                if not error.can_keep:
                    raise
                kept.append({'kind': kind, 'path': str(path), 'message': str(error)})
                return None

        def refuse_unless_kept():
            if kept and not keep_changes:
                raise cannot_undo(kept)

        # A library this sync never touched, or already gave back, may have moved on.
        library = None
        if journal.get('database_started') and not journal.get('database_restored'):
            library = attempt('library', serato, self._database_state, journal, internal, backup_usable)
        if not kept:
            attempt('crates', self._ownership_file, self._check_crate_record, journal, internal)
        ready, later = [], self._written_later(job, records)
        for path, record in records:
            check_cancel()
            tags = attempt('song', record['path'], self._check_record, job, path, record, updates, later)
            if tags:
                ready.append((path, record, *tags))
        # Everything has been checked before the first file changes.
        refuse_unless_kept()
        put_back = []
        if ready:
            self._check_apps()
        for path, record, old, new in reversed(ready):
            check_cancel()
            stamp = attempt('song', record['path'], self._restore_song, job, journal, path, record, old, new,
                            check_cancel, kept)
            refuse_unless_kept()
            if stamp:
                put_back.append((record['path'], stamp, old))
        check_cancel()
        require_same_songs(put_back)
        if library:
            self.process_check()
            library_now = attempt('library', serato, self._database_state, journal, internal, backup_usable)
            refuse_unless_kept()
            if library_now and library_now != library:
                raise SyncError(CHANGED_DURING_UNDO)
            library = library_now
        if library:
            database_now, already_restored = library
            if not already_restored:
                journal.update(restore_started=True, status='recovery_required', kept=kept)
                atomic_json(job / 'journal.json', journal)
                already_restored = attempt('library', serato, self._put_back_library, job, serato, internal,
                                           database_now)
                refuse_unless_kept()
            if already_restored:
                journal['database_restored'] = True
                atomic_json(job / 'journal.json', journal)
        if internal and not journal.get('ownership_restored'):
            self._undo_ownership(journal, internal, any(entry['kind'] == 'library' for entry in kept))
        journal.update(status='partly_restored' if kept else 'restored', kept=kept, restore_started=False)
        atomic_json(job / 'journal.json', journal)
        self.status = {'status': journal['status'], 'id': job.name, 'kept': kept, 'message':
                       f'Undone, but {name_kept(kept)} stayed as they are now.' if kept else
                       'Undone. Your Serato library and the cues and beat grids in your music files are back '
                       'as they were.'}
        return self.status

    def _put_back_library(self, job, serato, internal, database_now):
        try:
            self._install_database(job / 'before.sqlite', serato, database_now)
        except (OSError, SyncError) as error:
            if problem := cannot_replace(serato):
                raise problem from error
            if isinstance(error, LibraryChanged):
                raise SyncError(CHANGED_DURING_UNDO) from error
            raise
        if digest(serato) != internal['backup_hash']:
            raise SyncError("The Serato library that was put back didn't match the backup. Use Undo again.")
        return True

    def _saved_journal(self, job):
        try:
            journal = json.loads((job / 'journal.json').read_text(encoding='utf-8'))
            if isinstance(journal['status'], str) and isinstance(journal['settings']['serato'], str):
                return journal
        except (ValueError, KeyError, TypeError):
            pass
        raise SyncError(RECORD_DAMAGED)

    def _undo_inputs(self, job):
        """The plan, the tags, and whether the library backup is good. A damaged plan or tags is None."""
        internal, updates, backup_usable = None, None, False
        try:
            plan = load_json(job / 'internal.json')
            internal = plan if PLAN_KEYS <= plan.keys() else None
        except (ValueError, AttributeError):
            pass
        if internal:
            if (job / 'tags.json').exists() and digest(job / 'tags.json') == internal['tags_hash']:
                updates = load_json(job / 'tags.json')
            backup_usable = ((job / 'before.sqlite').exists()
                             and digest(job / 'before.sqlite') == internal['backup_hash'])
        return internal, updates, backup_usable

    def _tag_records(self, job, journal, updates):
        records = []
        # macOS adds "._" files of its own on some disks.
        for path in sorted((job / 'tag-journal').glob('[0-9]*.json')):
            try:
                record = load_json(path)
                if not {'index', 'path', 'status', 'before'} <= record.keys() or not isinstance(record['path'], str):
                    raise ValueError('Incomplete tag record')
            except (ValueError, AttributeError):
                # The song itself still shows whether it was written.
                index = int(path.stem)
                song = updates[index]['path'] if updates else dict(enumerate(self._reviewed_paths(job))).get(index, '')
                record = {'index': index, 'path': song, 'status': 'writing', 'before': None}
            records.append((path, record))
        return records + self._missing_records(job, journal, updates, {int(path.stem) for path, _ in records})

    def _missing_records(self, job, journal, updates, found):
        """Songs without a record. Songs are written in order, so only the last ones can be 'unreached'."""
        if journal.get('skipped_tag_files'):
            return []
        songs = updates
        if songs is None:
            songs = [{'path': path, 'stamp': None} for path in self._reviewed_paths(job)]
        all_written = journal.get('completed_at') or journal.get('database_started')
        return [(None, {'index': index, 'path': song['path'], 'before': song['stamp'],
                        'status': 'lost' if all_written or index < max(found, default=0) else 'unreached'})
                for index, song in enumerate(songs) if index not in found]

    def _reviewed_paths(self, job):
        """The songs named in the review, for when nothing else still names them. Empty when that is damaged too."""
        try:
            return [str(path) for path in load_json(job / 'preview.json')['tag_paths']]
        except (OSError, ValueError, KeyError, TypeError):
            return []

    def _written_later(self, job, records):
        """The songs that a later sync wrote and hasn't put back, as (device, inode).

        Such a song can hold the very tags this sync wrote or replaced, but they are the later sync's now.
        """
        def reviewed(folder):
            # Written once, by the review. Two syncs of one song are always applied in the order of their reviews.
            return (folder / 'internal.json').stat().st_mtime_ns

        def identity(path):
            stamp = visible_stamp(path)
            return stamp and (stamp['device'], stamp['inode'])

        def put_back(record):
            try:
                return load_json(record)['status'] == 'restored'
            except (ValueError, KeyError, TypeError):
                return False

        songs, later = {identity(record['path']) for _, record in records if record['path']} - {None}, set()
        for journal in (self.state_dir / 'jobs').glob('*/journal.json') if songs else ():
            other = journal.parent
            try:
                if (other == job or load_json(journal)['status'] not in ('complete', 'partly_restored', *UNFINISHED)
                        or reviewed(other) <= reviewed(job)):
                    continue
                for index, entry in enumerate(load_json(other / 'tags.json')):
                    song, record = identity(entry['path']), other / 'tag-journal' / f'{index:07d}.json'
                    if song in songs and record.exists() and not put_back(record):
                        later.add(song)
            except (OSError, ValueError, KeyError, TypeError):
                # A damaged record of another sync must not block this Undo.
                continue
        return later

    def _database_state(self, journal, internal, backup_usable):
        """The library's fingerprint, and whether nothing in it needs putting back."""
        serato = journal['settings']['serato']
        Path(serato).with_name(INSTALL_COPY).unlink(missing_ok=True)
        current = fingerprint(serato)
        if current[''] is None:
            raise missing_file(serato) if backup_usable else keepable(UNDO_DAMAGED.format(serato))
        if has_journals(serato):
            raise cannot_replace(serato) or keepable(UNSAVED)
        if internal and same_file(internal['target_fingerprint'][''], current['']):
            return current, True
        held = digest(serato)
        if internal and held == internal['backup_hash']:
            return current, True
        if not backup_usable:
            raise keepable(UNDO_DAMAGED.format(serato))
        # The same bytes in a newer file are what undoing a later sync leaves behind.
        if held != journal['install_hash']:
            raise keepable(NEWER_EDITS)
        if problem := cannot_replace(serato):
            raise problem
        return current, False

    def _check_crate_record(self, journal, internal):
        if internal is None and journal.get('ownership_started') and not journal.get('ownership_restored'):
            raise keepable(UNDO_DAMAGED.format(self._ownership_file))

    def _undo_ownership(self, journal, internal, library_kept):
        """Match the crate record to the library: once when it went back, or for as long as it is kept."""
        key, before, after = internal['ownership_key'], internal['state_before'], internal['state_after']
        if not library_kept:
            if journal.get('ownership_started'):
                self._save_ownership(key, before)
            journal['ownership_restored'] = True
        elif before != after and self._read_ownership()[0].get(key, {}) == before:
            try:
                self._validate_ownership(Path(journal['settings']['serato']), after)
            except (SyncError, sqlite3.Error):
                # The kept library doesn't hold these crates.
                return
            # The crates this sync made stay in a kept library, so the next sync must know them.
            self._save_ownership(key, after)
            journal['ownership_started'] = True

    def _discard_leftover(self, job, path, record):
        """Remove the copy a crash left beside a song. It stays when its folder can't be written now."""
        copy, song = record_copy(job, record), Path(record['path'])
        try:
            discard_copy(copy)
        except OSError:
            if path is None and not os.path.lexists(copy):
                return
            if problem := cannot_write(song):
                raise problem from None
            if visible_stamp(song):
                raise

    def _check_record(self, job, path, record, updates, later):
        """The tags to put back and the ones the sync wrote, or None when this song needs nothing."""
        if record['status'] == 'restored':
            return None
        if not record['path']:
            raise keepable(NAME_DAMAGED)
        self._discard_leftover(job, path, record)
        song = Path(record['path'])
        stamp = visible_stamp(song)
        try:
            entry = updates[record['index']]
            if entry['path'] != record['path']:
                raise ValueError('Tag record path differs')
            old, new = unpack_tags(entry['old']), unpack_tags(entry['new'])
        except (KeyError, IndexError, TypeError, ValueError):
            old = new = None
        never_written = stamp and record['status'] != 'written' and same_data(record['before'], stamp)
        if path is None:
            held = None if never_written else held_tags(song)
            if never_written or held is not None and held == old:
                return None
            if record['status'] == 'lost' or held is not None and held == new:
                raise keepable(RECORD_LOST.format(song))
            return None
        if not never_written:
            if old is None:
                raise keepable(UNDO_DAMAGED.format(song))
            problem = cannot_write(song)
            if stamp is None:
                raise problem or missing_file(song)
            if cloud_only(song.stat()):
                raise keepable(f'This song is in the cloud, not on this Mac: {song}. '
                               'Download it to this Mac, then use Undo again.')
            # The stamp saved after a write may already be that of another app's edit, so only the tags count.
            held = held_tags(song)
            if held not in (old, new):
                raise problem if problem and held is None else changed_after_sync(song)
            if (stamp['device'], stamp['inode']) in later:
                raise changed_by_later_sync(song)
            for earlier in (entry['stamp'], record.get('after')):
                self._tell_left(record, earlier)
            if held == new:
                if problem:
                    raise problem
                # Later checks in this Undo compare the whole stamp, with today's device number.
                record['after'] = stamp
                return old, new
        if record['status'] != 'written':
            # Saved, so that what happens to this song from now on is not this Undo's business.
            record['status'] = 'restored'
            atomic_json(path, record)
        return None

    def _restore_song(self, job, journal, path, record, old, new, check_cancel, kept):
        """Put one song's tags back and return its new stamp. kept is what this Undo leaves so far."""
        song = Path(record['path'])
        self._check_apps_between_songs()

        def before_replace():
            check_cancel()
            self._check_apps_between_songs()
            self._save_copy_stamp(job, record, path)

        with locked_media_file(song):
            stamp = unchanged_stamp(song, record['after'], new)
            if stamp is None:
                raise changed_after_sync(song)
            if problem := cannot_write(song):
                raise problem
            # Saved before the copy exists, so a crash from here on is listed as needing recovery.
            previous = {'status': journal['status'], 'kept': journal.get('kept', [])}
            started = {'status': 'recovery_required', 'kept': list(kept)}
            if previous != started:
                journal.update(started)
                atomic_json(job / 'journal.json', journal)
            record.update(status='restoring', after=stamp)
            atomic_json(path, record)
            try:
                restore_tags(song, old, stamp, copy=record_copy(job, record), before_replace=before_replace)
            except Exception as error:
                self._tell_left(record, stamp)
                problem, held = cannot_write(song), held_tags(song)
                # write_tags notices a changed song before it replaces anything.
                untouched = held not in (None, old) or same_data(stamp, visible_stamp(song))
                if not journal.get('restore_started') and (isinstance(error, SongChanged) or untouched):
                    journal.update(previous)
                    atomic_json(job / 'journal.json', journal)
                if isinstance(error, OperationCancelled):
                    raise
                if problem and held in (None, old, new):
                    raise problem from error
                if problem or isinstance(error, SongChanged):
                    raise changed_after_sync(song) from error
                raise
            self._tell_left(record, stamp)
            if not journal.get('restore_started'):
                journal['restore_started'] = True
                atomic_json(job / 'journal.json', journal)
            record['status'] = 'restored'
            atomic_json(path, record)
            return file_stamp(song)

    def _recovery_inputs(self, job, report=None):
        """Load what a write or an Undo relies on, and refuse it if any of it changed."""
        try:
            internal, updates = load_json(job / 'internal.json'), load_json(job / 'tags.json')
            if not isinstance(internal, dict) or not isinstance(updates, list):
                raise SyncError(DAMAGED)
            if report is not None and (digest(job / 'internal.json') != report['plan_hash']
                                       or [entry['path'] for entry in updates] != report['tag_paths']):
                raise SyncError(DAMAGED)
            if digest(job / 'tags.json') != internal['tags_hash']:
                raise SyncError('The saved cues that Undo needs have changed, so nothing was written.')
            backup = job / 'before.sqlite'
            if digest(backup) != internal['backup_hash']:
                raise SyncError('The backup of your Serato library has changed, so nothing was written.')
            with closing(sqlite3.connect(backup.as_uri() + '?mode=ro&immutable=1', uri=True)) as conn:
                validate(conn)
                check_integrity(conn)
            return internal, updates
        except (OSError, ValueError, KeyError, TypeError, sqlite3.Error) as error:
            raise SyncError(BACKUP_DAMAGED) from error

    def preview_xml(self, settings: Settings, selected: list[str] | None, *, source: FileSource | None = None) -> dict:
        """Prepare a rekordbox XML file. source=None reads the Serato library."""
        validate_selection(selected)
        ident = str(uuid.uuid4())
        job = self._job(ident)
        with self._exclusive():
            self.status = {'status': 'scanning', 'message': 'Reading your playlists…', 'id': ident}
            try:
                durable_mkdir(job)
                self._drop_expired_reviews(job)
                origin = source.path if source else self._serato_path(settings)
                plan = {'source_path': str(origin), 'from_file': source is not None, 'selected': selected,
                        'folder_date': date.today().isoformat(), 'managed_ids': None}
                losses, names = [], {}
                damaged = source is None and self._read_ownership()[1]
                (xml, title, playlists, warnings, media, skipped, choices), plan['source_fingerprint'] = (
                    self._build_xml(job, plan, losses, names))
                plan.update(media=media, xml_hash=hashlib.sha256(xml).hexdigest())
                if damaged:
                    warnings.append(OWNERSHIP_DAMAGED)
                not_transferred = name_losses(summarize_losses(losses), names.get)
                report = {
                    'id': ident, 'target': 'xml', 'source': source.label if source else 'Serato DJ', 'status': 'ready',
                    'stale': fingerprint(origin) != plan['source_fingerprint'], 'created': time.time(),
                    'settings': asdict(settings), 'destination_folder': title, 'choices': choices,
                    'selected': selected, 'summary': {
                        'available_tracks': len(media), 'source_tracks': len(media) + skipped,
                        'playlists': sum(not p['folder'] or p['tracks'] > 0 for p in playlists),
                        'folders': sum(p['folder'] for p in playlists), 'tag_files': 0,
                        'warnings': len(warnings), 'not_transferred': len(not_transferred)},
                    'warnings': warnings, 'warning_counts': dict(Counter(w['code'] for w in warnings)),
                    'not_transferred': not_transferred, 'playlists': playlists, 'tag_paths': []}
                self._check_cancel()
                atomic_json(job / 'export.json', plan)
                report['plan_hash'] = digest(job / 'export.json')
                atomic_json(job / 'preview.json', report)
                self.status = {'status': 'ready', 'id': ident, 'summary': report['summary'],
                               'message': 'Review the playlists before saving the XML file.'}
                return report
            except OperationCancelled:
                shutil.rmtree(job, ignore_errors=True)
                return self._cancelled(ident)
            except Exception as error:
                shutil.rmtree(job, ignore_errors=True)
                self.status = {'status': 'error', 'message': str(error), 'id': ident}
                raise

    def _build_xml(self, job, plan, losses, names):
        origin = Path(plan['source_path'])
        if plan['from_file']:
            library = FileSource(origin).library(plan['selected'])
            export = make_library_export(library, plan['folder_date'], self._check_cancel,
                                         app_version=self.app_version)
            losses.extend(library.losses)
            names.update({ident: track_display_name(track) for ident, track in library.tracks.items()})
            return export, library.source_fingerprint
        with TemporaryDirectory(prefix='export-', dir=job) as temp, readable_serato_library():
            private = Path(temp) / origin.name
            source_fingerprint = snapshot(origin, private)
            if plan['managed_ids'] is None:
                plan['managed_ids'] = sorted(self._managed_crates(origin, private))
            self._progress('Checking crates, songs, cues and beat grids…')
            read_cached_tags, save_tag_cache = self._tag_reader()
            assets = {}
            export = make_export(private, plan['folder_date'], set(plan['managed_ids']), self._check_cancel,
                                 plan['selected'], origin, read_cached_tags=read_cached_tags, losses=losses,
                                 names=assets, app_version=self.app_version)
            names.update({ident: asset_display_name(asset) for ident, asset in assets.items()})
            save_tag_cache()
            return export, source_fingerprint

    def export_xml(self, ident: str) -> str:
        """Return the reviewed XML. Asking again returns the same bytes, even after the source changes."""
        job = self._job(ident)
        with self._exclusive():
            pending, artifact = job / 'export.tmp', job / 'rekordbox.xml'
            try:
                report = self._saved_report(job)
                if report['target'] != 'xml':
                    raise SyncError("This review is for Serato DJ, so there's no XML file to export.")
                delivery = load_json(job / 'journal.json')
                if delivery:
                    xml = artifact.read_bytes()
                    if hashlib.sha256(xml).hexdigest() != delivery['artifact_hash']:
                        raise SyncError(f'The saved XML file changed. {CHECK_AGAIN}')
                    return xml.decode('utf-8')
                self.status = {'status': 'exporting', 'id': ident, 'message': 'Making the XML file…'}
                if digest(job / 'export.json') != report['plan_hash']:
                    raise SyncError(DAMAGED)
                if report['stale'] or time.time() - report['created'] > REVIEW_SECONDS:
                    raise SyncError(EXPIRED if not report['stale'] else
                                    f'{report["source"]} changed during the check. {CHECK_AGAIN}')
                plan = load_json(job / 'export.json')
                self._validate_export(plan)
                (xml, *_), source_fingerprint = self._build_xml(job, plan, [], {})
                if (source_fingerprint != plan['source_fingerprint']
                        or hashlib.sha256(xml).hexdigest() != plan['xml_hash']):
                    raise SyncError(f'The playlists changed since the review. {CHECK_AGAIN}')
                self._validate_export(plan)
                pending.touch(mode=0o600)
                pending.write_bytes(xml)
                fsync_file(pending)
                durable_replace(pending, artifact)
                atomic_json(job / 'journal.json', {
                    'id': ident, 'status': 'exported', 'artifact_hash': plan['xml_hash'], 'completed_at': time.time(),
                    'settings': report['settings'], 'source': report['source'],
                    'playlists': report['summary']['playlists'], 'export_name': report['destination_folder'] + '.xml'})
                self.status = {'status': 'complete', 'id': ident, 'not_transferred': report['not_transferred'],
                               'message': 'Your XML file is ready. Import it in rekordbox.'}
                return xml.decode('utf-8')
            except Exception as error:
                self.status = {'status': 'error', 'message': str(error), 'id': ident}
                raise
            finally:
                pending.unlink(missing_ok=True)

    def _validate_export(self, plan):
        self._check_cancel()
        if fingerprint(plan['source_path']) != plan['source_fingerprint']:
            raise SyncError(f'{Path(plan["source_path"]).name} changed since the review. {CHECK_AGAIN}')
        for path, stamp in plan['media'].items():
            require_reviewed_song(path, stamp)

    def export_m3u(self, settings: Settings, selected: list[str] | None, folder: Path, *, source) -> dict:
        """Write the chosen playlists as M3U8 files. Nothing in any library changes."""
        validate_selection(selected)
        with self._exclusive():
            self.status = {'status': 'exporting', 'message': 'Reading your playlists…'}
            try:
                if isinstance(source, (FileSource, ListSource)):
                    library = source.library(selected)
                else:
                    with self._private_folder('m3u-') as temp:
                        if source == 'serato':
                            origin = self._serato_path(settings)
                            snapshot(origin, temp / origin.name)
                            with readable_serato_library():
                                library = read_crates(temp / origin.name, selected, origin,
                                                      managed_ids=self._managed_crates(origin, temp / origin.name))
                        else:
                            library = read_library(self._rekordbox_path(settings, source), temp, analysis=False,
                                                   progress=self._progress, check_cancel=self._check_cancel,
                                                   selected=selected, include_all_tracks=False)
                self._check_cancel()
                result = {**write_playlists(library, folder), 'warnings': [
                    warning for warning in library.warnings if warning['code'] == 'smart_unsupported']}
                self.status = {'status': 'complete', 'message': 'Your playlist files are ready.', **result}
                return result
            except OperationCancelled:
                return self._cancelled(None, 'Stopped. No playlist files were made.')
            except Exception as error:
                self.status = {'status': 'error', 'message': str(error)}
                raise

    def pending_recovery(self) -> list[dict]:
        return [entry for entry in self.history(limit=None) if entry['status'] in UNFINISHED]

    def history(self, limit: int | None = 20) -> list[dict]:
        result = []
        for path in (self.state_dir / 'jobs').glob('*/journal.json'):
            entry = {'id': path.parent.name, 'status': 'damaged', 'backup': str(path.parent), 'destination': '',
                     'error': RECORD_DAMAGED, 'database_changed': False, 'source': '', 'playlists': 0, 'kept': []}
            try:
                entry['date'] = path.stat().st_mtime
                journal = self._saved_journal(path.parent)
            except FileNotFoundError:
                # A sync that finishes while this list is being made may remove an old backup.
                continue
            except SyncError:
                result.append(entry)
                continue
            result.append({**entry, 'status': journal['status'], 'destination': journal['settings']['serato'],
                           'error': journal.get('error', ''), 'database_changed': bool(journal.get('database_started')),
                           'source': journal.get('source', ''), 'playlists': journal.get('playlists', 0),
                           'kept': journal.get('kept', []),
                           **({'export_name': journal['export_name']} if journal.get('export_name') else {})})
        result.sort(key=lambda entry: (entry['status'] not in UNFINISHED, -entry['date']))
        return result if limit is None else result[:limit]

    def _drop_expired_reviews(self, current):
        """Reviews that can no longer be used go: each holds two copies of the Serato library."""
        for job in (self.state_dir / 'jobs').iterdir():
            try:
                if (job != current and not (job / 'journal.json').exists()
                        and time.time() - job.stat().st_mtime > REVIEW_SECONDS):
                    shutil.rmtree(job, ignore_errors=True)
            except OSError:
                continue

    def _prune(self, current):
        """Keep the newest syncs that can be undone, and as many sends. Undone ones only fill the places left over."""
        self._drop_expired_reviews(current)
        finished = []
        for job in (self.state_dir / 'jobs').iterdir():
            # That sync is complete, so a failed clean-up must not make it look failed.
            try:
                journal = load_json(job / 'journal.json')
                if journal and journal['status'] in ('complete', 'partly_restored', 'restored'):
                    # A sync that was cut off has no completion time.
                    finished.append((job == current, journal['status'] != 'restored', journal.get('completed_at')
                                     or (job / 'journal.json').stat().st_mtime, bool(journal.get('sent')), job))
            except (OSError, ValueError, KeyError, TypeError, AttributeError):
                continue
        kept = Counter()
        for *_, sent, job in sorted(finished, reverse=True):
            kept[sent] += 1
            if kept[sent] <= KEPT_BACKUPS:
                continue
            try:
                (job / 'journal.json').unlink(missing_ok=True)
            except OSError:
                continue
            shutil.rmtree(job, ignore_errors=True)

    @contextmanager
    def _exclusive(self):
        if not self.lock.acquire(False):
            raise SyncError(BUSY)
        try:
            self.stop_requested.clear()
            yield
        except Exception as error:
            plain = plain_error(error, self.state_dir)
            if plain is error:
                raise
            if self.status['message'] == str(error):
                self.status = {**self.status, 'message': str(plain)}
            raise plain from error
        finally:
            self.lock.release()

    @contextmanager
    def _reserved(self, serato, updates):
        """Hold the Serato library and the music files against every other writer until the work is settled."""
        target = destination_lock(serato)
        if not target.acquire(False):
            raise SyncError('Another app is writing to this Serato library. Wait for it to finish, then try again.')
        try:
            media = acquire_media_batch(entry['path'] for entry in updates)
            try:
                yield
            finally:
                if media is not None:
                    media.release()
        finally:
            target.release()

    @contextmanager
    def _private_folder(self, prefix):
        # Only one operation runs at a time, so any earlier folder is a library copy left by a killed app.
        for leftover in self.state_dir.glob(prefix + '*'):
            shutil.rmtree(leftover, ignore_errors=True)
        with TemporaryDirectory(prefix=prefix, dir=self.state_dir) as temp:
            yield Path(temp)

    def _check_cancel(self):
        if self.stop_requested.is_set():
            raise OperationCancelled('Stopped by you.')

    def _cancelled(self, ident, message='Stopped. Nothing was changed.'):
        self.status = {'status': 'cancelled', 'message': message, 'id': ident}
        return self.status

    def _progress(self, message):
        self._check_cancel()
        self.status = {**self.status, 'message': message}

    def _job(self, ident):
        try:
            return self.state_dir / 'jobs' / str(uuid.UUID(ident))
        except (ValueError, TypeError, AttributeError):
            raise SyncError(f"That review doesn't exist. {CHECK_AGAIN}") from None

    def _saved_report(self, job):
        report = load_json(job / 'preview.json')
        if report is None:
            raise SyncError(f"That review doesn't exist. {CHECK_AGAIN}")
        return report

    def _serato_path(self, settings):
        path = Path(settings.serato or '').expanduser().resolve()
        if path.name != 'root.sqlite':
            raise SyncError("That isn't a Serato DJ 4 library. Choose its root.sqlite file.")
        return path

    def _rekordbox_path(self, settings, source='rekordbox'):
        if source != 'rekordbox':
            raise SyncError('Choose rekordbox, Serato DJ or a playlist file.')
        if not settings.rekordbox:
            raise SyncError("Cloud9Music can't find your rekordbox library. Open rekordbox once, then try again.")
        return Path(settings.rekordbox).expanduser().resolve()

    @property
    def _ownership_file(self):
        return self.state_dir / 'ownership.json'

    def _read_ownership(self):
        """The crates Cloud9Music made, and whether that record is damaged. Then none count as its own."""
        try:
            owned = load_json(self._ownership_file, {})
            whole = all(complete_ownership(state) and self._names_a_library(key, state)
                        for key, state in owned.items())
        except (ValueError, AttributeError):
            whole = False
        return (owned, False) if whole else ({}, True)

    @staticmethod
    def _names_a_library(key, state):
        if not key.startswith('forward:'):
            return 'root_id' in state
        libraries = json.loads(key.removeprefix('forward:'))
        return (isinstance(libraries, list) and len(libraries) == 2
                and all(isinstance(path, str) for path in libraries))

    def _save_ownership(self, key, state):
        owned, _ = self._read_ownership()
        owned[key] = state
        if not state:
            del owned[key]
        atomic_json(self._ownership_file, owned)

    def _validate_ownership(self, private, state, *, immutable=True, allow_renamed=False):
        query = '?mode=ro&immutable=1' if immutable else '?mode=ro'
        with closing(sqlite3.connect(private.as_uri() + query, uri=True)) as conn:
            validate_ownership(conn, state, allow_renamed=allow_renamed)

    def _managed_crates(self, serato, private):
        """Crates made from rekordbox. Sets sent under "Cloud9Music" are the DJ's own, so they stay visible."""
        ids = set()
        for key, state in self._read_ownership()[0].items():
            if not key.startswith('forward:') or json.loads(key.removeprefix('forward:'))[1] != str(serato):
                continue
            try:
                self._validate_ownership(private, state, immutable=False, allow_renamed=True)
            except SyncError:
                # A replaced library may reuse ids, so only verified crates are hidden.
                continue
            ids.update({state.get('root_id'), *state.get('archived_root_ids', []),
                        *state.get('archived_playlist_ids', []), *state.get('playlists', {}).values()} - {None})
        return ids

    def _tag_reader(self):
        path = self.state_dir / 'tag-cache.json'
        try:
            cache = load_json(path, {})
            entries = cache.get('entries', {}) if cache.get('version') == TAG_CACHE_VERSION else {}
        except (OSError, ValueError, AttributeError):
            entries = {}
        if not isinstance(entries, dict):
            entries = {}
        updated = dict(entries)

        def read(filename, stamp):
            filename = str(filename)
            entry = entries.get(filename)
            try:
                result = unpack_tags(entry['tags']) if stamp and entry and entry['stamp'] == stamp else None
            except (KeyError, ValueError, TypeError, AttributeError):
                result = None
            if result is None:
                result = read_tags(filename)
            if stamp and sum(map(len, result.values())) <= 8192:
                updated.pop(filename, None)
                updated[filename] = {'stamp': stamp, 'tags': pack_tags(result)}
                if len(updated) > TAG_CACHE_LIMIT:
                    updated.pop(next(iter(updated)))
            return result

        def save():
            if not updated or list(updated.items()) == list(entries.items()):
                return
            try:
                atomic_json(path, {'version': TAG_CACHE_VERSION, 'entries': updated})
            except OSError:
                pass

        return read, save
