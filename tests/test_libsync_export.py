"""libsync writers of files: Serato crates and libraries as rekordbox XML and M3U8.

Run: .venv/bin/python -m unittest tests.test_libsync_export
"""
import base64
import sqlite3
import struct
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET
from contextlib import closing
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from libsync import serato_export  # noqa: E402
from libsync.m3u_export import write_playlists  # noqa: E402
from libsync.model import Cue, Library, Playlist, Track  # noqa: E402
from libsync.safety import OperationCancelled, SyncError, file_stamp, fingerprint  # noqa: E402
from libsync.serato_export import (append_grid, append_markers, crate_catalog, field_attributes,  # noqa: E402
                                   make_export, read_crates)
from libsync.serato_library import stage_library  # noqa: E402
from libsync.tags import beatgrid, build_tags, encode_markers  # noqa: E402
from libsync.xml_export import make_library_export  # noqa: E402
from tests.libsync_helpers import make_serato_db  # noqa: E402

FIELD_ATTRIBUTES = ('Colour', 'TrackNumber', 'DiscNumber', 'Grouping', 'DateAdded')
GAIN = {'field': 'gain', 'reason': 'Cloud9Music does not carry gain', 'track': '1'}


def location(path):
    return path.as_uri().replace('file:///', 'file://localhost/', 1)


def no_check():
    return None


class Temp(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.tmp = Path(folder.name).resolve()

    def song(self, name, data=b'audio fixture'):
        path = self.tmp / name
        path.write_bytes(data)
        return path


class SeratoCase(Temp):
    def setUp(self):
        super().setUp()
        self.db = make_serato_db(self.tmp / 'root.sqlite')

    def change(self, *statements):
        with closing(sqlite3.connect(self.db)) as db:
            for sql, args in statements:
                db.execute(sql, args)
            db.commit()

    def add_crate(self, ident, parent, name, order=1):
        self.change(('insert into container(id,revision,parent_id,name,type,list_order,space_id)'
                     ' values(?,1,?,?,1,?,8)', (ident, parent, name, order)))

    def add_asset(self, ident, path, crate=None, order=1, portable_id=None, **columns):
        values = {'id': ident, 'revision': 1, 'portable_id': portable_id or str(path), 'file_name': path.name,
                  'type': 'audio', 'name': path.stem, **columns}
        self.change((f"insert into asset({','.join(values)}) values({','.join('?' * len(values))})",
                     tuple(values.values())),
                    ('insert into space_asset(id,asset_id,space_id) values(?,?,8)', (ident, ident)))
        if crate:
            self.add_member(crate, ident, order)

    def add_member(self, crate, ident, order=1):
        self.change(('insert into container_asset(revision,container_id,space_asset_id,list_order)'
                     ' values(1,?,?,?)', (crate, ident, order)))


class SeratoToXml(SeratoCase):
    def test_review_names_own_playlist_with_nested_name_collision(self):
        for present, keys, transferred, skipped in ((True, ['1', '1'], 2, 1), (False, [], 0, 3)):
            with self.subTest(present=present):
                self.db = make_serato_db(self.tmp / f'{present}.sqlite')
                audio = self.tmp / f'own{present}.wav'
                if present:
                    audio.write_bytes(b'audio')
                self.add_crate(2, 1, 'Set')
                self.add_crate(3, 2, 'Set')
                self.add_asset(1, audio, 2, 1)
                self.add_asset(2, self.tmp / 'missing.wav', 2, 2)
                self.add_member(2, 1, 3)
                xml, _, rows, *_ = make_export(self.db, '2026-11-25', set(), no_check,
                                               read_cached_tags=lambda *_: {})
                folder = ET.fromstring(xml).find('./PLAYLISTS/NODE/NODE/NODE')
                own = folder.find("./NODE[@Type='1'][@Name='Set (2)']")
                self.assertEqual([track.get('Key') for track in own], keys)
                row = next(row for row in rows if row['id'] == '2')
                self.assertEqual(row['own_playlist_name'], own.get('Name'))
                self.assertEqual((row['tracks'], row['transferred'], row['skipped']), (3, transferred, skipped))
                self.assertEqual(row['transferred'], int(own.get('Entries')))
                self.assertTrue(all('own_playlist_name' not in r for r in rows if r['id'] != '2'))

    def test_export_preserves_order_and_excludes_managed_crates(self):
        paths = [self.song('A & B.mp3'), self.song('second.wav')]
        for ident, parent, name, order in ((2, 1, 'DJ Sets', 1), (3, 2, 'Tonight', 1),
                                           (4, 2, 'Rekordbox Sync · 2026-11-22', 2), (5, 4, 'Ignore', 1),
                                           (6, 2, 'Renamed Archive', 3), (7, 6, 'Archived Child', 1),
                                           (8, 2, 'Moved Synced Crate', 4)):
            self.add_crate(ident, parent, name, order)
        for ident, path in enumerate(paths, 1):
            self.add_asset(ident, path, 3, 3 - ident, portable_id=str(path).lstrip('/'))
        self.add_member(2, 1)
        before = fingerprint(self.db)
        xml, title, _, _, _, _, choices = make_export(self.db, '2026-11-22', {6, 8}, no_check)
        self.assertEqual(title, 'Serato Sync · 2026-11-22')
        self.assertEqual([crate['id'] for crate in choices], ['2', '3'])
        with self.assertRaisesRegex(SyncError, 'current library'):
            make_export(self.db, '2026-11-22', {6, 8}, no_check, ['4'])
        document = ET.fromstring(xml)
        nodes = [node for node in document.findall('./PLAYLISTS/NODE/NODE/NODE/NODE') if node.get('Name') == 'Tonight']
        self.assertEqual(len(nodes), 1)
        tracks = {t.get('TrackID'): t.get('Location') for t in document.findall('./COLLECTION/TRACK')}
        self.assertEqual([tracks[t.get('Key')] for t in nodes[0]], [location(p) for p in reversed(paths)])
        branch = ET.fromstring(make_export(self.db, '2026-11-22', {6, 8}, no_check, ['3'])[0])
        self.assertEqual([n.get('Name') for n in branch.findall('./PLAYLISTS/NODE/NODE/NODE/NODE')], ['Tonight'])
        self.assertEqual(fingerprint(self.db), before)

    def test_product_names_cloud9music_with_the_callers_version(self):
        for xml in (make_export(self.db, '2026-11-22', set(), no_check, app_version='9.8.7')[0],
                    make_library_export(Library(), '2026-11-22', no_check, app_version='9.8.7')[0]):
            product = ET.fromstring(xml).find('PRODUCT')
            self.assertEqual((product.get('Name'), product.get('Version')), ('Cloud9Music', '9.8.7'))

    def test_cues_and_tempo_are_translated(self):
        track = Track('1', 'track.mp3', cues=[Cue(1250, slot=3, label='Drop'), Cue(1500, 2000, label='Loop')])
        tags, _ = build_tags(track, {})
        node = ET.Element('TRACK')
        append_grid(node, beatgrid([(0, 1, 120), (0.5, 2, 120), (1, 3, 124)]))
        append_markers(node, tags)
        self.assertEqual([tempo.get('Battito') for tempo in node.findall('TEMPO')], ['1', '3'])
        cue, loop = node.findall('POSITION_MARK')
        self.assertEqual((cue.get('Start'), cue.get('Num'), cue.get('Name')), ('1.25', '3', 'Drop'))
        self.assertEqual((loop.get('Type'), loop.get('End'), loop.get('Num')), ('4', '2.0', '-1'))

    def test_reads_standard_and_previous_loop_labels(self):
        for label in ('', 'A', 'Écho loop'):
            for padding in (b'', b'\0'):
                with self.subTest(label=label, padding=padding):
                    data = (struct.pack('>BBII', 0, 3, 1250, 2750) + b'\xff' * 4 + b'\0\x27\xaa\xe1\0\0'
                            + padding + label.encode('utf-8') + b'\0')
                    node = ET.Element('TRACK')
                    append_markers(node, {'Serato Markers2': encode_markers([('LOOP', data)])})
                    marker, = node.findall('POSITION_MARK')
                    self.assertEqual(marker.attrib, {'Type': '4', 'Start': '1.25', 'End': '2.75', 'Num': '-1',
                                                     'Name': label, 'Red': '39', 'Green': '170', 'Blue': '225'})

    def test_a_damaged_grid_says_how_to_get_a_new_one(self):
        self.add_crate(2, 1, 'Set')
        self.add_asset(1, self.song('grid.wav'), 2)
        _, _, _, warnings, *_ = make_export(self.db, '2026-11-27', set(), no_check,
                                            read_cached_tags=lambda *_: {'Serato BeatGrid': b'damaged'})
        self.assertEqual([(w['code'], w['message']) for w in warnings], [
            ('grid_read', 'grid.wav: Unsupported Serato beatgrid. Analyze the song again in rekordbox.')])

    def test_warns_on_lost_marker_features_without_dropping_valid_markers(self):
        self.add_crate(2, 1, 'Set')
        self.add_asset(1, self.song('markers.wav'), 2)
        cue = b'\0\2' + struct.pack('>I', 500) + b'\0\1\2\3\0\0Hot\0'
        locked_loop = struct.pack('>BBII', 0, 3, 1250, 2750) + b'\xff' * 4 + b'\0\x27\xaa\xe1\0\1Loop\0'
        entries = [('BPMLOCK', b'\1'), ('CUE', b'\0'), ('CUE', cue[:1] + b'\x08' + cue[2:]), ('CUE', cue),
                   ('LOOP', locked_loop[:6] + struct.pack('>I', 1000) + locked_loop[10:]), ('LOOP', locked_loop),
                   ('FLIP', b'unsupported performance')]
        tags = {'Serato Markers2': encode_markers(entries)}
        xml, _, _, warnings, *_ = make_export(self.db, '2026-11-27', set(), no_check, read_cached_tags=lambda *_: tags)
        markers = ET.fromstring(xml).findall('./COLLECTION/TRACK/POSITION_MARK')
        self.assertEqual([(m.get('Name'), m.get('Type')) for m in markers], [('Hot', '0'), ('Loop', '4')])
        self.assertEqual(len(warnings), 6)
        self.assertTrue(all(w['code'] == 'cue_mapping' and w['track'] == '1' for w in warnings))
        messages = ' '.join(w['message'].lower() for w in warnings)
        for fragment in ('grid lock', 'truncated cue', 'cue slot', 'loop end', 'loop lock', 'flip'):
            self.assertIn(fragment, messages)

    def test_crate_catalog_matches_export_choices_without_reading_audio(self):
        for ident, parent, name, order in ((2, 1, 'Sets', 1), (3, 2, 'Tonight', 1),
                                           (4, 2, 'Rekordbox Sync · 2026-11-22', 2), (5, 4, 'Hidden', 1),
                                           (6, 2, 'Renamed managed', 3), (7, 6, 'Also hidden', 1)):
            self.add_crate(ident, parent, name, order)
        before = fingerprint(self.db)
        with mock.patch.object(serato_export, 'read_tags', side_effect=AssertionError('catalog read audio')):
            choices = crate_catalog(self.db, {6}, no_check)
        self.assertEqual(choices, [{'id': '2', 'parent': '1', 'name': 'Sets', 'folder': True, 'songs': 0},
                                   {'id': '3', 'parent': '2', 'name': 'Tonight', 'folder': False, 'songs': 0}])
        self.assertEqual([{**row, 'songs': 0} for row in make_export(self.db, '2026-11-22', {6}, no_check)[-1]],
                         choices)
        self.assertEqual(fingerprint(self.db), before)

    def test_uses_cached_tags_and_rechecks_media(self):
        music = self.song('cached.mp3')
        self.add_crate(2, 1, 'Set')
        self.add_asset(1, music, 2)
        tags, _ = build_tags(Track('1', str(music), cues=[Cue(1250, slot=3, label='Cached cue')]), {})

        def cached(path, stamp):
            self.assertEqual((path, stamp), (music, file_stamp(music)))
            return tags

        xml = ET.fromstring(make_export(self.db, '2026-11-22', set(), no_check, read_cached_tags=cached)[0])
        mark = xml.find('./COLLECTION/TRACK/POSITION_MARK')
        self.assertEqual((mark.get('Name'), mark.get('Start'), mark.get('Num')), ('Cached cue', '1.25', '3'))

        def changing(path, stamp):
            music.write_bytes(b'changed audio')
            return tags

        with self.assertRaisesRegex(SyncError, 'changed during export'):
            make_export(self.db, '2026-11-22', set(), no_check, read_cached_tags=changing)

    def one_track(self, drop=(), **columns):
        self.db = make_serato_db(self.tmp / f'{len(list(self.tmp.iterdir()))}.sqlite')
        for column in drop:
            self.change((f'alter table asset drop column {column}', ()))
        audio = self.song('a.mp3')
        self.add_crate(2, 1, 'Set')
        self.add_asset(1, audio, 2, portable_id=str(audio).lstrip('/'), **{'name': 'One', **columns})
        losses = []
        xml, *_ = make_export(self.db, '2026-12-18', set(), no_check, losses=losses)
        return ET.fromstring(xml).find('./COLLECTION/TRACK'), losses

    def test_writes_color_numbers_grouping_and_date_added(self):
        track, losses = self.one_track(color=0xFF007F, track_number='4', part_of_set='2', grouping='Warmup',
                                       time_added=1714953600)
        self.assertEqual([track.get(a) for a in FIELD_ATTRIBUTES], ['0xFF007F', '4', '2', 'Warmup', '2024-05-06'])
        self.assertEqual(losses, [GAIN])

    def test_approximates_color_and_records_loss(self):
        track, losses = self.one_track(color=0xFE0101)
        self.assertEqual(track.get('Colour'), '0xFF0000')
        self.assertEqual(losses, [{'field': 'color', 'reason': 'Color approximated to the nearest rekordbox color',
                                   'track': '1'}, GAIN])

    def test_keeps_only_a_leading_integer_of_track_number(self):
        self.assertEqual(self.one_track(track_number='3/12')[0].get('TrackNumber'), '3')
        self.assertIsNone(self.one_track(track_number='B-side')[0].get('TrackNumber'))

    def test_omits_unset_fields_and_no_color_values(self):
        for color in (None, 0, 0xFFFFFF, -1, 0x1000000):
            with self.subTest(color=color):
                track, losses = self.one_track(color=color, time_added=0)
                self.assertEqual([track.get(a) for a in FIELD_ATTRIBUTES], [None] * 5)
                self.assertEqual(losses, [GAIN])

    def test_works_without_optional_asset_columns(self):
        track, _ = self.one_track(drop=('color', 'grouping', 'track_number', 'part_of_set', 'time_added'))
        self.assertEqual(track.get('Name'), 'One')
        self.assertEqual([track.get(a) for a in FIELD_ATTRIBUTES], [None] * 5)

    def test_field_attributes_numbers_take_leading_digits_within_int32(self):
        for value, expected in (('3/12', '3'), ('03', '3'), (' 7x', '7'), ('0', None), ('00', None), ('abc', None),
                                ('', None), ('2147483647', '2147483647'), ('2147483648', None), ('9' * 11, None),
                                ('1' * 5000, None)):
            with self.subTest(value=value[:20]):
                attrs = field_attributes('', value, value, '', lambda *_: None)
                self.assertEqual((attrs.get('TrackNumber'), attrs.get('DiscNumber')), (expected, expected))

    def test_grouping_with_xml_specials_round_trips(self):
        self.assertEqual(self.one_track(grouping='A & B <c> "d"')[0].get('Grouping'), 'A & B <c> "d"')



class CratesAsLibrary(SeratoCase):
    def setUp(self):
        super().setUp()
        self.first, self.second = self.song('first.mp3'), self.song('second.mp3')
        self.add_crate(2, 1, 'Sets', 1)
        self.add_crate(3, 2, 'Tonight', 1)
        self.add_crate(4, 1, 'Other', 2)
        self.add_asset(1, self.first, 3, 2, portable_id=str(self.first).lstrip('/'), artist='Artist',
                       length_sec=61)
        self.add_asset(2, self.second, 3, 1)
        self.add_member(4, 1)

    def test_selected_crates_keep_folders_order_and_paths(self):
        before = fingerprint(self.db)
        library = read_crates(self.db, ['3'], self.db)
        self.assertEqual([(p.id, p.name, p.parent, p.folder, p.tracks) for p in library.playlists],
                         [('2', 'Sets', 'root', True, []), ('3', 'Tonight', '2', False, ['2', '1'])])
        track = library.tracks['1']
        self.assertEqual((track.path, track.artist, track.title, track.duration),
                         (str(self.first), 'Artist', 'first', 61))
        self.assertEqual(set(library.tracks), {'1', '2'})
        self.assertEqual(fingerprint(self.db), before)

    def test_a_folder_brings_everything_inside_it(self):
        self.assertEqual([p.id for p in read_crates(self.db, ['2'], self.db).playlists], ['2', '3'])

    def test_no_selection_reads_every_crate(self):
        self.assertEqual([p.id for p in read_crates(self.db, None, self.db).playlists], ['2', '3', '4'])

    def test_managed_crates_and_their_contents_stay_hidden_after_a_rename(self):
        self.add_crate(5, 2, 'Renamed managed', 2)
        self.add_crate(6, 5, 'Inside', 1)
        self.add_member(6, 2)
        for selected in (None, ['2']):
            with self.subTest(selected=selected):
                library = read_crates(self.db, selected, self.db, managed_ids=[5, 4])
                self.assertEqual([p.id for p in library.playlists], ['2', '3'])
        with self.assertRaisesRegex(SyncError, 'current library'):
            read_crates(self.db, ['6'], self.db, managed_ids=[5])

    def test_an_unknown_or_empty_selection_is_refused(self):
        for selected in (['99'], []):
            with self.subTest(selected=selected), self.assertRaises(SyncError):
                read_crates(self.db, selected, self.db)


class LibraryToXml(Temp):
    def test_preserves_hierarchy_order_cues_grid_and_metadata(self):
        audio, other = self.song('A & B.wav'), self.song('Other.mp3')
        library = Library(tracks={
            'uuid-a': Track('uuid-a', str(audio), title='A & B', artist='Écho', bpm=120, year='2025', rating=.5,
                            cues=[Cue(1000, slot=12, label='Hot'), Cue(2000, label='Memory'),
                                  Cue(3000, 4000, label='Loop')],
                            grid=base64.b64encode(beatgrid([(1., 1, 120.)])).decode()),
            'uuid-b': Track('uuid-b', str(other), title='Other'),
            'alias': Track('alias', str(audio), title='Duplicate'),
        }, playlists=[Playlist('folder', 'Sets', folder=True),
                      Playlist('set', 'Saturday', 'folder', tracks=['uuid-b', 'uuid-a', 'alias']),
                      Playlist('smart', 'Warmup', smart=True, tracks=['uuid-a'])])
        before = [p.read_bytes() for p in (audio, other)]
        xml, title, crates, warnings, media, skipped, choices = make_library_export(library, '2026-11-25', no_check)
        document = ET.fromstring(xml)
        self.assertEqual(title, 'Cloud9Music · 2026-11-25')
        tracks = document.findall('./COLLECTION/TRACK')
        self.assertEqual([t.get('TrackID') for t in tracks], ['1', '2'])
        self.assertEqual([tracks[0].get(a) for a in ('Name', 'Location', 'Rating', 'Year')],
                         ['A & B', location(audio), '128', '2025'])
        self.assertEqual(tracks[0].find('TEMPO').attrib,
                         {'Inizio': '1.0', 'Bpm': '120.0', 'Metro': '4/4', 'Battito': '1'})
        self.assertEqual([(m.get('Num'), m.get('Type'), m.get('Name')) for m in tracks[0].findall('POSITION_MARK')],
                         [('12', '0', 'Hot'), ('-1', '0', 'Memory'), ('-1', '4', 'Loop')])
        destination = document.find('./PLAYLISTS/NODE/NODE')
        self.assertEqual(destination.get('Name'), title)
        playlist = destination.find("./NODE[@Name='Sets']/NODE[@Name='Saturday']")
        self.assertEqual([t.get('Key') for t in playlist], ['2', '1', '1'])
        self.assertEqual([t.get('Key') for t in destination.find("./NODE[@Name='All Tracks']")], ['1', '2'])
        self.assertEqual(media, {str(audio): file_stamp(audio), str(other): file_stamp(other)})
        self.assertEqual((skipped, len(choices)), (0, 3))
        self.assertTrue(any(c['id'] == 'set' and c['transferred'] == 3 for c in crates))
        self.assertTrue(any(w['code'] == 'smart_snapshot' for w in warnings))
        self.assertEqual([p.read_bytes() for p in (audio, other)], before)

    def test_skips_missing_empty_unsupported_and_bad_grid(self):
        good, empty, unsupported = self.song('good.wav'), self.song('empty.wav', b''), self.song('no.txt')
        library = Library(tracks={
            'good': Track('good', str(good), grid='invalid base64'),
            'missing': Track('missing', str(self.tmp / 'absent.wav')),
            'empty': Track('empty', str(empty)),
            'unsupported': Track('unsupported', str(unsupported)),
            'nopath': Track('nopath', ''),
        }, playlists=[Playlist('set', 'Set', tracks=['good', 'missing', 'empty', 'unsupported', 'nopath',
                                                    'dangling'])])
        xml, _, crates, warnings, media, skipped, _ = make_library_export(library, '2026-11-25', no_check)
        self.assertEqual(len(ET.fromstring(xml).findall('./COLLECTION/TRACK')), 1)
        self.assertEqual((len(media), skipped), (1, 5))
        self.assertGreaterEqual({w['code'] for w in warnings}, {'collection_skipped', 'grid_read'})
        self.assertRegex(next(w['message'] for w in warnings if w['code'] == 'grid_read'),
                         r'^[^.]+\.wav: .*[^.]\. Analyze the song again in rekordbox\.$')
        self.assertEqual(next(c for c in crates if c['id'] == 'set')['skipped'], 5)

    def test_cloud_only_file_is_left_out(self):
        library = Library(tracks={'a': Track('a', str(self.song('a.wav')))})
        with mock.patch('libsync.xml_export.cloud_only', return_value=True):
            _, _, _, warnings, media, skipped, _ = make_library_export(library, '2026-11-25', no_check)
        self.assertEqual((media, skipped), ({}, 1))
        self.assertEqual([w['code'] for w in warnings], ['cloud_placeholder'])
        self.assertTrue(warnings[0]['message'].startswith('In the cloud, not on this Mac'))

    def test_rejects_hierarchy_cycles(self):
        library = Library(playlists=[Playlist('a', 'A', 'b'), Playlist('b', 'B', 'a')])
        with self.assertRaisesRegex(SyncError, 'cycle'):
            make_library_export(library, '2026-11-25', no_check)

    def test_observes_cancellation(self):
        def cancelled():
            raise OperationCancelled('cancelled')

        with self.assertRaises(OperationCancelled):
            make_library_export(Library(), '2026-11-25', cancelled)

    def test_review_names_own_playlist_with_nested_name_collision(self):
        for present, keys, transferred, skipped in ((True, ['1', '1'], 2, 1), (False, [], 0, 3)):
            with self.subTest(present=present):
                audio = self.tmp / f'own{present}.wav'
                if present:
                    audio.write_bytes(b'audio')
                library = Library(tracks={'a': Track('a', str(audio)),
                                          'missing': Track('missing', str(self.tmp / 'missing.wav'))},
                                  playlists=[Playlist('parent', 'Set', tracks=['a', 'missing', 'a']),
                                             Playlist('child', 'Set', 'parent')])
                xml, _, rows, *_ = make_library_export(library, '2026-11-25', no_check)
                folder = ET.fromstring(xml).find('./PLAYLISTS/NODE/NODE/NODE')
                own = folder.find("./NODE[@Type='1'][@Name='Set (2)']")
                self.assertEqual([track.get('Key') for track in own], keys)
                row = next(row for row in rows if row['id'] == 'parent')
                self.assertEqual(row['own_playlist_name'], own.get('Name'))
                self.assertEqual((row['tracks'], row['transferred'], row['skipped']), (3, transferred, skipped))
                self.assertEqual(row['transferred'], int(own.get('Entries')))
                self.assertTrue(all('own_playlist_name' not in r for r in rows if r['id'] != 'parent'))

    def one_track(self, **fields):
        library = Library(tracks={'t': Track('t', str(self.song('a.wav')), title='T', **fields)})
        xml, *_ = make_library_export(library, '2026-12-18', no_check)
        return ET.fromstring(xml).find('./COLLECTION/TRACK'), library

    def test_writes_color_numbers_and_grouping(self):
        track, library = self.one_track(color_rgb='FF007F', track_number='4', disc_number='2', grouping='Warmup')
        self.assertEqual([track.get(a) for a in FIELD_ATTRIBUTES[:4]], ['0xFF007F', '4', '2', 'Warmup'])
        self.assertEqual([loss for loss in library.losses if loss['field'] == 'color'], [])

    def test_approximates_color_and_records_loss(self):
        track, library = self.one_track(color_rgb='FE0101')
        self.assertEqual(track.get('Colour'), '0xFF0000')
        self.assertIn({'field': 'color', 'reason': 'Color approximated to the nearest rekordbox color', 'track': 't'},
                      library.losses)

    def test_uses_color_label_when_rgb_is_empty_or_malformed(self):
        for rgb in ('', 'zzzzzz', 'FF00', '#FF007F'):
            with self.subTest(rgb=rgb):
                self.assertEqual(self.one_track(color_rgb=rgb, color='Aqua')[0].get('Colour'), '0x25FDE9')

    def test_keeps_leading_integer_of_track_number(self):
        self.assertEqual(self.one_track(track_number='3/12')[0].get('TrackNumber'), '3')
        self.assertIsNone(self.one_track(track_number='B-side')[0].get('TrackNumber'))

    def test_omits_unset_field_attributes(self):
        track, _ = self.one_track()
        self.assertEqual([track.get(a) for a in FIELD_ATTRIBUTES[:4]], [None] * 4)

    def test_records_my_tag_and_gain_losses(self):
        _, library = self.one_track(my_tags=[['Mood', 'Peak']])
        self.assertEqual({(loss['field'], loss['reason'], loss['track']) for loss in library.losses},
                         {('my_tags', 'rekordbox XML has no My Tag field', 't'),
                          ('gain', 'Cloud9Music does not carry gain', 't')})

    def test_grouping_with_xml_specials_round_trips(self):
        self.assertEqual(self.one_track(grouping='A & B <c> "d"')[0].get('Grouping'), 'A & B <c> "d"')


class Playlists(Temp):
    def setUp(self):
        super().setUp()
        self.out = self.tmp / 'out'
        self.a, self.b = self.song('a.mp3'), self.song('b.mp3')
        self.tracks = {'a': Track('a', str(self.a), title='One', artist='Art', duration=61.9),
                       'b': Track('b', str(self.b), title='Art - Two', artist='Art')}

    def library(self, *playlists):
        return Library(self.tracks, list(playlists))

    def files(self):
        return sorted(p.relative_to(self.out).as_posix() for p in self.out.rglob('*') if p.is_file())

    def test_m3u8_mirrors_folders_and_keeps_order(self):
        report = write_playlists(self.library(
            Playlist('f', 'Weddings', folder=True),
            Playlist('g', 'Late', 'f', folder=True),
            Playlist('p', 'First dance', 'g', tracks=['b', 'a', 'b']),
            Playlist('q', 'Top', order=1, tracks=['a'])), self.out)
        self.assertEqual(self.files(), ['Top.m3u8', 'Weddings/Late/First dance.m3u8'])
        self.assertEqual((self.out / 'Weddings/Late/First dance.m3u8').read_text(encoding='utf-8').splitlines(), [
            '#EXTM3U', '#PLAYLIST:First dance',
            '#EXTINF:0,Art - Two', str(self.b),
            '#EXTINF:61,Art - One', str(self.a),
            '#EXTINF:0,Art - Two', str(self.b)])
        self.assertEqual(report, {'folder': str(self.out), 'playlists': 2, 'songs': 4, 'skipped': 0})

    def test_a_folder_with_its_own_songs_writes_them_inside_it(self):
        write_playlists(self.library(Playlist('f', 'Sets', tracks=['a']),
                                     Playlist('p', 'Sets', 'f', tracks=['b'])), self.out)
        self.assertEqual(self.files(), ['Sets/Sets (2).m3u8', 'Sets/Sets.m3u8'])

    def test_missing_and_unusable_songs_are_counted_as_skipped(self):
        self.tracks['gone'] = Track('gone', str(self.tmp / 'gone.mp3'))
        self.tracks['nopath'] = Track('nopath', '')
        self.tracks['relative'] = Track('relative', 'a.mp3')
        report = write_playlists(self.library(
            Playlist('p', 'Set', tracks=['a', 'gone', 'nopath', 'relative', 'dangling'])), self.out)
        self.assertEqual((report['songs'], report['skipped']), (1, 4))

    def test_line_breaks_in_tags_cannot_add_lines(self):
        self.tracks['a'].title = 'One\n/etc/hosts'
        write_playlists(self.library(Playlist('p', 'Set\r\n#x', tracks=['a'])), self.out)
        lines = next(self.out.iterdir()).read_text(encoding='utf-8').splitlines()
        self.assertEqual(len(lines), 4)
        self.assertEqual(lines[3], str(self.a))

    def test_m3u8_names_cannot_leave_the_folder(self):
        write_playlists(self.library(
            Playlist('1', '../../x', tracks=['a']), Playlist('2', 'a/b', tracks=['a']),
            Playlist('3', '..', folder=True), Playlist('4', 'in', '3', tracks=['a']),
            Playlist('5', '', tracks=['a']), Playlist('6', 'é' * 300, tracks=['a'])), self.out)
        written = [p for p in self.tmp.rglob('*.m3u8')]
        self.assertEqual(len(written), 5)
        for path in written:
            self.assertTrue(path.resolve().is_relative_to(self.out), path)
            self.assertFalse(any(part.startswith('.') for part in path.relative_to(self.out).parts), path)
        self.assertIn('a_b.m3u8', self.files())

    def test_a_linked_folder_is_not_written_through(self):
        outside = self.tmp / 'outside'
        outside.mkdir()
        self.out.mkdir()
        (self.out / 'Sets').symlink_to(outside)
        write_playlists(self.library(Playlist('f', 'Sets', folder=True),
                                     Playlist('p', 'Set', 'f', tracks=['a'])), self.out)
        self.assertEqual(list(outside.iterdir()), [])
        self.assertEqual(self.files(), ['Sets (2)/Set.m3u8'])

    def test_m3u8_never_overwrites(self):
        library = self.library(Playlist('p', 'Set', tracks=['a']))
        write_playlists(library, self.out)
        first = (self.out / 'Set.m3u8').read_bytes()
        library.playlists[0].tracks = ['b']
        write_playlists(library, self.out)
        self.assertEqual(self.files(), ['Set (2).m3u8', 'Set.m3u8'])
        self.assertEqual((self.out / 'Set.m3u8').read_bytes(), first)

    def test_a_folder_that_cannot_be_written_is_explained(self):
        locked, taken = self.tmp / 'locked', self.song('taken')
        locked.mkdir(mode=0o500)
        for folder in (locked, locked / 'new', taken):
            with self.subTest(folder=folder), self.assertRaises(SyncError) as caught:
                write_playlists(self.library(Playlist('p', 'Set', tracks=['a'])), folder)
            self.assertIn(f"couldn't save the playlist files in {folder} (", str(caught.exception))
            self.assertIn('Choose another folder, then try again.', str(caught.exception))

    def test_names_differing_only_in_case_get_their_own_files(self):
        write_playlists(self.library(Playlist('p', 'Set', tracks=['a']), Playlist('q', 'set', tracks=['b'])),
                        self.out)
        self.assertEqual(self.files(), ['Set.m3u8', 'set (2).m3u8'])

    def test_characters_the_disk_refuses_are_replaced(self):
        write_playlists(self.library(Playlist('p', 'a\ufffe', tracks=['a']),
                                     Playlist('q', 'b\u0378', order=1, tracks=['a'])), self.out)
        self.assertEqual(self.files(), ['a_.m3u8', 'b_.m3u8'])

    def test_folders_differing_only_in_accent_form_stay_apart(self):
        write_playlists(self.library(
            Playlist('f', 'Caf\u00e9', folder=True), Playlist('g', 'Cafe\u0301', order=1, folder=True),
            Playlist('p', 'S', 'f', tracks=['a']), Playlist('q', 'S', 'g', tracks=['b'])), self.out)
        folders = sorted(path for path in self.out.iterdir() if path.is_dir())
        self.assertEqual(len(folders), 2)
        self.assertEqual([[p.name for p in folder.iterdir()] for folder in folders], [['S.m3u8'], ['S.m3u8']])

    def test_the_artist_is_not_repeated_across_compatibility_forms(self):
        self.tracks['a'].artist, self.tracks['a'].title = 'A, B', 'A\uff0c B - Song'
        write_playlists(self.library(Playlist('p', 'Set', tracks=['a'])), self.out)
        lines = (self.out / 'Set.m3u8').read_text(encoding='utf-8').splitlines()
        self.assertEqual(lines[2], '#EXTINF:61,A\uff0c B - Song')

    def test_rejects_hierarchy_cycles(self):
        with self.assertRaisesRegex(SyncError, 'cycle'):
            write_playlists(self.library(Playlist('a', 'A', 'b'), Playlist('b', 'B', 'a')), self.out)


class SingleSource(SeratoCase):
    def test_every_output_points_at_the_original_file(self):
        music = self.tmp / 'music'
        music.mkdir()
        song = music / 'song.wav'
        song.write_bytes(b'audio')
        library = Library({'a': Track('a', str(song))}, [Playlist('p', 'Set', tracks=['a'])])
        stage_library(library, self.db, {})
        with closing(sqlite3.connect(self.db)) as db:
            stored, = db.execute('select portable_id from asset').fetchone()
        self.assertEqual(Path('/') / stored, song)
        xml, *_ = make_library_export(library, '2026-12-18', no_check)
        self.assertEqual(ET.fromstring(xml).find('./COLLECTION/TRACK').get('Location'), location(song))
        write_playlists(library, self.tmp / 'out')
        lines = (self.tmp / 'out' / 'Set.m3u8').read_text(encoding='utf-8').splitlines()
        self.assertEqual(Path(lines[-1]), song)
        self.assertEqual(list(self.tmp.rglob('*.wav')), [song])


if __name__ == '__main__':
    unittest.main()
