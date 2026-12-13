# 0021: Try a changed AI model before re-indexing

Status: Accepted (2026-12-13)

## Context

Changing an AI model (say a new caption model) and re-indexing replaces what everyone sees
for every photo in scope. Results are append-only (ADR 0006), so a re-index can be undone by
hand, but people want to judge a model on their own photos before it runs for hours and
before its results appear in search and exports.

## Decision

- The AI re-index preview offers **Try on N photos first** (N = 8) for modules whose output a
  person can read: captions, objects/tags and text (OCR). Embeddings, quality scores and
  faces are numbers or private data and are not offered.
- The samples are spread evenly over the photos the plan would run. A job (`analysis.trial`)
  runs the configured analyzer on them through the normal `run_batch`, with `trial=True`:
  the run and its children are stored like any other (`params.trial = true`), marked done,
  and **never made current**. No search refresh, webhook, dependent module, face carry-over
  or embedding index follows. Every reader of AI results already selects current runs only,
  so the trial is invisible outside its compare page.
- The job's payload keeps the current run of each sample at trial time and the scope; its
  result names the trial runs. The compare page reads both and shows them side by side,
  with how many photos change. Accepting is the ordinary re-index with the same scope.

## Consequences

- No schema change: the trial lives in a job row and non-current analyses.
- Trial runs are history like any superseded run and go when old runs are pruned.
- A trial uses the worker's GPU or CPU time for a few photos; the page polls until done and
  says the worker must be running.
