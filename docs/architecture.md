# Architecture

Pi Document Reader is a single-process Flask app that turns uploaded
documents into OCR text and, optionally, LLM-written summaries — and keeps
every attempt as its own row so different engines/models can be compared
side by side. This document describes the app as built, for humans working
on the code. For the RAM rules that shaped the worker/queue design, see
[memory-and-crashes.md](memory-and-crashes.md). For the domain vocabulary
(document, run, job, active run, engine, preset, resident model, queue,
etc.), see [CONTEXT.md](../CONTEXT.md).

## Process shape

One gunicorn process, `workers = 1`, `worker_class = "gthread"`, `threads =
16` (`gunicorn.conf.py`). This is not a tuning choice — it is required:
the job queue (`worker.py`) and the SSE event broker (`events.py`) are
plain in-process Python objects (a `queue.Queue`, a dict of subscriber
queues). A second gunicorn worker process would get its own, disconnected
copies of both, so uploads routed to worker A would never be seen by a
client connected to worker B. `threads = 16` lets many HTTP/SSE
connections be served concurrently by that one process while exactly one
background thread does the actual OCR/LLM work.

```
Browser ── HTTP + SSE ──> Apache :80 (/docs, mod_proxy_http)
                            └─> gunicorn 127.0.0.1:5000 (workers=1, gthread×16)
                                  ├── Flask routes (routes.py)
                                  ├── EventBroker (events.py) — pub/sub + snapshots
                                  └── worker thread (worker.py) — one FIFO queue
                                        ├── ocr_service.py  (render, Tesseract/Ollama OCR)
                                        └── summarizer.py   (Ollama summaries)
                                  SQLite WAL (db.py) + storage/<doc_id>/
```

## Request flow

1. `POST /upload` (`routes.py`) saves the file to
   `storage/<doc_id>/original<ext>`, inserts a `documents` row
   (`db.create_document`), creates its first `ocr_runs` row, and calls
   `worker.enqueue_run(run_id)`.
2. `enqueue_run` puts `("ocr", run_id)` on the worker's FIFO `queue.Queue`
   and publishes a `job_queued` event on the reserved global channel so an
   open Jobs page updates immediately.
3. The worker thread (`worker._run`) pops one job at a time, dispatches to
   `_process` (OCR) or `_process_summary`, and both write progress to
   SQLite as they go and publish events through `events.broker` for any
   subscribed SSE client.
4. The browser's document page opens `GET /doc/<id>/events`, an SSE stream
   that first sends one `snapshot` event (current DB state, plus the
   broker's in-memory partial-text buffer for anything mid-run), then
   relays every subsequent broker event live. A `: ping` comment every
   `HEARTBEAT_SECONDS` (15 s) keeps Apache's 60 s proxy idle timeout from
   closing the connection; both this per-document events endpoint and the
   Jobs page's global `GET /jobs/events` stream are exempted from
   mod_deflate (`deploy/pidocreader-apache.conf`) so nothing is buffered.

Reconnecting or reloading mid-job never loses state: the snapshot is
rebuilt from SQLite (durable) plus the broker's live buffer (in-memory,
covers only the page/summary currently streaming), so a client that
missed live events while disconnected still ends up consistent.

## The worker: one thread, one FIFO queue, three job kinds

`worker.py` owns a single `queue.Queue[tuple[str, int | str]]`. Every job
is a `(kind, id)` tuple:

- `("ocr", run_id)` — one `ocr_runs` row to process (render + recognize).
- `("summary", summary_id)` — one `summaries` row to process (call an
  Ollama model against already-extracted text).
- `("pull", model)` — a Settings-page request to `ollama pull` a model.

All three share one queue rather than three, because they compete for the
same resource: on this Pi, Ollama holds one model resident at a time and
OCR/summary/pull all load a model into that same RAM budget. Running them
concurrently would not go faster — it would OOM the box (see
[memory-and-crashes.md](memory-and-crashes.md)).

```
enqueue_run() / enqueue_summary() / enqueue_pull()
        │
        ▼
   ┌───────────────┐   pop one job    ┌─────────────────────┐
   │  _queue (FIFO) │ ───────────────>│  worker._run() loop  │
   └───────────────┘                  └──────────┬───────────┘
        ▲                                         │ dispatch
        │ re-queue if pause raced the pop          ▼
        │                              ┌─────────────────────────────┐
        │                              │ _process (ocr) /             │
        │                              │ _process_summary /           │
        │                              │ _process_pull                │
        │                              └──────────────┬───────────────┘
        │                                              │ writes + events
        │                            ┌─────────────────┴──────────────┐
        │                            ▼                                 ▼
        │                     SQLite (db.py)                  events.broker.publish()
        │                     ocr_runs/run_pages/                     │
        │                     summaries rows                          │
        │                                                              ▼
        │                                                  per-doc_id subscriber
        │                                                  queues -> SSE clients
        └── pause_queue()/resume_queue() flip a threading.Event (_paused);
            checked before every pop, polled every 1 s (_POLL_SECONDS)
```

Pause/resume (`worker.pause_queue` / `resume_queue`, wired to
`POST /api/queue/pause|resume`) is in-memory (`threading.Event`) for
same-process routes, but also written to the `settings` table
(`queue_paused`) so a restart doesn't silently un-pause the box —
`start_worker()` calls `_restore_paused_state()` at boot to re-derive the
flag from the persisted setting. A job already popped off the queue when
pause fires runs to completion; nothing new starts until resume.

## SSE broker: per-document channels plus one reserved global channel

`events.EventBroker` (`events.py`) is a pub/sub map keyed by an integer
"channel" id, plus a per-channel live-state cache used to build snapshots.
Every real document uses its own `doc_id` as the channel (`AUTOINCREMENT`
starts at 1, so no document can ever collide with the reserved id below).
`GLOBAL_CHANNEL = 0` is reserved for events with no single document owner
— job lifecycle (`job_queued`, `job_started`, `job_finished`),
`queue_paused`/`queue_resumed`, and model-pull progress — subscribed to by
the Jobs page's `GET /jobs/events` stream. The global channel is
pure broadcast: `_update_live()` explicitly skips it, since nothing ever
reconnects expecting to replay partial OCR/summary text for "channel 0".

Per-document live state tracks the currently-streaming page's partial
text/thinking and the current phase/progress counters, plus one entry per
in-flight summary (so a document with two summaries running at once
tracks both independently). `broker.clear(doc_id)` drops the OCR portion
of the state on completion but leaves any still-running summaries' state
alone.

## Schema (v1)

`db.py` defines and migrates the schema under `PRAGMA user_version`
(`init_db()`, `_MIGRATIONS`). Every step of a migration runs inside one
explicit transaction (`BEGIN IMMEDIATE` ... `PRAGMA user_version = N` ...
`commit()`), so a crash mid-migration can never leave `user_version`
claiming a schema that isn't actually there. A non-empty legacy (v0)
database is backed up to `documents.db.bak-v0` before the v0→v1 migration
touches it.

Five tables:

- **`documents`** — one row per uploaded file: `original_name`, `ext`,
  `status` (`queued`/`rendering`/`ocr`/`done`/`error`), `model`, `dpi`,
  and `active_run_id` — the `ocr_runs` row currently shown as "the"
  result for this document (`FOREIGN KEY ... ON DELETE SET NULL`).
- **`ocr_runs`** — one row per OCR attempt (Phase 1's core change: retries
  no longer overwrite, they create a new row — see
  [ADR-0001](adr/0001-runs-as-immutable-rows.md)). Carries `engine`
  (`'tesseract'` or `'ollama'`), `model`, `dpi`, `langs`, `status`
  (adds `cancelled` to the documents' vocabulary), timing columns
  (`render_ms`, `ocr_ms`, `total_ms`), token counts, and a `rating`
  (1-5)/`notes` pair for comparing runs against each other.
- **`run_pages`** — per-page rows for one `ocr_runs` row: `page_no`,
  `status` (`pending`/`rendered`/`done`/`empty`/`error`), `text`, token
  counts, `ms`. `rendered` sits between `pending` and `done` so a
  thumbnail can appear before OCR text exists for that page.
- **`summaries`** — one row per summary attempt: `model`, `preset`,
  `instruction` (free-text add-on), `output_language`, `source_run_id`
  (which `ocr_runs` row supplied the text), `source_pages`/`source_chars`,
  `text`/`thinking`, timing/token columns, `rating`/`notes`.
- **`settings`** — a plain key/value store (see below).

`documents.id`, `ocr_runs.id`, and `summaries.id` are independent
`AUTOINCREMENT` sequences; `db.list_jobs()` merges `ocr_runs` and
`summaries` into one newest-first, FIFO-ordered view for the Jobs page.

## Storage layout

Every document's files live under `storage/<doc_id>/`, independent of how
many OCR runs or summaries exist for it (page images/text are re-rendered
in place when a new run needs them; DB rows, not the filesystem, are what
makes each run distinct):

```
storage/<doc_id>/
  original<ext>        # the uploaded file, e.g. original.pdf
  pages/
    render.json         # marks a complete render at a given DPI (cache key)
    page_0001.png        ...one full-size PNG per page
  thumbs/
    page_0001.png        ...one thumbnail per page (THUMBNAIL_MAX_SIDE)
  result.md             # combined Markdown text of the active run's pages
  log.txt                # append-only activity log for this document
```

`result.md` is rewritten (not appended) whenever the active run changes —
on a new run finishing, on `POST /doc/<id>/run/<id>/activate`, or when
deleting the active run promotes another one
(`worker.reconcile_deleted_run`).

## The settings overlay

`config.py` holds constants that are safe defaults for a fresh install
(`OLLAMA_URL`, `DEFAULT_DPI`, `DEFAULT_MODEL`, `TESSERACT_LANGS`, plus
`default_output_language`/`queue_paused` which have no config.py
constant at all). The `settings` SQLite table can override a subset of
them at runtime through the Settings page, without a restart or a code
change. `db._SETTINGS_DEFAULTS` maps each overridable key to a callable
that returns its config.py fallback; `db.effective_*()` functions
(`effective_ollama_url`, `effective_default_dpi`, `effective_default_model`,
`effective_tesseract_langs`, `effective_default_output_language`,
`effective_queue_paused`) are the only correct way to read one of these
values anywhere in the app — they resolve the `settings` row if present,
falling back to the config.py default otherwise. See
[ADR-0003](adr/0003-settings-overlay-in-sqlite.md) for why this lives in
SQLite rather than editing `config.py` in place.

## RAM and the single resident model

Ollama on this Pi is configured to hold at most one model resident
(`OLLAMA_MAX_LOADED_MODELS=1`, `deploy/ollama-single-model.conf`), and the
app additionally evicts any other resident model before every OCR/summary
job. This is not a queue detail so much as the reason the queue exists:
see [memory-and-crashes.md](memory-and-crashes.md) for the 2026-08-14
crash, the measured resident-RAM cost of every model, and the two fixes
(eviction before load, draining an abandoned request before starting the
next job).
