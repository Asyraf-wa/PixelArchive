# 0022. Events: photos grouped by time, place and look; corrections by people are kept

- Status: Accepted
- Date: 2026-12-24

## Context
Organisations think in events ("Sports Day 2024"), but albums must be made by hand. Capture
time, GPS and image embeddings are enough to propose events. The PRD asks for an AI summary;
the only language model wired in is the chat endpoint, often a hosted one, and ADR 0011
promises that captions, places and file names are never sent to it.

## Decision
- **Grouping** (`services/events.py`): a photo joins an event still going on when the last
  photo there is at most 3 h old and, if both have GPS, at most 5 km away. Several events may
  be going on at once, so photographers in two towns are not mixed. Neighbours within 12 h
  that look alike (mean embedding, cosine 0.85) are joined. At least 3 photos. All of it is
  configurable (`events.*`).
- **Only real capture dates count.** Photos dated by the file's modification time are left
  out: a bulk copy would look like one huge event.
- Like people (ADR 0012), events are a changeable index, not append-only AI output. The
  nightly `events.rebuild` job matches new groups to existing events by shared photos, so ids
  and links survive. A photo is in at most one event.
- **People win.** Naming, merging, removing photos or hiding marks an event `curated`: a
  rebuild may add late photos but never deletes it or takes photos out. A photo someone
  removed (`event_assets.event_id` empty) stays out of every event.
- **No language model.** The title is the place or main subject, topics are tags shared by
  40% of the photos, and the summary is the caption of the best photo from the beginning,
  middle and end. They are computed when shown, in the reader's language, so nothing goes
  stale. A written summary may come later, for models on the local network only.
- One event is the photo grid with an `event` filter; "Save as album" gives sharing and export.

## Consequences
- Photos without a capture date never appear in Events; albums remain the way to group them.
- Unrelated photos of one long day in one place become one event; people can take them out.
- 0.85 was chosen with little data. Too many or too few joins are fixed in the settings.
- An automatic event can disappear when its photos do; links to it then show an empty grid.
