# Design System: PixelArchive

> v0.1 · 2026-12-09 · Based on **[CTP-Theme DESIGN.md v1.2](https://github.com/Asyraf-wa/CTP-Theme/blob/main/docs/DESIGN.md)** (sidebar app shell, soft cards, one accent, dark plum-charcoal neutrals, green accent by default). This file keeps CTP's tokens and rules and adds what an image archive needs: photo grid, viewer, filters, AI overlays, duplicates, timeline and map.
> **Rule:** when this file is silent, CTP-Theme's DESIGN.md wins. When the two disagree, this file wins for PixelArchive.

## 1. Foundations

| Item | Decision |
|---|---|
| Stack | **Jinja2 templates + plain CSS + vanilla JS + HTMX**, served by FastAPI. No build step, no framework (same spirit as CTP's "plain PHP includes"). Chart.js 4.4.1 on chart pages only, Leaflet on the map page only. |
| Porting CTP | CTP PHP helpers become Jinja macros in `web/templates/_macros/`: `icon('name')`, `brand_logo()`, `brand_mark()`, `empty_state()`, `badge()`, `flash()`. `__()` becomes `_()` (gettext). |
| Font | **Inter** 400/500/600/700 for everything; body −0.005em, headings −0.02em. **Titillium Web 700** for the logo wordmark only. Self-hosted in `static/fonts/`. |
| Icons | Lucide, inlined SVG via `icon('name')` |
| Themes | **Dark (default)**, Light, System. `localStorage`, `<html data-theme="…">` set before paint |
| Accents | **Green (default)**, Teal, Blue, Violet, Amber, Rose. `<html data-accent="…">` |
| Contrast | WCAG 2.2 AA: text ≥ 4.5:1; form borders, large text and UI marks ≥ 3:1 |
| Languages | English and Bahasa Melayu. All text through `_()`. No text in images. |

**Why dark by default works here:** photos are the content. The low-chroma plum-charcoal canvas lets colour photos stand out and keeps the UI quiet. Never put an accent colour behind a photo.

## 2. Colour tokens

Taken unchanged from CTP into [`src/pixelarchive/web/static/css/tokens.css`](../src/pixelarchive/web/static/css/tokens.css). Components use `var(--token)` only.

| Token | Dark | Light | Used for |
|---|---|---|---|
| `--background` | **`#151219`** | `#F4F2F6` | Page canvas |
| `--card` | **`#1E1B20`** | `#FFFFFF` | Cards, sidebar, top bar, menus, dialogs, filter panel |
| `--surface-2` | `#19161C` | `#FAF9FB` | Table header, inset boxes, photo tile placeholder |
| `--hover` | `#262229` | `#F4F2F6` | Hover on rows and menu items |
| `--muted` | `#29252D` | `#EFECF2` | Secondary buttons, chips, skeletons |
| `--foreground` | `#EFEBF3` | `#1E1B20` | Main text |
| `--muted-foreground` | `#ABA3B4` | `#5D5668` | Descriptions, hints, labels, EXIF values |
| `--border` | `#2D2832` | `#E6E2EA` | Decorative dividers |
| `--line-strong` | `#3D3744` | `#D3CDD9` | Outline buttons, hovered borders |
| `--input` | `#6F6779` | `#847C8E` | Form field borders |
| `--primary` | `#34D399` | `#047857` | Primary buttons, links, focus ring, active bar, selection ring |
| `--primary-foreground` | `#022C22` | `#FFFFFF` | Text on primary |
| `--brand-soft` / `-foreground` | `#182A25` / `#6EE7B7` | `#E7F8F0` / `#065F46` | Active nav, selected chips, selection count bar |
| `--success` | `#4ADE80` | `#166534` | Fixity OK, quality gate passed, job done |
| `--warning` | `#FACC15` | `#854D0E` | Low confidence, original in trash, needs review |
| `--danger` | `#F87171` | `#B91C1C` | Errors, destructive buttons, fixity failed |
| `--info` | `#60A5FA` | `#1D4ED8` | Job running, AI-generated label |
| `--chart-1…5` | `#3987E5` `#D95926` `#199E70` `#C98500` `#D55181` | `#2A78D6` `#EB6834` `#1BAF7A` `#EDA100` `#E87BA4` | Chart series, fixed order |

Accent table and the checked contrast numbers: see CTP §2. Do not add new colours; if a new meaning is needed, reuse a status token with an icon and label.

### PixelArchive-only tokens (derived, no new hues)

| Token | Value | Used for |
|---|---|---|
| `--overlay-scrim` | `rgb(0 0 0 / 0.55)` both themes | Behind text on top of photos (tile captions, viewer controls) |
| `--bbox-stroke` | `var(--primary)` | Object/OCR/face boxes on the viewer; 2px, with a 1px `#000` outer stroke so it shows on light and dark photos |
| `--bbox-label-bg` | `var(--card)` | Label chip on a bounding box |
| `--viewer-bg` | `#0B090D` both themes | Full-screen viewer background (darker than `--background`, neutral for judging photos) |

## 3. Geometry & elevation

Same as CTP: card radius 14px (`--radius`); buttons/inputs 10px, height 36px (sm 30, lg 42); menu items 8px, badges 7px; shadows `--shadow-xs` / `-md` / `-lg`; 24px page padding and grid gap (16px on phones); 20px card padding.

PixelArchive additions:

| Item | Value |
|---|---|
| Photo tile radius | 10px (`--radius-md`); no border, `--surface-2` placeholder |
| Photo grid gap | 4px (dense), 8px (comfortable). Not the 24px card gap: photos read as one wall |
| Tile sizes | S 120px · M 180px (default) · L 260px row height (justified rows) |
| Selection ring | 3px `--primary` inset + check circle top-left |

## 4. Layout

```
┌────────────┬──────────────────────────────────────────────────────────┐
│ </> PIXEL… │ [▤] Library / Album  [🔍 Search photos, text, people… ⌘K] 🔔 🌙 (AW)│
│            ├──────────────────────────────────────────────────────────┤
│ LIBRARY    │ [Year ▾] [Camera ▾] [Person ▾] [Collection ▾] [More filters (1)] │ ← filter bar
│ ▌Photos    │ [2023 ×] [Canon ×] [has text ×]                           │ ← chips
│  Timeline  │ ┌──────────────────── photo grid ──────────────────────┐ │
│  Map       │ │ March 2024 · 148                                     │ │
│  Albums    │ │ ▢▢▢▢▢▢▢▢▢▢▢▢▢▢▢▢▢                                    │ │
│  People    │ │ ▢▢▢▢▢▢▢▢▢▢▢▢                                         │ │
│  Events    │ │ February 2024 · 62                                   │ │
│ CURATE     │ │ ▢▢▢▢▢▢▢▢▢▢▢▢▢                                        │ │
│  Duplicates│ └──────────────────────────────────────────────────────┘ │
│  Review    │ ┌ 12 selected  [Tag] [Album] [Re-run AI] [Export] [⋯] ✕ ┐  │ ← bulk bar (sticky bottom)
│  Concepts  │                                                           │
│ SYSTEM     │                                                           │
│  Jobs      │                                                           │
│  Audit log │                                                           │
│  Settings  │                                                           │
│ [Storage ▓▓░ 41% saved]                                                │
└────────────┴──────────────────────────────────────────────────────────┘
```

- App shell, sidebar (256px / 64px collapsed / drawer < 1024px), top bar and footer exactly as CTP §4.
- **Photo pages break the 1440px content limit**: the grid uses the full width beside the sidebar. Text pages (settings, audit, jobs) keep 1440px.
- **Filters**: one row above the grid, so photos keep the full width. Year, camera, person and collection apply as soon as they are chosen with a pointer; with the keyboard an "Apply" button appears instead (arrow keys change a closed select step by step). The rest is in a "More filters" panel with its own "Apply"; its button shows how many are active. Below 768px everything is behind one "Filters" button.
- **Sidebar storage meter** (CTP's storage slot) shows space saved by compression, with bytes in a tooltip.
- Sidebar groups: **Library** (Photos, Timeline, Map, Albums, People*, Events), **Curate** (Duplicates, Review, Concepts), **System** (Jobs, Audit log, Settings). *People only shows when the face module is on.

## 5. Components

CTP components (toast, command palette, notifications, tooltip, accordion, drop zone, date input, sortable table, error pages, form errors) are used as is. The command palette doubles as **global search**: typing runs a quick search and shows photo results with pages and actions.

### Archive components

| Component | Notes |
|---|---|
| **Photo grid** | Justified rows, lazy `loading="lazy"` with fixed aspect boxes (CLS 0). Sticky date headers. Tile shows only the photo; on hover/focus a scrim shows filename, date and status icons. Keyboard: arrows move, Space selects, Enter opens, Shift+click selects a range. Each tile is a `<a>` with `alt` = short caption (fallback filename). Infinite scroll via HTMX with a real "Load more" button as fallback. |
| **Tile status icons** | Bottom-right, 16px icons on scrim, each with a tooltip: duplicate group, has text (OCR), original in trash, needs review, processing. Never colour only. |
| **Viewer** | Full screen on `--viewer-bg`. Left/right arrows, zoom (wheel, pinch, `+`/`−`), `I` toggles the info panel, `O` toggles overlays, Esc closes. Info panel (360px card, right): caption (EN/BM tabs, edit inline), tags, objects, text, people, EXIF table, map thumbnail, files and sizes, AI provenance, history. |
| **Overlays** | Toggle per type: objects, text, faces. Boxes use `--bbox-stroke`; label chip shows name + confidence (e.g. `person 0.92`). Hover a tag in the panel highlights its box and the other way round. |
| **AI provenance chip** | `✦ AI · qwen-vl 7B · v2 · 0.87` in `--info` badge style; human-edited items show `✎ Edited by AW` in neutral badge. Click opens the analysis history. |
| **Confidence slider** | Range 0–1 step 0.05 with the value shown as text; sets the search confidence floor. |
| **Search box + chips** | One input. Recognised parts become removable chips (`date: 2023`, `camera: Canon`, `person: Ali`). Search mode toggle: Smart · Exact. "Why this result" popover on each result lists match reasons. |
| **Chat panel** | Slide-over from the right. Messages + photo strips; each answer shows the filters it applied as chips the user can edit. |
| **Compare** | `/compare`, 2–4 photos (ADR 0017). **Slider** (default for 2): both photos in one frame, a divider with a round handle (`role="slider"`, arrows/Home/End) sweeps between left and right; 1/2 show one photo, X flickers. **Side by side** (default for 3–4). Zoom and pan are shared by every photo. Quality table below with a "Best" badge (icon + text) per row. Opened from the bulk bar, each duplicates group and the viewer. |
| **Timeline** | Vertical list of months with a year scrubber on the right edge (drag or click; keyboard accessible as a slider). |
| **Map** | Leaflet, clustered markers with count; marker colours from `--primary`; draw a rectangle to filter. Tiles dim slightly in dark theme (CSS filter on the tile layer only). |
| **Person card** | Round face crop (brand-soft ring), name, photo count. Merge and split from the person page. Unnamed people grouped under "Who is this?". |
| **Concept trainer** | Two columns: positives and negatives (drag photos or pick from search). "Train" shows a preview of the top 50 matches with confidence before saving. |
| **Job progress** | Card with progress bar, rate (img/s), ETA, failures with retry. Live updates via HTMX polling every 2s (no websockets in v1). |
| **Compression report** | Stat tiles (before, after, saved, % saved) + a bar chart per collection + a table of files that failed the quality gate. |
| **Quality gate badge** | `✓ SSIMULACRA2 91` success; `✕ 62 — kept original` warning. |
| **Danger dialog** | For delete, purge, remove originals: names the count, states what can be undone ("Originals go to trash for 30 days"), needs typing the count for purges over 100 items. |
| **Bulk bar** | Sticky at the bottom when ≥ 1 item is selected; brand-soft background; shows count and actions; Esc clears. |

## 6. Charts

Same as CTP §6: Chart.js from `static/vendor/`, configured with `<canvas data-chart='{…}'>`; one series uses `--primary`, two or more use `--chart-1…5` in order with a legend and a "Show as table" view; 4px rounded bar tops, max 32px wide; one y-axis; `role="img"` with an `aria-label` that states the trend.

PixelArchive charts: storage saved over time (line), assets per month (bar), compression by collection (bar), job throughput (line), tag/object frequency (horizontal bar, top 20).

## 7. Performance

Budget (Lighthouse, as CTP): mobile ≥ 90, desktop ≥ 95, CLS 0, TBT < 100 ms. Plus for photo pages:

- Grid uses `thumb_s` (≤ 30 KB AVIF) and `thumb_m` (≤ 80 KB) with `srcset`; never the archival file.
- First grid paint < 1.5 s at 1,000 photos on desktop; only visible rows are in the DOM after 2,000 tiles (windowing in vanilla JS).
- Long cache with content-hashed URLs for all image files (they never change; a new version gets a new key).
- Viewer preloads the next and previous image.

## 8. UI principles

All CTP §8 rules apply (empty states with a next action, skeletons not spinners, toasts for success and dialogs for destructive actions, visible 2px focus ring, skip link, tabular numbers, no horizontal scroll at 360px, all text through `_()`, feedback after every action, axe-core audit with 0 violations).

Archive-specific:

- **Show where data came from.** Every AI value can be traced (provenance chip). Human edits look different from AI values.
- **Never surprise with deletion.** Anything that removes data says what happens and for how long it can be undone. Purge is a separate, explicit action.
- **Low confidence is quiet, not hidden.** Items under the floor are shown dimmed in the info panel with their score, so curators can promote them.
- **Photos first.** No accent backgrounds, gradients or decoration near photos. Controls over photos always sit on `--overlay-scrim`.
- **Alt text** for every photo from the short caption in the current language; decorative thumbnails in lists use `alt=""` with the name in text next to them.
- **Keyboard parity.** Everything in the grid, viewer, duplicate compare and timeline works without a mouse. Shortcuts listed under `?`.
- **Empty states for AI pages** explain the module is off and link to Settings (e.g. People: "Face grouping is off. Turn it on in Settings → Modules.").
- **Bilingual data, not only UI.** Caption tabs EN/BM; search accepts either language.
