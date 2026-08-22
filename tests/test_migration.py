"""Schema v1 migration: fresh DBs and lossless upgrade from legacy v0."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

import db

LEGACY_V0_SCHEMA = """
CREATE TABLE documents (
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
CREATE TABLE pages (
  doc_id INTEGER NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
  page_no INTEGER NOT NULL,
  status TEXT NOT NULL DEFAULT 'pending'
    CHECK (status IN ('pending','rendered','ocr','done','empty','error')),
  text TEXT,
  PRIMARY KEY (doc_id, page_no)
);
CREATE TABLE summaries (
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
CREATE INDEX idx_summaries_doc ON summaries(doc_id, id DESC);
"""


def _build_legacy_db(path, *, with_data: bool) -> None:
    conn = sqlite3.connect(path)
    try:
        conn.executescript(LEGACY_V0_SCHEMA)
        if with_data:
            conn.execute(
                "INSERT INTO documents (id, original_name, ext, status,"
                " model, dpi, page_count, created_at, started_at,"
                " finished_at) VALUES"
                " (1, 'report.pdf', '.pdf', 'done', 'tesseract', 150, 2,"
                " '2026-01-01 10:00:00', '2026-01-01 10:00:01',"
                " '2026-01-01 10:00:05')"
            )
            conn.execute(
                "INSERT INTO pages (doc_id, page_no, status, text)"
                " VALUES (1, 1, 'done', 'Hello world')"
            )
            conn.execute(
                "INSERT INTO pages (doc_id, page_no, status, text)"
                " VALUES (1, 2, 'empty', NULL)"
            )
            conn.execute(
                "INSERT INTO summaries (doc_id, model, preset, status, text)"
                " VALUES (1, 'qwen3:1.7b', 'profile', 'done', 'A report.')"
            )
            # A document that started OCR but never produced any page
            # text — real data (doc 901 in the live database, errored
            # mid-flight, 122 pages all 'rendered', no text). It still has
            # page rows, so it still gets a synthesized run (F6) with its
            # 'rendered' pages preserved (F5) — only the text is missing.
            conn.execute(
                "INSERT INTO documents (id, original_name, ext, status,"
                " error, model, dpi, page_count) VALUES"
                " (2, 'stuck.pdf', '.pdf', 'error', 'boom', 'qwen3:1.7b',"
                " 150, 1)"
            )
            conn.execute(
                "INSERT INTO pages (doc_id, page_no, status, text)"
                " VALUES (2, 1, 'rendered', NULL)"
            )
        conn.commit()
    finally:
        conn.close()


def _backup_path(db_path) -> Path:
    return db_path.parent / (db_path.name + ".bak-v0")


def test_fresh_db_reaches_user_version_1(db_path):
    db.init_db()
    conn = db.get_conn()
    assert conn.execute("PRAGMA user_version").fetchone()[0] == 1
    tables = {
        row["name"]
        for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        )
    }
    assert {"documents", "ocr_runs", "run_pages", "settings",
            "summaries"} <= tables
    assert "pages" not in tables


def test_empty_legacy_db_migrates_without_backup(db_path):
    _build_legacy_db(db_path, with_data=False)
    db.init_db()
    assert db.get_conn().execute(
        "PRAGMA user_version"
    ).fetchone()[0] == 1
    assert not _backup_path(db_path).exists()


def test_legacy_v0_migrates_losslessly(db_path):
    _build_legacy_db(db_path, with_data=True)
    db.init_db()

    conn = db.get_conn()
    assert conn.execute("PRAGMA user_version").fetchone()[0] == 1
    tables = {
        row["name"]
        for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        )
    }
    assert "pages" not in tables

    # Backup of the pre-migration bytes exists.
    backup = _backup_path(db_path)
    assert backup.exists()
    backup_conn = sqlite3.connect(backup)
    try:
        assert backup_conn.execute(
            "SELECT COUNT(*) FROM pages"
        ).fetchone()[0] == 3
    finally:
        backup_conn.close()

    # Document 1: text preserved via the compatibility get_pages(), a run
    # was synthesized, and it is the document's active run.
    doc = db.get_document(1)
    assert doc["active_run_id"] is not None
    pages = db.get_pages(1)
    assert [dict(p) for p in pages] == [
        {"page_no": 1, "status": "done", "text": "Hello world"},
        {"page_no": 2, "status": "empty", "text": None},
    ]
    runs = db.list_ocr_runs(1)
    assert len(runs) == 1
    run = runs[0]
    assert run["id"] == doc["active_run_id"]
    assert run["engine"] == "tesseract"
    assert run["model"] == "tesseract"
    assert run["dpi"] == 150
    assert run["status"] == "done"

    # The summary row survived and gained its new (NULL) columns.
    summaries = db.list_summaries(1)
    assert len(summaries) == 1
    assert summaries[0]["text"] == "A report."
    assert summaries[0]["rating"] is None
    assert summaries[0]["source_run_id"] is None
    assert summaries[0]["output_language"] is None

    # Document 2 (F6): it has a page row but no text, so it still gets a
    # synthesized run — data preservation, not just text preservation.
    # Its 'rendered' page status survives verbatim (F5), with no text.
    doc2 = db.get_document(2)
    assert doc2["active_run_id"] is not None
    runs2 = db.list_ocr_runs(2)
    assert len(runs2) == 1
    assert runs2[0]["status"] == "error"
    assert runs2[0]["error"] == "boom"
    conn2_pages = db.get_conn().execute(
        "SELECT rp.page_no, rp.status, rp.text FROM documents d"
        " JOIN run_pages rp ON rp.run_id = d.active_run_id"
        " WHERE d.id = 2"
    ).fetchall()
    assert [dict(p) for p in conn2_pages] == [
        {"page_no": 1, "status": "rendered", "text": None},
    ]
    # get_pages()/profile_source() only ever surface pages with text, so
    # the preview grid (run_pages directly) has data but there is still
    # nothing to summarize.
    assert db.profile_source(2) == ("", [], 0)


def test_legacy_doc_with_mixed_page_statuses_migrates(db_path):
    """F1: a legacy page status with no run_pages equivalent ('ocr') must
    not abort the backfill INSERT with an IntegrityError; F5: 'rendered'
    is preserved, not collapsed to 'pending'."""
    _build_legacy_db(db_path, with_data=True)
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            "INSERT INTO documents (id, original_name, ext, status, error,"
            " model, dpi, page_count) VALUES"
            " (3, 'mixed.pdf', '.pdf', 'error', 'boom', 'qwen3:1.7b', 150, 3)"
        )
        conn.execute("INSERT INTO pages (doc_id, page_no, status, text)"
                     " VALUES (3, 1, 'done', 'first page text')")
        conn.execute("INSERT INTO pages (doc_id, page_no, status, text)"
                     " VALUES (3, 2, 'rendered', NULL)")
        conn.execute("INSERT INTO pages (doc_id, page_no, status, text)"
                     " VALUES (3, 3, 'ocr', NULL)")
        conn.commit()
    finally:
        conn.close()

    db.init_db()  # must not raise IntegrityError

    doc = db.get_document(3)
    assert doc["active_run_id"] is not None
    rows = db.get_conn().execute(
        "SELECT rp.page_no, rp.status, rp.text FROM documents d"
        " JOIN run_pages rp ON rp.run_id = d.active_run_id"
        " WHERE d.id = 3 ORDER BY rp.page_no"
    ).fetchall()
    by_page = {r["page_no"]: dict(r) for r in rows}
    assert by_page[1] == {"page_no": 1, "status": "done",
                          "text": "first page text"}
    assert by_page[2] == {"page_no": 2, "status": "rendered", "text": None}
    # legacy 'ocr' has no run_pages equivalent: collapses to 'pending'.
    assert by_page[3] == {"page_no": 3, "status": "pending", "text": None}


def test_migration_is_idempotent(db_path):
    _build_legacy_db(db_path, with_data=True)
    db.init_db()
    # A second call (e.g. a second process starting up) must be a no-op,
    # not a second attempt to re-run the v0->v1 step.
    db.init_db()
    assert db.get_conn().execute(
        "PRAGMA user_version"
    ).fetchone()[0] == 1
    assert len(db.list_ocr_runs(1)) == 1


def test_failed_migration_rolls_back_completely(db_path, monkeypatch):
    """F2: a crash mid-backfill must leave user_version at 0 and every
    CREATE/ALTER/DROP undone — not a half-migrated schema that then
    fails on the next boot with 'duplicate column name'."""
    _build_legacy_db(db_path, with_data=True)
    original = db._migrate_legacy_v0_to_v1

    def flaky(conn):
        original(conn)
        raise RuntimeError("simulated crash mid-backfill")

    monkeypatch.setattr(db, "_migrate_legacy_v0_to_v1", flaky)
    with pytest.raises(RuntimeError, match="simulated crash"):
        db.init_db()

    conn = db.get_conn()
    assert conn.execute("PRAGMA user_version").fetchone()[0] == 0
    tables = {
        row["name"]
        for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        )
    }
    assert "pages" in tables  # DROP TABLE pages rolled back
    assert "ocr_runs" not in tables  # CREATE TABLE ocr_runs rolled back
    assert conn.execute(
        "SELECT COUNT(*) FROM documents"
    ).fetchone()[0] == 2  # untouched

    # A second, unpatched attempt must succeed cleanly.
    monkeypatch.setattr(db, "_migrate_legacy_v0_to_v1", original)
    db.init_db()
    assert db.get_conn().execute(
        "PRAGMA user_version"
    ).fetchone()[0] == 1
    assert len(db.list_ocr_runs(1)) == 1


def test_backup_not_overwritten_by_a_retry(db_path, monkeypatch):
    """F3: a failed migration attempt must not clobber the one pristine
    backup of the original data on a subsequent, successful retry."""
    _build_legacy_db(db_path, with_data=True)
    original = db._migrate_legacy_v0_to_v1

    def boom(conn):
        raise RuntimeError("boom")

    monkeypatch.setattr(db, "_migrate_legacy_v0_to_v1", boom)
    with pytest.raises(RuntimeError, match="boom"):
        db.init_db()

    backup = _backup_path(db_path)
    assert backup.exists()
    tampered = backup.read_bytes() + b"TAMPERED-MARKER"
    backup.write_bytes(tampered)

    monkeypatch.setattr(db, "_migrate_legacy_v0_to_v1", original)
    db.init_db()  # must succeed without touching the backup file

    assert db.get_conn().execute(
        "PRAGMA user_version"
    ).fetchone()[0] == 1
    assert backup.read_bytes() == tampered
