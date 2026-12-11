# 0012. Faces and people: opt-in, local, append-only faces with a changeable grouping

- Status: Accepted
- Date: 2026-12-11

## Context
"Find every photo of Mak Long" is one of the most asked-for searches in a family or
organisation archive, and naming people is work archivists already do by hand. Face data is
also the most sensitive data the archive can hold: biometric under PDPA and GDPR, and
impossible to take back once leaked. The popular high-accuracy models (InsightFace, the
ArcFace weights) are non-commercial, which rule 2 forbids as a default.

## Decision
- A `faces` analysis module, **off by default**: it runs only when `faces` is added to
  `analysis.modules`. YuNet (MIT) finds faces and five landmarks on the 2560 px access copy;
  SFace (Apache-2.0) turns each aligned face into a unit 128-d vector. Both run through
  OpenCV's face API on the CPU. The weights (about 37 MB) download once into the model cache.
- `faces` rows are AI output, append-only per analysis run like detections (ADR 0006).
- **Grouping is a separate, changeable index**: `faces.person_id`. After each faces batch a
  `people.cluster` job (1) adds new faces to a known person when they are close to that
  person's centre (`analysis.faces_match`, cosine 0.5), then (2) groups the rest by
  average-linkage clustering (scikit-learn, BSD): two groups join while their faces are on
  average at least `analysis.faces_cluster` (cosine 0.4) alike, and every group of two or
  more faces becomes an unnamed person. HDBSCAN, the first plan, found no group at all on a
  small real library (three photos of one person among five faces), because density
  clustering needs many faces; a similarity threshold behaves the same on 5 faces or 30,000.
- People decide: names are only set by people; merging locks the moved faces
  (`assigned_by = "human"`) so clustering never regroups them (rule 4). Unnamed people left
  without faces are removed; named ones stay.
- Face data never leaves the machine (rule 8): no external provider, no faces in chat, face
  crops served with a private, one-hour cache. The REST API (the archive's own clients)
  gets names, boxes and the `person` filter, never vectors or crops. **MCP shares no faces
  or names**: the assistant behind it may be a hosted model, so `get_asset` leaves people
  out and search hides "people" match reasons (a photo found by a name the assistant typed
  still matches).
- People fix groups by hand: "not this person" (the face is left alone by clustering from
  then on), split faces into a new person, move faces to a named person, and "Who is this?"
  for faces seen once, with up to three look-alike suggestions (cosine 0.3 and up).
- Names of people who are not hidden join the search text (`people` field); hiding someone
  also takes them out of search.
- **Turning the module off offers deletion**: the People page (admin) and
  `pixelarchive people purge` delete every face, person, name and face analysis run in one
  audited transaction. Photos and other analyses stay.

## Consequences
- SFace is less accurate than ArcFace-class models, especially for children, profiles and
  low light; expect more groups to merge by hand. A better licensed model can be added as a
  provider later without changing the schema (vectors are per run).
- Re-running the module makes new face rows; their grouping is redone by matching to known
  people's centres, so names carry over, but faces moved by hand in old runs must be matched
  again (they usually are, being close to the centre).
- Clustering reads every new, unmatched face into memory and compares them pairwise: fine
  for thousands of faces at a time (step 1 removes most faces of known people first); a very
  large first run may need batching later.

## Update 2026-12-11: accuracy on a real family library
- **Two-scale detection.** YuNet finds faces of about 10-300 px in its input; one pass at
  1920 px missed a face close to the camera (42% of the width, 0.71 confidence). The
  analyzer now runs at 1920 px and 960 px and keeps the most confident box where they
  overlap (IoU > 0.4). Model version 2, so AI re-index ("outdated") picks it up.
- **Stricter grouping.** Two family members scored 0.45-0.55 in SFace and were grouped as
  one person, while true pairs scored 0.64-0.70. `faces_cluster` is now 0.6 and
  `faces_match` 0.65: a wrong merge is harder to notice than a split, which "Merge" fixes.
- **Groups survive re-runs.** A re-run makes new face rows; each new face now takes the
  person and any "not this person" decision of the face at the same place (IoU >= 0.5) in
  the newest earlier run. Names and corrections are kept; only faces new to that photo are
  grouped again with the current thresholds.

## Update 2026-12-11: InsightFace as an optional provider
- `faces.insightface` runs SCRFD + ArcFace (buffalo_l or buffalo_s) with onnxruntime, without
  the `insightface` package. The weights are non-commercial research only, so rule 2 applies:
  never a default, chosen in config, a warning logged on each load, documented in
  `docs/models.md`, and downloaded by the user's server from the InsightFace release rather
  than shipped.
- Grouping bars are per provider (`services/people.py` `LIMITS`); `faces_match` and
  `faces_cluster` override them only when set.
- Vectors of different models are never compared: matching and clustering use the faces
  whose vectors come from the same model as the newest face. While AI re-index moves a
  library to the new provider, faces not yet re-analysed keep their person; carry-over by
  box gives the new faces the same person and corrections.

