# 0016: Watch folders

Status: Accepted (2026-12-11)

## Context

Organisations rarely upload photos one by one: a scanner writes to a folder, a camera card
is copied to a share, a colleague drops a folder of event photos on the server. The PRD
lists watch folders for this. They must be safe with folders that belong to someone else
and with files that are still being written.

## Decision

- An admin adds a **watch folder** (web System → Watch folders, or `pixelarchive watch add`)
  with an optional collection and album, sub-folders on or off, and how often to look
  (5 min to daily). The worker's maintenance tick (every 5 min) queues a `watch.scan` job
  for each folder that is due; "Scan now" queues one at once.
- **Files are only read.** A scan never moves, renames, changes or deletes anything in the
  folder; removing a watch folder leaves the folder and the imported photos alone.
- **Seen files are remembered** by relative path, size and modification time
  (`watch_files`), so a rescan does not hash every file again; a changed file is looked at
  again. Exact duplicates are still caught by checksum at ingest.
- **Files still being written are left for the next scan**: a file must be unchanged for
  `ingest.watch_settle_seconds` (30 s).
- **Folders must sit inside `ingest.watch_roots`** (default `<library>/import`), resolved
  after symlinks, and may not hold the archive's own files. Without this, an admin account
  on the web could import any image file the server can read.
- Large folders go in batches (`ingest.watch_batch`, 200 files per job), each followed by
  the next, so one big folder does not hold the `io` queue.
- A folder that disappears or cannot be read is marked with the problem (shown on the
  page, audited once per new problem); the scan job itself succeeds, so there is no retry
  storm while a share is unmounted.

## Consequences

- With Docker, a host folder is watched by mounting it under `/data/import/…` in a compose
  override; the docs show how.
- Moving or deleting files after import ("inbox" behaviour) is not offered. If wanted later
  it needs its own setting and must never touch a file before its asset is ready.
- Polling, not inotify: works on network shares and in containers, at the cost of up to one
  interval of delay.
