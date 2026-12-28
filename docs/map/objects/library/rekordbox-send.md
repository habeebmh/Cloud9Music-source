Checked against the code on 2026-12-27.

# rekordbox send

Writes Analyze & Prep's grids, phrases, BPM, key and cues into rekordbox. It is not part of Sync.

## Why it works this way

The DJ gets the results without an XML import, so the send writes `master.db` and the analysis files directly. **It is
the only code that writes rekordbox's database.** So rekordbox must be closed, and everything is copied to a backup
first.

## How it works

All of these are in `rbsend.py`.

- `send` matches each song, builds the files in memory, commits the database, then replaces the analysis files.
- `_entry` finds a song by its ID or path. rekordbox records a Dropbox song without the Dropbox folder, so a file in
  Dropbox is matched through `filefinder.py, own_files`.
- `filefinder.py, is_the_song` guards that entry. A file found only by its name can be another song, so its size must be
  exactly the one rekordbox recorded. Otherwise the song is skipped, and its copies too. Analyze & Prep's XML and
  `serato.py, send_crate` leave such songs out as well.
- `_same_song` looks for a song that isn't found by its ID or path. Title, artist and length must match, and then the
  audio must be the same. If one of the two files isn't on this Mac, the same size in bytes is enough.
- `build_pqtz`, `build_pqt2` and `build_pssi` make the beat list, the precise grid and the phrases.
- Hot cues go on free pads. The IDs of cues the app wrote are in `sent-hotcues.json`, so yours stay.
- `undo` copies the last backup back. `KEEP_BACKUPS` is three.

This Undo doesn't check for later edits. `_restore` copies the files back, so anything changed in rekordbox since the
send is lost.

## Connected to

- **Used by:** the Analyze & Prep routes, `analyze_tab.py, send_rekordbox, rekordbox_undo`.
- **Uses:** `filefinder.py` for where a file is, `hotcues.py` for pads and colours,
  `gridjobs.py, cues_of` for the cues of a result.
- **Easy to confuse with:** two rekordbox XML files: the Sync tab's, in [playlist files](playlist-files.md), and
  Analyze & Prep's own (`gridjobs.py, export_grids`).

## If you change this

- **Affects:** the send and Undo in Analyze & Prep. A new file it writes must be in the backup (`_start_backup`, or
  `_copy_in` during the send).
- **Affects:** cues sent earlier. `_cue_state` decides whether a cue is still the app's.
- **Does not affect:** [rekordbox reading](rekordbox-reading.md), the Sync tab, or the Undo of a sync.

## Where it is used

| Place | What it does |
|---|---|
| Analyze & Prep | starts the send and its Undo |
| rekordbox | reads the result when it opens |

## See

- Source: [rbsend.py](../../../../rbsend.py)
- Tests: [recovery](../../../../tests/test_rbsend_recovery.py), [hot cues](../../../../tests/test_rbsend_hotcues.py),
  [matching](../../../../tests/test_rbsend_match.py), [moved songs](../../../../tests/test_moved_songs.py)
