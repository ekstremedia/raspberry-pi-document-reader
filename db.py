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
