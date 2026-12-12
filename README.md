# PixelArchive

[![CI](https://github.com/Asyraf-wa/PixelArchive/actions/workflows/ci.yml/badge.svg)](https://github.com/Asyraf-wa/PixelArchive/actions/workflows/ci.yml) [![Licence: MIT](https://img.shields.io/badge/licence-MIT-green.svg)](LICENSE)

**Self-hosted digital image archive for organisations and individuals.**
Make collections small (verified compression), findable (AI captions, objects, OCR, faces, semantic search) and trustworthy (audit log, fixity checks, versioned AI results, standard metadata export).

> Status: **pre-alpha**. The archive pipeline works from the CLI (ingest, metadata, thumbnails, safe compression, duplicates, fixity, trash). The web UI is next. See the [roadmap](TODO.md).

## Why

Photo apps for families solve search. Archives need more: OCR on posters and documents, compression you can prove is safe, re-processing when AI models improve without losing human corrections, an audit trail, and metadata that leaves with your files (XMP, Dublin Core, BagIt). PixelArchive is built for that. Read the [PRD](docs/PRD.md).

## Quick start (Docker)

```bash
git clone https://github.com/Asyraf-wa/PixelArchive.git
cd PixelArchive
```

```bash
cp .env.example .env
docker compose up --build
```

Open http://localhost:8070 (API docs at http://localhost:8070/api/docs; REST, webhooks and MCP for AI assistants in [docs/api.md](docs/api.md)).

The stack runs PostgreSQL + pgvector, a one-off migration, the web app (auto-reload) and a CPU worker. The GPU worker for AI modules comes in Phase 2 (`docker compose --profile ai up`).

Useful commands:

```bash
docker compose exec app pixelarchive doctor          # check config, database, storage
docker compose exec app pixelarchive jobs ping       # round-trip a job through the worker
docker compose run --rm app pytest -n auto    # tests on SQLite and PostgreSQL, in parallel
docker compose run --rm app ruff check .
docker compose run --rm app mypy
```

### Archive some photos

```bash
docker compose cp ~/Pictures/sample app:/tmp/import      # copy a folder into the container
docker compose exec app pixelarchive collections create "Events 2024"
docker compose exec app pixelarchive ingest /tmp/import -c events-2024
docker compose exec app pixelarchive status               # the worker processes in the background
docker compose exec app pixelarchive duplicates
```

### Watch a folder

A scanner's output folder or a shared folder can be imported automatically. Mount it under
`/data/import` with a `docker-compose.override.yml`:

```yaml
services:
  app:
    volumes: ["/srv/scans:/data/import/scans:ro"]
  worker:
    volumes: ["/srv/scans:/data/import/scans:ro"]
```

then add it under System → Watch folders, or:

```bash
docker compose exec app pixelarchive watch add /data/import/scans -c events-2024
```

The worker looks every 5 minutes (configurable per folder). Files are only read, so the mount
can be read-only. Folders must be inside `ingest.watch_roots` (default `/data/import`; ADR 0016).

Every JPEG is transcoded to JPEG XL losslessly (about 20% smaller, rebuildable byte for byte). Once the JPEG XL is verified to rebuild the original exactly, the original goes to trash for 30 days and is then purged (`pixelarchive trash list|restore|purge`), so a photo costs about its original size, not twice. Each collection can keep originals instead, or use a smaller lossy mode (Storage page, ADR 0014). Keep backups.

## Quick start (local, lite mode)

Needs Python 3.12+, [uv](https://docs.astral.sh/uv/), and the system packages libvips (with JPEG XL, AVIF and HEIF support), libjxl tools (`cjxl`, `djxl`) and exiftool. On Debian/Ubuntu: `sudo apt install libvips42t64 libjxl-tools libimage-exiftool-perl`.

```bash
uv sync --all-extras
uv run pixelarchive init ./library     # SQLite + local files, writes pixelarchive.toml
uv run pixelarchive serve              # http://127.0.0.1:8070
uv run pixelarchive worker             # in another terminal
```

## Docs

- [PRD](docs/PRD.md): what and why
- [Architecture](docs/ARCHITECTURE.md) and [ADRs](docs/adr/)
- [Design system](docs/DESIGN.md), based on [CTP-Theme](https://github.com/Asyraf-wa/CTP-Theme)
- [AGENTS.md](AGENTS.md): rules for contributors and AI coding agents
- [Contributing](CONTRIBUTING.md) · [Security](SECURITY.md)

## Licence

[MIT](LICENSE). Bundled third-party files keep their own licences: Inter and Titillium Web (SIL OFL 1.1), Lucide icons (ISC), htmx (0BSD), Leaflet (BSD-2-Clause), Leaflet.markercluster (MIT); see `src/pixelarchive/web/static/ctp/README.md`. Place names come from [GeoNames](https://www.geonames.org/) (CC BY 4.0, see `src/pixelarchive/media/data/GEONAMES-LICENSE.txt`). Default AI models are chosen so the whole stack stays freely usable ([ADR 0005](docs/adr/0005-permissive-model-licences.md)).
