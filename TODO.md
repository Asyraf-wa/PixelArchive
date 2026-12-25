# TODO

Roadmap for **PixelArchive**. Phases match [docs/PRD.md](docs/PRD.md) §6. Tick items as they land; keep each item small enough for one PR.

Legend: **P0** must have for the phase · **P1** should · **P2** nice to have

---

## Phase 0: Foundations

- [x] Pick the final project name: **PixelArchive** (PyPI `pixelarchive` free; domain not checked)
- [x] `git init`, MIT `LICENSE`, `README.md`, `CONTRIBUTING.md`, `CODE_OF_CONDUCT.md`, `SECURITY.md`
- [x] `pyproject.toml` with `uv`; `s3` extra + `dev` group (module extras `media`/`ai`/`ocr`/`faces` added with their phase)
- [x] Ruff, mypy strict, pytest, pre-commit
- [x] CI (GitHub Actions): lint, types, tests on SQLite **and** Postgres, licence check
- [x] `scripts/check_licences.py`: fail on AGPL/GPL/non-commercial dependencies
- [x] `config.py` (pydantic-settings: env + `pixelarchive.toml`)
- [x] DB layer: SQLAlchemy models, Alembic, Postgres + SQLite engines
- [x] Storage protocol: local disk, S3-compatible; content-addressed keys
- [x] Job queue: `jobs` table, worker loop, retry/backoff, `SKIP LOCKED` on Postgres
- [x] `services.audit.record()` + `audit_log` table
- [ ] Test fixtures (moved to start of Phase 1, needed by the media pipeline): CC0 images incl. JPEG with GPS, HEIC, PNG, TIFF, rotated, near-duplicate pair, receipt, poster (`SOURCES.md`)
- [x] ADRs 0001–0006 from ARCHITECTURE §15
- [x] `docker-compose.yml` (db, migrate, app, worker; `ai` profile for GPU) + `deploy/Dockerfile` (dev/runtime)

## Phase 1: Core archive (no AI), MVP

Split in two: **1a** media pipeline + CLI (merged), **1b** web UI. 1b landed in two parts: shell, auth, grid, viewer, upload, storage, jobs (merged), then filters, timeline, map and duplicates (`feat/phase1b-browse`).

**Ingest & storage**
- [x] P0 Embedded worker in `pixelarchive serve` for lite mode (`worker.embedded`: auto = on for SQLite; cpu + io queues in a thread)
- [x] P0 `pixelarchive init` (create library, SQLite by default)
- [x] P0 `pixelarchive ingest <path>`: SHA-256, exact-duplicate skip, store original (`--process` runs jobs inline)
- [x] P0 Format support: JPEG, PNG, HEIC/HEIF, TIFF, WebP, AVIF, JXL, GIF, BMP; RAW stored as is (thumbnails from the embedded preview). HEIC decode not covered by tests yet (no HEVC encoder in the image to make a fixture)
- [x] P0 Decompression-bomb guard (pixel and size limits)
- [x] P1 Watch folders (web and `pixelarchive watch`; files only read; ADR 0016)
- [x] P0 Collections with compression policy (CLI). Albums: `pixelarchive albums list/create`, `ingest --album`, web page

**Metadata**
- [x] P0 exiftool read (stay_open) → typed columns + raw JSON; EXIF dates with offsets, `media.default_timezone` otherwise
- [x] P0 Offline reverse geocoding (country/state/city) from bundled GeoNames cities15000 (CC BY 4.0), population-weighted; `pixelarchive geocode` backfills
- [x] P1 Write XMP sidecars (stored as file role `xmp`, with place names; downloadable in the viewer). Photos processed before this need `process` again to get one

**Media**
- [x] P0 Thumbnails (`thumb_s` 384, `thumb_m` 1024) + access copy (2560) as AVIF with pyvips, metadata stripped
- [x] P1 Archive-wide default policy; export and download as JPEG or WebP (ADR 0023)
- [ ] P2 WebP fallback for access copies (only if a supported browser lacks AVIF)
- [x] P0 Perceptual hash (pHash + dHash) and near-duplicate groups (`pixelarchive duplicates`, ≤ 10 bits)

**Safe compression**
- [x] P0 Archival mode: JPEG → JXL lossless (`--lossless_jpeg=1`); rebuild test by hash. PNG/TIFF/BMP → lossless JXL with pixel check
- [x] P0 Balanced and Aggressive modes (lossy JXL; aggressive also caps the long edge)
- [x] P0 Quality gate (SSIMULACRA 2, Python implementation: scaled view + full-res centre crop)
- [x] P1 Use `collections.quality_threshold` per collection (`collections create --quality-threshold`)
- [x] P0 Metadata diff check (EXIF, GPS, XMP, IPTC, ICC family); metadata copied with exiftool after lossy encodes
- [x] P0 Remove-originals policy: verify → trash (30 days) → purge, all audited; purge re-verifies the archival file; `trash restore` rebuilds purged JPEGs byte-exact
- [x] P0 `pixelarchive compress --dry-run` and `pixelarchive status` (savings so far)
- [x] P0 Fixity check job (daily via `io` workers, rolling by `fixity.interval_days`) + `pixelarchive fixity`; failures audited and logged
- [x] P1 Fixity alerts by email/webhook: once when a file starts failing (missing or changed) and when it passes again; Storage → Fixity lists failing files with Check again; banner for admins (ADR 0020)

**Web UI (CTP design)**
- [x] P0 Port CTP tokens, fonts, app shell, sidebar, top bar, toasts, command palette to Jinja (CTP files copied unchanged into `static/ctp/`)
- [x] P0 i18n setup (gettext, `en` + `ms`; `.po` read at start-up, `scripts/translations_ms.py`)
- [x] P0 Login (Argon2id, signed session cookie, CSRF) + first-run setup page + `pixelarchive users` CLI. Roles enforced on upload and job retry
- [x] P1 User management page (add with first password, change role, deactivate; last admin protected); password change under Account
- [x] P2 Sign out other sessions when a password changes; sign out all devices (user and admin, ADR 0024)
- [x] P2 Invitations with a one-time link, by email or copied (ADR 0024)
- [x] P2 Password reset link, from an admin or by email (ADR 0027)
- [x] P1 Limit wrong passwords on the sign-in page (ADR 0028)
- [x] P0 Upload page (drop zone, htmx progress, collection picker)
- [x] P1 Phone upload (camera button with `capture`, 48 px touch targets on coarse pointers) on the upload page
- [x] P0 Photo grid (justified rows, lazy, srcset, arrow keys, infinite scroll with Load more fallback) + sticky month headers
- [x] P0 Grid selection (tick, Space, Shift+click range, Esc clears) + bulk bar (add to album, remove from album, move to trash). Long grids use `content-visibility`
- [ ] P2 True DOM windowing for very long grids (now: off-screen months skip layout, nodes stay)
- [x] P0 Viewer with info panel (EXIF, files, sizes, downloads, history; ←/→, I, Esc)
- [x] P1 Viewer zoom (wheel at cursor, pinch, drag, double-click, +/−/0) and full screen (F) on `--viewer-bg`
- [x] P0 Metadata filters (year, month, date range, camera, orientation, resolution, type, collection, location, map area) with chips; shared by grid, viewer, timeline and map
- [x] P1 Album filter; albums page; album shown as a filtered grid with rename and delete; viewer lists albums and adds to one
- [x] P1 Place filters (country, city) with facets; viewer links place names
- [x] P0 Timeline view (months with sample strips, year jump list)
- [ ] P2 Group months in the display time zone (now UTC, same as the grid headers)
- [x] P0 Map view (Leaflet + markercluster vendored, tile URL in `map.tile_url`, "Show photos in this area" filter)
- [ ] P2 Draw a rectangle to filter (now: the visible map area)
- [x] P0 Duplicates page: pHash groups, best pick with reasons, keep ticked / keep all (decisions in `duplicate_reviews`), removed photos go to the asset trash and can be restored
- [x] P1 Side-by-side compare with synced zoom, plus a before/after slider and quality table (ADR 0017)
- [ ] P2 Compare two versions of one photo: difference heatmap and SSIMULACRA2
- [x] P1 Purge for trashed assets after `compression.trash_days` (daily maintenance job and `trash purge`); audit keeps file keys and hashes
- [x] P0 Storage dashboard + sidebar meter
- [ ] P2 Compression chart per collection (Chart.js from `static/vendor/`)
- [x] P0 Jobs page (status counts, failures, retry dead jobs, 5 s htmx polling)
- [x] P1 axe-core check in CI (0 violations) and a Playwright smoke test: `tests/a11y` visits every main page signed in and the public share pages, light and dark theme

**Release**
- [x] P0 README with screenshots and quick start; release workflow for the Docker image and PyPI (`docs/releasing.md`)
- [ ] P0 First public release: push a tag, make the ghcr.io package public, set up PyPI trusted publishing (owner)
- [x] P0 Backup and restore: checked, incremental, daily, across databases (ADR 0026)
- [ ] P2 Read the whole backup again on a schedule (now `pixelarchive backup verify` by hand)
- [ ] P2 Encrypted backups; backups to S3
- [ ] P2 arm64 image (now x86-64 only)

## Phase 2: AI search

- [x] P0 `Analyzer` protocol, registry (entry points), fake providers for tests
- [x] P0 Model worker: batching (`analysis.batch_size`), model kept loaded, device auto/cpu/cuda; `gpu` queue served by any worker, in-process in lite mode
- [x] P0 Embedding module (SigLIP 2 multilingual) + pgvector HNSW per model / numpy on SQLite (ADR 0007); `pixelarchive analyze`
- [x] P0 Caption module (Florence-2 base, local), short + detailed, English
- [x] P0 Malay captions: English captions translated locally with Helsinki-NLP/opus-mt-en-mul (Apache-2.0); opt-in (`analysis.caption_languages`), off by default for fair quality; run version records the languages ("2+ms")
- [x] P1 Batch size follows free memory; jobs of a killed worker are recovered (ADR 0025)
- [ ] P2 Unload idle models when another one needs the memory
- [ ] P1 Better Malay captions: a permissive model with good Malay (re-check licences; Mesolitica if it gets a licence)
- [ ] P1 Caption provider: Claude API / OpenAI-compatible endpoint (opt-in, shown as "sends data out")
- [x] P0 Object detection (RT-DETR v2) with boxes + confidence; objects become tags (Malay names for COCO labels)
- [ ] P1 Open-vocabulary detection (OWLv2 / Grounding DINO)
- [x] P1 Quality module (Laplacian sharpness, exposure, aesthetic from SigLIP prompts) → keep-best score, quality filter, viewer
- [ ] P2 Calibrate the aesthetic score on a real collection (prompt pair, spread 40)
- [x] P0 `search_doc` builder: file name, title, description, keywords, camera, place, collection, albums, month names (en + ms). Captions, tags, OCR, people join when those modules land
- [x] P0 Hybrid search: vector + full-text + RRF + filters + confidence floor (`/search`, `pixelarchive search`)
- [x] P0 Match reasons in results ("why this result")
- [x] P0 Search by image (upload, not stored) / "more like this"
- [x] P0 Embedding-based near-duplicate confirmation (cosine ≥ 0.95) + similar images
- [ ] P1 Calibrate `text_score_floor` for SigLIP 2 on a real collection (now 0.06; first benchmark suggested 0.05 from only 16 positives, kept 0.06)
- [ ] P2 Prune old analyses (retention setting)
- [x] P0 Viewer overlays (objects), provenance chips, inline caption/tag edit (source = human, locked)
- [x] P1 Saved searches + smart albums (search words and/or filters; open live)
- [x] P0 Benchmark Malay captions and Malay queries; decide on query translation (PRD open question 3): `pixelarchive benchmark`; Malay = English on SigLIP 2, no query translation
- [x] P0 `v0.2.0` (tagged 2026-12-09)

## Phase 3: Organisation features

- [x] P0 OCR module (Tesseract `msa+eng`), text boxes, overlay, "has text" filter, text in search, REST `text`
- [ ] P1 PaddleOCR provider as its own extra (better on photos of signs; large download)
- [x] P0 Roles (Admin, Curator, Contributor, Viewer) + album permissions (restricted albums, shared to view or edit; ADR 0010)
- [x] P0 Bulk bar: tag, album, re-run AI, delete, export
- [x] P1 Bulk bar: remove a tag, set compression mode (move to a collection, so its policy applies; a policy that deletes originals asks first; admins)
- [x] P0 Export: files + XMP sidecars + CSV manifest; Dublin Core; BagIt (zip, kept 7 days)
- [x] P0 REST API `/api/v1` + API keys with scopes + OpenAPI docs (people, concepts, groups, exports, jobs endpoints follow their features)
- [x] P0 Webhooks (HMAC signed, retries, delivery log)
- [x] P0 Re-index control: by module, outdated or all, library / album / selection, dry run with estimate (web, REST `/reindex`)
- [x] P1 Re-index scope by date or search result: dates, collection, album and a search (best 1000 results) on the AI re-index page; "Run AI again on these" from filtered Photos and Search
- [x] P1 Compare old vs new AI results before switching models: "Try on 8 photos first" on the AI re-index preview (captions, objects, text); trial runs are stored but never current (ADR 0021)
- [x] P0 Audit log page (filter by user, action, date; export CSV)
- [x] P0 **Chat with the archive** (LLM tool calling → search; any OpenAI-compatible API: DeepSeek, Ollama, …; only the question leaves the server, ADR 0011)
- [x] P0 **MCP server** (`search_assets`, `get_asset`, `similar_assets`, `list_albums`, `add_tags`, `create_album`; HTTP at `/mcp` and stdio)
- [x] P0 MCP `start_export` and REST `/exports`
- [x] P0 **Custom concepts** (few-shot trainer UI, logistic regression on embeddings, preview, apply; REST `/concepts`)
- [ ] P2 MCP tools for concepts (list, mark examples)
- [x] P1 Event detection; Events page with topics and caption highlights (ADR 0022)
- [ ] P2 Event summaries written by a language model (local models only: captions stay on the machine)
- [x] P1 Share links (expiry, password, watermark): album or chosen photos, ID numbers always hidden, optional face blur and JPEG download (ADR 0019)
- [x] P2 Share links: download all as one zip (ADR 0029)
- [ ] P2 Share links: create and list them over the REST API and MCP
- [ ] P1 OIDC SSO
- [x] P0 `v0.3.0`

## Phase 4: Faces & privacy

- [x] P0 Face module (opt-in): YuNet + SFace, clustering into people (ADR 0012; average linkage, not HDBSCAN)
- [x] P0 People page: name, merge, hide
- [x] P0 People: split a group, move faces, "not this person", "Who is this?" with suggestions
- [x] P0 Face filter in search; face overlays in viewer (P key) and people panel
- [x] P0 Turning the module off offers full face-data deletion (People page, `pixelarchive people purge`)
- [x] P0 People in REST (`/people`, `person` filter, faces in asset detail); names in the search text; MCP shares no faces or names
- [x] P1 Real-model face test with a public-domain fixture photo (`crew.jpg`, NASA; SFace and InsightFace)
- [x] P1 InsightFace as optional provider with non-commercial licence warning (`faces_provider = "insightface"`)
- [x] P1 Sensitive data detection: Malaysian IC and card numbers in OCR text (ADR 0013)
- [ ] P2 Sensitive data: number plates, minors (need models)
- [x] P1 Redaction on export (ID lines blacked out by default, faces pixelated on request); shares are user-to-user only
- [x] P1 Storage policy: exact originals removed by default; collection policy (mode, originals) in the UI (ADR 0014)
- [x] P1 Storage projections per policy; smaller viewing copies (2048 px, Q55) with a rebuild (ADR 0015)
- [ ] P1 Storage tiering: originals to cold S3 bucket (deferred: no third-party storage yet)
- [x] P0 `v0.4.0`

## Phase 5: Extras

- [ ] P2 Restoration derivatives: upscale (Real-ESRGAN), denoise, colourise, deskew
- [ ] P2 Split flatbed scans into separate photos
- [ ] P2 C2PA Content Credentials read + "likely AI-generated" flag
- [ ] P2 Auto PDF report for a period / event / album
- [ ] P2 Video support (keyframes, captions, transcripts)
- [ ] P2 Active learning from human corrections

## Open-source launch checklist

- [ ] Docs site (MkDocs Material): install, user guide, admin guide, API, writing an analyzer
- [ ] `docs/models.md`: every model, licence, size, VRAM, speed
- [ ] Demo dataset (CC0) + hosted demo (decide)
- [ ] Issue / PR templates, labels (`good first issue`, `module:ocr`, …)
- [ ] Announcement: README GIF, comparison table vs Immich/PhotoPrism (honest), blog post in EN + BM
