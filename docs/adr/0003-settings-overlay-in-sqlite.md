# 0003. Settings overlay in SQLite

## Status

Accepted (Phase 5 of the model-testing-bench work).

## Context

`config.py` holds constants that were, before Phase 5, the only source of
truth for things like the Ollama host URL, the default render DPI, the
default OCR model, and the Tesseract languages to recognize. Changing any
of them meant editing `config.py` and restarting the process — awkward for
a testing bench where the whole point is to try different defaults (a
different DPI, a different default engine, a different output language)
without a deploy step, and where "restart" also means re-queuing whatever
job is currently mid-run.

The alternatives considered:

- **A separate settings file** (JSON/YAML) read at startup or on demand.
  Rejected: it is one more thing to keep in sync with the database backup/
  restore story, and gains nothing over a table that is already there.
- **Editing `config.py` at runtime** (writing the file from the Settings
  page). Rejected outright: mutating source under a running process is
  fragile, and it conflates "safe fallback shipped with the app" with
  "this Pi's current preference", which is exactly the distinction worth
  keeping.

## Decision

`config.py` keeps its constants as the fallback values a fresh install
ships with. A `settings` table (`key TEXT PRIMARY KEY, value TEXT`) holds
runtime overrides for a fixed, small set of keys: `ollama_url`,
`default_dpi`, `default_model`, `tesseract_langs`,
`default_output_language`, `queue_paused`. `db._SETTINGS_DEFAULTS` maps
each key to a callable returning its `config.py` fallback (or, for the two
keys with no `config.py` constant at all, a literal default). A family of
`db.effective_*()` functions (`effective_ollama_url`,
`effective_default_dpi`, `effective_default_model`,
`effective_tesseract_langs`, `effective_default_output_language`,
`effective_queue_paused`) is the single sanctioned way to read one of
these values anywhere in the app: each resolves the `settings` row if
present, falling back to the `config.py` default otherwise. In practice
almost nothing else reads `config.OLLAMA_URL`/`config.TESSERACT_LANGS`
directly — but not literally nothing: `summarizer.list_text_models`/
`ocr_service.list_models` still declare `url: str = config.OLLAMA_URL` as
a function-default argument (every call site passes
`db.effective_ollama_url()` explicitly, so the default is never actually
exercised, but the constant is read at *def* time regardless), and
`ocr_service.recognize_images`'s Tesseract path falls back to
`config.TESSERACT_LANGS` directly (`langs or config.TESSERACT_LANGS`)
whenever a run's own `langs` column is `NULL` — a real, live fallback for
older/degenerate rows, not just dead code.

The Settings page (`GET /settings`, `POST /api/settings`) is a thin CRUD
UI over this table; `POST /api/settings` only ever writes the fixed set of
keys above (`_valid_model_name`-style validation applies to model-related
inputs, not to arbitrary keys).

## Consequences

- Changing a default takes effect for the next job, with no restart and no
  code change — exactly the workflow a testing bench needs.
- Every new overridable setting requires three things to stay in sync:
  a `_SETTINGS_DEFAULTS` entry, an `effective_*()` accessor, and every
  read site actually calling that accessor instead of `config.X`. There is
  no enforcement beyond code review that a new call site doesn't
  accidentally read the raw constant.
- `queue_paused` is stored the same way even though it is not really a
  "default" — it's live state that must survive a restart
  (`worker._restore_paused_state()` re-derives the in-memory flag from it
  at boot). Reusing the settings table for this avoided introducing a
  second key/value mechanism for one boolean.
- The `settings` table has no versioning/audit trail of its own — only the
  current value of each key is kept, not its history.
