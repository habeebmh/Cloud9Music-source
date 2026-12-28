Checked against the code on 2026-12-27.

# rekordbox reading

Turns rekordbox's `master.db` and its beat grid files into a `Library` for a sync.

## Why it works this way

rekordbox may be open, and its database is the DJ's only one. So the reader copies the file first and opens only the
copy, with `query_only` on. Its columns differ between versions, so the reader checks for the ones it needs.

## How it works

`libsync/safety.py, snapshot` copies the database and SQLite's side files, and fails if they change meanwhile. The rest
is in `libsync/rekordbox_library.py`:

- `open_source_copy` decrypts and opens the copy.
- `playlist_catalog` reads only the tree and song counts, for the picker.
- `read_library` reads songs, playlists, cues and grids.
- `compile_smart` and `matches` work out intelligent playlists. One with a rule they don't know is skipped with the
  warning `smart_unsupported`, and a crate made from it earlier stays. If nothing else was chosen, the review stops.
- `classify_music` finds a song's file, also in Dropbox, and spots cloud-only ones.
- `read_beats` reads the `PQTZ` grid from an analysis file.

Playlists that Cloud9Music exported earlier are left out by name, in `playlist_rows`.

## Connected to

- **Used by:** the [sync engine](sync-engine.md), for the picker, a review and M3U8 files.
- **Uses:** `beatgrid` from [Serato tags](serato-tags.md), so a grid is already in Serato's form when it leaves here.
- **Easy to confuse with:** `rekordbox.py, LiveLibrary`. It reads the same database for the other tabs, from its own
  copy, with its own intelligent playlist code (`rekordbox.py, eval_smartlist`). It finds files with
  `filefinder.py, relocate`, which opens no song and searches by name for moved ones. `classify_music` may open one to
  check its length, and never searches. Both look in the same places, `recorded_paths` and `dropbox_places`.

## If you change this

- **Affects:** every sync from rekordbox, the song counts in the tree, and M3U8 files made from rekordbox.
- **Affects:** counts and syncs apart from each other. A new rule for intelligent playlists needs `smart_fields` and any
  new column in `SMART_COLUMNS`, or the count and the sync disagree.
- **Affects:** the export folder names. If the title in `libsync/serato_export.py, make_export` or
  `libsync/xml_export.py, make_library_export` changes, `playlist_rows` must know the new one.
- **Affects:** `dropbox_roots`, `recorded_paths`, `dropbox_places` and `rekordbox_copy` are also used by `filefinder.py`,
  for the other tabs, and `dropbox_roots` by `rbsend.py`.
- **Does not affect otherwise:** Playlists and Analyze & Prep, which use `rekordbox.py`, or the send in `rbsend.py`.

## Where it is used

| Place | What it does |
|---|---|
| Sync tab | reads through the engine |
| rekordbox | nothing: its files are only copied |

## See

- Source: [libsync/rekordbox_library.py](../../../../libsync/rekordbox_library.py)
- Tests: [tests/test_libsync_rekordbox.py](../../../../tests/test_libsync_rekordbox.py)
