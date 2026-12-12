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
| caption | `florence2` | [florence-community/Florence-2-base](https://huggingface.co/florence-community/Florence-2-base) | MIT | yes | Short and detailed English captions; native in transformers (no remote code). About 0.5 GB. Malay comes from the `translate` provider. |
| translate | `opus` | [Helsinki-NLP/opus-mt-en-mul](https://huggingface.co/Helsinki-NLP/opus-mt-en-mul) | Apache-2.0 | off (opt-in) | Translates English captions into `analysis.caption_languages` when set, e.g. `["ms"]` (off by default, decided 2026-12-09 after a check on real photos; target token `zlm_Latn`: the card says `zsm_Latn`, which the tokenizer lacks). About 300 MB. Quality is fair: simple captions read well, some words come out wrong ("bansa" for bangku). Captions are translated sentence by sentence (Marian drops sentences from paragraphs). Translations are shown with a "Machine translated" label and the English original, and are **not** indexed for search, so a wrong word cannot cause false matches.  NLLB is CC-BY-NC and ruled out; MADLAD-400 (3B) is too big for small machines. |
| translate | `fake` | none | n/a | tests | Word-for-word lookup of a few words. |
| quality | `basic` | none | n/a | yes | Laplacian sharpness, subject sharpness (sharpest tiles), exposure and noise (Immerkaer) from pixels (numpy). The aesthetic part reads the SigLIP 2 embedding against a "beautiful photo" / "bad snapshot" prompt pair, so no extra model. |
| caption | `fake` | none | n/a | tests | Names the main colour. |
| ocr | `tesseract` | Tesseract 5 with `msa` + `eng` data (`analysis.ocr_model`) | Apache-2.0 | yes | System package, not a Python dependency or a download at run time: `tesseract-ocr tesseract-ocr-eng tesseract-ocr-msa` (about 30 MB, in the Docker image). Reads the access copy (2048 px by default, `media.access`); words are grouped into lines, and lines under `analysis.ocr_min_confidence` (0.6) or mostly punctuation are dropped. Without the binary the module is simply off. Other languages: install `tesseract-ocr-<code>` and add it, e.g. `msa+eng+chi_sim`. |
| faces | `sface` | [YuNet 2023mar](https://huggingface.co/opencv/face_detection_yunet) + [SFace 2021dec](https://huggingface.co/opencv/face_recognition_sface) (OpenCV Zoo) | MIT (YuNet), Apache-2.0 (SFace) | off (opt-in) | Needs the `faces` extra (OpenCV headless, scikit-learn for clustering). About 37 MB, downloaded once. Two passes (1920 and 960 px) so faces close to the camera are found too. Faces under `analysis.faces_min_confidence` (0.8) or `faces_min_size` (24 px) are not kept. CPU only. Face data never leaves the machine. InsightFace weights are non-commercial: only the optional provider below uses them (ADR 0012). Licences checked 2026-12-11 on the OpenCV Zoo READMEs; the training sets are not named there. |
| faces | `insightface` (optional, never a default) | [InsightFace](https://github.com/deepinsight/insightface) buffalo_l: SCRFD-10G + ArcFace R50 (WebFace600K); buffalo_s: SCRFD-500M + MobileFaceNet | **Non-commercial research only** (weights); our code and onnxruntime are MIT | off | ⚠ Licence: for personal, non-commercial use only. Set `analysis.faces_provider = "insightface"`; a warning is logged on every load. Needs the `insightface` extra (onnxruntime). The server downloads the pack from the InsightFace v0.7 release (about 280 MB for buffalo_l, 120 MB for buffalo_s; `analysis.faces_model`); it is never shipped. More accurate than SFace for children and faces at an angle. Own grouping bars (`faces_match` 0.45, `faces_cluster` 0.4). Switching provider: run AI re-index for faces; names and corrections carry over. |
| faces | `fake` | none | n/a | tests | One face per clearly coloured picture; its colour is its identity. |
| ocr | `fake` | none | n/a | tests | One line of text for pictures with dark ink on a light background. |

Larger SigLIP 2 variants (`-so400m-patch14-384`, …) are Apache-2.0 too and work by setting
`PIXELARCHIVE_ANALYSIS__EMBED_MODEL`. Switching models adds new embeddings next to the old ones
(append-only); run `pixelarchive analyze --all` to fill them.
