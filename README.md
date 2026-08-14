# Pi Document Reader

A self-hosted document text-extraction web app for the Raspberry Pi 5. Upload
a PDF (or image), watch the OCR happen **live** — animated progress bar, page
thumbnails filling in, recognized text streaming word by word — and keep every
document, its page previews, logs, and extracted text stored on the Pi.

Runs fully offline: OCR is done locally by [GLM-OCR](https://huggingface.co/zai-org/GLM-OCR)
via [Ollama](https://ollama.com), with Tesseract as a fast classic engine.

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
- **Model choice per document** — GLM-OCR (default, best quality, slow),
  any other Ollama vision model (e.g. qwen3.5:4b), or Tesseract
  (~100× faster, great for clean printed text, no table structure).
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
                                  └── Worker thread (one OCR job at a time, FIFO)
                                        └── PyMuPDF render ──> Ollama / Tesseract
                                  SQLite (WAL) + storage/<doc_id>/
```

- **One job at a time.** A single background worker thread pulls document ids
  from a FIFO queue — the OCR model saturates all four Pi cores, so
  concurrency would only slow everything down. Other uploads show "queued"
  with their position.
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
- **Persistence.** SQLite (WAL mode) holds a `documents` table
  (status: queued → rendering → ocr → done/error) and a `pages` table
  (per-page status + text), written as each page finishes. Files live in
  `storage/<doc_id>/`: `original.pdf`, `pages/`, `thumbs/`, `result.md`,
  `log.txt`.

## Project layout

| File | Role |
|---|---|
| `app.py` | Flask app factory; starts the worker thread |
| `config.py` | All constants: models, prompts, DPI, timeouts, limits |
| `db.py` | SQLite schema + query helpers (per-thread connections) |
| `ocr_service.py` | PDF rendering, thumbnails, Ollama/Tesseract engines, cancellation checks |
| `events.py` | EventBroker: pub/sub + live partial-text state for snapshots |
| `worker.py` | The background worker: pipeline, DB writes, logging, cancel, crash requeue |
| `routes.py` | All HTTP routes incl. the SSE generator and log viewer |
| `templates/` | `base` / `index` / `document` / `logs` (Jinja, dark theme) |
| `static/` | `app.css`, `app.js` (upload+list), `document.js` (live view), `viewer.js` (fullscreen viewer) |
| `gunicorn.conf.py` | 1 worker / gthread ×16 (required: broker+queue are in-process) |
| `deploy/` | systemd unit, Apache conf, `install.sh` |

## Install (already done on this Pi)

```bash
# App dependencies (PEP 668 → venv required)
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt

# Models
ollama pull glm-ocr:q8_0            # 1.6 GB, the OCR specialist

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
- **Stopping a GLM job** can take a couple of minutes if the model is in its
  silent "prefill" phase — cancellation is checked between streamed tokens.
- The database is `documents.db` (SQLite, WAL); deleting a document removes
  its DB rows and its whole `storage/<id>/` directory.

## Speed on a Raspberry Pi 5 (measured)

| Engine | Per page | 248-page PDF | Best for |
|---|---|---|---|
| `glm-ocr:q8_0` | ~2–3 min | many hours | Quality markdown, tables, tricky layouts |
| `qwen3.5:4b` | slower than GLM | — | Experiments |
| `tesseract` | ~1.4 s | ~10 min | Clean printed text, big documents |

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
