# Models and their licences

Every model PixelArchive can download is listed here with its licence (AGENTS.md rule 2).
Defaults must allow commercial use; restricted models may only be optional providers that log a
licence warning when enabled.

| Module | Provider | Model | Licence | Default | Notes |
|---|---|---|---|---|---|
| embed | `siglip2` | [google/siglip2-base-patch16-224](https://huggingface.co/google/siglip2-base-patch16-224) | Apache-2.0 | yes | Multilingual text tower (Gemma tokenizer), 768-d. About 1.5 GB of weights, downloaded once into `<library>/models` (`analysis.model_dir`). Runs on CPU; a GPU is optional. |
| embed | `fake` | none | n/a | tests | Deterministic colour vectors; no download. |

Larger SigLIP 2 variants (`-so400m-patch14-384`, …) are Apache-2.0 too and work by setting
`PIXELARCHIVE_ANALYSIS__EMBED_MODEL`. Switching models adds new embeddings next to the old ones
(append-only); run `pixelarchive analyze --all` to fill them.
