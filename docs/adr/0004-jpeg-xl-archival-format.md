# 0004. JPEG XL lossless as the default archival format

- Status: Accepted
- Date: 2026-12-09

## Context
Most collections are JPEG. Users want to save storage, and may remove originals, but archives must not lose data.

## Decision
Default compression mode "archival": JPEG → JPEG XL with lossless JPEG transcoding (`cjxl --lossless_jpeg=1`), about 20% smaller and rebuildable to the exact original bytes. Before an original can be removed we rebuild it and compare SHA-256. Lossy modes (balanced, aggressive) are opt-in per collection and gated by SSIMULACRA 2. Browsers get separate AVIF/WebP access copies.

## Consequences
- Safe savings by default; "remove originals" can be honest about being reversible.
- Depends on libjxl tools in the image; JXL is not shown in every browser, hence access copies.
- Savings are smaller than lossy formats; users who want more must choose a lossy mode knowingly.
