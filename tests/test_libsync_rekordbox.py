"""libsync.rekordbox_library: reading a private copy of a rekordbox library.

Run: .venv/bin/python -m unittest tests.test_libsync_rekordbox
"""
import base64
import json
import logging
import random
import sqlite3
import struct
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import mutagen  # noqa: E402
from pyrekordbox.anlz import AnlzFile  # noqa: E402
from pyrekordbox.masterdb.database import BLOB  # noqa: E402
from pyrekordbox.utils import deobfuscate  # noqa: E402
from sqlcipher3 import dbapi2 as cipher  # noqa: E402

from libsync import rekordbox_library as reader  # noqa: E402
from libsync.model import selected_branches  # noqa: E402
from libsync.rekordbox_library import (classify_music, cue_slot, dropbox_roots, playlist_catalog,  # noqa: E402
                                       compile_smart, matches, read_beats, read_library)
from libsync.safety import SyncError, fingerprint, snapshot  # noqa: E402
from libsync.tags import beatgrid  # noqa: E402

BARE_SCHEMA = '''
    create table djmdContent(ID text, FolderPath text, AnalysisDataPath text);
    create table djmdPlaylist(ID text, ParentID text, Name text, Attribute int);
    create table djmdCue(ContentID text);
    create table djmdSongPlaylist(PlaylistID text, ContentID text);
'''
FULL_SCHEMA = '''
    create table djmdContent(ID text, FolderPath text, OrgFolderPath text, Title text, BPM int, ServiceID int,
                             FileSize int, rb_local_deleted int);
    create table djmdPlaylist(ID text, ParentID text, Name text, Attribute int, Seq int, SmartList text,
                              rb_local_deleted int);
    create table djmdSongPlaylist(PlaylistID text, ContentID text, TrackNo int, rb_local_deleted int);
    create table djmdCue(ContentID text, Kind int, InMsec int, OutMsec int, Comment text, ColorTableIndex int);
'''


def database(path, script, **tables):
    connection = sqlite3.connect(path)
    with connection:
        connection.executescript(script)
        for table, records in tables.items():
            for record in records:
                marks = ','.join('?' for _ in record)
                connection.execute(f'insert into {table} values({marks})', record)
    connection.close()
    return path


def change(path, script):
    connection = sqlite3.connect(path)
    with connection:
        connection.executescript(script)
    connection.close()


def analysis_file(beats):
    """ANLZ framing around one PQTZ tag; beats are (milliseconds, beat in bar, bpm x 100)."""
    payload = struct.pack('>III', 0, 0x80000, len(beats))
    payload += b''.join(struct.pack('>HHI', beat, bpm, time) for time, beat, bpm in beats)
    tag = b'PQTZ' + struct.pack('>II', 24, 12 + len(payload)) + payload
    return b'PMAI' + struct.pack('>IIIIII', 28, 28 + len(tag), 0, 0, 0, 0) + tag


def warning_codes(library):
    return {warning['code'] for warning in library.warnings}


class Temp(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.tmp = Path(folder.name).resolve()

    def patch(self, *args, **kwargs):
        patcher = mock.patch.object(*args, **kwargs)
        self.addCleanup(patcher.stop)
        return patcher.start()

    def file(self, relative, data=b'audio'):
        path = self.tmp / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return path


class Home(Temp):
    def setUp(self):
        super().setUp()
        self.patch(Path, 'home', return_value=self.tmp)


class Basics(Temp):
    def test_a_snapshot_includes_the_committed_wal_without_touching_the_source(self):
        source = self.tmp / 'source.db'
        connection = sqlite3.connect(source)
        self.addCleanup(connection.close)
        connection.execute('pragma journal_mode=wal')
        connection.execute('create table t(x)')
        connection.execute('insert into t values(42)')
        connection.commit()
        before = fingerprint(source)
        snapshot(source, self.tmp / 'copy.db')
        copy = sqlite3.connect(self.tmp / 'copy.db')
        self.addCleanup(copy.close)
        self.assertEqual(copy.execute('select x from t').fetchone(), (42,))
        self.assertEqual(fingerprint(source), before)

    def test_cue_pad_gap_and_smart_rules(self):
        self.assertEqual([cue_slot(kind) for kind in (0, 1, 2, 3, 4, 5, 9, 10)], [None, 0, 1, 2, None, 3, 7, 8])
        rules = ('<NODE LogicalOperator="1">'
                 '<CONDITION PropertyName="genre" Operator="8" ValueLeft="house"/>'
                 '<CONDITION PropertyName="counter" Operator="3" ValueLeft="2"/></NODE>')
        self.assertTrue(matches(compile_smart(rules), {'genre': 'Tech House', 'counter': 3}))
        self.assertFalse(matches(compile_smart(rules), {'genre': 'Tech House', 'counter': 1}))
        with self.assertRaises(SyncError):
            compile_smart('<NODE><CONDITION PropertyName="invented" Operator="1"/></NODE>')

    def test_a_chosen_folder_brings_its_branch_and_shows_its_ancestors(self):
        choices = [{'id': ident, 'parent': parent} for ident, parent in
                   (('outer', 'root'), ('other', 'outer'), ('parent', 'outer'), ('deep', 'parent'), ('low', 'deep'))]
        self.assertEqual(selected_branches(choices, ['parent']),
                         ({'outer', 'parent', 'deep', 'low'}, {'parent', 'deep', 'low'}))
        self.assertEqual(selected_branches(choices, None), ({row['id'] for row in choices},) * 2)
        for selected in ([], ['unknown']):
            with self.assertRaisesRegex(SyncError, 'current library'):
                selected_branches(choices, selected)

    def test_an_inaccessible_path_is_reported_as_unavailable(self):
        self.patch(Path, 'is_file', side_effect=PermissionError('denied'))
        self.assertEqual(classify_music({'FolderPath': '/another/user/song.mp3'})[0], '/another/user/song.mp3')



class Reader(Temp):
    def test_deleted_rows_are_filtered_order_kept_and_the_original_path_used(self):
        music = self.file('song.mp3')
        source = database(
            self.tmp / 'source.db', FULL_SCHEMA,
            djmdContent=[('1', '/cloud/song.mp3', str(music), 'One', 12800, None, None, 0),
                         ('2', str(music), None, 'Deleted', 12000, None, None, 1),
                         ('3', None, None, 'No local path', 12000, None, None, 0)],
            djmdPlaylist=[('p', 'root', 'Playlist', -128, 1, None, 0),
                          ('gone', 'root', 'Deleted', 0, 2, None, 1),
                          ('folders', 'root', 'My Folders', 1, 2, None, 0),
                          ('synced', 'folders', 'Serato Sync · 2026-11-22 185920 (2)', 1, 1, None, 0),
                          ('nested', 'synced', 'Nested', 1, 1, None, 0),
                          ('imported', 'nested', 'Imported Set', -128, 1, None, 0),
                          ('original', 'folders', 'Original Set', -128, 2, None, 0)],
            djmdSongPlaylist=[('p', '1', 1, 0), ('p', '3', 2, 0)],
            djmdCue=[('1', 5, 1234, -1, 'Drop', 42)])
        before = fingerprint(source)
        library = read_library(source, self.tmp / 'work', analysis=False)
        self.assertEqual(list(library.tracks), ['1'])
        track = library.tracks['1']
        self.assertEqual((track.path, track.bpm, track.cues[0].slot), (str(music), 128, 3))
        self.assertEqual(library.playlists[0].tracks, ['1', '3'])
        self.assertEqual({playlist.id for playlist in library.playlists}, {'p', 'folders', 'original'})
        self.assertEqual(fingerprint(source), before)

    def assertAnalyzeAgain(self, library):
        message, = [warning['message'] for warning in library.warnings if warning['code'] == 'grid_read']
        self.assertRegex(message, r'[^.]\. Analyze the song again in rekordbox\.$')

    def test_a_malformed_grid_is_reported_without_aborting_the_library(self):
        music = self.file('music.wav', b'fixture')
        self.file('share/ANLZ0000.DAT', analysis_file([(0, 1, 12000), (0, 2, 12000)]))
        source = database(self.tmp / 'source.db', BARE_SCHEMA,
                          djmdContent=[('a', str(music), '/ANLZ0000.DAT')])
        library = read_library(source, self.tmp / 'work')
        self.assertEqual(list(library.tracks), ['a'])
        self.assertEqual((library.tracks['a'].grid, library.tracks['a'].grid_state), ('', 'unsupported'))
        self.assertAnalyzeAgain(library)

    def quantized_grid(self):
        music = self.file('music.wav', b'disposable')
        beats, time = [], .123
        for index in range(32):
            bpm = 123.45 if index < 16 else 127.89
            beats.append((round(time * 1000), (index + 2) % 4 + 1, round(bpm * 100)))
            time += 60 / bpm
        analysis = self.file('share/ANLZ0000.DAT', analysis_file(beats))
        source = database(self.tmp / 'source.db', BARE_SCHEMA,
                          djmdContent=[('a', str(music), '/ANLZ0000.DAT')])
        return source, analysis, beats

    def test_a_native_grid_keeps_its_quantized_timing(self):
        source, analysis, beats = self.quantized_grid()
        before = analysis.read_bytes()
        track = read_library(source, self.tmp / 'work').tracks['a']
        self.assertEqual(analysis.read_bytes(), before)
        self.assertEqual(base64.b64decode(track.grid),
                         beatgrid([(time / 1000, beat, bpm / 100) for time, beat, bpm in beats]))

    def test_a_grid_over_the_beat_limit_is_left_alone(self):
        source, _, _ = self.quantized_grid()
        with mock.patch('libsync.grid.MAX_SOURCE_BEATS', 16):
            library = read_library(source, self.tmp / 'work')
        track = library.tracks['a']
        self.assertEqual((track.grid_state, track.grid), ('unsupported', ''))
        self.assertAnalyzeAgain(library)

    def test_analysis_paths_stay_under_the_approved_root(self):
        music = self.file('music.wav')
        outside = self.file('outside.DAT', b'analysis')
        (self.tmp / 'share').mkdir()
        (self.tmp / 'share' / 'alias.DAT').symlink_to(outside)
        parse = self.patch(AnlzFile, 'parse_file')
        for index, name in enumerate(('../outside.DAT', '/alias.DAT')):
            with self.subTest(name=name):
                source = database(self.tmp / f'source{index}.db', BARE_SCHEMA,
                                  djmdContent=[('1', str(music), name)])
                library = read_library(source, self.tmp / f'work{index}')
                parse.assert_not_called()
                self.assertFalse(library.tracks['1'].analysis_path)
                self.assertIn('analysis_path', warning_codes(library))


def framed(*tags, length=None):
    body = b''.join(tags)
    return b'PMAI' + struct.pack('>IIIIII', 28, 28 + len(body) if length is None else length, 0, 0, 0, 0) + body


def grid_tag(beats, count=None, length=None, marker=0x80000):
    entries = b''.join(struct.pack('>HHI', beat, bpm, time) for time, beat, bpm in beats)
    return (b'PQTZ' + struct.pack('>IIIII', 24, 24 + len(entries) if length is None else length, 0, marker,
                                  len(beats) if count is None else count) + entries)


def waveform_tag(size=400):
    return b'PWAV' + struct.pack('>IIII', 20, 20 + size, size, 0x10000) + bytes(index % 256 for index in range(size))


def unknown_tag(length=16):
    return b'PZZZ' + struct.pack('>II', 12, length) + b'data'


STEADY = [(100 + 500 * index, index % 4 + 1, 12000) for index in range(16)]
CHANGING = [(0, 3, 12345), (486, 4, 12345), (972, 1, 12789), (1441, 2, 12789), (1910, 3, 9000), (4294967295, 4, 65535)]


class Grids(Temp):
    def setUp(self):
        super().setUp()
        self.patch(logging.getLogger('pyrekordbox.anlz.file'), 'disabled', True)

    def expected(self, path):
        try:
            entries = AnlzFile.parse_file(path).get_tag('PQTZ').content.entries
        except Exception:
            return None
        return [(entry.time / 1000, int(entry.beat), entry.tempo / 100) for entry in entries]

    def answer(self, path):
        try:
            return read_beats(path)
        except Exception:
            return None

    def compare(self, data, name='ANLZ0000.DAT'):
        path = self.file(name, data)
        expected, answer = self.expected(path), self.answer(path)
        self.assertEqual(answer, expected)
        if answer:
            self.assertEqual([[type(value) for value in beat] for beat in answer],
                             [[type(value) for value in beat] for beat in expected])
        return answer

    def test_readable_grids_match_pyrekordbox(self):
        cases = {'steady': (STEADY, 16), 'changing tempo': (CHANGING, 6), 'one beat': (STEADY[:1], 1),
                 'zero beats': ([], 0)}
        for name, (beats, count) in cases.items():
            for around in ((), (waveform_tag(), unknown_tag())):
                with self.subTest(name, around=len(around)):
                    answer = self.compare(framed(*around, grid_tag(beats), *around))
                    self.assertEqual(len(answer), count)
        self.assertEqual(self.compare(framed(grid_tag(STEADY), grid_tag(CHANGING)))[0], (.1, 1, 120.))
        self.assertEqual(len(self.compare(framed(grid_tag(STEADY)) + b'trailing')), 16)
        self.assertEqual(len(self.compare(framed(grid_tag(STEADY)), 'ANLZ0000.ext')), 16)

    def test_a_file_built_by_pyrekordbox_reads_the_same(self):
        parsed = AnlzFile.parse(framed(waveform_tag(), grid_tag(STEADY)))
        parsed.get_tag('PQTZ').set([beat for _, beat, _ in STEADY], [128.5] * 16, [index * .467 for index in range(16)])
        self.assertEqual(self.compare(parsed.build())[1], (.467, 2, 128.5))

    def test_files_without_a_usable_grid_are_refused_like_pyrekordbox_does(self):
        cases = {'empty': b'', 'no grid': framed(waveform_tag()), 'no tags': framed(),
                 'wrong magic': b'XXXX' + framed(grid_tag(STEADY))[4:],
                 'wrong marker': framed(grid_tag(STEADY, marker=0)),
                 'too many beats claimed': framed(grid_tag(STEADY, count=17)),
                 'huge beat count': framed(grid_tag(STEADY, count=0xFFFFFFFF)),
                 'file length too long': framed(grid_tag(STEADY), length=5000),
                 'grid length too short': framed(grid_tag(STEADY, length=30)),
                 'unknown tag too long': framed(grid_tag(STEADY), unknown_tag(0xFFFFFFFF)),
                 'tag name not ascii': framed(grid_tag(STEADY), b'\xff' * 16),
                 'second grid damaged': framed(grid_tag(STEADY), grid_tag(STEADY, count=99))}
        for name, data in cases.items():
            with self.subTest(name):
                self.assertIsNone(self.compare(data))
        self.assertIsNone(self.compare(framed(grid_tag(STEADY)), 'ANLZ0000.bin'))

    def test_wrong_lengths_pyrekordbox_tolerates_are_tolerated(self):
        for name, data in {'fewer beats claimed': framed(grid_tag(STEADY, count=5)),
                           'last grid too long': framed(grid_tag(STEADY, length=0xFFFFFFFF)),
                           'file length too short': framed(grid_tag(STEADY), waveform_tag(), length=40)}.items():
            with self.subTest(name):
                self.assertTrue(self.compare(data))

    def test_a_file_cut_off_anywhere_matches_pyrekordbox(self):
        data = framed(waveform_tag(20), grid_tag(STEADY[:4]), waveform_tag(20))
        for end in range(len(data)):
            with self.subTest(end=end):
                self.assertIsNone(self.compare(data[:end]))

    def test_random_garbage_is_refused(self):
        source = random.Random(6)
        for _ in range(200):
            garbage = source.randbytes(source.randrange(300))
            for data in (garbage, framed(garbage), framed(grid_tag(STEADY), garbage + b'\xff')):
                self.assertIsNone(self.compare(data))

    def test_tag_lengths_that_cannot_advance_are_refused(self):
        for length in range(12):
            for tag in (grid_tag(STEADY, length=length), grid_tag([], length=length), unknown_tag(length)):
                with self.subTest(length=length, tag=tag[:4]), self.assertRaises(SyncError):
                    read_beats(self.file('ANLZ0000.DAT', framed(tag, grid_tag(STEADY))))

    def test_damaged_and_empty_grids_keep_their_warnings(self):
        music = self.file('music.wav')
        whole = framed(grid_tag(STEADY))
        cases = ((framed(waveform_tag()), {'grid_read'}), (whole[:-3], {'grid_read'}), (b'', {'grid_read'}),
                 (framed(grid_tag(STEADY, length=0)), {'grid_read'}), (framed(grid_tag([])), set()),
                 (None, {'missing_grid'}))
        for index, (data, codes) in enumerate(cases):
            with self.subTest(index=index):
                analysis = self.file('share/ANLZ0000.DAT', data or b'')
                if data is None:
                    analysis.unlink()
                source = database(self.tmp / f'source{index}.db', BARE_SCHEMA,
                                  djmdContent=[('a', str(music), '/ANLZ0000.DAT')])
                library = read_library(source, self.tmp / f'work{index}')
                self.assertEqual(warning_codes(library) & {'grid_read', 'missing_grid'}, codes)
                self.assertEqual((library.tracks['a'].grid, library.tracks['a'].grid_state), ('', ''))

    def test_a_grid_outside_the_approved_root_is_never_opened(self):
        music = self.file('music.wav')
        self.file('outside.DAT', framed(grid_tag(STEADY)))
        (self.tmp / 'share').mkdir()
        reading = self.patch(reader, 'read_beats')
        source = database(self.tmp / 'source.db', BARE_SCHEMA, djmdContent=[('1', str(music), '../outside.DAT')])
        read_library(source, self.tmp / 'work')
        reading.assert_not_called()


class Selection(Temp):
    def library(self):
        analysis = analysis_file([(0, 1, 12000), (500, 2, 12000)])
        for stem in ('one', 'two', 'other'):
            self.file(f'{stem}.mp3')
            self.file(f'share/{stem}.DAT', analysis)
        rules = '<NODE><CONDITION PropertyName="bpm" Operator="3" ValueLeft="12500"/></NODE>'
        return database(
            self.tmp / 'source.db', '''
                create table djmdContent(ID text, FolderPath text, Title text, BPM int, AnalysisDataPath text);
                create table djmdPlaylist(ID text, ParentID text, Name text, Attribute int, SmartList text);
                create table djmdSongPlaylist(PlaylistID text, ContentID text, TrackNo int);
                create table djmdCue(ContentID text, Kind text, InMsec int);
            ''',
            djmdContent=[('1', str(self.tmp / 'one.mp3'), 'One', 12000, '/one.DAT'),
                         ('2', str(self.tmp / 'two.mp3'), 'Two', 13000, '/two.DAT'),
                         ('3', str(self.tmp / 'other.mp3'), 'Other', 10000, '/other.DAT')],
            djmdPlaylist=[('folder', 'root', 'Sets', 1, None), ('static', 'folder', 'Static', -128, None),
                          ('smart', 'folder', 'Fast', 4, rules),
                          ('broken', 'root', 'Unselected invalid smart playlist', 4, '<broken')],
            djmdSongPlaylist=[('static', '1', 1)],
            djmdCue=[('1', '1', 100), ('2', '2', 200), ('3', 'invalid', 300)])

    def test_media_and_cues_are_limited_to_the_selected_playlists(self):
        source = self.library()
        original = reader.classify_music
        resolved = []

        def classify(row, *args):
            resolved.append(row['ID'])
            return original(row, *args)

        self.patch(reader, 'classify_music', side_effect=classify)
        cases = (('static', '1'), ('smart', '2'))
        before = fingerprint(source)
        for index, (playlist, expected) in enumerate(cases):
            with self.subTest(selected=playlist):
                resolved.clear()
                library = read_library(source, self.tmp / f'work{index}', selected=[playlist])
                self.assertEqual(resolved, [expected])
                self.assertEqual(list(library.tracks), [expected])
                self.assertEqual([p.id for p in library.playlists], ['folder', playlist])
                self.assertEqual([p.tracks for p in library.playlists], [[], [expected]])
                track = library.tracks[expected]
                self.assertEqual(len(track.cues), 1)
                self.assertTrue(track.grid)
                self.assertEqual(list(library.analysis_fingerprints), [track.analysis_path])
                self.assertEqual({row['id'] for row in library.choices}, {'folder', 'static', 'smart', 'broken'})
                self.assertLessEqual({w['track'] for w in library.warnings if w.get('track')}, {expected})
        self.assertEqual(fingerprint(source), before)
        with self.assertRaisesRegex(SyncError, 'current library'):
            read_library(source, self.tmp / 'invalid-work', analysis=False, selected=['unknown'])


class Catalog(Temp):
    def test_the_catalog_reads_only_the_tree_and_leaves_out_generated_folders(self):
        schema = ('create table djmdPlaylist(ID text, ParentID text, Name text, Attribute int, Seq int,'
                  ' rb_local_deleted int)')
        records = [('folder', 'root', 'Sets', 1, 1, 0), ('smart', 'folder', 'Smart', 4, 1, 0),
                   ('generated', 'folder', 'Serato Sync · 2026-11-22 185920 (2)', 1, 2, 0),
                   ('ours', 'root', 'Cloud9Music · 2026-12-18 (2)', 1, 3, 0), ('sent', 'ours', 'Sent', 0, 1, 0),
                   ('plain', 'root', 'Cloud9Music', 0, 4, 0),
                   ('nested', 'generated', 'Nested', 1, 1, 0), ('hidden', 'nested', 'Imported', -128, 1, 0),
                   ('deleted', 'root', 'Deleted', -128, 2, 1)]
        for encrypted in (False, True):
            with self.subTest(encrypted=encrypted):
                source = self.tmp / f'catalog{int(encrypted)}.db'
                connection = (cipher if encrypted else sqlite3).connect(str(source))
                if encrypted:
                    connection.execute("PRAGMA key='" + deobfuscate(BLOB).replace("'", "''") + "'")
                with connection:
                    connection.execute(schema)
                    connection.executemany('insert into djmdPlaylist values(?,?,?,?,?,?)', records)
                connection.close()
                before = fingerprint(source)
                self.assertEqual(playlist_catalog(source), [
                    {'id': 'folder', 'parent': 'root', 'name': 'Sets', 'folder': True, 'songs': 0},
                    {'id': 'smart', 'parent': 'folder', 'name': 'Smart', 'folder': False, 'songs': None},
                    {'id': 'plain', 'parent': 'root', 'name': 'Cloud9Music', 'folder': False, 'songs': 0}])
                self.assertEqual(fingerprint(source), before)

    def test_the_counts_match_what_a_sync_reads(self):
        text = ('Title', 'FileNameL', 'Commnt', 'ReleaseDate', 'StockDate', 'created_at', 'ArtistID', 'AlbumID',
                'GenreID', 'KeyID', 'LabelID', 'ComposerID', 'RemixerID', 'OrgArtistID', 'ColorID', 'FolderPath',
                'OrgFolderPath')
        numbers = ('BPM', 'Rating', 'ReleaseYear', 'Length', 'DJPlayCount', 'rb_local_deleted')
        schema = f'''
            create table djmdContent(ID text, {', '.join(f'{name} text' for name in text)},
                                     {', '.join(f'{name} int' for name in numbers)});
            create table djmdArtist(ID text, Name text);
            create table djmdAlbum(ID text, Name text, AlbumArtistID text);
            create table djmdGenre(ID text, Name text);
            create table djmdKey(ID text, ScaleName text);
            create table djmdLabel(ID text, Name text);
            create table djmdSongMyTag(ContentID text, MyTagID text);
            create table djmdPlaylist(ID text, ParentID text, Name text, Attribute int, SmartList text);
            create table djmdSongPlaylist(PlaylistID text, ContentID text, TrackNo int, rb_local_deleted int);
            create table djmdCue(ContentID text);
        '''
        content = []
        for number in range(60):
            pick = str(number % 5) if number % 7 else None
            day = f'20{20 + number % 6}-0{1 + number % 9}-11'
            path = f'/none/Song {number}.wav'
            content.append((str(number), f'Title {number % 4}' if number % 6 else None, f'Song {number}.wav',
                            f'note {number % 3}', day, day, f'{day} 10:00:00', *[pick] * 8, pick,
                            None if number % 10 == 3 else path, path if number % 20 == 3 else None,
                            12000 + number % 8 * 100, number % 6 * 51, 2000 + number % 5 or None, number * 9,
                            number % 4, int(number % 11 == 0)))
        names = [(str(number), f'Name {number}') for number in range(5)]
        rules = {
            **{name: [(8, 'name 1', ''), (9, 'Name 2', ''), (1, 'NAME 3', ''), (2, 'x', ''), (10, 'name', ''),
                      (11, '4', '')]
               for name in ('artist', 'album', 'albumArtist', 'originalArtist', 'producer', 'remixedBy', 'genre',
                            'key', 'label')},
            'name': [(1, 'Title 2', ''), (10, 'song', '')], 'fileName': [(11, '7.wav', '')],
            'comments': [(8, 'NOTE 1', '')], 'grouping': [(1, '3', ''), (2, '3', '')],
            'bpm': [(5, '12100', '12300'), (3, '12400', '')], 'rating': [(4, '102', '')],
            'year': [(1, '2003', '')], 'duration': [(3, '200', '')], 'counter': [(1, '0', ''), (2, '0', '')],
            'myTag': [(8, '-5', ''), (9, '9', '')],
            **{name: [(3, '2023-01-01', ''), (5, '2021-01-01', '2024-01-01'), (6, '40', '')]
               for name in ('stockDate', 'dateCreated', 'dateReleased')}}
        node = '<CONDITION PropertyName="{}" Operator="{}" ValueLeft="{}" ValueRight="{}" ValueUnit="month"/>'.format
        queries = [f'<NODE LogicalOperator="1">{node(name, *rule)}</NODE>' for name in rules for rule in rules[name]]
        for logic in (1, 2):
            queries.append(f'<NODE LogicalOperator="{logic}">' + node('artist', 8, '1', '')
                           + node('bpm', 3, '12200', '') + node('myTag', 9, '9', '') + '</NODE>')
        playlists = [('folder', 'root', 'Smart', 1, None), ('own', 'root', 'Own', 0, None),
                     *((f's{number}', 'folder', f'Smart {number}', 4, query) for number, query in enumerate(queries))]
        source = database(
            self.tmp / 'counts.db', schema, djmdContent=content, djmdArtist=names, djmdGenre=names, djmdKey=names,
            djmdLabel=names, djmdAlbum=[(ident, name, ident) for ident, name in names], djmdPlaylist=playlists,
            djmdSongMyTag=[(str(number), str(2 ** 32 - 5) if number % 2 else '9') for number in range(0, 60, 3)],
            djmdSongPlaylist=[('own', '1', 1, 0), ('own', '1', 2, 0), ('own', '2', 3, 1), ('own', '11', 4, 0),
                              ('own', 'unknown', 5, 0), ('own', '13', 6, 0)])
        read = {}
        for playlist in playlists:
            library = read_library(source, self.tmp / 'work', analysis=False, selected=[playlist[0]])
            read[playlist[0]] = sum(len(entry.tracks) for entry in library.playlists)
        counted = {row['id']: row['songs'] for row in playlist_catalog(source)}
        self.assertEqual(counted, read)
        self.assertEqual(counted['own'], 3)
        self.assertGreater(len(set(counted.values())), 12)

    def test_a_smart_playlist_that_cannot_be_read_has_no_count(self):
        good = ('<NODE LogicalOperator="1"><CONDITION PropertyName="{}" Operator="1" ValueLeft="{}" ValueRight=""/>'
                '</NODE>').format
        source = database(
            self.tmp / 'broken.db', FULL_SCHEMA,
            djmdContent=[('1', '/none/a.wav', None, 'A', 12000, 0, 1, 0)],
            djmdPlaylist=[('folder', 'root', 'Folder', 1, 1, None, 0),
                          ('fine', 'folder', 'Fine', 4, 1, good('name', 'a'), 0),
                          ('broken', 'folder', 'Broken', 4, 2, '<broken', 0),
                          ('odd', 'folder', 'Odd', 4, 3, good('bpm', 'fast'), 0)])
        self.assertEqual({row['id']: row['songs'] for row in playlist_catalog(source)},
                         {'folder': 1, 'fine': 1, 'broken': None, 'odd': None})

    def test_a_library_without_a_song_table_still_shows_its_tree(self):
        rule = ('<NODE LogicalOperator="1"><CONDITION PropertyName="name" Operator="1" ValueLeft="a" ValueRight=""/>'
                '</NODE>')
        source = database(
            self.tmp / 'bare.db', 'create table djmdPlaylist(ID text, ParentID text, Name text, Attribute int,'
            ' SmartList text)', djmdPlaylist=[('smart', 'root', 'Smart', 4, rule), ('plain', 'root', 'Plain', 0, None)])
        self.assertEqual({row['id']: row['songs'] for row in playlist_catalog(source)}, {'smart': 0, 'plain': 0})

    def test_folders_that_hold_each_other_are_counted_once(self):
        source = database(
            self.tmp / 'loop.db', FULL_SCHEMA, djmdContent=[('1', '/none/a.wav', None, 'A', 12000, 0, 1, 0)],
            djmdPlaylist=[('a', 'b', 'A', 1, 1, None, 0), ('b', 'a', 'B', 1, 1, None, 0),
                          ('c', 'b', 'C', 0, 1, None, 0)],
            djmdSongPlaylist=[('c', '1', 1, 0)])
        self.assertEqual({row['id']: row['songs'] for row in playlist_catalog(source)}, {'a': 1, 'b': 1, 'c': 1})


def cloud_row(**extra):
    return {'FolderPath': '/contents_123/artist/edit.mp3', 'ServiceID': 2, 'FileSize': 5, **extra}


class DropboxPaths(Home):
    def cloud_file(self, relative, data=b'audio'):
        return self.file(f'Dropbox/{relative}', data)

    def classify(self, row, roots=None):
        warnings = []
        found = classify_music(row, roots, lambda code, message: warnings.append((code, message)))
        return found, [code for code, _ in warnings], warnings

    def test_a_cloud_relative_path_resolves_at_the_dropbox_root(self):
        path = self.cloud_file('contents_123/artist/edit.mp3')
        self.assertEqual(classify_music(cloud_row()), (str(path), 'dropbox'))

    def test_a_cloud_relative_path_resolves_under_the_rekordbox_folder(self):
        path = self.cloud_file('rekordbox/contents_123/artist/edit.mp3')
        self.assertEqual(classify_music(cloud_row())[0], str(path))
        self.assertNotEqual(classify_music(cloud_row(FileSize=7))[0], str(path))
        self.assertNotEqual(classify_music(cloud_row(ServiceID=0))[0], str(path))

    def test_a_path_outside_contents_resolves_under_the_rekordbox_folder(self):
        path = self.cloud_file('rekordbox/music/edit.mp3')
        self.assertEqual(classify_music(cloud_row(FolderPath='/music/edit.mp3')), (str(path), 'dropbox'))

    def test_the_same_file_at_both_locations_uses_the_rekordbox_copy(self):
        self.cloud_file('contents_123/artist/edit.mp3')
        managed = self.cloud_file('rekordbox/contents_123/artist/edit.mp3')
        found, codes, _ = self.classify(cloud_row())
        self.assertEqual((found, codes), ((str(managed), 'dropbox'), []))

    def test_of_two_candidates_only_the_one_with_the_right_size_wins(self):
        right = self.cloud_file('contents_123/artist/edit.mp3')
        self.cloud_file('rekordbox/contents_123/artist/edit.mp3', b'different audio')
        self.assertEqual(classify_music(cloud_row()), (str(right), 'dropbox'))

    def test_two_candidates_with_wrong_sizes_stay_unresolved(self):
        self.cloud_file('contents_123/artist/edit.mp3', b'one')
        self.cloud_file('rekordbox/contents_123/artist/edit.mp3', b'other!')
        found, codes, _ = self.classify(cloud_row())
        self.assertEqual(found, ('/contents_123/artist/edit.mp3', 'missing'))
        self.assertEqual(codes, ['cloud_unverified'])

    def test_the_same_size_in_two_dropbox_roots_is_not_picked(self):
        roots = (self.tmp / 'DropboxA', self.tmp / 'DropboxB')
        for root in roots:
            self.file(f'{root.name}/contents_123/artist/edit.mp3')
        found, _, warnings = self.classify(cloud_row(), roots)
        self.assertEqual(found, ('/contents_123/artist/edit.mp3', 'missing'))
        self.assertEqual(warnings, [('cloud_unverified',
                                     'More than one Dropbox file could be this track; no file was selected.')])

    def test_the_configured_account_wins_over_a_stale_mirror(self):
        active = self.tmp / 'Dropbox'
        active.mkdir()
        (self.tmp / 'Library/CloudStorage/Dropbox').mkdir(parents=True)
        self.file('.dropbox/info.json', json.dumps({'personal': {'path': str(active)}}).encode())
        self.assertEqual(dropbox_roots(), (active,))

    def test_a_placeholder_is_not_downloaded_and_never_opened(self):
        path = self.cloud_file('contents_123/artist/edit.mp3')
        self.patch(reader, 'cloud_only', return_value=True)
        self.patch(mutagen, 'File', side_effect=AssertionError('opened'))
        found, codes, _ = self.classify(cloud_row(FileSize=7, Length=200))
        self.assertEqual((found, codes), ((str(path), 'not_downloaded'), ['cloud_placeholder']))

    def test_an_absolute_placeholder_is_not_downloaded(self):
        path = self.file('Music/edit.mp3')
        self.patch(reader, 'cloud_only', return_value=True)
        self.assertEqual(classify_music({'FolderPath': str(path), 'ServiceID': 0}), (str(path), 'not_downloaded'))

    def test_a_file_whose_cloud_state_cannot_be_read_counts_as_not_downloaded(self):
        path = self.file('Music/edit.mp3')
        self.patch(reader, 'cloud_only', side_effect=OSError('vanished'))
        self.patch(mutagen, 'File', side_effect=AssertionError('opened'))
        codes = []
        found = classify_music({'FolderPath': str(path), 'ServiceID': 0},
                               warn=lambda code, message: codes.append(code))
        self.assertEqual((found, codes), ((str(path), 'not_downloaded'), ['cloud_placeholder']))

    def test_states_for_local_missing_and_other_services(self):
        path = self.file('Music/edit.mp3')
        self.assertEqual(classify_music({'FolderPath': str(path), 'ServiceID': 0}), (str(path), 'local'))
        self.assertEqual(classify_music({'FolderPath': str(path)}), (str(path), 'local'))
        self.assertEqual(classify_music({'FolderPath': str(path), 'ServiceID': 2}), (str(path), 'dropbox'))
        self.assertEqual(classify_music({'FolderPath': '/gone/edit.mp3', 'ServiceID': 0}),
                         ('/gone/edit.mp3', 'missing'))
        self.assertEqual(classify_music({'FolderPath': '/gone/edit.mp3', 'ServiceID': 3}),
                         ('/gone/edit.mp3', 'unsupported_service'))
        self.assertEqual(classify_music({}), ('', 'missing'))

    def test_a_placeholder_wins_over_an_unverified_real_candidate(self):
        placeholder = self.cloud_file('rekordbox/contents_123/artist/edit.mp3', b'placeholder!')
        self.cloud_file('contents_123/artist/edit.mp3', b'wrong')
        self.patch(reader, 'cloud_only', side_effect=lambda info: info.st_size == len(b'placeholder!'))
        self.assertEqual(classify_music(cloud_row(FileSize=7)), (str(placeholder), 'not_downloaded'))


class Sources(Home):
    def library(self):
        local = self.file('Music/local.mp3')
        self.file('Dropbox/contents_1/a.mp3')
        return database(
            self.tmp / 'source.db', FULL_SCHEMA,
            djmdContent=[('1', str(local), None, 'Local', 12000, 0, 5, 0),
                         ('2', '/contents_1/a.mp3', None, 'Cloud', 12000, 2, 5, 0),
                         ('3', '/contents_2/b.mp3', None, 'Gone', 12000, 2, 5, 0),
                         ('4', str(local), None, 'Deleted', 12000, 0, 5, 1)],
            djmdPlaylist=[('p', 'root', 'Cloud only', -128, 1, None, 0)],
            djmdSongPlaylist=[('p', '2', 1, 0)])

    def test_the_unavailable_track_warning_depends_on_the_state(self):
        source = self.library()
        self.file('Dropbox/contents_9/p.mp3')
        change(source, '''
            insert into djmdContent values('5','/gdrive/x.mp3',null,'Other',12000,3,5,0);
            insert into djmdContent values('6','/contents_9/p.mp3',null,'Placeholder',12000,2,5,0);
        ''')
        self.patch(reader, 'cloud_only', return_value=True)
        library = read_library(source, self.tmp / 'work')
        by_track = {}
        for warning in library.warnings:
            by_track.setdefault(warning.get('track'), []).append((warning['code'], warning['message']))
        self.assertEqual(by_track['3'], [('missing_file', "Cloud9Music can't find this song on this "
                                         'Mac. Put the file back, then check again: /contents_2/b.mp3')])
        self.assertEqual(by_track['5'], [(
            'missing_file', 'This track is on another cloud service (for example Google Drive), '
            'which Cloud9Music cannot read: /gdrive/x.mp3')])
        codes = [code for code, _ in by_track['6']]
        self.assertIn('cloud_placeholder', codes)
        self.assertTrue(all(message.startswith('In the cloud, not on this Mac') for code, message in by_track['6']
                            if code == 'cloud_placeholder'))
        self.assertNotIn('missing_file', codes)

    def test_sources_are_tallied(self):
        library = read_library(self.library(), self.tmp / 'work', analysis=False)
        self.assertEqual(library.sources, {'local': 1, 'dropbox': 1, 'not_downloaded': 0, 'missing': 1,
                                           'unsupported_service': 0, 'deleted': 1})
        self.assertEqual(sorted(t.availability for t in library.tracks.values()), ['dropbox', 'local', 'missing'])

    def test_a_scoped_read_tallies_only_playlist_tracks(self):
        library = read_library(self.library(), self.tmp / 'work', analysis=False, selected=['p'])
        self.assertEqual((library.sources['dropbox'], library.sources['local'], library.sources['deleted']), (1, 0, 1))


class Fields(Temp):
    def library(self):
        music = self.file('one.mp3')
        return database(
            self.tmp / 'master.db', '''
                create table djmdContent(ID text, FolderPath text, Title text, BPM int, ColorID text, TrackNo int,
                                         DiscNo int, StockDate text);
                create table djmdPlaylist(ID text, ParentID text, Name text, Attribute int, SmartList text);
                create table djmdSongPlaylist(PlaylistID text, ContentID text, TrackNo int);
                create table djmdCue(ContentID text, Kind text, InMsec int);
                create table djmdColor(ID text, Commnt text);
                create table djmdMyTag(ID text, Name text, ParentID text, Attribute integer);
                create table djmdSongMyTag(ContentID text, MyTagID text);
            ''',
            djmdContent=[('1', str(music), 'One', 12800, '1', 3, 2, '2024-05-06'),
                         ('2', str(music), 'Two', 12800, '0', 0, 0, 'garbage')],
            djmdPlaylist=[('list', 'root', 'Set', 0, None)],
            djmdSongPlaylist=[('list', '1', 9)],
            djmdColor=[('1', 'Pink'), ('2', 'Purple')],
            djmdMyTag=[('10', 'Mood', 'root', 1), ('12', 'Warm', '10', 0)],
            djmdSongMyTag=[('1', '12')])

    def label_warnings(self, library):
        return warning_codes(library) & {'track_color', 'my_tag'}

    def test_color_numbers_date_and_my_tags_are_read_in_every_mode(self):
        source = self.library()
        for index, options in enumerate(({}, {'selected': ['list']})):
            with self.subTest(options=options):
                library = read_library(source, self.tmp / f'work{index}', **options)
                one = library.tracks['1']
                self.assertEqual((one.color, one.color_rgb, one.track_number, one.disc_number, one.grouping),
                                 ('Pink', 'FF007F', '3', '2', ''))
                self.assertEqual(one.source_added, '2024-05-06')
                self.assertEqual(one.my_tags, [['Mood', 'Warm']])
                if not options:
                    two = library.tracks['2']
                    self.assertEqual((two.color, two.color_rgb, two.track_number, two.disc_number, two.source_added),
                                     ('', '', '', '', ''))

    def test_a_stock_date_with_a_time_part(self):
        source = self.library()
        cases = (('2024-05-06 12:00:00', '2024-05-06'), ('2024-05-06T12:00:00', '2024-05-06'),
                 ('garbage at length', ''), ('2024-13-45 00:00:00', ''))
        for index, (stock, expected) in enumerate(cases):
            with self.subTest(stock=stock):
                change(source, f"update djmdContent set StockDate='{stock}' where ID='1'")
                library = read_library(source, self.tmp / f'work{index}')
                self.assertEqual(library.tracks['1'].source_added, expected)

    def test_a_scoped_read_without_color_or_tag_rows_emits_no_label_warnings(self):
        source = self.library()
        change(source, "update djmdContent set ColorID='99' where ID='1';"
                       "insert into djmdSongMyTag values('1','404');")
        for index, script in enumerate(('select 1;', 'drop table djmdColor; drop table djmdMyTag;')):
            with self.subTest(script=script):
                change(source, script)
                library = read_library(source, self.tmp / f'work{index}', selected=['list'])
                self.assertEqual(self.label_warnings(library), set())
                self.assertEqual(library.tracks['1'].color, '')


if __name__ == '__main__':
    unittest.main()
