"""Revision-tracked Serato DJ 4 root.sqlite staging, never master.sqlite edits."""
import copy
import os
import re
import sqlite3
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from string import ascii_lowercase, ascii_uppercase
from unicodedata import normalize

from .model import Playlist, canonical_date, effective_color_rgb
from .safety import CratesChanged, SyncError, available, cloud_only

SCHEMA_VERSION=202
ZERO_IS_EMPTY = ('year', 'track_number', 'part_of_set', 'key')
ASCII_FOLD = str.maketrans(ascii_uppercase, ascii_lowercase)


def default_path() -> Path:
    return Path.home() / 'Library/Application Support/Serato/Library/root.sqlite'


def validate(conn):
    if conn.execute('PRAGMA user_version').fetchone()[0]!=SCHEMA_VERSION:
        raise SyncError("This version of Serato DJ stores its library in a way Cloud9Music doesn't know yet, "
                        'so nothing was changed.')
    tables={r[0] for r in conn.execute("select name from sqlite_master where type='table'")}
    if not {'serato','master','space','container','asset','space_asset','container_asset'}<=tables:
        raise SyncError('Not a Serato DJ 4 root library')
    if 'revision' not in {r[1] for r in conn.execute('pragma table_info(serato)')}:
        raise SyncError('Select root.sqlite, not master.sqlite')
    space=conn.execute("select id from space where name='Serato Library'").fetchone()
    if not space: raise SyncError('Open Serato DJ, add one local track, then quit it to initialize its library.')
    root=conn.execute('select id from container where space_id=? and parent_id=0 and type=0',(space[0],)).fetchone()
    if not root: raise SyncError('Serato DJ library root is missing')
    return space[0],root[0]


def check_integrity(conn):
    if conn.execute('pragma quick_check').fetchone()[0]!='ok' or conn.execute('pragma foreign_key_check').fetchall():
        raise SyncError('Serato DJ database integrity check failed')


def portable(path):
    resolved = Path(path).resolve()
    return resolved.relative_to(resolved.anchor).as_posix()


def track_path(portable_id, library_path):
    stored = Path(portable_id)
    if stored.is_absolute():
        return stored
    return Path(Path(library_path).absolute().anchor) / portable_id.lstrip('/\\')


def ascii_fold(portable_id):
    return portable_id.translate(ASCII_FOLD)


def case_key(portable_id):
    return normalize('NFC', portable_id).casefold()


def same_file(first, second):
    try:
        return os.path.samefile(first, second)
    except OSError:
        return False


def outside_library_volume(path):
    return Path(path).resolve().is_relative_to('/Volumes')


def library_lineage(conn):
    return [conn.execute('select time_created from serato').fetchone()[0],
            conn.execute('select hex(uuid) from serato_db').fetchone()[0]]


def crate_identity(conn, cid):
    row = conn.execute('select name,parent_id,type,space_id,time_added,portable_id from container where id=?',
                       (cid,)).fetchone()
    if row is None:
        return None
    members = conn.execute('select a.portable_id from container_asset ca '
                           'join space_asset sa on sa.id=ca.space_asset_id join asset a on a.id=sa.asset_id '
                           'where ca.container_id=? order by ca.list_order,ca.id', (cid,)).fetchall()
    return {'row': list(row), 'members': [r[0] for r in members]}


def ownership_identity(conn, state):
    ids = {state.get('root_id'), *state.get('playlists', {}).values(),
           *state.get('archived_root_ids', []), *state.get('archived_playlist_ids', [])} - {None}
    containers = {}
    for cid in sorted(ids):
        crate = crate_identity(conn, cid)
        if crate is None: raise CratesChanged()
        containers[str(cid)] = crate
    return {'lineage': library_lineage(conn), 'containers': containers}


def unchanged_crates(conn, state):
    """The part of a saved state that Serato DJ left alone. An edited set drops out without its neighbours."""
    saved, root = state.get('identity'), state.get('root_id')
    if not saved or saved['lineage'] != library_lineage(conn):
        return {}
    crates = saved['containers']
    current = crate_identity(conn, root)
    # Songs put straight into the root crate are the DJ's, and no send touches them.
    if current is None or current['row'] != crates[str(root)]['row']:
        return {}
    same = {cid: crates[str(cid)]['row'][1] for cid in state['playlists'].values()
            if crate_identity(conn, cid) == crates[str(cid)]}
    kept = {root}
    # A set inside an edited folder stays there, so a new folder gets a new copy of it.
    while found := {cid for cid, parent in same.items() if parent in kept} - kept:
        kept |= found
    state = {'root_id': root, 'playlists': {key: cid for key, cid in state['playlists'].items() if cid in kept}}
    return {**state, 'identity': ownership_identity(conn, state)}


def complete_ownership(state):
    """Whether a state read back from disk has everything the checks here rely on."""
    try:
        crates = state['identity']['containers']
        ids = [*state['playlists'].values(), *state.get('archived_root_ids', []),
               *state.get('archived_playlist_ids', []), *([state['root_id']] if 'root_id' in state else [])]
        lineage, rows = state['identity']['lineage'], [crate['row'] for crate in crates.values()]
        return (isinstance(lineage, list) and {str(cid) for cid in ids} == crates.keys()
                and all(type(cid) is int and 0 < cid < 2 ** 63 for cid in ids)
                and all(isinstance(crate['members'], list) for crate in crates.values())
                and all(isinstance(row, list) and len(row) == 6
                        and not any(isinstance(value, (list, dict)) for value in row) for row in rows))
    except (AttributeError, KeyError, TypeError):
        return False


def validate_ownership(conn, state, *, allow_renamed=False):
    if not any(state.get(key) for key in ('root_id','playlists','archived_root_ids','archived_playlist_ids')):
        return
    saved, current = state.get('identity'), ownership_identity(conn, state)
    if allow_renamed and saved:
        # Reverse exclusion is read-only and still recognizes a renamed managed crate.
        def without_names(identity):
            return {'lineage': identity['lineage'], 'containers': {
                key: {**value, 'row': value['row'][1:]} for key, value in identity['containers'].items()
            }}
        saved, current = without_names(saved), without_names(current)
    if saved != current:
        raise CratesChanged()


def stage_library(library, root_copy, state, check_cancel=lambda: None, sync_date=None, library_path=None, *,
                  root_label="Rekordbox Sync", review_audio=None, all_tracks=True,
                  update_existing=True, append=False):
    """append=True puts new crates after the ones already in the root crate, and leaves those in their places."""
    library_path = library_path or root_copy
    requested = dict.fromkeys([*library.tracks,
                               *(tid for p in library.playlists if p.id != '__all_tracks__' for tid in p.tracks)])
    library.playlists = [p for p in library.playlists if p.id != '__all_tracks__']
    if all_tracks:
        library.playlists.append(Playlist('__all_tracks__', 'All Tracks', order=-1, tracks=list(requested)))
    state=copy.deepcopy(state);state.setdefault('playlists',{})
    changes={'tracks_added':0,'tracks_updated':0,'crates_added':0,'crates_updated':0,'memberships_changed':0,
             'warnings':[]}
    conn=sqlite3.connect(root_copy);conn.row_factory=sqlite3.Row
    conn.execute('pragma foreign_keys=on')
    try:
        space,root=validate(conn);check_integrity(conn);validate_ownership(conn,state)
        revision=conn.execute('select revision from serato').fetchone()[0]+1
        conn.execute('begin immediate')
        # Update revision before row mutations so Serato's own triggers see it.
        conn.execute('update serato set revision=?',(revision,))
        conn.execute('update master set revision=?',(revision,))
        # Serato DJ can hold one file twice, under its folder and under a link to it. The oldest entry stands for both.
        assets,exact,folded={},{},defaultdict(list)
        for row in conn.execute('select * from asset order by id'):
            check_cancel()
            asset,original_pid=dict(row),row['portable_id']
            path=track_path(original_pid, library_path) if original_pid else None
            pid=portable(path) if path else ''
            assets.setdefault(pid,asset)
            if path: exact.setdefault(str(path),asset)
            for spelling in {case_key(pid), case_key(original_pid or '')}:
                folded[spelling].append(asset)
        composed={}
        for pid,asset in assets.items():
            form=normalize('NFC',pid)
            composed[form]=None if form in composed else asset
        columns={r[1] for r in conn.execute('pragma table_info(asset)')}
        space_assets={r['asset_id']:r['id']
                      for r in conn.execute('select * from space_asset where space_id=?',(space,))}
        track_ids={};seen={};claimed={}
        for tid,tr in library.tracks.items():
            check_cancel()
            if not available(tr.path):
                changes['warnings'].append({'code':'missing_file','track':tid,
                                            'message':"Cloud9Music can't find this song on this Mac. Put the file "
                                            f'back, then check again: {tr.path or tr.title}'});continue
            in_cloud=cloud_only(Path(tr.path).stat())
            if not in_cloud and outside_library_volume(tr.path):
                changes['warnings'].append({'code':'external_volume','track':tid,'message':
                    "This song is on an external drive, which Cloud9Music can't sync to Serato DJ yet, so it was "
                    f'skipped. Move it to this Mac, then check again: {tr.path}'});continue
            pid=portable(tr.path)
            old=(exact.get(str(Path(tr.path))) or exact.get(str(track_path(pid, library_path))) or assets.get(pid)
                 or composed.get(normalize('NFC',pid)))
            # Entries differing only in accent form belong to the NFC lookup above.
            if not old and (colliding:=[asset for asset in folded.get(case_key(pid),())
                    if normalize('NFC',asset['portable_id'] or '')!=normalize('NFC',pid)]):
                old=next((asset for asset in colliding
                          if same_file(track_path(asset['portable_id'], library_path), tr.path)), None)
                # The portable_id index ignores ASCII case only.
                if not old and not in_cloud and any(
                        ascii_fold(asset['portable_id'] or '')==ascii_fold(pid) for asset in colliding):
                    changes['warnings'].append({'code':'case_collision','track':tid,'message':
                        'Another song has a path that differs only in upper and lower case, and the two could not be '
                        f'confirmed as the same file, so this song was skipped: {tr.path}'});continue
            if in_cloud:
                sid=space_assets.get(old['id']) if old else None
                if sid is not None: track_ids[tid]=sid
                place=('This song keeps its place in Serato DJ, but its details and cues were not updated. '
                       if sid is not None else '')
                changes['warnings'].append({'code':'cloud_placeholder','track':tid,'message':
                    f'In the cloud, not on this Mac. {place}Download the file to this Mac, '
                    f'then check again: {tr.path}'});continue
            sid=seen.get(pid) or (claimed.get(old['id']) if old else None)
            if sid is not None:
                track_ids[tid]=sid
                changes['warnings'].append({'code':'duplicate_source','track':tid,
                    'message':'Duplicate source path: first record supplies metadata.'});continue
            values={'portable_id':pid,'file_name':Path(tr.path).name,'file_size':Path(tr.path).stat().st_size,
                    'type':'audio','format':Path(tr.path).suffix.lstrip('.').lower(),'name':tr.title,
                    'artist':tr.artist,'album':tr.album,'genre':tr.genre,'key':tr.key,'comments':tr.comments,
                    'label':tr.label,'composer':tr.composer,'remixer':tr.remixer,'year':tr.year,
                    'bpm':tr.bpm or None,'length_sec':tr.duration or None,'length_ms':tr.duration*1000 or None,
                    'rating':tr.rating,'dj_play_count':tr.play_count}
            rgb=effective_color_rgb(tr)
            optional={'color':int(rgb,16) if rgb else None,'grouping':tr.grouping,
                      'track_number':tr.track_number,'part_of_set':tr.disc_number}
            values.update({k:v for k,v in optional.items() if k in columns and v not in (None,'')})
            for k in ('track_number','part_of_set'):
                stored,new=(old.get(k) if old else None),values.get(k)
                if stored is not None and new is not None:
                    stored_number,new_number=(re.match(r'\s*(\d+)',str(x)) for x in (stored,new))
                    if (stored_number and new_number
                            and int(stored_number.group(1))==int(new_number.group(1))):
                        values[k]=stored
            if tr.my_tags: library.note_loss('my_tags','Serato DJ has no My Tag field',tid)
            if tr.last_played: library.note_loss('last_played','Serato DJ sets last played from its own history',tid)
            library.note_loss('gain','Cloud9Music does not carry gain',tid)
            database_locked = bool(old and old.get('is_beatgrid_locked'))
            kept_bpm = (review_audio(tr, old['portable_id'] if old else pid, database_locked)
                        if review_audio else None)
            if kept_bpm is None and database_locked: kept_bpm = 0
            bpm_missing = False
            if kept_bpm is not None:
                # A locked grid keeps the BPM Serato DJ shows for it.
                serato_bpm = old.get('bpm') if old else None
                values['bpm'] = serato_bpm or kept_bpm or values['bpm']
                bpm_missing = not serato_bpm
            if old:
                if not update_existing:
                    values = {'bpm': values['bpm']} if bpm_missing else {}
                values={k:v for k,v in values.items() if v not in (None,'',0) and not (v=='0' and k in ZERO_IS_EMPTY)}
                if update_existing: values.update(portable_id=old['portable_id'],file_name=old['file_name'])
                aid=old['id']
                differs=any((str(old.get(k))!=str(v)
                             if k in ('track_number','part_of_set') and old.get(k) is not None else old.get(k)!=v)
                            for k,v in values.items())
                if differs:
                    conn.execute('update asset set '+','.join(k+'=?' for k in values)+',revision=? where id=?',
                                 (*values.values(),revision,aid))
                    changes['tracks_updated']+=1
            else:
                values['name']=values['name'] or Path(tr.path).stem
                if 'time_added' in columns and canonical_date(tr.source_added):
                    added=datetime.strptime(tr.source_added,'%Y-%m-%d').replace(tzinfo=timezone.utc)
                    values['time_added']=int(added.timestamp())
                keys=list(values)+['revision']
                marks=','.join('?' for _ in keys)
                aid=conn.execute('insert into asset('+','.join(keys)+') values('+marks+')',
                                 (*values.values(),revision)).lastrowid
                assets[pid]={'id':aid,**values};changes['tracks_added']+=1
                composed.setdefault(normalize('NFC',pid),assets[pid])
                folded[case_key(pid)].append(assets[pid])
            sid=space_assets.get(aid)
            if sid is None:
                sid=conn.execute('insert into space_asset(asset_id,space_id) values(?,?)',(aid,space)).lastrowid
                space_assets[aid]=sid
            track_ids[tid]=sid;seen[pid]=sid;claimed[aid]=sid

        def container(source_id,name,parent,order):
            cid=state.get('root_id') if source_id=='__root__' else state['playlists'].get(source_id)
            existing=conn.execute('select * from container where id=?',(cid,)).fetchone() if cid else None
            if cid and existing is None: cid=None
            if existing and existing['space_id']!=space:
                raise CratesChanged()
            named='from container where parent_id=? and name=? collate nocase and type=1 and id<>?'
            base,copy_number=name,2
            while conn.execute('select 1 '+named,(parent,name,cid or -1)).fetchone():
                name=f'{base} ({copy_number})';copy_number+=1
            if append and parent==state.get('root_id'):
                order=(existing['list_order'] if cid and existing['parent_id']==parent else conn.execute(
                    'select coalesce(max(list_order),0)+1 from container where parent_id=?',(parent,)).fetchone()[0])
            if cid:
                if (existing['name'],existing['parent_id'],existing['list_order'])!=(name,parent,order):
                    conn.execute('update container set name=?,parent_id=?,list_order=?,revision=? where id=?',
                                 (name,parent,order,revision,cid));changes['crates_updated']+=1
            else:
                cid=conn.execute('insert into container(revision,parent_id,name,type,list_order,space_id) '
                                 'values(?,?,?,1,?,?)',(revision,parent,name,order,space)).lastrowid
                changes['crates_added']+=1
            if source_id=='__root__': state['root_id']=cid
            else: state['playlists'][source_id]=cid
            return cid

        existing_root=conn.execute('select list_order from container where id=?',(state.get('root_id',-1),)).fetchone()
        order=existing_root[0] if existing_root else (conn.execute(
            'select coalesce(max(list_order),0)+1 from container where parent_id=?',(root,)).fetchone()[0])
        root_name = f'{root_label} · {sync_date}' if sync_date else root_label
        occupied = {name.casefold() for (name,) in conn.execute(
            'select name from container where parent_id=? and id<>?', (root, state.get('root_id') or -1))}
        default_name, copy_number = root_name, 2
        while root_name.casefold() in occupied:
            root_name = f'{default_name} ({copy_number})'
            copy_number += 1
        managed_root=container('__root__',root_name,root,order)
        playlist_counts = {}
        by_id={p.id:p for p in library.playlists}; done={};visiting=set()
        def sync_playlist(pl):
            check_cancel()
            if pl.id in done:return done[pl.id]
            if pl.id in visiting:raise SyncError('Source playlist hierarchy contains a cycle')
            visiting.add(pl.id)
            parent=sync_playlist(by_id[pl.parent]) if pl.parent in by_id else managed_root
            expected=[track_ids[t] for t in pl.tracks if t in track_ids]
            cid=state['playlists'].get(pl.id)
            if pl.tracks and not expected and conn.execute(
                    'select 1 from container where id=? and space_id=?',(cid,space)).fetchone():
                changes['warnings'].append({'code':'kept_crate','track':None,'message':
                    f'None of the songs in “{pl.name}” can be synced now, so its crate in Serato DJ stays as it '
                    'is. See the warning for each song, then check again.'})
                playlist_counts[pl.id]={'transferred':0,'skipped':len(pl.tracks),'duplicates':0}
                done[pl.id]=cid;visiting.remove(pl.id);return cid
            cid=container(pl.id,pl.name,parent,pl.order)
            before = len(expected)
            if pl.id == '__all_tracks__':
                expected = list(dict.fromkeys(expected))
            playlist_counts[pl.id] = {'transferred': len(expected),
                                     'skipped': sum(t not in track_ids for t in pl.tracks),
                                     'duplicates': before - len(expected)}
            actual_name = conn.execute('select name from container where id=?', (cid,)).fetchone()[0]
            if actual_name != pl.name:
                playlist_counts[pl.id]['name'] = actual_name
            current=[r[0] for r in conn.execute(
                'select space_asset_id from container_asset where container_id=? order by list_order,id',(cid,))]
            if current!=expected:
                conn.execute('delete from container_asset where container_id=?',(cid,))
                conn.executemany('insert into container_asset(revision,container_id,space_asset_id,list_order) '
                                 'values(?,?,?,?)',[(revision,cid,sid,i+1) for i,sid in enumerate(expected)])
                changes['memberships_changed']+=1
            done[pl.id]=cid;visiting.remove(pl.id);return cid
        for pl in sorted(library.playlists,key=lambda p:(p.order,p.id)):sync_playlist(pl)
        in_source=by_id.keys() | {row['id'] for row in library.choices} | {'__all_tracks__'}
        for removed in set(state['playlists'])-in_source if all_tracks else ():
            changes['warnings'].append({'code':'removed_playlist','message':
                f'Previously synced playlist {removed} no longer exists; its Serato DJ crate is retained.'})
        changed=any(changes[k] for k in changes if k!='warnings')
        if changed:
            conn.execute('update space set revision=? where id=?',(revision,space))
            check_integrity(conn);conn.commit()
        else:conn.rollback()
        changes['playlist_counts'] = playlist_counts
        changes['destination_folder'] = conn.execute('select name from container where id=?',
                                                     (managed_root,)).fetchone()[0]
        state['identity'] = ownership_identity(conn, state)
        conn.execute('pragma wal_checkpoint(truncate)')
        conn.execute('pragma journal_mode=delete')
        return changes,state
    except Exception:
        conn.rollback();raise
    finally:conn.close()


def finalize_sizes(database, sizes, revision_started):
    """Apply the measured file sizes to a private installation copy."""
    with sqlite3.connect(database) as conn:
        space, _ = validate(conn)
        revision = conn.execute('select revision from serato').fetchone()[0]
        if not revision_started:
            revision += 1
            conn.execute('update serato set revision=?', (revision,))
            conn.execute('update master set revision=?', (revision,))
            conn.execute('update space set revision=? where id=?', (revision, space))
        # The NOCASE index narrows the search. Also require the exact reviewed spelling.
        for pid, size in sizes.items():
            changed = conn.execute(
                'update asset set revision=?, file_size=? where portable_id=? collate nocase and portable_id=?',
                (revision, size, pid, pid))
            if changed.rowcount != 1:
                raise SyncError('Reviewed Serato track changed before finalizing beatgrids')
        check_integrity(conn)
