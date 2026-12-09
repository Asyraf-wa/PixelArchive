# 0006. Versioned, append-only AI results

- Status: Accepted
- Date: 2026-12-09

## Context
Models improve; users will re-run analysis on old collections. Curators also correct AI output by hand. Overwriting results in place loses history and can destroy human work.

## Decision
Each run writes an `analyses` row (module, provider, model, version, params) and its children (tags, captions, detections, …). On success it becomes `is_current`; older runs stay until pruned. Human edits are stored with `source = human` / `locked = true` and are never touched by analyzers or re-index jobs.

## Consequences
- Re-index can be targeted ("captions from model v1"), compared and rolled back.
- Storage grows with each run; a prune job and retention setting are needed.
- Queries must filter on `is_current`, which the search layer does in one place.
