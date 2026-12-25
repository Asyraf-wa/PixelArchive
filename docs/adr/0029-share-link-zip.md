# 0029. All photos of a share link as one zip

- Status: Accepted
- Date: 2026-12-25

## Context
Visitors of a share link that allows downloads had to save photos one by one. An album can show
1000 photos, and visitors have no account, so whatever we offer must stay cheap to serve.

## Decision
- `GET /s/<token>/zip` sends every photo the link shows, in its order, drawn by the same code as
  the single download (ADR 0019): ID numbers hidden, faces and watermark as the link says, JPEG
  without metadata. Never originals.
- **Made while it is sent**, one photo at a time, without compression (JPEGs do not shrink).
  Nothing is stored: the per-link cache is read but not filled.
- The link is asked again for each photo. A photo that left it, or cannot be read, is skipped and
  named by number in `MISSING.txt`. When the link itself is turned off, no more photos are sent;
  the zip is finished with that list, because one that breaks off cannot be opened.
- At most **4 at once, 2 per link**. Others go back to the gallery with a message. A place is
  freed when the visitor leaves, or after two hours.
- Counted in the log, not in the audit log, like views.

## Consequences
- The size is not known beforehand, so browsers show no percentage, and a broken download starts
  over.
- Places are counted in the web process, like the limits of ADR 0028.
- Asking for the zip again draws everything again.
