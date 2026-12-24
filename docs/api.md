# REST API, webhooks and MCP

Scripts and AI assistants reach PixelArchive through three doors. All of them run the same
services as the web UI, act as a person, and are recorded in the audit log.

## API keys

Make a key under **Account → API keys** in the web UI, or on the server:

```bash
pixelarchive keys create you@example.org --name "backup script" --scope read
pixelarchive keys list
pixelarchive keys revoke pa_AbCdEfG        # the key's start, as `keys list` shows it
```

The secret (`pa_…`) is shown once. Only a SHA-256 hash is stored.

| Scope | Lets the key | Owner needs at least |
|---|---|---|
| `read` | search, view photos, albums and files | Viewer |
| `write` | also add tags, captions and albums (trash and restore for Curators) | Contributor |
| `admin` | also manage webhooks and read the audit log | Admin |

Wider scopes include narrower ones. A key never does more than its owner's **current** role
allows: demote the person and their keys shrink with them. Keys can expire (1 to 3650 days).

## REST API

Base: `/api/v1`. Send `Authorization: Bearer pa_…`. Interactive documentation (OpenAPI) is
at `/api/docs`; the schema at `/api/openapi.json`.

```bash
KEY=pa_...
curl -H "Authorization: Bearer $KEY" "http://localhost:8070/api/v1/search?q=pantai%20waktu%20senja"
curl -H "Authorization: Bearer $KEY" "http://localhost:8070/api/v1/assets?year=2024&country=Malaysia&limit=50"
curl -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" \
  -d '{"name": "kenduri"}' "http://localhost:8070/api/v1/assets/<id>/tags"
```

| Area | Endpoints |
|---|---|
| Account | `GET /me`, `GET /keys`, `DELETE /keys/{id}` |
| Photos | `GET /assets` (filters as in the web UI, e.g. `text=true` for photos with text read in them; cursor paging), `GET /assets/{id}` (with `text`: lines read by OCR), `GET /assets/{id}/media/{role}`, `POST/DELETE …/tags`, `PUT …/caption`, `POST /assets/trash`, `POST /assets/{id}/restore` |
| Events | `GET /events` (newest first, `page`, `hidden`); photos of an event: `GET /assets?event={id}` |
| People | `GET /people`, `GET/PATCH /people/{id}` (name, hidden), `POST /people/{id}/merge`; photos of a person: `GET /assets?person={id}`; `GET /assets/{id}` lists faces (`people`: box, person, name). Faces module only; no face vectors or crops. Not available over MCP (ADR 0012) |
| Search | `GET /search?q=`, `GET /assets/{id}/similar`, `POST /chat` (a question in plain words; needs `chat.enabled`, ADR 0011) |
| Albums | `GET/POST /albums` (`visibility`: `library` or `restricted`), `POST /albums/smart`, `GET /albums/{id}`, `POST /albums/{id}/assets`, `POST /albums/{id}/assets/remove`; owner or admin: `GET /albums/{id}/sharing`, `PUT /albums/{id}/visibility`, `POST /albums/{id}/shares` (`email`, `level` view or edit), `DELETE /albums/{id}/shares/{user_id}`. A restricted album you cannot see answers 404 everywhere, including `?album=` filters (ADR 0010). |
| Exports | `POST /exports` (asset ids or an album; 202, built in the background), `GET /exports`, `GET /exports/{id}`, `GET /exports/{id}/download` |
| Concepts | `GET /concepts`, `GET /concepts/{id}` (with a preview once trained), `POST /concepts`, `POST /concepts/{id}/examples`, `POST /concepts/{id}/train`, `POST /concepts/{id}/apply` (202), `DELETE /concepts/{id}`; changes need a Curator key with `write` |
| AI | `POST /reindex` (`dry_run` true by default: counts and an estimate; Curator) |
| Webhooks | `GET/POST /webhooks`, `PUT/DELETE /webhooks/{id}`, `GET /webhooks/{id}/deliveries`, `POST /webhooks/{id}/test`, `GET /webhooks/events` |
| Audit | `GET /audit` (filters `actor`, `action` or a prefix like `album.`, `entity`, `entity_id`, `from`, `to`; cursor paging) |
| Health | `GET /health` (no key) |

Errors are JSON `{"detail": "…"}`: 401 no or bad key, 403 scope or role too small, 404 not
found, 409 not ready yet (for example no embedding), 422 invalid input.

## Webhooks

Admins add webhooks under **System → Webhooks** or with the API. Each event is a JSON POST:

```json
{"id": "<delivery id>", "event": "asset.ready", "created_at": "…", "timestamp": 1765280000,
 "data": {"asset_id": "…", "filename": "IMG_0001.JPG"}}
```

Headers: `X-PixelArchive-Event`, `X-PixelArchive-Delivery` and
`X-PixelArchive-Signature: sha256=<hex HMAC-SHA256 of the raw body with the hook's secret>`.
Check the signature with a constant-time compare and refuse old `timestamp`s:

```python
import hashlib
import hmac

expected = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
ok = hmac.compare_digest(expected, request.headers["X-PixelArchive-Signature"])
```

Events: `asset.ready`, `asset.trashed`, `asset.restored`, `asset.annotated`,
`analysis.completed`, `album.created`, `duplicate.resolved`, `fixity.failed` (with `problem`:
`missing` or `changed`; sent when a file starts failing), `fixity.recovered`, `export.ready`,
`concept.applied` (and
`webhook.test` from the Send test button). A delivery counts as done on any 2xx answer.
Otherwise it is retried with the job queue's backoff, 6 attempts in all; every attempt is
logged on the webhook's page. Redirects are not followed.

## MCP (AI assistants)

PixelArchive is an [MCP](https://modelcontextprotocol.io) server. Tools: `search_assets`,
`get_asset`, `similar_assets`, `list_albums` (read) and `add_tags`, `create_album`,
`start_export` (need a `write` key).

**Over the network** (streamable HTTP): point the assistant at `http://<server>:8070/mcp`
with the header `Authorization: Bearer pa_…`. For example, Claude Code:

```bash
claude mcp add --transport http pixelarchive http://localhost:8070/mcp \
  --header "Authorization: Bearer pa_..."
```

**On the same machine** (stdio), for assistants that start a command:

```json
{"mcpServers": {"pixelarchive": {
  "command": "pixelarchive", "args": ["mcp"],
  "env": {"PIXELARCHIVE_API_KEY": "pa_..."}}}}
```

With Docker: `"command": "docker", "args": ["compose", "-f", "/path/to/docker-compose.yml",
"exec", "-T", "-e", "PIXELARCHIVE_API_KEY=pa_...", "app", "pixelarchive", "mcp"]`.

Photos are described to the assistant (file names, captions, tags, places) and thumbnails
are linked, not sent. Face data is never exposed through MCP, and IC or card numbers in read
text come masked (`••••••-••-••••`) (AGENTS.md rule 8, ADR 0013). Give an
assistant a `read` key unless you want it to change things.

## Exports

An export is a zip, built in the background and kept for 7 days:

```
<name>/
  bagit.txt  bag-info.txt  manifest-sha256.txt  tagmanifest-sha256.txt   (BagIt 1.0, RFC 8493)
  data/photos/<file>        originals (or JPEG, WebP, access copies), checked against their stored checksum
  data/photos/<file>.xmp    Dublin Core, places, people's and AI captions and tags
  data/manifest.csv         one row per photo (UTF-8; cells that look like formulas get a ')
  data/dublin_core.xml      the same records as simple Dublin Core
```

Make one from the bulk bar (Export), an album page (Export album), `POST /api/v1/exports` or
the MCP tool `start_export`. When a photo's original was removed because its lossless JPEG XL
rebuilds it byte for byte (the default, ADR 0014), the export holds the rebuilt original,
checked against its checksum; `GET /media/{id}/original` serves it the same way.

`files` chooses what goes in: `original` (default, as stored: the original, or the JPEG XL that
stands in for it), `jpeg` or `webp` (converted at full size with metadata, for programs that
cannot open JPEG XL; a JPEG original goes out byte for byte with `jpeg`), or `access` (the
smaller viewing copy). RAW files and animations are never converted. `GET
/media/{id}/convert/jpeg` or `/webp` does the same for one photo, signed in.

A photo with an IC or card number read in it goes out as a JPEG copy with that line blacked
out (no metadata; the manifest's `redacted` column says what was hidden). REST can turn this
off with `"hide_ids": false`. A photo of an ID or bank card (an ID number plus words such as
"KAD PENGENALAN" or "VALID THRU") is pixelated whole. `"blur_faces": true` (or the bulk bar's "Blur faces in the
export", or MCP `blur_faces`) pixelates every face found as well.
