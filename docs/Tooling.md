# xAIkit — Tooling

**Last Updated**: 2026-09-26  
**Related**: [Master_Index.md](Master_Index.md) · [workflow/tooling.md](templates/agent/workflow/tooling.md) §11

---

Machine / workflow tools to **develop this library** — not the package dependencies in `pyproject.toml`.

## What belongs here

| Include | Do not include |
|---------|----------------|
| CLIs, SDKs, runtimes required to build or run | Libraries listed in `pyproject.toml` |
| Optional helpers the team actually uses | One-off personal preferences unless the project depends on them |
| Verify commands that prove the tool is present | Secrets, API keys, license files |

## Host platforms

| Platform | Notes |
|----------|--------|
| Linux / macOS | `uv` installer; CPython 3.10+ via uv (floor matches xAI SDK) |
| Windows | Same via uv; not the primary CI image |

## Required

| Tool | Why | Install hint | Verify |
|------|-----|--------------|--------|
| Git | Version control | OS package manager | `git --version` |
| uv | Python + deps + pytest | https://docs.astral.sh/uv/ | `uv --version` |
| Python 3.10+ | Package `requires-python` (SDK lockstep) | `uv python install 3.10` | `uv run python --version` |

## Optional

| Tool | Why | Install hint | Verify |
|------|-----|--------------|--------|
| GitHub CLI (`gh`) | Inspect PRs / CI (read-only in Cloud Agents) | https://cli.github.com/ | `gh --version` |
| FastAPI + uvicorn | Run `examples/run_mock_server.py` | `uv run --with fastapi --with "uvicorn[standard]"` | — |

## Services this app consumes *(omit section if none)*

External APIs and services the **running app** calls. Not CLIs or SDKs — those stay in Required / Optional. Not package dependencies. A successor should see this list without reading code.

No secrets, tokens, or key values. Credential **name** only (`.env` variable or vault entry).

| Service | Why the app calls it | Credential name | Docs |
|---------|----------------------|-----------------|------|
| [Add rows or delete section] | | | |

---

## After tools are installed

1. `uv sync --group dev`
2. `uv run pytest`
3. Optional: `uv run python scripts/smoke_meter_mock.py`
4. Optional packaging: `uv build` then install the wheel (see Project verify)

Do not commit `.env` / API keys. Live xAI calls are optional and not default CI. Do not store PyPI tokens in git — publish uses Trusted Publishing.

## Project verify *(agent handoff)*

| Scope | When | Command(s) | Notes |
|-------|------|------------|--------|
| **Cheap / default** | Most code changes | `uv run pytest` | Offline; no API key. Live smokes stay skipped. |
| **Touched package** | Library modules only | `uv run pytest tests/` | Same suite today |
| **Full handoff** | Claiming the kit works | `uv run pytest` and `uv run python scripts/smoke_meter_mock.py` | Still offline |
| **Package** | Wheel / PyPI / hatchling changes | `uv build`; `uv run --isolated --no-project --with dist/*.whl python -c "import xaikit; print(xaikit.__version__)"`; `uv run --isolated --no-project --with dist/*.whl --with pytest pytest tests -o pythonpath= -m "not live"` | Tests the artifact, not `src/` on `PYTHONPATH`. Wheel must not contain `docs/`. |
| **Tests** | Always for Python changes | `uv run pytest` | Canonical wiring prove-out |
| **Live (optional)** | Key present + explicit opt-in | `XAITKIT_LIVE=1 uv run pytest tests/test_live_smoke.py -m live -v` | Needs `XAI_API_KEY`; not CI. Default live: chat (incl. tools / vision ≥8×8 / `service_tier` / `AsyncXaiClient`), catalog persist + `role=video`, files, tokenize, Responses, deferred chat, realtime client-secret mint, unary TTS knobs, `get_tts_voice`, Imagine generate/edit. Extra flags (not default): `XAITKIT_LIVE_VIDEO=1` (start + poll + speaking `reference_audios`; extend also needs `XAITKIT_LIVE_VIDEO_FILE_ID`); `XAITKIT_LIVE_VOICE=1` (STS session); `XAITKIT_LIVE_STT=1` (streaming STT); `XAITKIT_LIVE_TTS=1` (streaming TTS); `XAITKIT_LIVE_EMBED=1` (optional `XAITKIT_LIVE_EMBED_MODEL`); `XAITKIT_LIVE_BATCH=1`; `XAITKIT_LIVE_COLLECTIONS=1` plus `XAI_MANAGEMENT_KEY`; `XAITKIT_LIVE_IMAGE_KNOBS=1` (Imagine 2.0 `2k` + `quality=medium`). |
| **Model watch** | New xAI SKU / resolution on public docs | `uv run python scripts/watch_xai_models.py` | No API key. Diffs models/pricing/Imagine pages vs `scripts/data/xai_models_watch.json`. Release notes are not scanned. The same run can write `scripts/data/xai_public_prices.json` (`--write-prices`). A new slug or resolution is reported on the first scan. A baseline id missing from the live scan is a first miss in `scripts/data/xai_models_watch_pending.json` and is reported as a drop only after a second miss. Daily Actions workflow `.github/workflows/watch-xai-models.yml` commits that pending file in "Commit watch pending file when the scan changes", opens one `xai-models` issue for new ids that are not already listed (the New slugs / New resolutions lines, the title, or a comment) and for drops that are not already on a Dropped slugs or Dropped resolutions line, and commits the price file when the extract changes. A drop stays quiet only when a Dropped line lists it. `--select-unlisted` also stamps `reported_at` in the pending file on a drop already on a Dropped line of an open `xai-models` issue, and the mark step commits that file, so the next scan stays quiet; a New line, a title, or a comment does not count. A side (slugs or resolutions) that extracts nothing is skipped: it is not a miss, its pending ids stay in the pending file, they are omitted from the pending log (the run prints `xAI public docs watch unscanned: slugs skipped` or `xAI public docs watch unscanned: resolutions skipped`), and the match line `xAI public docs match the committed watch baseline` can still print for the scanned side. A flagship the 4.6+ family already covers does not need a kit release. After a real knob change, `--write-baseline` and close the issue. |

## Instructions for AI Agents

- Before claiming code is good, run **Cheap / default**. After packaging/PyPI edits, also run **Package**.
- Do not invent extra required tools. Live-key smokes stay optional and env-gated (`XAITKIT_LIVE=1` plus `XAI_API_KEY` — see Human-TODO Done). Extra spend flags are listed in the Live row above.
- PyPI publish: bump `pyproject.toml` version (and the `PackageNotFoundError` fallback in `src/xaikit/__init__.py`), merge to master, then tag `v<that-version>`. Tree version is `0.6.1` (tag `v0.6.1` when asked). `0.3.0`, `0.3.1`, `0.4.0`, `0.4.1`, `0.5.0`, `0.5.1`, `0.5.2`, `0.5.3`, and `0.6.0` are already tagged, never reuse them. Trusted Publishing, no tokens in the repo. Do **not** dual-write a Human-TODO tag/`procure` row for that (standing). Do not push the tag until asked.
- Security reports: private advisory via `SECURITY.md` (not a public issue). Do not commit secrets.

## Instructions for Humans

- Keep this lean — only what a new machine needs.
- When you adopt a new tool the project depends on, add a row (or tell the agent to).
- Simple ask on a fresh clone: *Install the project tooling for this machine.*
