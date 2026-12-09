# Test image sources

No binary images are stored in git. Tests generate their pictures at run time with libvips
(`tests/fixtures/images.py`: gradients plus blurred noise) and set metadata with exiftool, so
there is nothing to license.

If a real photo is ever needed (e.g. a camera RAW sample), it must be CC0 or public domain,
under 200 KB, and listed here:

| File | Source | Licence | What it tests |
|---|---|---|---|
