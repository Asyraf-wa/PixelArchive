# 0026. Backup and restore

- Status: Accepted
- Date: 2026-12-24

## Context
The README gave two commands for a backup and none for a restore, and nothing checked the
result. Since originals may be removed after compression (ADR 0014), the archive often holds
the only copy of a photo.

## Decision
- **Our own dump, not `pg_dump`.** One compressed text file, a header per table naming its
  columns and kinds, one JSON row per line. It is read in one transaction that sees a single
  moment (`REPEATABLE READ`; `BEGIN` on SQLite). It needs no client matching the server's
  version, and loads into either database.
- **The schema travels as a revision.** Restore brings the empty database to the backup's
  Alembic revision, loads the rows by the dump's own description, then migrates to the newest.
- **Files are stored once, named by the SHA-256 of their content,** shared by all snapshots. The
  database is read first, then its files are copied. A file is checked while it is copied, so a
  damaged one never enters the backup or replaces a good copy.
- **Restore only fills an empty archive** (no users, no photos). Files go first, the database
  last in one transaction, so a stopped restore can simply run again.
- **The first backup is made by hand** and leaves a marker file. The daily job refuses a folder
  without it: with an external drive not mounted, it would otherwise fill the system disk. The
  marker names the archive, so two archives cannot tidy away each other's snapshots.
- The newest `backup.keep` snapshots stay. Files that no snapshot needs are deleted then, but
  only after a run without problems. So a purged photo leaves the backup after that many runs.
- After a restore, waiting emails and webhooks are dropped: a rehearsal on a test machine must
  not send them again.

## Consequences
- Not encrypted, and only to a folder. Use an encrypted disk, or a tool such as restic on top.
- Not included: `.env`, `pixelarchive.toml`, AI models, finished exports, the import folder.
- `backup verify` reads everything and is run by hand. The daily run compares sizes only.
- A new column type needs a line in `db/dump.py`; the round-trip test fails without it.
