# CTP-Theme assets

Copied unchanged from [CTP-Theme](https://github.com/Asyraf-wa/CTP-Theme) (`assets/`), the design
system PixelArchive follows (see `docs/DESIGN.md`). Keep these files identical to upstream so
updates are a plain copy; put PixelArchive-specific styles and scripts in `../css/archive.css`
and `../js/archive.js`.

| File | Upstream | Licence |
|---|---|---|
| `css/tokens.css`, `css/app.css`, `js/app.js` | `assets/css/`, `assets/js/` | CTP-Theme (same author as PixelArchive). **Needs an explicit open-source licence upstream before a public release.** |
| `css/fonts.css`, `fonts/*.woff2` | `assets/css/fonts.css`, `assets/fonts/` | Inter and Titillium Web: SIL Open Font License 1.1 (`fonts/LICENSE-*.txt`) |
| Icons in `pixelarchive/web/icons.py` | `includes/icons.php` (Lucide) | ISC (`LICENSE-Lucide.txt`) |

Other vendored files (`../vendor/`): htmx 2.0.4 (0BSD), Leaflet 1.9.4 (BSD-2-Clause), Leaflet.markercluster 1.5.3 (MIT). Licence texts sit next to each file.
