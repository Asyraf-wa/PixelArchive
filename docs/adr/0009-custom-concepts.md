# 0009. Custom concepts: logistic regression on stored embeddings

- Status: Accepted
- Date: 2026-12-10

## Context
Curators want labels the built-in models do not know: an organisation's logo, a department
uniform, one building. They can mark 10–20 examples but will not label thousands. Every photo
already has a unit-length image embedding (ADR 0007), and AI output must stay append-only and
must never override people's tags (ADR 0006, AGENTS.md rules 3–4).

## Decision
- A concept is a small linear classifier on the current embeddings: L2-regularised logistic
  regression fitted with numpy by Newton's method (IRLS). No scikit-learn: numpy is already a
  core dependency and the problem is a few thousand rows at most. Training takes about a second.
- Examples: photos marked positive or negative, plus photos people tagged with the concept's
  tag (positive) and photos where people removed that tag (negative). Up to 1,000 random
  library photos are background negatives. Photos as close to an example as the examples are
  to each other are left out of the background, so unmarked look-alikes do not teach the model
  to reject its own examples.
- Classes are weighted (positives 1, negatives 2) and the default threshold is 0.6; the curator
  moves the threshold on a live preview that also lists "unsure" photos near the threshold,
  which are the most useful next examples.
- Training stores weights only. **Apply** copies them to `applied_*` and queues
  `concept.apply`, which gives each photo whose result changed a new `analyses` row
  (module `concept:<id>`, `model_version` = training version) and, on a match, a
  `tags` row with `source = concept` and the probability as confidence. A photo that no longer
  matches gets an empty run, which hides the old tag. After every embed batch the job runs again
  for applied concepts, so new photos are tagged as they arrive.
- Deleting a concept clears `is_current` on its runs; the rows stay.

## Consequences
- Concept tags flow through the existing tag display, search docs, removal (a rejection row)
  and exports with no special cases.
- Re-applying is idempotent and cheap: one matrix product, rows only where results change.
- A change of embedding model invalidates the weights; the page says so and refuses to apply
  until the concept is trained again.
- Scores are probabilities from a few examples, not calibrated truths; the preview and the
  threshold are the guard. Quality depends on the embedder (SigLIP 2 by default).
