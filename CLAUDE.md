# CLAUDE.md

## Agent skills

### Issue tracker

Issues live as GitHub issues in `ekstremedia/raspberry-pi-document-reader`, via the `gh` CLI. See `docs/agents/issue-tracker.md`.

### Triage labels

The five canonical triage roles, each label string equal to its name. See `docs/agents/triage-labels.md`.

### Domain docs

Single-context: `CONTEXT.md` and `docs/adr/` at the repo root. See `docs/agents/domain.md`.

## Project

Pi Document Reader: a Flask model-testing bench for OCR + LLM summaries on
a Raspberry Pi 5. Start at [docs/architecture.md](docs/architecture.md)
(request flow, worker/queue, SSE broker, schema, storage layout, settings
overlay) and [CONTEXT.md](CONTEXT.md) (glossary — document, run, job,
active run, engine, preset, resident model, queue).

**Invariants, not tuning knobs**: `gunicorn.conf.py` must stay
`workers = 1` — the job queue and SSE broker are in-process Python objects
with no cross-process sync. Ollama must never hold more than one model
resident at a time (`OLLAMA_MAX_LOADED_MODELS=1`, plus the app's own
eviction before every job) — two models resident together caused a hard
reboot on this Pi on 2026-08-14. See
[ADR-0002](docs/adr/0002-single-process-single-worker.md) and
[docs/memory-and-crashes.md](docs/memory-and-crashes.md).

**Restart** (no passwordless sudo in agent sessions): `pkill -9 -f
gunicorn`. systemd's `Restart=on-failure` brings gunicorn back in a few
seconds. A clean `TERM` (plain `pkill -f gunicorn`, no `-9`) exits
gunicorn gracefully and does **not** trigger that restart.

**Run metrics** (timings, token counts) live on the `ocr_runs` and
`summaries` rows themselves, one row per attempt — never overwritten by a
retry. See [ADR-0001](docs/adr/0001-runs-as-immutable-rows.md).

**Tests**: `.venv/bin/python -m pytest -q`.
