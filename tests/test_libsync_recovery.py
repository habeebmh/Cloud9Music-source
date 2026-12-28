"""libsync.engine: undoing a sync, rolling back a failed one, and recovering one that was cut off.

Run: .venv/bin/python -m unittest tests.test_libsync_recovery
"""
import errno
import json
import os
import shutil
import signal
import sqlite3
import subprocess
import sys
import time
import unittest
from contextlib import closing, contextmanager
from pathlib import Path
from unittest import mock

from mutagen.id3 import TIT2
from mutagen.wave import WAVE

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import synctab  # noqa: E402
from libsync import engine as module, safety, tags as tags_module  # noqa: E402
from libsync.engine import Engine  # noqa: E402
from libsync.model import Cue, Track  # noqa: E402
from libsync.safety import SyncError, atomic_json, destination_lock  # noqa: E402
from libsync.sources import ListSource  # noqa: E402
from libsync.tags import beatgrid, build_tags, read_tags, write_tags  # noqa: E402
from tests.libsync_helpers import (FOLDER_BARRIERS, SyncCase, audio_hash, barrier, make_audio,  # noqa: E402
                                   make_wav, needs_ffmpeg, pcm)

BEATS = [(.25 + index / 2, index % 4 + 1, 120.) for index in range(8)] + [
    (4.25 + index * .6, index % 4 + 1, 100.) for index in range(8)]

# Applies a review in its own process and dies without any cleanup at one chosen point.
CRASH = '''
import json, os, sys
from pathlib import Path
from libsync import engine as module, safety
from libsync.engine import Engine
state, ident, stage, action = sys.argv[1:]
engine = Engine(Path(state), '1.2.3', process_check=lambda: None)
real_write, real_json, real_install = module.write_tags, module.atomic_json, engine._install_database
real_replace = safety.swap_files
calls = []


def write(path, *args, **options):
    calls.append(path)
    if stage == 'before write' and len(calls) == 2:
        os._exit(9)
    result = real_write(path, *args, **options)
    if stage == 'in write' and len(calls) == 2:
        os._exit(9)
    return result


def save(path, value):
    real_json(path, value)
    if Path(path).name != 'journal.json':
        return
    if stage == 'before install' and value.get('database_started'):
        os._exit(9)
    if stage == 'before close' and value.get('database_installed'):
        os._exit(9)


def install(*args):
    real_install(*args)
    if stage in ('after install', 'undo after install'):
        os._exit(9)


def replace(source, target):
    if stage in ('copy', 'undo copy'):
        os._exit(9)
    real_replace(source, target)
    if stage in ('replaced', 'undo replaced'):
        os._exit(9)


module.write_tags, module.atomic_json, engine._install_database = write, save, install
safety.swap_files = replace
if action == 'apply':
    engine.apply(ident, tags=True)
else:
    engine.restore(ident)
'''


class RecoveryCase(SyncCase):
    def setUp(self):
        super().setUp()
        for song in ('1', '2'):
            self.add_cue(song)
        self.add_grid('1', BEATS)
        old, _ = build_tags(Track('x', '', cues=[Cue(900, slot=2, label='Mine')]), {})
        write_tags(self.songs[0], {**old, 'Serato BeatGrid': beatgrid([(1., 1, 90.)])})
        self.old = self.contents()

    def contents(self):
        return [(read_tags(song), pcm(song)) for song in self.songs]

    def assertPutBack(self):
        self.assertEqual(self.root.read_bytes(), self.before)
        self.assertEqual(self.contents(), self.old)
        self.assertEqual(self.audio_files(), sorted(self.songs))
        self.assertEqual([path for path in self.root.parent.iterdir() if path.name != 'root.sqlite'], [])

    def crash(self, ident, stage, action='apply'):
        home = self.tmp / 'home'
        home.mkdir(exist_ok=True)
        result = subprocess.run([sys.executable, '-c', CRASH, str(self.state), ident, stage, action], cwd=ROOT,
                                env={**os.environ, 'HOME': str(home), 'TMPDIR': str(self.tmp),
                                     'PYTHONPATH': str(ROOT)},
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 9, result.stderr)

    def fail_install(self):
        """Fail when the new library is put in place, but not when the backup goes back."""
        real = Engine._install_database

        def install(engine, source, *args):
            if Path(source).name != 'before.sqlite':
                raise OSError('disk full')
            real(engine, source, *args)

        return self.patch('libsync.engine.Engine._install_database', install)

    def journal(self, ident):
        return json.loads((self.state / 'jobs' / ident / 'journal.json').read_text())


class Undo(RecoveryCase):
    def test_undo_puts_back_the_library_and_the_cues(self):
        engine = self.engine()
        report = self.sync(engine)
        self.assertNotEqual(self.contents(), self.old)
        result = engine.restore(report['id'])
        self.assertEqual(result['status'], 'restored')
        self.assertNotIn('identical', result['message'])
        self.assertPutBack()
        with self.assertRaisesRegex(SyncError, 'already undone'):
            engine.restore(report['id'])
        self.assertEqual(self.engine().history()[0]['status'], 'restored')
        self.assertEqual(engine.preview(self.settings, None)['summary']['crates_added'], 3)

    def test_undo_restores_the_tempo_map(self):
        engine = self.engine()
        report = self.sync(engine)
        self.assertEqual(report['summary']['grid_updates'], 1)
        self.assertNotEqual(read_tags(self.songs[0])['Serato BeatGrid'], self.old[0][0]['Serato BeatGrid'])
        engine.restore(report['id'])
        self.assertEqual(read_tags(self.songs[0])['Serato BeatGrid'], self.old[0][0]['Serato BeatGrid'])

    def test_undo_refuses_when_serato_changed_since(self):
        engine = self.engine()
        report = self.sync(engine)
        self.serato("update space set revision=99")
        library, songs = self.root.read_bytes(), self.contents()
        with self.assertRaisesRegex(SyncError, 'would lose those newer edits'):
            engine.restore(report['id'])
        self.assertEqual((self.root.read_bytes(), self.contents()), (library, songs))
        self.assertEqual(engine.history()[0]['status'], 'complete')
        self.assertEqual(engine.pending_recovery(), [])

    def test_undo_refuses_when_a_song_changed_since(self):
        engine = self.engine()
        report = self.sync(engine)
        write_tags(self.songs[1], {'Serato Markers2': read_tags(self.songs[0])['Serato Markers2']})
        library, songs = self.root.read_bytes(), self.contents()
        with self.assertRaisesRegex(SyncError, 'changed after the sync'):
            engine.restore(report['id'])
        self.assertEqual((self.root.read_bytes(), self.contents()), (library, songs))
        self.assertEqual(engine.history()[0]['status'], 'complete')

    def test_undo_checks_each_song_again_before_replacing_it(self):
        engine = self.engine()
        report = self.sync(engine)
        mine = {'Serato BeatGrid': beatgrid([(3., 1, 101.)])}

        def edit():
            if list(self.songs[0].parent.glob('.~c9-*-0000000.wav')):
                write_tags(self.songs[0], mine)

        self.patch('libsync.engine.APPS_CHECK_SECONDS', 0)
        with self.assertRaisesRegex(SyncError, 'changed after the sync'):
            self.engine(edit).restore(report['id'])
        self.assertEqual(read_tags(self.songs[0]), mine)
        self.assertEqual(self.audio_files(), sorted(self.songs))

    def test_undo_refuses_while_the_apps_are_open(self):
        report = self.sync(self.engine())
        library = self.root.read_bytes()
        self.patch('libsync.safety.running_dj_apps', return_value=['Serato DJ Pro'])
        with self.assertRaisesRegex(SyncError, 'Quit Serato DJ Pro first, then try again.'):
            Engine(self.state, '1').restore(report['id'])
        self.assertEqual(self.root.read_bytes(), library)

    def test_two_syncs_are_undone_newest_first(self):
        engine = self.engine()
        first = self.sync(engine)
        self.add_playlist('q', 'Second', ['3'])
        second = self.sync(engine)
        with self.assertRaisesRegex(SyncError, 'Undo newer syncs first'):
            engine.restore(first['id'])
        engine.restore(second['id'])
        engine.restore(first['id'])
        self.assertPutBack()

    def test_undo_never_opens_a_song_that_went_to_the_cloud(self):
        engine = self.engine()
        report = self.sync(engine)
        library = self.root.read_bytes()
        self.put_in_cloud(self.songs[0])
        with self.assertRaisesRegex(SyncError, 'Download it to this Mac, then use Undo again'):
            engine.restore(report['id'])
        self.assertEqual(self.root.read_bytes(), library)

    def test_a_damaged_backup_changes_nothing(self):
        for name in ('before.sqlite', 'tags.json'):
            with self.subTest(name=name):
                self.tearDown()
                self.setUp()
                engine = self.engine()
                report = self.sync(engine)
                library, songs = self.root.read_bytes(), self.contents()
                (self.state / 'jobs' / report['id'] / name).write_bytes(b'broken')
                with self.assertRaisesRegex(SyncError, 'nothing was written'):
                    engine.restore(report['id'])
                self.assertEqual((self.root.read_bytes(), self.contents()), (library, songs))

    def test_a_failed_undo_can_be_used_again(self):
        engine = self.engine()
        report = self.sync(engine)
        with mock.patch.object(engine, '_install_database', side_effect=OSError('disk full')):
            with self.assertRaises(OSError):
                engine.restore(report['id'])
        self.assertEqual([entry['id'] for entry in self.engine().pending_recovery()], [report['id']])
        self.assertEqual(self.contents(), self.old)
        self.engine().restore(report['id'])
        self.assertPutBack()

    def test_a_failure_before_the_first_song_leaves_the_sync_finished(self):
        engine = self.engine()
        report = self.sync(engine)
        with mock.patch.object(module, 'restore_tags', side_effect=OSError('disk full')):
            with self.assertRaises(OSError):
                engine.restore(report['id'])
        self.assertEqual(self.journal(report['id'])['status'], 'complete')
        self.assertEqual(self.audio_files(), sorted(self.songs))
        engine.restore(report['id'])
        self.assertPutBack()

    def test_a_stopped_undo_can_be_finished(self):
        engine = self.engine()
        report = self.sync(engine)
        real = safety.swap_files

        def stop(source, target):
            real(source, target)
            engine.request_stop()

        with mock.patch.object(safety, 'swap_files', stop):
            self.assertEqual(engine.restore(report['id'])['status'], 'cancelled')
        self.assertEqual(len(engine.pending_recovery()), 1)
        engine.restore(report['id'])
        self.assertPutBack()

    @needs_ffmpeg
    def test_every_format_comes_back_with_the_same_audio(self):
        for suffix in ('mp3', 'flac', 'm4a', 'aiff'):
            with self.subTest(format=suffix):
                song = make_audio(self.tmp / 'music' / f'song.{suffix}')
                self.rekordbox("delete from djmdContent where ID='9'")
                self.rekordbox("insert into djmdContent values('9',?,'nine',null,12000,null)", str(song))
                self.rekordbox("delete from djmdCue where ContentID='9'")
                self.add_cue('9')
                tags, audio = read_tags(song), audio_hash(song)
                engine = self.engine()
                report = self.sync(engine)
                self.assertNotEqual(read_tags(song), tags)
                self.assertEqual(audio_hash(song), audio)
                engine.restore(report['id'])
                self.assertEqual((read_tags(song), audio_hash(song)), (tags, audio))


class RollBack(RecoveryCase):
    def fail_and_check(self, engine):
        report = engine.preview(self.settings, None)
        with self.assertRaisesRegex(SyncError, 'were put back'):
            engine.apply(report['id'], tags=True)
        self.assertPutBack()
        self.assertEqual(engine.pending_recovery(), [])
        self.assertEqual(self.journal(report['id'])['status'], 'restored')
        return report

    def test_a_failed_tag_write_puts_earlier_songs_back(self):
        calls = []

        def write(path, *args, **options):
            calls.append(path)
            if len(calls) == 2:
                raise OSError('read only')
            write_tags(path, *args, **options)

        self.patch('libsync.engine.write_tags', write)
        self.fail_and_check(self.engine())
        self.assertEqual(len(calls), 2)

    def test_a_song_that_becomes_unwritable_after_the_review_is_rolled_back(self):
        self.songs.append(self.add_song('4', 'alone'))
        self.add_cue('4')
        self.old = self.contents()
        for command in FOLDER_BARRIERS:
            with self.subTest(command=command):
                engine = self.engine()
                report = engine.preview(self.settings, None)
                self.assertEqual(report['summary']['tag_files'], 3)
                with barrier(self.songs[3].parent, command):
                    with self.assertRaisesRegex(SyncError, 'were put back.*In Finder'):
                        engine.apply(report['id'], tags=True)
                self.assertPutBack()
                self.assertEqual(self.journal(report['id'])['status'], 'restored')

    def test_a_failed_install_puts_the_songs_back(self):
        engine = self.engine()
        self.fail_install()
        self.fail_and_check(engine)

    def test_a_failure_after_the_install_puts_the_library_back(self):
        real = module.atomic_json

        def save(path, value):
            if Path(path).name == 'ownership.json' and not getattr(save, 'failed', False):
                save.failed = True
                raise OSError('full')
            real(path, value)

        self.patch('libsync.engine.atomic_json', save)
        self.fail_and_check(self.engine())

    def test_an_app_opened_during_the_sync_stops_it(self):
        checks = []

        def check():
            checks.append(1)
            if len(checks) == 3:
                raise SyncError('Quit rekordbox first, then try again.')

        report = self.engine().preview(self.settings, None)
        with self.assertRaisesRegex(SyncError, 'Quit rekordbox first'):
            self.engine(check).apply(report['id'], tags=True)
        self.assertPutBack()

    def test_stopping_during_the_sync_puts_everything_back(self):
        engine = self.engine()
        report = engine.preview(self.settings, None)

        def write(*args, **options):
            write_tags(*args, **options)
            engine.request_stop()

        self.patch('libsync.engine.write_tags', write)
        self.assertEqual(engine.apply(report['id'], tags=True)['status'], 'cancelled')
        self.assertPutBack()
        self.assertEqual(engine.pending_recovery(), [])

    def test_a_roll_back_that_cannot_finish_is_offered_as_recovery(self):
        engine = self.engine()
        report = engine.preview(self.settings, None)
        self.fail_install()
        with mock.patch.object(module, 'restore_tags', side_effect=OSError('disk full')):
            with self.assertRaisesRegex(SyncError, 'use Undo to finish'):
                engine.apply(report['id'], tags=True)
        self.assertEqual([entry['id'] for entry in engine.pending_recovery()], [report['id']])
        another = engine.preview(self.settings, None)
        with self.assertRaisesRegex(SyncError, 'Undo it first'):
            engine.apply(another['id'], tags=True)
        self.engine().restore(report['id'])
        self.assertPutBack()

    def test_a_roll_back_that_cannot_finish_says_what_to_do_once(self):
        for problem, ending in ((OSError('failed'), 'failed Then use Undo to finish.'),
                                (SyncError('It is full. Free some space, then try again.'),
                                 'It is full. Free some space, then use Undo to finish.'),
                                (None, 'connect it, then use Undo again.')):
            with self.subTest(ending=ending):
                self.tearDown()
                self.doCleanups()
                self.setUp()
                engine = self.engine()
                report = engine.preview(self.settings, None)
                self.fail_install()

                def check(engine_, *args):
                    self.songs[1].unlink(missing_ok=True)
                    return real(engine_, *args)

                real = Engine._check_record
                broken = (mock.patch.object(module, 'restore_tags', side_effect=problem) if problem else
                          mock.patch.object(Engine, '_check_record', check))
                with broken, self.assertRaises(SyncError) as caught:
                    engine.apply(report['id'], tags=True)
                self.assertTrue(str(caught.exception).endswith(ending), caught.exception)

    def test_the_library_and_songs_stay_reserved_while_rolling_back(self):
        engine = self.engine()
        held = []

        def restore(*args, **options):
            lock = destination_lock(self.root)
            free = lock.acquire(False)
            held.append(not free)
            if free:
                lock.release()
            return real(*args, **options)

        real = module.restore_tags
        self.patch('libsync.engine.restore_tags', restore)
        self.fail_install()
        self.fail_and_check(engine)
        self.assertTrue(held and all(held))
        lock = destination_lock(self.root)
        self.assertTrue(lock.acquire(False))
        lock.release()

    def test_a_library_saved_during_the_tag_writes_is_kept(self):
        engine = self.engine()
        report = engine.preview(self.settings, None)

        def write(*args, **options):
            write_tags(*args, **options)
            self.serato('update space set revision=revision+1')

        self.patch('libsync.engine.write_tags', write)
        with self.assertRaisesRegex(SyncError, 'library changed since the review'):
            engine.apply(report['id'], tags=True)
        self.assertEqual(self.contents(), self.old)
        self.assertNotEqual(self.root.read_bytes(), self.before)
        self.assertEqual(self.crate_names(), [])
        self.assertEqual(engine.pending_recovery(), [])

    def test_the_install_checks_the_library_once_more(self):
        engine = self.engine()
        expected = module.fingerprint(self.root)
        self.serato('update space set revision=99')
        library = self.root.read_bytes()
        with self.assertRaisesRegex(SyncError, 'changed while'):
            engine._install_database(self.master, self.root, expected)
        self.assertEqual(self.root.read_bytes(), library)
        self.assertEqual([path.name for path in self.root.parent.iterdir()], ['root.sqlite'])

    def test_a_song_replaced_during_a_failed_write_is_kept(self):
        engine = self.engine()
        report = engine.preview(self.settings, None)

        def write(path, *args, **options):
            Path(path).unlink()
            Path(path).write_bytes(b'another file')
            raise OSError('failed')

        self.patch('libsync.engine.write_tags', write)
        with self.assertRaisesRegex(SyncError, 'use Undo to finish'):
            engine.apply(report['id'], tags=True)
        self.assertEqual(sorted(song.read_bytes()[:4] for song in self.songs), [b'RIFF', b'RIFF', b'anot'])
        self.assertEqual(len(engine.pending_recovery()), 1)

    def test_a_song_changed_by_an_older_writer_is_never_overwritten(self):
        engine = self.engine()
        report = engine.preview(self.settings, None)
        real = module.require_same_songs
        mine = {'Serato Markers2': self.old[0][0]['Serato Markers2']}

        def legacy(stamps):
            write_tags(self.songs[1], mine)
            real(stamps)

        self.patch('libsync.engine.require_same_songs', legacy)
        with self.assertRaisesRegex(SyncError, 'changed after the sync'):
            engine.apply(report['id'], tags=True)
        self.assertEqual(read_tags(self.songs[1]), mine)
        self.assertEqual(self.root.read_bytes(), self.before)
        self.assertEqual(len(engine.pending_recovery()), 1)


class CutOff(RecoveryCase):
    def test_a_sync_killed_midway_is_found_and_undone_by_a_new_engine(self):
        for stage in ('before write', 'copy', 'replaced', 'in write', 'before install', 'after install',
                      'before close'):
            with self.subTest(stage=stage):
                self.tearDown()
                self.setUp()
                report = self.engine().preview(self.settings, None)
                self.crash(report['id'], stage)
                if stage != 'copy':
                    self.assertNotEqual(self.contents(), self.old)
                engine = self.engine()
                self.assertEqual([entry['id'] for entry in engine.pending_recovery()], [report['id']])
                engine.restore(report['id'])
                self.assertPutBack()
                self.assertEqual(engine.pending_recovery(), [])
                self.sync(engine)

    def test_an_undo_killed_midway_is_finished_by_a_new_engine(self):
        for stage in ('undo copy', 'undo replaced', 'undo after install'):
            with self.subTest(stage=stage):
                self.tearDown()
                self.setUp()
                report = self.sync(self.engine())
                self.crash(report['id'], stage, 'restore')
                engine = self.engine()
                self.assertEqual([entry['id'] for entry in engine.pending_recovery()], [report['id']])
                engine.restore(report['id'])
                self.assertPutBack()

    def test_a_library_used_after_a_crash_during_tag_writes_is_left_alone(self):
        report = self.engine().preview(self.settings, None)
        self.crash(report['id'], 'in write')
        self.serato('update space set revision=99')
        library = self.root.read_bytes()
        self.engine().restore(report['id'])
        self.assertEqual(self.root.read_bytes(), library)
        self.assertEqual(self.contents(), self.old)

    def test_unsaved_serato_changes_after_a_crash_are_never_overwritten(self):
        for stage in ('before install', 'after install', 'before close'):
            for suffix in ('-wal', '-journal'):
                with self.subTest(stage=stage, suffix=suffix):
                    self.tearDown()
                    self.setUp()
                    report = self.engine().preview(self.settings, None)
                    self.crash(report['id'], stage)
                    library, songs = self.root.read_bytes(), self.contents()
                    sidecar = Path(str(self.root) + suffix)
                    sidecar.write_bytes(b'unsaved')
                    engine = self.engine()
                    with self.assertRaisesRegex(SyncError, "hasn't finished saving"):
                        engine.restore(report['id'])
                    self.assertEqual((self.root.read_bytes(), self.contents()), (library, songs))
                    self.assertEqual(sidecar.read_bytes(), b'unsaved')
                    self.assertEqual(len(engine.pending_recovery()), 1)

    def leave_unsaved_edit(self):
        """What Serato DJ leaves when it is killed: an edit that is only in the -wal file."""
        files = [Path(f'{self.root}{suffix}') for suffix in ('', '-wal', '-shm')]
        with closing(sqlite3.connect(self.root)) as db:
            db.execute('pragma journal_mode=wal')
            db.execute('pragma wal_autocheckpoint=0')
            db.execute('update space set revision=99')
            db.commit()
            held = [path.read_bytes() for path in files]
        for path, data in zip(files, held):
            path.write_bytes(data)
        return dict(zip(files, held))

    def test_an_unsaved_edit_can_be_left_with_the_library(self):
        for finished in (True, False):
            with self.subTest(finished=finished):
                self.tearDown()
                self.setUp()
                engine = self.engine()
                if finished:
                    ident = self.sync(engine)['id']
                else:
                    ident = engine.preview(self.settings, None)['id']
                    self.crash(ident, 'before close')
                held = self.leave_unsaved_edit()
                with self.assertRaises(SyncError) as caught:
                    engine.restore(ident)
                self.assertEqual(str(caught.exception), "Serato DJ hasn't finished saving its library. "
                                 'Open Serato DJ, quit it, then use Undo again.')
                self.assertTrue(caught.exception.can_keep)
                self.assertEqual([entry['kind'] for entry in caught.exception.kept], ['library'])
                result = engine.restore(ident, keep_changes=True)
                self.assertEqual(result['status'], 'partly_restored')
                self.assertEqual({path: path.read_bytes() for path in held}, held)
                self.assertEqual((self.contents(), engine.pending_recovery()), (self.old, []))
                self.assertEqual(self.serato('select revision from space'), [(99,)])

    def test_a_locked_library_with_unsaved_changes_names_the_lock_first(self):
        ident = self.sync(self.engine())['id']
        held = self.leave_unsaved_edit()
        with barrier(self.root, ['chflags', 'uchg']):
            with self.assertRaisesRegex(SyncError, 'Your Serato library is locked') as caught:
                self.engine().restore(ident)
            self.assertNotIn('Open Serato DJ', str(caught.exception))
            self.engine().restore(ident, keep_changes=True)
        self.assertEqual({path: path.read_bytes() for path in held}, held)

    def test_a_song_edited_after_a_crash_is_never_overwritten(self):
        report = self.engine().preview(self.settings, None)
        self.crash(report['id'], 'replaced')
        mine = {'Serato BeatGrid': beatgrid([(3., 1, 101.)])}
        write_tags(self.songs[0], mine)
        engine = self.engine()
        with self.assertRaisesRegex(SyncError, 'changed after the sync') as caught:
            engine.restore(report['id'])
        self.assertTrue(caught.exception.can_keep)
        self.assertEqual(len(engine.pending_recovery()), 1)
        result = engine.restore(report['id'], keep_changes=True)
        self.assertEqual([entry['path'] for entry in result['kept']], [str(self.songs[0])])
        self.assertEqual(read_tags(self.songs[0]), mine)
        self.assertEqual(self.contents()[1:], self.old[1:])

    def test_a_crash_while_sending_a_list_is_undone_too(self):
        report = self.engine().preview(self.settings, None,
                                       source=ListSource('Friday', [{'path': str(self.songs[0]), 'title': 'One'}]))
        self.crash(report['id'], 'before close')
        self.assertIn('Friday', self.crate_names())
        self.engine().restore(report['id'])
        self.assertPutBack()


class SongWritten(RecoveryCase):
    """The callback that tells the app about each song whose size and date changed."""
    def setUp(self):
        super().setUp()
        self.calls = []
        self.stamps = [safety.file_stamp(song) for song in self.songs]

    def told(self, *args):
        self.calls.append(args)
        self.assertEqual(safety.file_stamp(args[0]), args[2])

    def engine(self, song_written=None):
        return Engine(self.state, '1.2.3', process_check=lambda: None, song_written=song_written or self.told)

    def assertFollowed(self, *songs):
        """The calls lead from each song's first stamp to the one it has now."""
        for index in songs:
            stamp = self.stamps[index]
            for path, before, after in self.calls:
                if path == str(self.songs[index]) and before == stamp:
                    stamp = after
            self.assertEqual(stamp, safety.file_stamp(self.songs[index]))

    def test_each_song_is_told_before_the_next_is_written(self):
        order, real = [], module.write_tags

        def write(path, *args, **options):
            order.append(('write', path))
            real(path, *args, **options)

        self.patch('libsync.engine.write_tags', write)
        songs = [str(song) for song in self.songs[:2]]
        self.sync(self.engine(lambda path, *_: order.append(('told', path))))
        self.assertEqual(order, [(step, song) for song in songs for step in ('write', 'told')])

    def test_a_sync_and_its_undo(self):
        engine = self.engine()
        report = self.sync(engine)
        self.assertEqual([call[0] for call in self.calls], [str(song) for song in self.songs[:2]])
        self.assertFollowed(0, 1)
        engine.restore(report['id'])
        self.assertFollowed(0, 1)

    def test_a_rollback(self):
        self.fail_install()
        engine = self.engine()
        report = engine.preview(self.settings, None)
        with self.assertRaisesRegex(SyncError, 'were put back'):
            engine.apply(report['id'], tags=True)
        self.assertFollowed(0, 1)
        self.assertPutBack()

    def test_an_undo_after_a_crash(self):
        for stage, action in (('replaced', 'apply'), ('in write', 'apply'), ('undo replaced', 'restore')):
            with self.subTest(stage=stage):
                self.tearDown()
                self.setUp()
                engine = self.engine()
                report = self.sync(engine) if action == 'restore' else engine.preview(self.settings, None)
                self.crash(report['id'], stage, action)
                self.engine().restore(report['id'])
                self.assertFollowed(0, 1)
                self.assertPutBack()

    def replace_song(self, index):
        """Another recording takes a song's place. Like many new files, it has no Serato tags."""
        new = make_wav(self.tmp / 'new.wav', b'\x07\x00' * 9000)
        os.replace(new, self.songs[index])

    def told_of(self, index):
        return [call for call in self.calls if call[0] == str(self.songs[index])]

    def test_another_recording_is_never_told_after_undo(self):
        engine = self.engine()
        ident = self.sync(engine)['id']
        self.replace_song(1)
        self.calls.clear()
        engine.restore(ident)
        self.assertEqual(self.told_of(1), [])
        self.assertNotEqual(self.told_of(0), [])

    def test_another_recording_is_never_told_after_a_crash(self):
        for start_app in (False, True):
            for replaced in (False, True):
                with self.subTest(start_app=start_app, replaced=replaced):
                    self.tearDown()
                    self.setUp()
                    ident = self.sync(self.engine())['id']
                    self.crash(ident, 'undo replaced', 'restore')
                    if replaced:
                        self.replace_song(1)
                    self.calls.clear()
                    if start_app:
                        with mock.patch.object(synctab, 'tagged', lambda path, _: self.calls.append((path,))):
                            synctab._tell_cut_off(self.engine())
                    else:
                        self.engine().restore(ident)
                    self.assertEqual(self.told_of(1) == [], replaced)

    def test_another_recording_that_comes_right_after_the_swap_is_never_told(self):
        real = safety.swap_files

        def swap(source, target):
            real(source, target)
            if target == self.songs[1]:
                self.replace_song(1)

        engine = self.engine()
        with mock.patch.object(safety, 'swap_files', swap):
            ident = self.sync(engine)['id']
        engine.restore(ident)
        self.assertEqual(self.told_of(1), [])

    def test_a_song_whose_put_back_fails_after_it_was_replaced_is_told(self):
        real, calls = safety.fsync_dir, []

        def fail(folder):
            if folder == self.songs[0].parent and not calls:
                calls.append(1)
                raise OSError(errno.EIO, 'Input/output error')
            real(folder)

        engine = self.engine()
        ident = self.sync(engine)['id']
        with mock.patch.object(safety, 'fsync_dir', fail), self.assertRaises(OSError):
            engine.restore(ident)
        self.assertEqual(calls, [1])
        self.assertFollowed(0, 1)
        engine.restore(ident)
        self.assertFollowed(0, 1)
        self.assertPutBack()

    def test_an_error_in_it_stops_nothing(self):
        def fail(*args):
            self.calls.append(args)
            raise OSError('database is locked')

        engine = self.engine(fail)
        report = self.sync(engine)
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(engine.restore(report['id'])['status'], 'restored')
        self.assertPutBack()


class Backups(RecoveryCase):
    def test_no_music_file_is_copied_moved_or_added(self):
        engine = self.engine()
        report = self.sync(engine)
        self.assertEqual(self.audio_files(), sorted(self.songs))
        engine.restore(report['id'])
        self.assertEqual(self.audio_files(), sorted(self.songs))
        report = engine.preview(self.settings, None)
        self.fail_install()
        with self.assertRaisesRegex(SyncError, 'were put back'):
            engine.apply(report['id'], tags=True)
        self.assertEqual(self.audio_files(), sorted(self.songs))
        for path in self.state.rglob('*'):
            if path.is_file():
                self.assertNotEqual(path.read_bytes()[:4], b'RIFF')

    def send(self, engine, name):
        source = ListSource(name, [{'path': str(self.songs[0]), 'title': 'One'}])
        return self.sync(engine, source=source)['id']

    def jobs(self):
        return {path.name for path in (self.state / 'jobs').iterdir()}

    def test_only_ten_finished_backups_are_kept(self):
        engine = self.engine()
        sent = [self.send(engine, f'Set {number}') for number in range(12)]
        self.assertEqual(self.jobs(), set(sent[2:]))
        self.assertEqual([entry['id'] for entry in engine.history()], sent[:1:-1])
        engine.restore(sent[-1])
        self.assertNotIn('Set 11', self.crate_names())

    def test_one_that_needs_recovery_is_never_removed(self):
        engine = self.engine()
        first = self.send(engine, 'Set 0')
        path = self.state / 'jobs' / first / 'journal.json'
        for status in ('recovery_required', 'applying', 'something newer'):
            with self.subTest(status=status):
                atomic_json(path, {**json.loads(path.read_text()), 'status': status, 'completed_at': 1})
                with mock.patch.object(module.Engine, 'pending_recovery', return_value=[]):
                    for number in range(11):
                        self.send(engine, f'{status} {number}')
                self.assertIn(first, self.jobs())
        self.assertEqual(len(self.jobs()), 11)

    def test_old_unused_reviews_go_and_fresh_ones_stay(self):
        engine = self.engine()
        old, fresh = (engine.preview(self.settings, None)['id'] for _ in range(2))
        os.utime(self.state / 'jobs' / old, (time.time() - 7200,) * 2)
        self.send(engine, 'Set')
        self.assertNotIn(old, self.jobs())
        self.assertIn(fresh, self.jobs())

    def test_a_failed_clean_up_never_undoes_a_sync(self):
        engine = self.engine()
        self.patch('libsync.engine.KEPT_BACKUPS', 1)
        stuck = self.state / 'jobs' / self.send(engine, 'One')
        stuck.chmod(0o500)
        self.addCleanup(stuck.chmod, 0o700)
        report = engine.preview(self.settings, None, source=ListSource('Two', [{'path': str(self.songs[0])}]))
        self.assertEqual(engine.apply(report['id'], tags=True)['status'], 'complete')
        self.assertEqual(self.crate_names(), ['Cloud9Music', 'One', 'Two'])

    def test_syncs_already_undone_never_push_out_one_that_can_be_undone(self):
        self.patch('libsync.engine.KEPT_BACKUPS', 3)
        engine = self.engine()
        first = self.send(engine, 'First')
        undone = []
        for number in range(4):
            undone.append(self.send(engine, f'Undone {number}'))
            engine.restore(undone[-1])
        self.assertIn(first, self.jobs())
        self.assertLessEqual(len(self.jobs()), 4)
        second, third = self.send(engine, 'Second'), self.send(engine, 'Third')
        self.assertEqual(self.jobs(), {first, second, third})
        engine.restore(third)
        engine.restore(second)
        engine.restore(first)
        self.assertPutBack()

    def test_sends_and_syncs_each_keep_their_own_backups(self):
        self.patch('libsync.engine.KEPT_BACKUPS', 2)
        engine = self.engine()
        synced = [self.sync(engine, destination_mode='new')['id']]
        sent = [self.send(engine, f'Set {number}') for number in range(4)]
        self.assertEqual(self.jobs(), {*synced, *sent[-2:]})
        synced += [self.sync(engine, destination_mode='new')['id'] for _ in range(2)]
        self.assertEqual(self.jobs(), {*synced[-2:], *sent[-2:]})

    def test_expired_reviews_go_when_a_review_starts(self):
        engine = self.engine()
        for review in (engine.preview, engine.preview_xml):
            old, fresh = (engine.preview(self.settings, None)['id'] for _ in range(2))
            os.utime(self.state / 'jobs' / old, (time.time() - 7200,) * 2)
            review(self.settings, None)
            self.assertNotIn(old, self.jobs())
            self.assertIn(fresh, self.jobs())

    def test_a_damaged_record_of_one_sync_leaves_the_others_working(self):
        engine = self.engine()
        first, second = self.send(engine, 'One'), self.send(engine, 'Two')
        for damage in ('{', '[]', '{"id": "x"}', 'null'):
            with self.subTest(damage=damage):
                (self.state / 'jobs' / first / 'journal.json').write_text(damage)
                history = {entry['id']: entry['status'] for entry in engine.history()}
                self.assertEqual(history, {first: 'damaged', second: 'complete'})
                self.assertEqual(engine.pending_recovery(), [])
                with self.assertRaisesRegex(SyncError, 'record of this sync is damaged'):
                    engine.restore(first)
        third = self.send(engine, 'Three')
        engine.restore(third)
        engine.restore(second)
        self.assertEqual(self.crate_names(), ['Cloud9Music', 'One'])


class Apply(RecoveryCase):
    def test_a_review_without_a_usable_song_is_refused(self):
        engine = self.engine()
        source = ListSource('Friday', [{'path': str(self.tmp / 'gone.wav'), 'title': 'Gone'}])
        report = engine.preview(self.settings, None, source=source)
        self.assertEqual(report['summary']['available_tracks'], 0)
        with self.assertRaisesRegex(SyncError, "None of these songs are on this Mac, so there's nothing to sync."):
            engine.apply(report['id'], tags=True)
        self.assertPutBack()
        self.assertEqual(engine.history(), [])

    def test_leaving_the_cues_out_reports_no_tag_files(self):
        engine = self.engine()
        report = engine.preview(self.settings, None)
        self.assertEqual(report['summary']['tag_files'], 2)
        summary = engine.apply(report['id'], tags=False)['summary']
        self.assertEqual((summary['tag_files'], summary['cue_files'], summary['skipped_tag_files']), (0, 0, 2))
        self.assertEqual(self.contents(), self.old)

    def test_a_song_reached_through_a_link_keeps_the_link(self):
        link = self.tmp / 'music' / 'link.wav'
        link.symlink_to(self.songs[0])
        self.patch('libsync.engine.stage_library', self.with_cue(module.stage_library))
        engine = self.engine()
        report = self.sync(engine, source=ListSource('Friday', [{'path': str(link), 'title': 'One'}]))
        self.assertTrue(link.is_symlink())
        self.assertNotEqual(self.contents()[0], self.old[0])
        engine.restore(report['id'])
        self.assertTrue(link.is_symlink())
        self.assertEqual(self.contents(), self.old)

    def with_cue(self, real):
        def stage(library, *args, **options):
            for track in library.tracks.values():
                track.cues = [Cue(500, slot=1, label='Forced')]
            return real(library, *args, **options)
        return stage


class KeepChanges(RecoveryCase):
    def test_a_library_used_after_a_crash_can_be_kept(self):
        for stage in ('before install', 'after install', 'before close'):
            with self.subTest(stage=stage):
                self.tearDown()
                self.setUp()
                report = self.engine().preview(self.settings, None)
                self.crash(report['id'], stage)
                self.serato('update space set revision=99')
                library, engine = self.root.read_bytes(), self.engine()
                with self.assertRaisesRegex(SyncError, 'would lose those newer edits') as caught:
                    engine.restore(report['id'])
                self.assertTrue(caught.exception.can_keep)
                self.assertTrue(engine.status['can_keep'])
                result = engine.restore(report['id'], keep_changes=True)
                self.assertEqual([(entry['kind'], entry['path']) for entry in result['kept']],
                                 [('library', str(self.root))])
                self.assertIn('your Serato library', result['message'])
                self.assertEqual(self.root.read_bytes(), library)
                self.assertEqual(self.contents(), self.old)
                self.assertEqual(engine.pending_recovery(), [])
                self.sync(engine)

    def test_a_changed_song_is_left_and_the_rest_is_put_back(self):
        engine = self.engine()
        report = self.sync(engine)
        mine = {'Serato Markers2': self.old[0][0]['Serato Markers2']}
        write_tags(self.songs[1], mine)
        result = engine.restore(report['id'], keep_changes=True)
        self.assertEqual([(entry['kind'], entry['path']) for entry in result['kept']], [('song', str(self.songs[1]))])
        self.assertIn('1 song', result['message'])
        self.assertEqual(read_tags(self.songs[1]), mine)
        self.assertEqual(self.contents()[0], self.old[0])
        self.assertEqual(self.root.read_bytes(), self.before)
        self.assertEqual(engine.history()[0]['status'], 'partly_restored')

    def test_nothing_is_kept_when_nothing_changed(self):
        engine = self.engine()
        result = engine.restore(self.sync(engine)['id'], keep_changes=True)
        self.assertEqual(result['kept'], [])
        self.assertPutBack()

    def test_a_missing_song_says_to_connect_the_drive_and_can_be_left(self):
        engine = self.engine()
        report = self.sync(engine)
        self.songs[1].rename(self.tmp / 'away')
        with self.assertRaisesRegex(SyncError, 'connect it') as caught:
            engine.restore(report['id'])
        self.assertTrue(caught.exception.can_keep)
        self.assertEqual(len(engine.restore(report['id'], keep_changes=True)['kept']), 1)
        self.assertEqual(self.root.read_bytes(), self.before)

    def test_a_missing_library_says_to_connect_the_drive_and_can_be_left(self):
        engine = self.engine()
        report = self.sync(engine)
        self.root.unlink()
        with self.assertRaisesRegex(SyncError, 'connect it') as caught:
            engine.restore(report['id'])
        self.assertTrue(caught.exception.can_keep)
        self.assertEqual(engine.restore(report['id'], keep_changes=True)['kept'][0]['kind'], 'library')
        self.assertEqual(self.contents(), self.old)
        self.assertFalse(self.root.exists())

    def test_a_song_in_the_cloud_can_be_left_without_opening_it(self):
        engine = self.engine()
        report = self.sync(engine)
        self.put_in_cloud(self.songs[0])
        result = engine.restore(report['id'], keep_changes=True)
        self.assertEqual([entry['path'] for entry in result['kept']], [str(self.songs[0])])
        self.assertEqual(self.root.read_bytes(), self.before)

    def test_a_damaged_backup_puts_back_what_it_still_can(self):
        for name, songs_back, library_back in (('before.sqlite', True, False), ('tags.json', False, True),
                                               ('internal.json', False, False)):
            for missing in (False, True):
                with self.subTest(name=name, missing=missing):
                    self.tearDown()
                    self.setUp()
                    report = self.engine().preview(self.settings, None)
                    self.crash(report['id'], 'before close')
                    synced = self.root.read_bytes(), self.contents()
                    damaged = self.state / 'jobs' / report['id'] / name
                    damaged.unlink() if missing else damaged.write_bytes(b'broken')
                    engine = self.engine()
                    with self.assertRaisesRegex(SyncError, 'nothing was written') as caught:
                        engine.restore(report['id'])
                    self.assertTrue(caught.exception.can_keep)
                    self.assertEqual((self.root.read_bytes(), self.contents()), synced)
                    result = engine.restore(report['id'], keep_changes=True)
                    self.assertEqual(self.contents() == self.old, songs_back)
                    self.assertEqual(self.root.read_bytes() == self.before, library_back)
                    self.assertEqual({entry['kind'] for entry in result['kept']},
                                     {kind for kind, back in (('song', songs_back), ('library', library_back))
                                      if not back})
                    self.assertEqual(engine.pending_recovery(), [])
                    self.sync(engine)

    def test_a_damaged_song_record_is_settled_from_the_song(self):
        report = self.engine().preview(self.settings, None)
        self.crash(report['id'], 'before close')
        (self.state / 'jobs' / report['id'] / 'tag-journal' / '0000001.json').write_text('{')
        self.engine().restore(report['id'])
        self.assertPutBack()

    def test_a_song_whose_record_and_saved_tags_are_both_damaged_is_listed(self):
        for damage in ('{', '{}', '[]', '{"index": 1, "path": 5, "status": "written", "before": null}'):
            for plan in (True, False):
                with self.subTest(damage=damage, plan=plan):
                    self.tearDown()
                    self.setUp()
                    report = self.engine().preview(self.settings, None)
                    self.crash(report['id'], 'before close')
                    synced = self.contents()
                    job = self.state / 'jobs' / report['id']
                    (job / 'tag-journal' / '0000001.json').write_text(damage)
                    (job / 'tags.json').write_text('broken')
                    if not plan:
                        (job / 'preview.json').write_text('broken')
                    engine = self.engine()
                    with self.assertRaises(SyncError) as caught:
                        engine.restore(report['id'])
                    self.assertTrue(caught.exception.can_keep)
                    result = engine.restore(report['id'], keep_changes=True)
                    self.assertEqual([entry['kind'] for entry in result['kept']], ['song', 'song'])
                    self.assertEqual({entry['path'] for entry in result['kept']},
                                     {str(self.songs[0]), str(self.songs[1]) if plan else ''})
                    self.assertTrue(all('damaged' in entry['message'] for entry in result['kept']))
                    self.assertIn('2 songs', result['message'])
                    self.assertEqual(self.contents(), synced)
                    self.assertEqual(self.root.read_bytes(), self.before)
                    self.assertEqual(engine.pending_recovery(), [])

    def test_a_copy_left_by_a_crash_goes_even_when_its_record_is_damaged(self):
        report = self.engine().preview(self.settings, None)
        self.crash(report['id'], 'copy')
        self.assertGreater(len(self.audio_files()), len(self.songs))
        job = self.state / 'jobs' / report['id']
        (job / 'tag-journal' / '0000000.json').write_text('{')
        (job / 'tags.json').write_text('broken')
        result = self.engine().restore(report['id'], keep_changes=True)
        self.assertEqual([entry['path'] for entry in result['kept']], [str(self.songs[0])])
        self.assertPutBack()

    def test_a_damaged_crate_record_does_not_block_undo(self):
        engine = self.engine()
        report = self.sync(engine)
        (self.state / 'ownership.json').write_text('{')
        self.assertEqual(engine.restore(report['id'])['kept'], [])
        self.assertPutBack()
        self.assertEqual(engine.pending_recovery(), [])

    def test_a_kept_library_still_knows_the_crates_the_sync_made(self):
        report = self.engine().preview(self.settings, None)
        self.crash(report['id'], 'after install')
        self.serato('update space set revision=99')
        engine = self.engine()
        engine.restore(report['id'], keep_changes=True)
        crates = self.crate_names()
        self.sync(engine)
        self.assertEqual(self.crate_names(), crates)

    def test_a_kept_library_keeps_the_crate_record_of_a_newer_sync(self):
        engine = self.engine()
        first = self.sync(engine)
        self.add_playlist('q', 'Second', ['3'])
        self.sync(engine)
        owned = (self.state / 'ownership.json').read_bytes()
        engine.restore(first['id'], keep_changes=True)
        self.assertEqual((self.state / 'ownership.json').read_bytes(), owned)

    def test_a_song_put_back_and_then_edited_does_not_block_the_rest(self):
        report = self.sync(self.engine())
        self.crash(report['id'], 'undo after install', 'restore')
        mine = {'Serato BeatGrid': beatgrid([(3., 1, 101.)])}
        write_tags(self.songs[0], mine)
        self.assertEqual(self.engine().restore(report['id'])['kept'], [])
        self.assertEqual(read_tags(self.songs[0]), mine)
        self.assertEqual(self.contents()[1:], self.old[1:])

    def test_an_older_sync_waits_for_one_that_needs_recovery(self):
        engine = self.engine()
        first = self.sync(engine)
        self.add_playlist('q', 'Second', ['3'])
        second = engine.preview(self.settings, None)
        self.crash(second['id'], 'before install')
        engine, library = self.engine(), self.root.read_bytes()
        with self.assertRaisesRegex(SyncError, 'cut off.*Undo that one first'):
            engine.restore(first['id'])
        self.assertEqual(self.root.read_bytes(), library)
        engine.restore(second['id'])
        engine.restore(first['id'])
        self.assertPutBack()


class Drives(RecoveryCase):
    @contextmanager
    def remounted(self):
        """macOS may give a drive another device number each time it is connected."""
        real = safety.stat_stamp
        moved = lambda info: {**real(info), 'device': info.st_dev + 7}  # noqa: E731
        with mock.patch.object(safety, 'stat_stamp', moved), mock.patch.object(module, 'stat_stamp', moved), \
                mock.patch.object(tags_module, 'stat_stamp', moved):
            yield

    def test_undo_works_after_the_drive_was_connected_again(self):
        report = self.sync(self.engine())
        with self.remounted():
            self.engine().restore(report['id'])
        self.assertPutBack()

    def test_recovery_works_after_the_drive_was_connected_again(self):
        for stage in ('before write', 'copy', 'replaced', 'before install', 'after install', 'before close'):
            with self.subTest(stage=stage):
                self.tearDown()
                self.setUp()
                report = self.engine().preview(self.settings, None)
                self.crash(report['id'], stage)
                with self.remounted():
                    self.engine().restore(report['id'])
                self.assertPutBack()

    def watched(self):
        """An engine whose check for open DJ apps is slow to reach, with a log of the checks, writes and swaps."""
        log, apps, clock = [], [], [100.]
        real_write, real_swap = tags_module.replace_unchanged, module.replace_unchanged

        def check():
            log.append('check')
            if apps:
                raise SyncError(f'Quit {apps[0]} first, then try again.')

        def write(*args):
            log.append('song')
            return real_write(*args)

        def swap(*args):
            log.append('library')
            return real_swap(*args)

        self.patch('libsync.tags.replace_unchanged', write)
        self.patch('libsync.engine.replace_unchanged', swap)
        self.patch('libsync.engine.time.monotonic', lambda: clock[0])
        return self.engine(check), log, apps, clock

    def test_one_check_for_open_apps_serves_many_songs(self):
        for number in range(3):
            self.add_cue(str(number + 1), start=500 + number)
        engine, log, _, _ = self.watched()
        ident = engine.preview(self.settings, None)['id']
        engine.apply(ident, tags=True)
        written = log.copy()
        log.clear()
        engine.restore(ident)
        for steps in (written, log):
            first, last = steps.index('song'), len(steps) - 1 - steps[::-1].index('song')
            self.assertEqual(steps[first - 1], 'check')
            self.assertEqual(steps[first:last + 1], ['song'] * 3)
            self.assertEqual(steps[steps.index('library') - 1], 'check')

    def test_an_app_opened_between_songs_stops_the_work_within_a_second(self):
        for number in range(3):
            self.add_cue(str(number + 1), start=500 + number)
        engine, log, apps, clock = self.watched()
        real = module.write_tags

        def write(*args, **options):
            real(*args, **options)
            apps[:] = ['Serato DJ Pro']
            clock[0] += 1

        ident = engine.preview(self.settings, None)['id']
        with mock.patch.object(module, 'write_tags', write), self.assertRaisesRegex(SyncError, 'Quit Serato DJ Pro'):
            engine.apply(ident, tags=True)
        self.assertEqual(log.count('song'), 1)
        self.assertNotIn('library', log)
        apps.clear()
        engine.restore(ident)
        self.assertPutBack()

    def test_a_full_disk_is_named(self):
        full = OSError(errno.ENOSPC, 'No space left on device', '.~c9-copy')
        engine = self.engine()
        report = engine.preview(self.settings, None)
        with mock.patch.object(tags_module, 'clone_file', side_effect=full):
            with self.assertRaisesRegex(SyncError, 'were put back. This Mac\'s disk is full. Free some space'):
                engine.apply(report['id'], tags=True)
        self.assertPutBack()
        report = self.sync(engine)
        for target in ((tags_module, 'clone_file'), (module, 'replace_unchanged')):
            with self.subTest(target=target[1]), mock.patch.object(*target, side_effect=full):
                with self.assertRaisesRegex(SyncError, "^This Mac's disk is full. Free some space on it"):
                    engine.restore(report['id'])
        engine.restore(report['id'])
        self.assertPutBack()


@unittest.skipUnless(sys.platform == 'darwin', 'Finder tags and access lists are macOS features')
class SongDetails(RecoveryCase):
    TAG = 'com.apple.metadata:_kMDItemUserTags'

    def setUp(self):
        super().setUp()
        for song in self.songs[:2]:
            subprocess.run(['/usr/bin/xattr', '-w', self.TAG, 'Red', song], check=True)
            subprocess.run(['/bin/chmod', '+a', 'everyone allow read', song], check=True)
            os.utime(song, (10 ** 9, 10 ** 9))
        self.details = self.read_details()

    def read_details(self):
        return [(subprocess.run(['/usr/bin/xattr', '-p', self.TAG, song], capture_output=True, text=True).stdout,
                 subprocess.run(['/bin/ls', '-le', song], capture_output=True, text=True).stdout.splitlines()[1:],
                 song.stat().st_birthtime, song.stat().st_mode) for song in self.songs[:2]]

    def test_a_sync_an_undo_and_a_rollback_keep_them(self):
        self.assertEqual(self.details[0][:3], ('Red\n', [' 0: group:everyone allow read'], 10 ** 9))
        for clone in (True, False):
            with self.subTest(clone=clone):
                if not clone:
                    self.patch('libsync.safety.COPYFILE_CLONE', 0)
                engine = self.engine()
                report = self.sync(engine)
                self.assertNotEqual(self.contents(), self.old)
                self.assertEqual(self.read_details(), self.details)
                engine.restore(report['id'])
                self.assertPutBack()
                self.assertEqual(self.read_details(), self.details)
                report = engine.preview(self.settings, None)
                with mock.patch.object(module, 'finalize_sizes', side_effect=OSError('failed')), \
                        mock.patch.object(engine, '_install_database', side_effect=OSError('failed')):
                    with self.assertRaisesRegex(SyncError, 'were put back'):
                        engine.apply(report['id'], tags=True)
                self.assertPutBack()
                self.assertEqual(self.read_details(), self.details)


class PartUndo(RecoveryCase):
    """An Undo that left something can run again for the rest."""

    def away(self, song):
        return self.tmp / f'away-{song.name}'

    def undo_part(self, engine, ident):
        result = engine.restore(ident, keep_changes=True)
        self.assertEqual(result['status'], 'partly_restored')
        entry = next(entry for entry in engine.history() if entry['id'] == ident)
        self.assertEqual((entry['status'], entry['kept']), ('partly_restored', result['kept']))
        self.assertEqual(engine.pending_recovery(), [])
        return [(entry['kind'], entry['path']) for entry in result['kept']]

    def assertFinished(self, engine, ident):
        entry = next(entry for entry in engine.history() if entry['id'] == ident)
        self.assertEqual((entry['status'], entry['kept']), ('restored', []))

    def ownership(self):
        return json.loads((self.state / 'ownership.json').read_text())

    def test_everything_that_would_be_left_is_listed_before_anything_changes(self):
        engine = self.engine()
        report = self.sync(engine)
        self.songs[0].rename(self.away(self.songs[0]))
        with self.assertRaises(SyncError) as caught:
            engine.restore(report['id'])
        self.assertEqual(str(caught.exception), caught.exception.kept[0]['message'])
        write_tags(self.songs[1], {'Serato BeatGrid': beatgrid([(3., 1, 101.)])})
        self.serato('update space set revision=99')
        library, song = self.root.read_bytes(), self.songs[1].read_bytes()
        with self.assertRaisesRegex(SyncError, 'In all, 2 songs and your Serato library') as caught:
            engine.restore(report['id'])
        kept = caught.exception.kept
        self.assertEqual([(entry['kind'], entry['path']) for entry in kept],
                         [('library', str(self.root)), ('song', str(self.songs[0])), ('song', str(self.songs[1]))])
        self.assertTrue(all(entry['message'] for entry in kept))
        self.assertEqual((engine.status['kept'], engine.status['can_keep']), (kept, True))
        self.assertEqual((self.root.read_bytes(), self.songs[1].read_bytes()), (library, song))
        self.assertEqual(self.journal(report['id'])['status'], 'complete')
        self.assertEqual(engine.restore(report['id'], keep_changes=True)['kept'], kept)

    def test_a_missing_song_is_put_back_when_it_returns_and_a_newer_sync_stays(self):
        for keep in (False, True):
            with self.subTest(keep=keep):
                self.tearDown()
                self.setUp()
                engine = self.engine()
                first = self.sync(engine)['id']
                self.songs[0].rename(self.away(self.songs[0]))
                self.assertEqual(self.undo_part(engine, first), [('song', str(self.songs[0]))])
                self.assertEqual(self.root.read_bytes(), self.before)
                self.add_playlist('q', 'Second', ['3'])
                second = self.sync(engine)['id']
                library, owned, crates = self.root.read_bytes(), self.ownership(), self.crate_names()
                with self.assertRaisesRegex(SyncError, 'connect it, then use Undo again'):
                    engine.restore(first)
                self.assertEqual(self.undo_part(engine, first), [('song', str(self.songs[0]))])
                self.away(self.songs[0]).rename(self.songs[0])
                self.assertEqual(engine.restore(first, keep_changes=keep)['kept'], [])
                self.assertFinished(engine, first)
                self.assertEqual(self.contents()[0], self.old[0])
                self.assertEqual((self.root.read_bytes(), self.ownership()), (library, owned))
                self.sync(engine)
                self.assertEqual(self.crate_names(), crates)
                self.assertEqual(engine.history(limit=None)[0]['status'], 'complete')
                self.assertNotEqual(second, first)

    def test_a_song_that_was_in_the_cloud_is_put_back_once_it_is_on_this_mac(self):
        engine = self.engine()
        ident = self.sync(engine)['id']
        inode = self.songs[0].stat().st_ino
        with mock.patch.object(module, 'cloud_only', lambda info: info.st_ino == inode):
            self.assertEqual(self.undo_part(engine, ident), [('song', str(self.songs[0]))])
            with self.assertRaisesRegex(SyncError, 'in the cloud'):
                engine.restore(ident)
        engine.restore(ident)
        self.assertFinished(engine, ident)
        self.assertPutBack()

    def test_no_order_of_undos_brings_back_the_cue_of_an_undone_sync(self):
        engine = self.engine()
        start = self.sync(engine)['id']
        first, syncs = read_tags(self.songs[0]), []
        for position in (300, 100, 300):
            self.rekordbox('update djmdCue set InMsec=? where ContentID=1', position)
            syncs.append(self.sync(engine)['id'])
        same = read_tags(self.songs[0])
        a, b, c = syncs
        waits = 'A later sync changed this song too.*Undo the later sync first'
        with self.assertRaisesRegex(SyncError, waits) as caught:
            engine.restore(a)
        self.assertEqual([entry['path'] for entry in caught.exception.kept if entry['kind'] == 'song'],
                         [str(self.songs[0])])
        self.assertEqual(engine.restore(a, keep_changes=True)['status'], 'partly_restored')
        self.assertEqual(read_tags(self.songs[0]), same)
        self.assertEqual([engine.restore(ident)['status'] for ident in (c, b, a)], ['restored'] * 3)
        self.assertEqual(read_tags(self.songs[0]), first)
        engine.restore(start)
        self.assertPutBack()

    def test_a_song_that_already_looks_undone_waits_for_the_later_sync(self):
        engine = self.engine()
        self.sync(engine)
        first, syncs = read_tags(self.songs[0]), []
        for position in (300, 100):
            self.rekordbox('update djmdCue set InMsec=? where ContentID=1', position)
            syncs.append(self.sync(engine)['id'])
        self.assertEqual(engine.restore(syncs[0], keep_changes=True)['status'], 'partly_restored')
        for ident in reversed(syncs):
            self.assertEqual(engine.restore(ident)['status'], 'restored')
        self.assertEqual(read_tags(self.songs[0]), first)

    def test_a_kept_library_is_put_back_after_the_newer_sync_is_undone(self):
        for songs_too in (False, True):
            with self.subTest(songs_too=songs_too):
                self.tearDown()
                self.setUp()
                engine = self.engine()
                first = self.sync(engine)['id']
                self.add_playlist('q', 'Second', ['3'])
                if songs_too:
                    self.rekordbox("update djmdCue set Comment='Later' where ContentID='1'")
                second = self.sync(engine)['id']
                left = [('library', str(self.root))] + [('song', str(self.songs[0]))] * songs_too
                self.assertEqual(self.undo_part(engine, first), left)
                engine.restore(second)
                engine.restore(first)
                self.assertFinished(engine, first)
                self.assertPutBack()
                self.assertEqual(self.ownership(), {})
                self.assertEqual(self.sync(engine)['summary']['crates_added'], 4)

    def test_a_library_kept_after_a_crash_gives_up_its_crate_record_when_it_goes_back(self):
        ident = self.engine().preview(self.settings, None)['id']
        self.crash(ident, 'after install')
        installed, engine = self.root.read_bytes(), self.engine()
        self.serato('update space set revision=99')
        self.undo_part(engine, ident)
        self.assertNotEqual(self.ownership(), {})
        self.root.write_bytes(installed)
        engine.restore(ident)
        self.assertPutBack()
        self.assertEqual(self.ownership(), {})
        self.sync(engine)

    def test_undoing_a_sync_that_only_changed_songs_keeps_a_newer_crate_record(self):
        engine = self.engine()
        self.sync(engine)
        self.rekordbox("update djmdCue set Comment='Later' where ContentID='1'")
        songs_only = self.sync(engine)['id']
        self.add_playlist('q', 'Second', ['3'])
        self.sync(engine)
        owned = self.ownership()
        engine.restore(songs_only, keep_changes=True)
        self.assertEqual(self.ownership(), owned)
        self.sync(engine)

    def test_an_undo_killed_during_the_second_try_is_finished(self):
        engine = self.engine()
        ident = self.sync(engine)['id']
        self.songs[0].rename(self.away(self.songs[0]))
        self.undo_part(engine, ident)
        self.away(self.songs[0]).rename(self.songs[0])
        for stage in ('undo copy', 'undo replaced'):
            self.crash(ident, stage, 'restore')
            self.assertEqual(len(self.engine().pending_recovery()), 1)
        self.engine().restore(ident)
        self.assertPutBack()
        self.assertFinished(engine, ident)

    def test_a_failed_second_try_blocks_nothing_when_no_song_changed(self):
        engine = self.engine()
        ident = self.sync(engine)['id']
        self.songs[0].rename(self.away(self.songs[0]))
        self.undo_part(engine, ident)
        self.away(self.songs[0]).rename(self.songs[0])
        with mock.patch.object(module, 'restore_tags', side_effect=OSError('failed')):
            with self.assertRaises(OSError):
                engine.restore(ident)
        self.assertEqual(engine.pending_recovery(), [])
        self.sync(engine)

    def test_a_song_changed_during_the_undo_blocks_nothing(self):
        engine = self.engine()
        ident = self.sync(engine)['id']

        def edit():
            for song in self.songs[:2]:
                if list(song.parent.glob('.~c9-*')):
                    write_tags(song, {})

        self.patch('libsync.engine.APPS_CHECK_SECONDS', 0)
        with self.assertRaises(SyncError) as caught:
            self.engine(edit).restore(ident)
        self.assertEqual([entry['path'] for entry in caught.exception.kept], [str(self.songs[1])])
        self.assertEqual(engine.pending_recovery(), [])
        self.assertEqual(self.journal(ident)['status'], 'complete')

    def test_a_backup_that_is_no_longer_needed_can_be_damaged(self):
        engine = self.engine()
        ident = self.sync(engine)['id']
        self.songs[0].rename(self.away(self.songs[0]))
        self.undo_part(engine, ident)
        (self.state / 'jobs' / ident / 'before.sqlite').unlink()
        self.away(self.songs[0]).rename(self.songs[0])
        engine.restore(ident)
        self.assertPutBack()

    def test_a_part_undone_sync_is_kept_as_long_as_a_finished_one(self):
        self.patch('libsync.engine.KEPT_BACKUPS', 3)
        for crash in (False, True):
            with self.subTest(crash=crash):
                self.tearDown()
                self.setUp()
                ident = self.engine().preview(self.settings, None)['id']
                self.crash(ident, 'before close') if crash else self.engine().apply(ident, tags=True)
                engine = self.engine()
                self.songs[0].rename(self.away(self.songs[0]))
                self.undo_part(engine, ident)
                self.away(self.songs[0]).rename(self.songs[0])
                sent = []
                for number in range(4):
                    source = ListSource(f'Set {number}', [{'path': str(self.songs[2]), 'title': 'Three'}])
                    sent.append(self.sync(engine, source=source)['id'])
                    engine.restore(sent[-1])
                self.assertTrue((self.state / 'jobs' / ident).exists())
                for number in range(3):
                    self.sync(engine, destination_mode='new')
                self.assertFalse((self.state / 'jobs' / ident).exists())

    def record(self, ident, index):
        return self.state / 'jobs' / ident / 'tag-journal' / f'{index:07d}.json'

    def test_a_lost_song_record_is_listed(self):
        for stage, index in ((None, 0), (None, 1), ('before install', 0), ('before install', 1), ('in write', 0),
                             ('in write', 1)):
            with self.subTest(stage=stage, index=index):
                self.tearDown()
                self.setUp()
                ident = self.engine().preview(self.settings, None)['id']
                self.crash(ident, stage) if stage else self.engine().apply(ident, tags=True)
                self.record(ident, index).unlink()
                engine, song = self.engine(), self.songs[index]
                synced = read_tags(song)
                with self.assertRaisesRegex(SyncError, "record of this song is missing") as caught:
                    engine.restore(ident)
                self.assertEqual([entry['path'] for entry in caught.exception.kept], [str(song)])
                self.assertEqual(self.undo_part(engine, ident), [('song', str(song))])
                self.assertEqual(read_tags(song), synced)
                self.assertEqual(self.contents()[1 - index], self.old[1 - index])

    def test_a_lost_song_record_is_listed_when_the_saved_tags_are_damaged(self):
        ident = self.sync(self.engine())['id']
        self.record(ident, 1).unlink()
        (self.state / 'jobs' / ident / 'tags.json').write_text('broken')
        self.assertEqual(self.undo_part(self.engine(), ident), [('song', str(song)) for song in self.songs[:2]])

    def test_a_song_the_sync_never_reached_is_not_listed(self):
        ident = self.engine().preview(self.settings, None)['id']
        self.crash(ident, 'copy')
        self.assertFalse(self.record(ident, 1).exists())
        self.serato('update space set revision=99')
        mine = {'Serato BeatGrid': beatgrid([(3., 1, 101.)])}
        write_tags(self.songs[1], mine)
        self.assertEqual(self.engine().restore(ident)['kept'], [])
        self.assertEqual(read_tags(self.songs[1]), mine)

    def test_songs_left_out_of_the_sync_are_not_listed(self):
        engine = self.engine()
        ident = self.sync(engine, tags=False)['id']
        write_tags(self.songs[0], {})
        self.assertEqual(engine.restore(ident)['kept'], [])

    def test_files_macos_adds_on_other_disks_are_ignored(self):
        ident = self.sync(self.engine())['id']
        job = self.state / 'jobs' / ident
        for path in (self.record(ident, 0), job / 'journal.json', job / 'tags.json', job):
            (path.parent / f'._{path.name}').write_bytes(b'\x00\x05\x16\x07\xff')
        engine = self.engine()
        self.assertEqual([entry['id'] for entry in engine.history()], [ident])
        engine.restore(ident)
        self.assertPutBack()
        self.sync(engine)

    def test_a_library_copy_left_by_a_crash_is_removed(self):
        ident = self.engine().preview(self.settings, None)['id']
        self.crash(ident, 'before install')
        self.root.with_name('.cloud9music-install.tmp').write_bytes(b'half a library')
        self.engine().restore(ident)
        self.assertPutBack()


@unittest.skipUnless(sys.platform == 'darwin', 'extended attributes are set with the macOS tool')
class OtherApps(RecoveryCase):
    """A Finder tag, a lock or a sync app's attributes change a file's stamp and not its content."""

    def mark(self, song):
        subprocess.run(['/usr/bin/xattr', '-w', 'com.example.sync', 'seen', song], check=True)

    def marks(self):
        return [subprocess.run(['/usr/bin/xattr', '-p', 'com.example.sync', song], capture_output=True,
                               text=True).stdout.strip() for song in self.songs[:2]]

    def mark_the_other_song(self):
        """Mark one song each time the other one is replaced."""
        real = safety.swap_files

        def replace(source, target):
            real(source, target)
            if target in self.songs:
                self.mark(self.songs[1 - self.songs.index(target)])

        return mock.patch.object(safety, 'swap_files', replace)

    def at_final_check(self, change):
        real = module.require_same_songs

        def check(songs):
            change()
            real(songs)

        return mock.patch.object(module, 'require_same_songs', check)

    def test_a_song_marked_or_locked_after_the_sync_is_put_back(self):
        engine = self.engine()
        ident = self.sync(engine)['id']
        self.mark(self.songs[0])
        for flag in ('uchg', 'nouchg'):
            subprocess.run(['/usr/bin/chflags', flag, self.songs[1]], check=True)
        engine.restore(ident)
        self.assertPutBack()
        self.assertEqual(self.marks(), ['seen', ''])

    def test_a_song_with_a_new_title_is_put_back_and_keeps_the_title(self):
        engine = self.engine()
        ident = self.sync(engine)['id']
        self.set_title(self.songs[0])
        engine.restore(ident)
        self.assertPutBack()
        self.assertEqual(str(WAVE(self.songs[0]).tags['TIT2']), 'Mine')

    def set_title(self, song):
        audio = WAVE(song)
        audio.tags.add(TIT2(encoding=3, text='Mine'))
        audio.save()

    def test_marks_made_during_a_sync_an_undo_or_a_rollback_stop_nothing(self):
        engine = self.engine()
        with self.mark_the_other_song():
            ident = self.sync(engine)['id']
        self.assertEqual(self.marks(), ['seen', 'seen'])
        with self.mark_the_other_song():
            engine.restore(ident)
        self.assertPutBack()
        report = engine.preview(self.settings, None)
        self.fail_install()
        with self.mark_the_other_song(), self.assertRaisesRegex(SyncError, 'were put back'):
            engine.apply(report['id'], tags=True)
        self.assertPutBack()

    def test_marks_made_just_before_the_final_checks_stop_nothing(self):
        engine = self.engine()
        both = lambda: [self.mark(song) for song in self.songs[:2]]  # noqa: E731
        with self.at_final_check(both):
            engine.restore(self.sync(engine)['id'])
            self.assertPutBack()
            report = engine.preview(self.settings, None)
            self.fail_install()
            with self.assertRaisesRegex(SyncError, 'were put back'):
                engine.apply(report['id'], tags=True)
        self.assertPutBack()

    def same_size_and_time(self):
        """Other cues of the same length, with the old modification time put back."""
        info, held = self.songs[0].stat(), read_tags(self.songs[0])
        write_tags(self.songs[0], {name: value[:-1] + bytes([value[-1] ^ 1]) for name, value in held.items()})
        os.utime(self.songs[0], ns=(info.st_atime_ns, info.st_mtime_ns))
        self.assertEqual(self.songs[0].stat().st_size, info.st_size)

    def test_a_real_change_is_still_noticed(self):
        for change in (lambda: self.set_title(self.songs[0]), self.same_size_and_time):
            for undo in (False, True):
                with self.subTest(undo=undo):
                    self.tearDown()
                    self.setUp()
                    engine = self.engine()
                    report = engine.preview(self.settings, None)
                    if undo:
                        engine.apply(report['id'], tags=True)
                    with self.at_final_check(change), self.assertRaisesRegex(
                            SyncError, 'changed by another app|changed after the sync'):
                        engine.restore(report['id']) if undo else engine.apply(report['id'], tags=True)


class KeptHistory(RecoveryCase):
    def setUp(self):
        super().setUp()
        self.ident = self.sync(self.engine())['id']
        self.away = [song.rename(self.tmp / f'away-{song.name}') for song in self.songs[:2]]
        self.assertEqual(len(self.engine().restore(self.ident, keep_changes=True)['kept']), 2)

    def entry(self):
        return self.engine().history()[0]

    def bring_back(self, *indexes):
        for index in indexes:
            self.away[index].rename(self.songs[index])

    def test_an_undo_that_stops_halfway_no_longer_lists_songs_that_came_back(self):
        self.bring_back(0, 1)
        real, calls = module.restore_tags, []

        def fail_second(*args, **options):
            calls.append(1)
            if len(calls) == 2:
                raise OSError('failed')
            real(*args, **options)

        with mock.patch.object(module, 'restore_tags', fail_second), self.assertRaises(OSError):
            self.engine().restore(self.ident)
        self.assertEqual((self.entry()['status'], self.entry()['kept']), ('recovery_required', []))
        self.engine().restore(self.ident)
        self.assertPutBack()

    def test_a_killed_undo_lists_only_what_is_still_away(self):
        self.bring_back(1)
        engine = self.engine()
        with mock.patch.object(module, 'restore_tags', side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                engine.restore(self.ident, keep_changes=True)
        self.assertEqual([entry['path'] for entry in self.entry()['kept']], [str(self.songs[0])])
        self.bring_back(0)
        with mock.patch.object(module, 'restore_tags', side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.engine().restore(self.ident)
        self.assertEqual(self.entry()['kept'], [])

    def test_an_undo_that_changed_nothing_leaves_the_list(self):
        listed = self.entry()['kept']
        self.bring_back(0, 1)
        with mock.patch.object(module, 'restore_tags', side_effect=OSError('failed')), self.assertRaises(OSError):
            self.engine().restore(self.ident)
        self.assertEqual((self.entry()['status'], self.entry()['kept']), ('partly_restored', listed))


# Applies a review and is killed by the system right after the chosen write inside mutagen.
KILL = '''
import io, os, signal, sys
from pathlib import Path
from libsync import tags
from libsync.engine import Engine
state, ident, wanted = sys.argv[1:]
writes = []


class Song(io.FileIO):
    def write(self, data):
        written = super().write(data)
        writes.append(written)
        if len(writes) == int(wanted):
            os.kill(os.getpid(), signal.SIGKILL)
        return written


tags.open = lambda path, mode: Song(path, mode)
Engine(Path(state), '1.2.3', process_check=lambda: None).apply(ident, tags=True)
print(len(writes))
'''


@needs_ffmpeg
class KilledInsideMutagen(RecoveryCase):
    def test_a_song_always_decodes_after_a_kill_and_after_undo(self):
        clean = self.tmp / 'clean'
        clean.mkdir()
        subprocess.run(['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', 'sine=frequency=440:duration=5',
                        '-movflags', '+faststart', str(clean / 'song.m4a')], check=True)
        make_audio(clean / 'song.mp3', 5)
        self.rekordbox("delete from djmdCue")
        self.rekordbox("update djmdContent set AnalysisDataPath=null")
        self.rekordbox("insert into djmdContent values('9',?,'nine',null,12000,null)", str(self.tmp / 'music'))
        self.add_cue('9')
        for suffix in ('m4a', 'mp3'):
            song = self.tmp / 'music' / f'song.{suffix}'
            self.rekordbox("update djmdContent set FolderPath=? where ID='9'", str(song))
            for point in range(1, 40):
                code = None
                with self.subTest(format=suffix, point=point):
                    self.state = self.tmp / f'state-{suffix}-{point}'
                    shutil.copyfile(clean / song.name, song)
                    old, audio = read_tags(song), audio_hash(song)
                    report = self.engine().preview(self.settings, None)
                    result = subprocess.run([sys.executable, '-c', KILL, str(self.state), report['id'], str(point)],
                                            cwd=ROOT, env={**os.environ, 'TMPDIR': str(self.tmp)},
                                            capture_output=True, text=True)
                    code = result.returncode
                    self.assertIn(code, (0, -signal.SIGKILL), result.stderr)
                    self.assertEqual(audio_hash(song), audio)
                    engine = self.engine()
                    self.assertEqual(len(engine.pending_recovery()), int(code != 0))
                    engine.restore(report['id'])
                    self.assertEqual((read_tags(song), audio_hash(song)), (old, audio))
                    self.assertEqual(list(song.parent.glob('.*')), [])
                if code == 0:
                    break
            self.assertEqual(code, 0)
            self.assertGreater(point, 3)
            song.unlink()


if __name__ == '__main__':
    unittest.main()
