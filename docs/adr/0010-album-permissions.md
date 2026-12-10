# 0010. Album permissions: restricted albums shared per person

- Status: Accepted
- Date: 2026-12-10

## Context
Every signed-in user could see every album, and any contributor could change any album.
Teams want some albums kept to a few people (an unreleased project, a sensitive event) without
running a second archive. Hiding the photos themselves would mean filtering every read path
(grid, search, map, timeline, viewer, REST, MCP, exports, jobs), and a photo can sit in several
albums with different audiences.

## Decision
- `albums.visibility` is `library` (default) or `restricted`. `album_access` rows share a
  restricted album with a person at `view` or `edit`.
- A restricted album is seen by its owner, admins and the people it is shared with. Curators
  need to be asked in like anyone else. Others get the same 404 as for a missing album, so
  album ids cannot be probed.
- What "seeing" covers: album lists, the album filter (`?album=` on every web page, REST and
  MCP), the viewer's and API's "in albums" list, exports and re-index by album, and smart
  albums that filter on a hidden album. Restricted album names are left out of the search text.
- The photos stay in the library. Restricting an album hides the album, its name and its
  membership, not the pictures.
- Editing (rename, add and remove photos) needs the Contributor role and, for a restricted
  album, ownership, admin or an `edit` share. Sharing, visibility and deleting belong to the
  owner and admins; curators also manage library albums, as before.
- Every change writes `album.visibility`, `album.share` or `album.unshare` to the audit log.

## Consequences
- Small change to the read paths: one check (`albums.check_filters` / `get_visible`) where an
  album id comes in, and `visible_clause` in album queries. `user=None` (CLI, jobs) sees all.
- Not a confidentiality boundary for the pictures: anyone who can browse the library can still
  find a photo from a restricted album through the grid or search. Hiding photos is a separate,
  larger feature (per-photo or per-collection access) if it is ever needed.
- Share links for people without accounts remain a separate item (TODO, P1).
