Checked against the code on 2026-12-27.

# Sync engine

`Engine` in `libsync/engine.py` prepares a sync, writes it, and takes it back. `libsync/safety.py` handles the files. A
sync can be cut off anywhere, so all that Undo needs is on disk before the first write, and each step is recorded.

## How it works

- `preview` reviews in copies. `apply` writes a review: `_write` does songs, then the library, then the crate record.
- `_roll_back` undoes a failed write at once. `restore` is Undo. `pending_recovery` lists syncs that were cut off.
- `export_xml` and `export_m3u` make files. `libsync/safety.py, replace_unchanged` puts a file in place.
- `_check_apps_between_songs` looks for open DJ apps at most once a second while songs are written.
- `jobs/<id>/` holds `before.sqlite`, `staged.sqlite`, `internal.json`, `tags.json`, `preview.json`, then
  `journal.json` and `tag-journal/`. `KEPT_BACKUPS` keeps ten finished syncs, and ten sends beside them.

## Known limits

- A sync can be undone only until Serato DJ changes its library, so undo before opening it. After that, Undo can still
  put back the songs and leave the library as it is.
- Undo syncs newest first. If you undo an older one first and keep the newer changes, undoing the newer one brings the
  older one's cues back, until you undo the older one again. `_written_later` keeps the older one open until then, also
  when both syncs wrote the same cues.
- Songs on external drives are skipped with Serato DJ 4: `libsync/serato_library.py, outside_library_volume`
- Clearing a field in rekordbox doesn't clear it in Serato. The same goes for a song's last cue.
- For Analyze & Prep sends made by an older version, Undo compares only the cues. A grid, BPM, key or genre changed
  since then is replaced: `serato.py, _undo_analysis`
- Only APFS can swap two files. On other disks, an edit made just before the swap can be lost:
  `libsync/safety.py, swap_files`
- On APFS, these can still be lost at the moment of the swap: a write by an app that already had the old file open, a
  second edit before the engine swaps back, a Finder tag, and an edit when the engine is killed or the file gets locked
  before it swaps back. In that last case the edit is in the temporary copy, which the next Undo removes.
- HFS+ dates have whole seconds, so a library edit of the same size in the same second isn't noticed. ExFAT creation
  dates lose their fraction of a second: `libsync/safety.py, clone_file`
- If another app edited a song, Undo doesn't tell the app's own grid store about the song again: `_check_record`
- For a locked library, "Send to Serato" says to check the changes again, but has no review: `require_replaceable`

## Connected to

- **Keeps:** the job folders, `ownership.json` and the tag cache.
- **Uses:** [Serato 4 library](serato-4-library.md), [Serato tags](serato-tags.md),
  [rekordbox reading](rekordbox-reading.md), [playlist files](playlist-files.md).
- **Easy to confuse with:** `rbsend.py, undo` and the older half of `serato.py, undo`, which have their own backups.

## If you change this

- **Affects:** the [Sync tab](sync-tab.md), "Send to Serato" with Serato DJ 4, and job folders made by earlier versions.
- **Affects:** Undo of older job folders, if `PLAN_KEYS` gets a new key: they would count as damaged.
- **Does not affect:** Analyze & Prep's sends, or the older Serato files.

`synctab.py` and `serato.py` each make an `Engine` on the same folder, so one lock covers both.

## See

- Source: [libsync/engine.py](../../../../libsync/engine.py), [libsync/safety.py](../../../../libsync/safety.py)
- Tests: [sync](../../../../tests/test_libsync_engine.py), [undo](../../../../tests/test_libsync_recovery.py),
  [edits meanwhile](../../../../tests/test_libsync_edits_during.py),
  [with the sends](../../../../tests/test_library_journeys.py)
