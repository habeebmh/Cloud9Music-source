Checked against the code on 2026-12-27.

# Sync tab

`synctab.py` gives the engine routes and one worker thread. `static/sync.js` draws the page.

## Why it works this way

A review can take minutes. So a route only starts a job, and the page asks `/api/sync/state` every second while it
runs. That answer never waits for the job: it comes from memory, small files and a list of the running apps, from
`/bin/ps`. Only export waits for its job.

## How it works

In `synctab.py`:

- `init` makes the engine and the worker. `app.py` calls it when the app starts.
- `_start` takes one job at a time. `_run` turns its errors into words.
- `_ended` has the last finished job of each kind, so a page still finds its sync after another page's check.
- Routes: `api_state`, `api_result`, `api_choose_file`, `api_catalog`, `api_preview`, `api_apply`, `api_undo`,
  `api_export`, `api_stop`. Stop needs the running job's id, so it can't end another page's job.
- `_source` takes a file only if it came from the picker, never a path the page makes up.
- `tagged` tells the app's grid store that a song's tags changed, so hand-made grids still fit. `app.py` sets it.

In `static/sync.js`:

- `TARGETS` says what each source can go to. `load` reads the state.
- `whyNot` keeps Sync off unless the review matches what is picked.
- `LEFT_OUT` and `NOTES` hold the words for each warning code.
- `h` builds every element. Names from a library only become text, never HTML.

## Connected to

- **Keeps:** one [sync engine](sync-engine.md).
- **Uses:** `app.py, sending_to_serato`. While a send or its Undo runs, the page turns its own buttons off (`SENDING`).
- **Used by:** `app.py`, which asks `synctab.py, busy, writing` before it quits.
- **Easy to confuse with:** "Send to Serato" on other tabs, in [older Serato files](older-serato-files.md).

## If you change this

- **Affects:** the page and the routes together. `synctab.py, ASKED` names the fields that both use.
- **Affects:** what is written, through what is picked. When everything in rekordbox is picked for Serato,
  `static/sync.js, selected` sends `null`. The engine then writes the whole library and adds a crate "All Tracks".
- **Affects:** a new warning code in the engine needs words in `static/sync.js`, or it is listed under "Also".
- **Affects:** the help text at `static/help.html, help-syncing-your-libraries`.
- **Does not affect:** the engine's checks. It checks the review again before it writes.

## Where it is used

| Place | What it does |
|---|---|
| the page | starts jobs, shows reviews, Undo and earlier syncs |

## See

- Source: [synctab.py](../../../../synctab.py), [static/sync.js](../../../../static/sync.js)
- Tests: [routes](../../../../tests/test_synctab.py), [page](../../../../tests/test_sync_page.py)
