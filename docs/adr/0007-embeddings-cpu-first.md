# 0007. Embeddings first, CPU-capable, brute-force vectors on SQLite

- Status: Accepted
- Date: 2026-12-09

## Context
Phase 2 brings AI search. Many people who run PixelArchive (and the first test machine) have no
GPU and a few GB of RAM. Captions from a vision-language model are slow on a CPU; image/text
embeddings are not. ADR 0002 planned sqlite-vec for vectors in lite mode, which needs a loadable
SQLite extension and integer row ids mapped to our UUIDs.

## Decision
- The first AI slice is embeddings (SigLIP 2, Apache-2.0, multilingual) plus hybrid search.
  Captions and detection come in later slices.
- The `ai` extra installs PyTorch from the CPU wheel index, so the default image stays small.
  A GPU image swaps the index. Model work runs on the `gpu` job queue, which simply means "model
  work": any worker can serve it, and lite mode (`serve` on SQLite, `process`, `analyze --now`)
  runs it in-process.
- Vectors live in one `embeddings` table with no fixed dimension. PostgreSQL gets a partial HNSW
  index per model, cast to that model's dimension. SQLite uses numpy brute force over a cached
  matrix instead of sqlite-vec (about 20 ms per query for 50,000 photos at 768-d).
- Full text uses `to_tsvector('simple')` with a GIN index on PostgreSQL and FTS5 on SQLite;
  'simple' means no stemming, so Malay and English words match as typed.
- Results from vector and text search are fused with Reciprocal Rank Fusion; every hit carries
  its reasons. Text-to-image matches below a per-model floor are dropped.

## Consequences
- Search works without the `ai` extra (words only) and gets better when it is installed.
- The web process loads the embedder on the first visual search (about 1.5 GB of RAM for the
  base model). Small machines should keep the model worker and the web app on one process, or
  pick the base model.
- If SQLite libraries grow past ~100,000 photos, revisit sqlite-vec behind `services/search/vectors.py`.
