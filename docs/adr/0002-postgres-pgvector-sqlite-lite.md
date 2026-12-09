# 0002. PostgreSQL + pgvector, SQLite for lite mode

- Status: Accepted
- Date: 2026-12-09

## Context
We need relational data, full-text search, vector similarity and a job queue. Organisations run a server; individuals want `pip install` and go.

## Decision
PostgreSQL 16+ with pgvector (HNSW) and `tsvector` for teams. SQLite with sqlite-vec and FTS5 for lite/CLI use. SQLAlchemy 2 + Alembic with portable column types (`Uuid`, `JSONType`, `UTCDateTime`). Database-specific code sits behind small interfaces. CI runs the whole test suite on both.

## Consequences
- One store instead of Postgres + Elasticsearch + Qdrant.
- Every feature must work, or degrade clearly, on SQLite. Test cost doubles for DB tests.
- Very large collections (10M+) may later need a dedicated vector index; the search interface keeps that option open.
