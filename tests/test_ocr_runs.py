"""ocr_runs / run_pages CRUD, delete_ocr_run active-run reassignment, and
the get_pages()/get_page()/profile_source() compatibility layer that
worker.py and routes.py drive without knowing runs exist."""

from __future__ import annotations

import db


def test_init_run_pages_creates_pending_rows_for_a_run(fresh_db):
    doc_id = db.create_document("a.pdf", ".pdf", "tesseract", 150)
    run_id = db.create_ocr_run_and_activate(
        doc_id, "tesseract", "tesseract", 150, "nor+eng")

    db.init_run_pages(run_id, 2)
    pages = db.get_pages(doc_id)
    assert [p["page_no"] for p in pages] == [1, 2]
    assert all(p["status"] == "pending" for p in pages)


def test_set_run_page_status_persists_rendered(fresh_db):
    doc_id = db.create_document("a.pdf", ".pdf", "tesseract", 150)
    run_id = db.create_ocr_run_and_activate(
        doc_id, "tesseract", "tesseract", 150, "nor+eng")
    db.init_run_pages(run_id, 1)
    # worker.py calls this with 'rendered' while a PDF page is rasterized
    # but not yet OCR'd; document.js keys its thumbnail-visible check off
    # anything other than 'pending', so this must be persisted, not
    # silently dropped (F5).
    db.set_run_page_status(run_id, 1, "rendered")
    page = db.get_page(doc_id, 1)
    assert page["status"] == "rendered"


def test_set_run_page_and_get_pages_roundtrip(fresh_db):
    doc_id = db.create_document("a.pdf", ".pdf", "tesseract", 150)
    run_id = db.create_ocr_run_and_activate(
        doc_id, "tesseract", "tesseract", 150, "nor+eng")
    db.init_run_pages(run_id, 2)
    db.set_run_page(run_id, 1, "done", "hello")
    db.set_run_page(run_id, 2, "empty", "")

    page1 = db.get_page(doc_id, 1)
    assert page1["status"] == "done"
    assert page1["text"] == "hello"

    text, pages, chars = db.profile_source(doc_id)
    assert pages == [1]
    assert "hello" in text
    assert chars == len("hello")


def test_get_page_carries_per_page_stats(fresh_db):
    """F3: prompt_tokens/eval_tokens/ms must be selected too — the Text
    tab's per-page header line reads them straight off get_page()."""
    doc_id = db.create_document("a.pdf", ".pdf", "ollama", 150)
    run_id = db.create_ocr_run_and_activate(
        doc_id, "ollama", "qwen3:1.7b", 150, None)
    db.init_run_pages(run_id, 1)
    db.set_run_page(run_id, 1, "done", "hello",
                    prompt_tokens=10, eval_tokens=20, ms=500)

    page = db.get_page(doc_id, 1)
    assert page["prompt_tokens"] == 10
    assert page["eval_tokens"] == 20
    assert page["ms"] == 500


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
    run_id = db.create_ocr_run_and_activate(
        doc_id, "tesseract", "tesseract", 150, "nor+eng")
    db.init_run_pages(run_id, 2)
    db.set_run_page(run_id, 1, "done", "x")
    rows = {row["id"]: row for row in db.list_documents()}
    assert rows[doc_id]["pages_done"] == 1
    db.set_run_page(run_id, 2, "empty", "")
    rows = {row["id"]: row for row in db.list_documents()}
    assert rows[doc_id]["pages_done"] == 2


def test_run_keyed_setters_noop_on_nonexistent_run(fresh_db):
    """F11: the doc-keyed lazy-compat layer (db._ensure_active_run,
    set_status, set_page_count, set_page_status, set_page_text) is gone;
    production drives run_pages/ocr_runs entirely through the run-keyed
    setters below. Those must themselves be silent no-ops for a run_id
    that was never created — the same 'doc deleted mid-flight' no-op
    contract the deleted helpers used to provide, now proven directly on
    the setters callers actually use (worker.py, routes.py)."""
    db.set_run_status(999, "rendering")
    db.init_run_pages(999, 3)
    db.set_run_page_status(999, 1, "done")
    db.set_run_page(999, 1, "done", "x")
    db.set_document_status(999, "error", "boom")
    db.set_document_page_count(999, 3)
    assert db.get_document(999) is None
    assert db.get_run_pages(999) == []


def test_run_keyed_setters_noop_after_document_deleted_mid_flight(fresh_db):
    """routes.delete can remove a document — cascading its active run and
    that run's run_pages — while the worker thread is still mid-job for
    that exact run_id; the worker's next db call must not raise, or it
    would take down the single worker thread. This end-to-end race is
    what db._ensure_active_run's 'v0 no-op semantics' docstring used to
    describe (F11); the run-keyed setters now carry that guarantee
    themselves (see the try/except in db.init_run_pages/set_run_page)."""
    doc_id = db.create_document("a.pdf", ".pdf", "tesseract", 150)
    run_id = db.create_ocr_run_and_activate(
        doc_id, "tesseract", "tesseract", 150, "nor+eng")
    db.set_run_status(run_id, "rendering")
    db.set_document_status(doc_id, "rendering")
    db.init_run_pages(run_id, 2)

    db.delete_document(doc_id)  # cascades ocr_runs + run_pages for run_id

    db.set_run_page(run_id, 1, "done", "hello")
    db.set_run_page_status(run_id, 2, "rendered")
    db.set_run_status(run_id, "error", "Unexpected failure: boom")
    db.set_document_status(doc_id, "error", "Unexpected failure: boom")

    assert db.get_document(doc_id) is None
    assert db.get_ocr_run(run_id) is None


def test_delete_document_cascades_ocr_runs_and_run_pages(fresh_db):
    doc_id = db.create_document("a.pdf", ".pdf", "tesseract", 150)
    run_id = db.create_ocr_run_and_activate(
        doc_id, "tesseract", "tesseract", 150, "nor+eng")
    db.init_run_pages(run_id, 2)
    db.set_run_page(run_id, 1, "done", "hi")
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


def test_create_ocr_run_and_activate_leaves_prior_run_untouched(fresh_db):
    doc_id = db.create_document("a.pdf", ".pdf", "tesseract", 150)
    run1 = db.create_ocr_run_and_activate(
        doc_id, "tesseract", "tesseract", 150, "nor+eng")
    db.init_run_pages(run1, 1)
    db.set_run_page(run1, 1, "done", "first attempt")
    db.finish_ocr_run(run1, total_ms=100)
    db.set_document_status(doc_id, "done")

    run2 = db.create_ocr_run_and_activate(
        doc_id, "ollama", "qwen3:1.7b", 150, None)
    doc = db.get_document(doc_id)
    assert doc["active_run_id"] == run2
    assert doc["status"] == "queued"
    assert doc["error"] is None
    assert doc["model"] == "qwen3:1.7b"

    # The previous run's row and its page text are untouched.
    run1_row = db.get_ocr_run(run1)
    assert run1_row["status"] == "done"
    old_page = db.get_conn().execute(
        "SELECT text FROM run_pages WHERE run_id = ? AND page_no = 1",
        (run1,),
    ).fetchone()
    assert old_page["text"] == "first attempt"

    run2_row = db.get_ocr_run(run2)
    assert run2_row["status"] == "queued"
    assert run2_row["engine"] == "ollama"


def test_requeue_stale_runs_fails_inflight_and_returns_queued(fresh_db):
    doc_a = db.create_document("a.pdf", ".pdf", "tesseract", 150)
    run_a = db.create_ocr_run_and_activate(
        doc_a, "tesseract", "tesseract", 150, "nor+eng")

    doc_b = db.create_document("b.pdf", ".pdf", "tesseract", 150)
    run_b = db.create_ocr_run_and_activate(
        doc_b, "tesseract", "tesseract", 150, "nor+eng")
    db.set_run_status(run_b, "rendering")
    db.set_document_status(doc_b, "rendering")

    doc_c = db.create_document("c.pdf", ".pdf", "tesseract", 150)
    run_c = db.create_ocr_run_and_activate(
        doc_c, "tesseract", "tesseract", 150, "nor+eng")
    db.set_run_status(run_c, "ocr")
    db.set_document_status(doc_c, "ocr")

    doc_d = db.create_document("d.pdf", ".pdf", "tesseract", 150)
    run_d = db.create_ocr_run_and_activate(
        doc_d, "tesseract", "tesseract", 150, "nor+eng")
    db.finish_ocr_run(run_d)
    db.set_document_status(doc_d, "done")

    queued_ids = db.requeue_stale_runs()
    assert queued_ids == [run_a]
    assert db.get_ocr_run(run_a)["status"] == "queued"

    run_b_row = db.get_ocr_run(run_b)
    assert run_b_row["status"] == "error"
    assert run_b_row["error"] == "Interrupted by a server restart"
    assert db.get_document(doc_b)["status"] == "error"

    run_c_row = db.get_ocr_run(run_c)
    assert run_c_row["status"] == "error"
    assert db.get_document(doc_c)["status"] == "error"

    assert db.get_ocr_run(run_d)["status"] == "done"
    assert db.get_document(doc_d)["status"] == "done"


def test_create_ocr_run_and_activate_allows_first_run_on_fresh_document(fresh_db):
    doc_id = db.create_document("a.pdf", ".pdf", "tesseract", 150)
    run_id = db.create_ocr_run_and_activate(
        doc_id, "tesseract", "tesseract", 150, "nor+eng")
    assert run_id is not None
    assert db.get_document(doc_id)["active_run_id"] == run_id


def test_create_ocr_run_and_activate_returns_none_while_processing(fresh_db):
    """finding 1(a): a second concurrent new-run request against a
    document that isn't done/error must not create an orphaned run or
    move active_run_id — the atomic guard inside the same transaction is
    what a prior route-level status check alone cannot provide."""
    doc_id = db.create_document("a.pdf", ".pdf", "tesseract", 150)
    run1 = db.create_ocr_run_and_activate(
        doc_id, "tesseract", "tesseract", 150, "nor+eng")
    db.set_run_status(run1, "rendering")
    db.set_document_status(doc_id, "rendering")

    result = db.create_ocr_run_and_activate(
        doc_id, "tesseract", "tesseract", 150, "nor+eng")
    assert result is None

    runs = db.list_ocr_runs(doc_id)
    assert len(runs) == 1
    assert runs[0]["id"] == run1
    assert runs[0]["status"] == "rendering"
    assert db.get_document(doc_id)["active_run_id"] == run1


def test_reactivate_best_run_moves_pointer_to_newest_done_run(fresh_db):
    doc_id = db.create_document("a.pdf", ".pdf", "tesseract", 150)
    good_run = db.create_ocr_run_and_activate(
        doc_id, "tesseract", "tesseract", 150, "nor+eng")
    db.init_run_pages(good_run, 1)
    db.set_run_page(good_run, 1, "done", "good text")
    db.finish_ocr_run(good_run)
    db.set_document_status(doc_id, "done")

    # A different engine/model/dpi than the good run, so F2's model/dpi
    # mirroring is actually observable below (not indistinguishable from
    # doing nothing).
    failed_run = db.create_ocr_run_and_activate(
        doc_id, "ollama", "qwen3:1.7b", 200, None)
    db.fail_ocr_run(failed_run, "boom")
    db.set_document_status(doc_id, "error", "boom")
    assert db.get_document(doc_id)["active_run_id"] == failed_run
    assert db.get_document(doc_id)["model"] == "qwen3:1.7b"
    assert db.get_document(doc_id)["dpi"] == 200

    db.reactivate_best_run(doc_id)
    doc = db.get_document(doc_id)
    assert doc["active_run_id"] == good_run
    # error message stays — the badge still shows the failure — only the
    # pointer (and therefore pages_done/profile_source/text view) moves.
    assert doc["status"] == "error"
    assert doc["error"] == "boom"
    # F2: model/dpi mirror the promoted run, the same fields
    # set_active_run/delete_ocr_run's promotion paths keep in sync.
    assert doc["model"] == "tesseract"
    assert doc["dpi"] == 150

    page = db.get_page(doc_id, 1)
    assert page["text"] == "good text"


def test_reactivate_best_run_noop_when_no_done_run_exists(fresh_db):
    doc_id = db.create_document("a.pdf", ".pdf", "tesseract", 150)
    failed_run = db.create_ocr_run_and_activate(
        doc_id, "tesseract", "tesseract", 150, "nor+eng")
    db.fail_ocr_run(failed_run, "boom")
    db.set_document_status(doc_id, "error", "boom")

    db.reactivate_best_run(doc_id)
    assert db.get_document(doc_id)["active_run_id"] == failed_run


def test_requeue_stale_runs_sweeps_documents_with_no_run_or_stale_pointer(fresh_db):
    """finding 4: a document stuck non-terminal with no run at all (a
    crash between create_document and create_ocr_run_and_activate — two
    separate transactions) or whose active_run_id already points at a
    terminal run must be swept too, or it stays 'queued' forever with
    nothing to ever pick it up."""
    doc_no_run = db.create_document("a.pdf", ".pdf", "tesseract", 150)
    assert db.get_document(doc_no_run)["active_run_id"] is None

    doc_stale_pointer = db.create_document("b.pdf", ".pdf", "tesseract", 150)
    run_b = db.create_ocr_run_and_activate(
        doc_stale_pointer, "tesseract", "tesseract", 150, "nor+eng")
    db.finish_ocr_run(run_b)
    conn = db.get_conn()
    with conn:
        conn.execute(
            "UPDATE documents SET status = 'rendering' WHERE id = ?",
            (doc_stale_pointer,),
        )

    queued_ids = db.requeue_stale_runs()
    assert queued_ids == []

    doc1 = db.get_document(doc_no_run)
    assert doc1["status"] == "error"
    assert doc1["error"] == "Interrupted by a server restart"

    doc2 = db.get_document(doc_stale_pointer)
    assert doc2["status"] == "error"
    assert doc2["error"] == "Interrupted by a server restart"
    # The run itself (already 'done') is untouched by the doc-level sweep.
    assert db.get_ocr_run(run_b)["status"] == "done"


# ---------------------------------------------------------- set_active_run


def test_set_active_run_switches_to_a_done_run(fresh_db):
    doc_id = db.create_document("a.pdf", ".pdf", "tesseract", 150)
    run1 = db.create_ocr_run_and_activate(
        doc_id, "tesseract", "tesseract", 150, "nor+eng")
    db.finish_ocr_run(run1)
    db.set_document_status(doc_id, "done")
    run2 = db.create_ocr_run_and_activate(
        doc_id, "ollama", "qwen2.5vl:3b", 300, None)
    db.finish_ocr_run(run2)
    db.set_document_status(doc_id, "done")
    assert db.get_document(doc_id)["active_run_id"] == run2

    assert db.set_active_run(doc_id, run1) is True
    doc = db.get_document(doc_id)
    assert doc["active_run_id"] == run1
    assert doc["model"] == "tesseract"
    assert doc["dpi"] == 150
    assert doc["status"] == "done"


def test_set_active_run_false_while_document_has_something_in_flight(fresh_db):
    """finding 1: activating an older 'done' run while the document
    itself is mid-job (a newer run queued/rendering/ocr) must not flip
    documents.status back to 'done' out from under the worker."""
    doc_id = db.create_document("a.pdf", ".pdf", "tesseract", 150)
    run1 = db.create_ocr_run_and_activate(
        doc_id, "tesseract", "tesseract", 150, "nor+eng")
    db.finish_ocr_run(run1)
    db.set_document_status(doc_id, "done")

    run2 = db.create_ocr_run_and_activate(
        doc_id, "tesseract", "tesseract", 150, "nor+eng")
    assert db.get_document(doc_id)["status"] == "queued"

    assert db.set_active_run(doc_id, run1) is False
    doc = db.get_document(doc_id)
    assert doc["active_run_id"] == run2
    assert doc["status"] == "queued"


def test_set_active_run_false_for_run_of_another_document(fresh_db):
    doc1 = db.create_document("a.pdf", ".pdf", "tesseract", 150)
    doc2 = db.create_document("b.pdf", ".pdf", "tesseract", 150)
    run1 = db.create_ocr_run_and_activate(
        doc1, "tesseract", "tesseract", 150, "nor+eng")
    db.finish_ocr_run(run1)
    db.set_document_status(doc1, "done")

    assert db.set_active_run(doc2, run1) is False
    assert db.get_document(doc2)["active_run_id"] is None


def test_set_active_run_false_for_run_not_done(fresh_db):
    doc_id = db.create_document("a.pdf", ".pdf", "tesseract", 150)
    run_id = db.create_ocr_run_and_activate(
        doc_id, "tesseract", "tesseract", 150, "nor+eng")
    # run_id is still 'queued'

    assert db.set_active_run(doc_id, run_id) is False
