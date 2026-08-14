# Pi Document Reader

A self-hosted document text-extraction web app for the Raspberry Pi 5. Upload
a PDF (or image), watch the OCR happen **live** — animated progress bar, page
thumbnails filling in, recognized text streaming word by word — and keep every
document, its page previews, logs, and extracted text stored on the Pi.

Then let a **local LLM read it for you**: pick any installed Ollama model and
watch it think and write a document profile live, one result per model, with
timing and token statistics so you can compare them side by side.

Runs fully offline: Tesseract is the default OCR engine, with
[GLM-OCR](https://huggingface.co/zai-org/GLM-OCR) and other vision models
available through [Ollama](https://ollama.com).

**App URL:** `http://<pi-hostname>/docs/` (e.g. http://pi5ai/docs/)

## Features

- **Upload** PDFs and images (png/jpg/webp) by drag-and-drop, with a real
  upload progress bar (100 MB limit).
- **Live processing view** — Server-Sent Events stream every step to the
  browser: phase progress (Upload → Render → OCR → Done) with a
  time-remaining estimate, a thumbnail grid that fills in as pages render,
  the model's text streaming token-by-token with a blinking caret, and an
  activity log. Reloading the page mid-job restores the full state.
- **Document list** with pulsing status badges, page counts, and per-row delete.
- **Fullscreen page viewer** — click any thumbnail: prev/next (arrow keys),
  zoom (+/−/0, Ctrl+wheel), drag-to-pan, click outside or Escape to close,
  and a side-by-side view of page image + extracted text.
- **Model choice per document** — Tesseract (default, ~100× faster, great for
  clean printed text, no table structure), GLM-OCR (best quality, slow), or any
  other Ollama vision model.
- **AI summaries** — once text is extracted, pick a local model and a style
  (Document profile / Brief summary / Key points / Facts & figures, plus an
  optional free-text question) and watch it work: reasoning models show their
  hidden thinking dimmed, the answer streams in as Markdown. **Every run is
  kept**, so several models can be compared from one tab strip, each with its
  own statistics — duration, load time, prompt/output tokens, tokens per
  second, and which pages it read.
- **Stop / Retry / Delete any document in any state.** Retry can switch model.
- **Per-document logs** — every step is appended to `storage/<id>/log.txt`;
  the 📜 Logs button opens a color-coded, live-tailing viewer.
- **Results** stored as per-page text plus a combined, downloadable
  `result.md`.
- Jobs survive restarts/reboots: interrupted documents are re-queued
  automatically on service start.

## How it works

```
Browser ── HTTP + SSE ──> Apache :80 (/docs prefix, mod_proxy_http)
                            └─> gunicorn 127.0.0.1:5000 (1 worker, gthread ×16)
                                  ├── Flask routes (upload, pages, SSE, results)
                                  ├── EventBroker (in-memory pub/sub + live snapshots)
                                  └── Worker thread (one job at a time, FIFO)
                                        ├── OCR:     PyMuPDF render ─> Ollama / Tesseract
                                        └── Summary: first pages of text ─> Ollama
                                  SQLite (WAL) + storage/<doc_id>/
```

- **One job at a time.** A single background worker thread pulls jobs —
  `("doc", id)` for OCR, `("summary", id)` for a summary — from one FIFO
  queue. The models saturate all four Pi cores, so concurrency would only slow
  everything down. Other uploads show "queued" with their position.
- **Rendering.** PyMuPDF renders each PDF page to PNG at the chosen DPI into
  `storage/<id>/pages/`, plus a thumbnail into `storage/<id>/thumbs/`.
- **OCR.** For Ollama models, each page image is sent with `stream=True`;
  every token delta is fanned out live. GLM-OCR uses its documented
  `"Text Recognition:"` prompt; other models get a generic markdown-OCR
  prompt. `tesseract` is a pseudo-model id that shells out to
  `tesseract -l nor+eng` instead. A 4096-token cap per page stops the small
  OCR models' occasional infinite repetition loops.
- **Live updates.** The worker publishes events (`progress`,
  `page_rendered`, `stream_chunk`, `page_done`, `done`, `error`, …) to an
  in-process broker; each open document page holds an SSE connection fed
  from a per-subscriber queue. The first SSE frame is always a **snapshot**
  rebuilt from SQLite plus the broker's partial-text buffer, so reconnects
  and reloads lose nothing. A `: ping` heartbeat every 15 s keeps the Apache
  proxy from timing out; the events endpoint is exempted from mod_deflate
  so it is never buffered.
- **Summaries.** The first `SUMMARY_PROFILE_PAGES` (3) pages that actually
  contain text are sent to the chosen model — enough for a document profile,
  and small enough that prefill stays quick on a CPU. Blank pages are skipped,
  so the stats say which pages were really read. Output and hidden `thinking`
  tokens stream separately; Ollama's final chunk carries the timings and token
  counts that end up in the stats chips.
- **Memory safety.** Ollama keeps a model resident for five minutes and, on a
  CPU host, will hold up to three at once — enough to OOM an 8 GB Pi when you
  compare a 1.7B model with an 8B one, which is exactly how this Pi crashed on
  2026-08-14. Before every Ollama job the app evicts any other resident model
  (`keep_alive=0`), and after a Stop it waits for the abandoned request to
  drain before loading the next model. Full post-mortem, the measured RAM cost
  of every model, and the system hardening:
  **[docs/memory-and-crashes.md](docs/memory-and-crashes.md)**.
- **Persistence.** SQLite (WAL mode) holds a `documents` table
  (status: queued → rendering → ocr → done/error) and a `pages` table
  (per-page status + text), plus a `summaries` table (one row per run: model,
  style, text, thinking, source pages, token counts and timings), written as
  each page finishes. Files live in
  `storage/<doc_id>/`: `original.pdf`, `pages/`, `thumbs/`, `result.md`,
  `log.txt`.

## Project layout

| File | Role |
|---|---|
| `app.py` | Flask app factory; starts the worker thread |
| `config.py` | All constants: models, prompts, DPI, timeouts, limits |
| `db.py` | SQLite schema + query helpers (per-thread connections) |
| `ocr_service.py` | PDF rendering, thumbnails, Ollama/Tesseract engines, cancellation, model eviction |
| `summarizer.py` | Summary prompts/presets, model listing, streaming + stats |
| `events.py` | EventBroker: pub/sub + live partial-text state for snapshots |
| `worker.py` | The background worker: pipeline, DB writes, logging, cancel, crash requeue |
| `routes.py` | All HTTP routes incl. the SSE generator and log viewer |
| `templates/` | `base` / `index` / `document` / `logs` (Jinja, dark theme) |
| `static/` | `app.css`, `app.js` (upload+list), `document.js` (live view), `viewer.js` (fullscreen viewer) |
| `gunicorn.conf.py` | 1 worker / gthread ×16 (required: broker+queue are in-process) |
| `deploy/` | systemd unit, Apache conf, `install.sh`, Ollama single-model drop-in |
| `docs/` | [memory-and-crashes.md](docs/memory-and-crashes.md) — RAM budget, model costs, the OOM post-mortem |

## Install (already done on this Pi)

```bash
# App dependencies (PEP 668 → venv required)
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt

# Models
ollama pull glm-ocr:q8_0            # 1.6 GB, the OCR specialist
ollama pull qwen3:1.7b              # 1.4 GB, tiny reasoning model
ollama pull llama3.2:3b             # 2.0 GB, fastest summarizer here
ollama pull gemma3:4b               # 3.3 GB
ollama pull llama3.1:8b             # 4.9 GB — needs ~6.2 GB RAM to run

# System integration: Tesseract + systemd service + Apache /docs proxy
sudo bash deploy/install.sh
```

The Apache prefix is `/docs` (see `deploy/pidocreader-apache.conf`); the app
learns it from the `SCRIPT_NAME=/docs` environment variable in the systemd
unit — change both to move the app.

## Operations

```bash
sudo systemctl restart pidocreader     # restart the app
sudo journalctl -u pidocreader -f      # follow service logs
```

- **Restarting mid-job** re-queues the interrupted document; it re-renders
  and re-OCRs from page 1.
- **Stop is immediate** (~100 ms) for both OCR and summaries: each Ollama
  request runs in a helper thread the worker polls, so Stop abandons a request
  blocked in prefill instead of waiting for it. The abandoned request keeps
  Ollama busy until it notices the dead connection, so the next job waits
  (up to 90 s) for it to drain rather than loading a second model on top.
- The database is `documents.db` (SQLite, WAL); deleting a document removes
  its DB rows and its whole `storage/<id>/` directory.

## Speed on a Raspberry Pi 5 (measured)

| Engine | Per page | 248-page PDF | Best for |
|---|---|---|---|
| `glm-ocr:q8_0` | ~2–3 min | many hours | Quality markdown, tables, tricky layouts |
| `qwen3.5:4b` | slower than GLM | — | Experiments |
| `tesseract` | ~1.4 s | ~10 min | Clean printed text, big documents |

Summarizing one 3-page profile (~900 prompt tokens), measured end to end
including model load:

| Model | Total | Load | Output tokens | tok/s |
|---|---|---|---|---|
| `llama3.2:3b` | 83 s | 27 s | 103 | 3.7 |
| `gemma3:4b` | 110 s | 43 s | 110 | 3.4 |
| `llama3.1:8b` | 223 s | 61 s | 132 | 1.8 |
| `qwen3:1.7b` | 399 s | 46 s | 726 (mostly thinking) | 2.4 |

`llama3.1:8b` needs ~6.2 GB resident — it fits, but leaves under 1 GB free on
an 8 GB Pi. Prefer the 3–4B models unless you want to show the size/quality
tradeoff. Resident cost for every model is tabulated in
[docs/memory-and-crashes.md](docs/memory-and-crashes.md).

A practical workflow: run big documents through Tesseract first, then re-run
selected documents through GLM-OCR (Retry button → model picker) when you
need tables or better structure.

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
# raspberry-pi-document-reader
