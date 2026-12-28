"""libsync.safety: snapshots, cross-process locks, cloud-only files and the running-app check.

Run: .venv/bin/python -m unittest tests.test_libsync_safety
"""
import errno
import json
import os
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from libsync import safety  # noqa: E402
from tests.libsync_helpers import make_serato_db  # noqa: E402


class Temp(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.tmp = Path(folder.name)

    def child(self, script, *args):
        result = subprocess.run([sys.executable, '-c', textwrap.dedent(script), *map(str, args)],
                                cwd=ROOT, capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result.stdout.strip()


class MediaLocks(Temp):
    def test_a_large_lock_set_works_under_a_low_descriptor_limit(self):
        self.child('''
            import resource
            import sys
            from pathlib import Path
            import psutil
            from libsync.safety import acquire_media_batch

            root = Path(sys.argv[1])
            process = psutil.Process()
            before = process.num_fds()
            soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
            limit = 64 if hard == resource.RLIM_INFINITY else min(64, hard)
            resource.setrlimit(resource.RLIMIT_NOFILE, (limit, hard))
            lock = acquire_media_batch([root / f'{index}.wav' for index in range(2000)])
            try:
                assert process.num_fds() - before < 16
                (root / 'still-readable').write_bytes(b'available descriptors')
            finally:
                lock.release()
            assert process.num_fds() == before
        ''', self.tmp)

    def test_overlapping_media_is_excluded_across_distinct_destinations(self):
        paths = [self.tmp / 'shared.wav']
        destinations = [safety.destination_lock(self.tmp / name) for name in ('one.db', 'two.db')]
        for lock in destinations:
            self.assertTrue(lock.acquire(False))
            self.addCleanup(lock.release)
        media = safety.acquire_media_batch(paths)
        try:
            with self.assertRaisesRegex(safety.SyncError, 'music'):
                safety.acquire_media_batch(paths)
            self.assertEqual(self.child('''
                import sys
                from libsync.safety import SyncError, acquire_media_batch

                try:
                    acquire_media_batch([sys.argv[1]])
                except SyncError:
                    print('blocked')
            ''', paths[0]), 'blocked')
        finally:
            media.release()
        safety.acquire_media_batch(paths).release()

    def test_a_busy_later_path_releases_the_batch_gate(self):
        paths = [self.tmp / 'a.wav', self.tmp / 'z.wav']
        held = safety.destination_lock(paths[1])
        self.assertTrue(held.acquire(False))
        try:
            with self.assertRaisesRegex(safety.SyncError, 'music'):
                safety.acquire_media_batch(paths)
        finally:
            held.release()
        safety.acquire_media_batch(paths).release()

    def test_an_empty_batch_does_not_reserve_the_writer_gate(self):
        lock = safety.acquire_media_batch([self.tmp / 'one.wav'])
        try:
            self.assertIsNone(safety.acquire_media_batch([]))
        finally:
            lock.release()

    def test_the_lock_folder_is_the_one_library_sync_uses(self):
        lock = safety.destination_lock(self.tmp / 'root.sqlite')
        self.assertRegex(lock.path.parent.name, r'^rb-to-serato-locks-\d+$')


class Snapshots(Temp):
    def test_a_snapshot_copies_the_database_and_reports_its_fingerprint(self):
        source = make_serato_db(self.tmp / 'root.sqlite')
        before = safety.snapshot(source, self.tmp / 'copy' / 'root.sqlite')
        self.assertEqual(before, safety.fingerprint(source))
        self.assertEqual(safety.digest(self.tmp / 'copy' / 'root.sqlite'), safety.digest(source))
        with self.assertRaisesRegex(safety.SyncError, 'differ'):
            safety.snapshot(source, source)
        with self.assertRaisesRegex(safety.SyncError, "can't find .*gone.db. Open the DJ app once, quit it"):
            safety.snapshot(self.tmp / 'gone.db', self.tmp / 'copy' / 'gone.db')

    def test_atomic_json_and_durable_replace(self):
        target = self.tmp / 'state' / 'journal.json'
        safety.atomic_json(target, {'title': 'Café'})
        self.assertEqual(json.loads(target.read_text(encoding='utf-8')), {'title': 'Café'})
        staged = self.tmp / 'staged'
        staged.write_bytes(b'new')
        safety.durable_replace(staged, target)
        self.assertEqual(target.read_bytes(), b'new')
        self.assertEqual([p.name for p in target.parent.iterdir()], ['journal.json'])


class Replacing(Temp):
    def setUp(self):
        super().setUp()
        self.new, self.song = self.tmp / 'new', self.tmp / 'song'
        self.new.write_bytes(b'new')
        self.song.write_bytes(b'old song')
        self.expected = safety.file_stamp(self.song)

    def replace(self, just_before=lambda: None):
        real, calls = safety.swap_files, []

        def swap(*paths):
            if not calls:
                calls.append(1)
                just_before()
            real(*paths)

        with mock.patch.object(safety, 'swap_files', swap):
            return safety.replace_unchanged(self.new, self.song, self.expected)

    def test_an_unchanged_file_is_replaced(self):
        self.assertTrue(self.replace())
        self.assertEqual(self.song.read_bytes(), b'new')

    def test_a_file_changed_at_the_last_instant_stays(self):
        for change in (lambda: self.song.write_bytes(b'mine'), lambda: self.saved_over(b'mine')):
            with self.subTest():
                self.setUp()
                self.assertFalse(self.replace(change))
                self.assertEqual((self.song.read_bytes(), self.new.read_bytes()), (b'mine', b'new'))

    def saved_over(self, data):
        (self.tmp / 'saved').write_bytes(data)
        os.replace(self.tmp / 'saved', self.song)

    def test_a_file_removed_at_the_last_instant_stays_away(self):
        self.assertFalse(self.replace(self.song.unlink))
        self.assertFalse(self.song.exists())

    def test_a_disk_that_cannot_swap_still_replaces(self):
        with mock.patch.object(safety.ctypes, 'CDLL') as system, \
                mock.patch.object(safety.ctypes, 'get_errno', return_value=errno.ENOTSUP):
            system.return_value.renamex_np.return_value = -1
            self.assertTrue(self.replace())
        system.return_value.renamex_np.assert_called_once()
        self.assertEqual((self.song.read_bytes(), self.new.exists()), (b'new', False))


class CloudFiles(Temp):
    def test_cloud_only_reads_the_dataless_flag(self):
        self.assertTrue(safety.cloud_only(SimpleNamespace(st_flags=0x40000000)))
        self.assertFalse(safety.cloud_only(SimpleNamespace(st_flags=0)))
        self.assertFalse(safety.cloud_only(self.tmp.stat()))

    def test_a_snapshot_refuses_a_cloud_only_database_before_copying_anything(self):
        source = self.tmp / 'master.db'
        for cloud_name in ('master.db', 'master.db-wal'):
            with self.subTest(cloud=cloud_name):
                source.write_bytes(b'database')
                (self.tmp / 'master.db-wal').write_bytes(b'wal')
                cloud_size = (self.tmp / cloud_name).stat().st_size
                with mock.patch.object(safety, 'cloud_only', lambda info: info.st_size == cloud_size), \
                        mock.patch.object(safety.shutil, 'copyfile') as copy:
                    with self.assertRaises(safety.SyncError) as caught:
                        safety.snapshot(source, self.tmp / 'copy' / 'master.db')
                self.assertEqual(str(caught.exception), f'{cloud_name} is in the cloud, not on this Mac. '
                                 'Make it available offline, then try again.')
                copy.assert_not_called()
                self.assertFalse((self.tmp / 'copy').exists())

    def test_available_is_true_only_for_a_file_that_can_be_looked_up(self):
        song = self.tmp / 'a.wav'
        song.write_bytes(b'x')
        self.assertTrue(safety.available(song))
        self.assertFalse(safety.available(self.tmp))
        self.assertFalse(safety.available(self.tmp / 'missing.wav'))
        with mock.patch.object(Path, 'is_file', side_effect=PermissionError):
            self.assertFalse(safety.available(song))


class FullDisks(Temp):
    def test_the_disk_that_is_full_is_named(self):
        full = OSError(28, 'No space left on device')
        self.assertEqual(str(safety.plain_error(full, self.tmp / 'song.wav')),
                         "This Mac's disk is full. Free some space on it, then try again.")
        with mock.patch.object(safety.os.path, 'ismount', lambda path: str(path) == '/Volumes/GIG'):
            self.assertEqual(str(safety.plain_error(full, '/Volumes/GIG/Music/song.wav')),
                             'The disk “GIG” is full. Free some space on it, then try again.')

    def test_the_file_that_did_not_fit_names_the_disk(self):
        with mock.patch.object(safety.os.path, 'ismount', lambda path: str(path) in ('/', '/Volumes/GIG')):
            for error, disk in ((OSError(28, 'full', '/Volumes/GIG/a'), 'The disk “GIG”'),
                                (OSError(28, 'full', '/Volumes/GIG/a', None, '/tmp/b'), "This Mac's disk"),
                                (OSError(28, 'full', b'/Volumes/GIG/a'), 'The disk “GIG”'),
                                (OSError(28, 'full', 'a'), "This Mac's disk")):
                with self.subTest(error):
                    self.assertTrue(str(safety.plain_error(error, '/data')).startswith(disk + ' is full.'))

    def test_other_errors_stay_as_they_are(self):
        for error in (OSError(5, 'failed'), safety.SyncError('no'), ValueError()):
            self.assertIs(safety.plain_error(error, self.tmp), error)


class RunningApps(unittest.TestCase):
    def test_dj_executables_are_found_without_reading_process_arguments(self):
        listing = ('/Applications/Serato DJ Pro.app/Contents/MacOS/Serato DJ Pro\n'
                   '/Applications/rekordbox 7/rekordbox.app/Contents/MacOS/rekordbox\n'
                   '/Applications/rekordbox 7/rekordboxAgent.app/Contents/MacOS/rekordboxAgent\n'
                   '/usr/bin/something-else\n')
        with mock.patch.object(safety.subprocess, 'run', return_value=SimpleNamespace(stdout=listing)):
            self.assertEqual(safety.running_dj_apps(), ['Serato DJ Pro', 'rekordbox'])
            with self.assertRaisesRegex(safety.SyncError, 'Quit Serato DJ Pro and rekordbox first, then try again.'):
                safety.require_apps_closed()

    def test_the_rekordbox_helper_alone_still_blocks_and_is_called_rekordbox(self):
        listing = '/Applications/rekordbox 7/rekordboxAgent.app/Contents/MacOS/rekordboxAgent\n'
        with mock.patch.object(safety.subprocess, 'run', return_value=SimpleNamespace(stdout=listing)):
            with self.assertRaisesRegex(safety.SyncError, '^Quit rekordbox first, then try again.$'):
                safety.require_apps_closed()

    def test_a_failed_process_check_blocks_writes(self):
        for failure in (subprocess.CalledProcessError(1, '/bin/ps'), OSError()):
            with mock.patch.object(safety.subprocess, 'run', side_effect=failure):
                with self.assertRaisesRegex(safety.SyncError, 'Could not check running apps'):
                    safety.require_apps_closed()


if __name__ == '__main__':
    unittest.main()
