# PixelArchive

[![CI](https://github.com/Asyraf-wa/PixelArchive/actions/workflows/ci.yml/badge.svg)](https://github.com/Asyraf-wa/PixelArchive/actions/workflows/ci.yml) [![Licence: MIT](https://img.shields.io/badge/licence-MIT-green.svg)](https://github.com/Asyraf-wa/PixelArchive/blob/main/LICENSE)

**A self-hosted digital image archive for organisations and individuals.** It makes photo collections smaller with compression it verifies, findable with AI that runs on your own server, and trustworthy with checksums, an audit log and standard metadata.

![The photo grid](https://raw.githubusercontent.com/Asyraf-wa/PixelArchive/main/docs/images/photos.jpg)

> **Status: pre-alpha.** The features below work and are tested on every change, but the project is young and has had little use outside development. Keep your own backups.

## What it does

- **Compress safely.** JPEGs become JPEG XL without losing a bit: the original can be rebuilt byte for byte, and that is verified before it goes to the trash. Smaller lossy modes are a choice per collection, with a quality check and a preview.
- **Find photos.** Search by meaning in many languages, plus captions, objects and text read in posters and documents. Filter by date, camera, place, quality or person.
- **Keep AI in its place.** Results are versioned, a new model can be tried on a few photos first, and what people write is never overwritten.
- **Look after files.** Regular checksum checks with alerts, an audit log, a trash with a delay, and exports with XMP metadata or as BagIt bags.
- **Share with care.** Roles, private albums, and share links with an expiry date, password and watermark.
- **Connect.** A REST API, webhooks, and an MCP server for AI assistants ([docs/api.md](https://github.com/Asyraf-wa/PixelArchive/blob/main/docs/api.md)).

The interface is in English and Malay.

| Search by meaning | A photo and what the AI found |
|---|---|
| ![Search results](https://raw.githubusercontent.com/Asyraf-wa/PixelArchive/main/docs/images/search.jpg) | ![The photo viewer](https://raw.githubusercontent.com/Asyraf-wa/PixelArchive/main/docs/images/viewer.jpg) |

## Quick start

You need [Docker](https://docs.docker.com/get-docker/) with Compose on an x86-64 machine, about 10 GB of free disk for the images and AI models, and preferably 8 GB of memory. No GPU is needed.

1. Get the Compose file:

   ```bash
   mkdir pixelarchive && cd pixelarchive
   curl -fLO https://raw.githubusercontent.com/Asyraf-wa/PixelArchive/main/deploy/docker-compose.yml
   ```

2. Make your own secrets (do this once, and keep the file):

   ```bash
   printf 'POSTGRES_PASSWORD=%s\nPIXELARCHIVE_SECRET_KEY=%s\n' "$(openssl rand -hex 24)" "$(openssl rand -hex 32)" > .env
   ```

3. Start it:

   ```bash
   docker compose up -d
   ```

4. Open http://localhost:8070, create the first admin account, and drop some photos on **Upload**.

The first photos take longer to analyse, because the worker downloads about 2 GB of AI models once. Follow it under **System → Jobs**. The AI models need about 2.5 GB of memory; `docker compose exec app pixelarchive doctor` tells you if you have too little. To run without AI, add `PIXELARCHIVE_ANALYSIS__ENABLED=false`.

By default every original can be rebuilt byte for byte. To save space instead, sign in as admin and open **Storage → No collection → Policy**: "Save space" takes roughly 40% less than a phone JPEG and looks the same to the eye.

Before other people use it, put it behind a reverse proxy with HTTPS and set `PIXELARCHIVE_SECURE_COOKIES=true`.

Also tell PixelArchive which address the proxy connects from, or every visitor looks like the same one and they share one limit on wrong passwords. For a proxy on the same server as Docker, that is usually `FORWARDED_ALLOW_IPS=172.16.0.0/12` in `.env`. Then make sure port 8070 can be reached only through the proxy (for example `PIXELARCHIVE_PORT=127.0.0.1:8070`), because whoever connects from that range can claim any address. Never use `*`.

All settings are in [.env.example](https://github.com/Asyraf-wa/PixelArchive/blob/main/.env.example).

### Update

Read the [changelog](https://github.com/Asyraf-wa/PixelArchive/blob/main/CHANGELOG.md), back up, then:

```bash
docker compose pull && docker compose up -d
```

Database migrations run by themselves. To stay on one version, set `PIXELARCHIVE_VERSION` in `.env`.

### Back up

A backup holds the database and every stored file, checked while they are copied. Put it on
**another disk**:

1. Make a folder there that user id 1000 can write to, e.g. `/mnt/usb/pixelarchive`.
2. In `docker-compose.yml`, add `- /mnt/usb/pixelarchive:/backup` under `volumes:`, below
   `- library:/data`.
3. In `.env`, add `PIXELARCHIVE_BACKUP__PATH=/backup`.
4. Make the first backup, which takes the longest:

```bash
docker compose up -d
docker compose exec app pixelarchive backup run
```

From then on the worker makes one every day and copies only new files. Admins see a warning
(and get an email, if mail is set up) when it fails. The newest 14 are kept. Now and then, read
the whole backup again to be sure it is still good:

```bash
docker compose exec app pixelarchive backup verify
```

The backup is **not encrypted**: it holds your photos, face data, password hashes and webhook
secrets. Keep it as safe as the server. It does not hold `.env`; keep a copy of that file too.

### Restore

Restoring fills a new, empty installation; it never overwrites an existing archive. Set up the
new server with the same `.env` and the backup folder mounted as above, but do not create an
account. Then:

```bash
docker compose up -d --wait db
docker compose run --rm app pixelarchive restore
docker compose up -d
```

`--snapshot` picks an older one (`pixelarchive backup list` shows them). A backup also moves an
archive between SQLite and PostgreSQL.

## Import many photos

Copy a folder in and import it into a collection:

```bash
docker compose cp ~/Pictures/events app:/tmp/import
docker compose exec app pixelarchive collections create "Events 2024"
docker compose exec app pixelarchive ingest /tmp/import -c events-2024
```

To import a scanner's output or a shared folder automatically, mount it under `/data/import` with a `docker-compose.override.yml`:

```yaml
services:
  app:
    volumes: ["/srv/scans:/data/import/scans:ro"]
  worker:
    volumes: ["/srv/scans:/data/import/scans:ro"]
```

then add it under **System → Watch folders**. The worker looks every 5 minutes and only reads the files.

## Install without Docker

For one person on one machine, with SQLite and local files. You need Python 3.12+, libvips (with JPEG XL, AVIF and HEIF), the libjxl tools and exiftool; on Debian 13 or Ubuntu 24.04 and later:

```bash
sudo apt install libvips42t64 libjxl-tools libimage-exiftool-perl
```

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install "pixelarchive[ai] @ git+https://github.com/Asyraf-wa/PixelArchive"   # leave out [ai] for no AI
pixelarchive init ./library
pixelarchive serve                 # http://127.0.0.1:8070, with a worker inside
```

Text recognition also needs `tesseract-ocr` and its language packs.

## Privacy

Photos, faces and the text read in them are processed on your server. Face recognition is off until you turn it on. These features do contact other servers:

- AI models are downloaded once from Hugging Face.
- Map tiles load in the browser from OpenStreetMap, unless you set your own tile server.
- "Ask", if you enable it with an online model, sends the question but never photos.
- Webhooks and emails go where you point them.

## Develop

```bash
git clone https://github.com/Asyraf-wa/PixelArchive.git
cd PixelArchive && cp .env.example .env
docker compose up --build
docker compose run --rm app pytest -n auto
```

Start with [CONTRIBUTING](https://github.com/Asyraf-wa/PixelArchive/blob/main/CONTRIBUTING.md) and [AGENTS.md](https://github.com/Asyraf-wa/PixelArchive/blob/main/AGENTS.md). Background: [PRD](https://github.com/Asyraf-wa/PixelArchive/blob/main/docs/PRD.md), [architecture](https://github.com/Asyraf-wa/PixelArchive/blob/main/docs/ARCHITECTURE.md), [decisions](https://github.com/Asyraf-wa/PixelArchive/tree/main/docs/adr), [models and licences](https://github.com/Asyraf-wa/PixelArchive/blob/main/docs/models.md), [roadmap](https://github.com/Asyraf-wa/PixelArchive/blob/main/TODO.md). Report vulnerabilities as described in [SECURITY](https://github.com/Asyraf-wa/PixelArchive/blob/main/SECURITY.md).

## Licence

[MIT](https://github.com/Asyraf-wa/PixelArchive/blob/main/LICENSE). Bundled files keep their own licences: Inter and Titillium Web (SIL OFL 1.1), Lucide icons (ISC), htmx (0BSD), Leaflet (BSD-2-Clause), Leaflet.markercluster (MIT). Place names come from [GeoNames](https://www.geonames.org/) (CC BY 4.0). Default AI models allow commercial use.
