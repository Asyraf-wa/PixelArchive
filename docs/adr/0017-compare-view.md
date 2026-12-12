# 0017: Compare view

Status: Accepted (2026-12-12)

## Context

People keep asking "which of these is better?": two shots from a burst, two scans of the
same print, a photo found twice in different sizes. The duplicates page picks a "Best" by
resolution and sharpness, but there was no way to look at the photos together, and the
quality scores missed common faults: a portrait with a soft background scored as blurry,
and noise and heavy JPEG compression were not measured at all.

## Decision

- A **compare page** (`/compare?ids=…`) takes two to four ready photos. It opens from the
  grid's bulk bar (two to four ticked), from each group on the Duplicates page and from the
  viewer ("Compare with next photo", since burst shots sit next to each other).
- Two views share one zoom and pan state, so the same detail stays in view on every photo:
  - **Slider** (default for two photos): both photos in one frame, a draggable divider
    shows the left photo on one side and the right on the other. The divider is a keyboard
    slider (arrows, Home, End); 1 and 2 show one photo; X flickers between them. With three
    or four photos the left and right photo are picked from lists. Photos of different
    shapes get a note that the halves may not line up.
  - **Side by side** (default for three or four).
  "Full size" swaps in the original where the browser can show it (JPEG, PNG, WebP, GIF,
  AVIF; a removed JPEG original is rebuilt from the archival JPEG XL).
- A **quality table** below, loaded after the photos (skeleton first), marks the best value
  per row with a "Best" badge (icon and text, not colour alone) when one stands out.
- The basic quality analyzer adds two measures (model version 2; details only, so no
  migration):
  - **Subject sharpness**: Laplacian sharpness of the sharpest tenth of a 6 × 6 tile grid.
  - **Noise**: Immerkaer's fast estimate on the flatter half of the picture, in 8-bit levels.
  The overall score is unchanged, so existing rankings do not move.
- **JPEG quality** is estimated from the luminance quantisation table (nearest IJG quality),
  read at compare time from the original or the original rebuilt from JPEG XL.
- Photos analysed before version 2 are measured on the fly from the same 1024 px rendition,
  so the table works before re-analysis. Comparing writes nothing (no audit entry needed).

## Consequences

- Bumping the analyzer version makes quality due again for every photo on the next
  `pixelarchive analyze`; it is numpy only and quick.
- Rebuilding a removed JPEG original for its quality number costs a `djxl` run per photo
  when the table loads.
- A difference heatmap and a perceptual distance (SSIMULACRA2) between two versions of one
  photo are left for a later slice.
