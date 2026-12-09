# Models and their licences

Every model PixelArchive can download is listed here with its licence (AGENTS.md rule 2).
Defaults must allow commercial use; restricted models may only be optional providers that log a
licence warning when enabled.

| Module | Provider | Model | Licence | Default | Notes |
|---|---|---|---|---|---|
| embed | `siglip2` | [google/siglip2-base-patch16-224](https://huggingface.co/google/siglip2-base-patch16-224) | Apache-2.0 | yes | Multilingual text tower (Gemma tokenizer), 768-d. About 1.5 GB of weights, downloaded once into `<library>/models` (`analysis.model_dir`). Runs on CPU; a GPU is optional. |
| embed | `fake` | none | n/a | tests | Deterministic colour vectors; no download. |
| detect | `rtdetr` | [PekingU/rtdetr_v2_r18vd](https://huggingface.co/PekingU/rtdetr_v2_r18vd) | Apache-2.0 | yes | COCO's 80 objects, Malay names in `analysis/labels.py`. About 80 MB. Objects under `analysis.detect_min_confidence` (0.5) are not kept. Not Ultralytics YOLO (AGPL). |
| detect | `fake` | none | n/a | tests | One "object" for pictures dominated by one colour. |
| caption | `florence2` | [florence-community/Florence-2-base](https://huggingface.co/florence-community/Florence-2-base) | MIT | yes | Short and detailed English captions; native in transformers (no remote code). About 0.5 GB. Malay captions are a later translation step. |
| quality | `basic` | none | n/a | yes | Laplacian sharpness and exposure from pixels (numpy). The aesthetic part reads the SigLIP 2 embedding against a "beautiful photo" / "bad snapshot" prompt pair, so no extra model. |
| caption | `fake` | none | n/a | tests | Names the main colour. |

Larger SigLIP 2 variants (`-so400m-patch14-384`, …) are Apache-2.0 too and work by setting
`PIXELARCHIVE_ANALYSIS__EMBED_MODEL`. Switching models adds new embeddings next to the old ones
(append-only); run `pixelarchive analyze --all` to fill them.
