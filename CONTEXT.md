# CONTEXT.md — Pi Document Reader

Single-context repo (per `docs/agents/domain.md`): this file is the
glossary; system-wide decisions live in `docs/adr/`; the human-facing
design writeup is `docs/architecture.md`.

Pi Document Reader turns uploaded PDFs/images into OCR text, and
optionally an LLM-written summary of that text, on a single Raspberry Pi.
It has become a bench for comparing OCR engines and summary models against
each other on the same document — the terms below reflect that: nearly
every attempt at anything is kept, not overwritten.

## Glossary

**Document**
: One uploaded file (`documents` table). Holds the original filename,
  file extension, current `status`
  (`queued`/`rendering`/`ocr`/`done`/`error`), the engine/model and DPI it
  was last submitted with, and `active_run_id` — which OCR run is
  currently "the" result shown for it. Files live under
  `storage/<doc_id>/`.

**Page**
: One page of a document, numbered from 1 (`page_no`). A PDF is rendered
  page-by-page to PNG; a single image upload is normalized into page 1.
  Page-level state (recognized text, status, token counts) belongs to a
  specific **run**, in the `run_pages` table — not to the document itself,
  since two runs of the same document can disagree about what a page says.

**Run** (OCR run)
: One attempt at OCR-ing a document (`ocr_runs` table): a chosen `engine`
  + `model` + `dpi` (+ `langs` for Tesseract), with its own `run_pages`,
  its own timing (`render_ms`, `ocr_ms`, `total_ms`) and token counts, its
  own `status` (`queued`/`rendering`/`ocr`/`done`/`error`/`cancelled`),
  and its own optional `rating` (1-5) and `notes`. Retrying a document, or
  re-running it with a different engine/model/DPI, creates a **new** run
  rather than overwriting the old one — see
  [ADR-0001](docs/adr/0001-runs-as-immutable-rows.md). Runs of the same
  document are independent rows sharing one FIFO id sequence with nothing
  else.

**Summary run** (summary)
: One attempt at summarizing a document's text with an LLM (`summaries`
  table): a chosen `model`, `preset`, optional free-text `instruction`,
  `output_language`, and `source_run_id` (which OCR run's text it read).
  Carries its own `text`/`thinking`, timing (`total_ms`, `load_ms`,
  `prompt_ms`, `eval_ms`), token counts, `rating`, and `notes`. Same
  immutability rule as an OCR run: asking for another summary creates a
  new row, never overwrites one.

**Job**
: A unit of work on the worker's FIFO queue: `("ocr", run_id)`,
  `("summary", summary_id)`, or `("pull", model)`. "Job" is the queue-level
  term; "run"/"summary run" is the database-level term for the two kinds
  of job that produce a persisted row. A model pull is a job but not a
  run — it has no database row, only an in-process status the Jobs page
  reads live.

**Active run**
: The `ocr_runs` row a document's `active_run_id` currently points at —
  the one shown in the Text tab, the one `result.md` is built from, and
  the one a new summary reads from by default. Switching it ("Make this
  run active", `POST /doc/<id>/run/<id>/activate`) never deletes or
  changes any other run; it only moves the pointer and rewrites
  `result.md`.

**Engine**
: How a run gets OCR text out of a page image: `'tesseract'` (the
  `tesseract` CLI, pseudo-model id `config.TESSERACT_MODEL_ID`, no vision
  model) or `'ollama'` (a vision-capable Ollama model, e.g. `glm-ocr:q8_0`).
  `ocr_runs.engine` is a `CHECK` constraint over exactly these two values;
  `db._infer_engine(model)` derives it from the chosen model.

**Preset**
: A named summary prompt template (`config.SUMMARY_PRESETS`): `profile`
  (Document profile, the default), `brief` (Brief summary), `bullets`
  (Key points), `facts` (Facts & figures), or `translate` (Translate — the
  only preset that requires a non-default `output_language`). A run's
  `preset_label` (shown in the UI) is the human-readable label for its
  stored `preset` key.

**Output language**
: The language a summary is written in (`summaries.output_language`).
  `None`/unset means "write in the same language as the document"
  (`config.SUMMARY_LANGUAGE_CLAUSE`); otherwise it is one of
  `config.SUMMARY_OUTPUT_LANGUAGES` (currently `Norwegian`, `English`).
  Settable per summary, and there's a Settings-page default
  (`default_output_language`) new summaries pre-fill from.

**Resident model**
: A model Ollama currently holds loaded in RAM (`ollama ps`). Ollama on
  this Pi is configured to hold at most one at a time
  (`OLLAMA_MAX_LOADED_MODELS=1`), and the app additionally evicts any
  other resident model (`keep_alive=0`) before every OCR/summary/pull job
  — see [docs/memory-and-crashes.md](docs/memory-and-crashes.md) and
  [ADR-0002](docs/adr/0002-single-process-single-worker.md).

**Queue**
: The single in-process FIFO (`worker._queue`, a `queue.Queue`) that every
  job — OCR run, summary run, model pull — passes through, processed one
  at a time by one worker thread. Can be paused/resumed from the Jobs page
  (`queue_paused` setting); pausing lets whatever is already running
  finish, but starts nothing new until resumed. See
  [ADR-0002](docs/adr/0002-single-process-single-worker.md).

## Related documents

- [docs/architecture.md](docs/architecture.md) — request flow, the worker
  and queue, the SSE broker, schema, storage layout, the settings overlay.
- [docs/memory-and-crashes.md](docs/memory-and-crashes.md) — the RAM
  budget, measured model costs, and the 2026-08-14 OOM post-mortem.
- `docs/adr/` — system-wide decisions:
  [0001](docs/adr/0001-runs-as-immutable-rows.md) (runs as immutable
  rows), [0002](docs/adr/0002-single-process-single-worker.md) (single
  process, single worker, one resident model),
  [0003](docs/adr/0003-settings-overlay-in-sqlite.md) (settings overlay in
  SQLite).
