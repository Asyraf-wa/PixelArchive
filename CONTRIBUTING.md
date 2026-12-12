# Contributing

Thanks for helping. PixelArchive is MIT licensed; by contributing you agree your work is released under the same licence.

1. Read [AGENTS.md](AGENTS.md). Its hard rules (never delete originals outside the trash flow, no GPL/AGPL deps, append-only AI results, audit every change) apply to every PR.
2. Pick an item from [TODO.md](TODO.md) or an issue labelled `good first issue`. Comment that you are on it.
3. Set up: `docker compose up --build`, or locally `uv sync --all-extras && uv run pre-commit install`.
4. Before you push: `ruff check . && ruff format --check . && mypy && pytest -n auto -m "not gpu"`.
5. Open a PR with a short description, the TODO item it ticks, and screenshots for UI changes. Use Conventional Commits (`feat:`, `fix:`, `docs:` …).

Bigger changes (new module, schema redesign, new dependency with native code): open an issue or a draft ADR in `docs/adr/` first.

Be kind. We follow the [Contributor Covenant 2.1](CODE_OF_CONDUCT.md).
