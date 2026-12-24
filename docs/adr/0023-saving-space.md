# 0023. Saving space: JPEG XL for storage, JPEG and WebP for sending out

- Status: Accepted
- Date: 2026-12-24

## Context
Archival mode keeps every byte, so it saves only about 15% on phone JPEGs. Some organisations
prefer small files at good quality, and asked for WebP. The balanced and aggressive modes
already did this, but were hard to find, did not exist for photos in no collection, and
exported `.jxl` files that many programs cannot open.

We compared the formats on three phone photos scaled to 2.5 MP. Sizes are shares of the same
photo as JPEG at quality 92, at a similar SSIMULACRA2 score:

| Score | WebP | AVIF | JPEG XL |
|---|---|---|---|
| about 72 | 35-60% | 32-49% | 27-45% |
| about 80 | 54-80% | 44-73% | 36-63% |

A small sample, but the order was the same for every photo. WebP is also limited to 8 bits
and 16383 px per side.

## Decision
- **JPEG XL stays the only format we store.** WebP would be larger at the same quality.
- **JPEG and WebP are made on request** for exports and single downloads: full size, sRGB,
  upright, metadata kept (quality 92 and 90). An original that already has the format goes
  out byte for byte. RAW files and animations go out as stored; a photo too large for WebP
  becomes a JPEG. Stored files are checked against their checksum first.
- "As stored" remains the default for exports: conversion is lossy, and the receiver of an
  archival export should get the real file.
- **One default policy for photos in no collection**, kept in the `settings` table under
  `compression.default` and edited on the same page as a collection's. Unset means archival
  with `compression.remove_originals`, as before. The same confirmation protects original
  pixels, also when photos are moved out of a collection.
- The modes are named by what they do, with the size of a typical 5 MB photo.

## Consequences
- Changing the default does not touch existing photos unless "Apply" is ticked.
- Once set in the UI or CLI, the default wins over `compression.remove_originals`.
- Converting takes a few seconds per large photo, on the server that answers the request.
