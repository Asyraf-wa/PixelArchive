# 0015: Smaller viewing copies, storage projections, and restoring originals before a lossy switch

Status: Accepted (2026-12-11)

## Context

With originals removed when the archival copy rebuilds them (ADR 0014), the previews became
a large share of what is left: the 2560 px AVIF viewing copy at Q60 was about 10% of the
original's size. Admins choosing a policy also had to guess what each choice would cost.
And a collection switched from archival to a lossy mode after its originals were removed
would have replaced its only exact copy at once, skipping the trash period.

## Decision

- **Viewing copies default to 2048 px at AVIF Q55** (`media.access`, `media.access_quality`).
  Measured on 7 photos: 38% smaller than 2560 px at Q60 (Q50 would be 54% smaller, but
  artefacts show when zooming in). Full detail stays in the archival copy.
- A rendition's storage key names its settings (`<sha>.access-2048q55.avif`). Out-of-date
  renditions are found with a query; `pixelarchive renditions` and "Rebuild previews" on the
  Storage page queue `asset.renditions` jobs. They render from the original when it is kept,
  otherwise from the archival JPEG XL (libvips decodes it; EXIF orientation is applied). The
  new bytes are written under the new key before the File rows switch, and the old bytes are
  deleted only afterwards, so a crash never leaves a row pointing at changed bytes.
- **Projections** on the policy page: storage for the collection under four policies
  (archival keeping originals, archival removing them, balanced, aggressive), once the
  trash is purged. The current policy and lossless archival are measured from stored
  files; lossy modes are estimated with ratios measured on real JPEGs (balanced 0.58,
  aggressive 0.33 of the original) and marked "~". Where a lossless copy exists the
  estimate scales from its size instead (balanced ≈ 0.58/0.85 of it), because scans and
  PNGs shrink far more than JPEGs and their lossless size already shows it. The Storage table shows how much each
  collection could free with nothing lost.
- **Before compressing a photo whose original was removed**, the original is restored
  (from trash, or rebuilt byte for byte from the JPEG XL) and the normal path runs: the new
  archival copy is verified, then the original goes to trash again for the trash period.
  When it cannot be rebuilt exactly (purged, pixels-only proof), the photo is left as it is.

## Consequences

- Existing previews stay as they were until an admin rebuilds them; the Storage page says
  how many and how large.
- OCR reads the viewing copy: small text on 2560 px scans may read slightly worse at 2048
  px. Archives that need it can raise `media.access` and rebuild.
- Projections for lossy modes are estimates; scans and PNG/TIFF compress very differently
  from phone JPEGs.
