# 0019: Share links

Status: Accepted (2026-12-13)

## Context

Organisations send photos to people outside the archive all the time: the press, event
organisers, families. Until now the only way was an account (ADR 0010 shares albums with
users) or an export zip sent by hand.

## Decision

- A **share link** shows an album (what it holds when opened, so later photos appear too)
  or a fixed set of chosen photos to anyone with the URL `/s/<token>`, without an account.
  The token is 24 random bytes (`secrets.token_urlsafe`), stored as is so its maker can
  copy the link again; it is never written to the audit log.
- Visitors see **viewing copies only** (thumbnail and the 2048 px access copy), never
  originals or archival files. These carry no metadata, so no GPS or camera serials.
  **ID numbers read by OCR are always hidden**, as in exports (ADR 0013); faces are
  pixelated when the link asks for it.
- Options: expiry (1, 7, 30 or 90 days, default 30, or never), a password (argon2, at least
  6 characters; 5 wrong tries per address per 10 minutes), a **watermark** (the text faint
  and tiled across the photo, and clear in a corner), and download as JPEG.
- Pictures that must change (hidden parts, watermark, download) are drawn on first request
  and cached under `<library>/tmp/shares/<link>/`; the rest are the stored renditions sent
  as they are. Revoking deletes the cache; the daily maintenance job sweeps ended links.
- Who: curators and admins share albums and chosen photos; an album's owner can share that
  album. Making and turning off a link is audited; views are counted, not audited (like an
  API key's last use).
- Public pages send `Cache-Control: no-store` and `X-Robots-Tag: noindex`; pictures are
  cached by the browser for five minutes at most, so turning a link off takes effect fast.
  The existing `Referrer-Policy: same-origin` keeps the token out of other sites' logs.

## Consequences

- Anyone who gets the URL (forwarded, pasted in a group) can open it; the password and
  expiry are the guard, and the link list shows views so misuse can be spotted.
- A link to an album follows the album: removing a photo from the album removes it from the
  link. Deleting the album deletes its links.
- A watermark deters reuse but does not stop it; viewers can still screenshot.
- Not in this slice: downloading everything as one zip, share links in the REST API and MCP.
