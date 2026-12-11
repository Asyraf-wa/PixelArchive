# 0011. Chat with the archive: an LLM picks search words and filters, nothing more

- Status: Accepted
- Date: 2026-12-11

## Context
People ask for photos in sentences ("gambar pantai waktu senja tahun lepas"), not in filter
panels. Search already understands words and pictures, but dates, places, cameras and the
"has text" filter must be picked by hand. A language model can do that step. Running one
locally costs RAM a small home server needs for the photo pipeline (a 4B model needs about
4 GB and 10–20 s per question on a desktop CPU); hosted APIs are fast and cheap but are a
third party. The archive holds personal data (faces, OCR'd ID numbers, places) that must not
leave the machine (AGENTS.md rule 8).

## Decision
- One provider shape: any **OpenAI-compatible** `chat/completions` endpoint
  (`chat.base_url`, `chat.api_key`, `chat.model`). DeepSeek is the documented default; Ollama,
  LM Studio, llama.cpp, OpenAI and OpenRouter work by changing settings. Off by default.
- The model gets **one tool, `search_photos`** (words plus typed filters) and must call it.
  Only the question, today's date and, for follow-ups, the earlier questions and their tool
  arguments are sent. **No photo data is sent**: no captions, OCR text, file names, places or
  results. The model never sees the library.
- The search runs here, through the same `hybrid.search` and `Filters` as the search page.
  Place and camera names are matched against this library; names it does not have become
  search words, so a wrong guess widens the search instead of returning nothing.
- The conversation lives in the page (a hidden field with earlier questions and arguments),
  not in the database. Earlier answers are re-run locally, without the model.
- Answers show the model's one-line explanation and the filters as chips that open the same
  search where it can be edited. The page says where questions go (the host, or "nothing
  leaves your network" for a private address).
- REST `POST /api/v1/chat` returns the same interpretation and results. MCP clients already
  have an LLM and use `search_assets` directly.

## Consequences
- Chat is as good as the model's reading of the question; the visible chips make mistakes
  easy to see and fix. Search quality itself does not change.
- Questions sent to a hosted API may be kept by that provider; the page says so. Fully local
  use is a settings change (`chat.base_url` to Ollama).
- No conversation history is stored on the server, so nothing to purge or audit; chat
  changes no state and writes no audit rows.
- The model cannot answer questions about the photos themselves ("who is in this one?");
  that would need sending photo data and is out of scope.
