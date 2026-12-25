# Changelog

All notable changes to PixelArchive. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/);
versions follow [Semantic Versioning](https://semver.org/) (pre-1.0: minor versions may break things).

## [Unreleased]

### Added
- **Download all photos of a share link as one ZIP**, when the link allows downloads. Same
  protection as the single download: ID numbers hidden, watermark, no metadata (ADR 0029).

## [0.24.0] - 2026-12-25

Guessing passwords is slowed down, without locking out the owner.

### Security
- **Wrong passwords on the sign-in page are limited**: ten in ten minutes per account and
  address, with wider limits against guessing from many addresses or over many accounts. A
  browser that signed in to the account before has its own count, so guessing cannot keep the
  owner out. Reaching a limit is in the audit log (ADR 0028).
- The current password asked for when changing it is limited the same way.
- Behind a reverse proxy, set `FORWARDED_ALLOW_IPS` so visitors are told apart (see the README).

### Fixed
- Setting the server's clock back, even by a second, no longer signs people out.

## [0.23.0] - 2026-12-25

A way back in for people who forgot their password.

### Added
- **Password reset links.** Admins make one for a user on the Users page; it works once, for 24
  hours. With email set up (`mail.host` and `mail.link_base`), "Forgot your password?" on the
  sign-in page sends one that lasts an hour (ADR 0027).

## [0.22.0] - 2026-12-24

Backups you can restore.

### Added
- **Backup and restore.** `pixelarchive backup run` copies the database and every stored file
  into a folder on another disk; later runs copy only what is new. Set `backup.path` and the
  worker does it daily. `backup verify` reads it all again, and `pixelarchive restore` fills a
  new, empty archive from it (ADR 0026).
- Admins see a warning on every page, and get an email, when the backup fails; the Storage page
  shows the last one.
- A backup can move an archive between SQLite and PostgreSQL.

## [0.21.0] - 2026-12-24

AI that fits in the memory there is.

### Added
- **AI fits itself to the memory there is.** The number of photos a model takes at once now
  follows the free memory, a Docker limit included, and is halved when memory still runs out.
  `analysis.batch_size` is the most it will use, so setting it to 1 on small machines is no
  longer needed (ADR 0025).
- `pixelarchive doctor` warns when there is too little memory for the AI modules you use.

### Fixed
- Jobs a killed worker left "running" are put back when it starts again. Before, they stayed
  that way and their photos were never analysed.
- The link to the trash no longer disappears when every photo is in it.

## [0.20.1] - 2026-12-24

A tidier photo page.

### Changed
- **Photo filters moved above the grid**, so photos use the full width. Year, camera, person
  and collection apply as soon as you choose them; the rest is under "More filters".
- The side menu no longer shows a scrollbar; it scrolls as before.

### Fixed
- Filtering inside an album no longer leaves the album.

## [0.20.0] - 2026-12-24

Safer accounts: a changed password ends old sessions, and people join by invitation. Everyone
signs in once more after this upgrade.

### Security
- **Changing a password signs out every other device.** Before, a session already open
  elsewhere stayed signed in. A reset with `pixelarchive users passwd`, and deactivating an
  account, end its sessions too.

### Added
- **Sign out other devices** under Account; admins can sign a user out everywhere on the Users
  page, or with `pixelarchive users logout`.
- **Invitations.** Admins invite someone by email address and role; the person sets their own
  password through a link that works once, for 7 days. It is emailed when `mail.host` is set,
  and can always be copied (ADR 0024).

### Upgrade notes
- Migration 0020 adds the `invites` table and `users.session_key`.

## [0.19.0] - 2026-12-24

Save space across the whole archive, and send photos out as JPEG or WebP.

### Added
- **Export and download as JPEG or WebP.** Photos in a space-saving mode are stored as JPEG XL,
  which many programs cannot open. Exports and the photo page now offer full-size JPEG and
  WebP copies with the metadata kept (API: `files: "jpeg"` or `"webp"`).
- **A default policy for the whole archive.** Photos in no collection can now be stored in any
  mode, with a size limit and a preview: Storage → No collection → Policy, or
  `pixelarchive collections default --mode balanced --yes`. Until changed, nothing is
  different: archival, nothing lost (ADR 0023).

### Changed
- The compression modes say what they do ("Keep the original", "Save space", "Save the most
  space") and what a 5 MB photo then takes.

## [0.18.0] - 2026-12-24

Photos group themselves into events.

### Added
- **Events.** Photos taken around the same time and place are grouped every night, or with
  "Find events now" (`pixelarchive events rebuild`). Each event shows its place, dates, common
  subjects and a few captions. Name it, merge it, take photos out, hide it, or save it as an
  album; a rebuild never undoes that. API: `GET /api/v1/events` and `GET /assets?event=`.
  Settings: `events.*`. Migration 0019 (ADR 0022).

### Fixed
- `docs/releasing.md` said the published image starts private; it is public at once.

## [0.17.0] - 2026-12-24

The first version with a published Docker image: install it without cloning the repository.

### Added
- **Install without cloning.** `deploy/docker-compose.yml` runs the published image
  `ghcr.io/asyraf-wa/pixelarchive`; it refuses to start until a database password and secret
  key are set. A pushed version tag builds, tests and publishes the image, and the PyPI
  package once enabled (`docs/releasing.md`).
- README rewritten: screenshots, quick start, updates, backups and privacy.

### Changed
- The runtime image contains only the package: no tests, docs or other repository files.

## [0.16.0] - 2026-12-13

Try a new AI model on a few of your own photos before re-indexing everything.

### Added
- **Try a new AI model before re-indexing.** After changing the caption, object or text
  model, the AI re-index preview offers "Try on 8 photos first": the new model runs on
  sample photos from the chosen scope and a compare page shows each photo's current result
  next to the new one (captions, tags and objects with confidence, text read), and how many
  change. The trial results are stored but never made current, so nothing anyone sees
  changes until you re-index.

## [0.15.0] - 2026-12-13

Re-run AI on just the photos you mean: by date, collection, album or search.

### Added
- **AI re-index by date, collection or search.** The AI re-index page limits a run to photos
  taken between two dates, in a collection or album, or matching a search (its best 1000
  results). "Run AI again on these" on a filtered Photos page, an album or a search opens it
  with that scope, other filters included. The audit log records the scope.

## [0.14.0] - 2026-12-13

Bulk bar: remove a tag, and move photos to another collection's compression policy.

### Added
- **Remove a tag** from the selected photos in the bulk bar (contributors and up).
- **Move to collection** in the bulk bar (admins): the photos follow that collection's
  compression policy and are compressed again. A collection that deletes originals after a
  lossy encode asks for confirmation first, naming the trash delay; "No collection" returns
  photos to archival mode.

## [0.13.1] - 2026-12-13

Every page checked for accessibility in a real browser, and the problems it found fixed.

### Added
- **Accessibility tests in a real browser.** `tests/a11y` opens every main page (signed in,
  and the public share pages) in headless Chromium, in the light and the dark theme, and
  fails on any axe-core WCAG 2.1 A/AA violation or console error. Runs in CI. The dev image
  now includes Playwright's Chromium; the runtime image does not.

### Fixed
- Comparing photos whose ids are wrong or deleted showed a server error instead of the
  empty compare page.
- The user menu button, zoom level and Check again buttons now include their visible text in
  the name read by screen readers and voice control (WCAG 2.5.3).

## [0.13.0] - 2026-12-13

Fixity alerts: told once when a stored file fails, and again when it is fixed.

### Added
- **Fixity alerts.** A stored file that goes missing or whose bytes change is now alerted
  once, when it starts failing, and again when it passes after a restore from backup:
  audit row, webhook (`fixity.failed` now says `missing` or `changed`; new
  `fixity.recovered`) and **one email per check** to the admins, through your own SMTP
  server (`mail.*` settings, off until set; `pixelarchive mail test`).
- **Storage → Fixity** lists failing files with their storage path and a Check again button
  for after a restore; admins see a banner on every page while any file fails.

### Changed
- `fixity.failed` webhooks are sent when a file starts failing (or fails differently), not
  again at every weekly re-check.

### Notes
- **Upgrade:** run the database migration (0018; `docker compose up` does it).

## [0.12.0] - 2026-12-13

Share links: albums or chosen photos for people without an account.

### Added
- **Share links**: show an album, or chosen photos, to people without an account at
  `/s/<link>`. Choose when it ends (1 to 90 days, or never), add a password, a watermark
  and downloads (JPEG, 2048 px). Visitors see viewing copies only, without location or
  camera details; ID numbers read in photos are always hidden and faces can be blurred.
  Make links from an album's Sharing page or the bulk bar; see and turn them off under
  Curate → Share links (ADR 0019).

### Fixed
- Tests no longer download AI models: a CLI test ran the real embedder, detector and
  captioner and fetched their weights on every run. Tests now force the fake providers and
  run the model hub offline (real-model tests still run with `PIXELARCHIVE_TEST_MODELS=1`).

### Changed
- Tests run in parallel with pytest-xdist (`pytest -n auto`); each worker gets its own
  Postgres database. The fast suite went from about 56 to about 8 minutes on 4 cores.

### Notes
- **Upgrade:** run the database migration (0017; `docker compose up` does it).

## [0.11.1] - 2026-12-12

The maximum photo size is easier to find.

### Changed
- The maximum size is easier to find: in archival mode the policy page says why it is off
  (choose balanced or aggressive), the New collection form offers it too, and the upload
  page shows what the chosen collection does (mode, maximum size, originals kept or removed).

## [0.11.0] - 2026-12-12

A maximum photo size per collection, previewed on sample photos before it is applied.

### Added
- **Maximum photo size per collection** (balanced and aggressive only): 4000, 3000 or
  2048 px on the long edge. Larger photos are shrunk when compressed, with the usual
  quality gate, metadata check and trash period; HEIC, WebP and AVIF over the limit are
  shrunk too. The policy page estimates the saving for each size (ADR 0018).
- **Preview a policy on sample photos** before applying it: the three largest photos are
  compressed with the settings in the form and shown in the compare view, original against
  result, with sizes and quality scores. Nothing is stored.

### Changed
- An archival copy's recorded width and height are now its own (smaller when shrunk).

### Notes
- **Upgrade:** run the database migration (0016; `docker compose up` does it).

## [0.10.0] - 2026-12-12

Compare photos side by side or with a before/after slider, and upload straight into an album.

### Added
- **Compare** two to four photos (`/compare`): a before/after slider with a draggable divider
  for two photos, side by side for more, with zoom and pan shared by every photo, flicker
  (X) and full-size originals. A quality table marks the best photo per measure. Open it
  from the bulk bar, a duplicates group or the viewer (ADR 0017).
- Quality measures: subject sharpness (a portrait with a soft background is not "blurry"),
  noise, clipped highlights and shadows, and the JPEG quality a photo was saved at.
- **Upload into an album**: the upload page has an album picker (an existing album or a new
  one), so a batch of photos goes into the album in one step. Photos already archived go in
  too, the choice stays for the next batch, and a new album is only made once a photo is in.

### Notes
- The quality analyzer is now version 2, so `pixelarchive analyze` measures every photo
  again (quick, no model). Until then the compare page measures photos as it opens.
- **Upgrade:** no database migration in this release.

## [0.9.0] - 2026-12-11

Watch folders: a scanner's output or a shared folder is imported automatically.

### Added
- **Watch folders** (System → Watch folders, `pixelarchive watch add|list|scan|remove`):
  new photos in a server folder, such as a scanner's output or a shared folder, are imported
  every 5 minutes to once a day, into a chosen collection and album. Files are only read,
  never moved or deleted; files still being copied wait for the next scan; folders must be
  inside `ingest.watch_roots` (default `<library>/import`) (ADR 0016).
- Real-model face test (`pytest -m slow`): a public-domain NASA crew photo checks that
  YuNet + SFace and InsightFace find all seven faces, keep different people apart and match
  the same people at another size.

### Changed
- InsightFace no longer floods the log with onnxruntime shape warnings on every photo.

### Notes
- **Upgrade:** run the database migration (0015; `docker compose up` does it). To watch a
  folder on the host with Docker, mount it under `/data/import/…` for both `app` and
  `worker` (README, "Watch a folder"); only workers serving the `io` queue run scans.

## [0.8.0] - 2026-12-11

Know what each storage policy costs before choosing it, and smaller previews.

### Added
- **Storage projections** on a collection's policy page: what it would cost with originals
  kept, removed, balanced or aggressive (measured where possible, "~" for estimates). The
  Storage table shows how much each collection can free with nothing lost (ADR 0015).
- **Rebuild previews** (Storage page, `pixelarchive renditions`): thumbnails and viewing
  copies made with other settings are rebuilt, from the archival copy when the original
  was removed.

### Changed
- Viewing copies are 2048 px at AVIF Q55 by default (was 2560 px, Q60): about 38% smaller.
  Existing ones stay until rebuilt.
- Changing a collection to a lossy mode after its originals were removed first brings the
  original back (from trash, or rebuilt byte for byte), so it gets the trash period again.

### Fixed
- The "New collection" form on the Storage page was rendered into the page title.
- The compression mode descriptions on the policy page showed "15{}maller" instead of
  "15% smaller".

### Notes
- **Upgrade:** new photos get 2048 px viewing copies. Existing previews stay as they were:
  the Storage page says how many were made with older settings; press "Rebuild previews"
  or run `pixelarchive renditions`. To keep the old size, set
  `PIXELARCHIVE_MEDIA__ACCESS=2560` and `PIXELARCHIVE_MEDIA__ACCESS_QUALITY=60`.

## [0.7.0] - 2026-12-11

Storage that does not fill up twice as fast: originals go once the archival copy is proven to
rebuild them, and each collection sets its own policy from the Storage page.

### Changed
- **Originals the archival copy rebuilds exactly are removed by default** (via 30 days in
  trash), for new collections and photos in no collection (`compression.remove_originals`).
  A JPEG library now costs about its original size instead of twice (ADR 0014).
  Existing collections keep their setting until an admin applies a new policy.

### Added
- **Collection policy on the Storage page** (admins): create collections, choose the mode
  and whether originals are kept, and apply a changed policy to photos already there.
  Removing originals in a lossy mode must be confirmed.
- An original that was removed is rebuilt byte for byte from the archival JPEG XL (checked
  against its checksum) when downloaded, served over REST, or exported; the viewer lists it
  as "Not stored: rebuilt … when you download it".

### Notes
- **Upgrade:** new uploads with no collection (and new collections) now move the original to
  trash once the archival JPEG XL rebuilds it exactly; it is purged after 30 days
  (`compression.trash_days`). To keep originals, set `PIXELARCHIVE_COMPRESSION__REMOVE_ORIGINALS=false`.
  Existing collections keep their setting. Photos already in the archive are left as they
  are until an admin presses Apply (Storage page). Keep backups: the archival copy is now the
  only copy on the server.

## [0.6.0] - 2026-12-11

More accurate faces with an optional provider, and a fix for names coming back wrong.

### Added
- **InsightFace** as an optional face provider (`analysis.faces_provider = "insightface"`,
  `insightface` extra): SCRFD + ArcFace through onnxruntime, more accurate than SFace for
  children and faces at an angle. Its weights are **non-commercial research only**: never a
  default, a licence warning is logged on load, and the server downloads them (~280 MB).

### Changed
- Face grouping bars are per provider; `faces_match` and `faces_cluster` now override them
  only when set.
- While switching face provider, faces from the old model are left out of matching until
  AI re-index reaches them (they keep their person).

### Fixed
- Re-running faces could give a face the person of an older run (fixed by hand since)
  when its box overlapped a little better; only the run people last saw is used now.

### Notes
- To switch to InsightFace: install the `insightface` extra (the Docker image has it), set
  `PIXELARCHIVE_ANALYSIS__FACES_PROVIDER=insightface`, then run AI re-index for the faces
  module. Names and corrections carry over. Personal, non-commercial use only.

## [0.5.0] - 2026-12-11

Sensitive data in photos (Phase 4, P1). Detection is rule-based and runs for everyone.

### Added
- **Sensitive data**: Malaysian IC numbers and payment card numbers in OCR text are found
  (date, place code and Luhn checks; no model) and marked in the viewer. "Sensitive data"
  filter (ADR 0013).
- Exports black out lines holding an ID number (a JPEG copy without metadata; `redacted`
  column in the manifest). A photo of an ID or bank card is pixelated whole. "Blur faces in
  the export" pixelates faces too.
- Export one photo straight from the viewer (Files section).

### Changed
- MCP masks IC and card digits in read text and in search reasons.

### Notes
- Migration 0014 checks text read before this release once.

## [0.4.1] - 2026-12-11

Face accuracy fixes from a real family library.

### Fixed
- Faces close to the camera were missed: face detection now runs at two scales.
- Family members were grouped as one person: stricter grouping (`faces_cluster` 0.6,
  `faces_match` 0.65).
- Re-running the faces module kept names on the person but lost which faces were theirs;
  new faces now take the person and "not this person" decisions of the same face before.

### Added
- Remove a face from a person straight from the photo ("Not <name>" button in the viewer).

### Notes
- Run **AI re-index** for the `faces` module ("outdated") to find faces close to the camera
  in photos analysed before. Names and corrections carry over.

## [0.4.0] - 2026-12-11

Faces and people (Phase 4). The faces module is opt-in, runs on the CPU, and face data never
leaves the machine: no external provider, not over MCP, not in chat.

### Added
- **Faces module** (opt-in: add `faces` to `analysis.modules`): YuNet (MIT) finds faces and
  landmarks on the access copy, SFace (Apache-2.0) gives each face a 128-d identity vector,
  through OpenCV (`faces` extra; about 37 MB of weights downloaded once) (ADR 0012).
- **People**: faces are grouped into people. New faces join a known person close to their
  centre; the rest are grouped by average-linkage clustering into unnamed people.
- **People page**: name, hide, merge; fix a group ("not this person", split into a new
  person, move to another); **"Who is this?"** for faces seen once, with suggestions.
- Viewer: "People in this photo", naming a face in place, and face boxes (P key).
- Search: names of people who are not hidden are searchable; person filter in the panel.
- REST: `/people` (list, get, name/hide, merge), `?person=` on `/assets`, faces in asset
  detail (boxes and names only).
- **Deleting all face data** when the module is turned off: People page (admin) and
  `pixelarchive people purge`; also `people list` and `people cluster`.

### Changed
- MCP leaves people out of `get_asset` and hides "people" match reasons in search.
- Tests ignore the developer's `.env` and `PIXELARCHIVE_*` variables.

### Notes
- Migration 0013 runs on upgrade. Existing photos get faces through **AI re-index** (module
  `faces`) once the module is on.
- SFace is less accurate than non-commercial ArcFace-class models, especially for children
  and profiles: expect to merge some groups by hand.

## [0.3.0] - 2026-12-11

Organisation features (Phase 3): an API for other systems, curator tools, permissions, text in
photos and chat. Photos, faces and their details still never leave the machine.

### Added
- **REST API** `/api/v1` with OpenAPI docs and **API keys** with scopes (read, write, admin).
- **Webhooks**: HMAC-signed, with retries and a delivery log.
- **MCP server** (`/mcp` over HTTP, `pixelarchive mcp` on stdio): search, get and tag photos,
  similar photos, albums and exports from Claude Desktop or any MCP client.
- **Curator tools**: audit log page (filters, CSV export), bulk bar (tag, album, re-run AI,
  delete, export), exports with XMP sidecars, CSV manifest, Dublin Core and BagIt (zip, kept
  7 days), and **AI re-index** by module, outdated or all, with a dry run and time estimate.
- **Custom concepts**: teach a label from a few example photos (logistic regression on the
  stored embeddings), preview it, apply it to the library (ADR 0009).
- **Album permissions**: restricted albums shared per person to view or edit; hidden albums
  answer 404 everywhere (ADR 0010).
- **OCR** with Tesseract (`msa+eng`, Apache-2.0, in the Docker image): text lines with boxes,
  a "Text in the photo" panel and overlay (T key), a has-text filter, and OCR text in search.
- **Chat with the archive** ("Ask" page, `POST /api/v1/chat`): a question in Malay or English
  becomes search words and filters, with follow-ups and editable filter chips. Any
  OpenAI-compatible model (DeepSeek, Ollama, LM Studio, …); off by default. Only the question
  is sent, never photo data (ADR 0011).

### Changed
- Analyzers may ask for the rendition they read (OCR uses the 2560 px access copy).
- The default AI modules include `ocr`; it turns itself off when Tesseract is missing.

### Notes
- Migrations 0008 to 0012 run on upgrade (`alembic upgrade head`, automatic in Docker).
- Existing photos get OCR through **AI re-index** (module `ocr`, "only photos without results").
- Chat needs `PIXELARCHIVE_CHAT__ENABLED=true` and an API key (or a local model URL) in `.env`.

## [0.2.0] - 2026-12-09

AI search and understanding (Phase 2). Everything runs on the machine; no photo leaves it.
Works on a CPU; a GPU only makes it faster.

### Added
- **Search** (`/search`, `pixelarchive search`): hybrid of full-text (file name, title,
  keywords, camera, place, albums, captions, tags, month names in English and Malay) and visual
  search with SigLIP 2, fused with Reciprocal Rank Fusion. Every result says why it matched.
- **More like this** in the viewer, and **search with a picture** (the upload is not stored).
- **Objects**: RT-DETR v2 finds COCO's 80 objects; they become tags with Malay names, and
  boxes can be shown over the photo (O key).
- **Captions**: Florence-2 writes a short and a detailed English caption.
- **Malay captions** (opt-in): machine translation with OPUS-MT, labelled "Machine
  translated" with the English original, never indexed for search.
- **Tags and captions by people**: edit captions, add and remove tags; people's words win over
  AI output and are never touched by re-analysis. Provenance chips show AI or Person.
- **Quality score**: sharpness, exposure and an aesthetic score from the embeddings; used to
  keep the best of near-duplicates and as a library filter.
- **Smart albums**: save search words and/or filters as an album that fills itself.
- Near-duplicates are confirmed with embeddings (cosine ≥ 0.95), not hashes alone.
- `pixelarchive analyze`, `search-index` and `benchmark` (search quality per language).
- Analyzer plug-ins through the `pixelarchive.analyzers` entry point; fake providers for tests.

### Changed
- AI results are append-only: every run is kept and only the current one is used (ADR 0006).
- The dev worker also serves the model queue (`gpu`), which runs on the CPU when there is no GPU.
- Full-text prefix matching ("kuala lum") applies to last words of 4 letters or more, so short
  words match whole ("cat" no longer finds "eye-catching").

### Notes
- The `ai` extra installs CPU PyTorch. Model weights (about 2.6 GB with every module, the optional translator included) download
  once into `<library>/models`; later loads never touch the network.
- Benchmark on a small real library: Malay and English queries scored the same (recall@5 0.88,
  MRR 1.00), so queries are not translated before search (PRD open question 3).

## [0.1.0] - 2026-12-09 (not tagged)

Archive foundation (Phases 0 and 1): ingest with metadata and renditions, safe JPEG XL
compression with a quality gate, web UI (grid, viewer, timeline, map, filters, albums, upload,
duplicate review, trash), users and roles, background jobs, audit log, Docker and lite (SQLite)
mode.

[0.24.0]: https://github.com/Asyraf-wa/PixelArchive/releases/tag/v0.24.0
[0.23.0]: https://github.com/Asyraf-wa/PixelArchive/releases/tag/v0.23.0
[0.22.0]: https://github.com/Asyraf-wa/PixelArchive/releases/tag/v0.22.0
[0.21.0]: https://github.com/Asyraf-wa/PixelArchive/releases/tag/v0.21.0
[0.20.1]: https://github.com/Asyraf-wa/PixelArchive/releases/tag/v0.20.1
[0.20.0]: https://github.com/Asyraf-wa/PixelArchive/releases/tag/v0.20.0
[0.19.0]: https://github.com/Asyraf-wa/PixelArchive/releases/tag/v0.19.0
[0.18.0]: https://github.com/Asyraf-wa/PixelArchive/releases/tag/v0.18.0
[0.17.0]: https://github.com/Asyraf-wa/PixelArchive/releases/tag/v0.17.0
[0.16.0]: https://github.com/Asyraf-wa/PixelArchive/releases/tag/v0.16.0
[0.15.0]: https://github.com/Asyraf-wa/PixelArchive/releases/tag/v0.15.0
[0.14.0]: https://github.com/Asyraf-wa/PixelArchive/releases/tag/v0.14.0
[0.13.1]: https://github.com/Asyraf-wa/PixelArchive/releases/tag/v0.13.1
[0.13.0]: https://github.com/Asyraf-wa/PixelArchive/releases/tag/v0.13.0
[0.12.0]: https://github.com/Asyraf-wa/PixelArchive/releases/tag/v0.12.0
[0.11.1]: https://github.com/Asyraf-wa/PixelArchive/releases/tag/v0.11.1
[0.11.0]: https://github.com/Asyraf-wa/PixelArchive/releases/tag/v0.11.0
[0.10.0]: https://github.com/Asyraf-wa/PixelArchive/releases/tag/v0.10.0
[0.9.0]: https://github.com/Asyraf-wa/PixelArchive/releases/tag/v0.9.0
[0.8.0]: https://github.com/Asyraf-wa/PixelArchive/releases/tag/v0.8.0
[0.7.0]: https://github.com/Asyraf-wa/PixelArchive/releases/tag/v0.7.0
[0.6.0]: https://github.com/Asyraf-wa/PixelArchive/releases/tag/v0.6.0
[0.5.0]: https://github.com/Asyraf-wa/PixelArchive/releases/tag/v0.5.0
[0.4.1]: https://github.com/Asyraf-wa/PixelArchive/releases/tag/v0.4.1
[0.4.0]: https://github.com/Asyraf-wa/PixelArchive/releases/tag/v0.4.0
[0.3.0]: https://github.com/Asyraf-wa/PixelArchive/releases/tag/v0.3.0
[0.2.0]: https://github.com/Asyraf-wa/PixelArchive/releases/tag/v0.2.0
