# 0014: Remove originals the archival copy rebuilds exactly, by default; policy in the UI

Status: Accepted (2026-12-11)

## Context

Every photo was kept twice: the original and its archival JPEG XL. In archival mode the JPEG
XL rebuilds the JPEG byte for byte, so the second copy adds no information, only disk use:
on a real library each photo cost about 2× its original size (original 3.7 MB + archival
3.2 MB + previews 0.7 MB). For an organisation with 100,000 photos of 3.5 MB that is about
710 GB instead of 360 GB. Keeping both on the same disk is not a backup either: a failing
disk takes both. Collections could only be set up from the CLI, so people never saw the
choice.

## Decision

- **Removing originals is on by default** for new collections and for photos in no
  collection (`compression.remove_originals`, default true). It only acts when the proof
  for the mode allows it, which for archival mode means an exact rebuild (bytes, or the same
  pixels and metadata for lossless sources such as TIFF and PNG). Nothing is lost.
- The safety steps stay: verified archival file → audit entry → trash for 30 days (can be
  restored) → purge. Fixity checks keep watching the archival copy.
- **Lossy modes need a person's confirmation.** Choosing balanced or aggressive together
  with removing originals deletes pixels for good once the trash is purged; the form asks
  for an explicit "I understand" and the service refuses without it. The system never picks
  a lossy mode on its own.
- **Policy in the UI** (admins, Storage page): create a collection, change its name, mode,
  removal of originals and quality bar, and apply a changed policy to the photos already in
  it (recompress where the mode changed; move originals to trash where the new policy and
  the proof allow). The library default for photos in no collection can be applied too.
- Existing collections keep their setting: an upgrade never starts removing files by
  itself. Admins apply the new policy when they choose.

## Consequences

- Disk use for a JPEG library falls to about the original size (archival copy plus
  previews); balanced saves about 40% more, aggressive about 65%, when chosen.
- The archival copy is the only copy of the picture on that server: backups (3-2-1) become
  essential, as they always should have been. The docs and the policy page say so.
- PRD's "removing originals is opt-in" is replaced by this decision for exact rebuilds;
  lossy removal stays opt-in and confirmed.
