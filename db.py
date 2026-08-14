"""SQLite persistence for documents and pages.

Connections are per-thread (worker thread and each gthread request thread
get their own); WAL mode lets the worker write while requests read.
"""

from __future__ import annotations

import sqlite3
import threading

import config

_local = threading.local()

SCHEMA = """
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
  created_at TEXT NOT NULL DEFAULT (datetime('now')),
  started_at TEXT,
  finished_at TEXT
);
CREATE TABLE IF NOT EXISTS pages (
  doc_id INTEGER NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
  page_no INTEGER NOT NULL,
  status TEXT NOT NULL DEFAULT 'pending'
    CHECK (status IN ('pending','rendered','ocr','done','empty','error')),
  text TEXT,
  PRIMARY KEY (doc_id, page_no)
);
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
CREATE INDEX IF NOT EXISTS idx_summaries_doc ON summaries(doc_id, id DESC);
"""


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


def init_db() -> None:
    conn = get_conn()
    with conn:
        conn.executescript(SCHEMA)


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
        "SELECT d.*, (SELECT COUNT(*) FROM pages p"
        "  WHERE p.doc_id = d.id AND p.status IN ('done','empty')) AS pages_done"
        " FROM documents d ORDER BY d.created_at DESC, d.id DESC"
    ).fetchall()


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


def set_page_count(doc_id: int, page_count: int) -> None:
    conn = get_conn()
    with conn:
        conn.execute(
            "UPDATE documents SET page_count = ? WHERE id = ?",
            (page_count, doc_id),
        )
        conn.executemany(
            "INSERT OR IGNORE INTO pages (doc_id, page_no) VALUES (?, ?)",
            [(doc_id, n) for n in range(1, page_count + 1)],
        )


def set_page_status(doc_id: int, page_no: int, status: str) -> None:
    conn = get_conn()
    with conn:
        conn.execute(
            "UPDATE pages SET status = ? WHERE doc_id = ? AND page_no = ?",
            (status, doc_id, page_no),
        )


def set_page_text(doc_id: int, page_no: int, status: str, text: str) -> None:
    conn = get_conn()
    with conn:
        conn.execute(
            "UPDATE pages SET status = ?, text = ?"
            " WHERE doc_id = ? AND page_no = ?",
            (status, text, doc_id, page_no),
        )


def get_pages(doc_id: int) -> list[sqlite3.Row]:
    return get_conn().execute(
        "SELECT page_no, status, text FROM pages"
        " WHERE doc_id = ? ORDER BY page_no",
        (doc_id,),
    ).fetchall()


def get_page(doc_id: int, page_no: int) -> sqlite3.Row | None:
    return get_conn().execute(
        "SELECT page_no, status, text FROM pages"
        " WHERE doc_id = ? AND page_no = ?",
        (doc_id, page_no),
    ).fetchone()


def queue_ahead(doc_id: int) -> int:
    """How many active documents are ahead of this one in the FIFO queue."""
    row = get_conn().execute(
        "SELECT COUNT(*) AS n FROM documents"
        " WHERE status IN ('queued','rendering','ocr') AND id < ?",
        (doc_id,),
    ).fetchone()
    return row["n"]


def delete_document(doc_id: int) -> None:
    conn = get_conn()
    with conn:
        conn.execute("DELETE FROM documents WHERE id = ?", (doc_id,))


def reset_for_retry(doc_id: int, model: str | None = None) -> None:
    conn = get_conn()
    with conn:
        conn.execute(
            "UPDATE pages SET status = 'pending', text = NULL"
            " WHERE doc_id = ?",
            (doc_id,),
        )
        conn.execute(
            "UPDATE documents SET status = 'queued', error = NULL,"
            " started_at = NULL, finished_at = NULL,"
            " model = COALESCE(?, model) WHERE id = ?",
            (model, doc_id),
        )


# ------------------------------------------------------------- summaries


def create_summary(doc_id: int, model: str, preset: str,
                   instruction: str | None) -> int:
    conn = get_conn()
    with conn:
        cur = conn.execute(
            "INSERT INTO summaries (doc_id, model, preset, instruction)"
            " VALUES (?, ?, ?, ?)",
            (doc_id, model, preset, instruction or None),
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


def profile_source(doc_id: int) -> tuple[str, list[int], int]:
    """Text of the first pages that actually carry text.

    Blank pages are skipped, so a scan whose first page is a cover sheet
    still profiles from real content. Returns (text, page numbers, chars).
    """
    rows = get_conn().execute(
        "SELECT page_no, text FROM pages WHERE doc_id = ?"
        " AND text IS NOT NULL AND trim(text) <> '' ORDER BY page_no"
        " LIMIT ?",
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


def requeue_stale() -> list[int]:
    """Reset docs left mid-flight by a crash/restart; return their ids."""
    conn = get_conn()
    rows = conn.execute(
        "SELECT id FROM documents WHERE status IN ('queued','rendering','ocr')"
        " ORDER BY created_at, id"
    ).fetchall()
    ids = [row["id"] for row in rows]
    with conn:
        for doc_id in ids:
            conn.execute(
                "UPDATE pages SET status = 'pending', text = NULL"
                " WHERE doc_id = ? AND status NOT IN ('done','empty')",
                (doc_id,),
            )
            conn.execute(
                "UPDATE documents SET status = 'queued' WHERE id = ?",
                (doc_id,),
            )
    return ids
