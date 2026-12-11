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
