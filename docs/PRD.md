# Product Requirements: PixelArchive

> v0.1 · 2026-12-09 · Draft · **PixelArchive** ([github.com/Asyraf-wa/PixelArchive](https://github.com/Asyraf-wa/PixelArchive)). Licence: MIT.
> Related: [ARCHITECTURE.md](ARCHITECTURE.md) · [DESIGN.md](DESIGN.md) · [../TODO.md](../TODO.md) · [../AGENTS.md](../AGENTS.md)

## 1. Summary

PixelArchive is an open-source, self-hosted **digital image archive** for organisations and individuals. It makes image collections **small** (safe, verified compression), **findable** (AI captions, objects, OCR, faces and semantic search on top of metadata filters) and **trustworthy** (audit log, fixity checks, versioned AI results, standard metadata export).

It ships as one Python core with two front doors: a **CLI** for scripts and single users, and a **web app + REST API + MCP server** for teams.

## 2. Problem

- Organisations (government departments, agencies, NGOs, companies, museums, libraries, media units) collect thousands of event, field and documentation photos a year. They sit in shared drives with names like `IMG_4821.JPG`. Nobody can find "the photo of the minister at the 2023 launch with the banner".
- Storage grows fast. Originals from modern phones and cameras are 5–25 MB each, and nobody dares to compress them because nobody can prove the result is safe.
- Photo apps for consumers (Google Photos, Immich, PhotoPrism) solve search for families, but not archive needs: OCR on documents and posters, audit trails, re-processing when AI models improve, standard metadata (XMP/IPTC/Dublin Core), redaction of sensitive data, and integration with other systems.

## 3. Positioning

| | Consumer photo apps (Immich, PhotoPrism) | **PixelArchive** |
|---|---|---|
| Main user | Family, personal backup | Organisation archive (individuals also supported) |
| Compression | None | Verified compression with a quality gate, optional removal of originals |
| OCR | None or limited | First class (receipts, posters, slides, scans, screenshots) |
| AI results | Overwritten silently | Versioned per model, re-analyse on demand, human corrections protected |
| Metadata | Database only | Written back to XMP sidecars / IPTC; Dublin Core and BagIt export |
| Integrity | — | SHA-256 fixity checks, audit log |
| Integration | Limited API | REST API, signed webhooks, MCP server, CLI |
| Privacy | — | Face module opt-in, sensitive data detection and redaction on export |

## 4. Users

| Persona | Needs |
|---|---|
| **Archivist / curator** (primary) | Ingest batches, fix captions and tags, group duplicates, export collections, prove nothing was lost |
| **Staff searcher** | Find a photo fast with words, filters, or "photos like this one" |
| **Admin / IT** | Deploy on own server with GPU, control storage use, users and roles, plug into other systems |
| **Developer / integrator** | REST API, webhooks, CLI in scripts, MCP for AI agents |
| **Individual** | Run it on a PC or NAS, CLI or web, lighter module set |

## 5. Goals and non-goals

**Goals**

1. Cut storage of a typical JPEG collection by **≥ 20% with zero loss** (JPEG XL lossless transcode), and by **≥ 60%** in visually lossless mode, with every file passing an automated quality gate.
2. A staff member finds a target photo in **under 30 seconds** using text + filters.
3. Every AI result can be traced to the model, version and settings that produced it, and re-run.
4. Each module (captions, objects, OCR, faces, …) can be turned off; the core runs without a GPU.
5. Bilingual from day one: UI, captions and search in **English and Bahasa Melayu**.

**Non-goals (v1)**

- Video (planned later, see §8).
- Photo editing beyond restoration derivatives.
- Mobile apps (the web app is responsive; a phone upload page is in scope).
- Social or public gallery features.
- Cloud SaaS hosting. PixelArchive is self-hosted.

## 6. Feature requirements

Priority: **P0** must have for the phase, **P1** should have, **P2** nice to have. Phase numbers match [TODO.md](../TODO.md).

### 6.1 Ingest & storage (Phase 1, P0)

- Ingest from a folder (CLI), browser upload (drag and drop, phone upload page), and **watch folders**.
- Supported input: JPEG, PNG, HEIC/HEIF, TIFF, WebP, AVIF, JPEG XL, common RAW formats (read-only, archived as is).
- Content-addressed storage by SHA-256; exact duplicates are detected at ingest and never stored twice.
- Storage backends: local disk, S3-compatible (MinIO, Backblaze B2, AWS S3).
- Albums and collections; an asset can be in many albums.

### 6.2 Safe compression (Phase 1, P0)

Three modes, set per collection:

| Mode | Method | Original |
|---|---|---|
| **Archival** (default) | JPEG → JPEG XL lossless transcode (bit-exact reversible); other formats → lossless JXL | Can be rebuilt byte for byte, so it is safe to remove |
| **Balanced** | Visually lossless JXL or AVIF | Kept, or removed after the quality gate passes, if the policy allows |
| **Aggressive** | Smaller lossy JXL/AVIF with max dimension cap | Removed after the quality gate passes, if the policy allows |

Requirements:

- **Quality gate:** after encoding, decode again and measure SSIMULACRA 2 (or Butteraugli). Reject below the collection's threshold and keep the original.
- **Metadata preserved:** EXIF, GPS, XMP, IPTC and ICC profile are copied and checked field by field.
- **Originals the archival copy rebuilds exactly are removed by default** (ADR 0014); removing originals in a lossy mode is opt-in per collection and must be confirmed. Either way it goes through: verify → move to **trash (default 30 days)** → purge. Every step is written to the audit log.
- Access copies for browsers (AVIF/WebP) and thumbnails are generated separately from the archival file.
- **Storage dashboard:** bytes before and after, saved per collection, projected savings for pending items.

### 6.3 Metadata (Phase 1, P0)

- Read all EXIF/XMP/IPTC (exiftool): date taken, camera/device, lens, exposure, orientation, resolution, GPS, author, copyright.
- Offline reverse geocoding (country, state, city) from GPS.
- Write captions, tags, people and locations back to **XMP sidecars** (and optionally embedded IPTC on export), so data survives outside PixelArchive.

### 6.4 Duplicates & near-duplicates (Phase 1 P0 for exact and perceptual hash; Phase 2 P0 for embedding-based)

- Exact (SHA-256), near-duplicate (perceptual hash) and similar (embedding) groups, built at ingest.
- **Keep best** suggestion scored by resolution, sharpness, exposure, file size and metadata completeness.
- Actions: keep best and archive the rest, keep all, merge metadata into the kept asset.

### 6.5 AI analysis (Phase 2, P0 unless noted)

All modules can be turned on or off, run on GPU or CPU, and save results **with model name, version, parameters and confidence**.

| Module | Output |
|---|---|
| **Embedding** | Image vector for semantic search, similar images, near-duplicates, custom concepts |
| **Caption** | Short and detailed description, English and Malay |
| **Object detection** | Labels with bounding boxes and confidence; optional open-vocabulary detection (P1) |
| **OCR** (Phase 3) | Text with boxes and language; Malay and English |
| **Quality score** (P1) | Blur, exposure, aesthetic score |
| **Faces** (Phase 4, opt-in) | Face detection, clustering into people, naming, merge/split |

Providers can be swapped: local models (default) or external APIs (e.g. Claude) for captions, set by the admin. Face data is never sent to an external API.

### 6.6 Search & filter (Phase 2, P0)

- One search box that combines: **semantic** (vector), **keyword** (caption, OCR, tags, filenames, full-text) and **filters**.
- Filters: date range, camera/device, orientation, resolution, file type, album, location, person, object, tag, has text, duplicate status, **minimum confidence**.
- Search by image (upload or "more like this").
- Saved searches and smart albums.
- Results explain why they matched (caption hit, OCR hit, object, similarity score).

### 6.7 Timeline & map (Phase 2, P0)

- Timeline grouped by year / month / day from the EXIF date, with a scrubber.
- Map view with clustered pins from GPS; draw an area to filter.

### 6.8 Batch actions, export, API & webhooks (Phase 3, P0)

- Bulk select: add/remove tags, move to album, re-run AI, set compression mode, delete, export.
- Export: original or archival file, access copy, with XMP sidecars, CSV manifest, **Dublin Core** and **BagIt** packages.
- REST API (OpenAPI), API keys with scopes.
- Webhooks signed with HMAC: `asset.ingested`, `analysis.completed`, `duplicate.detected`, `export.ready`, `fixity.failed`, …

### 6.9 Audit log & re-index control (Phase 3, P0)

- Audit log for every change: who, what, when, before/after (ingest, edit, delete, compression, export, role change).
- **Re-analyse** by module, model version, album, date or search result, with a **dry run** that shows count and estimated time first.
- **Human corrections are never overwritten** by re-analysis.
- Compare old vs new AI results before accepting a model change (P1). Done: a trial on a few sample photos, shown side by side (ADR 0021).

### 6.10 Identity features ("wow")

| Feature | Phase | Priority |
|---|---|---|
| **Chat with the archive**: natural language turned into search + filters, answers with photos and reasons | 3 | P0 |
| **MCP server**: AI agents search and manage the archive | 3 | P0 |
| **Custom concepts (few-shot)**: mark 10–20 examples ("our logo", "department uniform"), train a small classifier on embeddings in seconds, apply to the whole archive | 3 | P0 |
| **Event detection**: group by time + place + content ("Sports Day, 12 Mar 2024, 148 photos") with an AI summary | 3 | P1 |
| **Sensitive data detection & redaction**: IC numbers, number plates, children's faces, documents; auto-blur on export and share | 4 | P1 |
| **Fixity checks**: scheduled SHA-256 verification; alerts on corruption | 1 | P0 |
| **Restoration** of old scans: upscale, denoise, colourise, deskew, split flatbed scans (as derivatives) | 5 | P2 |
| **C2PA / provenance**: read Content Credentials, flag likely AI-generated images | 5 | P2 |
| **Auto report**: PDF of selected photos with captions for a period or event | 5 | P2 |
| **Storage tiering**: originals to cold storage, compressed copies on fast storage | 4 | P1 |

### 6.11 Users & access (Phase 3, P0)

- Roles: **Admin**, **Curator** (edit), **Contributor** (upload), **Viewer**.
- Album-level permissions; share links with expiry and optional watermark.
- Single-user mode for individuals (no login on localhost, configurable).
- SSO via OIDC (P1).

## 7. Non-functional requirements

| Area | Requirement |
|---|---|
| Scale | v1 tuned for 1k–100k assets; design must not block 1M+ (pgvector HNSW, batched jobs) |
| Ingest speed | Core pipeline (hash, metadata, thumbnails) ≥ 5 images/s on 8 CPU cores; AI pipeline ≥ 3 images/s on one consumer GPU (12 GB) |
| Search | p95 < 500 ms for combined search at 100k assets |
| Lite mode | Runs on SQLite with core only on a laptop, no GPU, `pip install`/`uvx` |
| Reliability | Every job is retryable and idempotent; a crash never loses an original |
| Privacy | All AI runs locally by default; external providers are opt-in per module; face module opt-in; full face data deletion |
| Compliance | Designed to help with PDPA 2010 (Malaysia) and GDPR: data export, deletion, audit |
| Accessibility | WCAG 2.2 AA (see [DESIGN.md](DESIGN.md)) |
| i18n | English and Bahasa Melayu for UI; captions and search in both |
| Licensing | Project MIT. Dependencies and default models must allow MIT distribution (no AGPL/GPL code; non-commercial models only as opt-in providers with a warning) |
| Portability | Metadata always exportable; no lock-in |

## 8. Later (not v1)

Video (keyframes, captions, transcripts), document PDFs, federated search across instances, mobile app, active learning from corrections, plugin marketplace.

## 9. Success metrics

- Storage saved per collection (target ≥ 20% lossless, ≥ 60% balanced).
- Median time to find a known photo (target < 30 s), measured in usability tests.
- Search click-through on the first results page ≥ 70%.
- Zero data loss incidents (fixity failures not caused by hardware).
- Open source: 500 GitHub stars and 10 outside contributors within 12 months of the first release.

## 10. Open questions

1. ~~Final project name~~ Decided 2026-12-09: **PixelArchive** (PyPI `pixelarchive` free; GitHub `Asyraf-wa/PixelArchive`).
2. Default caption model: local VLM size vs quality on a 12 GB GPU; benchmark Malay output.
3. ~~Is Malay embedding search good enough with multilingual SigLIP, or do we translate queries to English first?~~ Decided 2026-12-09: no query translation. On the first benchmark (`pixelarchive benchmark`), Malay and English queries scored the same with SigLIP 2 (recall@5 0.88, MRR 1.00). Re-run the benchmark on bigger libraries.
4. Should "Aggressive" mode be hidden behind an admin setting?
5. Hosted demo instance for the open-source launch?
