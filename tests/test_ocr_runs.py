"""ocr_runs / run_pages CRUD, delete_ocr_run active-run reassignment, and
the get_pages()/get_page()/profile_source() compatibility layer that
worker.py and routes.py drive without knowing runs exist."""

from __future__ import annotations

import db


def test_set_page_count_creates_active_run_on_demand(fresh_db):
    doc_id = db.create_document("a.pdf", ".pdf", "tesseract", 150)
    doc = db.get_document(doc_id)
    assert doc["active_run_id"] is None

    db.set_page_count(doc_id, 2)
    doc = db.get_document(doc_id)
    assert doc["active_run_id"] is not None
    run = db.get_ocr_run(doc["active_run_id"])
    assert run["engine"] == "tesseract"
    assert run["model"] == "tesseract"
    assert run["dpi"] == 150

    pages = db.get_pages(doc_id)
    assert [p["page_no"] for p in pages] == [1, 2]
    assert all(p["status"] == "pending" for p in pages)


def test_set_page_status_persists_rendered(fresh_db):
    doc_id = db.create_document("a.pdf", ".pdf", "tesseract", 150)
    db.set_page_count(doc_id, 1)
    # worker.py calls this with 'rendered' while a PDF page is rasterized
    # but not yet OCR'd; document.js keys its thumbnail-visible check off
    # anything other than 'pending', so this must be persisted, not
    # silently dropped (F5).
    db.set_page_status(doc_id, 1, "rendered")
    page = db.get_page(doc_id, 1)
    assert page["status"] == "rendered"


def test_set_page_text_and_get_pages_roundtrip(fresh_db):
    doc_id = db.create_document("a.pdf", ".pdf", "tesseract", 150)
    db.set_page_count(doc_id, 2)
    db.set_page_text(doc_id, 1, "done", "hello")
    db.set_page_text(doc_id, 2, "empty", "")

    page1 = db.get_page(doc_id, 1)
    assert page1["status"] == "done"
    assert page1["text"] == "hello"

    text, pages, chars = db.profile_source(doc_id)
    assert pages == [1]
    assert "hello" in text
    assert chars == len("hello")


def test_reset_for_retry_reuses_same_run(fresh_db):
    doc_id = db.create_document("a.pdf", ".pdf", "tesseract", 150)
    db.set_page_count(doc_id, 1)
    db.set_page_text(doc_id, 1, "done", "hello")
    db.set_status(doc_id, "done")
    first_run_id = db.get_document(doc_id)["active_run_id"]

    db.reset_for_retry(doc_id, "ollama-model")
    doc = db.get_document(doc_id)
    assert doc["active_run_id"] == first_run_id  # destructive: same run
    assert doc["model"] == "ollama-model"

    run = db.get_ocr_run(first_run_id)
    assert run["status"] == "queued"
    assert run["engine"] == "ollama"
    assert run["model"] == "ollama-model"

    page = db.get_page(doc_id, 1)
    assert page["status"] == "pending"
    assert page["text"] is None


def test_delete_ocr_run_reassigns_active_run(fresh_db):
    doc_id = db.create_document("a.pdf", ".pdf", "tesseract", 150)

    run1 = db.create_ocr_run(doc_id, "tesseract", "tesseract", 150)
    db.finish_ocr_run(run1)
    run2 = db.create_ocr_run(doc_id, "ollama", "qwen3:1.7b")
    db.finish_ocr_run(run2)
    run3 = db.create_ocr_run(doc_id, "ollama", "qwen3:4b")
    db.fail_ocr_run(run3, "boom")

    conn = db.get_conn()
    with conn:
        conn.execute(
            "UPDATE documents SET active_run_id = ? WHERE id = ?",
            (run3, doc_id),
        )

    # Deleting the active (failed) run falls back to the newest *done*
    # run, not simply the newest remaining run.
    db.delete_ocr_run(run3)
    doc = db.get_document(doc_id)
    assert doc["active_run_id"] == run2

    db.delete_ocr_run(run2)
    doc = db.get_document(doc_id)
    assert doc["active_run_id"] == run1

    db.delete_ocr_run(run1)
    doc = db.get_document(doc_id)
    assert doc["active_run_id"] is None


def test_delete_ocr_run_leaves_active_run_alone_when_not_active(fresh_db):
    doc_id = db.create_document("a.pdf", ".pdf", "tesseract", 150)
    run1 = db.create_ocr_run(doc_id, "tesseract", "tesseract", 150)
    run2 = db.create_ocr_run(doc_id, "ollama", "qwen3:1.7b")
    conn = db.get_conn()
    with conn:
        conn.execute(
            "UPDATE documents SET active_run_id = ? WHERE id = ?",
            (run1, doc_id),
        )
    db.delete_ocr_run(run2)
    assert db.get_document(doc_id)["active_run_id"] == run1


def test_run_rating_and_notes(fresh_db):
    doc_id = db.create_document("a.pdf", ".pdf", "tesseract", 150)
    run_id = db.create_ocr_run(doc_id, "tesseract", "tesseract", 150)
    db.set_run_rating(run_id, 4)
    db.set_run_notes(run_id, "pretty good")
    run = db.get_ocr_run(run_id)
    assert run["rating"] == 4
    assert run["notes"] == "pretty good"


def test_list_documents_pages_done_reads_active_run(fresh_db):
    doc_id = db.create_document("a.pdf", ".pdf", "tesseract", 150)
    db.set_page_count(doc_id, 2)
    db.set_page_text(doc_id, 1, "done", "x")
    rows = {row["id"]: row for row in db.list_documents()}
    assert rows[doc_id]["pages_done"] == 1
    db.set_page_text(doc_id, 2, "empty", "")
    rows = {row["id"]: row for row in db.list_documents()}
    assert rows[doc_id]["pages_done"] == 2


def test_requeue_stale_resets_active_run_pending_pages(fresh_db):
    doc_id = db.create_document("a.pdf", ".pdf", "tesseract", 150)
    db.set_status(doc_id, "rendering")
    db.set_page_count(doc_id, 2)
    db.set_page_text(doc_id, 1, "done", "hello")
    # page 2 stays pending, as if the process crashed mid-document.
    db.set_status(doc_id, "ocr")

    ids = db.requeue_stale()
    assert ids == [doc_id]
    assert db.get_document(doc_id)["status"] == "queued"
    page1 = db.get_page(doc_id, 1)
    assert page1["status"] == "done"
    assert page1["text"] == "hello"
    page2 = db.get_page(doc_id, 2)
    assert page2["status"] == "pending"


def test_setters_noop_on_nonexistent_document(fresh_db):
    """v0 semantics: these were silent no-ops for a doc_id that never
    existed; _ensure_active_run must not raise (F4)."""
    db.set_status(999, "rendering")
    db.set_page_count(999, 3)
    db.set_page_status(999, 1, "done")
    db.set_page_text(999, 1, "done", "x")
    db.reset_for_retry(999, "some-model")
    assert db.get_document(999) is None
    assert db.get_pages(999) == []


def test_setters_noop_after_delete_mid_flight(fresh_db):
    """routes.delete can remove a document while the worker is still
    processing it; the worker's next db call must not raise (F4) —
    worker._run's last-resort except handler itself calls db.set_status,
    so a raise here would take down the single worker thread."""
    doc_id = db.create_document("a.pdf", ".pdf", "tesseract", 150)
    db.set_status(doc_id, "rendering")
    db.set_page_count(doc_id, 2)
    db.delete_document(doc_id)

    db.set_page_text(doc_id, 1, "done", "hello")
    db.set_page_status(doc_id, 2, "rendered")
    db.set_status(doc_id, "error", "Unexpected failure: boom")

    assert db.get_document(doc_id) is None


def test_delete_document_cascades_ocr_runs_and_run_pages(fresh_db):
    doc_id = db.create_document("a.pdf", ".pdf", "tesseract", 150)
    db.set_page_count(doc_id, 2)
    db.set_page_text(doc_id, 1, "done", "hi")
    run_id = db.get_document(doc_id)["active_run_id"]
    assert run_id is not None

    db.delete_document(doc_id)

    assert db.get_ocr_run(run_id) is None
    conn = db.get_conn()
    remaining = conn.execute(
        "SELECT COUNT(*) FROM run_pages WHERE run_id = ?", (run_id,)
    ).fetchone()[0]
    assert remaining == 0


def test_run_lifecycle_persists_metrics(fresh_db):
    doc_id = db.create_document("a.pdf", ".pdf", "ollama", 150)
    run_id = db.create_ocr_run(doc_id, "ollama", "qwen3:1.7b", 150, None)

    db.set_run_status(run_id, "rendering")
    run = db.get_ocr_run(run_id)
    assert run["status"] == "rendering"
    assert run["started_at"] is not None
    assert run["error"] is None

    db.set_run_page(run_id, 1, "done", text="hello",
                    prompt_tokens=10, eval_tokens=20, ms=500)
    page = db.get_conn().execute(
        "SELECT * FROM run_pages WHERE run_id = ? AND page_no = 1",
        (run_id,),
    ).fetchone()
    assert page["status"] == "done"
    assert page["text"] == "hello"
    assert page["prompt_tokens"] == 10
    assert page["eval_tokens"] == 20
    assert page["ms"] == 500

    # set_run_page is an upsert: a second call for the same page updates
    # in place rather than violating the (run_id, page_no) primary key.
    db.set_run_page(run_id, 1, "done", text="hello v2")
    page = db.get_conn().execute(
        "SELECT text FROM run_pages WHERE run_id = ? AND page_no = 1",
        (run_id,),
    ).fetchone()
    assert page["text"] == "hello v2"

    db.finish_ocr_run(run_id, prompt_tokens=100, eval_tokens=200,
                      render_ms=1000, ocr_ms=2000, total_ms=3000)
    run = db.get_ocr_run(run_id)
    assert run["status"] == "done"
    assert run["prompt_tokens"] == 100
    assert run["eval_tokens"] == 200
    assert run["render_ms"] == 1000
    assert run["ocr_ms"] == 2000
    assert run["total_ms"] == 3000
    assert run["finished_at"] is not None

    run2 = db.create_ocr_run(doc_id, "ollama", "qwen3:1.7b")
    db.fail_ocr_run(run2, "boom")
    failed = db.get_ocr_run(run2)
    assert failed["status"] == "error"
    assert failed["error"] == "boom"
    assert failed["finished_at"] is not None
