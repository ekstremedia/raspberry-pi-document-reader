"""SQLite persistence for documents, OCR runs, and summaries.

Connections are per-thread (worker thread and each gthread request thread
get their own); WAL mode lets the worker write while requests read.

Schema history
--------------
v0 (legacy, undated): ``documents`` + ``pages`` + ``summaries``, one page
table shared by whatever OCR attempt last touched a document.
v1: every OCR attempt becomes its own ``ocr_runs`` row with its own
``run_pages``; ``documents.active_run_id`` points at the run currently
shown to the user. ``pages`` is dropped after a lossless backfill. A
``settings`` key/value store lets a few config.py constants be overridden
at runtime.

``init_db()`` walks ``PRAGMA user_version`` up to the latest schema. Each
step runs inside one real transaction: an explicit ``BEGIN IMMEDIATE``
(``executescript()`` silently commits and runs outside any transaction,
so every DDL/DML statement in a step is issued individually through
``execute()``), followed by the ``PRAGMA user_version`` bump and a single
``commit()`` — or a ``rollback()`` that undoes the whole step, including
any ``CREATE``/``ALTER``/``DROP``, if anything raises. A crash or bug
mid-step therefore never leaves the schema half-migrated with
``user_version`` still claiming the old version. Migrating a non-empty v0
database first copies the file to ``<DB_PATH>.bak-v0`` (after a WAL
checkpoint); an existing backup from a previous, failed attempt is never
overwritten.
"""

from __future__ import annotations

import shutil
import sqlite3
import threading
from pathlib import Path
from typing import Callable

import config

_local = threading.local()

# ------------------------------------------------------- table definitions
#
# Each entry is exactly one CREATE/INDEX statement, executed individually
# (never via executescript()) so it participates in the caller's explicit
# transaction. Shared between the fresh-database path and the legacy v0
# migration path so the two can never drift apart.

_CREATE_DOCUMENTS = """
CREATE TABLE IF NOT EXISTS documents (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  original_name TEXT NOT NULL,
  ext TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'queued'
    CHECK (status IN ('queued','rendering','ocr','done','error')),
  error TEXT,
  page_count INTEGER,
  model TEXT NOT NULL,
  dpi INTEGER NOT NULL,
  active_run_id INTEGER REFERENCES ocr_runs(id) ON DELETE SET NULL,
  created_at TEXT NOT NULL DEFAULT (datetime('now')),
  started_at TEXT,
  finished_at TEXT
);
"""

_CREATE_OCR_RUNS = """
CREATE TABLE IF NOT EXISTS ocr_runs (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  doc_id INTEGER NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
  engine TEXT NOT NULL CHECK (engine IN ('tesseract','ollama')),
  model TEXT NOT NULL,
  dpi INTEGER,
  langs TEXT,
  status TEXT NOT NULL DEFAULT 'queued'
    CHECK (status IN ('queued','rendering','ocr','done','error','cancelled')),
  error TEXT,
  rating INTEGER CHECK (rating IS NULL OR (rating BETWEEN 1 AND 5)),
  notes TEXT,
  prompt_tokens INTEGER,
  eval_tokens INTEGER,
  render_ms INTEGER,
  ocr_ms INTEGER,
  total_ms INTEGER,
  created_at TEXT NOT NULL DEFAULT (datetime('now')),
  started_at TEXT,
  finished_at TEXT
);
"""

_CREATE_OCR_RUNS_INDEX = (
    "CREATE INDEX IF NOT EXISTS idx_ocr_runs_doc ON ocr_runs(doc_id, id DESC);"
)

# 'rendered' sits alongside the terminal statuses: a page can be shown to
# the user (thumbnail ready) before OCR has produced text for it, and the
# SSE snapshot / document.js keys its thumbnail-visible check off anything
# other than 'pending'.
_CREATE_RUN_PAGES = """
CREATE TABLE IF NOT EXISTS run_pages (
  run_id INTEGER NOT NULL REFERENCES ocr_runs(id) ON DELETE CASCADE,
  page_no INTEGER NOT NULL,
  status TEXT NOT NULL DEFAULT 'pending'
    CHECK (status IN ('pending','rendered','done','empty','error')),
  text TEXT,
  prompt_tokens INTEGER,
  eval_tokens INTEGER,
  ms INTEGER,
  PRIMARY KEY (run_id, page_no)
);
"""

_CREATE_SETTINGS = """
CREATE TABLE IF NOT EXISTS settings (
  key TEXT PRIMARY KEY,
  value TEXT
);
"""

_CREATE_SUMMARIES = """
CREATE TABLE IF NOT EXISTS summaries (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  doc_id INTEGER NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
  model TEXT NOT NULL,
  preset TEXT NOT NULL,
  instruction TEXT,
  status TEXT NOT NULL DEFAULT 'queued'
    CHECK (status IN ('queued','running','done','error')),
  error TEXT,
  text TEXT,
  thinking TEXT,
  source_pages TEXT,
  source_chars INTEGER,
  source_run_id INTEGER REFERENCES ocr_runs(id) ON DELETE SET NULL,
  output_language TEXT,
  rating INTEGER CHECK (rating IS NULL OR (rating BETWEEN 1 AND 5)),
  notes TEXT,
  prompt_tokens INTEGER,
  eval_tokens INTEGER,
  total_ms INTEGER,
  load_ms INTEGER,
  prompt_ms INTEGER,
  eval_ms INTEGER,
  created_at TEXT NOT NULL DEFAULT (datetime('now')),
  started_at TEXT,
  finished_at TEXT
);
"""

_CREATE_SUMMARIES_INDEX = (
    "CREATE INDEX IF NOT EXISTS idx_summaries_doc ON summaries(doc_id, id DESC);"
)

# Statements for a brand-new database, in dependency order.
_FRESH_SCHEMA_STATEMENTS = [
    _CREATE_DOCUMENTS,
    _CREATE_OCR_RUNS,
    _CREATE_OCR_RUNS_INDEX,
    _CREATE_RUN_PAGES,
    _CREATE_SETTINGS,
    _CREATE_SUMMARIES,
    _CREATE_SUMMARIES_INDEX,
]

# Statements that add the *new* tables on top of an existing v0 database
# (documents/summaries already exist and are altered separately).
_LEGACY_NEW_TABLE_STATEMENTS = [
    _CREATE_OCR_RUNS,
    _CREATE_OCR_RUNS_INDEX,
    _CREATE_RUN_PAGES,
    _CREATE_SETTINGS,
]


def get_conn() -> sqlite3.Connection:
    conn = getattr(_local, "conn", None)
    if conn is None:
        conn = sqlite3.connect(config.DB_PATH, timeout=5.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("PRAGMA foreign_keys=ON")
        _local.conn = conn
    return conn


def reset_conn() -> None:
    """Drop this thread's cached connection so the next call reopens it.

    Only needed when ``config.DB_PATH`` changes underneath us — the test
    suite does this to point at a fresh temp database per test.
    """
    conn = getattr(_local, "conn", None)
    if conn is not None:
        conn.close()
        _local.conn = None


# ---------------------------------------------------------------- migration


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
        (name,),
    ).fetchone()
    return row is not None


def _backup_v0_if_nonempty(conn: sqlite3.Connection) -> None:
    """Copy the pre-migration file to ``<DB_PATH>.bak-v0``.

    A no-op if the database is empty (nothing to lose), or if a backup
    already exists — a retry after a failed migration attempt must never
    clobber the one pristine copy of the original data with a
    half-migrated file.
    """
    count = conn.execute("SELECT COUNT(*) FROM documents").fetchone()[0]
    if count == 0:
        return
    backup_path = Path(str(config.DB_PATH) + ".bak-v0")
    if backup_path.exists():
        return
    row = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
    busy = row[0] if row is not None else 1
    if busy:
        raise RuntimeError(
            "Could not checkpoint the WAL before backing up the v0"
            " database (wal_checkpoint reported busy) — refusing to back"
            " up a possibly-incomplete file."
        )
    shutil.copy2(config.DB_PATH, backup_path)


def _infer_engine(model: str) -> str:
    return "tesseract" if model == config.TESSERACT_MODEL_ID else "ollama"


def _create_schema_v1(conn: sqlite3.Connection) -> None:
    for statement in _FRESH_SCHEMA_STATEMENTS:
        conn.execute(statement)


def _migrate_legacy_v0_to_v1(conn: sqlite3.Connection) -> None:
    """Add the new tables/columns and backfill runs from ``pages``.

    Every document that has *any* page row (not just ones that carry
    recognized text — an errored, never-finished document is real data
    too) gets one synthesized run with its pages copied across. The
    legacy per-page status is mapped to a run_pages-legal status inside
    the SELECT itself, so the CHECK constraint (enforced at INSERT) never
    sees a value it doesn't allow.
    """
    for statement in _LEGACY_NEW_TABLE_STATEMENTS:
        conn.execute(statement)

    conn.execute(
        "ALTER TABLE documents ADD COLUMN active_run_id INTEGER"
        " REFERENCES ocr_runs(id) ON DELETE SET NULL"
    )
    conn.execute("ALTER TABLE summaries ADD COLUMN"
                 " source_run_id INTEGER REFERENCES ocr_runs(id)"
                 " ON DELETE SET NULL")
    conn.execute("ALTER TABLE summaries ADD COLUMN output_language TEXT")
    conn.execute("ALTER TABLE summaries ADD COLUMN"
                 " rating INTEGER CHECK (rating IS NULL OR"
                 " (rating BETWEEN 1 AND 5))")
    conn.execute("ALTER TABLE summaries ADD COLUMN notes TEXT")

    docs = conn.execute(
        "SELECT id, status, error, model, dpi, created_at,"
        " started_at, finished_at FROM documents"
        " WHERE id IN (SELECT DISTINCT doc_id FROM pages)"
    ).fetchall()
    for doc in docs:
        engine = _infer_engine(doc["model"])
        run_status = doc["status"] if doc["status"] in ("done", "error") \
            else "error"
        run_error = doc["error"] if run_status == "error" else None
        cur = conn.execute(
            "INSERT INTO ocr_runs (doc_id, engine, model, dpi, langs,"
            " status, error, created_at, started_at, finished_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (doc["id"], engine, doc["model"], doc["dpi"],
             config.TESSERACT_LANGS if engine == "tesseract" else None,
             run_status, run_error, doc["created_at"],
             doc["started_at"], doc["finished_at"]),
        )
        run_id = cur.lastrowid
        # Legacy pages.status is ('pending','rendered','ocr','done',
        # 'empty','error'); run_pages has no slot for the transient 'ocr'
        # (never finished OCR-ing, no text) so it collapses to 'pending'.
        # Every other legacy status maps onto an identically-named
        # run_pages status, including 'rendered' (F5: preserved, not
        # dropped, so document.js still shows its thumbnail).
        conn.execute(
            "INSERT INTO run_pages (run_id, page_no, status, text)"
            " SELECT ?, page_no,"
            "   CASE status"
            "     WHEN 'done' THEN 'done'"
            "     WHEN 'empty' THEN 'empty'"
            "     WHEN 'error' THEN 'error'"
            "     WHEN 'rendered' THEN 'rendered'"
            "     ELSE 'pending'"
            "   END,"
            "   CASE WHEN status IN ('done','empty','error')"
            "     THEN text ELSE NULL END"
            " FROM pages WHERE doc_id = ?",
            (run_id, doc["id"]),
        )
        conn.execute(
            "UPDATE documents SET active_run_id = ? WHERE id = ?",
            (run_id, doc["id"]),
        )

    conn.execute("DROP TABLE pages")


def _migrate_to_v1(conn: sqlite3.Connection) -> None:
    """Do the v0->v1 work; caller owns the transaction and version bump."""
    legacy = _table_exists(conn, "documents") and _table_exists(conn, "pages")
    if legacy:
        _backup_v0_if_nonempty(conn)
    conn.execute("BEGIN IMMEDIATE")
    if legacy:
        _migrate_legacy_v0_to_v1(conn)
    else:
        _create_schema_v1(conn)


# Ordered list of (target_version, migration_fn); extend for future schema
# changes. Each migration_fn does its work (opening its own BEGIN
# IMMEDIATE once any pre-transaction prep — like the v0 backup — is done)
# but does NOT commit or stamp PRAGMA user_version itself: init_db() does
# both as the last two statements of the same transaction, then commits
# once. Any exception rolls the whole step back, including CREATE/ALTER/
# DROP, so a half-finished step can never be observed on the next boot.
_MIGRATIONS: list[tuple[int, Callable[[sqlite3.Connection], None]]] = [
    (1, _migrate_to_v1),
]


def init_db() -> None:
    conn = get_conn()
    for target_version, migrate in _MIGRATIONS:
        current = conn.execute("PRAGMA user_version").fetchone()[0]
        if current >= target_version:
            continue
        try:
            migrate(conn)
            conn.execute(f"PRAGMA user_version = {target_version}")
            conn.commit()
        except Exception:
            conn.rollback()
            raise


# --------------------------------------------------------------- documents


def create_document(original_name: str, ext: str, model: str, dpi: int) -> int:
    conn = get_conn()
    with conn:
        cur = conn.execute(
            "INSERT INTO documents (original_name, ext, model, dpi)"
            " VALUES (?, ?, ?, ?)",
            (original_name, ext, model, dpi),
        )
    return cur.lastrowid


def get_document(doc_id: int) -> sqlite3.Row | None:
    return get_conn().execute(
        "SELECT * FROM documents WHERE id = ?", (doc_id,)
    ).fetchone()


def list_documents() -> list[sqlite3.Row]:
    return get_conn().execute(
        "SELECT d.*, (SELECT COUNT(*) FROM run_pages rp"
        "  WHERE rp.run_id = d.active_run_id"
        "  AND rp.status IN ('done','empty')) AS pages_done"
        " FROM documents d ORDER BY d.created_at DESC, d.id DESC"
    ).fetchall()


def _ensure_active_run(conn: sqlite3.Connection, doc_id: int) -> int | None:
    """Return the document's active run, creating one if it has none.

    Returns None if the document does not exist (e.g. deleted out from
    under an in-flight worker job) — v0's page/status setters were silent
    no-ops in that case, and callers must restore that behaviour rather
    than let an exception escape into worker._run's last-resort handler.

    Phase 1 keeps one run per document alive across retries (a retry
    resets this run's pages rather than starting a new one) — real
    per-attempt runs arrive once worker.py creates them explicitly.
    """
    doc = conn.execute(
        "SELECT active_run_id, model, dpi FROM documents WHERE id = ?",
        (doc_id,),
    ).fetchone()
    if doc is None:
        return None
    if doc["active_run_id"] is not None:
        return doc["active_run_id"]
    engine = _infer_engine(doc["model"])
    cur = conn.execute(
        "INSERT INTO ocr_runs (doc_id, engine, model, dpi, langs)"
        " VALUES (?, ?, ?, ?, ?)",
        (doc_id, engine, doc["model"], doc["dpi"],
         config.TESSERACT_LANGS if engine == "tesseract" else None),
    )
    run_id = cur.lastrowid
    conn.execute(
        "UPDATE documents SET active_run_id = ? WHERE id = ?",
        (run_id, doc_id),
    )
    return run_id


def set_status(doc_id: int, status: str, error: str | None = None) -> None:
    conn = get_conn()
    with conn:
        if status == "rendering":
            conn.execute(
                "UPDATE documents SET status = ?, error = NULL,"
                " started_at = datetime('now') WHERE id = ?",
                (status, doc_id),
            )
        elif status in ("done", "error"):
            conn.execute(
                "UPDATE documents SET status = ?, error = ?,"
                " finished_at = datetime('now') WHERE id = ?",
                (status, error, doc_id),
            )
        else:
            conn.execute(
                "UPDATE documents SET status = ?, error = ? WHERE id = ?",
                (status, error, doc_id),
            )
        run_id = _ensure_active_run(conn, doc_id)
        if run_id is None:
            return  # document was deleted mid-flight: v0 no-op semantics
        if status == "rendering":
            conn.execute(
                "UPDATE ocr_runs SET status = ?, error = NULL,"
                " started_at = datetime('now') WHERE id = ?",
                (status, run_id),
            )
        elif status in ("done", "error"):
            conn.execute(
                "UPDATE ocr_runs SET status = ?, error = ?,"
                " finished_at = datetime('now') WHERE id = ?",
                (status, error, run_id),
            )
        else:
            conn.execute(
                "UPDATE ocr_runs SET status = ?, error = ? WHERE id = ?",
                (status, error, run_id),
            )


def set_page_count(doc_id: int, page_count: int) -> None:
    conn = get_conn()
    with conn:
        conn.execute(
            "UPDATE documents SET page_count = ? WHERE id = ?",
            (page_count, doc_id),
        )
        run_id = _ensure_active_run(conn, doc_id)
        if run_id is None:
            return
        conn.executemany(
            "INSERT OR IGNORE INTO run_pages (run_id, page_no) VALUES (?, ?)",
            [(run_id, n) for n in range(1, page_count + 1)],
        )


_RUN_PAGE_STATUSES = ("pending", "rendered", "done", "empty", "error")


def set_page_status(doc_id: int, page_no: int, status: str) -> None:
    if status not in _RUN_PAGE_STATUSES:
        return
    conn = get_conn()
    with conn:
        run_id = _ensure_active_run(conn, doc_id)
        if run_id is None:
            return
        conn.execute(
            "UPDATE run_pages SET status = ? WHERE run_id = ? AND page_no = ?",
            (status, run_id, page_no),
        )


def set_page_text(doc_id: int, page_no: int, status: str, text: str) -> None:
    conn = get_conn()
    with conn:
        run_id = _ensure_active_run(conn, doc_id)
        if run_id is None:
            return
        conn.execute(
            "UPDATE run_pages SET status = ?, text = ?"
            " WHERE run_id = ? AND page_no = ?",
            (status, text, run_id, page_no),
        )


def get_pages(doc_id: int) -> list[sqlite3.Row]:
    return get_conn().execute(
        "SELECT rp.page_no, rp.status, rp.text FROM documents d"
        " JOIN run_pages rp ON rp.run_id = d.active_run_id"
        " WHERE d.id = ? ORDER BY rp.page_no",
        (doc_id,),
    ).fetchall()


def get_page(doc_id: int, page_no: int) -> sqlite3.Row | None:
    return get_conn().execute(
        "SELECT rp.page_no, rp.status, rp.text FROM documents d"
        " JOIN run_pages rp ON rp.run_id = d.active_run_id"
        " WHERE d.id = ? AND rp.page_no = ?",
        (doc_id, page_no),
    ).fetchone()


def list_active_document_ids() -> list[int]:
    """Documents with anything queued/running right now — the document's
    own OCR status, or a summary running against it — used to push a live
    "queue paused"/"queue resumed" notice to every document page that
    could plausibly care (``worker.pause_queue()``/``resume_queue()``),
    without a full page reconnect. A document whose OCR already finished
    but has a summary queued/running would otherwise get no notice at
    all: summaries never touch ``documents.status`` (finding 9).
    """
    return [row["id"] for row in get_conn().execute(
        "SELECT id FROM documents WHERE status IN ('queued','rendering','ocr')"
        " UNION"
        " SELECT doc_id FROM summaries WHERE status IN ('queued','running')"
    ).fetchall()]


def queue_ahead(doc_id: int) -> int:
    """How many jobs — OCR runs *and* summaries, queued or already
    in-flight — are ahead of this document's own queued run.

    Only meaningful while the document itself is 'queued' (callers already
    gate on that): resolves the document's active run (its queued job)
    and counts:

    - the one job currently in flight (``ocr_runs`` in 'rendering'/'ocr',
      or a 'running' summary) if there is one — with a single worker
      there is never more than one, and it always started before
      anything still 'queued', so it is unconditionally ahead;
    - every other still-'queued' job, of either kind, that sorts before
      this run in FIFO order.

    FIFO order across the two independent id sequences is approximated by
    ``(created_at, kind, id)`` — ``created_at`` is only second-resolution
    (schema is not changing for this), so two jobs queued in the same
    second are ordered by kind (``'ocr'`` sorts before ``'summary'``)
    then id; this is the same tuple ``list_jobs()`` sorts queued jobs by,
    so the two never disagree about "how many are ahead" (finding 4).
    Earlier versions of this counted queued *documents* by id, blind to
    summaries and to the job actually running (findings 2, 4).
    """
    conn = get_conn()
    doc = conn.execute(
        "SELECT active_run_id FROM documents WHERE id = ?", (doc_id,)
    ).fetchone()
    if doc is None or doc["active_run_id"] is None:
        return 0
    run = conn.execute(
        "SELECT id, created_at FROM ocr_runs WHERE id = ? AND status = 'queued'",
        (doc["active_run_id"],),
    ).fetchone()
    if run is None:
        return 0
    run_id, created_at = run["id"], run["created_at"]
    row = conn.execute(
        "SELECT"
        " (SELECT COUNT(*) FROM ocr_runs WHERE status IN ('rendering','ocr')) +"
        " (SELECT COUNT(*) FROM summaries WHERE status = 'running') +"
        " (SELECT COUNT(*) FROM ocr_runs"
        "   WHERE status = 'queued'"
        "   AND (created_at < ? OR (created_at = ? AND id < ?))) +"
        " (SELECT COUNT(*) FROM summaries"
        "   WHERE status = 'queued' AND created_at < ?) AS n",
        (created_at, created_at, run_id, created_at),
    ).fetchone()
    return row["n"]


def delete_document(doc_id: int) -> None:
    conn = get_conn()
    with conn:
        conn.execute("DELETE FROM documents WHERE id = ?", (doc_id,))


def set_document_status(doc_id: int, status: str, error: str | None = None) -> None:
    """Update ``documents.status`` only — never touches ``ocr_runs``.

    Once a caller drives an explicit run's status separately (worker.py,
    routes.py, via ``set_run_status``/``finish_ocr_run``/``fail_ocr_run``),
    this is how the document's status is kept mirroring it in today's
    vocabulary. The two can legitimately diverge: a user Stop yields
    'cancelled' on the run but 'error' here, since 'cancelled' is not a
    legal ``documents.status`` value.
    """
    conn = get_conn()
    with conn:
        if status == "rendering":
            conn.execute(
                "UPDATE documents SET status = ?, error = NULL,"
                " started_at = datetime('now') WHERE id = ?",
                (status, doc_id),
            )
        elif status in ("done", "error"):
            conn.execute(
                "UPDATE documents SET status = ?, error = ?,"
                " finished_at = datetime('now') WHERE id = ?",
                (status, error, doc_id),
            )
        else:
            conn.execute(
                "UPDATE documents SET status = ?, error = ? WHERE id = ?",
                (status, error, doc_id),
            )


# --------------------------------------------------------------- ocr_runs


def create_ocr_run(doc_id: int, engine: str, model: str,
                   dpi: int | None = None, langs: str | None = None) -> int:
    conn = get_conn()
    with conn:
        cur = conn.execute(
            "INSERT INTO ocr_runs (doc_id, engine, model, dpi, langs)"
            " VALUES (?, ?, ?, ?, ?)",
            (doc_id, engine, model, dpi, langs),
        )
    return cur.lastrowid


def create_ocr_run_and_activate(doc_id: int, engine: str, model: str,
                                dpi: int | None = None,
                                langs: str | None = None) -> int | None:
    """Create a brand-new run for this document and make it the one shown
    live — used by ``upload()`` for a document's first run and by the
    new-run endpoint for every attempt after that.

    Every call is a fresh ``ocr_runs`` row; previous runs and their
    ``run_pages`` are never touched. ``documents.active_run_id`` moves to
    this run immediately (not just once it finishes) so the existing
    page/thumbnail machinery — ``get_pages``, ``get_page``,
    ``profile_source``, all keyed off ``active_run_id`` — shows this run's
    progress live, exactly as it showed the single persistent run before
    per-attempt runs existed. ``documents.model``/``dpi`` (display-only
    columns) move with it, and the document is reset to 'queued' so a
    retry after 'done'/'error' looks freshly queued again.

    The activation is conditioned, inside the same transaction, on the
    document still being 'done'/'error' at the moment it runs — not just
    when the caller checked it — OR having no run at all yet (a brand new
    upload, `active_run_id IS NULL`, whose freshly minted ``doc_id`` no
    concurrent request could possibly know yet). Two concurrent new-run
    requests on an *existing* document (a double-clicked Retry across
    gthreads) would otherwise both pass a prior status check, both insert
    a run, and race to set ``active_run_id``: whichever loses would leave
    the worker writing the winner's page rows into the loser's
    ``ocr_runs`` row (they were both 'queued' when the worker actually
    picked one up), and the other run would sit 'queued' forever with
    nothing ever moving it along. Returns ``None`` if neither condition
    held (someone else's concurrent request already won, or it started
    processing some other way); the inserted run row is rolled back in
    that case — nothing orphaned.
    """
    conn = get_conn()
    conn.execute("BEGIN IMMEDIATE")
    try:
        cur = conn.execute(
            "INSERT INTO ocr_runs (doc_id, engine, model, dpi, langs)"
            " VALUES (?, ?, ?, ?, ?)",
            (doc_id, engine, model, dpi, langs),
        )
        run_id = cur.lastrowid
        activated = conn.execute(
            "UPDATE documents SET active_run_id = ?, status = 'queued',"
            " error = NULL, started_at = NULL, finished_at = NULL,"
            " model = ?, dpi = COALESCE(?, dpi)"
            " WHERE id = ?"
            " AND (status IN ('done', 'error') OR active_run_id IS NULL)",
            (run_id, model, dpi, doc_id),
        )
        if activated.rowcount == 0:
            conn.rollback()
            return None
        conn.commit()
        return run_id
    except Exception:
        conn.rollback()
        raise


def get_ocr_run(run_id: int) -> sqlite3.Row | None:
    return get_conn().execute(
        "SELECT * FROM ocr_runs WHERE id = ?", (run_id,)
    ).fetchone()


def list_ocr_runs(doc_id: int) -> list[sqlite3.Row]:
    return get_conn().execute(
        "SELECT * FROM ocr_runs WHERE doc_id = ? ORDER BY id DESC",
        (doc_id,),
    ).fetchall()


def set_run_status(run_id: int, status: str, error: str | None = None) -> None:
    conn = get_conn()
    with conn:
        if status == "rendering":
            conn.execute(
                "UPDATE ocr_runs SET status = ?, error = NULL,"
                " started_at = datetime('now') WHERE id = ?",
                (status, run_id),
            )
        elif status in ("done", "error", "cancelled"):
            conn.execute(
                "UPDATE ocr_runs SET status = ?, error = ?,"
                " finished_at = datetime('now') WHERE id = ?",
                (status, error, run_id),
            )
        else:
            conn.execute(
                "UPDATE ocr_runs SET status = ?, error = ? WHERE id = ?",
                (status, error, run_id),
            )


def init_run_pages(run_id: int, page_count: int) -> None:
    """Create the pending ``run_pages`` placeholder rows for this run.

    Keyed directly by ``run_id`` — never through ``documents.active_run_id``
    the way the older doc-keyed ``set_page_count`` is, which can point at a
    different run (older or, after a double-submitted new-run request,
    even a not-yet-started one) than the one actually in flight.
    """
    conn = get_conn()
    with conn:
        conn.executemany(
            "INSERT OR IGNORE INTO run_pages (run_id, page_no) VALUES (?, ?)",
            [(run_id, n) for n in range(1, page_count + 1)],
        )


def set_run_page_status(run_id: int, page_no: int, status: str) -> None:
    """Update one page's status for a specific run — the run-keyed
    counterpart to the doc-keyed ``set_page_status``."""
    if status not in _RUN_PAGE_STATUSES:
        return
    conn = get_conn()
    with conn:
        conn.execute(
            "UPDATE run_pages SET status = ? WHERE run_id = ? AND page_no = ?",
            (status, run_id, page_no),
        )


def set_document_page_count(doc_id: int, page_count: int) -> None:
    """Update ``documents.page_count`` only — no ``run_pages`` side
    effect, unlike ``set_page_count``. Page count is a document-level
    property (a PDF's page count does not depend on which run rendered
    it), but writing it must not go anywhere near ``active_run_id``."""
    conn = get_conn()
    with conn:
        conn.execute(
            "UPDATE documents SET page_count = ? WHERE id = ?",
            (page_count, doc_id),
        )


def set_run_page(run_id: int, page_no: int, status: str, text: str | None = None,
                 prompt_tokens: int | None = None, eval_tokens: int | None = None,
                 ms: int | None = None) -> None:
    conn = get_conn()
    with conn:
        conn.execute(
            "INSERT INTO run_pages (run_id, page_no, status, text,"
            " prompt_tokens, eval_tokens, ms) VALUES (?, ?, ?, ?, ?, ?, ?)"
            " ON CONFLICT (run_id, page_no) DO UPDATE SET"
            " status = excluded.status, text = excluded.text,"
            " prompt_tokens = excluded.prompt_tokens,"
            " eval_tokens = excluded.eval_tokens, ms = excluded.ms",
            (run_id, page_no, status, text, prompt_tokens, eval_tokens, ms),
        )


def finish_ocr_run(run_id: int, prompt_tokens: int | None = None,
                   eval_tokens: int | None = None, render_ms: int | None = None,
                   ocr_ms: int | None = None, total_ms: int | None = None) -> None:
    conn = get_conn()
    with conn:
        conn.execute(
            "UPDATE ocr_runs SET status = 'done', error = NULL,"
            " prompt_tokens = ?, eval_tokens = ?, render_ms = ?,"
            " ocr_ms = ?, total_ms = ?, finished_at = datetime('now')"
            " WHERE id = ?",
            (prompt_tokens, eval_tokens, render_ms, ocr_ms, total_ms, run_id),
        )


def fail_ocr_run(run_id: int, error: str) -> None:
    conn = get_conn()
    with conn:
        conn.execute(
            "UPDATE ocr_runs SET status = 'error', error = ?,"
            " finished_at = datetime('now') WHERE id = ?",
            (error, run_id),
        )


def record_run_metrics(run_id: int, prompt_tokens: int | None = None,
                       eval_tokens: int | None = None,
                       render_ms: int | None = None,
                       ocr_ms: int | None = None,
                       total_ms: int | None = None) -> None:
    """Persist whatever render/OCR metrics were gathered so far, without
    touching status/error/finished_at.

    For a model-testing bench a stopped or failed run's partial numbers
    are exactly the datum wanted — call this right before
    ``set_run_status(..., 'cancelled', ...)``/``fail_ocr_run`` so they are
    not silently discarded the way they were before this existed.
    """
    conn = get_conn()
    with conn:
        conn.execute(
            "UPDATE ocr_runs SET prompt_tokens = ?, eval_tokens = ?,"
            " render_ms = ?, ocr_ms = ?, total_ms = ? WHERE id = ?",
            (prompt_tokens, eval_tokens, render_ms, ocr_ms, total_ms, run_id),
        )


def reactivate_best_run(doc_id: int) -> None:
    """Move ``active_run_id`` back to the newest remaining 'done' run.

    Call this after a run ends in 'error'/'cancelled': a failed retry
    must not hide a prior good result — ``profile_source``, ``get_pages``,
    the page-text view and ``pages_done`` are all keyed off
    ``active_run_id``, and ``result.md`` on disk is untouched by a failed
    run (only a successful one ever rewrites it), so pointing back at the
    last 'done' run makes all of those consistent with it again. A no-op
    if no 'done' run exists — the failed/cancelled run stays active since
    there is nothing better to show.
    """
    conn = get_conn()
    with conn:
        best = conn.execute(
            "SELECT id FROM ocr_runs WHERE doc_id = ? AND status = 'done'"
            " ORDER BY id DESC LIMIT 1",
            (doc_id,),
        ).fetchone()
        if best is None:
            return
        conn.execute(
            "UPDATE documents SET active_run_id = ? WHERE id = ?",
            (best["id"], doc_id),
        )


def delete_ocr_run(run_id: int) -> dict:
    """Delete a run; if it was the document's active run, reassign *and*
    reconcile the document row to match.

    This reconciliation is a deviation from the Phase 3 plan (which did
    not specify it) added in review: deleting the active run used to
    leave ``documents.status``/``model``/``dpi`` and ``result.md`` on disk
    describing a run that no longer exists. Now: the newest remaining
    'done' run is promoted with the document mirroring its status ('done'),
    error (cleared), model and dpi; if none remains, the document is set
    to an honest 'error' state rather than silently pointing at nothing.

    Returns a dict describing what happened so a caller with filesystem
    access (``worker.reconcile_deleted_run``) can rewrite/remove
    ``result.md`` to match: ``{"reconciled": False}`` if the deleted run
    was not the active one (nothing on the document changed), else
    ``{"reconciled": True, "doc_id": ..., "promoted_run_id": <id or
    None>}`` — the promoted run's pages should become the new
    ``result.md``, or ``result.md`` should be removed if ``None``.
    """
    conn = get_conn()
    with conn:
        row = conn.execute(
            "SELECT doc_id FROM ocr_runs WHERE id = ?", (run_id,)
        ).fetchone()
        if row is None:
            return {"reconciled": False}
        doc_id = row["doc_id"]
        doc = conn.execute(
            "SELECT active_run_id FROM documents WHERE id = ?", (doc_id,)
        ).fetchone()
        was_active = doc is not None and doc["active_run_id"] == run_id
        # The FK is ON DELETE SET NULL, so this already clears
        # documents.active_run_id when it pointed at this run.
        conn.execute("DELETE FROM ocr_runs WHERE id = ?", (run_id,))
        if not was_active:
            return {"reconciled": False}
        replacement = conn.execute(
            "SELECT id, model, dpi FROM ocr_runs WHERE doc_id = ?"
            " AND status = 'done' ORDER BY id DESC LIMIT 1",
            (doc_id,),
        ).fetchone()
        if replacement is not None:
            conn.execute(
                "UPDATE documents SET active_run_id = ?, status = 'done',"
                " error = NULL, model = ?, dpi = COALESCE(?, dpi)"
                " WHERE id = ?",
                (replacement["id"], replacement["model"], replacement["dpi"],
                 doc_id),
            )
            return {"reconciled": True, "doc_id": doc_id,
                    "promoted_run_id": replacement["id"]}
        conn.execute(
            "UPDATE documents SET active_run_id = NULL, status = 'error',"
            " error = 'No OCR runs remain — start a new run.' WHERE id = ?",
            (doc_id,),
        )
        return {"reconciled": True, "doc_id": doc_id, "promoted_run_id": None}


def get_run_pages(run_id: int) -> list[sqlite3.Row]:
    """Every page row for a specific run, regardless of whether it is the
    document's active run — the run-keyed counterpart to ``get_pages``,
    used by the Text-tab run selector and the AI-tab compare view."""
    return get_conn().execute(
        "SELECT page_no, status, text, prompt_tokens, eval_tokens, ms"
        " FROM run_pages WHERE run_id = ? ORDER BY page_no",
        (run_id,),
    ).fetchall()


def set_active_run(doc_id: int, run_id: int) -> bool:
    """Make ``run_id`` the document's active run — only if it belongs to
    this document, has finished ('done'), AND the document itself is not
    mid-job ('done'/'error' only). Mirrors ``documents.status``/``model``/
    ``dpi`` from it, the same fields ``delete_ocr_run``'s promotion path
    keeps in sync. Callers with filesystem access (routes.activate_run)
    still owe ``result.md`` a rewrite from this run's pages — this only
    touches the database.

    Conditioned atomically on ``documents.status`` inside the same
    transaction as the read (``BEGIN IMMEDIATE``, mirroring
    ``create_ocr_run_and_activate``): without this, activating an older
    'done' run while a new run is mid-flight would flip
    ``documents.status`` back to 'done' out from under the worker, which
    later finishes the in-flight run and rewrites ``result.md`` from it
    while ``active_run_id`` now points at the older run instead — a
    activate-vs-new-run race, not just a check-then-act one, so a plain
    read-then-UPDATE (racing against the worker's own status writes) is
    not enough. Returns ``False`` (no-op) if the run does not qualify or
    the document has anything in flight.
    """
    conn = get_conn()
    conn.execute("BEGIN IMMEDIATE")
    try:
        run = conn.execute(
            "SELECT id, model, dpi FROM ocr_runs WHERE id = ? AND doc_id = ?"
            " AND status = 'done'",
            (run_id, doc_id),
        ).fetchone()
        if run is None:
            conn.rollback()
            return False
        updated = conn.execute(
            "UPDATE documents SET active_run_id = ?, status = 'done',"
            " error = NULL, model = ?, dpi = COALESCE(?, dpi) WHERE id = ?"
            " AND status IN ('done', 'error')",
            (run["id"], run["model"], run["dpi"], doc_id),
        )
        if updated.rowcount == 0:
            conn.rollback()
            return False
        conn.commit()
        return True
    except Exception:
        conn.rollback()
        raise


def get_run_page_texts(run_id: int) -> list[str]:
    """Ordered page texts for a run — used to rebuild ``result.md`` when
    ``delete_ocr_run`` promotes an older run back to active (a page with
    no text, e.g. still pending, contributes an empty string rather than
    ``None``, matching how the worker joins ``page_texts`` originally)."""
    rows = get_conn().execute(
        "SELECT text FROM run_pages WHERE run_id = ? ORDER BY page_no",
        (run_id,),
    ).fetchall()
    return [row["text"] or "" for row in rows]


def set_run_rating(run_id: int, rating: int | None) -> None:
    conn = get_conn()
    with conn:
        conn.execute(
            "UPDATE ocr_runs SET rating = ? WHERE id = ?", (rating, run_id)
        )


def set_run_notes(run_id: int, notes: str | None) -> None:
    conn = get_conn()
    with conn:
        conn.execute(
            "UPDATE ocr_runs SET notes = ? WHERE id = ?", (notes, run_id)
        )


def profile_source(doc_id: int) -> tuple[str, list[int], int]:
    """Text of the first pages that actually carry text.

    Blank pages are skipped, so a scan whose first page is a cover sheet
    still profiles from real content. Returns (text, page numbers, chars).
    """
    rows = get_conn().execute(
        "SELECT rp.page_no, rp.text FROM documents d"
        " JOIN run_pages rp ON rp.run_id = d.active_run_id"
        " WHERE d.id = ? AND rp.text IS NOT NULL AND trim(rp.text) <> ''"
        " ORDER BY rp.page_no LIMIT ?",
        (doc_id, config.SUMMARY_PROFILE_PAGES),
    ).fetchall()
    parts: list[str] = []
    pages: list[int] = []
    used = 0
    for row in rows:
        remaining = config.SUMMARY_MAX_CHARS - used
        if remaining <= 0:
            break
        text = row["text"].strip()[:remaining]
        parts.append(f"--- Page {row['page_no']} ---\n{text}")
        pages.append(row["page_no"])
        used += len(text)
    return "\n\n".join(parts), pages, used


def requeue_stale_summaries() -> list[int]:
    """Fail summaries left mid-flight by a crash/restart.

    Unlike documents these are not re-queued: they are cheap to re-run and
    the user picked the model deliberately, so an automatic retry after a
    restart would be surprising.
    """
    conn = get_conn()
    with conn:
        # One statement, so a summary created mid-sweep cannot be failed
        # without its id coming back to the caller.
        rows = conn.execute(
            "UPDATE summaries SET status = 'error',"
            " error = 'Interrupted by a server restart',"
            " finished_at = datetime('now')"
            " WHERE status IN ('queued','running') RETURNING id"
        ).fetchall()
    return [row["id"] for row in rows]


def requeue_stale_runs() -> list[int]:
    """Crash recovery for ``ocr_runs``/``documents`` left mid-flight by a
    restart.

    A run caught 'queued' was never touched by the worker — it is safe
    (and cheap) to hand back to it unchanged, so its id comes back for the
    caller to re-enqueue. A run caught 'rendering' or 'ocr' is failed
    outright rather than resumed: mirrors ``requeue_stale_summaries``'
    rationale — runs are cheap to re-launch deliberately, and mid-run
    recognized text on a crashed process is not something to trust a
    silent resume with. The owning document's status is set to 'error' to
    match (today's vocabulary mirrors the run); a document whose run was
    only 'queued' needs no such update — it was already 'queued'.

    A second sweep then catches documents no run-level fix reaches: one
    stuck in a non-terminal status with no run at all (a crash between
    ``create_document`` and ``create_ocr_run_and_activate`` — two separate
    transactions), or whose ``active_run_id`` already points at a
    terminal run (an equivalent inconsistency from some other crash
    window). Both are swept to 'error' too, or they would stay 'queued'
    forever with nothing to ever pick them up.
    """
    conn = get_conn()
    queued_ids: list[int] = []
    with conn:
        rows = conn.execute(
            "SELECT id, doc_id, status FROM ocr_runs"
            " WHERE status IN ('queued', 'rendering', 'ocr') ORDER BY id"
        ).fetchall()
        for row in rows:
            if row["status"] == "queued":
                queued_ids.append(row["id"])
                continue
            conn.execute(
                "UPDATE ocr_runs SET status = 'error',"
                " error = 'Interrupted by a server restart',"
                " finished_at = datetime('now') WHERE id = ?",
                (row["id"],),
            )
            conn.execute(
                "UPDATE documents SET status = 'error',"
                " error = 'Interrupted by a server restart',"
                " finished_at = datetime('now') WHERE id = ?",
                (row["doc_id"],),
            )
        stuck = conn.execute(
            "SELECT d.id FROM documents d"
            " LEFT JOIN ocr_runs r ON r.id = d.active_run_id"
            " WHERE d.status IN ('queued', 'rendering', 'ocr')"
            " AND (d.active_run_id IS NULL"
            "      OR r.status IN ('done', 'error', 'cancelled'))"
        ).fetchall()
        for row in stuck:
            conn.execute(
                "UPDATE documents SET status = 'error',"
                " error = 'Interrupted by a server restart',"
                " finished_at = datetime('now') WHERE id = ?",
                (row["id"],),
            )
    return queued_ids


# ------------------------------------------------------------- settings

# Keys with a config.py fallback; effective_*() resolves overrides.
_SETTINGS_DEFAULTS = {
    "ollama_url": lambda: config.OLLAMA_URL,
    "default_dpi": lambda: config.DEFAULT_DPI,
    "default_model": lambda: config.DEFAULT_MODEL,
    "tesseract_langs": lambda: config.TESSERACT_LANGS,
    "default_output_language": lambda: None,
    "queue_paused": lambda: False,
}


def get_setting(key: str, default: str | None = None) -> str | None:
    row = get_conn().execute(
        "SELECT value FROM settings WHERE key = ?", (key,)
    ).fetchone()
    if row is None or row["value"] is None:
        return default
    return row["value"]


def set_setting(key: str, value: str | None) -> None:
    conn = get_conn()
    with conn:
        conn.execute(
            "INSERT INTO settings (key, value) VALUES (?, ?)"
            " ON CONFLICT (key) DO UPDATE SET value = excluded.value",
            (key, value),
        )


def _effective(key: str):
    stored = get_conn().execute(
        "SELECT value FROM settings WHERE key = ?", (key,)
    ).fetchone()
    if stored is None or stored["value"] is None:
        return _SETTINGS_DEFAULTS[key]()
    return stored["value"]


def effective_ollama_url() -> str:
    return _effective("ollama_url")


def effective_default_dpi() -> int:
    return int(_effective("default_dpi"))


def effective_default_model() -> str:
    return _effective("default_model")


def effective_tesseract_langs() -> str:
    return _effective("tesseract_langs")


def effective_default_output_language() -> str | None:
    return _effective("default_output_language")


def effective_queue_paused() -> bool:
    value = _effective("queue_paused")
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in ("1", "true", "yes", "on")


def model_in_use(model: str) -> bool:
    """True if any OCR run or summary still queued/in-flight references
    ``model`` — the Settings "delete model" guard (Phase 5): pulling the
    rug out from under a job that is about to load or is already using
    this model would otherwise fail it with a confusing Ollama error
    instead of a clear "can't delete, it's in use" one up front. The
    worker's in-process pull registry is a separate check the caller
    makes itself — this function only ever looks at DB-backed jobs.
    """
    row = get_conn().execute(
        "SELECT"
        " (SELECT COUNT(*) FROM ocr_runs"
        "   WHERE model = ? AND status IN ('queued', 'rendering', 'ocr')) +"
        " (SELECT COUNT(*) FROM summaries"
        "   WHERE model = ? AND status IN ('queued', 'running')) AS n",
        (model, model),
    ).fetchone()
    return row["n"] > 0


# ------------------------------------------------------------- summaries


def create_summary(doc_id: int, model: str, preset: str,
                   instruction: str | None, *,
                   output_language: str | None = None,
                   source_run_id: int | None = None) -> int:
    conn = get_conn()
    with conn:
        cur = conn.execute(
            "INSERT INTO summaries (doc_id, model, preset, instruction,"
            " output_language, source_run_id) VALUES (?, ?, ?, ?, ?, ?)",
            (doc_id, model, preset, instruction or None,
             output_language, source_run_id),
        )
    return cur.lastrowid


def get_summary(summary_id: int) -> sqlite3.Row | None:
    return get_conn().execute(
        "SELECT * FROM summaries WHERE id = ?", (summary_id,)
    ).fetchone()


def list_summaries(doc_id: int) -> list[sqlite3.Row]:
    return get_conn().execute(
        "SELECT * FROM summaries WHERE doc_id = ? ORDER BY id DESC",
        (doc_id,),
    ).fetchall()


def set_summary_running(summary_id: int, source_pages: str,
                        source_chars: int) -> None:
    conn = get_conn()
    with conn:
        conn.execute(
            "UPDATE summaries SET status = 'running', error = NULL,"
            " source_pages = ?, source_chars = ?,"
            " started_at = datetime('now') WHERE id = ?",
            (source_pages, source_chars, summary_id),
        )


def finish_summary(summary_id: int, text: str, thinking: str,
                   stats: dict) -> None:
    conn = get_conn()
    with conn:
        conn.execute(
            "UPDATE summaries SET status = 'done', text = ?, thinking = ?,"
            " prompt_tokens = ?, eval_tokens = ?, total_ms = ?, load_ms = ?,"
            " prompt_ms = ?, eval_ms = ?, finished_at = datetime('now')"
            " WHERE id = ?",
            (text, thinking or None, stats.get("prompt_tokens"),
             stats.get("eval_tokens"), stats.get("total_ms"),
             stats.get("load_ms"), stats.get("prompt_ms"),
             stats.get("eval_ms"), summary_id),
        )


def fail_summary(summary_id: int, error: str) -> None:
    conn = get_conn()
    with conn:
        conn.execute(
            "UPDATE summaries SET status = 'error', error = ?,"
            " finished_at = datetime('now') WHERE id = ?",
            (error, summary_id),
        )


def delete_summary(summary_id: int) -> None:
    conn = get_conn()
    with conn:
        conn.execute("DELETE FROM summaries WHERE id = ?", (summary_id,))


def has_active_summary(doc_id: int) -> bool:
    row = get_conn().execute(
        "SELECT 1 FROM summaries WHERE doc_id = ?"
        " AND status IN ('queued','running') LIMIT 1",
        (doc_id,),
    ).fetchone()
    return row is not None


def set_summary_rating(summary_id: int, rating: int | None) -> None:
    conn = get_conn()
    with conn:
        conn.execute(
            "UPDATE summaries SET rating = ? WHERE id = ?",
            (rating, summary_id),
        )


def set_summary_notes(summary_id: int, notes: str | None) -> None:
    conn = get_conn()
    with conn:
        conn.execute(
            "UPDATE summaries SET notes = ? WHERE id = ?",
            (notes, summary_id),
        )


# ----------------------------------------------------------------- jobs


_JOBS_UNION_SQL = """
SELECT * FROM (
  SELECT 'ocr' AS kind, r.id AS id, r.doc_id AS doc_id,
    d.original_name AS doc_name, r.engine AS engine, r.model AS model,
    r.dpi AS dpi, r.langs AS langs, NULL AS preset, NULL AS instruction,
    r.status AS status, r.error AS error,
    r.prompt_tokens AS prompt_tokens, r.eval_tokens AS eval_tokens,
    r.render_ms AS render_ms, r.ocr_ms AS ocr_ms, r.total_ms AS total_ms,
    r.rating AS rating, r.created_at AS created_at,
    r.started_at AS started_at, r.finished_at AS finished_at,
    (r.id = d.active_run_id) AS is_active
  FROM ocr_runs r JOIN documents d ON d.id = r.doc_id
  UNION ALL
  SELECT 'summary' AS kind, s.id AS id, s.doc_id AS doc_id,
    d.original_name AS doc_name, NULL AS engine, s.model AS model,
    NULL AS dpi, NULL AS langs, s.preset AS preset,
    s.instruction AS instruction, s.status AS status, s.error AS error,
    s.prompt_tokens AS prompt_tokens, s.eval_tokens AS eval_tokens,
    NULL AS render_ms, NULL AS ocr_ms, s.total_ms AS total_ms,
    s.rating AS rating, s.created_at AS created_at,
    s.started_at AS started_at, s.finished_at AS finished_at,
    NULL AS is_active
  FROM summaries s JOIN documents d ON d.id = s.doc_id
)
ORDER BY created_at DESC, id DESC
"""

# Same FIFO tuple queue_ahead() sorts by — kept in one place so the two
# can never disagree about ordering (finding 4): (created_at, kind, id).
# ``created_at`` is only second-resolution, so ties are broken by kind
# ('ocr' before 'summary') then id — an approximation of true enqueue
# order for same-second multi-uploads, not a guarantee.
_QUEUED_FIFO_SQL = """
SELECT 'ocr' AS kind, id, created_at FROM ocr_runs WHERE status = 'queued'
UNION ALL
SELECT 'summary' AS kind, id, created_at FROM summaries WHERE status = 'queued'
ORDER BY created_at, kind, id
"""


def list_jobs(limit: int = 50) -> list[dict]:
    """Merged, newest-first view of ``ocr_runs`` and ``summaries`` for the
    Jobs page — the two are independent tables/id sequences, so this is
    the only place that shows them as one FIFO queue.

    Each dict carries a normalized shape (``kind`` is ``'ocr'`` or
    ``'summary'``; fields the other kind doesn't have are ``None``), an
    ``is_active`` flag for OCR rows (whether this run is the document's
    ``active_run_id`` — ``None`` for summary rows), and a 0-based
    ``queue_position`` for anything still 'queued' — ``None`` once a job
    has been dequeued.

    ``queue_position`` is computed from a separate, unbounded query over
    *every* still-queued job of either kind — never from the ``limit``-ed
    rows returned here, which would silently mislabel position for
    anything queued past the display cutoff (finding 3). Rows beyond
    ``limit`` are dropped only after ordering; queued/running jobs are
    always the most recently created ones, so they are never among the
    rows cut off.
    """
    conn = get_conn()
    rows = [dict(row) for row in
            conn.execute(_JOBS_UNION_SQL + " LIMIT ?", (limit,)).fetchall()]
    for row in rows:
        if row["kind"] == "ocr":
            row["is_active"] = bool(row["is_active"])
    queued = conn.execute(_QUEUED_FIFO_SQL).fetchall()
    positions = {(job["kind"], job["id"]): i for i, job in enumerate(queued)}
    for job in rows:
        job["queue_position"] = positions.get((job["kind"], job["id"]))
    return rows
