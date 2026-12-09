# 0008. API keys, webhooks and MCP over the same services

- Status: Accepted (2026-12-09)

## Context

Phase 3 opens the archive to scripts, other systems and AI assistants. We need one way to
say who is calling and what they may do, and a way to push events out, without adding a
second copy of the business rules.

## Decision

- **API keys act as a person.** A key belongs to a user and has scopes (`read`, `write`,
  `admin`). What a request may do is the intersection of the key's scopes and the owner's
  *current* role, so demoting or deactivating someone limits their keys at once. Keys are
  256-bit random strings (`pa_…`); only a SHA-256 hash is stored (a slow password hash adds
  nothing for random secrets and would slow every request). Every action is audited as the
  owner (`user:<id>`).
- **REST at `/api/v1`, MCP at `/mcp`, both thin.** They parse input, call `services/` and
  format output, like the web UI and CLI. The MCP server uses the official SDK (MIT) as an
  optional `mcp` extra; without it `/mcp` is simply absent.
- **MCP over stateless streamable HTTP with JSON answers**, plus stdio (`pixelarchive mcp`).
  Stateless needs no sticky sessions behind a proxy. Requests without a valid key get 401
  before reaching the SDK. DNS-rebinding checks are off because a bearer key is required.
- **Webhooks are queued in the transaction of the change** (`webhooks.emit()` writes a
  delivery row and an `io` job), so an event is sent only if the change committed. Bodies
  are signed with HMAC-SHA256; deliveries retry with the job queue's backoff and every
  attempt is kept. Redirects are not followed.

## Consequences

- One permission model for UI, REST and MCP; no OAuth server to run. Assistants that only
  speak OAuth for remote MCP need a key header instead (most clients support it).
- Webhook secrets are stored in plain text (they must be, to sign); they are shown once and
  only admins manage hooks.
- `start_export` (MCP) and `/exports` (REST) wait for the export feature.
