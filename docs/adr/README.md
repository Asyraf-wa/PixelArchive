# Architecture Decision Records

Short notes on decisions that are expensive to reverse. Copy `0000-template.md`, take the next number, keep it under a page. Status: Proposed → Accepted → (Superseded by NNNN).

| # | Title | Status |
|---|---|---|
| [0001](0001-database-job-queue.md) | Database-backed job queue | Accepted |
| [0002](0002-postgres-pgvector-sqlite-lite.md) | PostgreSQL + pgvector, SQLite for lite mode | Accepted |
| [0003](0003-server-rendered-htmx-ui.md) | Server-rendered HTMX UI without a build step | Accepted |
| [0004](0004-jpeg-xl-archival-format.md) | JPEG XL lossless as the default archival format | Accepted |
| [0005](0005-permissive-model-licences.md) | Permissively licensed models by default | Accepted |
| [0006](0006-append-only-ai-results.md) | Versioned, append-only AI results | Accepted |
| [0007](0007-embeddings-cpu-first.md) | Embeddings first, CPU-capable, brute-force vectors on SQLite | Accepted |
| [0008](0008-api-keys-and-mcp.md) | API keys, webhooks and MCP over the same services | Accepted |
| [0009](0009-custom-concepts.md) | Custom concepts: logistic regression on stored embeddings | Accepted |
| [0010](0010-album-permissions.md) | Album permissions: restricted albums shared per person | Accepted |
| [0011](0011-chat-with-the-archive.md) | Chat with the archive: an LLM picks search words and filters | Accepted |
| [0012](0012-faces-and-people.md) | Faces and people: opt-in, local, changeable grouping | Accepted |
| [0013](0013-sensitive-data-and-redaction.md) | Sensitive data: IC and card numbers masked over MCP, blacked out in exports | Accepted |
| [0014](0014-remove-exact-originals-by-default.md) | Remove originals the archival copy rebuilds exactly, by default; collection policy in the UI | Accepted |
| [0015](0015-smaller-previews-and-storage-projection.md) | Smaller viewing copies, storage projections, restoring originals before a lossy switch | Accepted |
| [0016](0016-watch-folders.md) | Watch folders: server folders imported on a schedule, files only read | Accepted |
| [0017](0017-compare-view.md) | Compare view: before/after slider, side by side, quality table | Accepted |
| [0018](0018-collection-size-limit.md) | Collection size limit: lossy collections may shrink photos, previewed first | Accepted |
| [0019](0019-share-links.md) | Share links: albums or chosen photos for people without an account | Accepted |
| [0020](0020-fixity-alerts.md) | Fixity alerts: once per change, by webhook, email and banner | Accepted |
| [0021](0021-model-trial.md) | Try a changed AI model on sample photos before re-indexing | Accepted |
| [0022](0022-events.md) | Events: photos grouped by time, place and look; corrections by people are kept | Accepted |
| [0023](0023-saving-space.md) | Saving space: JPEG XL stays the storage format, JPEG and WebP for sending out, archive-wide default policy | Accepted |
| [0024](0024-sessions-and-invitations.md) | Ending sessions with a per-user key; invitations with a signed one-time link | Accepted |
| [0025](0025-ai-memory.md) | AI batches sized by free memory; jobs of a killed worker are recovered | Accepted |
| [0026](0026-backup.md) | Backup: a portable database dump and checksummed files in a folder; restore into an empty archive | Accepted |
| [0027](0027-password-reset.md) | Password reset with a signed one-time link, from an admin or by email | Accepted |
| [0028](0028-login-limit.md) | Limit wrong passwords; browsers that signed in before keep their own count | Accepted |
| [0029](0029-share-link-zip.md) | Share links: all photos as one zip, made while it is sent | Accepted |
