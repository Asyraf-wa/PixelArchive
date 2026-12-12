# 0018: Collection size limit

Status: Accepted (2026-12-12)

## Context

For organisations, storage is the main cost. Lossy modes save about 40% (balanced) to 65%
(aggressive) on phone JPEGs; most photos are only ever seen on screens, where the 2048 px
viewing copy is all anyone looks at. Shrinking the stored photo saves far more (a 12 MP
photo at 2048 px keeps about a quarter of its pixels), but the lost resolution can never
come back, and some photos (posters, crops, scanned documents) need it.

## Decision

- A collection may set a **maximum size (long edge)**: full size (default), 4000, 3000 or
  2048 px. It is set per collection, not per upload, so a library stays consistent and
  uploaders choose it by choosing the collection.
- **Lossy modes only** (balanced, aggressive). A shrunk photo saved losslessly is often
  bigger than the original JPEG, and archival means "nothing lost".
- Photos larger than the limit are shrunk before encoding; smaller ones are untouched.
  HEIC, WebP and AVIF, archived as they are otherwise, are re-encoded when over the limit.
- **The usual safety still applies**: the quality gate (SSIMULACRA2 against the original
  shrunk to the same size, so it measures compression loss), metadata copied and checked,
  and the original moved to trash, purged after `trash_days`. Turning a limit on or making
  it smaller needs the same confirmation as removing lossy originals.
- Changing the limit recompresses on "Apply": the original comes back from trash first
  (ADR 0015), so a limit can be raised again while the trash still holds it.
- The policy page shows projections for 3000 and 2048 px (estimated from each photo's size,
  bytes taken to fall a little slower than pixels) and a **preview**: the real compressor
  runs on the three largest photos with the settings in the form, and the compare view
  shows original against result, with sizes, quality score and pass or fail. Results stay
  in the work folder for a day; nothing is stored in the archive.

## Consequences

- Shrinking is irreversible once the trash is purged; the confirmation and preview are the
  guard. Photos in no collection are never shrunk.
- `files.width/height` of an archival copy are now its own size; `assets.width/height` stay
  the size as imported.
- The preview costs a compression run per sample photo the first time it is opened.
