# 0001. Runs as immutable rows

## Status

Accepted (Phase 1-2 of the model-testing-bench work).

## Context

Before schema v1, a document had exactly one `pages` table shared by
whatever OCR attempt last touched it. Retrying a document — after a
failure, or to try a different engine/model/DPI — reset those page rows
in place (`reset_for_retry`) and re-ran OCR into the same slots. The
previous attempt's text, timings, and outcome were gone the moment a
retry started, whether or not it finished successfully.

That was fine for a single-shot OCR tool. It stopped being fine once the
goal became comparing engines and models against each other: there was no
way to have both a Tesseract pass and a GLM-OCR pass of the same document
on screen at once, no way to keep a fast-but-mediocre run around next to a
slow-but-accurate one, and no record of what a failed attempt actually did
before it failed (retry wiped it before the failure was even visible).

## Decision

Every OCR attempt becomes its own `ocr_runs` row with its own `run_pages`
rows, keyed by an independent `AUTOINCREMENT` id. `documents.active_run_id`
points at whichever run is currently shown as "the" result — retrying,
switching engine/model/DPI, or explicitly choosing "Make this run active"
only ever moves that pointer or inserts a new run row; it never deletes or
overwrites an existing run's data. The same rule applies to summaries:
`summaries` rows are equally immutable, each recording which `ocr_runs`
row (`source_run_id`) it read.

A run can still be deleted explicitly (`POST /doc/<id>/run/<id>/delete`),
which reconciles the document by promoting the newest remaining `done`
run to `active_run_id` (or marking the document `error` if none remain)
and rewriting `result.md` to match. Deletion is a distinct, explicit
action from retry — retry never implies deletion of what it retries.

A one-time migration (`db._migrate_legacy_v0_to_v1`) backfills every v0
document's legacy `pages` rows into one synthesized run per document, so
no history is lost when an existing v0 database upgrades.

## Consequences

- Comparing runs (different engine, model, or DPI) and comparing summaries
  (different model, preset, or output language) become first-class UI
  features (the AI tab's Compare view, run/summary ratings and notes)
  rather than something the schema actively fights.
- Storage under `storage/<doc_id>/` is not per-run — `result.md` and the
  rendered page images are shared, rewritten to reflect whichever run is
  currently active. Only the database keeps every run's text; deleting a
  document still deletes its whole directory and all its runs together.
- `ocr_runs.id` and `summaries.id` are independent sequences from
  `documents.id`; nothing assumes a 1:1 relationship between a document
  and "its" run anymore, which is why `db.list_jobs()` has to merge two
  tables into one FIFO-ordered view for the Jobs page.
- Every run/summary permanently occupies space in the database (and, for
  page text, meaningfully more than before) — there is no size cap or
  automatic pruning of old runs. Acceptable for a testing bench on a
  single Pi; would need revisiting for unbounded retention at scale.
