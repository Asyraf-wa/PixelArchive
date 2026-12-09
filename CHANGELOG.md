# Changelog

All notable changes to PixelArchive. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/);
versions follow [Semantic Versioning](https://semver.org/) (pre-1.0: minor versions may break things).

## [0.2.0] - 2026-12-09

AI search and understanding (Phase 2). Everything runs on the machine; no photo leaves it.
Works on a CPU; a GPU only makes it faster.

### Added
- **Search** (`/search`, `pixelarchive search`): hybrid of full-text (file name, title,
  keywords, camera, place, albums, captions, tags, month names in English and Malay) and visual
  search with SigLIP 2, fused with Reciprocal Rank Fusion. Every result says why it matched.
- **More like this** in the viewer, and **search with a picture** (the upload is not stored).
- **Objects**: RT-DETR v2 finds COCO's 80 objects; they become tags with Malay names, and
  boxes can be shown over the photo (O key).
- **Captions**: Florence-2 writes a short and a detailed English caption.
- **Malay captions** (opt-in): machine translation with OPUS-MT, labelled "Machine
  translated" with the English original, never indexed for search.
- **Tags and captions by people**: edit captions, add and remove tags; people's words win over
  AI output and are never touched by re-analysis. Provenance chips show AI or Person.
- **Quality score**: sharpness, exposure and an aesthetic score from the embeddings; used to
  keep the best of near-duplicates and as a library filter.
- **Smart albums**: save search words and/or filters as an album that fills itself.
- Near-duplicates are confirmed with embeddings (cosine ≥ 0.95), not hashes alone.
- `pixelarchive analyze`, `search-index` and `benchmark` (search quality per language).
- Analyzer plug-ins through the `pixelarchive.analyzers` entry point; fake providers for tests.

### Changed
- AI results are append-only: every run is kept and only the current one is used (ADR 0006).
- The dev worker also serves the model queue (`gpu`), which runs on the CPU when there is no GPU.
- Full-text prefix matching ("kuala lum") applies to last words of 4 letters or more, so short
  words match whole ("cat" no longer finds "eye-catching").

### Notes
- The `ai` extra installs CPU PyTorch. Model weights (about 2.6 GB with every module, the optional translator included) download
  once into `<library>/models`; later loads never touch the network.
- Benchmark on a small real library: Malay and English queries scored the same (recall@5 0.88,
  MRR 1.00), so queries are not translated before search (PRD open question 3).

## [0.1.0] - 2026-12-09 (not tagged)

Archive foundation (Phases 0 and 1): ingest with metadata and renditions, safe JPEG XL
compression with a quality gate, web UI (grid, viewer, timeline, map, filters, albums, upload,
duplicate review, trash), users and roles, background jobs, audit log, Docker and lite (SQLite)
mode.

[0.2.0]: https://github.com/Asyraf-wa/PixelArchive/releases/tag/v0.2.0
