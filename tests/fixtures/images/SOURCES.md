# Test image sources

Most tests generate their pictures at run time with libvips (`tests/fixtures/images.py`:
gradients plus blurred noise) and set metadata with exiftool, so there is nothing to license.
Face models need real faces, so one real photo is stored.

If a real photo is ever needed (e.g. a camera RAW sample), it must be CC0 or public domain,
under 200 KB, and listed here:

| File | Source | Licence | What it tests |
|---|---|---|---|
| `crew.jpg` (960 × 300, 105 KB) | Top band of the 960 px Commons thumbnail of [Expedition 66 crew portrait](https://commons.wikimedia.org/wiki/File:Expedition_66_crew_portrait.jpg), NASA/JSC photo iss066-s-002 (2021); cropped, metadata stripped | Public domain: work of NASA, a US federal agency (PD-USGov-NASA). NASA insignia may not be used to imply endorsement. | Real face models: seven faces found, different people kept apart, the same people matched at another scale (`test_models.py`, slow) |
