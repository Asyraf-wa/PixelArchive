# 0001. Database-backed job queue

- Status: Accepted
- Date: 2026-12-09

## Context
Ingest and AI analysis run as background jobs (thousands per batch, retried, some on a GPU machine). Celery + Redis or RabbitMQ is the common choice, but it adds a service to deploy and back up, and job state lives apart from the data it changes.

## Decision
Jobs are rows in the `jobs` table. Workers claim with `SELECT … FOR UPDATE SKIP LOCKED` on PostgreSQL, plus a conditional `UPDATE … WHERE status IN (queued, failed)` that also makes it safe on SQLite (one writer). Handlers are registered with `@handler(kind, queue=...)`, must be idempotent, and can be deduplicated with `dedupe_key`.

## Consequences
- No extra service; jobs and data share one backup and one transaction (enqueue happens in the same commit as the change that needs it).
- Job history, retries and dead jobs are visible with plain SQL and in the UI.
- Throughput is bounded by the database (fine for hundreds of jobs/s, well above our needs). If that ever bites, the `enqueue`/`Worker` interface can be backed by another broker.
