# Pi Document Reader

A self-hosted **model-testing bench** for document OCR and summarization on
a Raspberry Pi 5. Upload a PDF or image, watch it get recognized live, then
compare engines, DPI settings, and local LLMs against each other — every
attempt is kept as its own row, with timing and token metrics, so you can
actually decide which model is worth the wait.

Runs fully offline: Tesseract is the default OCR engine (fast, no vision
model needed), with [GLM-OCR](https://huggingface.co/zai-org/GLM-OCR) and
other vision models available through [Ollama](https://ollama.com) for
harder documents.

**App URL:** `http://<pi-hostname>/docs/` (e.g. `http://pi5ai/docs/`)

## What it is now

The app started as a single-shot "upload, OCR, done" tool. It has since
grown into a bench for comparing OCR engines and summary models on the
same document:

- Every OCR attempt is an **OCR run** — its own database row with its own
  pages, timings and token counts. Retrying a document, or picking a
  different engine/model/DPI, never overwrites a previous attempt; it adds
  a new run you can switch back to.
- Every summary attempt is likewise its own row: model, preset, output
  language, source pages, and full timing/token stats, so several models'
  summaries of the same document sit side by side.
- Runs and summaries can be **rated** (1-5) and annotated with **notes**,
  and two runs (or two summaries) can be **compared** directly in the UI.
- Every OCR/summary job — including model pulls — goes through one visible,
  **pausable queue**, shown live on a dedicated Jobs page.
- Ollama models, the Ollama host, default DPI/engine, Tesseract languages,
  and the default summary output language are all editable at runtime from
  a **Settings** page — no restart, no config.py edit.
- An **About** page shows live Pi health (RAM, temperature, throttling,
  disk) and which models Ollama currently holds resident.

See [docs/architecture.md](docs/architecture.md) for how the pieces fit
together (single worker thread, FIFO job queue, SSE event broker, schema,
storage layout, the settings overlay) and
[docs/memory-and-crashes.md](docs/memory-and-crashes.md) for the RAM rules
that shape all of it. [CONTEXT.md](CONTEXT.md) is the glossary — the exact
meaning of "run", "job", "active run", "engine", "preset", and friends.

## Feature tour

- **Upload** PDFs and images (png/jpg/webp) by drag-and-drop, with a real
  upload progress bar (100 MB limit).
- **Document page, tabbed** — Details / Previews / Text / AI:
  - **Details** — status, model/engine, DPI, timings, file sizes on disk.
  - **Previews** — the page thumbnail grid, filling in live as pages
    render; click a thumbnail for a fullscreen page viewer (prev/next,
    zoom, pan, page image next to its extracted text).
  - **Text** — the recognized text of the document's *active* run, with a
    run selector to switch which OCR run is "active" (**Make this run
    active**) and a downloadable combined `result.md`.
  - **AI** — launch a summary against any installed (non-OCR-only) Ollama
    model, pick a preset (Document profile / Brief summary / Key points /
    Facts & figures / Translate) and an output language, watch it stream
    live (reasoning models show hidden `thinking` dimmed), and compare any
    two runs or summaries side by side with their stats.
- **Jobs page** — every queued/running/recent OCR run, summary, and model
  pull in one FIFO list, live over SSE, with a **Pause/Resume queue**
  toggle: pausing lets whatever is running finish, but starts nothing new
  until resumed.
- **Settings page** — manage installed Ollama models (pull new ones with
  live progress, delete unused ones, see resident/size/capabilities),
  set the Ollama host URL and test the connection, set default render DPI
  and default OCR model, choose which Tesseract languages are installed,
  and set a default summary output language.
- **About page** — live Pi model, hostname, OS, uptime, RAM/swap/zram
  usage, disk usage, CPU temperature and throttling flags, and whether
  gunicorn and Ollama are up (no Apache probe exists — Apache sits in
  front of the app, so a probe from inside it couldn't see Apache's own
  state anyway).
- **Stop / Retry / Delete** any document, run, or summary — Retry works
  in any state; Delete of a queued/running *run* is refused until it is
  stopped first (Delete of a queued/running *summary* stops it for you).
  Retry can switch engine, model, or DPI without losing earlier attempts.
- **Per-document logs** — every step is appended to
  `storage/<id>/log.txt`; the document page can tail it live.
- Jobs survive restarts/reboots: interrupted runs and summaries are
  re-queued or marked "Interrupted by a server restart" on service start.

## Install / run

```bash
# App dependencies (PEP 668 -> venv required)
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt

# Models (pull more, or manage them later from the Settings page)
ollama pull glm-ocr:q8_0            # the OCR specialist
ollama pull llama3.2:3b             # fast, small summarizer
ollama pull gemma3:4b
ollama pull llama3.1:8b             # slow, needs ~6.2 GB RAM resident

# System integration: Tesseract + systemd service + Apache /docs proxy +
# a single-resident-model Ollama drop-in
sudo bash deploy/install.sh
```

`deploy/install.sh` installs `apache2` and `tesseract-ocr`, installs
`deploy/ollama-single-model.conf` as an Ollama systemd drop-in
(`OLLAMA_MAX_LOADED_MODELS=1`), installs `deploy/pidocreader.service`
(gunicorn under systemd, `Restart=on-failure`), and installs
`deploy/pidocreader-apache.conf` (reverse proxy at `/docs`, learned by the
app from the `SCRIPT_NAME=/docs` environment variable in the systemd
unit — change both to move the app to a different path).

Run the test suite with:

```bash
.venv/bin/pip install -r requirements-dev.txt
.venv/bin/python -m pytest -q
```

## Operations

```bash
sudo systemctl restart pidocreader     # restart the app (needs sudo)
sudo journalctl -u pidocreader -f      # follow service logs
```

Without sudo, `pkill -9 -f gunicorn` kills the gunicorn process; systemd's
`Restart=on-failure` brings it back in a few seconds. A clean `TERM`
(plain `pkill gunicorn`, no `-9`) exits gunicorn gracefully and does
**not** count as a failure, so it will not trigger that restart.

- **Restarting mid-job**: only a run/summary still *queued* (never
  actually started) is re-enqueued unchanged. A run/summary already
  `rendering`/`ocr`/`running` when the restart happened is instead marked
  `error` — `"Interrupted by a server restart"` — rather than resumed; a
  deliberate choice, not a gap: a fresh run/summary is cheap to relaunch,
  and trusting a crashed process's mid-flight recognized text/summary
  text is not.
- **Stop is near-instant** for both OCR and summaries: each Ollama request
  runs in a helper thread the worker polls, so Stop abandons a request
  blocked in prefill instead of waiting for it. The abandoned request
  keeps Ollama busy until it notices the dead connection, so the next job
  waits (up to 90 s) for it to drain rather than loading a second model
  on top.
- The database is `documents.db` (SQLite, WAL); deleting a document
  removes its DB rows (`ocr_runs`, `run_pages`, `summaries`, cascaded) and
  its whole `storage/<id>/` directory.

## Measured performance

Numbers below were measured on this Pi 5 (8 GB) and are quoted, not
re-derived — see [docs/memory-and-crashes.md](docs/memory-and-crashes.md)
for the full tables and how they were taken.

| Engine | Per page | Notes |
|---|---|---|
| `tesseract` | ~1.4 s | default; a 248-page PDF finishes in ~10 min |
| `glm-ocr:q8_0` | ~2-3 min | best quality/structure, much slower |

Per-run token counts depend on the Ollama model runner actually sending
a final metrics chunk (`prompt_eval_count`/`eval_count`) on the chat
stream — not every model does. `glm-ocr:q8_0` on Ollama 0.32.11 was
observed (2026-08-22, runs 17/18 on doc 903) to end its stream on a
natural stop with no `done=True` chunk at all (only a `num_predict`-
forced "length" stop sends one), so those runs show a real duration but
no token counts; `qwen3` and other text/summary models do send it. This
is an upstream model-runner quirk, not a bug in this app — duration
always falls back to wall-clock timing either way.

Every model needs meaningfully more RAM resident than its file size (KV
cache at `num_ctx 8192`), and **two models must never be resident
together** on this 7.9 GB Pi — that is what crashed it on 2026-08-14.
`docs/memory-and-crashes.md` tabulates the resident-RAM cost of every
model in use here and the two fixes (eviction before load, draining an
abandoned request before the next job starts) that keep it from
recurring.

## Project layout

| File | Role |
|---|---|
| `app.py` | Flask app factory; starts the worker thread |
| `config.py` | Fallback constants: models, prompts, DPI, timeouts, limits |
| `db.py` | SQLite schema + migrations + query helpers (per-thread connections) |
| `ocr_service.py` | PDF rendering, thumbnails, Ollama/Tesseract engines, cancellation, model eviction |
| `summarizer.py` | Summary prompts/presets, model listing, streaming + stats |
| `events.py` | EventBroker: pub/sub + live partial-text state for SSE snapshots |
| `worker.py` | Background worker: FIFO job queue, pause/resume, DB writes, logging, cancel, crash requeue |
| `routes.py` | All HTTP routes, incl. SSE generators, Jobs, Settings, About |
| `system_info.py` | Pi/system health snapshot for the About page |
| `doc_stats.py` | Per-document on-disk footprint (bytes by category) |
| `templates/` | `base` / `index` / `document` / `jobs` / `settings` / `about` (Jinja, dark theme) |
| `static/` | CSS + JS (upload/list, tabbed document view, fullscreen viewer, jobs, settings, about) |
| `gunicorn.conf.py` | `workers=1` / `gthread` × 16 (required: queue + broker are in-process) |
| `deploy/` | systemd unit, Apache conf, `install.sh`, Ollama single-model drop-in |
| `docs/` | [architecture.md](docs/architecture.md), [memory-and-crashes.md](docs/memory-and-crashes.md), [adr/](docs/adr/) |

## Notes

- The OCR service layer was adapted from
  [Local-OCR](https://github.com/w512/Local-OCR) (`ocr_service.py`), reworked
  for persistent storage, empty-page tolerance, cancellation, and web events.
- The Raspberry Pi AI HAT+ (Hailo-8) is **not** used: it runs compiled vision
  CNNs (YOLO-style) and cannot execute OCR language models. A future
  extension could use it for page-layout detection to crop regions before OCR.
- GLM-OCR officially supports 8 languages (not Norwegian); Latin-script
  Norwegian mostly works, but Tesseract is installed with `nor` for proper
  Norwegian support. If GLM quality disappoints on Norwegian documents,
  PaddleOCR-VL via llama.cpp (109 languages) is the documented fallback.
