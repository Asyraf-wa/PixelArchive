# 0003. Server-rendered HTMX UI without a build step

- Status: Accepted
- Date: 2026-12-09

## Context
The design system (CTP-Theme, see docs/DESIGN.md) is plain CSS + vanilla JS with no build. Contributors to an archive tool are often Python developers, not frontend specialists.

## Decision
Jinja2 templates served by FastAPI, HTMX for partial updates, plain CSS using CTP tokens, small vanilla JS modules for the photo grid, viewer and map. No npm, no bundler.

## Consequences
- One language and toolchain; fast first load; easy to theme.
- Heavy client interactions (grid windowing, viewer zoom, duplicate compare) are hand-written JS and need careful testing.
- The REST API stays complete on its own, so a separate SPA or mobile app can be built later without touching the core.
