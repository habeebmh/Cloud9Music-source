"""Read only private snapshots; never open the user's source with SQLite."""
from pathlib import Path
import json
import os
import sqlite3
import re
import struct
import xml.etree.ElementTree as ET
from datetime import datetime
from functools import lru_cache
from dateutil.relativedelta import relativedelta
from .model import (MY_TAG_COUNT_LIMIT, MY_TAG_DEPTH_LIMIT, REKORDBOX_COLORS, Cue, Track, Playlist, Library,
                    canonical_date, grid_problem, metadata_label, selected_branches, with_song_counts)
from .safety import SyncError, available, cloud_only, snapshot, file_stamp

PALETTE = {1:0x3A59F6,5:0x6BB2F9,9:0x66DDFB,14:0x4EA192,18:0x51AE7B,22:0x6DDF46,
           26:0xB2DF4A,30:0xB6BE3D,32:0xC0B039,38:0xD16B32,42:0xD33D34,45:0xEA387B,
           49:0xCD50C9,56:0xA63DF6,60:0xA274F7,62:0x6773F6}


# What smart_fields and recorded_path read from djmdContent.
SMART_COLUMNS = {'ID', 'rb_local_deleted', 'OrgFolderPath', 'FolderPath', 'rb_LocalFolderPath', 'ArtistID', 'AlbumID',
                 'OrgArtistID', 'ComposerID', 'RemixerID', 'GenreID', 'LabelID', 'KeyID', 'Title', 'FileNameL',
                 'Commnt', 'ColorID', 'BPM', 'Rating', 'ReleaseYear', 'DJPlayCount', 'Length', 'StockDate',
                 'created_at', 'ReleaseDate'}


def cue_slot(kind):
    if 1 <= kind <= 3: return kind - 1
    if 5 <= kind <= 17: return kind - 2
    return None


def open_source_copy(path):
    with open(path, 'rb') as f: encrypted = f.read(16) != b'SQLite format 3\0'
    database = sqlite3
    if encrypted:
        from sqlcipher3 import dbapi2 as cipher
        from pyrekordbox.masterdb.database import BLOB
        from pyrekordbox.utils import deobfuscate
        database = cipher
    conn = database.connect(str(path))
    try:
        if encrypted:
            conn.execute("PRAGMA key='" + deobfuscate(BLOB).replace("'", "''") + "'")
        conn.row_factory = database.Row
        conn.execute('PRAGMA query_only=ON')
        if [row[0] for row in conn.execute('PRAGMA quick_check')] != ['ok']:
            raise SyncError('rekordbox database integrity check failed')
    except (database.DatabaseError, SyncError) as error:
        conn.close()
        raise SyncError(f'Cannot read rekordbox library: {error}') from error
    return conn


def rows(conn, table, content_ids=None):
    exists = conn.execute("select 1 from sqlite_master where type='table' and name=?", (table,)).fetchone()
    if not exists: return []
    query = 'SELECT * FROM "' + table + '"'
    if content_ids is None:
        batches = [(query, ())]
    else:
        ids = list(content_ids)
        batches = [(query + ' WHERE ContentID IN (' + ','.join('?' for _ in ids[i:i+900]) + ')',
                    ids[i:i+900]) for i in range(0, len(ids), 900)]
    return [dict(r) for sql, params in batches for r in conn.execute(sql, params)
            if not dict(r).get('rb_local_deleted')]


def playlist_rows(conn):
    playlists = rows(conn, 'djmdPlaylist')
    exported = {str(r['ID']) for r in playlists
                if re.fullmatch(r'(?:Serato Sync(?: · \d{4}-\d{2}-\d{2}(?: \d{6})?)?'
                                r'|(?:Collection Sync|Cloud9Music) · \d{4}-\d{2}-\d{2}(?: \d{6})?)(?: \(\d+\))?',
                                (r.get('Name') or '').strip(), re.IGNORECASE)}
    while descendants := {str(r['ID']) for r in playlists
                          if str(r.get('ParentID')) in exported and str(r['ID']) not in exported}:
        exported.update(descendants)
    return [r for r in playlists if str(r['ID']) not in {'100000', '200000'} | exported
            and r.get('Attribute') is not None]


def playlist_choices(playlists):
    return [{'id': str(r['ID']), 'parent': str(r.get('ParentID') or 'root'),
             'name': r.get('Name') or 'Untitled', 'folder': r['Attribute'] == 1} for r in playlists]


def playlist_catalog(snapshot_path):
    conn = open_source_copy(snapshot_path)
    try:
        if not conn.execute("select 1 from sqlite_master where type='table' and name='djmdPlaylist'").fetchone():
            raise SyncError('Unsupported rekordbox schema')
        playlists = playlist_rows(conn)
        return with_song_counts(playlist_choices(playlists), playlist_song_counts(conn, playlists))
    finally:
        conn.close()


def compile_smart(xml):
    from pyrekordbox.masterdb.smartlist import VALID_OPS

    root = ET.fromstring(xml)
    if (root.tag != 'NODE' or set(root.attrib) - {'Id', 'LogicalOperator', 'AutomaticUpdate'}
            or (root.text or '').strip()):
        raise SyncError('Unsupported intelligent playlist definition')
    logic = int(root.get('LogicalOperator', 1))
    if logic not in (1, 2): raise SyncError('Unknown intelligent playlist logic')
    conditions = []
    for node in root:
        if (node.tag != 'CONDITION' or len(node) or (node.text or '').strip() or (node.tail or '').strip()
                or set(node.attrib) - {'PropertyName', 'Operator', 'ValueLeft', 'ValueRight', 'ValueUnit'}):
            raise SyncError(f'Unsupported intelligent playlist condition: {node.tag}')
        p = node.get('PropertyName'); op = int(node.get('Operator', 0))
        if p == 'mixName' or op not in VALID_OPS.get(p, ()):
            raise SyncError(f'Unsupported smart rule: {p}/{op}')
        if 'ValueLeft' not in node.attrib or (op == 5 and 'ValueRight' not in node.attrib):
            raise SyncError(f'Missing value for smart rule: {p}/{op}')
        left, right = node.get('ValueLeft',''), node.get('ValueRight','')
        if op in (6,7):
            unit=node.get('ValueUnit')
            if unit not in ('day','month'): raise SyncError(f'Unsupported date unit: {unit}')
            left=(datetime.now()-relativedelta(**{unit+'s':int(left)})).isoformat(' ')
        conditions.append((p,op,left,right))
    if not conditions: raise SyncError('Intelligent playlist has no conditions')
    return logic, conditions


def comparable(prop, value):
    if prop == 'myTag':
        return tuple(value or ())
    if prop in ('bpm', 'counter', 'rating', 'duration', 'year'):
        return float(value or 0)
    return str(value).casefold()


@lru_cache(maxsize=1024)
def rule_test(prop, op, left, right):
    """The check one condition makes on a comparable value."""
    if prop == 'myTag':
        wanted = str(int(left) % (2**32))
        if op not in (8, 9): raise SyncError('Unsupported My Tag comparison')
        return (lambda value: wanted in value) if op == 8 else (lambda value: wanted not in value)
    left, right = comparable(prop, left), comparable(prop, right)
    if op == 1: return lambda value: value == left
    if op == 2: return lambda value: value != left
    if op in (3, 6): return lambda value: value > left
    if op in (4, 7): return lambda value: value < left
    if op == 5: return lambda value: left <= value <= right
    if op == 8: return lambda value: left in value
    if op == 9: return lambda value: left not in value
    if op == 10: return lambda value: value.startswith(left)
    return lambda value: value.endswith(left)


def matches(compiled, data):
    result = []
    for prop, op, left, right in compiled[1]:
        value = data.get(prop)
        if value is None and prop != 'myTag':
            result.append(False)
        else:
            result.append(rule_test(prop, op, left, right)(comparable(prop, value)))
    return all(result) if compiled[0] == 1 else any(result)


def smart_fields(name, my_tags):
    """How to read each property an intelligent playlist can test from a djmdContent row."""
    def artist_of_album(row):
        return name('djmdArtist', name('djmdAlbum', row.get('AlbumID'), 'AlbumArtistID'))
    return {
        'artist': lambda r: name('djmdArtist', r.get('ArtistID')),
        'album': lambda r: name('djmdAlbum', r.get('AlbumID')), 'albumArtist': artist_of_album,
        'originalArtist': lambda r: name('djmdArtist', r.get('OrgArtistID')),
        'producer': lambda r: name('djmdArtist', r.get('ComposerID')),
        'remixedBy': lambda r: name('djmdArtist', r.get('RemixerID')),
        'genre': lambda r: name('djmdGenre', r.get('GenreID')), 'label': lambda r: name('djmdLabel', r.get('LabelID')),
        'key': lambda r: name('djmdKey', r.get('KeyID'), 'ScaleName'),
        'name': lambda r: r.get('Title') or Path(recorded_path(r)).stem, 'fileName': lambda r: r.get('FileNameL'),
        'comments': lambda r: r.get('Commnt') or '', 'grouping': lambda r: r.get('ColorID'),
        'bpm': lambda r: r.get('BPM'), 'rating': lambda r: r.get('Rating'), 'year': lambda r: r.get('ReleaseYear'),
        'counter': lambda r: r.get('DJPlayCount') or 0, 'duration': lambda r: r.get('Length') or 0,
        'stockDate': lambda r: r.get('StockDate'), 'dateCreated': lambda r: r.get('created_at'),
        'dateReleased': lambda r: r.get('ReleaseDate'), 'myTag': lambda r: my_tags.get(str(r['ID']), [])}


def recorded_path(row):
    return next((row.get(k) for k in ('OrgFolderPath', 'FolderPath', 'rb_LocalFolderPath') if row.get(k)), '')


def lookup_names(conn):
    lookups = {table: {str(r['ID']): r for r in rows(conn, table)}
               for table in ('djmdArtist', 'djmdAlbum', 'djmdGenre', 'djmdKey', 'djmdLabel')}

    def name(table, key, field='Name'):
        return lookups[table].get(str(key), {}).get(field, '') or ''
    return lookups, name


def song_tags(conn):
    tags = {}
    for r in rows(conn, 'djmdSongMyTag'):
        tags.setdefault(str(r['ContentID']), []).append(str(r['MyTagID']))
    return tags


def playlist_song_counts(conn, playlists):
    """How many songs a sync would find in each playlist, by id. None when an intelligent one can't be worked out."""
    counts = {}
    columns = {table: {row[1] for row in conn.execute(f'PRAGMA table_info("{table}")')}
               for table in ('djmdContent', 'djmdSongPlaylist')}
    if all(columns.values()):
        kept = {table: 'not coalesce(rb_local_deleted, 0)' if 'rb_local_deleted' in names else '1'
                for table, names in columns.items()}
        for ident, songs in conn.execute(f'''select PlaylistID, count(*) from djmdSongPlaylist
                where {kept["djmdSongPlaylist"]} and ContentID in (select ID from djmdContent
                where {kept["djmdContent"]}) group by PlaylistID'''):
            counts[str(ident)] = songs
    return {**counts, **smart_song_counts(conn, [r for r in playlists if r['Attribute'] == 4], columns['djmdContent'])}


def smart_song_counts(conn, playlists, columns):
    counts, queries = {}, {}
    for r in playlists:
        try:
            queries[str(r['ID'])] = compile_smart(r.get('SmartList') or '')
        except Exception:
            counts[str(r['ID'])] = None
    if not queries or not columns:
        return {**counts, **dict.fromkeys(queries, 0)}
    fields = smart_fields(lookup_names(conn)[1], song_tags(conn))
    wanted = sorted(SMART_COLUMNS & columns)
    songs = [r for r in map(dict, conn.execute(f'select {",".join(wanted)} from djmdContent'))
             if not r.get('rb_local_deleted') and recorded_path(r)]
    # Many songs share a value, so each rule is tested once for each value and not once for each song.
    values = {}

    def grouped(prop):
        if prop not in values:
            read, held = fields.get(prop, lambda r: None), {}
            for index, r in enumerate(songs):
                value = read(r)
                if value is not None:
                    held.setdefault(comparable(prop, value), []).append(index)
            values[prop] = held
        return values[prop]

    def found(prop, *rule):
        held = grouped(prop)
        test = rule_test(prop, *rule) if held else None
        return {index for value, indexes in held.items() if test(value) for index in indexes}

    for ident, (logic, conditions) in queries.items():
        try:
            hits = [found(*condition) for condition in conditions]
            counts[ident] = len(set.intersection(*hits) if logic == 1 else set.union(*hits))
        except Exception:
            counts[ident] = None
    return counts


def dropbox_roots():
    home = Path.home()
    cloud = home / 'Library/CloudStorage'
    # Dropbox records the active account roots here. A stale File Provider mirror may
    # still exist under CloudStorage and block even metadata lookups.
    try:
        accounts = json.loads((home / '.dropbox/info.json').read_text(encoding='utf-8'))
        configured = [Path(account['path']) for account in accounts.values()
                      if isinstance(account, dict) and account.get('path')]
        active = tuple(dict.fromkeys(p.resolve() for p in configured if p.is_absolute() and p.is_dir()))
        if active:
            return active
    except (OSError, ValueError, TypeError, AttributeError):
        pass
    return tuple(dict.fromkeys(p.resolve() for p in
                               (home / 'Dropbox', cloud / 'Dropbox', *sorted(cloud.glob('Dropbox-*')))
                               if p.is_dir()))


def _placeholder_message(path):
    return f'In the cloud, not on this Mac. Make this file available offline, then check again: {path}'


def recorded_paths(row):
    """Where rekordbox says a song's file is, the likeliest first."""
    return [row[k] for k in ('rb_LocalFolderPath','FolderPath','OrgFolderPath') if row.get(k)]


def dropbox_places(row, roots):
    """The places in Dropbox to look when no recorded path is there, as (Dropbox folder, path inside it)."""
    places = []
    old_root = Path.home() / 'Dropbox'
    for value in recorded_paths(row):
        path = Path(value)
        if path.is_relative_to(old_root):
            places.extend((root, path.relative_to(old_root)) for root in roots if root != old_root)

    # rekordbox's Dropbox service stores paths relative to its sync folder, with a leading slash.
    if row.get('ServiceID') == 2 and row.get('FolderPath'):
        relative = Path(row['FolderPath'].lstrip('/'))
        if relative.parts and '..' not in relative.parts:
            for root in roots:
                places.extend(((root, relative), (root, Path('rekordbox') / relative)))
    return places


def rekordbox_copy(found):
    """Of equally good files in one Dropbox ({file: path inside it}), the one in rekordbox's own folder, when
    every other is that same path outside it. Otherwise None."""
    managed = [path for path, relative in found.items() if relative.parts[0] == 'rekordbox']
    plain = {relative for path, relative in found.items() if path not in managed}
    if len(managed) == 1 and plain == {found[managed[0]].relative_to('rekordbox')}:
        return managed[0]


def classify_music(row, cloud_roots=None, warn=None):
    roots = dropbox_roots() if cloud_roots is None else cloud_roots
    candidates = recorded_paths(row)
    for value in candidates:
        path = Path(value)
        if path.is_absolute() and available(path):
            try: placeholder = cloud_only(path.stat())
            except OSError: placeholder = True
            if placeholder and warn: warn('cloud_placeholder', _placeholder_message(path))
            state = 'not_downloaded' if placeholder else 'dropbox' if row.get('ServiceID') == 2 else 'local'
            return str(path.resolve()), state
    matches, placeholders = {}, []
    for root, relative in dropbox_places(row, roots):
        candidate = root / relative
        try:
            if not candidate.is_file():
                continue
            info = candidate.stat()
            if not info.st_size: continue
            resolved = candidate.resolve()
            if not resolved.is_relative_to(root): continue
            if cloud_only(info): placeholders.append(resolved)
            else: matches[resolved] = (root, relative, info.st_size)
        except (OSError, RuntimeError):
            continue
    if len(matches) > 1:
        sized = {path: found for path, found in matches.items() if found[2] == row.get('FileSize')}
        if len(sized) > 1 and len({found[0] for found in sized.values()}) == 1:
            managed = rekordbox_copy({path: found[1] for path, found in sized.items()})
            if managed: sized = {managed: sized[managed]}
        if len(sized) == 1: matches = sized
    if len(matches) == 1:
        path, (_, _, size) = next(iter(matches.items()))
        if size == row.get('FileSize'):
            return str(path), 'dropbox'
        # Tag changes can alter the recorded size. Use duration as a second check.
        if row.get('Length'):
            from mutagen import File, MutagenError
            try:
                audio = File(path)
                if audio and abs(audio.info.length - row['Length']) <= 1.25:
                    if warn: warn('cloud_size_changed',
                                  f'Exact Dropbox path and duration match; file size changed: {path}')
                    return str(path), 'dropbox'
            except (OSError, MutagenError, ValueError, AttributeError):
                pass
        if warn: warn('cloud_unverified',
                      f'Exact Dropbox path found but audio could not be verified: {path}')
    elif matches:
        if warn: warn('cloud_unverified', 'More than one Dropbox file could be this track; no file was selected.')
    if placeholders:
        if warn: warn('cloud_placeholder', _placeholder_message(placeholders[0]))
        return str(placeholders[0]), 'not_downloaded'
    state = 'unsupported_service' if row.get('ServiceID') not in (None, 0, 2) else 'missing'
    return (candidates[-1] if candidates else ''), state


def my_tag_paths(conn):
    """Resolve tag leaves through named sections. Broken links have no local equivalent."""
    entries = {str(row['ID']): row for row in rows(conn, 'djmdMyTag')}
    paths = {}
    for ident, leaf in entries.items():
        if leaf.get('Attribute') != 0:
            continue
        parts, seen = [], set()
        key = ident
        while key in entries and key not in seen and len(parts) < MY_TAG_DEPTH_LIMIT:
            row = entries[key]
            if parts and row.get('Attribute') != 1:
                break
            try:
                parts.append(metadata_label(row.get('Name')))
            except SyncError:
                break
            seen.add(key)
            key = str(row.get('ParentID'))
            if key == 'root':
                if len(parts) >= 2:
                    paths[ident] = tuple(reversed(parts))
                break
    return paths


def import_track_labels(track, color_id, colors, assignments, paths):
    if color_id and str(color_id) != '0':
        try:
            track.color = metadata_label(colors.get(str(color_id)))
            track.color_rgb = REKORDBOX_COLORS.get(track.color, '')
        except SyncError:
            pass
    unique = dict.fromkeys(paths[key] for key in assignments if key in paths)
    track.my_tags = [list(path) for path in list(unique)[:MY_TAG_COUNT_LIMIT]]


def read_beats(path):
    """The (seconds, beat in bar, BPM) entries of the first PQTZ tag in a rekordbox analysis file."""
    path=Path(path)
    if path.suffix.upper() not in ('.DAT','.EXT','.2EX'): raise SyncError('Unsupported analysis file type.')
    data=path.read_bytes()
    if len(data)<28 or data[:4]!=b'PMAI': raise SyncError('Not a rekordbox analysis file.')
    at,end=struct.unpack_from('>II',data,4)
    beats=None
    while at<end:
        if at+12>len(data): raise SyncError('The analysis file is cut off.')
        kind=data[at:at+4]; length=struct.unpack_from('>I',data,at+8)[0]
        if length<12 or not kind.isascii(): raise SyncError('The analysis file is damaged.')
        if kind==b'PQTZ':
            if at+24>len(data): raise SyncError('The beat grid is cut off.')
            marker,count=struct.unpack_from('>II',data,at+16)
            if marker!=0x80000: raise SyncError('The beat grid is damaged.')
            if at+24+count*8>len(data): raise SyncError('The beat grid is cut off.')
            if beats is None:
                beats=[(time/1000,beat,tempo/100) for beat,tempo,time
                       in struct.iter_unpack('>HHI',data[at+24:at+24+count*8])]
        elif at+length>len(data): raise SyncError('The analysis file is cut off.')
        at+=length
    if beats is None: raise SyncError('The analysis file has no beat grid.')
    return beats


def read_library(path, workdir, analysis=True, progress=lambda text: None, check_cancel=lambda: None,
                 selected=None, *, include_all_tracks=None):
    path=Path(path).expanduser().resolve(); workdir=Path(workdir); workdir.mkdir(parents=True,exist_ok=True)
    lib=Library(); progress('Reading a private rekordbox snapshot…')
    lib.source_fingerprint=snapshot(path,workdir/'rekordbox.db')
    c=open_source_copy(workdir/'rekordbox.db')
    try:
        tables={r[0] for r in c.execute("select name from sqlite_master where type='table'")}
        if not {'djmdContent','djmdPlaylist','djmdCue','djmdSongPlaylist'} <= tables:
            raise SyncError('Unsupported rekordbox schema')
        for table, required in {'djmdContent': {'ID'}, 'djmdPlaylist': {'ID', 'Attribute', 'Name', 'ParentID'},
                                'djmdCue': {'ContentID'},
                                'djmdSongPlaylist': {'PlaylistID', 'ContentID'}}.items():
            columns = {row[1] for row in c.execute(f'PRAGMA table_info("{table}")')}
            if not required <= columns:
                raise SyncError(f'Unsupported rekordbox schema: missing columns in {table}')
            if table == 'djmdContent' and not columns & {'FolderPath', 'OrgFolderPath', 'rb_LocalFolderPath'}:
                raise SyncError('Unsupported rekordbox schema: missing content location columns')
        playlists = playlist_rows(c)
        lib.choices = playlist_choices(playlists)
        included, tracks_included = selected_branches(
            lib.choices, selected, allow_empty=include_all_tracks) if selected is not None else (None, None)
        # Explicitly unchecked means playlist members only, even with every playlist selected.
        scoped = include_all_tracks is False or (selected is not None and not include_all_tracks)
        name = lookup_names(c)[1]
        mytags = song_tags(c)
        fields = smart_fields(name, mytags)
        colors = {str(r['ID']): r.get('Commnt') for r in rows(c, 'djmdColor')}
        tag_paths = my_tag_paths(c)
        smartdata={}
        roots = dropbox_roots() if not scoped else None
        content = rows(c, 'djmdContent')
        deleted = 0
        if 'rb_local_deleted' in {row[1] for row in c.execute('PRAGMA table_info("djmdContent")')}:
            deleted = c.execute('select count(*) from djmdContent where rb_local_deleted').fetchone()[0]
        source_ids = {str(r['ID']) for r in content}
        memberships={}
        for r in rows(c,'djmdSongPlaylist'):
            check_cancel()
            if str(r['ContentID']) in source_ids:
                memberships.setdefault(str(r['PlaylistID']),[]).append((r.get('TrackNo') or 0,str(r['ContentID'])))
        static_ids = None
        if scoped and tracks_included is not None and not any(
                str(r['ID']) in tracks_included and r['Attribute'] == 4 for r in playlists):
            static_ids = {tid for pid, members in memberships.items() if pid in tracks_included
                          for _, tid in members}
        content_rows = {}
        for r in content:
            check_cancel()
            ident=str(r['ID'])
            if static_ids is not None and ident not in static_ids: continue
            content_rows[ident] = r
            if not scoped:
                music, availability = classify_music(r, roots, lambda code, message: lib.warn(code, message, ident))
                if not music:
                    lib.warn('no_path','Source record has no local music path',ident)
                    continue
            else:
                music = recorded_path(r)
                availability = ''
            tr=Track(ident,music,title=r.get('Title') or Path(music).stem,
                artist=name('djmdArtist',r.get('ArtistID')),album=name('djmdAlbum',r.get('AlbumID')),
                genre=name('djmdGenre',r.get('GenreID')),key=name('djmdKey',r.get('KeyID'),'ScaleName'),
                comments=r.get('Commnt') or '',label=name('djmdLabel',r.get('LabelID')),
                composer=name('djmdArtist',r.get('ComposerID')),remixer=name('djmdArtist',r.get('RemixerID')),
                year=str(r.get('ReleaseYear') or ''),bpm=(r.get('BPM') or 0)/100,
                release_date=canonical_date(r.get('ReleaseDate')) or '',
                duration=r.get('Length') or 0,rating=min(1,max(0,(r.get('Rating') or 0)/255)),
                play_count=r.get('DJPlayCount') or 0,availability=availability)
            import_track_labels(tr, r.get('ColorID'), colors, mytags.get(ident, []), tag_paths)
            tr.track_number = str(r['TrackNo']) if isinstance(r.get('TrackNo'), int) and r['TrackNo'] > 0 else ''
            tr.disc_number = str(r['DiscNo']) if isinstance(r.get('DiscNo'), int) and r['DiscNo'] > 0 else ''
            tr.source_added = canonical_date(str(r.get('StockDate') or '')[:10]) or ''
            anlz=r.get('AnalysisDataPath')
            if anlz:
                try:
                    root=path.parent/'share'
                    relative=Path(anlz.lstrip('/'))
                    candidate=root/relative
                    if not relative.parts or '..' in relative.parts or root.is_symlink():
                        raise ValueError('Analysis must be a regular file inside the analysis folder')
                    if any((root/Path(*relative.parts[:i])).is_symlink() for i in range(1,len(relative.parts)+1)):
                        raise ValueError('Analysis aliases are not supported')
                    # Retain absent dependencies too: becoming available invalidates a review.
                    tr.analysis_path=str(candidate)
                    if analysis:
                        try:
                            lib.analysis_fingerprints[tr.analysis_path]=file_stamp(candidate)
                        except OSError as error:
                            raise SyncError('Analysis dependency is unavailable; '
                                            'its state could not be verified.') from error
                    resolved=candidate.resolve(strict=True)
                    if not resolved.is_relative_to(root) or not resolved.is_file():
                        raise ValueError('Analysis must be a regular file inside the analysis folder')
                    tr.analysis_path=str(resolved)
                except (OSError,ValueError,RuntimeError):
                    lib.warn('analysis_path','Analysis path is unavailable or outside the approved analysis folder; '
                             'existing Serato grid will be preserved.',ident)
            lib.tracks[ident]=tr
            smartdata[ident] = {**{field: read(r) for field, read in fields.items()}, 'name': tr.title}
        for r in playlists:
            check_cancel()
            ident=str(r['ID']); attr=r.get('Attribute')
            if included is not None and ident not in included: continue
            pl=Playlist(ident,r.get('Name') or 'Untitled',str(r.get('ParentID') or 'root'),r.get('Seq') or 0,
                        attr==1,attr==4)
            if tracks_included is not None and ident not in tracks_included:
                lib.playlists.append(pl)
                continue
            if attr==4:
                try:
                    query=compile_smart(r.get('SmartList') or '')
                    pl.tracks=[tid for tid,data in smartdata.items() if matches(query,data)]
                except Exception as error:
                    lib.warn('smart_unsupported', f'“{pl.name}” was skipped, because Cloud9Music can\'t work out this '
                             f'intelligent playlist ({error}). To sync its songs, make a regular playlist from them in '
                             'rekordbox. A crate made from it earlier stays as it is.')
                    continue
                lib.warn('smart_snapshot', f'“{pl.name}” becomes a regular crate, refreshed each sync.')
            else: pl.tracks=[tid for _,tid in sorted(memberships.get(ident,[]))]
            lib.playlists.append(pl)
        skipped = [warning['message'] for warning in lib.warnings if warning['code'] == 'smart_unsupported']
        if skipped and not include_all_tracks and all(pl.folder for pl in lib.playlists):
            raise SyncError(skipped[0])
        if scoped:
            track_ids = {tid for pl in lib.playlists for tid in pl.tracks}
            lib.tracks = {tid: tr for tid, tr in lib.tracks.items() if tid in track_ids}
            roots = dropbox_roots()
            for ident, tr in list(lib.tracks.items()):
                check_cancel()
                r = content_rows[ident]
                tr.path, tr.availability = classify_music(
                    r, roots, lambda code, message: lib.warn(code, message, ident))
                if not tr.path:
                    lib.warn('no_path', 'Source record has no local music path', ident)
                    del lib.tracks[ident]
                elif not r.get('Title'):
                    tr.title = Path(tr.path).stem
            for pl in lib.playlists:
                if pl.smart:
                    pl.tracks = [tid for tid in pl.tracks if tid in lib.tracks]
        for r in rows(c,'djmdCue', lib.tracks if scoped else None):
            check_cancel()
            tr=lib.tracks.get(str(r['ContentID']))
            if tr is None: continue
            k=int(r.get('Kind') or 0)
            if k==4: lib.warn('cue_kind','Unrecognized rekordbox cue kind 4',tr.id);continue
            color=PALETTE.get(r.get('ColorTableIndex'),0xFFFFFF)
            start=r.get('InMsec'); end=r.get('OutMsec')
            if start is None or start<0: continue
            tr.cues.append(Cue(int(start),int(end) if end is not None else -1,cue_slot(k),r.get('Comment') or '',
                                ((color>>16)&255,(color>>8)&255,color&255),bool(r.get('ActiveLoop'))))
    finally: c.close()
    lib.sources = {state: 0 for state in ('local', 'dropbox', 'not_downloaded', 'missing', 'unsupported_service')}
    for track in lib.tracks.values():
        if track.availability: lib.sources[track.availability] += 1
    lib.sources['deleted'] = deleted
    analysis_paths = {track.analysis_path for track in lib.tracks.values()}
    lib.analysis_fingerprints = {name: stamp for name, stamp in lib.analysis_fingerprints.items()
                                 if name in analysis_paths}
    if analysis:
        for i,tr in enumerate(lib.tracks.values()):
            check_cancel()
            if i%500==0: progress(f'Reading beat grids: {i:,} / {len(lib.tracks):,}')
            if not available(tr.path):
                if tr.availability == 'unsupported_service':
                    lib.warn('missing_file','This track is on another cloud service (for example Google Drive), '
                             f'which Cloud9Music cannot read: {tr.path}',tr.id)
                elif tr.availability != 'not_downloaded':
                    lib.warn('missing_file',"Cloud9Music can't find this song on this Mac. Put the file back, "
                             f'then check again: {tr.path}',tr.id)
                continue
            if not tr.analysis_path or not available(tr.analysis_path):
                lib.warn('missing_grid','No local analysis file; existing Serato beatgrid will be preserved.',tr.id)
                continue
            if cloud_only(os.stat(tr.analysis_path)):
                lib.warn('missing_grid','The analysis file is in the cloud, not on this Mac; '
                         'existing Serato beatgrid will be preserved.',tr.id)
                continue
            grid_present = False
            stamp=lib.analysis_fingerprints[tr.analysis_path]
            if stamp!=file_stamp(tr.analysis_path): raise SyncError('Analysis changed during scan')
            try:
                beats=read_beats(tr.analysis_path)
                grid_present = bool(beats)
                from .tags import beatgrid
                from .grid import MAX_SOURCE_BEATS
                import base64
                if len(beats) > MAX_SOURCE_BEATS:
                    raise SyncError('Source grid exceeds the 100,000 beat limit.')
                encoded=beatgrid(beats)
                if encoded: tr.grid=base64.b64encode(encoded).decode()
            except Exception as e:
                if grid_present: tr.grid_state = 'unsupported'
                lib.warn('grid_read',grid_problem(f'Grid preserved in Serato: {type(e).__name__}: {str(e)[:120]}'),tr.id)
            if stamp!=file_stamp(tr.analysis_path): raise SyncError('Analysis changed during scan')
        if any(file_stamp(name)!=stamp for name,stamp in lib.analysis_fingerprints.items()):
            raise SyncError('Analysis changed during scan')
    return lib
