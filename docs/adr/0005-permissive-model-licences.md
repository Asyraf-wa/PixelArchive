# 0005. Permissively licensed models by default

- Status: Accepted
- Date: 2026-12-09

## Context
PixelArchive is MIT. Popular choices like Ultralytics YOLO (AGPL-3.0) and InsightFace model weights (non-commercial) would stop organisations from using or redistributing PixelArchive freely.

## Decision
Default providers use Apache-2.0/MIT/BSD code and weights (e.g. SigLIP 2, RT-DETR/D-FINE, PaddleOCR, Tesseract, YuNet + SFace). Restricted models may exist only as optional providers that log a licence warning when enabled. `scripts/check_licences.py` runs in CI; model licences are listed in `docs/models.md`.

## Consequences
- Anyone can deploy PixelArchive commercially without surprises.
- Some defaults may trail the state of the art; the provider interface lets users swap in better models they are licensed to use.
