"""libsync.serato_library: staging crates into a copy of a Serato 4 library.

Run: .venv/bin/python -m unittest tests.test_libsync_serato
"""
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from libsync.model import Library, Playlist, Track  # noqa: E402
from libsync.safety import CratesChanged, SyncError  # noqa: E402
from libsync.serato_library import default_path, finalize_sizes, stage_library  # noqa: E402
from tests.libsync_helpers import make_serato_db  # noqa: E402

MEMBER_NAMES = ('select a.file_name from container_asset ca join space_asset sa on sa.id=ca.space_asset_id'
                ' join asset a on a.id=sa.asset_id where ca.container_id=? order by ca.list_order')


class Staging(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.tmp = Path(folder.name).resolve()
        self.db = make_serato_db(self.tmp / 'root.sqlite')

    def song(self, name):
        path = self.tmp / name
        path.write_bytes(b'x')
        return str(path)

    def rows(self, sql, *args):
        with closing(sqlite3.connect(self.db)) as db:
            return db.execute(sql, args).fetchall()

    def change(self, sql, *args):
        with closing(sqlite3.connect(self.db)) as db:
            db.execute(sql, args)
            db.commit()

    def add_asset(self, ident, portable_id, name=''):
        self.change("insert into asset(id,revision,portable_id,file_name,type,name) values(?,1,?,?,'audio',?)",
                    ident, portable_id, Path(portable_id).name, name)
        self.change('insert into space_asset(id,asset_id,space_id) values(?,?,8)', ident, ident)

    def stage(self, tracks, state=None):
        for track in tracks:
            Path(track.path).write_bytes(b'x')
        library = Library({t.id: t for t in tracks}, [Playlist('p', 'Set', tracks=[t.id for t in tracks])])
        changes, state = stage_library(library, self.db, state or {})
        return library, changes, state

    def test_repeat_sync_preserves_ids_order_and_unrelated_crates(self):
        track = Track('1', self.song('x.wav'), title='One')
        library = Library({'1': track}, [Playlist('p', 'Set', tracks=['1', '1'])])
        self.change("insert into container(revision,parent_id,name,type,list_order,space_id) values(1,1,'Mine',1,1,8)")
        first, state = stage_library(library, self.db, {})
        self.assertFalse(any(w['code'] == 'repeated_members' for w in first['warnings']))
        ids = self.rows('select id from asset')
        second, state = stage_library(library, self.db, state)
        self.assertEqual(first['tracks_added'], 1)
        self.assertEqual((second['tracks_added'], second['crates_added']), (0, 0))
        self.assertEqual((second['tracks_updated'], second['memberships_changed']), (0, 0))
        self.assertEqual(self.rows('select id from asset'), ids)
        self.assertEqual(self.rows('select count(*) from container_asset'), [(3,)])
        self.assertEqual(self.rows("select count(*) from container where name='Mine'"), [(1,)])
        library.playlists[0].name = 'Renamed'
        _, updated = stage_library(library, self.db, state)
        self.assertEqual(updated['playlists']['p'], state['playlists']['p'])
        self.assertEqual(self.rows("select count(*) from container where name='Renamed'"), [(1,)])
        self.assertEqual(self.rows('pragma foreign_key_check'), [])

    def test_duplicate_playlist_names_disambiguated_and_duplicate_paths_reused(self):
        song = self.song('song.mp3')
        library = Library({'a': Track('a', song), 'b': Track('b', song)},
                          [Playlist('a', 'Set', tracks=['a']), Playlist('b', 'set', tracks=['b'])])
        changes, state = stage_library(library, self.db, {})
        self.assertEqual(self.rows('select count(*) from asset'), [(1,)])
        self.assertEqual(changes['crates_added'], 4)
        self.assertEqual(self.rows("select name from container where name like 'set%' order by id"),
                         [('Set',), ('set (2)',)])
        self.assertEqual(changes['playlist_counts']['b']['name'], 'set (2)')
        again, _ = stage_library(library, self.db, state)
        self.assertEqual(again['crates_updated'], 0)
        self.assertEqual(len(state['playlists']), 3)
        self.assertEqual(changes['playlist_counts']['__all_tracks__'],
                         {'transferred': 1, 'skipped': 0, 'duplicates': 1})
        self.assertEqual(self.rows('select count(*) from container_asset where container_id=?',
                                   state['playlists']['__all_tracks__']), [(1,)])

    def test_a_source_without_details_leaves_existing_entries_alone(self):
        old, new = self.song('old.mp3'), self.song('new.mp3')
        self.add_asset(1, old[1:], 'Real title')
        library = Library({'a': Track('a', old, title='Label'), 'b': Track('b', new)},
                          [Playlist('p', 'Set', tracks=['a', 'b'])])
        changes, _ = stage_library(library, self.db, {}, update_existing=False)
        self.assertEqual((changes['tracks_added'], changes['tracks_updated']), (1, 0))
        self.assertEqual(self.rows('select name from asset order by id'), [('Real title',), ('new',)])

    def test_playlist_membership_order_updates(self):
        paths = [self.song('a.wav'), self.song('b.wav')]
        library = Library({str(i): Track(str(i), p) for i, p in enumerate(paths)},
                          [Playlist('p', 'Set', tracks=['0', '1'])])
        _, state = stage_library(library, self.db, {})
        library.playlists[0].tracks = ['1', '0']
        changes, _ = stage_library(library, self.db, state)
        self.assertEqual(self.rows(MEMBER_NAMES, state['playlists']['p']), [('b.wav',), ('a.wav',)])
        self.assertEqual(changes['memberships_changed'], 1)

    def test_existing_alias_path_reuses_asset_without_rewriting_path(self):
        song = self.song('song.mp3')
        alias = self.tmp / 'alias.mp3'
        alias.symlink_to(song)
        self.add_asset(1, str(alias).lstrip('/'))
        library = Library({'a': Track('a', song)}, [Playlist('p', 'Set', tracks=['a'])])
        changes, _ = stage_library(library, self.db, {})
        self.assertEqual(changes['tracks_added'], 0)
        self.assertEqual(self.rows('select portable_id from asset'), [(str(alias).lstrip('/'),)])

    def test_dated_root_reuses_existing_crate_and_reports_omitted_tracks(self):
        library = Library({'local': Track('local', self.song('local.mp3')),
                           'missing': Track('missing', str(self.tmp / 'missing.mp3'))},
                          [Playlist('set', 'Set', tracks=['local', 'missing'])])
        _, state = stage_library(library, self.db, {})
        changes, updated = stage_library(library, self.db, state, sync_date='2026-11-22')
        self.assertEqual(updated['root_id'], state['root_id'])
        self.assertEqual(self.rows('select name from container where id=?', state['root_id']),
                         [('Rekordbox Sync · 2026-11-22',)])
        self.assertEqual(changes['playlist_counts']['set'], {'transferred': 1, 'skipped': 1, 'duplicates': 0})

    def test_cloud_only_file_is_left_out_and_never_opened(self):
        library = Library({'a': Track('a', self.song('cloud.mp3'))}, [Playlist('p', 'Set', tracks=['a'])])
        with mock.patch('libsync.serato_library.cloud_only', return_value=True):
            changes, _ = stage_library(library, self.db, {})
        self.assertEqual([w['code'] for w in changes['warnings']], ['cloud_placeholder'])
        self.assertEqual(self.rows('select count(*) from asset'), [(0,)])

    def test_a_cloud_only_song_serato_has_keeps_its_place(self):
        songs = [self.song('Beyonce\u0301.mp3'), self.song('b.mp3'), self.song('new.mp3')]
        self.add_asset(1, str(self.tmp / 'Beyonc\u00e9.mp3')[1:], 'Kept')
        self.add_asset(2, str(self.tmp / 'B.mp3')[1:], 'Kept too')
        library = Library({name: Track(name, path, title='New') for name, path in zip('abc', songs)},
                          [Playlist('p', 'Set', tracks=['b', 'a', 'c', 'b'])])
        with mock.patch('libsync.serato_library.cloud_only', return_value=True), \
                mock.patch('builtins.open', side_effect=AssertionError('opened a file')):
            changes, state = stage_library(library, self.db, {}, all_tracks=False,
                                           review_audio=mock.Mock(side_effect=AssertionError('checked a song')))
        self.assertEqual(self.rows(MEMBER_NAMES, state['playlists']['p']),
                         [('B.mp3',), ('Beyonc\u00e9.mp3',), ('B.mp3',)])
        self.assertEqual(self.rows('select name from asset order by id'), [('Kept',), ('Kept too',)])
        self.assertEqual([(w['code'], w['track'], 'keeps its place' in w['message']) for w in changes['warnings']],
                         [('cloud_placeholder', 'a', True), ('cloud_placeholder', 'b', True),
                          ('cloud_placeholder', 'c', False)])
        self.assertEqual(changes['playlist_counts']['p'], {'transferred': 3, 'skipped': 1, 'duplicates': 0})

    def test_external_volume_track_is_skipped(self):
        library = Library({'a': Track('a', self.song('a.mp3'))}, [Playlist('p', 'Set', tracks=['a'])])
        with mock.patch('libsync.serato_library.outside_library_volume', return_value=True):
            changes, _ = stage_library(library, self.db, {})
        self.assertEqual([(w['code'], w['message']) for w in changes['warnings']], [('external_volume',
            "This song is on an external drive, which Cloud9Music can't sync to Serato DJ yet, so it was skipped. "
            f"Move it to this Mac, then check again: {library.tracks['a'].path}")])

    def test_reused_container_id_refuses_unrelated_crate(self):
        library = Library({'1': Track('1', self.song('song.wav'))}, [Playlist('p', 'Set', tracks=['1'])])
        _, state = stage_library(library, self.db, {})
        self.change('update container set name=? where id=?', 'Unrelated', state['playlists']['p'])
        before = self.db.read_bytes()
        with self.assertRaises(CratesChanged):
            stage_library(library, self.db, state)
        self.assertEqual(self.db.read_bytes(), before)

    def test_library_lineage_change_refuses_saved_ownership(self):
        _, state = stage_library(Library(), self.db, {})
        self.change('update serato set time_created=12345')
        before = self.db.read_bytes()
        with self.assertRaises(CratesChanged):
            stage_library(Library(), self.db, state)
        self.assertEqual(self.db.read_bytes(), before)

    def test_newer_schema_changes_nothing(self):
        self.change('pragma user_version=999')
        before = self.db.read_bytes()
        with self.assertRaises(SyncError) as caught:
            stage_library(Library(), self.db, {})
        self.assertEqual(str(caught.exception), "This version of Serato DJ stores its library in a way "
                                                "Cloud9Music doesn't know yet, so nothing was changed.")
        self.assertEqual(self.db.read_bytes(), before)

    def test_without_all_tracks_no_such_crate_is_made(self):
        library = Library({'1': Track('1', self.song('a.wav'))}, [Playlist('p', 'Set', tracks=['1'])])
        changes, state = stage_library(library, self.db, {}, all_tracks=False, root_label='Cloud9Music')
        self.assertEqual(changes['crates_added'], 2)
        self.assertEqual(list(state['playlists']), ['p'])
        self.assertNotIn('__all_tracks__', changes['playlist_counts'])
        self.assertEqual(self.rows("select count(*) from container where name='All Tracks'"), [(0,)])

    def test_a_crate_added_later_leaves_earlier_ones(self):
        first = Library({'1': Track('1', self.song('a.wav'))}, [Playlist('one', 'One', tracks=['1'])])
        second = Library({'2': Track('2', self.song('b.wav'))}, [Playlist('two', 'Two', tracks=['2'])])
        _, state = stage_library(first, self.db, {}, all_tracks=False, root_label='Cloud9Music')
        _, state = stage_library(second, self.db, state, all_tracks=False, root_label='Cloud9Music')
        self.assertEqual(self.rows('select name from container where parent_id=? order by name', state['root_id']),
                         [('One',), ('Two',)])
        self.assertEqual(self.rows(MEMBER_NAMES, state['playlists']['one']), [('a.wav',)])
        self.assertEqual(self.rows(MEMBER_NAMES, state['playlists']['two']), [('b.wav',)])

    def test_leaving_all_tracks_off_later_does_not_report_it_as_removed(self):
        library = Library({'1': Track('1', self.song('a.wav'))}, [Playlist('p', 'Set', tracks=['1'])])
        _, state = stage_library(library, self.db, {})
        changes, _ = stage_library(library, self.db, state, all_tracks=False)
        self.assertEqual(changes['warnings'], [])
        self.assertEqual(self.rows("select count(*) from container where name='All Tracks'"), [(1,)])

    def test_decomposed_accent_matches_the_existing_entry(self):
        on_disk = self.song('Beyonce\u0301.wav')
        stored = str(self.tmp / 'Beyonc\u00e9.wav').lstrip('/')
        self.add_asset(1, stored)
        library = Library({'a': Track('a', on_disk, title='One')}, [Playlist('p', 'Set', tracks=['a'])])
        changes, _ = stage_library(library, self.db, {})
        self.assertEqual((changes['tracks_added'], changes['tracks_updated']), (0, 1))
        self.assertEqual(self.rows('select portable_id from asset'), [(stored,)])

    def test_two_entries_sharing_an_accent_form_are_matched_by_exact_path_only(self):
        on_disk = self.song('\u00e9\u00e9.wav')
        folder = str(self.tmp).lstrip('/')
        composed, decomposed = f'{folder}/\u00e9\u00e9.wav', f'{folder}/e\u0301e\u0301.wav'
        mixed = f'{folder}/\u00e9e\u0301.wav'
        self.add_asset(1, composed)
        self.add_asset(2, decomposed)
        library = Library({'a': Track('a', on_disk, title='One')}, [Playlist('p', 'Set', tracks=['a'])])
        changes, _ = stage_library(library, self.db, {})
        self.assertEqual((changes['tracks_added'], changes['tracks_updated']), (0, 1))
        self.assertEqual(self.rows('select name from asset order by id'), [('One',), ('',)])
        library = Library({'b': Track('b', str(self.tmp / '\u00e9e\u0301.wav'), title='Two')},
                          [Playlist('q', 'Other', tracks=['b'])])
        changes, _ = stage_library(library, self.db, {})
        self.assertEqual(changes['tracks_added'], 1)
        self.assertIn((mixed,), self.rows('select portable_id from asset'))

    def test_the_same_song_in_two_playlists_is_one_serato_entry(self):
        song = self.song('Beyonce\u0301.wav')
        library = Library({'a': Track('a', song, title='First'),
                           'b': Track('b', str(self.tmp / 'Beyonc\u00e9.wav'), title='Second')},
                          [Playlist('p', 'Set', tracks=['a']), Playlist('q', 'Other', tracks=['b'])])
        changes, state = stage_library(library, self.db, {})
        self.assertEqual(self.rows('select name from asset'), [('First',)])
        self.assertEqual(changes['tracks_added'], 1)
        self.assertIn('duplicate_source', [w['code'] for w in changes['warnings']])
        members = 'select space_asset_id from container_asset where container_id=?'
        self.assertEqual(self.rows(members, state['playlists']['p']), self.rows(members, state['playlists']['q']))

    def stage_two(self, first, second):
        library = Library({'a': Track('a', first, title='First'), 'b': Track('b', second, title='Second')},
                          [Playlist('p', 'Set', tracks=['a']), Playlist('q', 'Other', tracks=['b'])])
        return stage_library(library, self.db, {})

    def test_a_path_differing_only_in_case_reuses_the_entry_for_the_same_file(self):
        song = self.song('song.mp3')
        stored = str(self.tmp / 'Song.mp3').lstrip('/')
        self.add_asset(1, stored)
        library = Library({'a': Track('a', song, title='One')}, [Playlist('p', 'Set', tracks=['a'])])
        changes, state = stage_library(library, self.db, {})
        self.assertEqual((changes['tracks_added'], changes['tracks_updated']), (0, 1))
        self.assertEqual(self.rows('select portable_id,file_name from asset'), [(stored, 'Song.mp3')])
        self.assertEqual(self.rows(MEMBER_NAMES, state['playlists']['p']), [('Song.mp3',)])

    def test_a_path_differing_only_in_case_from_another_file_is_skipped(self):
        stored = str(self.tmp / 'Song.mp3').lstrip('/')
        self.add_asset(1, stored, 'Kept')
        library = Library({'a': Track('a', self.song('song.mp3'), title='One'),
                           'b': Track('b', self.song('other.mp3'), title='Two')},
                          [Playlist('p', 'Set', tracks=['a', 'b'])])
        with mock.patch('os.path.samefile', return_value=False):
            changes, _ = stage_library(library, self.db, {})
        self.assertEqual([(w['code'], w['track'], w['message']) for w in changes['warnings']], [
            ('case_collision', 'a', 'Another song has a path that differs only in upper and lower case, and the two '
             f"could not be confirmed as the same file, so this song was skipped: {library.tracks['a'].path}")])
        self.assertEqual(self.rows('select portable_id,name from asset where id=1'), [(stored, 'Kept')])
        self.assertEqual(changes['tracks_added'], 1)
        self.assertEqual(changes['playlist_counts']['p'], {'transferred': 1, 'skipped': 1, 'duplicates': 0})

    def test_a_path_differing_in_case_and_accent_form_reuses_the_entry_for_the_same_file(self):
        song = self.song('E\u0301te\u0301.mp3')
        stored = str(self.tmp / '\u00e9t\u00e9.mp3').lstrip('/')
        self.add_asset(1, stored)
        library = Library({'a': Track('a', song, title='One')}, [Playlist('p', 'Set', tracks=['a'])])
        changes, state = stage_library(library, self.db, {})
        self.assertEqual((changes['tracks_added'], changes['tracks_updated']), (0, 1))
        self.assertEqual(changes['warnings'], [])
        self.assertEqual(self.rows('select portable_id from asset'), [(stored,)])
        self.assertEqual(len(self.rows(MEMBER_NAMES, state['playlists']['p'])), 1)

    def test_a_path_differing_in_case_and_accent_form_from_another_file_is_added(self):
        stored = str(self.tmp / 'caf\u00e9.mp3').lstrip('/')
        self.add_asset(1, stored, 'Kept')
        song = self.song('Cafe\u0301.mp3')
        library = Library({'a': Track('a', song, title='One')}, [Playlist('p', 'Set', tracks=['a'])])
        with mock.patch('os.path.samefile', return_value=False):
            changes, _ = stage_library(library, self.db, {})
        self.assertEqual((changes['tracks_added'], changes['tracks_updated']), (1, 0))
        self.assertEqual(changes['warnings'], [])
        self.assertEqual(self.rows('select portable_id,name from asset order by id'),
                         [(stored, 'Kept'), (song.lstrip('/'), 'One')])

    def test_a_text_year_of_zero_never_overwrites_a_stored_year(self):
        song = self.song('x.wav')
        self.add_asset(1, song.lstrip('/'))
        self.change("update asset set year='1999'")
        self.stage([Track('a', song, title='One', year='0')])
        self.assertEqual(self.rows('select year,name from asset'), [('1999', 'One')])

    def test_a_name_that_is_a_zero_updates_an_existing_entry(self):
        song = self.song('x.wav')
        self.add_asset(1, song.lstrip('/'), 'Old')
        self.change("update asset set artist='Old',album='Old',year='1999',key='8A'")
        self.stage([Track('a', song, title='0', artist='0', album='0', year='0', key='0')])
        self.assertEqual(self.rows('select name,artist,album,year,key from asset'), [('0', '0', '0', '1999', '8A')])

    def test_two_source_songs_differing_only_in_case_are_one_entry(self):
        changes, state = self.stage_two(self.song('song.mp3'), str(self.tmp / 'SONG.mp3'))
        self.assertEqual(self.rows('select name,file_name from asset'), [('First', 'song.mp3')])
        self.assertIn('duplicate_source', [w['code'] for w in changes['warnings']])
        members = 'select space_asset_id from container_asset where container_id=?'
        self.assertEqual(self.rows(members, state['playlists']['p']), self.rows(members, state['playlists']['q']))

    def test_two_different_source_songs_differing_only_in_case_keep_the_first(self):
        first = self.song('song.mp3')
        with mock.patch('os.path.samefile', return_value=False):
            changes, _ = self.stage_two(first, str(self.tmp / 'SONG.mp3'))
        self.assertEqual(self.rows('select name from asset'), [('First',)])
        self.assertEqual([(w['code'], w['track']) for w in changes['warnings']], [('case_collision', 'b')])

    def test_empty_source_values_never_overwrite_an_existing_entry(self):
        song = self.song('x.wav')
        self.add_asset(1, song.lstrip('/'))
        kept = {'comments': 'Opener', 'genre': 'House', 'key': '8A', 'bpm': 124.0, 'length_sec': 200,
                'length_ms': 200000, 'rating': 0.8, 'dj_play_count': 7, 'album': 'LP', 'label': 'Label',
                'composer': 'Composer', 'remixer': 'Remixer', 'year': '1999'}
        self.change(f"update asset set {','.join(k + '=?' for k in kept)}", *kept.values())
        library = Library({'a': Track('a', song, title='New title', artist='New artist')},
                          [Playlist('p', 'Set', tracks=['a'])])
        changes, _ = stage_library(library, self.db, {})
        self.assertEqual(changes['tracks_updated'], 1)
        self.assertEqual(self.rows(f"select {','.join(kept)},name,artist from asset"),
                         [(*kept.values(), 'New title', 'New artist')])
        library.tracks['a'].genre, library.tracks['a'].rating = 'Disco', 1
        stage_library(library, self.db, {})
        self.assertEqual(self.rows('select genre,rating,comments from asset'), [('Disco', 1, 'Opener')])

    def test_the_cloud_warning_does_not_name_a_cloud_service(self):
        library = Library({'a': Track('a', self.song('cloud.mp3'))}, [Playlist('p', 'Set', tracks=['a'])])
        with mock.patch('libsync.serato_library.cloud_only', return_value=True):
            changes, _ = stage_library(library, self.db, {})
        message = changes['warnings'][0]['message']
        self.assertIn('In the cloud, not on this Mac', message)
        self.assertNotIn('Dropbox', message)

    def linked_entries(self):
        """One song that Serato DJ holds twice: under its real folder and under a link to it."""
        (self.tmp / 'real').mkdir()
        (self.tmp / 'link').symlink_to(self.tmp / 'real')
        self.song('real/a.wav')
        return {name: str(self.tmp / name / 'a.wav') for name in ('real', 'link')}

    def test_two_entries_for_one_file_use_the_exact_path_first(self):
        paths = self.linked_entries()
        for order in (('real', 'link'), ('link', 'real')):
            for table in ('container_asset', 'space_asset', 'asset'):
                self.change(f'delete from {table}')
            for ident, name in enumerate(order, 1):
                self.add_asset(ident, paths[name][1:])
            for name in order:
                with self.subTest(order=order, name=name):
                    library = Library({'t': Track('t', paths[name], title='New')}, [Playlist('p', 'Set', tracks=['t'])])
                    changes, state = stage_library(library, self.db, {})
                    self.assertEqual(changes['tracks_added'], 0)
                    self.assertEqual(self.rows('select a.portable_id from container_asset ca join space_asset sa on '
                                               'sa.id=ca.space_asset_id join asset a on a.id=sa.asset_id where '
                                               'ca.container_id=?', state['playlists']['p']), [(paths[name][1:],)])

    def test_two_links_to_one_file_always_give_the_same_entry(self):
        paths = self.linked_entries()
        (self.tmp / 'other').symlink_to(self.tmp / 'real')
        self.add_asset(7, paths['link'][1:])
        self.add_asset(3, str(self.tmp / 'other' / 'a.wav')[1:])
        for _ in range(2):
            library = Library({'t': Track('t', paths['real'], title='New')}, [Playlist('p', 'Set', tracks=['t'])])
            _, state = stage_library(library, self.db, {})
            self.assertEqual(self.rows('select sa.asset_id from container_asset ca join space_asset sa on '
                                       'sa.id=ca.space_asset_id where ca.container_id=?', state['playlists']['p']),
                             [(3,)])
        self.assertEqual(self.rows('select id from asset order by id'), [(3,), (7,)])

    def test_two_entries_for_one_file_never_stop_another_song(self):
        for ident, path in enumerate(self.linked_entries().values(), 1):
            self.add_asset(ident, path[1:])
        _, changes, _ = self.stage([Track('1', str(self.tmp / 'x.wav'))])
        self.assertEqual(changes['tracks_added'], 1)

    def test_without_all_tracks_no_playlist_is_reported_as_removed(self):
        one = Library({'1': Track('1', self.song('a.wav'))}, [Playlist('one', 'One', tracks=['1'])])
        two = Library({'2': Track('2', self.song('b.wav'))}, [Playlist('two', 'Two', tracks=['2'])])
        _, state = stage_library(one, self.db, {}, all_tracks=False)
        changes, state = stage_library(two, self.db, state, all_tracks=False)
        self.assertEqual(changes['warnings'], [])
        changes, _ = stage_library(Library(), self.db, state)
        self.assertEqual({w['code'] for w in changes['warnings']}, {'removed_playlist'})

    def test_new_asset_gets_color_grouping_numbers_and_time_added(self):
        self.stage([Track('1', str(self.tmp / 'x.wav'), title='One', color_rgb='FF007F', grouping='Warmup',
                          track_number='3', disc_number='1', source_added='2024-05-06')])
        self.assertEqual(self.rows('select color,grouping,track_number,part_of_set,time_added from asset'),
                         [(0xFF007F, 'Warmup', '3', '1', 1714953600)])

    def test_empty_source_fields_keep_destination_values_and_time_added(self):
        track = Track('1', str(self.tmp / 'x.wav'), title='One')
        _, _, state = self.stage([track])
        self.change("update asset set grouping='Peak',color=255,track_number='7',time_added=1000")
        track.source_added = '2024-05-06'
        self.stage([track], state)
        self.assertEqual(self.rows('select color,grouping,track_number,time_added from asset'),
                         [(255, 'Peak', '7', 1000)])

    def test_stage_records_my_tag_last_played_and_gain_losses(self):
        a = Track('1', str(self.tmp / 'a.wav'), title='A', my_tags=[['Mood', 'Dark']], last_played='2024-05-06')
        b = Track('2', str(self.tmp / 'b.wav'), title='B')
        library, _, _ = self.stage([a, b])
        self.assertEqual({(loss['field'], loss['reason'], loss['track']) for loss in library.losses}, {
            ('my_tags', 'Serato DJ has no My Tag field', '1'),
            ('last_played', 'Serato DJ sets last played from its own history', '1'),
            ('gain', 'Cloud9Music does not carry gain', '1'),
            ('gain', 'Cloud9Music does not carry gain', '2')})

    def test_stage_without_optional_asset_columns(self):
        for column in ('color', 'grouping', 'track_number', 'part_of_set', 'time_added'):
            self.change(f'alter table asset drop column {column}')
        track = Track('1', str(self.tmp / 'x.wav'), title='One', color_rgb='FF007F', grouping='W',
                      track_number='3', source_added='2024-05-06')
        _, changes, state = self.stage([track])
        self.assertEqual(changes['tracks_added'], 1)
        _, changes, _ = self.stage([track], state)
        self.assertEqual(changes['tracks_updated'], 0)

    def test_restaging_with_optional_columns_changes_nothing(self):
        track = Track('1', str(self.tmp / 'x.wav'), title='One', color_rgb='FF007F', track_number='3',
                      disc_number='2', grouping='Warmup')
        _, _, state = self.stage([track])
        _, second, _ = self.stage([track], state)
        self.assertEqual((second['tracks_added'], second['tracks_updated']), (0, 0))

    def test_restaging_with_integer_stored_numbers_and_null_optionals_updates_nothing(self):
        for column in ('track_number', 'part_of_set'):
            self.change(f'alter table asset drop column {column}')
            self.change(f'alter table asset add column {column}')
        a = Track('1', str(self.tmp / 'a.wav'), title='A', track_number='3', disc_number='2')
        b = Track('2', str(self.tmp / 'b.wav'), title='B')
        _, _, state = self.stage([a, b])
        self.change("update asset set track_number=3,part_of_set=2 where name='A'")
        self.assertEqual(self.rows("select typeof(track_number),typeof(part_of_set) from asset where name='A'"),
                         [('integer', 'integer')])
        self.assertEqual(self.rows("select track_number,part_of_set from asset where name='B'"), [(None, None)])
        _, changes, _ = self.stage([a, b], state)
        self.assertEqual(changes['tracks_updated'], 0)

    def test_label_only_color_is_staged_as_its_rgb(self):
        self.stage([Track('1', str(self.tmp / 'x.wav'), title='One', color='Green')])
        self.assertEqual(self.rows('select color from asset'), [(0x00FF00,)])

    def test_stored_numbers_with_the_same_leading_integer_are_kept(self):
        track = Track('1', str(self.tmp / 'x.wav'), title='One', track_number='3', disc_number='3')
        _, _, state = self.stage([track])
        for stored in ('3/12', '03'):
            with self.subTest(stored=stored):
                self.change('update asset set track_number=?, part_of_set=?', stored, stored)
                _, changes, state = self.stage([track], state)
                self.assertEqual(changes['tracks_updated'], 0)
                self.assertEqual(self.rows('select track_number,part_of_set from asset'), [(stored, stored)])

    def test_stored_track_number_with_a_different_leading_integer_is_replaced(self):
        track = Track('1', str(self.tmp / 'x.wav'), title='One', track_number='3', disc_number='2')
        _, _, state = self.stage([track])
        self.change("update asset set track_number='4', part_of_set='2/2'")
        _, changes, _ = self.stage([track], state)
        self.assertEqual(changes['tracks_updated'], 1)
        self.assertEqual(self.rows('select track_number,part_of_set from asset'), [('3', '2/2')])

    def test_finalize_sizes_changes_only_the_reviewed_track(self):
        self.add_asset(1, 'music/a.wav')
        self.add_asset(2, 'music/b.wav')
        finalize_sizes(self.db, {'music/a.wav': 42}, False)
        self.assertEqual(self.rows('select file_size,revision from asset where id=1'), [(42, 2)])
        self.assertEqual(self.rows('select revision from asset where id=2'), [(1,)])
        with self.assertRaisesRegex(SyncError, 'changed before finalizing'):
            finalize_sizes(self.db, {'music/A.wav': 42}, True)

    def test_default_path_is_the_serato_4_root_library(self):
        self.assertEqual(default_path(), Path.home() / 'Library/Application Support/Serato/Library/root.sqlite')


if __name__ == '__main__':
    unittest.main()
