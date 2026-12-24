# AGENTS.md

Instructions for AI coding agents (Claude Code, Codex, Cursor, …) and human contributors working on **PixelArchive**, an open-source (MIT) self-hosted digital image archive.

Read first: [docs/PRD.md](docs/PRD.md) (what and why) · [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) (how) · [docs/DESIGN.md](docs/DESIGN.md) (UI) · [TODO.md](TODO.md) (what's next).

> Status: Phase 0 scaffold is in place (config, DB + migrations, storage, job queue, audit, CLI, health API, Docker). Keep the commands below true: update this file in the same change that alters them.

## Project map

```
src/pixelarchive/
  config.py  db/  storage/  jobs/  media/  analysis/  services/
  api/  web/  cli/  mcp/  i18n/
tests/  unit/  integration/  fixtures/images/
docs/   PRD.md  ARCHITECTURE.md  DESIGN.md  adr/
docker-compose.yml   development stack
deploy/ docker-compose.yml (install from the published image)  Dockerfile  initdb/
```

- **Business logic lives in `services/`.** `api/`, `web/`, `cli/` and `mcp/` only parse input, call a service and format output. Never put logic in a router, template or CLI command.
- **Jobs**: register with `@handler("kind", queue=...)` in `jobs/` or the owning service; enqueue with `enqueue(session, kind, payload, dedupe_key=...)` inside the same transaction as the change.
- **Media tools**: `media/` wraps libvips (pyvips), `cjxl`/`djxl` and exiftool. Never pass `-q` to the stay_open `ExifTool.execute()` (exiftool then skips its `{ready}` marker and the call hangs). Encoders write metadata boxes uncompressed (`--compress_boxes=0`).
- **Analyzers** live in `analysis/<module>/<provider>.py` and implement the `Analyzer` protocol in `analysis/base.py`.

## Commands

With Docker (no local Python needed):

```bash
docker compose up --build                  # db + migrate + app (:8070, auto-reload) + worker
docker compose run --rm app pytest -n auto # tests on SQLite and PostgreSQL, in parallel
docker compose run --rm app ruff check . && docker compose run --rm app mypy
docker compose exec app pixelarchive doctor
docker compose exec app pixelarchive ingest /data/import --process   # files must be inside the container
docker compose exec app pixelarchive watch add /data/import/scanner   # imported every 5 min by the worker
docker compose exec app pixelarchive status
docker compose exec app pixelarchive fixity            # check stored files now (alerts like the daily sweep)
docker compose exec app pixelarchive backup run /backup   # also: backup verify, backup list, restore
docker compose exec app pixelarchive mail test you@example.org   # check mail.* settings for alert emails
docker compose exec app pixelarchive geocode          # place names for photos with GPS
docker compose exec app pixelarchive renditions       # rebuild previews after changing media.access*
docker compose exec app pixelarchive events rebuild  # group photos into events now (also nightly)
docker compose exec app pixelarchive collections default   # policy of photos in no collection (--mode to set)
docker compose exec app pixelarchive albums list
docker compose exec app pixelarchive people list     # faces module is opt-in: add "faces" to analysis modules
docker compose exec app pixelarchive people purge    # delete all face data (asks first)
docker compose exec app pixelarchive analyze --now   # embed, detect, caption for photos missing them
docker compose exec app pixelarchive search "pantai waktu senja"
docker compose exec app pixelarchive search-index    # rebuild full-text docs
docker compose exec app pixelarchive benchmark /data/benchmark.json   # search quality per language
docker compose exec app pixelarchive users create you@example.org --role admin   # or use /setup in the browser
docker compose exec app pixelarchive users logout you@example.org   # end every browser session
docker compose exec app pixelarchive keys create you@example.org --scope read   # API/MCP key (docs/api.md)
docker compose exec -T -e PIXELARCHIVE_API_KEY=pa_... app pixelarchive mcp   # MCP on stdio; HTTP is at /mcp
docker compose run --rm -u "$(id -u)" -v "$PWD":/app app \
  alembic revision --autogenerate -m "..."  # new migration, written to your checkout
```

Locally with uv:

```bash
uv sync --all-extras          # install everything (core + ai + mcp + dev)
uv run pixelarchive --help           # CLI
uv run pixelarchive serve --reload   # web + API on http://localhost:8070
uv run pixelarchive worker --queue cpu,gpu,io
uv run pytest                 # all tests
uv run pytest -n auto -m "not gpu and not slow"   # fast tests in parallel, run before every commit
uv run playwright install chromium   # once, for tests/a11y (skipped without it); the dev image has it
PIXELARCHIVE_TEST_MODELS=1 uv run pytest -m slow   # real models (downloads weights once)
uv run ruff check --fix && uv run ruff format
uv run mypy src
uv run alembic revision --autogenerate -m "..."   # after model changes; check sa.Text() imports
uv run alembic upgrade head
uv run python scripts/check_licences.py           # dependency licence gate
uv run python scripts/build_geodata.py            # rebuild media/data/places.tsv.gz from GeoNames
uv run pybabel extract -F babel.cfg -k N_ --no-location --sort-output -o src/pixelarchive/i18n/messages.pot src/pixelarchive
uv run pybabel update -i src/pixelarchive/i18n/messages.pot -d src/pixelarchive/i18n
uv run python scripts/translations_ms.py          # fill Malay strings, lists any missing
```

## Hard rules

1. **Never delete or overwrite an original file** outside `services/compress.py` → trash → purge flow. Tests must not touch real user folders; use `tmp_path` and `tests/fixtures/images/`.
2. **No AGPL/GPL/non-commercial dependencies** in the core or default extras. This rules out Ultralytics YOLO and InsightFace weights as defaults. Run `scripts/check_licences.py` when adding a dependency. A restricted model may only be an optional provider that logs a licence warning when enabled.
3. **AI results are append-only.** Write a new `analyses` row plus its children; flip `is_current` on success. Never `UPDATE` AI output in place.
4. **Never overwrite human data.** Rows with `source = 'human'` or `locked = true` are skipped by every analyzer and re-index job.
5. **Every state change writes `audit_log`** in the same DB transaction (use `services.audit.record()`).
6. **Jobs must be idempotent** and keyed by `(asset_id, step, version)`. Assume any job can run twice or crash halfway.
7. **Works on both Postgres and SQLite.** Database-specific code (vector search, full-text, `SKIP LOCKED`) goes behind the interfaces in `db/` and `services/search/`. CI runs both.
8. **Face and personal data never leave the machine.** Do not wire face crops, embeddings or OCR'd ID numbers to external providers.
9. **Core must not import heavy AI libraries.** `torch`, `transformers`, `onnxruntime`, `paddleocr`, `opencv` are imported inside analyzer modules only, so `pip install pixelarchive` stays light.
10. **No secrets in code or fixtures.** Config comes from env / `pixelarchive.toml`.

## Code style

- Python 3.12+, full type hints, `mypy --strict` on `src/`.
- Ruff for lint and format (line length 100).
- Pydantic models for API input/output; SQLAlchemy 2 typed `Mapped[]` models for the DB.
- IDs are UUIDv7. Times are UTC `datetime` with tz; convert to local only in the UI.
- Small functions, early returns, no clever one-liners. Comments explain *why*, not *what*.
- Logging with `structlog`; no `print` outside the CLI's output layer.

## UI rules (summary of DESIGN.md)

- Jinja2 + HTMX + plain CSS + vanilla JS. **No build step, no npm, no framework.**
- Use only `var(--token)` colours from `static/css/tokens.css`. No hex values in components.
- All user-facing text through `_()`; add the Malay string to `scripts/translations_ms.py` and rerun it (commands above). Error messages raised in services use `N_()` so they are extracted.
- `static/ctp/` holds CTP-Theme files copied unchanged: never edit them; put PixelArchive styles in `static/css/archive.css` and scripts in `static/js/archive.js`.
- Every form POST carries `csrf_token` (htmx sends `X-CSRF-Token`); routes check it with `Depends(verify_csrf)`.
- Every list page needs an empty state; loading uses skeletons; destructive actions need a confirm dialog.
- Keyboard and screen reader support is required; axe-core must report 0 violations. `tests/a11y` checks every main page in headless Chromium (dev image): add a new page's path there. Visible text must be part of a control's accessible name (put extra words in `sr-only`, not `aria-label`).
- Colour never carries meaning alone: add an icon or label.

## Tests

- New service code needs unit tests. New pipeline steps need an integration test with a fixture image.
- Tests never download models: `tests/conftest.py` forces the fake providers and sets `HF_HUB_OFFLINE` unless `PIXELARCHIVE_TEST_MODELS=1`. Tests run in parallel (`-n auto`): keep them independent of each other and of the tmp path's length; each xdist worker gets its own Postgres database.
- Mark GPU tests `@pytest.mark.gpu` and slow tests `@pytest.mark.slow`. Analyzers must have a fake provider (`analysis/<module>/fake.py`) used by default in tests.
- Compression changes must include a test that proves: lossless JXL rebuilds the original JPEG byte for byte; metadata (EXIF, GPS, XMP, ICC) survives; the quality gate rejects a bad encode.
- Fixtures: small images (< 200 KB) we have the right to ship (CC0 or our own). Record the source in `tests/fixtures/images/SOURCES.md`.

## Making changes

- Keep changes small and on topic. One feature or fix per PR.
- Model or schema changes need an Alembic migration in the same PR.
- Bigger design choices get a short ADR in `docs/adr/NNNN-title.md` (context, decision, consequences).
- Update [TODO.md](TODO.md) (tick items) and the relevant doc when behaviour changes.
- Commit messages: Conventional Commits (`feat:`, `fix:`, `docs:`, `refactor:`, `test:`, `chore:`).
- Do not commit model weights, user images, `.env` or `pixelarchive.toml` with real values.

## Adding an analyzer (checklist)

1. `analysis/<module>/<provider>.py` implementing `Analyzer` (`module`, `provider`, `model`, `model_version`, `requires`, `load()`, `analyze()`).
2. Register under the `pixelarchive.analyzers` entry point in `pyproject.toml`; put its dependencies in a module extra.
3. Record the model's licence in `docs/models.md`; refuse to merge if it breaks rule 2.
4. Batch input, keep the model loaded, respect `device` and the configured batch size.
5. Return confidence for every label; never invent a confidence.
6. Add a fake provider test and one `@gpu` test with a fixture image.
