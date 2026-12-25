# Architecture: PixelArchive

> v0.1 · 2026-12-09 · Draft
> Related: [PRD.md](PRD.md) · [DESIGN.md](DESIGN.md) · [../AGENTS.md](../AGENTS.md)

## 1. Principles

1. **One core, many front doors.** All logic lives in the `pixelarchive` Python package. The CLI, web app, REST API, MCP server and workers are thin layers over it.
2. **Originals are sacred.** No code path deletes an original without: verified derivative → audit entry → trash period → purge.
3. **Modules can be turned off.** Core runs on CPU with no AI. Each AI module is a plugin with its own dependencies (Python extras) and can run on a separate GPU worker.
4. **Every AI result is versioned.** Stored with module, provider, model, version, parameters and confidence. Re-analysis creates a new result; it never edits the old one in place.
5. **Humans win.** A human edit is stored with `source = human` and is never overwritten by AI.
6. **No new infrastructure unless needed.** The database is also the job queue. No Redis, no Elasticsearch in v1.
7. **MIT clean.** No AGPL/GPL dependencies. Models with restrictive licences are optional providers only.

## 2. System overview

```
              ┌──────────┐  ┌───────────┐  ┌───────────┐  ┌───────────┐
 Front doors  │   CLI    │  │  Web UI   │  │ REST API  │  │MCP server │
              │ (Typer)  │  │(Jinja+HTMX)│ │ (FastAPI) │  │ (MCP SDK) │
              └────┬─────┘  └─────┬─────┘  └─────┬─────┘  └─────┬─────┘
                   └──────────────┴──────┬───────┴──────────────┘
                                         ▼
              ┌───────────────────────────────────────────────────────┐
 Core library │ pixelarchive.services: ingest · assets · search · dedup ·    │
  (pixelarchive)     │ compress · analysis · people · concepts · export ·    │
              │ audit · webhooks · jobs · auth                        │
              └──────┬──────────────────┬──────────────────┬──────────┘
                     ▼                  ▼                  ▼
              ┌────────────┐     ┌────────────┐     ┌──────────────┐
              │  Database  │     │  Storage   │     │  Job queue   │
              │ Postgres + │     │ local / S3 │     │ (jobs table) │
              │ pgvector   │     │ CAS by     │     └──────┬───────┘
              │ or SQLite  │     │ SHA-256    │            │
              └────────────┘     └────────────┘            ▼
                                              ┌──────────────────────────┐
                                              │ Workers                  │
                                              │  cpu: ingest, metadata,  │
                                              │       thumbs, compress,  │
                                              │       phash, fixity      │
                                              │  gpu: embed, caption,    │
                                              │       detect, ocr, faces │
                                              └──────────────────────────┘
```

## 3. Tech stack

| Layer | Choice | Why |
|---|---|---|
| Language | Python 3.12+ | The AI ecosystem; one language for everything |
| Packaging | `uv`, `pyproject.toml`, extras per module (`pixelarchive[ai]`, `pixelarchive[faces]`, `pixelarchive[ocr]`) | Light install for core users |
| Web/API | FastAPI + Pydantic v2 | Typed, OpenAPI for free |
| Web UI | Server-rendered Jinja2 + **HTMX** + plain CSS + vanilla JS, no build step | Follows the CTP design system ([DESIGN.md](DESIGN.md)); fast, simple for contributors |
| Charts / map | Chart.js 4 · Leaflet + OSM tiles (tile URL configurable) | |
| CLI | Typer + Rich | |
| ORM / migrations | SQLAlchemy 2 + Alembic | Works with both Postgres and SQLite |
| Database (team) | PostgreSQL 16+ with **pgvector** (HNSW) and `tsvector` full-text | One store for rows, vectors, text, jobs |
| Database (lite) | SQLite + **sqlite-vec** + FTS5 | Zero setup for individuals and the CLI |
| Images | **pyvips** (libvips with libjxl, libheif/AVIF) | Fast, low memory, JXL/AVIF support |
| Metadata | **exiftool** via PyExifTool | Reads and writes everything, XMP sidecars |
| Quality metric | SSIMULACRA 2 (libjxl tools) / Butteraugli | For the compression quality gate |
| Perceptual hash | pHash + dHash (own implementation over vips, or `imagehash`) | |
| Inference | PyTorch, ONNX Runtime (CPU/CUDA), Hugging Face `transformers` | |
| MCP | Official Python MCP SDK | |
| Auth | Sessions for the UI, API keys (hashed) for API/MCP, OIDC later | |
| Deploy | Docker Compose with **profiles**; single `pip install pixelarchive` for lite | |

## 4. Repository layout

```
archive-image/
├── AGENTS.md  TODO.md  README.md  LICENSE  pyproject.toml
├── docs/  (PRD, ARCHITECTURE, DESIGN, ADRs in docs/adr/)
├── src/pixelarchive/
│   ├── config.py            # settings (pydantic-settings, env + pixelarchive.toml)
│   ├── db/                  # engine, models, migrations (alembic/)
│   ├── storage/             # Storage protocol: local.py, s3.py
│   ├── jobs/                # queue, worker loop, retry, scheduling
│   ├── media/               # decode, thumbs, compress.py, quality_gate.py,
│   │                        # metadata.py (exiftool), phash.py, geocode.py
│   ├── analysis/
│   │   ├── base.py          # Analyzer protocol + registry
│   │   ├── embed/  caption/  detect/  ocr/  faces/  quality/
│   ├── services/            # ingest, assets, search, dedup, people,
│   │                        # concepts, events, export, audit, webhooks, chat
│   ├── api/                 # FastAPI routers (/api/v1/...)
│   ├── web/                 # routes, templates/, static/ (css/tokens.css, js/)
│   ├── cli/                 # Typer app: `pixelarchive ...`
│   ├── mcp/                 # MCP server tools
│   └── i18n/                # gettext catalogues: en, ms
├── tests/  (unit/, integration/, fixtures/images/)
└── deploy/ (docker-compose.yml, Dockerfile, Dockerfile.gpu)
```

## 5. Data model (main tables)

```
users ─┐            albums ──< album_assets >── assets ──< files
roles ─┘                                         │
                                                 ├──< metadata (1:1, typed columns + raw JSON)
                                                 ├──< analyses ──< tags / captions / ocr_blocks /
                                                 │                 detections / embeddings / quality
                                                 ├──< faces >── people
                                                 ├──< concept_scores >── concepts
                                                 ├──< group_members >── groups (dup | near | similar | event)
                                                 └──< audit_log
jobs   webhooks ──< webhook_deliveries   api_keys   settings   album_access (users × albums)
```

| Table | Key columns |
|---|---|
| `assets` | `id` (UUIDv7), `sha256_original`, `status` (ingesting/ready/trashed), `taken_at`, `width`, `height`, `orientation`, `collection_id`, `compression_mode`, `original_state` (kept/trash/purged/reconstructible) |
| `albums` / `album_access` | `visibility` (library/restricted), `created_by`; access rows `user_id`, `level` (view/edit) (ADR 0010) |
| `files` | `asset_id`, `role` (original/archival/access/thumb_s/thumb_m/derivative), `storage_key`, `format`, `bytes`, `sha256`, `quality_score` |
| `metadata` | typed columns (camera_make, camera_model, lens, iso, gps_lat, gps_lon, place_country/state/city, author, copyright) + `raw` JSON |
| `analyses` | `id`, `asset_id`, `module`, `provider`, `model`, `model_version`, `params` (JSON), `status`, `created_at`, `is_current` |
| `tags` | `asset_id`, `analysis_id` (null for human), `name`, `lang`, `confidence`, `source` (ai/human/concept/import), `locked`, `rejected` (a human row that hides the AI tag of the same name) |
| `captions` | `asset_id`, `analysis_id`, `lang`, `kind` (short/detailed), `text`, `source`, `locked` |
| `ocr_blocks` | `asset_id`, `analysis_id`, `text`, `bbox`, `lang`, `confidence`, `sensitive` (IC/card number kind, ADR 0013) |
| `detections` | `asset_id`, `analysis_id`, `label`, `bbox`, `confidence` |
| `embeddings` | `asset_id`, `analysis_id`, `model`, `dim`, `vector` (pgvector with a partial HNSW index per model / float32 bytes + numpy on SQLite, ADR 0007) |
| `faces` / `people` | face bbox + embedding + `person_id`; people have name, cover face, `hidden` |
| `groups` | `kind`, `best_asset_id`, `score`, `resolved` |
| `jobs` | `id`, `kind`, `payload`, `queue` (cpu/gpu), `priority`, `status`, `attempts`, `run_after`, `locked_by`, `error` |
| `audit_log` | `actor`, `action`, `entity`, `entity_id`, `before`, `after`, `at`, `ip` |

**Search text:** a `search_doc` view/table per asset joins captions, tags, OCR, filename, place and people into one full-text column (Postgres `tsvector` with `simple` + `english` configs; FTS5 on SQLite). Updated by a job after each analysis.

## 6. Ingest pipeline

```
upload / folder / watch
   │
   ▼
[1] hash (SHA-256) ── exists? ──yes──▶ link to album, record "exact duplicate", stop
   │ no
   ▼
[2] store original (CAS key = sha256)          ┐
[3] read metadata (exiftool) + geocode         │  CPU queue
[4] thumbnails + access copy (AVIF/WebP)       │  one job per step,
[5] perceptual hash → near-duplicate check     │  idempotent
[6] compress → quality gate → verify metadata  ┘
   │
   ▼
[7] enqueue enabled AI modules (GPU queue): embed → (caption, detect, ocr, quality) → faces
[8] refresh search_doc · group suggestions · events · emit webhooks
```

- Each step is a job keyed by `(asset_id, step, version)`, so re-running is safe.
- Embedding runs first because similarity, concepts and some captions depend on it.
- GPU worker batches images per model (default batch 16–32) and keeps models loaded.

## 7. Compression and original removal

```
original ─▶ encode (mode) ─▶ decode ─▶ SSIMULACRA2 ≥ threshold? ─no─▶ keep original, flag
                                              │yes
                                              ▼
                        metadata diff empty? (EXIF/XMP/IPTC/ICC) ─no─▶ keep original, flag
                                              │yes
                                              ▼
                       store archival file, sha256, audit("compressed")
                                              │
               policy.remove_originals? ─no─▶ done (original kept)   (default yes, ADR 0014)
                                              │yes
                                              ▼
                     original → trash (audit) ─ 30 days ─▶ purge (audit)
```

- **Archival mode** uses `cjxl --lossless_jpeg=1`. The JPEG can be rebuilt bit-exact (`djxl`), and the rebuild is tested (hash match) before the original goes to trash. `original_state = reconstructible`.
- Default thresholds: Balanced SSIMULACRA2 ≥ 85 (visually lossless), Aggressive ≥ 70 with max edge 3840 px. Configurable per collection, which may also set a smaller maximum size (4000, 3000 or 2048 px long edge; lossy modes only, ADR 0018).
- Browsers get the **access copy** (AVIF with WebP fallback), never the JXL archival file directly.

## 8. Analysis modules

```python
class Analyzer(Protocol):
    module: str  # "caption", "detect", ...
    provider: str  # "local-qwen-vl", "claude", "rtdetr", ...
    model: str
    model_version: str
    device: Literal["cpu", "cuda"]
    requires: list[str]  # other modules needed first, e.g. ["embed"]

    def load(self) -> None: ...
    def analyze(self, batch: list[ImageInput], params: dict) -> list[AnalysisResult]: ...
```

Providers register through entry points (`pixelarchive.analyzers`), so third parties can add models without forking.

| Module | Default provider (licence) | Alternatives |
|---|---|---|
| Embedding | SigLIP 2 multilingual (Apache-2.0) | OpenCLIP models (MIT code; check weights) |
| Caption | Local VLM, e.g. Qwen2.5-VL 3B/7B or Florence-2 (MIT/Apache; check per model) | Claude API, any OpenAI-compatible endpoint (Ollama, vLLM) |
| Detection | RT-DETR / D-FINE (Apache-2.0) | OWLv2 / Grounding DINO for open vocabulary (Apache-2.0). **Not Ultralytics YOLO (AGPL).** |
| OCR | Tesseract `msa+eng` (Apache-2.0), CLI with TSV output, on the access copy | PaddleOCR (Apache-2.0, own extra), VLM OCR |
| Quality | Laplacian blur, histogram exposure, aesthetic from SigLIP 2 prompt directions (the LAION head expects CLIP ViT-L/14, not SigLIP) | LAION aesthetic head with a CLIP embedder |
| Faces | YuNet detector + SFace embedding, OpenCV Zoo (MIT/Apache-2.0), via OpenCV on CPU; average-linkage clustering (scikit-learn) at cosine 0.4; opt-in (ADR 0012) | InsightFace (**non-commercial weights**, opt-in with warning) |
| Concepts | Logistic regression on stored embeddings (numpy, ADR 0009) | |

Malay captions: generate in English and Malay directly when the model supports it; otherwise translate with the same LLM. Both are stored with `lang`.

## 9. Search

```
query text ──┬─▶ text embedding ─▶ vector kNN (top 500)      ─┐
             ├─▶ full-text on search_doc (top 500)            ├─▶ Reciprocal Rank Fusion ─▶ apply filters ─▶ page
             └─▶ (chat mode) LLM → structured filters + query ┘        (+ confidence floor)
```

- Filters are SQL `WHERE` clauses applied before ranking where cheap (date, album, camera) and after for expensive ones.
- Confidence floor: tags/detections below the threshold are excluded from matching.
- Each result carries `match_reasons` (caption, ocr, tag, object, similarity score) for the UI.
- **Chat with the archive** (ADR 0011): any OpenAI-compatible LLM (DeepSeek, Ollama, …) gets one tool, `search_photos(query, filters)`, and only the question; the search runs here and photo data never goes to the model.

## 10. Duplicates, similarity, events, concepts

- **Exact:** same SHA-256 at ingest.
- **Near-duplicate:** pHash Hamming distance ≤ 10 (numpy brute force in Phase 1; BK-tree later), confirmed by embedding cosine ≥ 0.95 from Phase 2.
- **Similar:** embedding cosine ≥ `search.similar_min_score` (0.75), ranked, shown as "more like this", not grouped by default.
- **Keep best score:** `0.35·resolution + 0.25·sharpness + 0.15·exposure + 0.15·metadata completeness + 0.10·file size` (weights configurable).
- **Events:** split the timeline where gaps exceed 3 h or places differ by > 5 km, then join look-alike neighbours (embeddings) within 12 h. Rebuilt nightly by `events.rebuild`; names and corrections by people are kept. Titles, topics and highlights come from places, tags and captions when shown; no language model is involved ([ADR 0022](adr/0022-events.md)).
- **Custom concepts (ADR 0009):** a curator marks positives (and optional negatives); people's tags with the same name count too. Logistic regression on the current embeddings with background negatives, previewed with a threshold before it is applied. `concept.apply` writes append-only runs (module `concept:<id>`) with `tags(source=concept)` and re-runs after each embed batch. Retrain in about a second.

## 11. Jobs, re-index and audit

- `jobs` table; workers poll with `SELECT … FOR UPDATE SKIP LOCKED` (Postgres) or a single worker process (SQLite).
- Queues: `cpu`, `gpu`, `io` (export, webhooks). Exponential backoff, max attempts, dead-letter state visible in the UI.
- Scheduled jobs: fixity check (default weekly, rolling), trash purge (daily), event rebuild (nightly), backup (daily, when `backup.path` is set; ADR 0026).
- **Re-index:** `pixelarchive reanalyze --module caption --where "model_version < 2"` or the UI. Dry run returns count + estimated GPU time. The UI scope is any photo filter (dates, collection, album, camera, place, …) plus an optional search, which takes its best 1000 results (`reindex.SEARCH_SCOPE`); the scope is stored in the `reindex.start` audit row. New analysis becomes `is_current` only on success; old results are kept until pruned.
- **Audit:** every service method that changes state writes `audit_log` in the same transaction.

## 12. API, webhooks, MCP

- REST under `/api/v1`: `assets`, `search`, `albums`, `people`, `concepts`, `groups`, `jobs`, `exports`, `webhooks`, `audit`. OpenAPI at `/api/docs`.
- Auth: `Authorization: Bearer <api_key>`; keys have scopes (`read`, `write`, `admin`), capped by the owner's current role (ADR 0008).
- Webhooks: JSON POST with `X-PixelArchive-Signature: sha256=<hmac>`, queued in the change's transaction, retries with backoff, delivery log.
- MCP at `/mcp` (stateless streamable HTTP, bearer key) and `pixelarchive mcp` (stdio). Tools: `search_assets`, `get_asset`, `similar_assets`, `list_albums`, `add_tags`, `create_album`, `start_export`. Write tools need a key with `write` scope.
- Exports: `export.build` (`io` queue) writes a BagIt zip to `<library>/exports` (temp name, renamed when complete); the daily purge expires them after 7 days.
- Details for users: [docs/api.md](api.md).

## 13. Security & privacy

- All AI local by default; external providers are off until an admin enables them per module, and the UI shows which modules send data out.
- Face module off by default; turning it off offers to delete all face data.
- Sensitive data module: OCR regex for Malaysian IC (`\d{6}-\d{2}-\d{4}`), number plates (detector), faces of minors (age estimate, opt-in); used for redaction on export/share.
- Share links: random 128-bit tokens, expiry, optional password, watermark; all photos as one zip, made while it is sent (ADR 0029).
- Wrong passwords are limited per account and address, per account, and per address; known browsers have their own count (ADR 0028).
- Passwords Argon2id; API keys stored hashed; CSRF on forms; strict CSP (no inline scripts).
- Uploaded files are decoded by libvips in worker processes with size and pixel limits (decompression bomb guard).

## 14. Deployment

```yaml
# deploy/docker-compose.yml (sketch)
services:
  db:      { image: pgvector/pgvector:pg16 }
  app:     { build: ., command: pixelarchive serve,  depends_on: [db] }
  worker:  { build: ., command: pixelarchive worker --queue cpu,io }
  gpu:     { build: { dockerfile: Dockerfile.gpu }, command: pixelarchive worker --queue gpu,
             profiles: [ai], deploy: { resources: { reservations: { devices: [{ capabilities: [gpu] }] } } } }
```

- `docker compose up` → core only. `docker compose --profile ai up` → with GPU worker. Modules are enabled in settings.
- Lite: `uvx pixelarchive init ~/Photos-archive && pixelarchive ingest ~/Pictures && pixelarchive serve` (SQLite, single process, worker inside).

## 15. Key decisions (to become ADRs)

| # | Decision | Alternatives rejected |
|---|---|---|
| 1 | DB-backed job queue | Celery + Redis (extra service) |
| 2 | Postgres + pgvector, SQLite for lite | Elasticsearch/Meilisearch + Qdrant (more services) |
| 3 | Server-rendered HTMX UI, no build | React/Svelte SPA (build chain, heavier for contributors) |
| 4 | JPEG XL lossless as default archival format | Keep JPEG (no savings), AVIF lossless (larger, not reversible to JPEG) |
| 5 | Apache/MIT models by default | YOLO (AGPL), InsightFace (non-commercial) |
| 6 | Versioned, append-only AI results | Overwrite in place (no audit, no rollback) |
