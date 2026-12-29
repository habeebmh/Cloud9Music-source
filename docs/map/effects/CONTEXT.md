# If you change this, look here

First the rules, then four common changes. Each names what moves, what doesn't, and the tests to run.

## Rules every library change keeps

They hold for `libsync/`, so for the Sync tab and for "Send to Serato" with Serato DJ 4. The last column names older
code that doesn't keep the rule.

| Rule | Held by | Pinned by | Not kept by |
|---|---|---|---|
| Music files are never copied, moved, renamed or added. A tag write makes a temporary copy beside the song and removes it. | `libsync/tags.py, write_tags` | `tests/test_libsync_recovery.py, test_no_music_file_is_copied_moved_or_added`, `tests/test_libsync_export.py, test_every_output_points_at_the_original_file` | |
| Cloud-only files are skipped and never downloaded. | `libsync/safety.py, cloud_only`, asked before a file is opened, as in `libsync/tags.py, write_tags` and `libsync/serato_library.py, stage_library`. The other tabs ask `filefinder.py, usable`, and the functions that open a song call `filefinder.py, must_be_here` first | `tests/test_songs_not_here.py, NeverOpened`, `tests/test_libsync_playlist_files.py, test_cloud_only_files_are_never_opened`, `tests/test_libsync_serato.py, test_cloud_only_file_is_left_out_and_never_opened`, `tests/test_libsync_tags.py, test_a_song_that_went_to_the_cloud_is_never_opened` | |
| rekordbox's database is never written. Only a copy is opened. | `libsync/safety.py, snapshot`, `libsync/rekordbox_library.py, open_source_copy` | `tests/test_libsync_rekordbox.py, test_a_snapshot_includes_the_committed_wal_without_touching_the_source` | `rbsend.py, send`, for Analyze & Prep |
| The Serato library is changed as a staged copy and swapped in. | `libsync/engine.py, _snapshot_destination, _install_database` | `tests/test_libsync_engine.py, test_the_review_writes_nothing_and_names_what_it_will_do`, `tests/test_libsync_edits_during.py, test_one_made_just_before_the_swap_stops_the_sync` | older files: `serato.py, send_crate` |
| Songs go in place through one function, `replace_unchanged`. The Serato library uses it too. | `libsync/safety.py, replace_unchanged`, called by `libsync/tags.py, write_tags` and `libsync/engine.py, _install_database` | `tests/test_libsync_safety.py, test_a_file_changed_at_the_last_instant_stays`, `tests/test_libsync_tags.py, test_a_song_edited_while_its_copy_is_written_is_kept` | `seratotags.py, write` and `serato.py, _undo_analysis`, for Analyze & Prep |
| Undo never overwrites a person's later edit. It stops, or leaves that file and puts back the rest. The [known limits](../objects/library/sync-engine.md) are the exceptions. | `libsync/engine.py, _database_state, _check_record, _restore_song`. For Analyze & Prep's cues in songs: `serato.py, _undo_analysis` | `tests/test_libsync_recovery.py, test_undo_refuses_when_serato_changed_since, test_undo_refuses_when_a_song_changed_since`, `tests/test_libsync_edits_during.py, test_one_made_during_an_undo_survives_it`, `tests/test_serato.py, test_undo_leaves_a_song_changed_after_the_send_and_puts_back_the_rest` | `rbsend.py, _restore`, and `serato.py, _undo_files` for older crates |

## Changing how cues are written

- **Sync to Serato:** `libsync/tags.py, build_tags`. Card: [Serato tags](../objects/library/serato-tags.md).
- **A new tag** must be in `NAMES`, and for FLAC and MP4 also in `FLAC_NAMES` and `MP4_NAMES` (all in
  `libsync/tags.py`), or each write of it fails its own check. Raise `libsync/engine.py, TAG_CACHE_VERSION` too, or
  songs read earlier look as if they don't have it, and Undo doesn't save it for them.
- **Also moves:** the reader for XML files (`libsync/serato_export.py, append_markers`), and the counts of files with
  new and replaced cues (`libsync/engine.py, _plan_tag_update`, with `libsync/tags.py, cue_entries`).
- **Words about cues:** `static/sync.js, NOTES, FIELD, stats, paintReview` and
  `static/help.html, help-syncing-your-libraries`.
- **Separate writers:** rekordbox XML from a playlist file (`libsync/xml_export.py, make_library_export`), and three in
  Analyze & Prep: its rekordbox XML (`gridjobs.py, export_grids, _structure_cues`), its send to Serato
  (`seratotags.py, markers2`, `serato.py, _send_file`) and its send to rekordbox (`rbsend.py, send`).
- **Doesn't move:** crates and songs in `root.sqlite`.
- **Tests:** `test_libsync_tags`, `test_libsync_engine`, `test_libsync_export`, `test_libsync_recovery`,
  `test_sync_page`, `test_library_journeys`. For Analyze & Prep: `test_serato`, `test_rbsend_hotcues`, `test_hotcues`.

## Supporting a new Serato schema

- **Start:** `libsync/serato_library.py, SCHEMA_VERSION, validate`. It accepts one version, so decide whether 202 still
  works. Card: [Serato 4 library](../objects/library/serato-4-library.md).
- **Writes that move:** `libsync/serato_library.py, stage_library, finalize_sizes`.
- **Reads that move:** `libsync/serato_export.py, crate_tree, crate_catalog, make_export, read_crates`, and one query in
  `serato.py, _name_in_serato`.
- **Saved ownership:** `libsync/serato_library.py, crate_identity, library_lineage, complete_ownership`. If the file
  itself moves, `libsync/serato_library.py, default_path`.
- **Doesn't move:** the tags in music files, the older Serato files, or how Undo puts the library back: it copies
  whole files.
- **Tests:** add a schema beside `tests/fixtures/serato202.sql`, which `tests/libsync_helpers.py, SCHEMA` names. Then
  `test_libsync_serato`, `test_libsync_export`, `test_libsync_engine`, `test_libsync_recovery`, `test_serato4_crate`.

## Adding a playlist format

- **To read:** a reader that returns a `Library`, and a branch in `libsync/playlist_files.py, read_any`. Refuse a
  cloud-only file before opening it (`_require_downloaded`, same file). Set `has_details` in
  `libsync/sources.py, FileSource`. Allow the ending in `synctab.py, PLAYLIST_FILES` and in the picker
  (`synctab.py, api_choose_file`). Card: [playlist files](../objects/library/playlist-files.md).
- **To write, in Python:** a writer beside `libsync/m3u_export.py, write_playlists`, an engine method like
  `libsync/engine.py, export_m3u`, a helper like `synctab.py, _save_m3u`, and a branch for the target in
  `synctab.py, api_export`. `synctab.py, api_preview` refuses every target but `serato` and `xml`.
- **To write, in the page:** `static/sync.js, TARGETS` and a choice at `static/index.html, sy-to`. `"m3u"` is also
  written out in `static/sync.js, check, paintChoices, paint`. Without a change there, a new target gets the "Check
  changes" button, and the server refuses it.
- **Words:** `static/sync.js, exported` says what was saved. These list the formats:
  `libsync/playlist_files.py, _UNREADABLE`, `synctab.py, api_choose_file`, `static/sync.js, paintChoices`,
  `static/index.html, sy-file-name` and `static/help.html, help-syncing-your-libraries`.
- **Doesn't move:** `stage_library`, the tag code or Undo. They only see a `Library`.
- **Tests:** `test_libsync_playlist_files`, `test_libsync_export`, `test_synctab`, `test_sync_page`.

## Changing what Undo restores

- **Start:** `libsync/engine.py, _restore`. It puts back the songs' tags, then `root.sqlite`, then the crate record.
  Card: [sync engine](../objects/library/sync-engine.md).
- **Save it before the first write:** in the review (`libsync/engine.py, _review`) or in each song's record
  (`_write_all_tags`). Check it for later edits as in `_check_record`.
- **Job folders from earlier versions must still work.** `libsync/engine.py, PLAN_KEYS` lists what a saved plan must
  have. If you add a key there, Undo treats every older plan as damaged.
- **Also moves:** the roll back of a failed sync, which uses the same code (`libsync/engine.py, _roll_back`), recovery
  after a crash, and Undo of "Send to Serato" with Serato DJ 4 (`serato.py, _undo_serato4`).
- **Words about Undo:** `static/sync.js, CUT_OFF, UNDO_FIRST, undo`, the introduction in `static/index.html, tab-sync`,
  `static/help.html, help-syncing-your-libraries`, and the engine's own (`libsync/engine.py, _restore, NEWER_EDITS`).
- **Doesn't move:** Undo in Analyze & Prep (`rbsend.py, undo`, `serato.py, _undo_analysis`) or for the older Serato
  files (`serato.py, _undo_files`).
- **Tests:** `test_libsync_recovery`, `test_libsync_edits_during`, `test_libsync_unwritable`,
  `test_libsync_unwritable_during`, `test_libsync_unwritable_library`, `test_serato4_crate`, `test_library_journeys`,
  `test_sync_page`.
